# Invite-only Telegram beta

Use a separate Telegram bot and `data/beta/state.sqlite3` for the beta. The
personal monitor continues to read `config.json`, send to its existing chats,
and use its existing state. Beta alerts are sent only to the private Telegram
chat that saved the watch.

## Set up

1. Create a dedicated bot with Telegram’s BotFather. In the project directory,
   run `.venv/bin/python scripts/setup_telegram.py --beta`. Paste the token into
   the hidden prompt and send the one-time setup message to the new bot from
   your own private chat. The helper writes the beta token and admin chat ID
   to `.env`. Use `.venv\Scripts\python.exe` on Windows.
2. Copy `watches.example.json` to `config.beta.json` for the monitor settings
   and compatibility with previous saved alerts. New alerts use the public
   city and movie catalogues. The bot shows up to ten titles for the chosen
   city. Guests can type all or part of a movie name to search the rest of the
   catalogue. Close spellings show suggestions to confirm.
   The bot requires a published release date on or before the same day in the
   following calendar month (IST). Currently showing films remain eligible.
   Guests select dates, theatres, languages, formats and showtimes, then review
   and save. The keyboard updates in place and keeps selections across pages.
   The bot checks every platform with a verified listing for the movie and city.
   An upstream outage shows partial coverage, including the verified fallback
   city list when the full shared region index cannot load.
3. Validate the catalogue, then start the beta in the foreground for a smoke
   test. Use this command only with a dedicated beta token and state database.

   ```bash
   .venv/bin/python -m movie_monitor --beta --validate
   .venv/bin/python -m movie_monitor --beta --loop --notify
   ```

4. In the private chat, send `/start`. Create an alert, check **My alerts**,
   edit it, and tap **Stop**. Send `/invite` and use the generated link from a
   separate Telegram account for a second check before sharing invitations.
   For a service on the existing Ubuntu layout, use the dedicated unit below.

   ```bash
   sudo install -m 644 deploy/movie-watch-beta.service /etc/systemd/system/movie-watch-beta.service
   sudo systemctl daemon-reload
   sudo systemctl enable --now movie-watch-beta.service
   sudo journalctl -u movie-watch-beta -n 50 --no-pager
   .venv/bin/python -m movie_monitor --beta --status
   ```

Stop the foreground process before enabling the unit. The existing personal
watchdog monitors the personal service. For beta operations, use its journal
and `data/beta/latest.json`. Keep the beta SQLite database when updating source.
It holds invitations, subscriptions, and alert receipts. The SQLite backup
helper supports a separate beta source and destination through its CLI options.

## Run the beta

- `/invite` creates one single-use link valid for 48 hours. Up to five joined
  guests and outstanding invitations combined can occupy seats. Your admin
  account has its own testing access. Send invitations privately.
- `/members` lists guest numbers and unused invitations. `/revoke <number>`
  removes a guest, stops their alerts, and frees the seat. Share a fresh invite
  to grant access again.
- Guests can save two active alerts. They can choose the date, time in IST,
  theatre, language and format, or choose any for optional
  criteria. **My alerts** shows saved settings and whether an alert is watching,
  expired, or paused following a catalogue change. Editing criteria starts the
  updated alert from the time of the edit. Stopping an alert cancels future
  sends for it, including queued alerts waiting for booking confirmation.
- Guests can browse any available shared city. The beta polls up to two
  distinct movie/city combinations at a time, with at most fourteen dates
  shared across watches for one combination and seven dates per watch.
- Existing listings are silently baselined. A guest gets one alert per matching
  performance, even if several of their watches match it. Provider readiness
  checks and cross-platform deduplication follow the normal monitor policy.
- Five guests is a starting operational ceiling. The provider scan is shared
  across guests. Adding a movie/city or more dates increases upstream requests.
  Before increasing limits, measure VM memory and CPU with both services
  running, review provider errors and retries, and confirm that the instance
  still fits the OCI plan and current provider permissions.
