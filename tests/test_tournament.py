"""The tournament projection: the pure field builder, the stored-rows payload and its publisher."""
import json
from datetime import datetime, timezone

import pytest

from artifacts import tournament
from artifacts.r2 import PublishError, RankingsPublisher, TournamentPublisher
from artifacts.rankings import build_payload as build_rankings_payload
from artifacts.tournament import (
    RULES,
    TournamentError,
    TournamentRules,
    build_field,
    build_payload,
    field_teams,
    load_ineligible,
    rules_for,
)
from tests.fake_s3 import FakeS3
from tests.test_rankings_payload import add_ratings, add_team

NOW = datetime(2026, 11, 23, 10, 0, tzinfo=timezone.utc)
R2027 = RULES[2027]
T_KEYS = ["team", "conference", "logo", "record", "rank", "bid"]


def conference_of(rank: int) -> str | None:
    """SYNTHETIC layout of 100 ranked teams in 32 conferences: ranks 1-60 cycle through four big
    conferences P1-P4, ranks 61-88 are the only good team of M01-M28, ranks 89-100 are more
    members of M01-M12. So the automatic qualifiers are ranks 1-4 and 61-88."""
    if rank <= 60:
        return f"P{(rank - 1) % 4 + 1}"
    return f"M{(rank - 61) % 28 + 1:02d}"


def ranked(n: int = 100, **conference_by_rank) -> list[dict]:
    rows = []
    for rank in range(1, n + 1):
        rows.append({"rank": rank, "team": f"T{rank:03d}", "conference": conference_of(rank),
                     "logo": f"https://logo/{rank}.png", "record": f"{n - rank}-{rank}", "rating": 100.0 - rank})
    for key, conference in conference_by_rank.items():
        rows[int(key[1:]) - 1]["conference"] = conference
    return rows


def name(rank: int) -> str:
    return f"T{rank:03d}"


def slot_ranks(field) -> list[list[int]]:
    return [[t["rank"] for t in slot["teams"]] for line in field["seed_lines"] for slot in line["slots"]]


def ranks(teams) -> list[int]:
    return [t["rank"] for t in teams]


# -- rules ------------------------------------------------------------------------------------------

def test_the_2027_rules_and_no_rules_for_other_seasons():
    assert (R2027.field, R2027.automatic, R2027.at_large) == (76, 32, 44)
    assert (R2027.opening_round_automatic, R2027.opening_round_at_large, R2027.slots, R2027.seed_lines) == (12, 12, 64, 16)
    assert R2027.as_format() == {"field": 76, "automatic": 32, "at_large": 44, "opening_round": 24}
    assert sorted(RULES) == [2027]
    assert rules_for(2026) is None and rules_for(2028) is None and rules_for(2027) is R2027


@pytest.mark.parametrize("kwargs", [
    dict(field=70, automatic=32, at_large=44, opening_round_automatic=12, opening_round_at_large=12),  # does not add up
    dict(field=76, automatic=32, at_large=44, opening_round_automatic=11, opening_round_at_large=12),  # cannot pair
    dict(field=76, automatic=32, at_large=44, opening_round_automatic=34, opening_round_at_large=12),  # more than the group
    dict(field=76, automatic=32, at_large=44, opening_round_automatic=12, opening_round_at_large=10),  # 65 slots
])
def test_inconsistent_rules_are_rejected(kwargs):
    with pytest.raises(ValueError):
        TournamentRules(**kwargs)


# -- selection --------------------------------------------------------------------------------------

def test_selection_automatic_is_the_top_team_of_each_conference_and_at_large_the_next_44():
    field = build_field(ranked(), R2027)
    assert list(field) == ["format", "seed_lines", "last_four_in", "first_four_out", "conference_bids", "ineligible"]
    assert field["format"] == {"field": 76, "automatic": 32, "at_large": 44, "opening_round": 24}
    teams = field_teams(field)
    assert all(list(t) == T_KEYS for t in teams)
    automatic = sorted(t["rank"] for t in teams if t["bid"] == "automatic")
    at_large = sorted(t["rank"] for t in teams if t["bid"] == "at_large")
    assert automatic == [1, 2, 3, 4] + list(range(61, 89))
    assert at_large == list(range(5, 49))
    assert len({t["conference"] for t in teams if t["bid"] == "automatic"}) == 32
    assert teams[0] == {"team": "T001", "conference": "P1", "logo": "https://logo/1.png", "record": "99-1", "rank": 1, "bid": "automatic"}
    assert field["ineligible"] == []


def test_sixteen_lines_of_four_slots_and_76_distinct_teams():
    field = build_field(ranked(), R2027)
    assert [line["seed"] for line in field["seed_lines"]] == list(range(1, 17))
    assert all(len(line["slots"]) == 4 for line in field["seed_lines"])
    slots = [s for line in field["seed_lines"] for s in line["slots"]]
    assert [s["kind"] for s in slots].count("direct") == 52 and [s["kind"] for s in slots].count("opening_round") == 12
    assert all(len(s["teams"]) == (1 if s["kind"] == "direct" else 2) and list(s) == ["kind", "teams"] for s in slots)
    teams = field_teams(field)
    assert len(teams) == 76 == len({t["team"] for t in teams}) == len({t["rank"] for t in teams})


def test_pairing_and_slot_order_at_large_games_mid_bracket_and_automatic_games_at_the_bottom():
    field = build_field(ranked(), R2027)
    slots = slot_ranks(field)
    assert slots[:36] == [[r] for r in range(1, 37)]                               # seeds 1-9: direct
    assert slots[36:42] == [[37, 38], [39, 40], [41, 42], [43, 44], [45, 46], [47, 48]]  # the 12 lowest at-large, paired 1-2, 3-4, ...
    assert slots[42:58] == [[r] for r in range(61, 77)]                            # the 20 automatic qualifiers that do not play
    assert slots[58:] == [[77, 78], [79, 80], [81, 82], [83, 84], [85, 86], [87, 88]]    # the 12 lowest automatic qualifiers
    keys = [s[0] for s in slots]
    assert keys == sorted(keys)  # a game sorts by its better team, listed first
    lines = {line["seed"]: line["slots"] for line in field["seed_lines"]}
    assert [s["kind"] for s in lines[10]] == ["opening_round"] * 4
    assert [s["kind"] for s in lines[11]] == ["opening_round", "opening_round", "direct", "direct"]
    assert [s["kind"] for s in lines[15]] == ["direct", "direct", "opening_round", "opening_round"]
    assert [s["kind"] for s in lines[16]] == ["opening_round"] * 4
    for slot in lines[10]:
        assert {t["bid"] for t in slot["teams"]} == {"at_large"}
    for slot in lines[16]:
        assert {t["bid"] for t in slot["teams"]} == {"automatic"}


def test_an_at_large_game_is_placed_between_automatic_qualifiers_by_its_better_rank():
    # SYNTHETIC: the top teams of M01-M06 are moved up to ranks 37, 39, ... between the at-large teams.
    rows = ranked(**{f"r{37 + 2 * i}": f"M{i + 1:02d}" for i in range(6)}, **{f"r{61 + i}": "P1" for i in range(6)})
    field = build_field(rows, R2027)
    slots = slot_ranks(field)
    automatic = {t["rank"] for t in field_teams(field) if t["bid"] == "automatic"}
    assert {37, 39, 41, 43, 45, 47} <= automatic and len(automatic) == 32
    # the 12 lowest at-large teams are now 44..54 (even) and 49-54 around those qualifiers
    games = [s for s in slots if len(s) == 2]
    assert games[:6] == [[38, 40], [42, 44], [46, 48], [49, 50], [51, 52], [53, 54]]
    assert slots.index([39]) == slots.index([38, 40]) + 1 and slots.index([41]) == slots.index([38, 40]) + 2
    assert [s[0] for s in slots] == sorted(s[0] for s in slots)


def test_bubble_lists():
    field = build_field(ranked(), R2027)
    assert ranks(field["last_four_in"]) == [45, 46, 47, 48] and {t["bid"] for t in field["last_four_in"]} == {"at_large"}
    assert ranks(field["first_four_out"]) == [49, 50, 51, 52] and {t["bid"] for t in field["first_four_out"]} == {None}
    assert all(list(t) == T_KEYS for t in field["last_four_in"] + field["first_four_out"])


def test_first_four_out_is_short_when_few_teams_are_left():
    field = build_field(ranked(n=90), R2027)  # 90 teams: 76 in, 14 out
    assert len(field["first_four_out"]) == 4
    rows = [r for r in ranked() if r["rank"] <= 50 or 61 <= r["rank"] <= 88]  # 78 teams
    assert ranks(build_field(rows, R2027)["first_four_out"]) == [49, 50]


def test_conference_bids_cover_every_conference_in_the_field_sorted_by_bids_then_name():
    field = build_field(ranked(), R2027)
    bids = field["conference_bids"]
    assert bids[:4] == [{"conference": f"P{i}", "bids": 12} for i in (1, 2, 3, 4)]
    assert bids[4:] == [{"conference": f"M{i:02d}", "bids": 1} for i in range(1, 29)]
    assert sum(b["bids"] for b in bids) == 76 and len(bids) == 32


def test_a_team_without_a_conference_is_never_automatic_but_can_be_at_large():
    rows = ranked(r1=None, r10="", r99=None)
    field = build_field(rows, R2027)
    by_rank = {t["rank"]: t for t in field_teams(field)}
    assert by_rank[1]["bid"] == "at_large" and by_rank[1]["conference"] is None
    assert by_rank[10]["bid"] == "at_large" and by_rank[10]["conference"] is None  # an empty string reads as none
    assert by_rank[5]["bid"] == "automatic"  # P1's best team is now rank 5
    assert 99 not in by_rank
    assert sum(b["bids"] for b in field["conference_bids"]) == 74  # the two teams without a conference are in no row
    assert all(b["conference"] for b in field["conference_bids"])


# -- ineligible teams -------------------------------------------------------------------------------

def test_an_ineligible_automatic_qualifier_is_replaced_by_the_next_team_of_its_conference():
    ineligible = [{"team": name(61), "reason": "Reclassifying"}]  # M01's best; its next team is rank 89
    field = build_field(ranked(), R2027, ineligible)
    teams = {t["rank"]: t for t in field_teams(field)}
    assert 61 not in teams and teams[89]["bid"] == "automatic" and teams[89]["conference"] == "M01"
    assert teams[89]["rank"] == 89  # the real published rank, not a re-numbered one
    assert len(teams) == 76 and sum(t["bid"] == "automatic" for t in teams.values()) == 32
    assert slot_ranks(field)[-1] == [88, 89]  # it is now the lowest automatic qualifier
    assert field["ineligible"] == [{"team": name(61), "conference": "M01", "reason": "Reclassifying"}]


def test_an_ineligible_at_large_team_is_skipped_everywhere():
    ineligible = [{"team": name(5), "reason": "APR postseason ban"}, {"team": name(50), "reason": "APR postseason ban"}]
    field = build_field(ranked(), R2027, ineligible)
    in_field = {t["rank"] for t in field_teams(field)}
    assert 5 not in in_field and 49 in in_field and len(in_field) == 76
    assert ranks(field["last_four_in"]) == [46, 47, 48, 49]
    assert ranks(field["first_four_out"]) == [51, 52, 53, 54]  # 50 is ineligible, so it is not "out" either
    assert [e["team"] for e in field["ineligible"]] == [name(5), name(50)]  # the file's order


def test_an_unknown_ineligible_name_fails_naming_it():
    with pytest.raises(TournamentError, match=r"\['Detroit Mercey'\].*tournament_ineligible\.json"):
        build_field(ranked(), R2027, [{"team": name(5), "reason": "x"}, {"team": "Detroit Mercey", "reason": "typo"}])


def test_a_wrong_number_of_conferences_is_an_error_not_a_wrong_sized_field():
    rows = [r for r in ranked() if r["conference"] != "M28"]
    with pytest.raises(TournamentError, match="31 conferences have an eligible team but the rules expect 32"):
        build_field(rows, R2027)
    with pytest.raises(TournamentError, match="33 conferences"):
        build_field(ranked(r100="M29"), R2027)
    # a conference whose only team is ineligible has no qualifier either
    with pytest.raises(TournamentError, match="31 conferences"):
        build_field(ranked(), R2027, [{"team": name(88), "reason": "x"}])


def test_too_few_teams_for_the_at_large_bids_is_an_error():
    rows = [r for r in ranked() if r["rank"] <= 40 or 61 <= r["rank"] <= 88]
    with pytest.raises(TournamentError, match="only 36 eligible teams are left for 44 at-large bids"):
        build_field(rows, R2027)


def test_duplicate_ranks_are_refused_and_row_order_does_not_matter():
    rows = ranked()
    assert build_field(list(reversed(rows)), R2027) == build_field(rows, R2027)
    rows[1]["rank"] = 1
    with pytest.raises(TournamentError, match="duplicate ranks"):
        build_field(rows, R2027)


# -- the ineligible file ----------------------------------------------------------------------------

def test_the_shipped_ineligible_file():
    entries = load_ineligible(2027)
    assert [e["team"] for e in entries] == ["Mercyhurst", "West Georgia", "New Haven", "West Florida", "Detroit Mercy", "Alabama A&M"]
    assert all(set(e) == {"team", "reason"} and e["reason"] for e in entries)
    assert load_ineligible(2026) == [] and load_ineligible(2028) == []
    assert set(json.loads(tournament.INELIGIBLE_FILE.read_text())) == {"2027"}


@pytest.mark.parametrize("text", [
    "not json", "[]", '{"2027": {"team": "A"}}', '{"2027": [{"team": "A"}]}', '{"2027": [{"team": "A", "reason": ""}]}',
    '{"2027": [{"team": "A", "reason": "x", "optional": true}]}',
    '{"2027": [{"team": "A", "reason": "x"}, {"team": "A", "reason": "y"}]}',
])
def test_a_malformed_ineligible_file_is_an_error(tmp_path, text):
    path = tmp_path / "ineligible.json"
    path.write_text(text)
    with pytest.raises(TournamentError):
        load_ineligible(2027, path)
    with pytest.raises(TournamentError):
        load_ineligible(2027, tmp_path / "missing.json")


# -- the payload from stored rows ---------------------------------------------------------------------

SMALL = TournamentRules(field=8, automatic=3, at_large=5, opening_round_automatic=2, opening_round_at_large=2, slots_per_line=2)


def seed_small(store, season=2027, table="ratings"):
    """SYNTHETIC: 10 teams in 3 conferences; Bravo and Alpha are tied on the stored rating."""
    teams = [(1, "Alpha", "East"), (2, "Bravo", "East"), (3, "Charlie", "West"), (4, "Delta", "East"), (5, "Echo", "West"),
             (6, "Foxtrot", "East"), (7, "Golf", "South"), (8, "Hotel", "West"), (9, "India", ""), (10, "Juliet", "South")]
    for team_id, school, conference in teams:
        add_team(store, team_id, school, conference, logo=None if team_id == 3 else f"https://logo/{team_id}.png", season=season)
    ratings = {1: 90.0, 2: 90.0, 3: 80.0, 4: 70.0, 5: 60.0, 6: 50.0, 7: 40.0, 8: 30.0, 9: 20.0, 10: 10.0}
    add_ratings(store, 3, {t: (r, 10 - t, t) for t, r in ratings.items()}, season=season, table=table)


@pytest.fixture
def small_rules(monkeypatch, tmp_path):
    monkeypatch.setitem(tournament.RULES, 2027, SMALL)
    path = tmp_path / "ineligible.json"
    path.write_text(json.dumps({"2027": [{"team": "Delta", "reason": "APR postseason ban"}]}))
    monkeypatch.setattr(tournament, "INELIGIBLE_FILE", path)
    return path


def test_payload_from_stored_rows_uses_the_published_ranks_and_record_format(store, small_rules):
    seed_small(store)
    payload = build_payload(store, 2027, 3, now=NOW)
    assert list(payload) == ["season", "week", "generated_at_utc", "format", "seed_lines", "last_four_in",
                             "first_four_out", "conference_bids", "ineligible"]
    assert (payload["season"], payload["week"], payload["generated_at_utc"]) == (2027, 3, "2026-11-23T10:00:00+00:00")
    assert payload["format"] == {"field": 8, "automatic": 3, "at_large": 5, "opening_round": 4}
    published = {r["team"]: r for r in build_rankings_payload(store, 2027, 3, now=NOW)["rankings"]}
    for team in field_teams(payload) + payload["first_four_out"]:
        row = published[team["team"]]
        assert {k: team[k] for k in ("rank", "record", "logo")} == {k: row[k] for k in ("rank", "record", "logo")}
        assert team["conference"] == (row["conference"] or None)  # the schema stores "" for no conference; here it is null
    # ties: Alpha before Bravo (name), exactly as the rankings payload ranks them
    assert [(t["team"], t["rank"], t["bid"]) for t in field_teams(payload)] == [
        ("Alpha", 1, "automatic"), ("Bravo", 2, "at_large"),
        ("Charlie", 3, "automatic"), ("Golf", 7, "automatic"),    # the automatic game, at Charlie's rank
        ("Echo", 5, "at_large"), ("Foxtrot", 6, "at_large"), ("Hotel", 8, "at_large"), ("India", 9, "at_large"),
    ]
    assert slot_ranks(payload) == [[1], [2], [3, 7], [5], [6], [8, 9]]
    assert [line["seed"] for line in payload["seed_lines"]] == [1, 2, 3]
    assert field_teams(payload)[2] == {"team": "Charlie", "conference": "West", "logo": None, "record": "7-3", "rank": 3, "bid": "automatic"}
    assert ranks(payload["last_four_in"]) == [5, 6, 8, 9] and ranks(payload["first_four_out"]) == [10]
    assert payload["conference_bids"] == [{"conference": "East", "bids": 3}, {"conference": "West", "bids": 3}, {"conference": "South", "bids": 1}]
    assert payload["ineligible"] == [{"team": "Delta", "conference": "East", "reason": "APR postseason ban"}]
    json.dumps(payload)


def test_a_season_without_rules_builds_nothing(store, small_rules):
    seed_small(store, season=2026)
    assert build_payload(store, 2026, 3, now=NOW) is None
    assert build_payload(store, 2026, 99, now=NOW) is None  # not even a "no ratings" error


def test_payload_errors(store, small_rules):
    with pytest.raises(ValueError, match="no stored ratings in ratings for season 2027 week 3"):
        build_payload(store, 2027, 3, now=NOW)
    seed_small(store)
    small_rules.write_text(json.dumps({"2027": [{"team": "Deltta", "reason": "typo"}]}))
    with pytest.raises(TournamentError, match="Deltta"):
        build_payload(store, 2027, 3, now=NOW)
    small_rules.write_text(json.dumps({"2027": []}))
    add_ratings(store, 3, {99: (5.0, 0, 0)}, season=2027)  # a rating with no team row: refused like the rankings
    with pytest.raises(PublishError, match="missing team ids"):
        build_payload(store, 2027, 3, now=NOW)


def test_payload_reads_the_staging_table_when_asked(store, small_rules):
    seed_small(store, table="ratings_staging")
    assert build_payload(store, 2027, 3, table="ratings_staging", now=NOW)["week"] == 3
    with pytest.raises(ValueError):
        build_payload(store, 2027, 3, now=NOW)
    with pytest.raises(ValueError):
        build_payload(store, 2027, 3, table="games", now=NOW)


# -- the publisher ------------------------------------------------------------------------------------

def tpayload(season, week):
    return {"season": season, "week": week, "generated_at_utc": NOW.isoformat(), "seed_lines": []}


def test_tournament_keys_and_no_latest_files():
    s3 = FakeS3()
    pub = TournamentPublisher(s3, "test-bucket")
    assert pub.week_key(2027, 3) == "cbb/tournament/2027/week-03.json" and pub.index_key == "cbb/tournament/index.json"
    result = pub.publish(tpayload(2027, 3), NOW)
    assert result.keys == s3.puts == ["cbb/tournament/2027/week-03.json", "cbb/tournament/index.json"]
    assert not result.latest_updated and not result.season_latest_updated
    assert s3.json("cbb/tournament/index.json") == {
        "generated_at_utc": NOW.isoformat(), "latest_season": 2027, "latest_week": 3, "seasons": [{"season": 2027, "weeks": [3]}],
    }
    assert s3.listings == ["cbb/tournament/"]
    assert TournamentPublisher(s3, "test-bucket", "cbb-staging").week_key(2027, 12) == "cbb-staging/tournament/2027/week-12.json"


def test_each_kind_indexes_only_its_own_weeks():
    s3 = FakeS3(ignore_prefix=True)  # a listing that returns everything: still filtered per kind
    rankings, projection = RankingsPublisher(s3, "test-bucket"), TournamentPublisher(s3, "test-bucket")
    for week in (1, 2, 3):
        rankings.publish({"season": 2027, "week": week, "generated_at_utc": NOW.isoformat(), "rankings": []}, NOW)
    rankings.publish({"season": 2026, "week": 19, "generated_at_utc": NOW.isoformat(), "rankings": []}, NOW)
    projection.publish(tpayload(2027, 2), NOW)
    projection.publish(tpayload(2027, 1), NOW)  # an older week: the index still names week 2 as the latest
    assert s3.json("cbb/tournament/index.json")["seasons"] == [{"season": 2027, "weeks": [1, 2]}]
    assert s3.json("cbb/tournament/index.json")["latest_week"] == 2
    assert s3.json("cbb/rankings/index.json")["seasons"] == [{"season": 2027, "weeks": [1, 2, 3]}, {"season": 2026, "weeks": [19]}]
    assert not any(k.startswith("cbb/tournament/") and k.endswith("latest.json") for k in s3.objects)
    assert rankings.list_weeks() == {2027: {1, 2, 3}, 2026: {19}} and projection.list_weeks() == {2027: {1, 2}}


def test_tournament_publish_errors_raise():
    with pytest.raises(PublishError, match="upload of cbb/tournament/2027/week-03.json failed"):
        TournamentPublisher(FakeS3(fail_put_on="tournament/2027"), "test-bucket").publish(tpayload(2027, 3), NOW)
    with pytest.raises(PublishError, match="listing cbb/tournament/ failed"):
        TournamentPublisher(FakeS3(fail_list=True), "test-bucket").publish(tpayload(2027, 3), NOW)
