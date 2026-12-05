import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import build_calendar as bc

FIXTURES = Path(__file__).resolve().parent / "fixtures"
TZ = ZoneInfo("America/Los_Angeles")
TEAM = "Three Whips FC"
HOUR = timedelta(hours=1)
NOW = datetime(2026, 12, 5, 20, 0, tzinfo=timezone.utc)  # Saturday noon PST
TODAY = date(2026, 12, 5)
FEED_URL = "http://tmsdln.com/3qptr"
PAGE = "https://teamsideline.com/sites/sancarlosca/schedule/741374/Coed-35"
SEASON_ID = "2026-fall-winter-coed-35"
CONFIG = {
    "team": TEAM, "calendar_name": "Three Whips FC Soccer", "timezone": "America/Los_Angeles",
    "game_minutes": 60,
    "seasons": [{"id": SEASON_ID, "feed": FEED_URL, "schedule_page": PAGE}],
    "output": "docs/three-whips.ics", "state_file": "state.json", "venues_file": "venues.json", "cache_dir": "seasons",
}
VENUES = {"Highlands Park": "2600 Melendy Drive, San Carlos, CA 94070"}


def fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


def game(uid="9702.teamsideline.com", start=datetime(2026, 12, 10, 18, 0, tzinfo=TZ), home=TEAM, away="Ker Pow!! FC",
         location="Highlands Park - Highlands South", season=SEASON_ID, **kwargs):
    return bc.Game(uid=uid, season=season, start=start, end=start + HOUR, home=home, away=away, location=location, **kwargs)


def season(games, season_id=SEASON_ID, name="2026 Fall/Winter Adult Soccer - Winter 2026 Coed 35+"):
    return bc.Season(season_id, name, games)


def feed(*events, name="Test League"):
    """A minimal feed; each event is a dict of property -> value."""
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", f"X-WR-CALNAME:{name}"]
    for event in events:
        lines += ["BEGIN:VEVENT", *(f"{k}:{v}" for k, v in event.items()), "END:VEVENT"]
    return "\r\n".join(lines + ["END:VCALENDAR"]) + "\r\n"


def event(uid="1.teamsideline.com", summary="Three Whips FC vs. Sapphire", start="20261211T020000Z", end="20261211T030000Z", **extra):
    props = {"SUMMARY": summary, "LOCATION": "Highlands Park - Highlands South", "UID": uid, "DTSTART": start}
    if end:
        props["DTEND"] = end
    return {**props, **extra}


# ------------------------------------------------------------------------------ parsing


class FeedFixtureTests(unittest.TestCase):
    """The division's real All Teams feed, as downloaded on 2026-12-05."""

    @classmethod
    def setUpClass(cls):
        cls.name, cls.games = bc.parse_feed(fixture("coed35_2026.ics"), SEASON_ID, TZ, HOUR)

    def test_reads_every_game(self):
        self.assertEqual(self.name, "2026 Fall/Winter Adult Soccer - Winter 2026 Coed 35+")
        self.assertEqual(len(self.games), 24)
        self.assertEqual(sum(g.involves(TEAM) for g in self.games), 7)
        self.assertEqual(sum(g.is_placeholder for g in self.games), 3)

    def test_first_game_in_local_time(self):
        first = self.games[0]
        self.assertEqual((first.home, first.away), ("The Omegas", TEAM))
        self.assertEqual(first.start, datetime(2026, 11, 5, 18, 45, tzinfo=TZ))  # Thu 6:45 PM, as the schedule page says
        self.assertEqual(first.end - first.start, HOUR)
        self.assertEqual(first.uid, "9690.teamsideline.com")
        self.assertEqual((first.park, first.field), ("Highlands Park", "Highlands South"))

    def test_playoff_slots(self):
        slots = [(g.home, g.away, g.start.strftime("%-I:%M %p")) for g in self.games if g.is_placeholder]
        self.assertEqual(slots, [("1st", "4th", "6:00 PM"), ("2nd", "3rd", "7:00 PM"), ("G1 Winner", "G2 Winner", "8:00 PM")])

    def test_selects_our_games_and_slots_as_playoffs(self):
        selected = bc.select_games(self.games, TEAM, None)
        self.assertEqual(len(selected), 10)
        self.assertEqual([g.playoff for g in selected], [False] * 7 + [True] * 3)


class FeedParsingTests(unittest.TestCase):
    def parse(self, text):
        return bc.parse_feed(text, SEASON_ID, TZ, HOUR)[1]

    def test_folded_and_escaped_lines(self):
        text = feed(event(LOCATION="Highlands Park - Highlands South\\, Field 2"))
        text = text.replace("SUMMARY:Three Whips FC vs. Sapphire", "SUMMARY:Three Whips F\r\n C vs. Sapphire")
        [parsed] = self.parse(text)
        self.assertEqual(parsed.home, TEAM)
        self.assertEqual(parsed.field, "Highlands South, Field 2")

    def test_time_forms(self):
        utc, floating, day = self.parse(feed(
            event("1", start="20261211T020000Z", end=None),
            event("3", start="20261212T180000", end=None),
            event("4", start="20261213", end=None),
        ))
        self.assertEqual(utc.start, datetime(2026, 12, 10, 18, 0, tzinfo=TZ))
        self.assertEqual(utc.end - utc.start, HOUR)  # no DTEND: the configured game length
        self.assertEqual(floating.start, datetime(2026, 12, 12, 18, 0, tzinfo=TZ))
        self.assertTrue(day.all_day)
        self.assertEqual(day.end - day.start, timedelta(days=1))
        [zoned] = self.parse(feed({"SUMMARY": "A vs. B", "UID": "5", "DTSTART;TZID=America/New_York": "20261211T210000"}))
        self.assertEqual(zoned.start, datetime(2026, 12, 11, 18, 0, tzinfo=TZ))

    def test_bot_check_page_is_refused(self):
        with self.assertRaisesRegex(bc.FeedError, "not a calendar.*bot check"):
            self.parse("<!DOCTYPE html><html><head><title>Just a moment...</title>")

    def test_strict_about_events(self):
        cases = {
            "not 'Home vs. Away'": feed(event(summary="Three Whips FC at Sapphire")),
            "without UID": feed({k: v for k, v in event().items() if k != "UID"}),
            "unreadable date-time": feed(event(start="2026-12-11 18:00")),
            "ends before it starts": feed(event(end="20261211T010000Z")),
            "duplicate UIDs": feed(event("1"), event("1", start="20261218T020000Z", end="20261218T030000Z")),
            "unknown time zone": feed({"SUMMARY": "A vs. B", "UID": "5", "DTSTART;TZID=Mars/Olympus": "20261211T210000"}),
            "ends inside an event": feed(event()).replace("END:VEVENT\r\n", ""),
        }
        for message, text in cases.items():
            with self.subTest(message), self.assertRaisesRegex(bc.FeedError, message):
                self.parse(text)

    def test_placeholders(self):
        for name in ("1st", "4th", "2nd place", "3rd Seed", "G1 Winner", "Game 2 Loser", "Winner of G1", "Winner G3", "TBD"):
            with self.subTest(name):
                self.assertTrue(game(away=name).is_placeholder)
        for name in ("Sapphire", "Ker Pow!! FC", "1st Street FC", "The Winners"):
            with self.subTest(name):
                self.assertFalse(game(away=name).is_placeholder)


class SelectTests(unittest.TestCase):
    def test_keeps_our_games_and_slots_only(self):
        ours, others, slot = game("1"), game("2", home="Sapphire", away="Aftershocks"), game("3", home="1st", away="4th")
        self.assertEqual([g.uid for g in bc.select_games([ours, others, slot], TEAM, None)], ["1", "3"])

    def test_a_slot_stays_a_playoff_game_once_the_teams_are_set(self):
        before = season([game("3", home="1st", away="4th", playoff=True)])
        [now_ours] = bc.select_games([game("3", away="Aftershocks")], TEAM, before)
        self.assertTrue(now_ours.playoff)
        self.assertEqual(bc.build_summary(now_ours), "Playoffs: Three Whips FC vs Aftershocks")


# ---------------------------------------------------------------------------- rendering


class RenderingTests(unittest.TestCase):
    def test_summary_lists_home_team_first(self):
        self.assertEqual(bc.build_summary(game()), "Three Whips FC vs Ker Pow!! FC")
        self.assertEqual(bc.build_summary(game(home="Suite Ballers", away=TEAM)), "Suite Ballers vs Three Whips FC")
        self.assertEqual(bc.build_summary(game(home="1st", away="4th", playoff=True)), "Playoffs: 1st vs 4th")

    def test_description(self):
        self.assertEqual(bc.build_description(game(), TEAM, PAGE),
                         f"Three Whips FC (home) vs Ker Pow!! FC (away)\nField: Highlands South\n\nScores and standings: {PAGE}")
        slot = bc.build_description(game(home="1st", away="4th", location="Highlands Park"), TEAM, None)
        self.assertEqual(slot, "Playoff slot: 1st vs 4th. The teams are not set yet.\n"
                               "This event updates once the league sets the matchups, and disappears if Three Whips FC is not playing in it.")
        self.assertIn("Kickoff time not set yet.", bc.build_description(game(all_day=True), TEAM, None))

    def test_location_uses_the_park_address_when_known(self):
        self.assertEqual(bc.location(game(), VENUES), "Highlands Park, 2600 Melendy Drive, San Carlos, CA 94070")
        self.assertEqual(bc.location(game(location="Burton Park - Field 1"), VENUES), "Burton Park - Field 1")

    def test_fold_keeps_multibyte_characters_whole(self):
        line = "DESCRIPTION:" + "é" * 60
        folded = bc.ics_fold(line)
        self.assertTrue(all(len(part.encode("utf-8")) <= 75 for part in folded))
        self.assertEqual("".join(part[1:] if i else part for i, part in enumerate(folded)), line)

    def test_escape(self):
        self.assertEqual(bc.ics_escape("a,b;c\\d\ne"), "a\\,b\\;c\\\\d\\ne")


class BuildTests(unittest.TestCase):
    def build(self, games, state=None, now=NOW):
        return bc.build(CONFIG, [season(games)], VENUES, state or {}, now)

    def test_event(self):
        calendar, state = self.build([game()])
        self.assertTrue(calendar.startswith("BEGIN:VCALENDAR\r\n"))
        lines = bc.unfold(calendar)
        for line in ("UID:teamsideline-2026-fall-winter-coed-35-9702.teamsideline.com@three-whips-calendar",
                     "DTSTART:20261211T020000Z", "DTEND:20261211T030000Z", "SUMMARY:Three Whips FC vs Ker Pow!! FC",
                     "LOCATION:Highlands Park\\, 2600 Melendy Drive\\, San Carlos\\, CA 94070",
                     "X-WR-CALNAME:Three Whips FC Soccer"):
            self.assertIn(line, lines)
        self.assertEqual(len(state), 1)

    def test_all_day_event(self):
        start = datetime(2026, 12, 10, tzinfo=TZ)
        calendar, _ = self.build([replace(game(start=start), all_day=True, end=start + timedelta(days=1))])
        self.assertIn("DTSTART;VALUE=DATE:20261210\r\nDTEND;VALUE=DATE:20261211\r\n", calendar)

    def test_past_unassigned_slots_are_dropped(self):
        past = game("1", home="1st", away="4th", playoff=True, start=datetime(2026, 12, 3, 18, 0, tzinfo=TZ))
        future = game("2", home="2nd", away="3rd", playoff=True)
        played = game("3", start=datetime(2026, 12, 3, 19, 45, tzinfo=TZ))
        _, state = self.build([past, future, played])
        self.assertEqual(set(state), {bc.event_uid(future), bc.event_uid(played)})

    def test_sequence_only_changes_with_content(self):
        _, first = self.build([game()])
        later = NOW + timedelta(hours=6)
        _, same = self.build([game()], first, later)
        self.assertEqual(same, first)
        calendar, moved = self.build([game(start=datetime(2026, 12, 10, 19, 0, tzinfo=TZ))], first, later)
        [entry] = moved.values()
        self.assertEqual(entry["sequence"], 1)
        self.assertEqual(entry["last_modified"], later.isoformat())
        self.assertIn("SEQUENCE:1\r\n", calendar)


# ---------------------------------------------------------------------------- fetching


class FetchTests(unittest.TestCase):
    def setUp(self):
        urlopen = mock.patch.object(bc.urllib.request, "urlopen")
        sleep = mock.patch.object(bc.time, "sleep")
        self.urlopen, self.sleep = urlopen.start(), sleep.start()
        self.addCleanup(urlopen.stop)
        self.addCleanup(sleep.stop)

    def response(self, body=b"BEGIN:VCALENDAR"):
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = body
        return response

    def http_error(self, code, headers=None):
        return bc.urllib.error.HTTPError(FEED_URL, code, "error", headers or {}, None)

    def test_backs_off_over_about_ten_minutes_then_gives_up(self):
        self.urlopen.side_effect = TimeoutError("timed out")
        with redirect_stderr(io.StringIO()), self.assertRaisesRegex(bc.SiteUnreachable, "5 attempts"):
            bc.fetch_text(FEED_URL)
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [30, 60, 120, 240])

    def test_recovers_when_the_site_comes_back(self):
        self.urlopen.side_effect = [bc.urllib.error.URLError("timed out"), self.http_error(503), self.response()]
        with redirect_stderr(io.StringIO()):
            self.assertEqual(bc.fetch_text(FEED_URL), "BEGIN:VCALENDAR")
        self.assertEqual(self.urlopen.call_count, 3)

    def test_client_errors_are_raised_at_once(self):
        self.urlopen.side_effect = self.http_error(404)
        with self.assertRaises(bc.urllib.error.HTTPError):
            bc.fetch_text(FEED_URL)
        self.urlopen.side_effect = self.http_error(403, {"cf-mitigated": "challenge"})
        with self.assertRaisesRegex(bc.FeedError, "Cloudflare bot check"):
            bc.fetch_text(FEED_URL)
        self.sleep.assert_not_called()


# ----------------------------------------------------------------------------- loading


class FakeSite:
    """Serves feeds by URL and records what was fetched."""

    def __init__(self, feeds):
        self.feeds = feeds
        self.fetched = []

    def __call__(self, url):
        self.fetched.append(url)
        if url not in self.feeds:
            raise AssertionError(f"unexpected fetch {url}")
        return self.feeds[url]


OLD = {"id": "2026-spring", "feed": "http://tmsdln.com/old"}


class LoadSeasonsTests(unittest.TestCase):
    def load(self, site, cached=None, today=TODAY, config=None):
        with mock.patch.object(bc, "fetch_text", site), redirect_stderr(io.StringIO()) as err:
            seasons, stale = bc.load_seasons(config or CONFIG, cached or {}, today, TZ)
        return seasons, stale, err.getvalue()

    def test_newest_season_is_always_fetched(self):
        site = FakeSite({FEED_URL: fixture("coed35_2026.ics")})
        cached = {SEASON_ID: season([game()]), "2025-fall": season([], "2025-fall")}
        [loaded], stale, err = self.load(site, cached)
        self.assertEqual(site.fetched, [FEED_URL])
        self.assertEqual(len(loaded.games), 10)
        self.assertEqual(stale, ["2025-fall"])
        self.assertEqual(err, "")

    def test_older_season_is_served_from_cache_once_over(self):
        old = season([game("1", start=datetime(2026, 6, 4, 19, 0, tzinfo=TZ))], OLD["id"])
        config = {**CONFIG, "seasons": [OLD, *CONFIG["seasons"]]}
        site = FakeSite({FEED_URL: fixture("coed35_2026.ics")})
        seasons, _, _ = self.load(site, {OLD["id"]: old}, config=config)
        self.assertEqual(seasons[0], old)
        self.assertEqual(site.fetched, [FEED_URL])
        # Within 14 days of its last game it is still fetched.
        site = FakeSite({FEED_URL: fixture("coed35_2026.ics"), OLD["feed"]: feed(event(start="20260605T020000Z", end=None))})
        self.load(site, {OLD["id"]: old}, today=date(2026, 6, 18), config=config)
        self.assertEqual(site.fetched, [OLD["feed"], FEED_URL])

    def test_team_missing_from_the_feed_fails(self):
        site = FakeSite({FEED_URL: feed(event(summary="Sapphire vs. 1st"))})
        with self.assertRaisesRegex(bc.FeedError, r"'Three Whips FC' has no games.*\['Sapphire'\]"):
            self.load(site)

    def test_warns_about_a_team_feed(self):
        site = FakeSite({FEED_URL: feed(event())})
        _, _, err = self.load(site)
        self.assertIn("is it the team's own feed?", err)

    def test_bad_config(self):
        for seasons, message in (([], "lists no seasons"), ([OLD, OLD], "season id twice")):
            with self.subTest(message), self.assertRaisesRegex(bc.FeedError, message):
                self.load(FakeSite({}), config={**CONFIG, "seasons": seasons})


class CacheTests(unittest.TestCase):
    def test_round_trip(self):
        original = season([game(playoff=True), replace(game("2"), all_day=True)])
        self.assertEqual(bc.season_from_json(json.loads(json.dumps(bc.season_to_json(original))), TZ), original)


class MainTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps(CONFIG))
        (self.root / "venues.json").write_text(json.dumps(VENUES))

    def run_main(self, site, *args):
        with mock.patch.object(bc, "datetime", wraps=datetime) as clock:
            clock.now.return_value = NOW
            with mock.patch.object(bc, "fetch_text", site), redirect_stderr(io.StringIO()) as err, redirect_stdout(io.StringIO()):
                code = bc.main(["--config", str(self.config), *args])
        return code, err.getvalue()

    def test_writes_calendar_cache_and_state(self):
        code, err = self.run_main(FakeSite({FEED_URL: fixture("coed35_2026.ics")}))
        self.assertEqual((code, err), (0, ""))
        calendar = (self.root / "docs/three-whips.ics").read_bytes()
        self.assertEqual(calendar.count(b"BEGIN:VEVENT"), 10)
        self.assertIn(b"\r\n", calendar)
        self.assertEqual(len(json.loads((self.root / f"seasons/{SEASON_ID}.json").read_text())["games"]), 10)
        self.assertEqual(len(json.loads((self.root / "state.json").read_text())), 10)

    def test_unknown_park_is_reported(self):
        (self.root / "venues.json").write_text("{}")
        code, err = self.run_main(FakeSite({FEED_URL: fixture("coed35_2026.ics")}))
        self.assertEqual(code, 0)
        self.assertIn("no address for 'Highlands Park'", err)

    def test_unreachable_feed_exits_75_without_writing(self):
        def unreachable(url):
            raise bc.SiteUnreachable(f"{url} did not answer in 5 attempts (timed out)")
        code, err = self.run_main(unreachable)
        self.assertEqual(code, bc.UNREACHABLE_EXIT)
        self.assertIn("league feed is unreachable", err)
        self.assertFalse((self.root / "docs").exists())
        self.assertFalse((self.root / "state.json").exists())

    def test_broken_feed_fails_without_writing(self):
        code, err = self.run_main(FakeSite({FEED_URL: "<html>maintenance</html>"}))
        self.assertEqual(code, 1)
        self.assertIn("failed to read the league feed", err)
        self.assertFalse((self.root / "docs").exists())

    def test_empty_calendar_is_refused(self):
        with mock.patch.object(bc, "build", return_value=("", {})):
            code, err = self.run_main(FakeSite({FEED_URL: feed(event())}))
        self.assertEqual(code, 1)
        self.assertIn("refusing to publish an empty calendar", err)
        self.assertFalse((self.root / "state.json").exists())


if __name__ == "__main__":
    unittest.main()
