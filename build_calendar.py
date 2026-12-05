#!/usr/bin/env python3
"""Build an iCalendar (.ics) feed of one team's games from a TeamSideline league's calendar feed.

TeamSideline league sites (here San Carlos Parks and Recreation adult soccer) sit behind a
Cloudflare bot check, so their schedule pages cannot be read by a script. Each division's
schedule does offer an iCalendar feed (the Subscribe button on the schedule page), and that feed
is served without the check. It has every game's teams, kickoff, field and a stable ID, but no
scores or standings, so this calendar is a schedule only.

The division-wide ("All Teams") feed is used rather than the team's own, because only it carries
the playoff slots before the matchups are set ("1st vs. 4th", "G1 Winner vs. G2 Winner").

The feed is read strictly: anything unexpected (no calendar in the response, an event without an
ID, a title that is not "Home vs. Away", a time in a form this script does not know) fails the
run instead of publishing a wrong calendar.

Stdlib only, so it runs anywhere Python 3.9+ is installed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# A season other than the newest one in config.json is refetched until this long after its last
# game (late schedule corrections), then served from the cache.
LIVE_AFTER_LAST_GAME = timedelta(days=14)

# Playoff slots name seeds and earlier games' winners until the league sets the matchups:
# "1st", "4th", "G1 Winner", "Winner of G2", "TBD". A slot in a form not listed here is not
# recognised, so it is left out of the calendar (it does not involve the team by name) rather
# than shown wrongly.
PLACEHOLDER = re.compile(r"\d+(st|nd|rd|th)( place| seed)?|(G|Game )\d+ (winner|loser)|(winner|loser) (of )?(G|Game )?\d+|TBD|TBA", re.IGNORECASE)

ICS_LINE_LIMIT = 75  # octets, per RFC 5545 section 3.1


class FeedError(ValueError):
    """The league's calendar feed did not look the way this script expects."""


# --------------------------------------------------------------------------- data


@dataclass(frozen=True)
class Game:
    uid: str  # the feed's UID, e.g. "9702.teamsideline.com"; stable while the game is rescheduled
    season: str  # the season id from config.json
    start: datetime  # local time; midnight for an all-day game
    end: datetime
    home: str
    away: str
    location: str  # as the feed gives it, "Highlands Park - Highlands South"
    playoff: bool = False  # a playoff slot, now or at any earlier run
    all_day: bool = False  # no kickoff time in the feed

    @property
    def is_placeholder(self) -> bool:
        """A playoff slot whose teams are not set yet."""
        return bool(PLACEHOLDER.fullmatch(self.home) or PLACEHOLDER.fullmatch(self.away))

    def involves(self, team: str) -> bool:
        return team in (self.home, self.away)

    @property
    def park(self) -> str:
        return self.location.partition(" - ")[0].strip()

    @property
    def field(self) -> str:
        return self.location.partition(" - ")[2].strip()


@dataclass(frozen=True)
class Season:
    id: str
    name: str  # the feed's calendar name, e.g. "2026 Fall/Winter Adult Soccer - Winter 2026 Coed 35+"
    games: list[Game]  # our games and every playoff slot, sorted by start

    @property
    def last_game_day(self) -> date | None:
        return max((g.start.date() for g in self.games), default=None)


# ------------------------------------------------------------------------ parsing


def unfold(text: str) -> list[str]:
    """Content lines with RFC 5545 folding undone."""
    lines: list[str] = []
    for raw in re.split(r"\r\n|\n|\r", text):
        if raw[:1] in (" ", "\t") and lines:
            lines[-1] += raw[1:]
        elif raw:
            lines.append(raw)
    return lines


def split_property(line: str) -> tuple[str, dict[str, str], str]:
    """'DTSTART;TZID=America/Los_Angeles:20261210T180000' -> ('DTSTART', {'TZID': ...}, '20261210T180000')."""
    match = re.match(r'((?:[^:";]|"[^"]*")+?)((?:;(?:[^:"]|"[^"]*")*)?):(.*)', line)
    if not match:
        raise FeedError(f"unreadable line {line!r}")
    params = {}
    for param in re.findall(r';([^=;:]+)=((?:"[^"]*"|[^;:])*)', match.group(2)):
        params[param[0].upper()] = param[1].strip('"')
    return match.group(1).upper(), params, match.group(3)


def ics_unescape(value: str) -> str:
    return re.sub(r"\\([\\;,nN])", lambda m: "\n" if m.group(1) in "nN" else m.group(1), value)


def parse_datetime(value: str, params: dict[str, str], tz: ZoneInfo) -> tuple[datetime, bool]:
    """(local time, all-day) from a DTSTART/DTEND value: UTC ('...Z'), with a TZID, floating (read
    as the league's time zone) or a bare date."""
    if params.get("VALUE", "").upper() == "DATE" or re.fullmatch(r"\d{8}", value):
        try:
            return datetime.strptime(value, "%Y%m%d").replace(tzinfo=tz), True
        except ValueError:
            raise FeedError(f"unreadable date {value!r}") from None
    match = re.fullmatch(r"(\d{8}T\d{6})(Z?)", value)
    if not match:
        raise FeedError(f"unreadable date-time {value!r}")
    naive = datetime.strptime(match.group(1), "%Y%m%dT%H%M%S")
    if match.group(2):
        return naive.replace(tzinfo=timezone.utc).astimezone(tz), False
    if "TZID" in params:
        try:
            zone = ZoneInfo(params["TZID"])
        except (ZoneInfoNotFoundError, ValueError):
            raise FeedError(f"unknown time zone {params['TZID']!r}") from None
        return naive.replace(tzinfo=zone).astimezone(tz), False
    return naive.replace(tzinfo=tz), False


def parse_teams(summary: str) -> tuple[str, str]:
    """'Three Whips FC vs. Ker Pow!! FC' -> ('Three Whips FC', 'Ker Pow!! FC'), home team first."""
    parts = re.split(r"\s+vs\.?\s+", summary.strip())
    if len(parts) != 2 or not all(p.strip() for p in parts):
        raise FeedError(f"event title {summary!r} is not 'Home vs. Away'")
    return parts[0].strip(), parts[1].strip()


def parse_feed(text: str, season: str, tz: ZoneInfo, default_length: timedelta) -> tuple[str, list[Game]]:
    """(calendar name, every game in the feed, sorted by start)."""
    lines = unfold(text.lstrip("\ufeff"))
    if not lines or lines[0].upper() != "BEGIN:VCALENDAR":
        snippet = " ".join(text.split())[:120]
        raise FeedError(f"the response is not a calendar (starts with {snippet!r}); "
                        "TeamSideline may have put its bot check in front of the feed")
    name = ""
    games: list[Game] = []
    event: dict[str, tuple[dict[str, str], str]] | None = None
    for line in lines:
        prop, params, value = split_property(line)
        if prop == "BEGIN" and value.upper() == "VEVENT":
            event = {}
        elif prop == "END" and value.upper() == "VEVENT":
            if event is None:
                raise FeedError("END:VEVENT without BEGIN:VEVENT")
            games.append(event_to_game(event, season, tz, default_length))
            event = None
        elif event is not None:
            event.setdefault(prop, (params, value))
        elif prop == "X-WR-CALNAME":
            name = ics_unescape(value).strip()
    if event is not None:
        raise FeedError("the feed ends inside an event")
    if len({g.uid for g in games}) != len(games):
        raise FeedError("duplicate UIDs in the feed")
    return name, sorted(games, key=lambda g: (g.start, g.uid))


def event_to_game(event: dict[str, tuple[dict[str, str], str]], season: str, tz: ZoneInfo, default_length: timedelta) -> Game:
    missing = [p for p in ("UID", "SUMMARY", "DTSTART") if not event.get(p, ({}, ""))[1].strip()]
    if missing:
        raise FeedError(f"event without {', '.join(missing)}: {event}")
    home, away = parse_teams(ics_unescape(event["SUMMARY"][1]))
    start, all_day = parse_datetime(event["DTSTART"][1], event["DTSTART"][0], tz)
    if all_day:
        end = start + timedelta(days=1)
    elif "DTEND" in event:
        end, _ = parse_datetime(event["DTEND"][1], event["DTEND"][0], tz)
    else:
        end = start + default_length
    if end <= start:
        raise FeedError(f"{home} vs {away} on {start:%Y-%m-%d} ends before it starts")
    return Game(
        uid=event["UID"][1].strip(),
        season=season,
        start=start,
        end=end,
        home=home,
        away=away,
        location=ics_unescape(event.get("LOCATION", ({}, ""))[1]).strip(),
        all_day=all_day,
    )


def select_games(games: list[Game], team: str, previous: Season | None) -> list[Game]:
    """Our games and every playoff slot, marked as playoffs when the game is, or ever was, a slot.

    The feed has no notion of playoffs, so a slot is only known by its placeholder names. Once the
    matchups are set it looks like any other game; the cached season remembers that it was a slot.
    """
    was_playoff = {g.uid for g in previous.games if g.playoff} if previous else set()
    selected = []
    for game in games:
        playoff = game.is_placeholder or game.uid in was_playoff
        if game.involves(team) or game.is_placeholder:
            selected.append(Game(**{**game.__dict__, "playoff": playoff}))
    return selected


# ------------------------------------------------------------------------ fetching


# When a request fails, wait 30 seconds, then 1, 2 and 4 minutes between tries: five attempts over
# about 10 minutes, easing off so a struggling server is not hammered.
FETCH_DELAYS_SECONDS = (30, 60, 120, 240)
FETCH_TIMEOUT_SECONDS = 30
UNREACHABLE_EXIT = 75  # EX_TEMPFAIL: the site did not answer; try again later

USER_AGENT = "three-whips-calendar/1.0 (+https://github.com/tonisaurus/three-whips-calendar)"


class SiteUnreachable(Exception):
    """The feed did not answer (network error, timeout or a 5xx error page) on any attempt."""


def fetch_text(url: str) -> str:
    """GET a URL (following redirects), retrying transient failures with backoff.

    A 4xx response is raised at once: it means the URL is wrong or the request was refused, and
    waiting will not fix that. Raises SiteUnreachable when every attempt fails.
    """
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt, delay in enumerate((*FETCH_DELAYS_SECONDS, None), start=1):
        try:
            with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT_SECONDS) as response:
                return response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            if exc.code < 500:
                if exc.headers.get("cf-mitigated"):
                    raise FeedError(f"{url} was refused by TeamSideline's Cloudflare bot check (HTTP {exc.code})") from None
                raise
            error: Exception = exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            error = exc
        if delay is None:
            raise SiteUnreachable(f"{url} did not answer in {attempt} attempts ({error})") from error
        print(f"warning: {url} failed ({error}); retrying in {delay}s", file=sys.stderr)
        time.sleep(delay)
    raise AssertionError("unreachable")


# ------------------------------------------------------------------------- caching


def game_to_json(game: Game) -> dict:
    return {
        "uid": game.uid, "start": game.start.isoformat(), "end": game.end.isoformat(), "home": game.home,
        "away": game.away, "location": game.location, "playoff": game.playoff, "all_day": game.all_day,
    }


def game_from_json(raw: dict, season: str, tz: ZoneInfo) -> Game:
    fields = {**raw, "start": datetime.fromisoformat(raw["start"]).astimezone(tz), "end": datetime.fromisoformat(raw["end"]).astimezone(tz)}
    return Game(season=season, **fields)


def season_to_json(season: Season) -> dict:
    return {"id": season.id, "name": season.name, "games": [game_to_json(g) for g in season.games]}


def season_from_json(raw: dict, tz: ZoneInfo) -> Season:
    return Season(raw["id"], raw["name"], [game_from_json(g, raw["id"], tz) for g in raw["games"]])


def read_cache(cache_dir: Path, tz: ZoneInfo) -> dict[str, Season]:
    return {p.stem: season_from_json(json.loads(p.read_text(encoding="utf-8")), tz) for p in sorted(cache_dir.glob("*.json"))}


def season_is_live(newest: bool, cached: Season | None, today: date) -> bool:
    if newest or cached is None or cached.last_game_day is None:
        return True
    return today <= cached.last_game_day + LIVE_AFTER_LAST_GAME


def load_seasons(config: dict, cached: dict[str, Season], today: date, tz: ZoneInfo) -> tuple[list[Season], list[str]]:
    """The seasons that belong in the calendar, plus the ids of cached seasons to delete.

    config.json lists the seasons, oldest first, each with its division's All Teams feed. The newest
    is fetched every run; older ones while they are live, and from the cache afterwards.
    """
    team = config["team"]
    length = timedelta(minutes=config["game_minutes"])
    configured = config["seasons"]
    if not configured:
        raise FeedError("config.json lists no seasons")
    if len({s["id"] for s in configured}) != len(configured):
        raise FeedError("config.json lists a season id twice")

    seasons = []
    for i, entry in enumerate(configured):
        previous = cached.get(entry["id"])
        if not season_is_live(i == len(configured) - 1, previous, today):
            seasons.append(previous)
            continue
        name, games = parse_feed(fetch_text(entry["feed"]), entry["id"], tz, length)
        if not any(g.involves(team) for g in games):
            names = sorted({n for g in games for n in (g.home, g.away) if not PLACEHOLDER.fullmatch(n)})
            raise FeedError(f"{team!r} has no games in the {entry['id']} feed; its teams are {names}")
        if all(g.involves(team) for g in games):
            print(f"warning: every game in the {entry['id']} feed is {team}'s; is it the team's own feed? "
                  "Use the All Teams link so playoff slots show up", file=sys.stderr)
        seasons.append(Season(entry["id"], name or entry["id"], select_games(games, team, previous)))

    stale = sorted(set(cached) - {s["id"] for s in configured})
    return seasons, stale


# ------------------------------------------------------------------------ rendering


def location(game: Game, venues: dict[str, str]) -> str:
    """'Highlands Park, 2600 Melendy Drive, San Carlos, CA 94070' for a park in venues.json, else the feed's location."""
    address = venues.get(game.park)
    return f"{game.park}, {address}" if address else game.location


def build_summary(game: Game) -> str:
    """'Three Whips FC vs Ker Pow!! FC', home team first; 'Playoffs: 1st vs 4th' for a slot."""
    return f"{'Playoffs: ' if game.playoff else ''}{game.home} vs {game.away}"


def build_description(game: Game, team: str, schedule_page: str | None) -> str:
    lines = []
    if game.is_placeholder:
        lines.append(f"Playoff slot: {game.home} vs {game.away}. The teams are not set yet.")
        lines.append(f"This event updates once the league sets the matchups, and disappears if {team} is not playing in it.")
    else:
        lines.append(f"{game.home} (home) vs {game.away} (away)")
    if game.field:
        lines.append(f"Field: {game.field}")
    if game.all_day:
        lines.append("Kickoff time not set yet.")
    if schedule_page:
        lines += ["", f"Scores and standings: {schedule_page}"]
    return "\n".join(lines)


def ics_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def ics_fold(line: str) -> list[str]:
    """Fold a content line at 75 octets without splitting a UTF-8 character."""
    encoded = line.encode("utf-8")
    if len(encoded) <= ICS_LINE_LIMIT:
        return [line]
    out: list[str] = []
    limit = ICS_LINE_LIMIT
    start = 0
    while start < len(encoded):
        end = min(start + limit, len(encoded))
        while end < len(encoded) and (encoded[end] & 0xC0) == 0x80:  # inside a multibyte char
            end -= 1
        out.append(("" if start == 0 else " ") + encoded[start:end].decode("utf-8"))
        start = end
        limit = ICS_LINE_LIMIT - 1  # continuation lines start with a space
    return out


def ics_datetime(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def event_uid(game: Game) -> str:
    return f"teamsideline-{game.season}-{game.uid}@three-whips-calendar"


def event_times(game: Game) -> list[str]:
    if game.all_day:
        return [f"DTSTART;VALUE=DATE:{game.start:%Y%m%d}", f"DTEND;VALUE=DATE:{game.end:%Y%m%d}"]
    return [f"DTSTART:{ics_datetime(game.start)}", f"DTEND:{ics_datetime(game.end)}"]


def render_event(game: Game, summary: str, description: str, where: str, sequence: int, modified: datetime) -> list[str]:
    props = [
        "BEGIN:VEVENT",
        f"UID:{event_uid(game)}",
        f"DTSTAMP:{ics_datetime(modified)}",
        f"LAST-MODIFIED:{ics_datetime(modified)}",
        f"SEQUENCE:{sequence}",
        *event_times(game),
        f"SUMMARY:{ics_escape(summary)}",
        f"DESCRIPTION:{ics_escape(description)}",
        f"LOCATION:{ics_escape(where)}",
        "STATUS:CONFIRMED",
        "TRANSP:OPAQUE",
        "END:VEVENT",
    ]
    return [folded for prop in props for folded in ics_fold(prop)]


def render_calendar(name: str, tz: str, events: list[list[str]]) -> str:
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//three-whips-calendar//TeamSideline team calendar//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{ics_escape(name)}",
        f"X-WR-TIMEZONE:{tz}",
        "REFRESH-INTERVAL;VALUE=DURATION:PT12H",
        "X-PUBLISHED-TTL:PT12H",
    ]
    for event in events:
        lines.extend(event)
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


# ---------------------------------------------------------------------------- state


def content_hash(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def load_json(path: Path) -> dict:
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")


def next_state(previous: dict | None, digest: str, now: datetime) -> dict:
    """Bump SEQUENCE and LAST-MODIFIED only when an event's rendered content changed."""
    if previous and previous.get("hash") == digest:
        return previous
    sequence = previous["sequence"] + 1 if previous else 0
    return {"hash": digest, "sequence": sequence, "last_modified": now.isoformat()}


# ----------------------------------------------------------------------------- main


def build(config: dict, seasons: list[Season], venues: dict[str, str], state: dict, now: datetime) -> tuple[str, dict]:
    team = config["team"]
    tz = ZoneInfo(config["timezone"])
    pages = {s["id"]: s.get("schedule_page") for s in config["seasons"]}
    games = sorted(
        # An unassigned slot that has passed was never ours, so it is dropped.
        (g for s in seasons for g in s.games if not (g.is_placeholder and g.end < now)),
        key=lambda g: (g.start, g.uid),
    )

    events = []
    new_state = {}
    for game in games:
        summary = build_summary(game)
        description = build_description(game, team, pages.get(game.season))
        where = location(game, venues)
        uid = event_uid(game)
        entry = next_state(state.get(uid), content_hash(summary, description, event_times(game), where), now)
        new_state[uid] = entry
        modified = datetime.fromisoformat(entry["last_modified"])
        description += f"\n\nUpdated {modified.astimezone(tz).strftime('%b %-d, %Y %-I:%M %p %Z')}"
        events.append(render_event(game, summary, description, where, entry["sequence"], modified))

    return render_calendar(config["calendar_name"], config["timezone"], events), new_state


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", default="config.json", type=Path)
    parser.add_argument("--dry-run", action="store_true", help="print the calendar instead of writing files")
    args = parser.parse_args(argv)

    root = args.config.resolve().parent
    config = json.loads(args.config.read_text(encoding="utf-8"))
    tz = ZoneInfo(config["timezone"])
    now = datetime.now(timezone.utc).replace(microsecond=0)
    cache_dir = root / config["cache_dir"]
    venues = load_json(root / config["venues_file"])

    today = now.astimezone(tz).date()
    cached = read_cache(cache_dir, tz)
    try:
        seasons, stale = load_seasons(config, cached, today, tz)
    except SiteUnreachable as exc:
        # Not a breakage: nothing is written, and the next run tries again.
        print(f"warning: the league feed is unreachable, so nothing was updated: {exc}", file=sys.stderr)
        return UNREACHABLE_EXIT
    except (urllib.error.URLError, FeedError) as exc:
        print(f"error: failed to read the league feed: {exc}", file=sys.stderr)
        return 1

    unknown = sorted({g.park for s in seasons for g in s.games if g.park and g.park not in venues})
    for park in unknown:
        print(f"warning: no address for {park!r}; add it to {config['venues_file']}", file=sys.stderr)

    state_path = root / config["state_file"]
    calendar, new_state = build(config, seasons, venues, load_json(state_path), now)

    # An empty feed would delete every event from every subscriber's calendar, so treat it as an
    # error rather than publishing it.
    if not new_state:
        print(f"error: found no games for {config['team']!r}; refusing to publish an empty calendar", file=sys.stderr)
        return 1

    if args.dry_run:
        sys.stdout.write(calendar)
        return 0

    for season in seasons:
        write_json(cache_dir / f"{season.id}.json", season_to_json(season))
    for season_id in stale:
        (cache_dir / f"{season_id}.json").unlink()
    write_json(state_path, new_state)
    output = root / config["output"]
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(calendar.encode("utf-8"))  # bytes, so CRLF line endings survive on every platform
    print(f"wrote {output.relative_to(root)} with {len(new_state)} events from {len(seasons)} season(s): "
          + ", ".join(s.name for s in seasons))
    return 0


if __name__ == "__main__":
    sys.exit(main())
