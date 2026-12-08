"""Integration test for the chart's ``fix-pool-password-perms`` init container.

Renders the init container with ``helm template`` and runs its script in
docker under the same user and capabilities the chart sets (root, ``drop:
[ALL]`` plus ``CHOWN``/``FOWNER``, read-only root filesystem, no privilege
escalation), against a volume that stands in for the pod's ``emptyDir``.

Encodes the failure this layer exists to catch: after a node reboot the
kubelet recreates the pod sandbox under the same pod UID, the disk-backed
``emptyDir`` keeps the ``POOL`` file the first run left (owned by the
service uid, mode 0600), and the init container runs again. Root without
``CAP_DAC_OVERRIDE`` cannot open that file for writing, so a plain ``cp``
over it fails with "Permission denied" and the pod never starts.

Gated on ``CHART_INIT_INTEGRATION=1`` (needs docker and helm) so plain
``pixi run test`` stays docker-free; CI runs it in the ``helm-lint`` job.
"""

from __future__ import annotations

import os
import subprocess
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import yaml

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.skipif(
    os.environ.get("CHART_INIT_INTEGRATION") != "1",
    reason="requires docker and helm; set CHART_INIT_INTEGRATION=1 to run",
)

_CHART = Path(__file__).resolve().parents[2] / "charts" / "condor-token-service"
# The service image's own base (see Containerfile): the init script only
# needs its sh, cp, chown and chmod, and the service image is private.
_IMAGE = "debian:bookworm-slim"
_INIT_NAME = "fix-pool-password-perms"
_SERVICE_UID = 1000
_SERVICE_GID = 1000
_POOL_KEY = "not-a-real-pool-key\n"


def _run(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(args), capture_output=True, text=True, check=check)


@pytest.fixture(scope="module")
def init_container() -> dict[str, Any]:
    rendered = _run("helm", "template", "condor-token-service", str(_CHART)).stdout
    for doc in yaml.safe_load_all(rendered):
        if doc and doc.get("kind") == "Deployment":
            for container in doc["spec"]["template"]["spec"]["initContainers"]:
                if container["name"] == _INIT_NAME:
                    return dict(container)
    pytest.fail(f"no {_INIT_NAME} init container in the rendered chart")


@pytest.fixture
def secret_dir(tmp_path: Path) -> Path:
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "POOL").write_text(_POOL_KEY)
    return secret


@pytest.fixture
def empty_dir() -> Iterator[str]:
    """A docker volume standing in for the pod's emptyDir (mode 0777)."""
    name = f"cts-init-{uuid.uuid4().hex[:12]}"
    _run("docker", "volume", "create", name)
    _run("docker", "run", "--rm", "-v", f"{name}:/v", _IMAGE, "chmod", "0777", "/v")
    yield name
    _run("docker", "volume", "rm", "-f", name, check=False)


def _run_init(
    container: dict[str, Any], secret_dir: Path, volume: str
) -> subprocess.CompletedProcess[str]:
    """Run the rendered init container's command as the kubelet would."""
    sc = container["securityContext"]
    caps = sc["capabilities"]
    assert caps["drop"] == ["ALL"]
    docker_args = [
        "docker",
        "run",
        "--rm",
        "--user",
        f"{sc['runAsUser']}:{sc['runAsGroup']}",
        "--cap-drop",
        "ALL",
        *[arg for cap in caps.get("add", []) for arg in ("--cap-add", cap)],
        "--security-opt",
        "no-new-privileges",
    ]
    if sc.get("readOnlyRootFilesystem"):
        docker_args.append("--read-only")
    for mount in container["volumeMounts"]:
        source = str(secret_dir) if "secret" in mount["name"] else volume
        suffix = ":ro" if mount.get("readOnly") else ""
        docker_args += ["-v", f"{source}:{mount['mountPath']}{suffix}"]
    command = [*container["command"], *container["args"]]
    return _run(
        *docker_args, "--entrypoint", command[0], _IMAGE, *command[1:], check=False
    )


def _stat_pool(volume: str) -> str:
    return _run(
        "docker",
        "run",
        "--rm",
        "-v",
        f"{volume}:/v",
        _IMAGE,
        "stat",
        "-c",
        "%u:%g %a",
        "/v/POOL",
    ).stdout.strip()


class TestPoolPasswordInitContainer:
    def test_first_run_installs_key_with_service_ownership(
        self, init_container: dict[str, Any], secret_dir: Path, empty_dir: str
    ) -> None:
        result = _run_init(init_container, secret_dir, empty_dir)
        assert result.returncode == 0, result.stderr
        assert _stat_pool(empty_dir) == f"{_SERVICE_UID}:{_SERVICE_GID} 600"

    def test_rerun_on_surviving_empty_dir_succeeds(
        self, init_container: dict[str, Any], secret_dir: Path, empty_dir: str
    ) -> None:
        """A node reboot reruns the init container over its own earlier output."""
        first = _run_init(init_container, secret_dir, empty_dir)
        assert first.returncode == 0, first.stderr

        second = _run_init(init_container, secret_dir, empty_dir)
        assert second.returncode == 0, second.stderr
        assert _stat_pool(empty_dir) == f"{_SERVICE_UID}:{_SERVICE_GID} 600"
