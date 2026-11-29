#!/usr/bin/env python3
"""
Log in to DailyFantasyFuel and leave the session cookie where the scrape finds it.

Usage:
    ./refresh_dff_cookie.py              log in, verify, store
    ./refresh_dff_cookie.py --dry-run    log in and verify, store nothing
    ./refresh_dff_cookie.py --print      print the cookie instead of storing it

Run this on a laptop, never on the server. It needs two values that belong in
the local .env and nowhere else:

    DFF_EMAIL=you@example.com
    DFF_PASSWORD=...

Why it exists: the scrape authenticates with an AWS load-balancer session cookie
that lapses after about a week. Replacing it through the service's DFF_COOKIE
environment variable means editing Koyeb's environment, which redeploys — and a
redeploy re-runs initialisation: a player fetch, a DFS scrape, an nflverse load
and, if the odds cache has gone stale, an odds refresh that spends credits.
Paying for odds to replace a cookie is a bad trade. So the cookie goes into the
`dff_cookie` row of Supabase's app_data table instead, which `stored_dff_cookie()`
in nfl-helper.py reads on every scrape. No redeploy, no restart.

Why the credentials stay here: a login from a datacentre IP is exactly what
Cognito's risk scoring watches for, and the server has no use for a password it
would only use to get a cookie this script can hand it.
"""

import argparse
import datetime
import os
import re
import sys
from urllib.parse import urljoin

import requests
from dotenv import load_dotenv

load_dotenv()

from get_dfs_salaries_and_stats import DFFAccountGate, DFFSalariesScraper  # noqa: E402

AUTH_URL = "https://www.dailyfantasyfuel.com/auth"
SITE_HOST = "dailyfantasyfuel.com"

# The hosted UI is one <form> with four fields. There is no captcha widget: the
# only "captcha" strings on that page are copy for an AWS WAF challenge, which
# is a failure mode rather than the normal path.
FORM_RE = re.compile(r'<form[^>]*\baction="([^"]+)"[^>]*>', re.I)
CSRF_RE = re.compile(r'<input[^>]*\bname="csrf"[^>]*\bvalue="([^"]*)"', re.I)

# A verified cookie has to beat the logged-out preview by a wide margin. DFF
# serves the top 25 players of a slate to anyone without an account, and every
# one of those rows parses perfectly — so "did it parse" proves nothing and the
# count is what proves it. The smallest real slate seen is 54.
PREVIEW_CEILING = 40

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def login_form(html, page_url):
    """The form's absolute action and its CSRF token, or (None, None)."""
    action = FORM_RE.search(html or "")
    csrf = CSRF_RE.search(html or "")
    if not action or not csrf:
        return None, None
    return urljoin(page_url, action.group(1).replace("&amp;", "&")), csrf.group(1)


def cookie_header(session):
    """The site's cookies as one Cookie header value.

    Every cookie the session holds for the site, in the order it holds them,
    rather than the one that looks like the session: the balancer splits its
    own across AWSELBAuthSessionCookie-0, -1 and so on, and which of the rest
    matter is DFF's business.
    """
    pairs = [
        f"{c.name}={c.value}"
        for c in session.cookies
        if c.domain and SITE_HOST in c.domain
    ]
    return "; ".join(pairs)


def log_in(email, password):
    """A session carrying a logged-in cookie. Raises RuntimeError if it cannot."""
    session = requests.Session()
    session.headers.update({"User-Agent": UA})

    page = session.get(AUTH_URL, timeout=30)
    page.raise_for_status()

    action, csrf = login_form(page.text, page.url)
    if not action:
        raise RuntimeError(
            f"No login form at {page.url} — the hosted UI has changed shape, "
            f"or a WAF challenge was served instead."
        )

    posted = session.post(
        action,
        data={
            "csrf": csrf,
            "username": email,
            "password": password,
            # The device-fingerprint field the hosted UI ships empty unless its
            # own script fills it in.
            "cognitoAsfData": "",
        },
        headers={"Referer": page.url, "Origin": action.split("/login")[0]},
        timeout=30,
    )
    posted.raise_for_status()

    cookie = cookie_header(session)
    if "AWSELBAuthSessionCookie" not in cookie:
        # Landing back on the login page is what a wrong password looks like:
        # a 200, a form, and no session.
        raise RuntimeError(
            "Logged in without getting a session cookie. The password was "
            "probably rejected — or this account signs in through Google, in "
            "which case there is no password to post and the cookie has to "
            "come out of a browser."
        )
    return session, cookie


def verify(cookie):
    """How many players the cookie can actually see. Zero means it cannot.

    Checked through the scraper itself rather than a URL of this script's own,
    so what is verified is the path production takes — including its slate
    discovery, which matters because the bare projections URL serves the
    logged-out preview even to a good cookie.
    """
    scraper = DFFSalariesScraper(cookie=cookie)
    slate_url, info = scraper.get_active_main_slate_with_date_info()
    if not slate_url:
        raise RuntimeError(
            "No main slate is published, so there is nothing to verify "
            "against. Try again once DFF has posted one."
        )
    try:
        players = scraper.scrape_dff_projections(slate_url, info["date"])
    except DFFAccountGate:
        return 0, info
    return len(players), info


def store(cookie, players):
    """Upsert the cookie into the row the scrape reads."""
    url = os.environ.get("SUPABASE_URL", "").strip()
    key = os.environ.get("SUPABASE_KEY", "").strip()
    if not url or not key:
        raise RuntimeError("SUPABASE_URL and SUPABASE_KEY are needed to store it.")

    from supabase import create_client

    # The bare key, deliberately. SUPABASE_KEY_PREFIX is "dev_" in this .env, and
    # going through the app's _supabase_key() would write dev_dff_cookie — which
    # production, having no prefix, would never read. Everything would look like
    # it had worked.
    create_client(url, key).table("app_data").upsert({
        "key": "dff_cookie",
        "value": {
            "cookie": cookie,
            "stored_at": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
            "verified_players": players,
        },
        "updated_at": datetime.datetime.now(datetime.UTC).isoformat(),
    }).execute()


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("--dry-run", action="store_true",
                        help="log in and verify, but store nothing")
    parser.add_argument("--print", dest="show", action="store_true",
                        help="print the cookie instead of storing it")
    args = parser.parse_args()

    email = os.environ.get("DFF_EMAIL", "").strip()
    password = os.environ.get("DFF_PASSWORD", "")
    if not email or not password:
        print("Set DFF_EMAIL and DFF_PASSWORD in .env first.", file=sys.stderr)
        return 2

    try:
        _session, cookie = log_in(email, password)
    except Exception as e:
        print(f"Could not log in: {e}", file=sys.stderr)
        return 1

    print(f"Logged in; cookie is {len(cookie)} characters.")

    try:
        players, info = verify(cookie)
    except Exception as e:
        print(f"Could not verify the cookie: {e}", file=sys.stderr)
        return 1

    slate = f"{info.get('slate_type') or 'main'} slate on {info.get('date')}"
    if players <= PREVIEW_CEILING:
        # Refusing here is the point of the whole script. A cookie that only
        # sees the preview stores a quarter of each slate while reporting
        # success, which is how the original gate went unnoticed for three days.
        print(f"Refusing to store it: the {slate} came back with {players} players, "
              f"which is the logged-out preview. The login did not take.",
              file=sys.stderr)
        return 1

    print(f"Verified against the {slate}: {players} players.")

    if args.show:
        print()
        print(cookie)
        return 0
    if args.dry_run:
        print("Dry run, so nothing was stored.")
        return 0

    try:
        store(cookie, players)
    except Exception as e:
        print(f"Verified the cookie but could not store it: {e}", file=sys.stderr)
        print("Re-run with --print to copy it by hand.", file=sys.stderr)
        return 1

    print("Stored. The next scrape will use it — no redeploy, no restart.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
