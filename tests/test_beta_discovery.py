import json
import unittest
from datetime import date, timedelta

from movie_monitor.beta import BetaBot, catalogue_app
from movie_monitor.config import generation, validate_app
from movie_monitor.discovery import (
    CITIES,
    bms_detail,
    bms_list,
    city_catalogue,
    district_detail,
    district_list,
    next_month,
)
from tests import test_beta
from tests.test_watches import AT, raw_app


def district_fixture(*cards, city="chennai"):
    return {
        "cityName": city,
        "serverState": {
            "locationData": {"lat": 13.2, "long": 80.1},
            "EDSResponse": {
                "rails": [{"items": [{"ItemDetails": {"MovieData": card}} for card in cards]}]
            },
        },
    }


class Parsers(unittest.TestCase):
    def test_city_scoped_movies_use_verified_ids_and_explicit_dates(self):
        card = {
            "movie_id": "123",
            "name": "A: Film",
            "release_date": "2026-12-15",
            "web_url": "/movies/a-film-movie-tickets-MV123",
        }
        movies, location = district_list(
            district_fixture(card, {**card, "movie_id": "999"}), city="chennai"
        )
        self.assertEqual(len(movies), 1)
        self.assertEqual(location, [13.2, 80.1])
        self.assertEqual(movies[0]["district"], {"slug": "a-film", "content_id": "123"})
        with self.assertRaisesRegex(ValueError, "wrong city"):
            district_list(district_fixture(card, city="mumbai"), city="chennai")
        movie = movies[0]
        data = {
            "contentId": "123",
            "isGeneric": True,
            "movieData": {
                "meta": {
                    "movie": {
                        "content_id": "123",
                        "name": "A: Film",
                        "release_date": "2026-12-15",
                        "languages": ["Tamil"],
                    }
                }
            },
        }
        self.assertTrue(district_detail(data, "chennai", movie)["local"])
        self.assertFalse(district_detail(data, "chennai", {**movie, "local": False})["local"])
        self.assertEqual(next_month(date(2027, 1, 31)), date(2027, 2, 28))

    def test_bookmyshow_search_verifies_city_and_group_without_guessing(self):
        movie = {
            "@type": "Movie",
            "name": "A: Film",
            "datePublished": "2026-12-15",
            "url": "/movies/chennai/a-film/ET123",
            "eventGroup": "EG987",
            "regionCode": "CHEN",
        }
        html = (
            '<script type="application/ld+json">'
            + json.dumps({"itemListElement": [{"item": movie}]})
            + "</script>"
        )
        cards = bms_list(html, "chennai")
        self.assertEqual(bms_list(html, "mumbai"), [])
        self.assertEqual(bms_detail(html, cards[0])["settings"]["event_group"], "EG987")
        with self.assertRaisesRegex(ValueError, "verified movie group"):
            bms_detail(html.replace("EG987", "ET987"), cards[0])

    def test_bookmyshow_synopsis_binds_catalogue_event_and_region(self):
        item = {
            "@type": "ListItem",
            "name": "A: Film",
            "url": "https://in.bookmyshow.com/chennai/movies/a-film/ET123",
        }
        html = '<script type="application/ld+json">' + json.dumps(item) + "</script>"
        card = bms_list(html, "chennai")[0]
        self.assertEqual(card["bms_path"], "/movies/chennai/a-film/ET123")
        self.assertEqual(bms_list(html, "mumbai"), [])
        event = {"eventCode": "ET123", "eventGroupCode": "EG987", "eventName": item["name"]}
        query = {
            "originalArgs": {"eventcode": "ET123", "regionCode": "CHEN"},
            "data": {"meta": {"event": event}},
        }
        state = {
            "cookies": {"rgn": {"regionNameSlug": "chennai", "regionCode": "CHEN"}},
            "synopsisMoviesApi": {"queries": {"synopsis": query}},
        }
        detail = (
            html
            + '<script type="application/ld+json">'
            + json.dumps({"name": item["name"], "datePublished": "2026-12-17"})
            + "</script>"
        )

        def parse():
            return bms_detail(
                detail + "<script>window.__INITIAL_STATE__ = " + json.dumps(state), card
            )

        self.assertEqual(parse()["settings"]["event_group"], "EG987")
        self.assertEqual(parse()["release"], "2026-12-17")
        for key, value in (("eventcode", "ET999"), ("regionCode", "MUMB")):
            with self.subTest(key=key):
                original = query["originalArgs"][key]
                query["originalArgs"][key] = value
                with self.assertRaisesRegex(ValueError, "verified movie group"):
                    parse()
                query["originalArgs"][key] = original

    def test_new_city_requires_evidence_from_both_providers(self):
        cities = city_catalogue(
            "<loc>https://www.district.in/movies/sample-movie-tickets</loc>",
            '<a href="/regions/sample/SAMP">Sample</a><a href="/regions/other/OTHR">Other</a>',
        )
        self.assertIn("sample", cities)
        self.assertNotIn("other", cities)


class FakeDiscovery:
    cities = CITIES

    def __init__(self):
        self.movies = [self.movie(f"Movie {i}", str(i + 100)) for i in range(12)]
        self.movies.extend(
            [self.movie("Far Away", "200", "2030-01-02"), self.movie("No date", "201", None)]
        )
        self.cities_requested = []
        self.both = False
        self.upcoming = []
        self.unavailable = ["BookMyShow"]
        self.details_requested = []

    def movie(self, title, content_id, release="2029-12-24"):
        return {
            "title": title,
            "release": release,
            "local": True,
            "district": {"content_id": content_id, "slug": f"film-{content_id}"},
        }

    def request(self, kind, city, value=None):
        if kind == "cities":
            return {"cities": CITIES}
        if kind == "city":
            self.cities_requested.append(city)
            return {
                "movies": self.movies,
                "coordinates": [13.2, 80.1],
                "unavailable": self.unavailable,
            }
        if kind == "search":
            return {"movies": self.upcoming}
        self.details_requested.append(value["title"])
        providers = {"district": value["district"]}
        if self.both:
            providers["bookmyshow"] = {"event_group": "EG123", "region_code": "CHEN"}
        return {
            **value,
            "providers": providers,
            "theatres": [
                "Liberty, Main Road",
                *(f"Cinema {i}" for i in range(10)),
                "Varadharaja Cinemas 4K RGB Laser Projection, Chennai",
            ],
            "languages": ["Tamil"],
            "formats": ["IMAX"],
        }

    def reap(self):
        pass


class GuidedFlow(unittest.TestCase):
    # Reuse the existing fake private Telegram update/keyboard driver.
    update = test_beta.BetaTests.update
    press = test_beta.BetaTests.press

    def setUp(self):
        from movie_monitor.state import State

        self.state = State(":memory:", beta=True)
        self.addCleanup(self.state.close)
        self.app = catalogue_app(validate_app(raw_app()))
        self.discovery = FakeDiscovery()
        self.bot = BetaBot(self.state.db, "1", self.app, self.discovery)
        self.update_id = 0

    def test_provider_failure_is_shown_instead_of_an_empty_catalogue(self):
        self.discovery.movies = []
        self.discovery.unavailable = ["District", "BookMyShow"]
        self.update("/new", 1)
        movies = self.update("Chennai", 1)
        self.assertIn("Couldn’t load movies in Chennai from District and BookMyShow", movies.text)
        self.assertNotIn("No titles", movies.text)
        self.discovery.unavailable = []
        self.assertIn("No titles to show in Chennai", self.press(movies, "Refresh list", 1).text)

    def test_same_title_listings_include_the_provider(self):
        self.discovery.movies = [
            self.discovery.movie("A: Film", "123"),
            {
                "title": "A: Film",
                "local": True,
                "release": None,
                "bms_path": "/movies/chennai/a/ET1",
            },
        ]
        self.update("/new", 1)
        result = self.update("Chennai", 1)
        shown = {label for row in result.buttons for label, _ in row}
        self.assertTrue({"A: Film · District", "A: Film · BookMyShow"} <= shown)

    def test_exact_title_outside_top_ten_through_to_private_watch_and_shared_collector(self):
        start = self.update("/new", 1)
        self.assertIn("Choose your city", start.text)
        self.assertIn("Previous", str(self.press(start, "Next ›", 1).buttons))
        movies = self.update("Chennai", 1)
        self.assertEqual(self.discovery.cities_requested, ["chennai"])
        self.assertEqual(
            sum(":movie_pick:" in value for row in movies.buttons for _, value in row),
            10,
        )
        self.assertIn("BookMyShow", movies.text)
        self.assertIn("couldn’t find", self.update("unlisted xyz", 1).text)
        self.assertIn("within one month", self.update("Far Away", 1).text)
        self.assertIn("no confirmed release date", self.update("No date", 1).text)
        dates = self.update("Movie 11", 1)
        self.assertIn("2029-12-24", dates.text)
        self.assertIn("at least one", self.press(dates, "Continue", 1).text)
        dates = self.update("2029-12-25", 1)
        theatre = self.press(dates, "Continue", 1)
        self.assertIn("Liberty, Main Road", str(theatre.buttons))
        theatre = self.update("Liberty, Main Road", 1)
        theatre = self.press(theatre, "○ Liberty, Main Road", 1)
        languages = self.press(theatre, "Continue", 1)
        languages = self.press(languages, "○ Tamil", 1)
        formats = self.press(languages, "Continue", 1)
        formats = self.press(formats, "○ IMAX", 1)
        times = self.press(formats, "Continue", 1)
        times = self.press(times, "○ Evening", 1)
        review = self.press(times, "Continue", 1)
        self.assertNotIn("Platforms", str(review.buttons))
        saved = self.press(review, "Save alert", 1)
        for text in (
            "saved",
            "Movie 11",
            "Liberty, Main Road",
            "Tamil",
            "IMAX",
            "17:00–23:59",
        ):
            self.assertIn(text, saved.text)
        watches = self.bot.collections(self.bot.routes(AT), self.app, AT)
        self.assertEqual(watches[0]["providers"]["district"]["content_id"], "111")
        self.assertEqual(watches[0]["dates"], ["2029-12-25"])
        self.assertEqual(
            generation(watches[0]), generation({**watches[0], "dates": ["2029-12-26"]})
        )
        self.assertEqual(self.bot.routes(AT + timedelta(days=26)), {})

    def test_dates_and_theatres_keep_selections_across_pages_and_search(self):
        self.discovery.both = True
        self.update("/new", 1)
        self.update("Chennai", 1)
        dates = self.update("Movie 11", 1)
        dates = self.press(dates, "○ 2029-12-24", 1)
        self.assertEqual(dates.edit_id, 42)
        dates = self.press(dates, "○ 2029-12-25", 1)
        dates = self.press(dates, "Next ›", 1)
        self.assertIn("2 selected", dates.text)
        dates = self.press(dates, "○ 2029-12-31", 1)
        dates = self.press(dates, "○ 2030-01-01", 1)
        dates = self.press(dates, "‹ Previous", 1)
        self.assertIn("4 selected", dates.text)
        self.assertIn("✓ 2029-12-24", str(dates.buttons))

        theatre = self.press(dates, "Continue", 1)
        theatre = self.press(theatre, "○ Liberty, Main Road", 1)
        theatre = self.press(theatre, "Next ›", 1)
        theatre = self.press(theatre, "○ Cinema 9", 1)
        theatre = self.update("VARADHARAJA", 1)
        self.assertEqual(theatre.edit_id, 42)
        self.assertIn("2 selected", theatre.text)
        theatre = self.update("Varadraja", 1)
        theatre = self.press(theatre, "○ Varadharaja Cinemas 4K RGB Laser Projection, Chennai", 1)
        theatre = self.press(theatre, "Show all theatres", 1)
        self.assertIn("3 selected", theatre.text)
        self.assertIn("✓ Liberty, Main Road", str(theatre.buttons))

        languages = self.press(theatre, "Continue", 1)
        formats = self.press(languages, "Any", 1)
        times = self.press(formats, "Any", 1)
        times = self.press(times, "○ Morning", 1)
        times = self.press(times, "○ Evening", 1)
        self.assertIn("✓ Morning", str(times.buttons))
        review = self.press(times, "Continue", 1)
        self.assertIn("08:00–12:00, 17:00–23:59", review.text)
        self.assertNotIn("Platforms", str(review.buttons))
        self.press(review, "Save alert", 1)
        created, watch = self.bot.routes(AT)["1"][0]
        self.assertEqual(watch["dates"], ["2029-12-24", "2029-12-25", "2029-12-31", "2030-01-01"])
        self.assertEqual(len(watch["theatres"]), 3)
        self.assertEqual(watch["providers"], ["bookmyshow", "district"])
        with self.state.db:
            self.state.db.execute(
                "UPDATE beta_watches SET preferences=?",
                (json.dumps({**watch, "providers": ["district"]}),),
            )
        self.assertEqual(self.bot.routes(AT)["1"][0], (created, watch))

    def test_old_movie_keyboard_cannot_choose_a_different_city_listing(self):
        self.update("/new", 1)
        chennai = self.update("Chennai", 1)
        old = chennai.buttons[0][0][1]
        switch = next(
            value for row in chennai.buttons for label, value in row if label == "Change city"
        )
        self.update(switch, 1, callback=True)
        self.update("Mumbai", 1)
        result = self.update(old, 1, callback=True)
        self.assertIn("Movies in Mumbai", result.text)

    def test_known_provider_link_requires_verified_film_identity(self):
        known = self.app["watches"][0]
        watch = {
            "movie": known["movie"],
            "city": known["city"],
            "source": {"providers": {"district": known["providers"]["district"]}},
        }
        self.assertEqual(self.bot._effective_watch(watch)["providers"], ["bookmyshow", "district"])
        watch["source"] = {"providers": {"district": {"content_id": "999999"}}}
        self.assertEqual(self.bot._effective_watch(watch)["providers"], ["district"])

    def test_partial_title_suggests_listings_and_requires_confirmation(self):
        self.discovery.movies = [
            self.discovery.movie("Avengers: Doomsday", "176735"),
            self.discovery.movie("Avengers: Secret Wars", "300", "2030-01-02"),
        ]
        self.update("/new", 1)
        self.update("Chennai", 1)
        result = self.update("avengers", 1)
        self.assertIn("Choose the exact listing", result.text)
        self.assertEqual(self.discovery.details_requested, [])
        far = self.press(result, "Avengers: Secret Wars · 01-02", 1)
        self.assertIn("within one month", far.text)
        self.assertEqual(self.discovery.details_requested, [])
        result = self.update("Avengrs Domsday", 1)
        self.assertIn("Choose the exact listing", result.text)
        self.assertEqual(self.discovery.details_requested, [])
        dates = self.press(result, "Avengers: Doomsday · 12-24", 1)
        self.assertIn("show dates", dates.text)
        self.assertEqual(self.discovery.details_requested, ["Avengers: Doomsday"])
        self.assertEqual(self.bot.routes(AT), {})

    def test_one_upcoming_suggestion_also_requires_confirmation(self):
        self.discovery.upcoming = [
            {**self.discovery.movie("The Space Pilot", "555"), "local": False}
        ]
        self.update("/new", 1)
        self.update("Chennai", 1)
        result = self.update("Space Pil", 1)
        self.assertIn("Choose the exact listing", result.text)
        self.assertEqual(self.discovery.details_requested, [])
        result = self.update("The Space Pilot", 1)
        self.assertIn("Choose the exact listing", result.text)
        self.assertEqual(self.discovery.details_requested, [])
        self.press(result, "The Space Pilot · 12-24", 1)
        self.assertEqual(self.discovery.details_requested, ["The Space Pilot"])
