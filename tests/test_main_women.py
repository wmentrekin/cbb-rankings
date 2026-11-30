"""The weekly run for women's basketball (`--league women`): the same orchestration as
tests/test_main.py, on the wbb_ tables, the ESPN source and the wbb/ prefix; and the proof that
neither league's run touches the other's tables or keys."""
import json
import re
from datetime import date, datetime, timedelta, timezone

import pytest

import main
from artifacts import tournament
from artifacts.tournament import TournamentRules
from database.league import league_store
from ingest import run as ingest_run
from ingest import weeks as weeks_module
from ingest.espn import EspnSource
from ingest.run import ingest_season
from main import Options
from model.config import BASKETBALL_DEFAULT, WOMEN_DEFAULT
from tests.espn_fakes import FakeEspn
from tests.fake_s3 import FakeS3
from tests.fakes import season_2026_api, season_2027_api, FakeApi
from tests.test_league import SpyStore, assert_only_mens_tables, assert_only_womens_tables

BUCKET = "test-bucket"
MONDAY_2026_11_30 = date(2026, 11, 30)  # week 4 of 2026-27 (anchor 2026-11-02) has just ended
MONDAY_2026_12_07 = date(2026, 12, 7)   # week 5
NOW = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)
R2_ENV = ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET_NAME")
FINAL_HOME = "401918852"
SMALL_RULES = TournamentRules(field=24, automatic=19, at_large=5, opening_round_automatic=4, opening_round_at_large=4)
WOMEN = Options(league="women")


@pytest.fixture(autouse=True)
def small_opening_day(monkeypatch):
    original = weeks_module.compute_anchor_monday
    monkeypatch.setattr(ingest_run, "compute_anchor_monday", lambda dates: original(dates, min_games=3))


@pytest.fixture(autouse=True)
def no_r2_in_env(monkeypatch):
    for name in R2_ENV:
        monkeypatch.delenv(name, raising=False)


def go(opts, store, api=None, s3=None, today=MONDAY_2026_11_30):
    lines: list[str] = []
    code = main.run(opts, store=store, api=api, r2=(s3, BUCKET) if s3 is not None else None, today=today,
                    now=lambda: NOW, out=lines.append)
    return code, lines


def markers(lines):
    return [ln.split(":")[0].split(" ")[0] for ln in lines if re.match(r"^[A-Z_]+[: ]", ln)]


def n(store, table, where="1"):
    return store.query(f"SELECT COUNT(*) AS n FROM {table} WHERE {where}")[0]["n"]


def with_prior(store):
    """Season 2025-26 stored in the women's tables (the prior of 2026-27)."""
    assert ingest_season(league_store(store, "women"), 2026, EspnSource(FakeEspn())).ok
    return store


@pytest.fixture
def small_rules(monkeypatch, tmp_path):
    """The trimmed fixture has 20 conferences (19 with an eligible team), not 32: a field its 54 teams can fill."""
    path = tmp_path / "tournament_ineligible_women.json"
    path.write_text(json.dumps({"2027": [{"team": "New Haven", "reason": "Reclassifying from Division II"}]}))
    monkeypatch.setattr(tournament, "WOMEN_INELIGIBLE_FILE", path)
    monkeypatch.setitem(tournament.WOMEN_RULES, 2027, SMALL_RULES)


# -- options -------------------------------------------------------------------------------------

def test_league_option_defaults_to_men_everywhere():
    assert Options().league == "men" and main.parse_options([]).league == "men"
    assert main.parse_options(["--league", "women"]).league == "women"
    assert main.parse_options(["--league", "men"]) == main.parse_options([])
    with pytest.raises(SystemExit):
        main.parse_options(["--league", "juniors"])


@pytest.mark.parametrize("argv, expected", [
    (["--league", "women"], dict()),
    (["--league", "women", "--season", "2027", "--week", "4"], dict(season=2027, week=4)),
    (["--league", "women", "--season", "2027", "--weeks", "2-3", "--no-ingest", "--dry-run"], dict(season=2027, weeks=(2, 3), no_ingest=True, dry_run=True)),
    (["--league", "women", "--season", "2027", "--all-weeks", "--staging"], dict(season=2027, all_weeks=True, staging=True)),
    (["--league", "women", "--season", "2027", "--week", "4", "--staging", "--publish-staging"], dict(season=2027, week=4, staging=True, publish_staging=True)),
    (["--league", "women", "--season", "2027", "--all-weeks", "--publish-only", "--artifact", "tournament", "--dry-run"],
     dict(season=2027, all_weeks=True, publish_only=True, artifact="tournament", dry_run=True)),
])
def test_league_combines_with_every_mode(argv, expected):
    assert main.parse_options(argv) == Options(league="women", **expected)


def test_prefix_and_table_per_league():
    assert (Options().prefix, Options(staging=True).prefix) == ("cbb/", "cbb-staging/")
    assert (WOMEN.prefix, Options(league="women", staging=True).prefix) == ("wbb/", "wbb-staging/")
    # The table is the LOGICAL name; the women's store maps it to wbb_ratings / wbb_ratings_staging.
    assert (WOMEN.table, Options(league="women", staging=True).table) == ("ratings", "ratings_staging")


# -- the scheduled run -----------------------------------------------------------------------------

def test_first_womens_monday_ingests_the_season_catches_up_and_publishes_under_wbb(store, small_rules):
    with_prior(store)
    fake, s3 = FakeEspn(), FakeS3()
    code, lines = go(WOMEN, store, EspnSource(fake), s3)
    assert code == 0, lines
    assert [ln for ln in lines if ln.startswith("WEEKLY_OK")] == [
        f"WEEKLY_OK season=2027 week={w} league=women" for w in (1, 2, 3, 4)]
    assert "WEEKLY_RUN season=2027 table=ratings league=women" in lines
    assert "  ingest_scope: full season" in lines
    assert any(ln.startswith("  catch_up_weeks: [1, 2, 3]") for ln in lines)
    assert fake.calls == 26  # 23 calendar days, the calendar probe, teams, conferences
    # ratings in the women's table only, one row per team and week
    assert n(store, "wbb_ratings") == 4 * 54 and n(store, "ratings") == 0 and n(store, "wbb_ratings_staging") == 0
    assert n(store, "games") == 0 and n(store, "teams") == 0 and n(store, "seasons") == 0
    # artifacts: the cbb/ layout under wbb/, nothing anywhere else
    assert sorted(s3.objects) == sorted(
        [f"wbb/rankings/2027/week-0{w}.json" for w in (1, 2, 3, 4)]
        + ["wbb/rankings/2027/latest.json", "wbb/rankings/latest.json", "wbb/rankings/index.json"]
        + [f"wbb/tournament/2027/week-0{w}.json" for w in (1, 2, 3, 4)] + ["wbb/tournament/index.json"])
    assert all(listing.startswith("wbb/") for listing in s3.listings)
    week = s3.json("wbb/rankings/2027/week-04.json")
    assert list(week) == ["season", "week", "generated_at_utc", "rankings"] and (week["season"], week["week"]) == (2027, 4)
    assert len(week["rankings"]) == 54
    assert list(week["rankings"][0]) == ["rank", "team", "conference", "logo", "record", "rating", "delta"]
    top = week["rankings"][0]
    assert top["rank"] == 1 and top["logo"].startswith("https://a.espncdn.com/i/teamlogos/ncaa/500-dark/")
    assert re.fullmatch(r"\d+-\d+", top["record"]) and isinstance(top["rating"], float)
    assert s3.json("wbb/rankings/latest.json") == week and s3.json("wbb/rankings/2027/latest.json") == week
    assert s3.json("wbb/rankings/index.json")["seasons"] == [{"season": 2027, "weeks": [1, 2, 3, 4]}]
    projection = s3.json("wbb/tournament/2027/week-04.json")
    assert list(projection) == ["season", "week", "generated_at_utc", "format", "seed_lines", "last_four_in",
                                "first_four_out", "conference_bids", "ineligible"]
    assert projection["format"] == SMALL_RULES.as_format()
    assert projection["ineligible"] == [{"team": "New Haven", "conference": "NEC", "reason": "Reclassifying from Division II"}]
    assert "New Haven" not in [t["team"] for t in tournament.field_teams(projection)]


def test_every_marker_line_of_a_womens_run_ends_with_the_league_and_detail_lines_do_not(store, small_rules):
    with_prior(store)
    code, lines = go(WOMEN, store, EspnSource(FakeEspn()), FakeS3())
    assert code == 0
    for line in lines:
        is_marker = bool(re.match(r"^[A-Z][A-Z_]+[: ]", line))
        assert line.endswith(" league=women") == is_marker, line
    assert set(markers(lines)) == {"WEEKLY_RUN", "WEEKLY_SUMMARY", "WEEKLY_OK"}
    assert all(re.match(r"^WEEKLY_OK ", ln) for ln in lines if "WEEKLY_OK" in ln)  # what the workflow greps for


def test_the_next_monday_fetches_only_the_week_and_a_short_look_back(store, small_rules):
    with_prior(store)
    assert go(WOMEN, store, EspnSource(FakeEspn()), FakeS3())[0] == 0
    fake, s3 = FakeEspn(), FakeS3()
    fake.event(FINAL_HOME)["competitions"][0]["competitors"][0]["score"] = "120"  # SYNTHETIC: a late correction, 2 days before week 5
    code, lines = go(WOMEN, store, EspnSource(fake), s3, today=MONDAY_2026_12_07)
    assert code == 0, lines
    # week 5 is Mon 2026-11-30 .. Sun 2026-12-06, plus 3 days of look-back
    assert fake.days_requested() == ["20261127", "20261128", "20261129", "20261130", "20261201", "20261202",
                                     "20261203", "20261204", "20261205", "20261206"]
    assert fake.calls == 11  # ten days and the conference list: no team list, no calendar
    assert "  ingest_scope: week 5 and the 3 days before its Monday" in lines
    assert [ln for ln in lines if ln.startswith("WEEKLY_OK")] == ["WEEKLY_OK season=2027 week=5 league=women"]
    assert store.query("SELECT home_score FROM wbb_games WHERE id = 401918852")[0]["home_score"] == 120
    assert sorted(s3.objects)[:2] == ["wbb/rankings/2027/latest.json", "wbb/rankings/2027/week-05.json"]


def days_between(first, last):
    return [(first + timedelta(days=i)).strftime("%Y%m%d") for i in range((last - first).days + 1)]


def played(fake, event_id="401913838", home="61", away="70"):
    """SYNTHETIC: the fixture's one future game (Princeton at Rice, 2026-12-05) as ESPN lists it once played."""
    event = fake.event(event_id)
    competition = event["competitions"][0]
    competition["status"]["type"].update(name="STATUS_FINAL", completed=True, state="post")
    for c in competition["competitors"]:
        c["score"] = home if c["homeAway"] == "home" else away
    return fake


def test_a_missed_monday_is_fetched_whole_because_its_week_has_no_ratings(store, small_rules):
    with_prior(store)
    assert go(WOMEN, store, EspnSource(FakeEspn()), FakeS3())[0] == 0  # Monday 2026-11-30: weeks 1-4
    fake = played(FakeEspn())
    code, lines = go(WOMEN, store, EspnSource(fake), FakeS3(), today=date(2026, 12, 14))  # 12-07 was missed
    assert code == 0, lines
    # weeks 5 and 6 are rated by this run, so both are fetched in full, with the 3-day look-back
    assert fake.days_requested() == days_between(date(2026, 11, 27), date(2026, 12, 13))
    assert [ln for ln in lines if ln.startswith("WEEKLY_OK")] == [f"WEEKLY_OK season=2027 week={w} league=women" for w in (5, 6)]
    assert store.query("SELECT status, home_score FROM wbb_games WHERE id = 401913838") == [{"status": "final", "home_score": 61}]
    assert "STALE_GAMES_WARNING" not in markers(lines)


@pytest.mark.parametrize("narrow", ["staging", "staging-published", "backfill", "explicit-week"])
def test_an_ingest_of_an_older_week_cannot_make_the_next_scheduled_run_skip_days(store, small_rules, narrow, capsys):
    """The review's case: Monday 12-07 is missed, on Tuesday 12-08 someone ingests week 2 only
    (which stamps the season as ingested 'now'), and the next Monday must still fetch every day
    since the last complete fetch. Staging shares the games tables and the stamp with production."""
    from scripts import backfill_games
    with_prior(store)
    assert go(WOMEN, store, EspnSource(FakeEspn()), FakeS3())[0] == 0  # Monday 2026-11-30
    tuesday = date(2026, 12, 8)
    if narrow == "backfill":
        assert backfill_games.main(["--league", "women", "--season", "2027", "--week", "2", "--apply"], store=store,
                                   client=EspnSource(FakeEspn())) == 0
        capsys.readouterr()
    else:
        opts = {"staging": Options(league="women", season=2027, week=2, staging=True),
                "staging-published": Options(league="women", season=2027, week=2, staging=True, publish_staging=True),
                "explicit-week": Options(league="women", season=2027, week=2)}[narrow]
        older = FakeEspn()
        assert go(opts, store, EspnSource(older), FakeS3(), today=tuesday)[0] == 0
        assert older.days_requested()[-1] == "20261115"  # nothing after week 2 was fetched
    stamp = store.query("SELECT last_ingested_at FROM wbb_seasons WHERE season = 2027")[0]["last_ingested_at"]
    assert stamp is not None  # the narrow ingest did stamp the season
    fake = played(FakeEspn())
    code, lines = go(WOMEN, store, EspnSource(fake), FakeS3(), today=date(2026, 12, 14))
    assert code == 0, lines
    assert set(days_between(date(2026, 11, 30), date(2026, 12, 13))) <= set(fake.days_requested())  # every unfetched day
    assert fake.days_requested()[0] == "20261127"
    assert store.query("SELECT status, home_score, away_score FROM wbb_games WHERE id = 401913838") == [
        {"status": "final", "home_score": 61, "away_score": 70}]
    assert [ln for ln in lines if ln.startswith("WEEKLY_OK")] == [f"WEEKLY_OK season=2027 week={w} league=women" for w in (5, 6)]
    assert "STALE_GAMES_WARNING" not in markers(lines)


def test_a_stored_game_that_is_still_open_pulls_the_window_back_to_its_date(store, small_rules):
    """Weeks 5 and 6 already have ratings (so no catch-up reaches back), but a week-5 game was
    still `scheduled` when it was last fetched: the week-7 run goes back for it."""
    with_prior(store)
    assert go(WOMEN, store, EspnSource(FakeEspn()), FakeS3())[0] == 0
    for monday in (MONDAY_2026_12_07, date(2026, 12, 14)):
        code, lines = go(WOMEN, store, EspnSource(FakeEspn()), FakeS3(), today=monday)  # the source still lists it as scheduled
        assert code == 0 and "STALE_GAMES_WARNING" in markers(lines)
    women = league_store(store, "women")
    assert main.women_ingest_plan(women, WOMEN, 2027, date(2026, 12, 21)) == (7, 3 + 9)  # back to Sat 2026-12-05, then 3 more
    fake = played(FakeEspn())
    code, lines = go(WOMEN, store, EspnSource(fake), FakeS3(), today=date(2026, 12, 21))
    assert code == 0, lines
    assert fake.days_requested() == days_between(date(2026, 12, 2), date(2026, 12, 20))
    assert store.query("SELECT status FROM wbb_games WHERE id = 401913838") == [{"status": "final"}]
    assert "STALE_GAMES_WARNING" not in markers(lines)
    assert main.women_ingest_plan(women, WOMEN, 2027, date(2026, 12, 21)) == (7, 3)  # nothing open any more


def test_a_rated_game_still_scheduled_after_the_ingest_is_a_loud_warning_not_a_failure(store, small_rules):
    with_prior(store)
    code, lines = go(WOMEN, store, EspnSource(FakeEspn()), FakeS3())
    assert code == 0 and "STALE_GAMES_WARNING" not in markers(lines)  # week 4: every game on or before its Sunday has a status
    code, lines = go(WOMEN, store, EspnSource(FakeEspn()), FakeS3(), today=MONDAY_2026_12_07)
    assert code == 0 and lines[-1] == "WEEKLY_OK season=2027 week=5 league=women"
    warning = [ln for ln in lines if ln.startswith("STALE_GAMES_WARNING")]
    assert len(warning) == 1 and warning[0].startswith(
        "STALE_GAMES_WARNING season=2027 week=5: 1 rated game(s) dated on or before 2026-12-06 are still scheduled or in "
        "progress after the ingest, so they are not in these ratings: dates ['2026-12-05']")
    assert "--full-ingest" in warning[0] and warning[0].endswith(" league=women")
    assert lines.index(warning[0]) < lines.index("WEEKLY_RUN season=2027 table=ratings league=women")
    # a postponed or cancelled game is not stale, and neither is a game after the week's end
    assert main.stale_games(league_store(store, "women"), 2027, date(2026, 11, 29)) == (0, [])
    assert main.stale_games(league_store(store, "women"), 2027, date(2026, 12, 6)) == (1, ["2026-12-05"])


def test_a_mens_run_never_prints_the_stale_games_warning(store):
    from ingest.overrides import apply_overrides
    a26, a27 = season_2026_api(), season_2027_api()
    api = FakeApi({**a26.teams, **a27.teams}, {**a26.games, **a27.games})
    assert ingest_season(store, 2026, api).ok
    apply_overrides(store, 2026)
    code, lines = go(Options(), store, api, FakeS3(), today=date(2026, 11, 23))
    assert code == 0 and not any("STALE" in ln for ln in lines)


def test_every_fourth_week_the_scheduled_run_fetches_the_whole_season(store, small_rules):
    with_prior(store)
    assert go(WOMEN, store, EspnSource(FakeEspn()), FakeS3())[0] == 0
    women = league_store(store, "women")
    assert main.FULL_INGEST_EVERY_WEEKS == 4
    store.execute("UPDATE wbb_games SET status = 'postponed' WHERE id = 401913838")  # nothing open, every week rated:
    for week in range(5, 13):                                                         # only the period decides
        store.execute(f"INSERT INTO wbb_ratings SELECT team_id, season, {week}, rating, wins, losses FROM wbb_ratings WHERE week = 4")
    plans = {week: main.women_ingest_plan(women, Options(league="women", max_catch_up=99), 2027,
                                          date(2026, 11, 2) + timedelta(days=7 * week)) for week in range(5, 13)}
    assert [w for w, plan in plans.items() if plan is None] == [8, 12]  # weeks 8 and 12; week 4 was the first (full) run
    # an explicit week, a range or a staging rehearsal of week 8 stays a window: only the scheduled run reconciles
    assert main.women_ingest_plan(women, Options(league="women", season=2027, week=4), 2027, date(2026, 12, 28)) == (4, 3)
    assert {w: plan for w, plan in plans.items() if plan is not None} == {w: (w, 3) for w in (5, 6, 7, 9, 10, 11)}
    # the run itself: week 8 ended on Sunday 2026-12-27
    fake = played(FakeEspn())
    code, lines = go(WOMEN, store, EspnSource(fake), FakeS3(), today=date(2026, 12, 28))
    assert code == 0, lines
    assert "  ingest_scope: full season" in lines and fake.calls == 26
    assert fake.requests[0][0].endswith("/teams")  # the team list is refreshed, as in the men's weekly run
    assert [ln for ln in lines if ln.startswith("WEEKLY_OK")] == ["WEEKLY_OK season=2027 week=8 league=women"]
    assert store.query("SELECT status FROM wbb_games WHERE id = 401913838") == [{"status": "final"}]  # older than any look-back


def test_the_periodic_full_ingest_runs_the_absent_game_gate(store, small_rules):
    with_prior(store)
    assert go(WOMEN, store, EspnSource(FakeEspn()), FakeS3())[0] == 0
    store.execute("INSERT INTO wbb_ratings SELECT team_id, season, 5, rating, wins, losses FROM wbb_ratings WHERE week = 4")
    fake = played(FakeEspn())
    for payload in fake.days.values():
        payload["events"] = [e for e in payload["events"] if e["id"] != "401911740"]  # ESPN deleted one game
    code, lines = go(WOMEN, store, EspnSource(fake), FakeS3(), today=date(2026, 12, 28))
    assert code == 0, lines
    assert any("absent_from_source" in ln for ln in lines if ln.startswith("  ingest_anomalies"))
    assert store.query("SELECT status, is_rated FROM wbb_games WHERE id = 401911740") == [{"status": "cancelled", "is_rated": 0}]


def test_full_ingest_flag_fetches_the_whole_season_on_any_week(store, small_rules):
    assert main.parse_options(["--league", "women", "--full-ingest"]) == Options(league="women", full_ingest=True)
    assert main.parse_options([]).full_ingest is False
    for bad in (["--full-ingest", "--no-ingest", "--season", "2027", "--week", "1"],
                ["--full-ingest", "--publish-only", "--season", "2027", "--week", "1"]):
        with pytest.raises(SystemExit):
            main.parse_options(bad)
    with_prior(store)
    assert go(WOMEN, store, EspnSource(FakeEspn()), FakeS3())[0] == 0
    fake = FakeEspn()
    code, lines = go(Options(league="women", full_ingest=True), store, EspnSource(fake), FakeS3(), today=MONDAY_2026_12_07)
    assert code == 0 and "  ingest_scope: full season" in lines and fake.calls == 26


def test_the_window_falls_back_to_the_full_season(store, small_rules):
    with_prior(store)
    assert go(WOMEN, store, EspnSource(FakeEspn()), FakeS3())[0] == 0
    women = league_store(store, "women")
    assert main.women_ingest_plan(women, WOMEN, 2027, MONDAY_2026_12_07) == (5, 3)
    assert main.women_ingest_plan(women, Options(league="women", season=2027, week=2), 2027, MONDAY_2026_12_07) == (2, 3)
    assert main.women_ingest_plan(women, Options(league="women", season=2027, weeks=(2, 4)), 2027, MONDAY_2026_12_07) == (4, 3 + 14)
    assert main.women_ingest_plan(women, Options(league="women", season=2027, all_weeks=True), 2027, MONDAY_2026_12_07) == (5, 3 + 28)
    # The stamp plays no part: moving it does not move the window.
    for stamp in ("2026-10-01T10:00:00Z", "2026-12-07T09:00:00Z", "2027-02-01T00:00:00Z"):
        store.execute("UPDATE wbb_seasons SET last_ingested_at = ? WHERE season = 2027", [stamp])
        assert main.women_ingest_plan(women, WOMEN, 2027, MONDAY_2026_12_07) == (5, 3)
    assert main.women_ingest_plan(women, WOMEN, 2026, MONDAY_2026_12_07) is None  # weeks 1-19 unrated: over 45 days
    assert main.women_ingest_plan(women, WOMEN, 2031, MONDAY_2026_12_07) is None  # no row
    store.execute("UPDATE wbb_games SET status = 'scheduled' WHERE id = 401927106")  # an open game five weeks back
    assert main.women_ingest_plan(women, WOMEN, 2027, date(2026, 12, 21)) is None  # the window would exceed 45 days
    store.execute("UPDATE wbb_games SET status = 'final' WHERE id = 401927106")
    store.execute("UPDATE wbb_seasons SET last_ingested_at = NULL WHERE season = 2027")
    assert main.women_ingest_plan(women, WOMEN, 2027, MONDAY_2026_12_07) is None  # never fully ingested
    store.execute("UPDATE wbb_seasons SET last_ingested_at = '2026-11-30T10:00:00Z', selection_sunday = '2027-03-07' WHERE season = 2027")
    assert main.women_ingest_plan(women, WOMEN, 2027, MONDAY_2026_12_07) is None  # every game must be re-rated


def test_a_womens_noop_monday_spends_no_request(store):
    fake = FakeEspn()
    code, lines = go(WOMEN, store, EspnSource(fake), FakeS3(), today=date(2026, 7, 6))
    assert code == 0 and len(lines) == 1 and lines[0].startswith("WEEKLY_NOOP: outside_season: ") and lines[0].endswith(" league=women")
    assert fake.calls == 0


def test_a_womens_season_missing_from_its_own_file_fails_in_season_and_names_that_file(store):
    code, lines = go(WOMEN, store, EspnSource(FakeEspn()), FakeS3(), today=date(2028, 1, 10))
    assert code == 1 and lines[0].startswith("WEEKLY_FAILURE: season 2028 is not in ingest/seasons_women.json")
    assert lines[0].endswith(" league=women")
    code, lines = go(Options(league="women", season=2025, week=3), store, EspnSource(FakeEspn()), FakeS3())
    assert code == 2 and "seasons_women.json" in lines[0]  # 2025 is in the men's file only


def test_missing_prior_season_is_a_prior_failure_for_women_too(store):
    code, lines = go(WOMEN, store, EspnSource(FakeEspn()), FakeS3())
    assert code == 1 and markers(lines)[-1] == "PRIOR_FAILURE" and lines[-1].endswith(" league=women")
    assert n(store, "wbb_ratings") == 0


def test_the_mens_prior_does_not_satisfy_the_womens_prior_check(store):
    """Men's 2025-26 stored, women's not: the women's run must still see no prior."""
    from ingest.overrides import apply_overrides
    assert ingest_season(store, 2026, season_2026_api()).ok
    apply_overrides(store, 2026)
    code, lines = go(WOMEN, store, EspnSource(FakeEspn()), FakeS3())
    assert code == 1 and markers(lines)[-1] == "PRIOR_FAILURE"


# -- failures ----------------------------------------------------------------------------------------

def test_an_unexpected_espn_shape_is_an_ingest_failure_and_nothing_is_written_or_published(store):
    with_prior(store)
    fake, s3 = FakeEspn(), FakeS3()
    del fake.event(FINAL_HOME)["competitions"][0]["status"]
    code, lines = go(WOMEN, store, EspnSource(fake), s3)
    assert code == 1 and len(lines) == 1
    assert lines[0].startswith("INGEST_FAILURE: EspnSchemaError: event 401918852: field 'status'") and lines[0].endswith(" league=women")
    assert n(store, "wbb_games", "season = 2027") == 0 and n(store, "wbb_ratings") == 0 and s3.objects == {}


def test_a_non_200_from_espn_is_an_ingest_failure(store):
    from ingest.espn_http import EspnError

    class Down(FakeEspn):
        def get(self, path, params=None):
            self.calls += 1
            raise EspnError(f"GET {path} returned HTTP 403, expected 200")

    with_prior(store)
    s3 = FakeS3()
    code, lines = go(WOMEN, store, EspnSource(Down()), s3)
    assert code == 1 and lines[0].startswith("INGEST_FAILURE: EspnError: GET ") and "HTTP 403" in lines[0]
    assert n(store, "wbb_ratings") == 0 and s3.objects == {}


def test_the_real_2027_rules_on_the_trimmed_fixture_warn_and_the_run_still_succeeds(store):
    with_prior(store)
    s3 = FakeS3()
    code, lines = go(Options(league="women", season=2027, week=4, allow_missing_prior=True), store, EspnSource(FakeEspn()), s3)
    assert code == 0
    warning = next(ln for ln in lines if ln.startswith("TOURNAMENT_WARNING"))
    assert warning.startswith("TOURNAMENT_WARNING season=2027 week=4: TournamentError: ineligible team(s) ['Mercyhurst', 'West Georgia', 'West Florida']")
    assert warning.endswith(" league=women") and lines[-1] == "WEEKLY_OK season=2027 week=4 league=women"
    assert [k for k in s3.objects if "tournament" in k] == []


# -- staging, dry run, publish-only -------------------------------------------------------------------

def test_womens_staging_writes_the_staging_table_and_publishes_nothing(store, small_rules):
    with_prior(store)
    s3 = FakeS3()
    code, lines = go(Options(league="women", season=2027, week=4, staging=True), store, EspnSource(FakeEspn()), s3)
    assert code == 0 and lines[-1] == "WEEKLY_OK season=2027 week=4 league=women"
    assert n(store, "wbb_ratings_staging") == 54 and n(store, "wbb_ratings") == 0
    assert n(store, "ratings_staging") == 0 and n(store, "ratings") == 0
    assert s3.objects == {} and s3.listings == []


def test_womens_publish_staging_uses_only_the_wbb_staging_prefix(store, small_rules):
    with_prior(store)
    s3 = FakeS3({"wbb/rankings/latest.json": b"prod", "cbb/rankings/latest.json": b"men", "cbb-staging/rankings/latest.json": b"men-staging"})
    opts = Options(league="women", season=2027, week=4, staging=True, publish_staging=True)
    code, lines = go(opts, store, EspnSource(FakeEspn()), s3)
    assert code == 0, lines
    assert s3.puts and all(k.startswith("wbb-staging/") for k in s3.puts)
    assert "wbb-staging/tournament/2027/week-04.json" in s3.puts
    assert (s3.objects["wbb/rankings/latest.json"], s3.objects["cbb/rankings/latest.json"],
            s3.objects["cbb-staging/rankings/latest.json"]) == (b"prod", b"men", b"men-staging")
    assert s3.listings and all(listing.startswith("wbb-staging/") for listing in s3.listings)


def test_womens_dry_run_writes_and_publishes_nothing(store, small_rules):
    with_prior(store)
    women = league_store(store, "women")
    assert ingest_season(women, 2027, EspnSource(FakeEspn())).ok
    fake, s3 = FakeEspn(), FakeS3()
    before = store.query("SELECT * FROM wbb_games ORDER BY id")
    opts = Options(league="women", season=2027, weeks=(1, 4), no_ingest=True, dry_run=True)
    code, lines = go(opts, store, EspnSource(fake), s3)
    assert code == 0, lines
    assert fake.calls == 0 and s3.objects == {} and n(store, "wbb_ratings") == 0 and n(store, "wbb_ratings_staging") == 0
    assert store.query("SELECT * FROM wbb_games ORDER BY id") == before
    assert lines[0] == "WEEKLY_RUN season=2027 table=ratings DRY RUN league=women"
    assert [ln for ln in lines if ln.startswith("WEEKLY_DRY_RUN")] == [
        f"WEEKLY_DRY_RUN season=2027 week={w} table=ratings mode=production league=women" for w in (1, 2, 3, 4)]
    assert "WEEKLY_OK" not in markers(lines)
    assert lines[-1] == "RANGE_DONE season=2027 weeks=1-4 ratings_rows_written=0 (dry run: nothing written or published) league=women"
    planned = next(ln for ln in lines if "would_publish" in ln)
    assert "'wbb/rankings/2027/week-01.json'" in planned and "'wbb/tournament/2027/week-01.json'" in planned and "cbb/" not in planned


def test_womens_backfill_then_rerun_is_idempotent(store, small_rules):
    with_prior(store)
    assert ingest_season(league_store(store, "women"), 2027, EspnSource(FakeEspn())).ok
    opts = Options(league="women", season=2027, all_weeks=True, no_ingest=True)
    assert go(opts, store, None, FakeS3())[0] == 0
    code, lines = go(opts, store, None, FakeS3())
    assert code == 0 and lines[-1] == "RANGE_DONE season=2027 weeks=1-4 ratings_rows_written=0 league=women"


def test_womens_publish_only_republishes_from_the_stored_ratings(store, small_rules):
    with_prior(store)
    s3 = FakeS3()
    assert go(WOMEN, store, EspnSource(FakeEspn()), s3)[0] == 0
    original = s3.json("wbb/rankings/2027/week-03.json")
    ratings_before = store.query("SELECT * FROM wbb_ratings ORDER BY team_id, week")
    fake, s3b = FakeEspn(), FakeS3()
    opts = Options(league="women", season=2027, weeks=(3, 4), publish_only=True)
    code, lines = go(opts, store, EspnSource(fake), s3b)
    assert code == 0, lines
    assert fake.calls == 0 and store.query("SELECT * FROM wbb_ratings ORDER BY team_id, week") == ratings_before
    assert lines[0] == "PUBLISH_ONLY season=2027 table=ratings artifact=all weeks=3-4 league=women"
    assert [ln for ln in lines if ln.startswith("PUBLISH_OK")] == [
        f"PUBLISH_OK season=2027 week={w} artifacts=rankings,tournament league=women" for w in (3, 4)]
    assert lines[-1] == "PUBLISH_DONE season=2027 weeks=3-4 artifact=all league=women"
    assert s3b.json("wbb/rankings/2027/week-03.json") == original
    assert all(k.startswith("wbb/") for k in s3b.puts)
    # tournament only, as a dry run: builds, lists keys, uploads nothing
    s3c = FakeS3()
    opts = Options(league="women", season=2027, all_weeks=True, publish_only=True, artifact="tournament", dry_run=True)
    code, lines = go(opts, store, None, s3c)
    assert code == 0 and s3c.objects == {}
    assert "  would_publish: ['wbb/tournament/2027/week-04.json', 'wbb/tournament/index.json']" in lines
    assert lines[-1] == "PUBLISH_DONE season=2027 weeks=1-4 artifact=tournament (dry run: nothing published) league=women"


def test_womens_publish_only_tournament_failure_keeps_its_marker(store):
    with_prior(store)
    assert go(Options(league="women", season=2027, week=4), store, EspnSource(FakeEspn()), FakeS3())[0] == 0
    opts = Options(league="women", season=2027, week=4, publish_only=True, artifact="tournament")
    code, lines = go(opts, store, None, FakeS3())  # the shipped rules and names against the 54-team fixture
    assert code == 1 and lines[-1].startswith("TOURNAMENT_FAILURE: season=2027 week=4: TournamentError: ineligible team(s)")
    assert lines[-1].endswith(" league=women")


def test_a_season_without_womens_rules_publishes_no_projection(store):
    assert ingest_season(league_store(store, "women"), 2026, EspnSource(FakeEspn())).ok
    s3 = FakeS3()
    opts = Options(league="women", season=2026, week=1, no_ingest=True, allow_missing_prior=True)
    code, lines = go(opts, store, None, s3, today=date(2026, 4, 6))
    assert code == 0 and "TOURNAMENT_WARNING" not in markers(lines)
    assert sorted(s3.objects) == ["wbb/rankings/2026/latest.json", "wbb/rankings/2026/week-01.json",
                                  "wbb/rankings/index.json", "wbb/rankings/latest.json"]


# -- the model config ----------------------------------------------------------------------------------

def test_the_womens_run_uses_the_womens_config(store, small_rules, monkeypatch):
    with_prior(store)
    seen = []
    real = main.rate_week

    def spy(store_, season, week, *config):
        seen.append(config)
        return real(store_, season, week, *config)

    monkeypatch.setattr(main, "rate_week", spy)
    assert go(Options(league="women", season=2027, week=4), store, EspnSource(FakeEspn()), FakeS3())[0] == 0
    assert seen == [(WOMEN_DEFAULT,)]
    assert WOMEN_DEFAULT is not BASKETBALL_DEFAULT


def test_the_womens_solve_reaches_optimal_with_osqp(store, small_rules):
    with_prior(store)
    code, lines = go(WOMEN, store, EspnSource(FakeEspn()), FakeS3())
    assert code == 0
    assert [ln for ln in lines if "model_status" in ln] == ["  model_status: optimal"] * 4
    assert [ln for ln in lines if "model_warnings" in ln] == ["  model_warnings: none"] * 4


# -- isolation: no run of one league touches the other's tables or keys --------------------------------

MENS_LOGO_READ = "SELECT source_id, logo_dark FROM teams WHERE season = ? AND source_id IS NOT NULL AND logo_dark IS NOT NULL"


def test_a_whole_womens_run_names_a_mens_table_only_to_read_logos(small_rules):
    spy = SpyStore()
    assert ingest_season(league_store(spy, "women"), 2026, EspnSource(FakeEspn())).ok
    s3 = FakeS3()
    assert go(WOMEN, spy, EspnSource(FakeEspn()), s3)[0] == 0                                   # full ingest, catch-up, publish
    assert go(WOMEN, spy, EspnSource(FakeEspn()), s3, today=MONDAY_2026_12_07)[0] == 0          # windowed ingest
    assert go(Options(league="women", season=2027, week=4, staging=True, publish_staging=True), spy, EspnSource(FakeEspn()), s3)[0] == 0
    assert go(Options(league="women", season=2027, all_weeks=True, no_ingest=True, dry_run=True), spy, None, s3)[0] == 0
    assert go(Options(league="women", season=2027, all_weeks=True, publish_only=True), spy, None, s3)[0] == 0
    # The one cross-league statement: the publish step reads the men's logos (artifacts.rankings).
    assert MENS_LOGO_READ in spy.statements
    assert_only_womens_tables([s for s in spy.statements if s != MENS_LOGO_READ])
    assert len(spy.statements) > 100
    for table in ("seasons", "teams", "games", "ratings", "ratings_staging"):
        assert n(spy, table) == 0
    assert all(k.startswith(("wbb/", "wbb-staging/")) for k in s3.objects)


def test_a_whole_mens_run_never_names_a_womens_table():
    from ingest.overrides import apply_overrides
    spy = SpyStore()
    a26, a27 = season_2026_api(), season_2027_api()
    api = FakeApi({**a26.teams, **a27.teams}, {**a26.games, **a27.games})
    assert ingest_season(spy, 2026, api).ok
    apply_overrides(spy, 2026)
    s3 = FakeS3()
    monday = date(2026, 11, 23)
    assert go(Options(), spy, api, s3, today=monday)[0] == 0
    assert go(Options(season=2027, week=3, staging=True, publish_staging=True), spy, api, s3, today=monday)[0] == 0
    assert go(Options(season=2027, all_weeks=True, no_ingest=True, dry_run=True), spy, None, s3, today=monday)[0] == 0
    assert go(Options(season=2027, all_weeks=True, publish_only=True), spy, None, s3, today=monday)[0] == 0
    assert_only_mens_tables(spy.statements)
    for table in ("wbb_seasons", "wbb_teams", "wbb_games", "wbb_ratings", "wbb_ratings_staging"):
        assert n(spy, table) == 0
    assert s3.objects and all(k.startswith(("cbb/", "cbb-staging/")) for k in s3.objects)


def test_both_leagues_in_one_database_and_bucket_do_not_disturb_each_other(small_rules):
    """The men's run first, then the women's, then the men's again: the men's rows, keys and
    payload bytes are exactly what they were before the women's run existed."""
    from ingest.overrides import apply_overrides
    store = SpyStore()
    a26, a27 = season_2026_api(), season_2027_api()
    api = FakeApi({**a26.teams, **a27.teams}, {**a26.games, **a27.games})
    assert ingest_season(store, 2026, api).ok
    apply_overrides(store, 2026)
    s3 = FakeS3()
    monday = date(2026, 11, 23)
    assert go(Options(), store, api, s3, today=monday)[0] == 0
    mens_objects = dict(s3.objects)
    mens_rows = {t: store.query(f"SELECT * FROM {t} ORDER BY 1, 2, 3") for t in ("teams", "games", "ratings")}
    assert mens_objects and all(k.startswith("cbb/") for k in mens_objects)

    with_prior(store)
    assert go(WOMEN, store, EspnSource(FakeEspn()), s3)[0] == 0
    assert {k: v for k, v in s3.objects.items() if not k.startswith("wbb/")} == mens_objects  # byte for byte
    assert any(k.startswith("wbb/") for k in s3.objects)
    seasons_before = store.query("SELECT season, anchor_monday, selection_sunday FROM seasons ORDER BY 1")
    assert {t: store.query(f"SELECT * FROM {t} ORDER BY 1, 2, 3") for t in mens_rows} == mens_rows

    code, lines = go(Options(), store, api, s3, today=monday)  # the men's Monday again: nothing of the women's shows
    assert code == 0 and lines[-1] == "WEEKLY_OK season=2027 week=3" and not any("league=" in ln for ln in lines)
    assert store.query("SELECT season, anchor_monday, selection_sunday FROM seasons ORDER BY 1") == seasons_before
    assert {t: store.query(f"SELECT * FROM {t} ORDER BY 1, 2, 3") for t in mens_rows} == mens_rows


def test_overrides_belong_to_one_league(store, small_rules, tmp_path, monkeypatch):
    """A women's entry is applied by the women's run only, and a men's entry by the men's only."""
    from ingest import overrides
    with_prior(store)
    women = league_store(store, "women")
    assert ingest_season(women, 2027, EspnSource(FakeEspn())).ok
    path = tmp_path / "overrides.json"
    path.write_text(json.dumps({"version": 1, "overrides": [
        {"kind": "exclude", "league": "women", "game_id": 401918852, "season": 2027, "home_team_id": 2579,
         "away_team_id": 2634, "reason": "test: a women's entry"},
        {"kind": "exclude", "game_id": 401918852, "season": 2027, "home_team_id": 1, "away_team_id": 2,
         "reason": "test: a men's entry that happens to carry the same id"},
    ]}))
    monkeypatch.setattr(overrides, "DEFAULT_OVERRIDES_PATH", path)
    summary = overrides.apply_overrides(women, 2027)
    assert summary.ok and summary.applied == [401918852] and summary.skipped_other_league == [401918852]
    assert store.query("SELECT is_rated FROM wbb_games WHERE id = 401918852") == [{"is_rated": 0}]
    mens = overrides.apply_overrides(store, 2027)  # the men's store: the women's entry is skipped, the men's entry fails (no such game)
    assert mens.skipped_other_league == [401918852] and [f["game_id"] for f in mens.failed] == [401918852]
    assert "skipped_other_league" in mens.as_dict()
    path.write_text(json.dumps({"version": 1, "overrides": []}))
    assert list(overrides.apply_overrides(store, 2027).as_dict()) == ["applied", "unchanged", "failed", "skipped_other_season", "rows_written"]
    path.write_text(json.dumps({"version": 1, "overrides": [
        {"kind": "exclude", "league": "juniors", "game_id": 1, "season": 2027, "home_team_id": 1, "away_team_id": 2, "reason": "x"}]}))
    with pytest.raises(overrides.OverrideFileError, match="league must be one of"):
        overrides.load_overrides()
