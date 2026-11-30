"""The weekly NCAA tournament projection: the field the rankings would select if the season ended
with that week. A pure function of the week's ranked rows (the same rows, in the same order, as the
rankings payload, so `rank` is the published rank) plus a hand-maintained list of ineligible teams.
No API call, no table.

A season takes part only if it has an entry in `RULES`; any other season builds nothing
(`build_payload` returns None), which is not an error. Rules for 2026-27 (season 2027), the first
76-team tournament:

- Teams in `tournament_ineligible.json` for the season are removed from consideration entirely.
  Every listed name must match a team in the week's ranked rows (`teams.school`, exact), otherwise
  the build fails naming it: a typo must not let an ineligible team in.
- Automatic qualifiers: the highest-ranked eligible team of each conference. The number of
  conferences with an eligible team must equal the rules' `automatic` (32), otherwise the build
  fails rather than produce a wrong-sized field. A team with no conference is never an automatic
  qualifier but can be at-large.
- At-large: the next highest-ranked eligible teams (44).
- Opening Round: the 12 lowest-ranked automatic qualifiers and the 12 lowest-ranked at-large teams;
  each group sorted by rank and paired by adjacency (1-2, 3-4, ...): 6 + 6 games.
- Seed lines: 52 direct teams + 12 games = 64 slots. A game sorts by its better team's rank. Slots
  in that order, four per line, seeds 1-16.
- `last_four_in`: the 4 lowest-ranked at-large teams. `first_four_out`: the next 4 eligible teams
  not selected. `conference_bids`: every conference with a team in the field, bids descending then
  name. `ineligible`: the season's list with each team's conference.

Payload (a contract with the site; `T` is one team):

    {"season": 2027, "week": 3, "generated_at_utc": "...",
     "format": {"field": 76, "automatic": 32, "at_large": 44, "opening_round": 24},
     "seed_lines": [{"seed": 1, "slots": [{"kind": "direct", "teams": [T]}, ...4]}, ...16],
     "last_four_in": [T x4], "first_four_out": [T x4],
     "conference_bids": [{"conference": "SEC", "bids": 11}, ...],
     "ineligible": [{"team": "...", "conference": "...", "reason": "..."}]}
    T = {"team", "conference", "logo", "record", "rank", "bid": "automatic"|"at_large"|null}

`format.opening_round` counts TEAMS (24 = 12 games), like the other three numbers. A slot of kind
`opening_round` has two teams, the better-ranked first. `bid` is null only in `first_four_out`.
`record` is formatted exactly as in the rankings payload ("W-L").
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from artifacts.rankings import rank_rows, stored_week
from database.league import MEN, check_league, league_of
from database.store import Store

INELIGIBLE_FILE = Path(__file__).resolve().parent / "tournament_ineligible.json"
BUBBLE_SIZE = 4
AUTOMATIC, AT_LARGE = "automatic", "at_large"


class TournamentError(RuntimeError):
    """The projection cannot be built from this week's data (or its configuration is wrong)."""


@dataclass(frozen=True)
class TournamentRules:
    field: int
    automatic: int
    at_large: int
    opening_round_automatic: int  # the lowest-ranked automatic qualifiers that play an Opening Round game
    opening_round_at_large: int   # the lowest-ranked at-large teams that do
    slots_per_line: int = 4

    def __post_init__(self) -> None:
        if min(self.automatic, self.at_large, self.slots_per_line) < 1 or self.field != self.automatic + self.at_large:
            raise ValueError(f"field {self.field} must be automatic {self.automatic} + at-large {self.at_large}")
        for name, playing, group in (("automatic", self.opening_round_automatic, self.automatic),
                                     ("at-large", self.opening_round_at_large, self.at_large)):
            if playing < 0 or playing % 2 or playing > group:
                raise ValueError(f"Opening Round {name} teams must be an even number from 0 to {group}, got {playing}")
        if self.slots % self.slots_per_line:
            raise ValueError(f"{self.slots} slots do not fill seed lines of {self.slots_per_line}")

    @property
    def opening_round_teams(self) -> int:
        return self.opening_round_automatic + self.opening_round_at_large

    @property
    def slots(self) -> int:
        """Direct teams plus Opening Round games."""
        return self.field - self.opening_round_teams // 2

    @property
    def seed_lines(self) -> int:
        return self.slots // self.slots_per_line

    def as_format(self) -> dict[str, int]:
        return {"field": self.field, "automatic": self.automatic, "at_large": self.at_large,
                "opening_round": self.opening_round_teams}


# Season (the year it ends) -> rules. A season that is not here has no projection.
RULES: dict[int, TournamentRules] = {
    2027: TournamentRules(field=76, automatic=32, at_large=44, opening_round_automatic=12, opening_round_at_large=12),
}


# The women's tournament: the same 76-team format from 2026-27 (32 automatic + 44 at-large, a
# 24-team opening round). Kept apart from RULES so the men's table is exactly what it was.
WOMEN_RULES: dict[int, TournamentRules] = {
    2027: TournamentRules(field=76, automatic=32, at_large=44, opening_round_automatic=12, opening_round_at_large=12),
}
# The women's ineligible teams: a file of its own with the same shape, so the men's file is unchanged.
WOMEN_INELIGIBLE_FILE = Path(__file__).resolve().parent / "tournament_ineligible_women.json"


def rules_for(season: int, league: str = MEN) -> TournamentRules | None:
    table = RULES if check_league(league) == MEN else WOMEN_RULES
    return table.get(int(season))


def load_ineligible(season: int, path: Path | str | None = None, *, league: str = MEN) -> list[dict[str, str]]:
    """The season's `[{"team", "reason"}]` from the league's file (`{"<season>": [...]}`:
    `tournament_ineligible.json` for men's, `tournament_ineligible_women.json` for women's); a
    season that is not in the file has none. A malformed file raises `TournamentError`."""
    if path is None:
        path = INELIGIBLE_FILE if check_league(league) == MEN else WOMEN_INELIGIBLE_FILE
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise TournamentError(f"cannot read the ineligible-teams file {path}: {type(exc).__name__}: {exc}") from exc
    if not isinstance(data, dict):
        raise TournamentError(f"{path}: expected an object keyed by season")
    entries = data.get(str(season), [])
    if not isinstance(entries, list):
        raise TournamentError(f"{path}: season {season} must be a list of {{team, reason}} entries")
    seen: set[str] = set()
    for entry in entries:
        ok = isinstance(entry, dict) and set(entry) == {"team", "reason"} and all(
            isinstance(entry[k], str) and entry[k].strip() for k in ("team", "reason"))
        if not ok:
            raise TournamentError(f"{path}: season {season}: every entry needs exactly a non-empty \"team\" and \"reason\", got {entry!r}")
        if entry["team"] in seen:
            raise TournamentError(f"{path}: season {season}: {entry['team']!r} is listed twice")
        seen.add(entry["team"])
    return [{"team": e["team"], "reason": e["reason"]} for e in entries]


def _conference(row: Mapping[str, Any]) -> str | None:
    value = row.get("conference")
    return value.strip() or None if isinstance(value, str) else None


def _team(row: Mapping[str, Any], bid: str | None) -> dict[str, Any]:
    return {"team": row["team"], "conference": _conference(row), "logo": row.get("logo") or None,
            "record": row["record"], "rank": int(row["rank"]), "bid": bid}


def _pairs(rows: Sequence[Mapping[str, Any]]) -> list[tuple[Mapping[str, Any], Mapping[str, Any]]]:
    return [(rows[i], rows[i + 1]) for i in range(0, len(rows), 2)]


def build_field(
    ranked: Sequence[Mapping[str, Any]], rules: TournamentRules, ineligible: Sequence[Mapping[str, str]] = (),
) -> dict[str, Any]:
    """The projection for one week, without the season/week/timestamp envelope. `ranked` is the
    rankings list: rows with `rank` (unique), `team`, `conference`, `logo`, `record`. Raises
    `TournamentError` when the rules cannot be met."""
    rows = sorted(ranked, key=lambda r: int(r["rank"]))
    ranks = [int(r["rank"]) for r in rows]
    if len(set(ranks)) != len(ranks):
        raise TournamentError("ranked rows have duplicate ranks")

    names = {r["team"] for r in rows}
    unknown = [e["team"] for e in ineligible if e["team"] not in names]
    if unknown:
        raise TournamentError(
            f"ineligible team(s) {unknown} match no team in this week's rankings: correct the name(s) in "
            f"artifacts/tournament_ineligible.json to the stored teams.school spelling (or remove the entry)"
        )
    reasons = {e["team"]: e["reason"] for e in ineligible}
    eligible = [r for r in rows if r["team"] not in reasons]

    automatic: dict[str, Mapping[str, Any]] = {}
    for row in eligible:  # best first, so the first team seen of a conference is its qualifier
        conference = _conference(row)
        if conference is not None and conference not in automatic:
            automatic[conference] = row
    if len(automatic) != rules.automatic:
        raise TournamentError(
            f"{len(automatic)} conferences have an eligible team but the rules expect {rules.automatic} automatic "
            f"qualifiers (field {rules.field}); not building a wrong-sized field. Conferences: {sorted(automatic)}"
        )
    aq_ranks = {int(r["rank"]) for r in automatic.values()}
    aqs = [r for r in eligible if int(r["rank"]) in aq_ranks]
    others = [r for r in eligible if int(r["rank"]) not in aq_ranks]
    if len(others) < rules.at_large:
        raise TournamentError(f"only {len(others)} eligible teams are left for {rules.at_large} at-large bids")
    at_large, out = others[:rules.at_large], others[rules.at_large:]
    bid = {int(r["rank"]): AUTOMATIC for r in aqs} | {int(r["rank"]): AT_LARGE for r in at_large}

    def team(row: Mapping[str, Any]) -> dict[str, Any]:
        return _team(row, bid.get(int(row["rank"])))

    playing_aq = aqs[len(aqs) - rules.opening_round_automatic:]
    playing_al = at_large[len(at_large) - rules.opening_round_at_large:]
    playing = {int(r["rank"]) for r in playing_aq + playing_al}
    slots = [(int(r["rank"]), {"kind": "direct", "teams": [team(r)]}) for r in aqs + at_large if int(r["rank"]) not in playing]
    slots += [(int(a["rank"]), {"kind": "opening_round", "teams": [team(a), team(b)]}) for a, b in _pairs(playing_aq) + _pairs(playing_al)]
    slots.sort(key=lambda s: s[0])
    per_line = rules.slots_per_line
    seed_lines = [
        {"seed": i + 1, "slots": [slot for _, slot in slots[i * per_line:(i + 1) * per_line]]}
        for i in range(rules.seed_lines)
    ]

    bids: dict[str, int] = {}
    for row in aqs + at_large:
        conference = _conference(row)
        if conference is not None:
            bids[conference] = bids.get(conference, 0) + 1
    by_name = {r["team"]: r for r in rows}
    return {
        "format": rules.as_format(),
        "seed_lines": seed_lines,
        "last_four_in": [team(r) for r in at_large[-BUBBLE_SIZE:]],
        "first_four_out": [team(r) for r in out[:BUBBLE_SIZE]],
        "conference_bids": [
            {"conference": c, "bids": n} for c, n in sorted(bids.items(), key=lambda kv: (-kv[1], kv[0].casefold(), kv[0]))
        ],
        "ineligible": [
            {"team": e["team"], "conference": _conference(by_name[e["team"]]), "reason": e["reason"]} for e in ineligible
        ],
    }


def field_teams(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Every team in the field, in slot order."""
    return [t for line in payload["seed_lines"] for slot in line["slots"] for t in slot["teams"]]


def build_payload(
    store: Store, season: int, week: int, *, table: str = "ratings", now: datetime | None = None,
) -> dict[str, Any] | None:
    """The week's projection from the STORED ratings, or None when the season has no rules. Raises
    ValueError when the week has no stored ratings, `PublishError` when its rows do not all join to
    a team (as the rankings payload does) and `TournamentError` when the rules cannot be met."""
    league = league_of(store)
    rules = rules_for(season, league)
    if rules is None:
        return None
    ranked = rank_rows(stored_week(store, season, week, table))
    if not ranked:
        raise ValueError(f"no stored ratings in {table} for season {season} week {week}")
    rows = [{**r, "record": f"{int(r['wins'])}-{int(r['losses'])}"} for r in ranked]
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return {
        "season": season, "week": week, "generated_at_utc": stamp.isoformat(),
        **build_field(rows, rules, load_ineligible(season) if league == MEN else load_ineligible(season, league=league)),
    }
