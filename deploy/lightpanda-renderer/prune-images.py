#!/usr/bin/env python3
"""Remove unused renderer images and the build cache after a committed release.

The deploy runs this only after the new renderer is verified and the active
pointer is switched. It keeps the current image and the previous release's
image, never removes an image that any container (running or stopped) uses,
never touches an image that also carries another repository's reference, and
never forces a removal. Every failure is logged as a warning and the exit
status is 0, so a committed release is never failed or rolled back by cleanup.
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
        # The CI rollback smoke deploys a locally built image under this name.
        "jobseek-lightpanda-renderer",
    }
)
DEFAULT_BUDGET_SECONDS = 300
IMAGE_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
CREATED_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})$")
RELEASE_ENV_MAX_BYTES = 64 * 1024
PREFIX = "renderer image prune:"


class PruneError(RuntimeError):
    """Cleanup cannot continue safely."""


class BudgetExhausted(PruneError):
    """The total time budget ran out."""


@dataclass(frozen=True)
class Image:
    image_id: str
    created: datetime
    size: int
    references: tuple[str, ...]


def log(message: str) -> None:
    print(f"{PREFIX} {message}", flush=True)


def human_bytes(value: int) -> str:
    magnitude = float(abs(value))
    for unit in ("B", "KiB", "MiB", "GiB"):
        if magnitude < 1024 or unit == "GiB":
            sign = "-" if value < 0 else ""
            return f"{sign}{magnitude:.1f} {unit}" if unit != "B" else f"{value} B"
        magnitude /= 1024
    raise AssertionError("unreachable")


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
        raise PruneError("Docker returned malformed image creation time")
    seconds, fraction, zone = match.groups()
    micro = (fraction or "0")[:6].ljust(6, "0")
    zone = "+00:00" if zone == "Z" else zone
    return datetime.fromisoformat(f"{seconds}.{micro}{zone}").astimezone(timezone.utc)


class Docker:
    """Run docker commands inside one shared deadline."""

    def __init__(self, budget_seconds: float) -> None:
        self.deadline = time.monotonic() + budget_seconds

    def remaining(self) -> float:
        return self.deadline - time.monotonic()

    def run(self, *args: str) -> subprocess.CompletedProcess[str]:
        remaining = self.remaining()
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


def last_line(result: subprocess.CompletedProcess[str]) -> str:
    lines = (result.stderr or result.stdout).strip().splitlines()
    return lines[-1] if lines else f"exit status {result.returncode}"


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
    if {image.image_id for image in images} != set(image_ids):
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
    """Read RENDERER_IMAGE_REF from a previous release's release.env."""
    try:
        metadata = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > RELEASE_ENV_MAX_BYTES:
        return None
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        key, separator, value = line.partition("=")
        if separator and key == "RENDERER_IMAGE_REF":
            return value.strip() or None
    return None


def docker_root(docker: Docker) -> Path:
    root = docker.output("info", "--format", "{{.DockerRootDir}}").strip()
    return Path(root) if root.startswith("/") else Path("/")


def prune(current_ref: str, previous_release_env: Path | None, budget_seconds: float) -> None:
    repository = repository_of(current_ref)
    if repository not in RENDERER_REPOSITORIES:
        raise PruneError("current image is not a renderer image")
    docker = Docker(budget_seconds)
    disk = docker_root(docker)
    free_before = shutil.disk_usage(disk).free
    log(f"{human_bytes(free_before)} free on {disk} before cleanup")

    current_id = resolve(docker, current_ref)
    if current_id is None:
        raise PruneError("current renderer image is not present")
    images = repository_images(docker, repository)
    by_id = {image.image_id: image for image in images}
    if current_id not in by_id:
        raise PruneError("current renderer image is not listed in its repository")

    previous_id: str | None = None
    previous_ref = recorded_image_ref(previous_release_env) if previous_release_env else None
    if previous_ref is not None and repository_of(previous_ref) == repository:
        previous_id = resolve(docker, previous_ref)
    if previous_id is not None and previous_id != current_id and previous_id in by_id:
        log(f"keeping previous image {previous_id} from the previous release record")
    else:
        older = [image for image in images if image.image_id != current_id]
        previous_id = max(older, key=lambda image: image.created).image_id if older else None
        if previous_id is not None:
            log(f"keeping previous image {previous_id}, the newest other renderer image")
    log(f"keeping current image {current_id}")
    keep = {current_id} | ({previous_id} if previous_id else set())

    in_use = container_image_ids(docker)
    candidates: list[Image] = []
    for image in sorted(images, key=lambda item: item.created):
        if image.image_id in keep:
            continue
        if image.image_id in in_use:
            log(f"keeping {image.image_id}: used by a container")
            continue
        foreign = [ref for ref in image.references if repository_of(ref) != repository]
        if not image.references or foreign:
            log(f"keeping {image.image_id}: also referenced outside {repository}")
            continue
        candidates.append(image)
    log(f"{len(candidates)} of {len(images)} renderer images are unused and not kept")

    removed = 0
    removed_bytes = 0
    budget_left = True
    for index, image in enumerate(candidates):
        try:
            result = docker.run("image", "rm", image.image_id)
        except BudgetExhausted:
            log(
                f"warning: time budget exhausted; {len(candidates) - index} images "
                "are left for the next deploy"
            )
            budget_left = False
            break
        if result.returncode != 0:
            log(f"warning: kept {image.image_id}: {last_line(result)}")
            continue
        removed += 1
        removed_bytes += image.size
        log(
            f"removed {image.image_id} created {image.created:%Y-%m-%dT%H:%M:%SZ} "
            f"size {human_bytes(image.size)}"
        )

    if budget_left:
        try:
            result = docker.run("builder", "prune", "--all", "--force")
        except BudgetExhausted:
            log("warning: time budget exhausted before the build cache prune")
        else:
            if result.returncode != 0:
                log(f"warning: build cache prune failed: {last_line(result)}")
            else:
                total = [line for line in result.stdout.splitlines() if line.startswith("Total")]
                log(f"build cache pruned: {total[-1] if total else 'nothing reclaimed'}")
    else:
        log("warning: build cache prune skipped for lack of time")

    free_after = shutil.disk_usage(disk).free
    log(
        f"removed {removed} images ({human_bytes(removed_bytes)} image size); "
        f"{human_bytes(free_after)} free on {disk}, "
        f"{human_bytes(free_after - free_before)} freed"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--current-image", required=True)
    parser.add_argument("--previous-release-env", type=Path)
    parser.add_argument("--budget-seconds", type=float, default=DEFAULT_BUDGET_SECONDS)
    args = parser.parse_args(argv)
    try:
        prune(args.current_image, args.previous_release_env, args.budget_seconds)
    except Exception as exc:  # noqa: BLE001 - cleanup must never fail a committed release
        log(f"warning: cleanup stopped: {exc}; the committed release is unaffected")
    return 0


if __name__ == "__main__":
    sys.exit(main())
