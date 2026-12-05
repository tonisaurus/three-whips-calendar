# Three Whips FC Soccer Calendar

A subscribable calendar of Three Whips FC's games in the San Carlos Parks and Recreation adult soccer
league (Coed 35+), generated from the league's [TeamSideline](https://teamsideline.com/sites/sancarlosca/schedules)
calendar feed and hosted on GitHub Pages.

**Subscribe:** https://tonisaurus.github.io/three-whips-calendar/

## What the calendar shows

| Game | Event title |
|---|---|
| Our games | `Three Whips FC vs Ker Pow!! FC` |
| Playoff slots before the bracket is set | `Playoffs: 1st vs 4th`, `Playoffs: G1 Winner vs G2 Winner` (one event per slot; slots Three Whips FC does not play in disappear once the matchups are announced, and unassigned slots disappear once they have passed) |
| Our playoff games | `Playoffs: Three Whips FC vs Aftershocks` |

The home team is always listed first. Each event's location is the park's address from
[`venues.json`](venues.json), and the description names the field (`Field: Highlands South`) and links to the
league's schedule page. Games are as long as the league's feed says (an hour).

There are no scores or standings. The league's schedule pages have them, but TeamSideline puts those pages
behind a Cloudflare bot check that scripts cannot pass. The calendar feed is not behind it.

## How it works

- [`build_calendar.py`](build_calendar.py) reads the division's iCalendar feed: the "All Teams" link in the
  Subscribe dialog on the league's schedule page. The All Teams feed is used rather than the team's own
  because only it has the playoff slots before the matchups are set. Python 3.9+, no dependencies.
- The feed is read strictly, and a run fails instead of publishing a wrong calendar when something does not add
  up: a response that is not a calendar (such as the bot check page), an event without an ID, a title that is
  not `Home vs. Away`, or a time in a form the script does not know. A season whose feed has no games for
  `team` fails too, and the error lists the teams the feed does have.
- Playoff slots are recognised by their placeholder names (`1st`, `G1 Winner`, `TBD` and similar; see
  `PLACEHOLDER`). The feed has no other notion of playoffs, so the season cache remembers which games were
  slots, and a slot keeps its `Playoffs:` label once the teams are set. A slot named in a form the pattern
  does not know is left out rather than shown wrongly.
- Each event's `UID` is built from the feed's event ID, which stays the same when a game is rescheduled, so
  a time change updates the existing calendar entry instead of creating a new one.
- The newest season in `config.json` is fetched every run. Older ones are fetched until 14 days after their
  last game, then served from [`seasons/`](seasons/). Removing a season from `config.json` drops it from the
  calendar and deletes its cache file (git history still has it).
- [`state.json`](state.json) remembers a content hash per event so `SEQUENCE` and `LAST-MODIFIED` only
  change when an event actually changes. That also means a run only commits when there is news.
- [`.github/workflows/update-calendar.yml`](.github/workflows/update-calendar.yml) runs the script twice a
  day (14:23 and 20:23 UTC; off the hour because GitHub drops :00 schedules under load), and on any change
  to the config, venues or script, then commits the result. GitHub Pages serves the `docs/` folder.
- A request that times out, hits a network error or gets a 5xx error is retried after 30 seconds, then 1, 2
  and 4 minutes. If the feed still has not answered, the run writes nothing and ends without an alert; the
  next run tries again, and subscribers keep the last good calendar meanwhile. A run that would publish an
  empty calendar fails without writing anything, and that one does alert.

## Alerting

- A failed run opens a GitHub issue labelled `calendar-alert` (or comments on the open one) with a link to
  the run log, and the next successful run closes it. A run that only could not reach the feed is not a
  failure: it neither opens nor closes the issue.
- Each run pings a [healthchecks.io](https://healthchecks.io) check stored in the `HEALTHCHECK_URL`
  repository secret: success pings `$URL`, failure pings `$URL/fail`, and a run that could not reach the feed
  only adds a note to the check's log (`$URL/log`). If no success ping arrives for a day, healthchecks.io
  emails the owner. This also catches GitHub silently disabling the schedule, which it does after 60 days
  without commits; re-enable it from the Actions tab if that happens.

## Next season

Unlike the league sites behind the other calendars, this one cannot be searched for new seasons (the
schedule listing is behind the bot check), so each new season is one edit to `config.json`:

1. Open the new season's schedule page for the division (from
   [Game Schedules](https://teamsideline.com/sites/sancarlosca/schedules)), click **Subscribe** and copy the
   **All Teams** link.
2. Add a season to the end of `seasons` in `config.json`, with a new `id` (it names the cache file and is part
   of every event's UID, so never reuse or rename one), the link as `feed`, and the page's address as
   `schedule_page`.
3. If the team's name changed, update `team`. If games move to a park not in `venues.json`, add its address
   there (the run log warns about parks without one).

Pushing the change runs the update.

## Running locally

```bash
python3 build_calendar.py --dry-run   # print the calendar
python3 build_calendar.py             # write docs/three-whips.ics, state.json and seasons/
python3 -m unittest discover -s tests # run the tests
```

The test fixture [`tests/fixtures/coed35_2026.ics`](tests/fixtures/coed35_2026.ics) is the division's real
All Teams feed as downloaded on 2026-12-05.
