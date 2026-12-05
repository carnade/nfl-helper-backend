"""
Serving the distilled nflverse state instead of recomputing it at boot.

The refresh peaks 118 MB above the module import to produce 4.3 MB of dicts.
Measured in isolation:

    import only           141 MB
    import + refresh      259 MB     <- what every boot used to do
    import + parse cache  167 MB     <- what a boot does now

So the boot peak drops by about 92 MB. That matters because on 5 December the
instance ran out of memory at the *end* of a boot and then crash-looped: the
whole of initialisation was one long allocation with no room left by the time
it reached the last step.

What this does not change is the 141 MB floor — the module import itself, which
the parent pays whether a refresh runs or not — nor the scheduled Monday,
Tuesday and Friday refreshes, which still do the work in-process. Both want the
refresh moved to a subprocess, which is a separate change.
"""

import datetime

import pytest

import nfl_helper as nh
import nflverse_stats


def a_cache(hours_old=1.0, players=True):
    saved = (datetime.datetime.now(datetime.timezone.utc)
             - datetime.timedelta(hours=hours_old))
    return {
        'nflverse_player_stats': {'123': {'name': 'Josh Allen'}} if players else {},
        'nflverse_player_advanced': {'00-001': {'snaps': 40}},
        'nflverse_team_stats': {'BUF': {'pass_yards': 300}},
        'nflverse_schedule': {'BUF': [1, 2]},
        'nflverse_games': {13: [{'home_team': 'BUF'}]},
        'nflverse_schedule_season': 2026,
        'nflverse_current_season': 2026,
        'nflverse_last_updated': {'player_stats': 'yesterday'},
        'nflverse_last_season_records_season': 2025,
        'saved_at': saved.isoformat(),
    }


@pytest.fixture(autouse=True)
def pristine_module(monkeypatch):
    """Leave the real module's state alone whatever a test does to it."""
    for key in nh.NFLVERSE_CACHE_KEYS:
        monkeypatch.setattr(nflverse_stats, key,
                            getattr(nflverse_stats, key, None), raising=False)


class TestStoringIt:
    def test_every_structure_the_app_reads_is_stored(self, monkeypatch):
        # A cache missing one of them would restore a half-populated module,
        # which is worse than restoring none.
        saved = {}
        monkeypatch.setattr(nh, "_save_store",
                            lambda key, value: saved.update({key: value}))
        for key in nh.NFLVERSE_CACHE_KEYS:
            monkeypatch.setattr(nflverse_stats, key, {'x': 1}, raising=False)

        nh.save_nflverse_cache()

        assert set(saved) == {'nflverse_cache'}
        stored = saved['nflverse_cache']
        for key in nh.NFLVERSE_CACHE_KEYS:
            assert key in stored, key
        assert 'saved_at' in stored

    def test_it_is_stored_under_one_key(self, monkeypatch):
        keys = []
        monkeypatch.setattr(nh, "_save_store", lambda key, value: keys.append(key))
        nh.save_nflverse_cache()
        assert keys == ['nflverse_cache']


class TestRestoringIt:
    def test_the_module_is_populated_and_the_age_returned(self, monkeypatch):
        monkeypatch.setattr(nh, "_load_store",
                            lambda key, store: store.update(a_cache(hours_old=2)))

        age = nh.load_nflverse_cache()

        assert 1.5 < age < 2.5
        assert nflverse_stats.nflverse_player_stats == {'123': {'name': 'Josh Allen'}}
        assert nflverse_stats.nflverse_team_stats == {'BUF': {'pass_yards': 300}}
        assert nflverse_stats.nflverse_current_season == 2026

    def test_nothing_stored_means_nothing_to_serve(self, monkeypatch):
        monkeypatch.setattr(nh, "_load_store", lambda key, store: None)
        assert nh.load_nflverse_cache() is None

    def test_a_cache_without_player_stats_is_not_worth_serving(self, monkeypatch):
        # Everything else is read alongside it, so a cache without it would
        # leave the app answering with gaps rather than answering slowly.
        monkeypatch.setattr(nh, "_load_store",
                            lambda key, store: store.update(a_cache(players=False)))
        assert nh.load_nflverse_cache() is None

    def test_a_store_that_throws_is_not_fatal(self, monkeypatch):
        def boom(key, store):
            raise RuntimeError("supabase unreachable")

        monkeypatch.setattr(nh, "_load_store", boom)
        assert nh.load_nflverse_cache() is None

    def test_an_unreadable_date_is_served_but_counts_as_old(self, monkeypatch):
        # Readable state with a broken timestamp: use it, and want it refreshed.
        cache = a_cache()
        cache['saved_at'] = "not a date"
        monkeypatch.setattr(nh, "_load_store", lambda key, store: store.update(cache))

        age = nh.load_nflverse_cache()

        assert age > nh.NFLVERSE_CACHE_MAX_AGE_HOURS
        assert nflverse_stats.nflverse_player_stats

    def test_a_missing_date_is_treated_the_same_way(self, monkeypatch):
        cache = a_cache()
        del cache['saved_at']
        monkeypatch.setattr(nh, "_load_store", lambda key, store: store.update(cache))
        assert nh.load_nflverse_cache() > nh.NFLVERSE_CACHE_MAX_AGE_HOURS

    def test_a_naive_timestamp_is_read_as_utc(self, monkeypatch):
        cache = a_cache()
        cache['saved_at'] = (datetime.datetime.now(datetime.timezone.utc)
                             .replace(tzinfo=None)
                             - datetime.timedelta(hours=3)).isoformat()
        monkeypatch.setattr(nh, "_load_store", lambda key, store: store.update(cache))
        assert 2.5 < nh.load_nflverse_cache() < 3.5


class TestWhenARefreshIsWanted:
    def test_the_window_spans_a_missed_scheduled_run(self):
        # Refreshes are Monday, Tuesday and Friday, so the widest legitimate
        # gap is three days; four allows for one being missed.
        assert nh.NFLVERSE_CACHE_MAX_AGE_HOURS == 96

    def test_a_refresh_is_queued_rather_than_run(self, monkeypatch):
        jobs = []
        monkeypatch.setattr(nh.scheduler, "add_job",
                            lambda **kw: jobs.append(kw))

        nh.schedule_nflverse_refresh("because")

        assert len(jobs) == 1
        assert jobs[0]['func'] is nh._refresh_nflverse_and_release
        assert jobs[0]['id'] == 'nflverse_deferred_refresh'
        # Replaceable, so two boots in quick succession queue one refresh.
        assert jobs[0]['replace_existing'] is True

    def test_it_is_queued_far_enough_out_to_miss_the_boot(self, monkeypatch):
        jobs = []
        monkeypatch.setattr(nh.scheduler, "add_job", lambda **kw: jobs.append(kw))

        nh.schedule_nflverse_refresh("because")

        run_at = jobs[0]['trigger'].run_date
        delay = (run_at - datetime.datetime.now(run_at.tzinfo)).total_seconds() / 60
        # Deferring is the whole saving: run inline, the refresh's peak lands on
        # top of everything the boot has already allocated.
        assert 3 < delay <= nh.NFLVERSE_REFRESH_DELAY_MINUTES + 1


class TestTheBootUsesIt:
    def test_initialisation_prefers_the_cache(self):
        import inspect
        source = inspect.getsource(nh.initialize_data_in_background)
        assert "load_nflverse_cache()" in source
        # And only falls back to the refresh when there is nothing to serve.
        assert "refresh_nflverse_data()" in source
        assert "NFLVERSE_CACHE_MAX_AGE_HOURS" in source

    def test_a_scheduled_refresh_stores_what_it_built(self, monkeypatch):
        # Otherwise the cache would go stale and every boot would rebuild it.
        calls = []
        monkeypatch.setattr(nh, "refresh_nflverse_data",
                            lambda: calls.append('refresh'))
        monkeypatch.setattr(nh, "save_nflverse_cache",
                            lambda: calls.append('save'))
        monkeypatch.setattr(nh, "release_free_memory",
                            lambda: calls.append('release'))

        nh._refresh_nflverse_and_release()

        assert calls == ['refresh', 'save', 'release']

    def test_a_failed_store_does_not_lose_the_refresh(self, monkeypatch):
        # The dicts are in memory and serving; failing to persist them is worth
        # a log line, not an exception out of a scheduled job.
        monkeypatch.setattr(nh, "refresh_nflverse_data", lambda: None)
        monkeypatch.setattr(nh, "save_nflverse_cache",
                            lambda: (_ for _ in ()).throw(RuntimeError("no")))
        released = []
        monkeypatch.setattr(nh, "release_free_memory",
                            lambda: released.append(True))

        nh._refresh_nflverse_and_release()

        assert released == [True], "the heap is still given back"
