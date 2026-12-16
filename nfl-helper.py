import argparse
import requests
from dotenv import load_dotenv
load_dotenv()
from flask import Flask, request, jsonify
from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
import atexit
import functools
import gc
import json
import os
from flask_cors import CORS
import datetime
from get_dynasty_ranks import scrape_ktc, scrape_fantasy_calc, tep_adjust
from fantasydatascraper import FantasyDataScraper
from get_dfs_salaries_and_stats import (
    DFFAccountGate, DFFSalariesScraper, FEED_BLIND_FIELDS)
import random  # Import random for generating random deltas
import threading
import time
from pathlib import Path
from routes_stats import stats_bp
from routes_odds import odds_bp
import nflverse_stats
from nflverse_stats import refresh_nflverse_data
import odds_api
import playoff_tournaments


app = Flask(__name__)
app.register_blueprint(stats_bp)
app.register_blueprint(odds_bp)

# Data directory for persistence (works locally, ephemeral on Koyeb free tier)
DATA_DIR = Path(os.environ.get('DATA_DIR', './data'))
DATA_DIR.mkdir(exist_ok=True)

# Allowed IP prefix and specific domain
ALLOWED_IP_PREFIX = "81.235."
ALLOWED_DOMAIN = "https://nfl-draft-helper.netlify.app"
ALLOW_LOCAL = "http://localhost:3000"


# Initialize CORS to allow any origin by default
CORS(app, supports_credentials=True)


def custom_cors_origin(origin):
    if origin is None:
        return False
    if origin.startswith(f"http://{ALLOWED_IP_PREFIX}") or origin.startswith(f"https://{ALLOWED_IP_PREFIX}"):
        return True
    # USE_MOCK_DATA will be modified via command line, so we need to check it here
    if USE_MOCK_DATA and origin == ALLOW_LOCAL:
        return True
    if origin == ALLOWED_DOMAIN:
        return True
    return False


@app.after_request
def after_request(response):

    origin = request.headers.get('Origin')
    if origin and custom_cors_origin(origin):
        response.headers.add('Access-Control-Allow-Origin', origin)
        response.headers.add('Access-Control-Allow-Credentials', 'true')
    response.headers.add('Access-Control-Allow-Headers', 'Content-Type,Authorization')
    response.headers.add('Access-Control-Allow-Methods', 'GET,PUT,POST,DELETE,OPTIONS')
    return response


@app.before_request
def gate_admin_endpoints():
    """Every /admin route needs an organiser's verified Sleeper login.

    One hook rather than a decorator on each of the sixteen, so that the
    seventeenth cannot arrive unguarded — which is how all sixteen came to be
    open in the first place. Among them: a cleanup that scores a week, wipes its
    lineups and deletes finished tournaments, and a route documented as
    returning "all data including user_submissions without requiring any PINs".
    """
    if not request.path.startswith('/admin/'):
        return None
    # A browser's CORS preflight carries no Authorization header by design, so
    # refusing it would stop the real request ever being sent.
    if request.method == 'OPTIONS':
        return None
    if request_is_from_organiser():
        return None
    return jsonify({
        "error": "This action is for tournament organisers only.",
    }), 403


@app.before_request
def track_request_statistics():
    """
    Middleware to track request statistics for each endpoint.
    """
    global request_statistics

    # Get the endpoint being accessed
    endpoint = request.endpoint

    # Increment the request count for the endpoint
    if endpoint not in request_statistics["endpoints"]:
        request_statistics["endpoints"][endpoint] = 0
    request_statistics["endpoints"][endpoint] += 1


# Dictionary to store filtered player data
all_players = {}  # Full unfiltered Sleeper player data for matching
filtered_players = {}
scraped_ranks = {}
teams_data = {}
picks_data = {}  # Dictionary to store draft pick data
fantasy_points_data = {}  # Dictionary to store fantasy points data with Sleeper IDs
dfs_salaries_data = {}  # Dictionary to store DFS salaries data with Sleeper IDs
# A player rostered in neither scoring league scores 0 with no error, and Sleeper
# will not backfill a settled week. An override is the organiser's way to state a
# player's points for a week before it is scored. Keyed like fantasy_points_data.
points_overrides = {}  # f"{sleeper_id}_{week}" -> {points, set_by, set_at}
tinyurl_data = {}  # Dictionary to store data: {name: {data: str, created_at: str, allowed_names: List[str], user_submissions: Dict[str, {data: str, created_at: str, update_count: int, updated_at: str}]}}
tournament_data = {}  # Dictionary to store tournament data: {id: {week: int, name: str, games: list, created_at: str}}
current_nfl_week = None  # Current NFL week (1-22) from DailyFantasyFuel data, includes playoffs


# ============================================================================
# Data Persistence Functions
# ============================================================================

ODDS_API_KEY = os.environ.get('ODDS_API_KEY')

# Sleeper leagues used to score DFS lineups. These must be leagues for the CURRENT
# season — a completed prior-season league still answers /matchups/<week> with that
# season's points, which scores silently and wrongly.
#
# There is more than one only because a single league caps at 32 rosters and more
# players are needed than that. The overflow lives in a second league, so which
# one a player sits in is an artifact of capacity and carries no meaning: every
# league here is merged alike, and nothing may read one in preference to another.
# The frontend keeps its own copy in DFS_SCORING_LEAGUE_IDS — change both together.
DFS_SCORING_LEAGUE_IDS = [
    lid.strip() for lid in os.environ.get(
        'DFS_SCORING_LEAGUE_IDS',
        '1312016340290113536,1312016308207906816'
    ).split(',') if lid.strip()
]

# Sleeper uses the team code as the player_id for a defense (e.g. 'CHI'), so a DST
# slot in an encoded lineup is not numeric and must be accepted alongside numeric ids.
NFL_TEAM_CODES = frozenset({
    'ARI', 'ATL', 'BAL', 'BUF', 'CAR', 'CHI', 'CIN', 'CLE', 'DAL', 'DEN', 'DET',
    'GB', 'HOU', 'IND', 'JAX', 'KC', 'LAC', 'LAR', 'LV', 'MIA', 'MIN', 'NE',
    'NO', 'NYG', 'NYJ', 'PHI', 'PIT', 'SEA', 'SF', 'TB', 'TEN', 'WAS',
})

# Supabase configuration (optional - only used if both are set)
SUPABASE_URL = os.environ.get('SUPABASE_URL')
SUPABASE_KEY = os.environ.get('SUPABASE_KEY')
USE_SUPABASE = bool(SUPABASE_URL and SUPABASE_KEY)

# Read-only mode: load from Supabase, but send every write to a local file instead.
# Lets a local run read production state without writing back to the shared project
# (Gist is skipped too — it is shared with production just the same). Note that
# loads still come from Supabase, so anything written locally is lost on restart —
# use SUPABASE_KEY_PREFIX instead when dev data needs to survive.
SUPABASE_READ_ONLY = os.environ.get('SUPABASE_READ_ONLY', '').strip().lower() in ('1', 'true', 'yes', 'on')

# Odds API calls cost credits from a small monthly allowance. A dev instance has
# no business spending them: it reads whatever production last stored and serves
# that, however stale. The manual admin refresh still works, so a deliberate fetch
# is always possible.
ODDS_FETCH_DISABLED = os.environ.get('ODDS_FETCH_DISABLED', '').strip().lower() in ('1', 'true', 'yes', 'on')

# Namespace for the rows this instance owns. Set it (e.g. "dev_") to give a local
# run its own parallel set of rows in the same table, isolated from production but
# still durable across restarts. Empty in production, which owns the bare keys.
SUPABASE_KEY_PREFIX = os.environ.get('SUPABASE_KEY_PREFIX', '').strip()

# Sleeper display names allowed to run organiser-only actions. The manage page hides
# these behind the same list in the frontend, but that is only a UI courtesy: the
# check that counts is this one, against a token Sleeper itself verified.
ADMIN_SLEEPER_USERS = {
    n.strip().lower()
    for n in os.environ.get('ADMIN_SLEEPER_USERS', 'carnade').split(',')
    if n.strip()
}


def _supabase_key(key):
    """Row key for this instance, namespaced by SUPABASE_KEY_PREFIX."""
    return f"{SUPABASE_KEY_PREFIX}{key}"


def _supabase_read_keys(key):
    """
    Keys to try when loading, most specific first.

    A namespaced instance starts with no rows of its own, which left dev with an
    empty odds history — and worse, an empty odds cache reads as stale, so every
    cold start spent credits refetching what production already had. Falling back
    to the shared row makes a prefixed instance copy-on-write: it reads production
    until it writes its own row, and never reads it again after that.
    """
    keys = [_supabase_key(key)]
    if SUPABASE_KEY_PREFIX:
        keys.append(key)
    return keys

supabase_client = None
if USE_SUPABASE:
    try:
        from supabase import create_client
        supabase_client = create_client(SUPABASE_URL, SUPABASE_KEY)
        print(f"Supabase client initialised (URL: {SUPABASE_URL})")
        if SUPABASE_KEY_PREFIX:
            print(f"Supabase rows namespaced with prefix '{SUPABASE_KEY_PREFIX}' "
                  f"(e.g. '{_supabase_key('tinyurl_data')}') — isolated from production.")
        else:
            print("Supabase rows are the PRODUCTION set (no SUPABASE_KEY_PREFIX).")
        if SUPABASE_READ_ONLY:
            print("SUPABASE_READ_ONLY is set — reads come from Supabase, "
                  "all writes go to local files (Supabase and Gist are not written).")
    except Exception as e:
        USE_SUPABASE = False
        print(f"Failed to initialise Supabase client: {e}")
        print(f"Persistence falls back to "
              f"{'GitHub Gist' if os.environ.get('GITHUB_TOKEN') and os.environ.get('GIST_ID') else 'LOCAL FILES'}"
              " — note local files do not survive a redeploy on Koyeb's free tier.")

# GitHub Gist configuration (optional - only used if both are set)
GITHUB_TOKEN = os.environ.get('GITHUB_TOKEN')
GIST_ID = os.environ.get('GIST_ID')
GIST_API_URL = f"https://api.github.com/gists/{GIST_ID}" if GIST_ID else None

# Use Gist if both token and ID are configured, otherwise use local files
USE_GIST = bool(GITHUB_TOKEN and GIST_ID)


def save_tinyurl_data():
    """Save tinyurl_data to Supabase (preferred), Gist, or local file"""
    global tinyurl_data

    if SUPABASE_READ_ONLY:
        _save_tinyurl_data_to_file()
    elif USE_SUPABASE:
        _save_tinyurl_data_to_supabase()
    elif USE_GIST:
        _save_tinyurl_data_to_gist()
    else:
        _save_tinyurl_data_to_file()


def _save_tinyurl_data_to_supabase():
    """Save tinyurl_data to Supabase"""
    global tinyurl_data
    try:
        supabase_client.table('app_data').upsert({
            'key': _supabase_key('tinyurl_data'),
            'value': tinyurl_data,
            'updated_at': datetime.datetime.now(datetime.UTC).isoformat()
        }).execute()
        print(f"{datetime.datetime.now()} - Saved tinyurl_data to Supabase ({len(tinyurl_data)} entries)")
    except Exception as e:
        print(f"{datetime.datetime.now()} - Error saving tinyurl_data to Supabase: {e}, falling back to Gist/file")
        if USE_GIST:
            _save_tinyurl_data_to_gist()
        else:
            _save_tinyurl_data_to_file()


def _save_tinyurl_data_to_gist():
    """Save tinyurl_data to GitHub Gist"""
    global tinyurl_data
    try:
        # Convert data to JSON string
        json_content = json.dumps(tinyurl_data, indent=2)
        
        # Update Gist file
        headers = {
            'Authorization': f'token {GITHUB_TOKEN}',
            'Accept': 'application/vnd.github.v3+json'
        }
        
        data = {
            'files': {
                'tinyurl_data.json': {
                    'content': json_content
                }
            }
        }
        
        response = requests.patch(GIST_API_URL, headers=headers, json=data, timeout=10)
        response.raise_for_status()
        
        print(f"{datetime.datetime.now()} - Saved tinyurl_data to Gist ({len(tinyurl_data)} entries)")
    except Exception as e:
        print(f"{datetime.datetime.now()} - Error saving tinyurl_data to Gist: {e}")
        # Fallback to local file on error
        _save_tinyurl_data_to_file()


def _save_tinyurl_data_to_file():
    """Save tinyurl_data to local JSON file"""
    global tinyurl_data
    try:
        filepath = DATA_DIR / 'tinyurl_data.json'
        with open(filepath, 'w') as f:
            json.dump(tinyurl_data, f, indent=2)
        print(f"{datetime.datetime.now()} - Saved tinyurl_data to {filepath} ({len(tinyurl_data)} entries)")
    except Exception as e:
        print(f"{datetime.datetime.now()} - Error saving tinyurl_data: {e}")


def load_tinyurl_data():
    """Load tinyurl_data from Supabase (preferred), Gist, or local file"""
    global tinyurl_data

    if USE_SUPABASE:
        _load_tinyurl_data_from_supabase()
    elif USE_GIST:
        _load_tinyurl_data_from_gist()
    else:
        print(f"{datetime.datetime.now()} - Loading tinyurl_data from local file")
        _load_tinyurl_data_from_file()

    # Standings written before they were keyed case-insensitively can hold the
    # same entrant twice. Fold those together once, here, rather than leaving a
    # split season on the board until someone notices.
    merged = merge_case_split_standings(tinyurl_data)
    if merged:
        print(f"{datetime.datetime.now()} - Merged {merged} case-split standings row(s)")
        save_tinyurl_data()


def _load_tinyurl_data_from_supabase():
    """Load tinyurl_data from Supabase"""
    global tinyurl_data
    try:
        for row_key in _supabase_read_keys('tinyurl_data'):
            result = supabase_client.table('app_data').select('value').eq('key', row_key).execute()
            if result.data:
                tinyurl_data = result.data[0]['value']
                via = "" if row_key == _supabase_key('tinyurl_data') else f" via shared row '{row_key}'"
                print(f"{datetime.datetime.now()} - Loaded tinyurl_data from Supabase ({len(tinyurl_data)} entries){via}")
                break
        else:
            print(f"{datetime.datetime.now()} - No tinyurl_data found in Supabase, starting with empty data")
            tinyurl_data = {}
    except Exception as e:
        print(f"{datetime.datetime.now()} - Error loading tinyurl_data from Supabase: {e}, falling back to Gist/file")
        if USE_GIST:
            _load_tinyurl_data_from_gist()
        else:
            _load_tinyurl_data_from_file()


def _load_tinyurl_data_from_gist():
    """Load tinyurl_data from GitHub Gist"""
    global tinyurl_data
    try:
        # Fetch Gist (use token for private Gists)
        headers = {
            'Accept': 'application/vnd.github.v3+json'
        }
        if GITHUB_TOKEN:
            headers['Authorization'] = f'token {GITHUB_TOKEN}'
        
        masked_token = f"{GITHUB_TOKEN[:6]}..." if GITHUB_TOKEN else "None"
        print(f"{datetime.datetime.now()} - Loading tinyurl_data from Gist: GIST_ID={GIST_ID}, token={masked_token}")

        response = requests.get(GIST_API_URL, headers=headers, timeout=10)
        response.raise_for_status()
        
        gist_data = response.json()
        files = gist_data.get('files', {})
        
        if 'tinyurl_data.json' in files:
            content = files['tinyurl_data.json']['content']
            tinyurl_data = json.loads(content)
            print(f"{datetime.datetime.now()} - Loaded tinyurl_data from Gist ({len(tinyurl_data)} entries)")
        else:
            print(f"{datetime.datetime.now()} - No tinyurl_data.json found in Gist, starting with empty data")
            tinyurl_data = {}
            
    except Exception as e:
        print(f"{datetime.datetime.now()} - Error loading tinyurl_data from Gist: {e}, falling back to local file")
        # Fallback to local file on error
        _load_tinyurl_data_from_file()


def _load_tinyurl_data_from_file():
    """Load tinyurl_data from local JSON file"""
    global tinyurl_data
    try:
        filepath = DATA_DIR / 'tinyurl_data.json'
        if filepath.exists():
            with open(filepath, 'r') as f:
                tinyurl_data = json.load(f)
            print(f"{datetime.datetime.now()} - Loaded tinyurl_data from {filepath} ({len(tinyurl_data)} entries)")
        else:
            print(f"{datetime.datetime.now()} - No existing tinyurl_data file found at {filepath}")
    except Exception as e:
        print(f"{datetime.datetime.now()} - Error loading tinyurl_data: {e}")


def save_tournament_data():
    """Save tournament_data to Supabase (preferred), Gist, or local file"""
    global tournament_data

    if SUPABASE_READ_ONLY:
        _save_tournament_data_to_file()
    elif USE_SUPABASE:
        _save_tournament_data_to_supabase()
    elif USE_GIST:
        _save_tournament_data_to_gist()
    else:
        _save_tournament_data_to_file()


def _save_tournament_data_to_supabase():
    """Save tournament_data to Supabase"""
    global tournament_data
    try:
        supabase_client.table('app_data').upsert({
            'key': _supabase_key('tournament_data'),
            'value': tournament_data,
            'updated_at': datetime.datetime.now(datetime.UTC).isoformat()
        }).execute()
        print(f"{datetime.datetime.now()} - Saved tournament_data to Supabase ({len(tournament_data)} entries)")
    except Exception as e:
        print(f"{datetime.datetime.now()} - Error saving tournament_data to Supabase: {e}, falling back to Gist/file")
        if USE_GIST:
            _save_tournament_data_to_gist()
        else:
            _save_tournament_data_to_file()


def _save_tournament_data_to_gist():
    """Save tournament_data to GitHub Gist"""
    global tournament_data
    try:
        # Convert data to JSON string
        json_content = json.dumps(tournament_data, indent=2)
        
        # Update Gist file
        headers = {
            'Authorization': f'token {GITHUB_TOKEN}',
            'Accept': 'application/vnd.github.v3+json'
        }
        
        data = {
            'files': {
                'tournament_data.json': {
                    'content': json_content
                }
            }
        }
        
        response = requests.patch(GIST_API_URL, headers=headers, json=data, timeout=10)
        response.raise_for_status()
        
        print(f"{datetime.datetime.now()} - Saved tournament_data to Gist ({len(tournament_data)} entries)")
    except Exception as e:
        print(f"{datetime.datetime.now()} - Error saving tournament_data to Gist: {e}")
        # Fallback to local file on error
        _save_tournament_data_to_file()


def _save_tournament_data_to_file():
    """Save tournament_data to local JSON file"""
    global tournament_data
    try:
        filepath = DATA_DIR / 'tournament_data.json'
        with open(filepath, 'w') as f:
            json.dump(tournament_data, f, indent=2)
        print(f"{datetime.datetime.now()} - Saved tournament_data to {filepath} ({len(tournament_data)} entries)")
    except Exception as e:
        print(f"{datetime.datetime.now()} - Error saving tournament_data: {e}")


def load_tournament_data():
    """Load tournament_data from Supabase (preferred), Gist, or local file"""
    global tournament_data

    if USE_SUPABASE:
        _load_tournament_data_from_supabase()
    elif USE_GIST:
        _load_tournament_data_from_gist()
    else:
        print(f"{datetime.datetime.now()} - Loading tournament_data from local file")
        _load_tournament_data_from_file()


def _load_tournament_data_from_supabase():
    """Load tournament_data from Supabase"""
    global tournament_data
    try:
        for row_key in _supabase_read_keys('tournament_data'):
            result = supabase_client.table('app_data').select('value').eq('key', row_key).execute()
            if result.data:
                tournament_data = result.data[0]['value']
                via = "" if row_key == _supabase_key('tournament_data') else f" via shared row '{row_key}'"
                print(f"{datetime.datetime.now()} - Loaded tournament_data from Supabase ({len(tournament_data)} entries){via}")
                break
        else:
            print(f"{datetime.datetime.now()} - No tournament_data found in Supabase, starting with empty data")
            tournament_data = {}
    except Exception as e:
        print(f"{datetime.datetime.now()} - Error loading tournament_data from Supabase: {e}, falling back to Gist/file")
        if USE_GIST:
            _load_tournament_data_from_gist()
        else:
            _load_tournament_data_from_file()


def _load_tournament_data_from_gist():
    """Load tournament_data from GitHub Gist"""
    global tournament_data
    try:
        # Fetch Gist (use token for private Gists)
        headers = {
            'Accept': 'application/vnd.github.v3+json'
        }
        if GITHUB_TOKEN:
            headers['Authorization'] = f'token {GITHUB_TOKEN}'
        
        masked_token = f"{GITHUB_TOKEN[:6]}..." if GITHUB_TOKEN else "None"
        print(f"{datetime.datetime.now()} - Loading tournament_data from Gist: GIST_ID={GIST_ID}, token={masked_token}")

        response = requests.get(GIST_API_URL, headers=headers, timeout=10)
        response.raise_for_status()
        
        gist_data = response.json()
        files = gist_data.get('files', {})
        
        if 'tournament_data.json' in files:
            content = files['tournament_data.json']['content']
            tournament_data = json.loads(content)
            print(f"{datetime.datetime.now()} - Loaded tournament_data from Gist ({len(tournament_data)} entries)")
        else:
            print(f"{datetime.datetime.now()} - No tournament_data.json found in Gist, starting with empty data")
            tournament_data = {}
            
    except Exception as e:
        print(f"{datetime.datetime.now()} - Error loading tournament_data from Gist: {e}, falling back to local file")
        # Fallback to local file on error
        _load_tournament_data_from_file()


def _load_tournament_data_from_file():
    """Load tournament_data from local JSON file"""
    global tournament_data
    try:
        filepath = DATA_DIR / 'tournament_data.json'
        if filepath.exists():
            with open(filepath, 'r') as f:
                tournament_data = json.load(f)
            print(f"{datetime.datetime.now()} - Loaded tournament_data from {filepath} ({len(tournament_data)} entries)")
        else:
            print(f"{datetime.datetime.now()} - No existing tournament_data file found at {filepath}")
    except Exception as e:
        print(f"{datetime.datetime.now()} - Error loading tournament_data: {e}")


# ── Odds history persistence ──────────────────────────────────────────────────

def _save_store(key: str, store: dict):
    """
    Persist an in-memory dict, in order of durability:
    Supabase → GitHub Gist → local file.

    The Gist tier matters on Koyeb's free tier, where the filesystem is ephemeral
    and anything written locally is lost on redeploy.

    Under SUPABASE_READ_ONLY both shared tiers are skipped and the write lands
    in a local file.
    """
    if USE_SUPABASE and not SUPABASE_READ_ONLY:
        try:
            supabase_client.table('app_data').upsert({
                'key': _supabase_key(key),
                'value': store,
                'updated_at': datetime.datetime.now(datetime.UTC).isoformat()
            }).execute()
            print(f"{datetime.datetime.now()} - Saved {key} to Supabase ({len(store)} entries)")
            return
        except Exception as e:
            print(f"{datetime.datetime.now()} - Error saving {key} to Supabase: {e}, falling back to Gist/file")

    if USE_GIST and not SUPABASE_READ_ONLY:
        try:
            resp = requests.patch(
                GIST_API_URL,
                headers={'Authorization': f'token {GITHUB_TOKEN}',
                         'Accept': 'application/vnd.github.v3+json'},
                json={'files': {f'{key}.json': {'content': json.dumps(store, indent=2)}}},
                timeout=15,
            )
            resp.raise_for_status()
            print(f"{datetime.datetime.now()} - Saved {key} to Gist ({len(store)} entries)")
            return
        except Exception as e:
            print(f"{datetime.datetime.now()} - Error saving {key} to Gist: {e}, falling back to file")

    try:
        filepath = DATA_DIR / f'{key}.json'
        with open(filepath, 'w') as f:
            json.dump(store, f)
        print(f"{datetime.datetime.now()} - Saved {key} to {filepath} ({len(store)} entries)")
    except Exception as e:
        print(f"{datetime.datetime.now()} - Error saving {key} to file: {e}")


def _load_store(key: str, store: dict):
    """Load an in-memory dict: Supabase → GitHub Gist → local file."""
    if USE_SUPABASE:
        try:
            for row_key in _supabase_read_keys(key):
                result = supabase_client.table('app_data').select('value').eq('key', row_key).execute()
                if result.data:
                    store.clear()
                    store.update(result.data[0]['value'])
                    via = "" if row_key == _supabase_key(key) else f" via shared row '{row_key}'"
                    print(f"{datetime.datetime.now()} - Loaded {key} from Supabase ({len(store)} entries){via}")
                    return
            print(f"{datetime.datetime.now()} - No {key} found in Supabase, starting empty")
            return
        except Exception as e:
            print(f"{datetime.datetime.now()} - Error loading {key} from Supabase: {e}, falling back to Gist/file")

    if USE_GIST:
        try:
            headers = {'Accept': 'application/vnd.github.v3+json'}
            if GITHUB_TOKEN:
                headers['Authorization'] = f'token {GITHUB_TOKEN}'
            resp = requests.get(GIST_API_URL, headers=headers, timeout=15)
            resp.raise_for_status()
            files = resp.json().get('files', {})
            if f'{key}.json' in files:
                store.clear()
                store.update(json.loads(files[f'{key}.json']['content']))
                print(f"{datetime.datetime.now()} - Loaded {key} from Gist ({len(store)} entries)")
            else:
                print(f"{datetime.datetime.now()} - No {key}.json in Gist, starting empty")
            return
        except Exception as e:
            print(f"{datetime.datetime.now()} - Error loading {key} from Gist: {e}, falling back to file")

    try:
        filepath = DATA_DIR / f'{key}.json'
        if filepath.exists():
            with open(filepath, 'r') as f:
                data = json.load(f)
            store.clear()
            store.update(data)
            print(f"{datetime.datetime.now()} - Loaded {key} from {filepath} ({len(store)} entries)")
        else:
            print(f"{datetime.datetime.now()} - No {key} file found, starting empty")
    except Exception as e:
        print(f"{datetime.datetime.now()} - Error loading {key} from file: {e}")


# The scrape runs daily at 15:00 and again on Wednesdays at 19:00, so anything
# older than this means a scheduled run was missed rather than merely not due.
DFS_SALARIES_STALE_AFTER = datetime.timedelta(hours=26)


def save_dfs_salaries_data():
    """Persist the salaries together with when they were scraped.

    Everything else the app keeps is written through; this was the one that was
    not, so every restart emptied it and left a ten-minute hole while the scrape
    refilled it — the endpoint answering 404 with nothing to say why.

    The timestamp travels with the rows because last_dfs_salaries_update is a
    process global: after a restart it would read "Never" while a full set was
    being served, which is the wrong thing to tell anyone.
    """
    scraped_at = last_dfs_salaries_update or datetime.datetime.now()
    _save_store('dfs_salaries', {
        'scraped_at': scraped_at.isoformat(),
        'rows': dfs_salaries_data,
    })


def load_dfs_salaries_data():
    """Restore the salaries, and the age of what was restored."""
    global last_dfs_salaries_update

    stored = {}
    _load_store('dfs_salaries', stored)
    rows = stored.get('rows')
    if not isinstance(rows, dict) or not rows:
        return

    dfs_salaries_data.clear()
    dfs_salaries_data.update(rows)
    # The store was written before these were filled in, and a restart must not
    # reintroduce the gap the kickoff check used to guess at.
    fill_missing_kickoffs(list(dfs_salaries_data.values()))

    scraped_at = stored.get('scraped_at')
    if scraped_at:
        try:
            last_dfs_salaries_update = datetime.datetime.fromisoformat(scraped_at)
        except (TypeError, ValueError):
            # Unreadable timestamp: better to report unknown age than a wrong one.
            last_dfs_salaries_update = None

    weeks = sorted({r.get('week') for r in rows.values() if r.get('week')})
    age = dfs_salaries_age()
    age_note = f"scraped {age} ago" if age is not None else "scrape time unknown"
    stale_note = " — STALE, a scheduled scrape has been missed" if dfs_salaries_are_stale() else ""
    print(f"{datetime.datetime.now()} - Loaded {len(rows)} DFS salary rows for "
          f"weeks {weeks} ({age_note}){stale_note}")


def dfs_salaries_age():
    """How long ago the salaries were scraped, or None if nothing has been."""
    if last_dfs_salaries_update is None:
        return None
    return datetime.datetime.now() - last_dfs_salaries_update


def dfs_salaries_are_stale():
    """True when a scheduled scrape has been missed, or none has ever run.

    Persisting the rows means a failing scrape no longer shows up as an empty
    endpoint, so the age has to be reported instead of inferred from silence.
    """
    if not dfs_salaries_data:
        return False   # nothing to be stale about; the 404 says it plainly
    age = dfs_salaries_age()
    return age is None or age > DFS_SALARIES_STALE_AFTER


def save_points_overrides():
    _save_store('points_overrides', points_overrides)


def load_points_overrides():
    _load_store('points_overrides', points_overrides)


def save_odds_history():
    _save_store('odds_history', odds_api.odds_history)


def load_odds_history():
    _load_store('odds_history', odds_api.odds_history)


def save_props_history():
    # Prune before writing, so the stored row shrinks rather than only the copy
    # in memory. Left unpruned it reached 6,763 snapshots and 4.25 MB, and
    # parsing that at the end of a boot exited the process with code 9.
    odds_api.prune_props_history()
    _save_store('props_history', odds_api.odds_props_history)


def load_props_history():
    """
    Read the prop history and immediately drop what is past the keep window.

    Pruning straight after the parse matters as much as pruning on save: the
    parse is the expensive moment, and holding five weeks of graded snapshots
    for the rest of the process's life is what the memory ceiling could not
    afford.
    """
    _load_store('props_history', odds_api.odds_props_history)
    removed = odds_api.prune_props_history()
    print(f"{datetime.datetime.now()} - Prop history: "
          f"{len(odds_api.odds_props_history)} snapshots kept"
          f"{f', {removed} pruned' if removed else ''}")
    if removed:
        # Write the smaller set back, so the next boot reads the smaller row.
        _save_store('props_history', odds_api.odds_props_history)


# Loaded on first use rather than at boot — see odds_api.ensure_props_history().
odds_api.set_props_history_loader(load_props_history)


def save_odds_cache():
    """Persist the odds we are currently serving, so a restart is not blank."""
    _save_store('odds_cache', odds_api.export_cache())


def load_odds_cache():
    store = {}
    _load_store('odds_cache', store)
    return odds_api.import_cache(store)


def refresh_odds_and_cache():
    """Refresh, and persist the result only if the refresh actually succeeded."""
    odds_api.refresh_odds_data(ODDS_API_KEY, filtered_players)
    if odds_api.odds_last_error is None:
        save_odds_cache()
    else:
        print(f"{datetime.datetime.now()} - Odds refresh failed ({odds_api.odds_last_error}); "
              f"keeping cached data ({len(odds_api.odds_games)} games, {len(odds_api.odds_props)} players)")


# Global variables to track the last update times
last_players_update = None
last_rankings_update = None
last_fantasy_points_update = None
last_dfs_salaries_update = None
# A scrape can fail for reasons that pass on their own — most often the day's
# slate not being published yet — so record each attempt and retry rather than
# leaving the data empty until the next scheduled run.
dfs_last_attempt = None   # when we last tried, successful or not
dfs_last_error = None     # why the most recent attempt failed, if it did
dfs_retry_count = 0       # consecutive failures with a retry already queued

# What each scrape did, newest first.
#
# The three fields above say what is true *now* and nothing about how it got
# there, which is the wrong shape for the question actually being asked — "is
# the scrape healthy?" A single error reads the same whether it is the first in
# a month or the fourth today, and a success that added two players reads the
# same as one that added six hundred. Both of those differences were visible
# only by reading the logs, and the logs are on a host that rotates them.
#
# Capped, because this is kept beside the salaries in the same store and the
# point is a glance at recent history rather than an audit trail.
DFS_RUN_HISTORY = 25
dfs_scrape_runs = []

DFS_RETRY_DELAY_MINUTES = 20
DFS_MAX_RETRIES = 3

# URL to fetch data from
DATA_URL = "https://api.sleeper.app/v1/players/nfl"

# File to read data from when mocking
MOCK_DATA_FILE = "sleeper_data.json"

# Toggle to switch between fetching data from the API or reading from the file
USE_MOCK_DATA = False  # Will be overridden by command-line flag if set

DO_THIS_ONCE = True

# Valid fantasy positions to keep
VALID_FANTASY_POSITIONS = {"QB", "RB", "WR", "TE", "DEF", "K"}

BYE_WEEKS_2024 = {
    "ARI": 11, "ATL": 12, "BAL": 14, "BUF": 12, "CAR": 11, "CHI": 7,
    "CIN": 12, "CLE": 10, "DAL": 7, "DEN": 14, "DET": 5, "GB": 10,
    "HOU": 14, "IND": 14, "JAX": 12, "KC": 6, "LAC": 5, "LAR": 6,
    "LV": 10, "MIA": 6, "MIN": 6, "NE": 14, "NO": 12, "NYG": 11,
    "NYJ": 12, "PHI": 5, "PIT": 9, "SEA": 10, "SF": 9, "TB": 11,
    "TEN": 5, "WAS": 14
}
BYE_WEEKS_2026 = {
    "ARI": 14, "ATL": 11, "BAL": 13, "BUF": 7,  "CAR": 5,  "CHI": 10,
    "CIN": 6,  "CLE": 11, "DAL": 14, "DEN": 10, "DET": 6,  "GB":  11,
    "HOU": 8,  "IND": 13, "JAX": 7,  "KC":  5,  "LAC": 7,  "LAR": 11,
    "LV":  13, "MIA": 6,  "MIN": 6,  "NE":  11, "NO":  8,  "NYG": 8,
    "NYJ": 13, "PHI": 10, "PIT": 9,  "SF":  8,  "SEA": 11, "TB":  10,
    "TEN": 9,  "WAS": 7
}



# Global variable to track the startup time
startup_time = datetime.datetime.now()

# Global dictionary to track request counts per endpoint
request_statistics = {
    "endpoints": {}  # Tracks request counts per endpoint
}


def get_nfl_gameweek(date):
    # Gameweek 1 started on September 7th, 2026 (a Monday, first game Wednesday Sept 9)
    gameweek_1_start = datetime.date(2026, 9, 7)
    days_since_start = (date - gameweek_1_start).days
    # Each gameweek is effectively a 7-day window starting on Tuesdays
    gameweek = (days_since_start // 7) + 1
    return gameweek


def normalize_name(name):
    """
    Normalize player names for better matching between FantasyData and Sleeper.
    
    Args:
        name (str): Player name to normalize
        
    Returns:
        str: Normalized name
    """
    if not name:
        return ""
    
    # Convert to lowercase and remove extra spaces
    normalized = name.lower().strip()
    
    # Remove common suffixes and prefixes
    suffixes_to_remove = ['jr.', 'jr', 'sr.', 'sr', 'iii', 'ii', 'iv', 'v']
    for suffix in suffixes_to_remove:
        if normalized.endswith(' ' + suffix):
            normalized = normalized[:-len(suffix)-1].strip()
    
    # Remove periods and apostrophes
    normalized = normalized.replace('.', '').replace("'", "")
    
    # Handle common name variations
    name_variations = {
        'dj moore': 'd.j. moore',
        'aj brown': 'a.j. brown',
        'tj hockenson': 't.j. hockenson',
        'jk dobbins': 'j.k. dobbins',
        'dk metcalf': 'd.k. metcalf',
        'aj dillon': 'a.j. dillon',
        'cj stroud': 'c.j. stroud',
        'tj watt': 't.j. watt',
        'jj watt': 'j.j. watt',
        'aj green': 'a.j. green',
        'tj yeldon': 't.j. yeldon',
        'cj anderson': 'c.j. anderson',
        'dj chark': 'd.j. chark',
        'kj hamler': 'k.j. hamler',
        'aj terrell': 'a.j. terrell',
        'tj edwards': 't.j. edwards',
        'jj mccarthy': 'j.j. mccarthy',
        'brian thomas jr': 'brian thomas',
        'marvin harrison jr': 'marvin harrison jr',
        'kenneth walker iii': 'kenneth walker',
        'michael penix jr': 'michael penix',
        'marquise brown': 'hollywood brown',
        'chigoziem okonkwo': 'chig okonkwo',
        'gabriel davis': 'gabe davis',
        'calvin austin iii': 'calvin austin',
        'kj osborn': 'k.j. osborn',
        'amon-ra st brown': 'amon-ra st. brown',
        'bam knight': 'zonovan knight',
        'mitchell tinsley': 'mitch tinsley'
    }
    
    return name_variations.get(normalized, normalized)


def find_sleeper_id_by_name(fantasy_data_name, filtered_players):
    """
    Find Sleeper ID by matching FantasyData name to Sleeper player data.
    Searches filtered_players first, then all_players as fallback.
    
    Args:
        fantasy_data_name (str): Name from FantasyData
        filtered_players (dict): Dictionary of Sleeper players
    
    Returns:
        str: Sleeper ID if found, None otherwise
    """
    global all_players
    normalized_fantasy_name = normalize_name(fantasy_data_name)
    
    # Team name to abbreviation mapping for DST
    team_name_to_abbr = {
        'arizona cardinals': 'ARI',
        'atlanta falcons': 'ATL', 
        'baltimore ravens': 'BAL',
        'buffalo bills': 'BUF',
        'carolina panthers': 'CAR',
        'chicago bears': 'CHI',
        'cincinnati bengals': 'CIN',
        'cleveland browns': 'CLE',
        'dallas cowboys': 'DAL',
        'denver broncos': 'DEN',
        'detroit lions': 'DET',
        'green bay packers': 'GB',
        'houston texans': 'HOU',
        'indianapolis colts': 'IND',
        'jacksonville jaguars': 'JAX',
        'kansas city chiefs': 'KC',
        'las vegas raiders': 'LV',
        'los angeles chargers': 'LAC',
        'los angeles rams': 'LAR',
        'miami dolphins': 'MIA',
        'minnesota vikings': 'MIN',
        'new england patriots': 'NE',
        'new orleans saints': 'NO',
        'new york giants': 'NYG',
        'new york jets': 'NYJ',
        'philadelphia eagles': 'PHI',
        'pittsburgh steelers': 'PIT',
        'san francisco 49ers': 'SF',
        'seattle seahawks': 'SEA',
        'tampa bay buccaneers': 'TB',
        'tennessee titans': 'TEN',
        'washington commanders': 'WAS'
    }
    
    # First try exact match
    for sleeper_id, player_data in filtered_players.items():
        sleeper_name = f"{player_data.get('first_name', '')} {player_data.get('last_name', '')}".strip()
        if normalize_name(sleeper_name) == normalized_fantasy_name:
            return sleeper_id
    
    # Try DST team matching
    if normalized_fantasy_name in team_name_to_abbr:
        team_abbr = team_name_to_abbr[normalized_fantasy_name]
        # Look for DST players with matching team abbreviation
        for sleeper_id, player_data in filtered_players.items():
            if (player_data.get('position') == 'DEF' and 
                player_data.get('team') == team_abbr):
                return sleeper_id
    
    # Try partial matches (first name + last name variations)
    fantasy_parts = normalized_fantasy_name.split()
    if len(fantasy_parts) >= 2:
        first_name = fantasy_parts[0]
        last_name = ' '.join(fantasy_parts[1:])
        
        for sleeper_id, player_data in filtered_players.items():
            sleeper_first = normalize_name(player_data.get('first_name', ''))
            sleeper_last = normalize_name(player_data.get('last_name', ''))
            
            # Check if first and last names match
            if sleeper_first == first_name and sleeper_last == last_name:
                return sleeper_id
            
            # Check if last name matches and first name is similar
            if sleeper_last == last_name and first_name in sleeper_first:
                return sleeper_id
    
    # If not found in filtered_players, try all_players as fallback (for edge cases like DT players)
    if all_players:
        # First try exact match in all_players
        for sleeper_id, player_data in all_players.items():
            sleeper_name = f"{player_data.get('first_name', '')} {player_data.get('last_name', '')}".strip()
            if normalize_name(sleeper_name) == normalized_fantasy_name:
                return sleeper_id
        
        # Then try partial matches
        fantasy_parts = normalized_fantasy_name.split()
        if len(fantasy_parts) >= 2:
            first_name = fantasy_parts[0]
            last_name = ' '.join(fantasy_parts[1:])
            
            for sleeper_id, player_data in all_players.items():
                sleeper_first = normalize_name(player_data.get('first_name', ''))
                sleeper_last = normalize_name(player_data.get('last_name', ''))
                
                # Check if first and last names match
                if sleeper_first == first_name and sleeper_last == last_name:
                    return sleeper_id
                
                # Check if last name matches and first name is similar
                if sleeper_last == last_name and first_name in sleeper_first:
                    return sleeper_id
    
    return None


def update_fantasy_points_data():
    """
    Update fantasy points data by scraping FantasyData and matching to Sleeper IDs.
    Stores data with key format: "sleeper_id_week" to support multiple weeks.
    Uses current_nfl_week (from DailyFantasyFuel) if available, otherwise falls back to Sleeper API.
    """
    global fantasy_points_data, last_fantasy_points_update, current_nfl_week
    
    print(f"{datetime.datetime.now()} - Starting fantasy points data update...")
    
    if USE_MOCK_DATA:
        print("Using mock mode - skipping FantasyData scraping")
        last_fantasy_points_update = datetime.datetime.now()
        print(f"Fantasy points skipped in mock mode at {last_fantasy_points_update}")
        return
    
    try:
        # Initialize scraper
        scraper = FantasyDataScraper()
        
        # Determine which week to scrape
        # Prefer current_nfl_week (from DailyFantasyFuel, includes playoffs) over Sleeper API
        if current_nfl_week is not None and current_nfl_week > 0:
            target_week = current_nfl_week
            print(f"Using current_nfl_week {target_week} from DailyFantasyFuel data")
        else:
            # Fall back to Sleeper API if current_nfl_week not yet set
            target_week = scraper.get_current_week()
            print(f"Using week {target_week} from Sleeper API (current_nfl_week not yet available)")
        
        # Scrape all positions for the target week
        all_fantasy_data = scraper.scrape_all_positions(week_from=target_week, week_to=target_week)
        
        # Use target_week as current_week for data storage
        current_week = target_week
        
        # Process each position
        for position, players in all_fantasy_data.items():
            for player in players:
                player_name = player.get('name', '')
                fantasy_points = player.get('fantasy_points', 0)
                week = player.get('week', current_week)
                
                if player_name and fantasy_points is not None:
                    # Find matching Sleeper ID
                    sleeper_id = find_sleeper_id_by_name(player_name, filtered_players)
                    
                    if sleeper_id:
                        # Create key with sleeper_id and week
                        key = f"{sleeper_id}_{week}"
                        fantasy_points_data[key] = {
                            'sleeper_id': sleeper_id,
                            'name': player_name,
                            'fantasy_points': fantasy_points,
                            'position': position,
                            'week': week,
                            'team': player.get('team', None)
                        }
                    else:
                        print(f"No Sleeper ID found for: {player_name} ({position})")
        
        # Update timestamp
        last_fantasy_points_update = datetime.datetime.now()
        print(f"Fantasy points updated at {last_fantasy_points_update}")
        print(f"Total fantasy points entries: {len(fantasy_points_data)}")
        print(f"Current week data: {current_week}")
        
    except Exception as e:
        print(f"Error updating fantasy points data: {e}")


def _schedule_dfs_retry(reason):
    """
    Queue another DFS scrape a little later, up to DFS_MAX_RETRIES times.

    A restart that lands before DailyFantasyFuel publishes the day's slate leaves
    the data empty until the next cron run — four hours on the morning this was
    written. Retrying costs one scrape and usually clears it.
    """
    global dfs_retry_count

    if dfs_retry_count >= DFS_MAX_RETRIES:
        print(f"{datetime.datetime.now()} - DFS salaries failed ({reason}) and "
              f"{DFS_MAX_RETRIES} retries are already spent; leaving it to the next scheduled run.")
        return

    dfs_retry_count += 1
    run_at = datetime.datetime.now() + datetime.timedelta(minutes=DFS_RETRY_DELAY_MINUTES)
    try:
        scheduler.add_job(
            func=_update_dfs_salaries_data,
            trigger=DateTrigger(run_date=run_at),
            id=f"dfs_salaries_retry_{dfs_retry_count}",
            replace_existing=True,
        )
        print(f"{datetime.datetime.now()} - DFS salaries failed ({reason}); "
              f"retry {dfs_retry_count}/{DFS_MAX_RETRIES} queued for {run_at:%H:%M}.")
    except Exception as e:
        print(f"{datetime.datetime.now()} - Could not queue a DFS salaries retry: {e}")


def stored_dff_cookie():
    """
    The cookie a local refresh left for us, or None.

    Read per scrape rather than at boot, which is the whole point of it being
    here: the alternative — the DFF_COOKIE environment variable — can only be
    changed by editing the service's environment, and Koyeb redeploys on that.
    A redeploy re-runs initialisation, which means a player fetch, a DFS
    scrape, an nflverse load and, if the odds cache has gone stale, a refresh
    that spends credits. Paying for odds to replace a cookie is a bad trade.

    refresh_dff_cookie.py writes the row; see its docstring for the shape.

    Returns None on anything unexpected — a missing row, a store that cannot be
    reached, a value of the wrong shape — so that the environment variable
    carries on as before and a broken refresh cannot take the scrape down with
    it.
    """
    try:
        stored = {}
        _load_store('dff_cookie', stored)
        cookie = (stored or {}).get('cookie')
        if isinstance(cookie, str) and cookie.strip():
            return {'cookie': cookie.strip(), 'stored_at': stored.get('stored_at')}
    except Exception as e:
        print(f"{datetime.datetime.now()} - Could not read the stored DFF cookie "
              f"({e}); falling back to DFF_COOKIE.")
    return None


def dff_cookie_status():
    """Where the cookie is coming from, for /admin/dfs-salaries/runs."""
    stored = stored_dff_cookie()
    if stored:
        return {'cookie_source': 'store', 'cookie_stored_at': stored.get('stored_at')}
    if os.environ.get('DFF_COOKIE', '').strip():
        return {'cookie_source': 'env', 'cookie_stored_at': None}
    return {'cookie_source': None, 'cookie_stored_at': None}


def _record_dfs_run(outcome, **fields):
    """
    Note how a scrape went, and keep the last few.

    `outcome` is one of "ok", "gated" or "failed". The three are kept apart
    rather than collapsed into a success flag because they call for different
    actions: nothing, a fresh cookie, and a look at the logs respectively.
    """
    run = {
        'at': datetime.datetime.now().isoformat(timespec='seconds'),
        'outcome': outcome,
        **fields,
    }
    dfs_scrape_runs.insert(0, run)
    del dfs_scrape_runs[DFS_RUN_HISTORY:]
    save_dfs_scrape_runs()
    return run


def save_dfs_scrape_runs():
    _save_store('dfs_scrape_runs', {'runs': dfs_scrape_runs})


def load_dfs_scrape_runs():
    stored = {}
    _load_store('dfs_scrape_runs', stored)
    runs = stored.get('runs')
    if isinstance(runs, list):
        dfs_scrape_runs.clear()
        dfs_scrape_runs.extend(runs[:DFS_RUN_HISTORY])


def update_dfs_salaries_data():
    """
    Update DFS salaries data by fetching from DailyFantasyFuel and matching to Sleeper IDs.
    Uses dynamic slate detection to always get the main slate with the most teams.
    Stores only one entry per player (most recent data).
    Also updates the current_nfl_week global variable based on DailyFantasyFuel data.
    """
    global dfs_salaries_data, last_dfs_salaries_update, all_players, current_nfl_week
    global dfs_last_attempt, dfs_last_error, dfs_retry_count

    dfs_last_attempt = datetime.datetime.now()
    print(f"{datetime.datetime.now()} - Starting DFS salaries data update...")
    
    if USE_MOCK_DATA:
        print("Using mock mode - skipping DFF scraping")
        last_dfs_salaries_update = datetime.datetime.now()
        print(f"DFS salaries skipped in mock mode at {last_dfs_salaries_update}")
        return
    
    try:
        # Initialize DFF scraper, with the freshest cookie we have.
        #
        # The argument is passed only when there is one to pass, so the common
        # call stays the no-argument one it has always been. That is not only
        # tidiness: every stand-in for this class is a zero-argument factory,
        # and handing it a keyword it does not take turns a scrape into a
        # TypeError inside the general handler, which reports as an
        # unexplained failed run.
        stored = stored_dff_cookie()
        scraper = (DFFSalariesScraper(cookie=stored['cookie']) if stored
                   else DFFSalariesScraper())
        
        # Get current date for slate detection
        today = datetime.datetime.now().strftime("%Y-%m-%d")
        print(f"Fetching DFS salaries for date: {today}")
        print(f"all_players count: {len(all_players)}")
        
        # Scrape DFF projections with Sleeper ID matching (use all_players, not filtered_players)
        parsed_salaries = scraper.get_salaries_with_sleeper_ids(all_players, date=today)
        
        if not parsed_salaries:
            # Usually the slate is not published yet rather than anything broken.
            dfs_last_error = f"no slate data available for {today}"
            print(f"No DFS salary data scraped for {today}. Aborting DFS salaries update.")
            _record_dfs_run('failed', error=dfs_last_error, scraped=0,
                            held=len(dfs_salaries_data))
            _schedule_dfs_retry(dfs_last_error)
            return
        
        # Get current week - find the first player with a valid week (> 0), or fetch from Sleeper API
        current_week = 0
        for player in parsed_salaries:
            # `or 0` rather than a default: the slate feed carries week=None,
            # and a default only covers a key that is absent, not one that is
            # present and null. Comparing None to 0 is a TypeError that lands
            # in the general handler and reads as an unexplained failed scrape.
            week = player.get('week') or 0
            if week > 0:
                current_week = week
                break
        
        # If no valid week found in data, fetch from Sleeper API
        if current_week == 0:
            try:
                from fantasydatascraper import FantasyDataScraper
                week_scraper = FantasyDataScraper()
                current_week = week_scraper.get_current_week()
                print(f"No valid week found in scraped data, using current week from Sleeper API: {current_week}")
            except Exception as e:
                print(f"Warning: Could not fetch current week from Sleeper API: {e}")
                current_week = 0
        
        # Update global current_nfl_week variable (from DailyFantasyFuel, includes playoffs)
        if current_week > 0:
            current_nfl_week = current_week
            print(f"Updated current_nfl_week to {current_nfl_week} (from DailyFantasyFuel)")

        # A fallback run's rows carry no fixture at all — the feed has no date,
        # no kickoff and no week — so they get one from our own schedule before
        # anything keys or locks on them.
        # `is True` rather than truthiness: a mocked scraper answers every
        # attribute with a Mock, and a Mock is truthy, so getattr's default
        # never gets a say. A test caught this by failing on a success that
        # claimed to have been a fallback.
        from_feed = getattr(scraper, 'used_feed_fallback', False) is True
        if from_feed:
            # The feed gives no week, so the week came from Sleeper, whose
            # answer swings a day either side of the rollover. Prefer the
            # schedule, which simply says which week the games are in.
            from_schedule = upcoming_nfl_week()
            if from_schedule:
                if from_schedule != current_week:
                    print(f"Slate feed run: filing under week {from_schedule} "
                          f"from the schedule rather than week {current_week}.")
                current_week = from_schedule
                current_nfl_week = current_week
        # Every run, not only a gated one. A page scrape leaves a few rows
        # without a fixture too, and the scraper no longer invents one from the
        # date of the slate page it read them off — that page spans the week, so
        # its date was three days wrong for most of the players on it.
        if current_week:
            timed = fill_times_from_schedule(parsed_salaries, current_week)
            if from_feed:
                print(f"Read {len(parsed_salaries)} players from the slate feed; "
                      f"gave {timed} of them a kickoff from the schedule.")
            elif timed:
                print(f"Gave {timed} scraped row(s) a fixture from the schedule.")
            # A row the schedule cannot place keeps no date, and off the feed it
            # has no week either. File it under the run's week rather than
            # week 0, where the page would not look for it and the next run
            # would delete it as stale. correct_weeks_from_dates() still has
            # the last word wherever there is a date to go on.
            for row in parsed_salaries:
                if not row.get('week'):
                    row['week'] = current_week

        # Clean up old data (keep current week and all future weeks, delete only older weeks)
        keys_to_delete = []
        
        for key in list(dfs_salaries_data.keys()):
            # Extract week from existing entries
            existing_week = dfs_salaries_data[key].get('week') or 0
            # Delete only if week is older than current week
            if existing_week < current_week:
                keys_to_delete.append(key)
        
        for key in keys_to_delete:
            del dfs_salaries_data[key]
        
        if keys_to_delete:
            print(f"Cleaned up {len(keys_to_delete)} old entries, keeping week {current_week} and future weeks")
        
        # Add new data with week in the key (supports multi-week storage)
        # Note: Scheduled updates do NOT update salaries - they only log differences
        salary_differences = []

        # Counted by player rather than by write.
        #
        # A run walks several slates and most players are on more than one of
        # them — a Sunday player is in Thu-Mon, Sun-Mon and Early Only alike —
        # so the rows coming back outnumber the players they describe about
        # two to one. Incrementing per row reported "1914 scraped, 1914
        # updated" for a slate of 925, which reads as either a duplicate
        # problem or a miracle and is neither.
        # Before anything is keyed on it, make each row's week the week its own
        # game date falls in. The two are filled from different sources and can
        # disagree; the key is built from both, so a disagreement stores a
        # duplicate rather than overwriting. See correct_weeks_from_dates().
        realigned = correct_weeks_from_dates(parsed_salaries)
        if realigned:
            print(f"{datetime.datetime.now()} - Corrected the week on {realigned} "
                  f"scraped row(s) to match their game date.")

        keys_before = set(dfs_salaries_data)
        touched = set()

        for player in parsed_salaries:
            # Use sleeper_id + week + game_date as composite key if sleeper_id is numeric, otherwise use name+team+week+game_date
            # Include game_date to differentiate players who play on different days within the same week (e.g., Sat vs Sun)
            sleeper_id = player.get("sleeper_id")
            # `game_date` only. `date` is the day the scrape ran — in the live
            # store it differed from the game date on all 1,298 rows — so
            # falling back to it would have keyed a dateless row by today and
            # minted a fresh duplicate of every player every day the schedule
            # could not place them.
            game_date = player.get('game_date') or ''
            # `or 0`, for the same reason as the detection loop above: a
            # slate feed row carries week=None, and a default does not cover a
            # key that is present and null.
            week = player.get('week') or 0

            if sleeper_id and str(sleeper_id).isdigit():
                if game_date:
                    key = f"{sleeper_id}_W{week}_D{game_date}"
                else:
                    key = f"{sleeper_id}_W{week}"
            else:
                if game_date:
                    key = f"{player['name']}_{player['team']}_W{week}_D{game_date}"
                else:
                    key = f"{player['name']}_{player['team']}_W{week}"
            
            # Check if player already exists
            existing_player = dfs_salaries_data.get(key)
            new_salary = player.get('salary', 0)
            
            # Log salary differences if player exists
            if existing_player:
                existing_salary = existing_player.get('salary', 0)
                if existing_salary != new_salary:
                    salary_differences.append({
                        "name": player.get('name'),
                        "team": player.get('team'),
                        "sleeper_id": player.get('sleeper_id'),
                        "existing_salary": existing_salary,
                        "new_salary": new_salary,
                        "difference": new_salary - existing_salary
                    })
            
            # Add date to the player data
            player_with_date = player.copy()
            player_with_date["date"] = today
            
            # Keep existing salary if player already exists (scheduled updates don't update salaries)
            if existing_player:
                player_with_date["salary"] = existing_player.get('salary', new_salary)

                # A fallback run knows nothing about the rolling averages or
                # the game total, and the row below is written whole — so
                # without this, one gated scrape after a good one on the same
                # slate would replace a player's last-5, last-10 and season
                # figures with nulls and there would be no getting them back
                # until the cookie was fixed.
                #
                # Only the columns the feed does not have. Every other null it
                # carries is an answer: a cleared injury_status means the
                # player is no longer questionable, and keeping the old "Q"
                # over it would be worse than losing an average.
                if from_feed:
                    for field in FEED_BLIND_FIELDS:
                        if (player_with_date.get(field) is None
                                and existing_player.get(field) is not None):
                            player_with_date[field] = existing_player[field]


            touched.add(key)
            dfs_salaries_data[key] = player_with_date

        added_count = len(touched - keys_before)
        updated_count = len(touched & keys_before)

        # Across the whole store, not only what was just scraped: rows restored
        # from disk carry the same gaps, and a team-mate scraped this time can
        # fill a row scraped last time.
        #
        # The schedule first, because it knows every game rather than only the
        # ones DFF has published; then the team-mate copy for anything it could
        # not place — a week we hold no schedule for, most likely, which at
        # boot is every week, since nflverse loads a step after this runs.
        held = list(dfs_salaries_data.values())
        scheduled = fill_kickoffs_from_schedule(held)
        filled = scheduled + fill_missing_kickoffs(held)
        if filled:
            print(f"Filled {filled} missing kickoff times "
                  f"({scheduled} from the schedule, {filled - scheduled} from team-mates)")

        # Log salary differences
        if salary_differences:
            print(f"{datetime.datetime.now()} - Salary differences found (scheduled update - salaries NOT updated):")
            for diff in salary_differences[:20]:  # Log first 20
                print(f"  {diff['name']} ({diff['team']}): ${diff['existing_salary']:,} -> ${diff['new_salary']:,} (diff: ${diff['difference']:+,})")
            if len(salary_differences) > 20:
                print(f"  ... and {len(salary_differences) - 20} more differences")
            print(f"Total salary differences: {len(salary_differences)} (salaries NOT updated in scheduled run)")
        
        last_dfs_salaries_update = datetime.datetime.now()
        dfs_last_error = (
            "DFF served the logged-out preview; the slate came from its data "
            "feed instead, without the last-5, last-10 and season averages. "
            "Replace DFF_COOKIE to get the full columns back."
            if from_feed else None
        )
        dfs_retry_count = 0

        # Count matched players (those with numeric sleeper_id, not player name)
        matched_count = sum(1 for p in dfs_salaries_data.values() if p.get("sleeper_id") and str(p.get("sleeper_id")).isdigit())
        
        print(f"DFS salaries updated at {last_dfs_salaries_update}")
        print(f"Added {added_count} new players, updated {updated_count} existing players (salaries preserved) for week {current_week}")
        print(f"Total DFS salary entries in memory: {len(dfs_salaries_data)}")
        print(f"Matched to Sleeper IDs: {matched_count}")
        print(f"Date: {today}")

        _record_dfs_run(
            # A run off the feed worked, but it worked around something: the
            # page was gated and the rolling averages are missing from what it
            # stored. Calling that "ok" would hide the one thing worth acting
            # on, and calling it "gated" would hide that the slate is current.
            'fallback' if from_feed else 'ok',
            week=current_week,
            # Both, because they answer different questions: how many
            # players the slate has, and how much was read to find them.
            players=len(touched),
            scraped=len(parsed_salaries),
            matched=matched_count,
            added=added_count,
            updated=updated_count,
            kickoffs_filled=filled,
            held=len(dfs_salaries_data),
        )

        # Anything already stored whose week disagrees with its own game date
        # goes now, so one good scrape repairs what a gated one left behind
        # rather than the two sitting side by side for ever.
        drop_misdated_salaries()
        drop_duplicate_player_weeks()

        # Written through so a restart serves these immediately instead of
        # answering 404 for the ten minutes a fresh scrape takes.
        save_dfs_salaries_data()
        
    except DFFAccountGate as e:
        # Keep what we hold and say plainly what is wrong. No retry: the page
        # will answer exactly the same way in twenty minutes, because what is
        # missing is a cookie rather than a moment of bad luck, and a retry
        # loop would bury the one message that says so.
        dfs_last_error = str(e)
        print(f"DFS salaries not updated — {e}")
        print(f"Keeping the {len(dfs_salaries_data)} rows already held; "
              f"they are stale but whole.")
        _record_dfs_run('gated', error=dfs_last_error, held=len(dfs_salaries_data))

    except Exception as e:
        dfs_last_error = str(e)
        print(f"Error updating DFS salaries data: {e}")
        _record_dfs_run('failed', error=dfs_last_error, held=len(dfs_salaries_data))
        _schedule_dfs_retry(dfs_last_error)


def get_fantasy_points_for_player(sleeper_id, week=None):
    """
    Get fantasy points data for a specific player and week.
    
    Args:
        sleeper_id (str): Sleeper player ID
        week (int, optional): Week number. If None, returns all weeks for the player.
        
    Returns:
        dict or list: Fantasy points data for the player
    """
    if week is not None:
        # Get specific week data
        key = f"{sleeper_id}_{week}"
        return fantasy_points_data.get(key, None)
    else:
        # Get all weeks for the player
        player_data = []
        for key, data in fantasy_points_data.items():
            if data.get('sleeper_id') == sleeper_id:
                player_data.append(data)
        return player_data


def get_fantasy_points_by_week(week):
    """
    Get all fantasy points data for a specific week.
    
    Args:
        week (int): Week number
        
    Returns:
        dict: Fantasy points data for the week, keyed by sleeper_id
    """
    week_data = {}
    for key, data in fantasy_points_data.items():
        if data.get('week') == week:
            sleeper_id = data.get('sleeper_id')
            if sleeper_id:
                week_data[sleeper_id] = data
    return week_data


def fetch_data():
    if USE_MOCK_DATA:
        # Read data from the file
        if os.path.exists(MOCK_DATA_FILE):
            with open(MOCK_DATA_FILE, 'r') as file:
                return json.load(file)
        else:
            print(f"Mock data file {MOCK_DATA_FILE} not found.")
            return {}
    else:
        # Stream the parse. response.json() would hold the 14 MB body as bytes, then
        # again as a decoded string, then as the dict — three copies of the largest
        # payload this service handles, on a box with 512 MB.
        with requests.get(DATA_URL, stream=True, timeout=60) as response:
            print(str(datetime.datetime.now()) + " Fetched Data - response code: ", response.status_code)
            response.raise_for_status()  # Raises an exception for HTTP errors
            response.raw.decode_content = True
            return json.load(response.raw)


# What the host will kill this process for exceeding. Koyeb's free tier gives
# 512 MB; override it if that ever changes, so /statistics keeps reporting the
# headroom against the real ceiling rather than a remembered one.
MEMORY_LIMIT_MB = int(os.environ.get("MEMORY_LIMIT_MB", "512"))


# glibc's M_ARENA_MAX. Negative, as all the mallopt parameters are.
M_ARENA_MAX = -8


def limit_malloc_arenas(arenas=2):
    """
    Stop glibc opening a fresh heap for every thread that contends for one.

    The default ceiling is eight arenas per core, and each is a separate pool
    that malloc_trim can only return the free tail of — so the same freed bytes
    that release_free_memory() exists to hand back get stranded across however
    many arenas the request threads happened to spread over. On a 512 MB
    instance that headroom is the whole budget.

    Called at import, while this is still a single-threaded process: arenas are
    created lazily on contention, so the limit applies to every one that
    matters. MALLOC_ARENA_MAX in the environment does the same thing earlier and
    wins if it is set; this is here so the instance does not depend on somebody
    remembering to set it.

    glibc-only, and a no-op anywhere else — including the macOS dev machines,
    where malloc has no arenas to cap.
    """
    if os.environ.get("MALLOC_ARENA_MAX"):
        return None
    try:
        import ctypes, ctypes.util
        libc_name = ctypes.util.find_library("c")
        if not libc_name:
            return None
        libc = ctypes.CDLL(libc_name)
        if not hasattr(libc, "mallopt"):
            return None
        return libc.mallopt(M_ARENA_MAX, arenas) == 1
    except Exception as e:
        print(f"{datetime.datetime.now()} - could not cap malloc arenas ({e}); "
              "freed memory may stay spread across them")
        return None


limit_malloc_arenas()


def process_rss_mb():
    """
    This process's resident size in MB, or None where it cannot be read.

    From /proc/self/statm rather than psutil, which is not installed: the second
    field is the resident set in pages. Linux-only, so None on the macOS dev
    machines — which is the right answer there, since RSS on glibc is the number
    that matters and that is not what a Mac reports.

    Nothing measured this before, which is why a climb to 490 MB was only ever
    visible as a death.
    """
    try:
        with open("/proc/self/statm") as statm:
            pages = int(statm.read().split()[1])
        return round(pages * os.sysconf("SC_PAGE_SIZE") / (1024 * 1024), 1)
    except Exception:
        return None


def release_free_memory():
    """
    Hand freed heap back to the operating system.

    Loading players and nflverse costs ~240 MB between them but retains under
    30 MB; the rest is transient DataFrames and parsed JSON that Python has freed
    and glibc is still holding. RSS therefore only ever climbs, and on a 512 MB
    instance it climbs into the OOM killer. gc.collect() does not help — the
    objects are already collected — but malloc_trim releases the arenas.

    glibc-only, which is Linux, which is where this runs. Anywhere else (macOS
    dev machines) the lookup fails and this is a no-op beyond the collect.
    """
    before = process_rss_mb()
    gc.collect()
    try:
        import ctypes, ctypes.util
        libc_name = ctypes.util.find_library("c")
        if not libc_name:
            return
        libc = ctypes.CDLL(libc_name)
        if hasattr(libc, "malloc_trim"):
            libc.malloc_trim(0)
    except Exception as e:
        print(f"{datetime.datetime.now()} - malloc_trim unavailable ({e}); "
              "freed memory stays with the process")
    finally:
        after = process_rss_mb()
        if before is not None and after is not None:
            print(f"{datetime.datetime.now()} - RSS {before} MB -> {after} MB "
                  f"after trim")


def _release_after(func):
    """
    The same job, with the heap handed back when it finishes.

    Every scheduled job registered through this one peaks far above what it
    keeps — a DFS scrape borrows tens of MB to store a few, a players refresh
    hundreds — and what Python frees, glibc holds. Without this each run
    ratchets RSS up for the life of the process, which is how a 512 MB instance
    reached 490 and was killed.

    In a finally, because a job that failed half way through has still allocated
    everything it got to. The name is kept so the schedule reads as the job it
    registers, in the logs and in the staggering test.
    """
    @functools.wraps(func)
    def with_release(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        finally:
            release_free_memory()

    return with_release


def fetch_and_filter_data():
    global all_players, filtered_players, scraped_ranks, teams_data, last_players_update

    data = fetch_data()

    # all_players exists only so name matching can fall back to players outside the
    # fantasy-relevant set. It is consulted for four fields; keeping all 53 costs
    # ~29 MB for nothing. filtered_players below builds its own dicts rather than
    # referencing these, so narrowing here is safe.
    #
    # Drain the payload as it is consumed rather than iterating and discarding it
    # afterwards. Each player's full record is freed as soon as it has been read,
    # so the fat original and the slim copy never both exist in full — which is
    # what peak memory, and therefore the OOM killer, actually responds to.
    all_players = {}
    filtered_players.clear()
    teams_data.clear()

    while data:
        player_id, player_data = data.popitem()
        all_players[player_id] = {
            "first_name": player_data.get("first_name"),
            "last_name": player_data.get("last_name"),
            "team": player_data.get("team"),
            "position": player_data.get("position"),
        }
        on_bye = False
        fantasy_positions = player_data.get("fantasy_positions")

        if player_data.get("team") is not None:
            try:
                # Compare the player's team bye to today's gameweek
                if (BYE_WEEKS_2026[player_data.get("team")]
                        == get_nfl_gameweek(datetime.date.today())):
                    on_bye = True
            except:
                print(f"Team not found in BYE_WEEKS_2026: {player_data.get('team')}")

        if fantasy_positions is None:
            fantasy_positions = []

        # Check if the player is active and has a valid fantasy position.
        # Exclude Inactive players with no injury/bye, unless active=True
        # (active=True = current league players e.g. rookies; active=False = retired).
        is_inactive_no_injury = (
            player_data.get("status") == "Inactive"
            and (player_data.get("injury_status") is None or on_bye)
        )
        if_active_allow = player_data.get("active") is True
        if not (is_inactive_no_injury and not if_active_allow) \
                and any(pos in VALID_FANTASY_POSITIONS for pos in fantasy_positions):

            filtered_players[player_id] = {
                "status": player_data.get("status"),
                "first_name": player_data.get("first_name"),
                "last_name": player_data.get("last_name"),
                "age": player_data.get("age"),
                "position": player_data.get("position"),
                "team": player_data.get("team"),
                "competitions": player_data.get("competitions"),
                "sportradar_id": player_data.get("sportradar_id"),
                "oddsjam_id": player_data.get("oddsjam_id"),
                "swish_id": player_data.get("swish_id"),
                "espn_id": player_data.get("espn_id"),
                "fantasy_data_id": player_data.get("fantasy_data_id"),
                "yahoo_id": player_data.get("yahoo_id"),
                "rotowire_id": player_data.get("rotowire_id"),
                "injury_status": player_data.get("injury_status")
                if player_data.get("injury_status") is not None
                else ("Bye" if on_bye else None)
            }

            # Collect data by team for the /teams endpoint
            team_abbr = player_data.get("team")
            if team_abbr:
                if team_abbr not in teams_data:
                    teams_data[team_abbr] = []
                if player_data.get("injury_status"):
                    teams_data[team_abbr].append({
                        "first_name": player_data.get("first_name"),
                        "last_name": player_data.get("last_name"),
                        "injury_status": player_data.get("injury_status")
                    })

    # The payload has been drained by the loop above; hand the heap it used back
    # before pulling down two more Sleeper payloads.
    release_free_memory()

    # Fetch projections and update filtered_players
    projections = get_player_projections()
    for projection in projections:
        player_id = projection.get("player_id")
        if player_id in filtered_players:
            stats = projection.get("stats", {})
            filtered_players[player_id].update({
                "adp_2qb": stats.get("adp_2qb", None),
                "adp_dynasty_2qb": stats.get("adp_dynasty_2qb", None),
                "adp_half_ppr": stats.get("adp_half_ppr", None),
                "adp_ppr": stats.get("adp_ppr", None)
            })

    # Calculate ADP ranks within each position
    calculate_adp_ranks()

    # Fetch stats and update filtered_players
    stats = get_player_stats()
    for stat in stats:
        player_id = stat.get("player_id")
        if player_id in filtered_players:
            player_stats = stat.get("stats", {})
            filtered_players[player_id].update({
                "pos_rank_std": player_stats.get("pos_rank_std", None),
                "gp": player_stats.get("gp", None),
                "rank_half_ppr": player_stats.get("rank_half_ppr", None),
                "pos_rank_half_ppr": player_stats.get("pos_rank_half_ppr", None),
                "pos_rank_ppr": player_stats.get("pos_rank_ppr", None),
                "rank_ppr": player_stats.get("rank_ppr", None),
                "pts_half_ppr": player_stats.get("pts_half_ppr", None),
                "pts_ppr": player_stats.get("pts_ppr", None)
            })

    # Update the last players update timestamp
    last_players_update = datetime.datetime.now()
    print(f"Players updated at {last_players_update}")

    if scraped_ranks:
        print(f"{datetime.datetime.now()} - Updated filtered_players with old scraped data.")
        update_players_with_old_data()


def calculate_adp_ranks():
    """
    Calculate ADP ranks for each player within their position.
    """
    # Group players by position
    positions = {"QB": [], "RB": [], "WR": [], "TE": []}
    for player_id, player_data in filtered_players.items():
        position = player_data.get("position")
        if position in positions:
            positions[position].append((player_id, player_data))

    # ADP types to calculate ranks for
    adp_types = ["adp_2qb", "adp_dynasty_2qb", "adp_half_ppr", "adp_ppr"]

    # Calculate ranks for each position and ADP type
    for position, players in positions.items():
        for adp_type in adp_types:
            # Sort players by the current ADP type (ignoring None values)
            sorted_players = sorted(
                [p for p in players if p[1].get(adp_type) is not None],
                key=lambda x: x[1][adp_type]
            )

            # Assign ranks
            for rank, (player_id, _) in enumerate(sorted_players, start=1):
                if player_id in filtered_players:
                    filtered_players[player_id][f"{adp_type}_rank"] = rank


def update_players_with_old_data():
    """Update filtered_players with pre-scraped data stored in scraped_ranks."""
    global filtered_players, scraped_ranks

    print(f"{datetime.datetime.now()} - Updating filtered_players with old scraped data...")

    for sleeper_id, player in scraped_ranks.items():
        if sleeper_id in filtered_players:
            existing_player = filtered_players[sleeper_id]

            filtered_players[sleeper_id].update({
                "KTC Position Rank": player["Position Rank"],
                "KTC Value": player["SFValue"] if player["SFValue"] != 0 else player["Value"],
                "KTC Delta": player["KTC Delta"],
                "FC Position Rank": player["FantasyCalc SF Position Rank"],
                "FC Value": player["FantasyCalc SF Value"],
                "FC Delta": player["FC Delta"],
            })
        else:
            print(f"No match found for Sleeper ID: {sleeper_id}")

    print(f"{datetime.datetime.now()} - Finished updating filtered_players with old data.")


def update_filtered_players_with_scraped_data():
    global filtered_players, scraped_ranks, last_rankings_update, picks_data

    print(f"{datetime.datetime.now()} - Starting data scraping and updating filtered_players...")

    if USE_MOCK_DATA:
        print("Using mock mode - skipping KTC and FantasyCalc scraping")
        # In mock mode, just use empty rankings
        adjusted_players = []
    else:
        print("Scraping data from KTC and FantasyCalc...")
        tep_level = 1  # TEP adjustment level (0=none, 1=standard, 2=high, 3=very high)
        ktc_players = scrape_ktc()
        ktc_players = scrape_fantasy_calc(ktc_players)
        adjusted_players = tep_adjust(ktc_players, tep_level)

    # Save scraped ranks as a dictionary with sleeper_id as the key
    scraped_ranks = {player["Sleeper ID"]: player for player in adjusted_players if "Sleeper ID" in player and player["Sleeper ID"] is not None}
    
    # Save picks data as a dictionary with pick_id as the key
    picks_data = {player["Pick ID"]: player for player in adjusted_players if "Pick ID" in player and player.get("Is Future Pick", False)}

    # Update filtered_players with the provided or scraped data
    for sleeper_id, player in scraped_ranks.items():
        if sleeper_id in filtered_players:
            existing_player = filtered_players[sleeper_id]

            if "KTC Delta" not in existing_player:
                ktc_delta = 0
            else:
                ktc_delta = player.get("SFValue", 0) - existing_player.get("KTC Value", 0)
            if "FC Delta" not in existing_player:
                fc_delta = 0
            else:
                fc_delta = player.get("FantasyCalc SF Value", 0) - existing_player.get("FC Value", 0)

            updated_data = {
                "KTC Position Rank": player.get("Position Rank", 0),
                "KTC Value": player.get("SFValue", 0) if player.get("SFValue", 0) != 0 else player.get("Value", 0),
                "KTC Delta": ktc_delta,
                "FC Position Rank": player.get("FantasyCalc SF Position Rank", 0),
                "FC Value": player.get("FantasyCalc SF Value", 0),
                "FC Delta": fc_delta,
            }

            # Update filtered_players
            filtered_players[sleeper_id].update(updated_data)

            # Update scraped_ranks
            scraped_ranks[sleeper_id].update(updated_data)
        else:
            print(f"No match found for Sleeper ID: {sleeper_id}")

    # Update the last rankings update timestamp
    last_rankings_update = datetime.datetime.now()
    print(f"Rankings updated at {last_rankings_update}")

    print(f"{datetime.datetime.now()} - Finished updating filtered_players.")


# Schedule the data fetch task.
#
# One worker, deliberately. The default is ten, so ten of the jobs below could
# be resident at once and nothing but the choice of cron hours stood between
# this process and the OOM killer — a staggering that the DFS retry's
# now-plus-20-minutes trigger and the winter clock change can both walk past.
# With a single worker a late job waits for the running one instead of
# allocating beside it, which is what the hours below were trying to express.
#
# Queueing is only safe with the grace time raised: it defaults to one second,
# so a job held behind a long players refresh would be dropped as a misfire and
# never run. An hour covers the longest job here several times over, and
# coalescing means a job whose slot passed twice still runs once.
scheduler = BackgroundScheduler(
    executors={"default": ThreadPoolExecutor(1)},
    job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 3600},
)

# The jobs that peak far above what they keep, each registered through
# _release_after so the heap goes back to the OS when the run finishes.
_fetch_and_filter_data = _release_after(fetch_and_filter_data)
_update_filtered_players_with_scraped_data = _release_after(update_filtered_players_with_scraped_data)
_update_fantasy_points_data = _release_after(update_fantasy_points_data)
_update_dfs_salaries_data = _release_after(update_dfs_salaries_data)

# Refresh the Sleeper player list every four hours on fixed hours, rather than on an
# interval counted from startup. It is the second-largest allocation in the process,
# and an interval can land in the same hour as the nflverse refresh or the fantasy
# points scrape; these hours sit clear of every heavy slot below.
scheduler.add_job(
    func=_fetch_and_filter_data,
    trigger=CronTrigger(hour="1,5,9,13,17,21", minute=0)
)

# On game days, refresh hourly through the afternoon and evening so injury news lands
# before kickoff. The hours skip those the job above already covers (13, 17, 21) —
# two jobs for the same function would otherwise load the player list twice at once —
# as well as the 15:00 DFS salaries scrape and Sunday's 23:00 fantasy points run.
scheduler.add_job(
    func=_fetch_and_filter_data,
    trigger=CronTrigger(day_of_week="thu,sun,mon", hour="12,14,16,18,19,20,22", minute=0)
)

# Schedule the new job to run every Wednesday at 08:00
scheduler.add_job(
    func=_update_filtered_players_with_scraped_data,
    trigger=CronTrigger(day_of_week="wed", hour=8, minute=0)
)

# Scrape fantasy points once after each game window: Sunday afternoon's games (Sun
# 23:00), Sunday night's (Mon), Monday night's (Tue) and Thursday night's (Fri). None
# shares an hour with an nflverse refresh, and all finish before the Wednesday
# multiweek scoring reads them as its fallback.
scheduler.add_job(
    func=_update_fantasy_points_data,
    trigger=CronTrigger(day_of_week="mon,tue,fri", hour=8, minute=0)
)
scheduler.add_job(
    func=_update_fantasy_points_data,
    trigger=CronTrigger(day_of_week="sun", hour=23, minute=0)
)

# Schedule DFS salaries update daily at 14:00 CET
scheduler.add_job(
    func=_update_dfs_salaries_data,
    trigger=CronTrigger(hour=15, minute=0)
)

# Schedule DFS salaries update on Wednesdays at 19:00 CET
scheduler.add_job(
    func=_update_dfs_salaries_data,
    trigger=CronTrigger(day_of_week="wed", hour=19, minute=0)
)

# Schedule odds refresh: Thursday (props open) + Sunday (morning of the slate).
# The spec lives in odds_api so /odds/status can report next/overdue from the
# same source the scheduler fires on.
@_release_after
def _refresh_odds():
    if ODDS_FETCH_DISABLED:
        print(f"{datetime.datetime.now()} - Skipping scheduled odds refresh: ODDS_FETCH_DISABLED is set")
        return
    run, why = odds_api.should_run_scheduled_refresh()
    if not run:
        print(f"{datetime.datetime.now()} - Skipping scheduled odds refresh: {why}")
        return
    print(f"{datetime.datetime.now()} - Scheduled odds refresh: {why}")
    refresh_odds_and_cache()

scheduler.add_job(
    func=_refresh_odds,
    trigger=CronTrigger(day_of_week=",".join(odds_api.REFRESH_CRON_DAYS),
                        hour=odds_api.REFRESH_HOUR_LOCAL, minute=0,
                        timezone=odds_api.REFRESH_TIMEZONE)
)

# Snapshot odds before each game window (Thu/Sat/Sun/Mon 12:00 UTC, after the
# refresh on the two days that have one). Saturday is in the list because the
# late-season Saturday fixtures kick off at ~21:00 UTC: without it their lines
# would first be frozen by Sunday's snapshot, hours after the game started, and
# a line recorded after kickoff is not one anybody could have bet. Sunday and
# Monday carry no refresh of their own and snapshot what Saturday fetched.
#
# Costs nothing — it reads the data already in memory.
@_release_after
def _snapshot_odds():
    from routes_odds import _ou_eval
    added = odds_api.snapshot_current_games(_ou_eval)
    if added:
        save_odds_history()
        print(f"{datetime.datetime.now()} - Snapshotted {added} new games into odds_history")

    # Freeze prop lines + our projections so the calls can be graded after kickoff
    p_added, p_updated = odds_api.snapshot_current_props()
    if p_added or p_updated:
        save_props_history()
        print(f"{datetime.datetime.now()} - Snapshotted props: {p_added} new, {p_updated} updated "
              f"({len(odds_api.odds_props_history)} total)")

scheduler.add_job(
    func=_snapshot_odds,
    trigger=CronTrigger(day_of_week="thu,sat,sun,mon", hour=12, minute=0)
)

def dfs_points_override(sleeper_id, week):
    """
    An organiser-set figure for this player in this week, or None.

    Deliberately tests for None rather than truthiness: an override of 0.0 is a
    statement that the player scored nothing, not an absence of one.
    """
    entry = points_overrides.get(f"{sleeper_id}_{week}")
    if not entry:
        return None
    points = entry.get('points')
    return float(points) if points is not None else None


def fetch_sleeper_matchup_points(week, league_ids=None):
    """
    Fetch matchup points from Sleeper API for given leagues and week.
    Returns a mapping of Sleeper ID -> points for that week.
    """
    if league_ids is None:
        league_ids = DFS_SCORING_LEAGUE_IDS

    players_points = {}

    for league_id in league_ids:
        try:
            url = f"https://api.sleeper.app/v1/league/{league_id}/matchups/{week}"
            response = requests.get(url, timeout=10)
            response.raise_for_status()
            matchups = response.json()

            league_player_count = 0
            for matchup in matchups:
                matchup_players_points = matchup.get('players_points', {})
                league_player_count += len(matchup_players_points)
                for sleeper_id, points in matchup_players_points.items():
                    players_points[sleeper_id] = float(points) if points is not None else 0.0

            print(f"{datetime.datetime.now()} - Fetched matchup data for league {league_id}, week {week}: {league_player_count} player entries")
        except Exception as e:
            print(f"{datetime.datetime.now()} - Error fetching matchup data for league {league_id}, week {week}: {e}")

    print(f"{datetime.datetime.now()} - Combined matchup points: {len(players_points)} unique players")
    return players_points


def calculate_dfs_points_from_lineup(lineup_data, week, players_points=None):
    """
    Calculate total DFS points from a lineup data string for a given week.
    
    Args:
        lineup_data: String in format "week|base64_encoded_string" or just base64 string
        week: Week number to calculate points for
        players_points: Optional dict mapping Sleeper ID -> points. If provided, uses this instead of fantasy_points_data.

    Returns:
        float: Total points for the lineup, or 0.0 if calculation fails
    """
    import base64
    
    global fantasy_points_data
    
    try:
        # Extract base64 data (handle format "week|base64_data" or just base64_data)
        if '|' in lineup_data:
            parts = lineup_data.split('|', 1)
            base64_data = parts[1] if len(parts) > 1 else parts[0]
        else:
            base64_data = lineup_data
        
        # Decode base64
        original_base64_data = base64_data
        missing_padding = len(base64_data) % 4
        if missing_padding:
            base64_data += '=' * (4 - missing_padding)
        
        decoded_string = None
        try:
            decoded_bytes = base64.b64decode(base64_data)
            decoded_string = decoded_bytes.decode('utf-8')
        except Exception:
            try:
                decoded_bytes = base64.urlsafe_b64decode(base64_data)
                decoded_string = decoded_bytes.decode('utf-8')
            except Exception:
                # Try LZString decompression
                try:
                    try:
                        import lzstring
                        lzs = lzstring.LZString()
                        decoded_string = lzs.decompressFromBase64(original_base64_data)
                    except ImportError:
                        from lz_string import LZString
                        lzs = LZString()
                        decoded_string = lzs.decompressFromBase64(original_base64_data)
                    except Exception:
                        # Try URL-safe conversion for LZString
                        if '-' in original_base64_data or '_' in original_base64_data:
                            standard_base64 = original_base64_data.replace('-', '+').replace('_', '/')
                            missing_padding = len(standard_base64) % 4
                            if missing_padding:
                                standard_base64 += '=' * (4 - missing_padding)
                            try:
                                import lzstring
                                lzs = lzstring.LZString()
                                decoded_string = lzs.decompressFromBase64(standard_base64)
                            except ImportError:
                                from lz_string import LZString
                                lzs = LZString()
                                decoded_string = lzs.decompressFromBase64(standard_base64)
                except Exception:
                    # Try zlib as last resort
                    try:
                        import zlib
                        decompressed = zlib.decompress(decoded_bytes)
                        decoded_string = decompressed.decode('utf-8')
                    except Exception:
                        pass
        
        if not decoded_string:
            print(f"{datetime.datetime.now()} - Warning: Could not decode lineup data for points calculation")
            return 0.0
        
        # Extract player list (handle username prefix)
        if ':' in decoded_string:
            first_colon_idx = decoded_string.index(':')
            before_colon = decoded_string[:first_colon_idx].strip()
            if before_colon.isalpha() and len(before_colon) > 0:
                player_list = decoded_string[first_colon_idx + 1:]
            else:
                player_list = decoded_string
        else:
            player_list = decoded_string
        
        # Extract Sleeper IDs
        sleeper_ids = []
        player_pairs = player_list.split(',')
        for pair in player_pairs:
            pair = pair.strip()
            sleeper_id = None

            if '-' in pair:
                parts = pair.split('-', 1)
                potential_id = parts[0].strip()
                if ':' in potential_id:
                    sleeper_id = potential_id.split(':')[-1].strip()
                else:
                    sleeper_id = potential_id
            elif ':' in pair:
                parts = pair.split(':', 1)
                sleeper_id = parts[0].strip()
            
            if sleeper_id and sleeper_id.isdigit():
                sleeper_ids.append(sleeper_id)
            elif sleeper_id and sleeper_id.upper() in NFL_TEAM_CODES:
                # DST slot: Sleeper keys defenses by team code, not a numeric id
                sleeper_ids.append(sleeper_id.upper())

        if not sleeper_ids:
            print(f"{datetime.datetime.now()} - Warning: No valid Sleeper IDs found in lineup data")
            return 0.0
        
        def get_player_name(sleeper_id):
            global filtered_players, all_players
            player_data = filtered_players.get(sleeper_id)
            if player_data:
                return f"{player_data.get('first_name', '')} {player_data.get('last_name', '')}".strip()
            player_data = all_players.get(sleeper_id)
            if player_data:
                return f"{player_data.get('first_name', '')} {player_data.get('last_name', '')}".strip()
            return "Unknown"

        def points_from_fantasy_data(sleeper_id):
            """Weekly fantasy_points_data lookup. Returns None when we have no figure."""
            player_points_data = fantasy_points_data.get(f"{sleeper_id}_{week}")
            if not player_points_data:
                return None
            points = player_points_data.get('fantasy_points', 0.0)
            return float(points) if points else None

        total_points = 0.0
        player_details = []

        # Sleeper matchup data only covers players rostered in the scoring leagues,
        # so fall back per player rather than scoring a missing player as 0.
        for sleeper_id in sleeper_ids:
            points = None
            source = None

            # An organiser's correction outranks both sources below it.
            override = dfs_points_override(sleeper_id, week)
            if override is not None:
                points = override
                source = 'override'

            if points is None and players_points is not None and sleeper_id in players_points:
                points = float(players_points[sleeper_id])
                source = 'sleeper'

            if points is None:
                points = points_from_fantasy_data(sleeper_id)
                if points is not None:
                    source = 'fantasy_points_data'

            found = points is not None
            points = points if found else 0.0
            total_points += points
            player_details.append({'sleeper_id': sleeper_id, 'name': get_player_name(sleeper_id),
                                   'points': points, 'found': found, 'source': source})

        print(f"{datetime.datetime.now()} - Lineup calculation breakdown:")
        print(f"Decoded data: {decoded_string}")
        print(f"  Total Sleeper IDs found: {len(sleeper_ids)}")
        for detail in player_details:
            status = "✓" if detail['found'] else "✗"
            via = f" (via {detail['source']})" if detail['source'] else ""
            print(f"  {status} Sleeper ID {detail['sleeper_id']} Name: {detail['name']}: {detail['points']} points{via}")
        print(f"  Total points: {total_points}")
        
        return total_points
        
    except Exception as e:
        print(f"{datetime.datetime.now()} - Error calculating DFS points from lineup: {e}")
        import traceback
        traceback.print_exc()
        return 0.0


def clear_tinyurl_data(delete_finished=True):
    """
    Roll TinyURL entries over to the current week.

    Multiweek tournaments whose week has finished are scored, have their lineups
    cleared, and advance a week. With delete_finished — the default, and the Thursday
    job — finished single-week entries, tournaments past their grace week and entries
    with no week are removed as well. Without it, the Wednesday scoring pass deletes
    nothing, so results pages stay up until Thursday.

    Running both is safe: once a tournament has advanced, its week is no longer older
    than the current one, so a second pass does not score it again.
    """
    global tinyurl_data
    
    try:
        # Sleeper's own week, not get_current_week(). That one deliberately reports the
        # previous week Tuesday to Thursday so result pages keep showing the week just
        # played; here it would make the week that has just finished look current, and
        # leave it unscored until the following week.
        scraper = FantasyDataScraper()
        current_week = scraper.get_league_week()
        
        # Ensure current_week is an integer
        if current_week is None:
            print(f"{datetime.datetime.now()} - Error: Could not determine current week. Skipping cleanup.")
            return
        
        current_week = int(current_week)
        
        # Keep current week and all future weeks, delete only weeks older than current
        entries_to_delete = []
        entries_to_keep = []
        
        # First pass: Identify entries to delete and calculate points for multiweek_dfs entries
        for name, entry in tinyurl_data.items():
            entry_week = entry.get('week')
            entry_name = entry.get('name', name)
            entry_type = entry.get('type', 'single')  # Default to 'single' for backward compatibility
            
            # Log the raw entry_week value for debugging
            print(f"{datetime.datetime.now()} - Processing entry '{entry_name}': raw week value = {entry_week} (type: {type(entry_week).__name__}), entry_type: {entry_type}")
            
            # Convert entry_week to int if it's not None
            if entry_week is not None:
                try:
                    entry_week = int(entry_week)
                    print(f"{datetime.datetime.now()} - Entry '{entry_name}': converted week to int: {entry_week}")
                except (ValueError, TypeError) as e:
                    print(f"{datetime.datetime.now()} - Warning: Entry '{entry_name}' has invalid week value: {entry_week} (type: {type(entry_week).__name__}). Error: {e}. Treating as None.")
                    entry_week = None
            
            # Keep entries where entry_week >= current_week (current week and all future weeks)
            # Delete entries where entry_week < current_week (older weeks) or entry_week is None
            if entry_week is None:
                if delete_finished:
                    print(f"{datetime.datetime.now()} - Marking entry '{entry_name}' for deletion (no week field)")
                    entries_to_delete.append(name)
            elif entry_week < current_week:
                print(f"{datetime.datetime.now()} - Processing entry '{entry_name}' (week {entry_week}) - older than current week {current_week}")
                
                # For multiweek_dfs entries, calculate points and clear lineup data, but KEEP the entry
                if entry_type == 'multiweek_dfs':
                    start_week = entry.get('start_week', entry_week)
                    end_week = multiweek_end_week(entry)

                    if end_week is not None and entry_week > end_week:
                        if delete_finished:
                            print(f"{datetime.datetime.now()} - Tournament '{entry_name}' grace week passed (end_week={end_week}), marking for deletion")
                            entries_to_delete.append(name)
                    else:
                        print(f"{datetime.datetime.now()} - Calculating points for multiweek_dfs entry '{entry_name}' (week {entry_week}) and clearing lineup data")

                        if 'standings' not in entry:
                            entry['standings'] = {}

                        user_submissions = entry.get('user_submissions', {})
                        current_time = datetime.datetime.now().isoformat()

                        players_points = None
                        try:
                            players_points = fetch_sleeper_matchup_points(entry_week)
                        except Exception as e:
                            print(f"{datetime.datetime.now()} - Error fetching Sleeper matchup data for week {entry_week}: {e}, falling back to fantasy_points_data")

                        for normalized_username, user_data in user_submissions.items():
                            username = user_data.get('username', normalized_username)
                            lineup_data = user_data.get('data')

                            if lineup_data:
                                print(f"{datetime.datetime.now()} - Calculating points for '{username}' in week {entry_week}...")
                                week_points = calculate_dfs_points_from_lineup(lineup_data, entry_week, players_points)
                                print(f"{datetime.datetime.now()} - ✓ '{username}' total: {week_points} points")
                            else:
                                week_points = 0.0
                                print(f"{datetime.datetime.now()} - User '{username}' had no lineup for week {entry_week} (0 points)")

                            standings_entry = standings_bucket(entry, username, current_time)
                            standings_entry['week_points'][str(entry_week)] = week_points
                            standings_entry['total_points'] = sum(standings_entry['week_points'].values())
                            standings_entry['last_updated'] = current_time

                            print(f"{datetime.datetime.now()} - Updated standings for '{username}': total_points={standings_entry['total_points']}, week_points={standings_entry['week_points']}")

                        # An open multiweek tournament is open for its first week only.
                        # Whoever entered that week becomes the field: from week two
                        # on it behaves like an ordinary allowlist tournament, so no
                        # one can join a competition already in progress.
                        if entry_is_sleeper_open(entry) and entry_week == start_week:
                            entrants = [user_data.get('username', normalized_username)
                                        for normalized_username, user_data
                                        in entry.get('user_submissions', {}).items()]
                            if entrants:
                                entry['allowed_names'] = entrants
                                entry['access_mode'] = 'allowlist'
                                print(f"{datetime.datetime.now()} - Tournament '{entry_name}' closed to new "
                                      f"entrants after its first week; field is {entrants}")
                            else:
                                # Nobody entered week 1. Locking now would leave a
                                # tournament no one can ever join, so stay open.
                                print(f"{datetime.datetime.now()} - Tournament '{entry_name}' had no entrants "
                                      f"in week {entry_week}; staying open to Sleeper logins")

                        entry['user_submissions'] = {}
                        entry['data'] = None
                        if 'updated_at' in entry:
                            del entry['updated_at']
                        if 'updated_by' in entry:
                            del entry['updated_by']

                        if 'reveal' in entry and entry['reveal']:
                            try:
                                from datetime import timedelta
                                reveal_str = entry['reveal']
                                if reveal_str.endswith('Z'):
                                    reveal_str = reveal_str[:-1] + '+00:00'
                                reveal_datetime = datetime.datetime.fromisoformat(reveal_str)
                                if reveal_datetime.tzinfo:
                                    reveal_datetime_utc = reveal_datetime.astimezone(datetime.timezone.utc).replace(tzinfo=None)
                                else:
                                    reveal_datetime_utc = reveal_datetime
                                now_utc = datetime.datetime.utcnow()
                                if reveal_datetime_utc < now_utc:
                                    new_reveal = reveal_datetime_utc + timedelta(weeks=1)
                                    entry['reveal'] = new_reveal.isoformat() + 'Z'
                                    print(f"{datetime.datetime.now()} - Moved reveal time forward for '{entry_name}': {reveal_datetime_utc.isoformat()} -> {new_reveal.isoformat()}")
                            except Exception as e:
                                print(f"{datetime.datetime.now()} - Warning: Could not update reveal time for '{entry_name}': {e}")

                        # The submission deadline is a time of week, not a one-off:
                        # roll it forward with the tournament so the next week has
                        # its own cutoff without the organiser re-entering one.
                        if entry.get('deadline'):
                            parsed_deadline, deadline_err = parse_deadline(entry['deadline'])
                            if parsed_deadline is None:
                                print(f"{datetime.datetime.now()} - Warning: Could not update deadline for "
                                      f"'{entry_name}': {deadline_err}")
                            else:
                                now_aware = datetime.datetime.now(datetime.timezone.utc)
                                new_deadline = parsed_deadline
                                # Catch up a week at a time in case a cleanup was missed.
                                while new_deadline < now_aware:
                                    new_deadline += datetime.timedelta(weeks=1)
                                if new_deadline != parsed_deadline:
                                    entry['deadline'] = new_deadline.isoformat().replace('+00:00', 'Z')
                                    print(f"{datetime.datetime.now()} - Moved deadline forward for '{entry_name}': "
                                          f"{parsed_deadline.isoformat()} -> {new_deadline.isoformat()}")

                        entry['week'] = entry_week + 1

                        if end_week is not None and entry_week == end_week:
                            print(f"{datetime.datetime.now()} - Tournament '{entry_name}' completed after week {end_week}. Keeping for one grace week (week {entry_week + 1}).")
                        else:
                            print(f"{datetime.datetime.now()} - Advanced '{entry_name}' to week {entry_week + 1}")
                elif delete_finished:
                    # For single entries, mark for deletion
                    entries_to_delete.append(name)
            else:
                # entry_week >= current_week, so keep it
                print(f"{datetime.datetime.now()} - Keeping entry '{entry_name}' (week {entry_week}) (current week: {current_week}, condition: {entry_week} >= {current_week})")
                entries_to_keep.append((name, entry_week))
        
        # Delete entries that are older than current week (points already calculated for multiweek_dfs)
        for name in entries_to_delete:
            del tinyurl_data[name]
        
        # Overrides are consumed by the week they belong to. Prune only on the pass
        # that deletes: the Wednesday pass leaves results pages standing until
        # Thursday, and dropping an override there would strip it from the display
        # while the standings it produced kept it.
        if delete_finished:
            stale = [k for k, v in points_overrides.items()
                     if isinstance(v, dict) and int(v.get('week', 0)) < current_week]
            for k in stale:
                del points_overrides[k]
            if stale:
                save_points_overrides()
                print(f"{datetime.datetime.now()} - Removed {len(stale)} points override(s) "
                      f"older than week {current_week}")

        # Save the cleaned data to persistent storage (always save, even if nothing was deleted)
        save_tinyurl_data()
        
        print(f"{datetime.datetime.now()} - TinyURL data cleared: removed {len(entries_to_delete)} entries older than week {current_week} (kept {len(tinyurl_data)} entries for week {current_week} and future weeks)")
        if entries_to_keep:
            kept_weeks = [week for _, week in entries_to_keep]
            print(f"{datetime.datetime.now()} - Kept entries with weeks: {kept_weeks}")
    except Exception as e:
        print(f"{datetime.datetime.now()} - Error clearing TinyURL data: {e}")
        import traceback
        traceback.print_exc()
        if not delete_finished:
            # The scoring pass is holding live tournaments and their standings. Losing
            # a week's scoring to an error is recoverable; wiping them is not.
            print(f"{datetime.datetime.now()} - TinyURL scoring pass failed; leaving every entry untouched")
            return
        # Fallback: clear all if we can't get current week
        tinyurl_data.clear()
        save_tinyurl_data()  # Save even on fallback
        print(f"{datetime.datetime.now()} - TinyURL data cleared (fallback: all entries)")


def score_multiweek_tinyurls():
    """Wednesday pass: score and advance multiweek tournaments, deleting nothing."""
    clear_tinyurl_data(delete_finished=False)

def clear_tournament_data():
    """
    Remove tournaments that have been played out.

    A single-week tournament goes once its week is behind us. A playoff stays
    for as long as it has weeks left to play, and for one week after its last so
    the final standings can still be read — tournament_is_spent() holds that
    rule, shared with the cap check in make_room_for_a_tournament().

    That distinction is the whole reason this is no longer a one-line week
    comparison. The old rule deleted anything whose week was behind the league
    week, which for a four-week playoff meant the first Thursday after its
    opening week destroyed it, standings and all — and a playoff that fell a
    week behind because a Wednesday pass had failed was destroyed for exactly
    the reason it most needed keeping.
    """
    global tournament_data
    
    try:
        # Sleeper's own week, for the same reason as clear_tinyurl_data.
        scraper = FantasyDataScraper()
        current_week = scraper.get_league_week()
        
        # Ensure current_week is an integer
        if current_week is None:
            print(f"{datetime.datetime.now()} - Error: Could not determine current week. Skipping tournament cleanup.")
            return
        
        current_week = int(current_week)

        entries_to_delete = []
        for tour_id, tour in tournament_data.items():
            tour_name = tour.get('name', tour_id)
            if tournament_is_spent(tour, current_week):
                print(f"{datetime.datetime.now()} - Marking tournament "
                      f"'{tour_name}' for deletion (type "
                      f"{tour.get('type', 'h2h')}, week {tour.get('week')}, "
                      f"league week {current_week})")
                entries_to_delete.append(tour_id)
            else:
                print(f"{datetime.datetime.now()} - Keeping tournament "
                      f"'{tour_name}' (type {tour.get('type', 'h2h')}, week "
                      f"{tour.get('week')}, status {tour.get('status', 'n/a')})")

        for tour_id in entries_to_delete:
            del tournament_data[tour_id]
        
        # Save the cleaned data to persistent storage (always save, even if nothing was deleted)
        save_tournament_data()
        
        print(f"{datetime.datetime.now()} - Tournament data cleared: removed "
              f"{len(entries_to_delete)} spent tournament(s) at league week "
              f"{current_week} (kept {len(tournament_data)})")
    except Exception as e:
        print(f"{datetime.datetime.now()} - Error clearing tournament data: {e}")
        import traceback
        traceback.print_exc()

# Score and advance multiweek tournaments Wednesday 06:00 UTC (08:00 CEST), the
# morning after Monday night's game. Standings are final once this runs — lineups are
# cleared — so it leaves a day for Sleeper's stat corrections first.
scheduler.add_job(
    func=score_multiweek_tinyurls,
    trigger=CronTrigger(day_of_week="wed", hour=6, minute=0)
)

# Full TinyURL cleanup Thursday 09:00 UTC (11:00 CEST), before the new week kicks off.
# Removes finished single-week entries and tournaments past their grace week, and
# re-checks multiweek tournaments in case Sleeper's week flipped after Wednesday.
scheduler.add_job(
    func=clear_tinyurl_data,
    trigger=CronTrigger(day_of_week="thu", hour=9, minute=0)
)

def playoff_week_points(entry, week):
    """Each chosen league's scores for one week, as {league_id: {owner: points}}."""
    points = {}
    for league in entry.get('leagues') or []:
        league_id = league['league_id']
        try:
            points[league_id] = playoff_tournaments.fetch_team_points(league_id, week)
        except Exception as e:
            # One unreachable league must not stop the other three being scored.
            # The teams in it score zero for the week, which is visible in the
            # results rather than silent, and the log says which league it was.
            print(f"{datetime.datetime.now()} - Could not read week {week} points "
                  f"for league {league_id}: {e}")
    return points


def _league_week_or_none():
    """Sleeper's league week, or None if it cannot be had.

    Only used to label a provisional field "as things stand after week N", so
    not knowing it costs a caption rather than the feature.
    """
    try:
        return int(FantasyDataScraper().get_league_week())
    except Exception as e:
        print(f"{datetime.datetime.now()} - Could not read the league week: {e}")
        return None


def playoff_standings(entry):
    """
    Every chosen league's standings, or None if any one of them could not be read.

    All or nothing deliberately. A field settled from three leagues out of four
    locks in a playoff missing a whole league's qualifiers, and there is no
    undoing that once a week has been played — so a partial answer is no answer.
    """
    standings = {}
    for league in entry.get('leagues') or []:
        league_id = league['league_id']
        try:
            standings[league_id] = playoff_tournaments.fetch_standings(league_id)
        except Exception as e:
            print(f"{datetime.datetime.now()} - Could not read standings for "
                  f"league {league_id}: {e}")

    missing = [lg['league_id'] for lg in entry.get('leagues') or []
               if lg['league_id'] not in standings]
    if missing:
        print(f"{datetime.datetime.now()} - No standings for {len(missing)} of "
              f"{len(entry.get('leagues') or [])} league(s) of "
              f"'{entry.get('name')}'")
        return None
    return standings


def resolve_one_playoff(entry, as_of_week=None):
    """
    Settle a scheduled playoff's field. Returns a note, or None if it could not.

    `as_of_week` is the last week the standings include, recorded with the field
    so the results page can say which week settled it long after the fact.
    """
    standings = playoff_standings(entry)
    if standings is None:
        print(f"{datetime.datetime.now()} - Not settling '{entry.get('name')}' yet")
        return None

    try:
        return playoff_tournaments.resolve_field(entry, standings, as_of_week)
    except ValueError as e:
        print(f"{datetime.datetime.now()} - Not settling '{entry.get('name')}': {e}")
        return None


def preview_one_playoff(entry, league_week=None):
    """
    Work out who would qualify if the playoff started now. Returns a note, or None.

    Never fatal: a playoff with no provisional field still works exactly as it
    did, it just cannot say who is in line for it yet.
    """
    standings = playoff_standings(entry)
    if standings is None:
        return None

    try:
        return playoff_tournaments.preview_field(entry, standings, league_week)
    except ValueError as e:
        print(f"{datetime.datetime.now()} - No provisional field for "
              f"'{entry.get('name')}': {e}")
        return None


def advance_playoff_tournaments(only_id=None):
    """
    Wednesday pass: settle fields that are due, and score weeks that have
    finished. Deletes nothing.

    Deletion stays with clear_tournament_data on Thursday, the same split the
    DFS tournaments use — so a results page is still standing on the Wednesday
    that the week it shows got scored.

    Sleeper's own league week, not get_current_week(): that one holds the
    previous week from Tuesday to Thursday for the benefit of results pages,
    and here it would make the week that has just finished look current and
    leave it unscored for another seven days.
    """
    global tournament_data

    try:
        state = requests.get('https://api.sleeper.app/v1/state/nfl', timeout=10)
        state.raise_for_status()
        state = state.json() or {}
        league_week = int(state.get('week') or 0)
        season_type = (state.get('season_type') or 'regular').strip().lower()
    except Exception as e:
        print(f"{datetime.datetime.now()} - Playoff pass skipped: could not read "
              f"Sleeper's state: {e}")
        return []

    if not league_week:
        print(f"{datetime.datetime.now()} - Playoff pass skipped: Sleeper gave no week")
        return []

    notes = []
    for tid, entry in list(tournament_data.items()):
        if entry.get('type') != 'playoff':
            continue
        if only_id is not None and tid != only_id:
            continue

        try:
            notes.extend(_advance_one_playoff(entry, league_week, season_type))
        except Exception as e:
            # A playoff that throws must not take the others down with it.
            print(f"{datetime.datetime.now()} - Error advancing playoff "
                  f"'{entry.get('name')}' ({tid}): {e}")
            import traceback
            traceback.print_exc()

    if notes:
        save_tournament_data()
        for note in notes:
            print(f"{datetime.datetime.now()} - {note}")
    return notes


def _advance_one_playoff(entry, league_week, season_type):
    """Everything one playoff is owed this pass, as a list of log notes."""
    notes = []
    end = playoff_tournaments.end_week(entry)
    if end is None:
        return notes

    if entry.get('status') == 'scheduled':
        # `>=` rather than `==`: a pass missed in the start week must still
        # settle the field rather than leave the playoff scheduled forever.
        if league_week >= int(entry['start_week']):
            # The standings run through the week before the one Sleeper is on:
            # the pass runs after a week has finished and before the next is
            # played. On the Wednesday of week 15 that is week 14, which is the
            # week whose last Sunday decided the field.
            note = resolve_one_playoff(entry, league_week - 1)
            if note:
                notes.append(note)
            else:
                return notes
        else:
            # Still waiting. Refresh who *would* qualify, so the weeks between
            # setting a playoff up and it starting are not a blank. This is the
            # right cadence rather than a compromise: standings move only when
            # games are played, and this pass runs after a week has finished and
            # before the next begins.
            note = preview_one_playoff(entry, league_week)
            if note:
                notes.append(note)
            return notes

    while entry.get('status') == 'running':
        week = int(entry['week'])
        if week > end:
            # Past its last week with nothing left to score. Only reachable from
            # stored data that was written by hand.
            entry['status'] = 'finished'
            break
        if not _week_has_been_played(week, league_week, season_type, end):
            break
        notes.append(playoff_tournaments.score_week(
            entry, playoff_week_points(entry, week)))

    return notes


def _week_has_been_played(week, league_week, season_type, end):
    """
    Whether `week` is over, so it can be scored.

    Normally Sleeper having moved past it is the answer. The exception is the
    last week of the regular season: once the NFL's own postseason begins
    Sleeper's season_type flips, and relying on the week number alone to keep
    climbing past 18 would leave a playoff that ends in week 18 holding an
    unscored final.
    """
    if league_week > week:
        return True
    return season_type in ('post', 'postseason') and week >= end


# Settle playoff fields and score finished playoff weeks, Wednesday 07:00 UTC.
# An hour after the DFS scoring pass rather than alongside it: there is one
# scheduler worker, so same-hour jobs queue behind each other. Wednesday is
# early enough that the week's first kickoff — Thursday night, 01:15 UTC Friday
# — is still ahead, which matters for the pass that settles a field: it must
# never pick qualifiers out of a week that has already started.
scheduler.add_job(
    func=advance_playoff_tournaments,
    trigger=CronTrigger(day_of_week="wed", hour=7, minute=0)
)

# Schedule tournament data clearing every Thursday at 09:00 UTC (10:00 CET / 11:00 CEST) (same as TinyURL)
scheduler.add_job(
    func=clear_tournament_data,
    trigger=CronTrigger(day_of_week="thu", hour=9, minute=0)
)

def _refresh_nflverse_and_release():
    """
    Scheduled nflverse refresh. Runs three times a week and peaks far above what
    it keeps, so give the heap back afterwards — otherwise each refresh ratchets
    RSS up for the life of the process.
    """
    refresh_nflverse_data()
    release_free_memory()


# Refresh nflverse player/team/schedule stats every Friday morning (updated weekly after games)
scheduler.add_job(
    func=_refresh_nflverse_and_release,
    trigger=CronTrigger(day_of_week="tue", hour=12, minute=0)  # full-week stats; at 06:00 Monday night's score was not yet published
)
scheduler.add_job(
    func=_refresh_nflverse_and_release,
    trigger=CronTrigger(day_of_week="fri", hour=10, minute=0)  # injury reports + lines before weekend
)
scheduler.add_job(
    func=_refresh_nflverse_and_release,
    trigger=CronTrigger(day_of_week="mon", hour=6, minute=0)   # Sunday + SNF results
)

def start_scheduler():
    """
    Begin firing the cron jobs above. Called once initialisation has finished.

    Deliberately not at import, which is where it used to be. The jobs and the
    startup initialisation call the same handful of heavy functions, and
    initialisation runs on a plain thread that APScheduler's single worker
    cannot see: a boot at 14:58 therefore had the 15:00 DFS scrape allocating
    beside initialisation's own, two of the largest transients in the process at
    once. Waiting is what makes the hour-staggering above mean anything.

    Idempotent, so it is safe wherever initialisation ends up calling it from.
    """
    if scheduler.running:
        return
    scheduler.start()
    print(f"{datetime.datetime.now()} - Scheduler started with "
          f"{len(scheduler.get_jobs())} jobs")


# Ensure the scheduler is shut down when the app exits. It may never have been
# started — initialisation can die first — and shutting down a stopped scheduler
# raises.
atexit.register(lambda: scheduler.running and scheduler.shutdown())


@app.route('/getplayers', methods=['POST'])
def get_players():
    request_data = request.json
    response_data = []
    username = request_data.get("username")
    leagues = request_data.get("league", [])

    print(f"{datetime.datetime.now()} Fetch injury report for user: {username}")

    if isinstance(leagues, list):
        for league in leagues:
            if isinstance(league, dict):
                league_id = league.get("league_id")
                player_ids = league.get("playerlist", [])
                players_info = {
                    pid: filtered_players.get(pid)
                    for pid in player_ids if pid in filtered_players
                }
                response_data.append({
                    "league_id": league_id,
                    "players": players_info
                })
            else:
                print(f"Unexpected league format: {league}")
    else:
        print("Leagues data is not a list")

    return jsonify(response_data)

@app.route('/getplayers/bestball', methods=['POST'])
def get_bestball_players():
    request_data = request.json
    player_ids = request_data.get("playerlist", [])

    if not isinstance(player_ids, list):
        return jsonify({"error": "Invalid player IDs"}), 400

    players_info = {
        pid: filtered_players.get(pid)

        for pid in player_ids if pid in filtered_players
    }

    # `team` as well as the name and position. Without it a caller holding a
    # list of player ids cannot tell which NFL game a player is in, and so
    # cannot tell whether they have played yet — which is what the playoff
    # results page needs to count how much of a roster is still to come.
    # filtered_players has carried it all along; only this projection left it out.
    players_data = [{"id": pid,
                     "name": f"{player.get('first_name')} {player.get('last_name')}",
                     "position": player.get("position"),
                     "team": player.get("team")}
                    for pid, player in players_info.items()]

    return jsonify({"players": players_data})

@app.route('/getplayers/data', methods=['POST'])
def get_all_players():
    """
    Endpoint to return filtered players based on a list of Sleeper IDs.
    Can also include draft picks when requested.

    Request Body:
        {
            "playerlist": [12345, 67890, ...],
            "include_picks": true/false (optional, defaults to false)
        }

    Returns:
        JSON response containing the filtered players matching the Sleeper IDs.
        If include_picks is true, also includes draft picks.
    """
    request_data = request.json
    player_ids = request_data.get("playerlist", [])
    include_picks = request_data.get("include_picks", False)

    if not isinstance(player_ids, list):
        return jsonify({"error": "Invalid player_list format. Must be a list of Sleeper IDs."}), 400

    # Filter players based on the provided Sleeper IDs
    players_info = {
        pid: filtered_players.get(pid)
        for pid in player_ids if pid in filtered_players
    }

    # Add picks if requested
    if include_picks:
        # Add all picks to the response
        players_info.update(picks_data)

    return jsonify(players_info), 200

@app.route('/player-finder/data', methods=['GET'])
def get_player_finder_data():
    """
    Every player the Player Finder can show, in one response.

    One row per QB/RB/WR/TE that nflverse has stats for — about 520 — carrying
    the dynasty values, the scoring, and that team's strength of schedule. The
    whole set, uncapped, because the Finder filters and sorts client-side like
    the rest of this app's tables; it is around 300 KB, and well under 50 once
    gzipped.

    Lives here rather than in routes_stats.py because it needs
    `filtered_players`, which that blueprint has no access to.

    Returns:
        JSON array of player rows. See nflverse_stats.build_finder_rows.
    """
    try:
        return jsonify(nflverse_stats.build_finder_rows(filtered_players)), 200
    except Exception as e:
        print(f"Error in /player-finder/data endpoint: {e}")
        return jsonify({"error": str(e)}), 500


@app.route('/picks/data', methods=['GET'])
def get_all_picks():
    """
    Endpoint to return all draft picks data.

    Returns:
        JSON response containing all draft picks with their values and metadata.
    """
    return jsonify(picks_data), 200


@app.route('/fantasy-points/data', methods=['GET'])
def get_fantasy_points_data():
    """
    Endpoint to return all fantasy points data.

    Returns:
        JSON response containing fantasy points data with Sleeper IDs.
    """
    return jsonify(fantasy_points_data), 200


@app.route('/fantasy-points/week/<int:week>', methods=['GET'])
def get_fantasy_points_by_week_endpoint(week):
    """
    Endpoint to return fantasy points data for a specific week.

    Args:
        week (int): Week number

    Returns:
        JSON response containing fantasy points data for the specified week.
    """
    try:
        week_data = get_fantasy_points_by_week(week)
        return jsonify(week_data), 200
    except Exception as e:
        print(f"Error in get_fantasy_points_by_week_endpoint: {e}")
        return jsonify({"error": str(e)}), 500


@app.route('/fantasy-points/player/<sleeper_id>', methods=['GET'])
def get_fantasy_points_for_player_endpoint(sleeper_id):
    """
    Endpoint to return fantasy points data for a specific player.

    Args:
        sleeper_id (str): Sleeper player ID

    Query Parameters:
        week (int, optional): Week number. If not provided, returns all weeks.

    Returns:
        JSON response containing fantasy points data for the player.
    """
    week = request.args.get('week', type=int)
    player_data = get_fantasy_points_for_player(sleeper_id, week)
    return jsonify(player_data), 200

@app.route('/teams', methods=['GET'])
def get_teams():
    return jsonify(teams_data)


@app.route('/statistics', methods=['GET'])
def get_statistics():
    """
    Endpoint to return request statistics.

    Returns:
        JSON response containing uptime, request counts per endpoint, and average requests per day.
    """
    global request_statistics, startup_time, last_players_update, last_rankings_update, last_fantasy_points_update, last_dfs_salaries_update, dfs_salaries_data
    global dfs_last_attempt, dfs_last_error, dfs_retry_count

    try:
        # Calculate uptime
        current_time = datetime.datetime.now()
        uptime = current_time - startup_time

        # Calculate the total number of requests
        total_requests = sum(request_statistics["endpoints"].values())

        # Calculate the number of days since startup
        days_since_startup = max(uptime.days + 1, 1)  # Add 1 to avoid division by zero

        # Calculate the average requests per day
        average_requests_per_day = total_requests / days_since_startup

        # Count DFS salaries entries
        total_dfs_salaries = len(dfs_salaries_data)
        
        # Get weeks and dates from DFS data
        dfs_weeks = set()
        dfs_dates = set()
        if dfs_salaries_data:
            for player_data in dfs_salaries_data.values():
                week = player_data.get("week")
                date = player_data.get("date")
                if week:
                    dfs_weeks.add(week)
                if date:
                    dfs_dates.add(date)
        
        # Prepare the response
        response = {
            "uptime": str(uptime),  # Format uptime as a string
            # The number that decides whether this process survives the day.
            # None off Linux; the instance it runs on has 512 MB.
            "rss_mb": process_rss_mb(),
            "memory_limit_mb": MEMORY_LIMIT_MB,
            "total_requests": total_requests,
            "average_requests_per_day": average_requests_per_day,
            "requests_per_endpoint": request_statistics["endpoints"],
            "total_dfs_salaries": total_dfs_salaries,
            "dfs_salaries_weeks": sorted(list(dfs_weeks)) if dfs_weeks else [],
            "dfs_salaries_dates": sorted(list(dfs_dates)) if dfs_dates else [],
            # Persisted salaries survive a restart, so an endpoint answering
            # normally no longer means the data is fresh. Say how old it is.
            "dfs_salaries_age_hours": (
                round(dfs_salaries_age().total_seconds() / 3600, 1)
                if dfs_salaries_age() is not None else None
            ),
            "dfs_salaries_stale": dfs_salaries_are_stale(),
            "dfs_salaries_stale_after_hours": DFS_SALARIES_STALE_AFTER.total_seconds() / 3600,
            "last_players_update": str(last_players_update) if last_players_update else "Never",
            "last_rankings_update": str(last_rankings_update) if last_rankings_update else "Never",
            "last_fantasy_points_update": str(last_fantasy_points_update) if last_fantasy_points_update else "Never",
            "last_dfs_salaries_update": str(last_dfs_salaries_update) if last_dfs_salaries_update else "Never",
            # "Never" alone cannot tell never-ran from failed-early, which is why a
            # silent DFS failure took log archaeology to spot.
            "last_dfs_salaries_attempt": str(dfs_last_attempt) if dfs_last_attempt else "Never",
            "dfs_salaries_error": dfs_last_error,
            "dfs_salaries_retries_queued": dfs_retry_count,
        }

        # Filter valid endpoints
        valid_endpoints = {
            str(key): int(value) for key, value in request_statistics["endpoints"].items()
            if isinstance(key, str) and isinstance(value, int)
        }
        response["requests_per_endpoint"] = valid_endpoints

        return jsonify(response), 200

    except Exception as e:
        # Debugging: Log the error
        print(f"Error in /statistics endpoint: {e}")
        # Debugging: Log the response data
        print("Response data:", response)
        return jsonify({"error": str(e)}), 500


@app.route('/currentweek', methods=['GET'])
def get_current_week():
    """
    Get the current NFL week (1-22, includes playoffs) from DailyFantasyFuel data.
    
    Returns:
        JSON response with current week number, or None if not yet determined
    """
    global current_nfl_week
    
    return jsonify({
        "week": current_nfl_week,
        "source": "DailyFantasyFuel" if current_nfl_week else None
    }), 200


@app.route('/admin/rankings/update', methods=['POST'])
def admin_update_rankings():
    """
    Admin endpoint to manually trigger a rankings update.

    Request Body (optional):
        {
            "input_data": [...]  # Optional list of player dictionaries to update rankings
        }

    Returns:
        JSON response indicating success or failure.
    """
    try:


        # Call the rankings update method
        update_filtered_players_with_scraped_data()

        return jsonify({"message": "Rankings update triggered successfully."}), 200
    except Exception as e:
        print(f"Error while triggering rankings update: {e}")
        return jsonify({"error": str(e)}), 500


@app.route('/admin/fantasy-points/update', methods=['POST'])
def admin_update_fantasy_points():
    """
    Admin endpoint to manually trigger a fantasy points update.

    Returns:
        JSON response indicating success or failure.
    """
    try:
        # Call the fantasy points update method
        update_fantasy_points_data()

        return jsonify({"message": "Fantasy points update triggered successfully."}), 200
    except Exception as e:
        print(f"Error while triggering fantasy points update: {e}")
        return jsonify({"error": str(e)}), 500


@app.route('/admin/fantasy-points/update-week/<int:week>', methods=['POST'])
def update_fantasy_points_for_week(week):
    """
    Admin endpoint to update fantasy points data for a specific week.
    
    Args:
        week (int): The week number to update (e.g., 1-18)
        
    Returns:
        JSON response indicating success or failure.
    """
    try:
        print(f"{datetime.datetime.now()} - Starting fantasy points update for week {week}...")
        
        if USE_MOCK_DATA:
            print("Using mock mode - skipping FantasyData scraping")
            return jsonify({"message": f"Fantasy points update for week {week} skipped in mock mode."}), 200
        
        # Initialize scraper
        scraper = FantasyDataScraper()
        
        # Scrape all positions for the specific week
        all_fantasy_data = scraper.scrape_all_positions(week_from=week, week_to=week)
        
        if not all_fantasy_data:
            return jsonify({"error": f"No fantasy data found for week {week}"}), 404
        
        # Process each position
        players_updated = 0
        for position, players in all_fantasy_data.items():
            for player in players:
                player_name = player.get('name', '')
                fantasy_points = player.get('fantasy_points', 0)
                player_week = player.get('week', week)
                
                if player_name and fantasy_points is not None:
                    # Find matching Sleeper ID
                    sleeper_id = find_sleeper_id_by_name(player_name, filtered_players)
                    
                    if sleeper_id:
                        # Create key with sleeper_id and week
                        key = f"{sleeper_id}_{player_week}"
                        fantasy_points_data[key] = {
                            'sleeper_id': sleeper_id,
                            'name': player_name,
                            'fantasy_points': fantasy_points,
                            'position': position,
                            'week': player_week,
                            'team': player.get('team', None)
                        }
                        players_updated += 1
                    else:
                        print(f"No Sleeper ID found for: {player_name} ({position})")
        
        print(f"Fantasy points updated for week {week} at {datetime.datetime.now()}")
        print(f"Updated {players_updated} players for week {week}")
        print(f"Total fantasy points entries: {len(fantasy_points_data)}")
        
        return jsonify({
            "message": f"Fantasy points update for week {week} completed successfully.",
            "players_updated": players_updated,
            "total_entries": len(fantasy_points_data)
        }), 200
        
    except Exception as e:
        print(f"Error while updating fantasy points for week {week}: {e}")
        return jsonify({"error": str(e)}), 500


@app.route('/dfs-salaries/data', methods=['GET'])
def get_dfs_salaries_data():
    """
    Endpoint to return all DFS salaries data.

    Returns:
        JSON response containing DFS salaries data with Sleeper IDs.
    """
    return jsonify(dfs_salaries_data), 200


@app.route('/dfs-salaries/player/<sleeper_id>', methods=['GET'])
def get_dfs_salaries_for_player_endpoint(sleeper_id):
    """
    Endpoint to return DFS salaries data for a specific player.
    
    Args:
        sleeper_id (str): Sleeper player ID
        
    Query Parameters:
        week (int, optional): Specific week to query. If not provided, returns all weeks.

    Returns:
        JSON response containing DFS salaries data for the player.
    """
    try:
        week = request.args.get('week', type=int)
        
        if week:
            # Get specific week data
            rows = dfs_salary_rows(sleeper_id, week)
            player_data = rows[0] if rows else None

            if player_data:
                return jsonify(player_data), 200
            else:
                return jsonify({"error": f"No DFS data for player {sleeper_id} in week {week}"}), 404
        else:
            # Get all weeks for this player
            player_weeks = {k: v for k, v in dfs_salaries_data.items() 
                           if k.startswith(f"{sleeper_id}_W")}
            
            if player_weeks:
                return jsonify(player_weeks), 200
            else:
                return jsonify({"error": "Player not found"}), 404
            
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/dfs-salaries/week/<int:week>', methods=['GET'])
def get_dfs_salaries_by_week_endpoint(week):
    """
    Endpoint to return all DFS salaries data for a specific week.
    
    Args:
        week (int): Week number
        
    Returns:
        JSON response containing all DFS salaries data for the specified week.
    """
    try:
        # Filter data by week
        week_data = {k: v for k, v in dfs_salaries_data.items() 
                     if v.get('week') == week}
        
        if week_data:
            return jsonify(week_data), 200
        else:
            return jsonify({"error": f"No DFS data found for week {week}"}), 404
            
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/admin/debug', methods=['GET'])
def debug_info():
    """Debug endpoint to check global variables"""
    return jsonify({
        "all_players_count": len(all_players),
        "filtered_players_count": len(filtered_players),
        "dfs_salaries_count": len(dfs_salaries_data),
        "fantasy_points_count": len(fantasy_points_data)
    }), 200


@app.route('/admin/dfs-salaries/runs', methods=['GET'])
def admin_dfs_salaries_runs():
    """
    How the recent DFS scrapes went.

    /statistics says what is true now; this says how it got there. A single
    error reads the same whether it is the first in a month or the fourth
    today, and a run that added two players reads the same as one that added
    six hundred — which is exactly the difference between a quiet week and the
    scrape having been served a logged-out preview.

    Gated with every other /admin route by the hook at the top of this file.
    """
    gated = [r for r in dfs_scrape_runs if r.get('outcome') == 'gated']
    return jsonify({
        "runs": dfs_scrape_runs,
        "held": len(dfs_salaries_data),
        # The summary the page leads with, so it does not have to reduce the
        # list itself and reach a different answer.
        "last_ok": next((r for r in dfs_scrape_runs if r.get('outcome') == 'ok'), None),
        **dff_cookie_status(),
        "cookie_configured": (
            dff_cookie_status()['cookie_source'] is not None
        ),
        "cookie_looks_stale": bool(gated) and dfs_scrape_runs[0].get('outcome') == 'gated',
    }), 200


@app.route('/admin/dfs-salaries/update', methods=['POST'])
def admin_update_dfs_salaries():
    """
    Admin endpoint to manually trigger a DFS salaries update.

    Returns:
        JSON response indicating success or failure.
    """
    try:
        # The scrape takes minutes on the deployed instance while the hosting
        # gateway gives up at 100 seconds, so a success used to come back as a
        # 504. Run it in the background and let /statistics report the outcome.
        threading.Thread(
            target=update_dfs_salaries_data,
            name="dfs-salaries-manual",
            daemon=True,
        ).start()

        return jsonify({
            "message": "DFS salaries update started; watch /statistics for the outcome.",
            "check": "/statistics",
        }), 202
    except Exception as e:
        print(f"Error while triggering DFS salaries update: {e}")
        return jsonify({"error": str(e)}), 500


@app.route('/admin/dfs-salaries/scrape-slate', methods=['POST'])
def admin_scrape_specific_slate():
    """
    Admin endpoint to scrape a specific slate by date and slate URL.
    
    Request Body:
        {
            "date": "2025-11-27",           # Date in YYYY-MM-DD format
            "slate_url": "21A90",           # Slate URL (e.g., "21A90")
            "update_salaries": true         # Optional: If false, logs salary differences but doesn't update salaries (default: true)
        }
    
    OR
    
    Request Body:
        {
            "date_slate": "2025-11-27?slate=21A90",  # Combined format
            "update_salaries": false         # Optional: If false, logs salary differences but doesn't update salaries
        }
    
    Returns:
        JSON response indicating success or failure with player count and salary differences if update_salaries is false.
    """
    global dfs_salaries_data, all_players
    
    try:
        data = request.json
        if not data:
            return jsonify({"error": "Request body is required"}), 400
        
        # Parse input - support both formats
        date = None
        slate_url = None
        
        if 'date_slate' in data:
            # Parse format like "2025-11-27?slate=21A90"
            date_slate = data.get('date_slate', '')
            if '?slate=' in date_slate:
                parts = date_slate.split('?slate=')
                date = parts[0]
                slate_url = parts[1] if len(parts) > 1 else None
            else:
                return jsonify({"error": "Invalid date_slate format. Expected 'YYYY-MM-DD?slate=SLATE_URL'"}), 400
        else:
            # Parse separate date and slate_url
            date = data.get('date')
            slate_url = data.get('slate_url')
        
        if not date:
            return jsonify({"error": "date is required"}), 400
        if not slate_url:
            return jsonify({"error": "slate_url is required"}), 400
        
        # Validate date format
        try:
            datetime.datetime.strptime(date, '%Y-%m-%d')
        except ValueError:
            return jsonify({"error": f"Invalid date format. Expected YYYY-MM-DD, got: {date}"}), 400
        
        # Get update_salaries flag (default: true)
        update_salaries = data.get('update_salaries', True)
        
        print(f"{datetime.datetime.now()} - Admin scraping specific slate: {date}?slate={slate_url}, update_salaries={update_salaries}")
        
        if USE_MOCK_DATA:
            return jsonify({"message": "Mock mode enabled - skipping DFF scraping"}), 200
        
        # Initialize DFF scraper
        scraper = DFFSalariesScraper()
        
        # Validate that the slate is not a showdown (we should never scrape prices from showdowns)
        if scraper.is_slate_showdown(slate_url, date):
            return jsonify({
                "error": f"Slate {slate_url} is a showdown slate. Showdown slates should not be used for prices. Only main slates should be scraped for salary data."
            }), 400
        
        # Scrape the specific slate
        players = scraper.scrape_dff_projections(slate_url, date)
        
        if not players:
            return jsonify({
                "message": f"No players found for slate {slate_url} on {date}",
                "players_scraped": 0
            }), 200
        
        # Match to Sleeper IDs
        matched_count = 0
        for player in players:
            sleeper_id = scraper.find_sleeper_id_by_name(
                player['name'],
                player['team'],
                all_players
            )
            player['sleeper_id'] = sleeper_id
            if sleeper_id:
                matched_count += 1
        
        # Add players to dfs_salaries_data
        added_count = 0
        updated_count = 0
        salary_differences = []
        
        for player in players:
            # Use sleeper_id + week as composite key if sleeper_id is numeric, otherwise use name+team+week
            sleeper_id = player.get("sleeper_id")
            if sleeper_id and str(sleeper_id).isdigit():
                key = f"{sleeper_id}_W{player.get('week', 0)}"
            else:
                key = f"{player['name']}_{player['team']}_W{player.get('week', 0)}"
            
            # Check if player already exists
            existing_player = dfs_salaries_data.get(key)
            new_salary = player.get('salary', 0)
            
            # Log salary differences if update_salaries is false and player exists
            if not update_salaries and existing_player:
                existing_salary = existing_player.get('salary', 0)
                if existing_salary != new_salary:
                    salary_differences.append({
                        "name": player.get('name'),
                        "team": player.get('team'),
                        "sleeper_id": player.get('sleeper_id'),
                        "existing_salary": existing_salary,
                        "new_salary": new_salary,
                        "difference": new_salary - existing_salary
                    })
            
            # Add date to the player data
            player_with_date = player.copy()
            player_with_date["date"] = date
            
            # If update_salaries is false and player exists, keep the existing salary
            if not update_salaries and existing_player:
                player_with_date["salary"] = existing_player.get('salary', new_salary)
                updated_count += 1
            else:
                added_count += 1
            
            dfs_salaries_data[key] = player_with_date
        
        # Log salary differences
        if salary_differences:
            print(f"{datetime.datetime.now()} - Salary differences found (update_salaries={update_salaries}):")
            for diff in salary_differences[:10]:  # Log first 10
                print(f"  {diff['name']} ({diff['team']}): ${diff['existing_salary']:,} -> ${diff['new_salary']:,} (diff: ${diff['difference']:+,})")
            if len(salary_differences) > 10:
                print(f"  ... and {len(salary_differences) - 10} more differences")
        
        response = {
            "message": f"Successfully scraped and added players from slate {slate_url}",
            "date": date,
            "slate_url": slate_url,
            "players_scraped": len(players),
            "players_added": added_count,
            "players_updated": updated_count if not update_salaries else 0,
            "matched_to_sleeper_ids": matched_count,
            "week": players[0].get('week', 0) if players else None,
            "update_salaries": update_salaries
        }
        
        if salary_differences:
            response["salary_differences_count"] = len(salary_differences)
            response["salary_differences"] = salary_differences
        
        return jsonify(response), 200
        
    except Exception as e:
        print(f"Error scraping specific slate: {e}")
        return jsonify({"error": str(e)}), 500


@app.route('/admin/dfs-salaries/check/<sleeper_id>/<int:week>', methods=['GET'])
def admin_check_test_data(sleeper_id, week):
    """
    Admin endpoint to check if test data exists for a player.
    
    Returns:
        JSON response with the player data if found, or error if not found.
    """
    global dfs_salaries_data
    
    rows = dfs_salary_rows(sleeper_id, week)
    player_data = rows[0] if rows else None

    if player_data:
        return jsonify({
            "found": True,
            "key": f"{sleeper_id}_W{week}",
            "rows_held": len(rows),
            "data": player_data
        }), 200
    else:
        available_keys = [k for k in dfs_salaries_data.keys() if k.startswith(f"{sleeper_id}_")]
        return jsonify({
            "found": False,
            "key": key,
            "available_keys_for_player": available_keys[:10],
            "total_keys": len(dfs_salaries_data)
        }), 404


@app.route('/admin/dfs-salaries/add-test-data', methods=['POST'])
def admin_add_test_data():
    """
    Admin endpoint to manually add test data to dfs_salaries_data.
    
    Request body should contain the player data as JSON.
    Example:
    {
        "sleeper_id": "12547",
        "week": 11,
        "data": {
            "date": "2025-11-13",
            "game_date": "2025-11-13",
            ...
        }
    }
    
    Returns:
        JSON response indicating success or failure.
    """
    global dfs_salaries_data
    
    try:
        data = request.json
        if not data:
            return jsonify({"error": "Request body is required"}), 400
        
        sleeper_id = data.get('sleeper_id')
        week = data.get('week')
        player_data = data.get('data')
        
        if not sleeper_id or not week or not player_data:
            return jsonify({"error": "sleeper_id, week, and data are required"}), 400
        
        # Ensure sleeper_id and week are in the data
        player_data['sleeper_id'] = str(sleeper_id)
        player_data['week'] = int(week)
        
        # Create the key
        key = f"{sleeper_id}_W{week}"
        
        # Add to dfs_salaries_data
        dfs_salaries_data[key] = player_data
        
        return jsonify({
            "message": f"Test data added successfully for {key}",
            "key": key,
            "data": player_data
        }), 200
        
    except Exception as e:
        print(f"Error while adding test data: {e}")
        return jsonify({"error": str(e)}), 500


def normalize_tinyurl_name(name):
    """
    Normalize TinyURL entry name to lowercase for case-insensitive lookups.
    Returns the normalized name.
    """
    return name.lower() if name else name


def standings_bucket(entry, username, current_time):
    """
    The standings row for one entrant, keyed case-insensitively.

    user_submissions has always been keyed by the normalized name, but standings
    were keyed by whatever capitalisation the entrant happened to type that week.
    Entering as "User" one week and "user" the next therefore opened a second row
    and split the season across the two, which both reads wrong and ranks the
    entrant below people they are actually beating.

    The key is normalized; the name as typed rides along so the table still shows
    it the way they wrote it.
    """
    standings = entry.setdefault('standings', {})
    key = normalize_tinyurl_name(username)
    bucket = standings.get(key)
    if bucket is None:
        bucket = {'total_points': 0.0, 'week_points': {}, 'last_updated': current_time}
        standings[key] = bucket
    if username:
        bucket['display_name'] = username
    return bucket


def standings_display_name(key, stats):
    """The name as the entrant typed it, falling back to the key for old rows."""
    return stats.get('display_name') or key


def merge_case_split_standings(data):
    """
    Fold standings rows that differ only by capitalisation onto one key.

    Runs once at load for data written before standings were keyed normalized.
    Where both rows hold the same week the newer one wins, since that is the
    figure a later scoring pass produced.
    """
    merged_rows = 0
    for entry in (data or {}).values():
        if not isinstance(entry, dict):
            continue
        standings = entry.get('standings')
        if not isinstance(standings, dict) or not standings:
            continue

        rebuilt = {}
        for key, stats in standings.items():
            if not isinstance(stats, dict):
                continue
            norm = normalize_tinyurl_name(key)
            existing = rebuilt.get(norm)
            if existing is None:
                stats.setdefault('display_name', key)
                rebuilt[norm] = stats
                continue

            merged_rows += 1
            newer = (stats.get('last_updated') or '') > (existing.get('last_updated') or '')
            weeks = dict(existing.get('week_points') or {})
            for week, points in (stats.get('week_points') or {}).items():
                if week not in weeks or newer:
                    weeks[week] = points
            existing['week_points'] = weeks
            existing['total_points'] = sum(weeks.values())
            if newer:
                existing['display_name'] = stats.get('display_name') or key
                existing['last_updated'] = stats.get('last_updated') or existing.get('last_updated')

        if len(rebuilt) != len(standings) or set(rebuilt) != set(standings):
            entry['standings'] = rebuilt

    return merged_rows


# ── Sleeper login verification ───────────────────────────────────────────────
#
# A tournament can be opened to "anyone logged into Sleeper" instead of a fixed
# allowlist. The client holds the JWT that Sleeper's own login flow issued, and
# we check it with Sleeper rather than trusting what the client claims to be:
# the posted username is not evidence of anything.

SLEEPER_GRAPHQL_URL = "https://api.sleeper.app/graphql"
SLEEPER_TOKEN_CACHE_TTL_SECONDS = 300

# token -> (verified_at, {'user_id', 'display_name'} or None for a known-bad token)
_sleeper_token_cache = {}


def _sleeper_token_from_request():
    """Pull the Sleeper JWT off the request. Header first, body as a fallback."""
    header = request.headers.get('Authorization', '')
    if header:
        return header[7:].strip() if header.lower().startswith('bearer ') else header.strip()
    if request.is_json:
        body = request.get_json(silent=True) or {}
        return (body.get('sleeper_token') or '').strip() or None
    return None


def verify_sleeper_token(token):
    """
    Resolve a Sleeper JWT to its owner, or None if it is not valid.

    Sleeper checks the token before resolving any field, so querying `me` both
    validates it and tells us who it belongs to. Results are cached briefly —
    this runs on submission and on the available-tournaments listing, and we do
    not want a Sleeper round-trip on every page load.
    """
    if not token:
        return None

    cached = _sleeper_token_cache.get(token)
    if cached and (time.time() - cached[0]) < SLEEPER_TOKEN_CACHE_TTL_SECONDS:
        return cached[1]

    identity = None
    try:
        resp = requests.post(
            SLEEPER_GRAPHQL_URL,
            json={'query': 'query { me { user_id display_name } }'},
            headers={'Content-Type': 'application/json',
                     'x-platform': 'web',
                     'authorization': token},
            timeout=10,
        )
        if resp.status_code == 401:
            # Sleeper's verdict, not a failure to reach it: cache the rejection so a
            # stale token does not cost a round-trip on every request it makes.
            _sleeper_token_cache[token] = (time.time(), None)
            return None
        resp.raise_for_status()
        me = ((resp.json() or {}).get('data') or {}).get('me')
        if me and me.get('user_id'):
            identity = {'user_id': me.get('user_id'),
                        'display_name': me.get('display_name')}
    except Exception as e:
        # Could not get an answer from Sleeper. Deny, because a Sleeper outage must
        # not silently downgrade an open tournament to "anyone may submit" — but do
        # not cache it, so the next attempt retries rather than inheriting a blip.
        print(f"{datetime.datetime.now()} - Sleeper token verification failed: {e}")
        return None

    _sleeper_token_cache[token] = (time.time(), identity)
    return identity


def request_is_from_organiser():
    """True when the request carries a Sleeper token belonging to an organiser."""
    identity = verify_sleeper_token(_sleeper_token_from_request())
    if not identity:
        return False
    return (identity.get('display_name') or '').strip().lower() in ADMIN_SLEEPER_USERS


def week_awaiting_scoring(week):
    """True while some tournament still holds its lineups for that week.

    Asking the clock is not good enough. Sleeper rolls its own week on Tuesday,
    but the scoring pass does not run until Wednesday 06:00, so for most of a day
    and a half a week reads as past while its lineups sit there untouched —
    which is precisely when someone notices a wrong score and goes to correct it.
    Ask the data instead: if the lineups are still there, scoring has not run and
    an override will be picked up when it does.
    """
    for entry in tinyurl_data.values():
        if not isinstance(entry, dict):
            continue
        if entry.get('type') != 'multiweek_dfs':
            continue
        if entry.get('week') != week:
            continue
        if entry.get('user_submissions'):
            return True
    return False


def entry_is_sleeper_open(entry):
    """True when the entry admits any verified Sleeper login rather than a list."""
    return entry.get('access_mode') == 'sleeper'


def multiweek_progress(entry):
    """
    How far a multiweek tournament has got, as {'week': x, 'num_weeks': y}.

    Returns None for anything that is not a multiweek tournament with the fields
    needed to place it. The week is 1-based within the tournament, so a tournament
    starting in NFL week 7 and now on week 8 reads as week 2, not week 8. The final
    grace week can run one past the end, so clamp rather than report "5 of 4".
    """
    if entry.get('type') != 'multiweek_dfs':
        return None
    num_weeks = entry.get('num_weeks')
    current_week = entry.get('week')
    start_week = entry.get('start_week', current_week)
    if num_weeks is None or current_week is None or start_week is None:
        return None
    try:
        index = int(current_week) - int(start_week) + 1
        num_weeks = int(num_weeks)
    except (TypeError, ValueError):
        return None
    return {'week': max(1, min(index, num_weeks)), 'num_weeks': num_weeks}


def multiweek_end_week(entry):
    """
    The last NFL week a multiweek tournament actually plays, or None.

    Lifted out of clear_tinyurl_data, which was the only thing that knew it.
    That is how a finished tournament went on being offered: the cleanup could
    tell it was over, and nothing else could — not the listing that puts it on
    the DFS page, and not the route that takes a lineup for it.
    """
    if entry.get('type') != 'multiweek_dfs':
        return None
    num_weeks = entry.get('num_weeks')
    start_week = entry.get('start_week', entry.get('week'))
    if num_weeks is None or start_week is None:
        return None
    try:
        return int(start_week) + int(num_weeks) - 1
    except (TypeError, ValueError):
        return None


def multiweek_has_finished(entry):
    """
    Whether this tournament has played every week it was created for.

    True through the grace week — the one week it sits past its end so the final
    standings can still be read — until the Thursday pass removes it. During
    that week it is finished rather than running, and the distinction matters:
    the week it is sitting on is not one of its own and will never be scored,
    so a lineup filed against it would be thrown away with the entry.

    multiweek_progress clamps its index to num_weeks, so a tournament one week
    past the end still reads "7 of 7" there. This is the question that one
    cannot answer.
    """
    end_week = multiweek_end_week(entry)
    if end_week is None:
        return False
    try:
        return int(entry.get('week')) > end_week
    except (TypeError, ValueError):
        return False


def parse_deadline(value):
    """
    Normalize a submission deadline to an aware UTC datetime.
    Returns (datetime, None) or (None, error_message). Empty input is not an error.
    """
    if value in (None, ''):
        return None, None
    if not isinstance(value, str):
        return None, "deadline must be an ISO 8601 string"
    try:
        text = value.strip()
        if text.endswith('Z'):
            text = text[:-1] + '+00:00'
        parsed = datetime.datetime.fromisoformat(text)
    except (ValueError, TypeError):
        return None, "deadline must be an ISO 8601 datetime (e.g. 2026-09-10T17:00:00Z)"
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc), None


def reveal_is_pending(entry):
    """
    Whether this tournament's lineups are still meant to be secret.

    The reveal time has been stored and echoed since the feature was written
    and never once compared against the clock, so /tinyurl/<name>/data served
    every entrant's lineup to anyone who knew the tournament's name, whenever
    they asked. The results page hid them client-side, which is a courtesy
    rather than a rule — and its own admin override is a URL parameter plus a
    localStorage check, neither of which proves anything to the server.

    No reveal time means nothing to wait for.
    """
    parsed, _err = parse_deadline(entry.get('reveal'))
    if parsed is None:
        return False
    return datetime.datetime.now(datetime.timezone.utc) < parsed


def deadline_has_passed(entry):
    """Whether this entry's submission deadline is in the past."""
    parsed, _ = parse_deadline(entry.get('deadline'))
    if parsed is None:
        return False
    return datetime.datetime.now(datetime.timezone.utc) > parsed


def _localize_datetime(naive_dt, tz):
    """
    Localize a naive datetime to a timezone.
    Handles both zoneinfo (Python 3.9+) and pytz.
    
    Args:
        naive_dt: naive datetime object
        tz: timezone object (zoneinfo or pytz)
        
    Returns:
        timezone-aware datetime
    """
    # Check if it's pytz (has localize method)
    if hasattr(tz, 'localize'):
        return tz.localize(naive_dt)
    else:
        # zoneinfo or timezone - use replace
        return naive_dt.replace(tzinfo=tz)


# A DFS lineup is QB, RB, RB, WR, WR, WR, TE, FLEX, DST. The page builds exactly
# these nine slots and drops the empty ones when encoding, so an unfinished
# lineup arrives as a shorter list rather than as anything malformed.
DFS_LINEUP_SLOTS = 9


def _lineup_slot_tokens(lineup_data):
    """
    The per-slot tokens in an encoded lineup, or None if it cannot be read.

    Counts slots that were filled, not players we can identify: a manual entry
    encodes a name where a Sleeper id would go, and that slot is still filled.
    """
    if not lineup_data or '|' not in lineup_data:
        return None

    base64_data = lineup_data.split('|', 1)[1]
    if not base64_data:
        # Decoded fine, to nothing at all. That is zero slots, not unreadable.
        return []

    decoded_string = _decode_lineup_payload(base64_data)
    if not decoded_string:
        return None

    tokens = []
    for pair in decoded_string.split(','):
        pair = pair.strip()
        if not pair:
            continue
        if '-' in pair:
            token = pair.split('-', 1)[0].strip()
            # The first pair carries the "username:" prefix.
            if ':' in token:
                token = token.split(':')[-1].strip()
        elif ':' in pair:
            # The legacy "id:salary" form. A trailing colon with nothing after
            # it is the username prefix on an otherwise empty lineup, not a slot.
            head, tail = pair.split(':', 1)
            token = head.strip() if tail.strip() else ''
        else:
            token = pair
        if token:
            tokens.append(token)
    return tokens


def _decode_lineup_payload(base64_data):
    """
    The player list inside an encoded lineup, or None.

    The page compresses with LZString's compressToEncodedURIComponent, whose
    output is not always valid base64 — decoding it as base64 first fails
    outright for a good share of real lineups, so that is tried second rather
    than first. Each step gets its own guard: one raising must not stop the
    rest, which is how a URL-safe payload used to take the whole ladder down.
    """
    import base64
    import zlib

    def looks_like_a_lineup(text):
        return bool(text) and ('-' in text or ':' in text)

    try:
        import lzstring
        lzs = lzstring.LZString()
    except ImportError:
        try:
            from lz_string import LZString
            lzs = LZString()
        except ImportError:
            lzs = None

    standard = base64_data.replace('-', '+').replace('_', '/')
    standard += '=' * (-len(standard) % 4)
    padded = base64_data + '=' * (-len(base64_data) % 4)

    attempts = []
    if lzs is not None:
        attempts.append(lambda: lzs.decompressFromEncodedURIComponent(base64_data))
    attempts.append(lambda: base64.b64decode(padded).decode('utf-8'))
    attempts.append(lambda: base64.urlsafe_b64decode(padded).decode('utf-8'))
    if lzs is not None:
        attempts.append(lambda: lzs.decompressFromBase64(base64_data))
        attempts.append(lambda: lzs.decompressFromBase64(standard))
    attempts.append(lambda: zlib.decompress(base64.b64decode(padded)).decode('utf-8'))

    for attempt in attempts:
        try:
            decoded = attempt()
        except Exception:
            continue
        if looks_like_a_lineup(decoded):
            return decoded
    return None


# DFF spells the Rams, Commanders and Jaguars the way Sleeper does; nflverse
# does not. Three teams, and the whole of a fallback run's kickoff times.
TEAM_TO_NFLVERSE = {'LAR': 'LA', 'WSH': 'WAS', 'JAC': 'JAX'}


def schedule_weeks_by_date():
    """
    date -> week, from our own schedule.

    The one source that cannot disagree with itself. A row's week and its game
    date are otherwise filled from different places — the week from whatever
    Sleeper or DFF currently calls the week, the date from the slate being
    walked — and on 8 December those two disagreed.
    """
    by_date = {}
    for week, games in (nflverse_stats.nflverse_games or {}).items():
        for game in games or []:
            day = game.get('gameday')
            if day:
                by_date[str(day)] = int(week)
    return by_date


def correct_weeks_from_dates(rows):
    """
    Make every row's week the week its game date actually falls in.

    This is the invariant the store's key depends on. Rows are keyed
    "{id}_W{week}_D{date}", so a row carrying the right date and the wrong week
    does not collide with the right row — it sits beside it, and the store holds
    both. That is how 383 duplicates appeared: a fallback run on 8 December
    labelled rows week 14 while walking a slate whose dates were week 13's, and
    the schedule fill could not correct them because it only fills a date that
    is missing and these had one.

    Returns how many weeks were corrected. A date the schedule does not know is
    left alone — better an uncorrected row than a confidently wrong one.
    """
    by_date = schedule_weeks_by_date()
    if not by_date:
        return 0

    corrected = 0
    for row in rows:
        real = by_date.get(str(row.get('game_date') or ''))
        if real is None:
            continue
        try:
            if int(row.get('week') or 0) != real:
                row['week'] = real
                corrected += 1
        except (TypeError, ValueError):
            row['week'] = real
            corrected += 1
    return corrected


def drop_misdated_salaries():
    """
    Remove stored rows whose week disagrees with their game date.

    One-off repair for what is already in the store, and a standing guard: the
    rows it drops are the ones that duplicate a correct row rather than any
    row's only copy of a player. On the live store this matched 383 rows, every
    one of them from the data feed with no averages, against 833 correct rows
    from a logged-in scrape with them.

    Silent when the schedule has not loaded, since without it every row looks
    equally unverifiable.
    """
    global dfs_salaries_data

    by_date = schedule_weeks_by_date()
    if not by_date:
        return 0

    doomed = []
    for key, row in dfs_salaries_data.items():
        real = by_date.get(str(row.get('game_date') or ''))
        if real is None:
            continue
        try:
            if int(row.get('week') or 0) != real:
                doomed.append(key)
        except (TypeError, ValueError):
            doomed.append(key)

    for key in doomed:
        del dfs_salaries_data[key]
    if doomed:
        print(f"{datetime.datetime.now()} - Dropped {len(doomed)} DFS salary row(s) "
              f"whose week disagreed with their game date "
              f"({len(dfs_salaries_data)} kept)")
    return len(doomed)


def schedule_fixtures_by_team():
    """(week, team) -> the day that team plays, from our own schedule."""
    fixtures = {}
    for week, games in (nflverse_stats.nflverse_games or {}).items():
        for game in games:
            day = game.get('gameday')
            if not day:
                continue
            for side in ('home_team', 'away_team'):
                team = game.get(side)
                if team:
                    fixtures[(int(week), str(team))] = day
    return fixtures


def drop_duplicate_player_weeks():
    """
    Keep one stored row per player per week.

    A player plays once in a week, so two rows for the same player and the same
    week are two versions of one row and never two fixtures. The store keys
    rows "{id}_W{week}_D{date}", so a row with the wrong date does not overwrite
    the right one — it sits beside it, and both are served.

    That has now happened twice, from unrelated causes: a week that disagreed
    with its own date (383 rows, 8 December, see correct_weeks_from_dates), and
    a date taken from the slate page a row was read off rather than from the
    fixture (161 players holding two or three rows each, 16 December, every one
    of them from a run whose cookie had lapsed). Each cause was fixed where it
    arose. This guards the invariant itself, so that the next cause — and the
    rows already stored by this one — do not need a third repair.

    Of each group it keeps, in order of preference:

      1. the row whose date is the day the schedule gives that team that week,
      2. a row carrying the rolling averages, which only a logged-in page scrape
         has, over a feed row that has none,
      3. a row with a date over one without,
      4. failing all of those, the lowest key, so the choice is repeatable.

    Returns how many rows were dropped.
    """
    global dfs_salaries_data

    fixtures = schedule_fixtures_by_team()

    def week_of(row):
        try:
            return int(row.get('week') or 0)
        except (TypeError, ValueError):
            return 0

    groups = {}
    for key, row in dfs_salaries_data.items():
        week = week_of(row)
        if not week:
            # Without a week there is no player-week to be the second row of.
            continue
        sleeper_id = str(row.get('sleeper_id') or '')
        who = sleeper_id if sleeper_id.isdigit() else (row.get('name'), row.get('team'))
        groups.setdefault((who, week), []).append(key)

    def preference(key):
        row = dfs_salaries_data[key]
        team = TEAM_TO_NFLVERSE.get(row.get('team'), row.get('team'))
        scheduled = fixtures.get((week_of(row), str(team)))
        return (
            0 if scheduled and row.get('game_date') == scheduled else 1,
            0 if row.get('l5_avg') is not None else 1,
            0 if row.get('game_date') else 1,
            key,
        )

    doomed = []
    for keys in groups.values():
        if len(keys) < 2:
            continue
        keeper = min(keys, key=preference)
        doomed.extend(k for k in keys if k != keeper)

    for key in doomed:
        del dfs_salaries_data[key]
    if doomed:
        print(f"{datetime.datetime.now()} - Dropped {len(doomed)} duplicate DFS salary "
              f"row(s) — a player has one game a week "
              f"({len(dfs_salaries_data)} kept)")
    return len(doomed)


def fill_times_from_schedule(rows, week):
    """
    Give rows a game date and kickoff from our own schedule, by team.

    The slate feed carries no fixture at all — no date, no time, no week — so a
    fallback run has to get them elsewhere, and elsewhere is better anyway. The
    schedule is published in full before the week starts, where DFF fills its
    kickoff column as it gets round to it: on the week 11 slate it had 58 rows
    without one, and the whole of two games.

    nflverse writes a 24-hour clock in US Eastern, which is the same zone the
    scrape quotes, so the only conversion needed is of the spelling.

    Fills only what is missing, so a real scrape's own figures win. Returns how
    many rows were given a fixture.
    """
    games = nflverse_stats.nflverse_games.get(int(week)) or []
    by_team = {}
    for game in games:
        day, clock = game.get('gameday'), game.get('gametime')
        if not day or not clock:
            continue
        for side in ('home_team', 'away_team'):
            team = game.get(side)
            if team:
                by_team[str(team)] = (day, clock)

    if not by_team:
        return 0

    filled = 0
    for row in rows:
        team = row.get('team')
        fixture = by_team.get(TEAM_TO_NFLVERSE.get(team, team)) if team else None
        if not fixture:
            continue
        day, clock = fixture
        if not row.get('game_date'):
            row['game_date'] = day
        if not str(row.get('game_start_time') or '').strip():
            # "20:15" reads as the 24-hour time it is; parse_game_start handles
            # both spellings, and so does the frontend's.
            row['game_start_time'] = clock
            filled += 1
        if not row.get('week'):
            row['week'] = int(week)
    return filled


def upcoming_nfl_week(today=None):
    """
    The earliest week in our schedule that has not finished.

    For a fallback run only, and it exists because the feed carries no week at
    all. Without a week on any row the code falls through to asking Sleeper,
    whose answer has a rule of its own — before 7pm on a Thursday it reports
    the week just gone — so a week 11 slate was filed under week 10, where the
    kickoff lock and the tournaments would never look for it.

    The schedule has no such opinion: the week a slate belongs to is the week
    its games are in.
    """
    today = today or datetime.datetime.now().strftime('%Y-%m-%d')
    candidates = []
    for week, games in (nflverse_stats.nflverse_games or {}).items():
        days = [g.get('gameday') for g in games if g.get('gameday')]
        if days and max(days) >= today:
            candidates.append(int(week))
    return min(candidates) if candidates else None


def fill_kickoffs_from_schedule(rows):
    """
    Give every row a kickoff from our own schedule, each against its own week.

    The store holds more than one week at a time, so the week cannot be passed
    in; it is read off each row and the rows grouped by it. A row whose week is
    unknown is left for fill_missing_kickoffs, which needs no schedule.

    This is the better of the two fills and runs first. The schedule is
    published in full before a week starts, where DFF fills its kickoff column
    as it gets round to it — on week 11 it had 58 rows blank and two entire
    games — and copying between team-mates can only help when somebody in the
    game already knows. Run against the live week-11 feed, this gave all 360
    players a fixture and left none without.
    """
    by_week = {}
    for row in rows:
        week = row.get('week')
        if week:
            by_week.setdefault(int(week), []).append(row)
    return sum(fill_times_from_schedule(group, week)
               for week, group in by_week.items())


def fill_missing_kickoffs(rows):
    """
    Give every row a kickoff time, taken from another row for the same game.

    The salary scrape leaves `game_start_time` empty on a sizeable minority of
    rows — 144 of 478 in week 10, 30% — and it is not the obscure players
    either: the Cardinals' defence, Tre Tucker, Brock Bowers' team-mates. The
    time is not missing from the *slate*, only from those rows, so a team-mate
    in the same game almost always carries it. Measured over week 10, all 144
    were recoverable this way and not one of them ambiguously.

    This matters because of what the gap was costing. The kickoff check used to
    guess at an empty time from the day of the week — Sunday meant 1:00 PM ET,
    the earliest slate — so from 1 PM onwards every one of those players read as
    already playing. A lineup of 4:05 and 8:20 games was refused on a Sunday
    afternoon with "games have already started", and the page had let it be
    built because the browser's own fallback guesses late rather than early.
    Filling the time here settles it for both of them at once, with the real
    figure rather than either guess.

    The opponent's rows are a second source: in a week where neither side of a
    game carries a time there is nothing to recover, but one side usually does.

    Returns how many rows were filled. Mutates in place, because the caller
    holds these dicts in the global the API serves from.
    """
    def has_time(row):
        return bool(str(row.get('game_start_time') or '').strip())

    # A team plays once on a given date, so team-and-date names a game.
    known = {}
    for row in rows:
        if not has_time(row):
            continue
        team = row.get('team')
        date = row.get('game_date') or row.get('start_date')
        if team and date:
            known.setdefault((str(team), str(date)), str(row['game_start_time']).strip())

    filled = 0
    for row in rows:
        if has_time(row):
            continue
        date = row.get('game_date') or row.get('start_date')
        if not date:
            continue
        for team in (row.get('team'), row.get('opponent')):
            time = known.get((str(team), str(date))) if team else None
            if time:
                row['game_start_time'] = time
                filled += 1
                break
    return filled


def dfs_salary_rows(sleeper_id, week):
    """
    Every salary row held for this player in this week, across slates.

    Rows are keyed "{sleeper_id}_W{week}_D{game_date}" — the date was added
    when DFS gained support for the Thursday and Monday slates, because one
    week holds several of them. Three readers were left building the old
    "{sleeper_id}_W{week}" and so matched nothing at all, and the worst of
    them was the kickoff check below: every lookup missed, every player was
    skipped as unknown, and it reported every lineup clean. It had not
    actually blocked anything since that change.

    Matching on the prefix rather than reconstructing the key, because the
    caller does not know the game date — finding it is the point. The "_D"
    is required in the prefix so that player 1 cannot match player 10.
    """
    prefix = f"{sleeper_id}_W{week}"
    rows = [row for key, row in dfs_salaries_data.items()
            if key == prefix or key.startswith(f"{prefix}_D")]
    if rows:
        return rows

    # A defence has no numeric id, so the scrape keys its row by name and team
    # — "Bears_CHI_W7_D2026-10-22" — which no prefix built from the team code
    # can match. Falling back to the fields finds it.
    token = str(sleeper_id).upper()
    return [row for row in dfs_salaries_data.values()
            if str(row.get('sleeper_id', '')).upper() == token
            and row.get('week') == week]


def validate_lineup_is_complete(lineup_data):
    """
    Every slot filled. Returns (is_valid, error_message).

    Unlike the kickoff check this is not about timing, so it is not something
    anything may wave through: a lineup missing a player is not a lineup,
    whenever it is sent. An undecodable lineup is left to the checks that
    already deal with that rather than refused twice.
    """
    tokens = _lineup_slot_tokens(lineup_data)
    if tokens is None:
        return True, None

    if len(tokens) != DFS_LINEUP_SLOTS:
        missing = DFS_LINEUP_SLOTS - len(tokens)
        if missing > 0:
            return False, (f"Lineup is incomplete: {len(tokens)} of {DFS_LINEUP_SLOTS} "
                           f"slots filled, {missing} still empty")
        return False, (f"Lineup has too many players: {len(tokens)}, "
                       f"expected {DFS_LINEUP_SLOTS}")

    # Nine slots can be nine slots and still hold a player twice, and scoring
    # sums the list rather than the set — so a repeat counts double. It also
    # walks through the kickoff rule, which compares who is in a lineup and not
    # how many times: keeping a played player and duplicating him satisfies
    # "nothing was removed" while doubling his points.
    #
    # Sits here for the same reason the slot count does: a lineup holding one
    # player twice is not a lineup, whenever it arrives. The page cannot
    # produce one — selecting a rostered player
    # removes him rather than adding a second copy.
    repeated = sorted({t for t in tokens if tokens.count(t) > 1})
    if repeated:
        return False, (f"Lineup has the same player in more than one slot: "
                       f"{', '.join(repeated)}")
    return True, None


# What a stranger may see of a submission.
#
# An allowlist rather than a blocklist, so that the next field added inside
# user_submissions is private until somebody decides otherwise. The inverse —
# handing out the whole dict and remembering to remove things — is how this
# route came to publish every entrant's PIN.
PUBLIC_SUBMISSION_FIELDS = ('username', 'data', 'created_at', 'updated_at', 'update_count')


def public_user_submissions(entry, include_data=True):
    """
    Submissions with only the fields a public caller has any business seeing.

    `include_data` drops the lineups themselves, for before the reveal time.
    Who has submitted, and when, is not a secret — what they picked is.
    """
    fields = PUBLIC_SUBMISSION_FIELDS if include_data else tuple(
        f for f in PUBLIC_SUBMISSION_FIELDS if f != 'data')
    return {
        key: {field: sub.get(field) for field in fields if field in sub}
        for key, sub in (entry.get('user_submissions') or {}).items()
    }


# How many submissions back a lineup is kept.
#
# A short forensic backup, not an archive: it answers "what did they send
# before" during the week it was sent, and nothing more. The long-term record
# is the week's points in standings, which is already kept.
#
# Nothing prunes this on a timer because nothing has to. clear_tinyurl_data
# resets user_submissions wholesale at the weekly rollover, after that week has
# been scored, so the history goes with it — which is exactly the lifetime
# wanted. A single-week entry is deleted outright at the same point.
LINEUP_HISTORY_LIMIT = 10


def record_lineup_submission(user_submission, data, at):
    """
    Keep this submission in the entrant's short history, oldest first.

    Appended on every submission including the first, so the field holds what
    its name says and history[-1] is always what is stored under `data`. The
    alternative — pushing the outgoing lineup at overwrite time — makes each
    record's timestamp mean "when it was replaced", which is not what anybody
    reading a list of submissions expects.
    """
    history = list(user_submission.get('history') or [])
    history.append({'at': at, 'data': data})
    user_submission['history'] = history[-LINEUP_HISTORY_LIMIT:]


LINEUP_LOCK_MODES = ('full', 'unplayed')


def lineup_lock_mode(entry):
    """
    How strictly this tournament freezes a lineup once a game has begun.

    "full" — the default, and what an entry without the field gets — freezes
    the whole lineup as soon as any one of its players kicks off. "unplayed"
    freezes only the players who have actually played, leaving the rest
    editable. Anything unrecognised reads as "full": a typo in stored data
    should not quietly relax a rule.
    """
    mode = str(entry.get('lineup_lock') or 'full').strip().lower()
    return mode if mode in LINEUP_LOCK_MODES else 'full'


def validate_lineup_change(stored, incoming, week, mode='full'):
    """
    Whether this submission may replace what is already stored.

    One function for both modes so they cannot drift apart — which is the
    lesson of the kickoff check having sat dead for months while nothing
    existed to contradict it.

    Returns the same (is_valid, error_message, players_started) shape as the
    check it wraps, so the route and the page need no new error handling.
    """
    # Nothing stored yet: there is no edit to police, only an entry. Same in
    # both modes, and the same after an organiser has cleared a lineup.
    if not stored:
        return validate_lineup_players_not_started(incoming, week)

    if mode != 'unplayed':
        ok, why, started = validate_lineup_players_not_started(stored, week)
        if not ok:
            return False, f"Cannot overwrite lineup: {why}", started
        return validate_lineup_players_not_started(incoming, week)

    old = _lineup_slot_tokens(stored)
    new = _lineup_slot_tokens(incoming)
    if old is None or new is None:
        # Two lineups that cannot both be read cannot be compared. Falling back
        # to the strict rule rather than waving it through: a relaxation must
        # never end up more permissive than the thing it relaxes.
        return validate_lineup_change(stored, incoming, week, 'full')

    old_set, new_set = set(old), set(new)
    _ok, _why, started_old = validate_lineup_players_not_started(stored, week)

    # A player who has played cannot be dropped — that is the whole point of
    # freezing them.
    dropped = [p for p in started_old if p['sleeper_id'] not in new_set]
    if dropped:
        return False, ("Cannot remove a player whose game has started: "
                       f"{_player_names(dropped)}"), dropped

    added = new_set - old_set
    if added:
        _ok, _why, started_new = validate_lineup_players_not_started(incoming, week)
        started_added = [p for p in started_new if p['sleeper_id'] in added]
        if started_added:
            return False, ("Cannot add a player whose game has started: "
                           f"{_player_names(started_added)}"), started_added

    # Allowed, but still say who is frozen so the caller can report it.
    return True, None, started_old


def _player_names(players):
    return ', '.join(
        f"{p.get('name') or p.get('sleeper_id')}"
        + (f" ({p['team']})" if p.get('team') else '')
        for p in players
    )


def validate_lineup_players_not_started(lineup_data, week=None):
    """
    Validate that no players in the lineup have started their games yet.
    Uses EST/EDT timezone for game times (NFL games are typically in ET).

    `week` overrides the one in the payload, and callers handling a submission
    must pass it. The week is what every salary lookup is keyed on, so taking it
    from the submitted string let anyone defeat this check by relabelling a
    lineup: "99|<payload>" missed every row, skipped every player as unknown,
    and passed. Scoring never consulted that number — it uses the entry's own
    week — so the relabelled lineup still counted for the real one.

    Deliberately not a mismatch check. Between Sleeper's Tuesday rollover and
    the Wednesday scoring pass an entry still holds the previous week, which is
    the gap week_awaiting_scoring exists for, so refusing a disagreement would
    turn honest submissions away.

    Args:
        lineup_data: String in format "week|base64_encoded_string"
        week: the week to judge against; None trusts the payload

    Returns:
        tuple: (is_valid: bool, error_message: str or None, players_started: list)
    """
    import base64
    from datetime import datetime, time as dt_time, timezone, timedelta
    
    global dfs_salaries_data
    
    try:
        # Get current time in EST/EDT (Eastern Time)
        # EST is UTC-5, EDT is UTC-4 (daylight saving)
        try:
            # Try to use zoneinfo (Python 3.9+)
            from zoneinfo import ZoneInfo
            et_tz = ZoneInfo('America/New_York')
        except ImportError:
            # Fallback: use pytz (handles DST properly)
            try:
                import pytz
                et_tz = pytz.timezone('America/New_York')
            except ImportError:
                # Last resort: use fixed UTC-5 offset (EST)
                # Note: This doesn't handle DST, but is better than nothing
                et_tz = timezone(timedelta(hours=-5))
        
        current_time_et = datetime.now(et_tz)
        
        # Parse the data string (format: "week|base64_encoded_string")
        if '|' not in lineup_data:
            return False, "Invalid lineup data format. Expected 'week|base64_data'", []
        
        parts = lineup_data.split('|', 1)
        if len(parts) != 2:
            return False, "Invalid lineup data format. Expected 'week|base64_data'", []
        
        week_str = parts[0]
        # The caller's week wins. See the note above about why.
        if week is not None:
            week_str = str(week)
        base64_data = parts[1]
        
        # Decode the payload into the player list.
        #
        # Through the shared helper, which the completeness check already used.
        # This function had its own ladder that tried raw base64 first and gave
        # up when that failed — and compressToEncodedURIComponent output is not
        # base64, so a good share of real lineups never got past it.
        sleeper_ids = []
        decoded_string = _decode_lineup_payload(base64_data)
        if decoded_string is None:
            # Nothing can be checked about a lineup that cannot be read. Letting
            # it through is deliberate — refusing every submission the moment the
            # encoding changes would lock everyone out — but it is the one
            # remaining way past this check, so it is logged loudly.
            import logging
            logger = logging.getLogger(__name__)
            logger.warning(
                "Could not decode lineup payload, kickoff check skipped. "
                f"Length {len(base64_data)}, first 40 chars: {base64_data[:40]}"
            )
            return True, None, []

        try:
            # Parse player list
            # Format can be:
            # - "sleeper_id:salary,sleeper_id:salary,..." 
            # - "sleeper_id-salary,sleeper_id-salary,..."
            # - "username:sleeper_id-salary,sleeper_id-salary,..." (with username prefix)
            
            # Strip a username prefix, if there is one.
            if ':' in decoded_string:
                head, rest = decoded_string.split(':', 1)
                head = head.strip()
                # A purely numeric head is a sleeper_id in the "id:salary" form
                # rather than a handle, so the string is already a player list.
                # Anything else is a username and gets dropped.
                #
                # This used to test isalpha(), which is false for any handle
                # carrying a digit — "Ringside1981", "52Ravens". Their prefix
                # was left in place, the first pair parsed as the handle, and
                # that player went unchecked.
                player_list = decoded_string if head.isdigit() else rest
            else:
                player_list = decoded_string
            
            player_pairs = player_list.split(',')
            
            for pair in player_pairs:
                # Handle both colon and dash delimiters
                if ':' in pair:
                    sleeper_id = pair.split(':')[0].strip()
                elif '-' in pair:
                    sleeper_id = pair.split('-')[0].strip()
                else:
                    continue
                
                # Numeric ids are players; a team code is the defence slot.
                # Scoring has always counted both (see NFL_TEAM_CODES in
                # calculate_dfs_points_from_lineup), while this check took only
                # the numeric ones — so a defence that had already played was
                # never frozen and could be swapped for one that had not, with
                # the new one scoring.
                if sleeper_id and sleeper_id.isdigit():
                    sleeper_ids.append(sleeper_id)
                elif sleeper_id and sleeper_id.upper() in NFL_TEAM_CODES:
                    sleeper_ids.append(sleeper_id.upper())
        except Exception as e:
            # If base64 decoding fails, we can't validate player game times
            # This might be compressed data or a different format
            # Log the error but don't block the request - just skip validation
            import logging
            logger = logging.getLogger(__name__)
            logger.warning(f"Could not decode base64 lineup data for validation: {str(e)}. Base64 data (first 100 chars): {base64_data[:100] if 'base64_data' in locals() else 'N/A'}. Skipping game time validation.")
            # Return True to allow the request through without validation
            return True, None, []
        
        if not sleeper_ids:
            # No valid players found, but don't block - might be a different format
            import logging
            logger = logging.getLogger(__name__)
            logger.warning(f"No sleeper_ids extracted from lineup data. Decoded string: {decoded_string[:100] if 'decoded_string' in locals() else 'N/A'}")
            return True, None, []
        
        import logging
        logger = logging.getLogger(__name__)
        logger.info(f"Validating lineup with {len(sleeper_ids)} players for week {week_str}: {sleeper_ids}")
        
        # Check each player's game status
        players_started = []
        
        for sleeper_id in sleeper_ids:
            # Look up player in dfs_salaries_data
            week = int(week_str) if week_str.isdigit() else None
            if week is None:
                continue
            
            rows = dfs_salary_rows(sleeper_id, week)

            if not rows:
                # Genuinely unknown to us — a manual entry, or a player the
                # scrape missed. Nothing can be said about their kickoff, so
                # they are skipped rather than guessed at.
                import logging
                logger = logging.getLogger(__name__)
                logger.warning(f"Player {sleeper_id} (week {week}) not in dfs_salaries_data — kickoff not checked for them")
                continue

            # A player can be held against more than one slate. The earliest
            # kickoff is the one that locks them, so a later slate's row cannot
            # wave through a game that has already been played.
            player_data = min(
                rows,
                key=lambda row: row.get('game_date') or row.get('start_date') or '9999-99-99'
            )
            
            # Check if game has started
            game_date_str = player_data.get('game_date') or player_data.get('start_date')
            game_start_time_str = player_data.get('game_start_time', '')
            game_day = player_data.get('game_day', '')  # e.g., "Monday", "Sunday"
            
            import logging
            logger = logging.getLogger(__name__)
            logger.debug(f"Validating player {sleeper_id}: game_date={game_date_str}, game_start_time={game_start_time_str}, game_day={game_day}")
            
            if not game_date_str:
                # No game date, skip validation
                logger.debug(f"Player {sleeper_id} has no game_date, skipping validation")
                continue
            
            # Parse game date
            try:
                game_date = datetime.strptime(game_date_str, '%Y-%m-%d').date()
            except:
                continue
            
            # Parse game start time (format: "1:00PM", "4:05PM", etc.)
            #
            # An unreadable time means the kickoff is unknown, and unknown is
            # skipped — the same answer this function already gives a player it
            # holds no row for at all, a few lines above. It used to guess from
            # the day of the week instead, and "Sunday" meant the 1:00 PM slate:
            # from one o'clock onwards, every player whose row the scrape left
            # without a time read as already playing, whatever time they really
            # kicked off. That refused whole lineups of 4:05 and 8:20 games on a
            # Sunday afternoon. fill_missing_kickoffs now recovers the real time
            # from a team-mate in the same game, so this path is reached only
            # when nothing in the slate knows when the game is.
            game_datetime_et = None
            if game_start_time_str and game_start_time_str != 'Unknown':
                try:
                    # Parse time like "1:00PM" or "4:05PM" (assumed to be ET)
                    time_str = game_start_time_str.replace('PM', '').replace('AM', '').strip()
                    hour, minute = map(int, time_str.split(':'))
                    
                    # Adjust for PM/AM
                    if 'PM' in game_start_time_str and hour != 12:
                        hour += 12
                    elif 'AM' in game_start_time_str and hour == 12:
                        hour = 0
                    
                    game_time = dt_time(hour=hour, minute=minute)
                    game_datetime_naive = datetime.combine(game_date, game_time)
                    # Assume game time is in ET - use helper to handle pytz vs zoneinfo
                    game_datetime_et = _localize_datetime(game_datetime_naive, et_tz)
                except Exception:
                    logger.warning(
                        f"Player {sleeper_id} has an unreadable kickoff "
                        f"({game_start_time_str!r}) — not checked for them"
                    )
                    continue
            else:
                logger.warning(
                    f"Player {sleeper_id} (week {week}) has no kickoff time in the "
                    f"slate — not checked for them"
                )
                continue
            
            # Check if game has started (compare in ET timezone)
            import logging
            logger = logging.getLogger(__name__)
            logger.info(f"Comparing times for player {sleeper_id}: current_time_et={current_time_et}, game_datetime_et={game_datetime_et}, has_started={game_datetime_et and current_time_et >= game_datetime_et}")
            
            if game_datetime_et and current_time_et >= game_datetime_et:
                player_name = player_data.get('name', sleeper_id)
                logger.info(f"Player {sleeper_id} ({player_name}) game has started - adding to reject list")
                players_started.append({
                    'sleeper_id': sleeper_id,
                    'name': player_name,
                    'team': player_data.get('team', ''),
                    'game_date': game_date_str,
                    'game_start_time': game_start_time_str or 'Unknown'
                })
        
        if players_started:
            player_names = [f"{p['name']} ({p['team']})" for p in players_started]
            error_msg = f"Lineup contains players whose games have already started: {', '.join(player_names)}"
            return False, error_msg, players_started
        
        return True, None, []
        
    except Exception as e:
        return False, f"Error validating lineup: {str(e)}", []


@app.route('/tinyurl/create', methods=['POST'])
def create_tinyurl():
    """
    Create a new TinyURL entry with multiple user entries in a single request.
    
    Request body:
    {
        "name": "league_name",
        "week": 10,
        "entries": [
            {"name": "user1", "data": "10|compressed..."},
            {"name": "user2", "data": null}
        ]
    }
    
    Returns:
        JSON response with created entry information
    """
    global tinyurl_data
    
    try:
        data = request.json
        if not data:
            return jsonify({"error": "Request body is required"}), 400
        
        name = data.get('name')
        week = data.get('week')
        entries = data.get('entries')
        
        # Validate required fields
        if not name:
            return jsonify({"error": "name is required"}), 400
        if week is None:
            return jsonify({"error": "week is required"}), 400
        if not isinstance(week, int):
            return jsonify({"error": "week must be an integer"}), 400
        if not entries:
            return jsonify({"error": "entries is required"}), 400
        if not isinstance(entries, list):
            return jsonify({"error": "entries must be an array"}), 400
        if len(entries) == 0:
            return jsonify({"error": "entries array cannot be empty"}), 400
        
        # Validate name length (max 20 chars)
        if len(name) > 20:
            return jsonify({"error": "name cannot exceed 20 characters"}), 400
        
        # Normalize name for case-insensitive storage
        normalized_name = normalize_tinyurl_name(name)
        
        # Check if we already have 10 entries
        if len(tinyurl_data) >= 10:
            return jsonify({"error": "Maximum of 10 entries reached. Finished entries are cleared Thursday at 09:00 UTC."}), 400
        
        # Check if name already exists (case-insensitive)
        if normalized_name in tinyurl_data:
            return jsonify({"error": f"Name '{name}' already exists. Use a different name or update the existing entry."}), 400
        
        # Extract all usernames and validate entries
        allowed_names = []
        normalized_allowed_names = set()  # Track normalized names for case-insensitive duplicate detection
        entries_with_data = []
        
        for entry in entries:
            if not isinstance(entry, dict):
                return jsonify({"error": "Each entry must be an object"}), 400
            
            entry_name = entry.get('name')
            entry_data = entry.get('data')
            
            if not entry_name:
                return jsonify({"error": "Each entry must have a 'name' field"}), 400
            if 'data' not in entry:
                return jsonify({"error": "Each entry must have a 'data' field (can be null)"}), 400
            
            # Normalize entry name for case-insensitive duplicate detection
            normalized_entry_name = normalize_tinyurl_name(entry_name)
            
            # Add to allowed_names (case-insensitive duplicate detection)
            # Keep the first occurrence's case for display
            if normalized_entry_name not in normalized_allowed_names:
                allowed_names.append(entry_name)
                normalized_allowed_names.add(normalized_entry_name)
            
            # Track entries with data (even if duplicate, we want to process the data)
            if entry_data is not None:
                if not isinstance(entry_data, str):
                    return jsonify({"error": "entry data must be a string or null"}), 400
                # Use the original entry_name from allowed_names if it's a duplicate
                # Find the matching name from allowed_names (case-insensitive)
                matching_name = entry_name
                for allowed_name in allowed_names:
                    if normalize_tinyurl_name(allowed_name) == normalized_entry_name:
                        matching_name = allowed_name
                        break
                entries_with_data.append({
                    'name': matching_name,  # Use the name from allowed_names to maintain consistency
                    'data': entry_data
                })
        
        # Get entry type (default to 'single' for backward compatibility)
        entry_type = data.get('type', 'single')
        if entry_type not in ['single', 'multiweek_dfs']:
            return jsonify({"error": "type must be 'single' or 'multiweek_dfs'"}), 400
        
        # Create the entry
        current_time = datetime.datetime.now().isoformat()
        tinyurl_entry = {
            'name': name,  # Store original case
            'data': None,  # Will be set if any entries have data
            'created_at': current_time,
            'allowed_names': allowed_names,
            'week': week,
            'type': entry_type,
            'user_submissions': {}
        }
        
        # Initialize standings for multiweek_dfs entries
        if entry_type == 'multiweek_dfs':
            tinyurl_entry['standings'] = {}
        
        # Process entries with data (validation removed for bulk creation)
        entries_added = 0
        latest_data = None
        latest_updated_by = None
        
        for entry in entries_with_data:
            entry_name = entry['name']
            entry_data_value = entry['data']
            normalized_entry_name = normalize_tinyurl_name(entry_name)
            
            # Add to user_submissions
            tinyurl_entry['user_submissions'][normalized_entry_name] = {
                'username': entry_name,  # Store original case
                'data': entry_data_value,
                'created_at': current_time,
                'update_count': 1,
                'updated_at': current_time
            }
            
            entries_added += 1
            latest_data = entry_data_value
            latest_updated_by = entry_name
        
        # Set main data to latest entry's data (if any)
        if latest_data:
            tinyurl_entry['data'] = latest_data
            tinyurl_entry['updated_at'] = current_time
            tinyurl_entry['updated_by'] = latest_updated_by
        
        # Store the entry
        tinyurl_data[normalized_name] = tinyurl_entry
        
        # Save to persistent storage
        save_tinyurl_data()
        
        # Build response
        response = {
            "name": name,
            "week": week,
            "created_at": current_time,
            "total_entries": len(tinyurl_data),
            "entries_added": entries_added,
            "allowed_names": allowed_names
        }
        
        return jsonify(response), 200
            
    except Exception as e:
        print(f"Error creating TinyURL: {e}")
        return jsonify({"error": str(e)}), 500


@app.route('/tinyurl/<name>/data', methods=['GET'])
def get_tinyurl_data(name):
    """
    Get stored data by entry name.
    If a username is provided, returns data only for that specific user.
    If the entry has a PIN, it must be provided as a query parameter to access the data.
    Use action=results to bypass PIN requirements for results display.
    
    Args:
        name: The name of the stored entry
        username: Optional query parameter - if provided, returns data only for that username
        pin: Optional query parameter - required if entry/user has a PIN (unless action=results)
        action: Optional query parameter - set to "results" to bypass PIN requirements for results display
    
    Returns:
        JSON response with stored data or error message. Returns no data if PIN is required but missing/incorrect.
    """
    global tinyurl_data
    
    # Normalize name for case-insensitive lookup
    normalized_name = normalize_tinyurl_name(name)
    
    if normalized_name not in tinyurl_data:
        return jsonify({"error": f"Data with name '{name}' not found"}), 404
    
    entry = tinyurl_data[normalized_name]
    
    # Get optional query parameters
    username = request.args.get('username')
    provided_pin = request.args.get('pin')
    action = request.args.get('action')
    
    # Check if action=results (bypasses PIN requirements for results display)
    is_results_view = action == 'results'
    
    # If username is provided, return data for that specific user
    if username:
        normalized_username = normalize_tinyurl_name(username)
        user_submissions = entry.get('user_submissions', {})
        
        if normalized_username not in user_submissions:
            # Get list of available usernames for debugging
            available_usernames = [user_data.get('username', key) for key, user_data in user_submissions.items()]
            return jsonify({
                "name": entry.get('name', name),
                "username": username,
                "data": None,
                "message": f"No data found for username '{username}'",
                "available_usernames": available_usernames if available_usernames else []
            }), 200
        
        user_data = user_submissions[normalized_username]

        # A verified Sleeper login identifies the owner at least as well as the
        # PIN does: the lineup is filed under a display name, and the account
        # behind it is the one thing a stranger cannot simply type.
        #
        # This used to be accepted only on Sleeper-gated entries, on the reasoning
        # that an allowlist holds names anyone could claim. But a multiweek
        # tournament stops being Sleeper-gated the moment its field locks after
        # the first week, so the proof the entrant logged in with quietly stopped
        # working a week into every tournament that used it. The token is checked
        # against the name the lineup was filed under either way, so how the
        # tournament admits people has no bearing on whether it is theirs.
        # Only worth asking Sleeper when a PIN would otherwise be demanded: verifying
        # costs a round-trip, and nothing else here depends on the answer.
        owns_via_sleeper_login = False
        if 'pin' in user_data and not is_results_view:
            identity = verify_sleeper_token(_sleeper_token_from_request())
            if identity:
                identity_name = normalize_tinyurl_name(identity.get('display_name') or '')
                owns_via_sleeper_login = bool(identity_name) and identity_name == normalized_username

        # Check if this user's submission has a PIN (unless results view bypasses it)
        if 'pin' in user_data and not is_results_view and not owns_via_sleeper_login:
            user_pin = user_data.get('pin')
            if not provided_pin:
                return jsonify({
                    "name": entry.get('name', name),
                    "username": username,
                    "data": None,
                    "pin_required": True,
                    "message": "PIN required to access this user's data"
                }), 200
            
            # Validate PIN format
            provided_pin = str(provided_pin).strip()
            if not provided_pin.isdigit() or len(provided_pin) < 2 or len(provided_pin) > 8:
                return jsonify({
                    "name": entry.get('name', name),
                    "username": username,
                    "data": None,
                    "pin_required": True,
                    "message": "Invalid PIN format"
                }), 200
            
            # Check if PIN matches
            if provided_pin != user_pin:
                return jsonify({
                    "name": entry.get('name', name),
                    "username": username,
                    "data": None,
                    "pin_required": True,
                    "message": "Incorrect PIN"
                }), 200
        
        # Return user-specific data
        return jsonify({
            "name": entry.get('name', name),
            "username": user_data.get('username', username),
            "data": user_data.get('data'),
            "created_at": user_data.get('created_at'),
            "updated_at": user_data.get('updated_at'),
            "update_count": user_data.get('update_count', 0),
            "week": entry.get('week')
        }), 200
    
    # No username provided - return main entry data (existing behavior)
    # Check if entry has a PIN (stored in user_submissions)
    # We need to check all user submissions to see if any have a PIN
    user_submissions = entry.get('user_submissions', {})
    stored_pins = set()
    
    # Collect all stored PINs from user submissions
    for user_data in user_submissions.values():
        if 'pin' in user_data:
            stored_pins.add(user_data.get('pin'))
    
    entry_has_pin = len(stored_pins) > 0
    
    # If entry has a PIN, validate it (unless results view bypasses it)
    if entry_has_pin and not is_results_view:
        if not provided_pin:
            # PIN required but not provided - return no data
            return jsonify({
                "name": entry.get('name', name),
                "data": None,
                "pin_required": True,
                "message": "PIN required to access this data"
            }), 200
        
        # Validate PIN format
        provided_pin = str(provided_pin).strip()
        if not provided_pin.isdigit() or len(provided_pin) < 2 or len(provided_pin) > 8:
            return jsonify({
                "name": entry.get('name', name),
                "data": None,
                "pin_required": True,
                "message": "Invalid PIN format"
            }), 200
        
        # Check if PIN matches any stored PIN
        if provided_pin not in stored_pins:
            # PIN doesn't match any stored PIN - return no data
            return jsonify({
                "name": entry.get('name', name),
                "data": None,
                "pin_required": True,
                "message": "Incorrect PIN"
            }), 200
    
    # Lineups stay in until the reveal time, for everybody but the organiser.
    #
    # The organiser check costs a verified Sleeper lookup, so it is only made
    # when there is actually a reveal to wait for — after it passes, this route
    # behaves exactly as it always has.
    withhold_lineups = reveal_is_pending(entry) and not request_is_from_organiser()

    # Use original name from entry if stored, otherwise use the provided name
    display_name = entry.get('name', name)
    response = {
        "name": display_name,
        "data": None if withhold_lineups else entry.get('data'),
        "created_at": entry.get('created_at')
    }
    if withhold_lineups:
        # Said out loud, so a page can show "hidden until reveal" rather than
        # an empty grid it cannot explain.
        response['reveal_pending'] = True
    
    # Include allowed_names if present (created via /create/empty)
    if 'allowed_names' in entry:
        response['allowed_names'] = entry['allowed_names']
    
    # Include week if present
    if 'week' in entry:
        response['week'] = entry['week']
    
    # Include reveal if present
    if 'reveal' in entry:
        response['reveal'] = entry['reveal']
    
    # Include type if present
    if 'type' in entry:
        response['type'] = entry['type']
    
    # Include update info if present
    if 'updated_at' in entry:
        response['updated_at'] = entry['updated_at']
    if 'updated_by' in entry:
        response['updated_by'] = entry['updated_by']
    
    # Projected, not copied. This route has no authentication at all and
    # ?action=results skips even the PIN prompt, so it was handing every
    # entrant's PIN — and would have handed out their whole edit history — to
    # anybody who knew the tournament's name. `data` stays: serving it is what
    # the results view is for.
    if 'user_submissions' in entry:
        response['user_submissions'] = public_user_submissions(
            entry, include_data=not withhold_lineups)
    
    return jsonify(response), 200


@app.route('/tinyurl/<name>/details', methods=['GET'])
def get_tinyurl_details(name):
    """
    Get detailed submission information for an entry.
    Shows all allowed names and their submission status with update counts.
    
    Args:
        name: The name of the stored entry
    
    Returns:
        JSON response with detailed submission information or error message
    """
    global tinyurl_data
    
    # Normalize name for case-insensitive lookup
    normalized_name = normalize_tinyurl_name(name)
    
    if normalized_name not in tinyurl_data:
        return jsonify({"error": f"Data with name '{name}' not found"}), 404
    
    entry = tinyurl_data[normalized_name]
    # Use original name from entry if stored, otherwise use the provided name
    display_name = entry.get('name', name)
    response = {
        "name": display_name,
        "created_at": entry.get('created_at')
    }
    
    # Include week if present
    if 'week' in entry:
        response['week'] = entry['week']

    # Include type if present
    response['type'] = entry.get('type', 'single')

    # Include multiweek fields if present
    if 'num_weeks' in entry:
        response['num_weeks'] = entry['num_weeks']
    if 'start_week' in entry:
        response['start_week'] = entry['start_week']

    # Include reveal if present
    if 'reveal' in entry:
        response['reveal'] = entry['reveal']

    if 'type' in entry:
        response['type'] = entry['type']

    response['access_mode'] = entry.get('access_mode', 'allowlist')
    # So the manage page can show and change it.
    response['lineup_lock'] = lineup_lock_mode(entry)
    progress = multiweek_progress(entry)
    if progress:
        response['tournament_week'] = progress['week']
        response['num_weeks'] = progress['num_weeks']
        # progress clamps to num_weeks, so its week alone cannot say whether the
        # tournament is on its last week or past it.
        response['finished'] = multiweek_has_finished(entry)
    if 'deadline' in entry:
        response['deadline'] = entry['deadline']
        response['deadline_passed'] = deadline_has_passed(entry)

    # Get allowed names
    allowed_names = entry.get('allowed_names', [])
    if allowed_names:
        response['allowed_names'] = allowed_names
        
        # Build submission details for each allowed name
        submissions = {}
        user_submissions = entry.get('user_submissions', {})
        
        for username in allowed_names:
            # Normalize username for case-insensitive lookup in user_submissions
            normalized_username = normalize_tinyurl_name(username)
            if normalized_username in user_submissions:
                user_data = user_submissions[normalized_username]
                # Use original username from allowed_names for display
                submissions[username] = {
                    "has_submitted": True,
                    "update_count": user_data.get('update_count', 0),
                    "created_at": user_data.get('created_at'),
                    "updated_at": user_data.get('updated_at')
                }
            else:
                submissions[username] = {
                    "has_submitted": False,
                    "update_count": 0
                }
        
        response['submissions'] = submissions
    elif entry_is_sleeper_open(entry):
        # No allowlist to enumerate: the entrants are whoever has actually
        # submitted, so report them from the submissions themselves.
        response['allowed_names'] = []
        response['submissions'] = {
            user_data.get('username', normalized_username): {
                "has_submitted": user_data.get('data') is not None,
                "update_count": user_data.get('update_count', 0),
                "created_at": user_data.get('created_at'),
                "updated_at": user_data.get('updated_at'),
            }
            for normalized_username, user_data in entry.get('user_submissions', {}).items()
        }
    else:
        # Entry created via old /create method (no allowed_names)
        response['allowed_names'] = []
        response['submissions'] = {}
    
    # Include overall update info if present
    if 'updated_at' in entry:
        response['updated_at'] = entry['updated_at']
    if 'updated_by' in entry:
        response['updated_by'] = entry['updated_by']
    
    return jsonify(response), 200


@app.route('/tinyurl/<username>/available', methods=['GET'])
def get_tinyurls_by_username(username):
    """
    Get all TinyURL entry names where the username is in the allowed_names list.
    Includes a flag indicating if each entry already has data.
    
    Args:
        username: The username to search for
    
    Returns:
        JSON response with list of TinyURL entries with metadata
    """
    global tinyurl_data
    
    # Normalize username for case-insensitive comparison
    normalized_username = normalize_tinyurl_name(username)

    # Sleeper-gated entries have no allowlist to match on, so they are offered to
    # any caller presenting a token we can verify. Verified once here rather than
    # per entry — this runs on every DFS page load.
    sleeper_identity = verify_sleeper_token(_sleeper_token_from_request())
    identity_name = normalize_tinyurl_name(
        (sleeper_identity or {}).get('display_name') or '')

    matching_entries = []
    for entry_name, entry_data in tinyurl_data.items():
            allowed_names = entry_data.get('allowed_names', [])
            # Case-insensitive comparison: normalize all allowed names and compare
            normalized_allowed_names = [normalize_tinyurl_name(n) for n in allowed_names]
            is_sleeper_open = entry_is_sleeper_open(entry_data) and sleeper_identity is not None

            # A finished tournament stays on this list, carrying `finished` so
            # each caller can do the right thing with it. Both read this one
            # endpoint: the DFS page turns it into "add team to league" buttons
            # and must leave a finished tournament out, while the results page
            # turns it into "load from your leagues" and must keep it, which is
            # what the grace week is for. Dropping it here served the first and
            # broke the second.

            if is_sleeper_open or normalized_username in normalized_allowed_names:
                # Use original name from entry if stored, otherwise use entry_name
                display_name = entry_data.get('name', entry_name)

                # An open entry keys submissions by the verified Sleeper display
                # name, which need not equal the username in the path.
                lookup_username = normalized_username
                if is_sleeper_open:
                    lookup_username = normalize_tinyurl_name(
                        sleeper_identity.get('display_name') or username)

                user_submissions = entry_data.get('user_submissions', {})
                
                # Check if this specific username has data in user_submissions
                # If user_submissions exists and has this username, check their data
                # Otherwise, fall back to main entry data
                user_has_data = False
                has_pin = False
                if lookup_username in user_submissions:
                    user_data = user_submissions[lookup_username]
                    user_has_data = user_data.get('data') is not None
                    # Check if THIS specific username has a PIN
                    has_pin = 'pin' in user_data
                else:
                    # Fall back to main entry data if no user-specific data
                    user_has_data = entry_data.get('data') is not None
                    # No user-specific submission, so no PIN
                    has_pin = False
                
                entry_info = {
                    "name": display_name,
                    "has_data": user_has_data,
                    "has_pin": has_pin,
                    # Whether this caller's login alone opens the lineup, which no
                    # longer depends on how the tournament admits people. Without
                    # it the page cannot tell a lineup it can open from one it
                    # cannot, and offers a PIN box for a lineup that has no PIN.
                    "can_open_with_login": bool(identity_name) and identity_name == lookup_username,
                }

                # Whether the stored lineup is already frozen by a kickoff.
                #
                # The rule lives in validate_lineup_players_not_started and is
                # enforced on submit. Reporting it here as well lets the page say
                # so before a lineup is built, instead of taking one and refusing
                # it with an alert — and keeps the answer in one place, which is
                # the whole lesson of this check having been dead for months.
                #
                # Only set when players were actually identified as started: the
                # same call returns False for a lineup it could not read, and that
                # is not a lock.
                # In "unplayed" mode a started player freezes only himself, so
                # `locked` — which means "a submission will be refused outright"
                # — stays false while any slot can still change. It goes true
                # again once every slot has played, because then the only
                # lineups left either change nothing or drop somebody.
                entry_info['locked'] = False
                entry_info['lineup_lock'] = lineup_lock_mode(entry_data)
                if user_has_data:
                    stored_lineup = (user_submissions.get(lookup_username) or {}).get('data') \
                        or entry_data.get('data')
                    if stored_lineup:
                        _ok, _why, started = validate_lineup_players_not_started(
                            stored_lineup, entry_data.get('week'))
                        if started:
                            # Reported in both modes: the page says who is
                            # frozen whether or not the whole lineup is.
                            entry_info['locked_by'] = [
                                {'name': p.get('name'), 'team': p.get('team')}
                                for p in started
                            ]
                            if entry_info['lineup_lock'] == 'unplayed':
                                slots = _lineup_slot_tokens(stored_lineup) or []
                                entry_info['locked'] = bool(slots) and len(started) >= len(set(slots))
                            else:
                                entry_info['locked'] = True
                # Include week if present
                if 'week' in entry_data:
                    entry_info['week'] = entry_data['week']
                if is_sleeper_open:
                    entry_info['access_mode'] = 'sleeper'
                    entry_info['submit_as'] = sleeper_identity.get('display_name')
                progress = multiweek_progress(entry_data)
                if progress:
                    entry_info['tournament_week'] = progress['week']
                    entry_info['num_weeks'] = progress['num_weeks']
                    entry_info['finished'] = multiweek_has_finished(entry_data)
                if 'deadline' in entry_data:
                    entry_info['deadline'] = entry_data['deadline']
                    entry_info['deadline_passed'] = deadline_has_passed(entry_data)
                matching_entries.append(entry_info)
    
    return jsonify({
        "username": username,
        "entries": matching_entries,
        "count": len(matching_entries)
    }), 200


@app.route('/tinyurl/count', methods=['GET'])
def get_tinyurl_count():
    """
    Get the count of current TinyURL entries.
    
    Returns:
        JSON response with count and max capacity
    """
    global tinyurl_data
    
    return jsonify({
        "count": len(tinyurl_data),
        "max_entries": 10,
        "remaining": 10 - len(tinyurl_data)
    }), 200


@app.route('/tinyurl/list', methods=['GET'])
def list_tinyurls():
    """
    List all stored entries.
    
    Returns:
        JSON response with all stored entries
    """
    global tinyurl_data
    
    entries = []
    for name, data in tinyurl_data.items():
        # Use original name from entry if stored, otherwise use the key
        display_name = data.get('name', name)
        entry_info = {
            "name": display_name,
            "created_at": data['created_at'],
            "has_data": data.get('data') is not None
        }
        
        # Include week if present
        if 'week' in data:
            entry_info['week'] = data['week']
        
        # Include reveal if present
        if 'reveal' in data:
            entry_info['reveal'] = data['reveal']
        
        # Include allowed_names if present
        if 'allowed_names' in data:
            entry_info['allowed_names'] = data['allowed_names']

        entry_info['access_mode'] = data.get('access_mode', 'allowlist')
        progress = multiweek_progress(data)
        if progress:
            entry_info['tournament_week'] = progress['week']
            entry_info['num_weeks'] = progress['num_weeks']
            entry_info['finished'] = multiweek_has_finished(data)
        if 'deadline' in data:
            entry_info['deadline'] = data['deadline']
            entry_info['deadline_passed'] = deadline_has_passed(data)
        
        # Include user_submissions count if present
        if 'user_submissions' in data:
            entry_info['user_submissions_count'] = len(data['user_submissions'])
        
        # Include update info if present
        if 'updated_at' in data:
            entry_info['updated_at'] = data['updated_at']
        if 'updated_by' in data:
            entry_info['updated_by'] = data['updated_by']
        
        entries.append(entry_info)
    
    return jsonify({
        "total_entries": len(entries),
        "entries": entries
    }), 200


@app.route('/tinyurl/<name>/entrants/<username>', methods=['DELETE'])
def remove_tinyurl_entrant(name, username):
    """
    Remove an entrant from a tournament.

    Covers two cases the organiser has no other way to handle: someone who joined
    an open tournament and wants out, and a guillotine format where the field
    shrinks each week. Both need the user gone from the allowlist so they cannot
    submit again; they differ over the record, so past scores are kept by default.

    Query params:
        purge_standings: "true" to also erase their accumulated points. Use for a
                         withdrawal; leave off for an elimination, where the weeks
                         already played should still show.

    Returns:
        JSON describing what was removed
    """
    global tinyurl_data

    normalized_name = normalize_tinyurl_name(name)
    normalized_username = normalize_tinyurl_name(username)

    if normalized_name not in tinyurl_data:
        return jsonify({"error": f"TinyURL '{name}' not found"}), 404

    entry = tinyurl_data[normalized_name]
    purge_standings = request.args.get('purge_standings', '').strip().lower() in ('1', 'true', 'yes')

    removed_from = []

    # Drop from the allowlist so the tournament no longer appears for them.
    allowed_names = entry.get('allowed_names', [])
    remaining = [n for n in allowed_names if normalize_tinyurl_name(n) != normalized_username]
    if len(remaining) != len(allowed_names):
        entry['allowed_names'] = remaining
        removed_from.append('allowed_names')

    # Drop any lineup they have in for the current week.
    user_submissions = entry.get('user_submissions', {})
    if normalized_username in user_submissions:
        del user_submissions[normalized_username]
        removed_from.append('user_submissions')

    # Standings are keyed by display name rather than the normalized key.
    standings = entry.get('standings', {})
    standings_key = next(
        (k for k in standings if normalize_tinyurl_name(k) == normalized_username), None)
    if standings_key is not None and purge_standings:
        del standings[standings_key]
        removed_from.append('standings')

    if not removed_from:
        return jsonify({"error": f"'{username}' is not an entrant in '{name}'"}), 404

    save_tinyurl_data()
    print(f"{datetime.datetime.now()} - Removed entrant '{username}' from '{name}' "
          f"(removed from: {', '.join(removed_from)})")

    return jsonify({
        "name": entry.get('name', name),
        "removed": username,
        "removed_from": removed_from,
        "standings_kept": standings_key is not None and not purge_standings,
        "remaining_entrants": entry.get('allowed_names', []),
    }), 200


@app.route('/tinyurl/<name>/entrants/<username>/lineup', methods=['DELETE'])
def clear_tinyurl_entrant_lineup(name, username):
    """
    Clear one entrant's lineup for the current week, leaving everything else alone.

    An organiser needs this when a lineup can no longer be corrected by its owner:
    once any of its players has kicked off, /add refuses to overwrite it. Clearing
    puts the entrant back to not having submitted, so they can enter a fresh lineup
    through the ordinary flow.

    Deliberately narrow: the entrant stays on the allowlist, and standings from
    earlier weeks are untouched. Only this week's lineup goes, which does mean the
    week scores as nothing unless they submit again.

    Organiser-only, and not blocked once games have started — that is exactly when
    it is needed.
    """
    global tinyurl_data

    if not request_is_from_organiser():
        return jsonify({"error": "This action is for tournament organisers only."}), 403

    normalized_name = normalize_tinyurl_name(name)
    normalized_username = normalize_tinyurl_name(username)

    if normalized_name not in tinyurl_data:
        return jsonify({"error": f"TinyURL '{name}' not found"}), 404

    entry = tinyurl_data[normalized_name]
    user_submissions = entry.get('user_submissions', {})

    if normalized_username not in user_submissions:
        return jsonify({"error": f"'{username}' has no lineup in '{name}'"}), 404

    user_data = user_submissions[normalized_username]
    if user_data.get('data') is None:
        return jsonify({"error": f"'{username}' has no lineup to clear in '{name}'"}), 404

    # Drop the lineup itself and the marks of having submitted it, but keep the
    # entrant's place: their PIN still identifies them for the next submission.
    user_data['data'] = None
    user_data['update_count'] = 0
    for field in ('updated_at', 'updated_by'):
        user_data.pop(field, None)
    # created_at and pin stay: they describe the entrant, not the lineup, and the
    # PIN is what lets them open and replace the submission they are about to make.

    save_tinyurl_data()
    print(f"{datetime.datetime.now()} - Cleared lineup for '{username}' in '{name}'")

    return jsonify({
        "name": entry.get('name', name),
        "cleared": user_data.get('username', username),
        "standings_kept": True,
        "still_an_entrant": True,
    }), 200


@app.route('/tinyurl/<name>', methods=['DELETE'])
def delete_tinyurl(name):
    """
    Delete a stored entry by name.
    
    Args:
        name: The name of the stored entry to delete
    
    Returns:
        JSON response indicating success or error
    """
    global tinyurl_data
    
    # Normalize name for case-insensitive lookup
    normalized_name = normalize_tinyurl_name(name)
    
    if normalized_name not in tinyurl_data:
        return jsonify({"error": f"Data with name '{name}' not found"}), 404
    
    del tinyurl_data[normalized_name]
    return jsonify({
        "message": f"Entry '{name}' deleted successfully",
        "remaining_entries": len(tinyurl_data)
    }), 200


@app.route('/tinyurl/create/empty', methods=['POST'])
def create_empty_tinyurl():
    """
    Create an empty TinyURL entry, open either to a fixed list of usernames or
    to anyone with a verified Sleeper login.
    
    Request body:
    {
        "name": "unique_name",
        "names": ["username1", "username2", "username3"],  // allowlist mode only
        "access_mode": "allowlist" | "sleeper",            // Optional, default allowlist
        "deadline": "2026-09-10T17:00:00.000Z",            // Optional, ISO 8601 UTC
        "week": 8,
        "reveal": "2025-11-10T14:30:00.000Z"  // Optional, ISO 8601 UTC format
    }
    
    In "sleeper" mode the names list is not used: entry is gated on a Sleeper
    token the backend verifies, so no allowlist is stored.
    
    Returns:
        JSON response with created entry or error message
    """
    global tinyurl_data
    
    try:
        data = request.json
        if not data:
            return jsonify({"error": "Request body is required"}), 400
        
        name = data.get('name')
        allowed_names = data.get('names', [])
        week = data.get('week')
        reveal = data.get('reveal')
        entry_type = data.get('type', 'single')
        num_weeks_raw = data.get('num_weeks')
        access_mode = (data.get('access_mode') or 'allowlist').strip().lower()
        deadline_raw = data.get('deadline')

        if not name:
            return jsonify({"error": "name is required"}), 400
        if access_mode not in ('allowlist', 'sleeper'):
            return jsonify({"error": "access_mode must be 'allowlist' or 'sleeper'"}), 400

        deadline_dt, deadline_error = parse_deadline(deadline_raw)
        if deadline_error:
            return jsonify({"error": deadline_error}), 400

        if access_mode == 'sleeper':
            # No allowlist to validate: entry is gated on a verified Sleeper login.
            allowed_names = []
        elif not isinstance(allowed_names, list):
            return jsonify({"error": "names must be a list"}), 400
        elif not allowed_names:
            return jsonify({"error": "names list cannot be empty"}), 400
        if entry_type not in ['single', 'multiweek_dfs']:
            return jsonify({"error": "type must be 'single' or 'multiweek_dfs'"}), 400

        num_weeks = None
        if entry_type == 'multiweek_dfs':
            if num_weeks_raw is None:
                return jsonify({"error": "num_weeks is required for multiweek_dfs"}), 400
            try:
                num_weeks = int(num_weeks_raw)
                if not (2 <= num_weeks <= 18):
                    return jsonify({"error": "num_weeks must be between 2 and 18"}), 400
            except (ValueError, TypeError):
                return jsonify({"error": "num_weeks must be an integer"}), 400
        
        # Normalize name for case-insensitive storage
        normalized_name = normalize_tinyurl_name(name)
        
        # Check if we already have 10 entries
        if len(tinyurl_data) >= 10:
            return jsonify({"error": "Maximum of 10 entries reached. Finished entries are cleared Thursday at 09:00 UTC."}), 400
        
        # Check if name already exists (case-insensitive)
        if normalized_name in tinyurl_data:
            return jsonify({"error": f"Name '{name}' already exists. Use a different name or update the existing entry."}), 400
        
        # Store empty entry with allowed names, week, reveal, and type
        # Use normalized name as key, but keep original name and allowed_names in data
        entry_data = {
            'name': name,  # Store original case
            'data': None,  # No data yet
            'created_at': datetime.datetime.now().isoformat(),
            'allowed_names': allowed_names,  # Keep original case for display
            'access_mode': access_mode,
            'type': entry_type,
            'user_submissions': {}
        }
        
        if week is not None:
            entry_data['week'] = week
        
        if reveal is not None:
            entry_data['reveal'] = reveal

        if deadline_dt is not None:
            entry_data['deadline'] = deadline_dt.isoformat().replace('+00:00', 'Z')
        
        # Initialize standings for multiweek_dfs entries
        if entry_type == 'multiweek_dfs':
            entry_data['standings'] = {}
            entry_data['num_weeks'] = num_weeks
            if week is not None:
                entry_data['start_week'] = week

        tinyurl_data[normalized_name] = entry_data

        # Save to persistent storage
        save_tinyurl_data()

        response = {
            "name": name,
            "allowed_names": allowed_names,
            "access_mode": access_mode,
            "created_at": tinyurl_data[normalized_name]['created_at'],
            "total_entries": len(tinyurl_data)
        }

        if week is not None:
            response['week'] = week

        if reveal is not None:
            response['reveal'] = reveal

        if 'deadline' in entry_data:
            response['deadline'] = entry_data['deadline']

        if num_weeks is not None:
            response['num_weeks'] = num_weeks

        return jsonify(response), 200

    except Exception as e:
        print(f"Error creating empty TinyURL: {e}")
        return jsonify({"error": str(e)}), 500


@app.route('/tinyurl/<name>/standings', methods=['GET'])
def get_tinyurl_standings(name):
    """
    Get standings for a multiweek_dfs TinyURL entry.
    
    Args:
        name: The name of the TinyURL entry
    
    Returns:
        JSON response with standings sorted by total points (descending)
    """
    global tinyurl_data
    
    normalized_name = normalize_tinyurl_name(name)
    
    if normalized_name not in tinyurl_data:
        return jsonify({"error": f"TinyURL entry '{name}' not found"}), 404
    
    entry = tinyurl_data[normalized_name]
    entry_type = entry.get('type', 'single')
    
    if entry_type != 'multiweek_dfs':
        return jsonify({"error": f"Entry '{name}' is not a multiweek_dfs type entry"}), 400
    
    standings = entry.get('standings', {})
    
    # Convert to list and sort by total_points (descending)
    standings_list = []
    for username, stats in standings.items():
        standings_list.append({
            'username': standings_display_name(username, stats),
            'total_points': stats.get('total_points', 0.0),
            'week_points': stats.get('week_points', {}),
            'last_updated': stats.get('last_updated')
        })
    
    # Sort by total_points descending
    standings_list.sort(key=lambda x: x['total_points'], reverse=True)
    
    return jsonify({
        'name': entry.get('name', name),
        'type': entry_type,
        'standings': standings_list,
        'count': len(standings_list)
    }), 200


@app.route('/tinyurl/<name>/recalc', methods=['POST'])
def recalc_tinyurl_standings(name):
    """
    Recalculate standings for a multiweek_dfs TinyURL entry.
    This recalculates points for all users and all weeks based on current lineup data.
    
    Args:
        name: The name of the TinyURL entry
    
    Returns:
        JSON response indicating success or error
    """
    global tinyurl_data
    
    normalized_name = normalize_tinyurl_name(name)
    
    if normalized_name not in tinyurl_data:
        return jsonify({"error": f"TinyURL entry '{name}' not found"}), 404
    
    entry = tinyurl_data[normalized_name]
    entry_type = entry.get('type', 'single')
    
    if entry_type != 'multiweek_dfs':
        return jsonify({"error": f"Entry '{name}' is not a multiweek_dfs type entry"}), 400
    
    # Initialize standings if not exists
    if 'standings' not in entry:
        entry['standings'] = {}
    
    user_submissions = entry.get('user_submissions', {})
    entry_week = entry.get('week')
    current_time = datetime.datetime.now().isoformat()

    players_points = None
    if entry_week is not None:
        try:
            players_points = fetch_sleeper_matchup_points(entry_week)
        except Exception as e:
            print(f"{datetime.datetime.now()} - Error fetching Sleeper matchup data for week {entry_week}: {e}")
            return jsonify({"error": f"Failed to fetch matchup data for week {entry_week}: {str(e)}"}), 500

    # Recalculate points for all users and all weeks
    for normalized_username, user_data in user_submissions.items():
        username = user_data.get('username', normalized_username)
        lineup_data = user_data.get('data')

        standings_entry = standings_bucket(entry, username, current_time)

        if lineup_data and entry_week is not None:
            print(f"{datetime.datetime.now()} - Calculating points for '{username}' in week {entry_week}...")
            week_points = calculate_dfs_points_from_lineup(lineup_data, entry_week, players_points)
            standings_entry['week_points'][str(entry_week)] = week_points
            print(f"{datetime.datetime.now()} - ✓ '{username}' total: {week_points} points")
        else:
            if entry_week is not None:
                standings_entry['week_points'][str(entry_week)] = 0.0
        
        # Recalculate total points
        standings_entry['total_points'] = sum(standings_entry['week_points'].values())
        standings_entry['last_updated'] = current_time
    
    # Save to persistent storage
    save_tinyurl_data()
    
    return jsonify({
        "message": f"Standings recalculated for '{name}'",
        "timestamp": current_time
    }), 200


@app.route('/points-overrides/week/<int:week>', methods=['GET'])
def get_points_overrides_for_week(week):
    """
    Organiser-set points for this week, as {sleeper_id: points}.

    Deliberately ungated: the DFS results page shows these to whoever is looking
    at a lineup, not only to the organiser who set them.
    """
    return jsonify({
        "week": week,
        "overrides": {
            v['sleeper_id']: v['points']
            for v in points_overrides.values()
            if isinstance(v, dict) and v.get('week') == week
        },
    }), 200


@app.route('/points-overrides', methods=['POST'])
def set_points_override():
    """
    State a player's points for a week, above every other source.

    Only bites on a week that has not been scored yet: scoring wipes the lineups
    it read, so a settled week can no longer be recomputed from them. Setting one
    for a past week is refused rather than stored where it could never apply.

    Request body: {"sleeper_id": "3161", "week": 2, "points": 6.3}
    """
    global points_overrides

    if not request_is_from_organiser():
        return jsonify({"error": "This action is for tournament organisers only."}), 403

    data = request.json or {}
    sleeper_id = str(data.get('sleeper_id') or '').strip()
    week = data.get('week')
    points = data.get('points')

    if not sleeper_id:
        return jsonify({"error": "sleeper_id is required"}), 400
    # A defence is keyed by its team code, everyone else by a numeric id; anything
    # else is a typo that would sit in the store matching nothing.
    if not (sleeper_id.isdigit() or sleeper_id.upper() in NFL_TEAM_CODES):
        return jsonify({"error": f"'{sleeper_id}' is not a player id or team code"}), 400
    if not isinstance(week, int):
        return jsonify({"error": "week must be a whole number"}), 400
    # 0 and negative are both legitimate scores, so test the type, not the value.
    if isinstance(points, bool) or not isinstance(points, (int, float)):
        return jsonify({"error": "points must be a number"}), 400

    try:
        current_week = FantasyDataScraper().get_league_week()
    except Exception:
        current_week = None
    # Refuse only a week nothing can still act on. A week that reads as past but
    # whose lineups are still waiting to be scored is the one case where setting
    # an override matters most, and it used to be the one case that was blocked.
    if (current_week is not None and week < int(current_week)
            and not week_awaiting_scoring(week)):
        return jsonify({
            "error": f"week {week} has already been scored and its lineups cleared, "
                     f"so an override there would never apply",
            "current_week": int(current_week),
        }), 400

    identity = verify_sleeper_token(_sleeper_token_from_request()) or {}
    points_overrides[f"{sleeper_id}_{week}"] = {
        "sleeper_id": sleeper_id,
        "week": week,
        "points": float(points),
        "set_by": identity.get('display_name'),
        "set_at": datetime.datetime.now().isoformat(),
    }
    save_points_overrides()
    print(f"{datetime.datetime.now()} - Points override set: {sleeper_id} week {week} = {points}")

    return jsonify({
        "sleeper_id": sleeper_id,
        "week": week,
        "points": float(points),
        "applies": "when this week is scored, and on the results page now",
    }), 200


@app.route('/points-overrides/<sleeper_id>/<int:week>', methods=['DELETE'])
def delete_points_override(sleeper_id, week):
    """Drop an override, returning the player to the ordinary sources."""
    global points_overrides

    if not request_is_from_organiser():
        return jsonify({"error": "This action is for tournament organisers only."}), 403

    key = f"{sleeper_id}_{week}"
    if key not in points_overrides:
        return jsonify({"error": f"no override for {sleeper_id} in week {week}"}), 404

    removed = points_overrides.pop(key)
    save_points_overrides()
    print(f"{datetime.datetime.now()} - Points override removed: {sleeper_id} week {week}")

    return jsonify({"removed": removed}), 200


@app.route('/tinyurl/<name>/set-points', methods=['POST'])
def set_tinyurl_points(name):
    """
    Manually set points for a user for a specific week in a multiweek_dfs TinyURL entry.

    Organiser-only: this rewrites a tournament's standings directly, and was
    reachable by anyone until now.
    
    Request body:
    {
        "username": "user1",
        "week": 17,
        "points": 125.5
    }
    
    Args:
        name: The name of the TinyURL entry
    
    Returns:
        JSON response indicating success or error
    """
    global tinyurl_data

    if not request_is_from_organiser():
        return jsonify({"error": "This action is for tournament organisers only."}), 403
    
    normalized_name = normalize_tinyurl_name(name)
    
    if normalized_name not in tinyurl_data:
        return jsonify({"error": f"TinyURL entry '{name}' not found"}), 404
    
    entry = tinyurl_data[normalized_name]
    entry_type = entry.get('type', 'single')
    
    if entry_type != 'multiweek_dfs':
        return jsonify({"error": f"Entry '{name}' is not a multiweek_dfs type entry"}), 400
    
    data = request.json
    if not data:
        return jsonify({"error": "Request body is required"}), 400
    
    username = data.get('username')
    week = data.get('week')
    points = data.get('points')
    
    if not username:
        return jsonify({"error": "username is required"}), 400
    if week is None:
        return jsonify({"error": "week is required"}), 400
    if not isinstance(week, int):
        return jsonify({"error": "week must be an integer"}), 400
    if points is None:
        return jsonify({"error": "points is required"}), 400
    try:
        points = float(points)
    except (ValueError, TypeError):
        return jsonify({"error": "points must be a number"}), 400
    
    # Initialize standings if not exists
    if 'standings' not in entry:
        entry['standings'] = {}
    
    current_time = datetime.datetime.now().isoformat()
    
    standings_entry = standings_bucket(entry, username, current_time)

    standings_entry['week_points'][str(week)] = points
    
    # Recalculate total points
    standings_entry['total_points'] = sum(standings_entry['week_points'].values())
    standings_entry['last_updated'] = current_time
    
    # Save to persistent storage
    save_tinyurl_data()
    
    return jsonify({
        "message": f"Points set for user '{username}' for week {week}",
        "username": username,
        "week": week,
        "points": points,
        "total_points": standings_entry['total_points'],
        "timestamp": current_time
    }), 200


@app.route('/tinyurl/<tinyurl_name>/add', methods=['POST'])
def add_to_tinyurl(tinyurl_name):
    """
    Add data to an existing TinyURL entry.
    Only allowed usernames (from the names list) can add data.
    
    Request body:
    {
        "name": "username",
        "data": "8|MIQwTgdi...",
        "pin": "1234",  # Optional: 2-8 digit PIN code (numbers only)
    }
    
    Args:
        tinyurl_name: The name of the TinyURL entry to add data to
    
    Returns:
        JSON response indicating success or error
    """
    global tinyurl_data
    
    try:
        data = request.json
        if not data:
            return jsonify({"error": "Request body is required"}), 400
        
        username = data.get('name')
        url_data = data.get('data')
        pin = data.get('pin')
        # `skip_validation` used to be read here and bypassed the kickoff rule.
        # It carried no authentication, so posting it defeated the lock outright.
        # An organiser who needs to place a lineup after kickoff clears the
        # entrant's lineup instead, which is organiser-gated and leaves a trace.
        # Any such key in the body is now ignored.
        
        # `name` is only required for allowlist entries; a Sleeper-gated entry takes
        # the submitter's identity from the verified token instead, so the check
        # happens after we know which kind of entry this is.
        if not url_data:
            return jsonify({"error": "data is required"}), 400
        
        # Validate PIN if provided (2-8 digits, numbers only)
        if pin is not None:
            if not isinstance(pin, str) and not isinstance(pin, int):
                return jsonify({"error": "pin must be a string or number"}), 400
            
            pin_str = str(pin).strip()
            if not pin_str.isdigit():
                return jsonify({"error": "pin must contain only numbers"}), 400
            
            if len(pin_str) < 2 or len(pin_str) > 8:
                return jsonify({"error": "pin must be between 2 and 8 digits"}), 400
            
            pin = pin_str  # Store as string
        
        # Normalize names for case-insensitive lookup and comparison
        normalized_tinyurl_name = normalize_tinyurl_name(tinyurl_name)
        normalized_username = normalize_tinyurl_name(username)
        
        # Check if TinyURL entry exists
        if normalized_tinyurl_name not in tinyurl_data:
            return jsonify({"error": f"TinyURL '{tinyurl_name}' not found"}), 404
        
        entry = tinyurl_data[normalized_tinyurl_name]

        # A deadline applies whichever way the entry gates its entrants. This is a
        # separate, earlier cutoff than the kickoff check further down: it closes
        # submissions at a time the organiser chose, not when the games start.
        if deadline_has_passed(entry):
            return jsonify({
                "error": "The submission deadline for this tournament has passed",
                "deadline": entry.get('deadline'),
            }), 403

        # A tournament that has played all its weeks takes nothing further. It
        # lingers for a grace week so the final standings can be read, and
        # during that week it was still accepting lineups for a week it does
        # not own and will never score — they were discarded along with the
        # entry when the Thursday pass removed it.
        if multiweek_has_finished(entry):
            return jsonify({
                "error": "This tournament has finished — all "
                         f"{entry.get('num_weeks')} weeks have been played.",
                "finished": True,
            }), 403

        if entry_is_sleeper_open(entry):
            # Open entry: identity comes from a Sleeper token we verify, never from
            # the posted name, so the submission is attributed to the real account.
            identity = verify_sleeper_token(_sleeper_token_from_request())
            if not identity:
                return jsonify({
                    "error": "This tournament is open to Sleeper accounts only. "
                             "Connect your Sleeper account and try again.",
                }), 401
            username = identity.get('display_name') or username
            normalized_username = normalize_tinyurl_name(username)
        else:
            if not username:
                return jsonify({"error": "name is required"}), 400

            # Check if entry has allowed_names (created via /create/empty)
            allowed_names = entry.get('allowed_names', [])
            if not allowed_names:
                # Entry was created via /create (old method), cannot use /add endpoint
                return jsonify({"error": f"TinyURL '{tinyurl_name}' was not created with allowed names. Use /tinyurl/create to update."}), 400

            # Check if username is in allowed_names (case-insensitive comparison)
            normalized_allowed_names = [normalize_tinyurl_name(n) for n in allowed_names]
            if normalized_username not in normalized_allowed_names:
                return jsonify({"error": "Not allowed username"}), 401
        
        # A short lineup is invalid whenever it arrives, by whoever sends it.
        is_complete, incomplete_msg = validate_lineup_is_complete(url_data)
        if not is_complete:
            return jsonify({"error": incomplete_msg}), 400

        # Initialize user_submissions if it doesn't exist
        if 'user_submissions' not in entry:
            entry['user_submissions'] = {}
        
        # The kickoff rule, in whichever mode this tournament is set to.
        #
        # The week comes from the entry, never from the submission: it is what
        # every salary lookup keys on, so reading it off the payload let a
        # relabelled lineup miss every row and pass.
        existing_data = (entry['user_submissions'].get(normalized_username) or {}).get('data')
        is_valid, error_msg, players_started = validate_lineup_change(
            existing_data, url_data, entry.get('week'), lineup_lock_mode(entry))
        if not is_valid:
            return jsonify({
                "error": error_msg,
                "players_started": players_started,
            }), 400
        
        current_time = datetime.datetime.now().isoformat()
        
        # Check if this is the user's first submission (use normalized username as key)
        if normalized_username not in entry['user_submissions']:
            # First submission - create entry with created_at and update_count = 1
            # Use normalized_username as key for case-insensitive lookups
            user_submission_data = {
                'username': username,  # Store original case for display
                'data': url_data,
                'created_at': current_time,
                'update_count': 1,
                'updated_at': current_time
            }
            # Store PIN if provided
            if pin:
                user_submission_data['pin'] = pin
            record_lineup_submission(user_submission_data, url_data, current_time)
            entry['user_submissions'][normalized_username] = user_submission_data
        else:
            # Subsequent submission - increment update_count
            user_submission = entry['user_submissions'][normalized_username]
            user_submission['data'] = url_data
            user_submission['update_count'] = user_submission.get('update_count', 0) + 1
            user_submission['updated_at'] = current_time
            # Update username if case changed
            user_submission['username'] = username
            # Update PIN if provided (can be set or changed)
            if pin:
                user_submission['pin'] = pin
            record_lineup_submission(user_submission, url_data, current_time)
        
        # Update main entry data (keep latest submission or aggregate as needed)
        entry['data'] = url_data
        entry['updated_at'] = current_time
        entry['updated_by'] = username  # Keep original case for display
        
        # Save to persistent storage
        save_tinyurl_data()
        
        return jsonify({
            "message": f"Data added to '{tinyurl_name}' successfully",
            "name": tinyurl_name,
            "updated_by": username,
            "updated_at": entry['updated_at'],
            "update_count": entry['user_submissions'][normalized_username]['update_count'],
            "created_at": entry['user_submissions'][normalized_username].get('created_at')
        }), 200
            
    except Exception as e:
        print(f"Error adding data to TinyURL: {e}")
        return jsonify({"error": str(e)}), 500


@app.route('/admin/tinyurl/<name>/settings', methods=['POST'])
def set_tinyurl_settings(name):
    """
    Change a tournament's settings after it has been created.

    The first endpoint to do so — everything else about an entry is fixed at
    creation and afterwards touched only by the weekly cleanup. Under /admin/
    deliberately: the before_request hook gates every route under that prefix,
    and tests/test_admin_gating.py walks the URL map, so this arrives gated and
    covered rather than relying on an inline check being remembered.

    Request body: {"lineup_lock": "full" | "unplayed"}
    """
    global tinyurl_data

    normalized = normalize_tinyurl_name(name)
    entry = tinyurl_data.get(normalized)
    if entry is None:
        return jsonify({"error": f"Data with name '{name}' not found"}), 404

    data = request.json or {}
    if 'lineup_lock' not in data:
        # A body with nothing recognised in it is a mistake, not a no-op: a
        # typo should not look like a saved setting.
        return jsonify({"error": "Nothing to change. Send lineup_lock."}), 400

    mode = str(data.get('lineup_lock') or '').strip().lower()
    if mode not in LINEUP_LOCK_MODES:
        return jsonify({
            "error": f"lineup_lock must be one of {', '.join(LINEUP_LOCK_MODES)}"
        }), 400

    # Written out even when it is the default, so reading the stored JSON during
    # a dispute shows a decision rather than an absence.
    entry['lineup_lock'] = mode
    save_tinyurl_data()
    print(f"{datetime.datetime.now()} - Set lineup_lock={mode} on '{name}'")

    return jsonify({"name": entry.get('name', name), "lineup_lock": mode}), 200


@app.route('/admin/tinyurl/<name>/history', methods=['GET'])
def get_tinyurl_history(name):
    """
    Each entrant's recent submissions for the week in progress.

    Separate from /admin/tinyurl/<name>/data, which returns the raw submission
    dict including PINs — the manage page has no business holding those to draw
    a timeline. Newest first, since that is the order it is read in.
    """
    entry = tinyurl_data.get(normalize_tinyurl_name(name))
    if entry is None:
        return jsonify({"error": f"Data with name '{name}' not found"}), 404

    entrants = {}
    for sub in (entry.get('user_submissions') or {}).values():
        entrants[sub.get('username') or '?'] = {
            "update_count": sub.get('update_count', 0),
            "history": list(reversed(sub.get('history') or [])),
        }

    return jsonify({
        "name": entry.get('name', name),
        "week": entry.get('week'),
        "limit": LINEUP_HISTORY_LIMIT,
        "entrants": entrants,
    }), 200


@app.route('/admin/tinyurl/<name>/data', methods=['GET'])
def admin_get_tinyurl_data(name):
    """
    Admin endpoint to get TinyURL entry data, bypassing all PIN requirements.
    Returns all data including user_submissions without requiring any PINs.
    
    Args:
        name: The name of the stored entry
        username: Optional query parameter - if provided, returns data only for that username
    
    Returns:
        JSON response with stored data (bypasses PIN checks)
    """
    global tinyurl_data
    
    # Normalize name for case-insensitive lookup
    normalized_name = normalize_tinyurl_name(name)
    
    if normalized_name not in tinyurl_data:
        return jsonify({"error": f"Data with name '{name}' not found"}), 404
    
    entry = tinyurl_data[normalized_name]
    
    # Get optional username parameter
    username = request.args.get('username')
    
    # If username is provided, return data for that specific user (bypass PIN)
    if username:
        normalized_username = normalize_tinyurl_name(username)
        user_submissions = entry.get('user_submissions', {})
        
        if normalized_username not in user_submissions:
            # Get list of available usernames for debugging
            available_usernames = [user_data.get('username', key) for key, user_data in user_submissions.items()]
            return jsonify({
                "name": entry.get('name', name),
                "username": username,
                "data": None,
                "message": f"No data found for username '{username}'",
                "available_usernames": available_usernames if available_usernames else []
            }), 200
        
        user_data = user_submissions[normalized_username]
        
        # Return user-specific data (PIN bypassed for admin)
        return jsonify({
            "name": entry.get('name', name),
            "username": user_data.get('username', username),
            "data": user_data.get('data'),
            "created_at": user_data.get('created_at'),
            "updated_at": user_data.get('updated_at'),
            "update_count": user_data.get('update_count', 0),
            "week": entry.get('week'),
            "pin": user_data.get('pin')  # Include PIN in admin response
        }), 200
    
    # No username provided - return main entry data (PIN bypassed for admin)
    display_name = entry.get('name', name)
    response = {
        "name": display_name,
        "data": entry.get('data'),
        "created_at": entry.get('created_at')
    }
    
    # Include allowed_names if present
    if 'allowed_names' in entry:
        response['allowed_names'] = entry['allowed_names']

    response['access_mode'] = entry.get('access_mode', 'allowlist')
    if 'deadline' in entry:
        response['deadline'] = entry['deadline']
        response['deadline_passed'] = deadline_has_passed(entry)
    
    # Include week if present
    if 'week' in entry:
        response['week'] = entry['week']
    
    # Include reveal if present
    if 'reveal' in entry:
        response['reveal'] = entry['reveal']
    
    # Include update info if present
    if 'updated_at' in entry:
        response['updated_at'] = entry['updated_at']
    if 'updated_by' in entry:
        response['updated_by'] = entry['updated_by']
    
    # Include user_submissions (all data, including PINs for admin access)
    if 'user_submissions' in entry:
        response['user_submissions'] = entry['user_submissions']
    
    return jsonify(response), 200


@app.route('/tinyurl/<name>/<username>/check', methods=['GET'])
def check_username_data_in_league(name, username):
    """
    Check if a specific username has data stored in a specific league (TinyURL entry).
    
    Args:
        name: The TinyURL entry name (league name)
        username: The username to check
    
    Returns:
        JSON response indicating if the username has data in this league
    """
    global tinyurl_data
    
    # Normalize names for case-insensitive lookup
    normalized_name = normalize_tinyurl_name(name)
    normalized_username = normalize_tinyurl_name(username)
    
    # Check if the league exists
    if normalized_name not in tinyurl_data:
        return jsonify({"error": f"League '{name}' not found"}), 404
    
    entry = tinyurl_data[normalized_name]
    
    # Check if username has data in user_submissions
    has_data = False
    has_pin = False
    user_submissions = entry.get('user_submissions', {})
    
    if normalized_username in user_submissions:
        user_data = user_submissions[normalized_username]
        # Check if the user has actual data (not just an empty entry)
        has_data = user_data.get('data') is not None
        # Check if user has a PIN
        has_pin = 'pin' in user_data
    
    response = {
        "name": entry.get('name', name),
        "username": username,
        "has_data": has_data,
        "has_pin": has_pin
    }
    
    # Include additional info if data exists
    if has_data:
        user_data = user_submissions[normalized_username]
        response["update_count"] = user_data.get('update_count', 0)
        response["created_at"] = user_data.get('created_at')
        response["updated_at"] = user_data.get('updated_at')
    
    return jsonify(response), 200


TOURNAMENT_LIMIT = 10


def new_tournament_id():
    """A fresh tournament id: T, the millisecond clock, and four random digits."""
    timestamp = int(time.time() * 1000)
    tournament_id = f"T{timestamp}{random.randint(1000, 9999)}"
    while tournament_id in tournament_data:
        tournament_id = f"T{timestamp}{random.randint(1000, 9999)}"
    return tournament_id


def make_room_for_a_tournament():
    """
    Drop spent tournaments if we are at the cap. Returns an error, or None.

    Lifted out of create_tournament so the playoff path shares it rather than
    carrying a second copy, and so the question of what may be dropped has one
    answer shared with the weekly cleanup.
    """
    if len(tournament_data) < TOURNAMENT_LIMIT:
        return None

    league_week = None
    try:
        league_week = int(FantasyDataScraper().get_league_week())
    except (TypeError, ValueError) as e:
        print(f"{datetime.datetime.now()} - Could not read the league week while "
              f"making room for a tournament: {e}")

    if league_week is not None:
        spent = [tid for tid, tour in tournament_data.items()
                 if tournament_is_spent(tour, league_week)]
        for tid in spent:
            del tournament_data[tid]
        if spent:
            print(f"{datetime.datetime.now()} - Cleaned up {len(spent)} spent "
                  f"tournament(s) to make room (league week {league_week})")

    if len(tournament_data) >= TOURNAMENT_LIMIT:
        return (f"Maximum of {TOURNAMENT_LIMIT} tournaments reached. Finished "
                f"ones are cleared Thursday at 09:00 UTC, or delete one.")
    return None


def tournament_is_spent(tour, league_week):
    """
    Whether this tournament is over and may be removed.

    A single-week tournament is spent once its week has been played — the rule
    this has always used. A playoff is not spent while it still has weeks to
    play, and deliberately not even when it has fallen behind its own schedule:
    falling behind means a weekly pass was missed, and deleting the playoff is
    the worst available response to a missed pass. It goes one week after its
    last, which leaves the final standings readable for a week.
    """
    if tour.get('type') == 'playoff':
        end = playoff_tournaments.end_week(tour)
        if end is None:
            # Weeks that cannot be read make a playoff that can never be scored,
            # so treat it as rubbish rather than as immortal.
            return True
        return league_week > end + 1

    week = tour.get('week')
    if week is None:
        return True
    try:
        return int(week) < league_week
    except (TypeError, ValueError):
        return True


@app.route('/tournament', methods=['POST'])
def create_tournament():
    """
    Create a new tournament.
    
    Request Body:
        {
            "week": 15,
            "name": "Duo Showdown",
            "games": [
                {
                    "player1": {
                        "league_name": "otherleague",
                        "leagie_position": "2",
                        "league": "1258067708054863872",
                        "playername": "carnade",
                        "playerid": "872150198389014528"
                    },
                    "player2": {
                        "league_name": "examplenameleague",
                        "leagie_position": "1",
                        "league": "1258066982851330048",
                        "playername": "peterpants",
                        "playerid": "458662325709172736"
                    }
                }
            ]
        }
    
    Returns:
        JSON response with tournament data including generated ID
    """
    global tournament_data
    
    try:
        data = request.json
        if not data:
            return jsonify({"error": "Request body is required"}), 400
        
        # Validate required fields
        week = data.get('week')
        name = data.get('name')
        tournament_type = data.get('type')
        
        # A playoff is a different animal — no single week of its own, and no
        # field until its start week arrives — so it is dispatched before the
        # single-week checks rather than being made to satisfy them. It carries
        # start_week and num_weeks instead of week, and insisting on a `week`
        # here would be demanding a field with nothing to put in it.
        if tournament_type == 'playoff':
            return create_playoff_tournament(data)

        if week is None:
            return jsonify({"error": "week is required"}), 400
        if not isinstance(week, int):
            return jsonify({"error": "week must be an integer"}), 400
        if not name:
            return jsonify({"error": "name is required"}), 400
        if not isinstance(name, str):
            return jsonify({"error": "name must be a string"}), 400
        if not tournament_type:
            return jsonify({"error": "type is required"}), 400

        if tournament_type not in ['h2h', 'pts']:
            return jsonify({
                "error": "type must be 'h2h', 'pts' or 'playoff'"
            }), 400
        
        # Validate based on type
        if tournament_type == 'h2h':
            games = data.get('games')
            if not games:
                return jsonify({"error": "games is required for type 'h2h'"}), 400
            if not isinstance(games, list):
                return jsonify({"error": "games must be an array"}), 400
            if len(games) == 0:
                return jsonify({"error": "games array cannot be empty"}), 400
            
            # Validate games structure
            for i, game in enumerate(games):
                if not isinstance(game, dict):
                    return jsonify({"error": f"games[{i}] must be an object"}), 400
                if 'player1' not in game or 'player2' not in game:
                    return jsonify({"error": f"games[{i}] must have player1 and player2"}), 400
                
                for player_key in ['player1', 'player2']:
                    player = game.get(player_key)
                    if not isinstance(player, dict):
                        return jsonify({"error": f"games[{i}].{player_key} must be an object"}), 400
                    
                    required_fields = ['league_name', 'leagie_position', 'league', 'playername', 'playerid']
                    for field in required_fields:
                        if field not in player:
                            return jsonify({"error": f"games[{i}].{player_key}.{field} is required"}), 400
        
        elif tournament_type == 'pts':
            players = data.get('players')
            if not players:
                return jsonify({"error": "players is required for type 'pts'"}), 400
            if not isinstance(players, list):
                return jsonify({"error": "players must be an array"}), 400
            if len(players) == 0:
                return jsonify({"error": "players array cannot be empty"}), 400
            
            # Validate players structure
            for i, player in enumerate(players):
                if not isinstance(player, dict):
                    return jsonify({"error": f"players[{i}] must be an object"}), 400
                
                required_fields = ['league_name', 'leagie_position', 'league', 'playername', 'playerid']
                for field in required_fields:
                    if field not in player:
                        return jsonify({"error": f"players[{i}].{field} is required"}), 400
        
        full = make_room_for_a_tournament()
        if full:
            return jsonify({"error": full}), 400

        tournament_id = new_tournament_id()

        # Store the entire body as-is, but add generated ID and created_at
        created_at = datetime.datetime.now().isoformat()
        tournament_entry = data.copy()  # Store body as-is
        tournament_entry['id'] = tournament_id  # Add generated ID
        tournament_entry['created_at'] = created_at  # Add creation timestamp
        
        # Store tournament
        tournament_data[tournament_id] = tournament_entry
        
        # Save to persistent storage
        save_tournament_data()
        
        # Log creation
        if tournament_type == 'h2h':
            games_count = len(data.get('games', []))
            print(f"{datetime.datetime.now()} - Created tournament {tournament_id}: {name} (week {week}, type: {tournament_type}, {games_count} games)")
        else:
            players_count = len(data.get('players', []))
            print(f"{datetime.datetime.now()} - Created tournament {tournament_id}: {name} (week {week}, type: {tournament_type}, {players_count} players)")
        
        return jsonify(tournament_entry), 201
        
    except Exception as e:
        print(f"Error creating tournament: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({"error": str(e)}), 500


def create_playoff_tournament(data):
    """
    Create a multi-week playoff across several leagues.

    Reached from create_tournament, so the cap and the id generator are shared.
    What arrives is a set of rules, not a field: `participants` is empty and
    `status` is "scheduled" until advance_playoff_tournaments() settles the
    field in the start week. See playoff_tournaments.py for why that is
    deferred rather than snapshotted here.
    """
    global tournament_data

    entry, error = playoff_tournaments.validate_setup(data)
    if error:
        return jsonify({"error": error}), 400

    full = make_room_for_a_tournament()
    if full:
        return jsonify({"error": full}), 400

    tournament_id = new_tournament_id()
    entry['id'] = tournament_id
    entry['created_at'] = datetime.datetime.now().isoformat()

    tournament_data[tournament_id] = entry

    # Who would qualify as things stand. Costs three Sleeper calls per league,
    # so it adds a second or two to creating a playoff — worth it, because the
    # alternative is a playoff that says nothing about itself until the first
    # Wednesday pass, which may be six days away. Best-effort: a playoff is
    # perfectly valid without one.
    try:
        note = preview_one_playoff(entry, _league_week_or_none())
        if note:
            print(f"{datetime.datetime.now()} - {note}")
    except Exception as e:
        print(f"{datetime.datetime.now()} - Could not work out a provisional "
              f"field for '{entry['name']}': {e}")

    save_tournament_data()

    print(f"{datetime.datetime.now()} - Created playoff {tournament_id}: "
          f"{entry['name']} (weeks {entry['start_week']}-"
          f"{playoff_tournaments.end_week(entry)}, "
          f"{entry['qualify']['mode']} top {entry['qualify']['count']} of "
          f"{len(entry['leagues'])} league(s), field {entry['field_size']}, "
          f"cuts {entry['advance_counts']})")

    return jsonify(entry), 201


@app.route('/tournament/list', methods=['GET'])
def list_tournaments():
    """
    List all tournaments with simplified information.
    
    Returns:
        JSON response with list of tournaments containing id, name, week, and number of participants
    """
    global tournament_data
    
    try:
        # Build simplified tournament list
        tournaments_list = []
        
        for tour_id, tournament in tournament_data.items():
            tournament_type = tournament.get('type', 'h2h')  # Default to 'h2h' for backwards compatibility
            
            # Count participants based on type
            participants_count = 0
            
            if tournament_type == 'h2h':
                games = tournament.get('games', [])
                # For h2h, count all players (player1 + player2) across all games
                # Each player entry counts as a participant, even if same playerid appears multiple times
                for game in games:
                    player1 = game.get('player1', {})
                    player2 = game.get('player2', {})
                    
                    # Count each player entry (not unique playerids)
                    if player1.get('playerid'):
                        participants_count += 1
                    if player2.get('playerid'):
                        participants_count += 1
            
            elif tournament_type == 'pts':
                players = tournament.get('players', [])
                # For pts tournaments, count all players in the array
                # Each entry in the players array represents a participant
                participants_count = len(players)
                # Still validate that players have playerids for data quality
                for i, player in enumerate(players):
                    playerid = player.get('playerid')
                    if not playerid or not str(playerid).strip():
                        # Log missing or empty playerid for debugging
                        print(f"{datetime.datetime.now()} - Warning: Tournament {tour_id} player[{i}] has missing or empty playerid: {playerid}")
            
            elif tournament_type == 'playoff':
                # The field, not the survivors: "12 entries" should not shrink
                # as teams are knocked out. How many are left is `alive`.
                participants_count = (len(tournament.get('participants') or [])
                                      or tournament.get('field_size') or 0)

            row = {
                'id': tournament.get('id', tour_id),
                'name': tournament.get('name'),
                'week': tournament.get('week'),
                'participants': participants_count,
                'type': tournament_type,
            }

            if tournament_type == 'playoff':
                provisional = tournament.get('provisional') or {}
                row.update({
                    'status': tournament.get('status'),
                    'provisional_count': len(
                        playoff_tournaments.provisional_field(tournament)),
                    'provisional_as_of_week': provisional.get('as_of_week'),
                    'start_week': tournament.get('start_week'),
                    'num_weeks': tournament.get('num_weeks'),
                    'end_week': playoff_tournaments.end_week(tournament),
                    'progress': playoff_tournaments.progress(tournament),
                    'field_size': tournament.get('field_size'),
                    'alive': len(playoff_tournaments.alive_participants(tournament)),
                    'advance_counts': tournament.get('advance_counts'),
                    'winner': tournament.get('winner'),
                })

            tournaments_list.append(row)
        
        return jsonify({
            "tournaments": tournaments_list,
            "count": len(tournaments_list)
        }), 200
        
    except Exception as e:
        print(f"Error listing tournaments: {e}")
        return jsonify({"error": str(e)}), 500


@app.route('/admin/tinyurl/cleanup', methods=['POST'])
def admin_trigger_tinyurl_cleanup():
    """
    Admin endpoint to manually trigger TinyURL data cleanup.
    This runs the same cleanup logic as the scheduled job.
    
    Returns:
        JSON response indicating success or error
    """
    try:
        print(f"{datetime.datetime.now()} - Manual TinyURL cleanup triggered via admin endpoint")
        clear_tinyurl_data()
        return jsonify({
            "message": "TinyURL cleanup completed successfully",
            "timestamp": str(datetime.datetime.now())
        }), 200
    except Exception as e:
        print(f"{datetime.datetime.now()} - Error in manual TinyURL cleanup: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({"error": str(e)}), 500


@app.route('/admin/tournament/cleanup', methods=['POST'])
def admin_trigger_tournament_cleanup():
    """
    Admin endpoint to manually trigger Tournament data cleanup.
    This runs the same cleanup logic as the scheduled job.
    
    Returns:
        JSON response indicating success or error
    """
    try:
        print(f"{datetime.datetime.now()} - Manual Tournament cleanup triggered via admin endpoint")
        clear_tournament_data()
        return jsonify({
            "message": "Tournament cleanup completed successfully",
            "timestamp": str(datetime.datetime.now())
        }), 200
    except Exception as e:
        print(f"{datetime.datetime.now()} - Error in manual Tournament cleanup: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({"error": str(e)}), 500


@app.route('/admin/tournament/<id>/advance', methods=['POST'])
def admin_advance_playoff(id):
    """
    Run the weekly playoff pass for one playoff, now.

    The schedule is Wednesday 07:00 and a four-week playoff therefore takes a
    month to exercise once. This is how a playoff gets tested, corrected after
    a failed pass, or pushed along the same evening a week finishes.

    It does only what the scheduled pass would do, so it cannot settle a field
    before its start week or score a week Sleeper still has in progress.
    """
    if id not in tournament_data:
        return jsonify({"error": f"Tournament '{id}' not found"}), 404

    entry = tournament_data[id]
    if entry.get('type') != 'playoff':
        return jsonify({
            "error": f"Tournament '{id}' is a {entry.get('type', 'single-week')} "
                     f"tournament; only a playoff advances."
        }), 400

    notes = advance_playoff_tournaments(only_id=id)
    return jsonify({
        "name": entry.get('name'),
        "status": entry.get('status'),
        "week": entry.get('week'),
        "progress": playoff_tournaments.progress(entry),
        "alive": len(playoff_tournaments.alive_participants(entry)),
        "winner": entry.get('winner'),
        # Empty when there was nothing owed — which is the normal answer
        # mid-week, not a failure.
        "did": notes,
    }), 200


@app.route('/admin/tournament/<id>', methods=['DELETE'])
def admin_delete_tournament(id):
    """
    Admin endpoint to delete a tournament by ID.
    
    Args:
        id: The tournament ID to delete
    
    Returns:
        JSON response indicating success or error
    """
    global tournament_data
    
    try:
        if id not in tournament_data:
            return jsonify({"error": f"Tournament '{id}' not found"}), 404
        
        # Get tournament info before deletion for logging
        tournament = tournament_data[id]
        tournament_name = tournament.get('name', 'Unknown')
        tournament_week = tournament.get('week', 'Unknown')
        
        # Delete the tournament
        del tournament_data[id]
        
        # Save to persistent storage
        save_tournament_data()
        
        print(f"{datetime.datetime.now()} - Admin deleted tournament {id}: {tournament_name} (week {tournament_week})")
        
        return jsonify({
            "message": f"Tournament '{id}' deleted successfully",
            "deleted_tournament": {
                "id": id,
                "name": tournament_name,
                "week": tournament_week
            }
        }), 200
        
    except Exception as e:
        print(f"Error deleting tournament: {e}")
        return jsonify({"error": str(e)}), 500


@app.route('/tournament/<id>', methods=['GET'])
def get_tournament(id):
    """
    Get a specific tournament by ID.
    
    Args:
        id: The tournament ID
    
    Returns:
        JSON response with tournament data or error message
    """
    global tournament_data
    
    try:
        if id not in tournament_data:
            return jsonify({"error": f"Tournament '{id}' not found"}), 404
        
        tournament = tournament_data[id]
        return jsonify(tournament), 200
        
    except Exception as e:
        print(f"Error getting tournament: {e}")
        return jsonify({"error": str(e)}), 500


"""
@app.route('/admin/assign-random-deltas', methods=['POST'])
def assign_random_deltas():
    global filtered_players, scraped_ranks

    for player_id, player_data in filtered_players.items():
        ktc_delta = random.randint(-50, 50)
        fc_delta = random.randint(-50, 50)

        player_data['KTC Delta'] = ktc_delta
        player_data['FC Delta'] = fc_delta

        # Update KTC Value and FC Value by adding the deltas
        if 'KTC Value' in player_data:
            player_data['KTC Value'] = player_data.get('KTC Value', 0) + ktc_delta
        if 'FC Value' in player_data:
            player_data['FC Value'] = player_data.get('FC Value', 0) + fc_delta

        # Update scraped_ranks if the player exists there
        if player_id in scraped_ranks:
            scraped_ranks[player_id]['KTC Delta'] = ktc_delta
            scraped_ranks[player_id]['FC Delta'] = fc_delta
            if 'KTC Value' in scraped_ranks[player_id]:
                scraped_ranks[player_id]['KTC Value'] = scraped_ranks[player_id].get('KTC Value', 0) + ktc_delta
            if 'FC Value' in scraped_ranks[player_id]:
                scraped_ranks[player_id]['FC Value'] = scraped_ranks[player_id].get('FC Value', 0) + fc_delta

    return jsonify({"message": "Random deltas assigned and values updated for all filtered players and scraped ranks."}), 200


@app.route('/admin/trigger-fetch', methods=['POST'])
def trigger_fetch_and_filter():
    try:
        fetch_and_filter_data()
        return jsonify({"message": "fetch_and_filter_data triggered successfully."}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500
"""

@app.route('/admin/trigger-odds-fetch', methods=['POST'])
def admin_trigger_odds_fetch():
    try:
        refresh_odds_and_cache()
        failed = odds_api.odds_last_error
        return jsonify({
            "message": "Odds refresh completed." if not failed
                       else f"Refresh failed, existing data kept: {failed}",
            "ok": failed is None,
            "error": failed,
            "games": len(odds_api.odds_games),
            "players": len(odds_api.odds_props),
            "credits_remaining": odds_api.odds_credits_remaining,
        }), 200 if not failed else 502
    except Exception as e:
        return jsonify({"error": str(e), "ok": False}), 500


@app.route('/admin/snapshot-props', methods=['POST'])
def admin_snapshot_props():
    """Capture current prop lines + projections for later grading. Costs no API credits."""
    try:
        added, updated = odds_api.snapshot_current_props()
        if added or updated:
            save_props_history()
        return jsonify({
            "message": "Props snapshotted.",
            "added": added,
            "updated": updated,
            "total": len(odds_api.odds_props_history),
        }), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/', methods=['GET'])
def health_check():
    return "Health check passed", 200


def current_season_year():
    """
    The year of the NFL season now being played.

    Sleeper's endpoints name the season in the path, and asking for a past one
    returns that season's numbers rather than an error, so this must never be a
    literal — it has been re-pinned by hand at least once already.
    """
    return FantasyDataScraper().get_current_season_year()


def get_player_projections():
    """
    Fetch player projections for the current NFL regular season.

    Returns:
        dict: JSON response containing player projections.
    """
    season = current_season_year()
    url = (f"https://api.sleeper.com/projections/nfl/{season}?season_type=regular"
           "&position[]=QB&position[]=RB&position[]=TE&position[]=WR&order_by=adp_2qb")
    response = requests.get(url)
    response.raise_for_status()  # Raise an exception for HTTP errors
    return response.json()


def season_to_date_stats_year():
    """
    Which season's accumulated stats to show.

    Season-to-date figures — games played, positional rank — are only meaningful
    once some football has been played. In week 1 the new season holds a handful
    of players, so showing it would blank the ranks for everyone else. Stay on the
    completed season until the new one has a week behind it, the same rule the
    nflverse pipeline applies.
    """
    season = current_season_year()
    try:
        week = FantasyDataScraper().get_league_week()
    except Exception as e:
        print(f"{datetime.datetime.now()} - Could not read the current week, "
              f"using season {season} stats: {e}")
        return season
    if week and week >= 2:
        return season
    print(f"{datetime.datetime.now()} - Week {week} of {season}: using season "
          f"{season - 1} stats until a week has been completed")
    return season - 1


def get_player_stats():
    """
    Fetch season-to-date player stats.

    Returns:
        dict: JSON response containing player stats.
    """
    season = season_to_date_stats_year()
    url = (f"https://api.sleeper.com/stats/nfl/{season}?season_type=regular"
           "&position%5B%5D=QB&position%5B%5D=RB&position%5B%5D=TE&position%5B%5D=WR"
           "&order_by=pts_dynasty_2qb")
    response = requests.get(url)
    response.raise_for_status()  # Raise an exception for HTTP errors
    return response.json()


def initialize_data_in_background():
    """
    Initialize all data in the background after the Flask app has started.
    This allows the service to start listening immediately.
    """
    import threading
    
    def _initialize():
        try:
            print(f"{datetime.datetime.now()} - Starting background data initialization...")
        
            # 0. Load persisted TinyURL and Tournament data (from Gist if configured, else local files)
            gist_mask = f"{GIST_ID[:6]}..." if GIST_ID else "None"
            print(f"{datetime.datetime.now()} - Persistence: USE_GIST={USE_GIST}, GIST_ID={gist_mask}")
            load_tinyurl_data()
            load_tournament_data()
            # Must be loaded before any scheduled scoring can fire.
            load_points_overrides()
        
            # 1. Fetch and filter player data
            print(f"{datetime.datetime.now()} - Fetching and filtering player data...")
            fetch_and_filter_data()
        
            # 2. Update with scraped dynasty rankings
            print(f"{datetime.datetime.now()} - Updating with scraped dynasty rankings...")
            update_filtered_players_with_scraped_data()
        
            # 3. Update fantasy points and DFS salaries (requires filtered_players)
            print(f"{datetime.datetime.now()} - filtered_players populated with {len(filtered_players)} players, proceeding with fantasy points and DFS salaries updates")
            update_fantasy_points_data()
            # Serve the last known salaries straight away; the scrape below then
            # refreshes them in the usual way, pruning any week that has rolled off.
            load_dfs_salaries_data()
            load_dfs_scrape_runs()
            update_dfs_salaries_data()

            # 4. Load nflverse player/team/schedule stats
            # Return the heap used by the KTC and DFS scraping before the most
            # memory-intensive step, rather than making it grow RSS further.
            release_free_memory()
            print(f"{datetime.datetime.now()} - Loading nflverse stats data...")
            refresh_nflverse_data()

            # The DFS scrape ran a step ago, before any of this was loaded, so
            # whatever it could not time is timed now. Cheap, and it is the
            # difference between the boot run being timed and not.
            late = fill_kickoffs_from_schedule(list(dfs_salaries_data.values()))
            if late:
                print(f"{datetime.datetime.now()} - Gave {late} salary rows a "
                      f"kickoff from the schedule now that it is loaded.")
            # Now the schedule is here, the stored rows can be checked against
            # it. This is the first point in the boot where that is possible —
            # the salaries load several steps earlier, when nothing knows which
            # week a date belongs to.
            dropped = drop_misdated_salaries() + drop_duplicate_player_weeks()
            if late or dropped:
                save_dfs_salaries_data()
            # The refresh peaks around 114 MB of DataFrames to retain under 17 MB of
            # dicts. Give the rest back rather than carrying it for the process's life.
            release_free_memory()

            # 5. Load betting odds + history. Restore the last served set first so
            #    the page has data even if the API is unreachable, then only spend
            #    credits on a fetch if that data is actually stale.
            print(f"{datetime.datetime.now()} - Loading odds data...")
            load_odds_cache()
            if ODDS_FETCH_DISABLED:
                age = odds_api.cache_age_hours()
                print(f"{datetime.datetime.now()} - ODDS_FETCH_DISABLED is set — serving the stored odds "
                      f"({'none' if age is None else f'{age:.1f}h old'}) without fetching.")
            elif odds_api.should_refresh_on_startup():
                age = odds_api.cache_age_hours()
                print(f"{datetime.datetime.now()} - Cached odds "
                      f"{'missing' if age is None else f'{age:.1f}h old'}, refreshing...")
                refresh_odds_and_cache()
            else:
                print(f"{datetime.datetime.now()} - Cached odds are "
                      f"{odds_api.cache_age_hours():.1f}h old, skipping startup refresh "
                      f"(threshold {odds_api.STARTUP_REFRESH_MAX_AGE_HOURS}h)")
            load_odds_history()
            # The prop history is deliberately *not* loaded here. It parses
            # several MB to keep a fraction of it, at the point in the boot
            # where RSS is already at its highest — and on 5 December that
            # exited the process with code 9 on every restart, crash-looping.
            # Nothing in initialisation reads it, so it is loaded on first use
            # instead: see odds_api.ensure_props_history().
            release_free_memory()

            print(f"{datetime.datetime.now()} - Background data initialization completed! "
                  f"RSS {process_rss_mb()} MB of {MEMORY_LIMIT_MB} MB")
        finally:
            # The cron jobs have been waiting for this. In a finally because an
            # initialisation that died half way through still needs its refreshes
            # scheduled — a process with no scheduler quietly serves whatever it
            # managed to load until somebody restarts it.
            start_scheduler()
    
    # Start initialization in a background thread
    init_thread = threading.Thread(target=_initialize, daemon=True)
    init_thread.start()
    print(f"{datetime.datetime.now()} - Flask app starting, data initialization running in background...")


if __name__ == '__main__':
    # 1. Parse command-line arguments
    parser = argparse.ArgumentParser(description="Run NFL Fantasy Helper")
    parser.add_argument('--mock', action='store_true', default=False,
                        help="Use mock data from file instead of fetching from Sleeper API.")
    args = parser.parse_args()

    # 2. Override global USE_MOCK_DATA if --mock flag is provided
    USE_MOCK_DATA = args.mock

    # 3. Start Flask app immediately
    port = int(os.environ.get("PORT", 5000))  # Default to port 5000 if not set
    
    # 4. Initialize data in background thread (non-blocking)
    initialize_data_in_background()
    
    # 5. Run the Flask app (this will block, but app is already listening)
    app.run(host='0.0.0.0', port=port)
