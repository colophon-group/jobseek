#!/usr/bin/env python3
"""Remove unused renderer images and the Docker build cache after a committed release.

install-host.sh runs this after the new renderer is verified and the active
pointer is switched. It keeps the current image and the previous release's
image, every image that a container (running or stopped) uses, and every image
that also carries a reference outside the renderer repository. It removes the
rest one at a time, oldest first, without force, and then prunes the build
cache. Image removal and the build cache prune each run inside their own time
budget. Volumes, containers and other images are never touched. Every failure
is logged as a warning and the exit status is 0, so cleanup never fails or
rolls back a committed release.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

RENDERER_REPOSITORIES = frozenset(
    {
        "ghcr.io/colophon-group/jobseek-lightpanda-renderer",
        # The CI smoke deploys a locally built image under this name.
        "jobseek-lightpanda-renderer",
    }
)
DEFAULT_IMAGE_BUDGET_SECONDS = 240
DEFAULT_CACHE_BUDGET_SECONDS = 60
IMAGE_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
CREATED_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})$")
RELEASE_ENV_MAX_BYTES = 64 * 1024
MESSAGE_MAX_CHARS = 200
PREFIX = "renderer image prune:"
# Renderer hosts may run the system Python 3.10.
UTC = timezone.utc  # noqa: UP017


class PruneError(RuntimeError):
    """One cleanup phase cannot continue safely."""


class BudgetExhausted(PruneError):
    """The phase's time budget ran out."""


@dataclass(frozen=True)
class Image:
    image_id: str
    created: datetime
    size: int
    references: tuple[str, ...]


def log(message: str) -> None:
    print(f"{PREFIX} {message}", flush=True)


def human_bytes(value: int) -> str:
    sign = "-" if value < 0 else ""
    magnitude = float(abs(value))
    if magnitude < 1024:
        return f"{sign}{magnitude:.0f} B"
    for unit in ("KiB", "MiB"):
        magnitude /= 1024
        if magnitude < 1024:
            return f"{sign}{magnitude:.1f} {unit}"
    return f"{sign}{magnitude / 1024:.1f} GiB"


def repository_of(reference: str) -> str:
    """Return the repository part of a tag or digest reference."""
    name = reference.split("@", 1)[0]
    slash = name.rfind("/")
    colon = name.rfind(":")
    if colon > slash:
        name = name[:colon]
    return name


def parse_created(value: str) -> datetime:
    match = CREATED_RE.fullmatch(value.strip())
    if match is None:
        raise PruneError("Docker returned a malformed image creation time")
    seconds, fraction, zone = match.groups()
    micro = (fraction or "0")[:6].ljust(6, "0")
    zone = "+00:00" if zone == "Z" else zone
    return datetime.fromisoformat(f"{seconds}.{micro}{zone}").astimezone(UTC)


def last_line(result: subprocess.CompletedProcess[str]) -> str:
    lines = (result.stderr or result.stdout).strip().splitlines()
    line = lines[-1] if lines else f"exit status {result.returncode}"
    return line[:MESSAGE_MAX_CHARS]


class Docker:
    """Run docker commands inside one deadline."""

    def __init__(self, budget_seconds: float) -> None:
        self.deadline = time.monotonic() + budget_seconds

    def run(self, *args: str) -> subprocess.CompletedProcess[str]:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise BudgetExhausted("time budget exhausted")
        try:
            return subprocess.run(
                ["docker", *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=remaining,
            )
        except subprocess.TimeoutExpired as exc:
            raise BudgetExhausted(f"time budget exhausted during docker {args[0]}") from exc
        except OSError as exc:
            raise PruneError(f"docker could not be started: {exc}") from exc

    def output(self, *args: str) -> str:
        result = self.run(*args)
        if result.returncode != 0:
            raise PruneError(f"docker {' '.join(args[:2])} failed: {last_line(result)}")
        return result.stdout


def canonical_id(value: str) -> str:
    candidate = value.strip()
    if re.fullmatch(r"[0-9a-f]{64}", candidate):
        candidate = f"sha256:{candidate}"
    if not IMAGE_ID_RE.fullmatch(candidate):
        raise PruneError("Docker returned a malformed image ID")
    return candidate


def json_strings(raw: str) -> tuple[str, ...]:
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PruneError("Docker returned malformed image references") from exc
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise PruneError("Docker returned malformed image references")
    return tuple(value)


def repository_images(docker: Docker, repository: str) -> list[Image]:
    raw_ids = docker.output("image", "ls", "--no-trunc", "--quiet", repository)
    image_ids = sorted({canonical_id(line) for line in raw_ids.splitlines() if line.strip()})
    if not image_ids:
        return []
    output = docker.output(
        "image",
        "inspect",
        "--format",
        "{{.Id}}\t{{.Created}}\t{{.Size}}\t{{json .RepoTags}}\t{{json .RepoDigests}}",
        *image_ids,
    )
    images: list[Image] = []
    for line in output.splitlines():
        if not line.strip():
            continue
        fields = line.split("\t")
        if len(fields) != 5 or not fields[2].isdigit():
            raise PruneError("Docker returned malformed image metadata")
        references = json_strings(fields[3]) + json_strings(fields[4])
        images.append(
            Image(canonical_id(fields[0]), parse_created(fields[1]), int(fields[2]), references)
        )
    if sorted(image.image_id for image in images) != image_ids:
        raise PruneError("Docker image inventory changed while it was inspected")
    return images


def container_image_ids(docker: Docker) -> set[str]:
    container_ids = [
        line.strip()
        for line in docker.output("container", "ls", "--all", "--no-trunc", "--quiet").splitlines()
        if line.strip()
    ]
    if not container_ids:
        return set()
    output = docker.output("container", "inspect", "--format", "{{.Image}}", *container_ids)
    return {canonical_id(line) for line in output.splitlines() if line.strip()}


def resolve(docker: Docker, reference: str) -> str | None:
    result = docker.run("image", "inspect", "--format", "{{.Id}}", reference)
    if result.returncode != 0:
        return None
    return canonical_id(result.stdout)


def recorded_image_ref(path: Path) -> str | None:
    """Read RENDERER_IMAGE_REF from the previous release's release.env."""
    try:
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > RELEASE_ENV_MAX_BYTES:
            return None
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        key, separator, value = line.partition("=")
        if separator and key == "RENDERER_IMAGE_REF":
            return value.strip() or None
    return None


def previous_image_id(
    docker: Docker,
    repository: str,
    current_id: str,
    images: list[Image],
    previous_release_env: Path | None,
) -> str | None:
    """Return the previous release's image, or the newest other renderer image."""
    reference = recorded_image_ref(previous_release_env) if previous_release_env else None
    if reference is not None and repository_of(reference) == repository:
        recorded_id = resolve(docker, reference)
        if recorded_id not in (None, current_id) and any(
            image.image_id == recorded_id for image in images
        ):
            log(f"keeping previous image {recorded_id} recorded by the previous release")
            return recorded_id
    older = [image for image in images if image.image_id != current_id]
    if not older:
        log("no previous image to keep")
        return None
    newest = max(older, key=lambda image: image.created)
    log(
        f"keeping previous image {newest.image_id}, the newest other renderer image "
        "(no usable previous release record)"
    )
    return newest.image_id


def prune_images(docker: Docker, current_ref: str, previous_release_env: Path | None) -> None:
    repository = repository_of(current_ref)
    if repository not in RENDERER_REPOSITORIES:
        raise PruneError("current image is not a renderer image")
    current_id = resolve(docker, current_ref)
    if current_id is None:
        raise PruneError("current renderer image is not present")
    images = repository_images(docker, repository)
    if all(image.image_id != current_id for image in images):
        raise PruneError("current renderer image is not listed in its repository")
    log(f"keeping current image {current_id}")
    previous_id = previous_image_id(docker, repository, current_id, images, previous_release_env)
    keep = {current_id} if previous_id is None else {current_id, previous_id}

    in_use = container_image_ids(docker)
    candidates: list[Image] = []
    for image in sorted(images, key=lambda item: item.created):
        if image.image_id in keep:
            continue
        if image.image_id in in_use:
            log(f"keeping {image.image_id}: used by a container")
            continue
        if not image.references or any(
            repository_of(reference) != repository for reference in image.references
        ):
            log(f"keeping {image.image_id}: also referenced outside {repository}")
            continue
        candidates.append(image)
    log(f"{len(candidates)} of {len(images)} renderer images are unused and will be removed")

    removed = 0
    removed_bytes = 0
    for index, image in enumerate(candidates):
        try:
            result = docker.run("image", "rm", image.image_id)
        except BudgetExhausted:
            log(
                f"warning: time budget exhausted; {len(candidates) - index} images "
                "are left for the next deploy"
            )
            break
        if result.returncode != 0:
            log(f"warning: kept {image.image_id}: {last_line(result)}")
            continue
        removed += 1
        removed_bytes += image.size
        log(
            f"removed {image.image_id} {image.references[0]} "
            f"created {image.created:%Y-%m-%dT%H:%M:%SZ}, "
            f"image size incl. shared layers {human_bytes(image.size)}"
        )
    log(f"removed {removed} images, {human_bytes(removed_bytes)} image size incl. shared layers")


def prune_build_cache(docker: Docker) -> None:
    result = docker.run("builder", "prune", "--all", "--force")
    if result.returncode != 0:
        raise PruneError(f"docker builder prune failed: {last_line(result)}")
    totals = [line for line in result.stdout.splitlines() if line.startswith("Total")]
    log(f"build cache pruned: {' '.join(totals[-1].split()) if totals else 'nothing reclaimed'}")


def docker_root(docker: Docker) -> Path | None:
    try:
        root = docker.output("info", "--format", "{{.DockerRootDir}}").strip()
    except PruneError as exc:
        log(f"warning: Docker root directory unknown: {exc}")
        return None
    return Path(root) if root.startswith("/") else None


def free_bytes(path: Path | None) -> int | None:
    if path is None:
        return None
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return None


def prune(
    current_ref: str,
    previous_release_env: Path | None,
    image_budget_seconds: float,
    cache_budget_seconds: float,
) -> None:
    image_docker = Docker(image_budget_seconds)
    root = docker_root(image_docker)
    free_before = free_bytes(root)
    if free_before is not None:
        log(f"{human_bytes(free_before)} free on {root} before cleanup")
    try:
        prune_images(image_docker, current_ref, previous_release_env)
    except Exception as exc:
        log(f"warning: image removal stopped: {exc}")
    try:
        prune_build_cache(Docker(cache_budget_seconds))
    except Exception as exc:
        log(f"warning: build cache prune stopped: {exc}")
    free_after = free_bytes(root)
    if free_before is not None and free_after is not None:
        log(
            f"{human_bytes(free_after)} free on {root} after cleanup, "
            f"{human_bytes(free_after - free_before)} freed"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--current-image", required=True)
    parser.add_argument("--previous-release-env", type=Path)
    parser.add_argument("--image-budget-seconds", type=float, default=DEFAULT_IMAGE_BUDGET_SECONDS)
    parser.add_argument("--cache-budget-seconds", type=float, default=DEFAULT_CACHE_BUDGET_SECONDS)
    args = parser.parse_args(argv)
    try:
        prune(
            args.current_image,
            args.previous_release_env,
            args.image_budget_seconds,
            args.cache_budget_seconds,
        )
    except Exception as exc:
        log(f"warning: cleanup stopped: {exc}; the committed release is unaffected")
    return 0


if __name__ == "__main__":
    sys.exit(main())
