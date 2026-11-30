"""The women's adapter: ESPN responses -> the men's source's row shapes -> the same stored rows."""
import copy
from collections import Counter
from datetime import date, datetime, timezone

import pytest

from database.league import league_store
from ingest import espn, run as ingest_run, weeks as weeks_module
from ingest.derive import derive_game
from ingest.espn import (
    CONFERENCE_LABELS, EspnSchemaError, EspnSource, conference_labels, listed_teams, map_event, parse_scoreboard,
)
from ingest.espn_http import EspnError
from ingest.rules import is_rated_played
from ingest.run import ingest_season, ingest_week
from ingest.teams import team_row
from ingest.weeks import SeasonRow
from tests.espn_fakes import FakeEspn, espn_source
from tests.fakes import load

CONFERENCES = conference_labels(load("espn_conferences.json"))
MENS_GAME_KEYS = set(load("cbbd_games_2027.json")[0])
SELECTION_2027 = date(2027, 3, 14)
ROW_2027 = SeasonRow(2027, date(2026, 11, 2), SELECTION_2027)

# Real events of the fixture, by what they show.
FINAL_HOME = "401918852"          # South Carolina 119, Tennessee State 38 (2026-11-28, home, event game)
CANCELLED = "401927045"           # Florida Tech at North Florida, cancelled; Florida Tech is not Division I
POSTPONED = "401917703"           # Long Beach State at Portland, postponed
FORFEIT = "401823071"             # Navy "wins due to Lehigh forfeit", scored 2-0 (2025-26)
PLACEHOLDER = "401930982"         # Big 5 Classic - Championship, TBD at TBD
UTC_EDGE = "401927106"            # Utah State at USC, 2026-11-09T01:00Z = Sunday 2026-11-08 in US/Eastern
SCHEDULED = "401913838"           # Princeton at Rice, 2026-12-05


@pytest.fixture(autouse=True)
def small_opening_day(monkeypatch):
    original = weeks_module.compute_anchor_monday
    monkeypatch.setattr(ingest_run, "compute_anchor_monday", lambda dates: original(dates, min_games=3))


@pytest.fixture
def women(store):
    return league_store(store, "women")


def event(event_id):
    return copy.deepcopy(FakeEspn().event(event_id))


def derived(raw, d1_ids, season=2027, selection=SELECTION_2027, row=ROW_2027):
    return derive_game(raw, season=season, d1_ids=d1_ids, selection_sunday=selection,
                       week_of=lambda d: weeks_module.week_for_date(row, d))


def events_where(predicate):
    return [e for p in load("espn_scoreboard_days.json").values() for e in p["events"] if predicate(e)]


# -- conferences and teams ----------------------------------------------------------------------

def test_conference_labels_use_the_mens_spelling_where_espn_differs():
    assert CONFERENCE_LABELS == {"A10": "A-10", "Atlantic Sun": "ASUN"}
    assert CONFERENCES[3] == "A-10" and CONFERENCES[46] == "ASUN"
    assert 50 not in CONFERENCES and len(CONFERENCES) == 32  # "Division I" itself is not a conference
    # Every other label is one the men's rankings already show (men's 2026-27 labels, from the published files).
    mens = {"A-10", "ACC", "ASUN", "Am. East", "American", "Big 12", "Big East", "Big Sky", "Big South", "Big Ten",
            "Big West", "CAA", "CUSA", "Horizon", "Ivy", "MAC", "MEAC", "MVC", "Metro", "Mountain West", "NEC", "OVC",
            "Pac-12", "Patriot", "SEC", "SWAC", "SoCon", "Southland", "Summit", "Sun Belt", "UAC", "WCC"}
    assert set(CONFERENCES.values()) == mens


@pytest.mark.parametrize("payload", [
    {}, {"conferences": []}, {"conferences": [{"groupId": "3"}]}, {"conferences": [{"groupId": "x", "shortName": "A10"}]},
    {"conferences": [{"groupId": "3", "shortName": " "}]}, {"conferences": "none"},
])
def test_a_malformed_conference_list_is_a_schema_error(payload):
    with pytest.raises(EspnSchemaError):
        conference_labels(payload)


def test_listed_teams_reads_the_year_and_the_teams():
    year, teams = listed_teams(load("espn_teams.json"))
    assert year == 2027 and len(teams) == 54 and teams[2579]["location"] == "South Carolina"
    for bad in ({}, {"sports": []}, {"sports": [{"leagues": [{"year": 2027, "teams": []}]}]},
                {"sports": [{"leagues": [{"teams": [{"team": {"id": "1", "location": "A"}}]}]}]},
                {"sports": [{"leagues": [{"year": 2027, "teams": [{"team": {"id": "1"}}]}]}]}):
        with pytest.raises(EspnSchemaError):
            listed_teams(bad)


def test_current_season_teams_come_from_the_list_with_conference_from_the_games():
    fake = FakeEspn()
    source = EspnSource(fake)
    rows = {r["id"]: r for r in source.fetch_teams(2027)}
    assert len(rows) == 54 and source.warnings == []
    assert rows[2579] == {
        "id": 2579, "sourceId": "2579", "school": "South Carolina", "abbreviation": "SC",
        "conferenceId": 23, "conference": "SEC", "primaryColor": "73000a", "secondaryColor": "000000",
        "espnLogo": "https://a.espncdn.com/i/teamlogos/ncaa/500/2579.png",
        "espnLogoDark": "https://a.espncdn.com/i/teamlogos/ncaa/500-dark/2579.png",
    }
    assert rows[62]["school"] == "Hawai'i" and rows[62]["conference"] == "Mountain West"  # Big West the season before
    assert rows[2441]["school"] == "New Haven" and rows[2441]["conference"] == "NEC"
    stored = team_row(rows[2579], 2027)  # the men's mapper, unchanged, makes the stored row
    assert stored["school"] == "South Carolina" and stored["logo"].endswith("/500/2579.png")
    assert stored["logo_dark"].endswith("/500-dark/2579.png") and stored["conference_id"] == 23
    assert isinstance(stored["id"], int)


def test_a_past_seasons_division_one_set_is_the_teams_with_a_conference_in_its_games():
    source = espn_source()
    rows = {r["id"]: r for r in source.fetch_teams(2026)}
    assert rows[2598]["school"] == "Saint Francis" and rows[2598]["conference"] == "NEC"  # left Division I after 2025-26
    assert 2598 not in listed_teams(load("espn_teams.json"))[1]
    assert rows[62]["conference"] == "Big West"  # Hawai'i moved to the Mountain West for 2026-27
    assert all(r["espnLogo"] and r["espnLogoDark"] and r["conference"] for r in rows.values())
    non_d1 = {int(c["team"]["id"]) for e in events_where(lambda e: e["season"]["year"] == 2026)
              for c in e["competitions"][0]["competitors"] if "conferenceId" not in c["team"]}
    assert non_d1 and not non_d1 & set(rows)
    assert len(source.warnings) == 1 and "team list is for season 2027, not 2026" in source.warnings[0]
    source.fetch_teams(2026)
    assert len(source.warnings) == 1  # a second pass (dry run, then apply) does not repeat it


def test_a_listed_team_without_a_conference_in_the_games_is_an_error():
    fake = FakeEspn()
    fake.teams["sports"][0]["leagues"][0]["teams"].append({"team": {"id": "999999", "location": "Nowhere State", "logos": []}})
    with pytest.raises(EspnSchemaError, match=r"team 999999 \(Nowhere State\) has no conference"):
        EspnSource(fake).fetch_teams(2027)


def test_a_team_with_a_conference_that_the_list_lacks_is_reported_and_treated_as_non_d1():
    fake = FakeEspn()
    league = fake.teams["sports"][0]["leagues"][0]
    league["teams"] = [t for t in league["teams"] if t["team"]["id"] != "2441"]  # drop New Haven from the list
    source = EspnSource(fake)
    rows = source.fetch_teams(2027)
    assert 2441 not in {r["id"] for r in rows}
    assert len(source.warnings) == 1 and "(2441, 'New Haven')" in source.warnings[0] and "non-D-I" in source.warnings[0]


def test_a_team_with_two_conferences_in_one_season_is_an_error():
    fake = FakeEspn()
    for e in (e for p in fake.days.values() for e in p["events"] if e["season"]["year"] == 2027):
        for c in e["competitions"][0]["competitors"]:
            if c["team"]["id"] == "2579":
                c["team"]["conferenceId"] = "2"
                with pytest.raises(EspnSchemaError, match="several conferences"):
                    EspnSource(fake).fetch_teams(2027)
                return
    raise AssertionError("fixture has no South Carolina game")


# -- one event -> one row -----------------------------------------------------------------------

def test_a_final_maps_to_the_mens_source_shape_and_then_to_the_same_stored_row():
    raw = map_event(event(FINAL_HOME), CONFERENCES)
    assert set(raw) <= MENS_GAME_KEYS | {"homeConferenceId", "awayConferenceId"}
    assert raw == {
        "id": 401918852, "sourceId": "401918852", "season": 2027, "seasonType": "regular",
        "startDate": "2026-11-28T19:30:00.000Z", "neutralSite": False, "conferenceGame": False, "gameType": "TRNMNT",
        "status": "final", "gameNotes": "PowHER Player Classic", "tournament": None,
        "homeTeamId": 2579, "homeTeam": "South Carolina", "homeConferenceId": 23, "homeConference": "SEC",
        "homePoints": 119, "homePeriodPoints": [33.0, 27.0, 34.0, 25.0],
        "awayTeamId": 2634, "awayTeam": "Tennessee State", "awayConferenceId": 20, "awayConference": "OVC",
        "awayPoints": 38, "awayPeriodPoints": [9.0, 16.0, 9.0, 4.0],
    }
    out = derived(raw, {2579, 2634})
    assert out.anomalies == {} and out.row == {
        "id": 401918852, "source_id": "401918852", "season": 2027, "week": 4, "game_date": "2026-11-28",
        "start_date": "2026-11-28T19:30:00.000Z", "season_type": "regular", "tournament": None, "game_type": "TRNMNT",
        "game_notes": "PowHER Player Classic", "is_rated": 1, "status": "final",
        "home_team_id": 2579, "home_team": "South Carolina", "home_score": 119,
        "away_team_id": 2634, "away_team": "Tennessee State", "away_score": 38,
        "neutral_site": 0, "conference_game": 0, "periods": 4, "margin": 81, "winner_team_id": 2579, "alpha": 0.8,
    }
    assert all(type(out.row[k]) is int for k in ("id", "home_team_id", "away_team_id", "home_score", "away_score"))


def test_the_stored_row_has_exactly_the_mens_columns(store):
    mens = [r["name"] for r in store.query("PRAGMA table_info(games)")]
    out = derived(map_event(event(FINAL_HOME), CONFERENCES), {2579, 2634})
    assert sorted(out.row) == sorted(mens)


def test_a_neutral_site_game_gets_alpha_one():
    neutral = next(e for e in events_where(lambda e: e["competitions"][0]["neutralSite"]
                                           and e["competitions"][0]["status"]["type"]["name"] == "STATUS_FINAL"))
    raw = map_event(neutral, CONFERENCES)
    out = derived(raw, {raw["homeTeamId"], raw["awayTeamId"]}, season=raw["season"])
    assert raw["neutralSite"] is True and out.row["neutral_site"] == 1 and out.row["alpha"] == 1.0


def test_an_away_win_gets_the_road_alpha():
    away_win = next(e for e in events_where(
        lambda e: not e["competitions"][0]["neutralSite"] and e["competitions"][0]["status"]["type"]["name"] == "STATUS_FINAL"
        and next(c for c in e["competitions"][0]["competitors"] if c["homeAway"] == "away")["winner"]))
    raw = map_event(away_win, CONFERENCES)
    out = derived(raw, {raw["homeTeamId"], raw["awayTeamId"]}, season=raw["season"])
    assert out.row["winner_team_id"] == raw["awayTeamId"] and out.row["alpha"] == 1.2
    assert out.row["margin"] == raw["awayPoints"] - raw["homePoints"] > 0


def test_a_cancelled_game_against_a_non_division_one_opponent():
    raw = map_event(event(CANCELLED), CONFERENCES)
    assert raw["status"] == "cancelled" and raw["homePoints"] is None and raw["awayPoints"] is None  # ESPN sends "0"-"0"
    assert raw["awayTeam"] == "Florida Tech" and raw["awayConference"] is None and raw["awayConferenceId"] is None
    out = derived(raw, {raw["homeTeamId"]})  # only North Florida is Division I
    assert out.anomalies == {} and not out.dropped_both_non_d1
    assert out.row["status"] == "cancelled" and out.row["winner_team_id"] is None and out.row["home_score"] is None
    assert not is_rated_played(out.row)


def test_a_played_game_against_a_non_division_one_opponent_is_kept_and_flagged_by_the_teams_table():
    played = next(e for e in events_where(
        lambda e: e["season"]["year"] == 2027 and e["competitions"][0]["status"]["type"]["name"] == "STATUS_FINAL"
        and any("conferenceId" not in c["team"] for c in e["competitions"][0]["competitors"])))
    raw = map_event(played, CONFERENCES)
    d1 = {raw[f"{s}TeamId"] for s in ("home", "away") if raw[f"{s}Conference"] is not None}
    assert len(d1) == 1
    out = derived(raw, d1)
    assert out.anomalies == {} and is_rated_played(out.row)  # in the rows, rated; non-D-I = id not in teams, as men's
    assert derived(raw, set()).dropped_both_non_d1  # and with neither side Division I it is dropped, as men's


def test_postponed_and_scheduled_games_have_no_result():
    for event_id, status in ((POSTPONED, "postponed"), (SCHEDULED, "scheduled")):
        raw = map_event(event(event_id), CONFERENCES)
        out = derived(raw, {raw["homeTeamId"], raw["awayTeamId"]})
        assert raw["status"] == out.row["status"] == status and raw["homePoints"] is None
        assert out.row["winner_team_id"] is None and out.row["margin"] is None and out.row["periods"] is None


def test_a_forfeit_is_stored_as_cancelled_not_as_a_two_nil_result():
    raw = map_event(event(FORFEIT), CONFERENCES)
    assert raw["status"] == "cancelled" and raw["gameNotes"] == "Navy wins due to Lehigh forfeit"
    out = derived(raw, {raw["homeTeamId"], raw["awayTeamId"]}, season=2026, selection=date(2026, 3, 15),
                  row=SeasonRow(2026, date(2025, 11, 3), date(2026, 3, 15)))
    assert out.row["winner_team_id"] is None and out.row["home_score"] is None and not is_rated_played(out.row)


def test_a_bracket_placeholder_is_not_a_game():
    assert map_event(event(PLACEHOLDER), CONFERENCES) is None


def test_the_eastern_date_not_the_utc_date_decides_the_day_and_the_week():
    raw = map_event(event(UTC_EDGE), CONFERENCES)
    assert raw["startDate"] == "2026-11-09T01:00:00.000Z"  # Monday in UTC
    out = derived(raw, {raw["homeTeamId"], raw["awayTeamId"]})
    assert out.row["game_date"] == "2026-11-08" and out.row["week"] == 1  # Sunday of week 1 in US/Eastern, not week 2
    assert out.row["start_date"] == "2026-11-09T01:00:00.000Z"


def test_conference_tournament_games_are_regular_season_and_rated():
    games = events_where(lambda e: e["date"].startswith("2026-03-07") and e["competitions"][0]["type"]["abbreviation"] == "TRNMNT")
    assert games
    for e in games:
        raw = map_event(e, CONFERENCES)
        assert (raw["seasonType"], raw["gameType"], raw["conferenceGame"]) == ("regular", "TRNMNT", True)
        assert raw["homeConference"] == raw["awayConference"] and "Tournament" in raw["gameNotes"] or "Championship" in raw["gameNotes"]
        out = derived(raw, {raw["homeTeamId"], raw["awayTeamId"]}, season=2026, selection=date(2026, 3, 15),
                      row=SeasonRow(2026, date(2025, 11, 3), date(2026, 3, 15)))
        assert out.row["is_rated"] == 1 and out.row["conference_game"] == 1 and is_rated_played(out.row)


def test_ncaa_tournament_games_are_postseason_and_never_rated():
    games = events_where(lambda e: e["season"]["type"] == 3)
    assert games
    for e in games:
        raw = map_event(e, CONFERENCES)
        assert raw["seasonType"] == "postseason" and raw["tournament"] == "NCAA"
        out = derived(raw, {raw["homeTeamId"], raw["awayTeamId"]}, season=2026, selection=date(2026, 3, 15),
                      row=SeasonRow(2026, date(2025, 11, 3), date(2026, 3, 15)))
        assert out.row["is_rated"] == 0 and out.row["season_type"] == "postseason" and out.row["winner_team_id"] is not None


def test_postseason_tournament_labels():
    assert espn._tournament("postseason", "WBIT - 1st Round") == "WBIT"
    assert espn._tournament("postseason", "Women's NIT - Quarterfinal") == "NIT"
    assert espn._tournament("postseason", "NCAA Women's Basketball Championship - Final Four") == "NCAA"
    assert espn._tournament("postseason", None) is None and espn._tournament("regular", "NCAA something") is None


def test_overtime_is_counted_in_periods():
    e = event(FINAL_HOME)
    for c in e["competitions"][0]["competitors"]:
        c["linescores"].append({"value": 8.0, "period": 5})  # SYNTHETIC: one overtime added
    raw = map_event(e, CONFERENCES)
    assert derived(raw, {2579, 2634}).row["periods"] == 5


def test_an_unknown_status_or_season_type_is_passed_on_and_counted_like_the_mens_source():
    e = event(FINAL_HOME)
    e["competitions"][0]["status"]["type"]["name"] = "STATUS_ABANDONED"
    out = derived(map_event(e, CONFERENCES), {2579, 2634})
    assert out.row is None and out.anomalies == {"unknown_status": 1}
    e = event(FINAL_HOME)
    e["season"]["type"] = 4
    out = derived(map_event(e, CONFERENCES), {2579, 2634})
    assert out.row is None and out.anomalies == {"unknown_season_type": 1}


def test_in_play_states_map_to_in_progress():
    for name in ("STATUS_IN_PROGRESS", "STATUS_HALFTIME", "STATUS_END_PERIOD"):
        e = event(FINAL_HOME)
        e["competitions"][0]["status"]["type"]["name"] = name
        raw = map_event(e, CONFERENCES)
        assert raw["status"] == "in_progress" and raw["homePoints"] is None  # a running score is not a result


def test_a_final_without_scores_is_the_same_anomaly_as_in_the_mens_source():
    e = event(FINAL_HOME)
    for c in e["competitions"][0]["competitors"]:
        del c["score"]
    out = derived(map_event(e, CONFERENCES), {2579, 2634})
    assert out.anomalies == {"final_score_missing": 1} and out.row["is_rated"] == 0 and out.row["status"] == "final"


# -- missing or wrong fields fail loudly --------------------------------------------------------

def _drop(path):
    def mutate(e):
        target = e
        for key in path[:-1]:
            target = target[key]
        del target[path[-1]]
    return mutate


def _set(path, value):
    def mutate(e):
        target = e
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
    return mutate


C0 = ("competitions", 0)


@pytest.mark.parametrize("mutate, message", [
    (_drop(("id",)), "'id'"),
    (_set(("id",), "abc"), "not an integer"),
    (_drop(("date",)), "'date'"),
    (_set(("date",), "tomorrow"), "not an ISO 8601"),
    (_set(("date",), "2026-11-28T19:30"), "no UTC offset"),
    (_drop(("season",)), "'season'"),
    (_set(("season", "type"), "2"), "'type'"),
    (_drop(("season", "year")), "'year'"),
    (_set(("competitions",), []), "0 competitions"),
    (_drop((*C0, "type")), "'type'"),
    (_drop((*C0, "type", "abbreviation")), "'abbreviation'"),
    (_drop((*C0, "neutralSite")), "'neutralSite'"),
    (_set((*C0, "neutralSite"), "false"), "'neutralSite'"),
    (_drop((*C0, "conferenceCompetition")), "'conferenceCompetition'"),
    (_drop((*C0, "status")), "'status'"),
    (_drop((*C0, "status", "type", "name")), "'name'"),
    (_drop((*C0, "competitors")), "'competitors'"),
    (_set((*C0, "competitors", 1, "homeAway"), "home"), "one home and one away"),
    (_drop((*C0, "competitors", 0, "homeAway")), "'homeAway'"),
    (_drop((*C0, "competitors", 0, "team")), "'team'"),
    (_drop((*C0, "competitors", 0, "team", "id")), "'id'"),
    (_drop((*C0, "competitors", 0, "team", "location")), "'location'"),
    (_set((*C0, "competitors", 0, "score"), "12.5"), "not a whole number"),
    (_set((*C0, "competitors", 0, "score"), 119), "not a whole number"),
    (_set((*C0, "competitors", 0, "team", "conferenceId"), "9999"), "conference list does not name"),
    (_set((*C0, "competitors", 1, "team", "id"), "2579"), "same team"),
])
def test_an_event_missing_a_field_we_depend_on_is_a_schema_error(mutate, message):
    e = event(FINAL_HOME)
    mutate(e)
    with pytest.raises(EspnSchemaError, match=message):
        map_event(e, CONFERENCES)


def test_schema_errors_are_espn_errors_so_one_except_catches_the_source():
    assert issubclass(EspnSchemaError, EspnError)


@pytest.mark.parametrize("payload", [
    None, [], {}, {"events": []}, {"leagues": [], "events": []}, {"leagues": [{"calendar": []}], "events": []},
    {"leagues": [{"season": {"year": "2027"}, "calendar": []}], "events": []},
    {"leagues": [{"season": {"year": 2027}}], "events": []},
    {"leagues": [{"season": {"year": 2027}, "calendar": []}]},
    {"leagues": [{"season": {"year": 2027}, "calendar": [{"label": "Regular Season", "entries": []}]}], "events": []},
    {"leagues": [{"season": {"year": 2027}, "calendar": ["someday"]}], "events": []},
    {"code": 400, "message": "Failed to get events endpoint."},
])
def test_a_scoreboard_response_of_the_wrong_shape_is_a_schema_error(payload):
    with pytest.raises(EspnSchemaError):
        parse_scoreboard(payload, date(2026, 11, 28))


def test_a_day_at_the_request_limit_is_refused_as_possibly_truncated():
    payload = {"leagues": [{"season": {"year": 2027}, "calendar": []}], "events": [{}] * 500}
    with pytest.raises(EspnSchemaError, match="truncated"):
        parse_scoreboard(payload)


def test_parse_scoreboard_reads_season_calendar_days_and_events():
    payload = load("espn_scoreboard_days.json")["20261128"]
    season, calendar, events = parse_scoreboard(payload, date(2026, 11, 28))
    assert season == 2027 and len(events) == len(payload["events"])
    # Entries are midnight Pacific ("2026-11-02T08:00Z" is 2 November); the fixture's calendar starts there.
    assert payload["leagues"][0]["calendar"][0] == "2026-11-02T08:00Z" and calendar[0] == date(2026, 11, 2)
    assert date(2026, 11, 28) in calendar
    assert calendar == sorted(calendar)


# -- the source: which requests, how many ---------------------------------------------------------

def test_a_full_season_is_one_request_per_calendar_day_plus_teams_and_conferences():
    fake = FakeEspn()
    source = EspnSource(fake)
    teams = source.fetch_teams(2027)
    games = source.fetch_season_games(2027)
    calendar_days = sorted(d for d, p in fake.days.items() if p["leagues"][0]["season"]["year"] == 2027)
    assert sorted(set(fake.days_requested()) - {"20270115"}) == calendar_days
    assert fake.days_requested().count("20270115") == 1  # the request that reads the season's calendar
    assert len(fake.days_requested()) == len(set(fake.days_requested()))  # no day twice
    assert fake.calls == source.calls == len(calendar_days) + 3  # + calendar probe, teams, conferences
    assert len(teams) == 54 and len(games) == 51 and source.placeholder_events == 1
    assert len({g["id"] for g in games}) == len(games) and all(g["season"] == 2027 for g in games)
    before = fake.calls
    source.fetch_season_games(2027)
    source.fetch_teams(2027)
    assert fake.calls == before  # a second pass (dry run, then apply) is answered from memory


def test_a_week_is_one_request_per_date_of_the_window():
    fake = FakeEspn()
    games = EspnSource(fake).fetch_week_games(ROW_2027, 4, 3)  # week 4 is Mon 2026-11-23 .. Sun 2026-11-29
    assert fake.days_requested() == ["20261120", "20261121", "20261122", "20261123", "20261124", "20261125",
                                     "20261126", "20261127", "20261128", "20261129"]
    assert fake.calls == 11  # ten days and the conference list; no team list
    assert {g["startDate"][:10] for g in games} <= {f"2026-11-{d}" for d in range(20, 31)}
    assert 401918852 in {g["id"] for g in games}


def test_the_week_window_always_reaches_at_least_one_day_back():
    fake = FakeEspn()
    EspnSource(fake).fetch_week_games(ROW_2027, 2, 0)
    assert fake.days_requested()[0] == "20261108" and fake.days_requested()[-1] == "20261115"


def test_asking_for_a_season_the_feed_does_not_have_is_an_error():
    fake = FakeEspn()
    with pytest.raises(EspnSchemaError, match="season 2031: the calendar is empty"):
        EspnSource(fake).fetch_season_games(2031)  # the fake answers 2031-01-15 with an empty 2031 envelope
    fake = FakeEspn()
    fake.days["20270115"] = copy.deepcopy(fake.days["20251103"])  # the feed answers with another season
    with pytest.raises(EspnSchemaError, match="is for season 2026"):
        EspnSource(fake).fetch_season_games(2027)


def test_events_of_another_season_in_a_fetched_day_are_ignored():
    fake = FakeEspn()
    stray = copy.deepcopy(fake.days["20251103"]["events"][0])
    fake.days["20261128"]["events"].append(stray)
    games = EspnSource(fake).fetch_season_games(2027)
    assert int(stray["id"]) not in {g["id"] for g in games} and len(games) == 51


# -- through ingest.run into the women's tables ---------------------------------------------------

def test_ingest_season_fills_the_womens_tables_with_the_mens_row_shapes(store, women):
    summary = ingest_season(women, 2027, espn_source())
    assert summary.ok and summary.failures == [] and summary.anomalies == {}
    assert (summary.teams_fetched, summary.games_fetched, summary.dropped_both_non_d1) == (54, 51, 0)
    assert summary.api_calls == 26 and summary.quota_remaining is None
    assert summary.anchor_monday == "2026-11-02" and summary.selection_sunday == "2027-03-14"
    assert summary.rows_written == {"teams": 54, "seasons": 2, "games": 51}  # logical table names in the summary
    assert summary.warnings == ["1 bracket placeholder game(s) (teams to be decided) were skipped"]
    assert store.query("SELECT COUNT(*) AS n FROM wbb_games")[0]["n"] == 51
    assert store.query("SELECT COUNT(*) AS n FROM wbb_teams")[0]["n"] == 54
    for table in ("games", "teams", "seasons", "ratings"):
        assert store.query(f"SELECT COUNT(*) AS n FROM {table}")[0]["n"] == 0  # the men's tables are untouched
    game = store.query("SELECT * FROM wbb_games WHERE id = 401927106")[0]
    assert (game["game_date"], game["week"], game["home_team"], game["home_score"], game["away_score"], game["periods"]) == \
        ("2026-11-08", 1, "USC", 118, 40, 4)
    assert store.query("SELECT typeof(id) AS a, typeof(home_team_id) AS b, typeof(home_score) AS c FROM wbb_games WHERE id = 401927106") == \
        [{"a": "integer", "b": "integer", "c": "integer"}]
    statuses = {r["status"]: r["n"] for r in store.query("SELECT status, COUNT(*) AS n FROM wbb_games GROUP BY status")}
    assert statuses == {"cancelled": 1, "final": 48, "postponed": 1, "scheduled": 1}
    non_d1 = store.query("SELECT COUNT(*) AS n FROM wbb_games g WHERE g.away_team_id NOT IN (SELECT id FROM wbb_teams WHERE season = 2027) "
                         "OR g.home_team_id NOT IN (SELECT id FROM wbb_teams WHERE season = 2027)")[0]["n"]
    assert non_d1 >= 2


def test_a_rerun_writes_nothing_but_the_stamp(women):
    ingest_season(women, 2027, espn_source())
    again = ingest_season(women, 2027, espn_source(), now=lambda: datetime(2030, 1, 1, tzinfo=timezone.utc))
    assert again.ok and again.rows_written == {"teams": 0, "seasons": 1, "games": 0}


def test_the_womens_selection_sundays_and_anchor_follow_the_mens_rule(women):
    assert weeks_module.load_selection_sunday(2026, league="women") == date(2026, 3, 15)
    assert weeks_module.load_selection_sunday(2027, league="women") == date(2027, 3, 14)
    assert not weeks_module.is_provisional(2027, league="women")
    with pytest.raises(weeks_module.SeasonConfigError, match="seasons_women.json"):
        weeks_module.load_selection_sunday(2025, league="women")  # men's has 2025; women's does not
    assert weeks_module.load_selection_sunday(2025) == date(2025, 3, 16)
    summary = ingest_season(women, 2026, espn_source())
    assert summary.ok and summary.anchor_monday == "2025-11-03"  # the Monday on or before the opening day
    row = weeks_module.get_season_row(women, 2026)
    assert row.selection_sunday == date(2026, 3, 15) and weeks_module.last_week(row) == 19


def test_nothing_after_selection_sunday_is_rated(women):
    ingest_season(women, 2026, espn_source())
    late = women.query("SELECT COUNT(*) AS n, SUM(is_rated) AS rated FROM games WHERE game_date > '2026-03-15'")[0]
    assert late["n"] == 2 and late["rated"] == 0
    assert women.query("SELECT COUNT(*) AS n FROM games WHERE game_date <= '2026-03-15' AND is_rated = 0")[0]["n"] == 0


def test_a_schema_error_fails_the_ingest_before_anything_is_written(store, women):
    fake = FakeEspn()
    del fake.event(FINAL_HOME)["competitions"][0]["neutralSite"]
    with pytest.raises(EspnSchemaError, match="event 401918852: field 'neutralSite'"):
        ingest_season(women, 2027, EspnSource(fake))
    for table in ("wbb_games", "wbb_teams", "wbb_seasons"):
        assert store.query(f"SELECT COUNT(*) AS n FROM {table}")[0]["n"] == 0


def test_the_absent_game_gate_and_the_duplicate_guard_work_on_the_womens_tables(women):
    ingest_season(women, 2027, espn_source())
    # A truncated fetch (3 games missing, every team still present elsewhere; allowance 2) fails and writes no game row.
    fake = FakeEspn()
    appearances = Counter(c["team"]["id"] for p in fake.days.values() for e in p["events"] if e["season"]["year"] == 2027
                          for c in e["competitions"][0]["competitors"] if "conferenceId" in c["team"])
    dropped = 0
    for payload in fake.days.values():
        for e in list(payload["events"]):
            ids = [c["team"]["id"] for c in e["competitions"][0]["competitors"] if "conferenceId" in c["team"]]
            if e["season"]["year"] == 2027 and dropped < 3 and len(ids) == 2 and all(appearances[i] > 1 for i in ids):
                payload["events"].remove(e)
                appearances.subtract(ids)
                dropped += 1
    assert dropped == 3
    truncated = ingest_season(women, 2027, EspnSource(fake), max_absent_games=2)
    assert not truncated.ok and "3 of the 51 games stored for season 2027 are absent from the season fetch" in truncated.failures[0]
    assert women.query("SELECT COUNT(*) AS n FROM games WHERE status = 'final'")[0]["n"] == 48  # nothing neutralized
    # One game gone from the source is neutralized (within the allowance).
    fake = FakeEspn()
    for payload in fake.days.values():
        payload["events"] = [e for e in payload["events"] if e["id"] != "401911740"]  # both its teams play other games
    one_gone = ingest_season(women, 2027, EspnSource(fake))
    assert one_gone.ok and one_gone.anomalies == {"absent_from_source": 1} and one_gone.anomaly_ids["absent_from_source"] == [401911740]
    assert women.query("SELECT status, is_rated FROM games WHERE id = 401911740") == [{"status": "cancelled", "is_rated": 0}]
    # The same game listed twice under two ids: only the larger id stays rated.
    fake = FakeEspn()
    twin = copy.deepcopy(fake.event(FINAL_HOME))
    twin["id"] = "401999999"  # SYNTHETIC duplicate
    fake.days["20261128"]["events"].append(twin)
    doubled = ingest_season(women, 2027, EspnSource(fake))
    assert doubled.ok and doubled.anomalies == {"duplicate_rated_pair": 1}
    assert women.query("SELECT id, is_rated FROM games WHERE id IN (401918852, 401999999) ORDER BY id") == \
        [{"id": 401918852, "is_rated": 0}, {"id": 401999999, "is_rated": 1}]


def test_ingest_week_refreshes_a_window_and_needs_an_ingested_season(women):
    with pytest.raises(ingest_run.SeasonNotIngestedError):
        ingest_week(women, 2027, 4, espn_source())
    ingest_season(women, 2027, espn_source())
    fake = FakeEspn()
    fake.event(FINAL_HOME)["competitions"][0]["competitors"][0]["score"] = "120"  # SYNTHETIC: a late score correction
    summary = ingest_week(women, 2027, 4, EspnSource(fake), lookback_days=3)
    assert summary.ok and summary.week == 4 and summary.teams_fetched == 0 and summary.api_calls == 11
    assert summary.rows_written["games"] == 1
    assert women.query("SELECT home_score, margin FROM games WHERE id = 401918852") == [{"home_score": 120, "margin": 82}]
