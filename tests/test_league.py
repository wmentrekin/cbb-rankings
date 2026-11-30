"""The league dimension: table routing (`database.league`), and the proof that a women's run
never touches a men's table and a men's run never touches a women's one."""
import re
import sqlite3

import pytest

from database.league import (
    LEAGUES, LOGICAL_TABLES, TABLES, LeagueStore, _STRING_RE, _TABLE_RE, league_of, league_store, route_sql, table_name,
)
from database.local import LocalStore, MIGRATIONS_DIR
from database.store import build_upsert_sql
from ingest.planning import PlanningStore

WBB_RE = re.compile(r"\bwbb_(seasons|teams|games|ratings_staging|ratings)\b")


class SpyStore(LocalStore):
    """A LocalStore that records every statement it is asked to run."""

    def __init__(self):
        super().__init__(":memory:")
        self.statements: list[str] = []

    def query(self, sql, params=()):
        self.statements.append(sql)
        return super().query(sql, params)

    def query_rows(self, sql, params=()):
        self.statements.append(sql)
        return super().query_rows(sql, params)

    def execute(self, sql, params=()):
        self.statements.append(sql)
        return super().execute(sql, params)

    def execute_batch(self, statements):
        self.statements.extend(sql for sql, _ in statements)
        return super().execute_batch(statements)


def mens_tables_named(sql: str) -> list[str]:
    """Men's table names used as identifiers in a statement (string literals ignored)."""
    return [m for part in _STRING_RE.split(sql)[::2] for m in _TABLE_RE.findall(part)]


def assert_only_womens_tables(statements):
    assert statements
    offenders = [s for s in statements if mens_tables_named(s)]
    assert offenders == []
    assert any(WBB_RE.search(s) for s in statements)


def assert_only_mens_tables(statements):
    assert statements
    assert [s for s in statements if "wbb_" in s] == []
    assert any(mens_tables_named(s) for s in statements)


def test_the_two_leagues_and_their_tables():
    assert LEAGUES == ("men", "women")
    assert TABLES["men"] == {t: t for t in LOGICAL_TABLES}
    assert TABLES["women"] == {"seasons": "wbb_seasons", "teams": "wbb_teams", "games": "wbb_games",
                               "ratings": "wbb_ratings", "ratings_staging": "wbb_ratings_staging"}
    assert table_name("women", "games") == "wbb_games" and table_name("men", "games") == "games"
    with pytest.raises(ValueError):
        table_name("juniors", "games")


def test_the_womens_tables_have_the_mens_schema(store):
    """Same columns, types, NOT NULL, defaults and primary keys, the same indexes, STRICT and
    WITHOUT ROWID: the DDL of each wbb_ table is the men's with the names changed."""
    def ddl(name):
        return store.query("SELECT sql FROM sqlite_master WHERE name = ?", [name])[0]["sql"]

    def normal(sql):
        return re.sub(r"\s+", " ", re.sub(r"--[^\n]*", "", sql)).strip()

    for table in LOGICAL_TABLES:
        men = store.query(f"PRAGMA table_info({table})")
        women = store.query(f"PRAGMA table_info(wbb_{table})")
        assert men == women and men, table
        assert normal(ddl(f"wbb_{table}")) == normal(ddl(table)).replace(f"CREATE TABLE {table} ", f"CREATE TABLE wbb_{table} ")
    for index in ("games_season_week", "games_season_rated"):
        assert normal(ddl(f"wbb_{index}")) == normal(ddl(index)).replace(index, f"wbb_{index}").replace("ON games ", "ON wbb_games ")
    indexes = {r["name"] for r in store.query("SELECT name FROM sqlite_master WHERE type = 'index' AND name NOT LIKE 'sqlite_%'")}
    assert indexes == {"games_season_week", "games_season_rated", "wbb_games_season_week", "wbb_games_season_rated"}


def test_one_new_migration_creates_the_womens_tables_and_leaves_the_others_alone():
    names = sorted(p.name for p in MIGRATIONS_DIR.glob("*.sql"))
    assert names == ["0001_games_tables.sql", "0002_ratings_tables.sql", "0003_wbb_tables.sql"]
    text = (MIGRATIONS_DIR / "0003_wbb_tables.sql").read_text()
    created = re.findall(r"CREATE (?:TABLE|INDEX) (\w+)", text)
    assert created == ["wbb_seasons", "wbb_teams", "wbb_games", "wbb_games_season_week", "wbb_games_season_rated",
                       "wbb_ratings", "wbb_ratings_staging"]
    assert "DROP" not in text.upper() and "ALTER" not in text.upper()


@pytest.mark.parametrize("sql, routed", [
    ("SELECT id FROM teams WHERE season = ?", "SELECT id FROM wbb_teams WHERE season = ?"),
    ("SELECT * FROM games WHERE season = ? AND is_rated = 1", "SELECT * FROM wbb_games WHERE season = ? AND is_rated = 1"),
    ("SELECT r.team_id FROM ratings r JOIN teams t ON t.id = r.team_id AND t.season = r.season",
     "SELECT r.team_id FROM wbb_ratings r JOIN wbb_teams t ON t.id = r.team_id AND t.season = r.season"),
    ("SELECT DISTINCT week FROM ratings_staging WHERE season = ?", "SELECT DISTINCT week FROM wbb_ratings_staging WHERE season = ?"),
    ("DELETE FROM ratings WHERE season = json_extract(?1, '$.season')", "DELETE FROM wbb_ratings WHERE season = json_extract(?1, '$.season')"),
    ("SELECT season FROM seasons WHERE season = ?", "SELECT season FROM wbb_seasons WHERE season = ?"),
    # not table names: a column reference, a JSON path, a string literal, a longer identifier
    ("SELECT x.games, '$.teams', 'games' AS label, games_played FROM stats x", "SELECT x.games, '$.teams', 'games' AS label, games_played FROM stats x"),
    ("SELECT name FROM d1_migrations", "SELECT name FROM d1_migrations"),
])
def test_route_sql(sql, routed):
    assert route_sql(sql, "women") == routed
    assert route_sql(sql, "men") is sql  # the men's statement is the very same object
    assert route_sql(routed, "women") == routed  # routing twice changes nothing


def test_the_upsert_statement_is_routed_including_its_changed_values_guard():
    men = build_upsert_sql("games", ["id", "week", "is_rated"], ["id"])
    women = route_sql(men, "women")
    assert women == build_upsert_sql("wbb_games", ["id", "week", "is_rated"], ["id"])
    assert "wbb_games.week IS NOT excluded.week" in women and not mens_tables_named(women)


def test_league_store_for_men_is_the_store_itself(store):
    assert league_store(store) is store and league_store(store, "men") is store
    assert league_of(store) == "men"
    with pytest.raises(ValueError):
        league_store(store, "juniors")


def test_league_store_for_women_wraps_once_and_reports_its_league(store):
    women = league_store(store, "women")
    assert isinstance(women, LeagueStore) and women.league == "women" and league_of(women) == "women" and women.inner is store
    assert league_store(women, "women") is women
    with pytest.raises(ValueError):
        LeagueStore(women, "women")
    assert league_of(PlanningStore(women)) == "women" and league_of(PlanningStore(store)) == "men"


def test_a_womens_store_reads_and_writes_only_the_womens_tables():
    spy = SpyStore()
    women = league_store(spy, "women")
    row = {"team_id": 1, "season": 2027, "week": 1, "rating": 1.5, "wins": 1, "losses": 0}
    assert women.upsert("ratings", [row], ("team_id", "season", "week")).rows_written == 1
    assert women.upsert("ratings", [row], ("team_id", "season", "week")).rows_written == 0  # the guard survives routing
    assert women.query("SELECT COUNT(*) AS n FROM ratings")[0]["n"] == 1
    assert women.query_rows("SELECT team_id FROM ratings WHERE season = ?", [2027]) == (["team_id"], [[1]])
    women.execute("DELETE FROM ratings_staging WHERE season = ?", [2027])
    women.execute_batch([("DELETE FROM ratings WHERE week = ?", [9])])
    assert_only_womens_tables(spy.statements)
    assert spy.query("SELECT COUNT(*) AS n FROM ratings")[0]["n"] == 0  # the men's table is empty
    assert spy.query("SELECT COUNT(*) AS n FROM wbb_ratings")[0]["n"] == 1
    with pytest.raises(ValueError, match="unknown table"):
        women.upsert("d1_migrations", [{"name": "x"}], ("name",))
    with pytest.raises(ValueError, match="unknown table"):
        women.upsert("wbb_games", [{"id": 1}], ("id",))  # logical names only: no double routing


def test_a_planning_store_over_a_womens_store_plans_against_the_womens_tables():
    spy = SpyStore()
    women = league_store(spy, "women")
    row = {"team_id": 1, "season": 2027, "week": 1, "rating": 1.5, "wins": 1, "losses": 0}
    women.upsert("ratings", [row], ("team_id", "season", "week"))
    planner = PlanningStore(women)
    planner.upsert("ratings", [row, {**row, "team_id": 2}], ("team_id", "season", "week"))
    assert (planner.plans["ratings"].new, planner.plans["ratings"].unchanged) == (1, 1)
    assert_only_womens_tables(spy.statements)


def test_strict_check_constraints_hold_on_the_womens_tables(store):
    women = league_store(store, "women")
    with pytest.raises(sqlite3.Error):
        women.execute("INSERT INTO ratings (team_id, season, week, rating, wins, losses) VALUES (1, 2027, 1, 'x', 0, 0)")
