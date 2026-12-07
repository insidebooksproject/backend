# data.db backups

Snapshot (Mon & Fri 13:00) of the IBP database on ibp-server, uploaded to Google Drive.

- `ibp-backup`: `sqlite3 .backup` → rollback-journal mode → `integrity_check` → core-table
  check → zstd → upload to `gdrive:backups/ibp/`. Keeps the newest 20 on Drive and the newest 4
  locally in `~/backups/ibp/`.
- `ibp-backup.service` / `ibp-backup.timer`: systemd units.

The script runs on the **host**, not in a container. It reads the database straight from the
Docker deployment's bind mount, `/srv/ibp/data/data.db` (see [`deploy/pi/`](../../deploy/pi/README.md)).
SQLite's locking, and the WAL index `data.db-shm` beside the database, work across the host and
the containers (one host, a local disk), so the online `.backup` is consistent while the app runs:
it reads the database and its write-ahead log `data.db-wal` as one snapshot, without holding up
the app's writes. The live database is in WAL mode (see the [deploy README](../../deploy/pi/README.md#layout-on-the-pi));
the snapshot is switched to a rollback journal, so each backup is one self-contained file, and
the backend switches a restored one back to WAL as it starts. Never copy the live `data.db` with
`cp`: without its `-wal` it lacks the latest writes. To back up a different file, add
`Environment=IBP_DB=…` to the service.

Monitoring: the script pings the self-hosted Healthchecks check `ibp-backup`
(https://healthchecks.jstarr.me, on jstarr-beelink) on start and with its exit status plus the
log tail. It emails if a run fails or none arrives by Mon/Fri 15:00. The ping URL is read from
`~/.config/ibp-backup/ping-url` (mode 0600, kept out of the repo); without it the script just
skips the pings.

## Install

    sudo apt install rclone sqlite3 zstd curl
    install -D -m755 ibp-backup ~/.local/bin/ibp-backup
    sudo cp ibp-backup.service ibp-backup.timer /etc/systemd/system/
    sudo systemctl daemon-reload && sudo systemctl enable --now ibp-backup.timer

When moving to a new server, copy `~/.config/rclone/rclone.conf` and
`~/.config/ibp-backup/ping-url` from the old one, then run the job once by hand and check that
Healthchecks goes green:

    sudo systemctl start ibp-backup.service && journalctl -u ibp-backup -n 20

Only one server may run the timer at a time; disable it on the old one
(`sudo systemctl disable --now ibp-backup.timer`).

rclone remote `gdrive` (scope `drive.file`) lives in `~/.config/rclone/rclone.conf`. To create
it from scratch, do so on a machine with a browser and copy the file over:

    rclone --config ibp-rclone.conf config create gdrive drive scope=drive.file >/dev/null
    scp ibp-rclone.conf ibp-server:.config/rclone/rclone.conf

## Restore

Run everything here on ibp-server as `jstarr`, not with `sudo` or as root:
the restore block takes the sync's run lock in your home and installs the
restored file owned by you, the container's user (it stops, changing
nothing, if you aren't the owner of `/srv/ibp/data`).

Fetch and check the backup first; this touches nothing live. The backups'
names give the Pi's local date and time they were taken:

    rclone lsf gdrive:backups/ibp/ | sort | tail -n 5   # the newest on Drive
    ls ~/backups/ibp/ ~/backups/ibp-pinned/             # the newest here, and the upgrades' pins

Then fetch the one to restore into `~/restore/data.db`, its name in
`backup=`. The block first deletes any `~/restore/data.db` an earlier
restore left, so a fetch that fails (a backup Drive pruned, Drive down)
leaves no file the restore block could take for this one; it stops at the
first failed step. For a backup on the Pi instead of Drive, replace the
`rclone` line with `cp -p ~/backups/ibp/"$backup" .` (or
`~/backups/ibp-pinned/`):

    (
      set -Eeuo pipefail
      trap 'echo "NOT FETCHED: the step above failed; ~/restore/data.db is not this backup" >&2' ERR
      backup=data-YYYY-MM-DD_HHMM.db.zst
      # Each on its own line: set -e ignores a failure left of &&, and the
      # rm below must never run in another directory (data/, say).
      mkdir -p ~/restore
      cd ~/restore
      rm -f data.db "$backup"
      rclone copy "gdrive:backups/ibp/$backup" .
      zstd -d "$backup" -o data.db
      sqlite3 data.db "PRAGMA integrity_check;"   # must print: ok
    )

Then swap it in with the block below. It copies `~/restore/data.db` to a
file of its own for this attempt (`~/restore/data-<time>-<pid>.db`), so
fetching another backup meanwhile can't change what it installs, and
checks that copy again before it stops anything: `integrity_check` must print
`ok`, and it must have IBP's core tables, as `ibp-backup` checks each
backup (an empty database passes `integrity_check`, and the backend would
start on it with a fresh schema). It takes the sync's run lock (see
[`scripts/shipment-sync/`](../shipment-sync/README.md)) before it stops
anything, and holds it to the end, until the timers are back: a sync, a
shipping digest, an upgrade, a rollback or another restore holding it
stops the block with nothing changed. A sync the shipment timer starts at
once, as it is put back, for a 07:30 run missed during the restore finds
the lock still held and is skipped (status 75, not a failure to systemd,
but it sends Healthchecks no ping, so the check goes late if nothing runs
by its grace time): the next day's run catches up, or catch up once the
block is done with `sudo systemctl start ibp-shipment-sync.service`. Start
the service rather than run the wrapper in your shell: the service has
the deployed environment, while your shell may have `IBP_TAG` exported
(an upgrade accepts one naming its new tag), which compose would take over
`.env`'s and so run, and migrate the restored database with, another
release's image. Two timers start jobs that open the database: the shipment sync
(daily 07:30, which also migrates it on start) and this backup (Mon & Fri
13:00). The block disables and stops both (`disable --now`: both are
`Persistent=true`, so a timer only stopped would start a missed run as soon
as the Pi boots, were it to reboot part-way), and waits for a run in
progress, so no job opens the database while it is swapped: the label
refund job and the error digest never open it. Close any `sqlite3` shell
you have open on it, and don't run `ibp-backup` by hand meanwhile: neither
is stopped by the block. The live database is kept, with its SQLite side
files, in a new `data/before-restore-…` directory; keep it until the
restore is verified, then delete `~/restore`, whose copies of the
database each attempt leaves. The side files (`data.db-wal`, `-shm`) belong to the
live database: left beside the restored one, SQLite would apply that WAL to
it and corrupt it.

The block records each timer's state (enabled, running) once, in
`/srv/ibp/.timers-before-restore`, and puts both back that way at the end,
once the backend answers on the restored database. If it stops before the
live database was moved, it starts the backend and puts the timers back on
the live database. The marker `data/.restore-in-progress` names the live
database's directory until a run ends restored: once the live `data.db` is
there, a block that stops leaves the timers disabled, never starts the
backend on what is left in `data/`, and says where the live database is.
Fix the failed step and run the block again: it finishes moving the live
database's files to that same directory, and moves a restored copy an
earlier attempt left in `data/` to a `data/failed-restore-…` directory,
named in `data/.failed-restore-in-progress` until all its files are there,
so an attempt stopped part-way through that move is finished into the same
directory. If you give up on a restore and put things right by hand
instead, put the timers back as `.timers-before-restore` records them
(`sudo systemctl enable` the enabled ones, `start` the active ones), and
delete its three records, `/srv/ibp/.timers-before-restore`,
`/srv/ibp/data/.restore-in-progress` and
`/srv/ibp/data/.failed-restore-in-progress`, or the next restore takes them
for its own.

    (
      set -Eeuo pipefail
      trap 'echo "RESTORE STOPPED: the step above failed" >&2' ERR
      cd /srv/ibp
      # Checked before anything is stopped: who runs the block, and the
      # backup it swaps in.
      [ "$(id -u)" = "$(stat -c %u data)" ] || { echo "NOT RESTORED: run this block as the owner of /srv/ibp/data (jstarr), not as root; nothing was changed" >&2; exit 1; }
      fetched=~/restore/data.db
      [ -s "$fetched" ] || { echo "NOT RESTORED: $fetched is missing or empty; fetch and check the backup first; nothing was changed" >&2; exit 1; }
      # This attempt's own copy, checked here and installed later: a fetch
      # or copy-back that replaces ~/restore/data.db while this block waits
      # can't change what it installs.
      restored=~/restore/data-$EPOCHSECONDS-$$.db
      cp "$fetched" "$restored"
      check=$(sqlite3 "$restored" 'PRAGMA integrity_check;') || check="failed"
      [ "$check" = ok ] || { echo "NOT RESTORED: $fetched failed its integrity check; nothing was changed; fetch another backup" >&2; exit 1; }
      # ibp-backup's check: tables both the legacy and the new schema have.
      tables=$(sqlite3 "$restored" "SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN ('inmates', 'requests', 'units', 'comments', 'lookups');") || tables="failed"
      [ "$tables" = 5 ] || { echo "NOT RESTORED: $fetched has $tables of IBP's 5 core tables; nothing was changed; fetch another backup" >&2; exit 1; }
      was=.timers-before-restore
      marker=data/.restore-in-progress
      moving=data/.failed-restore-in-progress
      locked=no
      finish() {
        status=$?
        live=""
        if [ -s "$marker" ]; then read -r live < "$marker"; fi
        moved=no
        if [ -n "$live" ] && [ -e "$live/data.db" ]; then moved=yes; fi
        if [ "$locked" = no ]; then
          # The lock is another's: this run stopped, disabled and moved
          # nothing, and leaves what that run holds alone.
          if [ "$moved" = yes ]; then echo "NOT RESTORED: the live database is in /srv/ibp/$live (keep it), moved there by a restore that hasn't finished" >&2; fi
          return 0
        fi
        # The lock is held until the block exits, past putting the timers
        # back: no other restore, rollback or upgrade can record or change
        # them before this one is done with them.
        if [ "$status" -ne 0 ] && [ "$moved" = yes ]; then
          echo "NOT RESTORED: the live database is in /srv/ibp/$live (keep it); the backend may be down and the timers stay disabled; see docker compose logs --tail 50 ibp-backend, fix the failed step and run this block again, or put the live database back (see the README)" >&2
          return 0
        fi
        if [ "$status" -ne 0 ]; then
          echo "NOT RESTORED: nothing was changed; starting the backend again and putting the timers back" >&2
          docker compose start || true
        fi
        if [ -e "$was" ]; then
          enable=() start=()
          while read -r timer enabled active; do
            if [ "$enabled" = enabled ]; then enable+=("$timer"); fi
            if [ "$active" = active ]; then start+=("$timer"); fi
          done < "$was"
          if [ "${#enable[@]}" -gt 0 ]; then sudo systemctl enable "${enable[@]}" || { echo "TIMERS NOT PUT BACK: see /srv/ibp/$was (enable the enabled ones, start the active ones)" >&2; exit 1; }; fi
          if [ "${#start[@]}" -gt 0 ]; then sudo systemctl start "${start[@]}" || { echo "TIMERS NOT PUT BACK: see /srv/ibp/$was (enable the enabled ones, start the active ones)" >&2; exit 1; }; fi
        fi
        rm -f "$was"
      }
      trap finish EXIT
      # Hold the sync's run lock (the wrapper's) from before anything is
      # stopped to the end, so no sync, not even one started by hand, can
      # start until the block is done, and a second restore changes nothing.
      mkdir -p ~/.local/state/ibp-shipment-sync
      exec 9>>~/.local/state/ibp-shipment-sync/run.lock
      flock -n 9 || { echo "NOT RESTORED: a shipment sync, a shipping digest, an upgrade, a rollback or another restore holds the sync's run lock; nothing was changed; wait for it to finish and run this block again" >&2; exit 1; }
      locked=yes
      # The timers' states, kept once: a re-run after a failure (which left
      # them disabled) still puts them back at the end.
      if [ ! -e "$was" ]; then
        for timer in ibp-shipment-sync.timer ibp-backup.timer; do
          enabled=$(systemctl show -p UnitFileState --value "$timer")
          active=$(systemctl show -p ActiveState --value "$timer")
          echo "$timer $enabled $active"
        done > "$was.new"
        mv "$was.new" "$was"
      fi
      sudo systemctl disable --now ibp-shipment-sync.timer ibp-backup.timer
      # Wait for a run already in progress: the services (a running oneshot
      # is "activating") and any one-off backend container. Each query must
      # succeed: a failed one stops the block instead of reading as "nothing
      # running".
      while :; do
        busy=no
        for service in ibp-shipment-sync.service ibp-backup.service; do
          state=$(systemctl show -p ActiveState --value "$service")
          case "$state" in active | activating | deactivating | reloading) busy=yes ;; esac
        done
        running=$(docker ps -q --filter label=com.docker.compose.oneoff=True --filter label=com.docker.compose.service=ibp-backend)
        if [ "$busy" = no ] && [ -z "$running" ]; then break; fi
        sleep 5
      done
      docker compose stop ibp-backend
      # The live database goes to a new directory, which the marker names,
      # data.db first, then its side files, never onto a file already kept.
      # Once data.db is there, a later attempt finds in data/ either the
      # rest of the live database's files, which go there too, or (with a
      # data.db) an earlier attempt's restored copy, which goes, side files
      # first, to a directory of its own, named in a record until all its
      # files are there.
      live=""
      if [ -s "$marker" ]; then read -r live < "$marker"; fi
      if [ -z "$live" ]; then
        live=data/before-restore-$EPOCHSECONDS-$$
        mkdir "$live"
        printf '%s\n' "$live" > "$marker"
      fi
      dir=""
      if [ -s "$moving" ]; then read -r dir < "$moving"; fi
      if [ -n "$dir" ]; then
        files=(-journal -wal -shm "")
      elif [ ! -e "$live/data.db" ] || [ ! -e data/data.db ]; then
        dir=$live
        files=("" -journal -wal -shm)
      else
        dir=data/failed-restore-$EPOCHSECONDS-$$
        mkdir "$dir"
        printf '%s\n' "$dir" > "$moving"
        files=(-journal -wal -shm "")
      fi
      for file in "${files[@]}"; do
        if [ -e "data/data.db$file" ]; then
          [ ! -e "$dir/data.db$file" ] || { echo "$dir/data.db$file already exists; nothing more was moved" >&2; exit 1; }
          mv "data/data.db$file" "$dir/data.db$file"
        fi
      done
      if [ -e "$moving" ]; then rm -f "$moving"; fi
      install -m 0644 "$restored" data/data.db   # owned by you, the container's user
      docker compose start   # the backend, and the frontend if it stopped too
      # The backend migrates an older backup as it starts: no sync may start
      # before it answers.
      for _ in $(seq 60); do if curl -fs -o /dev/null localhost/api/health; then break; fi; sleep 2; done
      curl -fs localhost/api/health     # {"status":"ok","database":"connected"}
      echo
      rm -f "$marker"
      echo "RESTORED; the live database it replaced is in /srv/ibp/$live"
    )

Anything written after the backup was taken is lost. This restores into the
running release, which migrates an older backup as it starts; a backup
taken on a newer release than the one running (after a rollback, say) has a
schema it doesn't know, and the backend won't start on it. To go back to an
older release whose schema is behind the current database, use the
[rollback steps](../../deploy/pi/README.md#rolling-back) in the deploy
README instead (the old release can't start on the newer schema).

If the backend doesn't come up on the restored database (`docker compose
logs --tail 50 ibp-backend` says why), put the live database back by
restoring it the same way: copy it, with the writes its side files hold,
to `~/restore/data.db` with the block below, and run the restore block
again. The marker still names it, so the restored copy goes to a
`data/failed-restore-…` directory. If a restore stopped part-way through
moving the live database, some of its side files are still in `data/`
(which then has no `data.db`): the block moves them to the live database
first, since a copy of `data.db` without its `-wal` lacks the writes the
WAL holds. It holds the sync's run lock while it does, so it stops with
nothing changed while a restore runs.

    (
      set -Eeuo pipefail
      trap 'echo "NOT COPIED: the step above failed; ~/restore/data.db is not the live database" >&2' ERR
      cd /srv/ibp
      # The sync's run lock, as the restore block takes it: no restore may
      # be moving these same files while this block does. The marker is
      # read only once it is held: a restore that finished meanwhile has
      # removed it, and its live database is no longer the one to put back.
      mkdir -p ~/.local/state/ibp-shipment-sync
      exec 9>>~/.local/state/ibp-shipment-sync/run.lock
      flock -n 9 || { echo "NOT COPIED: a restore, a rollback, an upgrade, a sync or a shipping digest holds the sync's run lock; nothing was changed; wait for it to finish and run this block again" >&2; exit 1; }
      live=""
      if [ -s data/.restore-in-progress ]; then read -r live < data/.restore-in-progress; fi
      [ -n "$live" ] && [ -e "$live/data.db" ] || { echo "NOT COPIED: data/.restore-in-progress names no directory holding the live data.db (no restore is stopped part-way); nothing was changed" >&2; exit 1; }
      if [ ! -e data/data.db ]; then
        for file in -journal -wal -shm; do
          if [ -e "data/data.db$file" ]; then
            [ ! -e "$live/data.db$file" ] || { echo "NOT COPIED: $live/data.db$file already exists; nothing more was moved" >&2; exit 1; }
            mv "data/data.db$file" "$live/data.db$file"
          fi
        done
      fi
      mkdir -p ~/restore
      rm -f ~/restore/data.db
      sqlite3 "$live/data.db" ".backup '$HOME/restore/data.db'"
      sqlite3 ~/restore/data.db "PRAGMA journal_mode=DELETE;"   # prints: delete
    )

A backup taken from the legacy app has the legacy schema; run it through `scripts/migrate.py`
first (see [Migrating from the legacy database](../../README.md#migrating-from-the-legacy-database)).
