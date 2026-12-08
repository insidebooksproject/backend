# Shipping digest

On-demand tool on ibp-server for the monthly shipping digest: one month's
packages, weight and postage by destination (see [Shipping
digest](../../README.md#shipping-digest)), and the facility registry that
sorts labels with no unit into those destinations (see [Facility
keys](../../README.md#facility-keys)).

`ibp-shipping-digest` runs `python -m ibp.shipping_digest`, `python -m
ibp.shipping_digest_pdf` or `python -m ibp.facility_registry` in a one-off
backend container (`docker compose run
--rm` in `/srv/ibp`), so it uses the deployed image and database. Python 3
stdlib only. There is no timer and no Healthchecks check: the
`/ibp-shipping-digest` skill (meta repo) runs it on demand, over SSH.

## Commands

Stdout is one JSON document (for `pdf`, one PDF; nothing on a failure);
compose, the database bootstrap and errors write to stderr.

| Command | Runs | Prints |
|---|---|---|
| `report --month YYYY-MM` | `ibp.shipping_digest` (reads only) | the month's digest |
| `pdf` | `ibp.shipping_digest_pdf` (reads only stdin) | the PDF of the `report` document on stdin |
| `undecided [--limit N] [--no-address]` | `ibp.facility_registry` | the undecided keys with labels, most mailed postage first (`--limit` 1 to 500, default 100), each with its newest label's address as EasyPost has it now, unless `--no-address` |
| `decide KEY CATEGORY --by BY [--name NAME] [--note NOTE]` | `ibp.facility_registry` | `{"decided": row}` |
| `decide-batch --by BY` | `ibp.facility_registry` | many decisions from a JSON list on stdin, in one run ([below](#decide-batch)): `{"counts": ..., "results": [...]}` |
| `change KEY CATEGORY --by BY [--name NAME] [--note NOTE]` | `ibp.facility_registry` | `{"changed": ..., "facility": row}` |
| `show KEY` | `ibp.facility_registry` | `{"facility": row}` with what its labels mailed |
| `list [--category CATEGORY]` | `ibp.facility_registry` | `{"count": n, "facilities": [row]}`, the decided keys |

Every argument is checked by the wrapper before anything runs, against the
same rules as `ibp/facilities.py` and `ibp/shipping_digest.py` (and `decide-batch`'s
stdin, [below](#decide-batch)): `--month`
is `YYYY-MM` from 2020 to 2100 and already started (America/Chicago), so a
month the digest would refuse never starts a container; `KEY` is 16
lowercase hex digits;
`CATEGORY` is one of `tdcj`, `federal`, `county_jail`, `ice`,
`state_prison`, `other_institution`, `private` (and, for `change` only,
`undecided`); `--name` (letters, digits, space and `.,&()/-`, up to 80) is
required for an institution and refused for `private` or `undecided`;
`--by` is a lowercase name; `--note` is plain text up to 200, for an
institution only (free text about a home could hold its address). The module's
command line is rebuilt from the checked values, never passed through.
`pdf` takes no argument: its stdin must be a JSON object of at most 1 MiB
(else exit 65 before anything runs), and is handed to the module on the
container's stdin, so the PDF shows the figures of the very document the
caller checked:

```sh
ibp-shipping-digest report --month 2026-11 > 2026-11.json
ibp-shipping-digest pdf < 2026-11.json > 2026-11.pdf
```

### decide-batch

Each `decide` starts its own container (and database bootstrap), about 40
s on the Pi. `decide-batch --by BY` decides many undecided keys in one
container. Its stdin is a JSON list of 1 to 500 decisions, at most 1 MiB:

```json
[
  {"key": "3f9c0a1b2c3d4e5f", "category": "county_jail",
   "name": "Example County Jail", "note": "named on the label"},
  {"key": "0123456789abcdef", "category": "private"}
]
```

Each decision is an object of `key` and `category`, with `name` and `note`
as `decide`'s `--name` and `--note` (left out, or `null`, when there is
none) and no other field; `--by` covers the whole batch. Every decision is
checked by the wrapper, and again by the module, with the same rules as
`decide`'s arguments (a `private` decision takes no name and no note), and
no key may be given twice. If any decision is bad the whole batch is
refused, exit 64, before anything runs or is written; the message names the
decision's number, never a value. The wrapper hands the module a list
rebuilt from the checked values on the container's stdin, so a name or a
note never passes through a shell.

Then each key is decided in turn exactly as `decide` would, on its own: an
institution re-reads its address from EasyPost, and a decision made
meanwhile is never overwritten. A key refused or failed doesn't stop the
rest. Stdout is one document whatever the outcomes, the results in the
order given:

```json
{
  "counts": {"decided": 1, "refused": 1, "failed": 0},
  "results": [
    {"key": "3f9c0a1b2c3d4e5f", "outcome": "decided", "decided": {"key": "3f9c0a1b2c3d4e5f", "...": "..."}},
    {"key": "0123456789abcdef", "outcome": "refused", "error": "already decided; use change"}
  ]
}
```

A `refused` or `failed` result's `error` is what `decide` would have said
on stderr for that key (fixed text, no address). The exit status is 0 if
every key was decided, 3 if any was refused and none failed, and 1 if any
failed; the EasyPost key is needed only when the batch has an institution,
and without it (exit 2) nothing is decided.

## Privacy

Only `undecided` shows address lines (company, street, city, state, ZIP),
read from EasyPost by the label's id at that moment (GET only), so a key
can be decided; the name line is never read. An address is stored only
when a decision makes the key an institution, as the facility's plain
address under the name the decision gives it. A `private` key keeps no
name, no address and no note, and is never shown with an address again. `report` prints no
key, address or recipient: only unit and institution names. The one-off
container runs with Docker's logging driver `none` (a compose override the
wrapper writes for each run and removes after it), so the address lines
`undecided` prints reach the caller over the attached stream only and are
never written to Docker's json-file container log.

## Exit status

- 0: ok (`decide-batch`: every key decided).
- 1: a database or EasyPost failure, or EasyPost's answer didn't fit the
  key; nothing was written (`decide-batch`: at least one key failed; the
  others are decided or refused as its results say).
- 2: no EasyPost key, when the command needs one; nothing was written.
- 3: refused: an unknown key, a key already decided (`decide`) or not
  decided (`change`), or a decision made meanwhile (`decide-batch`: at
  least one key refused, none failed; the others are decided).
- 64: a bad argument, or a bad `decide-batch` stdin; nothing ran.
- 65: `pdf`'s stdin is not a report's JSON document (not JSON, not an
  object, over 1 MiB, or, from the module, another `schema` or a missing
  figure); nothing was written.
- 75: the shipment sync's run lock is held; try again in a few minutes.

## Lock

Each run holds the shipment sync's own run lock
(`~/.local/state/ibp-shipment-sync/run.lock`) for its whole run, reads
included: the upgrade and rollback blocks in
[`deploy/pi/README.md`](../../deploy/pi/README.md) and the restore block in
[`scripts/backup/`](../backup/README.md#restore) hold it while they swap
`data.db`, and every one-off container runs the database bootstrap first.
While a sync, an upgrade, a rollback or a restore holds it, the wrapper
prints "the shipment sync's run lock is held" and exits 75 without running
anything. Meanwhile a sync's timer run finds the lock held and skips that
day (the next day's run catches up), and an upgrade, rollback or restore
block stops and asks to be run again. The one-off container is labelled
`ibp.job=shipping-digest`.

## Requirements

- A backend release with `ibp.shipping_digest` and `ibp.facility_registry`
  deployed.
- The shipment sync's key file, `~/.config/ibp-shipment-sync/easypost-api-key`
  (see [`scripts/shipment-sync/`](../shipment-sync/README.md)), mounted
  read-only only for `undecided` (without `--no-address`), for `decide`
  or `change` to an institution, and for `decide-batch` with an
  institution among its decisions.
- After the upgrade that added facility keys, the `--since` re-sync
  ([Re-evaluating every label's
  unit](../shipment-sync/README.md#re-evaluating-every-labels-unit)):
  until then every label with no unit bought more than 35 days before the
  upgrade has no key, and the digest counts it as not sorted
  (`lines.uncategorized.unkeyed`). A label with no unit whose address has no
  valid 5-digit ZIP stays unkeyed after it too: no re-read can key it.

## Install

From a checkout of the release's tag, in this directory:

    (
      set -Eeuo pipefail
      trap 'echo "NOT INSTALLED: fix the failed step and run this block again" >&2' ERR
      install -D -m755 ibp-shipping-digest ~/.local/bin/ibp-shipping-digest
      test -s ~/.config/ibp-shipment-sync/easypost-api-key
    )

Then check it: `~/.local/bin/ibp-shipping-digest report --month YYYY-MM`
for last month prints the digest.
