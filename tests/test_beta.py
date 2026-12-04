import json
import tempfile
import threading
import unittest
from dataclasses import replace
from datetime import timedelta
from functools import partial
from pathlib import Path
from unittest.mock import Mock, patch

from movie_monitor.beta import MAX_GUESTS, BetaBot, Reply, catalogue_app, parse_windows
from movie_monitor.beta_polling import BetaPoller
from movie_monitor.cli import main
from movie_monitor.config import generation, validate_app
from movie_monitor.delivery import deliver
from movie_monitor.engine import run
from movie_monitor.notify import Telegram
from movie_monitor.readiness import ReadinessGate
from movie_monitor.state import State
from scripts.setup_telegram import private_setup_chat, save_settings
from tests.support import telegram_server
from tests.test_readiness import ManualPool, outcome
from tests.test_watches import AT, DAY, Sender, obs, raw_app, show


class BetaTests(unittest.TestCase):
    def setUp(self):
        self.app = catalogue_app(validate_app(raw_app()))
        self.watch = self.app["watches"][0]
        self.state = State(":memory:", beta=True)
        self.addCleanup(self.state.close)
        self.bot = BetaBot(self.state.db, "1", self.app)
        self.update_id = 0

    def update(
        self, data, chat, *, callback=False, at=AT, chat_type="private", author=None, message_id=42
    ):
        self.update_id += 1
        message = {
            "chat": {"id": chat, "type": chat_type},
            "from": {"id": author or chat},
            "message_id": message_id,
        }
        if callback:
            content = {
                "callback_query": {
                    "id": str(self.update_id),
                    "from": message["from"],
                    "message": message,
                    "data": data,
                }
            }
        else:
            content = {"message": {**message, "text": data}}
        update = {"update_id": self.update_id, **content}
        return self.bot.handle(update, at, "movie_watch_testbot")[2]

    def press(self, reply, label, chat, *, at=AT):
        value = next(value for row in reply.buttons for text, value in row if text == label)
        self.assertLessEqual(len(value.encode()), 64)
        return self.update(value, chat, callback=True, at=at)

    def allow(self, guest, *, at=AT):
        invite = self.update("/invite", 1, at=at)
        code = invite.text.partition("?start=")[2]
        self.assertRegex(code, r"^invite_[\w-]{24}$")
        self.assertIn("You’re in", self.update(f"/start {code}", guest, at=at).text)
        return code

    def new_watch(self, chat, language=None, *, at=AT):
        start = self.update("/new", chat, at=at)
        draft = self.press(start, start.buttons[0][0][0], chat, at=at)
        if language:
            prompt = self.press(draft, "Language", chat, at=at)
            self.assertIn("choose any", prompt.text.lower())
            draft = self.update(language, chat, at=at)
        return draft

    def test_invites_are_single_use_expire_and_reserve_capacity(self):
        self.assertIsNone(self.update("/new", 2))
        code = self.allow(2)
        self.assertIsNone(self.update(f"/start {code}", 3))
        self.assertNotIn("?start=", self.update("/invite", 2).text)
        for _ in range(MAX_GUESTS - 1):
            invite = self.update("/invite", 1)
        self.assertIn("reserved", self.update("/invite", 1).text)
        second_code = invite.text.partition("?start=")[2]
        later = AT + timedelta(days=2)
        self.assertIsNone(self.update(f"/start {second_code}", 3, at=later))
        self.allow(3, at=later)
        self.assertIn("Guest 1 was removed", self.update("/revoke 1", 1, at=later).text)
        self.assertIsNone(self.update("/watches", 2, at=later))

    def test_full_preferences_edit_and_private_stop(self):
        self.allow(2)
        self.allow(3)
        draft = self.new_watch(2, "Tamil, English")
        dates = self.press(draft, "Dates", 2)
        self.assertIn(DAY, dates.text + str(dates.buttons))
        dates = self.press(dates, "Select all", 2)
        draft = self.press(dates, "Done", 2)
        times = self.press(draft, "Showtimes", 2)
        self.assertIn("IST", times.text)
        draft = self.update(f"17:00-21:00, 10:00-11:00\n{DAY} 18:00-20:00", 2)
        formats = self.press(draft, "Format", 2)
        formats = self.press(formats, "○ IMAX", 2)
        draft = self.press(formats, "Done", 2)
        theatres = self.press(draft, "Theatre", 2)
        theatre = next(
            label for row in theatres.buttons for label, value in row if "Cinepolis" in label
        )
        theatres = self.press(theatres, theatre, 2)
        draft = self.press(theatres, "Done", 2)
        self.assertNotIn("Platforms", str(draft.buttons))
        self.assertIn("saved", self.press(draft, "Save alert", 2).text)
        listing = self.update("/watches", 2)
        for text in (
            "Watching",
            "English, Tamil",
            "IMAX",
            "Cinepolis",
            "18:00–20:00",
        ):
            self.assertIn(text, listing.text)
        self.assertIn("no saved alerts", self.update("/watches", 3).text)
        self.assertEqual(self.bot.routes(AT)["2"][0][1]["providers"], ["bookmyshow", "district"])
        self.assertIn("no longer available", self.update("confirm:1", 3, callback=True).text)
        self.assertIsNone(self.update("confirm:1", 2, callback=True, chat_type="group"))
        self.assertIsNone(self.update("confirm:1", 2, callback=True, author=3))
        draft = self.press(listing, "Edit #1", 2)
        prompt = self.press(draft, "Language", 2)
        draft = self.press(prompt, "Any", 2)
        self.assertIn("Language: Any", self.press(draft, "Save alert", 2).text)
        confirmation = self.press(self.update("/watches", 2), "Stop #1", 2)
        self.assertIn("stopped", self.press(confirmation, "Stop alert", 2).text)
        self.assertNotIn("2", self.bot.routes(AT))

    def test_save_is_bounded_and_restart_preserves_invites_drafts_and_watches(self):
        self.allow(2)
        first = self.new_watch(2)
        self.press(first, "Save alert", 2)
        second = self.new_watch(2, "Tamil")
        self.bot = BetaBot(self.state.db, "1", self.app)
        self.press(second, "Save alert", 2)
        third = self.new_watch(2, "Hindi")
        self.assertIn("up to 2 alerts", self.press(third, "Save alert", 2).text)
        self.assertEqual(len(self.bot.routes(AT)["2"]), 2)

    def test_shared_scan_routes_only_selected_variants_and_drops_stopped_or_late_watches(self):
        for guest, language in ((2, "English"), (3, "Tamil")):
            self.allow(guest)
            self.press(self.new_watch(guest, language), "Save alert", guest)
        watch_key = generation(self.watch)
        gate = ReadinessGate(self.app)
        self.addCleanup(gate.close)
        gate.pool.shutdown()
        pool = gate.pool = ManualPool()
        sender = Sender()

        def ingest(offers, at):
            status = "OK" if offers else "NO_SHOWS"
            self.state.ingest(
                watch_key,
                self.watch,
                obs("bookmyshow", offers, at=at, status=status),
                self.app["theatre_aliases"],
                at,
            )

        def send(at):
            routes = self.bot.routes(at)
            return deliver(
                self.state,
                sender,
                {watch_key},
                routes.keys(),
                self.app,
                readiness=gate,
                at=at,
                eligible=partial(self.bot.eligible, routes),
            )

        ingest([], AT)
        opened = AT + timedelta(seconds=1)
        english = show("bookmyshow", sid="1")
        tamil = replace(english, session_id="2", language="Tamil")
        ingest([english, tamil], opened)
        late = opened + timedelta(seconds=1)
        self.allow(4, at=late)
        self.press(self.new_watch(4, "English", at=late), "Save alert", 4, at=late)
        self.assertEqual(send(late)["sent"], 0)
        self.assertEqual(len(pool.calls), 2)
        for _, future in pool.calls:
            future.set_result(outcome(at=late))
        self.assertEqual(send(late)["sent"], 1)
        self.assertEqual(send(late)["sent"], 1)
        self.assertEqual(send(late)["sent"], 0)
        self.assertEqual({target for target, _ in sender.messages}, {"2", "3"})
        for target, text in sender.messages:
            self.assertIn("Language: English" if target == "2" else "Language: Tamil", text)
            self.assertNotIn("Tamil" if target == "2" else "English", text)

        later = late + timedelta(seconds=1)
        new_tamil = replace(show("bookmyshow", sid="3", clock="19:00"), language="Tamil")
        ingest([english, tamil, new_tamil], later)
        send(later)
        self.assertGreater(len(pool.calls), 2)
        _, future = pool.calls[-1]
        self.update("confirm:2", 3, callback=True, at=later)
        future.set_result(outcome(at=later))
        self.assertEqual(send(later)["sent"], 0)
        self.assertEqual(len(sender.messages), 2)

    def test_catalogue_has_bounded_absolute_dates_and_uses_broad_filters(self):
        self.assertEqual(self.watch["languages"], [])
        raw = raw_app()
        raw["watches"][0]["dates"] = ["today"]
        with self.assertRaisesRegex(ValueError, "explicit dates"):
            catalogue_app(validate_app(raw))
        with self.assertRaisesRegex(ValueError, "Split overnight"):
            parse_windows("22:00-01:00", [DAY])


class BetaBoundaryTests(unittest.TestCase):
    def test_running_engine_processes_admin_chat_without_static_destinations(self):
        raw = raw_app()
        raw["watches"][0]["providers"].pop("bookmyshow")
        update = {
            "update_id": 5,
            "message": {"chat": {"id": 1, "type": "private"}, "from": {"id": 1}, "text": "/start"},
        }
        sender = Mock()
        shutdown = None

        def poller_factory(transport, bot, stop, wake):
            nonlocal shutdown
            shutdown = stop
            return BetaPoller(transport, bot, stop, wake)

        def telegram(method, payload, **_):
            if method == "getMe":
                return {"username": "movie_watch_testbot"}
            if method == "getUpdates" and "offset" not in payload:
                return [update]
            shutdown.set()
            return []

        sender.call.side_effect = telegram
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("movie_monitor.engine.BetaPoller", side_effect=poller_factory),
            patch("movie_monitor.engine.now", return_value=AT),
            patch("movie_monitor.engine.Collector.collect", return_value=obs(status="NO_SHOWS")),
        ):
            config, db = Path(directory) / "beta.json", Path(directory) / "beta.sqlite3"
            config.write_text(json.dumps(raw), encoding="utf-8")

            def timeout():
                if shutdown is not None:
                    shutdown.set()

            timer = threading.Timer(5, timeout)
            timer.start()
            try:
                report = run(config, db, loop=True, sender=sender, beta_admin="1")
            finally:
                timer.cancel()
                timer.join()
        self.assertFalse(report["running"])
        sender.send.assert_called_once()
        target, reply = sender.send.call_args.args
        self.assertEqual(target, "1")
        self.assertIn("/invite", reply)

    def test_personal_and_beta_state_cannot_be_opened_by_the_other_engine(self):
        with tempfile.TemporaryDirectory() as directory:
            for beta in (True, False):
                path = Path(directory) / f"{beta}.sqlite3"
                State(path, beta=beta).close()
                with self.assertRaisesRegex(ValueError, "separate state"):
                    State(path, beta=not beta)

    def test_beta_cli_uses_separate_token_destination_and_database(self):
        credentials = {
            "TELEGRAM_BOT_TOKEN": "123:personal",
            "TELEGRAM_CHAT_IDS": "-400",
            "TELEGRAM_BETA_BOT_TOKEN": "999:beta",
            "TELEGRAM_BETA_ADMIN_CHAT_ID": "1",
        }
        with (
            patch.dict("os.environ", credentials, clear=True),
            patch("movie_monitor.cli.load_env"),
            patch("movie_monitor.lock.SingleInstance"),
            patch("movie_monitor.engine.run", return_value={"providers": []}) as run,
        ):
            self.assertEqual(
                main(["--beta", "--loop", "--notify", "--config", "watches.example.json"]), 0
            )
        args, opts = run.call_args
        self.assertEqual(args[1], "data/beta/state.sqlite3")
        self.assertEqual(opts["beta_admin"], "1")
        self.assertEqual(opts["sender"].token, "999:beta")
        self.assertFalse(opts["targets"])

    def test_poller_acknowledges_only_after_handling_and_edits_inline_buttons(self):
        update = {"update_id": 12, "callback_query": {"id": "button"}}
        replies = [
            {"ok": True, "result": {"username": "movie_watch_testbot"}},
            {"ok": True, "result": [update]},
            {"ok": True, "result": True},
            {"ok": True, "result": {"message_id": 8}},
            {"ok": True, "result": []},
        ] + [{"ok": True, "result": []}] * 60
        stop, wake = threading.Event(), threading.Event()
        with telegram_server(replies) as (url, requests):
            bot = Mock()
            bot.discovery_replies.return_value = []
            bot.handle.return_value = (
                "button",
                "2",
                Reply("My alerts", [[("New alert", "new")]], edit_id=8),
            )
            poller = BetaPoller(Telegram("123:test", url), bot, stop, wake)
            poller.start()
            try:
                self.assertTrue(wake.wait(3))
                self.assertEqual(len(requests), 2)
                poller.process_one()
                for _ in range(100):
                    if len(requests) >= 5:
                        break
                    stop.wait(0.02)
                calls = [request["path"].split("/")[-1] for request in requests[:5]]
                self.assertEqual(
                    calls,
                    ["getMe", "getUpdates", "answerCallbackQuery", "editMessageText", "getUpdates"],
                )
                self.assertEqual(requests[4]["payload"]["offset"], 13)
                self.assertEqual(requests[3]["payload"]["message_id"], 8)
                self.assertEqual(requests[3]["payload"]["chat_id"], "2")
                keyboard = requests[3]["payload"]["reply_markup"]["inline_keyboard"]
                self.assertEqual(keyboard[0][0]["callback_data"], "new")
            finally:
                stop.set()
                poller.close()

    def test_setup_challenge_ignores_groups_and_preserves_personal_credentials(self):
        def message(chat, chat_type, author, text):
            return {
                "message": {
                    "chat": {"id": chat, "type": chat_type},
                    "from": {"id": author},
                    "text": text,
                }
            }

        challenge = "setup-example"
        updates = [
            message(-1, "group", 1, challenge),
            message(1, "private", 2, challenge),
            message(7, "private", 7, challenge),
        ]
        self.assertEqual(private_setup_chat(updates, challenge), "7")
        with tempfile.TemporaryDirectory() as directory:
            env = Path(directory) / ".env"
            save_settings(env, "1:personal", "-1")
            save_settings(env, "2:beta", "7", beta=True)
            self.assertIn("TELEGRAM_BOT_TOKEN=1:personal", env.read_text())
            self.assertIn("TELEGRAM_BETA_ADMIN_CHAT_ID=7", env.read_text())

    def test_unchanged_inline_edit_does_not_send_a_duplicate_message(self):
        rejected = {
            "ok": False,
            "error_code": 400,
            "description": "Bad Request: message is not modified",
        }
        with telegram_server([rejected]) as (url, requests):
            poller = BetaPoller(
                Telegram("123:test", url), Mock(), threading.Event(), threading.Event()
            )
            poller._reply(None, "2", Reply("Same menu", edit_id=8))
        self.assertEqual(
            [request["path"].split("/")[-1] for request in requests], ["editMessageText"]
        )
