"""Women's Division I basketball from ESPN's public scoreboard feed, mapped to the shapes the
men's source (CollegeBasketballData) returns, so that `ingest.derive`, the gates and guards in
`ingest.run`, the overrides and the model need no league-specific logic.

The feed (undocumented; probed 2026-11-30, see docs/womens-basketball/plan.yaml), all under
`/apis/site/v2/sports/basketball/womens-college-basketball`:

* `/scoreboard?dates=YYYYMMDD&groups=50&limit=500`: the Division I games of ONE calendar day
  (date ranges return 400). `leagues[0].season.year` is the season (2027 = 2026-27) and
  `leagues[0].calendar` lists the days of that season that have games. A day is, with rare
  exceptions around midnight, the US/Eastern date; the stored `game_date` never relies on that,
  it is computed from the event's own UTC timestamp like the men's.
* `/teams?groups=50&limit=1000`: the CURRENT Division I teams (the endpoint ignores a season).
* `/scoreboard/conferences?groups=50`: conference ids and labels.

`EspnSource` is what `ingest.run` talks to (it offers `fetch_teams`, `fetch_season_games` and
`fetch_week_games`, and the counters of the HTTP client underneath). Rules:

* Division I set of a season. In the season the feed calls current, it is the `/teams` list
  (names from `location`, logos from `logos[]` rel `default` / `dark`). For an earlier season
  `/teams` cannot say (Saint Francis (PA) left after 2025-26), so the set is the teams that carry
  a `conferenceId` in that season's events: ESPN gives a conference to Division I teams only
  (363 = 363 teams in both 2025-26 and 2026-27, checked against `/teams` for 2026-27 with no
  difference). A current-season disagreement between the two is reported as a warning.
* Conference of a team: the `conferenceId` its events carry for that season (it is per season:
  Boise State is Mountain West in 2025-26 and Pac-12 in 2026-27), labelled by
  `/scoreboard/conferences` and renamed to the men's label where the same conference is spelled
  differently (`CONFERENCE_LABELS`). A Division I team without one, or with two, is an error.
* Games: one request per day. A full season asks for every calendar day (about 125-150
  requests); a week asks for every date from `lookback_days` before its Monday through its Sunday
  whether or not the calendar lists it.
* Status: FINAL -> final, SCHEDULED -> scheduled, CANCELED -> cancelled, POSTPONED -> postponed,
  the in-play states -> in_progress. A FORFEIT (one in 2025-26, scored 2-0) is stored as
  `cancelled`: no margin was played, so it is neither rated nor in the record. Anything else is
  passed through and counted by `derive_game` as `unknown_status`, as for the men's source.
* Season type 2 is `regular` (conference tournaments included, as in the men's source), 3 is
  `postseason` (NCAA, WBIT, WNIT: never rated), 1 is `preseason`.
* Bracket placeholders (team id <= 0, "TBD") are not games yet: skipped and counted.
* `periods` is the number of periods played: 4 quarters in regulation (the men's 2 halves).

Shape validation is strict: a response or an event that lacks a field this module depends on
raises `EspnSchemaError`, which fails the whole ingest before anything is written (the feed has
no contract, so a silent schema change must never turn into partial data).
"""
from __future__ import annotations

import logging
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from ingest.espn_http import EspnClient, EspnError
from ingest.teams import SOURCE_LOGO, SOURCE_LOGO_DARK
from ingest.weeks import SeasonRow, week_bounds

log = logging.getLogger(__name__)

SPORT_PATH = "/apis/site/v2/sports/basketball/womens-college-basketball"
SCOREBOARD_PATH = f"{SPORT_PATH}/scoreboard"
TEAMS_PATH = f"{SPORT_PATH}/teams"
CONFERENCES_PATH = f"{SPORT_PATH}/scoreboard/conferences"
D1_GROUP = 50
DAY_LIMIT = 500  # events per day; the busiest day of 2025-26 had 190
TEAMS_LIMIT = 1000
CALENDAR_ZONE = ZoneInfo("America/Los_Angeles")  # calendar entries are midnight Pacific, e.g. 2026-11-02T08:00Z
# The weekly path re-fetches this many days before the week's Monday for late score corrections
# (and because a late Sunday-night game can be listed under the previous day).
WEEKLY_LOOKBACK_DAYS = 3

# ESPN label -> the men's source's label for the same conference (the labels are shown on the
# site next to the men's). Every other label is identical in both sources.
CONFERENCE_LABELS = {"A10": "A-10", "Atlantic Sun": "ASUN"}

STATUS_MAP = {
    "STATUS_FINAL": "final",
    "STATUS_SCHEDULED": "scheduled",
    "STATUS_CANCELED": "cancelled",
    "STATUS_POSTPONED": "postponed",
    "STATUS_FORFEIT": "cancelled",  # no margin was played: not rated, not in the record
    "STATUS_IN_PROGRESS": "in_progress",
    "STATUS_HALFTIME": "in_progress",
    "STATUS_END_PERIOD": "in_progress",
    "STATUS_DELAYED": "in_progress",
}
SEASON_TYPE_MAP = {1: "preseason", 2: "regular", 3: "postseason"}
POSTSEASON_TOURNAMENTS = (("NCAA", "NCAA"), ("WBIT", "WBIT"), ("Women's NIT", "NIT"), ("WNIT", "NIT"))


_TEAM_WARNING = "teams:"  # prefix of the warnings fetch_teams records


class EspnSchemaError(EspnError):
    """A response does not have the shape this adapter depends on. Nothing is ingested."""


def _need(obj: Any, key: str, kind: type | tuple[type, ...], where: str) -> Any:
    """`obj[key]`, which must exist and be of `kind` (bool is never accepted as an int)."""
    if not isinstance(obj, dict):
        raise EspnSchemaError(f"{where}: expected an object, got {type(obj).__name__}")
    value = obj.get(key)
    if value is None or not isinstance(value, kind) or (isinstance(value, bool) and kind is not bool):
        raise EspnSchemaError(f"{where}: field {key!r} is missing or not {getattr(kind, '__name__', kind)} (got {value!r})")
    return value


def _int_id(value: Any, where: str) -> int:
    """ESPN ids are integers sent as strings ("2579"; placeholders are "-1")."""
    try:
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            raise ValueError
        return int(value)
    except ValueError:
        raise EspnSchemaError(f"{where}: id {value!r} is not an integer") from None


def _utc_iso(text: str, where: str) -> str:
    """ESPN's `2026-11-28T19:30Z` as the men's source writes it: `2026-11-28T19:30:00.000Z`."""
    try:
        moment = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        raise EspnSchemaError(f"{where}: date {text!r} is not an ISO 8601 timestamp") from None
    if moment.tzinfo is None:
        raise EspnSchemaError(f"{where}: date {text!r} has no UTC offset")
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def parse_scoreboard(payload: Any, day: date | None = None) -> tuple[int, list[date], list[dict]]:
    """(season year, calendar days, events) of one scoreboard response, shape-checked."""
    where = f"scoreboard {day}" if day else "scoreboard"
    leagues = _need(payload, "leagues", list, where)
    if not leagues:
        raise EspnSchemaError(f"{where}: 'leagues' is empty")
    season = _need(_need(leagues[0], "season", dict, where), "year", int, f"{where} leagues[0].season")
    calendar = []
    for entry in _need(leagues[0], "calendar", list, f"{where} leagues[0]"):
        if not isinstance(entry, str):
            raise EspnSchemaError(f"{where}: calendar entry {entry!r} is not a day (the calendar must list days)")
        try:
            calendar.append(datetime.fromisoformat(entry).astimezone(CALENDAR_ZONE).date())
        except ValueError:
            raise EspnSchemaError(f"{where}: calendar entry {entry!r} is not a timestamp") from None
    events = _need(payload, "events", list, where)
    if len(events) >= DAY_LIMIT:
        raise EspnSchemaError(f"{where}: {len(events)} events, the request limit ({DAY_LIMIT}): the day may be truncated")
    return season, sorted(set(calendar)), events


def _tournament(season_type: str, headline: str | None) -> str | None:
    if season_type != "postseason" or not headline:
        return None
    return next((label for prefix, label in POSTSEASON_TOURNAMENTS if headline.startswith(prefix)), None)


def _score(competitor: dict, where: str) -> int | None:
    """The score as an int; None when absent or not a whole number (a final then has no result)."""
    raw = competitor.get("score")
    if raw is None or raw == "":
        return None
    if isinstance(raw, str) and raw.isdigit():
        return int(raw)
    raise EspnSchemaError(f"{where}: score {raw!r} is not a whole number")


def event_teams(event: Any) -> list[dict]:
    """The two competitors' `team` objects of an event (shape-checked), home first."""
    where = f"event {event.get('id') if isinstance(event, dict) else event!r}"
    competitions = _need(event, "competitions", list, where)
    if len(competitions) != 1:
        raise EspnSchemaError(f"{where}: {len(competitions)} competitions, expected 1")
    competitors = _need(competitions[0], "competitors", list, where)
    sides = {_need(c, "homeAway", str, where): c for c in competitors}
    if len(competitors) != 2 or set(sides) != {"home", "away"}:
        raise EspnSchemaError(f"{where}: expected one home and one away competitor, got {sorted(sides)}")
    return [_need(sides[s], "team", dict, f"{where} {s}") for s in ("home", "away")]


def map_event(event: Any, conferences: dict[int, str]) -> dict[str, Any] | None:
    """One ESPN event as a row of the men's source (`/games`), or None for a bracket placeholder
    (a team id <= 0). `conferences` maps conference id -> label. Raises `EspnSchemaError`."""
    event_id = _int_id(_need(event, "id", str, "event"), "event")
    where = f"event {event_id}"
    home_team, away_team = event_teams(event)
    competition = event["competitions"][0]
    sides = {c["homeAway"]: c for c in competition["competitors"]}
    ids = {s: _int_id(_need(t, "id", str, f"{where} {s} team"), f"{where} {s} team") for s, t in (("home", home_team), ("away", away_team))}
    start = _utc_iso(_need(event, "date", str, where), where)
    season_type = _need(_need(event, "season", dict, where), "type", int, f"{where} season")
    game_type = _need(_need(competition, "type", dict, where), "abbreviation", str, f"{where} type")
    neutral = _need(competition, "neutralSite", bool, where)
    conference_game = _need(competition, "conferenceCompetition", bool, where)
    status = _need(_need(_need(competition, "status", dict, where), "type", dict, f"{where} status"), "name", str, f"{where} status.type")
    if min(ids.values()) <= 0:
        return None  # "TBD" slots of a bracket that is not drawn yet
    if ids["home"] == ids["away"]:
        raise EspnSchemaError(f"{where}: home and away are the same team {ids['home']}")

    row: dict[str, Any] = {
        "id": event_id,
        "sourceId": str(event_id),
        "season": _need(event["season"], "year", int, f"{where} season"),
        "seasonType": SEASON_TYPE_MAP.get(season_type, f"espn_type_{season_type}"),
        "startDate": start,
        "neutralSite": neutral,
        "conferenceGame": conference_game,
        "gameType": game_type,
        "status": STATUS_MAP.get(status, status),
    }
    notes = competition.get("notes") or []
    headline = notes[0].get("headline") if isinstance(notes, list) and notes and isinstance(notes[0], dict) else None
    row["gameNotes"] = headline or None
    row["tournament"] = _tournament(row["seasonType"], headline)
    for side, team in (("home", home_team), ("away", away_team)):
        conference_id = team.get("conferenceId")
        conference_id = None if conference_id is None else _int_id(conference_id, f"{where} {side} conferenceId")
        if conference_id is not None and conference_id not in conferences:
            raise EspnSchemaError(f"{where}: {side} team {ids[side]} has conference id {conference_id}, which the conference list does not name")
        linescores = sides[side].get("linescores")
        row[f"{side}TeamId"] = ids[side]
        row[f"{side}Team"] = _need(team, "location", str, f"{where} {side} team")
        row[f"{side}ConferenceId"] = conference_id
        row[f"{side}Conference"] = None if conference_id is None else conferences[conference_id]
        row[f"{side}Points"] = _score(sides[side], f"{where} {side}") if row["status"] == "final" else None
        row[f"{side}PeriodPoints"] = [x.get("value") for x in linescores if isinstance(x, dict)] if isinstance(linescores, list) and linescores else None
    return row


def conference_labels(payload: Any) -> dict[int, str]:
    """{conference id: label} from `/scoreboard/conferences`, in the men's spelling. The
    "Division I" group itself (id 50) is not a conference and is left out."""
    labels: dict[int, str] = {}
    for entry in _need(payload, "conferences", list, "conferences"):
        group = _int_id(_need(entry, "groupId", str, "conferences"), "conferences")
        short = _need(entry, "shortName", str, f"conference {group}").strip()
        if group == D1_GROUP:
            continue
        if not short:
            raise EspnSchemaError(f"conference {group} has an empty shortName")
        labels[group] = CONFERENCE_LABELS.get(short, short)
    if not labels:
        raise EspnSchemaError("the conference list is empty")
    return labels


def _logo(team: dict, rel: str) -> str | None:
    for logo in team.get("logos") or []:
        if isinstance(logo, dict) and rel in (logo.get("rel") or []) and logo.get("href"):
            return logo["href"]
    return None


def listed_teams(payload: Any) -> tuple[int, dict[int, dict]]:
    """(the season year the list is for, {team id: team object}) from `/teams?groups=50`."""
    sports = _need(payload, "sports", list, "teams")
    leagues = _need(sports[0] if sports else None, "leagues", list, "teams sports[0]")
    league = leagues[0] if leagues else None
    year = _need(league, "year", int, "teams league")
    teams: dict[int, dict] = {}
    for entry in _need(league, "teams", list, "teams league"):
        team = _need(entry, "team", dict, "teams entry")
        team_id = _int_id(_need(team, "id", str, "teams entry"), "teams entry")
        _need(team, "location", str, f"team {team_id}")
        teams[team_id] = team
    if not teams:
        raise EspnSchemaError("the team list is empty")
    return year, teams


def _team_row(team_id: int, team: dict, conference_id: int, conference: str) -> dict[str, Any]:
    """One team in the men's source's `/teams` shape, with ready-made logo URLs."""
    return {
        "id": team_id,
        "sourceId": str(team_id),
        "school": team["location"],
        "abbreviation": team.get("abbreviation"),
        "conferenceId": conference_id,
        "conference": conference,
        "primaryColor": team.get("color"),
        "secondaryColor": team.get("alternateColor"),
        SOURCE_LOGO: _logo(team, "default") or team.get("logo"),
        SOURCE_LOGO_DARK: _logo(team, "dark") or team.get("logoDark"),
    }


class EspnSource:
    """The women's source for `ingest.run`. Wraps an HTTP client with `get(path, params)`
    (`EspnClient`, or a caching wrapper around it); responses are remembered per instance, so a
    day is requested once however many times it is needed."""

    league = "women"

    def __init__(self, client: Any = None):
        self.client = client if client is not None else EspnClient()
        self.warnings: list[str] = []
        self.placeholder_events = 0
        self._days: dict[date, tuple[int, list[date], list[dict]]] = {}
        self._conferences: dict[int, str] | None = None
        self._listed: tuple[int, dict[int, dict]] | None = None
        self._season_events: dict[int, list[dict]] = {}

    # -- what ingest.run reads from any source client -----------------------------------------

    @property
    def calls(self) -> int:
        return self.client.calls

    @property
    def quota_remaining(self) -> int | None:
        return getattr(self.client, "quota_remaining", None)

    quota_floor = 0
    quota_header_missing = False

    # -- requests -----------------------------------------------------------------------------

    def _day(self, day: date) -> tuple[int, list[date], list[dict]]:
        if day not in self._days:
            payload = self.client.get(SCOREBOARD_PATH, {"dates": day.strftime("%Y%m%d"), "groups": D1_GROUP, "limit": DAY_LIMIT})
            self._days[day] = parse_scoreboard(payload, day)
        return self._days[day]

    def conferences(self) -> dict[int, str]:
        if self._conferences is None:
            self._conferences = conference_labels(self.client.get(CONFERENCES_PATH, {"groups": D1_GROUP}))
        return self._conferences

    def season_days(self, season: int) -> list[date]:
        """The days of `season` that have games, from the calendar of a mid-January scoreboard."""
        year, calendar, _ = self._day(date(season, 1, 15))
        if year != season:
            raise EspnSchemaError(f"asked for season {season} but the scoreboard of {season}-01-15 is for season {year}")
        if not calendar:
            raise EspnSchemaError(f"season {season}: the calendar is empty")
        first, last = date(season - 1, 7, 1), date(season, 6, 30)
        if calendar[0] < first or calendar[-1] > last:
            raise EspnSchemaError(f"season {season}: calendar {calendar[0]}..{calendar[-1]} is outside {first}..{last}")
        return calendar

    def _events(self, days: list[date], season: int) -> list[dict]:
        """The raw events of `days` that belong to `season`, one per id (a later day wins)."""
        events: dict[Any, dict] = {}
        other = 0
        for day in days:
            for event in self._day(day)[2]:
                year = _need(_need(event, "season", dict, f"event on {day}"), "year", int, f"event on {day}")
                if year != season:
                    other += 1
                    continue
                events[_need(event, "id", str, f"event on {day}")] = event
        if other:
            log.info("ignored %d events of another season in the days fetched for season %d", other, season)
        return list(events.values())

    def _map(self, events: list[dict]) -> list[dict]:
        conferences = self.conferences()
        rows = []
        placeholders = 0
        for event in events:
            row = map_event(event, conferences)
            if row is None:
                placeholders += 1
            else:
                rows.append(row)
        self.placeholder_events = placeholders  # of the latest fetch, not a running total
        return rows

    def _season(self, season: int) -> list[dict]:
        if season not in self._season_events:
            self._season_events[season] = self._events(self.season_days(season), season)
        return self._season_events[season]

    # -- the interface ingest.run uses --------------------------------------------------------

    def fetch_season_games(self, season: int) -> list[dict[str, Any]]:
        """Every game of the season in the men's source's shape (one request per calendar day)."""
        return self._map(self._season(season))

    def fetch_week_games(self, season_row: SeasonRow, week: int, lookback_days: int = WEEKLY_LOOKBACK_DAYS) -> list[dict[str, Any]]:
        """The games of every date from `lookback_days` before the week's Monday through its
        Sunday (one request per date, calendar or not)."""
        monday, sunday = week_bounds(season_row, week)
        start = monday - timedelta(days=max(1, lookback_days))
        days = [start + timedelta(days=i) for i in range((sunday - start).days + 1)]
        return self._map(self._events(days, season_row.season))

    def fetch_teams(self, season: int) -> list[dict[str, Any]]:
        """The season's Division I teams in the men's source's shape (see the module docstring
        for how the set and the conferences are decided). Needs the season's events, so it costs
        the full-season day requests unless they were already fetched by this instance."""
        if self._listed is None:
            self._listed = listed_teams(self.client.get(TEAMS_PATH, {"groups": D1_GROUP, "limit": TEAMS_LIMIT}))
        list_year, listed = self._listed
        conferences = self.conferences()
        self.warnings = [w for w in self.warnings if not w.startswith(_TEAM_WARNING)]  # a second pass must not repeat them
        seen: dict[int, dict] = {}
        by_team: dict[int, Counter] = defaultdict(Counter)
        for event in self._season(season):
            for team in event_teams(event):
                team_id = _int_id(team.get("id"), "event team")
                if team_id <= 0:
                    continue
                seen[team_id] = team
                if team.get("conferenceId") is not None:
                    by_team[team_id][_int_id(team["conferenceId"], f"team {team_id} conferenceId")] += 1
        in_conference = set(by_team)
        if list_year == season:
            d1 = set(listed)
            if extra := sorted(in_conference - d1):
                self.warnings.append(
                    f"{_TEAM_WARNING} season {season}: {len(extra)} team(s) have a conference in the games but are not in ESPN's Division I "
                    f"team list, so they are treated as non-D-I: {[(i, seen[i].get('location')) for i in extra[:10]]}"
                )
        else:
            d1 = in_conference
            self.warnings.append(
                f"{_TEAM_WARNING} ESPN's team list is for season {list_year}, not {season}: season {season}'s Division I set is the "
                f"{len(d1)} teams that have a conference in its games"
            )
        rows = []
        for team_id in sorted(d1):
            team = listed.get(team_id) if list_year == season else None
            team = team or seen.get(team_id) or listed.get(team_id)
            groups = by_team.get(team_id)
            if not groups:
                raise EspnSchemaError(
                    f"season {season}: Division I team {team_id} ({(team or {}).get('location')}) has no conference in any "
                    f"game of the season, so it cannot be stored"
                )
            if len(groups) > 1:
                raise EspnSchemaError(f"season {season}: team {team_id} ({team.get('location')}) has several conferences in its games: {dict(groups)}")
            conference_id = next(iter(groups))
            if conference_id not in conferences:
                raise EspnSchemaError(f"season {season}: team {team_id} has conference id {conference_id}, which the conference list does not name")
            rows.append(_team_row(team_id, team, conference_id, conferences[conference_id]))
        return rows
