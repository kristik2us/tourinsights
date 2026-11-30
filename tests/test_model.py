import atexit
import base64
import http.client
import os
import shutil
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer

# Keep tests off the real disk cache.
os.environ["MUSICSTATS_CACHE_DIR"] = tempfile.mkdtemp(prefix="musicstats-test-")
atexit.register(shutil.rmtree, os.environ["MUSICSTATS_CACHE_DIR"], True)

from musicstats import bots
from musicstats.model import Params, estimate_show, guess_capacity, popularity_score
from musicstats.sources import ArtistData

BIG = ArtistData("Big", spotify_popularity=95, spotify_followers=80_000_000, lastfm_listeners=5_000_000, lastfm_playcount=2_000_000_000)
SMALL = ArtistData("Small", spotify_popularity=40, spotify_followers=50_000, lastfm_listeners=40_000, lastfm_playcount=600_000)


class ModelTests(unittest.TestCase):
    def test_bigger_artist_ranks_higher_and_sells_out_more(self):
        p = Params()
        self.assertGreater(popularity_score(BIG)[0], popularity_score(SMALL)[0])
        big = estimate_show(BIG, p, capacity=20000, shows=30)
        small = estimate_show(SMALL, p, capacity=20000, shows=30)
        self.assertGreater(big.onsale_sellout_probability, 0.9)
        self.assertLess(small.onsale_sellout_probability, 0.1)
        self.assertGreater(big.bot_percent, small.bot_percent)
        self.assertAlmostEqual(big.human_percent + big.bot_percent, 100, delta=0.2)
        self.assertLessEqual(big.sessions_low, big.total_sessions)
        self.assertLessEqual(big.total_sessions, big.sessions_high)

    def test_verified_fan_reduces_bot_share(self):
        p = Params()
        open_sale = estimate_show(BIG, p, capacity=20000, shows=30)
        gated = estimate_show(BIG, p, capacity=20000, shows=30, verified_fan=True)
        self.assertLess(gated.bot_percent, open_sale.bot_percent)

    def test_partial_data_and_no_data(self):
        lastfm_only = ArtistData("X", lastfm_listeners=300_000, lastfm_playcount=9_000_000)
        self.assertIsNotNone(popularity_score(lastfm_only)[0])
        self.assertIsNotNone(estimate_show(lastfm_only, Params(), capacity=3000))
        self.assertIsNone(estimate_show(ArtistData("Nobody"), Params(), capacity=3000))

    def test_capacity_guess(self):
        self.assertEqual(guess_capacity("SoFi Stadium")[0], 50000)
        self.assertEqual(guess_capacity("Crypto.com Arena")[0], 16000)

    def test_estimate_rejects_nonpositive_capacity_and_shows(self):
        for kwargs in ({"capacity": 0}, {"shows": 0}, {"capacity": -1}, {"shows": -1}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                estimate_show(BIG, Params(), **kwargs)


class BotTests(unittest.TestCase):
    def test_classifies_obvious_human_and_bot(self):
        rows = [
            {"session_id": "h", "ip": "73.1.2.3", "user_agent": "Mozilla/5.0 Safari", "asn_type": "residential",
             "requests": "20", "duration_s": "600", "js_challenge_passed": "true", "pointer_events": "40"},
            {"session_id": "b", "ip": "45.1.1.1", "user_agent": "python-requests/2.31", "asn_type": "datacenter",
             "requests": "2000", "duration_s": "100", "js_challenge_passed": "false", "pointer_events": "0"},
        ]
        labels = {v.session_id: v.label for v in bots.classify(rows)}
        self.assertEqual(labels, {"h": "human", "b": "bot"})
        s = bots.summarize(bots.classify(rows))
        self.assertEqual((s["human_percent"], s["bot_percent"]), (50.0, 50.0))

    def test_ip_concentration_flags_proxy_farm(self):
        rows = [{"session_id": str(i), "ip": "98.0.0.1", "user_agent": "Mozilla/5.0 Chrome", "fingerprint": "same",
                 "requests": "300", "duration_s": "300", "pointer_events": "0"} for i in range(25)]
        self.assertTrue(all(v.label == "bot" for v in bots.classify(rows)))


class WebTests(unittest.TestCase):
    def test_monthly_listeners_drive_score_and_estimate(self):
        from musicstats import web

        base = {"artist": "X", "capacity": "15000", "include_news": False}
        r = web.analyze({**base, "spotify_monthly_listeners": "60,000,000"}, Params(), {})
        self.assertEqual(r["metrics"]["spotify_monthly_listeners"], 60_000_000)
        self.assertIn("spotify_monthly_listeners", r["popularity_components"])
        small = web.analyze({**base, "spotify_monthly_listeners": "200000"}, Params(), {})
        self.assertGreater(r["estimate"]["onsale_sellout_probability"], small["estimate"]["onsale_sellout_probability"])

    def test_city_state_are_echoed_in_result(self):
        from musicstats import web

        r = web.analyze({"artist": "Big", "venue": "Kia Forum", "city": "Inglewood", "state": "CA",
                         "spotify_followers": "80000000", "include_news": False}, Params(), {})
        self.assertEqual((r["input"]["venue"], r["input"]["city"], r["input"]["state"]), ("Kia Forum", "Inglewood", "CA"))
        self.assertNotIn("events", r)
        self.assertIsNotNone(r["estimate"])

    def test_venue_capacity_looked_up_unless_entered(self):
        from unittest import mock
        from musicstats import web

        hit = {"capacity": 17500, "detail": "17,500", "title": "Kia Forum", "url": "https://en.wikipedia.org/wiki/Kia_Forum"}
        req = {"artist": "Big", "venue": "Kia Forum", "city": "Inglewood", "state": "CA", "include_news": False,
               "include_tours": False, "spotify_followers": "80000000"}
        with mock.patch.object(web.venue_capacity_lookup, "lookup", return_value=hit) as look, \
                mock.patch.object(web, "fetch_artist", return_value=ArtistData(name="Big", spotify_followers=80_000_000)):
            r = web.analyze(req, Params(), {"wikipedia": object()})
            self.assertEqual(look.call_args.args[1:], ("Kia Forum", "Inglewood", "California"))
            self.assertEqual((r["venue_capacity"]["capacity"], r["venue_capacity"]["source"]), (17500, "wikipedia"))
            self.assertEqual(r["estimate"]["capacity"], 17500)
            mine = web.analyze({**req, "capacity": "9000"}, Params(), {"wikipedia": object()})
            self.assertEqual((mine["venue_capacity"], mine["estimate"]["capacity"]), ({"capacity": 9000, "source": "entered"}, 9000))
            self.assertEqual(look.call_count, 1)

    def test_rejects_bad_input(self):
        from musicstats import web

        with self.assertRaises(ValueError):
            web.analyze({"artist": ""}, Params(), {})
        with self.assertRaises(ValueError):
            web.analyze({"artist": "x", "capacity": "-5"}, Params(), {})
        with self.assertRaises(ValueError):
            web.analyze({"artist": "x", "capacity": "0"}, Params(), {})
        with self.assertRaises(ValueError):
            web.analyze({"artist": "x", "shows": "0"}, Params(), {})

    def test_public_bind_requires_demo_password(self):
        from musicstats.web import _validate_demo_password

        _validate_demo_password("127.0.0.1", None)
        _validate_demo_password("localhost", None)
        with self.assertRaisesRegex(ValueError, "MUSICSTATS_DEMO_PASSWORD"):
            _validate_demo_password("0.0.0.0", None)
        _validate_demo_password("0.0.0.0", "long-enough-demo-password")


class WebAuthTests(unittest.TestCase):
    def test_password_protects_ui_and_api(self):
        from unittest import mock
        from musicstats import web

        old_password = web.Handler.demo_password
        web.Handler.demo_password = "test-demo-password"
        server = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            conn = http.client.HTTPConnection(*server.server_address)
            conn.request("GET", "/")
            response = conn.getresponse()
            self.assertEqual(response.status, 401)
            self.assertIn("Basic", response.getheader("WWW-Authenticate"))
            response.read()

            auth = base64.b64encode(b"guest:test-demo-password").decode("ascii")
            with mock.patch.object(web, "_get_clients", return_value={}):
                conn.request("GET", "/api/status", headers={"Authorization": f"Basic {auth}"})
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(response.read(), b'{"sources_enabled": []}')

            conn.close()
        finally:
            server.shutdown()
            thread.join()
            server.server_close()
            web.Handler.demo_password = old_password

    def test_rejects_wrong_password(self):
        from musicstats import web

        old_password = web.Handler.demo_password
        web.Handler.demo_password = "test-demo-password"
        server = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            conn = http.client.HTTPConnection(*server.server_address)
            auth = base64.b64encode(b"guest:wrong-password").decode("ascii")
            conn.request("GET", "/api/status", headers={"Authorization": f"Basic {auth}"})
            response = conn.getresponse()
            self.assertEqual(response.status, 401)
            response.read()
            conn.close()
        finally:
            server.shutdown()
            thread.join()
            server.server_close()
            web.Handler.demo_password = old_password


class WikipediaTests(unittest.TestCase):
    def _resolve(self, name, response):
        from unittest.mock import patch

        from musicstats import sources

        with patch.object(sources, "_request", return_value=response):
            return sources.Wikipedia().resolve_title(name)

    def test_skips_non_music_and_prefers_matching_title(self):
        resp = {"query": {
            "redirects": [{"from": "Prince", "to": "Prince (royalty)"}, {"from": "Prince (band)", "to": "The Revolution (band)"}],
            "pages": [
                {"title": "Prince (royalty)", "description": "Title of nobility"},
                {"title": "The Revolution (band)", "description": "American rock band"},
                {"title": "Prince (musician)", "description": "American singer (1958–2016)"},
            ]}}
        self.assertEqual(self._resolve("Prince", resp), "Prince (musician)")

    def test_skips_disambiguation_and_matches_accents(self):
        resp = {"query": {
            "redirects": [{"from": "Beyonce", "to": "Beyoncé"}],
            "pages": [{"title": "Beyoncé", "description": "American singer (born 1981)"}]}}
        self.assertEqual(self._resolve("Beyonce", resp), "Beyoncé")
        disambig = {"query": {"pages": [{"title": "Yes", "description": "", "pageprops": {"disambiguation": ""}}]}}
        self.assertIsNone(self._resolve("Yes", disambig))

    def test_momentum_and_model_effects(self):
        from musicstats.sources import summarize_pageviews

        avg, momentum = summarize_pageviews([100] * 335 + [300] * 30)
        self.assertEqual(avg, 100.0)
        self.assertEqual(momentum, 3.0)
        self.assertEqual(summarize_pageviews([50] * 20), (50.0, None))

        wiki_only = ArtistData("W", wiki_daily_views=2000)
        self.assertIn("wikipedia_attention", popularity_score(wiki_only)[1])
        calm = estimate_show(wiki_only, Params(), capacity=2000, shows=20)
        hyped = estimate_show(ArtistData("W", wiki_daily_views=2000, wiki_momentum=3.0), Params(), capacity=2000, shows=20)
        self.assertIsNotNone(calm)
        self.assertGreater(hyped.total_sessions, calm.total_sessions)
        self.assertLessEqual(hyped.active_buyers, calm.active_buyers * Params().momentum_max + 1)


class ComplaintTests(unittest.TestCase):
    def test_classifies_complaints_with_categories_and_phase(self):
        from musicstats.complaints import classify

        r = classify({"title": "Presale was a joke", "body": "Queue kicked me out, bots got it all, now $1,200 on StubHub"})
        self.assertTrue(r["is_complaint"])
        self.assertEqual(r["phase"], "presale")
        self.assertTrue({"queue_waiting_room", "bots_automated", "pricing_fees", "resale_markup"} <= set(r["categories"]))
        self.assertIn("$1,200", r["categories"]["pricing_fees"])

        happy = classify({"title": "Got tickets in the presale!", "body": "Queue moved fast, so happy"})
        self.assertFalse(happy["is_complaint"])
        self.assertTrue(classify({"title": "", "body": "general onsale site crashed"})["is_complaint"])

    def test_website_bot_and_passcode_categories(self):
        from musicstats.complaints import analyze, classify

        cases = {
            "Fans say Big Act presale code didn’t work": "passcode_failure",
            "Big Act fans report invalid access code at presale": "passcode_failure",
            "Big Act fans never received presale codes": "code_not_received",
            "Big Act presale codes leaked on social media": "code_leaked_shared",
            "Tickets vanished from cart during Big Act onsale": "checkout_payment",
            "Big Act fans couldn't log in for tickets": "login_account",
            "Ticket site went down for Big Act": "site_crash_outage",
            "Botnet with fake accounts hit Big Act tickets": "bots_automated",
        }
        for title, cat in cases.items():
            r = classify({"title": title})
            self.assertIn(cat, r["categories"], title)
            self.assertTrue(r["is_complaint"], title)
        self.assertNotIn("passcode_failure", classify({"title": "Big Act presale code works, fans cheer"})["categories"])

        out = analyze([{"title": t} for t in cases], "Big Act")
        self.assertEqual(out["by_group"]["passcodes"]["count"], 4)
        self.assertEqual(out["by_group"]["bots"]["count"], 1)
        self.assertEqual(out["by_group"]["website"]["count"], 3)

    def test_news_headline_wording_counts_as_complaint(self):
        from musicstats.complaints import classify

        r = classify({"title": "Ticketmaster queue chaos during Big Act presale sparks backlash"})
        self.assertTrue(r["is_complaint"])
        self.assertIn("backlash", r["negative_terms"])

    def test_relevance_filtering(self):
        from musicstats.complaints import analyze

        items = [
            {"title": "Big Act presale crashed", "source": "A"},
            {"title": "Big Act album review: great songs", "source": "B"},
            {"title": "Other Band tickets error", "source": "C"},
            {"title": "Big Act tickets go on sale Friday", "source": "D"},
        ]
        r = analyze(items, "Big Act")
        self.assertEqual((r["articles_analyzed"], r["complaints"], r["outlets"]), (2, 1, 2))

    def test_fetch_dedupes_headlines_across_queries(self):
        from musicstats.complaints import fetch

        class FakeNews:
            def search(self, q, days=30):
                return [{"title": "Big Act presale queue chaos", "source": "A"}]

        items, errors = fetch(FakeNews(), "Big Act", window="week")
        self.assertEqual(len(items), 1)
        self.assertEqual(errors, [])

    def test_parse_news_rss_strips_outlet_suffix(self):
        from musicstats.sources import parse_news_rss

        xml = b"""<rss><channel><item><title>Big Act presale crashes - Daily Paper</title>
        <link>https://news.google.com/rss/articles/abc</link><guid>abc</guid>
        <pubDate>Tue, 17 Nov 2026 08:00:00 GMT</pubDate><source url="https://x.example">Daily Paper</source></item></channel></rss>"""
        [a] = parse_news_rss(xml)
        self.assertEqual((a["title"], a["source"], a["published"]), ("Big Act presale crashes", "Daily Paper", "2026-11-17"))


if __name__ == "__main__":
    unittest.main()


TOUR_HTML = """
<table class="wikitable"><tr><th>Date (2024)</th><th>City</th><th>Country</th><th>Venue</th><th>Attendance</th></tr>
<tr><td>May 1</td><td rowspan="2"><a title="Inglewood, California">Inglewood</a></td><td rowspan="3">United States</td>
    <td rowspan="2">SoFi Stadium</td><td rowspan="2">140,000 / 140,000<sup>[1]</sup></td></tr>
<tr><td>May 2</td></tr>
<tr><td>May 5</td><td>Glendale</td><td>State Farm Stadium</td><td>60,000 (80%)</td></tr>
<tr><td colspan="5">Leg 2: Europe</td></tr>
<tr><td>June 1</td><td><a title="London">London</a></td><td>England</td><td>Wembley</td><td>90,000 / 90,000</td></tr>
<tr><td>June 9</td><td><a title="Austin, Texas">Austin</a></td><td>United States</td><td>Moody Center</td><td>15,000</td></tr>
<tr><th colspan="4">Total</th><th>305,000</th></tr>
</table>"""


class TourTests(unittest.TestCase):
    def test_extracts_us_engagements_with_states_and_sellouts(self):
        from musicstats.tours import extract_shows

        shows = extract_shows(TOUR_HTML, "Big Tour")
        self.assertEqual([(s["city"], s["state"]) for s in shows],
                         [("Inglewood", "California"), ("Glendale", "Arizona"), ("Austin", "Texas")])
        la = shows[0]
        self.assertEqual((la["shows"], la["dates"], la["year"]), (2, ["May 1", "May 2"], "2024"))
        self.assertEqual((la["attendance"], la["capacity"], la["sold_out"]), (140000, 140000, True))
        self.assertEqual((shows[1]["capacity"], shows[1]["fill"], shows[1]["sold_out"]), (75000, 0.8, False))
        self.assertIsNone(shows[2]["sold_out"])
        self.assertEqual([s["ticketer"] for s in shows], ["Ticketmaster", "Ticketmaster", "Ticketmaster"])

    def test_ticketer_matches_former_names_and_defaults_unknown(self):
        from musicstats.venues import ticketer_for

        self.assertEqual(ticketer_for("Staples Center"), "AXS")
        self.assertEqual(ticketer_for("Joe's Bar"), "Unknown")
        self.assertEqual(ticketer_for(None), "Unknown")

    def test_ticketer_uses_history_city_and_fuzzy_names(self):
        from musicstats.venues import VenueIndex

        idx = VenueIndex([
            {"name": "Barclays Center", "city": "Brooklyn", "state": "NY", "ticketer": "Ticketmaster",
             "history": [{"until": 2021, "ticketer": "Ticketmaster"}, {"until": 2023, "ticketer": "SeatGeek"}]},
            {"name": "Toyota Center", "city": "Houston", "state": "TX", "ticketer": "AXS"},
            {"name": "Toyota Center", "city": "Kennewick", "state": "WA", "ticketer": "Ticketmaster"},
            {"name": "Red Rocks Amphitheatre", "city": "Morrison", "state": "CO", "ticketer": "AXS"},
        ])
        self.assertEqual([idx.ticketer("Barclays Center", year=y) for y in (2019, 2022, 2024)],
                         ["Ticketmaster", "SeatGeek", "Ticketmaster"])
        self.assertEqual(idx.ticketer("Toyota Center", "Houston", "TX"), "AXS")
        self.assertEqual(idx.ticketer("Toyota Center", "Kennewick", "WA"), "Ticketmaster")
        self.assertEqual(idx.ticketer("Toyota Center"), "Unknown")  # ambiguous without a location
        self.assertEqual(idx.ticketer("Red Rocks Park and Amphitheatre", "Morrison", "CO"), "AXS")
        self.assertEqual(idx.ticketer("Red Rock Amphitheater", None, "CO"), "AXS")
        self.assertEqual(idx.ticketer("Red Rock Amphitheater", None, "TX"), "Unknown")

    def test_venue_type_uses_list_then_clear_name_words(self):
        from musicstats.venues import VenueIndex

        idx = VenueIndex([
            {"name": "Greek Theatre", "city": "Los Angeles", "state": "CA", "ticketer": "Ticketmaster", "type": "Amphitheater"},
            {"name": "Toyota Center", "city": "Houston", "state": "TX", "ticketer": "AXS", "type": "Arena"},
        ])
        self.assertEqual(idx.venue_type("Greek Theatre", "Los Angeles", "CA"), "Amphitheater")
        self.assertEqual(idx.venue_type("Toyota Center", "Houston", "TX"), "Arena")
        self.assertEqual(idx.venue_type("Somewhere Stadium"), "Stadium")
        self.assertEqual(idx.venue_type("Big Fieldhouse"), "Arena")
        self.assertEqual(idx.venue_type("Civic Center"), "Unknown")
        self.assertEqual(idx.venue_type("Arena Theatre"), "Unknown")  # conflicting words

    def test_local_overrides_win(self):
        import json, os, tempfile
        from musicstats import venues

        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"venues": [{"name": "Staples Center", "ticketer": "Box office"}]}, f)
        old, venues._index = os.environ.get("MUSICSTATS_VENUE_TICKETERS"), None
        os.environ["MUSICSTATS_VENUE_TICKETERS"] = f.name
        try:
            self.assertEqual(venues.ticketer_for("Staples Center", "Los Angeles", "CA"), "Box office")
        finally:
            venues._index = None
            os.unlink(f.name)
            if old is None:
                os.environ.pop("MUSICSTATS_VENUE_TICKETERS")
            else:
                os.environ["MUSICSTATS_VENUE_TICKETERS"] = old

    def test_venue_capacity_is_per_night_and_borrows_from_same_venue(self):
        from musicstats.tours import summarize

        def show(venue, cap, n, city="Inglewood"):
            return {"venue": venue, "city": city, "state": "California", "capacity": cap, "shows": n, "dates": ["d"] * n,
                    "attendance": cap, "fill": 1.0 if cap else None, "sold_out": True if cap else None, "ticketer": "AXS"}
        shows = [show("Kia Forum", 70000, 4), show("The Forum", None, 1), show("Kia Forum", None, 1, "Elsewhere"),
                 show("Rose Bowl", None, 2)]
        summarize(shows)
        self.assertEqual([s["venue_capacity"] for s in shows], [17500, None, None, None])
        shows[1]["venue"] = "Kia Forum"
        summarize(shows)
        self.assertEqual(shows[1]["venue_capacity"], 17500)

    def test_summary_ranks_states_and_matches_location(self):
        from musicstats.tours import extract_shows, for_location, summarize

        r = summarize(extract_shows(TOUR_HTML, "Big Tour"))
        self.assertEqual([x["state"] for x in r["by_state"]], ["California", "Arizona", "Texas"])
        self.assertIsNone(r["by_state"][2]["popularity_index"])
        self.assertEqual(r["us_sellout_rate"], 0.5)
        self.assertEqual(r["shows"][0]["state"], "California")
        self.assertEqual(r["by_state"][0]["ticketers"], {"Ticketmaster": 1})
        loc = for_location(r, "ca", "Inglewood")
        self.assertEqual((loc["state"], loc["summary"]["rank"], loc["city_shows"], loc["city_sold_out"]), ("California", 1, 1, 1))
        self.assertIsNone(for_location(r, "Ontario", None))


class VenueCapacityTests(unittest.TestCase):
    def test_parse_prefers_concert_current_and_range_top(self):
        from musicstats.venue_capacity import parse_capacity

        cap = lambda raw: parse_capacity(raw)[0]
        self.assertEqual(cap(" Concerts: 19,000<ref>{{cite web|title=x}}</ref><br />Basketball: 18,104<br />Hockey: 17,800"), 19000)
        self.assertEqual(cap("{{Unbulleted list|Basketball: 18,997|Concert: 22,000}}"), 22000)
        self.assertEqual(cap("2,362 (1994–present)"), 2362)
        self.assertEqual(cap("10,600 (1965–1969)<br>43,521 (1991–1993)"), 43521)
        self.assertEqual(cap(" 80,000<ref name=a/> (expandable to over 100,000)<br>70,649 ([[2026 FIFA World Cup]])"), 80000)
        self.assertEqual(cap("2,500–6,000 (variable)"), 6000)
        self.assertIsNone(parse_capacity("Varies"))
        self.assertIsNone(parse_capacity(None))


class TourCacheTests(unittest.TestCase):
    def test_disk_cache_skips_wikipedia_after_restart(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        from musicstats import tours

        class Wiki:
            _lang = "en"
        html = ("<table class='wikitable'><tr><th>Date</th><th>City</th><th>Country</th><th>Venue</th><th>Attendance</th></tr>"
                "<tr><td>May 1</td><td><a title='Inglewood, California'>Inglewood</a></td><td>United States</td>"
                "<td>Kia Forum</td><td>17,500 / 17,500</td></tr></table>")
        calls = []

        def api(wiki, params):
            calls.append(params["action"])
            return {"query": {"categorymembers": [{"title": "X Tour"}]}}

        def page(wiki, title):
            calls.append("page")
            return html

        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"MUSICSTATS_CACHE_DIR": d}), \
                mock.patch.object(tours, "_api", side_effect=api), mock.patch.object(tours, "_page_html", side_effect=page), \
                mock.patch.dict(tours._cache, clear=True):
            first = tours.fetch(Wiki(), "X")
            tours._cache.clear()  # simulate a server restart
            second = tours.fetch(Wiki(), "X")
        self.assertEqual(calls, ["query", "page"])
        self.assertEqual(first["shows"][0]["venue"], second["shows"][0]["venue"])
        self.assertEqual(second["shows"][0]["ticketer"], "AXS")
        self.assertEqual(second["shows"][0]["venue_capacity"], 17500)

    def test_long_rate_limit_wait_fails_fast(self):
        import io, urllib.error
        from email.message import Message
        from unittest import mock
        from musicstats import sources

        hdrs = Message(); hdrs["Retry-After"] = "48"
        err = urllib.error.HTTPError("https://en.wikipedia.org/x", 429, "Too Many Requests", hdrs, io.BytesIO(b""))
        with mock.patch.object(sources.urllib.request, "urlopen", side_effect=err) as urlopen, \
                mock.patch.object(sources.time, "sleep") as sleep, mock.patch.dict(sources._blocked_until, clear=True):
            with self.assertRaisesRegex(sources.SourceError, "rate-limiting.*48"):
                sources._request("https://en.wikipedia.org/x")
            # Until Retry-After passes, the host isn't contacted again.
            with self.assertRaisesRegex(sources.SourceError, "rate-limiting"):
                sources._request("https://en.wikipedia.org/y")
        self.assertEqual(urlopen.call_count, 1)
        sleep.assert_not_called()
