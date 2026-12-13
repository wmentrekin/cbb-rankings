# cbb-rankings

A convex quadratic program that ranks NCAA Division I men's basketball teams from game outcomes,
ported from `cfb-rankings`. A weekly GitHub Actions job ingests games from
[CollegeBasketballData](https://collegebasketballdata.com) into Cloudflare D1, solves the model,
and publishes JSON rankings to R2 for the site.

Status: storage, ingestion, result overrides, backfill, the model, the weekly run and publishing to
R2. Not live until the launch checklist below is done.

The same pipeline also rates women's Division I basketball, selected with `--league women` (the
default everywhere is `men`): see "Women's basketball" below. Everything in the other sections
describes the men's league and applies to the women's unless that section says otherwise.

## Storage

Cloudflare D1 (SQLite). The schema lives in `database/migrations/` and is applied with
`wrangler d1 migrations` (`wrangler.jsonc` holds the database binding only). Python reaches D1
through the REST API with `database.d1.D1Client`; `database.local.LocalStore` is the same
interface on `sqlite3` for tests and local runs. `get_store()` picks one from `CBB_STORE`.

Tables: `seasons`, `teams` (D-I teams per season), `games`, `ratings`, `ratings_staging`, and the
women's twins `wbb_seasons`, `wbb_teams`, `wbb_games`, `wbb_ratings`, `wbb_ratings_staging`.

Budgets and rules for contributors: see "Storage rules" in `AGENTS.md` (100,000 rows written per
day on the free plan, an extra write per index, 30 s per request, writes through the JSON-text
upsert with the changed-values guard). What was verified on real D1 (storage task): a 1,200-row
`games` upsert sent in chunks of 500, 500 and 200 rows, and a 365-row `ratings` upsert. A full
6,300-game season in one run and the cost of changed rows have not been run against real D1.

## Ingestion

`ingest/` pulls D-I teams and games from the CollegeBasketballData API (behaviour documented in
`docs/source-probe.md`) into the store through `store.upsert`, so reruns write nothing for
unchanged rows.

```
CBB_STORE=local uv run python -m ingest.run season 2026   # teams + every game (full season)
CBB_STORE=local uv run python -m ingest.run week 2027 3   # games for week 3's window (manual, cheap)
```

The scheduled weekly path is the full-season ingest (`ingest.run.ingest_season`, 4 API calls): it
refreshes the teams, re-derives `is_rated` for every game and heals a missed week. `week` is a
cheap manual shortcut. Both print a JSON summary (API calls, rows fetched and upserted, rows
written per table, games dropped, anomalies, warnings, `ok`, `failures`) and then re-apply the
operator overrides. They exit non-zero, printing `INGEST_FAILURE: <reasons>`, when `ok` is false
and print/log `OVERRIDE_FAILURE` for a failed override entry. Needs `CBBD_API_KEY` (in agent
sessions a placeholder such as `proxy-injected` is fine; a proxy supplies the real header).

Rules:

- `teams` is `/teams?season=S` (D-I only). A game side whose team id is not in that season's teams
  is non-D-I; games with both sides non-D-I are dropped and counted.
- Played means `winner_team_id IS NOT NULL`: a `final` with both scores present and unequal.
  Anything else stores NULL scores, margin, winner and alpha. A rated, played game is
  `is_rated = 1 AND winner_team_id IS NOT NULL`, and W-L records count rated, played games only (an
  `exclude` override removes a game from both the rating and the record). These are defined once in
  `ingest/rules.py` (`PLAYED_SQL`, `RATED_PLAYED_SQL`, `is_played`, `is_rated_played`). A final with
  a missing score or a tie (the source has 0-0 finals against non-D-I schools) is logged, counted
  as the anomaly `final_score_missing` / `final_tie`, and stored with its status `final` but no
  result and `is_rated = 0`.
- `winner_team_id`, `margin = abs(home - away)` and `alpha` (1.0 neutral, 0.8 home win, 1.2 away
  win; `ingest.derive.AlphaConfig`) follow the football pipeline.
- `game_date` is the US/Eastern date of `start_date`; a timestamp without an offset, or a bare date,
  is rejected (that row is a `malformed_row`). `is_rated` = regular season and
  `game_date <= selection_sunday` and a usable result for finals (conference tournaments and
  in-season events included; NCAA, NIT and Crown are postseason).
- Guards on the stored season, each counted as an anomaly kind: a stored game absent from a complete
  season fetch is neutralized (`is_rated = 0`, status `cancelled`, row kept: `absent_from_source`;
  at most the allowance below, because more is a truncated fetch),
  and rows with the same team pair and `game_date` that would all be rated and played keep only the
  largest id rated (`duplicate_rated_pair`). A changed D-I team count is a warning; teams are never
  deleted.
- Gates (`IngestSummary.ok`, `.failures`): no teams or games fetched, dropped or malformed rows above
  a threshold (the larger of 5 and 0.5% of rows; env `INGEST_MAX_DROPPED`), or more stored games absent
  from a full season fetch than the allowance (the larger of 5 and 0.5% of the stored games of the
  season; env `INGEST_MAX_ABSENT`). In that last case NOTHING is neutralized and no game row is written
  (teams and the seasons row are still upserted), the failure names the count and the first ids, and
  the run is not stamped. When the source really removed that many games, an operator reruns with
  `python -m ingest.run season S --allow-absent N` or `scripts/backfill_games.py --season S
  --allow-absent N` (the weekly run has no such flag). `last_ingested_at` is stamped only by a run
  that passed every gate, after all writes. The API calls precede the first write.
- Weeks (`ingest/weeks.py`, used by every later task): Monday-Sunday buckets of Eastern game dates
  from the season's stored `anchor_monday`; earlier games fold into week 1. The anchor is the
  Monday on or before the first date with 20 or more games, computed once when the season row is
  created and never recomputed. `resolve_week(season_row, today)` returns the week that ended on
  the Sunday before the current week (a Monday run publishes yesterday's week), or None before
  week 1 has ended and after the week containing Selection Sunday has been published.
- Selection Sunday is entered by hand in `ingest/seasons.json` and must be a Sunday. An entry marked
  `provisional` logs a warning on every run until confirmed; a missing season is an error that says
  what to add (and fails the weekly run from November 1 through March 31, see below). A season's
  entry must exist before September; the file has 2025, 2026 and 2027. After correcting a date, run `ingest.run season S`: it warns that the season is
  re-rated and recomputes `is_rated` for every game (`ingest_week` refuses, it cannot re-rate the
  season).
- `ingest_week` needs a season that was fully ingested (`last_ingested_at` set), so run
  `ingest.run season S` once per season first. It fetches `[Monday - 10 days, Sunday]` of the week
  (previous week and late corrections included) and teams only if none are stored. It never
  neutralizes absent games.

API budget (about 1,000 calls a month, shared with a live football pipeline): a full season is 4
calls (1 teams + 1 per 3,000 games; `/games` is capped at 3,000 rows); a week is 1 call (2 if teams
are missing). Every HTTP request sent, retries included, is counted in `CbbdClient.calls` and
reported in the summary together with `X-CallLimit-Remaining`. Once that header is below
`CBBD_QUOTA_FLOOR` (default 50) the client raises `QuotaFloorError` instead of making another call,
and a 429 is retried only once unless it carries `Retry-After`, so a spent quota fails fast. A
response without a readable `X-CallLimit-Remaining` header cannot enforce that floor: the summary
then carries a warning (once per run) and the run does not fail.

## Overrides

`ingest/game_result_overrides.json` (shipped empty: `{"version": 1, "overrides": []}`) holds
operator corrections, reviewed in pull requests and re-applied on every run. Three kinds:

```json
{"kind": "score", "game_id": 401, "season": 2026, "home_team_id": 52, "away_team_id": 99,
 "home_score": 70, "away_score": 72, "periods": 2, "reason": "Official scorer corrected the final"}
{"kind": "exclude", "game_id": 402, "season": 2026, "home_team_id": 52, "away_team_id": 721,
 "reason": "Exhibition against a non-D-I school that the source lists as official"}
{"kind": "site", "game_id": 213466, "season": 2026, "home_team_id": 902, "away_team_id": 344,
 "neutral_site": false, "swap_home_away": true, "reason": "Played at Washington State's arena"}
```

`score` re-derives winner, margin and alpha; `exclude` sets `is_rated = 0` (periods is optional);
`site` fixes the source's inverted-site quirks by setting `neutral_site` and optionally swapping
home and away (`swap_home_away`), then re-derives winner, margin and alpha. A game takes at most one
`score` or `site` entry plus optionally one `exclude`. Season and team ids must match the stored
game or that entry fails with `OVERRIDE_FAILURE` in the log (the other entries still apply, and CI
should fail on the marker). A re-ingest overwrites an overridden game, so
`ingest.overrides.apply_overrides(store, season)` must run after every ingest and before the model
(`ingest.run` and the backfill do it themselves, also after an ingest that failed a gate after
writing rows, so a failed run never leaves an overridden game reverted). The weekly run validates
the file before it spends an API call or writes anything (`OVERRIDE_FAILURE`).

A `score` override that points at a game which later becomes cancelled, or is neutralized because the
source dropped it, fails (`only a final game can be re-scored`), as does any entry whose team ids or
season no longer match the stored game. The weekly run then stops with `OVERRIDE_FAILURE` naming the
game id on every run until a person removes or corrects the entry in
`ingest/game_result_overrides.json`: this is intended, such a game needs a human decision. (`exclude`
and `site` entries on such a game still apply harmlessly.) Details and write budget: `AGENTS.md`.

## Backfill

```
uv run python scripts/backfill_games.py --season 2026                  # dry run (default)
uv run python scripts/backfill_games.py --season 2026 --week 3 --apply # write one week
```

Ingest only, no model. A full season whose fetch lacks more than a few of the stored games (more than
the larger of 5 and 0.5%) fails and writes no game rows; `--allow-absent N` accepts a real removal. The dry run fetches from the API (it spends calls: 4 for a full season, 1
for a week, from the quota shared with football) and prints what would be written: rows per table,
estimated D1 rows written (about 19,000 for a fresh full season), anomalies, warnings, calls and
quota left. `--apply` writes, re-applies the overrides and prints `BACKFILL_APPLIED season=S
[week=W]`; it refuses an estimate above `--max-rows-written` (default 40,000; D1's free plan allows
100,000 per day). Exit is non-zero on a fetch failure, an `INGEST_FAILURE` (nothing is written then)
or an `OVERRIDE_FAILURE`. The estimate for CHANGED rows is a model that has not been verified
against real D1. The same job is the
manual "Backfill Games" workflow (inputs `season`, `week`, `apply`, `max_rows_written`, `allow_absent`).

## Weekly run and publishing

`main.py` is the entry point of the Monday job (workflow `weekly-update.yml`: started Mondays 11:23 UTC
by the Cloudflare Worker in personal-site/scheduler via workflow_dispatch, with a gated fallback cron
`23 15 * * 1` that skips itself when the Worker's run succeeded; plus a manual dispatch with optional
`season` and `week`):

```
uv run python main.py                                   # today's season: the week that ended yesterday, after catching up missed weeks
uv run python main.py --season 2027 --week 4            # one explicit week
uv run python main.py --season 2027 --week 4 --staging  # writes ratings_staging, publishes nothing
uv run python main.py --season 2026 --all-weeks --no-ingest --dry-run   # ratings backfill plan
```

One run: validate the override file -> `ingest_season` (4 API calls) -> `apply_overrides` -> catch-up
weeks -> prior-season check -> `rate_week` -> upsert `ratings` (rounded to 6 decimals, stale rows of
that season and week deleted) -> publish the week artifacts to R2 -> summary and
`WEEKLY_OK season=S week=W`. The workflow then calls the `PERSONAL_SITE_DEPLOY_HOOK_URL` deploy hook,
only after a run that printed `WEEKLY_OK`.

Catch-up: in the default mode every week from 1 to the resolved week that has no rows in `ratings`
is rated, written and published first, in ascending order (one `WEEKLY_OK` line per week and a
`catch_up_weeks` line in the summary), so a failed or skipped Monday heals on the next run and deltas
are computed against the right previous week. At most 4 earlier weeks per run (`--max-catch-up`);
more is `CATCHUP_FAILURE`, which tells the operator to run the "Backfill Ratings" workflow (a
first-ever run in mid-season does not silently backfill the whole season). The prior-season check
covers catch-up weeks too. An explicit `--week`, `--weeks` or `--all-weeks` never catches up. A week
whose ratings were written but whose upload failed is not "missing"; republish it with `--week`.

Markers (printed on their own line; each stops the run and exits non-zero unless noted):

| Marker | Meaning |
| --- | --- |
| `WEEKLY_NOOP: <code>: <why>` | exit 0, nothing done, no API call, no deploy hook. Codes: `outside_season` (April through October, or after the Sunday following Selection Sunday), `no_week_to_publish` (week 1 has not ended, or the Selection Sunday week was already published) |
| `WEEKLY_WARNING: ...` | exit 0 (printed before a `WEEKLY_NOOP`): in September or October the upcoming season is not in `ingest/seasons.json`; add it now, because from November 1 the run fails. Repeated as a job annotation |
| `TOURNAMENT_WARNING season=S week=W: ...` | exit 0, the run continues to `WEEKLY_OK`: the tournament projection of that week could not be built or uploaded (rankings are published). Fix the cause and republish with `--publish-only --artifact tournament`. Repeated as a job annotation |
| `TOURNAMENT_FAILURE` | only with `--publish-only --artifact tournament`: the projection could not be built or uploaded; non-zero exit |
| `INGEST_FAILURE` | `IngestSummary.ok` is false, or the fetch raised (including the quota floor); nothing after it runs, so stale ratings are never republished. Rows the ingest already wrote stay, but the overrides are re-applied first |
| `OVERRIDE_FAILURE` | an override entry or the file failed; the run stops before the model (a known-wrong game would be rated) |
| `CATCHUP_FAILURE` | more earlier weeks without ratings than `--max-catch-up` (4): run the "Backfill Ratings" workflow for the season, then rerun |
| `PRIOR_FAILURE` | weeks 1-9 (prior weight above 0) need season S-1's games stored: backfill it, or pass `--allow-missing-prior` |
| `MODEL_FAILURE` | `ModelSolveError` / `NoTeamsError`; nothing written |
| `WRITE_FAILURE` | the ratings write failed; nothing published, a rerun is idempotent |
| `PUBLISH_FAILURE` | R2 not configured, or an upload or listing failed; ratings stay written, the site is not rebuilt |
| `WEEKLY_FAILURE` | usage errors (exit 2), anything unexpected, and a season missing from `ingest/seasons.json` on a date from November 1 through March 31 (the message names the file and the entry to add; forgetting it is red, never a silent no-op) |
| `WEEKLY_OK` | success; `RANGE_DONE` closes a range run, `WEEKLY_DRY_RUN` replaces `WEEKLY_OK` in a dry run |

The season of a scheduled run comes from the calendar alone (August through December belong to the
season ending next year). From November 1 through March 31 it must be in `ingest/seasons.json`
(`WEEKLY_FAILURE` otherwise); April through October never fail, so the cron may fire all year.

A season with no `seasons` row yet (a new season's first Monday) is ingested first (the only way to
learn its anchor) when the date is inside the season window, then the week is resolved; every other
Monday decides from `ingest/seasons.json` and the stored row without an API call.

Modes: `--season` / `--week` override the target (a week must have ended and be on or before the
Selection Sunday week). `--weeks A-B` or `--all-weeks` (season required) rate weeks in order from
stored data after one ingest, or none with `--no-ingest`; `--dry-run` (needs `--no-ingest`) rates,
compares with the stored ratings and prints what would be written and published. `--staging` writes
`ratings_staging` and publishes nothing, unless `--publish-staging` publishes under `cbb-staging/`
(the production prefix is never touched by a staging run; the staging ingest still writes `games`
and `teams`). Reruns are idempotent: unchanged ratings write 0 rows; artifacts are re-uploaded
(the week file differs only in `generated_at_utc`).

Artifacts (`artifacts/`): the week payload is built from the STORED `ratings` joined to `teams`, so a
republish equals the original: `{season, week, generated_at_utc, rankings: [{rank, team, conference,
logo, record, rating, delta}]}`, ranked by rating descending then team name (case-insensitive) then team id (equal stored ratings are possible, so the order is made explicit), `rating` rounded to 2
decimals, `delta` = previous rank minus rank against the greatest earlier week of the season that
has ratings. R2 keys (prefix `cbb/`; same bucket as football, whose `rankings/` and `schedule/` keys
are never listed, read or written):

```
cbb/rankings/{season}/week-{WW}.json   cbb/rankings/{season}/latest.json
cbb/rankings/latest.json               cbb/rankings/index.json   {generated_at_utc, latest_season, latest_week, seasons:[{season, weeks}]}
```

`latest.json` files only move when the published week is the newest (a backfill of an old week
leaves them alone); the index is rebuilt by listing the bucket. Publishing never swallows an error, and a week whose ratings rows do not all join a `teams` row is
refused (`PUBLISH_FAILURE` naming the missing team ids) rather than published short.
Typical size: about 85 KB per week file (365 teams, indented JSON), 1.6 MB for a 19-week season.

### Tournament projection

For seasons with rules (`RULES` in `artifacts/tournament.py`; 2026-27, season 2027, is the first:
earlier seasons used a 68-team format and get no artifact, silently), every published week also
gets the NCAA tournament field its rankings would select, built from the same stored rows as the
rankings payload (so `rank` is the published rank). No API call, no table.

```
cbb/tournament/{season}/week-{WW}.json   cbb/tournament/index.json   (same shape as the rankings index)
```

There are no `latest.json` files for the projection; the index, rebuilt by listing
`cbb/tournament/`, names the latest season and week. Staging runs use `cbb-staging/tournament/`.

Rules for 2027 (76 teams):

- Ineligible teams are removed from consideration entirely; everyone else keeps the real rank.
- 32 automatic qualifiers: the highest-ranked eligible team of each conference. If the number of
  conferences with an eligible team is not 32 the build fails instead of publishing a wrong-sized
  field. A team without a conference is never an automatic qualifier but can be at-large.
- 44 at-large: the next highest-ranked eligible teams.
- Opening Round: the 12 lowest-ranked automatic qualifiers and the 12 lowest-ranked at-large teams,
  each group sorted by rank and paired by adjacency (1-2, 3-4, ...): 6 + 6 games.
- Seed lines: 52 direct teams + 12 games = 64 slots, a game placed at its better team's rank, slots
  ordered by rank, four per line, seeds 1-16.
- `last_four_in`: the 4 lowest-ranked at-large teams; `first_four_out`: the next 4 eligible teams.

```
{season, week, generated_at_utc,
 format: {field: 76, automatic: 32, at_large: 44, opening_round: 24},      opening_round counts teams (12 games)
 seed_lines: [{seed, slots: [{kind: "direct" | "opening_round", teams: [T]}]}],   16 lines x 4 slots; a game has 2 teams, better-ranked first
 last_four_in: [T], first_four_out: [T],                                  first_four_out teams have bid null
 conference_bids: [{conference, bids}],                                   bids descending, then name
 ineligible: [{team, conference, reason}]}
T = {team, conference, logo, record, rank, bid: "automatic" | "at_large" | null}
```

Ineligible teams live in `artifacts/tournament_ineligible.json`, keyed by season:

```json
{"2027": [{"team": "Detroit Mercy", "reason": "APR postseason ban"}]}
```

`team` must be the exact `teams.school` spelling (the `team` shown in the rankings). To amend the
list, edit the file (add or remove an entry, or add a season key), commit, and republish the weeks
already out with the publish-only command below. A listed name that matches no team in the week's
rankings fails the projection of that week, naming it, so a typo cannot let an ineligible team in.
The 2027 list: Mercyhurst, West Georgia, New Haven, West Florida (reclassifying from Division II)
and Detroit Mercy, Alabama A&M (APR postseason bans).

Failure policy (owner decision): in the weekly run the projection is published after the rankings,
and a failure to build or upload it does NOT fail the run. It prints one line

```
TOURNAMENT_WARNING season=2027 week=12: <reason>; ...
```

(a warning annotation in the workflow), the run still ends `WEEKLY_OK` and the site is rebuilt with
the new rankings; the site then shows no projection for that week until it is republished.

Publish-only mode and the projection backfill: `--publish-only` (with `--season` and `--week`,
`--weeks A-B` or `--all-weeks`) skips ingest and rating and writes nothing to D1; it rebuilds the
artifacts of those weeks from the stored ratings and uploads them. `--artifact tournament` limits it
to the projection, so rankings files are not rewritten:

```
uv run python main.py --season 2027 --all-weeks --publish-only --artifact tournament --dry-run   # builds, lists keys, uploads nothing
uv run python main.py --season 2027 --all-weeks --publish-only --artifact tournament
```

or the "Backfill Ratings" workflow with `publish_only` = `tournament` (or `all`), `destination`
production (or staging-published), dry run unless `apply` is ticked; it does not rebuild the site.
Each week prints `PUBLISH_OK season=S week=W artifacts=...`, the run ends with `PUBLISH_DONE`. With
`--artifact tournament` a failure is `TOURNAMENT_FAILURE` and a non-zero exit; with the default
`--artifact all` a rankings failure is `PUBLISH_FAILURE` and a projection failure stays a
`TOURNAMENT_WARNING`. With `--staging` it needs `--publish-staging` (reads `ratings_staging`).

Budgets: a Monday run is 4 CBBD calls; D1 rows written are the changed games (1 row each, more only
when `week` or `is_rated` change), 365 `ratings` rows (WITHOUT ROWID, one row per insert) and the
season stamp, roughly 1,500 (changed-row costs are unverified against real D1); R2 is 4 puts and a
listing, plus 2 puts and a listing for the tournament projection. A full-season ratings backfill is 365 x 19 = 6,935 D1 rows and no API call.

### Launch checklist (operator; not executed by any code)

1. Add the GitHub secrets: `CBBD_API_KEY`, `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_D1_DATABASE_ID`,
   `CLOUDFLARE_API_TOKEN`, `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`,
   `R2_BUCKET_NAME`, `PERSONAL_SITE_DEPLOY_HOOK_URL`. No cost. `CLOUDFLARE_D1_DATABASE_ID` must
   equal `database_id` in `wrangler.jsonc`: the migrations go to the database named there, the
   pipeline writes to the one in the secret. The R2 token is bucket-wide (R2 tokens cannot be
   scoped to a prefix), so football's `rankings/` and `schedule/` keys are protected only by the
   prefix guard in `artifacts/r2.py`.
2. Run "Apply D1 Migrations" once (see "Migrations" below; it needs only `CLOUDFLARE_API_TOKEN`
   and `CLOUDFLARE_ACCOUNT_ID`). Until the tables exist every later step fails on its first write.
3. Backfill games with "Backfill Games" (dry run, then apply; the apply reuses the dry run's
   responses): season 2026 (2025-26, the prior of the current season) and season 2027 (2026-27).
   Each is 4 API calls and about 19,000 D1 rows written for a full season (the 2027 slice is smaller
   until the schedule fills in); both on one day stay well under the 100,000 per day limit. Optional:
   season 2025 (2024-25) as well (4 calls, about 19,000 rows) so that weeks 1-9 of 2025-26 have
   priors. `ingest/seasons.json` already has the 2025 entry (Selection Sunday 2025-03-16, a Sunday,
   checked by a test), so the dry run works as it stands. Without season 2025 stored, weeks 1-9 of
   season 2026 can only be rated with `allow_missing_prior` ticked.
4. Backfill ratings with "Backfill Ratings": staging first (`destination` staging, dry run, then
   apply; then `staging-published` to check the R2 files), then `production`. For the weeks already
   played of 2027 (and `all` for 2026). 0 API calls; D1 rows 365 per week per table (2026: 6,935;
   2027 weeks 1-3: 1,095), staging and production each; R2 about 5 requests per week. Weeks 1-9 of
   2026 need season 2025 stored (step 3, optional), or `allow_missing_prior` ticked. Deltas need the earlier weeks
   stored, so backfill every week from 1.
5. Selection Sunday 2027 is confirmed: 2027-03-14, as entered in `ingest/seasons.json` (the date
   decides `is_rated` and the last published week).
6. Enable the weekly schedule: it is active once `weekly-update.yml` is on the default branch; the
   first scheduled Monday run costs 4 API calls and the D1 rows above, and it catches up any of the
   season's earlier weeks that step 4 left without ratings (up to 4; more is a `CATCHUP_FAILURE`).
   Add the next season to `ingest/seasons.json` before September: from November 1 a missing entry
   fails the run. Optionally rehearse one week
   with "Test Week Run" first (4 calls, 365 `ratings_staging` rows plus the ingest writes).
7. On the site repository, flip the basketball sport from optional to required, then rebuild (the
   weekly job's deploy hook does it every Monday; "Backfill Ratings" does not call the hook).

## Women's basketball

`--league women` on `main.py`, `scripts/backfill_games.py` and `python -m ingest.run` (and the
`league` input of the manual workflows) runs the same code for women's Division I: the same model,
gates, guards, overrides, artifacts and markers. No flag means men's, and a men's run executes the
same SQL against the same tables, writes the same R2 keys and prints the same lines as before.

| | men (default) | women |
| --- | --- | --- |
| Source | CollegeBasketballData (`CbbdClient`, key, 4 calls a season) | ESPN's public scoreboard feed (`ingest/espn.py`, `EspnClient`; no key, one request per day) |
| Tables (same D1 database) | `seasons`, `teams`, `games`, `ratings`, `ratings_staging` | `wbb_seasons`, `wbb_teams`, `wbb_games`, `wbb_ratings`, `wbb_ratings_staging` (migration `0003`, same schema) |
| R2 prefix | `cbb/` (staging `cbb-staging/`) | `wbb/` (staging `wbb-staging/`), same key layout and JSON shapes, `tournament/` included |
| Selection Sundays | `ingest/seasons.json` | `ingest/seasons_women.json` (2026: 2026-03-15, 2027: 2027-03-14) |
| Model config | `BASKETBALL_DEFAULT` | `WOMEN_DEFAULT`: the same except `target_gap_for_median` 6.0 (half the 2025-26 median margin of 12) |
| Tournament | `RULES`, `artifacts/tournament_ineligible.json` | `WOMEN_RULES` (2027: 76 = 32 + 44, 24 in the opening round), `artifacts/tournament_ineligible_women.json` |
| Marker lines | as documented above | the same, each ending in ` league=women` (`WEEKLY_OK season=2027 week=4 league=women`) |

How the league is routed (`database/league.py`): every statement in the code base names the men's
tables. A men's run uses the store as it is. A women's run wraps it in `LeagueStore`, which maps
the five table names to their `wbb_` twins in every statement before it reaches D1 (and refuses a
statement that would still name a men's table), so no SQL is written twice. Log lines and
summaries of a women's run therefore show the logical names (`table=ratings` means `wbb_ratings`).
`tests/test_main_women.py` runs whole men's and women's runs against a recording store and asserts
that neither ever names the other's tables or R2 keys.

The source (`ingest/espn.py`; the module docstring has the details). ESPN's feed is mapped to the
row shapes of the men's source, so everything after the fetch is shared:

- Team and game ids are ESPN's integers. `school` is ESPN's `location` ("South Carolina"); logos are
  ESPN's default and dark 500 px images. Conference labels are ESPN's short names, renamed to the
  men's spelling where they differ for the same conference (`A10` -> `A-10`, `Atlantic Sun` -> `ASUN`).
- Division I set: ESPN's `/teams?groups=50` list for the current season; for an earlier season (the
  list is current-only) the teams that carry a conference in that season's games. The two agree
  exactly for 2026-27 (363 teams). A side that is not in the season's teams is non-D-I, as for men's.
- Regular season and conference tournaments are rated, nothing after Selection Sunday (NCAA, WBIT
  and WNIT are `postseason`). A forfeit (one in 2025-26, scored 2-0) is stored as `cancelled`.
  Bracket placeholders ("TBD at TBD") are skipped and counted in a warning. `periods` counts
  quarters: 4 is regulation.
- Dates: ESPN's are UTC; `game_date` and the week come from the US/Eastern date, as for men's.
- Requests: sequential, at least 0.5 s apart, gzip, at most `ESPN_MAX_REQUESTS` (default 400) per
  run. A full season is one request per calendar day plus three (about 130-150). A normal Monday
  does NOT re-fetch the season as the men's does; it fetches a window of days, about 11 requests
  (`main.women_ingest_plan`). The window is derived from stored data, never from
  `last_ingested_at`: it starts 3 days (late score corrections) before the earlier of (a) the
  Monday of the first week the run rates, catch-up weeks included, and (b) the date of the earliest
  stored game that is still `scheduled` or `in_progress`, and it ends on the Sunday of the last week
  the run rates. So every week a run rates is fetched in full by that run, and a game played on a
  day no run fetched (a missed Monday; a staging rehearsal or one-week backfill of an OLDER week,
  which share the games tables and the stamp with production) is still stored as open and pulls
  the window back to it. No narrower ingest can make a later run skip a day.
- Reconciliation: the whole season is fetched instead when the scheduled run's week is a multiple
  of 4 (`FULL_INGEST_EVERY_WEEKS`), with `--full-ingest`, when the season was never ingested (a new
  season's first Monday), when the window would exceed 45 days, or when Selection Sunday changed
  in the file. A full-season ingest is the men's weekly path: team and conference refresh, the
  absent-game gate (a stored game ESPN no longer lists is neutralized; too many fail the run) and
  every correction older than the look-back. The manual switch in the workflows is "Backfill
  Games" with `league` women, a blank week and `apply`.
- `STALE_GAMES_WARNING season=S week=W: N rated game(s) dated on or before <Sunday> are still
  scheduled or in progress after the ingest ... dates [...]` (women's runs; exit unaffected, the run
  goes on to `WEEKLY_OK`; a job annotation in the workflow): the source itself has not given those
  games a result, so they are not in the ratings. Like the men's run, which has no staleness gate,
  it never fails the run whatever the count.
- Failure: any status other than 200 after the retries, a body that is not JSON, or a response or
  event that lacks a field the adapter depends on raises (`EspnError` / `EspnSchemaError`) before
  anything is written: the women's run ends `INGEST_FAILURE ... league=women` and publishes
  nothing. Unknown status or season-type values are counted as the men's source's are
  (`unknown_status`, `unknown_season_type`) and fail the run above the dropped-rows threshold.

Risks of the feed: it is undocumented and unofficial, with no contract, quota header or support.
A schema change or blocking stops the women's update only (loudly, as above); the men's job runs
first and independently. ESPN may also revise past data; the 3-day look-back and a periodic
full-season backfill are the mitigation. Operator overrides for women's games carry
`"league": "women"` in `ingest/game_result_overrides.json` (entries without it are men's).

Ineligible for the 2027 tournament (women's file): Mercyhurst, West Georgia, New Haven and West
Florida, all reclassifying from Division II on the same timeline as in the men's file (all four
are in ESPN's women's Division I list). The men's APR bans do not apply.

Workflows: "Weekly Rankings" runs the men's job, then the women's (`weekly-women`), whatever the
men's result; the women's job needs no `CBBD_API_KEY`. Each job calls the deploy hook after its
own `WEEKLY_OK`, so the site is rebuilt when either league published. "Backfill Games", "Backfill
Ratings" and "Test Week Run" take `league` (default men).

### Women's launch checklist (operator; not executed by any code)

1. Run "Apply D1 Migrations" once: it creates the five `wbb_` tables (migration `0003`). No new
   secret is needed. Until then every women's job fails on its first statement; the men's are not
   affected.
2. "Backfill Games" with `league` women, season 2026 (2025-26, the prior), dry run, then `apply`;
   then season 2027. About 150 and 125 ESPN requests (a dry run and its apply are separate
   workflow runs, so each fetches); about 18,500 D1 rows written per season on first insert
   (6,054 games x 3 + 363 teams), both on one day under the 100,000 limit.
3. "Backfill Ratings" with `league` women, season 2027, weeks `all`: `destination` staging (dry
   run, then apply), then `staging-published` to check the files under `wbb-staging/`, then
   `production`. 363 rows per week per table; no ESPN request.
4. Enable: nothing to switch on. Once the workflow file is on the default branch the Monday run
   executes the women's job after the men's. If step 2 or 3 was skipped the first women's Monday
   fetches the whole season itself, and fails with `PRIOR_FAILURE` or `CATCHUP_FAILURE` (women's
   job only) until they are done.
5. The site shows the women's rankings once `wbb/` has data (the selector is the site's task).
   Add each new season to `ingest/seasons_women.json` before September, as for men's.

## Model

`model/` holds the optimization (`model/README.md`: formulation, configuration, differences from
football). `model.pipeline.rate_week(store, season, week)` reads a season from the store and
returns raw and published ratings, records and diagnostics without writing anything. Proven against
golden outputs of the real football code at cfb-rankings 40a6b4f (`tests/test_model_parity.py`).
As in football there is no lower bound on ratings in the solve, and the stored/published ratings are
the solve shifted by one constant so the lowest team reads 0.01; prior-season ratings are used raw.
Production runs football's solver (OSQP) and, like football, takes the solver's value for ratings
the objective leaves undetermined (owner decision 2026-11-24); if OSQP does not reach `optimal`, the
run falls back to CLARABEL with the least-optimal rule and records a warning. The differences from
football are configuration (`BASKETBALL_DEFAULT`): the prior fades out at week 10 (scale 1050), the
median-margin game demands 5 rating points (half the 2025-26 median margin of 10, football's
proportion), and the CLARABEL fallback.

## Setup

```
uv sync
uv run pytest -q
```

CI uses `uv sync --frozen` and `uv run --frozen`. Copy `.env.example` to `.env` for local runs. Secrets (set in the repository settings for
Actions): `CBBD_API_KEY`, `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_D1_DATABASE_ID`, `CLOUDFLARE_API_TOKEN`
(D1 edit permission), `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET_NAME`
(R2 object read/write on the bucket) and `PERSONAL_SITE_DEPLOY_HOOK_URL` (used by the weekly
workflow only). Use `CBB_STORE=local` to run against a local sqlite file instead. Optional
settings: `CBBD_QUOTA_FLOOR` (default 50), `INGEST_MAX_DROPPED` and `INGEST_MAX_ABSENT` (see
`.env.example`; leave the latter unset for the weekly run, use `--allow-absent` for a one-off).

## Migrations

Add `database/migrations/NNNN_description.sql`, then run the "Apply D1 Migrations" workflow
(manual), or locally `npx wrangler@4 d1 migrations apply cbb-rankings --remote` with
`CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID` set. Applied migrations are tracked in the
`d1_migrations` table and are never edited.

## Workflows

- `tests.yml` - pytest on every push and pull request
- `apply-migrations.yml` - manual D1 migration apply
- `backfill-games.yml` - manual ingest-only backfill, dry run unless `apply` is ticked
- `weekly-update.yml` - Mondays (and manual): the men's weekly run and its deploy hook, then
  the women's (a separate job that starts when the men's has finished, whatever its result). The
  personal-site scheduler Worker dispatches it at 11:23 UTC; the cron (15:23 UTC) is a fallback whose
  `gate` job skips the run when a successful Worker (workflow_dispatch) run exists since that Monday
  11:23 UTC, and otherwise runs it and then fails a final `worker-missed` job on purpose so GitHub
  emails the owner. The Worker uses the file name: do not rename it.
- `d1-backup.yml` - Wednesdays (and manual): `scripts/backup_d1.py` exports D1 as SQL to the shared R2
  bucket at `backups/cbb-d1/<YYYY-MM-DD>.sql` and keeps the newest 26 (football backs up to
  `backups/d1/`; only `backups/cbb-d1/` is ever pruned). Dispatched by the Worker at 11:23 UTC, with
  the same gated fallback at 19:23 UTC. An export blocks every other D1 query, so it shares the
  `weekly-rankings` group and queues behind a pipeline run.
- `test-week-run.yml` - manual `main.py --staging` rehearsal of one week
- `backfill-ratings.yml` - manual ratings-only backfill from stored games, dry run unless `apply` is ticked;
  `publish_only` republishes artifacts (all, or the tournament projection only) from stored ratings

Operator note on concurrency: `weekly-update.yml`, `backfill-games.yml`, `backfill-ratings.yml`,
`test-week-run.yml` and `d1-backup.yml` share the concurrency group `weekly-rankings` (`cancel-in-progress: false`), so two
D1 writers never overlap and a running job is never cancelled halfway. GitHub keeps only ONE waiting run
per group and a newer waiting run replaces (cancels) an older waiting one. A Monday run queued behind a
long manual backfill can therefore be dropped if another of these workflows is dispatched meanwhile.
Do not dispatch any of them while the Monday run (Worker 11:23 UTC, fallback 15:23 UTC) or the
Wednesday backup (11:23 UTC, fallback 19:23 UTC) is queued or about to start; each manual
workflow prints a reminder when it starts. If a Monday run shows as cancelled, rerun it; the missed week
is also caught up automatically by the next run. There is no simple, correct way to exempt the
scheduled run from this (separate groups would let two writers overlap), so it is documented, not
engineered around.
