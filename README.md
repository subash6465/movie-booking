# Movie Booking Watch

A Python service that watches movie listings and sends Telegram alerts when a
new matching show becomes bookable. Supports BookMyShow and District,
with up to five independent movie preferences in one JSON file.

The bot sends **booking-opening alerts only**. Failures, recovery events and
provider coverage details stay in local logs and status files. No seat holds,
booking automation, payment handling or web UI are included.

## Quick start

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

The commands above send no messages. To configure Telegram privately:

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
| `data/ops/` | Local watchdog logs and genuine-opening verification |

Keep the production database: deleting it loses deduplication history. A process
lock prevents two monitors from using the same database. Runtime data, credentials,
virtual environments and generated artifacts are excluded from source control.

```bash
.venv/bin/python -m movie_monitor --notify --status
sudo journalctl -u movie-watch -n 50 --no-pager
```

`--status` reads JSON only; it does not need credentials or change database state.
Operational messages never go to the Telegram group. For services, logs use the
systemd journal; [operations](docs/operations.md) covers installation, diagnostics
and safe manual database backups. Automatic backups are intentionally absent.

## Invite-only Telegram beta

The optional beta uses a separate bot and database. Guests create, view, edit
and stop their own booking alerts in a private Telegram chat. It starts with up
to five invited guests and two active alerts per person. Guests choose a city,
then select or search for a movie with a published release date. Dates,
showtimes, theatres, languages and formats are selected in Telegram. The bot
checks every platform with a verified listing for the movie and city.
See [beta setup](docs/telegram-beta.md).

## Development

```bash
.venv/bin/python -m pip install -e ".[dev]"
.venv/bin/python -m ruff check .
.venv/bin/python -m ruff format --check .
.venv/bin/python -m unittest discover -s tests -q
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
