"""
A salary row's week must be the week its game date falls in.

The store keys rows "{id}_W{week}_D{date}", so the week and the date together
decide identity. They are filled from different sources — the week from
whatever Sleeper or DFF currently calls the week, the date from the slate being
walked — and on 8 December 2026 those two disagreed: a gated run read the data
feed while walking a slate whose dates were week 13's, and labelled every row
week 14.

Nothing caught it. fill_times_from_schedule only fills a date that is *missing*
and these had one, so the schedule could not correct them. The rows did not
collide with the correct ones either, because the wrong week made a different
key — so the store held both. 1,216 rows for 833 players: 383 duplicates, every
one from the feed with no averages.
"""

import nfl_helper as nh
import nflverse_stats


WEEK_13 = ["2026-12-03", "2026-12-06", "2026-12-07"]
WEEK_14 = ["2026-12-10", "2026-12-13", "2026-12-14"]


def a_schedule(monkeypatch):
    games = {
        13: [{"gameday": d, "gametime": "13:00", "home_team": "CIN",
              "away_team": "CLE"} for d in WEEK_13],
        14: [{"gameday": d, "gametime": "13:00", "home_team": "CIN",
              "away_team": "CLE"} for d in WEEK_14],
    }
    monkeypatch.setattr(nflverse_stats, "nflverse_games", games)


def row(sleeper_id, week, date, **extra):
    base = {"sleeper_id": sleeper_id, "name": "Andrei Iosivas", "team": "CIN",
            "position": "WR", "week": week, "game_date": date, "salary": 3800}
    base.update(extra)
    return base


class TestCorrectingAScrape:
    def test_a_week_that_disagrees_with_its_date_is_corrected(self, monkeypatch):
        a_schedule(monkeypatch)
        # The real shape: the feed's rows, labelled week 14, dated week 13.
        rows = [row("10226", 14, "2026-12-06")]

        assert nh.correct_weeks_from_dates(rows) == 1
        assert rows[0]["week"] == 13

    def test_a_week_that_agrees_is_left_alone(self, monkeypatch):
        a_schedule(monkeypatch)
        rows = [row("10226", 14, "2026-12-13")]
        assert nh.correct_weeks_from_dates(rows) == 0
        assert rows[0]["week"] == 14

    def test_a_date_the_schedule_does_not_know_is_left_alone(self, monkeypatch):
        # Better an uncorrected row than a confidently wrong one.
        a_schedule(monkeypatch)
        rows = [row("10226", 14, "2026-12-20")]
        assert nh.correct_weeks_from_dates(rows) == 0
        assert rows[0]["week"] == 14

    def test_a_row_with_no_date_is_left_alone(self, monkeypatch):
        a_schedule(monkeypatch)
        rows = [row("10226", 14, None)]
        assert nh.correct_weeks_from_dates(rows) == 0

    def test_an_unreadable_week_is_replaced(self, monkeypatch):
        a_schedule(monkeypatch)
        rows = [row("10226", "not a week", "2026-12-13")]
        assert nh.correct_weeks_from_dates(rows) == 1
        assert rows[0]["week"] == 14

    def test_nothing_happens_without_a_schedule(self, monkeypatch):
        monkeypatch.setattr(nflverse_stats, "nflverse_games", {})
        rows = [row("10226", 14, "2026-12-06")]
        assert nh.correct_weeks_from_dates(rows) == 0
        assert rows[0]["week"] == 14, "left as found rather than guessed at"


class TestRepairingTheStore:
    def test_a_misdated_row_is_dropped(self, monkeypatch):
        a_schedule(monkeypatch)
        nh.dfs_salaries_data.update({
            "10226_W14_D2026-12-06": row("10226", 14, "2026-12-06"),
            "10226_W14_D2026-12-13": row("10226", 14, "2026-12-13"),
        })

        assert nh.drop_misdated_salaries() == 1

        # The duplicate goes; the correct row stays.
        assert list(nh.dfs_salaries_data) == ["10226_W14_D2026-12-13"]

    def test_it_drops_the_duplicate_and_not_the_only_copy(self, monkeypatch):
        # The rule is about the row being self-contradictory, not about there
        # being two of something — but in practice the contradictory one is the
        # duplicate, which is why this is safe to run unattended.
        a_schedule(monkeypatch)
        nh.dfs_salaries_data.update({
            "1_W13_D2026-12-06": row("1", 13, "2026-12-06"),
            "2_W14_D2026-12-13": row("2", 14, "2026-12-13"),
            "3_W14_D2026-12-07": row("3", 14, "2026-12-07"),
        })

        assert nh.drop_misdated_salaries() == 1
        assert set(nh.dfs_salaries_data) == {
            "1_W13_D2026-12-06", "2_W14_D2026-12-13"}

    def test_an_unknown_date_is_kept(self, monkeypatch):
        a_schedule(monkeypatch)
        nh.dfs_salaries_data.update({
            "x": row("x", 14, "2026-12-20"),
            "y": row("y", 9, None),
        })
        assert nh.drop_misdated_salaries() == 0
        assert len(nh.dfs_salaries_data) == 2

    def test_nothing_is_dropped_without_a_schedule(self, monkeypatch):
        # Without it every row looks equally unverifiable, and deleting on that
        # basis would empty the store on a boot where nflverse had not loaded.
        monkeypatch.setattr(nflverse_stats, "nflverse_games", {})
        nh.dfs_salaries_data.update({"a": row("a", 14, "2026-12-06")})
        assert nh.drop_misdated_salaries() == 0
        assert len(nh.dfs_salaries_data) == 1

    def test_an_empty_store_is_not_an_error(self, monkeypatch):
        a_schedule(monkeypatch)
        assert nh.drop_misdated_salaries() == 0


class TestTheShapeThatWentWrong:
    def test_the_production_case_end_to_end(self, monkeypatch):
        """
        833 correct rows beside 383 feed rows labelled a week ahead of their
        dates. The repair keeps the former and drops the latter.
        """
        a_schedule(monkeypatch)
        blind = {"season_avg": None, "l5_avg": None, "l10_avg": None,
                 "over_under": None}
        full = {"season_avg": 4.9, "l5_avg": 4.5, "l10_avg": 4.7,
                "over_under": 46.5}

        for i in range(10):
            # From a logged-in scrape: week 14, dated week 14.
            nh.dfs_salaries_data[f"{i}_W14_D2026-12-13"] = row(
                str(i), 14, "2026-12-13", **full)
            # From the feed while a week-13 slate was being walked.
            nh.dfs_salaries_data[f"{i}_W14_D2026-12-06"] = row(
                str(i), 14, "2026-12-06", **blind)
        assert len(nh.dfs_salaries_data) == 20

        assert nh.drop_misdated_salaries() == 10
        remaining = list(nh.dfs_salaries_data.values())
        assert len(remaining) == 10
        # What survives is the scraped data, with its averages.
        assert all(r["season_avg"] is not None for r in remaining)

    def test_both_paths_repair_the_store(self):
        import inspect
        # On a scrape, so one good run undoes what a gated one left behind.
        assert "drop_misdated_salaries()" in inspect.getsource(
            nh.update_dfs_salaries_data)
        # And at boot, once nflverse has made the schedule available — the
        # salaries load several steps before that.
        assert "drop_misdated_salaries()" in inspect.getsource(
            nh.initialize_data_in_background)

    def test_the_scrape_corrects_before_it_keys(self):
        # Correcting after the key is built would be too late: the key carries
        # the week, so the duplicate would already exist.
        import inspect
        source = inspect.getsource(nh.update_dfs_salaries_data)
        assert source.index("correct_weeks_from_dates") < source.index(
            '_W{week}_D{game_date}')
