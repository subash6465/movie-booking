# Movie Hawk

Movie Hawk watches BookMyShow and District and sends a Telegram alert when a
matching show becomes bookable. Invited guests create, view, edit and stop
their own alerts in a private chat. They can choose the movie, city, dates,
showtimes, theatres, languages and formats.

Start with up to five invited guests and two active alerts per person. For the
bot and deployment, see [Movie Hawk setup](docs/telegram-beta.md) and
[Oracle operations](docs/operations.md).

[Run modes](#run-modes) · [Alert rules](#alert-rules) · [Configuration](docs/configuration.md) · [Architecture](docs/architecture.md) · [Development checks](#development) · [Review evidence](docs/security-review.md)

## Run modes

| Mode | Entry point | Data and external services |
| --- | --- | --- |
| Invite-only Telegram bot | `python -m movie_monitor --beta --loop --notify` | Uses `config.beta.json`, the beta bot and private admin ID, and `data/beta/state.sqlite3` by default. Shared discovery feeds per-guest alert rules. |
| JSON-configured monitor | `python -m movie_monitor` | Uses `config.json` and polls the booking providers once by default. Without `--notify`, it writes to `data/dry-run` and sends no alerts. Add `--loop` for continuous polling or `--notify` for configured recipients and separate notifying state. |
| Offline validation and tests | `python -m movie_monitor --config watches.example.json --validate` or the [development commands](#development) | Validation checks the configuration shape only. Tests use fixtures, mocks, temporary SQLite files, and loopback HTTP. |
| Read existing status | `python -m movie_monitor --beta --status` for beta | Reads `latest.json` alongside the selected state database. It needs no bot token and performs no provider checks. |

## Run the JSON-configured monitor locally

Requires Python 3.12+; Python 3.12 is the recommended runtime. No browser or
Chromium installation is needed. Run commands from the project directory.

Windows PowerShell:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
Copy-Item watches.example.json config.json
.\.venv\Scripts\python.exe -m movie_monitor --validate
.\.venv\Scripts\python.exe -m movie_monitor
```

Linux:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e .
cp watches.example.json config.json
.venv/bin/python -m movie_monitor --validate
.venv/bin/python -m movie_monitor
```

Copy the example only for a **new installation**. Keep an existing `config.json`.
The example watches Avengers: Doomsday, English, Chennai, 17-20 December 2026,
with any theatre, format or show-start time. Movie identifiers are explicit
validation guards and need verification when adding another movie.

The commands above send no messages. The final command does make a live provider
scan when dates are active. Use `--validate` alone for an offline smoke check.
The sample dates are illustrative and eventually expire. To configure Telegram privately:

```bash
# On Windows use .\.venv\Scripts\python.exe instead.
.venv/bin/python scripts/setup_telegram.py
.venv/bin/python -m movie_monitor --loop --notify
```

The helper hides the token, discovers the numeric group ID and saves `.env`.
Its optional setup test needs explicit confirmation. The bot must already be in
the group. Do not put credentials in JSON or commit `.env`.

`monitor.py` and the installed `movie-watch` command call the same CLI as
`python -m movie_monitor`. Stop with Ctrl+C or SIGTERM. `--loop` keeps running
until stopped; expired watches become idle and can be edited without a restart.

## Alert rules

- Existing matching listings are saved silently on the first successful check.
  This includes sold-out and unavailable listings; reopening a baseline show
  does not create an alert.
- A later new performance needs fresh positive listing stock. BookMyShow needs
  an accepted map read. A District show with a matching BookMyShow counterpart
  waits for BookMyShow to pass. District-only listings may alert when District
  verification is unavailable; explicitly closed maps do not qualify.
- Deduplication uses movie, city, canonical theatre and local show-start minute.
  It survives restarts. Provider, screen, session ID, language and format do not
  create another alert for the same performance.
- Platforms eligible under this policy are combined. There is no aggregation
  wait: the first eligible platform can alert immediately. A later
  platform offering the same performance does not trigger another alert.
- Detection time means the first accepted map check, or the first listing
  observation for District-only fallback. Neither is an exact provider opening
  timestamp. Seats may disappear before the user opens the link.
- Ambiguous Telegram delivery outcomes require manual review rather than an
  automatic resend that could duplicate an accepted message.
- Opening alerts include optional category inventory/prices, auditorium, subtitles
  and explicit audio details when validated. District counts must reconcile with
  show totals; BookMyShow gets category status/prices without guessed seat counts.
  Missing or inconsistent extras never block a valid opening alert. Details carry
  their platform and check time; see [validation rules](docs/alert-details.md).

Polling normally runs about once a minute with independent backoff and paced HTTP
requests. BookMyShow discovery and cinema checks have separate schedules.
Fast scheduler wakeups do not mean every cinema is polled every second.

Pending new shows have separate asynchronous map checks, normally retrying a
business rejection after two seconds. Successful checks wake delivery immediately.
Access denials/rate limits back off. See [readiness rules](docs/booking-readiness.md).

## Configuration, state and logs

Edit `config.json`; valid changes reload about every five seconds. Invalid
preferences pause new alerts while checks continue using the last valid config.
New preferences receive a new silent baseline. Scheduling changes retain it.
See [configuration](docs/configuration.md) for all fields and theatre aliases.

| Path | Purpose |
| --- | --- |
| `config.json` | Private, editable preferences; ignored by Git |
| `.env` | Telegram credentials and group IDs; ignored by Git |
| `data/watch/state.sqlite3` | Production baselines, offers and delivery history |
| `data/dry-run/state.sqlite3` | Separate default state for runs without `--notify` |
| `data/watch/latest.json` | Current provider and delivery status |
| `config.beta.json`, `data/beta/` | Beta catalogue configuration, subscriber state, and status report |
| `data/ops/` | Local watchdog logs and genuine-opening verification |

Keep the production database: deleting it loses deduplication history. A process
lock prevents two monitors from using the same database. Runtime data, credentials,
virtual environments and generated artifacts are excluded from source control.

`--notify --status` reads the JSON-configured monitor's status file without
needing credentials or changing database state. Movie Hawk uses
`--beta --status` and logs to the systemd journal. See
[operations](docs/operations.md) for diagnostics and manual database backups.

## Development

```bash
.venv/bin/python -m pip install -e ".[dev]"
.venv/bin/python -m ruff check .
.venv/bin/python -m ruff format --check .
.venv/bin/python -m unittest discover -s tests -q
.venv/bin/python -m movie_monitor --config watches.example.json --validate
```

Tests use temporary databases and a loopback HTTP server. They do not send real
Telegram messages or poll booking providers. CI defines the same checks on
Windows/Linux with Python 3.12/3.13. See [contributing](CONTRIBUTING.md) and the
[architecture](docs/architecture.md) for module boundaries and extension rules.

## Limits

Provider endpoints are public website implementation details, not contracted
partner APIs. Schema changes, cached data, HTTP 403/429 and outages can reduce
coverage. Polling can miss short-lived openings. A blocked initial scope must
baseline silently when it first recovers. Unknown theatre-name mappings can
prevent reliable cross-platform deduplication until a verified alias is added.

The service runs independently of your computer on Oracle, but free-tier capacity,
VM reclamation and free-account allowances remain external constraints. It cannot
guarantee uninterrupted service, zero missed alerts, or successful checkout.
See [provider contracts and limitations](docs/providers.md).

Listing availability can disagree with the booking backend. BookMyShow's map-read
path is verified; District's unresolved verification has an explicitly authorized
District-only listing fallback. Known matching BookMyShow failures still block it.
The [Marina Mall investigation](docs/booking-readiness-investigation.md) records
the reproduced failure and working control.

Counts describe provider-reported inventory at check time, not reserved seats or
guaranteed auditorium capacity. BookMyShow numeric inventory remains unverified
and is omitted. See [inventory research](docs/seat-inventory-research.md).
