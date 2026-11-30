"""Publish weekly artifacts to Cloudflare R2 (S3 API, boto3).

Keys, under a prefix (default `cbb/`; `cbb-staging/` for staging; `wbb/` and `wbb-staging/` for
women's basketball; the prefix always ends in `/` and no other prefix is accepted):

    {prefix}rankings/{season}/week-{WW}.json   one week (two-digit week)
    {prefix}rankings/{season}/latest.json      the season's latest week
    {prefix}rankings/latest.json               the latest week of the latest season
    {prefix}rankings/index.json                {generated_at_utc, latest_season, latest_week,
                                                seasons: [{season, weeks: [int asc]}]} (seasons desc)

`ArtifactPublisher` holds the logic once per artifact KIND (the path segment after the prefix).
`RankingsPublisher` is the `rankings` kind above. `TournamentPublisher` is the `tournament` kind
(the NCAA tournament projection, `artifacts/tournament.py`): the same week key and the same index
shape, rebuilt from its own listing, and NO `latest.json` files (the site reads the index):

    {prefix}tournament/{season}/week-{WW}.json
    {prefix}tournament/index.json

Each kind lists only `{prefix}{kind}/`, so one kind's index never names another kind's weeks.

The bucket also holds football's objects (`rankings/...`, `schedule/...`) with no prefix: this
module never lists, reads or writes a key outside its own prefix, and a listing that returns
foreign keys is filtered, not trusted.

The index is REBUILT BY LISTING the bucket under the prefix (as football does), so it heals
itself if objects are added or removed by hand. `latest.json` files always point at the true
latest (highest season, then highest week): publishing an old week during a backfill refreshes
that week's file and the index but leaves a newer `latest.json` alone.

Unlike football's publisher, nothing here swallows errors: any failure raises `PublishError`, so
an unattended run that did not publish is red.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping

DEFAULT_PREFIX = "cbb/"
STAGING_PREFIX = "cbb-staging/"
# Women's basketball: the same key layout and JSON shapes under its own pair of prefixes.
WOMEN_PREFIX = "wbb/"
WOMEN_STAGING_PREFIX = "wbb-staging/"
# {league: (production prefix, staging prefix)}; these four are the ONLY prefixes ever written.
LEAGUE_PREFIXES = {"men": (DEFAULT_PREFIX, STAGING_PREFIX), "women": (WOMEN_PREFIX, WOMEN_STAGING_PREFIX)}
ALLOWED_PREFIXES = frozenset(p for pair in LEAGUE_PREFIXES.values() for p in pair)
FOREIGN_PREFIXES = ("rankings/", "schedule/")  # football's keys, which have no prefix
ENV_NAMES = ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET_NAME")
_PREFIX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/$")
_KIND_RE = re.compile(r"^[a-z][a-z0-9_-]*$")


class PublishError(RuntimeError):
    """An artifact could not be published (or R2 is not configured). The run must fail."""


def normalize_prefix(prefix: str) -> str:
    """A single-segment, non-empty prefix ending in `/` that cannot collide with football's keys."""
    if not isinstance(prefix, str):
        raise PublishError(f"R2 prefix must be a string, got {prefix!r}")
    prefix = prefix if prefix.endswith("/") else prefix + "/"
    if not _PREFIX_RE.fullmatch(prefix) or ".." in prefix or prefix in FOREIGN_PREFIXES:
        raise PublishError(f"invalid R2 prefix {prefix!r}: need one non-empty path segment, not football's")
    if prefix not in ALLOWED_PREFIXES:
        raise PublishError(f"R2 prefix {prefix!r} is not one of this pipeline's: {sorted(ALLOWED_PREFIXES)}")
    return prefix


def prefix_for(league: str, staging: bool = False) -> str:
    """The R2 prefix of a league (`cbb/` / `wbb/`), or its staging prefix."""
    if league not in LEAGUE_PREFIXES:
        raise PublishError(f"no R2 prefix for league {league!r}")
    return LEAGUE_PREFIXES[league][1 if staging else 0]


def r2_from_env(env: Mapping[str, str] | None = None) -> tuple[Any, str]:
    """(boto3 S3 client for R2, bucket name) from the R2_* variables. Raises PublishError if any
    is missing; building the client makes no network call."""
    env = os.environ if env is None else env
    missing = [n for n in ENV_NAMES if not env.get(n)]
    if missing:
        raise PublishError(f"R2 is not configured: missing environment variables {', '.join(missing)}")
    import boto3  # imported here so tests and dry runs never need it

    client = boto3.client(
        service_name="s3",
        endpoint_url=f"https://{env['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com",
        aws_access_key_id=env["R2_ACCESS_KEY_ID"],
        aws_secret_access_key=env["R2_SECRET_ACCESS_KEY"],
        region_name="auto",
    )
    return client, env["R2_BUCKET_NAME"]


@dataclass
class PublishResult:
    season: int
    week: int
    keys: list[str] = field(default_factory=list)  # in upload order
    latest_season: int | None = None
    latest_week: int | None = None
    season_latest_updated: bool = False
    latest_updated: bool = False
    bytes_by_key: dict[str, int] = field(default_factory=dict)


class ArtifactPublisher:
    """One artifact kind under the prefix: week files, optional `latest.json` files, and an index
    rebuilt by listing. Subclasses set `kind` and `writes_latest`."""

    kind: str = ""
    writes_latest: bool = True

    def __init__(self, client: Any, bucket: str, prefix: str = DEFAULT_PREFIX):
        if not bucket:
            raise PublishError("R2 bucket name is empty")
        if not _KIND_RE.fullmatch(self.kind):
            raise PublishError(f"invalid artifact kind {self.kind!r}")
        self.client, self.bucket, self.prefix = client, bucket, normalize_prefix(prefix)
        self.root = f"{self.prefix}{self.kind}/"
        self._week_re = re.compile(rf"^{re.escape(self.root)}(\d+)/week-(\d{{2,}})\.json$")

    # -- keys --------------------------------------------------------------------------------

    def week_key(self, season: int, week: int) -> str:
        return f"{self.root}{season}/week-{week:02d}.json"

    def season_latest_key(self, season: int) -> str:
        return f"{self.root}{season}/latest.json"

    @property
    def latest_key(self) -> str:
        return f"{self.root}latest.json"

    @property
    def index_key(self) -> str:
        return f"{self.root}index.json"

    # -- R2 ----------------------------------------------------------------------------------

    def _put(self, key: str, payload: Any, result: PublishResult) -> None:
        if not key.startswith(self.prefix):
            raise PublishError(f"refusing to write {key!r}: outside the prefix {self.prefix!r}")
        body = json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")
        try:
            self.client.put_object(Bucket=self.bucket, Key=key, Body=body, ContentType="application/json")
        except Exception as exc:
            raise PublishError(f"upload of {key} failed: {type(exc).__name__}: {exc}") from exc
        result.keys.append(key)
        result.bytes_by_key[key] = len(body)

    def list_weeks(self) -> dict[int, set[int]]:
        """{season: {weeks}} from the week files under this prefix, across every listing page."""
        listing_prefix = self.root
        seasons: dict[int, set[int]] = {}
        token = None
        try:
            while True:
                kwargs: dict[str, Any] = {"Bucket": self.bucket, "Prefix": listing_prefix}
                if token:
                    kwargs["ContinuationToken"] = token
                page = self.client.list_objects_v2(**kwargs)
                for obj in page.get("Contents") or []:
                    match = self._week_re.match(obj["Key"])  # also drops anything a fake or a bug returns outside the prefix
                    if match:
                        seasons.setdefault(int(match.group(1)), set()).add(int(match.group(2)))
                if not page.get("IsTruncated"):
                    return seasons
                token = page.get("NextContinuationToken")
                if not token:
                    raise PublishError("listing is truncated but has no continuation token")
        except PublishError:
            raise
        except Exception as exc:
            raise PublishError(f"listing {listing_prefix} failed: {type(exc).__name__}: {exc}") from exc

    @staticmethod
    def build_index(seasons: Mapping[int, set[int]], now: datetime) -> dict[str, Any]:
        latest_season = max(seasons)
        return {
            "generated_at_utc": now.astimezone(timezone.utc).isoformat(),
            "latest_season": latest_season,
            "latest_week": max(seasons[latest_season]),
            "seasons": [{"season": s, "weeks": sorted(seasons[s])} for s in sorted(seasons, reverse=True)],
        }

    def publish(self, payload: dict[str, Any], now: datetime | None = None) -> PublishResult:
        """Upload the week file, then (kinds with `writes_latest`) whichever `latest` files it is
        the newest for, then the rebuilt index (last, so the index never names a week that is not there). Raises
        PublishError on any failure; objects already uploaded stay."""
        now = now or datetime.now(timezone.utc)
        season, week = int(payload["season"]), int(payload["week"])
        result = PublishResult(season=season, week=week)
        self._put(self.week_key(season, week), payload, result)

        seasons = self.list_weeks()
        if week not in seasons.get(season, set()):
            raise PublishError(f"{self.week_key(season, week)} was uploaded but is missing from the bucket listing")
        result.latest_season = max(seasons)
        result.latest_week = max(seasons[result.latest_season])
        if self.writes_latest and week == max(seasons[season]):
            self._put(self.season_latest_key(season), payload, result)
            result.season_latest_updated = True
            if season == result.latest_season:
                self._put(self.latest_key, payload, result)
                result.latest_updated = True
        self._put(self.index_key, self.build_index(seasons, now), result)
        return result


class RankingsPublisher(ArtifactPublisher):
    kind = "rankings"
    writes_latest = True


class TournamentPublisher(ArtifactPublisher):
    """The tournament projection: week files and the index only (no `latest.json`)."""

    kind = "tournament"
    writes_latest = False
