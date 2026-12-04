"""Invite-only Telegram subscriptions, stored with the beta monitor's state."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, timedelta
from difflib import SequenceMatcher

from .config import normalized
from .core import IST, Show, clock_minutes
from .discovery import CITIES, exact, release_error, watch_days
from .identity import preference_matches

MAX_GUESTS = 5
MAX_WATCHES = 2
MAX_CATALOGUE = 2
MAX_DATES = 7
MAX_SHARED_DATES = 14
STEPS = ("dates", "theatres", "languages", "formats", "time_windows", "home")
TIME_PRESETS = {"Morning": "08:00-12:00", "Evening": "17:00-23:59"}
FIELDS = {"languages": "Language", "formats": "Format", "theatres": "Theatre"}
PRESETS = {
    "languages": ("English", "Tamil", "Hindi", "Telugu", "Malayalam", "Kannada"),
    "formats": ("IMAX", "Standard", "2D", "3D", "EPIQ", "4DX", "Dolby Cinema"),
}
MENU = [[("New alert", "new"), ("My alerts", "watches")]]


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def choice_key(city, movie):
    return digest(
        repr(
            (
                city,
                movie.get("district"),
                movie.get("bms_path"),
                movie["title"],
                movie.get("release"),
            )
        )
    )[:16]


def theatre_matches(query, options):
    words = normalized(query).split()
    if not words:
        return []
    phrase = " ".join(words)
    compact = "".join(words)
    matches = []
    for index, label in enumerate(options):
        name = normalized(label)
        if name == phrase:
            score = 3
        elif len(compact) >= 2 and compact in name.replace(" ", ""):
            score = 2
        elif len(phrase) >= 4:
            tokens = name.split()
            candidates = (" ".join(tokens[i : i + len(words)]) for i in range(len(tokens)))
            score = max(
                (SequenceMatcher(None, phrase, candidate).ratio() for candidate in candidates),
                default=0,
            )
        else:
            score = 0
        if score >= 0.82:
            matches.append((-score, index))
    return [index for _, index in sorted(matches)]


def catalogue_app(app):
    """Collect each verified movie/city/date once, regardless of user filters."""
    watches = [watch for watch in app["watches"] if watch.get("enabled", True)]
    if not 1 <= len(watches) <= MAX_CATALOGUE:
        raise ValueError(f"Beta catalogue needs 1–{MAX_CATALOGUE} enabled movie/city entries")
    if len({(normalized(w["movie"]), w["city"]) for w in watches}) != len(watches):
        raise ValueError("Use one beta catalogue entry per movie and city")
    for watch in watches:
        if len(watch["dates"]) > MAX_DATES or any(
            not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) for day in watch["dates"]
        ):
            raise ValueError(f"Beta catalogue entries need 1–{MAX_DATES} explicit dates")
    return {
        **app,
        "watches": [
            {**watch, "languages": [], "formats": [], "theatres": [], "time_windows": {}}
            for watch in watches
        ],
    }


def parse_windows(text, dates):
    windows = {}
    for line in filter(None, (line.strip() for line in text.splitlines())):
        if re.match(r"^(?:\*|\d{4}-\d{2}-\d{2})\s", line):
            day, choices = line.split(maxsplit=1)
        else:
            day, choices = "*", line
        if day != "*" and day not in dates:
            raise ValueError("Use a date you selected, or use * for all selected dates.")
        for choice in choices.split(","):
            pair = [value.strip() for value in choice.split("-")]
            if len(pair) != 2 or clock_minutes(pair[0]) > clock_minutes(pair[1]):
                raise ValueError("Use HH:MM-HH:MM in IST. Split overnight times across dates.")
            windows.setdefault(day, []).append(pair)
    if not windows or any(len(ranges) > 3 for ranges in windows.values()):
        raise ValueError("Enter up to three time windows per date or choose Any.")
    return windows


def summary(watch):
    windows = watch["time_windows"]
    times = "; ".join(
        f"{'All dates' if day == '*' else day} " + ", ".join("–".join(pair) for pair in ranges)
        for day, ranges in sorted(windows.items())
    )
    return "\n".join(
        [
            f"{watch['movie']} · {watch['city'].title()}",
            "Dates: " + (", ".join(watch["dates"]) or "Choose dates"),
            "Showtimes (IST): " + (times or "Any"),
            *(
                f"{label}: " + (values if len(values) <= 250 else values[:247] + "…")
                for field, label in FIELDS.items()
                if (values := ", ".join(watch[field]) or "Any")
            ),
        ]
    )


@dataclass
class Reply:
    text: str
    buttons: list | tuple = ()
    edit_id: int | None = None


class BetaBot:
    def __init__(self, db, admin, app, discovery=None):
        self.db = db
        self.admin = admin
        self.discovery = discovery
        self.set_catalogue(app)
        db.executescript("""
            CREATE TABLE IF NOT EXISTS beta_members (
                id INTEGER PRIMARY KEY AUTOINCREMENT, chat TEXT UNIQUE NOT NULL);
            CREATE TABLE IF NOT EXISTS beta_invites (
                digest TEXT PRIMARY KEY, expires TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS beta_watches (
                id INTEGER PRIMARY KEY AUTOINCREMENT, chat TEXT NOT NULL,
                created TEXT NOT NULL, preferences TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS beta_watch_chat ON beta_watches(chat);
            CREATE TABLE IF NOT EXISTS beta_drafts (
                chat TEXT PRIMARY KEY, preferences TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS beta_updates (
                id INTEGER PRIMARY KEY, seen TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS beta_updates_seen ON beta_updates(seen);
        """)

    def set_catalogue(self, app):
        self.catalogue = {digest(w["id"])[:16]: w for w in app["watches"]}
        self.aliases = app["theatre_aliases"]

    def _days(self, entry, at):
        today = at.astimezone(IST).date().isoformat()
        return [day for day in entry["dates"] if day >= today]

    def _entry(self, watch):
        source = watch.get("source")
        if not source:
            return self.catalogue.get(watch.get("catalogue"))
        # Reuse an operator-verified link if discovery saw only one platform.
        # A title match by itself cannot establish that these are the same film.
        available = source["providers"]
        for known in self.catalogue.values():
            if known["city"] != watch["city"] or exact(known["movie"]) != exact(watch["movie"]):
                continue
            shared = available.keys() & known["providers"].keys()
            if shared and all(
                str(available[name].get(field)) == str(known["providers"][name].get(field))
                for name, field in (("district", "content_id"), ("bookmyshow", "event_group"))
                if name in shared
            ):
                return {**source, "providers": {**known["providers"], **available}}
        return source

    def _effective_watch(self, watch):
        entry = self._entry(watch)
        return {**watch, "providers": sorted(entry["providers"])} if entry else watch

    def _state(self, watch, at):
        today = at.astimezone(IST).date().isoformat()
        future = {day for day in watch["dates"] if day >= today}
        if not future:
            return "Expired"
        if watch.get("source"):
            return "Watching"
        entry = self.catalogue.get(watch["catalogue"])
        if (
            not entry
            or (entry["movie"], entry["city"]) != (watch["movie"], watch["city"])
            or not future <= set(entry["dates"])
        ):
            return "Paused · catalogue changed"
        return "Watching"

    def _watches(self, chat):
        return [
            (row["id"], self._effective_watch(json.loads(row["preferences"])))
            for row in self.db.execute(
                "SELECT id, preferences FROM beta_watches WHERE chat=? ORDER BY id", (chat,)
            )
        ]

    def routes(self, at):
        routes = {}
        for row in self.db.execute(
            """
            SELECT chat, created, preferences FROM beta_watches
            WHERE chat=? OR chat IN (SELECT chat FROM beta_members)
        """,
            (self.admin,),
        ):
            watch = json.loads(row["preferences"])
            if self._state(watch, at) == "Watching":
                routes.setdefault(row["chat"], []).append(
                    (row["created"], self._effective_watch(watch))
                )
        return routes

    def collections(self, routes, settings, at):
        """One collection per verified identity, shared across private watches."""
        if self.discovery is None:
            return list(self.catalogue.values())
        today = at.astimezone(IST).date().isoformat()
        groups, legacy = {}, {}
        for watches in routes.values():
            for _, watch in watches:
                source = self._entry(watch)
                key = (watch["city"], exact(watch["movie"]))
                if not watch.get("source"):
                    legacy[key] = source
                group = groups.setdefault(
                    key,
                    {
                        "id": "beta-" + digest(repr(key))[:16],
                        "movie": watch["movie"],
                        "city": watch["city"],
                        "dates": set(),
                        "providers": {},
                        "poll_seconds": settings["poll_seconds"],
                        "beta_shared": True,
                    },
                )
                group["dates"].update(day for day in watch["dates"] if day >= today)
                group["providers"].update(
                    {name: source["providers"][name] for name in watch["providers"]}
                )
                if source.get("coordinates"):
                    group["coordinates"] = source["coordinates"]
        watches = []
        for key, group in groups.items():
            old = legacy.get(key)
            if (
                old
                and group["dates"] <= set(old["dates"])
                and set(group["providers"]) <= old["providers"].keys()
            ):
                watches.append(old)
            else:
                watches.append({**group, "dates": sorted(group["dates"])})
        return watches

    def eligible(self, routes, target, performance, offers, at):
        watches = [
            watch
            for created, watch in routes.get(target, ())
            if created < performance["first_seen"]
            and watch["city"] == performance["city"]
            and normalized(watch["movie"]) == normalized(performance["movie"])
        ]
        return [
            offer
            for offer in offers
            if watches
            and any(
                offer["provider"] in watch["providers"]
                and self._matches_source(watch, offer)
                and preference_matches(Show.from_dict(offer), watch, self.aliases, at)
                for watch in watches
            )
        ]

    def _matches_source(self, watch, offer):
        source = watch.get("source")
        if not source:
            return True
        if exact(watch["movie"]) != exact(offer["movie"]):
            return False
        settings = self._entry(watch)["providers"][offer["provider"]]
        if offer["provider"] == "district":
            return offer["movie_id"] == str(settings["content_id"])
        return offer.get("booking_data", {}).get("event_group") == settings["event_group"]

    def handle(self, update, at, username=None):
        """Commit the update and its mutations together before acknowledging it."""
        at = at.astimezone(UTC)
        callback = update.get("callback_query")
        message = callback.get("message") if callback else update.get("message")
        if not message or message.get("chat", {}).get("type") != "private":
            return None, None, None
        sender = callback if callback else message
        chat_id = message["chat"].get("id")
        if type(chat_id) is not int or chat_id <= 0 or sender.get("from", {}).get("id") != chat_id:
            return None, None, None
        chat = str(chat_id)
        data = sender.get("data" if callback else "text", "")
        query = callback.get("id") if callback else None
        clicked = message.get("message_id") if callback else None
        edit_id = clicked if type(clicked) is int and clicked > 0 else None
        if not isinstance(data, str) or len(data) > 1500:
            return query, chat, None
        if not self._is_member(chat):
            command, _, code = data.strip().partition(" ")
            if (
                callback
                or command != "/start"
                or not re.fullmatch(r"invite_[\w-]{24}", code, re.ASCII)
            ):
                return None, None, None
            if not self.db.execute(
                "SELECT 1 FROM beta_invites WHERE digest=? AND expires>?",
                (digest(code), at.isoformat()),
            ).fetchone():
                return None, None, None
        with self.db:
            self.db.execute(
                "DELETE FROM beta_updates WHERE seen < ?", ((at - timedelta(days=2)).isoformat(),)
            )
            if not self.db.execute(
                "INSERT OR IGNORE INTO beta_updates VALUES (?, ?)",
                (update["update_id"], at.isoformat()),
            ).rowcount:
                return query, chat, None
            reply = self._handle(chat, data.strip(), bool(callback), at, username, edit_id)
            if reply and edit_id:
                reply.edit_id = edit_id
        return query, chat, reply

    def _is_member(self, chat):
        return (
            chat == self.admin
            or self.db.execute("SELECT 1 FROM beta_members WHERE chat=?", (chat,)).fetchone()
            is not None
        )

    def _handle(self, chat, text, callback, at, username, edit_id):
        command, _, arg = text.partition(" ")
        if not self._is_member(chat):
            self.db.execute("DELETE FROM beta_invites WHERE digest=?", (digest(arg),))
            self.db.execute("INSERT INTO beta_members(chat) VALUES (?)", (chat,))
            return Reply("You’re in! Create an alert or view your alerts here.", MENU)

        if not callback and chat == self.admin and command in ("/invite", "/members", "/revoke"):
            return self._admin(command, arg, at, username)
        if not callback and command in ("/start", "/help"):
            text = "Create an alert for new matching shows, or manage your existing alerts."
            if chat == self.admin:
                text += "\nAdmin commands: /invite, /members, /revoke <guest number>."
            return Reply(text, MENU)
        if (not callback and command == "/watches") or (callback and text == "watches"):
            return self._list(chat, at)
        if (not callback and command == "/cancel") or (callback and text == "cancel"):
            self.db.execute("DELETE FROM beta_drafts WHERE chat=?", (chat,))
            return Reply("Setup cancelled.", MENU)
        if (not callback and command == "/new") or (callback and text == "new"):
            return self._begin(chat, at)
        if callback and re.fullmatch(r"(?:edit|stop|confirm):[0-9]{1,18}", text):
            action, _, watch_id = text.partition(":")
            return self._manage(chat, action, int(watch_id), at)

        row = self.db.execute(
            "SELECT preferences FROM beta_drafts WHERE chat=?", (chat,)
        ).fetchone()
        if row:
            draft = json.loads(row[0])
            if edit_id and text.partition(":")[0] == draft["nonce"]:
                draft["edit_id"] = edit_id
            return self._draft_action(chat, draft, text, callback, at)
        return Reply("Choose what you’d like to do.", MENU)

    def _expire_invites(self, at):
        self.db.execute("DELETE FROM beta_invites WHERE expires <= ?", (at.isoformat(),))

    def _admin(self, command, arg, at, username):
        self._expire_invites(at)
        members = self.db.execute("SELECT id, chat FROM beta_members ORDER BY id").fetchall()
        outstanding = self.db.execute("SELECT COUNT(*) FROM beta_invites").fetchone()[0]
        if command == "/members":
            numbers = ", ".join(str(row["id"]) for row in members) or "none"
            return Reply(
                f"Guests: {len(members)}/{MAX_GUESTS}\nGuest numbers: {numbers}\nUnused invites: {outstanding}"
            )
        if command == "/revoke":
            row = next((member for member in members if str(member["id"]) == arg), None)
            if row is None:
                return Reply("Use /members, then /revoke followed by a guest number.")
            guest = row["chat"]
            for table in ("beta_members", "beta_watches", "beta_drafts"):
                self.db.execute(f"DELETE FROM {table} WHERE chat=?", (guest,))
            return Reply(f"Guest {arg} was removed and their alerts were stopped.")
        if len(members) + outstanding >= MAX_GUESTS:
            return Reply("All guest places are taken or reserved by outstanding invites.")
        code = "invite_" + secrets.token_urlsafe(18)
        expires = (at + timedelta(days=2)).isoformat()
        self.db.execute("INSERT INTO beta_invites VALUES (?, ?)", (digest(code), expires))
        how = (
            f"https://t.me/{username}?start={code}"
            if username
            else f"Send /start {code} to this bot."
        )
        return Reply(f"One guest can use this invite within 48 hours.\n{how}")

    def _list(self, chat, at):
        watches = self._watches(chat)
        if not watches:
            return Reply("You have no saved alerts.", MENU)
        text, buttons = [], []
        for watch_id, watch in watches:
            text.append(f"#{watch_id} · {self._state(watch, at)}\n{summary(watch)}")
            buttons.append(
                [
                    (f"Edit #{watch_id}", f"edit:{watch_id}"),
                    (f"Stop #{watch_id}", f"stop:{watch_id}"),
                ]
            )
        return Reply("\n\n".join(text), [*buttons, *MENU])

    def _manage(self, chat, action, watch_id, at):
        watch = dict(self._watches(chat)).get(watch_id)
        if watch is None:
            return Reply("That alert is no longer available.", MENU)
        if action == "stop":
            return Reply(
                f"Stop this alert for {watch['movie']}?",
                [[("Stop alert", f"confirm:{watch_id}"), ("Keep it", "watches")]],
            )
        if action == "confirm":
            self.db.execute("DELETE FROM beta_watches WHERE id=? AND chat=?", (watch_id, chat))
            return Reply(f"Alert #{watch_id} stopped.", MENU)
        field = (
            "home"
            if watch.get("source") or watch.get("catalogue") in self.catalogue
            else "catalogue"
        )
        draft = {**watch, "id": watch_id, "nonce": secrets.token_hex(5), "field": field}
        if watch.get("source"):
            draft.update(
                browse_city=watch["city"],
                movies=[watch["source"]["listed"]],
                coordinates=watch["source"].get("coordinates"),
            )
        return self._draft_reply(chat, draft, at)

    def _begin(self, chat, at):
        if self.discovery:
            self.discovery.request("cities", "")
        draft = {
            "nonce": secrets.token_hex(5),
            "id": None,
            "field": "city" if self.discovery else "catalogue",
        }
        return self._draft_reply(chat, draft, at)

    def _draft_reply(self, chat, draft, at, error=None):
        self.db.execute(
            "INSERT INTO beta_drafts VALUES (?, ?) ON CONFLICT(chat) DO UPDATE SET preferences=excluded.preferences",
            (chat, json.dumps(draft)),
        )
        reply = self._form(draft, at)
        reply.edit_id = draft.get("edit_id")
        if error:
            reply.text = f"{error}\n\n{reply.text}"
        return reply

    def _form(self, draft, at):
        field = draft["field"]
        entry = self._entry(draft)
        nonce = draft["nonce"]

        def option(label, target):
            return label, f"{nonce}:{target}"

        cancel = [[("Cancel setup", "cancel")]]
        back = [[option("Done", "home"), *cancel[0]]]
        if self.discovery and field in ("city", "movies", "lookup"):
            return self._discovery_form(draft, option, cancel, at)
        if draft.get("source"):
            back = [[option("Back", "back"), option("Continue", "advance")], *cancel]
        if field == "catalogue" or not entry:
            entries = [
                [option(f"{item['movie'][:45]} · {item['city'][:16].title()}", f"pick:{key}")]
                for key, item in self.catalogue.items()
                if self._days(item, at)
            ]
            text = (
                "Choose a movie and city." if entries else "There are no upcoming catalogue dates."
            )
            return Reply(text, [*entries, *back] if entry else [*entries, *cancel])
        if field == "home":
            return Reply(
                summary(draft),
                [
                    [
                        option("Change city or movie", "city" if self.discovery else "catalogue"),
                        option("Dates", "dates"),
                    ],
                    [option("Showtimes", "time_windows")],
                    [option(label, key) for key, label in FIELDS.items()],
                    [option("Save alert", "save"), *cancel[0]],
                ],
            )
        if field == "dates":
            page = draft.get("date_page", 0)
            choices = (
                watch_days(entry, at.astimezone(IST).date())
                if draft.get("source")
                else self._days(entry, at)
            )
            values = choices[page * MAX_DATES : (page + 1) * MAX_DATES]
            buttons = [
                [option(("✓ " if value in draft[field] else "○ ") + value, f"toggle:{value}")]
                for value in values
            ]
            count = f"{len(draft['dates'])} selected"
            if not draft.get("source"):
                return Reply(
                    f"Choose dates, then tap Done. {count}.",
                    [*buttons, [option("Select all", "all")], *back],
                )
            nav = self._page_buttons(option, "date_page", page, len(choices), MAX_DATES)
            prompt = f"{draft['movie']} · Release date {entry['release']}\nChoose up to {MAX_DATES} show dates (IST), or type a date as YYYY-MM-DD.\n{count}."
            return Reply(prompt, [*buttons, *nav, *back])
        if field == "time_windows":
            selected = {"-".join(pair) for pair in draft[field].get("*", [])}
            return Reply(
                "Send times in IST, for example 18:00-22:00. Use commas for multiple ranges. "
                "For date-specific times, start a line with a selected date, for example 2026-12-17 18:00-22:00. "
                "A date-specific line overrides the default window. Dates without a window allow any time.",
                [
                    [
                        option(("✓ " if window in selected else "○ ") + label, f"time:{window}")
                        for label, window in TIME_PRESETS.items()
                    ],
                    [option("Any time", "any")],
                    *back,
                ]
                if draft.get("source")
                else [[option("Any time", "any")], *back],
            )
        options = self._options(entry, field)
        visible = self._filter_indices(draft, field, options)
        page = draft.get("filter_page", 0)
        buttons = [
            [
                option(
                    ("✓ " if options[i] in draft[field] else "○ ") + options[i],
                    f"preset:{field}:{i}",
                )
            ]
            for i in visible[page * 10 : (page + 1) * 10]
        ]
        nav = self._page_buttons(option, f"filter_page:{field}", page, len(visible), 10)
        if field == "theatres" and draft.get("theatre_query"):
            nav.append([option("Show all theatres", "all_theatres")])
            prompt = (
                "Choose the theatre you meant."
                if visible
                else "No theatres found. Enter the exact theatre name or show all theatres."
            )
            return Reply(
                f"{prompt}\n{len(draft[field])} selected.",
                [*buttons, *nav, [option("Any", "any")], *back],
            )
        if draft.get("source"):
            prompt = f"Choose {FIELDS[field].lower()} for this alert. You can also type an exact name as listed."
            if not options:
                prompt = f"The provider hasn’t published {FIELDS[field].lower()} choices yet. Choose Any to continue."
            return Reply(
                f"{prompt}\n{len(draft[field])} selected.",
                [*buttons, *nav, [option("Any", "any")], *back],
            )
        return Reply(
            f"Choose {FIELDS[field].lower()} below, type up to five exact names separated by commas, or choose Any.",
            [*buttons, [option("Any", "any")], *back],
        )

    def _theatres(self, entry):
        return tuple(alias["name"] for alias in self.aliases if alias["city"] == entry["city"])[:8]

    def _options(self, entry, field):
        if entry.get("release"):
            return entry.get(field, [])
        return self._theatres(entry) if field == "theatres" else PRESETS.get(field, ())

    def _filter_indices(self, draft, field, options):
        query = draft.get("theatre_query") if field == "theatres" else None
        return theatre_matches(query, options) if query else range(len(options))

    def _option_index(self, field, value, options):
        origin, _, index = value.partition(":")
        if origin == field and index.isdecimal() and int(index) < len(options):
            return int(index)
        return None

    def _page_buttons(self, option, action, page, length, size):
        buttons = []
        if page:
            buttons.append(option("‹ Previous", f"{action}:{page - 1}"))
        if (page + 1) * size < length:
            buttons.append(option("Next ›", f"{action}:{page + 1}"))
        return [buttons] if buttons else []

    def _discovery_form(self, draft, option, cancel, at):
        if draft["field"] == "city":
            cities = getattr(self.discovery, "cities", CITIES)
            page = draft.get("city_page", 0)
            cities = sorted(cities.items(), key=lambda item: item[1][0])
            place = [
                option(label, f"city_pick:{slug}")
                for slug, (label, _) in cities[page * 10 : (page + 1) * 10]
            ]
            buttons = [place[index : index + 2] for index in range(0, len(place), 2)]
            return Reply(
                "Choose your city, or type its name.",
                [
                    *buttons,
                    *self._page_buttons(option, "city_page", page, len(cities), 10),
                    *cancel,
                ],
            )
        if draft.get("pending"):
            heading = (
                "Checking the provider’s listing…"
                if draft["pending"] != "city"
                else "Finding movies in your city…"
            )
            return Reply(heading, [[option("Change city", "city")], *cancel])
        movies = draft.get("movies", [])
        today = at.astimezone(IST).date()
        visible = draft.get("matches")
        if visible is None:
            eligible = [i for i, movie in enumerate(movies) if not release_error(movie, today)]
            rest = [i for i in range(len(movies)) if i not in eligible]
            visible = (eligible + rest)[:10]
        cities = getattr(self.discovery, "cities", CITIES)
        city = cities.get(draft["browse_city"], (draft["browse_city"].title(), ""))[0]
        buttons = []
        for i in visible[:10]:
            movie = movies[i]
            annotation = (
                f" · {movie['release'][5:]}"
                if draft.get("matches") is not None and movie.get("release")
                else ""
            )
            token = choice_key(draft["browse_city"], movie)
            buttons.append([option(movie["title"][:55] + annotation, f"movie_pick:{token}")])
        note = ""
        if draft.get("unavailable"):
            note = (
                "\nSome listings are temporarily unavailable from "
                + " and ".join(draft["unavailable"])
                + "."
            )
        title = f"Movies in {city}. Choose a title below, or type the exact title as it appears on the provider."
        if draft.get("matches") is not None:
            title = "Choose the exact listing you meant."
        if not visible:
            title = f"No verified titles are available in {city} right now. You can still try an exact title."
        return Reply(
            title + note,
            [
                *buttons,
                [option("Change city", "city"), option("Refresh list", "refresh_movies")],
                *cancel,
            ],
        )

    def _request_discovery(self, chat, draft, kind, value, at):
        draft.update(field="lookup" if kind != "city" else "movies", pending=kind, lookup=value)
        result = self.discovery.request(kind, draft["browse_city"], value)
        if result is not None:
            return self._complete_discovery(chat, draft, result, at)
        return self._draft_reply(chat, draft, at)

    def discovery_replies(self, at):
        if not self.discovery:
            return []
        self.discovery.reap()
        replies = []
        with self.db:
            for row in self.db.execute("SELECT chat, preferences FROM beta_drafts").fetchall():
                draft = json.loads(row["preferences"])
                if not draft.get("pending"):
                    continue
                chat = row["chat"]
                result = self.discovery.request(
                    draft["pending"], draft["browse_city"], draft.get("lookup")
                )
                if result is not None:
                    replies.append((chat, self._complete_discovery(chat, draft, result, at)))
        return replies

    def _complete_discovery(self, chat, draft, result, at):
        kind = draft.pop("pending")
        lookup = draft.pop("lookup", None)
        draft["field"] = "movies"
        if result.get("error"):
            return self._draft_reply(chat, draft, at, result["error"])
        if kind == "city":
            draft.update(
                movies=result["movies"],
                coordinates=result.get("coordinates"),
                unavailable=result.get("unavailable", []),
                matches=None,
            )
        elif kind == "search":
            found = result["movies"]
            if len(found) == 1:
                return self._select_movie(chat, draft, found[0], at)
            if found:
                movies = draft.setdefault("movies", [])
                draft["matches"] = list(range(len(movies), len(movies) + len(found)))
                movies.extend(found)
            else:
                return self._draft_reply(
                    chat,
                    draft,
                    at,
                    "I couldn’t verify that exact title for this city. Check the spelling and punctuation as listed on District or BookMyShow.",
                )
        else:
            today = at.astimezone(IST).date()
            error = release_error(result, today)
            if not error and not result.get("providers"):
                error = (
                    "I found the listing, but couldn’t verify a booking provider for this city yet."
                )
            if error:
                return self._draft_reply(chat, draft, at, error)
            previous = draft.get("source", {})
            city = draft["browse_city"]
            source = {
                **{key: result[key] for key in ("title", "release", "local")},
                "providers": dict(result["providers"]),
                **{key: result.get(key, []) for key in FIELDS},
                "coordinates": draft.get("coordinates"),
                "city": city,
                "listed": lookup,
            }
            if "district" in source["providers"] and not source["coordinates"]:
                del source["providers"]["district"]
            if not source["providers"]:
                return self._draft_reply(
                    chat,
                    draft,
                    at,
                    "The city’s booking location couldn’t be verified. Try again later.",
                )
            same = previous.get("title") == source["title"] and previous.get("city") == city
            draft.update(
                source=source,
                movie=source["title"],
                city=city,
                field="dates",
                date_page=0,
                filter_page=0,
            )
            if not same:
                draft.update(
                    dates=[],
                    time_windows={},
                    languages=[],
                    formats=[],
                    theatres=[],
                )
            draft.pop("theatre_query", None)
        return self._draft_reply(chat, draft, at)

    def _select_movie(self, chat, draft, movie, at):
        # Listing dates can reject obviously ineligible releases without fetching a detail page.
        error = release_error(movie, at.astimezone(IST).date()) if movie.get("release") else None
        if error:
            return self._draft_reply(chat, draft, at, error)
        return self._request_discovery(chat, draft, "detail", movie, at)

    def _guided_action(self, chat, draft, name, value, text, callback, at):
        field = draft["field"]
        source = draft.get("source")
        cities = getattr(self.discovery, "cities", CITIES)
        if callback and name == "city":
            draft.pop("pending", None)
            draft.update(field="city", city_page=0)
        elif field == "city":
            city = (
                value
                if callback and name == "city_pick"
                else next(
                    (
                        slug
                        for slug, (label, bms_slug) in cities.items()
                        if exact(text) in (exact(label), slug, bms_slug)
                    ),
                    None,
                )
                if not callback
                else None
            )
            if city in cities:
                draft.update(browse_city=city, movies=[], matches=None, unavailable=[])
                return self._request_discovery(chat, draft, "city", None, at)
            if (
                callback
                and name == "city_page"
                and value.isdecimal()
                and int(value) * 10 < len(cities)
            ):
                draft["city_page"] = int(value)
            elif not callback:
                return self._draft_reply(
                    chat, draft, at, "Choose a city from the list or type its listed name."
                )
        elif field in ("movies", "lookup"):
            if draft.get("pending"):
                return self._draft_reply(chat, draft, at)
            movies = draft.get("movies", [])
            if callback and name == "refresh_movies":
                return self._request_discovery(chat, draft, "city", None, at)
            if callback and name == "movie_pick":
                movie = next(
                    (movie for movie in movies if choice_key(draft["browse_city"], movie) == value),
                    None,
                )
                if movie:
                    return self._select_movie(chat, draft, movie, at)
            if not callback and 1 <= len(text) <= 160:
                indices = [
                    i for i, movie in enumerate(movies) if exact(movie["title"]) == exact(text)
                ]
                if len(indices) == 1:
                    return self._select_movie(chat, draft, movies[indices[0]], at)
                if indices:
                    draft["matches"] = indices
                else:
                    return self._request_discovery(chat, draft, "search", text, at)
        elif source:
            try:
                self._guided_preferences(draft, name, value, text, callback, at)
            except ValueError as exc:
                return self._draft_reply(chat, draft, at, str(exc))
        return self._draft_reply(chat, draft, at)

    def _guided_preferences(self, draft, name, value, text, callback, at):
        field = draft["field"]
        entry = draft["source"]
        days = watch_days(entry, at.astimezone(IST).date())

        def advance():
            if field == "dates" and not draft[field]:
                raise ValueError("Choose at least one of the listed dates.")
            draft.update(field=STEPS[STEPS.index(field) + 1], filter_page=0)

        if callback and name in STEPS:
            draft.update(field=name, filter_page=0, date_page=0)
            draft.pop("theatre_query", None)
        elif callback and name == "back":
            draft.update(
                field=STEPS[STEPS.index(field) - 1] if field != "dates" else "movies", filter_page=0
            )
        elif callback and name == "advance" and field != "home":
            advance()
        elif callback and name == "date_page" and field == "dates" and value.isdecimal():
            if int(value) * MAX_DATES < len(days):
                draft[name] = int(value)
        elif callback and name == "filter_page" and field in FIELDS:
            pages = self._filter_indices(draft, field, self._options(entry, field))[::10]
            if (page := self._option_index(field, value, pages)) is not None:
                draft[name] = page
        elif field == "theatres" and (not callback or name == "all_theatres"):
            if not callback and len(text) > 200:
                raise ValueError("Enter the exact theatre name as listed.")
            draft.update(theatre_query="" if callback else text, filter_page=0)
        elif field in ("dates", *FIELDS) and (not callback or name in ("toggle", "preset", "any")):
            options = days if field == "dates" else self._options(entry, field)
            limit = MAX_DATES if field == "dates" else 5
            selected = set(draft[field])
            if not callback:
                parts = text.split(",")
                options_by_name = {exact(item): item for item in options}
                if any(exact(part) not in options_by_name for part in parts):
                    raise ValueError("Use an exact name or date shown in the list.")
                selected.update(options_by_name[exact(part)] for part in parts)
            elif name == "any" and field in FIELDS:
                draft[field] = []
                advance()
                return
            elif name == "toggle" and value in options:
                selected ^= {value}
            elif name == "preset" and field in FIELDS:
                if (index := self._option_index(field, value, options)) is not None:
                    selected ^= {options[index]}
            if len(selected) > limit:
                raise ValueError(f"Choose up to {limit} values.")
            draft[field] = sorted(selected)
            if field == "dates":
                draft["time_windows"] = {
                    k: v for k, v in draft["time_windows"].items() if k == "*" or k in selected
                }
        elif field == "time_windows":
            if not callback:
                draft[field] = parse_windows(text, draft["dates"])
            elif name == "any":
                draft[field] = {}
                advance()
            elif name == "time" and value in TIME_PRESETS.values():
                current = {tuple(pair) for pair in draft[field].get("*", [])}
                current ^= {tuple(value.split("-"))}
                if len(current) > 3:
                    raise ValueError("Choose up to three time windows per date.")
                if current:
                    draft[field]["*"] = [list(pair) for pair in sorted(current)]
                else:
                    draft[field].pop("*", None)

    def _draft_action(self, chat, draft, text, callback, at):
        if draft["field"] == "providers":
            draft["field"] = (
                "home"  # Resume drafts made before provider selection became automatic.
            )
        field = draft["field"]
        entry = self.catalogue.get(draft.get("catalogue"))
        if self.discovery and (
            draft.get("source")
            or field in ("city", "movies", "lookup")
            or (callback and text.endswith(":city"))
        ):
            nonce, _, action = text.partition(":") if callback else (None, None, "")
            if callback and nonce != draft["nonce"]:
                return Reply(
                    "That setup screen expired. Open your alerts or start a new setup.", MENU
                )
            name, _, value = action.partition(":")
            if name == "save" and field == "home" and draft.get("source"):
                return self._save(chat, draft, at)
            return self._guided_action(chat, draft, name, value, text, callback, at)
        if callback:
            nonce, _, action = text.partition(":")
            if nonce != draft["nonce"]:
                return Reply(
                    "That setup screen expired. Open your alerts or start a new setup.", MENU
                )
            name, _, value = action.partition(":")
            if name == "pick" and field == "catalogue" and value in self.catalogue:
                selected = self.catalogue[value]
                days = self._days(selected, at)
                if not days:
                    return self._draft_reply(chat, draft, at, "That movie has no upcoming dates.")
                if value != draft.get("catalogue") or (draft["movie"], draft["city"]) != (
                    selected["movie"],
                    selected["city"],
                ):
                    draft.update(
                        catalogue=value,
                        movie=selected["movie"],
                        city=selected["city"],
                        dates=days,
                        time_windows={},
                        languages=[],
                        formats=[],
                        theatres=[],
                    )
                draft["field"] = "home"
            elif name == "catalogue" or (
                entry and name in ("home", "dates", "time_windows", *FIELDS)
            ):
                draft["field"] = name
                draft.update(filter_page=0, date_page=0)
                draft.pop("theatre_query", None)
            elif name == "save" and field == "home" and entry:
                return self._save(chat, draft, at)
            elif entry and field == "dates" and name in ("toggle", "all"):
                options = self._days(entry, at)
                if name == "all":
                    draft[field] = options
                elif value in options:
                    draft[field] = sorted(set(draft[field]) ^ {value})
                draft["time_windows"] = {
                    day: ranges
                    for day, ranges in draft["time_windows"].items()
                    if day == "*" or day in draft["dates"]
                }
            elif entry and field == "theatres" and name == "all_theatres":
                draft.update(theatre_query="", filter_page=0)
            elif entry and field in FIELDS and name == "preset":
                options = self._options(entry, field)
                if (index := self._option_index(field, value, options)) is not None:
                    selected = sorted(set(draft[field]) ^ {options[index]})
                    if len(selected) > 5:
                        return self._draft_reply(chat, draft, at, "Choose up to five values.")
                    draft[field] = selected
            elif name == "any" and field in (*FIELDS, "time_windows"):
                draft[field] = {} if field == "time_windows" else []
                draft["field"] = "home"
        elif entry and (field in FIELDS or field == "time_windows"):
            try:
                if field == "theatres":
                    if len(text) > 200:
                        raise ValueError("Enter the exact theatre name as listed.")
                    draft.update(theatre_query=text, filter_page=0)
                    return self._draft_reply(chat, draft, at)
                if field == "time_windows":
                    draft[field] = parse_windows(text, draft["dates"])
                else:
                    values = sorted(set(value.strip() for value in text.split(",")))
                    if len(values) > 5 or any(
                        not 1 <= len(value) <= 60 or any(ord(c) < 32 for c in value)
                        for value in values
                    ):
                        raise ValueError("Enter one to five names, separated by commas.")
                    draft[field] = values
            except ValueError as exc:
                return self._draft_reply(chat, draft, at, str(exc))
            draft["field"] = "home"
        return self._draft_reply(chat, draft, at)

    def _save(self, chat, draft, at):
        if not draft["dates"]:
            return self._draft_reply(chat, draft, at, "Select at least one date.")
        entry = self._entry(draft)
        if not entry or not entry["providers"]:
            return self._draft_reply(
                chat, draft, at, "This movie has no verified provider listing for this city."
            )
        keys = {
            "catalogue",
            "movie",
            "city",
            "dates",
            "time_windows",
            *FIELDS,
            "source",
        }
        watch = {k: v for k, v in draft.items() if k in keys}
        watch["providers"] = sorted(entry["providers"])
        if draft.get("source"):
            today = at.astimezone(IST).date()
            error = release_error(draft["source"], today)
            if not error and not set(watch["dates"]) <= set(watch_days(draft["source"], today)):
                error = "Some selected dates have passed. Choose your show dates again."
            if not error:
                error = self._collection_limit(chat, watch, draft["id"], at)
            if error:
                return self._draft_reply(chat, draft, at, error)
            watch.pop("catalogue", None)
        if self._state(watch, at) != "Watching":
            return self._draft_reply(chat, draft, at, "Review the dates and movie selection.")
        existing = dict(self._watches(chat))
        watch_id = draft["id"]
        if watch_id is not None and watch_id not in existing:
            self.db.execute("DELETE FROM beta_drafts WHERE chat=?", (chat,))
            return Reply("That alert has already been stopped.", MENU)
        if watch_id is None:
            current = []
            for old_id, old in existing.items():
                if self._state(old, at) == "Expired":
                    self.db.execute(
                        "DELETE FROM beta_watches WHERE id=? AND chat=?", (old_id, chat)
                    )
                else:
                    current.append(old)
            if len(current) >= MAX_WATCHES:
                return self._draft_reply(
                    chat,
                    draft,
                    at,
                    f"You can save up to {MAX_WATCHES} alerts. Stop an existing alert first.",
                )
            watch_id = self.db.execute(
                "INSERT INTO beta_watches(chat, created, preferences) VALUES (?, ?, ?)",
                (chat, at.isoformat(), json.dumps(watch)),
            ).lastrowid
        elif existing[watch_id] != watch:
            self.db.execute(
                "UPDATE beta_watches SET created=?, preferences=? WHERE id=? AND chat=?",
                (at.isoformat(), json.dumps(watch), watch_id, chat),
            )
        self.db.execute("DELETE FROM beta_drafts WHERE chat=?", (chat,))
        return Reply(
            f"Alert #{watch_id} saved. I’ll send new matching booking openings here.\n\n{summary(watch)}",
            MENU,
        )

    def _collection_limit(self, chat, proposed, replaced, at):
        routes = self.routes(at)
        if replaced is not None:
            old = dict(self._watches(chat)).get(replaced)
            for index, (_, watch) in enumerate(routes.get(chat, [])):
                if watch == old:
                    del routes[chat][index]
                    break
        routes.setdefault(chat, []).append((at.isoformat(), proposed))
        keys = {}
        today = at.astimezone(IST).date().isoformat()
        for watches in routes.values():
            for _, watch in watches:
                source = self._entry(watch)
                key = (watch["city"], exact(watch["movie"]))
                days, identities = keys.setdefault(key, (set(), {}))
                days.update(day for day in watch["dates"] if day >= today)
                for provider in watch["providers"]:
                    config = source["providers"][provider]
                    identifier = config.get("content_id") or config.get("event_group")
                    if identities.setdefault(provider, identifier) != identifier:
                        return "Another edition of this title is being watched in that city. Try again once its watch ends."
                if len(days) > MAX_SHARED_DATES:
                    return "This movie already has the maximum number of dates being watched. Choose fewer dates."
        if len(keys) > MAX_CATALOGUE:
            return f"The beta is already watching {MAX_CATALOGUE} movie and city combinations. Try again when a watch ends."
        return None
