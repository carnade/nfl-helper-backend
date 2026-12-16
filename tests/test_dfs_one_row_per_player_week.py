"""
A player has one game a week, so the store holds one row for them.

On 16 December 2026 it held two or three. 1,298 rows described 976 players:
161 of them appeared under two or three different game dates, every one of
those rows from a run whose DFF cookie had lapsed.

The chain, which is worth writing down because none of its links looks wrong on
its own:

  * the slate feed carries no date at all (`_parse_feed_row` sets start_date to
    None, and the live feed for slate 26A47 confirms it — no date field exists),
  * so the scraper fell back to the date of the slate *page* the row was read
    off,
  * but a main slate spans the week — week 15's was "Thu-Mon", 32 teams and 16
    games — and the scrape walks it once per date in it, so the same player is
    read on Thursday's page, Saturday's and Sunday's,
  * and the store keys rows "{id}_W{week}_D{date}", so the three copies did not
    overwrite each other. They sat side by side.

The week was right throughout, so correct_weeks_from_dates() — the December 8
repair — had nothing to correct. A different cause, the same symptom.

Three things changed. The scraper no longer invents a date it does not have;
the schedule fill now runs on every scrape rather than only a gated one; and
the invariant in this file's title is enforced directly, so a third cause does
not need a third repair.
"""

import pytest

import nfl_helper as nh
import nflverse_stats


# Week 15, 2026, as the schedule really has it: Thursday the 17th, Saturday the
# 19th, Sunday the 20th and Monday the 21st.
SCHEDULE = {
    15: [
        {"home_team": "LAC", "away_team": "SF",
         "gameday": "2026-12-17", "gametime": "20:15"},
        {"home_team": "PHI", "away_team": "BUF",
         "gameday": "2026-12-19", "gametime": "16:30"},
        {"home_team": "DEN", "away_team": "LV",
         "gameday": "2026-12-20", "gametime": "16:25"},
        {"home_team": "KC", "away_team": "HOU",
         "gameday": "2026-12-21", "gametime": "20:15"},
        {"home_team": "LA", "away_team": "SEA",
         "gameday": "2026-12-20", "gametime": "13:00"},
    ],
    14: [
        {"home_team": "DEN", "away_team": "LV",
         "gameday": "2026-12-13", "gametime": "16:05"},
    ],
}


@pytest.fixture(autouse=True)
def schedule(monkeypatch):
    monkeypatch.setattr(nflverse_stats, "nflverse_games", SCHEDULE)


@pytest.fixture(autouse=True)
def empty_store(monkeypatch):
    monkeypatch.setattr(nh, "dfs_salaries_data", {})


def row(sleeper_id, week, game_date, team="LV", name="Tre Tucker", **extra):
    base = {"sleeper_id": sleeper_id, "name": name, "team": team,
            "position": "WR", "week": week, "game_date": game_date,
            "salary": 4600, "l5_avg": None, "l10_avg": None}
    base.update(extra)
    return base


def store(*rows):
    """Key them the way update_dfs_salaries_data() does."""
    nh.dfs_salaries_data.clear()
    for r in rows:
        sid = str(r.get("sleeper_id") or "")
        head = sid if sid.isdigit() else f"{r['name']}_{r['team']}"
        tail = f"_D{r['game_date']}" if r.get("game_date") else ""
        nh.dfs_salaries_data[f"{head}_W{r['week']}{tail}"] = r
    return nh.dfs_salaries_data


class TestTheRowsFromTheSixteenth:
    """The live shape, taken from the store on the day."""

    def test_the_three_dates_collapse_to_the_one_the_schedule_gives(self):
        # Tre Tucker, LV, read off Thursday's page, Saturday's and Sunday's.
        # LV play Denver on the Sunday, and only the Sunday copy came from a
        # page scrape with the averages on it.
        store(
            row("10213", 15, "2026-12-17"),
            row("10213", 15, "2026-12-19"),
            row("10213", 15, "2026-12-20", l5_avg=8.3, l10_avg=10.8),
        )

        assert nh.drop_duplicate_player_weeks() == 2
        assert list(nh.dfs_salaries_data) == ["10213_W15_D2026-12-20"]

    def test_a_monday_player_keeps_his_monday(self):
        # Rashee Rice: KC are the Monday night game, so the Sunday copy is the
        # wrong one even though Sunday is where most of the slate is. Picking
        # the commonest date would have got this backwards.
        store(
            row("10229", 15, "2026-12-17", team="KC", name="Rashee Rice"),
            row("10229", 15, "2026-12-20", team="KC", name="Rashee Rice"),
            row("10229", 15, "2026-12-21", team="KC", name="Rashee Rice"),
        )

        assert nh.drop_duplicate_player_weeks() == 2
        assert list(nh.dfs_salaries_data) == ["10229_W15_D2026-12-21"]

    def test_the_rams_are_spelt_two_ways_and_still_matched(self):
        # DFF writes LAR, nflverse writes LA.
        store(
            row("11168", 15, "2026-12-17", team="LAR", name="Xavier Smith"),
            row("11168", 15, "2026-12-20", team="LAR", name="Xavier Smith"),
        )

        assert nh.drop_duplicate_player_weeks() == 1
        assert list(nh.dfs_salaries_data) == ["11168_W15_D2026-12-20"]


class TestWhatItLeavesAlone:
    def test_one_row_is_not_a_duplicate(self):
        store(row("10213", 15, "2026-12-20"))
        assert nh.drop_duplicate_player_weeks() == 0
        assert len(nh.dfs_salaries_data) == 1

    def test_two_players_in_one_game_both_stay(self):
        store(
            row("10213", 15, "2026-12-20"),
            row("10229", 15, "2026-12-20", name="Rashee Rice", team="KC"),
        )
        assert nh.drop_duplicate_player_weeks() == 0
        assert len(nh.dfs_salaries_data) == 2

    def test_the_same_player_in_two_weeks_is_two_games(self):
        # The store holds the current week and every future one, so this is the
        # ordinary case rather than an edge.
        store(
            row("10213", 14, "2026-12-13"),
            row("10213", 15, "2026-12-20"),
        )
        assert nh.drop_duplicate_player_weeks() == 0
        assert len(nh.dfs_salaries_data) == 2

    def test_a_row_without_a_week_is_left_where_it_is(self):
        # Nothing to be the second row of, and no way to tell which game it is.
        nh.dfs_salaries_data.clear()
        nh.dfs_salaries_data["10213_W0"] = row("10213", 0, None)
        assert nh.drop_duplicate_player_weeks() == 0
        assert len(nh.dfs_salaries_data) == 1


class TestWhichOneItKeeps:
    def test_the_averages_win_when_the_schedule_cannot_say(self):
        # A team the schedule does not have that week — so neither date can be
        # confirmed, and the page scrape beats the feed on everything else it
        # carries.
        store(
            row("99", 15, "2026-12-17", team="NYJ", name="Someone"),
            row("99", 15, "2026-12-20", team="NYJ", name="Someone",
                l5_avg=11.0, l10_avg=9.4),
        )
        assert nh.drop_duplicate_player_weeks() == 1
        assert nh.dfs_salaries_data["99_W15_D2026-12-20"]["l5_avg"] == 11.0

    def test_a_dated_row_beats_an_undated_one(self):
        store(
            row("99", 15, None, team="NYJ", name="Someone"),
            row("99", 15, "2026-12-20", team="NYJ", name="Someone"),
        )
        assert nh.drop_duplicate_player_weeks() == 1
        assert list(nh.dfs_salaries_data) == ["99_W15_D2026-12-20"]

    def test_the_schedule_beats_the_averages(self):
        # A feed row on the right day is worth more than a page row on the
        # wrong one: the averages are a column, the date is the identity.
        store(
            row("10213", 15, "2026-12-17", l5_avg=8.3, l10_avg=10.8),
            row("10213", 15, "2026-12-20"),
        )
        assert nh.drop_duplicate_player_weeks() == 1
        assert list(nh.dfs_salaries_data) == ["10213_W15_D2026-12-20"]

    def test_an_unmatched_player_is_grouped_by_name_and_team(self):
        # No Sleeper id, so the key is name_team and so is the identity.
        store(
            row("Bam Knight", 15, "2026-12-17", team="ARI", name="Bam Knight"),
            row("Bam Knight", 15, "2026-12-19", team="ARI", name="Bam Knight"),
            row("Bam Knight", 15, "2026-12-20", team="ARI", name="Bam Knight"),
        )
        # ARI are not in this schedule, so nothing can confirm a date; the
        # choice still has to be one row and the same one every time.
        assert nh.drop_duplicate_player_weeks() == 2
        assert len(nh.dfs_salaries_data) == 1

    def test_two_players_of_the_same_name_on_different_teams_are_two_players(self):
        store(
            row("Chris Moore", 15, "2026-12-20", team="LV", name="Chris Moore"),
            row("Chris Moore", 15, "2026-12-20", team="KC", name="Chris Moore"),
        )
        assert nh.drop_duplicate_player_weeks() == 0
        assert len(nh.dfs_salaries_data) == 2


class TestItIsRepeatable:
    def test_running_it_twice_changes_nothing_the_second_time(self):
        store(
            row("10213", 15, "2026-12-17"),
            row("10213", 15, "2026-12-19"),
            row("10213", 15, "2026-12-20"),
        )
        assert nh.drop_duplicate_player_weeks() == 2
        assert nh.drop_duplicate_player_weeks() == 0

    def test_it_is_silent_and_harmless_on_an_empty_store(self):
        nh.dfs_salaries_data.clear()
        assert nh.drop_duplicate_player_weeks() == 0

    def test_without_a_schedule_it_still_leaves_one_row(self, monkeypatch):
        # The schedule loads several steps after the salaries do, so a scrape
        # can run before it exists. Which row is kept is then a guess, but how
        # many is not.
        monkeypatch.setattr(nflverse_stats, "nflverse_games", {})
        store(
            row("10213", 15, "2026-12-17"),
            row("10213", 15, "2026-12-20"),
        )
        assert nh.drop_duplicate_player_weeks() == 1
        assert len(nh.dfs_salaries_data) == 1


class TestTheWholeScrapeNoLongerMakesThem:
    """The run end to end: feed rows with no date in, one row per player out."""

    # What the feed really gives — no date of any kind. The live feed for slate
    # 26A47 has 438 players and not one date field between them.
    FEED_ROW = {
        "sleeper_id": "10213", "name": "Tre Tucker", "team": "LV",
        "position": "WR", "week": None, "salary": 4600,
        "projected_points": 9.7, "l5_avg": None, "l10_avg": None,
        "season_avg": None, "over_under": None, "injury_status": None,
        "start_date": None, "game_date": None,
        # The day the scrape ran. It is on every row and it is not the fixture:
        # in the live store the two differed on all 1,298 rows.
        "date": "2026-12-16",
    }

    @pytest.fixture
    def store(self, monkeypatch):
        rows = {}
        monkeypatch.setattr(nh, "dfs_salaries_data", rows)
        monkeypatch.setattr(nh, "dfs_scrape_runs", [])
        monkeypatch.setattr(nh, "save_dfs_scrape_runs", lambda: None)
        monkeypatch.setattr(nh, "save_dfs_salaries_data", lambda: None)
        monkeypatch.setattr(nh, "USE_MOCK_DATA", False)
        monkeypatch.setattr(nh, "current_nfl_week", 15)
        monkeypatch.setattr(nh, "upcoming_nfl_week", lambda today=None: 15)
        monkeypatch.setattr(nh.FantasyDataScraper, "get_current_week",
                            lambda self: 15)
        return rows

    def _scrape_returning(self, monkeypatch, rows):
        class Scraper:
            used_feed_fallback = True

            def get_salaries_with_sleeper_ids(self, *a, **k):
                return [dict(r) for r in rows]

        monkeypatch.setattr(nh, "DFFSalariesScraper", lambda: Scraper())

    def test_the_date_comes_from_the_fixture(self, store, monkeypatch):
        self._scrape_returning(monkeypatch, [self.FEED_ROW])
        nh.update_dfs_salaries_data()

        # LV play at Denver on Sunday the 20th.
        assert list(store) == ["10213_W15_D2026-12-20"]
        assert store["10213_W15_D2026-12-20"]["game_date"] == "2026-12-20"

    def test_the_same_player_off_three_slate_pages_is_one_row(self, store, monkeypatch):
        # Exactly what the walk produces: a main slate spanning Thursday to
        # Monday, read once per date in it, giving three copies of every player.
        self._scrape_returning(monkeypatch, [self.FEED_ROW] * 3)
        nh.update_dfs_salaries_data()

        assert list(store) == ["10213_W15_D2026-12-20"]

    def test_a_row_the_schedule_cannot_place_is_not_keyed_by_today(self, store, monkeypatch):
        # NYJ are not in this schedule, so the row keeps no date — and must not
        # take the scrape's own `date` instead. That would mint a fresh copy of
        # the player every day the schedule could not place them.
        unplaceable = dict(self.FEED_ROW, sleeper_id="4035", name="Someone",
                           team="NYJ")
        self._scrape_returning(monkeypatch, [unplaceable])
        nh.update_dfs_salaries_data()

        assert list(store) == ["4035_W15"]
        assert "2026-12-16" not in str(list(store))
