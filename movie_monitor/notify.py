from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path

MAX_TELEGRAM_RESPONSE_BYTES = 2 * 1024 * 1024


def load_env(path: str = ".env"):
    if not Path(path).exists():
        return
    for raw in Path(path).read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def destinations() -> list[str]:
    ids = [x.strip() for x in os.environ.get("TELEGRAM_CHAT_IDS", "").split(",") if x.strip()]
    if any(not re.fullmatch(r"-?\d+", x) for x in ids):
        raise ValueError("TELEGRAM_CHAT_IDS must contain numeric private/group chat IDs")
    return sorted(set(ids))


class DeliveryError(RuntimeError):
    def __init__(
        self,
        message: str,
        permanent=False,
        retry_after: int | None = None,
        ambiguous=False,
        *,
        code=None,
    ):
        super().__init__(message)
        self.permanent = permanent
        self.retry_after = retry_after
        self.ambiguous = ambiguous
        self.code = code


class Telegram:
    def __init__(self, token: str, api_root: str = "https://api.telegram.org"):
        if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token):
            raise ValueError("Set a valid TELEGRAM_BOT_TOKEN in .env")
        self.token = token
        # Only permit the real service or a loopback test server.
        if api_root != "https://api.telegram.org" and not re.fullmatch(
            r"http://127\.0\.0\.1:\d+", api_root
        ):
            raise ValueError(
                "Telegram API root must be the official service or a loopback test server"
            )
        self.api_root = api_root

    def _message(self, target, text, buttons):
        payload = {"chat_id": target, "text": text, "link_preview_options": {"is_disabled": True}}
        if buttons:
            payload["reply_markup"] = {
                "inline_keyboard": [
                    [{"text": label, "callback_data": value} for label, value in row]
                    for row in buttons
                ]
            }
        return payload

    def send(self, target: str, text: str, *, buttons=()) -> str:
        result = self.call("sendMessage", self._message(target, text, buttons))
        if not isinstance(result, dict) or type(result.get("message_id")) is not int:
            raise DeliveryError(
                "Telegram returned an invalid delivery acknowledgement", ambiguous=True
            )
        return str(result["message_id"])

    def edit(self, target: str, message_id: int, text: str, *, buttons=()):
        payload = self._message(target, text, buttons)
        payload["message_id"] = message_id
        self.call("editMessageText", payload, timeout=10)

    def call(self, method: str, payload: dict, *, timeout=20):
        body = json.dumps(payload).encode()
        req = urllib.request.Request(
            f"{self.api_root}/bot{self.token}/{method}",
            data=body,
            headers={"Content-Type": "application/json"},
        )
        try:
            try:
                response = urllib.request.urlopen(req, timeout=timeout)
            except urllib.error.HTTPError as exc:
                response = exc
            with response:
                raw = response.read(MAX_TELEGRAM_RESPONSE_BYTES + 1)
            if len(raw) > MAX_TELEGRAM_RESPONSE_BYTES:
                raise DeliveryError("Telegram response exceeded 2 MiB", ambiguous=True)
            data = json.loads(raw)
            if not isinstance(data, dict) or type(data.get("ok")) is not bool:
                raise DeliveryError("Telegram returned an invalid response", ambiguous=True)
            if not data["ok"]:
                code = data.get("error_code")
                if type(code) is not int:
                    raise DeliveryError(
                        "Telegram returned an invalid error response", ambiguous=True
                    )
                if (
                    method == "editMessageText"
                    and code == 400
                    and "message is not modified" in str(data.get("description", "")).lower()
                ):
                    return True
                parameters = data.get("parameters")
                retry_after = (
                    parameters.get("retry_after") if isinstance(parameters, dict) else None
                )
                if type(retry_after) is not int or not 0 < retry_after <= 86_400:
                    retry_after = None
                raise DeliveryError(
                    f"Telegram rejected delivery (code {code})",
                    code in (400, 401, 403),
                    retry_after,
                    code=code,
                )
            return data["result"]
        except DeliveryError:
            raise
        except Exception as exc:
            # Network exceptions can contain URLs with the bot token: never log them.
            raise DeliveryError(
                f"Telegram transport failed ({type(exc).__name__}); delivery outcome may be unknown",
                ambiguous=True,
            ) from exc
