"""The weekly run and the publish-only mode with the tournament projection (local store, fake S3).

The trimmed 2025-26 fixture has 59 teams in 26 conferences, so these tests give season 2026 a
small SYNTHETIC rules entry (26 automatic + 10 at-large, 4 + 4 Opening Round teams: 32 slots);
the real rules table only holds 2027."""
import json
import re

import pytest

import main
from artifacts import tournament
from artifacts.tournament import TournamentRules, field_teams
from main import Options
from tests.fake_s3 import FakeS3
from tests.fakes import season_2026_api
from tests.test_main import (  # noqa: F401  (the two fixtures are autouse here too)
    AFTER_2026,
    BUCKET,
    MONDAY_2026_11_23,
    both_seasons_api,
    count,
    go,
    no_r2_in_env,
    small_opening_day,
    validate_index,
    validate_week_payload,
)

RULES_2026 = TournamentRules(field=36, automatic=26, at_large=10, opening_round_automatic=4, opening_round_at_large=4)
RANKINGS_KEYS = ["cbb/rankings/2026/week-10.json", "cbb/rankings/2026/latest.json", "cbb/rankings/latest.json", "cbb/rankings/index.json"]
TOURNAMENT_KEYS = ["cbb/tournament/2026/week-10.json", "cbb/tournament/index.json"]
WEEK_10 = Options(season=2026, week=10)


@pytest.fixture
def ineligible(monkeypatch, tmp_path):
    """An empty ineligible file for the test to fill; the shipped one is not read."""
    path = tmp_path / "tournament_ineligible.json"
    path.write_text("{}")
    monkeypatch.setattr(tournament, "INELIGIBLE_FILE", path)
    return path


@pytest.fixture
def rules(monkeypatch, ineligible):
    monkeypatch.setitem(tournament.RULES, 2026, RULES_2026)
    return ineligible


def tournament_lines(lines):
    return [ln for ln in lines if "TOURNAMENT" in ln]


def validate_tournament_payload(payload, season, week):
    assert list(payload) == ["season", "week", "generated_at_utc", "format", "seed_lines", "last_four_in",
                             "first_four_out", "conference_bids", "ineligible"]
    assert (payload["season"], payload["week"]) == (season, week)
    assert payload["format"] == {"field": 36, "automatic": 26, "at_large": 10, "opening_round": 8}
    assert [line["seed"] for line in payload["seed_lines"]] == list(range(1, 9))
    assert all(len(line["slots"]) == 4 for line in payload["seed_lines"])
    teams = field_teams(payload)
    assert len(teams) == 36 == len({t["team"] for t in teams})
    assert sum(t["bid"] == "automatic" for t in teams) == 26 and sum(t["bid"] == "at_large" for t in teams) == 10
    assert len(payload["last_four_in"]) == 4 and len(payload["first_four_out"]) == 4
    assert sum(b["bids"] for b in payload["conference_bids"]) == 36


# -- the weekly run -----------------------------------------------------------------------------------

def test_the_weekly_run_publishes_both_artifacts_rankings_first(store, rules):
    s3 = FakeS3()
    code, lines = go(WEEK_10, store, season_2026_api(), s3)
    assert code == 0 and lines[-1] == "WEEKLY_OK season=2026 week=10"
    assert s3.puts == RANKINGS_KEYS + TOURNAMENT_KEYS
    assert tournament_lines(lines) == []  # no warning
    assert f"  tournament_keys: {TOURNAMENT_KEYS}" in lines
    projection = s3.json("cbb/tournament/2026/week-10.json")
    validate_tournament_payload(projection, 2026, 10)
    validate_index(s3.json("cbb/tournament/index.json"), [(2026, [10])])
    published = {r["team"]: r for r in s3.json("cbb/rankings/2026/week-10.json")["rankings"]}
    for team in field_teams(projection) + projection["first_four_out"]:  # the same ranks and records as the rankings file
        assert (team["rank"], team["record"], team["logo"]) == tuple(published[team["team"]][k] for k in ("rank", "record", "logo"))
    best = {}
    for row in published.values():
        best.setdefault(row["conference"], row["team"])
    assert {t["team"] for t in field_teams(projection) if t["bid"] == "automatic"} == set(best.values())


def test_a_season_without_rules_publishes_no_projection_and_says_nothing(store, ineligible):
    s3 = FakeS3()
    code, lines = go(WEEK_10, store, season_2026_api(), s3)
    assert code == 0 and lines[-1] == "WEEKLY_OK season=2026 week=10"
    assert s3.puts == RANKINGS_KEYS and not any("tournament" in k for k in s3.objects)
    assert not any("tournament" in ln.lower() for ln in lines)  # no warning, no summary line


def assert_warned_but_ok(code, lines, s3, fragment):
    assert code == 0 and lines[-1] == "WEEKLY_OK season=2026 week=10"
    warnings = [ln for ln in lines if ln.startswith("TOURNAMENT_WARNING ")]
    assert len(warnings) == 1 and "\n" not in warnings[0]
    assert re.match(r"^TOURNAMENT_WARNING season=2026 week=10: ", warnings[0]) and fragment in warnings[0]
    assert lines.index(warnings[0]) < lines.index("WEEKLY_OK season=2026 week=10")
    assert [k for k in s3.puts if "rankings" in k] == RANKINGS_KEYS  # the rankings are fully published
    assert "cbb/tournament/index.json" not in s3.objects
    assert any("tournament_keys: NOT published" in ln for ln in lines)


def test_a_projection_that_cannot_be_built_only_warns_and_the_run_still_ends_weekly_ok(store, rules):
    rules.write_text(json.dumps({"2026": [{"team": "No Such School", "reason": "typo"}]}))
    s3 = FakeS3()
    code, lines = go(WEEK_10, store, season_2026_api(), s3)
    assert_warned_but_ok(code, lines, s3, "['No Such School']")
    assert count(store) == 59 and s3.puts == RANKINGS_KEYS


def test_a_projection_upload_failure_only_warns(store, rules):
    s3 = FakeS3(fail_put_on="cbb/tournament/")
    code, lines = go(WEEK_10, store, season_2026_api(), s3)
    assert_warned_but_ok(code, lines, s3, "upload of cbb/tournament/2026/week-10.json failed")


def test_an_unexpected_projection_error_only_warns(store, rules, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("multi\nline surprise")
    monkeypatch.setattr(tournament, "build_payload", boom)
    s3 = FakeS3()
    code, lines = go(WEEK_10, store, season_2026_api(), s3)
    assert_warned_but_ok(code, lines, s3, "RuntimeError: multi line surprise")


def test_a_rankings_publish_failure_still_fails_the_run_before_the_projection(store, rules):
    s3 = FakeS3(fail_put_on="rankings/2026/latest.json")
    code, lines = go(WEEK_10, store, season_2026_api(), s3)
    assert code == 1 and any(ln.startswith("PUBLISH_FAILURE:") for ln in lines)
    assert not any("tournament" in k for k in s3.puts) and tournament_lines(lines) == []


def test_the_real_2027_rules_on_the_trimmed_fixture_warn_about_the_conference_count(store, ineligible):
    api, s3 = both_seasons_api(), FakeS3()
    assert go(Options(season=2026, all_weeks=True, allow_missing_prior=True), store, api, s3)[0] == 0
    code, lines = go(Options(season=2027, week=3), store, api, s3, today=MONDAY_2026_11_23)
    assert code == 0 and lines[-1] == "WEEKLY_OK season=2027 week=3"
    warning = next(ln for ln in lines if ln.startswith("TOURNAMENT_WARNING season=2027 week=3: "))
    assert "the rules expect 32 automatic qualifiers" in warning
    assert not any(k.startswith("cbb/tournament/") for k in s3.objects)


def test_the_shipped_ineligible_names_must_match_or_the_week_warns(store):
    # The real file, on a fixture that lacks those schools: the unknown names are reported, not ignored.
    api, s3 = both_seasons_api(), FakeS3()
    go(Options(season=2026, all_weeks=True, allow_missing_prior=True), store, api, s3)
    code, lines = go(Options(season=2027, week=3), store, api, s3, today=MONDAY_2026_11_23)
    assert code == 0 and any(ln.startswith("TOURNAMENT_WARNING ") and "match no team" in ln for ln in lines)


def test_range_mode_publishes_the_projection_of_each_week(store, rules):
    s3 = FakeS3()
    code, lines = go(Options(season=2026, weeks=(10, 12)), store, season_2026_api(), s3)
    assert code == 0 and tournament_lines(lines) == []
    validate_index(s3.json("cbb/tournament/index.json"), [(2026, [10, 11, 12])])
    assert s3.puts.index("cbb/rankings/2026/week-11.json") > s3.puts.index("cbb/tournament/index.json")  # week by week


# -- dry run and staging ------------------------------------------------------------------------------

def test_a_dry_run_lists_the_projection_keys_when_the_season_has_rules(store, rules):
    s3 = FakeS3()
    go(WEEK_10, store, season_2026_api(), s3)
    puts = list(s3.puts)
    code, lines = go(Options(season=2026, weeks=(10, 11), no_ingest=True, dry_run=True), store, None, None)
    text = "\n".join(lines)
    assert code == 0 and s3.puts == puts
    for key in ("cbb/rankings/2026/week-11.json", "cbb/tournament/2026/week-10.json", "cbb/tournament/2026/week-11.json", "cbb/tournament/index.json"):
        assert key in text


def test_a_dry_run_lists_no_projection_keys_for_a_season_without_rules(store, ineligible):
    go(WEEK_10, store, season_2026_api(), FakeS3())
    code, lines = go(Options(season=2026, weeks=(10, 11), no_ingest=True, dry_run=True), store, None, None)
    assert code == 0 and "cbb/rankings/2026/week-11.json" in "\n".join(lines) and "tournament" not in "\n".join(lines)


def test_staging_publishes_no_projection_and_publish_staging_uses_the_staging_prefix(store, rules):
    s3 = FakeS3()
    code, lines = go(Options(season=2026, week=10, staging=True), store, season_2026_api(), s3=None)
    assert code == 0 and tournament_lines(lines) == []
    production = {"cbb/tournament/2026/week-05.json": b"prod", "cbb/tournament/index.json": b"prod"}
    s3 = FakeS3(production)
    code, lines = go(Options(season=2026, week=10, staging=True, publish_staging=True), store, season_2026_api(), s3)
    assert code == 0 and count(store) == 0  # built from ratings_staging
    assert s3.puts[-2:] == ["cbb-staging/tournament/2026/week-10.json", "cbb-staging/tournament/index.json"]
    assert all(k.startswith("cbb-staging/") for k in s3.puts)
    assert {k: s3.objects[k] for k in production} == production
    validate_tournament_payload(s3.json("cbb-staging/tournament/2026/week-10.json"), 2026, 10)
    validate_index(s3.json("cbb-staging/tournament/index.json"), [(2026, [10])])
    code, lines = go(Options(season=2026, weeks=(10, 10), staging=True, publish_staging=True, no_ingest=True, dry_run=True), store, None, None)
    assert "cbb-staging/tournament/2026/week-10.json" in "\n".join(lines)


# -- publish-only -------------------------------------------------------------------------------------

@pytest.fixture
def published(store, ineligible):
    """Weeks 10-11 rated and their rankings published while season 2026 had no rules."""
    s3 = FakeS3()
    assert go(Options(season=2026, weeks=(10, 11)), store, season_2026_api(), s3)[0] == 0
    assert not any("tournament" in k for k in s3.puts)
    s3.puts.clear()
    return s3


class NoApi:
    def __getattr__(self, name):
        raise AssertionError("publish-only must not touch the API")


def ratings_snapshot(store):
    return store.query("SELECT * FROM ratings ORDER BY team_id, week")


def test_publish_only_tournament_backfills_the_projection_without_rewriting_rankings(store, published, monkeypatch):
    monkeypatch.setitem(tournament.RULES, 2026, RULES_2026)
    monkeypatch.setattr(main, "rate_week", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no rating")))
    monkeypatch.setattr(main, "write_ratings", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no write")))
    before, rankings = ratings_snapshot(store), dict(published.objects)
    code, lines = go(Options(season=2026, all_weeks=False, weeks=(10, 11), publish_only=True, artifact="tournament"), store, NoApi(), published)
    assert code == 0
    assert published.puts == ["cbb/tournament/2026/week-10.json", "cbb/tournament/index.json",
                              "cbb/tournament/2026/week-11.json", "cbb/tournament/index.json"]
    assert {k: v for k, v in published.objects.items() if "rankings" in k} == rankings and ratings_snapshot(store) == before
    assert [ln for ln in lines if ln.startswith("PUBLISH_OK")] == [f"PUBLISH_OK season=2026 week={w} artifacts=tournament" for w in (10, 11)]
    assert lines[-1] == "PUBLISH_DONE season=2026 weeks=10-11 artifact=tournament"
    assert not any(ln.startswith("WEEKLY_OK") for ln in lines)  # never the marker the deploy hook keys on
    validate_tournament_payload(published.json("cbb/tournament/2026/week-11.json"), 2026, 11)
    validate_index(published.json("cbb/tournament/index.json"), [(2026, [10, 11])])


def test_publish_only_all_republishes_both_artifacts_from_stored_ratings(store, published, monkeypatch):
    monkeypatch.setitem(tournament.RULES, 2026, RULES_2026)
    old = published.json("cbb/rankings/2026/week-10.json")
    before = ratings_snapshot(store)
    code, lines = go(Options(season=2026, week=10, publish_only=True), store, NoApi(), published)
    assert code == 0 and ratings_snapshot(store) == before
    assert published.puts == ["cbb/rankings/2026/week-10.json", "cbb/rankings/index.json"] + TOURNAMENT_KEYS  # week 11 keeps latest.json
    assert published.json("cbb/rankings/2026/week-10.json")["rankings"] == old["rankings"]
    assert lines[-2:] == ["PUBLISH_OK season=2026 week=10 artifacts=rankings,tournament", "PUBLISH_DONE season=2026 weeks=10-10 artifact=all"]


def test_publish_only_all_weeks(store, published, monkeypatch):
    monkeypatch.setitem(tournament.RULES, 2026, RULES_2026)
    # weeks 1-19 have ended but only 10-11 are stored: the stored weeks are published, every week
    # without ratings is named, and the run fails at the end
    code, lines = go(Options(season=2026, all_weeks=True, publish_only=True, artifact="tournament"), store, NoApi(), published)
    assert code == 1
    assert {"cbb/tournament/2026/week-10.json", "cbb/tournament/2026/week-11.json"} <= set(published.puts)
    assert [ln for ln in lines if ln.startswith("PUBLISH_OK")] == [
        "PUBLISH_OK season=2026 week=10 artifacts=tournament", "PUBLISH_OK season=2026 week=11 artifacts=tournament"]
    assert "week=9: ValueError" in lines[-1] and "week=12: ValueError" in lines[-1]
    assert not any(ln.startswith("PUBLISH_DONE") for ln in lines)
    assert lines[-1].startswith("TOURNAMENT_FAILURE: season=2026 week=1: ValueError: no stored ratings in ratings for season 2026 week 1")


def test_publish_only_tournament_failure_exits_nonzero_with_its_marker(store, published, monkeypatch, ineligible):
    monkeypatch.setitem(tournament.RULES, 2026, RULES_2026)
    ineligible.write_text(json.dumps({"2026": [{"team": "No Such School", "reason": "typo"}]}))
    for dry_run in (True, False):  # the dry run builds the payload, so it catches the typo too
        code, lines = go(Options(season=2026, week=10, publish_only=True, artifact="tournament", dry_run=dry_run), store, NoApi(), published)
        assert code == 1 and published.puts == []
        assert lines[-1].startswith("TOURNAMENT_FAILURE: season=2026 week=10: TournamentError: ineligible team(s) ['No Such School']")
        assert not any(ln.startswith(("PUBLISH_OK", "PUBLISH_DONE", "TOURNAMENT_WARNING")) for ln in lines)
    ineligible.write_text("{}")
    published.fail_put_on = "tournament/index.json"
    code, lines = go(Options(season=2026, week=10, publish_only=True, artifact="tournament"), store, NoApi(), published)
    assert code == 1 and lines[-1].startswith("TOURNAMENT_FAILURE: season=2026 week=10: PublishError: upload of cbb/tournament/index.json failed")


def test_publish_only_all_keeps_the_weekly_policy_rankings_fail_projection_warns(store, published, monkeypatch, ineligible):
    monkeypatch.setitem(tournament.RULES, 2026, RULES_2026)
    ineligible.write_text(json.dumps({"2026": [{"team": "No Such School", "reason": "typo"}]}))
    code, lines = go(Options(season=2026, week=10, publish_only=True, dry_run=True), store, NoApi(), published)
    assert code == 0 and published.puts == []
    assert any(ln.startswith("TOURNAMENT_WARNING season=2026 week=10: ") and "nothing was published" in ln for ln in lines)
    code, lines = go(Options(season=2026, week=10, publish_only=True), store, NoApi(), published)
    assert code == 0 and any(ln.startswith("TOURNAMENT_WARNING season=2026 week=10: ") and "ARE published" in ln for ln in lines)
    assert lines[-2] == "PUBLISH_OK season=2026 week=10 artifacts=rankings"
    published.fail_put_on = "rankings/index.json"
    code, lines = go(Options(season=2026, week=10, publish_only=True), store, NoApi(), published)
    assert code == 1 and lines[-1].startswith("PUBLISH_FAILURE: season 2026 week 10: upload of cbb/rankings/index.json failed")


def test_publish_only_tournament_for_a_season_without_rules_does_nothing_and_succeeds(store, published):
    code, lines = go(Options(season=2026, week=10, publish_only=True, artifact="tournament"), store, NoApi(), published)
    assert code == 0 and published.puts == []
    assert lines[-2] == "PUBLISH_OK season=2026 week=10 artifacts=none (season 2026 has no tournament rules: no projection)"
    assert not any(ln.startswith(("TOURNAMENT_WARNING", "TOURNAMENT_FAILURE")) for ln in lines)


def test_publish_only_dry_run_lists_the_keys_and_uploads_nothing(store, published, monkeypatch):
    monkeypatch.setitem(tournament.RULES, 2026, RULES_2026)
    code, lines = go(Options(season=2026, weeks=(10, 11), publish_only=True, dry_run=True), store, NoApi(), None)  # no R2 needed
    text = "\n".join(lines)
    assert code == 0 and published.puts == []
    for key in ("cbb/rankings/2026/week-10.json", "cbb/tournament/2026/week-10.json", "cbb/tournament/2026/week-11.json", "cbb/tournament/index.json"):
        assert key in text
    assert "WEEKLY_DRY_RUN season=2026 week=11 publish-only artifacts=rankings,tournament" in lines
    assert lines[-1] == "PUBLISH_DONE season=2026 weeks=10-11 artifact=all (dry run: nothing published)"
    assert "PUBLISH_OK" not in text
    code, lines = go(Options(season=2026, week=10, publish_only=True, artifact="tournament", dry_run=True), store, NoApi(), None)
    assert code == 0 and "cbb/rankings/" not in "\n".join(lines) and "cbb/tournament/2026/week-10.json" in "\n".join(lines)


def test_publish_only_staging_reads_ratings_staging_and_writes_the_staging_prefix(store, rules):
    assert go(Options(season=2026, week=10, staging=True), store, season_2026_api(), None)[0] == 0
    s3 = FakeS3()
    opts = Options(season=2026, week=10, staging=True, publish_staging=True, publish_only=True, artifact="tournament")
    code, lines = go(opts, store, NoApi(), s3)
    assert code == 0 and s3.puts == ["cbb-staging/tournament/2026/week-10.json", "cbb-staging/tournament/index.json"]
    # production has no ratings for the week: the same command without --staging fails
    code, lines = go(Options(season=2026, week=10, publish_only=True, artifact="tournament"), store, NoApi(), s3)
    assert code == 1 and "no stored ratings in ratings" in lines[-1]


def test_publish_only_refuses_weeks_that_are_not_publishable_and_unknown_seasons(store, published):
    code, lines = go(Options(season=2026, week=25, publish_only=True), store, NoApi(), published)
    assert code == 2 and lines[-1].startswith("WEEKLY_FAILURE: weeks 25-25 are not publishable")
    code, lines = go(Options(season=2027, week=1, publish_only=True), store, NoApi(), published, today=MONDAY_2026_11_23)
    assert code == 2 and "season 2027 has no seasons row" in lines[-1]
    assert published.puts == []


def test_publish_only_without_r2_configured_is_a_publish_failure(store, published):
    code, lines = go(Options(season=2026, week=10, publish_only=True, artifact="tournament"), store, NoApi(), None)
    assert code == 1 and lines[-1].startswith("PUBLISH_FAILURE: R2 is not configured")


def test_publish_only_through_the_command_line(store, published, monkeypatch, capsys):
    monkeypatch.setitem(tournament.RULES, 2026, RULES_2026)
    argv = ["--season", "2026", "--weeks", "10-11", "--publish-only", "--artifact", "tournament"]
    assert main.main(argv, store=store, api=NoApi(), r2=(published, BUCKET), today=AFTER_2026) == 0
    assert len(published.puts) == 4 and all("tournament" in k for k in published.puts)
    assert "PUBLISH_DONE season=2026 weeks=10-11 artifact=tournament" in capsys.readouterr().out


def test_parse_publish_only_options():
    o = main.parse_options(["--season", "2027", "--all-weeks", "--publish-only", "--artifact", "tournament", "--dry-run"])
    assert (o.publish_only, o.artifact, o.all_weeks, o.dry_run, o.publishes, o.prefix) == (True, "tournament", True, True, False, "cbb/")
    o = main.parse_options(["--season", "2027", "--week", "3", "--publish-only"])
    assert (o.publish_only, o.artifact, o.publishes) == (True, "all", True)
    o = main.parse_options(["--season", "2027", "--weeks", "1-3", "--publish-only", "--staging", "--publish-staging"])
    assert (o.table, o.prefix, o.publishes) == ("ratings_staging", "cbb-staging/", True)
    assert main.parse_options([]).publish_only is False and main.parse_options([]).artifact == "all"


@pytest.mark.parametrize("argv", [
    ["--publish-only"],                                                   # needs a season and weeks
    ["--season", "2027", "--publish-only"],
    ["--week", "3", "--publish-only"],
    ["--season", "2027", "--week", "3", "--artifact", "tournament"],     # --artifact is a publish-only option
    ["--season", "2027", "--week", "3", "--publish-only", "--artifact", "rankings"],
    ["--season", "2027", "--week", "3", "--publish-only", "--staging"],  # would publish nothing
])
def test_invalid_publish_only_combinations_exit_2(argv):
    with pytest.raises(SystemExit) as exc:
        main.parse_options(argv)
    assert exc.value.code == 2
