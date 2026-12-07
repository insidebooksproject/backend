"""The runbooks' shell blocks (deploy/pi/README.md, scripts/shipment-sync/
README.md, and the restore block of scripts/backup/README.md), run in a
sandbox with stand-in commands.

Each block must stop at its first failed step, an action or a status query,
with a non-zero status; run again after such a failure it must end as a
clean run does, without overwriting anything an earlier attempt kept.
"""

# pylint: disable=redefined-outer-name

import re
import subprocess
from pathlib import Path
from typing import NamedTuple, Optional

import pytest

TOPLEVEL = Path(__file__).resolve().parent.parent
RUNBOOKS = ["deploy/pi/README.md", "scripts/shipment-sync/README.md"]
LOCK = ".local/state/ibp-shipment-sync/run.lock"

# Stand-ins. Every action and every status query is a step: it is logged,
# fails if it is step $FAIL_AT, and otherwise does what the real command
# would to the sandbox (files really move). The shell an installer is
# piped into is not a step (pipefail fails the pipeline on the download);
# sudo runs its command. With $PROBE set, a stand-in sync tries the run
# lock when a step starting with it runs, and logs whether it got it.
PRELUDE = r"""
step() {
  local n; read -r n < "$COUNT"; n=$((n + 1)); echo "$n" > "$COUNT"
  printf '%s\n' "$*" >> "$LOG"
  if [ -n "${PROBE:-}" ] && [[ "$*" == "$PROBE"* ]]; then
    if command flock -n "$HOME/.local/state/ibp-shipment-sync/run.lock" true; then
      echo acquired >> "$PROBE_LOG"; else echo refused >> "$PROBE_LOG"; fi
  fi
  [ "$n" -ne "$FAIL_AT" ]
}
for command in cp mv rm mkdir chmod flock; do
  eval "$command() { step $command \"\$@\" && command $command \"\$@\"; }"
done
for command in apt curl journalctl tailscale usermod; do
  eval "$command() { step $command \"\$@\"; }"
done
cd() { step cd "$@" && builtin cd "$@"; }
sh() { :; }
sleep() { :; }
sudo() { "$@"; }
install() {
  step install "$@" || return 1
  local args=() skip=0
  for arg in "$@"; do
    if [ "$skip" = 1 ]; then skip=0; continue; fi
    case "$arg" in -o | -g) skip=1 ;; *) args+=("$arg") ;; esac
  done
  command install "${args[@]}"
}
cat() { step cat "$@" && printf 'EZAKtest\n'; }
nano() { step nano "$@" && printf 'IBP_TAG=X\n%s' "${NANO_EXTRA:-}" > "$1"; }
git() {
  step git "$@" || return 1
  command mkdir -p "$3/deploy/pi"
  printf 'services: {}\n' > "$3/deploy/pi/compose.yaml"
  printf 'events {}\n' > "$3/deploy/pi/nginx.conf"
  printf 'IBP_TAG=example\n' > "$3/deploy/pi/.env.example"
}
zstd() { step zstd "$@" && command cp "$2" "$4"; }
sqlite3() {
  step sqlite3 "$@" || return 1
  case "$*" in
    *sqlite_master*) printf '%s\n' "${SQLITE_TABLES-5}" ;;
    *) printf '%s\n' "${SQLITE_OUT-ok}" ;;
  esac
}
rclone() { step rclone "$@" && command cp "$HOME/backups/ibp/${2##*/}" "$3"; }
docker() {
  step docker "$@" || return 1
  if [ "$1" = ps ]; then printf '%s' "${CONTAINERS:-}"; fi
}
systemctl() {
  step systemctl "$@" || return 1
  if [ "$*" = "start ibp-backup.service" ]; then
    printf 'backup\n' > "$HOME/backups/ibp/data-upgrade.db.zst"
  fi
  if [ "$1" = show ]; then
    case "$*" in
      *UnitFileState*) echo "${TIMER_ENABLED:-enabled}" ;;
      *.timer) echo "${TIMER_STATE:-inactive}" ;;
      *) echo "${STATE:-inactive}" ;;
    esac
  fi
}
ibp_sync() {
  if [ -n "${ANSWERS:-}" ]; then
    local status; read -r status < "$ANSWERS"; command sed -i 1d "$ANSWERS"
    step ibp-shipment-sync "$@"; return "$status"
  fi
  step ibp-shipment-sync "$@" || return "${SYNC_FAIL:-2}"
}
"""


def code_blocks(readme: str) -> list[str]:
    """The indented code blocks of a Markdown file (4 spaces, or 7 in a
    numbered list), dedented by 4."""
    blocks, current = [], []
    for line in (TOPLEVEL / readme).read_text().splitlines():
        if line.startswith("    "):
            current.append(line[4:])
        elif line.strip() and current:
            blocks.append("\n".join(current))
            current = []
    if current:
        blocks.append("\n".join(current))
    return blocks


def is_shell(block: str) -> bool:
    """Every block is shell but the illustrative compose.yaml snippet."""
    return "environment:" not in block


SHELL_BLOCKS = [
    pytest.param(readme, index, id=f"{readme}#{index}")
    for readme in RUNBOOKS
    for index, block in enumerate(code_blocks(readme))
    if is_shell(block)
]


class Result(NamedTuple):
    """How a block ran: its status, the steps it ran, its output."""

    status: int
    steps: list[str]
    output: str


def sandbox(tmp_path: Path) -> Path:
    """A fresh sandbox: a deployed stack, a backup, a release checkout."""
    root = tmp_path / "sandbox"
    srv = root / "srv" / "ibp"
    (srv / "data").mkdir(parents=True)
    (srv / ".env").write_text("IBP_TAG=v1.0.0\n")
    (srv / ".env.pre-X").write_text("IBP_TAG=v0.9.0\n")
    (srv / "data" / "data.db").write_text("live database\n")
    (srv / "data" / "data.db-wal").write_text("live wal\n")
    (root / "etc" / "systemd" / "system").mkdir(parents=True)
    (root / "migrated.db").write_text("migrated database\n")
    checkout = root / "checkout" / "scripts" / "shipment-sync"
    checkout.mkdir(parents=True)
    for name in (
        "ibp-shipment-sync",
        "ibp-shipment-sync.service",
        "ibp-shipment-sync.timer",
    ):
        (checkout / name).write_text(f"new {name}\n")
    home = root / "home"
    (home / ".config" / "ibp-shipment-sync").mkdir(parents=True)
    (home / "backups" / "ibp").mkdir(parents=True)
    backup = home / "backups" / "ibp" / "data-X.db.zst"
    backup.write_text("backup database\n")
    # The upgrade's record of the backup it took before switching to X.
    (srv / ".backup-before-X").write_text(f"{backup}\n")
    return root


def without_upgrade_save(root: Path) -> Path:
    """The sandbox before an upgrade: no saved .env or pinned backup yet."""
    (root / "srv" / "ibp" / ".env.pre-X").unlink()
    (root / "srv" / "ibp" / ".backup-before-X").unlink()
    return root


def script_for(block: str, root: Path) -> str:
    """``block`` pointed at the sandbox, its placeholders filled in."""
    script = block.replace("~/.local/bin/ibp-shipment-sync --", "ibp_sync --")
    script = script.replace("<checkout of the new tag>", str(root / "checkout"))
    for placeholder in ("<new tag>", "<before upgrade>"):
        script = script.replace(placeholder, "X")
    for path in ("/srv/ibp", "/etc/systemd/system", "/path/to/migrated.db"):
        script = script.replace(path, f"{root}{path}")
    return script


def run_block(
    root: Path,
    block: str,
    fail_at: int = 0,
    env: Optional[dict] = None,
    cwd: Optional[Path] = None,
) -> Result:
    """Run ``block`` in sandbox ``root``, failing step ``fail_at`` (0: none),
    from ``cwd`` (default: the checkout's wrapper directory)."""
    count, log = root.parent / "count", root.parent / "log"
    count.write_text("0\n")
    log.write_text("")
    result = subprocess.run(
        ["bash", "-c", PRELUDE + script_for(block, root)],
        text=True,
        capture_output=True,
        check=False,
        stdin=subprocess.DEVNULL,
        # Blocks without a cd of their own run from the wrapper's directory
        # of a checkout, as the install section says.
        cwd=cwd or root / "checkout" / "scripts" / "shipment-sync",
        env={
            "HOME": str(root / "home"),
            "PATH": "/usr/bin:/bin",
            "COUNT": str(count),
            "LOG": str(log),
            "FAIL_AT": str(fail_at),
            "PROBE_LOG": str(root.parent / "probe"),
            **(env or {}),
        },
    )
    # Names unique to an attempt (the rollback's staging file and kept
    # database) are compared without their unique part.
    steps = [unique(step, root) for step in log.read_text().splitlines()]
    return Result(result.returncode, steps, result.stdout + result.stderr)


def unique(text: str, root: Path) -> str:
    """``text`` with per-attempt names and the sandbox path made generic."""
    text = re.sub(
        r"(data|before-rollback|before-restore|failed-restore)-\d+-\d+",
        r"\1-UNIQUE",
        text,
    )
    text = re.sub(r"(before-[^/\s]+?)-\d{4}-\d\d-\d\d_\d{6}", r"\1-UNIQUE", text)
    return text.replace(str(root), "")


def state(root: Path) -> dict[str, str]:
    """Every file of the sandbox and its content, attempt-unique names made
    generic, the kept databases left out (checked on their own)."""
    found = {}
    for path in sorted(root.rglob("*")):
        relative = str(path.relative_to(root))
        # The pinned backups: one per attempt that got that far.
        pinned = "backups/ibp-pinned/" in relative
        aside = any(
            name in relative
            for name in ("before-rollback-", "before-restore-", "failed-restore-")
        )
        if path.is_file() and not aside and not pinned:
            found[unique(relative, root)] = unique(path.read_text(), root)
    return found


def kept(root: Path) -> dict[str, str]:
    """What runs keep for a later rollback or to look at: the saved .env and
    each moved-aside database directory."""
    files = list((root / "srv" / "ibp").glob(".env.pre-*"))
    files += list((root / "srv" / "ibp" / "data").glob("before-rollback-*/*"))
    files += list((root / "srv" / "ibp" / "data").glob("before-restore-*/*"))
    return {str(path.relative_to(root)): path.read_text() for path in files}


def block_at(readme: str, index: int) -> str:
    """The ``index``-th code block of ``readme``."""
    return code_blocks(readme)[index]


def fresh(tmp_path: Path, block: str, name: str) -> Path:
    """A sandbox for ``block`` (an upgrade starts with no saved .env)."""
    root = sandbox(tmp_path / name)
    if "saved=.env.pre-" in block:
        without_upgrade_save(root)
    return root


@pytest.mark.parametrize("readme, index", SHELL_BLOCKS)
def test_block_is_valid_shell(readme, index):
    """Every shell block parses."""
    script = block_at(readme, index).replace("<", "_").replace(">", "_")
    result = subprocess.run(
        ["bash", "-n"], input=script, text=True, capture_output=True, check=False
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("readme, index", SHELL_BLOCKS)
def test_block_stops_at_its_first_failed_step(tmp_path, readme, index):
    """With every step succeeding the block exits 0 having run them all;
    failing any one step, a status query included, stops it there with a
    non-zero status."""
    block = block_at(readme, index)
    success = run_block(fresh(tmp_path, block, "clean"), block)
    assert success.status == 0, success.output
    assert success.steps
    for fail_at in range(1, len(success.steps) + 1):
        failed = run_block(fresh(tmp_path, block, f"fail{fail_at}"), block, fail_at)
        assert failed.status != 0, (fail_at, failed.output)
        assert failed.steps == success.steps[:fail_at], (fail_at, failed.output)


@pytest.mark.parametrize("readme, index", SHELL_BLOCKS)
def test_block_run_again_after_a_failure_ends_as_a_clean_run(tmp_path, readme, index):
    """Failing at any step and running the whole block again ends in the
    state a clean run leaves, and the second run overwrites nothing the
    first kept (the saved .env, a moved-aside database)."""
    block = block_at(readme, index)
    clean = fresh(tmp_path, block, "clean")
    steps = run_block(clean, block).steps
    for fail_at in range(1, len(steps) + 1):
        root = fresh(tmp_path, block, f"retry{fail_at}")
        run_block(root, block, fail_at)
        kept_before = kept(root)
        again = run_block(root, block)
        assert again.status == 0, (fail_at, again.output)
        assert state(root) == state(clean), fail_at
        kept_after = kept(root)
        assert {path: kept_after.get(path) for path in kept_before} == kept_before


def rollback_block() -> str:
    """The rollback block of deploy/pi/README.md."""
    (block,) = [
        b for b in code_blocks("deploy/pi/README.md") if "docker compose down" in b
    ]
    return block


def quick_rollback_block() -> str:
    """The rollback without a database migration, in deploy/pi/README.md."""
    (block,) = [
        b for b in code_blocks("deploy/pi/README.md") if "docker compose images" in b
    ]
    return block


def upgrade_block() -> str:
    """The upgrade block of deploy/pi/README.md."""
    (block,) = [b for b in code_blocks("deploy/pi/README.md") if "saved=.env.pre-" in b]
    return block


def pre_upgrade_block(readme: str) -> str:
    """The re-evaluation's steps 1-4 block."""
    (block,) = [b for b in code_blocks(readme) if "# 1. Stop the timer" in b]
    return block


def test_rollback_checks_everything_before_moving_anything(tmp_path):
    """The rollback disables the timers, drains and locks, stops the
    containers and verifies a fresh staging file before the first move;
    after the swap only clearing its marker, starting the containers and
    putting the backup timer back as it was (enabled, not running) remain."""
    root = sandbox(tmp_path)
    steps = run_block(root, rollback_block()).steps
    first_move = next(n for n, step in enumerate(steps) if step.startswith("mv "))
    before = " ".join(steps[:first_move])
    for needed in (
        "systemctl disable --now ibp-shipment-sync.timer ibp-backup.timer",
        "systemctl show -p UnitFileState",
        "systemctl show -p ActiveState",
        "docker ps",
        "flock -n 9",
        "docker compose down",
        "zstd -d",
        "sqlite3",
        "install -m 0644",
        "cp .env.pre-X .env.restoring",
    ):
        assert needed in before, needed
    after = [step for step in steps[first_move:] if not step.startswith("mv ")]
    assert after == [
        "rm -f data/.rollback-in-progress",
        "docker compose up -d --wait",
        "curl -fsS -o /dev/null http://localhost/api/health",
        "systemctl enable ibp-backup.timer",
        "rm -f .backup-timer-before-rollback",
    ]
    srv = root / "srv" / "ibp"
    assert (srv / "data" / "data.db").read_text() == "backup database\n"
    assert (srv / ".env").read_text() == "IBP_TAG=v0.9.0\n"
    (aside,) = (srv / "data").glob("before-rollback-*")
    assert (aside / "data.db").read_text() == "live database\n"
    assert (aside / "data.db-wal").read_text() == "live wal\n"
    assert (aside / ".env").read_text() == "IBP_TAG=v1.0.0\n"


def test_rollback_run_again_keeps_the_first_kept_database(tmp_path):
    """The reported case: a failure after the swap, then a re-run. The
    first attempt's copy of the post-upgrade database is never replaced."""
    root = sandbox(tmp_path)
    steps = run_block(root, rollback_block()).steps
    root = sandbox(tmp_path / "retry")
    up = steps.index("docker compose up -d --wait") + 1
    assert run_block(root, rollback_block(), up).status != 0
    (first,) = (root / "srv" / "ibp" / "data").glob("before-rollback-*")
    assert run_block(root, rollback_block()).status == 0
    assert (first / "data.db").read_text() == "live database\n"
    assert len(list((root / "srv" / "ibp" / "data").glob("before-rollback-*"))) == 2


def test_rollback_stopped_mid_swap_keeps_the_database_with_its_wal(tmp_path):
    """A failure after data.db was moved aside but before its -wal: the
    re-run puts the -wal beside the database it belongs to, not in a second
    directory."""
    root = sandbox(tmp_path)
    steps = run_block(root, rollback_block()).steps
    root = sandbox(tmp_path / "retry")
    wal = next(n for n, step in enumerate(steps) if "data.db-wal" in step) + 1
    assert run_block(root, rollback_block(), wal).status != 0
    data = root / "srv" / "ibp" / "data"
    (first,) = data.glob("before-rollback-*")
    assert (first / "data.db").exists() and not (first / "data.db-wal").exists()
    assert (data / "data.db-wal").read_text() == "live wal\n"

    assert run_block(root, rollback_block()).status == 0

    assert list(data.glob("before-rollback-*")) == [first]
    assert (first / "data.db").read_text() == "live database\n"
    assert (first / "data.db-wal").read_text() == "live wal\n"
    assert (first / ".env").read_text() == "IBP_TAG=v1.0.0\n"
    assert (data / "data.db").read_text() == "backup database\n"
    assert not (data / ".rollback-in-progress").exists()
    assert not (data / "data.db-wal").exists()


def test_rollback_holds_the_sync_lock_through_the_switch(tmp_path):
    """A stand-in sync trying the run lock while the timers are recorded and
    disabled, the database and tag switched and the backup timer put back
    is refused; the block also fails clearly, having recorded and changed
    no timer, if a sync (or a restore, or an upgrade) holds it."""
    root = sandbox(tmp_path)
    for probe in (
        "systemctl show -p UnitFileState --value ibp-backup.timer",
        "systemctl disable --now",
        "mv data/data.db",
        "mv .env.restoring",
        "docker compose up",
        "systemctl enable ibp-backup.timer",
        "rm -f .backup-timer-before-rollback",
    ):
        (root.parent / "probe").unlink(missing_ok=True)
        result = run_block(
            sandbox(tmp_path / probe.replace(" ", "_")),
            rollback_block(),
            env={"PROBE": probe},
        )
        assert result.status == 0
        tries = (tmp_path / probe.replace(" ", "_") / "probe").read_text().split()
        assert tries and set(tries) == {"refused"}, probe
    held = sandbox(tmp_path / "held")
    (held / "home" / LOCK).parent.mkdir(parents=True)
    with open(held / "home" / LOCK, "a", encoding="utf-8") as lock:
        subprocess.run(["flock", "-n", str(held / "home" / LOCK), "true"], check=True)
        locker = subprocess.Popen(  # pylint: disable=consider-using-with
            ["flock", str(held / "home" / LOCK), "sleep", "5"]
        )
        try:
            result = run_block(held, rollback_block())
        finally:
            locker.kill()
            locker.wait()
            lock.close()
    assert result.status != 0
    assert "holds the sync's run lock; this attempt changed nothing" in result.output
    assert result.steps[-1] == "flock -n 9"
    assert not [s for s in result.steps if s.startswith(("systemctl", "docker"))]
    srv = held / "srv" / "ibp"
    assert not list(srv.glob(".*-timer-before-rollback*"))
    assert (srv / "data" / "data.db").read_text() == "live database\n"


def test_rollback_leaves_the_timer_stopped_and_says_when_to_start_it(tmp_path):
    """The rollback never starts the timer, and ends saying when to."""
    result = run_block(sandbox(tmp_path), rollback_block())
    assert not [
        s for s in result.steps if "systemctl start ibp-shipment-sync.timer" in s
    ]
    assert "The shipment timer is still disabled" in result.output
    assert "reinstall the old wrappers" in result.output
    assert "ibp-shipping-digest" in result.output


@pytest.mark.parametrize(
    "recorded, env, resume",
    [
        # The upgrade stopped with the timer disabled: its record counts.
        (
            "enabled active\n",
            {"TIMER_ENABLED": "disabled", "TIMER_STATE": "inactive"},
            "sudo systemctl enable ibp-shipment-sync.timer && "
            "sudo systemctl start ibp-shipment-sync.timer",
        ),
        ("enabled inactive\n", {}, "sudo systemctl enable ibp-shipment-sync.timer"),
        # A finished upgrade left no record: the timer as it is now.
        (
            None,
            {"TIMER_ENABLED": "enabled", "TIMER_STATE": "active"},
            "sudo systemctl enable ibp-shipment-sync.timer && "
            "sudo systemctl start ibp-shipment-sync.timer",
        ),
        (
            None,
            {"TIMER_ENABLED": "disabled", "TIMER_STATE": "inactive"},
            "nothing: it was disabled and stopped before the upgrade",
        ),
    ],
)
def test_rollback_says_how_to_put_the_timer_back_once_healthy(
    tmp_path, recorded, env, resume
):
    """After the old version answers /api/health, the rollback ends with
    the commands that put the timer back as it was before the upgrade."""
    root = sandbox(tmp_path)
    if recorded is not None:
        (root / "srv" / "ibp" / ".shipment-timer-before-X").write_text(recorded)
    result = run_block(root, rollback_block(), env=env)
    assert result.status == 0, result.output
    assert result.steps.index("docker compose up -d --wait") < result.steps.index(
        "curl -fsS -o /dev/null http://localhost/api/health"
    )
    assert (
        f"put the timer back as it was before the upgrade ({resume};" in result.output
    )
    assert not [s for s in result.steps if s.startswith((ENABLE, START))]


def test_rollback_restores_the_backup_its_upgrade_pinned(tmp_path):
    """The reported case: an earlier upgrade's pin has the same schema and
    passes every check. The block reads the backup from the upgrade's
    record, never a path pasted in, and says which it restores."""
    root = sandbox(tmp_path)
    pinned = root / "home" / "backups" / "ibp-pinned"
    pinned.mkdir()
    (pinned / "before-W-old.db.zst").write_text("an earlier upgrade's pin\n")
    (pinned / "before-X-new.db.zst").write_text("this upgrade's pin\n")
    srv = root / "srv" / "ibp"
    (srv / ".backup-before-W").write_text(f"{pinned / 'before-W-old.db.zst'}\n")
    (srv / ".backup-before-X").write_text(f"{pinned / 'before-X-new.db.zst'}\n")
    result = run_block(root, rollback_block())
    assert result.status == 0, result.output
    assert (srv / "data" / "data.db").read_text() == "this upgrade's pin\n"
    assert (
        "Rolling back to the backup taken before X: "
        f"{pinned / 'before-X-new.db.zst'}" in result.output
    )


def test_rollback_stops_if_an_upgrade_pins_a_newer_backup_meanwhile(tmp_path):
    """The reported case: an upgrade run again before its switch pins a
    newer backup and releases the lock while the rollback checks the one it
    read. Once it has the lock, the rollback sees the record changed and
    stops with nothing changed, rather than install the stale backup."""
    root = sandbox(tmp_path)
    srv = root / "srv" / "ibp"
    newer = root / "home" / "backups" / "ibp-pinned" / "before-X-newer.db.zst"
    newer.parent.mkdir()
    newer.write_text("the newer pin\n")
    # The upgrade's re-run writes its record just before the lock is free.
    meanwhile = (
        f"flock() {{ printf '%s\\n' {newer} > /srv/ibp/.backup-before-X; "
        'step flock "$@" && command flock "$@"; }\n'
    )
    result = run_block(root, meanwhile + rollback_block())
    assert result.status != 0
    assert "NOT ROLLED BACK: .backup-before-X changed" in result.output
    assert "nothing was changed" in result.output
    assert result.steps[-1] == "flock -n 9"
    assert not [s for s in result.steps if s.startswith(("systemctl", "docker"))]
    assert (srv / "data" / "data.db").read_text() == "live database\n"
    assert not (srv / ".backup-timer-before-rollback").exists()
    # Run again, it rolls back to the newer pin.
    again = run_block(root, rollback_block())
    assert again.status == 0, again.output
    assert (srv / "data" / "data.db").read_text() == "the newer pin\n"


@pytest.mark.parametrize("broken", ["no record", "empty record", "no file", "empty"])
def test_rollback_without_its_pinned_backup_changes_nothing(tmp_path, broken):
    """No record of the pinned backup, or one naming a missing or empty
    file, stops the rollback before it stops or changes anything."""
    root = sandbox(tmp_path)
    record = root / "srv" / "ibp" / ".backup-before-X"
    backup = root / "home" / "backups" / "ibp" / "data-X.db.zst"
    if broken == "no record":
        record.unlink()
    elif broken == "empty record":
        record.write_text("")
    elif broken == "no file":
        backup.unlink()
    else:
        backup.write_text("")
    result = run_block(root, rollback_block())
    assert result.status != 0
    assert "NOT ROLLED BACK: .backup-before-X names no pinned backup" in result.output
    assert result.steps == ["cd /srv/ibp"]
    assert (root / "srv" / "ibp" / "data" / "data.db").read_text() == "live database\n"


@pytest.mark.parametrize("missing", ["file", "tag"])
def test_rollback_without_a_saved_tag_changes_nothing(tmp_path, missing):
    """No saved .env, or one naming no tag, stops before anything else."""
    root = sandbox(tmp_path)
    saved = root / "srv" / "ibp" / ".env.pre-X"
    if missing == "file":
        saved.unlink()
    else:
        saved.write_text("SOMETHING=else\n")
    result = run_block(root, rollback_block())
    assert result.status != 0 and "NOT ROLLED BACK" in result.output
    assert result.steps == ["cd /srv/ibp"]


@pytest.mark.parametrize("output", ["", "not ok", "ok\nok", "*** in database main ***"])
def test_rollback_needs_exactly_ok_from_the_integrity_check(tmp_path, output):
    """Anything but exactly "ok" stops the rollback before a timer or a
    container is stopped, so the running version stays up."""
    root = sandbox(tmp_path)
    result = run_block(root, rollback_block(), env={"SQLITE_OUT": output})
    assert result.status != 0
    assert not [step for step in result.steps if step.split()[0] in {"mv", "install"}]
    assert not [s for s in result.steps if s.startswith(("systemctl", "docker"))]
    assert "NOT ROLLED BACK: the backup failed its integrity check" in result.output
    assert (root / "srv" / "ibp" / "data" / "data.db").read_text() == "live database\n"


def test_rollback_checks_the_backup_before_stopping_anything(tmp_path):
    """A backup that doesn't decompress stops the rollback with the running
    version still up: no timer stopped, no container taken down."""
    clean = run_block(sandbox(tmp_path / "clean"), rollback_block()).steps
    root = sandbox(tmp_path / "failed")
    zstd = next(n for n, step in enumerate(clean) if step.startswith("zstd")) + 1
    result = run_block(root, rollback_block(), zstd)
    assert result.status != 0
    assert "NOT ROLLED BACK: the backup did not decompress" in result.output
    assert not [s for s in result.steps if s.startswith(("systemctl", "docker"))]


def test_rollback_refuses_to_run_as_another_user(tmp_path):
    """Run as root (whose home has another lock), it changes nothing."""
    root = sandbox(tmp_path)
    result = run_block(root, "id() { echo 0; }\n" + rollback_block())
    assert result.status != 0
    assert "run this block as the owner of" in result.output
    assert result.steps == ["cd /srv/ibp"]


# Each block with the steps that must come after its drain. The rollback and
# the upgrade take the lock before they touch a timer, so before the drain.
DRAINING = [
    pytest.param(rollback_block, ("compose down",), id="rollback"),
    pytest.param(
        upgrade_block,
        ("systemctl start ibp-backup.service", "mv .env.next"),
        id="upgrade",
    ),
    *(
        pytest.param(
            lambda readme=readme: pre_upgrade_block(readme),
            ("install -D",),
            id=readme,
        )
        for readme in RUNBOOKS
    ),
]


@pytest.mark.parametrize("block, later", DRAINING)
@pytest.mark.parametrize(
    "env", [{"STATE": "activating"}, {"STATE": "active"}, {"CONTAINERS": "abc123"}]
)
def test_drain_waits_while_a_sync_runs(tmp_path, block, later, env):
    """A sync still running (the service active or activating, or a one-off
    container) keeps the drain waiting: with a stand-in that never stops,
    the block never gets past it."""
    root = fresh(tmp_path, block(), "busy")
    (tmp_path / "count").write_text("0\n")
    (tmp_path / "log").write_text("")
    script = PRELUDE + script_for(block(), root)
    result = subprocess.run(
        ["timeout", "2", "bash", "-c", script],
        text=True,
        capture_output=True,
        check=False,
        cwd=root,
        env={
            "HOME": str(root / "home"),
            "PATH": "/usr/bin:/bin",
            "COUNT": str(tmp_path / "count"),
            "LOG": str(tmp_path / "log"),
            "FAIL_AT": "0",
            **env,
        },
    )
    assert result.returncode == 124  # still waiting when timed out
    log = (tmp_path / "log").read_text()
    # The upgrade's .env edit is on a copy, before the drain; the copy
    # replaces .env (mv .env.next-...) only after it.
    for step in later:
        assert step not in log


def test_upgrade_run_again_keeps_the_first_saved_tag(tmp_path):
    """The reported case: a failed pull after .env was edited, then a
    re-run. The saved .env still names the previous tag."""
    block = upgrade_block()
    root = without_upgrade_save(sandbox(tmp_path))
    steps = run_block(root, block).steps
    root = without_upgrade_save(sandbox(tmp_path / "retry"))
    pull = steps.index("docker compose pull") + 1
    assert run_block(root, block, pull).status != 0
    assert (root / "srv" / "ibp" / ".env").read_text() == "IBP_TAG=X\n"
    assert run_block(root, block).status == 0
    assert (root / "srv" / "ibp" / ".env.pre-X").read_text() == "IBP_TAG=v1.0.0\n"


def test_upgrade_refuses_a_saved_copy_naming_the_new_tag(tmp_path):
    """A saved .env already naming the new tag is refused before anything."""
    root = without_upgrade_save(sandbox(tmp_path))
    (root / "srv" / "ibp" / ".env.pre-X").write_text("IBP_TAG=X\n")
    result = run_block(root, upgrade_block())
    assert result.status != 0 and "NOT UPGRADED" in result.output
    assert not [s for s in result.steps if "compose" in s or "systemctl stop" in s]


DISABLE = "systemctl disable --now ibp-shipment-sync.timer"
ENABLE = "systemctl enable ibp-shipment-sync.timer"
START = "systemctl start ibp-shipment-sync.timer"
HEALTH = "curl -fsS -o /dev/null http://localhost/api/health"
UPGRADE_ENV = Path("srv/ibp/.env")
MARKER = Path("srv/ibp/.backup-before-X")


def fresh_upgrade(tmp_path: Path, name: str) -> Path:
    """A sandbox before an upgrade."""
    return without_upgrade_save(sandbox(tmp_path / name))


def upgrade_steps(tmp_path: Path) -> list[str]:
    """The steps of a clean upgrade."""
    return run_block(fresh_upgrade(tmp_path, "clean"), upgrade_block()).steps


@pytest.mark.parametrize(
    "enabled, active, put_back",
    [
        ("enabled", "active", [ENABLE, START]),
        ("enabled", "inactive", [ENABLE]),
        ("disabled", "inactive", []),
    ],
)
def test_upgrade_disables_the_timer_and_puts_it_back_once_healthy(
    tmp_path, enabled, active, put_back
):
    """The timer is disabled (so not even a reboot starts a sync) until the
    new version is up, healthy and answering; then it is enabled and
    started only as it was, even when that took a re-run (its state is kept
    from the first)."""
    env = {"TIMER_ENABLED": enabled, "TIMER_STATE": active}
    root = fresh_upgrade(tmp_path, "run")
    steps = run_block(root, upgrade_block(), env=env).steps
    assert DISABLE in steps
    after = steps[steps.index(HEALTH) + 1 :]
    assert [s for s in after if s in (ENABLE, START)] == put_back
    assert steps.index("docker compose up -d --wait") < steps.index(HEALTH)
    # A re-run after a failed pull sees the timer disabled and stopped, but
    # puts back what the first run recorded.
    retry = fresh_upgrade(tmp_path, "retry")
    run_block(retry, upgrade_block(), steps.index("docker compose pull") + 1, env)
    gone = {"TIMER_ENABLED": "disabled", "TIMER_STATE": "inactive"}
    again = run_block(retry, upgrade_block(), env=gone).steps
    assert [s for s in again if s in (ENABLE, START)] == put_back
    probe = fresh_upgrade(tmp_path, "probe")
    run_block(probe, upgrade_block(), env={"PROBE": "docker compose pull"})
    assert (tmp_path / "probe" / "probe").read_text() == "refused\n"


@pytest.mark.parametrize("step", ["docker compose up -d --wait", HEALTH])
def test_upgrade_leaves_the_timer_disabled_unless_healthy(tmp_path, step):
    """If the new version doesn't come up healthy, the timer stays disabled
    and the message says not to start it."""
    clean = upgrade_steps(tmp_path)
    root = fresh_upgrade(tmp_path, "failed")
    result = run_block(root, upgrade_block(), clean.index(step) + 1)
    assert result.status != 0
    assert DISABLE in result.steps
    assert not [s for s in result.steps if s in (ENABLE, START)]
    assert ".env names X and the shipment timer is disabled" in result.output
    assert "don't start the timer before the new version is healthy" in result.output


@pytest.mark.parametrize(
    "edited, shell, owner",
    [
        ("", {}, "1000 -g 1000"),
        ("IBP_UID=1001\nIBP_GID=1002\n", {}, "1001 -g 1002"),
        ("IBP_UID=\"1001\"\nIBP_GID='1002'\n", {}, "1001 -g 1002"),
        ("  IBP_UID = 1001  # jstarr\r\nIBP_GID=1002\t\n", {}, "1001 -g 1002"),
        ("export IBP_UID=1001\nIBP_UID=1003\n", {}, "1003 -g 1000"),
        ("IBP_UID=\nIBP_GID=\n", {}, "1000 -g 1000"),
        # As compose does, the exported environment wins over .env.
        ("IBP_UID=1001\n", {"IBP_UID": "1005", "IBP_GID": ""}, "1005 -g 1000"),
        # An exported IBP_TAG naming the new tag is fine.
        ("", {"IBP_TAG": "X"}, "1000 -g 1000"),
    ],
)
def test_upgrade_switches_only_after_a_backup(tmp_path, edited, shell, owner):
    """The edited copy is checked before the timer is disabled; the backup
    comes after the drain and the lock, is pinned and named for the
    rollback, and only then the log owner (from IBP_UID/IBP_GID as compose
    gets them, else 1000) and the swap of the copy in as .env."""
    env = {"NANO_EXTRA": edited, **shell}
    root = fresh_upgrade(tmp_path, "run")
    result = run_block(root, upgrade_block(), env=env)
    assert result.status == 0, result.output
    install = f"install -d -o {owner} -m 0750 /srv/ibp/logs"
    steps = result.steps
    order = [
        "flock -n 9",
        "nano .env.next-X",
        DISABLE,
        "systemctl start ibp-backup.service",
        "mkdir -p /home/backups/ibp-pinned",
        install,
        "mv .env.next-X .env",
        "docker compose pull",
        "docker compose up -d --wait",
        HEALTH,
        ENABLE,
    ]
    positions = [steps.index(step) for step in order]
    assert positions == sorted(positions)
    assert (root / UPGRADE_ENV).read_bytes() == f"IBP_TAG=X\n{edited}".encode()
    assert not (root / "srv" / "ibp" / ".env.next-X").exists()
    pinned = Path((root / MARKER).read_text().strip())
    assert pinned.parent == root / "home" / "backups" / "ibp-pinned"
    assert re.fullmatch(r"before-X-\d{4}-\d\d-\d\d_\d{6}\.db\.zst", pinned.name)
    # A copy, not the rotating backup itself.
    assert pinned.read_text() == "backup\n"
    assert (root / "home" / "backups" / "ibp" / "data-upgrade.db.zst").exists()
    assert f"Backup for a rollback: {pinned}" in result.output


def test_upgrade_takes_the_lock_before_it_touches_the_timer(tmp_path):
    """The reported case for the rollback, which the upgrade shared: a
    restore (or rollback) holding the lock has disabled the timers, so an
    upgrade recording the timer then would keep "disabled" as the state to
    put back. The upgrade takes the lock first: held, it stops having
    recorded and changed nothing; free, it holds it while it records and
    disables the timer."""
    held = fresh_upgrade(tmp_path, "held")
    (held / "home" / LOCK).parent.mkdir(parents=True)
    locker = subprocess.Popen(  # pylint: disable=consider-using-with
        ["flock", str(held / "home" / LOCK), "sleep", "5"]
    )
    try:
        subprocess.run(["sleep", "0.2"], check=True)
        result = run_block(held, upgrade_block())
    finally:
        locker.kill()
        locker.wait()
    assert result.status != 0
    assert "holds the sync's run lock; wait for it to finish" in result.output
    assert "nothing has changed" in result.output
    assert result.steps[-1] == "flock -n 9"
    assert not [s for s in result.steps if s.startswith(("systemctl", "docker"))]
    # Not even the copy of .env is opened: another upgrade holding the lock
    # may have checked it and be about to swap it in.
    assert not [s for s in result.steps if s.startswith(("nano", "cp"))]
    for name in (".shipment-timer-before-X", ".env.next-X", ".env.pre-X"):
        assert not (held / "srv" / "ibp" / name).exists(), name
    assert (held / UPGRADE_ENV).read_text() == "IBP_TAG=v1.0.0\n"
    for probe in ("systemctl show -p UnitFileState", DISABLE):
        name = probe.replace(" ", "_")
        run_block(fresh_upgrade(tmp_path, name), upgrade_block(), env={"PROBE": probe})
        assert (tmp_path / name / "probe").read_text() == "refused\n", probe


@pytest.mark.parametrize("step", [DISABLE, "systemctl start ibp-backup.service"])
def test_upgrade_stopped_before_the_switch_leaves_the_running_version(tmp_path, step):
    """A failed backup (or drain, or lock) leaves .env naming the running
    version, so a reboot runs the old image, and the log owner untouched;
    the message says so and how to resume the timer."""
    clean = upgrade_steps(tmp_path)
    root = fresh_upgrade(tmp_path, "failed")
    env = {"NANO_EXTRA": "IBP_UID=1001\n", "TIMER_STATE": "active"}
    result = run_block(root, upgrade_block(), clean.index(step) + 1, env)
    assert result.status != 0
    assert (root / UPGRADE_ENV).read_text() == "IBP_TAG=v1.0.0\n"
    assert not [s for s in result.steps if s.startswith(("install -d", "mv .env"))]
    assert not (root / "srv" / "ibp" / "logs").exists()
    assert ".env (still v1.0.0) and the log owner are unchanged" in result.output
    assert (
        "resume the timer: sudo systemctl enable ibp-shipment-sync.timer && "
        "sudo systemctl start ibp-shipment-sync.timer" in result.output
    )


@pytest.mark.parametrize("step", ["install -d", "mv .env.next-X .env"])
def test_upgrade_stopped_at_the_owner_says_how_to_put_it_back(tmp_path, step):
    """If setting the log owner or the swap fails, .env is unchanged and the
    message gives the command to put the old owner back."""
    clean = upgrade_steps(tmp_path)
    root = fresh_upgrade(tmp_path, "failed")
    logs = root / "srv" / "ibp" / "logs"
    logs.mkdir()
    old = f"{logs.stat().st_uid}:{logs.stat().st_gid}"
    at = next(i for i, s in enumerate(clean) if s.startswith(step)) + 1
    result = run_block(root, upgrade_block(), at)
    assert result.status != 0
    assert (root / UPGRADE_ENV).read_text() == "IBP_TAG=v1.0.0\n"
    output = unique(result.output, root)
    assert ".env unchanged (still v1.0.0)" in output
    assert f"put the owner back (sudo chown -R {old} /srv/ibp/logs)" in output


def test_upgrade_run_again_after_the_switch_only_finishes(tmp_path):
    """Once .env names the new tag, a re-run takes no new backup (the
    marker still names the one from before the swap), doesn't edit, and
    finishes: pull, start, health, timer."""
    clean = upgrade_steps(tmp_path)
    root = fresh_upgrade(tmp_path, "retry")
    run_block(root, upgrade_block(), clean.index("docker compose pull") + 1)
    marker = (root / MARKER).read_text()
    again = run_block(root, upgrade_block())
    assert again.status == 0, again.output
    assert "Finishing: .env already names X" in again.output
    for step in ("nano", "systemctl start ibp-backup.service", "mv .env", "install -d"):
        assert not [s for s in again.steps if s.startswith(step)], step
    assert again.steps.index("docker compose up -d --wait") < again.steps.index(ENABLE)
    assert (root / MARKER).read_text() == marker


@pytest.mark.parametrize(
    "live",
    [
        'IBP_TAG="X"\n',
        "IBP_TAG=X  # the new release\n",
        "export IBP_TAG=X\n",
        "IBP_TAG=v1.0.0\nIBP_TAG='X'\n",
    ],
)
def test_upgrade_reads_the_live_tag_as_compose_does(tmp_path, live):
    """However .env writes the new tag after the switch, a re-run sees the
    switch and only finishes: no new backup, the marker kept."""
    clean = upgrade_steps(tmp_path)
    root = fresh_upgrade(tmp_path, "retry")
    run_block(root, upgrade_block(), clean.index("docker compose pull") + 1)
    (root / UPGRADE_ENV).write_text(live)
    marker = (root / MARKER).read_text()
    again = run_block(root, upgrade_block())
    assert again.status == 0, again.output
    assert "Finishing: .env already names X" in again.output
    assert "systemctl start ibp-backup.service" not in again.steps
    assert (root / MARKER).read_text() == marker


@pytest.mark.parametrize("broken", ["no marker", "no file", "empty file"])
def test_finishing_needs_the_pinned_backup(tmp_path, broken):
    """.env naming the new tag without a pinned backup from before the
    switch stops the block before anything runs."""
    clean = upgrade_steps(tmp_path)
    root = fresh_upgrade(tmp_path, "retry")
    run_block(root, upgrade_block(), clean.index("docker compose pull") + 1)
    pinned = Path((root / MARKER).read_text().strip())
    if broken == "no marker":
        (root / MARKER).unlink()
    elif broken == "no file":
        pinned.unlink()
    else:
        pinned.write_text("")
    again = run_block(root, upgrade_block())
    assert again.status != 0
    assert "NOT UPGRADED: .env already names X, but" in again.output
    assert "nothing has changed" in again.output
    assert not [s for s in again.steps if s.startswith(("docker", "systemctl", "curl"))]


def test_finishing_refuses_another_exported_tag(tmp_path):
    """The exported-IBP_TAG check applies when finishing too."""
    clean = upgrade_steps(tmp_path)
    root = fresh_upgrade(tmp_path, "retry")
    run_block(root, upgrade_block(), clean.index("docker compose pull") + 1)
    again = run_block(root, upgrade_block(), env={"IBP_TAG": "v9.9.9"})
    assert again.status != 0
    assert "IBP_TAG is exported as 'v9.9.9'" in again.output
    assert not [s for s in again.steps if s.startswith("docker")]


def test_upgrade_run_again_before_the_switch_pins_its_own_backup(tmp_path):
    """Each attempt that gets to the backup pins its own and names it."""
    clean = upgrade_steps(tmp_path)
    root = fresh_upgrade(tmp_path, "retry")
    run_block(root, upgrade_block(), clean.index("mv .env.next-X .env") + 1)
    (root / MARKER).write_text("/elsewhere/before-X-first.db.zst\n")
    again = run_block(root, upgrade_block())
    assert again.status == 0, again.output
    pinned = Path((root / MARKER).read_text().strip())
    assert pinned.parent == root / "home" / "backups" / "ibp-pinned" and pinned.exists()


def test_upgrade_says_what_a_failure_after_the_switch_left(tmp_path):
    """Once .env names the new tag, a failure says so and how to go on."""
    clean = upgrade_steps(tmp_path)
    root = fresh_upgrade(tmp_path, "failed")
    result = run_block(root, upgrade_block(), clean.index("docker compose pull") + 1)
    assert result.status != 0
    assert ".env names X and the shipment timer is disabled" in result.output
    assert "run this block again to finish, or roll back" in result.output


def test_backups_never_prune_the_pinned_one():
    """ibp-backup prunes only its own data-*.db.zst, not ibp-pinned/."""
    script = (TOPLEVEL / "scripts" / "backup" / "ibp-backup").read_text()
    assert "LOCAL_DIR=${IBP_BACKUP_DIR:-/home/jstarr/backups/ibp}" in script
    assert 'ls -1 "$LOCAL_DIR"/data-*.db.zst' in script
    assert "ibp-pinned" not in script


@pytest.mark.parametrize(
    "edited, shell",
    [
        ("IBP_UID=${SHIP_UID}\n", {}),
        ("IBP_GID=jstarr\n", {}),
        ("", {"IBP_UID": "abc"}),
        ("IBP_TAG=v0.0.1\n", {}),
        # Compose would deploy an exported IBP_TAG instead of the file's.
        ("", {"IBP_TAG": "v9.9.9"}),
    ],
)
def test_upgrade_stops_on_a_bad_copy_before_changing_anything(tmp_path, edited, shell):
    """An interpolated or named IBP_UID/IBP_GID, a copy naming another tag,
    or another IBP_TAG exported, stops the block, saying so, before the
    timer is disabled; fixed, a re-run goes on."""
    root = fresh_upgrade(tmp_path, "bad")
    result = run_block(root, upgrade_block(), env={"NANO_EXTRA": edited, **shell})
    assert result.status != 0
    assert "NOT UPGRADED: " in result.output and "nothing has changed" in result.output
    assert not [
        s for s in result.steps if "systemctl disable" in s or "install -d" in s
    ]
    assert (root / UPGRADE_ENV).read_text() == "IBP_TAG=v1.0.0\n"
    assert run_block(root, upgrade_block()).status == 0


def test_upgrade_ignores_an_unexported_shell_variable(tmp_path):
    """Only an exported IBP_UID reaches docker compose, so only that one
    counts."""
    root = fresh_upgrade(tmp_path, "run")
    result = run_block(root, "IBP_UID=1009\n" + upgrade_block())
    assert result.status == 0, result.output
    assert "install -d -o 1000 -g 1000 -m 0750 /srv/ibp/logs" in result.steps


def backfill_block(readme: str) -> str:
    """The re-evaluation's backfill block (steps 6 and 7)."""
    (block,) = [b for b in code_blocks(readme) if "# 6. Re-evaluate" in b]
    return block


@pytest.mark.parametrize("readme", RUNBOOKS)
@pytest.mark.parametrize(
    "statuses, started",
    [([1, 75], False), ([1, 2], False), ([1, 1, 0], True), ([0], True)],
)
def test_timer_starts_only_after_a_complete_backfill(
    tmp_path, readme, statuses, started
):
    """With the sync exiting ``statuses`` in turn, the timer is started only
    if the last run exited 0; otherwise the block says the timer is still
    stopped and exits non-zero."""
    answers = tmp_path / "answers"
    answers.write_text("\n".join(map(str, statuses)) + "\n")
    result = run_block(
        sandbox(tmp_path), backfill_block(readme), env={"ANSWERS": str(answers)}
    )
    assert len([s for s in result.steps if s.startswith("ibp-shipment-sync")]) == len(
        statuses
    )
    assert ("systemctl start ibp-shipment-sync.timer" in result.steps) is started
    assert ("TIMER STILL STOPPED" in result.output) is not started
    assert (result.status == 0) is started


@pytest.mark.parametrize("readme", RUNBOOKS)
def test_no_runbook_starts_the_timer_unconditionally(readme):
    """Every line starting or enabling the timer is a branch of an ``if``."""
    for block in code_blocks(readme):
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        for previous, line in zip(["", *lines], lines):
            if (
                "ibp-shipment-sync.timer" in line
                and ("systemctl start" in line or "systemctl enable" in line)
                and not line.startswith("echo ")  # a message naming the command
            ):
                assert line.startswith("if ") or previous.endswith("then"), line


@pytest.mark.parametrize("readme", RUNBOOKS)
def test_runbook_waits_for_activating_runs_and_installs_the_wrapper_first(readme):
    """The upgrade runbooks wait for a run that is still activating and for
    any one-off sync container, and install the new wrapper and service
    before the backfill, which comes before starting the timer."""
    text = (TOPLEVEL / readme).read_text()
    steps = [
        "sudo systemctl stop ibp-shipment-sync.timer",
        "systemctl show -p ActiveState --value ibp-shipment-sync.service",
        "active | activating",
        "--filter label=com.docker.compose.oneoff=True",
        "install -D -m755 ibp-shipment-sync ~/.local/bin/ibp-shipment-sync",
        "sudo systemctl daemon-reload",
        "--since 2025-11-01",
        "sudo systemctl start ibp-shipment-sync.timer",
    ]
    start = text.find("# 1. Stop the timer")
    positions = [text.find(step, start) for step in steps]
    assert -1 not in positions, dict(zip(steps, positions))
    assert positions == sorted(positions)


BACKUP_README = "scripts/backup/README.md"
RESTORE_MARKER = Path("srv/ibp/data/.restore-in-progress")
STOP_TIMERS = "systemctl disable --now ibp-shipment-sync.timer ibp-backup.timer"
ENABLE_TIMERS = "systemctl enable ibp-shipment-sync.timer ibp-backup.timer"
START_TIMERS = "systemctl start ibp-shipment-sync.timer ibp-backup.timer"
RECORD_TIMERS = "mv .timers-before-restore.new .timers-before-restore"
RESTORE_HEALTH = "curl -fs localhost/api/health"
RM_TIMERS = "rm -f .timers-before-restore"
# Both timers enabled and running, so the restore records them and puts
# them back.
TIMERS_ACTIVE = {"TIMER_STATE": "active"}


def restore_block() -> str:
    """The restore block of scripts/backup/README.md."""
    (block,) = [b for b in code_blocks(BACKUP_README) if "before-restore-" in b]
    return block


def restore_sandbox(tmp_path: Path, name: str) -> Path:
    """A sandbox with a fetched and checked backup in ~/restore."""
    root = sandbox(tmp_path / name)
    (root / "home" / "restore").mkdir()
    (root / "home" / "restore" / "data.db").write_text("restored database\n")
    return root


def run_restore(root: Path, fail_at: int = 0, env: Optional[dict] = None) -> Result:
    """The restore block run in ``root``, both timers running."""
    return run_block(root, restore_block(), fail_at, {**TIMERS_ACTIVE, **(env or {})})


def live_database_dirs(root: Path) -> list[Path]:
    """The directories holding the live database (as the sandbox made it)."""
    data = root / "srv" / "ibp" / "data"
    return [
        path.parent
        for path in data.glob("*/data.db")
        if path.read_text() == "live database\n"
    ]


def test_restore_block_is_valid_shell():
    """The restore block parses."""
    result = subprocess.run(
        ["bash", "-n"],
        input=restore_block(),
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_restore_swaps_the_database_and_starts_the_timers_once_healthy(tmp_path):
    """The lock taken, timers disabled, runs drained and the backend stopped
    before the live database moves; the timers are enabled and started
    again only after the backend answers on the restored one."""
    root = restore_sandbox(tmp_path, "run")
    result = run_restore(root)
    assert result.status == 0, result.output
    order = [
        "flock -n 9",
        RECORD_TIMERS,
        STOP_TIMERS,
        "docker ps -q --filter label=com.docker.compose.oneoff=True "
        "--filter label=com.docker.compose.service=ibp-backend",
        "docker compose stop ibp-backend",
        "mv data/data.db data/before-restore-UNIQUE/data.db",
        "mv data/data.db-wal data/before-restore-UNIQUE/data.db-wal",
        "install -m 0644 /home/restore/data-UNIQUE.db data/data.db",
        "docker compose start",
        RESTORE_HEALTH,
        ENABLE_TIMERS,
        START_TIMERS,
    ]
    positions = [result.steps.index(step) for step in order]
    assert positions == sorted(positions)
    srv = root / "srv" / "ibp"
    assert (srv / "data" / "data.db").read_text() == "restored database\n"
    assert not (srv / "data" / "data.db-wal").exists()
    (live,) = live_database_dirs(root)
    assert (live / "data.db-wal").read_text() == "live wal\n"
    assert not (root / RESTORE_MARKER).exists()
    assert not (srv / ".timers-before-restore").exists()
    assert f"RESTORED; the live database it replaced is in {live}" in result.output


@pytest.mark.parametrize(
    "enabled, active, put_back",
    [
        ("enabled", "inactive", [ENABLE_TIMERS]),
        ("disabled", "active", [START_TIMERS]),
        ("disabled", "inactive", []),
    ],
)
def test_restore_puts_the_timers_back_as_they_were(tmp_path, enabled, active, put_back):
    """Timers are enabled again only if they were enabled, and started
    only if they were running."""
    env = {"TIMER_ENABLED": enabled, "TIMER_STATE": active}
    result = run_restore(restore_sandbox(tmp_path, "run"), env=env)
    assert result.status == 0, result.output
    assert [
        s for s in result.steps if s.startswith(("systemctl start", "systemctl enable"))
    ] == put_back


@pytest.mark.parametrize("backup", ["missing", "empty", "not ok", ""])
def test_restore_checks_the_backup_before_stopping_anything(tmp_path, backup):
    """No backup in ~/restore, or one failing its integrity check, stops the
    block before a timer or the backend is touched."""
    root = restore_sandbox(tmp_path, "run")
    restored = root / "home" / "restore" / "data.db"
    env = {}
    if backup == "missing":
        restored.unlink()
    elif backup == "empty":
        restored.write_text("")
    else:
        env["SQLITE_OUT"] = backup
    result = run_restore(root, env=env)
    assert result.status != 0
    assert "NOT RESTORED" in result.output and "nothing was changed" in result.output
    assert not [s for s in result.steps if s.startswith(("systemctl", "docker"))]
    assert (root / "srv" / "ibp" / "data" / "data.db").read_text() == "live database\n"


def test_restore_refuses_to_run_as_another_user(tmp_path):
    """Run as root (whose home has another lock), it changes nothing."""
    root = restore_sandbox(tmp_path, "run")
    result = run_block(root, "id() { echo 0; }\n" + restore_block(), env=TIMERS_ACTIVE)
    assert result.status != 0
    assert "run this block as the owner of" in result.output
    assert result.steps == ["cd /srv/ibp"]


def test_restore_stops_at_its_first_failed_step(tmp_path):
    """Failing any step stops the block there with a non-zero status. Up to
    the lock it changes nothing and starts nothing. Once it holds the lock
    but before the live database is moved, it starts the backend again and
    puts back the timers it recorded; once it is moved, it starts nothing
    and says where the live database is."""
    clean = run_restore(restore_sandbox(tmp_path, "clean")).steps
    locked = clean.index("flock -n 9") + 1
    recorded = clean.index(RECORD_TIMERS) + 1
    for fail_at in range(1, len(clean) + 1):
        if clean[fail_at - 1].startswith("curl -fs -o /dev/null"):
            continue  # the health wait's probe: a failure is retried
        root = restore_sandbox(tmp_path, f"fail{fail_at}")
        failed = run_restore(root, fail_at)
        assert failed.status != 0, (fail_at, failed.output)
        assert failed.steps[:fail_at] == clean[:fail_at], (fail_at, failed.output)
        after = failed.steps[fail_at:]
        assert not [s for s in after if s.split()[0] in {"mv", "install", "mkdir"}]
        live = root / "srv" / "ibp" / "data" / "data.db"
        if live_database_dirs(root) or not live.exists():
            assert after == [], (fail_at, after)
            if "RESTORED;" not in failed.output:  # not only the timers failed
                assert "NOT RESTORED: the live database is in" in failed.output
        elif fail_at > locked:
            timers = [ENABLE_TIMERS, START_TIMERS] if fail_at > recorded else []
            assert after == ["docker compose start", *timers, RM_TIMERS], (
                fail_at,
                after,
            )
            assert "NOT RESTORED: nothing was changed" in failed.output
        else:
            assert after == [], (fail_at, after)


def test_restore_run_again_after_a_failure_ends_as_a_clean_run(tmp_path):
    """Failing at any step and running the block again ends in the state a
    clean run leaves, with the live database whole (data.db and its -wal)
    in one directory, never overwritten, and named at the end."""
    clean = restore_sandbox(tmp_path, "clean")
    steps = run_restore(clean).steps
    for fail_at in range(1, len(steps) + 1):
        root = restore_sandbox(tmp_path, f"retry{fail_at}")
        first = run_restore(root, fail_at)
        kept_before = kept(root)
        again = run_restore(root)
        assert again.status == 0, (fail_at, again.output)
        assert state(root) == state(clean), fail_at
        kept_after = kept(root)
        assert {path: kept_after.get(path) for path in kept_before} == kept_before
        (live,) = live_database_dirs(root)
        assert (live / "data.db-wal").read_text() == "live wal\n", fail_at
        assert not (root / "srv" / "ibp" / "data" / "data.db-wal").exists()
        if "RESTORED;" not in first.output:  # not only the timers failed
            assert f"the live database it replaced is in {live}" in again.output


def test_restore_never_starts_the_backend_once_an_attempt_moved_the_database(
    tmp_path,
):
    """The reported case: an attempt stops after moving data.db but not its
    -wal, and the next stops before moving anything (a sync holds the lock):
    the backend must not start on a data/ without the live database."""
    clean = run_restore(restore_sandbox(tmp_path, "clean")).steps
    root = restore_sandbox(tmp_path, "run")
    wal = next(n for n, step in enumerate(clean) if "data.db-wal" in step) + 1
    assert run_restore(root, wal).status != 0
    again = run_restore(root, clean.index("flock -n 9") + 1)
    assert again.status != 0
    assert "docker compose start" not in again.steps
    assert not [s for s in again.steps if s.startswith("systemctl start")]
    assert "NOT RESTORED: the live database is in" in again.output
    assert run_restore(root).status == 0
    (live,) = live_database_dirs(root)
    assert (live / "data.db-wal").read_text() == "live wal\n"


def test_restore_puts_the_live_database_back_by_restoring_it(tmp_path):
    """The backend doesn't come up on the restored database: with a copy of
    the live one in ~/restore, a re-run swaps it in, keeps the restored copy
    in a directory of its own, and names the live database's directory."""
    clean = run_restore(restore_sandbox(tmp_path, "clean")).steps
    root = restore_sandbox(tmp_path, "run")
    assert run_restore(root, clean.index(RESTORE_HEALTH) + 1).status != 0
    assert (root / RESTORE_MARKER).exists()
    (root / "home" / "restore" / "data.db").write_text("live copy\n")
    again = run_restore(root)
    assert again.status == 0, again.output
    data = root / "srv" / "ibp" / "data"
    assert (data / "data.db").read_text() == "live copy\n"
    (failed,) = data.glob("failed-restore-*")
    assert (failed / "data.db").read_text() == "restored database\n"
    (live,) = live_database_dirs(root)
    assert f"the live database it replaced is in {live}" in again.output


def test_restore_holds_the_sync_lock_through_the_swap(tmp_path):
    """A stand-in sync trying the run lock while the database is swapped and
    the backend starts is refused. A sync (or another restore) holding it
    stops the block before it stops, disables or starts anything: a second
    restore must not start the backend while the first swaps the database."""
    for probe in ("mv data/data.db", "install -m 0644", "docker compose start"):
        name = probe.replace(" ", "_")
        result = run_restore(restore_sandbox(tmp_path, name), env={"PROBE": probe})
        assert result.status == 0, result.output
        tries = (tmp_path / name / "probe").read_text().split()
        assert tries and set(tries) == {"refused"}, probe
    held = restore_sandbox(tmp_path, "held")
    (held / "home" / LOCK).parent.mkdir(parents=True)
    locker = subprocess.Popen(  # pylint: disable=consider-using-with
        ["flock", str(held / "home" / LOCK), "sleep", "5"]
    )
    try:
        subprocess.run(["sleep", "0.2"], check=True)
        result = run_restore(held)
    finally:
        locker.kill()
        locker.wait()
    assert result.status != 0
    assert "holds the sync's run lock; nothing was changed" in result.output
    assert result.steps[-1] == "flock -n 9"
    assert not [s for s in result.steps if s.startswith(("systemctl", "docker"))]
    assert not (held / "srv" / "ibp" / ".timers-before-restore").exists()
    assert (held / "srv" / "ibp" / "data" / "data.db").read_text() == "live database\n"


def test_restore_installs_the_copy_it_checked(tmp_path):
    """The reported case: another fetch (or a copy-back) replaces
    ~/restore/data.db while the block waits for a job to drain. The block
    installs the copy it checked, not the replacement."""
    replace = (
        "docker() {\n"
        '  step docker "$@" || return 1\n'
        '  if [ "$1" = ps ]; then printf \'%s\' "${CONTAINERS:-}"; fi\n'
        '  if [ "$*" = "compose stop ibp-backend" ]; then\n'
        "    printf 'another backup\\n' > \"$HOME/restore/data.db\"\n"
        "  fi\n"
        "}\n"
    )
    root = restore_sandbox(tmp_path, "run")
    result = run_block(root, replace + restore_block(), env=TIMERS_ACTIVE)
    assert result.status == 0, result.output
    data = root / "srv" / "ibp" / "data"
    assert (data / "data.db").read_text() == "restored database\n"


def test_restore_holds_the_sync_lock_until_the_timers_are_back(tmp_path):
    """The reported case: a second restore taking the lock as the first
    enables the timers could disable them, then have the first start them
    during its swap and delete the record it relies on. The lock is held
    until the timers and their record are dealt with."""
    for probe in (ENABLE_TIMERS, START_TIMERS, RM_TIMERS):
        name = probe.replace(" ", "_")
        result = run_restore(restore_sandbox(tmp_path, name), env={"PROBE": probe})
        assert result.status == 0, result.output
        tries = (tmp_path / name / "probe").read_text().split()
        assert tries == ["refused"], probe


@pytest.mark.parametrize("tables", ["0", "4", ""])
def test_restore_needs_the_core_tables(tmp_path, tables):
    """A backup without IBP's core tables (an empty database passes
    integrity_check) stops the block before anything is touched."""
    root = restore_sandbox(tmp_path, "run")
    result = run_restore(root, env={"SQLITE_TABLES": tables})
    assert result.status != 0
    assert "core tables; nothing was changed" in result.output
    assert not [
        s for s in result.steps if s.startswith(("systemctl", "docker", "flock"))
    ]
    assert (root / "srv" / "ibp" / "data" / "data.db").read_text() == "live database\n"


@pytest.mark.parametrize("tables", ["0", "4", ""])
def test_rollback_needs_the_core_tables(tmp_path, tables):
    """The rollback refuses a backup without IBP's core tables with the
    running version still up."""
    root = sandbox(tmp_path)
    result = run_block(root, rollback_block(), env={"SQLITE_TABLES": tables})
    assert result.status != 0
    assert "core tables; nothing was changed" in result.output
    assert not [s for s in result.steps if s.startswith(("systemctl", "docker"))]
    assert (root / "srv" / "ibp" / "data" / "data.db").read_text() == "live database\n"
    assert (root / "srv" / "ibp" / ".env").read_text() == "IBP_TAG=v1.0.0\n"


def fetch_block() -> str:
    """The fetch block of scripts/backup/README.md, for the sandbox's backup."""
    (block,) = [b for b in code_blocks(BACKUP_README) if 'rclone copy "gdrive' in b]
    return block.replace("data-YYYY-MM-DD_HHMM.db.zst", "data-X.db.zst")


def test_fetch_puts_the_backup_in_restore(tmp_path):
    """A fetch that succeeds leaves the chosen backup as ~/restore/data.db,
    replacing an earlier restore's."""
    root = sandbox(tmp_path)
    (root / "home" / "restore").mkdir()
    (root / "home" / "restore" / "data.db").write_text("an earlier restore\n")
    result = run_block(root, fetch_block())
    assert result.status == 0, result.output
    assert (root / "home" / "restore" / "data.db").read_text() == "backup database\n"


@pytest.mark.parametrize("step", ["rclone", "zstd"])
def test_a_failed_fetch_leaves_nothing_to_restore(tmp_path, step):
    """The reported case: the fetch fails (the backup pruned, Drive down)
    with an earlier restore's data.db in ~/restore. The block stops, no
    data.db is left, and the restore block then refuses to run."""
    clean = run_block(sandbox(tmp_path / "clean"), fetch_block()).steps
    root = restore_sandbox(tmp_path, "run")
    restored = root / "home" / "restore" / "data.db"
    restored.write_text("an earlier restore\n")
    at = next(n for n, s in enumerate(clean) if s.startswith(step)) + 1
    result = run_block(root, fetch_block(), at)
    assert result.status != 0
    assert "NOT FETCHED" in result.output
    assert not restored.exists()
    refused = run_restore(root)
    assert refused.status != 0 and "is missing or empty" in refused.output
    assert (root / "srv" / "ibp" / "data" / "data.db").read_text() == "live database\n"


def test_a_fetch_that_cannot_set_up_restore_deletes_nothing_where_it_runs(tmp_path):
    """The reported case: ~/restore is a file, so it can't be made a
    directory, and the fetch is run from /srv/ibp/data. The block stops
    before its rm, and the live database is untouched."""
    root = sandbox(tmp_path)
    (root / "home" / "restore").write_text("not a directory\n")
    data = root / "srv" / "ibp" / "data"
    result = run_block(root, fetch_block(), cwd=data)
    assert result.status != 0
    assert "NOT FETCHED" in result.output
    assert not [s for s in result.steps if s.startswith(("rm", "rclone", "zstd"))]
    assert (data / "data.db").read_text() == "live database\n"
    assert (data / "data.db-wal").read_text() == "live wal\n"


def copy_back_block() -> str:
    """The block that copies the live database back to ~/restore."""
    (block,) = [b for b in code_blocks(BACKUP_README) if ".backup '$HOME/restore" in b]
    return block


def test_copy_back_reunites_the_live_database_with_its_wal_first(tmp_path):
    """The reported case: a restore stopped after moving data.db but before
    its -wal. Copying the live data.db alone would miss the writes its WAL
    holds: the block moves the -wal beside it before the copy, and the
    restore block run again then swaps the copy in."""
    clean = run_restore(restore_sandbox(tmp_path, "clean")).steps
    root = restore_sandbox(tmp_path, "run")
    wal = next(n for n, step in enumerate(clean) if "data.db-wal" in step) + 1
    assert run_restore(root, wal).status != 0
    data = root / "srv" / "ibp" / "data"
    assert (data / "data.db-wal").exists() and not (data / "data.db").exists()
    result = run_block(root, copy_back_block())
    assert result.status == 0, result.output
    move = "mv data/data.db-wal data/before-restore-UNIQUE/data.db-wal"
    copy = next(n for n, s in enumerate(result.steps) if ".backup" in s)
    assert result.steps.index(move) < copy
    assert result.steps[copy].startswith("sqlite3 data/before-restore-UNIQUE/data.db ")
    (live,) = live_database_dirs(root)
    assert (live / "data.db-wal").read_text() == "live wal\n"
    assert not (data / "data.db-wal").exists()
    (root / "home" / "restore" / "data.db").write_text("live copy\n")
    again = run_restore(root)
    assert again.status == 0, again.output
    assert (data / "data.db").read_text() == "live copy\n"
    assert (live / "data.db-wal").read_text() == "live wal\n"


def test_copy_back_refuses_while_the_lock_is_held(tmp_path):
    """The reported case: a copy-back moving the live database's side files
    while a restore moves them too. Holding the sync's run lock, a restore
    (or anything else) stops it before it moves or copies anything."""
    clean = run_restore(restore_sandbox(tmp_path, "clean")).steps
    root = restore_sandbox(tmp_path, "run")
    wal = next(n for n, step in enumerate(clean) if "data.db-wal" in step) + 1
    assert run_restore(root, wal).status != 0
    lock = root / "home" / LOCK
    locker = subprocess.Popen(  # pylint: disable=consider-using-with
        ["flock", str(lock), "sleep", "5"]
    )
    try:
        subprocess.run(["sleep", "0.2"], check=True)
        result = run_block(root, copy_back_block())
    finally:
        locker.kill()
        locker.wait()
    assert result.status != 0
    assert "holds the sync's run lock; nothing was changed" in result.output
    assert result.steps[-1] == "flock -n 9"
    data = root / "srv" / "ibp" / "data"
    assert (data / "data.db-wal").read_text() == "live wal\n"
    assert (root / "home" / "restore" / "data.db").read_text() == "restored database\n"


def test_copy_back_needs_the_restore_marker(tmp_path):
    """Without a restore in progress it changes nothing."""
    root = restore_sandbox(tmp_path, "run")
    result = run_block(root, copy_back_block())
    assert result.status != 0 and "NOT COPIED" in result.output
    assert result.steps[-1] == "flock -n 9"
    assert (root / "home" / "restore" / "data.db").read_text() == "restored database\n"


def test_copy_back_reads_the_marker_only_under_the_lock(tmp_path):
    """The reported case: a restore run again finishes, removing its marker,
    while the copy-back waits to take the lock. Reading the marker only once
    it holds the lock, the copy-back sees no restore stopped part-way and
    copies nothing, so the next restore can't undo the finished one."""
    clean = run_restore(restore_sandbox(tmp_path, "clean")).steps
    root = restore_sandbox(tmp_path, "run")
    wal = next(n for n, step in enumerate(clean) if "data.db-wal" in step) + 1
    assert run_restore(root, wal).status != 0
    # The retry finishes just before the copy-back gets the lock.
    meanwhile = (
        "flock() { command rm -f /srv/ibp/data/.restore-in-progress; "
        'step flock "$@" && command flock "$@"; }\n'
    )
    result = run_block(root, meanwhile + copy_back_block())
    assert result.status != 0
    assert "NOT COPIED: data/.restore-in-progress names no directory" in result.output
    assert not [s for s in result.steps if s.startswith(("mv", "rm", "sqlite3"))]
    assert (root / "home" / "restore" / "data.db").read_text() == "restored database\n"


def test_restored_copy_stays_with_its_wal_across_interrupted_retries(tmp_path):
    """The reported case: the backend wrote a WAL on a restored copy that
    then failed its health check; the next attempt stops after moving that
    WAL aside, the one after before clearing its record. The copy and its
    WAL still end in the same failed-restore directory."""

    def failed_health(name: str) -> Path:
        clean = run_restore(restore_sandbox(tmp_path, f"{name}-clean")).steps
        root = restore_sandbox(tmp_path, name)
        assert run_restore(root, clean.index(RESTORE_HEALTH) + 1).status != 0
        (root / "srv" / "ibp" / "data" / "data.db-wal").write_text("restored wal\n")
        (root / "home" / "restore" / "data.db").write_text("second backup\n")
        return root

    steps = run_restore(failed_health("reference")).steps
    root = failed_health("run")
    main = steps.index("mv data/data.db data/failed-restore-UNIQUE/data.db") + 1
    assert run_restore(root, main).status != 0
    record = steps.index("rm -f data/.failed-restore-in-progress") + 1
    # This attempt has no data.db to move: its record clearing comes sooner.
    assert run_restore(root, record - 1).status != 0
    assert run_restore(root).status == 0
    data = root / "srv" / "ibp" / "data"
    (failed,) = data.glob("failed-restore-*")
    assert (failed / "data.db").read_text() == "restored database\n"
    assert (failed / "data.db-wal").read_text() == "restored wal\n"
    assert not (data / ".failed-restore-in-progress").exists()
    assert (data / "data.db").read_text() == "second backup\n"


def test_rollback_reads_the_tag_from_env_not_the_shell(tmp_path):
    """The reported case: IBP_TAG exported as the new tag (the upgrade
    allows it) would make compose start the new version on the rolled-back
    .env. The block unsets it: compose sees no exported IBP_TAG."""
    tags = tmp_path / "tags"
    spy = (
        "docker() {\n"
        '  if [ "$1" = compose ]; then printf \'%s\\n\' "${IBP_TAG-unset}" >> "$TAGS"; fi\n'
        '  step docker "$@" || return 1\n'
        '  if [ "$1" = ps ]; then printf \'%s\' "${CONTAINERS:-}"; fi\n'
        "}\n"
    )
    root = sandbox(tmp_path)
    result = run_block(
        root, spy + rollback_block(), env={"IBP_TAG": "X", "TAGS": str(tags)}
    )
    assert result.status == 0, result.output
    assert set(tags.read_text().split()) == {"unset"}


def config_sandbox(tmp_path: Path, name: str) -> Path:
    """A sandbox whose upgrade replaced compose.yaml and nginx.conf."""
    root = sandbox(tmp_path / name)
    srv = root / "srv" / "ibp"
    for file in ("compose.yaml", "nginx.conf"):
        (srv / file).write_text(f"new {file}\n")
        (srv / f"{file}.pre-X").write_text(f"old {file}\n")
    return root


def test_rollback_puts_back_the_configs_the_upgrade_kept(tmp_path):
    """compose.yaml and nginx.conf go back with .env, before the containers
    start; the replaced ones are kept with the database."""
    root = config_sandbox(tmp_path, "run")
    result = run_block(root, rollback_block())
    assert result.status == 0, result.output
    srv = root / "srv" / "ibp"
    for file in ("compose.yaml", "nginx.conf"):
        assert (srv / file).read_text() == f"old {file}\n"
        assert (srv / f"{file}.pre-X").read_text() == f"old {file}\n"
    (aside,) = (srv / "data").glob("before-rollback-*")
    assert (aside / "compose.yaml").read_text() == "new compose.yaml\n"
    assert (aside / "nginx.conf").read_text() == "new nginx.conf\n"
    assert result.steps.index("mv compose.yaml.restoring compose.yaml") < (
        result.steps.index("docker compose up -d --wait")
    )


def test_rollback_with_configs_run_again_after_a_failure_ends_restored(tmp_path):
    """Failing at any step and running the block again ends with the old
    configs in place and the first kept copies of the new ones untouched."""
    steps = run_block(config_sandbox(tmp_path, "clean"), rollback_block()).steps
    for fail_at in range(1, len(steps) + 1):
        root = config_sandbox(tmp_path, f"retry{fail_at}")
        run_block(root, rollback_block(), fail_at)
        kept_before = {
            path: path.read_text()
            for path in (root / "srv" / "ibp" / "data").glob("before-rollback-*/*.*")
        }
        assert run_block(root, rollback_block()).status == 0, fail_at
        srv = root / "srv" / "ibp"
        assert (srv / "compose.yaml").read_text() == "old compose.yaml\n", fail_at
        assert (srv / "nginx.conf").read_text() == "old nginx.conf\n", fail_at
        assert not list(srv.glob("*.restoring")), fail_at
        for path, text in kept_before.items():
            assert path.read_text() == text, (fail_at, path)


def test_rollback_refuses_an_empty_kept_config(tmp_path):
    """An empty compose.yaml.pre-<tag> stops the rollback with nothing
    stopped or changed."""
    root = config_sandbox(tmp_path, "run")
    (root / "srv" / "ibp" / "compose.yaml.pre-X").write_text("")
    result = run_block(root, rollback_block())
    assert result.status != 0
    assert "compose.yaml.pre-X is empty; nothing was changed" in result.output
    assert not [s for s in result.steps if s.startswith(("systemctl", "docker"))]
    assert (root / "srv" / "ibp" / "compose.yaml").read_text() == "new compose.yaml\n"


def test_quick_rollback_puts_back_env_and_configs_and_starts_the_old_version(tmp_path):
    """Without a migration: the kept configs and .env go back, then the old
    version starts under the sync's run lock."""
    root = config_sandbox(tmp_path, "run")
    srv = root / "srv" / "ibp"
    probe = run_block(root, quick_rollback_block(), env={"PROBE": "docker compose up"})
    assert probe.status == 0, probe.output
    assert (tmp_path / "run" / "probe").read_text() == "refused\n"
    assert (srv / ".env").read_text() == "IBP_TAG=v0.9.0\n"
    assert (srv / "compose.yaml").read_text() == "old compose.yaml\n"
    assert (srv / "data" / "data.db").read_text() == "live database\n"
    steps = probe.steps
    assert steps.index("flock -n 9") < steps.index("cp -p .env.pre-X .env")
    assert steps.index("cp -p .env.pre-X .env") < steps.index(
        "docker compose up -d --wait"
    )


@pytest.mark.parametrize(
    "record", ["data/.restore-in-progress", "data/.rollback-in-progress", None]
)
def test_quick_rollback_never_starts_the_backend_without_the_live_database(
    tmp_path, record
):
    """The reported case: a restore stopped after moving data.db aside. The
    quick rollback would start the backend on an empty data/, which creates
    a fresh database: it stops with nothing changed instead."""
    root = sandbox(tmp_path)
    data = root / "srv" / "ibp" / "data"
    (data / "data.db").unlink()
    if record:
        (data / "before-restore-1-1").mkdir()
        (root / "srv" / "ibp" / record).write_text("data/before-restore-1-1\n")
    result = run_block(root, quick_rollback_block())
    assert result.status != 0
    assert "NOT ROLLED BACK" in result.output and "nothing was changed" in result.output
    assert not [s for s in result.steps if s.startswith(("cp", "docker"))]
    assert (root / "srv" / "ibp" / ".env").read_text() == "IBP_TAG=v1.0.0\n"
    assert not (data / "data.db").exists()


def test_quick_rollback_waits_for_a_restore_holding_the_lock(tmp_path):
    """A restore (or anything else) holding the lock stops it before it
    changes a file or starts a container."""
    root = sandbox(tmp_path)
    (root / "home" / LOCK).parent.mkdir(parents=True)
    locker = subprocess.Popen(  # pylint: disable=consider-using-with
        ["flock", str(root / "home" / LOCK), "sleep", "5"]
    )
    try:
        subprocess.run(["sleep", "0.2"], check=True)
        result = run_block(root, quick_rollback_block())
    finally:
        locker.kill()
        locker.wait()
    assert result.status != 0
    assert "holds the sync's run lock; nothing was changed" in result.output
    assert result.steps[-1] == "flock -n 9"
    assert (root / "srv" / "ibp" / ".env").read_text() == "IBP_TAG=v1.0.0\n"
