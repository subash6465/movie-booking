"""Long poll off-thread. Only the monitor thread applies Telegram commands."""

import logging
import re
import time
from queue import Empty, Queue
from threading import Thread

from .core import now
from .notify import DeliveryError

logger = logging.getLogger(__name__)


class BetaPoller:
    def __init__(self, telegram, bot, stop, wake):
        self.telegram = telegram
        self.bot = bot
        self.stop = stop
        self.wake = wake
        self.incoming = Queue(maxsize=1)
        self.outgoing = Queue(maxsize=1)
        self.notifications = Queue(maxsize=16)
        self.thread = Thread(target=self._poll, name="telegram-beta")

    def start(self):
        self.thread.start()

    def close(self):
        if self.thread.ident is not None:
            self.thread.join()

    def process_one(self):
        try:
            update, username = self.incoming.get_nowait()
        except Empty:
            pass
        else:
            self.outgoing.put_nowait(self.bot.handle(update, now(), username))
        if self.notifications.qsize() <= 10:
            for target, reply in self.bot.discovery_replies(now()):
                self.notifications.put_nowait((None, target, reply))

    def _notifications(self):
        while not self.stop.is_set():
            try:
                notification = self.notifications.get_nowait()
            except Empty:
                return
            self._reply(*notification)

    def _reply(self, query, target, reply):
        if query:
            try:
                self.telegram.call("answerCallbackQuery", {"callback_query_id": query}, timeout=5)
            except DeliveryError as exc:
                logger.info("Beta callback acknowledgement failed: %s", exc)
        if reply:
            try:
                if reply.edit_id:
                    try:
                        self.telegram.edit(target, reply.edit_id, reply.text, buttons=reply.buttons)
                        return
                    except DeliveryError as exc:
                        if exc.code != 400:
                            raise
                self.telegram.send(target, reply.text, buttons=reply.buttons)
            except DeliveryError as exc:
                logger.warning("Beta command reply failed: %s", exc)
                if exc.retry_after:
                    self.stop.wait(min(exc.retry_after, 60))

    def _poll(self):
        username = None
        try:
            result = self.telegram.call("getMe", {}, timeout=5)
            candidate = result.get("username", "") if isinstance(result, dict) else ""
            if isinstance(candidate, str) and re.fullmatch(r"[A-Za-z0-9_]{5,32}", candidate):
                username = candidate
        except DeliveryError as exc:
            logger.warning("Could not read beta bot username: %s", exc)
        offset = None
        last_update = time.monotonic()
        failures = 0
        while not self.stop.is_set():
            self._notifications()
            if time.monotonic() - last_update >= 86400:
                offset = None
            payload = {"timeout": 10, "limit": 10, "allowed_updates": ["message", "callback_query"]}
            if offset is not None:
                payload["offset"] = offset
            try:
                updates = self.telegram.call("getUpdates", payload, timeout=15)
                if not isinstance(updates, list) or any(
                    not isinstance(u, dict) or type(u.get("update_id")) is not int for u in updates
                ):
                    raise DeliveryError("Telegram returned an invalid updates response")
            except DeliveryError as exc:
                failures += 1
                logger.warning("Beta command polling failed: %s", exc)
                self.stop.wait(exc.retry_after or min(2 ** min(failures, 6), 60))
                continue
            failures = 0
            for update in updates:
                if self.stop.is_set():
                    return
                self.incoming.put_nowait((update, username))
                self.wake.set()
                while not self.stop.is_set():
                    try:
                        response = self.outgoing.get(timeout=0.25)
                    except Empty:
                        continue
                    self._reply(*response)
                    offset = update["update_id"] + 1
                    last_update = time.monotonic()
                    break
