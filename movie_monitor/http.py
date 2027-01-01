from __future__ import annotations

import gzip
import io
import json
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass
from email.utils import parsedate_to_datetime

MAX_RESPONSE_BYTES = 10_000_000


class FetchError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, retry_after: int | None = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


@dataclass
class Response:
    status: int
    text: str

    def json(self):
        try:
            return json.loads(self.text)
        except ValueError as exc:
            raise FetchError("Expected JSON, received HTML or malformed data", self.status) from exc


@dataclass
class Cooldown:
    until: float
    status: int | None
    failures: int
    probing: bool = False


class ProviderRecovery:
    """Share rate-limit cooldowns across requests in one service process."""

    hosts = {"www.district.in", "in.bookmyshow.com", "services-in.bookmyshow.com"}

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.Lock()
        self.entries = {}

    def start(self, url, *, claim):
        host, route = url.netloc, url.path or "/"
        if host not in self.hosts:
            return ()
        with self.lock:
            now = self.clock()
            keys = tuple(key for key in ((host, ""), (host, route)) if key in self.entries)
            for key in keys:
                entry = self.entries[key]
                if entry.probing or entry.until > now:
                    retry = max(1, int(entry.until - now + 0.999))
                    reason = f"HTTP {entry.status}" if entry.status else "Network/client failure"
                    raise FetchError(f"{reason} (provider cooldown)", entry.status, retry)
            if claim:
                for key in keys:
                    self.entries[key].probing = True
            return keys

    def finish(self, url, claimed, error):
        host, route = url.netloc, url.path or "/"
        if host not in self.hosts:
            return
        status = error.status if error else None
        retryable = error and (status in (403, 429, 500, 502, 503, 504) or status is None)
        failed = (host, "" if status == 429 else route) if retryable else None
        with self.lock:
            for key in claimed:
                if key != failed:
                    self.entries.pop(key, None)
            if failed:
                now = self.clock()
                previous = self.entries.get(failed)
                failures = previous.failures + 1 if failed in claimed else 1
                base = 900 if status == 403 else 120 if status == 429 else 30
                delay = max(min(900, base * 2 ** min(failures - 1, 5)), error.retry_after or 0)
                if previous and failed not in claimed:
                    previous.until = max(previous.until, now + delay)
                else:
                    self.entries[failed] = Cooldown(now + delay, status, failures)
                for key, entry in list(self.entries.items()):
                    if not entry.probing and entry.until < now - 3600:
                        del self.entries[key]


def retry_seconds(header):
    if not header:
        return None
    if header.isascii() and header.isdecimal() and len(header) <= 12:
        return int(header)
    try:
        return max(0, int(parsedate_to_datetime(header).timestamp() - time.time() + 0.999))
    except (TypeError, ValueError, OverflowError, OSError):
        return None


class HttpClient:
    _host_lock = threading.Lock()
    _host_requests: dict[str, float] = {}
    _recovery = ProviderRecovery()

    def __init__(self, timeout: int = 25, min_gap: float = 1.0, max_age: int = 180):
        self.timeout = timeout
        self.min_gap = min_gap
        self.count = 0
        self.last_request: dict[str, float] = {}
        self.bms_session = None
        self.max_age = max_age

    def _pace(self, host: str):
        with self._host_lock:
            scheduled = max(time.monotonic(), self._host_requests.get(host, 0) + self.min_gap)
            self._host_requests[host] = scheduled
        delay = scheduled - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        self.last_request[host] = time.monotonic()

    def get(
        self,
        url: str,
        params: dict | None = None,
        headers: dict | None = None,
        browser_http: bool = False,
    ) -> Response:
        return self._request("GET", url, params, headers, browser_http)

    def post(self, url, *, body: bytes, params=None, headers=None, browser_http=False):
        return self._request("POST", url, params, headers, browser_http, body)

    def _request(self, method, url, params, headers, browser_http, body=None):
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        endpoint = urllib.parse.urlsplit(url)
        self._recovery.start(endpoint, claim=False)
        self._pace(endpoint.netloc)
        claimed = self._recovery.start(endpoint, claim=True)
        self.count += 1
        error = None
        try:
            return self._send(method, url, headers, browser_http, body)
        except FetchError as exc:
            error = exc
            raise
        finally:
            self._recovery.finish(endpoint, claimed, error)

    def _send(self, method, url, headers, browser_http, body):
        retry_after = None
        try:
            if browser_http:
                from curl_cffi import CurlECode, CurlOpt, requests
                from curl_cffi.requests.exceptions import RequestException

                if self.bms_session is None:
                    self.bms_session = requests.Session(
                        impersonate="safari",
                        curl_options={CurlOpt.MAXFILESIZE_LARGE: MAX_RESPONSE_BYTES},
                    )
                request = self.bms_session.get if method == "GET" else self.bms_session.post
                try:
                    res = request(
                        url,
                        timeout=self.timeout,
                        headers={
                            "Cache-Control": "no-cache",
                            "Pragma": "no-cache",
                            **(headers or {}),
                        },
                        **({"data": body} if body is not None else {}),
                    )
                except RequestException as exc:
                    if exc.code != CurlECode.FILESIZE_EXCEEDED:
                        raise
                    res = exc.response
                    raise FetchError(
                        "Response exceeded 10 MB limit",
                        (res.status_code or None) if res is not None else None,
                        retry_seconds(res.headers.get("Retry-After")) if res is not None else None,
                    ) from None
                if len(res.content) > MAX_RESPONSE_BYTES:
                    raise FetchError("Response exceeded 10 MB limit", res.status_code)
                age = res.headers.get("Age", "0")
                if age.isdigit() and int(age) > self.max_age:
                    raise FetchError("Provider cache age exceeds freshness limit", res.status_code)
                result = Response(res.status_code, res.text)
                retry_after = res.headers.get("Retry-After")
            else:
                req = urllib.request.Request(
                    url,
                    data=body,
                    method=method,
                    headers={
                        "Accept-Encoding": "gzip, deflate",
                        "Cache-Control": "no-cache",
                        **(headers or {}),
                    },
                )
                try:
                    res = urllib.request.urlopen(req, timeout=self.timeout)
                except urllib.error.HTTPError as exc:
                    res = exc
                with res:
                    age = res.headers.get("Age", "0")
                    if age.isdigit() and int(age) > self.max_age:
                        raise FetchError("Provider cache age exceeds freshness limit", res.code)
                    body = res.read(MAX_RESPONSE_BYTES + 1)
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise FetchError("Response exceeded 10 MB limit", res.code)
                    encoding = res.headers.get("Content-Encoding", "").strip().lower()
                    if body[:2] == b"\x1f\x8b" or encoding == "gzip":
                        with gzip.GzipFile(fileobj=io.BytesIO(body)) as decoded:
                            body = decoded.read(MAX_RESPONSE_BYTES + 1)
                    elif encoding == "deflate":
                        decoder = zlib.decompressobj()
                        body = decoder.decompress(body, MAX_RESPONSE_BYTES + 1)
                        if len(body) <= MAX_RESPONSE_BYTES and not decoder.eof:
                            raise zlib.error("Incomplete deflate response")
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise FetchError("Decoded response exceeded 10 MB limit", res.code)
                    result = Response(res.code, body.decode("utf-8", "replace"))
                    retry_after = res.headers.get("Retry-After")
        except FetchError:
            raise
        except Exception as exc:
            if browser_http and self.bms_session is not None:
                session, self.bms_session = self.bms_session, None
                session.close()
            # Deliberately omit request URLs, cookies and request headers.
            raise FetchError(f"Network/client failure: {type(exc).__name__}") from exc
        if result.status not in (200, 204):
            raise FetchError(f"HTTP {result.status}", result.status, retry_seconds(retry_after))
        return result

    def close(self):
        if self.bms_session is not None:
            self.bms_session.close()


def guest_headers(provider: str) -> dict:
    if provider != "district":
        raise ValueError("Guest headers are supported only for District")
    return {
        "api_source": provider,
        "x-app-type": "ed_mweb",
        "x-guest-token": f"{int(time.time() * 1000)}_{secrets.randbelow(10**18)}_{secrets.token_hex(6)}",
    }
