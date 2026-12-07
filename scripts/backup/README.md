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
the block below takes the sync's run lock in your home and installs the
restored file owned by you, the container's user (it stops, changing
nothing, if you aren't the owner of `/srv/ibp/data`).

Fetch and check the backup first; this touches nothing live. The backups'
names give the Pi's local date and time they were taken:

    mkdir -p ~/restore && cd ~/restore
    rclone lsf gdrive:backups/ibp/ | sort | tail -n 5   # the newest on Drive
    ls ~/backups/ibp/ ~/backups/ibp-pinned/             # the newest here, and the upgrades' pins
    rclone copy gdrive:backups/ibp/data-YYYY-MM-DD_HHMM.db.zst .   # or cp from ~/backups/ibp/
    zstd -d -f data-YYYY-MM-DD_HHMM.db.zst -o data.db   # -f: replaces an earlier restore's data.db
    sqlite3 data.db "PRAGMA integrity_check;"           # must print: ok

Then swap it in with the block below. It installs `~/restore/data.db`, and
checks it again before it stops anything. Two timers start jobs that open
the database: the shipment sync (daily 07:30, which also migrates it on
start) and this backup (Mon & Fri 13:00). The block stops both timers,
waits for a run in progress, and holds the sync's run lock (see
[`scripts/shipment-sync/`](../shipment-sync/README.md)), so no job opens the
database while it is swapped: a sync or a shipping digest started by hand
takes that lock too, and the label refund job and the error digest never
open the database. Close any `sqlite3` shell you have open on it, and don't
run `ibp-backup` by hand meanwhile: neither is stopped by the block. The
live database is kept, with its SQLite side files, in a new
`data/before-restore-…` directory; keep it until the restore is verified.
The side files (`data.db-wal`, `-shm`) belong to the live database: left
beside the restored one, SQLite would apply that WAL to it and corrupt it.

The block starts the timers that were running again at the end, once the
backend answers on the restored database. If it stops before the live
database was moved, it starts the backend and those timers again on the
live database. The marker `data/.restore-in-progress` names the live
database's directory until a run ends restored: once the live `data.db` is
there, a block that stops leaves the timers stopped, never starts the
backend on what is left in `data/`, and says where the live database is.
Fix the failed step and run the block again: it finishes moving the live
database's files to that same directory, and moves a restored copy an
earlier attempt left in `data/` to a new `data/failed-restore-…` directory.
If you give up on a restore and put things right by hand instead, delete
its two records, `/srv/ibp/.timers-before-restore` and
`/srv/ibp/data/.restore-in-progress`, or the next restore takes them for
its own.

    (
      set -Eeuo pipefail
      trap 'echo "RESTORE STOPPED: the step above failed" >&2' ERR
      cd /srv/ibp
      # Checked before anything is stopped: who runs the block, and the
      # backup it swaps in.
      [ "$(id -u)" = "$(stat -c %u data)" ] || { echo "NOT RESTORED: run this block as the owner of /srv/ibp/data (jstarr), not as root; nothing was changed" >&2; exit 1; }
      restored=~/restore/data.db
      [ -s "$restored" ] || { echo "NOT RESTORED: $restored is missing or empty; fetch and check the backup first; nothing was changed" >&2; exit 1; }
      check=$(sqlite3 "$restored" 'PRAGMA integrity_check;') || check="failed"
      [ "$check" = ok ] || { echo "NOT RESTORED: $restored failed its integrity check; nothing was changed; fetch another backup" >&2; exit 1; }
      # The timers running now, kept once: a re-run after a failure (which
      # left them stopped) still starts them at the end.
      was=.timers-before-restore
      if [ ! -e "$was" ]; then
        for timer in ibp-shipment-sync.timer ibp-backup.timer; do
          state=$(systemctl show -p ActiveState --value "$timer")
          if [ "$state" = active ]; then echo "$timer"; fi
        done > "$was.new"
        mv "$was.new" "$was"
      fi
      marker=data/.restore-in-progress
      finish() {
        status=$?
        exec 9>&-    # release the sync's run lock, so a run the timer missed can start
        live=""
        if [ -s "$marker" ]; then read -r live < "$marker"; fi
        if [ "$status" -ne 0 ] && [ -n "$live" ] && [ -e "$live/data.db" ]; then
          echo "NOT RESTORED: the live database is in /srv/ibp/$live (keep it); the backend may be down and the timers stay stopped; see docker compose logs --tail 50 ibp-backend, fix the failed step and run this block again, or put the live database back (see the README)" >&2
          return 0
        fi
        if [ "$status" -ne 0 ]; then
          echo "NOT RESTORED: nothing was changed; starting the backend and the timers again" >&2
          docker compose start || true
        fi
        if [ -s "$was" ]; then
          mapfile -t timers < "$was"
          sudo systemctl start "${timers[@]}" || { echo "TIMERS NOT STARTED: run sudo systemctl start ${timers[*]}" >&2; exit 1; }
        fi
        rm -f "$was"
      }
      trap finish EXIT
      sudo systemctl stop ibp-shipment-sync.timer ibp-backup.timer
      # Wait for a run already in progress: the services (a running oneshot
      # is "activating") and any one-off backend container (a sync's or a
      # shipping digest's). Each query must succeed: a failed one stops the
      # block instead of reading as "nothing running".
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
      # Hold the sync's run lock (the wrapper's) for the rest of the block,
      # so no sync, not even one started by hand, can start until it is done.
      mkdir -p ~/.local/state/ibp-shipment-sync
      exec 9>>~/.local/state/ibp-shipment-sync/run.lock
      flock -n 9 || { echo "a shipment sync holds its run lock; wait for it to finish and run this block again" >&2; exit 1; }
      docker compose stop ibp-backend
      # The live database goes to a new directory, which the marker names,
      # data.db first, then its side files, never onto a file already kept.
      # Once data.db is there, a later attempt finds in data/ either the
      # rest of the live database's files, which go there too, or (with a
      # data.db) an earlier attempt's restored copy, which goes, side files
      # first, to a directory of its own.
      live=""
      if [ -s "$marker" ]; then read -r live < "$marker"; fi
      if [ -z "$live" ]; then
        live=data/before-restore-$EPOCHSECONDS-$$
        mkdir "$live"
        printf '%s\n' "$live" > "$marker"
      fi
      if [ ! -e "$live/data.db" ] || [ ! -e data/data.db ]; then
        dir=$live
        files=("" -journal -wal -shm)
      else
        dir=data/failed-restore-$EPOCHSECONDS-$$
        mkdir "$dir"
        files=(-journal -wal -shm "")
      fi
      for file in "${files[@]}"; do
        if [ -e "data/data.db$file" ]; then
          [ ! -e "$dir/data.db$file" ] || { echo "$dir/data.db$file already exists; nothing more was moved" >&2; exit 1; }
          mv "data/data.db$file" "$dir/data.db$file"
        fi
      done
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
to `~/restore/data.db`, and run the block again. The marker still names
it, so the restored copy goes to a `data/failed-restore-…` directory:

    live=/srv/ibp/$(cat /srv/ibp/data/.restore-in-progress)
    sqlite3 "$live/data.db" ".backup '$HOME/restore/data.db'"
    sqlite3 ~/restore/data.db "PRAGMA journal_mode=DELETE;"   # prints: delete

A backup taken from the legacy app has the legacy schema; run it through `scripts/migrate.py`
first (see [Migrating from the legacy database](../../README.md#migrating-from-the-legacy-database)).
