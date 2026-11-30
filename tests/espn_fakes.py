"""Test doubles for the women's source. The JSON fixtures are hand-trimmed copies of REAL ESPN
responses fetched on 2026-11-30 (see docs/womens-basketball/plan.yaml):

* `espn_scoreboard_days.json`: {"YYYYMMDD": scoreboard response}. Each day keeps the real
  events that involve a handful of seed teams (South Carolina, UConn, Princeton, Hawai'i,
  New Haven; plus Navy, Lehigh and Saint Francis for 2025-26) and a few picked for their
  shape (a cancelled game, a postponed one, a forfeit, a bracket placeholder, a game whose
  UTC date is the day after its US/Eastern date, a conference tournament day, NCAA games).
  Event fields the adapter does not read are dropped; ids, dates, scores, statuses and team
  objects are untouched. `leagues[0].calendar` is cut to the days the fixture holds.
* `espn_teams.json`: the real `/teams?groups=50` list (season 2027) cut to the Division I teams
  that appear in the 2026-27 fixture events, logos cut to the `default` and `dark` entries.
* `espn_conferences.json`: the real `/scoreboard/conferences?groups=50` list (names only).
* `espn_d1_locations_2027.json`: {team id: location} of all 363 teams of the real list.
"""
from __future__ import annotations

import copy
from datetime import date

from ingest.espn import CONFERENCES_PATH, SCOREBOARD_PATH, TEAMS_PATH, EspnSource
from ingest.weeks import season_for_date
from tests.fakes import load


class FakeEspn:
    """Stands in for `EspnClient`: serves the fixture days, the team list and the conference
    list, and counts calls. A day the fixture does not hold answers like the real feed does for
    a day without games: the season envelope and no events (that envelope is SYNTHETIC, built
    from the fixture's calendar of the season the day falls in)."""

    def __init__(self, days: dict | None = None, teams: dict | None = None, conferences: dict | None = None):
        self.days = copy.deepcopy(load("espn_scoreboard_days.json") if days is None else days)
        self.teams = copy.deepcopy(load("espn_teams.json") if teams is None else teams)
        self.conferences = copy.deepcopy(load("espn_conferences.json") if conferences is None else conferences)
        self.calls = 0
        self.quota_remaining = None
        self.requests: list[tuple[str, dict]] = []

    def _empty_day(self, day: str) -> dict:
        season = season_for_date(date(int(day[:4]), int(day[4:6]), int(day[6:])))
        for payload in self.days.values():
            league = payload["leagues"][0]
            if league["season"]["year"] == season:
                return {"leagues": [copy.deepcopy(league)], "events": []}
        return {"leagues": [{"season": {"year": season}, "calendar": []}], "events": []}

    def get(self, path, params=None):
        self.calls += 1
        self.requests.append((path, dict(params or {})))
        if path == TEAMS_PATH:
            return copy.deepcopy(self.teams)
        if path == CONFERENCES_PATH:
            return copy.deepcopy(self.conferences)
        assert path == SCOREBOARD_PATH, path
        assert params["groups"] == 50 and params["limit"] == 500, params
        day = params["dates"]
        return copy.deepcopy(self.days[day]) if day in self.days else self._empty_day(day)

    def days_requested(self) -> list[str]:
        return [p["dates"] for path, p in self.requests if path == SCOREBOARD_PATH]

    def event(self, event_id: str) -> dict:
        """The (mutable) fixture event with this id."""
        return next(e for p in self.days.values() for e in p["events"] if e["id"] == event_id)


def espn_source(fake: FakeEspn | None = None) -> EspnSource:
    return EspnSource(fake or FakeEspn())
