"""
Where the DFF cookie comes from.

It used to come from one place: the DFF_COOKIE environment variable. That is a
bad home for a credential that lapses weekly, because changing it means editing
the service's environment and Koyeb redeploys on that — and a redeploy re-runs
initialisation, which costs a player fetch, a DFS scrape, an nflverse load and,
if the odds cache has gone stale, an odds refresh that spends credits. Paying for
odds to replace a cookie is a bad trade.

So a local script now writes the cookie into the `dff_cookie` row of the store
the app already uses, and the scrape reads it per run. The environment variable
stays as the fallback, so nothing breaks before the first refresh and the way
back is to do nothing.
"""

import pytest

import nfl_helper as nh
from conftest import admin_get
from get_dfs_salaries_and_stats import DFFSalariesScraper

# Captured at import, before conftest's autouse fixture stubs it out. The
# fixture keeps every other test off the network; the class below is the one
# that means to exercise the real thing.
REAL_STORED_DFF_COOKIE = nh.stored_dff_cookie

STORED = "_ga=GA1.2.1; AWSELBAuthSessionCookie-0=fresh; AWSELBAuthSessionCookie-1=fresh2"
FROM_ENV = "_ga=GA1.2.9; AWSELBAuthSessionCookie-0=stale"


class TestWhichCookieWins:
    def test_the_one_passed_in_beats_the_environment(self, monkeypatch):
        # The stored cookie is the fresh one; the environment variable is
        # whatever was pasted in last, possibly months ago.
        monkeypatch.setenv("DFF_COOKIE", FROM_ENV)
        scraper = DFFSalariesScraper(cookie=STORED)
        assert scraper.session.headers["Cookie"] == STORED
        assert scraper.cookie_source == "store"

    def test_the_environment_is_used_when_nothing_is_passed(self, monkeypatch):
        monkeypatch.setenv("DFF_COOKIE", FROM_ENV)
        scraper = DFFSalariesScraper()
        assert scraper.session.headers["Cookie"] == FROM_ENV
        assert scraper.cookie_source == "env"

    def test_an_empty_argument_falls_through_rather_than_winning(self, monkeypatch):
        # A store that answered with a blank must not silence a working
        # environment variable.
        monkeypatch.setenv("DFF_COOKIE", FROM_ENV)
        for blank in ("", "   ", None):
            scraper = DFFSalariesScraper(cookie=blank)
            assert scraper.session.headers["Cookie"] == FROM_ENV, repr(blank)
            assert scraper.cookie_source == "env"

    def test_no_cookie_anywhere_is_no_cookie(self, monkeypatch):
        monkeypatch.delenv("DFF_COOKIE", raising=False)
        scraper = DFFSalariesScraper()
        assert "Cookie" not in scraper.session.headers
        assert scraper.has_cookie is False
        assert scraper.cookie_source is None

    def test_a_passed_cookie_gets_the_same_tidying(self, monkeypatch):
        # Quote stripping and trimming are not env-specific — a stored value
        # arrives from a script that may have quoted it too.
        monkeypatch.delenv("DFF_COOKIE", raising=False)
        scraper = DFFSalariesScraper(cookie=f"  '{STORED}'  ")
        assert scraper.session.headers["Cookie"] == STORED

    def test_a_passed_cookie_without_a_session_part_is_called_out(self, monkeypatch, caplog):
        monkeypatch.delenv("DFF_COOKIE", raising=False)
        with caplog.at_level("WARNING"):
            DFFSalariesScraper(cookie="_ga=GA1.2.1; _gid=GA1.2.2")
        assert "AWSELBAuthSessionCookie" in caplog.text


class TestReadingTheStore:
    @pytest.fixture(autouse=True)
    def real_function(self, monkeypatch):
        monkeypatch.setattr(nh, "stored_dff_cookie", REAL_STORED_DFF_COOKIE)

    def test_a_stored_cookie_is_returned_with_its_date(self, monkeypatch):
        monkeypatch.setattr(nh, "_load_store", lambda key, store: store.update({
            "cookie": STORED, "stored_at": "2026-11-26T14:02:11+00:00",
        }))
        got = nh.stored_dff_cookie()
        assert got["cookie"] == STORED
        assert got["stored_at"] == "2026-11-26T14:02:11+00:00"

    def test_a_missing_row_is_none_rather_than_an_error(self, monkeypatch):
        # Which is the state before the first refresh has ever run.
        monkeypatch.setattr(nh, "_load_store", lambda key, store: None)
        assert nh.stored_dff_cookie() is None

    def test_a_blank_stored_cookie_is_none(self, monkeypatch):
        monkeypatch.setattr(nh, "_load_store",
                            lambda key, store: store.update({"cookie": "   "}))
        assert nh.stored_dff_cookie() is None

    def test_a_store_that_throws_does_not_take_the_scrape_down(self, monkeypatch):
        # The environment variable has to carry on. A refresher that broke its
        # own row must not stop the slate being collected.
        def boom(key, store):
            raise RuntimeError("supabase unreachable")

        monkeypatch.setattr(nh, "_load_store", boom)
        assert nh.stored_dff_cookie() is None

    def test_a_value_of_the_wrong_shape_is_none(self, monkeypatch):
        monkeypatch.setattr(nh, "_load_store",
                            lambda key, store: store.update({"cookie": {"not": "a string"}}))
        assert nh.stored_dff_cookie() is None

    def test_it_asks_for_the_bare_key(self, monkeypatch):
        # Not a prefixed one. A dev instance writing dev_dff_cookie while
        # production reads dff_cookie is the failure that looks like success,
        # and _load_store's own read-keys helper already falls back to the
        # shared row.
        asked = []
        monkeypatch.setattr(nh, "_load_store",
                            lambda key, store: asked.append(key))
        nh.stored_dff_cookie()
        assert asked == ["dff_cookie"]


class TestWhatTheScrapeUses:
    @pytest.fixture
    def built_with(self, monkeypatch):
        """Capture the cookie the scrape hands to the scraper."""
        seen = {}

        class Scraper:
            used_feed_fallback = False

            def __init__(self, *args, **kwargs):
                # The call shape, not a default: "called with no arguments" is
                # the thing being asserted, and a default would hide it.
                seen["kwargs"] = kwargs

            
            def get_salaries_with_sleeper_ids(self, *a, **k):
                return []

        monkeypatch.setattr(nh, "DFFSalariesScraper", Scraper)
        monkeypatch.setattr(nh, "USE_MOCK_DATA", False)
        monkeypatch.setattr(nh, "_schedule_dfs_retry", lambda reason: None)
        monkeypatch.setattr(nh, "dfs_scrape_runs", [])
        monkeypatch.setattr(nh, "save_dfs_scrape_runs", lambda: None)
        return seen

    def test_the_stored_cookie_reaches_the_scraper(self, built_with, monkeypatch):
        monkeypatch.setattr(nh, "stored_dff_cookie", lambda: {"cookie": STORED})
        nh.update_dfs_salaries_data()
        assert built_with["kwargs"] == {"cookie": STORED}

    def test_nothing_stored_means_nothing_passed(self, built_with, monkeypatch):
        # And not `cookie=None` either: every stand-in for this class is a
        # zero-argument factory, and a keyword it does not take turns a scrape
        # into a TypeError reported as an unexplained failure.
        monkeypatch.setattr(nh, "stored_dff_cookie", lambda: None)
        nh.update_dfs_salaries_data()
        assert built_with["kwargs"] == {}

    def test_it_is_read_every_run_not_once(self, built_with, monkeypatch):
        # The whole point: a refresh between two scrapes takes effect on the
        # second without a restart.
        cookies = iter([{"cookie": "first"}, {"cookie": "second"}])
        monkeypatch.setattr(nh, "stored_dff_cookie", lambda: next(cookies))

        nh.update_dfs_salaries_data()
        assert built_with["kwargs"] == {"cookie": "first"}
        nh.update_dfs_salaries_data()
        assert built_with["kwargs"] == {"cookie": "second"}


class TestWhatTheStatusSays:
    def test_it_names_the_store_when_one_is_stored(self, client, monkeypatch):
        monkeypatch.setattr(nh, "stored_dff_cookie",
                            lambda: {"cookie": STORED, "stored_at": "2026-11-26T14:02:11+00:00"})
        body = admin_get(client, "/admin/dfs-salaries/runs").get_json()
        assert body["cookie_source"] == "store"
        assert body["cookie_stored_at"] == "2026-11-26T14:02:11+00:00"
        assert body["cookie_configured"] is True

    def test_it_names_the_environment_when_that_is_all_there_is(self, client, monkeypatch):
        monkeypatch.setattr(nh, "stored_dff_cookie", lambda: None)
        monkeypatch.setenv("DFF_COOKIE", FROM_ENV)
        body = admin_get(client, "/admin/dfs-salaries/runs").get_json()
        assert body["cookie_source"] == "env"
        assert body["cookie_stored_at"] is None
        assert body["cookie_configured"] is True

    def test_it_says_so_when_there_is_no_cookie_at_all(self, client, monkeypatch):
        monkeypatch.setattr(nh, "stored_dff_cookie", lambda: None)
        monkeypatch.delenv("DFF_COOKIE", raising=False)
        body = admin_get(client, "/admin/dfs-salaries/runs").get_json()
        assert body["cookie_source"] is None
        assert body["cookie_configured"] is False

    def test_it_is_still_for_organisers_only(self, client):
        assert client.get("/admin/dfs-salaries/runs").status_code == 403
