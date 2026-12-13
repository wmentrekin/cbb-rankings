"""Back up the Cloudflare D1 database (men's and women's tables) to R2 as one SQL export.

    uv run --frozen python scripts/backup_d1.py
    uv run --frozen python scripts/backup_d1.py --keep 26 --timeout 900

Run by the "D1 Backup" workflow (.github/workflows/d1-backup.yml): started on Wednesdays by the
personal-site Worker, with a gated fallback cron, or dispatched by hand.

HOW
  1. POST {API_BASE}/accounts/{CLOUDFLARE_ACCOUNT_ID}/d1/database/{CLOUDFLARE_D1_DATABASE_ID}/export
     with {"output_format": "polling"} (Bearer CLOUDFLARE_API_TOKEN; database.d1's D1Config and
     conventions). While the export runs the response carries `result.at_bookmark`; the same request
     is sent again with {"output_format": "polling", "current_bookmark": <bookmark>} until the
     response carries `result.result.signed_url` (status "complete"). Gives up after --timeout s.
     Rate limits, 5xx and connection errors are retried (at most database.d1.MAX_RETRIES in a row).
  2. GET the signed URL (no Authorization header) to download the .sql dump. The URL is never printed.
  3. put_object to R2 at backups/cbb-d1/<YYYY-MM-DD>.sql (UTC date; a re-run the same day
     overwrites it) with the client artifacts.r2.r2_from_env() builds, then check the stored size
     with head_object.
  4. Delete keys named backups/cbb-d1/<YYYY-MM-DD>.sql beyond the newest --keep (26). Nothing
     outside that pattern is ever listed-and-deleted: the bucket is shared with football
     (its own backups/d1/, rankings/, schedule/) and this pipeline's cbb/ and wbb/ artifacts.

  Success prints `BACKUP_OK key=<key> size=<bytes>`. Any failure prints `BACKUP_FAILURE: <reason>`
  and exits 1 (a prune failure after a verified upload too, after the BACKUP_OK line); 2 is a usage
  error. The API token, the R2 credentials and the signed URL are never printed.

CAVEATS
  * A D1 export BLOCKS every other query to the database while it runs. The workflow shares the
    D1 writers' concurrency group (weekly-rankings), so it queues behind a pipeline run.
  * The export reads every row, which counts toward D1's daily rows-read limit.
  * The response shape (`result.at_bookmark`, `result.status`, `result.result.signed_url`,
    `result.error`, `result.messages`) is the one cfb-rankings' scripts/backup_d1.py confirmed on
    its first real run (2026-12-01). This script has not run against real D1 yet; parsing stays
    defensive and fails loudly, printing the unexpected response (it holds no secret), if
    Cloudflare changes it.

RESTORE (outline): download the .sql from R2 and apply it to an EMPTY D1 database, e.g.
    npx wrangler@4 d1 execute <database> --remote --file=<date>.sql
Never into the production database in place.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # `database`, `artifacts` when run as a file

import requests  # noqa: E402

from database.d1 import (  # noqa: E402
    API_BASE, BACKOFF_BASE, BACKOFF_CAP, CONNECT_TIMEOUT, MAX_RETRIES, READ_TIMEOUT, D1Config, D1Error,
    _retry_after, is_transient_error,
)

PREFIX = "backups/cbb-d1/"
KEEP = 26
KEY_RE = re.compile(r"^backups/cbb-d1/(\d{4}-\d{2}-\d{2})\.sql$")
D1_ENV_NAMES = ("CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_D1_DATABASE_ID", "CLOUDFLARE_API_TOKEN")  # D1Config.from_env's
OK_MARKER = "BACKUP_OK"
FAILURE_MARKER = "BACKUP_FAILURE"
DOWNLOAD_READ_TIMEOUT = 600
POLL_INTERVAL = 2.0
DEFAULT_TIMEOUT = 900.0


class BackupError(RuntimeError):
    """The export, download, upload or prune failed or returned something unexpected."""


def backup_key(now: datetime) -> str:
    return f"{PREFIX}{now.astimezone(timezone.utc).strftime('%Y-%m-%d')}.sql"


def _json(resp: Any) -> Any:
    try:
        return resp.json()
    except ValueError:
        return None


def _errors(payload: Any) -> tuple[int | None, str]:
    """(first error code, joined messages) of a Cloudflare envelope, including `result.error`."""
    if not isinstance(payload, dict):
        return None, ""
    errors = [e for e in payload.get("errors") or [] if isinstance(e, dict)]
    code = errors[0].get("code") if errors else None
    text = "; ".join(str(e.get("message", "")) for e in errors)
    result = payload.get("result")
    if isinstance(result, dict) and result.get("error"):
        text = (text + "; " if text else "") + str(result["error"])
    return code, text


def export_database(session: Any, config: D1Config, *,
                    sleep: Callable[[float], None] = time.sleep,
                    clock: Callable[[], float] = time.monotonic,
                    poll_interval: float = POLL_INTERVAL, timeout: float = DEFAULT_TIMEOUT,
                    max_retries: int = MAX_RETRIES) -> tuple[bytes, str | None]:
    """Run a polling export and download it. Returns (sql bytes, the filename Cloudflare gave)."""
    url = f"{API_BASE}/accounts/{config.account_id}/d1/database/{config.database_id}/export"
    headers = {"Authorization": f"Bearer {config.api_token}", "Content-Type": "application/json"}
    body: dict[str, Any] = {"output_format": "polling"}
    deadline = clock() + timeout
    transient = 0
    polls = 0
    while True:
        try:
            resp = session.post(url, json=body, headers=headers, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))
        except (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError) as exc:
            failure, retryable, delay = f"request failed: {type(exc).__name__}", True, None
        else:
            polls += 1
            status = resp.status_code
            payload = _json(resp)
            code, message = _errors(payload)
            ok = 200 <= status < 300 and isinstance(payload, dict) and payload.get("success") is not False
            if ok:
                transient = 0
                result = payload.get("result")
                if not isinstance(result, dict):
                    raise BackupError(f"unexpected D1 export response: {str(payload)[:500]}")
                if result.get("status") == "error" or result.get("success") is False or result.get("error"):
                    raise BackupError(f"D1 export reported an error: {message or str(result)[:500]}")
                for line in result.get("messages") or []:
                    print(f"  export: {line}")
                inner = result.get("result") if isinstance(result.get("result"), dict) else {}
                signed_url = inner.get("signed_url") or result.get("signed_url")
                filename = inner.get("filename") or result.get("filename")
                if signed_url:
                    print(f"Export complete after {polls} request(s): {filename or '(no filename given)'}", flush=True)
                    return _download(session, signed_url), filename
                bookmark = result.get("at_bookmark")
                if bookmark:
                    body = {"output_format": "polling", "current_bookmark": bookmark}
                if clock() >= deadline:
                    raise BackupError(f"D1 export did not finish within {timeout:.0f}s (last status {result.get('status')!r})")
                sleep(poll_interval)
                continue
            failure = f"HTTP {status}" + (f", error {code}: {message}" if code or message else "")
            retryable = status == 429 or status >= 500 or is_transient_error(code, message)
            delay = _retry_after(resp)
        if not retryable:
            raise BackupError(f"D1 export failed: {failure}")
        transient += 1
        if transient > max_retries:
            raise BackupError(f"D1 export failed {transient} times in a row: {failure}")
        if clock() >= deadline:
            raise BackupError(f"D1 export did not finish within {timeout:.0f}s ({failure})")
        wait = delay if delay is not None else min(BACKOFF_CAP, BACKOFF_BASE * 2 ** transient)
        print(f"  export: {failure}; retry {transient}/{max_retries} in {wait:.0f}s", flush=True)
        sleep(wait)


def _download(session: Any, signed_url: str) -> bytes:
    # No Authorization header: the URL is pre-signed (and never printed).
    try:
        resp = session.get(signed_url, timeout=(CONNECT_TIMEOUT, DOWNLOAD_READ_TIMEOUT))
    except requests.RequestException as exc:
        raise BackupError(f"downloading the export failed: {type(exc).__name__}") from None
    if resp.status_code != 200:
        raise BackupError(f"downloading the export failed: HTTP {resp.status_code}")
    data = resp.content
    if not data:
        raise BackupError("the downloaded export is empty")
    return data


def upload_backup(s3: Any, bucket: str, key: str, data: bytes) -> int:
    """put_object, then head_object to check the stored size. Returns the size."""
    if not KEY_RE.fullmatch(key):
        raise BackupError(f"refusing to write {key!r}: not a {PREFIX}<YYYY-MM-DD>.sql key")
    s3.put_object(Bucket=bucket, Key=key, Body=data, ContentType="application/sql")
    stored = int(s3.head_object(Bucket=bucket, Key=key).get("ContentLength", -1))
    if stored != len(data):
        raise BackupError(f"R2 reports {stored} bytes at {key}, but {len(data)} were uploaded")
    return stored


def list_backups(s3: Any, bucket: str) -> list[str]:
    """Dated backup keys under PREFIX, across every listing page. Anything else a listing returns
    (another prefix, a hand-made file under the prefix) is dropped."""
    keys: list[str] = []
    token = None
    while True:
        kwargs: dict[str, Any] = {"Bucket": bucket, "Prefix": PREFIX}
        if token:
            kwargs["ContinuationToken"] = token
        page = s3.list_objects_v2(**kwargs)
        keys += [o["Key"] for o in page.get("Contents") or [] if KEY_RE.fullmatch(o["Key"])]
        if not page.get("IsTruncated"):
            return keys
        token = page.get("NextContinuationToken")
        if not token:
            raise BackupError("listing is truncated but has no continuation token")


def prune_backups(s3: Any, bucket: str, keep: int = KEEP, *, protect: str | None = None) -> list[str]:
    """Delete dated backups beyond the newest `keep` (never `protect`). Returns them, oldest first."""
    if keep < 1:
        raise BackupError("keep must be at least 1")
    keys = sorted(set(list_backups(s3, bucket)), reverse=True)  # the date sorts as text: newest first
    doomed = sorted(k for k in keys[keep:] if k != protect)
    for key in doomed:
        if not KEY_RE.fullmatch(key):  # unreachable; the last guard before a delete
            raise BackupError(f"refusing to delete {key!r}")
        s3.delete_object(Bucket=bucket, Key=key)
    return doomed


def main(argv: list[str] | None = None, *, session: Any = None, s3: Any = None, bucket: str | None = None,
         env: dict[str, str] | None = None, now: datetime | None = None,
         sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> int:
    p = argparse.ArgumentParser(description=f"Export the D1 database to R2 {PREFIX}<date>.sql.")
    p.add_argument("--keep", type=int, default=KEEP, help=f"Dated backups to keep (default {KEEP}).")
    p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="Seconds to wait for the export.")
    args = p.parse_args(argv)
    if args.keep < 1 or args.timeout <= 0:
        print("--keep must be at least 1 and --timeout positive")
        return 2

    try:
        # Both configurations first: never start an export (which blocks D1) that has nowhere to go.
        env = dict(os.environ) if env is None else env
        missing = [n for n in D1_ENV_NAMES if not env.get(n)]
        if missing:
            raise D1Error(f"missing environment variables: {', '.join(missing)}")
        config = D1Config(*(env[n] for n in D1_ENV_NAMES))
        if s3 is None:
            from artifacts.r2 import r2_from_env
            s3, bucket = r2_from_env(env)
        if not bucket:
            raise BackupError("R2 bucket name is empty")
        session = session if session is not None else requests.Session()

        key = backup_key(now or datetime.now(timezone.utc))
        print(f"Exporting the D1 database for {key} (other D1 queries wait while it runs) ...", flush=True)
        data, _ = export_database(session, config, sleep=sleep, clock=clock, timeout=args.timeout)
        size = upload_backup(s3, bucket, key, data)
    except Exception as exc:  # every failure is reported with the marker and fails the run
        print(f"{FAILURE_MARKER}: {type(exc).__name__}: {exc}")
        return 1
    print(f"{OK_MARKER} key={key} size={size}", flush=True)

    try:
        deleted = prune_backups(s3, bucket, args.keep, protect=key)
    except Exception as exc:
        print(f"{FAILURE_MARKER}: the backup is stored, but pruning failed: {type(exc).__name__}: {exc}")
        return 1
    if deleted:
        print(f"Deleted {len(deleted)} backup(s) beyond the newest {args.keep}: {', '.join(deleted)}")
    else:
        print(f"No backups beyond the newest {args.keep} to delete.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
