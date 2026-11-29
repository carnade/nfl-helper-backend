"""
The local cookie refresher.

It logs in to DailyFantasyFuel with a password, proves the resulting cookie can
actually see a slate, and only then stores it. The proving is the part worth
testing hardest: DFF serves the top 25 players of a slate to anyone without an
account, every one of those rows parses perfectly, and the original gate went
unnoticed for three days precisely because a gated scrape looks like a working
one. "Did it parse" proves nothing; the count proves it.

The HTTP is mocked throughout. Nothing here logs in to anything.
"""

import pytest
import requests
import responses

import refresh_dff_cookie as refresher
from get_dfs_salaries_and_stats import DFFAccountGate

LOGIN_PAGE = """
<html><body>
  <form method="post" action="/login?client_id=abc&amp;redirect_uri=https%3A%2F%2Fwww.dailyfantasyfuel.com%2Foauth2%2Fidpresponse&amp;state=xyz">
    <input type="hidden" name="csrf" value="a-csrf-token"/>
    <input name="username" placeholder="Enter username"/>
    <input name="password" placeholder="Enter password"/>
    <input type="hidden" name="cognitoAsfData" value=""/>
  </form>
</body></html>
"""

# The real GET redirects off www to the hosted UI on account., and the form's
# action is relative — so it only resolves correctly against the *final* URL.
# Modelling the redirect is the point: a fixture that served the form straight
# from www had the action resolving to www/login, which is nowhere.
HOSTED_UI = "https://account.dailyfantasyfuel.com/login?client_id=abc"
LOGIN_POST = "https://account.dailyfantasyfuel.com/login"
IDP_RESPONSE = "https://www.dailyfantasyfuel.com/oauth2/idpresponse"

# Set by www on the last hop, which is the only host a cookie jar will accept
# them from.
SESSION_COOKIES = [
    ("Set-Cookie", "AWSELBAuthSessionCookie-0=aaa; Path=/"),
    ("Set-Cookie", "AWSELBAuthSessionCookie-1=bbb; Path=/"),
]


class TestReadingTheLoginForm:
    def test_it_finds_the_action_and_the_token(self):
        action, csrf = refresher.login_form(
            LOGIN_PAGE, "https://account.dailyfantasyfuel.com/login?client_id=abc"
        )
        assert csrf == "a-csrf-token"
        assert action.startswith("https://account.dailyfantasyfuel.com/login?client_id=abc")

    def test_it_unescapes_the_action(self):
        # The attribute is HTML-escaped; posting to a URL containing a literal
        # "&amp;" loses every parameter after the first.
        action, _ = refresher.login_form(LOGIN_PAGE, "https://account.dailyfantasyfuel.com/login")
        assert "&amp;" not in action
        assert "redirect_uri=" in action and "state=xyz" in action

    def test_it_resolves_a_relative_action_against_the_page(self):
        action, _ = refresher.login_form(LOGIN_PAGE, "https://account.dailyfantasyfuel.com/login?x=1")
        assert action.startswith("https://account.dailyfantasyfuel.com/")

    def test_a_page_with_no_form_is_not_a_login_page(self):
        # Which is what a WAF challenge looks like.
        assert refresher.login_form("<html>Access denied.</html>", "https://x/y") == (None, None)
        assert refresher.login_form("", "https://x/y") == (None, None)

    def test_a_form_with_no_token_is_refused_too(self):
        page = '<form action="/login"><input name="username"/></form>'
        assert refresher.login_form(page, "https://x/y") == (None, None)


class TestTheCookieHeader:
    def test_it_keeps_every_cookie_the_site_set(self):
        session = requests.Session()
        session.cookies.set("AWSELBAuthSessionCookie-0", "aaa", domain="www.dailyfantasyfuel.com")
        session.cookies.set("AWSELBAuthSessionCookie-1", "bbb", domain="www.dailyfantasyfuel.com")
        session.cookies.set("_ga", "GA1.2.3", domain=".dailyfantasyfuel.com")

        header = refresher.cookie_header(session)
        for part in ("AWSELBAuthSessionCookie-0=aaa", "AWSELBAuthSessionCookie-1=bbb", "_ga=GA1.2.3"):
            assert part in header

    def test_it_leaves_other_sites_alone(self):
        session = requests.Session()
        session.cookies.set("AWSELBAuthSessionCookie-0", "aaa", domain="www.dailyfantasyfuel.com")
        session.cookies.set("secret", "nope", domain="accounts.google.com")
        assert "secret" not in refresher.cookie_header(session)


class TestLoggingIn:
    """The redirect chain, modelled as it actually runs.

    GET www/auth redirects to the hosted UI on account., whose form action is
    relative — so it only resolves against the *final* URL. The POST then
    redirects back to www/oauth2/idpresponse, and it is that last hop, served
    by www, that sets the balancer's session cookies. A fixture that set them
    from account. has them silently rejected by the cookie jar, exactly as a
    browser would reject them.
    """

    def serve(self, post_body="", with_session=True):
        responses.add(responses.GET, refresher.AUTH_URL, status=302,
                      headers={"Location": HOSTED_UI})
        responses.add(responses.GET, HOSTED_UI, body=LOGIN_PAGE, status=200)
        if with_session:
            responses.add(responses.POST, LOGIN_POST, status=302,
                          headers={"Location": IDP_RESPONSE})
            responses.add(responses.GET, IDP_RESPONSE, body="", status=200,
                          headers=SESSION_COOKIES)
        else:
            responses.add(responses.POST, LOGIN_POST, body=post_body, status=200)

    @responses.activate
    def test_a_good_login_yields_a_session_cookie(self):
        self.serve()
        _session, cookie = refresher.log_in("me@example.com", "hunter2")
        assert "AWSELBAuthSessionCookie-0=aaa" in cookie
        assert "AWSELBAuthSessionCookie-1=bbb" in cookie

    @responses.activate
    def test_a_rejected_password_is_named_as_such(self):
        # What it looks like: a 200, the form again, and no session cookie.
        self.serve(post_body=LOGIN_PAGE, with_session=False)
        with pytest.raises(RuntimeError) as raised:
            refresher.log_in("me@example.com", "wrong")
        # And it names the other possibility, because this account has been
        # used through Google and a federated user has no password to post.
        assert "password" in str(raised.value)
        assert "Google" in str(raised.value)

    @responses.activate
    def test_no_form_says_the_page_changed_or_was_blocked(self):
        responses.add(responses.GET, refresher.AUTH_URL, status=302,
                      headers={"Location": HOSTED_UI})
        responses.add(responses.GET, HOSTED_UI,
                      body="<html>Access denied.</html>", status=200)

        with pytest.raises(RuntimeError) as raised:
            refresher.log_in("me@example.com", "hunter2")
        assert "WAF" in str(raised.value) or "changed shape" in str(raised.value)

    @responses.activate
    def test_the_action_resolves_against_the_host_it_ended_on(self):
        # Not the one it started on. Resolving against www posts into the void.
        self.serve()
        refresher.log_in("me@example.com", "hunter2")
        posted = [c for c in responses.calls if c.request.method == "POST"]
        assert posted[0].request.url.startswith("https://account.dailyfantasyfuel.com/login")

    @responses.activate
    def test_it_posts_the_four_fields_the_form_asks_for(self):
        self.serve()
        refresher.log_in("me@example.com", "hunter2")
        posted = [c for c in responses.calls if c.request.method == "POST"]
        body = posted[0].request.body
        for field in ("csrf=a-csrf-token", "username=me%40example.com",
                      "password=hunter2", "cognitoAsfData="):
            assert field in body, field


class TestProvingTheCookieWorks:
    def test_it_counts_what_the_scraper_can_see(self, monkeypatch):
        class Scraper:
            def __init__(self, cookie=None):
                pass

            def get_active_main_slate_with_date_info(self):
                return "26466", {"date": "2026-11-19", "slate_type": "Thu-Mon"}

            def scrape_dff_projections(self, slate, date):
                return [{"name": f"P{i}"} for i in range(362)]

        monkeypatch.setattr(refresher, "DFFSalariesScraper", Scraper)
        players, info = refresher.verify("cookie")
        assert players == 362
        assert info["slate_type"] == "Thu-Mon"

    def test_a_gated_scrape_counts_as_nothing_seen(self, monkeypatch):
        class Gated:
            def __init__(self, cookie=None):
                pass

            def get_active_main_slate_with_date_info(self):
                return "26466", {"date": "2026-11-19"}

            def scrape_dff_projections(self, slate, date):
                raise DFFAccountGate("logged-out preview")

        monkeypatch.setattr(refresher, "DFFSalariesScraper", Gated)
        assert refresher.verify("cookie")[0] == 0

    def test_no_slate_published_is_an_error_not_a_zero(self, monkeypatch):
        # Nothing to verify against is not the same as a cookie that failed,
        # and storing on the strength of it would be storing on no evidence.
        class NoSlate:
            def __init__(self, cookie=None):
                pass

            def get_active_main_slate_with_date_info(self):
                return None, None

        monkeypatch.setattr(refresher, "DFFSalariesScraper", NoSlate)
        with pytest.raises(RuntimeError) as raised:
            refresher.verify("cookie")
        assert "no main slate" in str(raised.value).lower()

    def test_the_ceiling_sits_above_the_preview_and_below_a_real_slate(self):
        # DFF's preview is 25. The smallest real slate seen is 54.
        assert 25 < refresher.PREVIEW_CEILING < 54


class TestWhatMainDoesAboutIt:
    @pytest.fixture
    def ready(self, monkeypatch):
        monkeypatch.setenv("DFF_EMAIL", "me@example.com")
        monkeypatch.setenv("DFF_PASSWORD", "hunter2")
        monkeypatch.setattr(refresher, "log_in", lambda e, p: (None, "a-cookie"))
        monkeypatch.setattr("sys.argv", ["refresh_dff_cookie.py"])
        stored = []
        monkeypatch.setattr(refresher, "store",
                            lambda cookie, players: stored.append((cookie, players)))
        return stored

    def test_a_verified_cookie_is_stored(self, ready, monkeypatch):
        monkeypatch.setattr(refresher, "verify", lambda c: (362, {"date": "2026-11-19"}))
        assert refresher.main() == 0
        assert ready == [("a-cookie", 362)]

    def test_a_preview_sized_result_is_refused(self, ready, monkeypatch):
        # The whole point of the script. Storing this would put a quarter of
        # each slate into production while reporting success.
        monkeypatch.setattr(refresher, "verify", lambda c: (25, {"date": "2026-11-19"}))
        assert refresher.main() == 1
        assert ready == [], "nothing may be stored on a failed verification"

    def test_a_cookie_that_sees_nothing_is_refused(self, ready, monkeypatch):
        monkeypatch.setattr(refresher, "verify", lambda c: (0, {"date": "2026-11-19"}))
        assert refresher.main() == 1
        assert ready == []

    def test_a_dry_run_verifies_and_stores_nothing(self, ready, monkeypatch):
        monkeypatch.setattr(refresher, "verify", lambda c: (362, {"date": "2026-11-19"}))
        monkeypatch.setattr("sys.argv", ["refresh_dff_cookie.py", "--dry-run"])
        assert refresher.main() == 0
        assert ready == []

    def test_print_shows_it_and_stores_nothing(self, ready, monkeypatch, capsys):
        monkeypatch.setattr(refresher, "verify", lambda c: (362, {"date": "2026-11-19"}))
        monkeypatch.setattr("sys.argv", ["refresh_dff_cookie.py", "--print"])
        assert refresher.main() == 0
        assert "a-cookie" in capsys.readouterr().out
        assert ready == []

    def test_missing_credentials_say_so_rather_than_failing_obscurely(self, monkeypatch):
        monkeypatch.delenv("DFF_EMAIL", raising=False)
        monkeypatch.delenv("DFF_PASSWORD", raising=False)
        monkeypatch.setattr("sys.argv", ["refresh_dff_cookie.py"])
        assert refresher.main() == 2

    def test_a_failed_login_stores_nothing(self, ready, monkeypatch):
        def boom(email, password):
            raise RuntimeError("password rejected")

        monkeypatch.setattr(refresher, "log_in", boom)
        assert refresher.main() == 1
        assert ready == []

    def test_a_store_that_fails_after_a_good_login_says_to_copy_it(self, ready, monkeypatch, capsys):
        # The cookie is good; only the writing failed. Losing it at that point
        # would mean logging in again for no reason.
        monkeypatch.setattr(refresher, "verify", lambda c: (362, {"date": "2026-11-19"}))

        def boom(cookie, players):
            raise RuntimeError("supabase unreachable")

        monkeypatch.setattr(refresher, "store", boom)
        assert refresher.main() == 1
        assert "--print" in capsys.readouterr().err
