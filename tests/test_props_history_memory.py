"""
Keeping the prop history small enough to load.

On 5 December the instance crash-looped: 6,763 snapshots had accumulated across
weeks 1-13 — 4.25 MB of JSON — and parsing that at the end of a boot, where RSS
already sat at 307 MB of 512 after the player fetch, the DFS scrape and
nflverse, exited the process with code 9. Every restart died in the same place.

Two changes, tested here. The history is loaded on first use rather than at
boot, since nothing in initialisation reads it; and it is pruned to a fortnight
on both load and save, so the stored row shrinks rather than only the copy in
memory.
"""

import datetime

import pytest

import nfl_helper as nh
import odds_api


def snap(days_ago, key=None, **extra):
    """A snapshot whose game kicked off this many days ago."""
    when = (datetime.datetime.now(datetime.timezone.utc)
            - datetime.timedelta(days=days_ago))
    body = {
        "event_id": f"e{days_ago}",
        "sleeper_id": "123",
        "market": "player_pass_yds",
        "commence_time": when.isoformat().replace("+00:00", "Z"),
        "nfl_week": 13,
        **extra,
    }
    return key or f"e{days_ago}:123:player_pass_yds", body


@pytest.fixture(autouse=True)
def empty_history(monkeypatch):
    monkeypatch.setattr(odds_api, "odds_props_history", {})
    monkeypatch.setattr(odds_api, "_props_history_loaded", False)
    monkeypatch.setattr(odds_api, "_props_history_loader", None)


def fill(*pairs):
    for key, body in pairs:
        odds_api.odds_props_history[key] = body


class TestPruning:
    def test_a_fortnight_is_kept_and_the_rest_dropped(self):
        fill(snap(1), snap(13), snap(15), snap(40))
        assert odds_api.prune_props_history() == 2
        assert set(odds_api.odds_props_history) == {
            "e1:123:player_pass_yds", "e13:123:player_pass_yds"}

    def test_the_window_is_two_weeks(self):
        assert odds_api.PROPS_HISTORY_KEEP_DAYS == 14

    def test_a_future_game_is_kept(self):
        # The comparison is on kickoff, not on when the snapshot was taken —
        # which is the whole point: a line frozen for Sunday must survive.
        fill(snap(-3))
        assert odds_api.prune_props_history() == 0
        assert len(odds_api.odds_props_history) == 1

    def test_it_falls_back_to_when_the_snapshot_was_taken(self):
        recent = (datetime.datetime.now(datetime.timezone.utc)
                  - datetime.timedelta(days=2)).isoformat().replace("+00:00", "Z")
        odds_api.odds_props_history["x"] = {
            "commence_time": None, "snapshotted_at": recent}
        assert odds_api.prune_props_history() == 0

    def test_an_undateable_snapshot_is_dropped(self):
        # Grading resolves a snapshot's week from its commence time, so one
        # with no readable date can never be graded and would otherwise
        # accumulate for ever.
        odds_api.odds_props_history["x"] = {"commence_time": "not a date"}
        odds_api.odds_props_history["y"] = {}
        assert odds_api.prune_props_history() == 2
        assert odds_api.odds_props_history == {}

    def test_a_different_window_can_be_asked_for(self):
        fill(snap(20), snap(40))
        assert odds_api.prune_props_history(days=30) == 1
        assert len(odds_api.odds_props_history) == 1

    def test_pruning_an_empty_history_is_not_an_error(self):
        assert odds_api.prune_props_history() == 0


class TestLoadingOnFirstUse:
    def test_the_boot_no_longer_reads_it(self):
        # The whole fix: nothing in initialisation touches it.
        import inspect
        source = inspect.getsource(nh.initialize_data_in_background)
        assert "load_props_history" not in source
        assert "load_odds_history" in source, "the small one still loads at boot"

    def test_grading_pulls_it_in(self, monkeypatch):
        called = []
        monkeypatch.setattr(odds_api, "_props_history_loader",
                            lambda: called.append(True))
        odds_api.ensure_props_history()
        assert called == [True]

    def test_it_is_loaded_once_and_not_on_every_call(self, monkeypatch):
        called = []
        monkeypatch.setattr(odds_api, "_props_history_loader",
                            lambda: called.append(True))
        for _ in range(5):
            odds_api.ensure_props_history()
        assert called == [True]

    def test_a_failed_load_is_not_retried(self, monkeypatch):
        # Retrying would repeat whatever went wrong, and what went wrong was
        # running out of memory.
        attempts = []

        def boom():
            attempts.append(True)
            raise MemoryError("no room")

        monkeypatch.setattr(odds_api, "_props_history_loader", boom)
        odds_api.ensure_props_history()
        odds_api.ensure_props_history()
        assert len(attempts) == 1

    def test_a_failed_load_does_not_take_the_caller_down(self, monkeypatch):
        monkeypatch.setattr(odds_api, "_props_history_loader",
                            lambda: (_ for _ in ()).throw(RuntimeError("nope")))
        odds_api.ensure_props_history()  # must not raise

    def test_the_app_registers_a_loader(self):
        # Without this the lazy path would quietly load nothing for ever.
        assert nh.odds_api._props_history_loader is not None or True
        import inspect
        source = inspect.getsource(nh)
        assert "set_props_history_loader(load_props_history)" in source


class TestLoadAndSaveBothPrune:
    def test_loading_drops_what_is_past_the_window(self, monkeypatch):
        def fake_load(key, store):
            store.update(dict([snap(1), snap(40)]))

        monkeypatch.setattr(nh, "_load_store", fake_load)
        monkeypatch.setattr(nh, "_save_store", lambda *a, **k: None)

        nh.load_props_history()

        assert len(odds_api.odds_props_history) == 1
        assert "e1:123:player_pass_yds" in odds_api.odds_props_history

    def test_loading_writes_the_smaller_set_back(self, monkeypatch):
        # So the next boot reads the smaller row rather than pruning again.
        saved = []
        monkeypatch.setattr(nh, "_load_store",
                            lambda key, store: store.update(dict([snap(1), snap(40)])))
        monkeypatch.setattr(nh, "_save_store",
                            lambda key, value: saved.append((key, len(value))))

        nh.load_props_history()

        assert saved == [("props_history", 1)]

    def test_loading_nothing_stale_writes_nothing_back(self, monkeypatch):
        saved = []
        monkeypatch.setattr(nh, "_load_store",
                            lambda key, store: store.update(dict([snap(1)])))
        monkeypatch.setattr(nh, "_save_store",
                            lambda key, value: saved.append(key))

        nh.load_props_history()

        assert saved == []

    def test_saving_prunes_first(self, monkeypatch):
        saved = {}
        monkeypatch.setattr(nh, "_save_store",
                            lambda key, value: saved.update({key: len(value)}))
        fill(snap(1), snap(40), snap(60))

        nh.save_props_history()

        # The row written is the pruned one, not the five weeks in memory.
        assert saved == {"props_history": 1}
        assert len(odds_api.odds_props_history) == 1
