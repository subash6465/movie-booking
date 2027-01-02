# Operations

See the [security and reliability review](security-review.md) for the data flow, evidence, and remaining release checks.

## Oracle / Linux

Movie Hawk runs on Ubuntu with Python 3.12 as the unprivileged `ubuntu` user in
`/home/ubuntu/movie-booking-beta`. Run `scripts/oracle_setup.sh` there to install
dependencies and run tests. Configure the bot and its credentials using the
[Movie Hawk setup guide](telegram-beta.md) before enabling the service.

Install Movie Hawk's systemd unit from the project directory.

```bash
sudo install -m 644 deploy/movie-watch-beta.service /etc/systemd/system/movie-watch-beta.service
sudo systemctl daemon-reload
sudo systemctl enable --now movie-watch-beta.service
```

Edit the paths and user in the unit if deploying elsewhere. Movie Hawk starts
at boot, restarts on failure, handles SIGTERM and restricts writes to `data/`.

```bash
systemctl status movie-watch-beta.service --no-pager
journalctl -u movie-watch-beta.service -n 50 --no-pager
.venv/bin/python -m movie_monitor --beta --status
```

Logs use UTC timestamps; show times and Telegram booking times use IST.
Current provider errors, retries and rejected scopes are local diagnostics.

Pause Movie Hawk with `sudo systemctl disable --now movie-watch-beta.service`.
Re-enable it with `sudo systemctl enable --now movie-watch-beta.service`.

### Retire the legacy Oracle monitor

On a host with the old Avengers monitor and watchdog installed, verify Movie
Hawk is active before removing the legacy units from `/etc/systemd/system`.

```bash
systemctl is-active movie-watch-beta.service
sudo systemctl disable --now movie-watch-health.timer movie-watch.service
sudo systemctl stop movie-watch-health.service
sudo rm -- /etc/systemd/system/movie-watch.service \
    /etc/systemd/system/movie-watch-health.service \
    /etc/systemd/system/movie-watch-health.timer
sudo systemctl daemon-reload
for unit in movie-watch.service movie-watch-health.service; do
    if systemctl is-failed --quiet "$unit"; then
        sudo systemctl reset-failed "$unit"
    fi
done
systemctl list-unit-files 'movie-watch*'
systemctl is-active movie-watch-beta.service
```

Keep the legacy database if you need its alert history. Movie Hawk keeps its
own subscriptions and SQLite database under `data/beta/`.

## Diagnose without changing booking state

`data/beta/latest.json` reports Movie Hawk's active watches and provider status.
Manual JSON-configured runs with notifications use `data/watch/latest.json`
for provider scope errors, retry status, config errors, outstanding deliveries
and unresolved theatre names.
Check both `running` and `checked_at`; a forced kill cannot write a final report.
The manual health helper, `scripts/check_health.py --ignore-service`, reads the
JSON-configured monitor by default and writes a local report and event journal
under `data/ops/`.

`data/ops/first-opening-verification.json` stays `WAITING_FOR_REAL_EVENT` until a
non-baseline production event has evidence and a Telegram acknowledgement. Tests
are excluded. This records a provider observation and acknowledgement, not
checkout success, exact provider opening time or the recipient reading the message.

Do not instantiate `State` against a live booking database from a diagnostic
process: startup recovery intentionally changes abandoned SENDING rows. Use SQLite
read-only URI connections, JSON status or the online backup utility instead.
Never reset UNKNOWN deliveries blindly; the original POST may have succeeded.

## Safe update procedure

1. Run lint, formatting, unit tests and `--beta --validate` locally and in
   isolated staging with its own database.
2. Stop `movie-watch-beta.service` briefly, deploy source and start it again.
   Preserve `config.beta.json`, `.env` and the entire `data/` directory.
3. Confirm service activity, config validity, preserved subscriptions and delivery
   counts, provider status and fresh logs.
4. Keep the previous source release available for rollback. Schema migrations,
   when introduced, need explicit versioning and compatibility tests.

The 19 November TicketNew retirement migrates only retained District/BookMyShow
watch scopes/offers to the new configuration generation, preserving baselines and
delivery receipts. Removed-provider historical rows stay inactive for audit.
The explicit migration helper requires the main process to be stopped and its
database lock held. Ordinary restarts do not repeat the migration. The old research
scripts and reports are no longer supported commands.

## Optional manual checks

A safe database copy uses SQLite's online backup API, including committed WAL data:

```bash
.venv/bin/python scripts/backup_state.py --db data/beta/state.sqlite3
```

It verifies integrity before publishing a local file under `data/backups/`.
New backup files are owner-only on POSIX. On Windows, use a backup directory
with a private ACL. Backups include subscriber and delivery state. Keep the
database and backups under the service owner's control. No timer,
remote storage or automatic backup has been configured.

`scripts/verify_live_alerts.py --send-tests` explicitly sends **one labelled
booking-alert test per group**, using fresh existing data and an isolated test
database. It also checks restart/late-platform deduplication. It never emits health
messages and never counts as genuine-opening evidence. Run only when the operator
explicitly wants a test message; ordinary tests send nothing to a real group.
The helper now requires a confirmed BookMyShow map read; a positive listing with
a failing map cannot force a test notification.

`latest.json` includes a local `readiness` summary. `v2_readiness` stores map
results separately from Telegram receipts; inspect with a read-only SQLite
connection. BookMyShow NOT_READY/UNKNOWN results keep shared alerts pending.
District UNKNOWN can use the explicitly authorized District-only listing fallback.
`v2_bms_presence` keeps known counterparts through outages and restarts; a missing
or failed scan cannot erase a known BookMyShow veto. Verified alias updates
reconcile stored cinema identities before delivery and preserve receipt history.
See [readiness operations and timing](booking-readiness.md) for retry defaults.

Keep `.env` private (0600 on Linux) and do not paste the token into logs or commands.
The bot only needs permission to post; reading all group messages is unnecessary
for ongoing alerts. Telegram setup is a separate, operator-invoked helper.
