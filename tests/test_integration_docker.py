"""Docker-backed integration test: skipped where Docker is not available.

Builds a minimal image carrying the contract discovery labels whose
``/usr/local/bin/agentctl`` is a stub script answering the contract
``status`` poll, plus a stopped-container Offline Read against a real
daemon. Legacy telemetry and Attempt-log reads are retired (ADR 0018),
so this suite covers only the contract online poll and the Offline Read.
"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

from agent_dashboard.collector import (
    GOOD,
    classify_contract_status,
    classify_offline_status,
)
from agent_dashboard.gateway import (
    BACKEND_LABEL,
    CONTRACT_LABEL,
    EXEC_USER_LABEL,
    INSTANCE_LABEL,
    DockerGateway,
)


def docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        proc = subprocess.run(
            ["docker", "info"], capture_output=True, timeout=15, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


docker = pytest.mark.skipif(
    not docker_available(), reason="docker CLI/daemon not available"
)

NOW = 1000.0


def _run(*argv: str, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=180, **kwargs)


CONTRACT_AGENTCTL_STUB = """\
#!/bin/sh
# Stub contract agentctl: proves the gateway's contract exec runs as the
# labelled user without a TTY (both facts on stderr), then answers the
# status poll with a recorded producer envelope on stdout.
echo "user=$(id -un)" >&2
if [ -t 0 ]; then echo "tty=yes" >&2; else echo "tty=no" >&2; fi
cat /snapshot.json
"""

CONTRACT_DOCKERFILE = """\
FROM busybox:stable
COPY agentctl /usr/local/bin/agentctl
COPY snapshot.json /snapshot.json
RUN chmod +x /usr/local/bin/agentctl && adduser -D contractor
CMD ["sh", "-c", "while true; do sleep 3600; done"]
"""


@docker
def test_contract_status_against_real_docker(tmp_path: Path):
    """A contract ``status`` poll against a stub agentctl on a real daemon.

    The container carries the contract discovery labels; discovery addresses
    it by its ``instance`` label and binds control by name. The exec
    proves it ran as the labelled user (not a hardcoded one) with
    no TTY, and the stdout classifies to a good snapshot.
    """
    from agent_operator_contract import documents

    tag = f"agent-dashboard-contract:{uuid.uuid4().hex[:12]}"
    name = f"e2e-contract-{uuid.uuid4().hex[:8]}"
    instance = f"e2e-c-{uuid.uuid4().hex[:8]}"
    try:
        (tmp_path / "agentctl").write_text(CONTRACT_AGENTCTL_STUB)
        (tmp_path / "snapshot.json").write_text(
            documents.load_fixture("status-idle")["stdout"]
        )
        (tmp_path / "Dockerfile").write_text(CONTRACT_DOCKERFILE)
        build = _run("docker", "build", "-q", "-t", tag, str(tmp_path))
        assert build.returncode == 0, build.stderr

        started = _run(
            "docker",
            "run",
            "-d",
            "--name",
            name,
            "--label",
            f"{CONTRACT_LABEL}=1",
            "--label",
            f"{INSTANCE_LABEL}={instance}",
            "--label",
            f"{EXEC_USER_LABEL}=contractor",
            "--label",
            f"{BACKEND_LABEL}=coding-agent",
            tag,
        )
        assert started.returncode == 0, started.stderr

        import time

        deadline = time.time() + 30
        container_id = None
        found = None
        while time.time() < deadline:
            discovered = asyncio.run(DockerGateway(timeout=10.0).list_instances())
            matches = [inst for inst in discovered if inst.container_id and inst.name == instance]
            if matches:
                (found,) = matches
                container_id = found.container_id
                break
            time.sleep(1)
        assert container_id is not None
        assert found.path == "contract"
        assert found.instance == instance
        assert found.exec_user == "contractor"
        assert found.backend == "coding-agent"

        gateway = DockerGateway(timeout=10.0)
        exec_result = asyncio.run(
            gateway.contract_status(container_id, found.exec_user)
        )
        assert exec_result.returncode == 0
        assert "user=contractor" in exec_result.stderr.decode()
        assert "tty=no" in exec_result.stderr.decode()

        outcome, snapshot = classify_contract_status(
            exec_result.stdout, exec_result.returncode, now=NOW
        )
        assert outcome.kind == GOOD
        assert snapshot is not None
        assert snapshot["instance"]["state"] == "idle"
    finally:
        _run("docker", "rm", "-f", name)
        _run("docker", "rmi", "-f", tag)


OFFLINE_AGENTCTL_STUB = """\
#!/bin/sh
# Stub agentctl for the Offline Read integration test: diagnostics on stderr
# (the invoking user, the visible network interfaces, the mounted volume
# content and whether the mount is writable), then the canned snapshot on
# stdout like a real offline helper.
echo "user=$(id -un)" >&2
echo "net=$(ls /sys/class/net | tr '\\n' ',' )" >&2
echo "content=$(cat /data/greeting.txt 2>&1)" >&2
if touch /data/write-probe 2>/dev/null; then
  echo "writable=yes" >&2
else
  echo "writable=no" >&2
fi
cat /snapshot.json
"""

OFFLINE_DOCKERFILE = """\
FROM busybox:stable
COPY agentctl /usr/local/bin/agentctl
COPY snapshot.json /snapshot.json
RUN chmod +x /usr/local/bin/agentctl && adduser -D contractor
CMD ["sh", "-c", "while true; do sleep 3600; done"]
"""


@docker
def test_offline_read_against_real_docker(tmp_path: Path):
    """A stopped contract container is read without ever starting it.

    A named volume holding one file is mounted into a created (never
    started) contract container; the dashboard re-inspects the container and
    runs its image as a throwaway helper with no network, the volume mounted
    read-only and the instance's exec user. The helper sees the volume
    content, cannot write to it, sees only ``lo`` and runs as the exec user,
    and its stdout classifies to a good snapshot.
    """
    tag = f"agent-dashboard-offline:{uuid.uuid4().hex[:12]}"
    name = f"e2e-offline-{uuid.uuid4().hex[:8]}"
    instance = f"e2e-o-{uuid.uuid4().hex[:8]}"
    volume = f"e2e-offline-vol-{uuid.uuid4().hex[:8]}"
    try:
        from agent_operator_contract import documents

        (tmp_path / "agentctl").write_text(OFFLINE_AGENTCTL_STUB)
        (tmp_path / "snapshot.json").write_text(
            documents.load_fixture("offline-status-halted")["stdout"]
        )
        (tmp_path / "Dockerfile").write_text(OFFLINE_DOCKERFILE)
        build = _run("docker", "build", "-q", "-t", tag, str(tmp_path))
        assert build.returncode == 0, build.stderr

        created_vol = _run("docker", "volume", "create", volume)
        assert created_vol.returncode == 0, created_vol.stderr
        seeded = _run(
            "docker",
            "run",
            "--rm",
            "-v",
            f"{volume}:/data",
            tag,
            "sh",
            "-c",
            "echo hello-offline > /data/greeting.txt",
        )
        assert seeded.returncode == 0, seeded.stderr

        created = _run(
            "docker",
            "create",
            "--name",
            name,
            "--label",
            f"{CONTRACT_LABEL}=1",
            "--label",
            f"{INSTANCE_LABEL}={instance}",
            "--label",
            f"{EXEC_USER_LABEL}=contractor",
            "--label",
            f"{BACKEND_LABEL}=coding-agent",
            "-v",
            f"{volume}:/data",
            tag,
        )
        assert created.returncode == 0, created.stderr

        import time

        deadline = time.time() + 30
        container_id = None
        found = None
        while time.time() < deadline:
            discovered = asyncio.run(DockerGateway(timeout=10.0).list_instances())
            matches = [inst for inst in discovered if inst.name == instance]
            if matches:
                (found,) = matches
                container_id = found.container_id
                break
            time.sleep(1)
        assert container_id is not None
        assert found.path == "contract"
        assert found.exec_user == "contractor"

        gateway = DockerGateway(timeout=10.0)
        info = asyncio.run(gateway.inspect_offline(container_id))
        assert info.running is False
        assert info.image.startswith("sha256:")
        assert [(m.source, m.destination) for m in info.mounts] == [
            (volume, "/data")
        ]

        exec_result = asyncio.run(
            gateway.offline_status(info.image, info.mounts, found.exec_user)
        )
        assert exec_result.returncode == 0
        stderr = exec_result.stderr.decode()
        assert "user=contractor" in stderr
        assert "content=hello-offline" in stderr
        assert "writable=no" in stderr
        assert "net=" in stderr
        assert "lo" in stderr
        assert "eth0" not in stderr

        outcome, snapshot = classify_offline_status(
            exec_result.stdout, exec_result.returncode, now=NOW
        )
        assert outcome.kind == GOOD
        assert snapshot is not None
        assert snapshot["instance"]["state"] == "stopped"
    finally:
        _run("docker", "rm", "-f", name)
        _run("docker", "rmi", "-f", tag)
        _run("docker", "volume", "rm", "-f", volume)
