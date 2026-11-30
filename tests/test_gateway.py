"""The gateway is the only code that builds Docker argv; pin every argv."""

import asyncio

import pytest

from agent_dashboard import gateway
from agent_dashboard.gateway import (
    AGENT_ROLE_LABEL,
    CONTRACT_LABEL,
    CONTRACT_PATH,
    UNSUPPORTED_NO_CONTRACT_LABEL,
    ControlTimeoutError,
    DiscoveryTimeoutError,
    DockerGateway,
    DockerNotAvailableError,
    GatewayError,
    ManagedInstance,
    OfflineMount,
    argv_contract_attempts_export,
    argv_contract_attempts_export_members,
    argv_contract_attempts_list,
    argv_contract_attempts_show,
    argv_contract_command,
    argv_contract_exec,
    argv_contract_mutation,
    argv_inspect_offline,
    argv_list_instances,
    argv_offline_attempts_export,
    argv_offline_attempts_list,
    argv_offline_attempts_show,
    argv_offline_cleanup,
    argv_offline_status,
    parse_ps_output,
)

EXPECTED_ROLE_ARGV = [
    "docker",
    "ps",
    "-a",
    "--filter",
    f"label={AGENT_ROLE_LABEL}",
    "--format",
    gateway.PS_FORMAT,
]

EXPECTED_CONTRACT_ARGV = [
    "docker",
    "ps",
    "-a",
    "--filter",
    f"label={CONTRACT_LABEL}",
    "--format",
    gateway.PS_FORMAT,
]

EXPECTED_DISCOVERY_ARGVS = [EXPECTED_ROLE_ARGV, EXPECTED_CONTRACT_ARGV]


def _ps_row(
    container_id: str,
    name: str,
    state: str,
    oneoff: str = "",
    contract: str = "",
    instance: str = "",
    exec_user: str = "",
    backend: str = "",
    marker: str = "",
) -> str:
    """One 9-column discovery row for the pinned ``PS_FORMAT`` layout."""
    return "\t".join(
        [
            container_id,
            name,
            state,
            oneoff,
            contract,
            instance,
            exec_user,
            backend,
            marker,
        ]
    )


def test_agent_role_label():
    assert AGENT_ROLE_LABEL == "io.github.lbacik.simple-coding-agent.role=agent"


def test_list_instances_argv_pinned():
    assert argv_list_instances() == EXPECTED_DISCOVERY_ARGVS


def test_gateway_argv_matches_module_function():
    assert (
        DockerGateway(timeout=5.0).argv()
        == argv_list_instances()
        == EXPECTED_DISCOVERY_ARGVS
    )


def test_discovery_argvs_carry_exactly_one_label_filter():
    argvs = argv_list_instances()
    assert len(argvs) == 2
    labels = []
    for argv in argvs:
        filters = [a for a in argv if a.startswith("label=")]
        assert len(filters) == 1, argv
        assert argv.count("--filter") == 1, argv
        labels.append(filters[0])
    assert sorted(labels) == sorted(
        [f"label={AGENT_ROLE_LABEL}", f"label={CONTRACT_LABEL}"]
    )
    for argv in argvs:
        assert not (
            f"label={AGENT_ROLE_LABEL}" in argv
            and f"label={CONTRACT_LABEL}" in argv
        ), argv


def test_every_argv_producer_is_pinned():
    """Every public argv builder on the gateway must be enumerated here."""
    producers = {
        "argv_list_instances": argv_list_instances(),
        "argv_contract_exec": argv_contract_exec("abc123", ["status"]),
        "argv_contract_mutation": argv_contract_mutation(
            "stop",
            "dash-0123456789abcdef",
            "a/b",
        ),
        "argv_contract_command": argv_contract_command(
            "dash-0123456789abcdef"
        ),
        "argv_contract_attempts_list": argv_contract_attempts_list(100, None),
        "argv_contract_attempts_show": argv_contract_attempts_show("plain-1"),
        "argv_contract_attempts_export": argv_contract_attempts_export(
            "plain-1", "events.jsonl"
        ),
        "argv_contract_attempts_export_members": argv_contract_attempts_export_members(
            "plain-1", ["events.jsonl", "0002_tool_call.json"]
        ),
        "argv_inspect_offline": argv_inspect_offline("abc123"),
        "argv_offline_status": argv_offline_status(
            "sha256:" + "ab" * 32,
            (OfflineMount("data-vol", "/data"),),
            "agent",
            "offline-helper-01",
        ),
        "argv_offline_attempts_list": argv_offline_attempts_list(
            "sha256:" + "ab" * 32,
            (OfflineMount("data-vol", "/data"),),
            "agent",
            "offline-helper-01",
        ),
        "argv_offline_attempts_show": argv_offline_attempts_show(
            "sha256:" + "ab" * 32,
            (OfflineMount("data-vol", "/data"),),
            "agent",
            "offline-helper-01",
            "plain-1",
        ),
        "argv_offline_attempts_export": argv_offline_attempts_export(
            "sha256:" + "ab" * 32,
            (OfflineMount("data-vol", "/data"),),
            "agent",
            "offline-helper-01",
            "plain-1",
            "events.jsonl",
        ),
        "argv_offline_cleanup": argv_offline_cleanup("offline-helper-01"),
    }
    assert set(producers) == {
        "argv_list_instances",
        "argv_contract_exec",
        "argv_contract_mutation",
        "argv_contract_command",
        "argv_contract_attempts_list",
        "argv_contract_attempts_show",
        "argv_contract_attempts_export",
        "argv_contract_attempts_export_members",
        "argv_inspect_offline",
        "argv_offline_status",
        "argv_offline_attempts_list",
        "argv_offline_attempts_show",
        "argv_offline_attempts_export",
        "argv_offline_cleanup",
    }
    assert producers["argv_contract_mutation"] == [
        "stop",
        "--request-id",
        "dash-0123456789abcdef",
        "--expect-repo",
        "a/b",
    ]
    assert producers["argv_contract_command"] == [
        "command",
        "dash-0123456789abcdef",
    ]
    assert producers["argv_contract_attempts_list"] == [
        "attempts",
        "list",
        "--limit",
        "100",
    ]
    assert producers["argv_contract_attempts_show"] == [
        "attempts",
        "show",
        "plain-1",
    ]
    assert producers["argv_contract_attempts_export"] == [
        "attempts",
        "export",
        "plain-1",
        "--path",
        "events.jsonl",
    ]
    assert producers["argv_contract_attempts_export_members"] == [
        "attempts",
        "export",
        "plain-1",
        "--path",
        "events.jsonl",
        "--path",
        "0002_tool_call.json",
    ]
    discovery = producers["argv_list_instances"]
    assert discovery == EXPECTED_DISCOVERY_ARGVS
    for argv in discovery:
        assert argv == EXPECTED_ROLE_ARGV or argv == EXPECTED_CONTRACT_ARGV
        assert argv[0] == "docker"
        assert argv.count("--filter") == 1
    for name, argv in producers.items():
        if name == "argv_list_instances":
            continue
        assert isinstance(argv, list)
        assert all(isinstance(part, str) for part in argv)
        if name in (
            "argv_contract_mutation",
            "argv_contract_command",
            "argv_contract_attempts_list",
            "argv_contract_attempts_show",
            "argv_contract_attempts_export",
            "argv_contract_attempts_export_members",
        ):
            # Agentctl-level argv: the gateway wraps it in the pinned
            # ``docker exec`` via ``argv_contract_exec`` (see the
            # ``contract_attempts_list`` tests in test_contract_history
            # and the ``attempts show``/``export`` tests in
            # test_contract_attempt).
            continue
        assert argv[0] == "docker"


def test_no_shell_in_gateway_source():
    import pathlib

    source = pathlib.Path(gateway.__file__).read_text()
    assert "shell=True" not in source
    assert "os.system" not in source
    assert "subprocess.run" not in source or "shell" not in source


def test_parse_ps_output_states_and_fields():
    output = "\n".join(
        [
            _ps_row("abc123", "worker-1", "running"),
            _ps_row("def456", "worker-2", "exited"),
        ]
    )
    rows = parse_ps_output(output)
    assert [(r.name, r.state, r.container_id) for r in rows] == [
        ("worker-1", "running", "abc123"),
        ("worker-2", "not running", "def456"),
    ]


def test_parse_ps_output_drops_oneoff_and_blank_or_malformed():
    output = "\n".join(
        [
            _ps_row("aaa", "oneoff-run", "running", oneoff="True"),
            _ps_row("bbb", "worker-3", "running", oneoff="False"),
            _ps_row("ccc", "/worker-4", "exited"),
            "malformed-line",
            "",
        ]
    )
    rows = parse_ps_output(output)
    assert [r.name for r in rows] == ["worker-3", "worker-4"]
    assert all(r.state in ("running", "not running") for r in rows)


def test_state_mapping():
    assert ManagedInstance("a", "id", "running").state == "running"
    assert ManagedInstance("a", "id", "Running").state == "running"
    for raw in ("exited", "created", "paused", "dead", "removing", ""):
        assert ManagedInstance("a", "id", raw).state == "not running"


def test_gateway_rejects_bad_timeout():
    with pytest.raises(ValueError):
        DockerGateway(timeout=0)


class _FakeProcess:
    def __init__(self, returncode=0, stdout=b"", stderr=b""):
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr

    async def communicate(self):
        return self._stdout, self._stderr

    def kill(self):
        pass

    async def wait(self):
        return self.returncode


def _patch_create_subprocess(monkeypatch, process=None, *, exc=None):
    seen = {}

    async def fake_create(*argv, **kwargs):
        seen["argv"] = list(argv)
        seen["kwargs"] = kwargs
        if exc is not None:
            raise exc
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create)
    return seen


def test_list_instances_uses_pinned_argv(monkeypatch):
    row = _ps_row("abc", "worker-1", "running").encode() + b"\n"
    calls: list[list[str]] = []

    async def fake_create(*argv, **kwargs):
        calls.append(list(argv))
        assert "shell" not in kwargs
        return _FakeProcess(stdout=row if len(calls) == 1 else b"")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create)
    rows = asyncio.run(DockerGateway(timeout=5.0).list_instances())
    assert calls == EXPECTED_DISCOVERY_ARGVS
    assert [r.name for r in rows] == ["worker-1"]


def _contract_ps_row(
    container_id="bbb222",
    name="c-web-2",
    state="running",
    instance="web-2",
):
    return _ps_row(
        container_id,
        name,
        state,
        contract="1",
        instance=instance,
        exec_user="agent",
        backend="coding-agent",
    )


def _patch_discovery_queues(monkeypatch, results):
    """Stub ``create_subprocess_exec`` with one result per discovery call.

    Each entry is a ``_FakeProcess`` or an exception to raise. Returns the
    list of seen argvs.
    """
    calls: list[list[str]] = []
    queue = list(results)

    async def fake_create(*argv, **kwargs):
        calls.append(list(argv))
        item = queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create)
    return calls


def test_list_instances_merges_role_and_contract_rows(monkeypatch):
    both_id = "ccc333"
    both_row = _contract_ps_row(
        container_id=both_id, name="c-web-3", instance="web-3"
    )
    role_row = _ps_row("aaa111", "worker-legacy", "running")
    contract_row = _contract_ps_row()
    role_out = (role_row + "\n" + both_row + "\n").encode()
    contract_out = (contract_row + "\n" + both_row + "\n").encode()
    calls = _patch_discovery_queues(
        monkeypatch,
        [_FakeProcess(stdout=role_out), _FakeProcess(stdout=contract_out)],
    )
    rows = asyncio.run(DockerGateway(timeout=5.0).list_instances())
    assert calls == EXPECTED_DISCOVERY_ARGVS
    by_id = {r.container_id: r for r in rows}
    assert set(by_id) == {"aaa111", "bbb222", both_id}
    assert by_id["aaa111"].path == CONTRACT_PATH
    assert by_id["aaa111"].name == "worker-legacy"
    assert by_id["aaa111"].note == UNSUPPORTED_NO_CONTRACT_LABEL
    assert by_id["bbb222"].path == CONTRACT_PATH
    assert by_id["bbb222"].name == "web-2"
    assert by_id["bbb222"].note is None
    both = by_id[both_id]
    assert both.path == "contract"
    assert both.name == "web-3"
    assert both.duplicate is False


def test_list_instances_ignores_offline_marker_rows(monkeypatch):
    good = _ps_row("aaa111", "worker-1", "running")
    marked_legacy = _ps_row("ddd444", "helper-1", "running", marker="1")
    marked_contract = _ps_row(
        "eee555",
        "c-helper",
        "running",
        contract="1",
        instance="helper",
        exec_user="agent",
        backend="x",
        marker="1",
    )
    role_out = (good + "\n" + marked_legacy + "\n").encode()
    contract_out = (marked_contract + "\n").encode()
    _patch_discovery_queues(
        monkeypatch,
        [_FakeProcess(stdout=role_out), _FakeProcess(stdout=contract_out)],
    )
    rows = asyncio.run(DockerGateway(timeout=5.0).list_instances())
    assert [r.container_id for r in rows] == ["aaa111"]


def test_list_instances_second_call_failure_fails_whole(monkeypatch):
    role_out = (_ps_row("aaa111", "worker-1", "running") + "\n").encode()
    calls = _patch_discovery_queues(
        monkeypatch,
        [
            _FakeProcess(stdout=role_out),
            _FakeProcess(returncode=1, stderr=b"boom"),
        ],
    )
    with pytest.raises(GatewayError, match="boom"):
        asyncio.run(DockerGateway(timeout=5.0).list_instances())
    assert calls == EXPECTED_DISCOVERY_ARGVS


def test_list_instances_second_call_timeout_fails_whole(monkeypatch):
    role_out = (_ps_row("aaa111", "worker-1", "running") + "\n").encode()

    class HangingProcess(_FakeProcess):
        async def communicate(self):
            await asyncio.sleep(10)
            return b"", b""

    calls: list[list[str]] = []

    async def fake_create(*argv, **kwargs):
        calls.append(list(argv))
        if len(calls) == 1:
            return _FakeProcess(stdout=role_out)
        return HangingProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create)
    with pytest.raises(DiscoveryTimeoutError):
        asyncio.run(DockerGateway(timeout=0.05).list_instances())
    assert calls == EXPECTED_DISCOVERY_ARGVS


def test_list_instances_second_call_missing_cli_fails_whole(monkeypatch):
    role_out = (_ps_row("aaa111", "worker-1", "running") + "\n").encode()
    calls = _patch_discovery_queues(
        monkeypatch,
        [
            _FakeProcess(stdout=role_out),
            FileNotFoundError("no docker"),
        ],
    )
    with pytest.raises(DockerNotAvailableError):
        asyncio.run(DockerGateway(timeout=5.0).list_instances())
    assert calls == EXPECTED_DISCOVERY_ARGVS


def test_list_instances_missing_cli(monkeypatch):
    _patch_create_subprocess(monkeypatch, exc=FileNotFoundError("no docker"))
    with pytest.raises(DockerNotAvailableError):
        asyncio.run(DockerGateway(timeout=5.0).list_instances())


def test_list_instances_timeout(monkeypatch):
    class SlowProcess(_FakeProcess):
        async def communicate(self):
            await asyncio.sleep(10)
            return b"", b""

    async def fake_create(*argv, **kwargs):
        return SlowProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create)
    with pytest.raises(DiscoveryTimeoutError):
        asyncio.run(DockerGateway(timeout=0.05).list_instances())


def test_list_instances_nonzero_exit(monkeypatch):
    proc = _FakeProcess(returncode=1, stderr=b"boom")
    _patch_create_subprocess(monkeypatch, proc)
    with pytest.raises(GatewayError, match="boom"):
        asyncio.run(DockerGateway(timeout=5.0).list_instances())


def test_list_instances_permission_denied(monkeypatch):
    proc = _FakeProcess(
        returncode=1, stderr=b"permission denied while trying to connect"
    )
    _patch_create_subprocess(monkeypatch, proc)
    with pytest.raises(GatewayError, match="permission denied"):
        asyncio.run(DockerGateway(timeout=5.0).list_instances())


EXPECTED_CONTRACT_STATUS_ARGV = [
    "docker",
    "exec",
    "--user",
    "agent",
    "abc123",
    gateway.AGENTCTL_PATH,
    "--contract",
    "1",
    "status",
]


def test_contract_status_argv_pinned():
    assert (
        argv_contract_exec("abc123", ["status"]) == EXPECTED_CONTRACT_STATUS_ARGV
    )


def test_contract_exec_argv_has_no_tty_or_stdin_flags():
    argv = argv_contract_exec("abc123", ["status"])
    assert "-t" not in argv
    assert "-i" not in argv
    assert "--tty" not in argv
    assert "--interactive" not in argv


def test_contract_status_targets_container_id_not_name(monkeypatch):
    proc = _FakeProcess(stdout=b"{}", returncode=0)
    seen = _patch_create_subprocess(monkeypatch, proc)
    result = asyncio.run(
        DockerGateway(timeout=5.0).contract_status("abc123", "agent")
    )
    assert seen["argv"] == EXPECTED_CONTRACT_STATUS_ARGV
    assert "shell" not in seen["kwargs"]
    assert result.stdout == b"{}"
    assert result.returncode == 0


def test_contract_exec_returns_stdout_and_exit_without_raising(monkeypatch):
    """Exit codes are the collector's business; the gateway reports them."""
    proc = _FakeProcess(stdout=b'{"ok": false}', returncode=2)
    _patch_create_subprocess(monkeypatch, proc)
    result = asyncio.run(
        DockerGateway(timeout=5.0).contract_status("abc123", "agent")
    )
    assert result.stdout == b'{"ok": false}'
    assert result.returncode == 2


def test_contract_exec_rejects_bad_values_before_spawning(monkeypatch):
    seen = _patch_create_subprocess(
        monkeypatch, _FakeProcess(stdout=b"{}", returncode=0)
    )
    with pytest.raises(ValueError):
        asyncio.run(
            DockerGateway(timeout=5.0).contract_status("abc123", "has space")
        )
    with pytest.raises(ValueError):
        asyncio.run(
            DockerGateway(timeout=5.0).contract_status("not a container!", "agent")
        )
    assert seen == {}


def test_contract_exec_timeout_kills_client_process(monkeypatch):
    killed = []
    reaped = []

    class SlowProcess(_FakeProcess):
        async def communicate(self):
            await asyncio.sleep(10)
            return b"", b""

        def kill(self):
            killed.append(True)

        async def wait(self):
            reaped.append(True)
            return -9

    async def fake_create(*argv, **kwargs):
        return SlowProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create)
    with pytest.raises(ControlTimeoutError, match="timed out"):
        asyncio.run(
            DockerGateway(timeout=5.0).contract_exec(
                "abc123", ["status"], exec_user="agent", timeout=0.05
            )
        )
    assert killed == [True]
    assert reaped == [True]


def test_contract_exec_missing_cli(monkeypatch):
    _patch_create_subprocess(monkeypatch, exc=FileNotFoundError("no docker"))
    with pytest.raises(DockerNotAvailableError):
        asyncio.run(
            DockerGateway(timeout=5.0).contract_status("abc123", "agent")
        )


def test_contract_mutation_and_command_argv_pinned(monkeypatch):
    proc = _FakeProcess(stdout=b"repository: a/b\nrequest_id: x\n", returncode=0)
    seen = _patch_create_subprocess(monkeypatch, proc)
    result = asyncio.run(
        DockerGateway(timeout=5.0).contract_mutation(
            "abc123",
            "stop",
            request_id="dash-0123456789abcdef",
            expect_repo="a/b",
        )
    )
    assert result.returncode == 0
    assert seen["argv"] == argv_contract_exec(
        "abc123",
        argv_contract_mutation("stop", "dash-0123456789abcdef", "a/b"),
    )
    assert "shell" not in seen["kwargs"]


def test_contract_mutation_rejects_bad_values_before_spawning(monkeypatch):
    seen = _patch_create_subprocess(
        monkeypatch, _FakeProcess(stdout=b"", returncode=0)
    )
    gateway = DockerGateway(timeout=5.0)
    with pytest.raises(ValueError):
        asyncio.run(
            gateway.contract_mutation(
                "abc123", "nonsense",
                request_id="dash-0123456789abcdef", expect_repo="a/b",
            )
        )
    with pytest.raises(ValueError):
        asyncio.run(
            gateway.contract_mutation(
                "abc123", "stop",
                request_id="has space", expect_repo="a/b",
            )
        )
    with pytest.raises(ValueError):
        asyncio.run(
            gateway.contract_mutation(
                "abc123", "stop",
                request_id="dash-0123456789abcdef", expect_repo="not a repo",
            )
        )
    assert seen == {}


# --- offline argv pins (stopped contract instances) ----------------------------


def _offline_args(image=None, mounts=None, user="agent", helper="offline-helper-01"):
    if image is None:
        image = "sha256:" + "ab" * 32
    if mounts is None:
        mounts = (OfflineMount("data-vol", "/data"),)
    return image, mounts, user, helper


def test_inspect_offline_argv_pinned():
    assert argv_inspect_offline("abc123") == ["docker", "inspect", "abc123"]


def test_offline_status_argv_uses_no_network_or_shell(monkeypatch):
    image, mounts, user, helper = _offline_args()
    argv = argv_offline_status(image, mounts, user, helper)
    assert argv[:4] == ["docker", "run", "--rm", "--network"]
    assert "none" in argv
    assert "--mount" in argv
    assert "shell" not in " ".join(argv)
    for part in argv:
        assert isinstance(part, str)


def test_offline_attempts_argv_pinned():
    image, mounts, user, helper = _offline_args()
    listed = argv_offline_attempts_list(image, mounts, user, helper)
    assert listed[-7:] == [
        "--contract",
        "1",
        "--offline",
        "attempts",
        "list",
        "--limit",
        "100",
    ]
    show = argv_offline_attempts_show(image, mounts, user, helper, "plain-1")
    assert show[-3:] == ["attempts", "show", "plain-1"]
    export = argv_offline_attempts_export(
        image, mounts, user, helper, "plain-1", "events.jsonl"
    )
    assert export[-4:] == ["export", "plain-1", "--path", "events.jsonl"]


def test_offline_argv_rejects_bad_values():
    image, mounts, user, helper = _offline_args()
    with pytest.raises(ValueError):
        argv_offline_status("not-a-digest", mounts, user, helper)
    with pytest.raises(ValueError):
        argv_offline_cleanup("not a name!")


def test_offline_cleanup_argv_pinned():
    assert argv_offline_cleanup("offline-helper-01") == [
        "docker",
        "rm",
        "-f",
        "offline-helper-01",
    ]


# --- cancellation always kills and reaps -------------------------------------


class _HangingProcess:
    """Fake Docker child that never answers until killed or released."""

    def __init__(self, release=None):
        self.returncode = None
        self.killed = []
        self.reaped = []
        self._release = release

    async def communicate(self):
        await asyncio.sleep(3600)
        return b"", b""

    def kill(self):
        self.killed.append(True)
        self.returncode = -9

    async def wait(self):
        self.reaped.append(True)
        if self._release is not None:
            await self._release.wait()
        return self.returncode


def _patch_hanging(monkeypatch, proc, started):
    async def fake_create(*argv, **kwargs):
        started.set()
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create)


def test_contract_status_cancellation_kills_and_reaps(monkeypatch):
    proc = _HangingProcess()
    started = asyncio.Event()
    _patch_hanging(monkeypatch, proc, started)

    async def scenario():
        task = asyncio.create_task(
            DockerGateway(timeout=30.0).contract_status("abc123", "agent")
        )
        await started.wait()
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert proc.killed == [True]
    assert proc.reaped == [True]


def test_contract_mutation_cancellation_kills_and_reaps(monkeypatch):
    proc = _HangingProcess()
    started = asyncio.Event()
    _patch_hanging(monkeypatch, proc, started)

    async def scenario():
        task = asyncio.create_task(
            DockerGateway(timeout=30.0).contract_mutation(
                "abc123",
                "stop",
                request_id="dash-0123456789abcdef",
                expect_repo="a/b",
            )
        )
        await started.wait()
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert proc.killed == [True]
    assert proc.reaped == [True]


def test_discovery_cancellation_kills_and_reaps(monkeypatch):
    proc = _HangingProcess()
    started = asyncio.Event()
    _patch_hanging(monkeypatch, proc, started)

    async def scenario():
        task = asyncio.create_task(DockerGateway(timeout=30.0).list_instances())
        await started.wait()
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert proc.killed == [True]
    assert proc.reaped == [True]
