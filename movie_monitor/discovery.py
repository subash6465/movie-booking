"""Read public city/movie catalogues without involving the booking pollers."""

from __future__ import annotations

import json
import logging
import re
import time
from calendar import monthrange
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from difflib import SequenceMatcher
from itertools import chain
from urllib.parse import urlsplit

from .config import normalized
from .core import IST, objects
from .http import FetchError, HttpClient
from .providers.common import JsonScripts, bms_state, next_data

logger = logging.getLogger(__name__)

# Both providers publish these city landing pages. A BookMyShow slug can differ
# from District's slug; a region code is never guessed from the city name.
CITIES = {
    "ahmedabad": ("Ahmedabad", "ahmedabad"),
    "anantapur": ("Anantapur", "anantapur"),
    "bengaluru": ("Bengaluru", "bengaluru"),
    "chandigarh": ("Chandigarh", "chandigarh"),
    "chennai": ("Chennai", "chennai"),
    "coimbatore": ("Coimbatore", "coimbatore"),
    "delhi-ncr": ("Delhi NCR", "delhi-ncr"),
    "guntur": ("Guntur", "guntur"),
    "hyderabad": ("Hyderabad", "hyderabad"),
    "indore": ("Indore", "indore"),
    "jaipur": ("Jaipur", "jaipur"),
    "kakinada": ("Kakinada", "kakinada"),
    "kolkata": ("Kolkata", "kolkata"),
    "kochi": ("Kochi", "kochi"),
    "kurnool": ("Kurnool", "kurnool"),
    "lucknow": ("Lucknow", "lucknow"),
    "madurai": ("Madurai", "madurai"),
    "mumbai": ("Mumbai", "mumbai"),
    "nellore": ("Nellore", "nellore"),
    "pune": ("Pune", "pune"),
    "salem": ("Salem", "salem"),
    "surat": ("Surat", "surat"),
    "tiruchirappalli": ("Tiruchirappalli", "tiruchirappalli"),
    "trivandrum": ("Thiruvananthapuram (Trivandrum)", "trivandrum"),
    "vijayawada": ("Vijayawada", "vijayawada"),
    "vizag": ("Visakhapatnam (Vizag)", "vizag-visakhapatnam"),
}
DISTRICT = "https://www.district.in"
BMS = "https://in.bookmyshow.com"


def exact(value):
    return " ".join(value.split()).casefold() if isinstance(value, str) else ""


def name_matches(query, options):
    """Rank labels for suggestions. Provider identity is verified separately."""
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


def next_month(day):
    year, month = (day.year + 1, 1) if day.month == 12 else (day.year, day.month + 1)
    return date(year, month, min(day.day, monthrange(year, month)[1]))


def release_date(value):
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(value)):
            day = date.fromisoformat(value)
        elif re.fullmatch(r"[1-9]\d{9}", str(value)):
            day = datetime.fromtimestamp(int(value), UTC).astimezone(IST).date()
        else:
            return None
        return day.isoformat() if 1900 <= day.year <= 2100 else None
    except (ValueError, TypeError, OverflowError):
        return None


def release_error(movie, today):
    if movie.get("conflict"):
        return "The providers list different release dates. Try again when the date is confirmed."
    if not movie.get("release"):
        return "This movie has no confirmed release date yet. You can set an alert once one is published."
    day = date.fromisoformat(movie["release"])
    if day > next_month(today):
        return f"{movie['title']} is listed for {day:%d %B %Y}. Alerts open within one month of release."
    if day < today and not movie.get("local"):
        return (
            "There’s no verified city listing for this release. Choose a movie from the city list."
        )
    return None


def watch_days(movie, today):
    first = max(today, date.fromisoformat(movie["release"]))
    last = max(next_month(today), first + timedelta(days=6))
    return [(first + timedelta(days=i)).isoformat() for i in range((last - first).days + 1)]


def labels(values, limit=150):
    return list(
        dict.fromkeys(
            value.strip()
            for value in values
            if isinstance(value, str)
            and 0 < len(value.strip()) <= limit
            and not any(ord(c) < 32 for c in value)
        )
    )


def district_payload(html):
    payload = next_data(html)["props"]["pageProps"]["data"]
    if not isinstance(payload, dict):
        raise ValueError("Unexpected District page data")
    return payload


def city_matches(value, city):
    label = CITIES.get(city, (city.replace("-", " "), city))[0]
    return exact(value) in (city, exact(label))


def district_list(payload, *, city=None):
    if city and not city_matches(payload.get("cityName"), city):
        raise ValueError("District returned the wrong city")
    state = payload["serverState"]
    coordinates = state.get("locationData", {})
    point = [coordinates.get("lat"), coordinates.get("long")]
    if not all(type(value) in (float, int) for value in point) or not (
        -90 <= point[0] <= 90 and -180 <= point[1] <= 180
    ):
        point = None
    movies = {}
    for rail in state["EDSResponse"]["rails"]:
        for item in rail.get("items", []):
            details = item.get("ItemDetails", {})
            card = details.get("MovieData")
            if not isinstance(card, dict):
                card = details.get("EditorialData", {}).get("entity_data", {})
            title = labels([card.get("name") or card.get("movie_name")], 160)
            movie_id = str(card.get("movie_id", ""))
            url = urlsplit(card.get("web_url") or "")
            slug = re.fullmatch(
                r"/movies/([a-z0-9-]+)-movie-tickets(?:-in-[a-z-]+)?-MV(\d+)/?", url.path
            )
            if not title or not re.fullmatch(r"\d+", movie_id):
                continue
            if (
                not slug
                or slug[2] != movie_id
                or url.netloc not in ("", "district.in", "www.district.in")
            ):
                continue
            movie = {
                "title": title[0],
                "release": release_date(card.get("release_date")),
                "local": bool(city),
                "district": {"content_id": movie_id, "slug": slug[1]},
                "languages": labels(card.get("languages") or []),
            }
            if movie_id not in movies or (movie["release"] and not movies[movie_id]["release"]):
                movies[movie_id] = movie
    return list(movies.values()), point


def district_detail(payload, city, movie):
    settings = movie["district"]
    cid = settings["content_id"]
    if str(payload.get("contentId")) != cid:
        raise ValueError("District returned another movie")
    state = payload.get("serverState", {})
    generic = payload.get("isGeneric") is True
    if not generic and not city_matches(payload.get("cityName"), city):
        raise ValueError("District returned another city")
    detail = (
        (payload.get("movieData") or state.get("movieData", {})).get("meta", {}).get("movie", {})
    )
    detail = state.get("mdpV2MovieData", {}).get(cid, {}).get("movie", {}) or detail
    sessions = list(state.get("movieSessions", {}).values())
    detail = detail or next((x.get("meta", {}).get("movie", {}) for x in sessions), {})
    if str(detail.get("content_id")) != cid or exact(detail.get("name")) != exact(movie["title"]):
        raise ValueError("District title and verified movie ID disagree")
    cinemas, formats = [], []
    for variant in sessions:
        data = variant.get("pageData", {})
        for cinema in [*data.get("nearbyCinemas", []), *data.get("farCinemas", [])]:
            info = cinema.get("cinemaInfo", {})
            cinema_city = exact(info.get("cityKey"))
            if cinema_city in ("", city):
                cinemas.append(info.get("name"))
        for group in variant.get("meta", {}).get("filterBuckets", []) or []:
            if group.get("bucketKey") == "dms_format":
                formats.extend(item.get("title") for item in group.get("buckets", []))
    return {
        "release": release_date(detail.get("re_release_date"))
        or release_date(detail.get("release_date")),
        "local": not generic or movie["local"],
        "languages": labels([*(detail.get("languages") or []), *movie.get("languages", [])]),
        "theatres": labels(cinemas, 200),
        "formats": labels(formats),
    }


class StructuredMovies(JsonScripts):
    def __init__(self):
        super().__init__()
        self.scripts = []

    def handle_starttag(self, tag, attrs):
        self.capture = tag == "script" and dict(attrs).get("type") == "application/ld+json"

    def handle_endtag(self, tag):
        if tag == "script" and self.capture:
            self.scripts.append("".join(self.parts))
            self.parts.clear()
        super().handle_endtag(tag)


def bms_objects(html):
    parsed = StructuredMovies()
    parsed.feed(html)
    for script in parsed.scripts:
        try:
            yield from objects(json.loads(script))
        except ValueError:
            continue
    try:
        yield from objects(bms_state(html))
    except ValueError:
        pass


def bms_list(html, slug):
    listing = {}
    for item in bms_objects(html):
        link = item.get("url") or item.get("webURL") or item.get("ctaUrl")
        title = labels([item.get("name") or item.get("eventTitle") or item.get("title")], 160)
        if not isinstance(link, str) or not title:
            continue
        url = urlsplit(link)
        match = re.fullmatch(r"/movies/([a-z-]+)/([a-z0-9-]+)/(ET\d+|EG\d+)/?", url.path)
        if not match:
            match = re.fullmatch(r"/([a-z-]+)/movies/([a-z0-9-]+)/(ET\d+|EG\d+)/?", url.path)
        if not match or match[1] != slug or url.netloc not in ("", "in.bookmyshow.com"):
            continue
        movie = {
            "title": title[0],
            "release": release_date(item.get("datePublished") or item.get("releaseDate")),
            "local": True,
            "bms_path": f"/movies/{slug}/{match[2]}/{match[3]}",
        }
        if match[3] not in listing or movie["release"]:
            listing[match[3]] = movie
    return list(listing.values())


def bms_synopsis(html, movie):
    try:
        state = bms_state(html)
    except ValueError:
        return
    _, _, city, _, code = movie["bms_path"].rstrip("/").split("/")
    region = state.get("cookies", {}).get("rgn", {})
    region_code = region.get("regionCode")
    if region.get("regionNameSlug") != city or not isinstance(region_code, str):
        return
    for query in state.get("synopsisMoviesApi", {}).get("queries", {}).values():
        args = query.get("originalArgs") or {}
        event = (query.get("data") or {}).get("meta", {}).get("event", {})
        if (
            args.get("regionCode") == region_code
            and args.get("eventcode") == event.get("eventCode")
            and code in (event.get("eventCode"), event.get("eventGroupCode"))
            and exact(event.get("eventName")) == exact(movie["title"])
        ):
            yield {
                **event,
                "eventTitle": event["eventName"],
                "regionCode": region_code,
                "languages": event.get("eventLanguage"),
            }


def bms_detail(html, movie):
    releases, groups, regions, languages = set(), set(), set(), []
    path = movie["bms_path"]
    for item in chain(bms_synopsis(html, movie), bms_objects(html)):
        if exact(item.get("name") or item.get("eventTitle") or item.get("title")) != exact(
            movie["title"]
        ):
            continue
        group = item.get("eventGroup") or item.get("eventGroupCode") or item.get("EventGroup")
        region = item.get("regionCode") or item.get("RegionCode")
        if isinstance(group, str) and re.fullmatch(r"EG\d+", group):
            groups.add(group)
        if isinstance(region, str) and re.fullmatch(r"[A-Z0-9]+", region):
            regions.add(region)
        day = release_date(item.get("releaseDate") or item.get("datePublished"))
        if day:
            releases.add(day)
        lang = item.get("inLanguage") or item.get("languages") or []
        languages.extend(lang if isinstance(lang, list) else [lang])
    if len(groups) != 1 or len(regions) != 1:
        raise ValueError("BookMyShow didn’t expose a verified movie group and city code")
    return {
        "release": next(iter(releases)) if len(releases) == 1 else None,
        "conflict": len(releases) > 1,
        "settings": {
            "event_group": next(iter(groups)),
            "region_code": next(iter(regions)),
            "slug": path.split("/")[3],
            "city_slug": path.split("/")[2],
        },
        "languages": labels(languages),
    }


def merge_movies(district, bms):
    merged = [dict(movie) for movie in district]
    for movie in bms:
        matches = [
            row
            for row in merged
            if exact(row["title"]) == exact(movie["title"])
            and row.get("release") == movie.get("release")
            and not row.get("bms_path")
        ]
        if movie.get("release") and len(matches) == 1:
            matches[0]["bms_path"] = movie["bms_path"]
        else:
            merged.append(movie)
    return merged


def city_catalogue(district_xml, bms_html):
    district = set(
        re.findall(
            r"<loc>https://www\.district\.in/movies/([a-z-]+)-movie-tickets</loc>", district_xml
        )
    )
    bms = {
        slug: (slug.replace("-", " ").title(), slug)
        for slug in set(
            re.findall(
                r'href="(?:https://in\.bookmyshow\.com)?/regions/([a-z-]+)/[A-Z0-9]+/?"', bms_html
            )
        )
        if slug in district
    }
    for item in bms_objects(bms_html):
        slug = item.get("regionSlug") or item.get("RegionSlug") or item.get("slug")
        name = item.get("regionName") or item.get("RegionName")
        if isinstance(slug, str) and slug in district and labels([name], 80):
            bms[slug] = (name, slug)
    return {**bms, **CITIES}


class Discovery:
    def __init__(self, wake):
        self.wake = wake
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="beta-discovery")
        self.cache = OrderedDict()
        self.pending = {}
        self.cities = dict(CITIES)
        self.theatre_cache = {}
        self.upcoming_cache = (0, [])

    def request(self, kind, city, value=None):
        key = (kind, city, repr(value))
        cached = self.cache.get(key)
        if cached and cached[0] > time.monotonic():
            self.cache.move_to_end(key)
            return cached[1]
        future = self.pending.get(key)
        if future is None:
            if len(self.pending) >= 8:
                return {"error": "Catalogue lookups are busy. Try again shortly."}
            future = self.pool.submit(self._fetch, kind, city, value)
            self.pending[key] = future
            future.add_done_callback(lambda _: self.wake.set())
        return self._result(key)

    def _result(self, key):
        future = self.pending[key]
        if not future.done():
            return None
        del self.pending[key]
        try:
            value = future.result()
        except Exception as exc:
            logger.warning("Beta catalogue lookup failed: %s", type(exc).__name__)
            value = {"error": "The catalogue is temporarily unavailable. Try again shortly."}
        cache_seconds = 60 if value.get("error") or value.get("unavailable") else 900
        self.cache[key] = (time.monotonic() + cache_seconds, value)
        if key[0] == "cities" and value.get("cities"):
            self.cities = value["cities"]
        self.cache.move_to_end(key)
        while len(self.cache) > 64:
            self.cache.popitem(last=False)
        return value

    def reap(self):
        for key in list(self.pending):
            self._result(key)

    def close(self):
        self.pool.shutdown(wait=True, cancel_futures=True)

    def _catalogue_page(self, client, provider, route):
        return client.get(provider + route, browser_http=True).text

    def _fetch(self, kind, city, value):
        if kind != "cities" and city not in self.cities:
            return {"error": "That city is no longer available."}
        client = HttpClient(timeout=7, max_age=3600)
        try:
            if kind == "cities":
                bms = self._catalogue_page(client, BMS, "/regions")
                district = client.get(
                    "https://cdn.district.in/sitemap/sitemap-movies-city.xml"
                ).text
                return {"cities": city_catalogue(district, bms)}
            if kind == "city":
                return self._city(client, city)
            if kind == "search":
                expires, upcoming = self.upcoming_cache
                if time.monotonic() >= expires:
                    upcoming, _ = district_list(
                        district_payload(
                            self._catalogue_page(client, DISTRICT, "/movies/upcoming-movies")
                        )
                    )
                    self.upcoming_cache = (time.monotonic() + 900, upcoming)
                indices = name_matches(value, [movie["title"] for movie in upcoming])
                return {"movies": [upcoming[i] for i in indices[:10]]}
            return self._detail(client, city, value)
        finally:
            client.close()

    def _city(self, client, city):
        district, bms, point, errors = [], [], None, []
        try:
            html = self._catalogue_page(client, DISTRICT, f"/movies/{city}-movie-tickets")
            district, point = district_list(district_payload(html), city=city)
        except (FetchError, ValueError, TypeError, KeyError):
            errors.append("District")
        try:
            html = self._catalogue_page(client, DISTRICT, f"/movies/upcoming-movies-in-{city}")
            upcoming, upcoming_point = district_list(district_payload(html), city=city)
            known = {movie["district"]["content_id"] for movie in district}
            district.extend(
                movie for movie in upcoming if movie["district"]["content_id"] not in known
            )
            point = point or upcoming_point
        except (FetchError, ValueError, TypeError, KeyError):
            if "District" not in errors:
                errors.append("District")
        for prefix in ("movies", "upcoming-movies"):
            try:
                slug = self.cities[city][1]
                html = self._catalogue_page(client, BMS, f"/explore/{prefix}-{slug}")
                bms.extend(bms_list(html, slug))
            except (FetchError, ValueError, TypeError, KeyError):
                errors.append("BookMyShow")
                break
        bms = list({movie["bms_path"]: movie for movie in bms}.values())
        return {"movies": merge_movies(district, bms), "coordinates": point, "unavailable": errors}

    def _detail(self, client, city, movie):
        data = {**movie, "providers": {}, "theatres": [], "formats": []}
        dates = set()
        if movie.get("district"):
            info = movie["district"]
            try:
                route = f"/movies/{info['slug']}-movie-tickets-in-{city}-MV{info['content_id']}"
                html = self._catalogue_page(client, DISTRICT, route)
                details = district_detail(district_payload(html), city, movie)
                data.update(details)
                if details["local"]:
                    data["providers"]["district"] = info
                if details["release"]:
                    dates.add(details["release"])
            except (FetchError, ValueError, TypeError, KeyError):
                pass
        if movie.get("bms_path"):
            try:
                details = bms_detail(self._catalogue_page(client, BMS, movie["bms_path"]), movie)
                data["providers"]["bookmyshow"] = details["settings"]
                data["languages"] = labels([*data.get("languages", []), *details["languages"]])
                if details["release"]:
                    dates.add(details["release"])
                data["conflict"] = details["conflict"]
            except (FetchError, ValueError, TypeError, KeyError):
                pass
        if dates:
            data["release"] = min(dates)
        data["conflict"] = data.get("conflict", False) or len(dates) > 1
        if data["providers"] and not data["conflict"]:
            data["theatres"] = labels([*data["theatres"], *self._theatres(client, city)], 200)
        return data

    def _theatres(self, client, city):
        cached = self.theatre_cache.get(city)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        try:
            html = self._catalogue_page(client, DISTRICT, f"/movies/cinemas-in-{city}")
            payload = district_payload(html)
            if exact(payload.get("cityName")) != city:
                return []
            names = labels(
                [
                    item.get("cinema_name")
                    for item in objects(payload["serverState"]["EDSResponse"])
                ],
                200,
            )
        except (FetchError, ValueError, TypeError, KeyError):
            return []
        self.theatre_cache[city] = (time.monotonic() + 3600, names)
        return names
