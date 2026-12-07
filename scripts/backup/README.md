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
nothing, if you aren't the owner of `/srv/ibp/data`). Run one restore at a
time, and no upgrade or rollback meanwhile.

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

Then swap it in with the block below. Before it stops anything, it checks
`~/restore/data.db` again: `integrity_check` must print `ok`, and it must
have IBP's core tables, as `ibp-backup` checks each backup (an empty
database passes `integrity_check`, and the backend would start on it with
a fresh schema). It then takes the sync's run lock (see
[`scripts/shipment-sync/`](../shipment-sync/README.md)) and holds it until
the backend answers on the restored database: a sync or a shipping digest
holding it stops the block with nothing changed. Two timers start jobs
that open the database: the shipment sync (daily 07:30, which also
migrates it on start) and this backup (Mon & Fri 13:00). The block
disables and stops both (`disable --now`: both are `Persistent=true`, so a
timer only stopped would start a missed run as soon as the Pi boots, were
it to reboot part-way), and waits for a run in progress or queued, so no job opens
the database while it is swapped: the label refund job and the error
digest never open it. Close any `sqlite3` shell you have open on it, and
don't run `ibp-backup` by hand meanwhile. The live database is kept, with
its SQLite side files, in a new `data/before-restore-…` directory; keep it
until the restore is verified. The side files (`data.db-wal`, `-shm`)
belong to the live database: left beside the restored one, SQLite would
apply that WAL to it and corrupt it.

The block records each timer's state (enabled, running) once, in
`/srv/ibp/.timers-before-restore`, and puts both back that way at the end,
once the backend answers on the restored database and the lock is free (a
sync run missed meanwhile then runs). If it stops before the
live database was moved, it starts the backend and puts the timers back on
the live database (unless `data/` has no `data.db`, on a new server say:
then it starts neither, so the backend can't create an empty database for
the backup timer to save). It stops with nothing changed if a rollback
stopped part-way (`data/.rollback-in-progress` is there): finish that
first, so the live database's files stay together. Once the live database is moved, the marker
`data/.restore-in-progress` names its directory until a run ends restored:
a block that stops then leaves the timers disabled, never starts the
backend on what is left in `data/`, and says where the live database is.
Fix the failed step and run the block again: it finishes moving the live
database's files to that same directory, and moves a restored copy an
earlier attempt left in `data/` to a `data/failed-restore-…` directory,
named in `data/.failed-restore-in-progress` until all its files are there.
If you give up on a restore and put things right by hand instead, put the
timers back as `.timers-before-restore` records them (`sudo systemctl
enable` the enabled ones, `start` the active ones), and delete its three
records, `/srv/ibp/.timers-before-restore`,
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
      [ ! -e data/.rollback-in-progress ] || { echo "NOT RESTORED: data/.rollback-in-progress is there, so a rollback stopped part-way and data/ may not hold the live database; finish it (run the rollback block again) first; nothing was changed" >&2; exit 1; }
      restored=~/restore/data.db
      [ -s "$restored" ] || { echo "NOT RESTORED: $restored is missing or empty; fetch and check the backup first; nothing was changed" >&2; exit 1; }
      check=$(sqlite3 "$restored" 'PRAGMA integrity_check;') || check="failed"
      [ "$check" = ok ] || { echo "NOT RESTORED: $restored failed its integrity check; nothing was changed; fetch another backup" >&2; exit 1; }
      # ibp-backup's check: tables both the legacy and the new schema have.
      tables=$(sqlite3 "$restored" "SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN ('inmates', 'requests', 'units', 'comments', 'lookups');") || tables="failed"
      [ "$tables" = 5 ] || { echo "NOT RESTORED: $restored has $tables of IBP's 5 core tables; nothing was changed; fetch another backup" >&2; exit 1; }
      # Hold the sync's run lock (the wrapper's) until the backend answers
      # on the restored database, so no sync, not even one started by hand,
      # opens it meanwhile.
      mkdir -p ~/.local/state/ibp-shipment-sync
      exec 9>>~/.local/state/ibp-shipment-sync/run.lock
      flock -n 9 || { echo "NOT RESTORED: a shipment sync or a shipping digest holds the sync's run lock; this attempt changed nothing; wait for it to finish and run this block again" >&2; exit 1; }
      was=.timers-before-restore
      marker=data/.restore-in-progress
      moving=data/.failed-restore-in-progress
      finish() {
        status=$?
        exec 9>&-    # free the lock, so a sync the timer missed can run
        live=""
        if [ -s "$marker" ]; then read -r live < "$marker"; fi
        if [ "$status" -ne 0 ] && [ -n "$live" ] && [ -e "$live/data.db" ]; then
          echo "NOT RESTORED: the live database is in /srv/ibp/$live (keep it); the backend may be down and the timers stay disabled; see docker compose logs --tail 50 ibp-backend, fix the failed step and run this block again, or put the live database back (see the README)" >&2
          return 0
        fi
        if [ "$status" -ne 0 ] && [ ! -e data/data.db ]; then
          # No database to start on: the backend would create an empty one,
          # and the backup timer back it up.
          echo "NOT RESTORED: data/ has no data.db, so the backend isn't started and the timers aren't put back; fix the failed step and run this block again" >&2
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
        # A run the timer queued that hasn't started yet (waiting for the
        # network, say) is still "inactive": it shows only as a job.
        queued=$(systemctl list-jobs --no-legend ibp-shipment-sync.service ibp-backup.service)
        running=$(docker ps -q --filter label=com.docker.compose.oneoff=True --filter label=com.docker.compose.service=ibp-backend)
        if [ "$busy" = no ] && [ -z "$queued" ] && [ -z "$running" ]; then break; fi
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
WAL holds.

    (
      set -Eeuo pipefail
      trap 'echo "NOT COPIED: the step above failed; ~/restore/data.db is not the live database" >&2' ERR
      cd /srv/ibp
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
