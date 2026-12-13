"""Contract tests for the weekly, staging, ratings-backfill and D1-backup workflows (text and parsed
YAML), and the fallback gate's shell logic (run with a fake `gh` and NOW_OVERRIDE)."""
import os
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"
D1_SECRETS = ("CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_D1_DATABASE_ID", "CLOUDFLARE_API_TOKEN")
R2_SECRETS = ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET_NAME")
NEW = ("weekly-update.yml", "test-week-run.yml", "backfill-ratings.yml")
# The job that does the work, by name: the gated workflows' first job is `gate`.
MAIN_JOB = {"weekly-update.yml": "weekly", "test-week-run.yml": "test_run", "backfill-ratings.yml": "backfill",
            "d1-backup.yml": "backup"}
# (script the main step runs, the log it tees to)
MAIN_SCRIPT = {"d1-backup.yml": ("scripts/backup_d1.py", "backup.log")}
GATED = {"weekly-update.yml": ("1", "weekly"), "d1-backup.yml": ("3", "backup")}  # date +%u weekday, main job


def load(name):
    text = (WORKFLOWS / name).read_text()
    doc = yaml.safe_load(text)
    doc["on"] = doc.pop(True)  # PyYAML reads the key `on` as True
    return text, doc


def main_job(doc):
    for name in MAIN_JOB.values():
        if name in doc["jobs"]:
            return doc["jobs"][name]
    raise KeyError(f"no main job among {list(doc['jobs'])}")


def steps(doc):
    return main_job(doc)["steps"]


def step(doc, name):
    return next(s for s in steps(doc) if s.get("name") == name)


def test_the_main_job_names_are_the_ones_the_workflows_use():
    for name, job in MAIN_JOB.items():
        assert job in load(name)[1]["jobs"], name


@pytest.mark.parametrize("name", NEW + ("d1-backup.yml",))
def test_common_hardening(name):
    text, doc = load(name)
    job = doc["jobs"][MAIN_JOB[name]]
    assert doc["permissions"] == {"contents": "read"}
    assert doc["concurrency"] == {"group": "weekly-rankings", "cancel-in-progress": False}
    assert job["timeout-minutes"] == 30 and job["runs-on"] == "ubuntu-latest"
    assert "|| true" not in text and "continue-on-error" not in text
    uses = [s["uses"] for s in job["steps"] if "uses" in s]
    assert uses == ["actions/checkout@v7", "actions/setup-python@v7", "astral-sh/setup-uv@v7"]
    assert step(doc, "Install dependencies")["run"] == "uv sync --frozen"
    for s in job["steps"]:
        run = s.get("run", "")
        assert "${{" not in run, f"expression interpolated inside run: in step {s.get('name')}"  # inputs and secrets go through env
        assert "uv run python" not in run and "uv sync\n" not in run
        assert "set -x" not in run
    script, log = MAIN_SCRIPT.get(name, ("main.py", "output.log"))
    main_step = next(s for s in job["steps"] if script in s.get("run", ""))
    assert "set -o pipefail" in main_step["run"] and f"| tee {log}" in main_step["run"]
    assert f"uv run --frozen python {script}" in main_step["run"]
    assert "inputs." not in "".join(s.get("run", "") for s in job["steps"])
    for other in doc["jobs"].values():  # the gate and worker-missed jobs too
        assert other.get("timeout-minutes") and other["runs-on"] == "ubuntu-latest"
        for s in other["steps"]:
            assert "${{" not in s.get("run", "") and "set -x" not in s.get("run", "")


@pytest.mark.parametrize("name", NEW)
def test_the_last_step_always_writes_the_markers_to_the_job_summary(name):
    _, doc = load(name)
    last = steps(doc)[-1]
    assert last["if"] == "always()" and "GITHUB_STEP_SUMMARY" in last["run"] and "output.log" in last["run"]
    for marker in ("PUBLISH_FAILURE", "MODEL_FAILURE", "PRIOR_FAILURE"):
        assert marker in last["run"]


def test_weekly_triggers_inputs_and_secrets():
    text, doc = load("weekly-update.yml")
    assert doc["on"]["schedule"] == [{"cron": "23 15 * * 1"}]  # gated fallback, Monday 15:23 UTC (the Worker starts it at 11:23)
    assert set(doc["on"]["workflow_dispatch"]["inputs"]) == {"season", "week"}
    assert all(not i["required"] for i in doc["on"]["workflow_dispatch"]["inputs"].values())
    env = step(doc, "Run weekly update")["env"]
    for name in ("CBBD_API_KEY",) + D1_SECRETS + R2_SECRETS:
        assert env[name] == "${{ secrets." + name + " }}"
    assert env["SEASON"] == "${{ inputs.season }}" and env["WEEK"] == "${{ inputs.week }}"
    assert "PERSONAL_SITE_DEPLOY_HOOK_URL" not in str(env)  # only the hook step sees it
    run = step(doc, "Run weekly update")["run"]
    assert "--season" in run and "--week" in run and "--staging" not in run and "--no-ingest" not in run


def test_deploy_hook_runs_only_after_a_publish_and_never_echoes_the_url():
    text, doc = load("weekly-update.yml")
    detect, hook = step(doc, "Detect a publish"), step(doc, "Trigger personal-site rebuild")
    assert "grep -q '^WEEKLY_OK ' output.log" in detect["run"] and "GITHUB_OUTPUT" in detect["run"]
    assert hook["if"] == "steps.published.outputs.published == 'true'"
    assert hook["env"] == {"DEPLOY_HOOK_URL": "${{ secrets.PERSONAL_SITE_DEPLOY_HOOK_URL }}"}
    assert text.count("PERSONAL_SITE_DEPLOY_HOOK_URL") == 4  # per league job: the secret reference and the not-set error message
    assert "echo \"$DEPLOY_HOOK_URL\"" not in hook["run"] and "echo $DEPLOY_HOOK_URL" not in hook["run"]
    assert "--fail" in hook["run"] and "--output /dev/null" in hook["run"]
    assert "ARE published" in hook["run"]  # a hook failure fails the job but says the artifacts stay published
    names = [s.get("name") for s in steps(doc)]
    assert names.index("Run weekly update") < names.index("Detect a publish") < names.index("Trigger personal-site rebuild")


def test_test_week_run_is_staging_only_unless_asked():
    _, doc = load("test-week-run.yml")
    assert "schedule" not in doc["on"]
    inputs = doc["on"]["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"season", "week", "publish_staging", "allow_missing_prior", "league"}
    assert inputs["season"]["required"] and inputs["week"]["required"]
    assert inputs["publish_staging"]["default"] is False and inputs["allow_missing_prior"]["default"] is False
    run = step(doc, "Run staging week")["run"]
    assert "args=(--staging --season" in run
    assert run.count("--publish-staging") == 1 and 'PUBLISH_STAGING" = "true"' in run
    assert "PERSONAL_SITE_DEPLOY_HOOK_URL" not in (WORKFLOWS / "test-week-run.yml").read_text()
    assert "curl" not in run


def test_backfill_ratings_is_a_dry_run_in_staging_by_default():
    text, doc = load("backfill-ratings.yml")
    assert "schedule" not in doc["on"]
    inputs = doc["on"]["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"season", "weeks", "destination", "apply", "allow_missing_prior", "publish_only", "league"}
    assert inputs["apply"]["default"] is False and inputs["destination"]["default"] == "staging"
    assert inputs["publish_only"]["default"] == "no" and inputs["publish_only"]["options"] == ["no", "all", "tournament"]
    assert inputs["destination"]["options"] == ["staging", "staging-published", "production"]
    run = step(doc, "Backfill ratings")["run"]
    assert "--no-ingest" in run and "--dry-run" in run and 'APPLY" != "true"' in run
    assert "CBBD_API_KEY" not in text  # ratings-only: no API calls
    assert "--all-weeks" in run and "--weeks" in run


@pytest.mark.parametrize("name", ["backfill-ratings.yml", "backfill-games.yml", "test-week-run.yml"])
def test_manual_workflows_remind_the_operator_about_the_shared_concurrency_group_first(name):
    _, doc = load(name)
    first = steps(doc)[0]
    assert "uses" not in first and first["name"].startswith("Reminder")
    assert "::notice" in first["run"] and "weekly-rankings" in first["run"] and "Monday" in first["run"]
    assert "replaces an older waiting one" in first["run"]


def test_weekly_workflow_documents_the_one_pending_run_limitation_and_surfaces_warnings():
    text, doc = load("weekly-update.yml")
    assert "ONE pending run per group" in text and "cancels an older pending one" in text
    assert "Only one run can wait in the group" in text
    run = steps(doc)[-1]["run"]
    for marker in ("CATCHUP_FAILURE", "WEEKLY_WARNING", "TOURNAMENT_WARNING"):
        assert marker in run
    assert "::warning::" in run
    assert text.count("cancel-in-progress: false") == 1 and doc["concurrency"]["group"] == "weekly-rankings"


def test_backfill_ratings_publish_only_is_opt_in_and_still_a_dry_run_by_default():
    text, doc = load("backfill-ratings.yml")
    main_step = step(doc, "Backfill ratings")
    run = main_step["run"]
    assert main_step["env"]["PUBLISH_ONLY"] == "${{ inputs.publish_only }}"
    assert 'if [ "$PUBLISH_ONLY" = "no" ]; then' in run  # the default keeps the ratings backfill command
    assert 'args=(--season "$SEASON" --no-ingest)' in run
    assert 'args=(--season "$SEASON" --publish-only --artifact "$PUBLISH_ONLY")' in run
    assert run.count("--dry-run") == 1 and run.index("--publish-only") < run.index("--dry-run")  # one dry-run switch for both modes
    assert '"$DESTINATION" = "staging" ]' in run and "exit 2" in run  # plain staging publishes nothing
    assert "curl" not in text and "PERSONAL_SITE_DEPLOY_HOOK_URL" not in text  # no deploy hook here
    summary = steps(doc)[-1]["run"]
    for marker in ("PUBLISH_OK", "PUBLISH_DONE", "TOURNAMENT_WARNING", "TOURNAMENT_FAILURE"):
        assert marker in summary


def test_the_tournament_warning_never_gates_the_deploy_hook_and_is_surfaced():
    text, doc = load("weekly-update.yml")
    detect = step(doc, "Detect a publish")["run"]
    assert "TOURNAMENT" not in detect  # the hook keys on WEEKLY_OK alone
    summary = steps(doc)[-1]["run"]
    assert "grep -hE '^(WEEKLY_WARNING|TOURNAMENT_WARNING)' output.log | sed 's/^/::warning::/'" in summary
    _, staging = load("test-week-run.yml")
    assert "TOURNAMENT_WARNING" in steps(staging)[-1]["run"]


def test_the_workflow_marker_lists_use_the_names_main_defines():
    import main
    assert (main.TOURNAMENT_WARNING_MARKER, main.TOURNAMENT_FAILURE_MARKER) == ("TOURNAMENT_WARNING", "TOURNAMENT_FAILURE")
    assert (main.PUBLISH_OK_MARKER, main.PUBLISH_DONE_MARKER, main.OK_MARKER) == ("PUBLISH_OK", "PUBLISH_DONE", "WEEKLY_OK")


# -- the fallback gate (weekly-update.yml and d1-backup.yml) --------------------------------------------

FAKE_GH = r"""#!/bin/bash
# Records its arguments; answers like `gh api ... --jq .total_count` from RUNS (successful
# workflow_dispatch run creation times), or fails (GH_FAIL), or prints GH_OUT verbatim.
printf '%s\n' "$*" >> "$GH_LOG"
if [ -n "$GH_FAIL" ]; then echo "gh: HTTP 502" >&2; exit 1; fi
if [ -n "$GH_OUT" ]; then echo "$GH_OUT"; exit 0; fi
created=${2##*created=%3E%3D}; created=${created%%&*}
n=0
for t in $RUNS; do if [[ ! "$t" < "$created" ]]; then n=$((n + 1)); fi; done
echo "$n"
"""


def gate_step(name):
    return load(name)[1]["jobs"]["gate"]["steps"][0]


def run_gate(tmp_path, name, *, now, event="schedule", runs=(), gh_fail=False, gh_out="", weekday=None):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "gh").write_text(FAKE_GH)
    (bin_dir / "gh").chmod(0o755)
    out, log = tmp_path / "out", tmp_path / "gh.log"
    out.write_text(""), log.write_text("")
    s = gate_step(name)
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}", "GITHUB_OUTPUT": str(out), "GH_LOG": str(log),
        "EVENT_NAME": event, "REPO": "owner/repo", "GH_TOKEN": "fake", "NOW_OVERRIDE": now,
        "WORKFLOW_FILE": s["env"]["WORKFLOW_FILE"], "SLOT_WEEKDAY": weekday or s["env"]["SLOT_WEEKDAY"],
        "RUNS": " ".join(runs), "GH_FAIL": "1" if gh_fail else "", "GH_OUT": gh_out,
    }
    # GitHub runs `run:` scripts with bash -e -o pipefail.
    proc = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", s["run"]],
                          env=env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr  # the gate never fails
    outputs = dict(line.split("=", 1) for line in out.read_text().splitlines())
    return outputs, log.read_text().splitlines(), proc.stdout


def test_both_workflows_share_one_gate_script_and_wiring():
    runs = {name: gate_step(name)["run"] for name in GATED}
    assert len(set(runs.values())) == 1
    for name, (weekday, main) in GATED.items():
        _, doc = load(name)
        gate = doc["jobs"]["gate"]
        assert list(doc["jobs"])[0] == "gate" and list(doc["jobs"])[-1] == "worker-missed"
        assert gate["permissions"] == {"actions": "read"} and "needs" not in gate
        assert set(gate["outputs"]) == {"run", "worker_missed", "slot"}
        env = gate["steps"][0]["env"]
        assert env["GH_TOKEN"] == "${{ github.token }}" and env["EVENT_NAME"] == "${{ github.event_name }}"
        assert env["REPO"] == "${{ github.repository }}" and env["WORKFLOW_FILE"] == name and env["SLOT_WEEKDAY"] == weekday
        assert doc["jobs"][main]["needs"] == "gate" and doc["jobs"][main]["if"] == "needs.gate.outputs.run == 'true'"
        missed = doc["jobs"]["worker-missed"]
        assert missed["if"] == "${{ always() && needs.gate.outputs.worker_missed == 'true' }}"
        assert set(missed["needs"]) == set(doc["jobs"]) - {"worker-missed"}
        assert "::error::" in missed["steps"][0]["run"] and missed["steps"][0]["run"].rstrip().endswith("exit 1")
        assert "permissions" not in doc["jobs"][main]  # only the gate gets actions: read
    assert "?event=workflow_dispatch&status=success&created=%3E%3D${SLOT}&per_page=1\" --jq '.total_count'" in runs["d1-backup.yml"]


@pytest.mark.parametrize("name", list(GATED))
def test_a_manual_dispatch_is_never_gated(tmp_path, name):
    outputs, gh_calls, _ = run_gate(tmp_path, name, now="2026-12-14T15:23:00Z", event="workflow_dispatch")
    assert outputs == {"run": "true", "worker_missed": "false"} and gh_calls == []


@pytest.mark.parametrize("name, now, slot", [
    ("weekly-update.yml", "2026-12-14T15:23:00Z", "2026-12-14T11:23:00Z"),   # Monday fallback
    ("d1-backup.yml", "2026-12-16T19:23:00Z", "2026-12-16T11:23:00Z"),       # Wednesday fallback
])
def test_a_successful_worker_run_since_the_slot_skips_the_fallback(tmp_path, name, now, slot):
    outputs, gh_calls, _ = run_gate(tmp_path, name, now=now, runs=[slot.replace("11:23:00", "11:23:41")])
    assert outputs == {"slot": slot, "run": "false", "worker_missed": "false"}
    assert gh_calls == [f"api repos/owner/repo/actions/workflows/{name}/runs?event=workflow_dispatch&status=success"
                        f"&created=%3E%3D{slot}&per_page=1 --jq .total_count"]


@pytest.mark.parametrize("runs", [(), ("2026-12-07T11:24:00Z",), ("2026-12-14T11:22:59Z",)],
                         ids=["none", "last-week", "before-the-slot"])
def test_no_worker_run_since_the_slot_runs_and_flags_the_miss(tmp_path, runs):
    outputs, _, stdout = run_gate(tmp_path, "weekly-update.yml", now="2026-12-14T15:23:00Z", runs=runs)
    assert outputs == {"slot": "2026-12-14T11:23:00Z", "run": "true", "worker_missed": "true"}
    assert "::warning::No Worker run found since 2026-12-14T11:23:00Z" in stdout


@pytest.mark.parametrize("kwargs", [{"gh_fail": True}, {"gh_out": "null"}, {"gh_out": "HTTP 404"}],
                         ids=["api-error", "null", "garbage"])
def test_an_api_error_fails_open(tmp_path, kwargs):
    outputs, _, stdout = run_gate(tmp_path, "d1-backup.yml", now="2026-12-16T19:23:00Z", **kwargs)
    assert outputs == {"slot": "2026-12-16T11:23:00Z", "run": "true", "worker_missed": "true"}
    assert "::warning::" in stdout


def _expected_slot(now, weekday):
    from datetime import datetime, timedelta, timezone
    t = datetime.fromisoformat(now.replace("Z", "+00:00"))
    for back in range(8):
        d = (t - timedelta(days=back)).replace(hour=11, minute=23, second=0, microsecond=0)
        if d.isoweekday() == weekday and d <= t:
            return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.mark.parametrize("weekday", range(1, 8))
@pytest.mark.parametrize("now", [
    "2026-12-14T11:22:59Z", "2026-12-14T11:23:00Z", "2026-12-14T15:23:00Z",  # a Monday around 11:23
    "2026-12-15T00:00:00Z", "2026-12-16T19:23:00Z", "2026-12-17T11:23:01Z",
    "2026-12-18T23:59:59Z", "2026-12-19T06:00:00Z", "2026-12-20T11:22:00Z", "2027-01-01T12:00:00Z",
])
def test_the_slot_is_the_most_recent_weekday_at_11_23_utc(tmp_path, weekday, now):
    outputs, _, _ = run_gate(tmp_path, "weekly-update.yml", now=now, weekday=str(weekday), runs=())
    assert outputs["slot"] == _expected_slot(now, weekday)


def test_slot_examples():
    assert _expected_slot("2026-12-14T11:22:59Z", 1) == "2026-12-07T11:23:00Z"  # Monday before 11:23: last Monday
    assert _expected_slot("2026-12-14T11:23:00Z", 1) == "2026-12-14T11:23:00Z"
    assert _expected_slot("2026-12-16T19:23:00Z", 3) == "2026-12-16T11:23:00Z"
    assert _expected_slot("2026-12-15T09:00:00Z", 3) == "2026-12-09T11:23:00Z"
