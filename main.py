"""The weekly run: ingest -> overrides -> model -> write ratings -> publish to R2.

    uv run python main.py                                    # the Monday run (cron): today's week
    uv run python main.py --season 2026 --week 12            # one explicit week
    uv run python main.py --season 2026 --week 3 --staging   # writes ratings_staging, publishes nothing
    uv run python main.py --season 2026 --all-weeks --no-ingest --dry-run   # ratings backfill plan

Default target: season = `season_for_date(today_et())`, week = `resolve_week(season_row, today)`
(the week that ended yesterday), plus CATCH-UP: every earlier week of the season that has no rows
in the ratings table is rated, written and published first, in ascending order, so a failed or
skipped Monday heals on the next run and deltas are computed against the right previous week.
More than `--max-catch-up` (default 4) missing weeks is a CATCHUP_FAILURE: that is a backfill
(the "Backfill Ratings" workflow), not a Monday run. `--season` / `--week` override the target;
an explicit `--week` / `--weeks` / `--all-weeks` never catches up.

A Monday with nothing to publish (April through October, before week 1 has ended, after the week
containing Selection Sunday was published) prints `WEEKLY_NOOP: <code>: <why>`, exits 0 and spends
no API call. A date from November 1 through March 31 whose season has no entry in
ingest/seasons.json is NOT a no-op: it is a WEEKLY_FAILURE (add the entry), and in September and
October the same missing entry prints a `WEEKLY_WARNING` weeks ahead. A brand-new season has no
`seasons` row until its first ingest, so a Monday inside the season window (Nov 1 through the
Sunday after Selection Sunday) with no row ingests first (4 API calls) and then resolves the week.

Steps of one run, each stopping the run with its marker and a non-zero exit (nothing later runs).
The override file is validated first (OVERRIDE_FAILURE), before any API call or write:

    ingest_season (4 API calls)           INGEST_FAILURE     summary.ok false, fetch error, quota floor
                                                             (rows it wrote are followed by apply_overrides)
    apply_overrides                       OVERRIDE_FAILURE   a known-wrong game must not be rated
    catch-up weeks (default mode)         CATCHUP_FAILURE    too many weeks without ratings
    prior season present (prior weight    PRIOR_FAILURE      back-fill season S-1 first, or --allow-missing-prior
      > 0: weeks before prior_fade_weeks)
    rate_week                             MODEL_FAILURE      ModelSolveError / NoTeamsError
    write ratings (or ratings_staging)    WRITE_FAILURE
    publish artifacts to R2               PUBLISH_FAILURE    ratings stay written, nothing is swallowed
    publish the tournament projection     (TOURNAMENT_WARNING: never fails the run, see below)
    anything unexpected                   WEEKLY_FAILURE

then the summary and `WEEKLY_OK season=S week=W`. The deploy hook is the workflow's job, after a
run that printed WEEKLY_OK.

Ratings-only mode (`--weeks A-B` or `--all-weeks`, season required) runs the same steps for each
week in order after ONE ingest, or after none with `--no-ingest` (data already stored by the
backfill-games job). Weeks must have ended. `--dry-run` (needs `--no-ingest`) rates, compares
with what is stored and prints what would be written and published, writing and publishing
nothing. Reruns are idempotent: unchanged ratings rows write nothing; artifacts are re-uploaded
(the week file differs only in `generated_at_utc`).

Tournament projection (`artifacts/tournament.py`; only seasons with rules there, 2027 on): after
the rankings of a week are published, the projection is built from the same stored rows and
published under `<prefix>tournament/`. OWNER DECISION: a failure there (build or upload) does NOT
fail the run. It prints one line `TOURNAMENT_WARNING season=S week=W: <reason>`, and the run goes
on to WEEKLY_OK so the site is still rebuilt with the new rankings; republish the projection with
the publish-only mode below. A season without rules prints nothing about it.

Publish-only mode (`--publish-only`, with `--season` and `--week` / `--weeks A-B` / `--all-weeks`):
no ingest, no rating, no D1 write; the artifacts of each week are rebuilt from the stored ratings
and uploaded. `--artifact tournament` limits it to the projection (rankings files are not
rewritten), which is how the projection is back-filled for weeks already published:

    uv run python main.py --season 2027 --all-weeks --publish-only --artifact tournament --dry-run
    uv run python main.py --season 2027 --all-weeks --publish-only --artifact tournament

Each week prints `PUBLISH_OK season=S week=W artifacts=...` and the run ends with `PUBLISH_DONE`;
`--dry-run` builds the payloads (so a bad ineligible name shows up), lists the keys and uploads
nothing. A rankings failure is PUBLISH_FAILURE. With `--artifact tournament` a projection failure
is `TOURNAMENT_FAILURE` and a non-zero exit (the run did nothing else); with the default
`--artifact all` it stays a TOURNAMENT_WARNING. With `--staging` it needs `--publish-staging`
(reads `ratings_staging`, writes under `cbb-staging/`).

Staging: `--staging` writes `ratings_staging` and publishes nothing, unless `--publish-staging`,
which publishes under `cbb-staging/` from `ratings_staging`. A staging run never touches the
production prefix. Its ingest still writes `games` and `teams` for real.

League: everything above is the men's run and is what runs without `--league`. `--league women`
runs the same steps for women's Division I basketball: the store is wrapped so every statement
goes to the `wbb_*` tables (`database.league`), the source is ESPN (`ingest.espn`), the config is
`model.config.WOMEN_DEFAULT`, the artifacts go under `wbb/` (`wbb-staging/`), the tournament rules
and ineligible teams are the women's, and every marker line ends in ` league=women`. Its ingest
is windowed rather than the whole season on a normal Monday (`women_ingest_plan`: the window comes
from stored data, never from the ingest stamp), with the whole season every fourth week and on
`--full-ingest`. `STALE_GAMES_WARNING season=S week=W: ...` (exit unaffected) names rated games on
or before the week's end that are still scheduled after the ingest.
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import statistics
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

from artifacts import tournament
from artifacts.r2 import (
    DEFAULT_PREFIX,
    STAGING_PREFIX,
    PublishError,
    PublishResult,
    RankingsPublisher,
    TournamentPublisher,
    prefix_for,
    r2_from_env,
)
from artifacts.rankings import build_payload, check_table
from database import get_store
from database.league import DEFAULT_LEAGUE, LEAGUES, MEN, league_store
from database.store import Store, WriteStats
from ingest.http import CbbdClient
from ingest.overrides import (
    OVERRIDE_FAILURE_MARKER,
    OverrideFileError,
    OverrideSummary,
    apply_overrides,
    load_overrides,
)
from ingest.planning import PlanningStore
from ingest.rules import RATED_PLAYED_SQL
from ingest.run import IngestSummary, default_client, ingest_season, ingest_week
from ingest.weeks import (
    SeasonConfigError,
    SeasonRow,
    get_season_row,
    last_week,
    load_selection_sunday,
    monday_of,
    resolve_week,
    season_for_date,
    seasons_file,
    today_et,
    week_bounds,
)
from model.config import BASKETBALL_DEFAULT, config_for
from model.pipeline import NoTeamsError, RatingsResult, rate_week
from model.solve import ModelSolveError

log = logging.getLogger("weekly")

NOOP_MARKER = "WEEKLY_NOOP"
OK_MARKER = "WEEKLY_OK"
DRY_RUN_MARKER = "WEEKLY_DRY_RUN"
FAILURE_MARKER = "WEEKLY_FAILURE"  # usage problems and anything unexpected
PRIOR_FAILURE_MARKER = "PRIOR_FAILURE"
MODEL_FAILURE_MARKER = "MODEL_FAILURE"
WRITE_FAILURE_MARKER = "WRITE_FAILURE"
PUBLISH_FAILURE_MARKER = "PUBLISH_FAILURE"
INGEST_FAILURE_MARKER = "INGEST_FAILURE"
CATCHUP_FAILURE_MARKER = "CATCHUP_FAILURE"
WARNING_MARKER = "WEEKLY_WARNING"
TOURNAMENT_WARNING_MARKER = "TOURNAMENT_WARNING"  # the projection failed; the run still succeeds
TOURNAMENT_FAILURE_MARKER = "TOURNAMENT_FAILURE"  # only in `--publish-only --artifact tournament`
PUBLISH_OK_MARKER = "PUBLISH_OK"      # publish-only mode: one line per week
PUBLISH_DONE_MARKER = "PUBLISH_DONE"  # publish-only mode: the run finished
ARTIFACTS = ("all", "tournament")

RATING_DECIMALS = 6  # stored precision: solver noise below this must not rewrite D1 rows
RATINGS_KEY = ("team_id", "season", "week")
# One JSON parameter carries the integers (D1's REST API would turn bound integers into REALs).
DELETE_STALE_SQL = (
    "DELETE FROM {table} WHERE season = json_extract(?1, '$.season') AND week = json_extract(?1, '$.week') "
    "AND team_id NOT IN (SELECT value FROM json_each(?1, '$.keep'))"
)
WINDOW_START = (11, 1)  # a season's Mondays begin on Nov 1 of the year before it ends
DEFAULT_MAX_CATCH_UP = 4  # weeks before the resolved one that a Monday run may rate and publish


class RunFailure(Exception):
    """A step failed: print `marker: message` and exit with `code`."""

    def __init__(self, marker: str, message: str, code: int = 1):
        super().__init__(message)
        self.marker, self.message, self.code = marker, message, code


class RunNoop(Exception):
    """Nothing to do today."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


@dataclass(frozen=True)
class Options:
    season: int | None = None
    week: int | None = None
    weeks: tuple[int, int] | None = None
    all_weeks: bool = False
    no_ingest: bool = False
    staging: bool = False
    publish_staging: bool = False
    dry_run: bool = False
    allow_missing_prior: bool = False
    max_catch_up: int = DEFAULT_MAX_CATCH_UP
    publish_only: bool = False
    artifact: str = "all"  # publish-only mode: "all" or "tournament"
    league: str = DEFAULT_LEAGUE  # "men" (default) or "women": tables, source, config and R2 prefix
    full_ingest: bool = False  # women's: fetch the whole season instead of the window (men's always does)

    @property
    def range_mode(self) -> bool:
        return self.weeks is not None or self.all_weeks

    @property
    def table(self) -> str:
        return "ratings_staging" if self.staging else "ratings"

    @property
    def prefix(self) -> str:
        if self.league == MEN:
            return STAGING_PREFIX if self.staging else DEFAULT_PREFIX
        return prefix_for(self.league, self.staging)

    @property
    def publishes(self) -> bool:
        return not self.dry_run and (not self.staging or self.publish_staging)


def season_window(selection_sunday: date, season: int) -> tuple[date, date]:
    """Dates on which a Monday run can have something to do for `season`: from Nov 1 of the year
    before it ends through the Sunday after Selection Sunday (the Monday after Selection Sunday
    publishes the last week)."""
    return date(season - 1, *WINDOW_START), selection_sunday + timedelta(days=7)


def in_season_months(d: date) -> bool:
    """November through March: the months a season's Monday runs happen in."""
    return d.month >= WINDOW_START[0] or d.month <= 3


def _configured_selection_sunday(season: int, today: date, scheduled: bool, out: Callable[[str], None], league: str = MEN) -> date:
    """Selection Sunday from ingest/seasons.json. A missing entry stops an explicit request; for the
    scheduled run it is a failure whenever today is inside the season's months (so forgetting to add
    the next season is red, not months of green no-ops), a no-op outside them, with a warning in
    September and October, weeks before the first Monday run."""
    file = "ingest/seasons.json" if league == MEN else f"ingest/{seasons_file(league).name}"
    try:
        return load_selection_sunday(season) if league == MEN else load_selection_sunday(season, league=league)
    except SeasonConfigError as exc:
        if not scheduled:
            raise RunFailure(FAILURE_MARKER, str(exc), 2) from exc
        hint = (
            f'add "{season}": {{"selection_sunday": "YYYY-MM-DD", "provisional": true}} to {file} '
            f"(Selection Sunday is not available from the API)"
        )
        if in_season_months(today):
            raise RunFailure(
                FAILURE_MARKER,
                f"season {season} is not in {file} but {today} is inside its season (November through "
                f"March), so nothing can be rated or published: {hint}",
            ) from exc
        if today.month in (9, 10):
            out(f"{WARNING_MARKER}: season {season} starts in November and is not in {file}; {hint}. "
                f"From November 1 the weekly run fails until it is added.")
        raise RunNoop("outside_season", f"{today} is outside the season window (April through October); season {season} is not configured yet") from exc


def weeks_ended(row: SeasonRow, today: date) -> int:
    """How many weeks of the season have ended by `today` (the basis of `resolve_week`)."""
    return max(0, (monday_of(today) - row.anchor_monday).days // 7)


def prior_season_available(store: Store, season: int) -> bool:
    """Whether `season` has teams and rated played games to build priors from."""
    teams = store.query("SELECT COUNT(*) AS n FROM teams WHERE season = ?", [season])[0]["n"]
    games = store.query(f"SELECT COUNT(*) AS n FROM games WHERE season = ? AND {RATED_PLAYED_SQL}", [season])[0]["n"]
    return bool(teams) and bool(games)


def ratings_rows(result: RatingsResult) -> list[dict[str, Any]]:
    """The stored rows: the PUBLISHED ratings (raw solve + display shift), never the raw ones."""
    rows = []
    for team_id in sorted(result.published_ratings):
        wins, losses = result.records.get(team_id, (0, 0))
        rows.append({
            "team_id": int(team_id), "season": result.season, "week": result.week,
            "rating": round(float(result.published_ratings[team_id]), RATING_DECIMALS),
            "wins": int(wins), "losses": int(losses),
        })
    return rows


def write_ratings(store: Store, table: str, season: int, week: int, rows: list[dict[str, Any]]) -> WriteStats:
    """Upsert the week's rows, then delete rows of that (season, week) whose team is not in `rows`."""
    check_table(table)
    stats = store.upsert(table, rows, RATINGS_KEY)
    keep = json.dumps({"season": season, "week": week, "keep": [r["team_id"] for r in rows]}, separators=(",", ":"))
    return stats + store.execute(DELETE_STALE_SQL.format(table=table), [keep])


def plan_ratings_write(store: Store, table: str, season: int, week: int, rows: list[dict[str, Any]]) -> dict[str, int]:
    """What `write_ratings` would do, from the stored rows; nothing is written."""
    check_table(table)
    stored = {
        r["team_id"]: r for r in store.query(
            f"SELECT team_id, rating, wins, losses FROM {table} WHERE season = ? AND week = ?", [season, week]
        )
    }
    new = changed = unchanged = 0
    for row in rows:
        before = stored.get(row["team_id"])
        if before is None:
            new += 1
        elif (before["rating"], before["wins"], before["losses"]) != (row["rating"], row["wins"], row["losses"]):
            changed += 1
        else:
            unchanged += 1
    stale = len(set(stored) - {r["team_id"] for r in rows})
    return {"new": new, "changed": changed, "unchanged": unchanged, "stale": stale, "rows_written": new + changed + stale}


def _lines(items: list[tuple[str, Any]], out: Callable[[str], None]) -> None:
    for key, value in items:
        out(f"  {key}: {value}")


WINDOW_INGEST_MAX_DAYS = 45  # a women's window longer than this is a full-season ingest instead


FULL_INGEST_EVERY_WEEKS = 4  # the scheduled women's run re-fetches the whole season when week % 4 == 0
OPEN_STATUSES_SQL = "status IN ('scheduled', 'in_progress')"
STALE_GAMES_MARKER = "STALE_GAMES_WARNING"


def women_ingest_plan(store: Store, opts: Options, season: int, today: date) -> tuple[int, int] | None:
    """The women's incremental ingest of a run: (week, lookback_days) for `ingest_week`, which
    fetches every date from `lookback_days` before that week's Monday through its Sunday; or None
    when the whole season must be fetched.

    ESPN serves one day per request, so the women's run does not re-fetch the season (about 130
    requests) every Monday as the men's does (4 calls). The window is derived from STORED DATA
    only, never from `last_ingested_at` (any narrower fetch, such as a staging rehearsal or a
    one-week backfill of an older week, advances that stamp without having fetched the days in
    between). It starts `WEEKLY_LOOKBACK_DAYS` (3, for late score corrections) before the earlier of

    * the Monday of the FIRST week this run will rate: the low end of `--weeks`, week 1 for
      `--all-weeks`, the explicit `--week`, or in the scheduled mode the earliest week without
      rows in the target ratings table (the catch-up weeks) or else the resolved week; and
    * the date of the earliest stored game of the season, dated on or before the window's end,
      that is still open (`scheduled` or `in_progress`),

    and ends on the Sunday of the last week the run rates. Why this leaves no gap: (1) every
    week the run rates lies wholly inside the window, so each is rated from a fetch made in this
    run, whatever earlier runs did or skipped; (2) a full-season ingest stores the whole schedule,
    so a game played on a day no run has fetched since is still stored as open, and its date pulls
    the window back to it. Games first listed by ESPN after the last full-season ingest, on a day
    of an already-rated week, are the one thing a window cannot see: the periodic full-season
    ingest below picks them up.

    The whole season is fetched instead (None) when: the season has no row or was never fully
    ingested; `--full-ingest`; the scheduled run's week is a multiple of
    `FULL_INGEST_EVERY_WEEKS` (the periodic reconciliation: absent-game gate, team and conference
    refresh, corrections older than the look-back); the window would exceed
    `WINDOW_INGEST_MAX_DAYS`; or Selection Sunday changed in the file (every game is re-rated).

    Staging runs share `games`, `teams` and the season row with production (only the ratings
    table differs), which is why nothing here reads the stamp: a staging run cannot make a
    production run skip a day."""
    from ingest.espn import WEEKLY_LOOKBACK_DAYS

    row = get_season_row(store, season)
    if row is None or row.last_ingested_at is None or opts.full_ingest:
        return None
    if row.selection_sunday != load_selection_sunday(season, league=opts.league):
        return None
    top = min(last_week(row), weeks_ended(row, today))
    if opts.week is not None:
        first = last = opts.week
    elif opts.weeks:
        first, last = opts.weeks
    elif opts.all_weeks:
        first, last = 1, top
    else:
        last = top
        if last < 1:
            return None
        if last % FULL_INGEST_EVERY_WEEKS == 0:
            return None
        first = min(missing_weeks(store, opts.table, season, last) + [last])
    if not 1 <= first <= last:
        return None
    start = week_bounds(row, first)[0]
    sunday = week_bounds(row, last)[1]
    oldest_open = store.query(
        f"SELECT MIN(game_date) AS d FROM games WHERE season = ? AND {OPEN_STATUSES_SQL} AND game_date <= ?",
        [season, sunday.isoformat()],
    )[0]["d"]
    if oldest_open is not None:
        start = min(start, date.fromisoformat(oldest_open))
    lookback = WEEKLY_LOOKBACK_DAYS + (week_bounds(row, last)[0] - start).days
    if lookback + 7 > WINDOW_INGEST_MAX_DAYS:
        return None
    return last, lookback


def stale_games(store: Store, season: int, through: date) -> tuple[int, list[str]]:
    """(count, dates) of rated-eligible games dated on or before `through` that are still open
    (`scheduled` / `in_progress`) in the store: the source has not given them a result."""
    rows = store.query(
        f"SELECT game_date, COUNT(*) AS n FROM games WHERE season = ? AND is_rated = 1 AND {OPEN_STATUSES_SQL} "
        f"AND game_date <= ? GROUP BY game_date ORDER BY game_date",
        [season, through.isoformat()],
    )
    return sum(int(r["n"]) for r in rows), [r["game_date"] for r in rows]


def _ingest(
    store: Store, season: int, api: Any, out: Callable[[str], None], window: tuple[int, int] | None = None,
    now: Callable[[], datetime] | None = None,
) -> tuple[IngestSummary, OverrideSummary]:
    summary: IngestSummary | None = None
    try:
        client = api() if callable(api) else api
        if now is None:  # men's: exactly the call it always was
            summary = ingest_season(store, season, client)
        elif window is None:
            summary = ingest_season(store, season, client, now=now)
        else:
            summary = ingest_week(store, season, window[0], client, lookback_days=window[1], now=now)
        failure = None if summary.ok else "; ".join(summary.failures)
    except Exception as exc:
        log.exception("ingest failed")
        failure = f"{type(exc).__name__}: {exc}"
    if failure is not None:
        raise RunFailure(INGEST_FAILURE_MARKER, failure + _restore_overrides(store, season, summary))
    return summary, _overrides(store, season, out)


def _restore_overrides(store: Store, season: int, summary: IngestSummary | None) -> str:
    """After a failed ingest: it may have written rows (a failed gate leaves the fetched rows
    written, unstamped), which reverts every overridden game to the source's values. Re-apply the
    overrides so stored data never sits with them reverted. The run still fails. `summary` is None
    when the ingest raised, so what was written is unknown."""
    if summary is not None and not summary.total_rows_written:
        return ""
    try:
        restored = apply_overrides(store, season)
    except Exception as exc:  # the run is failing already: report, do not mask the ingest failure
        log.exception("re-applying overrides after a failed ingest failed")
        return f" [overrides could NOT be re-applied afterwards: {type(exc).__name__}: {exc}]"
    if not restored.ok:
        return f" [overrides re-applied, but {len(restored.failed)} failed: {[f['game_id'] for f in restored.failed]}]"
    return f" [overrides re-applied afterwards: {len(restored.applied)} game(s) restored]"


def _overrides(store: Store, season: int, out: Callable[[str], None]) -> OverrideSummary:
    try:
        summary = apply_overrides(store, season)
    except OverrideFileError as exc:
        raise RunFailure(OVERRIDE_FAILURE_MARKER, str(exc)) from exc
    if not summary.ok:
        detail = "; ".join(f"game_id={f['game_id']} reason={f['reason']}" for f in summary.failed)
        raise RunFailure(
            OVERRIDE_FAILURE_MARKER,
            f"{len(summary.failed)} override(s) failed, so a known-wrong game would be rated; stopping before the model: "
            f"{detail}. To fix: in ingest/game_result_overrides.json correct or remove the entry for each game_id above "
            f"(a score override cannot re-score a game that became cancelled or was neutralized as absent from the "
            f"source; that needs a human decision); every run fails until then",
        )
    return summary


def missing_weeks(store: Store, table: str, season: int, before: int) -> list[int]:
    """Weeks 1..before-1 of the season with no row in the ratings table."""
    check_table(table)
    have = {int(r["week"]) for r in store.query(f"SELECT DISTINCT week FROM {table} WHERE season = ? AND week < ?", [season, before])}
    return [w for w in range(1, before) if w not in have]


def _target_weeks(opts: Options, row: SeasonRow, today: date) -> list[int]:
    """The weeks to run, validated: from 1 to the last week that has ended (and not past the one
    containing Selection Sunday)."""
    top = min(last_week(row), weeks_ended(row, today))
    if opts.range_mode:
        low, high = (1, top) if opts.all_weeks else opts.weeks  # type: ignore[misc]
        if top < 1:
            raise RunFailure(FAILURE_MARKER, f"season {row.season}: no week has ended by {today}", 2)
    elif opts.week is not None:
        low = high = opts.week
    else:
        week = resolve_week(row, today)
        if week is None:
            raise RunNoop(
                "no_week_to_publish",
                f"season {row.season} has no week to publish on {today} (week 1 has not ended, or the week "
                f"containing Selection Sunday {row.selection_sunday} was already published)",
            )
        return [week]
    if not 1 <= low <= high <= top:
        raise RunFailure(
            FAILURE_MARKER,
            f"weeks {low}-{high} are not publishable for season {row.season} on {today}: "
            f"weeks 1-{top} have ended and are on or before the Selection Sunday week ({last_week(row)})",
            2,
        )
    return list(range(low, high + 1))


def _publish(store: Store, opts: Options, season: int, week: int, r2: Any, now: datetime):
    payload = build_payload(store, season, week, table=opts.table, now=now)
    client, bucket = r2
    return RankingsPublisher(client, bucket, opts.prefix).publish(payload, now), payload


def tournament_keys_planned(opts: Options, season: int, week: int) -> list[str]:
    """The keys a tournament publish of this week writes; empty when the season has no rules."""
    if tournament.rules_for(season, opts.league) is None:
        return []
    pub = TournamentPublisher(None, "(dry run)", opts.prefix)
    return [pub.week_key(season, week), pub.index_key]


def _publish_tournament(store: Store, opts: Options, season: int, week: int, r2: Any, now: datetime) -> PublishResult | None:
    """Build and upload the week's projection; None when the season has no rules. Raises on any
    failure: the caller decides whether that is a warning or a failure."""
    payload = tournament.build_payload(store, season, week, table=opts.table, now=now)
    if payload is None:
        return None
    client, bucket = r2
    return TournamentPublisher(client, bucket, opts.prefix).publish(payload, now)


def _tournament_warning(season: int, week: int, exc: Exception, out: Callable[[str], None], dry_run: bool = False) -> None:
    log.warning("tournament projection failed for season %s week %s", season, week, exc_info=exc)
    reason = " ".join(f"{type(exc).__name__}: {exc}".split())  # one line whatever the message holds
    if dry_run:
        out(f"{TOURNAMENT_WARNING_MARKER} season={season} week={week}: {reason}; dry run, nothing was published: "
            f"the projection of this week would not be published")
        return
    out(f"{TOURNAMENT_WARNING_MARKER} season={season} week={week}: {reason}; the rankings ARE published and the run "
        f"continues; republish the projection with --publish-only --artifact tournament")


def _publish_tournament_or_warn(
    store: Store, opts: Options, season: int, week: int, r2: Any, now: datetime, out: Callable[[str], None],
) -> list[str] | None:
    """The owner's rule for the weekly run: a projection that cannot be built or uploaded is a
    warning line, never a failed run. Returns the uploaded keys, [] when the season has no rules,
    None after a warning."""
    try:
        result = _publish_tournament(store, opts, season, week, r2, now)
    except Exception as exc:  # deliberately broad: nothing here may stop WEEKLY_OK
        _tournament_warning(season, week, exc, out)
        return None
    return [] if result is None else result.keys


def _run_week(
    store: Store, opts: Options, season: int, week: int, r2: Any, now: Callable[[], datetime],
    out: Callable[[str], None],
) -> int:
    """Steps e-h for one week; returns the ratings rows written."""
    started = time.perf_counter()
    try:
        result = rate_week(store, season, week) if opts.league == MEN else rate_week(store, season, week, config_for(opts.league))
    except (ModelSolveError, NoTeamsError) as exc:
        raise RunFailure(MODEL_FAILURE_MARKER, f"season {season} week {week}: {type(exc).__name__}: {exc}") from exc
    rows = ratings_rows(result)
    solve = result.solve
    raw = sorted(result.raw_ratings.values())

    plan = None
    stats = WriteStats()
    if opts.dry_run:
        plan = plan_ratings_write(store, opts.table, season, week, rows)
    else:
        try:
            stats = write_ratings(store, opts.table, season, week, rows)
        except Exception as exc:
            log.exception("writing ratings failed")
            raise RunFailure(
                WRITE_FAILURE_MARKER,
                f"season {season} week {week}: {type(exc).__name__}: {exc} (a rerun is idempotent; nothing was published)",
            ) from exc

    published = None
    keys: list[str] = []
    tournament_keys: list[str] | None = []
    if opts.dry_run:
        pub = RankingsPublisher(None, "(dry run)", opts.prefix)
        keys = [pub.week_key(season, week), "(latest.json files and index.json follow if this is the newest week)"]
        keys += tournament_keys_planned(opts, season, week)
    elif opts.publishes:
        try:
            published, _ = _publish(store, opts, season, week, r2, now())
        except (PublishError, ValueError) as exc:
            raise RunFailure(
                PUBLISH_FAILURE_MARKER,
                f"season {season} week {week}: {exc}; ratings are written to {opts.table} but the artifacts are not "
                f"(fully) published and the site was not rebuilt; rerun to republish",
            ) from exc
        keys = published.keys
        tournament_keys = _publish_tournament_or_warn(store, opts, season, week, r2, now(), out)

    out(f"{DRY_RUN_MARKER if opts.dry_run else 'WEEKLY_SUMMARY'} season={season} week={week} "
        f"table={opts.table} mode={'staging' if opts.staging else 'production'}")
    items: list[tuple[str, Any]] = [
        ("teams_rated", len(rows)),
        ("model_status", solve.status),
        ("solve_seconds", f"{solve.solve_seconds:.2f} (build {solve.build_seconds:.2f}, total {result.seconds:.2f})"),
        ("margin_median_and_k", f"{solve.median_used:g} and {solve.k_margin:.4f}"),
        ("capped_games", f"{solve.n_capped} of {solve.n_games}"),
        ("raw_rating_range", f"{raw[0]:.4f} to {raw[-1]:.4f} (median {statistics.median(raw):.4f})" if raw else "none"),
        ("display_shift", f"{result.display_shift:+.4f} (published = raw + shift; lowest team reads {result.config.display_min})"),
        ("n_flat_teams", f"{solve.n_flat_teams} (teams with no losses; undetermined when prior_lambda is 0)"),
        ("r_lower", f"{solve.r_lower:.4f}"),
        ("prior_lambda", solve.lam),
        ("model_warnings", result.warnings or "none"),
        ("week_seconds", f"{time.perf_counter() - started:.2f}"),
    ]
    if plan is not None:
        items += [("would_write_ratings", plan), ("would_publish", keys)]
    else:
        items += [("ratings_rows_written", stats.rows_written), ("artifact_keys", keys or "none (staging, not published)")]
        if published is not None:
            items.append(("artifact_bytes", published.bytes_by_key))
            if tournament_keys is None:
                items.append(("tournament_keys", f"NOT published (see the {TOURNAMENT_WARNING_MARKER} line)"))
            elif tournament_keys:
                items.append(("tournament_keys", tournament_keys))
    _lines(items, out)
    if not opts.dry_run:
        out(f"{OK_MARKER} season={season} week={week}")
    return stats.rows_written


def _publish_only(
    store: Store, opts: Options, season: int, r2: Any, today: date, now: Callable[[], datetime],
    out: Callable[[str], None],
) -> None:
    """Rebuild and upload the artifacts of stored weeks: no ingest, no rating, no D1 write."""
    row = get_season_row(store, season)
    if row is None:
        raise RunFailure(FAILURE_MARKER, f"season {season} has no seasons row: nothing is stored to publish from", 2)
    weeks = _target_weeks(opts, row, today)
    only_tournament = opts.artifact == "tournament"
    out(f"PUBLISH_ONLY season={season} table={opts.table} artifact={opts.artifact} weeks={weeks[0]}-{weeks[-1]}"
        f"{' DRY RUN' if opts.dry_run else ''}")
    has_rules = tournament.rules_for(season, opts.league) is not None
    failed: list[str] = []
    for week in weeks:
        stamp = now()
        done: list[str] = []
        keys: list[str] = []
        if not only_tournament:
            try:
                if opts.dry_run:
                    build_payload(store, season, week, table=opts.table, now=stamp)  # the week must be publishable
                    pub = RankingsPublisher(None, "(dry run)", opts.prefix)
                    keys += [pub.week_key(season, week), "(latest.json files and index.json follow if this is the newest week)"]
                else:
                    keys += _publish(store, opts, season, week, r2, stamp)[0].keys
            except (PublishError, ValueError) as exc:
                raise RunFailure(PUBLISH_FAILURE_MARKER, f"season {season} week {week}: {exc}; rerun to republish") from exc
            done.append("rankings")
        if has_rules:
            try:
                if opts.dry_run:
                    tournament.build_payload(store, season, week, table=opts.table, now=stamp)
                    keys += tournament_keys_planned(opts, season, week)
                else:
                    keys += _publish_tournament(store, opts, season, week, r2, stamp).keys  # type: ignore[union-attr]
                done.append("tournament")
            except Exception as exc:
                if only_tournament:
                    # Keep going: one unbuildable week must not block the rest of a backfill. The
                    # run still fails at the end, naming every week that did.
                    reason = " ".join(f"{type(exc).__name__}: {exc}".split())
                    log.warning("tournament projection failed for season %s week %s", season, week, exc_info=exc)
                    failed.append(f"week={week}: {reason}")
                    continue
                else:
                    _tournament_warning(season, week, exc, out, dry_run=opts.dry_run)
        note = "" if has_rules else f" (season {season} has no tournament rules: no projection)"
        if opts.dry_run:
            out(f"{DRY_RUN_MARKER} season={season} week={week} publish-only artifacts={','.join(done) or 'none'}{note}")
            _lines([("would_publish", keys or "nothing")], out)
        else:
            _lines([("artifact_keys", keys or "nothing")], out)
            out(f"{PUBLISH_OK_MARKER} season={season} week={week} artifacts={','.join(done) or 'none'}{note}")
    if failed:
        raise RunFailure(
            TOURNAMENT_FAILURE_MARKER,
            f"season={season} {'; '.join(failed)}; the projection of these weeks is not (fully) published",
        )
    out(f"{PUBLISH_DONE_MARKER} season={season} weeks={weeks[0]}-{weeks[-1]} artifact={opts.artifact} "
        f"{'(dry run: nothing published)' if opts.dry_run else ''}".rstrip())


_MARKER_LINE_RE = re.compile(r"^[A-Z][A-Z_]+[A-Z](?=[: ]|$)")


def _league_out(out: Callable[[str], None], league: str) -> Callable[[str], None]:
    """`out` for a league other than men's: marker lines (`WEEKLY_OK season=... week=...`,
    `INGEST_FAILURE: ...`) get ` league=<league>` appended; the indented detail lines do not."""
    def tagged(line: str) -> None:
        out(f"{line} league={league}" if _MARKER_LINE_RE.match(line) else line)
    return tagged


def run(
    opts: Options, *, store: Store, api: Any = None, r2: Any = None,
    today: date | None = None, now: Callable[[], datetime] | None = None,
    out: Callable[[str], None] | None = None,
) -> int:
    """One run; returns the exit code. `api` is the league's source client (a CBBD client for
    men's, an `ingest.espn.EspnSource` for women's) or a factory of one, `r2` a
    (boto3 client, bucket) pair; both are built from the environment when needed and not given."""
    out = out or (lambda line: print(line, flush=True))
    now = now or (lambda: datetime.now(timezone.utc))
    if opts.league != MEN:
        # Women's: the same statements against the wbb_ tables, and ` league=women` at the end of
        # every marker line. The men's run takes neither branch: its store and lines are untouched.
        out = _league_out(out, opts.league)
        try:
            store = league_store(store, opts.league)
        except Exception as exc:
            out(f"{FAILURE_MARKER}: {type(exc).__name__}: {exc}")
            return 1
    try:
        _run(opts, store, api, r2, today or today_et(), now, out)
        return 0
    except RunNoop as noop:
        out(f"{NOOP_MARKER}: {noop.code}: {noop.message}")
        return 0
    except RunFailure as failure:
        out(f"{failure.marker}: {failure.message}")
        return failure.code
    except Exception as exc:
        log.exception("unexpected failure")
        out(f"{FAILURE_MARKER}: {type(exc).__name__}: {exc}")
        return 1


def _run(opts: Options, store: Store, api: Any, r2: Any, today: date, now: Callable[[], datetime], out: Callable[[str], None]) -> None:
    check_table(opts.table)
    scheduled = opts.season is None and opts.week is None and not opts.range_mode
    season = opts.season if opts.season is not None else season_for_date(today)
    selection_sunday = _configured_selection_sunday(season, today, scheduled, out, opts.league)
    if scheduled:
        start, end = season_window(selection_sunday, season)
        if not start <= today <= end:
            raise RunNoop("outside_season", f"{today} is outside the season {season} window {start}..{end}")

    if opts.publish_only:
        if opts.publishes and r2 is None:
            try:
                r2 = r2_from_env()
            except PublishError as exc:
                raise RunFailure(PUBLISH_FAILURE_MARKER, str(exc)) from exc
        _publish_only(store, opts, season, r2, today, now, out)
        return

    row = get_season_row(store, season)
    if scheduled and row is not None and resolve_week(row, today) is None:
        raise RunNoop(
            "no_week_to_publish",
            f"season {season} has no week to publish on {today} (week 1 has not ended, or the week containing "
            f"Selection Sunday {row.selection_sunday} was already published); no API call was made",
        )
    try:
        load_overrides()  # a broken file fails before any API call is spent or anything is written
    except OverrideFileError as exc:
        raise RunFailure(OVERRIDE_FAILURE_MARKER, str(exc)) from exc
    if opts.publishes and r2 is None:
        try:
            r2 = r2_from_env()  # fail before any API call or write when R2 is not configured
        except PublishError as exc:
            raise RunFailure(PUBLISH_FAILURE_MARKER, str(exc)) from exc

    ingest_lines: list[tuple[str, Any]] = []
    if opts.no_ingest:
        if opts.dry_run:
            overrides = _overrides(PlanningStore(store), season, out)  # counts, writes nothing
            ingest_lines.append(("ingest", f"skipped (--no-ingest); overrides that would change games: {len(overrides.applied)}"))
        else:
            overrides = _overrides(store, season, out)
            ingest_lines.append(("ingest", f"skipped (--no-ingest); overrides applied: {len(overrides.applied)}"))
    else:
        window = None if opts.league == MEN else women_ingest_plan(store, opts, season, today)
        # The women's ingest is stamped with the run's clock: the next window starts from that stamp.
        summary, overrides = _ingest(store, season, api, out, window, None if opts.league == MEN else now)
        if opts.league != MEN:
            ingest_lines.append(("ingest_scope", "full season" if window is None else
                                 f"week {window[0]} and the {window[1]} days before its Monday"))
        ingest_lines += [
            ("api_calls", f"{summary.api_calls} (quota remaining {summary.quota_remaining})"),
            ("d1_rows_written_ingest", summary.total_rows_written + overrides.rows_written),
            ("teams_games_fetched", f"{summary.teams_fetched} teams, {summary.games_fetched} games"),
            ("ingest_anomalies", summary.anomalies or "none"),
            ("ingest_warnings", summary.warnings or "none"),
        ]
        out("ingest: " + json.dumps({"api_calls": summary.api_calls, "quota_remaining": summary.quota_remaining,
                                     "rows_written": summary.rows_written, "anomalies": summary.anomalies,
                                     "warnings": summary.warnings}, sort_keys=True))

    row = get_season_row(store, season)
    if row is None:
        raise RunFailure(FAILURE_MARKER, f"season {season} has no seasons row: run once without --no-ingest (or the backfill-games job)", 2)

    weeks = _target_weeks(opts, row, today)
    ingest_lines.append(("weeks", f"{weeks[0]}-{weeks[-1]} of {last_week(row)} (Selection Sunday {row.selection_sunday})"))
    if opts.week is None and not opts.range_mode:
        catch_up = missing_weeks(store, opts.table, season, weeks[0])
        if len(catch_up) > opts.max_catch_up:
            raise RunFailure(
                CATCHUP_FAILURE_MARKER,
                f"weeks {catch_up} of season {season} have no rows in {opts.table} before week {weeks[0]}, more than the "
                f"catch-up limit of {opts.max_catch_up}: that is a backfill, not a Monday run. Run the \"Backfill Ratings\" "
                f"workflow (season {season}, weeks 1-{weeks[0]}; it needs no API calls) and rerun, or raise --max-catch-up",
            )
        if catch_up:
            weeks = catch_up + weeks
            ingest_lines.append(("catch_up_weeks", f"{catch_up} (no rows in {opts.table}); published in this order before week {weeks[-1]}"))

    fading = [w for w in weeks if config_for(opts.league).prior_lambda(w) > 0]
    if fading and not prior_season_available(store, season - 1):
        message = (
            f"season {season - 1} (the prior for season {season}) has no stored teams or rated games, but weeks "
            f"{fading[0]}-{fading[-1]} use it (prior weight lambda > 0); publishing rankings without priors would "
            f"be wrong. Backfill season {season - 1} (the Backfill Games workflow), or pass --allow-missing-prior"
        )
        if not opts.allow_missing_prior:
            raise RunFailure(PRIOR_FAILURE_MARKER, message)
        ingest_lines.append(("prior_season", f"MISSING, tolerated by --allow-missing-prior (weeks {fading[0]}-{fading[-1]} rated without priors)"))

    if opts.league != MEN:
        # Not a failure, as for men's (which has no staleness gate either): the window above covers
        # every stored open game, so one that is still open is one the source itself has not resolved.
        through = week_bounds(row, weeks[-1])[1]
        stale, dates = stale_games(store, season, through)
        if stale:
            out(f"{STALE_GAMES_MARKER} season={season} week={weeks[-1]}: {stale} rated game(s) dated on or before {through} "
                f"are still scheduled or in progress after the ingest, so they are not in these ratings: dates "
                f"{dates[:20]}{' ...' if len(dates) > 20 else ''}; if they were played, rerun with --full-ingest "
                f"(or the Backfill Games workflow for the season)")
    out(f"WEEKLY_RUN season={season} table={opts.table}{' DRY RUN' if opts.dry_run else ''}")
    _lines(ingest_lines, out)
    total = 0
    for week in weeks:
        total += _run_week(store, opts, season, week, r2, now, out)
    if opts.range_mode:
        out(f"RANGE_DONE season={season} weeks={weeks[0]}-{weeks[-1]} ratings_rows_written={total} "
            f"{'(dry run: nothing written or published)' if opts.dry_run else ''}".rstrip())


def parse_range(text: str) -> tuple[int, int]:
    """'3-7' or '5' -> (3, 7) / (5, 5)."""
    low, _, high = text.partition("-")
    try:
        a, b = int(low), int(high or low)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected A-B or W, got {text!r}") from None
    if a < 1 or b < a:
        raise argparse.ArgumentTypeError(f"need 1 <= A <= B, got {text!r}")
    return a, b


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--league", choices=LEAGUES, default=DEFAULT_LEAGUE,
                        help="men (default: CollegeBasketballData, the cbb/ prefix) or women (ESPN, the wbb_ tables, "
                             "the wbb/ prefix)")
    parser.add_argument("--full-ingest", action="store_true",
                        help="women's: fetch the whole season (about 130 ESPN requests; absent-game gate, team refresh) "
                             "instead of the week's window; the men's ingest is always the full season")
    parser.add_argument("--season", type=int, help="the year the season ends (2025-26 is 2026); default: today's season")
    parser.add_argument("--week", type=int, help="one explicit week; default: the week that ended yesterday")
    parser.add_argument("--weeks", type=parse_range, metavar="A-B", help="ratings-only mode: weeks A through B in order")
    parser.add_argument("--all-weeks", action="store_true", help="ratings-only mode: week 1 through the last week that has ended")
    parser.add_argument("--no-ingest", action="store_true", help="skip the ingest; rate what is stored (0 API calls)")
    parser.add_argument("--staging", action="store_true", help="write ratings_staging; publish nothing unless --publish-staging")
    parser.add_argument("--publish-staging", action="store_true", help="with --staging: publish under the cbb-staging/ prefix")
    parser.add_argument("--dry-run", action="store_true",
                        help="with --no-ingest or --publish-only: report; write and publish nothing")
    parser.add_argument("--publish-only", action="store_true",
                        help="with --season and --week / --weeks / --all-weeks: skip ingest and rating; rebuild the "
                             "artifacts from the stored ratings and upload them")
    parser.add_argument("--artifact", choices=ARTIFACTS, default="all",
                        help="with --publish-only: 'tournament' republishes only the tournament projection (default: all)")
    parser.add_argument("--max-catch-up", type=int, default=DEFAULT_MAX_CATCH_UP, metavar="N",
                        help="default mode: most earlier weeks without ratings to rate and publish first (default %(default)s)")
    parser.add_argument("--allow-missing-prior", action="store_true",
                        help="do not fail when the prior season is not stored (weeks 1-"
                             f"{BASKETBALL_DEFAULT.prior_fade_weeks - 1}, where the prior weight is > 0, then rate without priors)")
    return parser


def parse_options(argv: list[str] | None = None) -> Options:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.week is not None and (args.weeks or args.all_weeks):
        parser.error("--week cannot be combined with --weeks / --all-weeks")
    if args.weeks and args.all_weeks:
        parser.error("--weeks and --all-weeks are exclusive")
    if (args.weeks or args.all_weeks) and args.season is None:
        parser.error("--weeks / --all-weeks need an explicit --season")
    if args.week is not None and args.week < 1:
        parser.error("--week must be >= 1")
    if args.publish_staging and not args.staging:
        parser.error("--publish-staging needs --staging")
    if args.full_ingest and (args.no_ingest or args.publish_only):
        parser.error("--full-ingest cannot be combined with --no-ingest / --publish-only")
    if args.max_catch_up < 0:
        parser.error("--max-catch-up must be >= 0")
    if args.dry_run and not (args.no_ingest or args.publish_only):
        parser.error("--dry-run needs --no-ingest (an ingest writes games) or --publish-only")
    if args.publish_only:
        if args.season is None or not (args.week is not None or args.weeks or args.all_weeks):
            parser.error("--publish-only needs --season and one of --week / --weeks / --all-weeks")
        if args.staging and not args.publish_staging:
            parser.error("--publish-only with --staging needs --publish-staging (a staging run publishes nothing otherwise)")
    elif args.artifact != "all":
        parser.error("--artifact needs --publish-only")
    return Options(
        season=args.season, week=args.week, weeks=args.weeks, all_weeks=args.all_weeks, no_ingest=args.no_ingest,
        staging=args.staging, publish_staging=args.publish_staging, dry_run=args.dry_run,
        allow_missing_prior=args.allow_missing_prior, max_catch_up=args.max_catch_up,
        publish_only=args.publish_only, artifact=args.artifact, league=args.league,
        full_ingest=args.full_ingest,
    )


def main(
    argv: list[str] | None = None, *, store: Store | None = None, api: Any = None, r2: Any = None,
    today: date | None = None, now: Callable[[], datetime] | None = None,
) -> int:
    opts = parse_options(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stdout)
    try:
        store = store or get_store()
    except Exception as exc:  # e.g. the D1 variables are missing: still a marker line, not a bare traceback
        print(f"{FAILURE_MARKER}: {type(exc).__name__}: {exc}", flush=True)
        return 1
    if opts.league == MEN:
        return run(opts, store=store, api=api or CbbdClient, r2=r2, today=today, now=now)
    return run(opts, store=store, api=api or (lambda: default_client(opts.league)), r2=r2, today=today, now=now)


if __name__ == "__main__":
    sys.exit(main())
