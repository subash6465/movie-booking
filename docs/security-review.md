# Security and reliability review

The integration baseline was `main` at `5a00068`. The Oracle VM runs one systemd process in Telegram invite-only mode. The legacy configured-watch mode remains available via the CLI. Neither flow books seats. A booking-open alert requires positive readiness evidence before the delivery path runs.

```mermaid
flowchart LR
  Telegram["Private Telegram commands"] --> Beta["Long poll and invite / watch management"]
  Beta --> Engine["Monitor loop"]
  D["District"] --> Engine
  B["BookMyShow"] --> Engine
  Engine --> Ready["Booking readiness check"]
  Ready --> State["SQLite baselines, deduplication and delivery state"]
  State --> Delivery["Telegram alert delivery"]
  Engine --> Health["Local reports and health journal"]
```

| Severity | Evidence at the reviewed revision | Change or next step |
| --- | --- | --- |
| Medium, confirmed | In `movie_monitor/http.py`, the standard-library path expanded gzip and deflate without a decoded limit, and the curl-backed path checked size after buffering. | Bound the standard-library path before and during decoding. Set the 10 MB libcurl download cap before each session is used. Loopback tests exercise chunked responses with no declared length, compressed responses and session reuse after a limit abort. See [provider operations](providers.md) for pacing and retry policy. |
| Medium | `scripts/backup_state.py` wrote directly to a final SQLite filename. An interrupted command could leave an incomplete backup, and Unix permissions depended on the shell umask. The beta state includes subscriber IDs and watches. | Use a private temporary file, verify it, and publish within the same directory. Exercise restoration with a live WAL and test cleanup on failure. |
| Medium, expected limitation | In `movie_monitor/delivery.py` and `movie_monitor/state.py`, a timeout can leave delivery outcome uncertain. Retrying without an acknowledgement can duplicate alerts. Provider coverage can also be degraded or stale. | Follow the [operations procedure](operations.md) and inspect the local evidence before taking action. Keep one monitor instance and measure provider availability independently. |
| Low, verification gap | The CI matrix checks style, tests and sample config. The CLI refuses unsafe options in its tested paths, but live provider schemas, Oracle restart, Telegram delivery, and package advisories require separate verification. | Keep public smoke checks opt-in and review dependencies before a service update. Use an isolated bot and service instance for integration testing. |

## Follow-up findings and review coverage

| Priority | Finding and evidence | Result |
| --- | --- | --- |
| Medium, confirmed | `Telegram.call` in `movie_monitor/notify.py` read the full response before validating it. Unvalidated retry metadata passed from the upstream JSON into polling wait times and outbox retry arithmetic. | Read at most 2 MiB plus one byte. Require a valid receipt envelope and accept only a positive integer retry delay within one day. Transport uncertainty still follows the outbox's existing review path. `tests/test_operations.py` covers the size limit, malformed receipts, and valid and invalid retry metadata. |
| Low, confirmed dependency match | An OSV query of the nine packages installed in the test venv matched the `pip` installer. It returned no matches for the pinned `curl-cffi` version in that environment. | Track installer updates independently of application dependencies. A clean install from trusted sources remains part of release verification. [pip advisory](https://github.com/advisories/GHSA-qwm4-qh6w-59xr) |

The starting PR commit `9b297e4` had 70 tracked paths. Run `git ls-tree -r --name-only 9b297e4` for the inventory. Use the [module map](architecture.md#modules) for first-party entry points.

| Paths | Review and verification |
| --- | --- |
| `movie_monitor/` (28), `monitor.py` | Traced configuration and locking, bot invite and alert ownership, catalogue and provider parsing, scheduling, readiness, deduplication and delivery, plus health and SQLite migrations. `tests/test_beta*.py`, `tests/test_watches.py`, `tests/test_providers.py`, `tests/test_readiness.py`, and `tests/test_migrations.py` exercise those boundaries. |
| `scripts/` (5), `deploy/` (1), `.github/` (1) | Reviewed backup, health and live evidence entry points, Telegram setup, Ubuntu service restrictions and the CI matrix. Tested the source-level backup and status boundaries. Deploy commands and checks against the real service were outside runtime verification. |
| Remaining root files (9), `docs/` (12), `tests/` (13) | Matched dependency and config settings to the package and user docs, reviewed fixture entry points and ran the suite. Historical investigation notes give context. Their live observations and upstream contracts were outside this review. |

Use `--validate`, the fixture suite, and a temporary SQLite backup to verify updates without contacting providers. For an acceptance check with separately authorized resources, use a disposable bot, test recipients, isolated database and a separately identified service instance. Confirm the bot commands, status transitions, and an actual booking receipt independently. Do not use a dry-run result as evidence of a live alert.

The changes need no schema or config migration. Reverting restores the previous HTTP and backup implementation. Verified backups remain ordinary SQLite databases. Treat a restore as a change to the deduplication and delivery timeline and verify it offline first. [Python SQLite online backup documentation](https://docs.python.org/3/library/sqlite3.html#sqlite3.Connection.backup)
