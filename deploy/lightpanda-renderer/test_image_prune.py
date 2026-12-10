"""Renderer image prune: what is kept, failure isolation, time bounds and log lines."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import pytest

DEPLOY = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("renderer_prune", DEPLOY / "prune-images.py")
assert SPEC and SPEC.loader
prune = importlib.util.module_from_spec(SPEC)
# dataclasses resolve annotations through the module registry.
sys.modules[SPEC.name] = prune
SPEC.loader.exec_module(prune)

RENDERER = "ghcr.io/colophon-group/jobseek-lightpanda-renderer"
MIB = 1024 * 1024

FAKE_DOCKER = r"""#!/usr/bin/env python3
import json
import os
import sys
import time
from pathlib import Path

path = Path(os.environ["FAKE_DOCKER_STATE"])
state = json.loads(path.read_text())
args = sys.argv[1:]
state["calls"].append(args)


def save():
    path.write_text(json.dumps(state))


def repository(reference):
    name = reference.split("@", 1)[0]
    if name.rfind(":") > name.rfind("/"):
        name = name[: name.rfind(":")]
    return name


def find(reference):
    for image in state["images"]:
        if reference == image["id"] or reference in image["tags"] + image["digests"]:
            return image
    return None


if args[:1] == ["info"]:
    print(state["root"])
elif args[:2] == ["image", "ls"]:
    if state.get("ls_fail"):
        save()
        print("Error response from daemon: unavailable", file=sys.stderr)
        raise SystemExit(1)
    for image in state["images"]:
        if any(repository(ref) == args[-1] for ref in image["tags"] + image["digests"]):
            print(image["id"])
elif args[:2] == ["image", "inspect"]:
    fmt = args[3]
    for reference in args[4:]:
        image = find(reference)
        if image is None:
            save()
            print(f"Error: No such image: {reference}", file=sys.stderr)
            raise SystemExit(1)
        if fmt == "{{.Id}}":
            print(image["id"])
        else:
            print("\t".join([
                image["id"], image["created"], str(image["size"]),
                json.dumps(image["tags"]), json.dumps(image["digests"]),
            ]))
elif args[:2] == ["container", "ls"]:
    for container_id in state["containers"]:
        print(container_id)
elif args[:2] == ["container", "inspect"]:
    for container_id in args[4:]:
        print(state["containers"][container_id])
elif args[:2] == ["image", "rm"]:
    save()
    time.sleep(state.get("rm_sleep", 0))
    image_id = args[2]
    if image_id in state.get("rm_fail", []):
        print(f"Error response from daemon: conflict: unable to delete {image_id[7:19]}",
              file=sys.stderr)
        raise SystemExit(1)
    state = json.loads(path.read_text())
    state["images"] = [image for image in state["images"] if image["id"] != image_id]
    print(f"Deleted: {image_id}")
elif args[:2] == ["builder", "prune"]:
    save()
    time.sleep(state.get("builder_sleep", 0))
    if state.get("builder_fail"):
        print("Error response from daemon: builder busy", file=sys.stderr)
        raise SystemExit(1)
    print("ID\tRECLAIMABLE\tSIZE\tLAST ACCESSED")
    print("Total:\t7.61GB")
else:
    save()
    raise SystemExit(f"unexpected docker call: {args}")
save()
"""


def image_id(number: int) -> str:
    return f"sha256:{number:064x}"


def renderer_image(number: int, day: int, size: int = 400 * MIB) -> dict[str, Any]:
    digest = f"{RENDERER}@sha256:{number + 1000:064x}"
    return {
        "id": image_id(number),
        "created": f"2026-11-{day:02d}T10:00:00.123456789Z",
        "size": size,
        "tags": [],
        "digests": [digest],
    }


def digest_ref(number: int) -> str:
    return f"{RENDERER}@sha256:{number + 1000:064x}"


class FakeDocker:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        executable = self.bin / "docker"
        executable.write_text(FAKE_DOCKER)
        executable.chmod(0o755)
        self.state_path = tmp_path / "docker-state.json"
        self.root = tmp_path / "docker-root"
        self.root.mkdir()
        self.state: dict[str, Any] = {
            "root": str(self.root),
            "images": [],
            "containers": {},
            "calls": [],
        }
        monkeypatch.setenv("FAKE_DOCKER_STATE", str(self.state_path))
        monkeypatch.setenv("PATH", f"{self.bin}{os.pathsep}{os.environ['PATH']}")

    def write(self) -> None:
        self.state_path.write_text(json.dumps(self.state))

    def read(self) -> dict[str, Any]:
        return json.loads(self.state_path.read_text())

    def removed(self) -> list[str]:
        return [call[2] for call in self.read()["calls"] if call[:2] == ["image", "rm"]]

    def remaining(self) -> set[str]:
        return {image["id"] for image in self.read()["images"]}

    def builder_pruned(self) -> bool:
        return ["builder", "prune", "--all", "--force"] in self.read()["calls"]


@pytest.fixture
def docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeDocker:
    return FakeDocker(tmp_path, monkeypatch)


def release_env(tmp_path: Path, reference: str | None) -> Path:
    path = tmp_path / "previous" / "release.env"
    path.parent.mkdir()
    lines = ["RENDERER_RELEASE_DIR=/x", "SOURCE_COMMIT=" + "a" * 40]
    if reference is not None:
        lines.insert(0, f"RENDERER_IMAGE_REF={reference}")
    path.write_text("\n".join(lines) + "\n")
    return path


def run(argv: list[str], capsys: pytest.CaptureFixture[str]) -> list[str]:
    assert prune.main(argv) == 0
    return capsys.readouterr().out.splitlines()


def five_images(docker: FakeDocker) -> None:
    # Days are out of ID order so removal order follows creation time.
    docker.state["images"] = [
        renderer_image(1, 3),
        renderer_image(2, 1),
        renderer_image(3, 2),
        renderer_image(4, 5),
        renderer_image(5, 4),
    ]
    docker.write()


def test_keeps_current_and_recorded_previous_and_removes_the_rest_oldest_first(
    docker: FakeDocker, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    five_images(docker)
    previous = release_env(tmp_path, digest_ref(1))
    lines = run(["--current-image", digest_ref(4), "--previous-release-env", str(previous)], capsys)
    assert docker.removed() == [image_id(2), image_id(3), image_id(5)]
    assert docker.remaining() == {image_id(1), image_id(4)}
    assert docker.builder_pruned()
    assert all(line.startswith("renderer image prune: ") for line in lines)
    assert f"renderer image prune: keeping current image {image_id(4)}" in lines
    assert (
        f"renderer image prune: keeping previous image {image_id(1)} "
        "recorded by the previous release"
    ) in lines
    assert "renderer image prune: 3 of 5 renderer images are unused and will be removed" in lines
    assert (
        f"renderer image prune: removed {image_id(2)} {digest_ref(2)} "
        "created 2026-11-01T10:00:00Z, image size incl. shared layers 400.0 MiB"
    ) in lines
    assert "renderer image prune: removed 3 images, 1.2 GiB image size incl. shared layers" in lines
    assert "renderer image prune: build cache pruned: Total: 7.61GB" in lines
    assert lines[0].endswith(f"free on {docker.root} before cleanup")
    assert lines[-1].startswith("renderer image prune: ")
    assert f"free on {docker.root} after cleanup, " in lines[-1]
    assert lines[-1].endswith(" freed")
    assert not any("warning" in line for line in lines)


def test_digest_only_images_keep_the_digest_recorded_previous_release(
    docker: FakeDocker, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # node-04 shape: images pulled by digest carry no tag at all.
    docker.state["images"] = [renderer_image(n, day) for n, day in ((1, 1), (2, 2), (3, 3), (4, 4))]
    docker.state["images"][1]["digests"].append(f"{RENDERER}@sha256:{'e' * 64}")
    docker.write()
    assert all(image["tags"] == [] for image in docker.state["images"])
    previous = release_env(tmp_path, digest_ref(2))
    lines = run(["--current-image", digest_ref(4), "--previous-release-env", str(previous)], capsys)
    assert docker.remaining() == {image_id(2), image_id(4)}
    assert docker.removed() == [image_id(1), image_id(3)]
    assert (
        f"renderer image prune: keeping previous image {image_id(2)} "
        "recorded by the previous release"
    ) in lines
    assert any(
        line.startswith(f"renderer image prune: removed {image_id(1)} {digest_ref(1)} created ")
        for line in lines
    )


@pytest.mark.parametrize(
    "record",
    [
        pytest.param(None, id="no-reference-in-record"),
        pytest.param(digest_ref(99), id="recorded-image-absent"),
        pytest.param(digest_ref(4), id="record-names-current"),
        pytest.param("ghcr.io/other/image@sha256:" + "f" * 64, id="other-repository"),
    ],
)
def test_falls_back_to_newest_other_image_when_the_record_is_unusable(
    docker: FakeDocker, tmp_path: Path, capsys: pytest.CaptureFixture[str], record: str | None
) -> None:
    five_images(docker)
    previous = release_env(tmp_path, record)
    lines = run(["--current-image", digest_ref(4), "--previous-release-env", str(previous)], capsys)
    assert docker.remaining() == {image_id(4), image_id(5)}
    assert (
        f"renderer image prune: keeping previous image {image_id(5)}, the newest other "
        "renderer image (no usable previous release record)"
    ) in lines


@pytest.mark.parametrize("argument", [[], ["--previous-release-env", "/nonexistent/release.env"]])
def test_missing_previous_record_falls_back_to_creation_time(
    docker: FakeDocker, capsys: pytest.CaptureFixture[str], argument: list[str]
) -> None:
    five_images(docker)
    run(["--current-image", digest_ref(4), *argument], capsys)
    assert docker.remaining() == {image_id(4), image_id(5)}
    assert docker.removed() == [image_id(2), image_id(3), image_id(1)]


def test_single_image_removes_nothing(
    docker: FakeDocker, capsys: pytest.CaptureFixture[str]
) -> None:
    docker.state["images"] = [renderer_image(4, 5)]
    docker.write()
    lines = run(["--current-image", digest_ref(4)], capsys)
    assert docker.removed() == []
    assert "renderer image prune: no previous image to keep" in lines
    assert docker.builder_pruned()


def test_non_renderer_shared_and_container_images_are_left_alone(
    docker: FakeDocker, capsys: pytest.CaptureFixture[str]
) -> None:
    shared = renderer_image(6, 1)
    shared["tags"] = ["jobseek-python-chromium-density:1"]
    docker.state["images"] = [
        renderer_image(1, 2),
        renderer_image(2, 3),
        renderer_image(3, 4),
        renderer_image(4, 5),
        shared,
        {
            "id": image_id(7),
            "created": "2026-10-01T00:00:00Z",
            "size": 1300 * MIB,
            "tags": ["golang:1.24.6-bookworm"],
            "digests": [],
        },
    ]
    docker.state["containers"] = {"c" * 64: image_id(2)}
    docker.write()
    lines = run(["--current-image", digest_ref(4)], capsys)
    assert docker.removed() == [image_id(1)]
    assert docker.remaining() == {image_id(n) for n in (2, 3, 4, 6, 7)}
    assert f"renderer image prune: keeping {image_id(2)}: used by a container" in lines
    assert (
        f"renderer image prune: keeping {image_id(6)}: also referenced outside {RENDERER}"
    ) in lines
    assert not any(image_id(7) in line for line in lines)
    calls = docker.read()["calls"]
    assert all(call[:2] != ["image", "rm"] or call[2] == image_id(1) for call in calls)
    assert {tuple(call[:2]) for call in calls} <= {
        ("info", "--format"),
        ("image", "ls"),
        ("image", "inspect"),
        ("image", "rm"),
        ("container", "ls"),
        ("container", "inspect"),
        ("builder", "prune"),
    }


def test_current_image_outside_renderer_repository_removes_nothing(
    docker: FakeDocker, capsys: pytest.CaptureFixture[str]
) -> None:
    five_images(docker)
    lines = run(["--current-image", "golang:1.24.6-bookworm"], capsys)
    assert docker.removed() == []
    assert (
        "renderer image prune: warning: image removal stopped: "
        "current image is not a renderer image"
    ) in lines
    assert docker.builder_pruned()


def test_removal_failure_is_logged_and_not_fatal(
    docker: FakeDocker, capsys: pytest.CaptureFixture[str]
) -> None:
    five_images(docker)
    docker.state["rm_fail"] = [image_id(3)]
    docker.write()
    lines = run(["--current-image", digest_ref(4)], capsys)
    assert docker.removed() == [image_id(2), image_id(3), image_id(1)]
    assert docker.remaining() == {image_id(3), image_id(4), image_id(5)}
    assert any(
        line.startswith(f"renderer image prune: warning: kept {image_id(3)}: ")
        and "conflict" in line
        for line in lines
    )
    assert (
        "renderer image prune: removed 2 images, 800.0 MiB image size incl. shared layers" in lines
    )
    assert docker.builder_pruned()


def test_docker_failure_and_build_cache_failure_exit_zero(
    docker: FakeDocker, capsys: pytest.CaptureFixture[str]
) -> None:
    five_images(docker)
    docker.state["ls_fail"] = True
    docker.state["builder_fail"] = True
    docker.write()
    lines = run(["--current-image", digest_ref(4)], capsys)
    assert docker.removed() == []
    assert any(
        line.startswith("renderer image prune: warning: image removal stopped: ") for line in lines
    )
    assert any(
        line.startswith("renderer image prune: warning: build cache prune stopped: ")
        and "builder busy" in line
        for line in lines
    )


def test_missing_docker_exits_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    lines = run(["--current-image", digest_ref(4)], capsys)
    assert any(
        "warning: image removal stopped: docker could not be started" in line for line in lines
    )
    assert any(
        "warning: build cache prune stopped: docker could not be started" in line for line in lines
    )


def test_unexpected_error_exits_zero(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken(*_args: object) -> None:
        raise ValueError("boom")

    monkeypatch.setattr(prune, "prune", broken)
    lines = run(["--current-image", digest_ref(4)], capsys)
    assert lines == [
        "renderer image prune: warning: cleanup stopped: boom; the committed release is unaffected"
    ]


def test_image_budget_bounds_removal_and_leaves_the_rest(
    docker: FakeDocker, capsys: pytest.CaptureFixture[str]
) -> None:
    five_images(docker)
    docker.state["rm_sleep"] = 30
    docker.write()
    started = time.monotonic()
    lines = run(
        [
            "--current-image",
            digest_ref(4),
            "--image-budget-seconds",
            "2",
            "--cache-budget-seconds",
            "5",
        ],
        capsys,
    )
    assert time.monotonic() - started < 10
    assert docker.remaining() == {image_id(n) for n in range(1, 6)}
    assert (
        "renderer image prune: warning: time budget exhausted; 3 images are left for the "
        "next deploy"
    ) in lines
    assert "renderer image prune: removed 0 images, 0 B image size incl. shared layers" in lines
    assert docker.builder_pruned()
    assert "renderer image prune: build cache pruned: Total: 7.61GB" in lines


def test_cache_budget_bounds_build_cache_prune(
    docker: FakeDocker, capsys: pytest.CaptureFixture[str]
) -> None:
    five_images(docker)
    docker.state["builder_sleep"] = 30
    docker.write()
    started = time.monotonic()
    lines = run(["--current-image", digest_ref(4), "--cache-budget-seconds", "1"], capsys)
    assert time.monotonic() - started < 10
    assert docker.remaining() == {image_id(4), image_id(5)}
    assert (
        "renderer image prune: warning: build cache prune stopped: "
        "time budget exhausted during docker builder"
    ) in lines


def test_default_budgets_fit_inside_the_installer_bound() -> None:
    install = (DEPLOY / "install-host.sh").read_text(encoding="utf-8")
    assert "timeout --signal=TERM --kill-after=10s 330s" in install
    assert prune.DEFAULT_IMAGE_BUDGET_SECONDS + prune.DEFAULT_CACHE_BUDGET_SECONDS < 330


def test_installer_prunes_only_after_commit_and_never_fails_on_it() -> None:
    install = (DEPLOY / "install-host.sh").read_text(encoding="utf-8")
    disarm = install.index("rollback_armed=0\n")
    commit = install.index('echo "dormant renderer release committed: $RELEASE_ID"')
    call = install.index('python3 "$STAGE/prune-images.py"')
    assert disarm < commit < call
    assert install.rindex("rollback_armed=") == disarm
    after = install[call:]
    assert after.startswith('python3 "$STAGE/prune-images.py" "${prune_arguments[@]}" ||\n')
    assert after.splitlines()[1].strip().startswith('echo "renderer image prune: warning: ')
    assert len(after.splitlines()) == 2
    assert '--previous-release-env "$previous_generation/release.env"' in install
    assert '--current-image "$IMAGE_REF"' in install


def test_prune_script_is_shipped_and_staged() -> None:
    deploy_remote = (DEPLOY / "deploy-remote.sh").read_text(encoding="utf-8")
    install = (DEPLOY / "install-host.sh").read_text(encoding="utf-8")
    smoke = (DEPLOY / "ci-smoke.sh").read_text(encoding="utf-8")
    artifact_loop = next(line for line in deploy_remote.splitlines() if "for artifact in" in line)
    required_loop = next(line for line in install.splitlines() if "for relative in" in line)
    staging_loop = next(
        line for line in smoke.splitlines() if "for artifact in compose.yml" in line
    )
    for loop in (artifact_loop, required_loop, staging_loop):
        assert " prune-images.py " in loop
    assert "phase renderer-image-prune-result" in smoke
