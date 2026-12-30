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
| Medium | In `movie_monitor/http.py`, the standard-library path limited compressed bytes and then expanded gzip and deflate in memory without a decoded limit. | Apply the existing 10 MB budget both before and during decoding. Provider pacing and retry policy remain documented in [provider operations](providers.md). The curl-backed path still checks the already-buffered response. |
| Medium | `scripts/backup_state.py` wrote directly to a final SQLite filename. An interrupted command could leave an incomplete backup, and Unix permissions depended on the shell umask. The beta state includes subscriber IDs and watches. | Use a private temporary file, verify it, and publish within the same directory. Exercise restoration with a live WAL and test cleanup on failure. |
| Medium, expected limitation | In `movie_monitor/delivery.py` and `movie_monitor/state.py`, a timeout can leave delivery outcome uncertain. Retrying without an acknowledgement can duplicate alerts. Provider coverage can also be degraded or stale. | Follow the [operations procedure](operations.md) and inspect the local evidence before taking action. Keep one monitor instance and measure provider availability independently. |
| Low, verification gap | The CI matrix checks style, tests and sample config. The CLI refuses unsafe options in its tested paths, but live provider schemas, Oracle restart, Telegram delivery, and package advisories require separate verification. | Keep public smoke checks opt-in and review dependencies before a service update. Use an isolated bot and service instance for integration testing. |

The review inventoried all 69 tracked paths. It traced the CLI, scheduler, Telegram invite and command handling, provider adapters, readiness, SQLite migrations and delivery, health and deployment scripts, configuration, CI and test entry points. Research and fixture documents were consulted for context. Live traffic, provider contracts, VM state, historical commits, and dependency internals were outside verification.

The changes need no schema or config migration. Reverting restores the previous HTTP and backup implementation. Verified backups remain ordinary SQLite databases. Treat a restore as a change to the deduplication and delivery timeline and verify it offline first. [Python SQLite online backup documentation](https://docs.python.org/3/library/sqlite3.html#sqlite3.Connection.backup)
