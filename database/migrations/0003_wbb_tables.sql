-- Women's Division I basketball: the same five tables as the men's (0001, 0002), same columns,
-- indexes, STRICT and WITHOUT ROWID choices, under the wbb_ prefix in the same database.
-- The men's tables are not touched. Source: ESPN's scoreboard feed; ids are ESPN's integers
-- (wbb_teams.id = ESPN team id, wbb_games.id = ESPN event id; source_id repeats them as text).
-- `periods` counts the periods played: women's regulation is 4 quarters (men's is 2 halves).

CREATE TABLE wbb_seasons (
    season           INTEGER PRIMARY KEY,
    anchor_monday    TEXT NOT NULL,   -- YYYY-MM-DD, first day of week 1
    selection_sunday TEXT NOT NULL,   -- YYYY-MM-DD
    last_ingested_at TEXT             -- ISO 8601 UTC
) STRICT;

CREATE TABLE wbb_teams (
    id              INTEGER NOT NULL,
    season          INTEGER NOT NULL,
    source_id       TEXT,             -- ESPN team id
    school          TEXT NOT NULL,
    abbreviation    TEXT,
    conference_id   INTEGER NOT NULL,
    conference      TEXT NOT NULL,
    primary_color   TEXT,             -- hex without '#'
    secondary_color TEXT,
    logo            TEXT,
    logo_dark       TEXT,
    PRIMARY KEY (id, season)
) STRICT, WITHOUT ROWID;

CREATE TABLE wbb_games (
    id               INTEGER PRIMARY KEY,   -- source game id
    source_id        TEXT,                  -- ESPN game id
    season           INTEGER NOT NULL,
    week             INTEGER NOT NULL,
    game_date        TEXT NOT NULL,         -- YYYY-MM-DD, US/Eastern
    start_date       TEXT NOT NULL,         -- ISO 8601 UTC
    season_type      TEXT NOT NULL CHECK (season_type IN ('regular', 'postseason', 'preseason')),
    tournament       TEXT,                  -- NCAA / NULL
    game_type        TEXT NOT NULL,         -- STD / TRNMNT
    game_notes       TEXT,
    is_rated         INTEGER NOT NULL CHECK (is_rated IN (0, 1)),
    status           TEXT NOT NULL CHECK (status IN ('scheduled', 'in_progress', 'final', 'postponed', 'cancelled')),
    home_team_id     INTEGER NOT NULL,
    home_team        TEXT NOT NULL,
    home_score       INTEGER,               -- NULL until final
    away_team_id     INTEGER NOT NULL,
    away_team        TEXT NOT NULL,
    away_score       INTEGER,
    neutral_site     INTEGER NOT NULL CHECK (neutral_site IN (0, 1)),
    conference_game  INTEGER NOT NULL CHECK (conference_game IN (0, 1)),
    periods          INTEGER,               -- 4 = regulation, 5+ = overtime
    margin           INTEGER,
    winner_team_id   INTEGER,
    alpha            REAL
) STRICT;

CREATE INDEX wbb_games_season_week ON wbb_games (season, week);
CREATE INDEX wbb_games_season_rated ON wbb_games (season, is_rated);

CREATE TABLE wbb_ratings (
    team_id INTEGER NOT NULL,
    season  INTEGER NOT NULL,
    week    INTEGER NOT NULL,
    rating  REAL NOT NULL,
    wins    INTEGER NOT NULL,
    losses  INTEGER NOT NULL,
    PRIMARY KEY (team_id, season, week)
) STRICT, WITHOUT ROWID;

CREATE TABLE wbb_ratings_staging (
    team_id INTEGER NOT NULL,
    season  INTEGER NOT NULL,
    week    INTEGER NOT NULL,
    rating  REAL NOT NULL,
    wins    INTEGER NOT NULL,
    losses  INTEGER NOT NULL,
    PRIMARY KEY (team_id, season, week)
) STRICT, WITHOUT ROWID;
