"""
odds_api.py — The Odds API client and in-memory cache for NFL betting data.

Fetches game lines (h2h, spreads, totals) and player props (pass/rush/rec yds,
anytime TD) and cross-references props with nflverse rolling averages to surface
value flags.
"""

import logging
import datetime
import re
import requests

logger = logging.getLogger(__name__)


class OddsApiUnavailable(Exception):
    """
    The API rejected us for a reason that is not about this particular event —
    out of monthly credits, bad key, or rate limited. Distinct from "this game
    has no props posted yet", because the results of such a run must never be
    used to overwrite good data we already hold.
    """


# Statuses that mean "stop, the whole run is invalid" rather than "skip this event"
FATAL_STATUSES = {401, 403, 429}

BASE_URL  = "https://api.the-odds-api.com/v4"
SPORT     = "americanfootball_nfl"
REGIONS   = "us"   # game lines: one region only — cost is markets × regions
ODDS_FORMAT = "decimal"

GAME_MARKETS = "h2h,spreads,totals"

PROP_MARKETS = [
    "player_pass_yds",
    "player_rush_attempts",
    "player_rush_yds",
    "player_receptions",
    "player_reception_yds",
]

# Markets we have stopped paying for.
#
# Every event costs (markets returned x regions), so each market is a flat
# share of the prop bill whether or not anyone acts on it. Anytime TD went
# first because it is the weakest of the six on its own terms: its projection
# is a hit rate off a handful of games, which is why it needs
# BINARY_VALUE_THRESHOLD set three and a half times wider than the yardage one,
# and no book posts the "no" side, so a good part of its flags were never bets
# that could be placed.
#
# Leaving it out of PROP_MARKETS stops it being requested. Naming it here also
# stops what is already cached and already graded from being served, which
# matters because the stored copy outlives the decision by as long as it takes
# the next refresh to land.
#
# The binary machinery below stays. The grading history still holds these rows
# and has to stay readable, and putting the market back is one line in each of
# the two lists.
RETIRED_PROP_MARKETS = {"player_anytime_td"}

# Market key → nflverse rolling_5 stat key used for value flag comparison
PROP_ROLLING_KEY = {
    "player_pass_yds":      "passing_yards",
    "player_rush_yds":      "rushing_yards",
    "player_reception_yds": "receiving_yards",
    "player_receptions":    "receptions",
    "player_rush_attempts": "carries",
}

# Markets that are a yes/no proposition rather than a quantity. Their per-game
# value is 1/0 ("did it happen"), not a total — two TDs in a game is still a
# single hit for an anytime-TD bet — and their "line" is the price's implied
# probability rather than a number posted by the book.
BINARY_MARKETS = {"player_anytime_td"}
BINARY_THRESHOLD = 0.5  # actual > 0.5 means it happened

# Yes/no markets need a much wider value threshold than yardage lines. Their
# projection is a hit rate estimated from a handful of games, so its standard
# error is large: at a ~40% scoring rate over a full 17-game season the error is
# still around ±12 points, i.e. ~30% in relative terms. A 10% band (fine for a
# yardage line) sits well inside that noise and flags almost everything — at
# VALUE_THRESHOLD it flagged 96% of anytime-TD props. 0.35 is roughly one
# standard error; it is a heuristic, not a tuned value, and the prop-results
# hit rates are what should eventually set it.
BINARY_VALUE_THRESHOLD = 0.35

# Market key → weekly stat column(s) that make up a single game's value for that
# market (used for the "Last 5" column). player_anytime_td has no single raw
# column — a game counts if the player found the end zone rushing or receiving.
PROP_GAME_STAT_COLS = {
    "player_pass_yds":      ("passing_yards",),
    "player_rush_yds":      ("rushing_yards",),
    "player_reception_yds": ("receiving_yards",),
    "player_anytime_td":    ("rushing_tds", "receiving_tds"),
    "player_receptions":    ("receptions",),
    "player_rush_attempts": ("carries",),
}

# Market key → nflverse_team_stats "def_stat_allowed"/"def_stat_rank" stat key
# (used for the opponent-defense column — which defense-allowed stat matches
# the market being displayed)
MARKET_TO_DEF_STAT = {
    "player_pass_yds":      "passing_yards",
    "player_rush_yds":      "rushing_yards",
    "player_reception_yds": "receiving_yards",
    "player_anytime_td":    "rush_rec_tds",
    "player_receptions":    "receptions",
    "player_rush_attempts": "carries",
}

# Player position → nflverse_team_stats defense-vs-position dict key
POS_DEF_KEY = {"QB": "qb", "RB": "rb", "WR": "wr", "TE": "te"}

# Sleeper's team abbreviation → our convention (nflverse/NFL_TEAM_MAP), for the
# few codes where Sleeper's live roster feed disagrees (only the Rams so far)
SLEEPER_TEAM_ABBR_FIX = {"LAR": "LA"}

# Full team name → nflverse abbreviation
NFL_TEAM_MAP = {
    "Arizona Cardinals":    "ARI",
    "Atlanta Falcons":      "ATL",
    "Baltimore Ravens":     "BAL",
    "Buffalo Bills":        "BUF",
    "Carolina Panthers":    "CAR",
    "Chicago Bears":        "CHI",
    "Cincinnati Bengals":   "CIN",
    "Cleveland Browns":     "CLE",
    "Dallas Cowboys":       "DAL",
    "Denver Broncos":       "DEN",
    "Detroit Lions":        "DET",
    "Green Bay Packers":    "GB",
    "Houston Texans":       "HOU",
    "Indianapolis Colts":   "IND",
    "Jacksonville Jaguars": "JAX",
    "Kansas City Chiefs":   "KC",
    "Las Vegas Raiders":    "LV",
    "Los Angeles Chargers": "LAC",
    "Los Angeles Rams":     "LA",
    "Miami Dolphins":       "MIA",
    "Minnesota Vikings":    "MIN",
    "New England Patriots": "NE",
    "New Orleans Saints":   "NO",
    "New York Giants":      "NYG",
    "New York Jets":        "NYJ",
    "Philadelphia Eagles":  "PHI",
    "Pittsburgh Steelers":  "PIT",
    "San Francisco 49ers":  "SF",
    "Seattle Seahawks":     "SEA",
    "Tampa Bay Buccaneers": "TB",
    "Tennessee Titans":     "TEN",
    "Washington Commanders": "WAS",
}

# ── In-memory stores ──────────────────────────────────────────────────────────

odds_games: dict = {}               # event_id → game dict
odds_props: list = []               # list of player prop dicts (one per player)
odds_history: dict = {}             # event_id → snapshotted game dict (persisted before games play)
odds_props_history: dict = {}       # "event:player:market" → snapshotted prop line + our projection
odds_credits_remaining: int | None = None
odds_last_updated: str | None = None
odds_last_error: str | None = None       # why the most recent refresh failed, if it did
odds_last_attempt: str | None = None     # when we last tried, successful or not

# ── Helpers ───────────────────────────────────────────────────────────────────

_SUFFIX_RE = re.compile(r"\s+(jr\.?|sr\.?|ii|iii|iv|v)$", re.IGNORECASE)
_PUNCT_RE  = re.compile(r"[^a-z0-9 ]")


def _normalize(name: str) -> str:
    name = name.lower().strip()
    name = _SUFFIX_RE.sub("", name)
    name = _PUNCT_RE.sub("", name)
    return name


def _build_name_lookup() -> dict[str, str]:
    """Return {normalized_name: sleeper_id} from nflverse in-memory player stats."""
    import nflverse_stats as ns
    lookup: dict[str, str] = {}
    for sleeper_id, p in ns.nflverse_player_stats.items():
        raw = p.get("name", "")
        if raw:
            lookup[_normalize(raw)] = sleeper_id
    return lookup


def _best_price(outcomes: list, side: str) -> tuple[float | None, str | None]:
    """Return (best_american_price, book_key) for Over or Under outcomes."""
    best_price = None
    best_book  = None
    for o in outcomes:
        if o.get("name") != side:
            continue
        price = o.get("price")
        if price is None:
            continue
        # Better price: for Over, highest positive or least negative
        if best_price is None or price > best_price:
            best_price = price
            best_book  = o.get("_book")
    return best_price, best_book


def _extract_headers(resp: requests.Response) -> None:
    global odds_credits_remaining
    remaining = resp.headers.get("x-requests-remaining")
    if remaining is not None:
        try:
            odds_credits_remaining = int(remaining)
        except ValueError:
            pass


# ── Game odds ─────────────────────────────────────────────────────────────────

def fetch_game_odds(api_key: str) -> dict:
    """Fetch h2h, spreads, totals for all upcoming NFL games."""
    url = f"{BASE_URL}/sports/{SPORT}/odds"
    params = {
        "apiKey":      api_key,
        "regions":     REGIONS,
        "markets":     GAME_MARKETS,
        "oddsFormat":  ODDS_FORMAT,
    }
    resp = requests.get(url, params=params, timeout=15)
    _extract_headers(resp)
    if resp.status_code in FATAL_STATUSES:
        raise OddsApiUnavailable(
            f"game odds fetch rejected with HTTP {resp.status_code} — aborting refresh"
        )
    resp.raise_for_status()
    events = resp.json()

    games = {}
    for event in events:
        event_id     = event["id"]
        home_full    = event.get("home_team", "")
        away_full    = event.get("away_team", "")
        home_abbr    = NFL_TEAM_MAP.get(home_full, home_full)
        away_abbr    = NFL_TEAM_MAP.get(away_full, away_full)
        commence     = event.get("commence_time", "")

        h2h     = {}
        spread  = {}
        total   = {}

        for book in event.get("bookmakers", []):
            book_key = book["key"]
            for market in book.get("markets", []):
                mkey     = market["key"]
                outcomes = market.get("outcomes", [])

                if mkey == "h2h":
                    for o in outcomes:
                        team = NFL_TEAM_MAP.get(o["name"], o["name"])
                        price = o.get("price")
                        if price is None:
                            continue
                        if team == home_abbr:
                            if "home_price" not in h2h or price > h2h["home_price"]:
                                h2h["home_price"] = price
                                h2h["home_book"]  = book_key
                        elif team == away_abbr:
                            if "away_price" not in h2h or price > h2h["away_price"]:
                                h2h["away_price"] = price
                                h2h["away_book"]  = book_key

                elif mkey == "spreads":
                    for o in outcomes:
                        team  = NFL_TEAM_MAP.get(o["name"], o["name"])
                        point = o.get("point")
                        price = o.get("price")
                        if point is None or price is None:
                            continue
                        if team == home_abbr:
                            if "home_spread" not in spread or price > spread.get("home_price", -9999):
                                spread["home_spread"] = point
                                spread["home_price"]  = price
                                spread["home_book"]   = book_key

                elif mkey == "totals":
                    for o in outcomes:
                        side  = o.get("name")
                        point = o.get("point")
                        price = o.get("price")
                        if point is None or price is None:
                            continue
                        if side == "Over":
                            if "line" not in total or price > total.get("over_price", -9999):
                                total["line"]       = point
                                total["over_price"] = price
                                total["over_book"]  = book_key
                        elif side == "Under":
                            if price > total.get("under_price", -9999):
                                total["under_price"] = price
                                total["under_book"]  = book_key

        games[event_id] = {
            "event_id":      event_id,
            "home_team":     home_full,
            "home_abbr":     home_abbr,
            "away_team":     away_full,
            "away_abbr":     away_abbr,
            "commence_time": commence,
            "h2h":           h2h   or None,
            "spread":        spread or None,
            "total":         total  or None,
        }

    logger.info("odds: fetched %d games", len(games))
    return games


# ── Player props ──────────────────────────────────────────────────────────────

# Only fetch props for games within this rolling window. Sized to reach the next
# game day from either scheduled refresh (Thu/Mon 10:00 UTC) with a little slack —
# every game still gets covered before kickoff, but games no longer get re-fetched
# many times over. Each event costs (markets returned × regions) credits, so this
# window is the single biggest lever on monthly credit spend.
PROPS_LOOKAHEAD_DAYS   = 4
PROPS_OPENER_BUFFER_DAYS = 7  # off-season fallback only — see _props_cutoff()
PROPS_REGION = "us"           # single region for props to minimise credit use

# How far each scheduled run looks, by weekday.
#
# The two windows are sized to partition the week rather than overlap it. Three
# days from Thursday morning reaches Sunday 09:00 UTC, which stops just short of
# the 13:30 kickoffs — so Thursday takes Thursday night, and any Friday or
# Saturday fixture, and Sunday takes the Sunday slate plus Sunday and Monday
# night. Every game is bought once.
#
# Thursday used to look four days, which reached across the whole Sunday slate
# and bought all thirteen of those games three days early; Sunday then bought
# the same thirteen again. That duplication was most of the bill: 647 credits in
# the worst calendar month against a 500 monthly quota, which is why the balance
# ran out in October with a week to go. At three days it is 377.
#
# Measured against the real schedule, not reasoned about — two results worth
# keeping because both are counter-intuitive:
#
#   - Shrinking Sunday saves almost nothing, about 5 credits a season. No NFL
#     game kicks off between Tuesday morning and Thursday evening, so the days
#     it gives up were already empty. Two days is kept because it is honest
#     about what the run is for, not because it saves anything.
#   - Going below three days on Thursday starts losing fixtures rather than
#     duplication: two days drops the late-season Saturday games, one day drops
#     the Friday ones as well, and neither is then picked up by Sunday's run
#     because they have already kicked off.
#
# What three days costs, and it is not nothing: Sunday's prop lines are now
# first seen on Sunday morning, so prop line movement for the main slate has
# nothing earlier to move from. Game lines are unaffected — the bulk h2h /
# spreads / totals call is a flat 3 credits for every game on the board and
# does not consult this window at all. Keeping the Thursday reading of Sunday
# props costs 647 a month, and the quota is 500, so it is not affordable.
PROPS_LOOKAHEAD_BY_WEEKDAY = {
    3: 2,   # Thursday — Thursday night and any Friday fixture
    5: 3,   # Saturday — Saturday's games through Monday night
}


def props_lookahead_days(now: datetime.datetime | None = None) -> int:
    """The lookahead for a run happening at `now`, in days."""
    now = now or datetime.datetime.utcnow()
    return PROPS_LOOKAHEAD_BY_WEEKDAY.get(now.weekday(), PROPS_LOOKAHEAD_DAYS)


def _props_cutoff(now: datetime.datetime, game_times: list) -> datetime.datetime:
    """
    Latest kickoff time we should fetch props for.

    Normally a rolling PROPS_LOOKAHEAD_DAYS from now. Deep in the off-season that
    window can fall entirely before the season starts and catch nothing at all —
    only then do we stretch to the first game plus PROPS_OPENER_BUFFER_DAYS so the
    opening week becomes available as soon as books post it.

    This is deliberately a fallback rather than max(rolling, opener): in-season the
    next game is usually a day or two out, so an unconditional max() would keep the
    cutoff ~7 days ahead and silently cancel out the short rolling window.
    """
    rolling_cutoff = now + datetime.timedelta(days=props_lookahead_days(now))
    if not game_times:
        return rolling_cutoff
    if any(t <= rolling_cutoff for t in game_times):
        return rolling_cutoff
    return min(game_times) + datetime.timedelta(days=PROPS_OPENER_BUFFER_DAYS)

def fetch_player_props(api_key: str, name_lookup: dict[str, str], games: dict, sleeper_players: dict | None = None) -> list:
    """
    Fetch player props per event (the bulk /odds endpoint does not support prop
    markets). Only processes games starting within the lookahead window, to
    avoid burning credits on fixtures that have no lines yet.

    See _props_cutoff() for how the lookahead window is sized.

    sleeper_players (nfl-helper.py's `filtered_players`) is the live Sleeper
    roster feed, refreshed every 4 hours — used to override nflverse's `team`
    field, which is frozen at last completed season's roster and goes stale
    the moment a player is traded in the current offseason.
    """
    import nflverse_stats as ns
    sleeper_players = sleeper_players or {}

    now = datetime.datetime.utcnow()

    dated_games = []  # (game, parsed commence_time)
    for g in games.values():
        try:
            t = datetime.datetime.fromisoformat(g["commence_time"].replace("Z", ""))
            dated_games.append((g, t))
        except Exception:
            pass

    cutoff = _props_cutoff(now, [t for _, t in dated_games])
    upcoming = [g for g, t in dated_games if now <= t <= cutoff]
    lookahead_days = (cutoff - now).days
    logger.info("odds: fetching props for %d events within %d days", len(upcoming), lookahead_days)

    player_data: dict[str, dict] = {}
    player_event: dict[str, dict] = {}
    player_meta: dict[str, dict] = {}

    for g in upcoming:
        event_id  = g["event_id"]
        home_abbr = g["home_abbr"]
        away_abbr = g["away_abbr"]
        commence  = g["commence_time"]

        url = f"{BASE_URL}/sports/{SPORT}/events/{event_id}/odds"
        params = {
            "apiKey":     api_key,
            "regions":    PROPS_REGION,
            "markets":    ",".join(PROP_MARKETS),
            "oddsFormat": ODDS_FORMAT,
        }
        try:
            resp = requests.get(url, params=params, timeout=15)
            _extract_headers(resp)
            if resp.status_code in FATAL_STATUSES:
                # Out of credits / bad key / rate limited. Abort the whole run —
                # continuing would return a partial (or empty) list that the
                # caller would then use to overwrite good data.
                raise OddsApiUnavailable(
                    f"props fetch rejected with HTTP {resp.status_code} — aborting refresh"
                )
            if resp.status_code in (404, 422):
                # No props available for this event yet
                continue
            resp.raise_for_status()
        except requests.exceptions.HTTPError:
            continue

        event = resp.json()

        # Collect all outcomes across all bookmakers, tagged with book key
        # market_outcomes[market_key][player_name_norm] = [{"name":side, "point":..., "price":..., "_book":...}]
        market_outcomes: dict[str, dict[str, list]] = {}

        for book in event.get("bookmakers", []):
            book_key = book["key"]
            for market in book.get("markets", []):
                mkey = market["key"]
                if mkey not in PROP_MARKETS:
                    continue
                market_outcomes.setdefault(mkey, {})
                for o in market.get("outcomes", []):
                    desc  = o.get("description", "")
                    norm  = _normalize(desc)
                    if not norm:
                        continue
                    market_outcomes[mkey].setdefault(norm, []).append({
                        "name":  o.get("name"),   # "Over"/"Under" (yardage) or "Yes"/"No" (anytime TD)
                        "point": o.get("point"),
                        "price": o.get("price"),
                        "_book": book_key,
                    })

        for mkey, players_outcomes in market_outcomes.items():
            for norm_name, outcomes in players_outcomes.items():
                sleeper_id = name_lookup.get(norm_name)
                if not sleeper_id:
                    continue

                # Determine line (use first point value found)
                line = next((o["point"] for o in outcomes if o.get("point") is not None), None)

                # Best over price (highest = best for bettor).
                # Line-based markets (pass/rush/rec yds) use "Over"/"Under".
                # Yes/No markets (anytime TD) have no line — "Yes" maps to the
                # "over" slot so the UI's existing Over/Under columns still work.
                over_outcomes  = [o for o in outcomes if o["name"] in ("Over", "Yes")]
                under_outcomes = [o for o in outcomes if o["name"] in ("Under", "No")]

                best_over_price, best_over_book   = None, None
                best_under_price, best_under_book = None, None

                for o in over_outcomes:
                    if o["price"] is not None:
                        if best_over_price is None or o["price"] > best_over_price:
                            best_over_price = o["price"]
                            best_over_book  = o["_book"]

                for o in under_outcomes:
                    if o["price"] is not None:
                        if best_under_price is None or o["price"] > best_under_price:
                            best_under_price = o["price"]
                            best_under_book  = o["_book"]

                player_data.setdefault(sleeper_id, {})
                existing = player_data[sleeper_id].get(mkey, {})

                # Keep whichever book/line we found first (all books should agree on the line)
                if mkey not in player_data[sleeper_id] or (
                    best_over_price is not None and
                    best_over_price > existing.get("best_over_price", -9999)
                ):
                    player_data[sleeper_id][mkey] = {
                        "line":             line,
                        "best_over_price":  best_over_price,
                        "best_over_book":   best_over_book,
                        "best_under_price": best_under_price,
                        "best_under_book":  best_under_book,
                    }

                # Store event context (first seen wins)
                if sleeper_id not in player_event:
                    player_event[sleeper_id] = {
                        "event_id":      event_id,
                        "home_abbr":     home_abbr,
                        "away_abbr":     away_abbr,
                        "commence_time": commence,
                    }

                # Store meta from nflverse, but prefer Sleeper's live team (nflverse's
                # team is frozen at last completed season and misses offseason trades)
                if sleeper_id not in player_meta:
                    p = ns.nflverse_player_stats.get(sleeper_id, {})
                    live_team = sleeper_players.get(sleeper_id, {}).get("team")
                    live_team = SLEEPER_TEAM_ABBR_FIX.get(live_team, live_team)
                    player_meta[sleeper_id] = {
                        "name":     p.get("name", ""),
                        "position": p.get("position", ""),
                        "team":     live_team or p.get("team", ""),
                    }

    # Compute value flags and assemble final list
    props_list = _compute_value_flags(player_data, player_event, player_meta)
    logger.info("odds: fetched props for %d players", len(props_list))
    return props_list


# ── Value flags ───────────────────────────────────────────────────────────────

VALUE_THRESHOLD = 0.10  # projection must beat the line by >10% to flag

# How hard to lean on the opponent-defence matchup when projecting.
#   projection = recent_form × (1 + DEF_ADJ_DAMPING × (matchup_factor − 1))
# 0.0 disables it entirely; 1.0 applies the raw defence-vs-position ratio.
#
# 0.20 is empirically chosen — see backtest_props.py. Across 2023-2025 the
# defence signal points the right way in all 15 market-seasons, but it is weak:
# the best achievable uniform gain is only ~0.35% MAE, and leaning harder makes
# more market-seasons worse than better. Keep this small and treat the Opp Def
# column as context rather than a strong predictor.
DEF_ADJ_DAMPING = 0.20
DEF_FACTOR_CLIP = (0.65, 1.55)  # stop one lopsided matchup from dominating


def _league_def_averages(team_stats: dict) -> dict:
    """League-wide mean allowed, as {basis: {stat: {pos: mean}}}, for matchup factors."""
    acc: dict = {}
    for t in team_stats.values():
        for basis, stats in (t.get("def_stat_allowed") or {}).items():
            for stat, per_pos in (stats or {}).items():
                for pos, val in (per_pos or {}).items():
                    if val:  # ignore 0.0 / None — a position with no data yet
                        acc.setdefault(basis, {}).setdefault(stat, {}).setdefault(pos, []).append(val)
    return {
        basis: {stat: {pos: sum(v) / len(v) for pos, v in per_pos.items()}
                for stat, per_pos in stats.items()}
        for basis, stats in acc.items()
    }


def _market_game_value(week_entry: dict, mkey: str) -> float | None:
    """
    One game's value for this market. Binary markets collapse to 1/0 — scoring
    twice in a game is still just one hit for an anytime-TD bet.
    """
    cols = PROP_GAME_STAT_COLS.get(mkey)
    if not cols:
        return None
    total = sum(week_entry.get(c, 0.0) or 0.0 for c in cols)
    if mkey in BINARY_MARKETS:
        return 1.0 if total >= 1 else 0.0
    return round(total, 1)


def _implied_probability(decimal_price: float | None) -> float | None:
    """Decimal odds → implied probability (2.00 → 0.50). Vig is not removed."""
    if not decimal_price or decimal_price <= 0:
        return None
    return round(1.0 / decimal_price, 4)


def _opponent_defense(mkey: str, position: str, team: str, event: dict, team_stats: dict,
                      league_avg: dict | None = None) -> dict | None:
    """
    Rank + per-game value the player's opponent allows for this market's stat,
    to the player's own position. Prefers the last-5-games figure, falling
    back to season-long when rolling5 has no games yet (mirrors the has_r5
    fallback pattern in routes_odds.py's _ou_eval).
    """
    home_abbr = event.get("home_abbr")
    away_abbr = event.get("away_abbr")
    opponent  = away_abbr if team == home_abbr else (home_abbr if team == away_abbr else None)
    pos_key   = POS_DEF_KEY.get(position)
    stat_key  = MARKET_TO_DEF_STAT.get(mkey)
    if not (opponent and pos_key and stat_key):
        return None

    opp     = team_stats.get(opponent, {})
    allowed = opp.get("def_stat_allowed", {})
    rank    = opp.get("def_stat_rank", {})

    season_val  = (allowed.get("season", {}).get(stat_key) or {}).get(pos_key)
    r5_val      = (allowed.get("rolling5", {}).get(stat_key) or {}).get(pos_key)
    season_rank = (rank.get("season", {}).get(stat_key) or {}).get(pos_key)
    r5_rank     = (rank.get("rolling5", {}).get(stat_key) or {}).get(pos_key)

    use_r5 = bool(r5_val)
    value  = r5_val if use_r5 else season_val
    display_rank = r5_rank if use_r5 else season_rank
    if value is None or display_rank is None:
        return None

    basis = "rolling5" if use_r5 else "season"

    # Matchup factor: how this defence compares to the league average for the
    # same stat+position. >1 = softer than average, <1 = tougher.
    factor = None
    lg = ((league_avg or {}).get(basis, {}).get(stat_key) or {}).get(pos_key)
    if lg:
        factor = round(min(max(value / lg, DEF_FACTOR_CLIP[0]), DEF_FACTOR_CLIP[1]), 3)

    return {
        "rank":         display_rank,
        "total_teams":  len(team_stats) or 32,
        "value":        value,
        "basis":        basis,
        "factor":       factor,
    }


def _compute_value_flags(
    player_data: dict,
    player_event: dict,
    player_meta: dict,
) -> list:
    import nflverse_stats as ns

    league_avg = _league_def_averages(ns.nflverse_team_stats)

    result = []
    for sleeper_id, markets in player_data.items():
        p = ns.nflverse_player_stats.get(sleeper_id, {})
        rolling = p.get("rolling_5") or p.get("rolling_3") or {}
        meta    = player_meta.get(sleeper_id, {})
        event   = player_event.get(sleeper_id, {})

        # Emit markets in PROP_MARKETS order so a player's rows always appear in
        # the same order in the UI, rather than whatever order the books returned.
        enriched_markets = {}
        ordered = sorted(markets.items(), key=lambda kv: PROP_MARKETS.index(kv[0]) if kv[0] in PROP_MARKETS else len(PROP_MARKETS))
        for mkey, m in ordered:
            entry = dict(m)
            is_binary = mkey in BINARY_MARKETS

            # Last 5 individual games for this market's stat (oldest → newest)
            weekly = p.get("weekly") or []
            last5 = []
            for w in weekly[-5:]:
                v = _market_game_value(w, mkey)
                if v is not None:
                    last5.append({"week": w.get("week"), "value": v})
            entry["last5"] = last5

            if is_binary:
                # Hit rate over *every* game we have, not just the last five —
                # five games only yields rates of 0, .2, .4, .6, .8, 1.0, which is
                # far too coarse to compare against a bookmaker's probability.
                all_games = [_market_game_value(w, mkey) for w in weekly]
                all_games = [v for v in all_games if v is not None]
                rolling_avg = (sum(all_games) / len(all_games)) if all_games else None
                entry["sample_games"] = len(all_games)
                # The "line" is whatever probability the price implies.
                line = _implied_probability(m.get("best_over_price"))
                entry["implied_prob"] = line
                entry["grade_threshold"] = BINARY_THRESHOLD
            else:
                rolling_stat_key = PROP_ROLLING_KEY.get(mkey)
                rolling_avg      = rolling.get(rolling_stat_key) if rolling_stat_key else None
                line             = m.get("line")
                entry["grade_threshold"] = line

            # Opponent defence vs. this player's position, for this market's stat
            opp_def = _opponent_defense(
                mkey, meta.get("position", ""), meta.get("team", ""), event,
                ns.nflverse_team_stats, league_avg,
            )

            # Projection = recent form, nudged by how soft/tough the matchup is.
            # The edge is measured off this projection, not off raw recent form.
            projection = rolling_avg
            factor = (opp_def or {}).get("factor")
            if rolling_avg is not None and factor:
                projection = rolling_avg * (1 + DEF_ADJ_DAMPING * (factor - 1))
                if is_binary:
                    projection = min(projection, 1.0)  # it is a probability

            value_flag = None
            value_pct  = None
            threshold = BINARY_VALUE_THRESHOLD if is_binary else VALUE_THRESHOLD
            if projection is not None and line and line > 0:
                diff = (projection - line) / line
                if diff > threshold:
                    value_flag = "over"
                    value_pct  = round(diff, 3)
                # No book prices the player *not* scoring, so an under on a yes/no
                # market is a call that could never be placed. It also fires
                # constantly — a player yet to score projects 0.0, which is under
                # every price going — and it comes in whenever he simply does not
                # score, which flattered the hit rate badly.
                elif diff < -threshold and not is_binary:
                    value_flag = "under"
                    value_pct  = round(diff, 3)

            rnd = 3 if is_binary else 1
            entry["rolling_avg"] = round(rolling_avg, rnd) if rolling_avg is not None else None
            entry["projection"]  = round(projection, rnd) if projection is not None else None
            entry["value_flag"]  = value_flag
            entry["value_pct"]   = value_pct
            entry["opp_defense"] = opp_def

            enriched_markets[mkey] = entry

        result.append({
            "sleeper_id":    sleeper_id,
            "name":          meta.get("name", ""),
            "position":      meta.get("position", ""),
            "team":          meta.get("team", ""),
            "event_id":      event.get("event_id"),
            "home_abbr":     event.get("home_abbr"),
            "away_abbr":     event.get("away_abbr"),
            "commence_time": event.get("commence_time"),
            "props":         enriched_markets,
        })

    return result


# ── Refresh schedule ─────────────────────────────────────────────────────────
#
# Defined here rather than at the scheduler so the same spec drives both the
# cron trigger and the "next / overdue" figures reported on /odds/status.

# Thursday takes Thursday night and anything on Friday. Saturday takes
# everything from Saturday's own fixtures through Monday night — by Saturday
# morning the whole slate is posted, which the old four-day Thursday window
# demonstrated by successfully pulling 317 players' Sunday props three days
# out. The two windows meet and do not overlap, so every game is bought once.
#
# Saturday rather than Sunday morning for two reasons. It is a day earlier, so
# there is time to act on a line and time to notice a failed run before kickoff;
# and it is the only placement that covers the late-season Saturday fixtures
# without a third run. The cost is that lines are read a day further from
# close, which for finding value is arguably the right side to be on.
#
# Sunday used to hold this slot, and Monday before that — which meant the
# biggest slate of the week was priced off lines fetched the previous Thursday.
REFRESH_CRON_DAYS = ("thu", "sat")
REFRESH_WEEKDAYS  = (3, 5)   # datetime.weekday(): Mon=0 … Thu=3, Sat=5

# Local rather than UTC, so the run stays at the same hour of the morning either
# side of the October clock change instead of drifting to 11:00.
REFRESH_HOUR_LOCAL = 10
REFRESH_TIMEZONE_NAME = "Europe/Stockholm"

try:
    from zoneinfo import ZoneInfo
    REFRESH_TIMEZONE = ZoneInfo(REFRESH_TIMEZONE_NAME)
except ImportError:  # pragma: no cover - stdlib on every version we run
    import pytz
    REFRESH_TIMEZONE = pytz.timezone(REFRESH_TIMEZONE_NAME)


def _scheduled_runs_around(now: datetime.datetime) -> tuple[datetime.datetime, datetime.datetime]:
    """The most recent scheduled refresh at or before `now`, and the next one after."""
    # `now` is naive UTC, so each slot is built at the scheduled local hour and
    # converted back. Doing it the other way round — assuming a fixed UTC hour —
    # is what would drift by an hour every winter.
    slots = []
    for delta in range(-8, 9):
        d = (now + datetime.timedelta(days=delta)).date()
        if d.weekday() in REFRESH_WEEKDAYS:
            local = datetime.datetime.combine(
                d, datetime.time(REFRESH_HOUR_LOCAL, 0), tzinfo=REFRESH_TIMEZONE)
            slots.append(local.astimezone(datetime.timezone.utc).replace(tzinfo=None))
    slots.sort()
    prev = max((s for s in slots if s <= now), default=None)
    nxt  = min((s for s in slots if s > now), default=None)
    return prev, nxt


# ── Serving-data cache ───────────────────────────────────────────────────────
#
# odds_history/odds_props_history are grading records: frozen, written only by
# the snapshot job, and missing the book prices the UI needs. They cannot stand
# in for what we serve. This cache is the live data itself, so a restart that
# cannot reach the API (out of credits, most likely) still serves the last good
# fetch instead of an empty page.
#
# 5 days matches the widest legitimate gap between scheduled refreshes
# (Sat -> Thu), so a restart only spends credits when we have actually missed a
# scheduled run rather than on every boot. Thu -> Sat is two.
#
# This has to move whenever the refresh days do. Left at the old four days, a
# restart on the Tuesday or Wednesday would read as a missed run and buy a
# refresh it did not need — and a host on a free tier restarts often.
STARTUP_REFRESH_MAX_AGE_HOURS = 120


def export_cache() -> dict:
    """
    Snapshot the currently-served odds for persistence. The containers are
    copied: returning the live ones would alias them, so a later refresh
    clearing them in place would empty the snapshot too.
    """
    return {
        "games":             dict(odds_games),
        "props":             list(odds_props),
        "last_updated":      odds_last_updated,
        "credits_remaining": odds_credits_remaining,
    }


def import_cache(data: dict) -> int:
    """Restore previously-served odds. Returns how many games were loaded."""
    global odds_last_updated, odds_credits_remaining
    if not data:
        return 0
    odds_games.clear(); odds_games.update(data.get("games") or {})
    odds_props.clear(); odds_props.extend(data.get("props") or [])
    odds_last_updated = data.get("last_updated") or odds_last_updated
    if data.get("credits_remaining") is not None:
        odds_credits_remaining = data["credits_remaining"]
    logger.info("odds: restored cache — %d games, %d players (as of %s)",
                len(odds_games), len(odds_props), odds_last_updated)
    return len(odds_games)


def cache_age_hours() -> float | None:
    """How old the odds we are serving are, or None if we have none."""
    if not odds_last_updated:
        return None
    try:
        then = datetime.datetime.fromisoformat(odds_last_updated.replace("Z", ""))
    except Exception:
        return None
    return round((datetime.datetime.utcnow() - then).total_seconds() / 3600.0, 2)


def refresh_overdue_hours() -> float:
    """
    How far past a scheduled refresh we are. Non-zero only when the last
    scheduled slot came and went without the data being updated — i.e. a run
    was actually missed, not merely that time has passed since the last one.
    """
    now = datetime.datetime.utcnow()
    prev, _ = _scheduled_runs_around(now)
    if prev is None or not odds_last_updated:
        return 0.0
    try:
        updated = datetime.datetime.fromisoformat(odds_last_updated.replace("Z", ""))
    except Exception:
        return 0.0
    if updated >= prev:
        return 0.0
    return round((now - prev).total_seconds() / 3600.0, 2)


def games_within_window(within_days: int | None = None) -> int:
    """How many known games kick off inside the given window."""
    now = datetime.datetime.utcnow()
    if within_days is None:
        within_days = props_lookahead_days(now)
    cutoff = now + datetime.timedelta(days=within_days)
    n = 0
    for g in odds_games.values():
        try:
            t = datetime.datetime.fromisoformat((g.get("commence_time") or "").replace("Z", ""))
        except Exception:
            continue
        if now <= t <= cutoff:
            n += 1
    return n


def should_run_scheduled_refresh() -> tuple[bool, str]:
    """
    Whether a scheduled refresh is worth its credits right now.

    Skipped when nothing kicks off inside the normal rolling window. That is
    exactly the case where the opener buffer would fire and fetch the whole of
    week 1 — the single most expensive refresh there is, spent on games over a
    week out whose lines are barely posted and will have moved by kickoff.

    It resumes on its own as soon as the first game comes into range — but only
    while the games it is counting are still ahead of us, which is why the
    staleness check below exists.
    """
    if not odds_games:
        return True, "no games held yet"

    # The window is measured against the games we are holding, so once what we
    # hold is old enough that every game in it has already been played, the
    # count is zero and stays zero: the run skips, the cache is never updated,
    # and the next run counts the same dead games again. The promise of
    # resuming automatically cannot be kept from there.
    #
    # Seen in production: the Thursday and Saturday runs both skipped, nothing
    # had spent a credit in the whole billing period, and the served odds were
    # 22 days old while the status note still said it would resume by itself.
    #
    # Measured against the same threshold the boot-time fetch uses, so "too old
    # to be worth keeping" means one thing in both places.
    age = cache_age_hours()
    if age is not None and age >= STARTUP_REFRESH_MAX_AGE_HOURS:
        return True, (f"held odds are {age:.0f}h old, past the "
                      f"{STARTUP_REFRESH_MAX_AGE_HOURS}h mark — refreshing "
                      f"whatever the window says")

    days = props_lookahead_days()
    n = games_within_window(days)
    if n:
        return True, f"{n} game(s) within {days} days"
    return False, (f"no games within {days} days — skipping to avoid a "
                   f"full opener-week fetch; will resume automatically")


def should_refresh_on_startup() -> bool:
    """
    Skip the boot-time fetch when the restored data is still recent. Every
    refresh costs credits, and on a host that restarts often this would
    otherwise re-fetch on every single boot.
    """
    if not odds_games and not odds_props:
        return True                      # nothing to serve, must fetch
    age = cache_age_hours()
    return age is None or age >= STARTUP_REFRESH_MAX_AGE_HOURS


# ── History snapshot ─────────────────────────────────────────────────────────

def _season_for_commence(commence_time: str) -> int | None:
    """
    The NFL season a kickoff belongs to. January and February games belong to the
    season that began the previous autumn.
    """
    if not commence_time:
        return None
    try:
        d = datetime.datetime.fromisoformat(commence_time.replace("Z", "")).date()
    except Exception:
        return None
    return d.year - 1 if d.month <= 2 else d.year


def _week_for_commence(commence_time: str) -> int | None:
    """
    Map a kickoff timestamp to its NFL week via the nflverse schedule.

    commence_time is UTC, so a Sunday-night ET game lands on the following UTC
    date — check the previous day too before giving up.
    """
    import nflverse_stats as ns
    if not commence_time:
        return None
    try:
        d = datetime.datetime.fromisoformat(commence_time.replace("Z", "")).date()
    except Exception:
        return None
    for day in (d.isoformat(), (d - datetime.timedelta(days=1)).isoformat()):
        for week, games in (ns.nflverse_games or {}).items():
            for g in games:
                if g.get("gameday") == day:
                    try:
                        return int(week)
                    except (TypeError, ValueError):
                        return None
    return None


def snapshot_current_props() -> tuple[int, int]:
    """
    Freeze the current prop lines alongside the projection we made, so the call
    can be graded once the game is played. Returns (added, updated).

    Entries stay open to updates until kickoff, so what we keep is the last line
    we saw before the game — the one you could actually have bet. The line first
    observed is preserved separately so line movement stays visible.
    """

    ensure_props_history()
    now = datetime.datetime.utcnow()
    added = updated = 0

    for p in odds_props:
        commence = p.get("commence_time")
        try:
            started = datetime.datetime.fromisoformat((commence or "").replace("Z", "")) <= now
        except Exception:
            started = False

        for mkey, m in (p.get("props") or {}).items():
            # No point freezing a call on a market we no longer buy and no
            # longer serve. The cached fetch still carries these until a
            # refresh lands, which without credits could be a while.
            if mkey in RETIRED_PROP_MARKETS:
                continue
            key = f"{p.get('event_id')}:{p.get('sleeper_id')}:{mkey}"
            existing = odds_props_history.get(key)
            if existing and started:
                continue  # frozen once the game is under way

            snap = {
                "event_id":      p.get("event_id"),
                "sleeper_id":    p.get("sleeper_id"),
                "name":          p.get("name"),
                "position":      p.get("position"),
                "team":          p.get("team"),
                "home_abbr":     p.get("home_abbr"),
                "away_abbr":     p.get("away_abbr"),
                "commence_time": commence,
                "nfl_week":      _week_for_commence(commence),
                "market":        mkey,
                "line":          m.get("line"),
                "grade_threshold": m.get("grade_threshold"),
                "implied_prob":  m.get("implied_prob"),
                "price":         m.get("best_over_price"),
                "projection":    m.get("projection"),
                "rolling_avg":   m.get("rolling_avg"),
                "value_flag":    m.get("value_flag"),
                "value_pct":     m.get("value_pct"),
                "opp_rank":      (m.get("opp_defense") or {}).get("rank"),
                "opp_factor":    (m.get("opp_defense") or {}).get("factor"),
                "snapshotted_at": now.isoformat() + "Z",
            }
            if existing:
                snap["first_line"]    = existing.get("first_line")
                snap["first_seen_at"] = existing.get("first_seen_at")
                updated += 1
            else:
                snap["first_line"]    = m.get("line")
                snap["first_seen_at"] = now.isoformat() + "Z"
                added += 1
            odds_props_history[key] = snap

    return added, updated


# How much prop history to keep. Every snapshot is a line we froze before a
# game so the call could be graded afterwards; once a game is a fortnight past,
# it has been graded and read.
#
# Measured, after it took the instance down: 6,763 snapshots had accumulated
# across weeks 1-13, 4.25 MB of JSON. Parsing that at the end of a boot — where
# RSS already sat at 307 MB of 512 after the player fetch, the DFS scrape and
# nflverse — exited the process with code 9, repeatedly, so every restart
# crash-looped in the same place. Two weeks keeps 1,437 of those snapshots and
# 0.90 MB, which parses without drama.
PROPS_HISTORY_KEEP_DAYS = 14

# Loading the history is deferred to whoever first needs it, rather than done at
# boot. Nothing in initialisation reads it, so the old arrangement paid its
# whole cost at the worst possible moment for no benefit.
_props_history_loader = None
_props_history_loaded = False


def set_props_history_loader(load):
    """Register how to load the prop history. Called once, by the app."""
    global _props_history_loader
    _props_history_loader = load


def ensure_props_history():
    """
    Load the prop history if it has not been loaded yet.

    Guarded at the top of both functions that read it, so every caller — the
    snapshot job, the admin snapshot route and /odds/prop-results in the odds
    blueprint — is covered without any of them having to remember.

    One attempt per process, deliberately. A load that fails leaves the history
    empty, which degrades grading to "nothing recorded"; retrying on every
    request would mean repeating whatever went wrong, and what went wrong last
    time was running out of memory.
    """
    global _props_history_loaded
    if _props_history_loaded:
        return
    _props_history_loaded = True
    if _props_history_loader is None:
        return
    try:
        _props_history_loader()
    except Exception as e:
        logger.warning("odds: could not load the prop history: %s", e)


def _snapshot_moment(snap):
    """When a snapshot's game kicked off, for deciding whether to keep it."""
    for field in ("commence_time", "snapshotted_at"):
        raw = (snap or {}).get(field)
        if not raw:
            continue
        try:
            return datetime.datetime.fromisoformat(
                str(raw).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            continue
    return None


def prune_props_history(days=None):
    """
    Drop snapshots older than the keep window. Returns how many went.

    A snapshot whose moment cannot be read at all is dropped too: grading
    resolves a snapshot's week from its commence time, so one without a
    readable date can never be graded and would otherwise accumulate for ever.

    Future games are kept — their commence time is ahead of the cutoff, which
    is the whole reason the comparison is on kickoff rather than on when the
    snapshot was taken.
    """
    days = PROPS_HISTORY_KEEP_DAYS if days is None else int(days)
    cutoff = (datetime.datetime.now(datetime.timezone.utc)
              - datetime.timedelta(days=days))

    doomed = []
    for key, snap in odds_props_history.items():
        moment = _snapshot_moment(snap)
        if moment is None or moment < cutoff:
            doomed.append(key)

    for key in doomed:
        del odds_props_history[key]
    if doomed:
        logger.info("odds: pruned %d prop snapshots older than %d days (%d kept)",
                    len(doomed), days, len(odds_props_history))
    return len(doomed)


def grade_props_history() -> list:
    """
    Join snapshotted prop lines with what actually happened, from the nflverse
    weekly logs. Ungraded entries (game not played, or no stat line yet) come
    back with result=None rather than being dropped.
    """
    import nflverse_stats as ns

    ensure_props_history()

    graded = []
    for snap in odds_props_history.values():
        entry = dict(snap)
        actual = None

        # Resolve the week lazily: at snapshot time the schedule for the season
        # in question may not be loaded yet (nflverse only rolls over to the new
        # season in September), and snapshots freeze at kickoff — so a week left
        # unresolved then would strand the record as ungradeable forever.
        wk = snap.get("nfl_week") or _week_for_commence(snap.get("commence_time"))
        entry["nfl_week"] = wk

        # Week numbers repeat every season, so grading a 2026 prop against whatever
        # sits in week 1 of the 2025 logs would produce a confident, wrong answer.
        # Stats can legitimately lag the schedule early in a season; leave those
        # ungraded until the stats catch up.
        snap_season = _season_for_commence(snap.get("commence_time"))
        stats_season = ns.nflverse_current_season
        season_matches = (snap_season is None or stats_season is None
                          or snap_season == stats_season)

        p = ns.nflverse_player_stats.get(snap.get("sleeper_id"), {})
        if wk and season_matches:
            for w in p.get("weekly") or []:
                if w.get("week") == wk:
                    actual = _market_game_value(w, snap.get("market"))
                    break

        entry["actual"] = actual
        flag = snap.get("value_flag")
        # Yardage markets grade against the posted line; yes/no markets against
        # the 0.5 "did it happen" threshold, since they have no line.
        threshold = snap.get("grade_threshold")
        if threshold is None:
            threshold = BINARY_THRESHOLD if snap.get("market") in BINARY_MARKETS else snap.get("line")
        # Our own call is judged against the price's implied probability, not 0.5
        call_ref = snap.get("implied_prob") if snap.get("market") in BINARY_MARKETS else threshold

        if actual is None or threshold is None:
            entry["result"] = None
        else:
            if actual > threshold:
                outcome = "over"
            elif actual < threshold:
                outcome = "under"
            else:
                outcome = "push"
            proj = snap.get("projection")
            entry["result"] = {
                "outcome": outcome,
                # Did our flagged call land? None when we made no call or it pushed.
                "call_correct": (flag == outcome) if (flag and outcome != "push") else None,
                # Did the projection sit on the correct side, flagged or not?
                "projection_side_correct": (
                    None if outcome == "push" or proj is None or call_ref is None
                    else (("over" if proj > call_ref else "under") == outcome)
                ),
            }
        graded.append(entry)

    graded.sort(key=lambda r: (r.get("commence_time") or ""), reverse=True)
    return graded


def opening_game_lines(event_id: str) -> dict | None:
    """Spread and total as they stood the first time we saw this game.

    The snapshot job writes a game once and then leaves it — deliberately, so
    the record of what was offered cannot be edited after the fact. That makes
    odds_history the opening line, and the live odds_games the current one, so
    the movement between them is already recorded and only needed joining up.
    """
    snap = odds_history.get(event_id)
    if not snap:
        return None
    return {
        "home_spread": (snap.get("spread") or {}).get("home_spread"),
        "total":       (snap.get("total") or {}).get("line"),
        "seen_at":     snap.get("snapshotted_at"),
    }


def opening_prop_line(event_id: str, sleeper_id: str, market: str) -> dict | None:
    """What this prop's line was when first snapshotted.

    Props, unlike games, keep being updated until kickoff — so the history
    carries first_line alongside the latest, and this reads the former.
    """
    snap = odds_props_history.get(f"{event_id}:{sleeper_id}:{market}")
    if not snap:
        return None
    return {"line": snap.get("first_line"), "seen_at": snap.get("first_seen_at")}


def snapshot_current_games(ou_eval_fn) -> int:
    """Copy current odds_games into odds_history. Idempotent — skips existing event_ids."""
    added = 0
    for event_id, game in odds_games.items():
        if event_id not in odds_history:
            entry = dict(game)
            total_line = (game.get("total") or {}).get("line")
            entry["ou_eval"] = ou_eval_fn(game.get("home_abbr", ""), game.get("away_abbr", ""), total_line)
            entry["snapshotted_at"] = datetime.datetime.utcnow().isoformat() + "Z"
            odds_history[event_id] = entry
            added += 1
    return added


# ── Refresh orchestrator ──────────────────────────────────────────────────────

def refresh_odds_data(api_key: str | None = None, sleeper_players: dict | None = None) -> None:
    """
    Download and rebuild all odds in-memory data. Safe to call repeatedly.
    sleeper_players (nfl-helper.py's `filtered_players`) is passed through to
    fetch_player_props to keep the player→team mapping accurate across trades.
    """
    global odds_games, odds_props, odds_last_updated, odds_last_error, odds_last_attempt

    odds_last_attempt = datetime.datetime.utcnow().isoformat() + "Z"

    if not api_key:
        odds_last_error = "no ODDS_API_KEY set"
        logger.warning("odds: no ODDS_API_KEY set, skipping refresh")
        return

    logger.info("odds: refreshing")
    try:
        name_lookup = _build_name_lookup()

        games = fetch_game_odds(api_key)

        # Game lines do not depend on nflverse, so commit them either way.
        odds_games.clear()
        odds_games.update(games)
        odds_last_updated = datetime.datetime.utcnow().isoformat() + "Z"

        # Props are matched to players by name via nflverse. With no lookup every
        # response would match nothing, so fetching would spend a credit per event
        # to build an empty list — and then that list would replace good props.
        # Keep what we have, and say why. Happens for the first weeks of a season,
        # before nflverse publishes the new year's stats.
        if not name_lookup:
            odds_last_error = ("nflverse player data unavailable — props not refreshed "
                               "(kept previous set); game lines updated")
            logger.warning("odds: %s", odds_last_error)
            return

        # Props are only swapped in once fetched in full, so a failure part-way
        # leaves the previous set untouched rather than half-replacing it.
        props = fetch_player_props(api_key, name_lookup, games, sleeper_players)
        odds_props.clear()
        odds_props.extend(props)
        odds_last_error = None

        logger.info(
            "odds: done — %d games, %d players with props, credits_remaining=%s",
            len(odds_games), len(odds_props), odds_credits_remaining,
        )
    except OddsApiUnavailable as e:
        odds_last_error = str(e)
        logger.error(
            "odds: refresh aborted (%s). Keeping existing data: %d games, %d players.",
            e, len(odds_games), len(odds_props),
        )
    except Exception as e:
        odds_last_error = f"{type(e).__name__}: {e}"
        logger.exception("odds: refresh failed")
