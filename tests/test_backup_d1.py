"""scripts/backup_d1.py (fake HTTP session + tests/fake_s3.py; no network) and d1-backup.yml."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
import requests
import yaml

from scripts import backup_d1
from tests.fake_s3 import FakeS3

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "d1-backup.yml"
ENV = {
    "CLOUDFLARE_ACCOUNT_ID": "acct", "CLOUDFLARE_D1_DATABASE_ID": "dbid", "CLOUDFLARE_API_TOKEN": "tok-secret",
}
NOW = datetime(2026, 12, 16, 11, 25, tzinfo=timezone.utc)
KEY = "backups/cbb-d1/2026-12-16.sql"
EXPORT_URL = "https://api.cloudflare.com/client/v4/accounts/acct/d1/database/dbid/export"
SIGNED = "https://signed.example/dump.sql?X-Amz-Signature=sig-secret"
DUMP = b"PRAGMA defer_foreign_keys=TRUE;\nCREATE TABLE games (id INTEGER);\n"


class BackupS3(FakeS3):
    """FakeS3 plus the two calls the backup needs."""

    def __init__(self, *args, head_size: int | None = None, fail_delete: bool = False, **kwargs):
        super().__init__(*args, **kwargs)
        self.head_size, self.fail_delete, self.deleted = head_size, fail_delete, []

    def head_object(self, *, Bucket, Key):
        assert Bucket == "test-bucket"
        return {"ContentLength": self.head_size if self.head_size is not None else len(self.objects[Key])}

    def delete_object(self, *, Bucket, Key):
        assert Bucket == "test-bucket"
        if self.fail_delete:
            raise RuntimeError("simulated delete failure")
        self.deleted.append(Key)
        del self.objects[Key]
        return {}


class Resp:
    def __init__(self, status=200, payload=None, content=b"", headers=None):
        self.status_code, self._payload, self.content, self.headers = status, payload, content, headers or {}

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def polling(bookmark="bm-1", status="active"):
    return Resp(200, {"success": True, "errors": [], "result": {"at_bookmark": bookmark, "status": status}})


def complete(filename="cbb-rankings.sql"):
    return Resp(200, {"success": True, "errors": [], "result": {
        "at_bookmark": "bm-2", "status": "complete", "messages": ["Generated cbb-rankings.sql"],
        "result": {"filename": filename, "signed_url": SIGNED}}})


class Session:
    def __init__(self, posts, download=None):
        self.posts, self.download = list(posts), download or Resp(200, content=DUMP)
        self.post_calls, self.get_calls = [], []

    def post(self, url, json=None, headers=None, timeout=None):
        self.post_calls.append({"url": url, "json": json, "headers": headers})
        item = self.posts.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def get(self, url, timeout=None, **kwargs):
        self.get_calls.append({"url": url, "kwargs": kwargs})
        if isinstance(self.download, Exception):
            raise self.download
        return self.download


def run(session, s3, argv=(), env=ENV, clock=None):
    sleeps = []
    code = backup_d1.main(list(argv), session=session, s3=s3, bucket="test-bucket", env=dict(env), now=NOW,
                          sleep=sleeps.append, clock=clock or (lambda: 0.0))
    return code, sleeps


def dated(n, start=(2026, 1, 1)):
    base = datetime(*start, tzinfo=timezone.utc).toordinal()
    return [f"backups/cbb-d1/{datetime.fromordinal(base + 7 * i).strftime('%Y-%m-%d')}.sql" for i in range(n)]


# -- happy path and polling -------------------------------------------------------------------------

def test_happy_path_exports_downloads_uploads_and_verifies(capsys):
    session, s3 = Session([complete()]), BackupS3()
    code, _ = run(session, s3)
    out = capsys.readouterr().out
    assert code == 0
    assert s3.objects[KEY] == DUMP and s3.content_types[KEY] == "application/sql" and s3.puts == [KEY]
    assert f"BACKUP_OK key={KEY} size={len(DUMP)}" in out.splitlines()
    call = session.post_calls[0]
    assert call["url"] == EXPORT_URL and call["json"] == {"output_format": "polling"}
    assert call["headers"]["Authorization"] == "Bearer tok-secret"
    assert session.get_calls[0]["url"] == SIGNED and "headers" not in session.get_calls[0]["kwargs"]
    assert "tok-secret" not in out and "sig-secret" not in out  # neither the token nor the signed URL is printed


def test_polls_with_the_current_bookmark_until_the_signed_url():
    session = Session([polling("bm-1"), polling("bm-2"), complete()])
    code, sleeps = run(session, BackupS3())
    assert code == 0 and len(session.post_calls) == 3 and sleeps == [2.0, 2.0]
    assert [c["json"] for c in session.post_calls] == [
        {"output_format": "polling"},
        {"output_format": "polling", "current_bookmark": "bm-1"},
        {"output_format": "polling", "current_bookmark": "bm-2"},
    ]


def test_transient_errors_are_retried_with_backoff():
    session = Session([Resp(503, {"success": False, "errors": [{"code": 7500, "message": "overloaded"}]}),
                       requests.ConnectionError("reset"),
                       Resp(429, {"success": False, "errors": []}, headers={"Retry-After": "7"}),
                       complete()])
    code, sleeps = run(session, BackupS3())
    assert code == 0 and sleeps == [2.0, 4.0, 7.0]  # backoff, backoff, Retry-After


# -- failures exit non-zero -------------------------------------------------------------------------

@pytest.mark.parametrize("posts", [
    [Resp(403, {"success": False, "errors": [{"code": 10000, "message": "Authentication error"}]})],
    [Resp(200, {"success": True, "result": {"status": "error", "error": "export failed"}})],
    [Resp(200, {"success": True, "result": ["unexpected"]})],
    [Resp(200, None)],
    [Resp(500, {"success": False, "errors": []})] * 7,  # retries exhausted
], ids=["auth", "status-error", "bad-shape", "not-json", "retries-exhausted"])
def test_export_failures_exit_non_zero_and_upload_nothing(posts, capsys):
    s3 = BackupS3({k: b"sql" for k in dated(3)})
    code, _ = run(Session(posts), s3)
    out = capsys.readouterr().out
    assert code == 1 and "BACKUP_FAILURE: " in out and "BACKUP_OK" not in out
    assert s3.puts == [] and s3.deleted == []
    assert "tok-secret" not in out


def test_polling_gives_up_after_the_timeout(capsys):
    ticks = iter([0.0] + [10.0 * i for i in range(1, 100)])
    session = Session([polling() for _ in range(50)])
    code, _ = run(session, BackupS3(), argv=["--timeout", "25"], clock=lambda: next(ticks))
    assert code == 1 and "did not finish within 25s" in capsys.readouterr().out


@pytest.mark.parametrize("download", [Resp(403), Resp(200, content=b""), requests.ConnectionError(SIGNED)],
                         ids=["http", "empty", "network"])
def test_download_failures_exit_non_zero(download, capsys):
    s3 = BackupS3()
    code, _ = run(Session([complete()], download=download), s3)
    out = capsys.readouterr().out
    assert code == 1 and "BACKUP_FAILURE" in out and s3.puts == [] and "sig-secret" not in out


def test_a_size_mismatch_after_upload_fails(capsys):
    code, _ = run(Session([complete()]), BackupS3(head_size=3))
    out = capsys.readouterr().out
    assert code == 1 and "BACKUP_FAILURE" in out and "BACKUP_OK" not in out


def test_an_upload_failure_fails():
    code, _ = run(Session([complete()]), BackupS3(fail_put_on="cbb-d1"))
    assert code == 1


def test_missing_configuration_fails_before_any_export(capsys):
    session = Session([])
    code, _ = run(session, BackupS3(), env={k: v for k, v in ENV.items() if k != "CLOUDFLARE_API_TOKEN"})
    assert code == 1 and session.post_calls == [] and "CLOUDFLARE_API_TOKEN" in capsys.readouterr().out
    session = Session([])
    code = backup_d1.main([], session=session, env=dict(ENV), now=NOW)  # no R2_* variables
    assert code == 1 and session.post_calls == []


def test_usage_errors_exit_2():
    assert backup_d1.main(["--keep", "0"], session=Session([]), s3=BackupS3(), bucket="test-bucket", env=dict(ENV)) == 2


# -- pruning ---------------------------------------------------------------------------------------

FOREIGN = {
    "backups/d1/2020-01-01.sql": b"football",            # football's own backups
    "backups/d1/2026-12-16.sql": b"football",
    "rankings/2026/week-01.json": b"{}",                  # football's artifacts
    "cbb/rankings/latest.json": b"{}",
    "wbb/rankings/latest.json": b"{}",
    "backups/cbb-d1/notes.txt": b"hand-made",             # under the prefix but not a dated backup
    "backups/cbb-d1/2020-01-01.sql.partial": b"x",
    "backups/cbb-d1-old/2020-01-01.sql": b"x",
}


def test_prune_keeps_the_newest_26_and_touches_nothing_else(capsys):
    old = dated(30)  # Jan 2026 onwards, all older than NOW
    s3 = BackupS3({**{k: b"sql" for k in old}, **FOREIGN}, page_size=7)  # several listing pages
    code, _ = run(Session([complete()]), s3)
    assert code == 0
    kept = sorted(k for k in s3.objects if k.startswith("backups/cbb-d1/") and backup_d1.KEY_RE.fullmatch(k))
    assert len(kept) == 26 and KEY in kept and kept == sorted([KEY] + old[-25:])
    assert sorted(s3.deleted) == old[:5]
    for key, body in FOREIGN.items():
        assert s3.objects[key] == body
    assert set(s3.listings) == {"backups/cbb-d1/"}
    assert "Deleted 5 backup(s)" in capsys.readouterr().out


def test_prune_ignores_foreign_keys_even_when_the_listing_ignores_the_prefix():
    s3 = BackupS3({**{k: b"sql" for k in dated(27)}, **FOREIGN}, ignore_prefix=True)
    deleted = backup_d1.prune_backups(s3, "test-bucket", 26)
    assert deleted == dated(27)[:1] and all(k in s3.objects for k in FOREIGN)


def test_prune_never_deletes_the_backup_just_written():
    future = [f"backups/cbb-d1/2099-01-{d:02d}.sql" for d in range(1, 4)]
    s3 = BackupS3({k: b"sql" for k in future + [KEY]})
    assert backup_d1.prune_backups(s3, "test-bucket", 2, protect=KEY) == ["backups/cbb-d1/2099-01-01.sql"]
    assert KEY in s3.objects


def test_nothing_to_prune(capsys):
    code, _ = run(Session([complete()]), BackupS3({k: b"sql" for k in dated(3)}))
    assert code == 0 and "No backups beyond the newest 26" in capsys.readouterr().out


def test_a_prune_failure_after_the_upload_fails_the_run(capsys):
    s3 = BackupS3({k: b"sql" for k in dated(30)}, fail_delete=True)
    code, _ = run(Session([complete()]), s3)
    out = capsys.readouterr().out
    assert code == 1 and f"BACKUP_OK key={KEY}" in out and "pruning failed" in out and s3.objects[KEY] == DUMP


def test_upload_refuses_a_key_outside_the_prefix():
    with pytest.raises(backup_d1.BackupError):
        backup_d1.upload_backup(BackupS3(), "test-bucket", "backups/d1/2026-12-16.sql", DUMP)


def test_the_key_is_the_utc_date():
    assert backup_d1.backup_key(datetime(2026, 12, 16, 23, 30, tzinfo=timezone.utc)) == KEY
    assert backup_d1.PREFIX == "backups/cbb-d1/" and backup_d1.KEEP == 26


# -- the workflow ----------------------------------------------------------------------------------

def load():
    text = WORKFLOW.read_text()
    doc = yaml.safe_load(text)
    doc["on"] = doc.pop(True)
    return text, doc


def test_backup_workflow_structure():
    text, doc = load()
    assert doc["on"]["schedule"] == [{"cron": "23 19 * * 3"}] and doc["on"]["workflow_dispatch"] is None
    assert doc["permissions"] == {"contents": "read"}
    assert doc["concurrency"] == {"group": "weekly-rankings", "cancel-in-progress": False}
    assert list(doc["jobs"]) == ["gate", "backup", "worker-missed"]
    gate, backup, missed = (doc["jobs"][n] for n in ("gate", "backup", "worker-missed"))
    assert gate["permissions"] == {"actions": "read"}
    assert gate["steps"][0]["env"]["WORKFLOW_FILE"] == "d1-backup.yml" and gate["steps"][0]["env"]["SLOT_WEEKDAY"] == "3"
    assert backup["needs"] == "gate" and backup["if"] == "needs.gate.outputs.run == 'true'"
    assert "concurrency" not in backup and text.count("group: weekly-rankings") == 1
    step = next(s for s in backup["steps"] if s.get("name") == "Export D1 to R2")
    for name in ENV.keys() | {"R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET_NAME"}:
        assert step["env"][name] == "${{ secrets." + name + " }}"
    assert set(step["env"]) == ENV.keys() | {"R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET_NAME"}
    assert "CBBD" not in json.dumps(backup)
    assert "set -o pipefail" in step["run"] and "uv run --frozen python scripts/backup_d1.py 2>&1 | tee backup.log" in step["run"]
    assert missed["needs"] == ["gate", "backup"]
    assert missed["if"] == "${{ always() && needs.gate.outputs.worker_missed == 'true' }}"
    assert "exit 1" in missed["steps"][0]["run"] and "::error::" in missed["steps"][0]["run"]
    for phrase in ("backups/cbb-d1/", "football", "BLOCKS every other query", "personal-site/scheduler",
                   "renaming it breaks the Worker", "Wednesdays at 11:23 UTC"):
        assert phrase in text
