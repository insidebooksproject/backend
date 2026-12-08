"""Tests for scripts/shipping-digest/ibp-shipping-digest (no docker is run)."""

# pylint: disable=redefined-outer-name

import datetime
import importlib.machinery
import importlib.util
import io
import json
import re
import subprocess
from pathlib import Path

import pytest

from ibp import (
    clock,
    facilities,
    facility_registry,
    models,
    shipping_digest,
    shipping_digest_pdf,
)

from .test_facility_registry import BAD_BATCHES

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
SCRIPT = SCRIPTS / "shipping-digest" / "ibp-shipping-digest"


def load(name: str, path: Path):
    """Import a script that has no .py suffix."""
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


wrapper = load("ibp_shipping_digest", SCRIPT)
sync_wrapper = load(
    "ibp_shipment_sync_for_digest", SCRIPTS / "shipment-sync" / "ibp-shipment-sync"
)

KEY = "0123456789abcdef"
KEY_FILE = Path("/home/x/.config/ibp-shipment-sync/easypost-api-key")

# Each command line and the module command line it runs, with whether the
# EasyPost key is mounted.
COMMANDS = [
    (
        ["report", "--month", "2026-11"],
        ["ibp.shipping_digest", "--month", "2026-11"],
        False,
    ),
    (["pdf"], ["ibp.shipping_digest_pdf"], False),
    (["undecided"], ["ibp.facility_registry", "undecided"], True),
    (
        ["undecided", "--limit", "20"],
        ["ibp.facility_registry", "undecided", "--limit", "20"],
        True,
    ),
    (
        ["undecided", "--no-address", "--limit", "500"],
        ["ibp.facility_registry", "undecided", "--limit", "500", "--no-address"],
        False,
    ),
    (
        [
            "decide",
            KEY,
            "county_jail",
            "--by",
            "claude",
            "--name",
            "Example County Jail",
            "--note",
            "jail: sheriff address",
        ],
        [
            "ibp.facility_registry",
            "decide",
            KEY,
            "county_jail",
            "--by",
            "claude",
            "--name",
            "Example County Jail",
            "--note",
            "jail: sheriff address",
        ],
        True,
    ),
    (
        ["decide", KEY, "private", "--by", "claude"],
        ["ibp.facility_registry", "decide", KEY, "private", "--by", "claude"],
        False,
    ),
    (
        ["change", KEY, "undecided", "--by", "jstarr"],
        ["ibp.facility_registry", "change", KEY, "undecided", "--by", "jstarr"],
        False,
    ),
    (
        ["change", KEY, "ice", "--by", "jstarr", "--name", "Example ICE Center"],
        [
            "ibp.facility_registry",
            "change",
            KEY,
            "ice",
            "--by",
            "jstarr",
            "--name",
            "Example ICE Center",
        ],
        True,
    ),
    (["show", KEY], ["ibp.facility_registry", "show", KEY], False),
    (["list"], ["ibp.facility_registry", "list"], False),
    (
        ["list", "--category", "state_prison"],
        ["ibp.facility_registry", "list", "--category", "state_prison"],
        False,
    ),
]


@pytest.mark.parametrize("argv, module, key", COMMANDS)
def test_each_command_runs_its_module(argv, module, key):
    """The module's command line is rebuilt from the checked arguments; the
    key is mounted read-only, and named, only when the command needs it."""
    args = wrapper.parse_args(argv)
    assert wrapper.needs_key(args) is key
    command = wrapper.build_command(KEY_FILE, wrapper.module_argv(args), key)
    assert command[:4] == ["docker", "compose", "-f", wrapper.COMPOSE]
    assert command[4:10] == [
        "run",
        "--rm",
        "--no-deps",
        "-T",
        "--label",
        wrapper.CONTAINER_LABEL,
    ]
    service = command.index("ibp-backend")
    assert command[service + 1 : service + 3] == ["python", "-m"]
    mount = f"{KEY_FILE}:{wrapper.KEY_IN_CONTAINER}:ro"
    if key:
        assert command[10:service] == ["-v", mount]
        assert command[service + 3 :] == [
            *module,
            "--key-file",
            wrapper.KEY_IN_CONTAINER,
        ]
    else:
        assert command[10:service] == []
        assert command[service + 3 :] == module
        assert "--key-file" not in command


@pytest.mark.parametrize("module, key", [(module, key) for _, module, key in COMMANDS])
def test_the_module_accepts_each_rebuilt_command_line(module, key):
    """Every rebuilt command line is one the module itself accepts, with the
    same need for a key."""
    if module[0] == "ibp.facility_registry":
        args = facility_registry.parse_args(module[1:])
        assert facility_registry.needs_key(args) is key
    elif module[0] == "ibp.shipping_digest_pdf":
        assert module == ["ibp.shipping_digest_pdf"]  # it takes no arguments
    else:
        today = shipping_digest.Month(2026, 12).first
        month = shipping_digest.parse_args(module[1:], today)
        assert month == shipping_digest.Month(2026, 11)


def test_the_container_is_labelled():
    """The one-off container carries its own label."""
    assert wrapper.CONTAINER_LABEL == "ibp.job=shipping-digest"
    command = wrapper.build_command(KEY_FILE, ["ibp.shipping_digest"], False)
    assert command[command.index("--label") + 1] == "ibp.job=shipping-digest"
    assert command.index("--label") < command.index("ibp-backend")


BAD = [
    [],
    ["send"],
    ["report"],
    ["report", "--month", "2026-13"],
    ["report", "--month", "2026-11; rm -rf ~"],
    ["report", "--month", "２０２６-11"],
    ["undecided", "--limit", "0"],
    ["undecided", "--limit", "501"],
    ["undecided", "--limit", "-1"],
    ["undecided", "--key-file", "/tmp/key"],
    ["decide", "0123456789ABCDEF", "private", "--by", "claude"],
    ["decide", "0123456789abcde", "private", "--by", "claude"],
    ["decide", KEY, "undecided", "--by", "claude"],
    ["decide", KEY, "jail", "--by", "claude"],
    ["decide", KEY, "private"],
    ["decide", KEY, "private", "--by", "Claude"],
    ["decide", KEY, "private", "--by", "claude", "--name", "Somebody"],
    ["decide", KEY, "county_jail", "--by", "claude"],
    ["decide", KEY, "county_jail", "--by", "claude", "--name", 'Bad "Jail"'],
    ["decide", KEY, "county_jail", "--by", "claude", "--name", "Jail $(id)"],
    ["decide", KEY, "county_jail", "--by", "claude", "--name", "Jail `id`"],
    ["decide", KEY, "county_jail", "--by", "claude", "--name", "Jail #2"],
    ["decide", KEY, "county_jail", "--by", "claude", "--name", "-Jail"],
    ["decide", KEY, "county_jail", "--by", "claude", "--name", "J" * 81],
    ["decide", KEY, "county_jail", "--by", "claude", "--name", "J", "--note", "it's"],
    ["decide", KEY, "private", "--by", "claude", "--note", "100 Example Rd"],
    ["change", KEY, "private", "--by", "jstarr", "--note", "a home"],
    ["change", KEY, "undecided", "--by", "jstarr", "--note", "x"],
    ["decide", KEY, "private", "--by", "claude", "--key-file", "/tmp/key"],
    ["change", KEY, "undecided", "--by", "claude", "--name", "Example Jail"],
    ["show"],
    ["show", KEY, "--key-file", "/tmp/key"],
    ["list", "--category", "undecided"],
    ["list", "extra"],
    ["pdf", "--month", "2026-11"],
    ["pdf", "-"],
    ["decide-batch"],
    ["decide-batch", "--by", "Claude"],
    ["decide-batch", "--by", "claude", KEY],
    ["decide-batch", "--by", "claude", "--key-file", "/tmp/key"],
]


@pytest.mark.parametrize("argv", BAD)
def test_a_bad_argument_exits_64_and_runs_nothing(tmp_path, monkeypatch, capsys, argv):
    """A bad argument exits 64 before the lock, the key or docker."""
    monkeypatch.setattr(wrapper, "LOCK_FILE", tmp_path / "state" / "run.lock")
    monkeypatch.setattr(wrapper, "CONFIG", tmp_path)

    def no_docker(*_args, **_kwargs):
        raise AssertionError("docker must not run")

    monkeypatch.setattr(wrapper.subprocess, "run", no_docker)
    monkeypatch.setattr(wrapper.subprocess, "Popen", no_docker)
    assert wrapper.main(argv) == wrapper.USAGE == 64
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "usage:" in captured.err
    assert not (tmp_path / "state").exists()


class Recorder:  # pylint: disable=too-few-public-methods
    """Stands in for ``subprocess.run``: records the command, returns a status."""

    def __init__(self, status: int = 0):
        self.status = status
        self.commands: list[list[str]] = []
        self.inputs: list[bytes | None] = []

    def __call__(self, command, **kwargs):
        assert kwargs.pop("check") is False
        assert set(kwargs) <= {"input"}
        self.commands.append(command)
        self.inputs.append(kwargs.get("input"))
        return subprocess.CompletedProcess(command, self.status)


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A home with the lock and config under ``tmp_path``, and docker
    recorded instead of run."""
    monkeypatch.setattr(wrapper, "LOCK_FILE", tmp_path / "state" / "run.lock")
    monkeypatch.setattr(wrapper, "CONFIG", tmp_path / "config")
    recorder = Recorder()
    monkeypatch.setattr(wrapper.subprocess, "run", recorder)
    return tmp_path, recorder


def write_key(root: Path, text: str = "EZAKtest\n") -> Path:
    """Write the key file."""
    path = root / "config" / "easypost-api-key"
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)
    return path


@pytest.mark.parametrize("text", [None, "", "  \n"])
def test_a_missing_key_exits_2_when_one_is_needed(host, capsys, text):
    """Without a key file (or with an empty one) a command that reads
    addresses exits 2 and says where the key goes; one that doesn't runs."""
    root, recorder = host
    if text is not None:
        write_key(root, text)
    assert wrapper.main(["undecided"]) == wrapper.NO_KEY == 2
    err = capsys.readouterr().err
    assert f"no EasyPost key: create {root / 'config' / 'easypost-api-key'}" in err
    assert not recorder.commands
    assert wrapper.main(["undecided", "--no-address"]) == 0
    assert wrapper.main(["decide", KEY, "private", "--by", "claude"]) == 0
    assert wrapper.main(["report", "--month", "2026-11"]) == 0
    assert len(recorder.commands) == 3


def test_the_container_keeps_no_log(host, monkeypatch):
    """Each run adds an override giving the one-off container no log, so an
    address it prints is never kept in Docker's json-file log; the override
    is gone after the run."""
    _, recorder = host
    seen = []

    def run(command, **kwargs):
        override = Path(command[command.index(wrapper.COMPOSE) + 2])
        seen.append((command[:6], override, override.read_text()))
        return recorder(command, **kwargs)

    monkeypatch.setattr(wrapper.subprocess, "run", run)
    assert wrapper.main(["undecided", "--no-address"]) == 0
    ((start, override, text),) = seen
    assert start == ["docker", "compose", "-f", wrapper.COMPOSE, "-f", str(override)]
    assert text == wrapper.NO_LOG
    assert "ibp-backend:\n    logging:\n      driver: none\n" in text
    assert not override.exists()


def test_the_key_itself_is_never_on_the_command_line(host):
    """Only the key file's path is passed to docker."""
    root, recorder = host
    path = write_key(root)
    argv = ["decide", KEY, "county_jail", "--by", "claude", "--name", "Example Jail"]
    assert wrapper.main(argv) == 0
    (command,) = recorder.commands
    assert f"{path}:{wrapper.KEY_IN_CONTAINER}:ro" in command
    assert not any("EZAK" in part for part in command)


@pytest.mark.parametrize("status", [0, 1, 2, 3, 64])
def test_the_exit_status_is_passed_through(host, status):
    """The container's exit status is the wrapper's."""
    root, recorder = host
    write_key(root)
    recorder.status = status
    assert wrapper.main(["undecided"]) == status


def test_the_lock_is_the_shipment_syncs():
    """The wrapper takes the sync's own run lock."""
    assert wrapper.LOCK_FILE == sync_wrapper.LOCK_FILE
    assert wrapper.CONFIG == sync_wrapper.CONFIG
    assert wrapper.KEY_IN_CONTAINER == sync_wrapper.KEY_IN_CONTAINER
    assert wrapper.COMPOSE == sync_wrapper.COMPOSE


def test_a_held_lock_exits_75_and_runs_nothing(host, monkeypatch, capsys):
    """While a sync (or an upgrade) holds the lock nothing runs; once it is
    released a run goes ahead, holding the lock throughout."""
    _, recorder = host
    held = wrapper.take_lock(wrapper.LOCK_FILE)
    assert held is not None
    try:
        assert wrapper.main(["list"]) == wrapper.BUSY == 75
        assert "the shipment sync's run lock is held" in capsys.readouterr().err
        assert not recorder.commands
    finally:
        held.close()

    during = []

    def run(command, **_kwargs):
        during.append(wrapper.take_lock(wrapper.LOCK_FILE))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(wrapper.subprocess, "run", run)
    assert wrapper.main(["list"]) == 0
    assert during == [None]
    after = wrapper.take_lock(wrapper.LOCK_FILE)
    assert after is not None
    after.close()


@pytest.mark.parametrize(
    "value, ok",
    [
        ("2026-12", True),
        ("2020-01", True),
        ("2027-01", False),
        ("0000-01", False),
        ("2019-12", False),
        ("2101-01", False),
    ],
)
def test_a_month_the_digest_refuses_runs_nothing(monkeypatch, value, ok):
    """The digest's year range and "not started yet" are checked before the
    container (whose entrypoint bootstraps the database) is started."""
    monkeypatch.setattr(wrapper, "local_today", lambda: datetime.date(2026, 12, 4))
    if ok:
        assert wrapper.parse_args(["report", "--month", value]).month == value
        return
    with pytest.raises(SystemExit) as stop:
        wrapper.parse_args(["report", "--month", value])
    assert stop.value.code == 64
    assert (
        shipping_digest.main(
            ["--month", value],
            sessions=None,
            now=datetime.datetime(2026, 12, 4, 18, tzinfo=datetime.timezone.utc),
        )
        == 64
    )


def test_the_copied_rules_equal_the_backends():
    """The patterns and lists copied into the wrapper are the backend's."""
    assert wrapper.FACILITY_CATEGORIES == models.FACILITY_CATEGORIES
    assert wrapper.DECISIONS == facilities.DECISIONS
    assert wrapper.INSTITUTIONS == facilities.INSTITUTIONS
    assert (wrapper.UNDECIDED, wrapper.PRIVATE) == (
        facilities.UNDECIDED,
        facilities.PRIVATE,
    )
    for name in ("KEY_PATTERN", "NAME_PATTERN", "BY_PATTERN", "NOTE_PATTERN"):
        assert getattr(wrapper, name).pattern == getattr(facilities, name).pattern
    assert wrapper.MONTH_PATTERN.pattern == shipping_digest.MONTH_PATTERN.pattern
    assert (wrapper.FIRST_YEAR, wrapper.LAST_YEAR) == (
        shipping_digest.FIRST_YEAR,
        shipping_digest.LAST_YEAR,
    )
    assert wrapper.TIMEZONE == clock.DEFAULT_TIMEZONE
    assert wrapper.LIMIT_MAX == facility_registry.LIMIT_MAX
    assert wrapper.MAX_BATCH_INPUT == facility_registry.MAX_BATCH_INPUT
    assert wrapper.BATCH_FIELDS == facility_registry.BATCH_FIELDS
    assert wrapper.USAGE == facility_registry.USAGE == shipping_digest.USAGE


def test_pdf_hands_its_stdin_to_the_container(host):
    """``pdf`` passes the report on stdin to the module, unchanged, and a
    command that reads no stdin gives the container none."""
    _, recorder = host
    report = b'{"schema": 2, "month": "2026-11"}\n'
    assert wrapper.main(["pdf"], io.BytesIO(report)) == 0
    assert wrapper.main(["list"], io.BytesIO(b"ignored")) == 0
    assert recorder.inputs == [report, None]
    assert recorder.commands[0][-3:] == ["python", "-m", "ibp.shipping_digest_pdf"]


@pytest.mark.parametrize(
    "data",
    [b"", b"pdf", b"[1]", b"\xff", b"{" + b" " * wrapper.MAX_PDF_INPUT + b"}"],
)
def test_pdf_refuses_what_is_not_a_report_and_runs_nothing(host, capsys, data):
    """Not a JSON object, or too large: exit 65 before the lock or docker."""
    root, recorder = host
    assert wrapper.main(["pdf"], io.BytesIO(data)) == wrapper.DATA_ERROR == 65
    assert "pdf: stdin" in capsys.readouterr().err
    assert not recorder.commands
    assert not (root / "state").exists()


def test_pdf_limits_equal_the_modules():
    """The wrapper's input limit and exit status are the module's."""
    assert wrapper.MAX_PDF_INPUT == shipping_digest_pdf.MAX_INPUT
    assert wrapper.DATA_ERROR == shipping_digest_pdf.DATA_ERROR


def test_the_readme_names_every_command_and_exit_status():
    """The README documents each subcommand and exit status."""
    readme = (SCRIPT.parent / "README.md").read_text()
    for command in (
        "report",
        "pdf",
        "undecided",
        "decide",
        "decide-batch",
        "change",
        "show",
        "list",
    ):
        assert f"`{command}" in readme, command
    for status in (0, 1, 2, 3, 64, 65, 75):
        assert re.search(rf"^- {status}: ", readme, re.MULTILINE), status
    assert "ibp.job=shipping-digest" in readme
    assert "run.lock" in readme


PRIVATE_DECISION = {"key": KEY, "category": "private"}
JAIL_DECISION = {
    "key": "fedcba9876543210",
    "category": "county_jail",
    "name": "Example County Jail",
    "note": "jail: sheriff address",
}


@pytest.mark.parametrize(
    "decisions, key",
    [
        ([PRIVATE_DECISION], False),
        ([{**PRIVATE_DECISION, "name": None, "note": None}], False),
        ([PRIVATE_DECISION, JAIL_DECISION], True),
    ],
)
def test_decide_batch_hands_the_checked_decisions_to_the_container(
    host, decisions, key
):
    """``decide-batch`` hands the module a list rebuilt from the checked
    values (no null name or note), on stdin, the module accepts it as the
    same decisions, and the key is mounted only for an institution."""
    root, recorder = host
    write_key(root)
    raw = json.dumps(decisions, indent=1).encode()
    assert wrapper.main(["decide-batch", "--by", "claude"], io.BytesIO(raw)) == 0
    (command,), (given,) = recorder.commands, recorder.inputs
    service = command.index("ibp-backend")
    module = ["ibp.facility_registry", "decide-batch", "--by", "claude"]
    if key:
        assert command[service + 3 :] == [
            *module,
            "--key-file",
            wrapper.KEY_IN_CONTAINER,
        ]
        assert "-v" in command[:service]
    else:
        assert command[service + 3 :] == module
        assert "-v" not in command[:service]
    assert given is not None
    rebuilt = json.loads(given)
    assert rebuilt == [
        {field: value for field, value in d.items() if value is not None}
        for d in decisions
    ]
    args = facility_registry.parse_args(module[1:])
    args.decisions = facility_registry.read_batch(given, args.by)
    assert facility_registry.needs_key(args) is key
    assert [(d.key, d.category, d.name, d.note) for d in args.decisions] == [
        (d["key"], d["category"], d.get("name"), d.get("note")) for d in decisions
    ]


def test_decide_batch_needs_the_key_file_only_for_an_institution(host, capsys):
    """No key file: a batch with an institution exits 2, a private one runs."""
    _, recorder = host
    raw = json.dumps([PRIVATE_DECISION, JAIL_DECISION]).encode()
    assert wrapper.main(["decide-batch", "--by", "claude"], io.BytesIO(raw)) == 2
    assert "no EasyPost key" in capsys.readouterr().err
    raw = json.dumps([PRIVATE_DECISION]).encode()
    assert wrapper.main(["decide-batch", "--by", "claude"], io.BytesIO(raw)) == 0
    assert len(recorder.commands) == 1


def batch_bytes(data) -> bytes:
    """A test batch as stdin."""
    return data if isinstance(data, bytes) else json.dumps(data).encode()


@pytest.mark.parametrize("data", BAD_BATCHES)
def test_a_bad_batch_exits_64_and_runs_nothing(host, capsys, data):
    """A batch the module would refuse exits 64 before the lock or docker,
    without echoing any value."""
    root, recorder = host
    status = wrapper.main(
        ["decide-batch", "--by", "claude"], io.BytesIO(batch_bytes(data))
    )
    assert status == wrapper.USAGE == 64
    err = capsys.readouterr().err
    assert err.startswith("decide-batch: ") and err.endswith("; nothing run\n")
    assert "Somebody" not in err and "Example" not in err
    assert not recorder.commands
    assert not (root / "state").exists()


@pytest.mark.parametrize(
    "data",
    [
        *BAD_BATCHES,
        [PRIVATE_DECISION],
        [JAIL_DECISION, PRIVATE_DECISION],
        [{**JAIL_DECISION, "note": None}],
        [{**PRIVATE_DECISION, "name": None}],
        [{"key": f"{n:016x}", "category": "private"} for n in range(500)],
    ],
)
def test_the_wrapper_and_module_check_a_batch_alike(data):
    """The wrapper refuses exactly the batches the module refuses."""
    raw = batch_bytes(data)
    wrapped = wrapper.read_batch(io.BytesIO(raw))
    try:
        facility_registry.read_batch(raw, "claude")
    except facility_registry.BadBatch:
        assert wrapped is None
    else:
        assert wrapped is not None
