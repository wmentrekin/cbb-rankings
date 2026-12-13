"""League-keyed configuration outside the store: the model config, R2 prefixes, tournament
rules and ineligible teams, the games backfill, the ingest CLI and the workflows."""
import dataclasses
import json
from datetime import date
from pathlib import Path

import pytest
import yaml

from artifacts import r2, tournament
from artifacts.r2 import PublishError, RankingsPublisher, TournamentPublisher, normalize_prefix, prefix_for
from artifacts.tournament import RULES, WOMEN_RULES, TournamentError, load_ineligible, rules_for
from database.league import league_store
from ingest import overrides as ov
from ingest import run as ingest_run
from ingest import weeks
from ingest.espn import EspnSource
from model import config as config_module
from model.config import BASKETBALL_DEFAULT, WOMEN_DEFAULT, ModelConfig, config_for
from scripts import backfill_games as bf
from tests.espn_fakes import FakeEspn
from tests.fake_s3 import FakeS3
from tests.fakes import load

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"
D1_SECRETS = ("CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_D1_DATABASE_ID", "CLOUDFLARE_API_TOKEN")
R2_SECRETS = ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET_NAME")


@pytest.fixture(autouse=True)
def small_opening_day(monkeypatch):
    original = weeks.compute_anchor_monday
    monkeypatch.setattr(ingest_run, "compute_anchor_monday", lambda dates: original(dates, min_games=3))


# -- model config ------------------------------------------------------------------------------------

def test_the_womens_config_differs_from_the_mens_only_in_the_target_gap():
    differing = {f.name for f in dataclasses.fields(ModelConfig) if getattr(WOMEN_DEFAULT, f.name) != getattr(BASKETBALL_DEFAULT, f.name)}
    assert differing == {"target_gap_for_median"}
    assert set(config_module.WOMEN_OVERRIDES) == {"target_gap_for_median"}
    # Half the median winning margin of the rated D-I vs D-I games of 2025-26 (12 points, 5,479 games), football's proportion.
    assert WOMEN_DEFAULT.target_gap_for_median == 6.0 and BASKETBALL_DEFAULT.target_gap_for_median == 5.0
    assert (WOMEN_DEFAULT.prior_fade_weeks, WOMEN_DEFAULT.prior_fade_scale) == (10, 1050)  # conference play starts in week 9 too
    assert WOMEN_DEFAULT.solver == "OSQP" and WOMEN_DEFAULT.fallback_solver == "CLARABEL"


def test_config_for_league():
    assert config_for() is BASKETBALL_DEFAULT and config_for("men") is BASKETBALL_DEFAULT and config_for("women") is WOMEN_DEFAULT
    with pytest.raises(ValueError):
        config_for("juniors")


# -- R2 prefixes ---------------------------------------------------------------------------------------

def test_prefixes_per_league():
    assert (prefix_for("men"), prefix_for("men", staging=True)) == ("cbb/", "cbb-staging/")
    assert (prefix_for("women"), prefix_for("women", staging=True)) == ("wbb/", "wbb-staging/")
    assert r2.ALLOWED_PREFIXES == {"cbb/", "cbb-staging/", "wbb/", "wbb-staging/"}
    with pytest.raises(PublishError):
        prefix_for("juniors")


@pytest.mark.parametrize("good", ["cbb", "cbb/", "cbb-staging", "cbb-staging/", "wbb", "wbb/", "wbb-staging", "wbb-staging/"])
def test_exactly_the_four_pipeline_prefixes_are_accepted(good):
    assert normalize_prefix(good) == good.rstrip("/") + "/"


@pytest.mark.parametrize("bad", ["rankings", "rankings/", "schedule/", "tournament/", "wbb-prod/", "cbb2/", "wbb/x/", "WBB/",
                                 "cfb/", "", "/", "../wbb/", "wbb//", "/wbb/"])
def test_footballs_and_every_other_prefix_is_refused(bad):
    with pytest.raises(PublishError):
        normalize_prefix(bad)
    with pytest.raises(PublishError):
        RankingsPublisher(FakeS3(), "test-bucket", bad)


def test_womens_keys_mirror_the_mens_layout():
    men, women = RankingsPublisher(None, "b"), RankingsPublisher(None, "b", "wbb/")
    for key in (men.week_key(2027, 4), men.season_latest_key(2027), men.latest_key, men.index_key):
        assert key.startswith("cbb/")
    assert women.week_key(2027, 4) == "wbb/rankings/2027/week-04.json" == men.week_key(2027, 4).replace("cbb/", "wbb/", 1)
    assert (women.season_latest_key(2027), women.latest_key, women.index_key) == (
        "wbb/rankings/2027/latest.json", "wbb/rankings/latest.json", "wbb/rankings/index.json")
    projection = TournamentPublisher(None, "b", "wbb-staging/")
    assert (projection.week_key(2027, 12), projection.index_key) == (
        "wbb-staging/tournament/2027/week-12.json", "wbb-staging/tournament/index.json")


def test_a_womens_publish_lists_and_writes_only_under_its_prefix():
    football = {"rankings/2026/week-05.json": b"fb", "schedule/2026.json": b"fb"}
    mens = {"cbb/rankings/2027/week-09.json": b"{}", "cbb/rankings/index.json": b"men"}
    s3 = FakeS3({**football, **mens}, ignore_prefix=True)  # a listing that returns every key in the bucket
    payload = {"season": 2027, "week": 4, "generated_at_utc": "x", "rankings": []}
    result = RankingsPublisher(s3, "test-bucket", "wbb/").publish(payload)
    assert all(k.startswith("wbb/") for k in s3.puts) and (result.latest_season, result.latest_week) == (2027, 4)
    assert s3.json("wbb/rankings/index.json")["seasons"] == [{"season": 2027, "weeks": [4]}]  # the men's week 9 is not ours
    assert {k: s3.objects[k] for k in {**football, **mens}} == {**football, **mens}


# -- tournament ----------------------------------------------------------------------------------------

def test_womens_tournament_rules_are_keyed_by_league():
    assert sorted(WOMEN_RULES) == [2027] and WOMEN_RULES is not RULES
    women = rules_for(2027, "women")
    assert women.as_format() == {"field": 76, "automatic": 32, "at_large": 44, "opening_round": 24}
    assert (women.opening_round_automatic, women.opening_round_at_large, women.seed_lines) == (12, 12, 16)
    assert rules_for(2026, "women") is None and rules_for(2028, "women") is None
    assert rules_for(2027) is RULES[2027] and rules_for(2027, "men") is RULES[2027]
    with pytest.raises(ValueError):
        rules_for(2027, "juniors")


def test_changing_one_leagues_rules_does_not_change_the_others(monkeypatch):
    monkeypatch.delitem(WOMEN_RULES, 2027)
    assert rules_for(2027, "women") is None and rules_for(2027) is not None
    monkeypatch.undo()
    monkeypatch.delitem(RULES, 2027)
    assert rules_for(2027) is None and rules_for(2027, "women") is not None


def test_the_shipped_womens_ineligible_file():
    entries = load_ineligible(2027, league="women")
    assert [e["team"] for e in entries] == ["Mercyhurst", "West Georgia", "New Haven", "West Florida"]
    assert all(set(e) == {"team", "reason"} and "Reclassifying from Division II" in e["reason"] for e in entries)
    assert load_ineligible(2026, league="women") == [] and load_ineligible(2028, league="women") == []
    assert set(json.loads(tournament.WOMEN_INELIGIBLE_FILE.read_text())) == {"2027"}
    # Exact stored spellings: each is the `location` of a team in ESPN's women's Division I list (teams.school).
    locations = set(load("espn_d1_locations_2027.json").values())
    assert len(locations) == 363 and {e["team"] for e in entries} <= locations
    # The same reclassifying institutions and timelines as the men's file; the men's APR bans are men's only.
    mens = {e["team"]: e["reason"] for e in load_ineligible(2027)}
    assert all(mens[e["team"]] == e["reason"] for e in entries)
    assert set(mens) - {e["team"] for e in entries} == {"Detroit Mercy", "Alabama A&M"}


def test_each_league_reads_its_own_ineligible_file(tmp_path, monkeypatch):
    men, women = tmp_path / "men.json", tmp_path / "women.json"
    men.write_text(json.dumps({"2027": [{"team": "A", "reason": "men"}]}))
    women.write_text(json.dumps({"2027": [{"team": "B", "reason": "women"}]}))
    monkeypatch.setattr(tournament, "INELIGIBLE_FILE", men)
    monkeypatch.setattr(tournament, "WOMEN_INELIGIBLE_FILE", women)
    assert load_ineligible(2027) == [{"team": "A", "reason": "men"}]
    assert load_ineligible(2027, league="women") == [{"team": "B", "reason": "women"}]
    women.write_text("not json")
    with pytest.raises(TournamentError):
        load_ineligible(2027, league="women")
    assert load_ineligible(2027) == [{"team": "A", "reason": "men"}]


# -- seasons -------------------------------------------------------------------------------------------

def test_the_womens_seasons_file():
    entries = json.loads(weeks.WOMEN_SEASONS_FILE.read_text())
    assert entries == {"2026": {"selection_sunday": "2026-03-15", "provisional": False},
                       "2027": {"selection_sunday": "2027-03-14", "provisional": False}}
    for season in entries:
        assert weeks.load_selection_sunday(int(season), league="women").weekday() == 6
    assert weeks.seasons_file() == weeks.SEASONS_FILE and weeks.seasons_file("women") == weeks.WOMEN_SEASONS_FILE
    assert weeks.SEASONS_FILE.name == "seasons.json" and "women" not in json.loads(weeks.SEASONS_FILE.read_text())
    with pytest.raises(ValueError):
        weeks.seasons_file("juniors")


# -- the games backfill and the ingest CLI ---------------------------------------------------------------

@pytest.fixture
def overrides_file(tmp_path, monkeypatch):
    path = tmp_path / "overrides.json"
    path.write_text('{"version": 1, "overrides": []}')
    monkeypatch.setattr(ov, "DEFAULT_OVERRIDES_PATH", path)
    return path


def report(out):
    return json.JSONDecoder().raw_decode(out[out.index("{"):])[0]


def counts(store, prefix=""):
    return {t: store.query(f"SELECT COUNT(*) AS n FROM {prefix}{t}")[0]["n"] for t in ("teams", "games", "seasons")}


def test_womens_backfill_dry_run_then_apply_spends_the_requests_once(store, capsys, overrides_file):
    fake = FakeEspn()
    source = EspnSource(fake)
    assert bf.main(["--league", "women", "--season", "2027"], store=store, client=source) == 0
    out = capsys.readouterr().out
    assert out.startswith("DRY RUN season=2027 league=women: fetching from ESPN's scoreboard feed") and "CBBD" not in out
    r = report(out)
    assert r["mode"] == "dry_run" and r["api_calls"] == fake.calls == 26
    assert (r["plan"]["games"]["new"], r["plan"]["teams"]["new"]) == (51, 54)
    assert r["estimated_rows_written"] == 54 + 3 * 51 + 2
    assert counts(store, "wbb_") == {"teams": 0, "games": 0, "seasons": 0}

    assert bf.main(["--league", "women", "--season", "2027", "--apply"], store=store, client=source) == 0
    out = capsys.readouterr().out
    assert "BACKFILL_APPLIED season=2027 league=women rows_written=" in out
    assert fake.calls == 26  # the apply reused the responses of this source
    assert counts(store, "wbb_") == {"teams": 54, "games": 51, "seasons": 1} and counts(store) == {"teams": 0, "games": 0, "seasons": 0}

    assert bf.main(["--league", "women", "--season", "2027", "--week", "4"], store=store, client=EspnSource(FakeEspn())) == 0
    week = report(capsys.readouterr().out)
    assert week["week"] == 4 and week["api_calls"] == 18 and week["plan"]["games"]["new"] == 0  # 10 + 7 days and the conferences


def test_womens_backfill_reports_a_schema_error_and_writes_nothing(store, capsys, overrides_file):
    fake = FakeEspn()
    del fake.event("401918852")["date"]
    assert bf.main(["--league", "women", "--season", "2027", "--apply"], store=store, client=EspnSource(fake)) == 1
    out = capsys.readouterr().out
    assert "BACKFILL_FAILED season=2027 league=women: EspnSchemaError: event 401918852: field 'date'" in out
    assert counts(store, "wbb_") == {"teams": 0, "games": 0, "seasons": 0}


def test_the_mens_backfill_line_is_unchanged(store, capsys, overrides_file):
    from tests.fakes import season_2026_api
    assert bf.main(["--season", "2026"], store=store, client=season_2026_api()) == 0
    out = capsys.readouterr().out
    assert out.startswith("DRY RUN season=2026: fetching from the CBBD API, which spends API calls from the shared monthly quota (full season: 4 calls).")
    assert "league" not in out


def test_ingest_cli_takes_a_league(monkeypatch, capsys, tmp_path, overrides_file):
    from database.local import LocalStore
    local = LocalStore(":memory:")
    monkeypatch.setattr(ingest_run, "get_store", lambda: local)
    monkeypatch.setattr(ingest_run, "default_client", lambda league="men": EspnSource(FakeEspn()) if league == "women" else None)
    assert ingest_run.main(["season", "2027", "--league", "women"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] and out["rows_written"] == {"teams": 54, "seasons": 2, "games": 51}
    assert counts(local, "wbb_") == {"teams": 54, "games": 51, "seasons": 1} and counts(local) == {"teams": 0, "games": 0, "seasons": 0}


def test_default_client_per_league(monkeypatch):
    monkeypatch.setenv("CBBD_API_KEY", "proxy-injected")
    from ingest.http import CbbdClient
    assert isinstance(ingest_run.default_client(), CbbdClient) and isinstance(ingest_run.default_client("women"), EspnSource)
    monkeypatch.delenv("CBBD_API_KEY")
    assert isinstance(ingest_run.default_client("women"), EspnSource)  # the women's source needs no key
    with pytest.raises(RuntimeError, match="CBBD_API_KEY"):
        ingest_run.default_client("men")


# -- workflows -------------------------------------------------------------------------------------------

def load_workflow(name):
    text = (WORKFLOWS / name).read_text()
    doc = yaml.safe_load(text)
    doc["on"] = doc.pop(True)
    return text, doc


def named(job, name):
    return next(s for s in job["steps"] if s.get("name") == name)


def test_weekly_runs_the_two_leagues_as_separate_jobs_in_sequence():
    text, doc = load_workflow("weekly-update.yml")
    # `gate` (skips a fallback cron run the Worker already covered) and `worker-missed` (fails on purpose
    # when a fallback had to run) frame the two league jobs.
    assert list(doc["jobs"]) == ["gate", "weekly", "weekly-women", "worker-missed"]
    men, women = doc["jobs"]["weekly"], doc["jobs"]["weekly-women"]
    # The men's job depends only on the gate: nothing about the women's can block, delay or cancel it.
    assert men["needs"] == "gate" and men["if"] == "needs.gate.outputs.run == 'true'"
    # The women's job waits for the men's (one D1 writer at a time) and runs whatever the men's result was,
    # unless the gate skipped the run.
    assert women["needs"] == ["gate", "weekly"]
    assert women["if"] == "${{ !cancelled() && needs.gate.outputs.run == 'true' }}"
    assert women["runs-on"] == "ubuntu-latest" and women["timeout-minutes"] == 30
    # One concurrency group, at workflow level only: a job-level group would let one job's queueing replace the other.
    assert doc["concurrency"] == {"group": "weekly-rankings", "cancel-in-progress": False}
    assert "concurrency" not in men and "concurrency" not in women and text.count("group: weekly-rankings") == 1
    assert "continue-on-error" not in text and "|| true" not in text


def test_the_mens_weekly_job_does_not_name_a_league_and_keeps_its_command():
    _, doc = load_workflow("weekly-update.yml")
    run = named(doc["jobs"]["weekly"], "Run weekly update")["run"]
    assert 'uv run --frozen python main.py "${args[@]}" 2>&1 | tee output.log' in run and "--league" not in run
    assert "CBBD_API_KEY" in named(doc["jobs"]["weekly"], "Run weekly update")["env"]


def test_the_womens_weekly_job_runs_the_womens_league_without_the_cbbd_key():
    _, doc = load_workflow("weekly-update.yml")
    women = doc["jobs"]["weekly-women"]
    step = named(women, "Run weekly update (women)")
    assert 'uv run --frozen python main.py --league women "${args[@]}" 2>&1 | tee output.log' in step["run"]
    assert "set -o pipefail" in step["run"] and "--staging" not in step["run"] and "--no-ingest" not in step["run"]
    env = step["env"]
    assert "CBBD_API_KEY" not in env and "CBBD" not in json.dumps(women)
    for name in D1_SECRETS + R2_SECRETS:
        assert env[name] == "${{ secrets." + name + " }}"
    assert env["SEASON"] == "${{ inputs.season }}" and env["WEEK"] == "${{ inputs.week }}"
    assert [s["uses"] for s in women["steps"] if "uses" in s] == ["actions/checkout@v7", "actions/setup-python@v7", "astral-sh/setup-uv@v7"]
    for s in women["steps"]:
        assert "${{" not in s.get("run", "") and "inputs." not in s.get("run", "")


def test_the_deploy_hook_fires_when_either_league_published():
    _, doc = load_workflow("weekly-update.yml")
    for job in (doc["jobs"]["weekly"], doc["jobs"]["weekly-women"]):
        detect, hook = named(job, "Detect a publish"), named(job, "Trigger personal-site rebuild")
        assert "grep -q '^WEEKLY_OK ' output.log" in detect["run"]  # matches "WEEKLY_OK season=S week=W league=women" too
        assert hook["if"] == "steps.published.outputs.published == 'true'"
        assert hook["env"] == {"DEPLOY_HOOK_URL": "${{ secrets.PERSONAL_SITE_DEPLOY_HOOK_URL }}"}
        assert "--fail" in hook["run"] and "--output /dev/null" in hook["run"]
        last = job["steps"][-1]
        assert last["if"] == "always()" and "GITHUB_STEP_SUMMARY" in last["run"]
        for marker in ("WEEKLY_OK", "WEEKLY_NOOP", "INGEST_FAILURE", "PRIOR_FAILURE", "MODEL_FAILURE", "PUBLISH_FAILURE", "TOURNAMENT_WARNING"):
            assert marker in last["run"]
    import main
    line = f"{main.OK_MARKER} season=2027 week=4 league=women"
    assert line.startswith("WEEKLY_OK ")


@pytest.mark.parametrize("name, step_name, script", [
    ("backfill-games.yml", "Run backfill", "scripts/backfill_games.py"),
    ("backfill-ratings.yml", "Backfill ratings", "main.py"),
    ("test-week-run.yml", "Run staging week", "main.py"),
])
def test_manual_workflows_take_a_league_that_defaults_to_men(name, step_name, script):
    _, doc = load_workflow(name)
    league = doc["on"]["workflow_dispatch"]["inputs"]["league"]
    assert league["default"] == "men" and league["type"] == "choice" and league["options"] == ["men", "women"]
    step = named(next(iter(doc["jobs"].values())), step_name)
    assert step["env"]["LEAGUE"] == "${{ inputs.league }}"
    assert '[ -n "$LEAGUE" ] && args+=(--league "$LEAGUE")' in step["run"]
    assert step["run"].index("--league") < step["run"].index(f"python {script}")
    assert "inputs." not in step["run"]


def test_the_weekly_workflow_has_no_league_input_because_it_runs_both():
    _, doc = load_workflow("weekly-update.yml")
    assert set(doc["on"]["workflow_dispatch"]["inputs"]) == {"season", "week"}


def test_the_migrations_workflow_applies_every_file_including_the_womens_tables():
    text = (WORKFLOWS / "apply-migrations.yml").read_text()
    assert "npx wrangler@4 d1 migrations apply cbb-rankings --remote" in text and "0003" in text and "wbb_" in text


def test_the_stale_games_warning_is_surfaced_by_the_womens_job_and_the_manual_workflows():
    import main
    assert main.STALE_GAMES_MARKER == "STALE_GAMES_WARNING"
    text, doc = load_workflow("weekly-update.yml")
    women, men = doc["jobs"]["weekly-women"]["steps"][-1]["run"], doc["jobs"]["weekly"]["steps"][-1]["run"]
    assert "STALE_GAMES_WARNING" in women and "STALE_GAMES_WARNING" not in men  # the men's job text is unchanged
    assert "grep -hE '^(WEEKLY_WARNING|STALE_GAMES_WARNING|TOURNAMENT_WARNING)' output.log | sed 's/^/::warning::/'" in women
    assert "STALE" not in named(doc["jobs"]["weekly-women"], "Detect a publish")["run"]  # it never gates the hook
    for name in ("backfill-ratings.yml", "test-week-run.yml"):
        _, manual = load_workflow(name)
        assert "STALE_GAMES_WARNING" in next(iter(manual["jobs"].values()))["steps"][-1]["run"]
    assert "every fourth week" in text and "--full-ingest" in text
