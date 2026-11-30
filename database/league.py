"""The league dimension: men's (the default) and women's Division I basketball.

One pipeline serves both. What differs per league is listed here and nowhere else:

* TABLES: the men's tables keep their names (`seasons`, `teams`, `games`, `ratings`,
  `ratings_staging`); the women's are the same schema under `wbb_*` in the same database
  (migration 0003).
* the store: every statement in the code base is written against the men's (logical) table
  names. `league_store(store, "men")` returns the store itself, untouched, so the men's SQL is
  byte-for-byte what it always was. `league_store(store, "women")` returns a `LeagueStore`, a
  `Store` that maps the logical names to the women's tables in every statement before it reaches
  the real store, and refuses a statement that would still name a men's table.

Everything else that depends on the league (the source client, Selection Sundays, the model
config, the R2 prefix, the tournament rules) is looked up from `league_of(store)` or the run's
options, keyed by the same two names.
"""
from __future__ import annotations

import re
from typing import Any, Sequence

from database.store import Store, WriteStats, check_identifier

MEN = "men"
WOMEN = "women"
LEAGUES = (MEN, WOMEN)
DEFAULT_LEAGUE = MEN

LOGICAL_TABLES = ("seasons", "teams", "games", "ratings", "ratings_staging")
TABLES: dict[str, dict[str, str]] = {
    MEN: {t: t for t in LOGICAL_TABLES},
    WOMEN: {t: f"wbb_{t}" for t in LOGICAL_TABLES},
}

# A logical table name as a whole SQL identifier: not part of a longer name, not a column
# reference (`x.games`) and not a JSON path (`$.games`). A trailing dot (`games.week`, the
# upsert's changed-values guard) is a table qualifier and is mapped.
_TABLE_RE = re.compile(r"(?<![A-Za-z0-9_.$])(" + "|".join(sorted(LOGICAL_TABLES, key=len, reverse=True)) + r")(?![A-Za-z0-9_])")
_STRING_RE = re.compile(r"('(?:[^']|'')*')")  # single-quoted SQL string literals are left alone


def check_league(league: str) -> str:
    if league not in LEAGUES:
        raise ValueError(f"league must be one of {LEAGUES}, got {league!r}")
    return league


def table_name(league: str, table: str) -> str:
    """The physical table of a logical one (`table_name("women", "games") == "wbb_games"`)."""
    return TABLES[check_league(league)][table]


def route_sql(sql: str, league: str) -> str:
    """`sql` with every logical table name replaced by the league's table. String literals are
    not touched. The men's league returns `sql` itself."""
    mapping = TABLES[check_league(league)]
    if league == MEN:
        return sql
    parts = _STRING_RE.split(sql)
    for i in range(0, len(parts), 2):  # even parts are outside string literals
        parts[i] = _TABLE_RE.sub(lambda m: mapping[m.group(1)], parts[i])
    routed = "".join(parts)
    leftover = [p for p in _STRING_RE.split(routed)[::2] if _TABLE_RE.search(p)]
    if leftover:  # cannot happen with the substitution above; kept as the guard it is
        raise ValueError(f"statement still names a men's table after routing to {league}: {routed!r}")
    return routed


class LeagueStore(Store):
    """A `Store` whose statements all go to one league's tables. Wraps any other store."""

    def __init__(self, inner: Store, league: str):
        if isinstance(inner, LeagueStore):
            raise ValueError("a LeagueStore must wrap a plain store, not another LeagueStore")
        self._inner = inner
        self.league = check_league(league)

    @property
    def inner(self) -> Store:
        return self._inner

    def _sql(self, sql: str) -> str:
        return route_sql(sql, self.league)

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[dict]:
        return self._inner.query(self._sql(sql), params)

    def query_rows(self, sql: str, params: Sequence[Any] = ()) -> tuple[list[str], list[list]]:
        return self._inner.query_rows(self._sql(sql), params)

    def execute(self, sql: str, params: Sequence[Any] = ()) -> WriteStats:
        return self._inner.execute(self._sql(sql), params)

    def execute_batch(self, statements: Sequence[tuple[str, Sequence[Any]]]) -> WriteStats:
        return self._inner.execute_batch([(self._sql(sql), params) for sql, params in statements])

    def upsert(self, table: str, rows: Sequence[dict], key: Sequence[str], **chunking: Any) -> WriteStats:
        """`table` is the logical name; an unknown one is refused rather than passed through."""
        check_identifier(table)
        if table not in LOGICAL_TABLES:
            raise ValueError(f"unknown table {table!r}: a league store writes only {LOGICAL_TABLES}")
        return self._inner.upsert(TABLES[self.league][table], rows, key, **chunking)


def league_store(store: Store, league: str = DEFAULT_LEAGUE) -> Store:
    """The store to hand to the pipeline for `league`: the store itself for men's, a
    `LeagueStore` for women's. Idempotent for a store that is already routed to `league`."""
    check_league(league)
    current = getattr(store, "league", MEN)
    if current != league and current != MEN:
        raise ValueError(f"store is routed to {current!r}, not {league!r}")
    if league == MEN or current == league:
        return store
    return LeagueStore(store, league)


def league_of(store: Any) -> str:
    """The league a store is routed to (`men` for any plain store)."""
    return getattr(store, "league", MEN)
