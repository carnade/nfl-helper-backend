"""
DFS Salaries and Stats Scraper for DailyFantasyFuel (DraftKings)

This scraper fetches DFS salaries and projections from DailyFantasyFuel.com
for DraftKings NFL contests.
"""

import os
import requests
from urllib.parse import urlparse
from bs4 import BeautifulSoup
import logging
import re
from typing import Dict, List, Optional
from datetime import datetime

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


# The opening tag of a player row. Matched against the raw HTML so the row
# bodies are never parsed — see the note in scrape_dff_projections.
ROW_TAG_RE = re.compile(r'<tr[^>]*\bprojections-listing\b[^>]*>', re.I)

# DailyFantasyFuel now renders the top 25 players of a slate to anyone not
# logged in and puts the rest behind a free account, ending the table with
# "Log In or create a free account to see all players". Nothing about the
# response says so otherwise: it is a 200, it is 380 KB, the markup is
# unchanged and the rows that are there parse perfectly. The scrape ran for
# three days looking like a success while storing a quarter of each slate.
#
# Matched on the page's own words rather than on the row count, because a
# genuinely small slate — a single-game showdown — is not the same thing and
# must not be thrown away.
GATE_TEXT_RE = re.compile(r'create a free account to see all players', re.I)


def _as_float(value):
    """A number from the feed, or None. The feed uses null for "no figure"."""
    if value in (None, ''):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# What the slate feed has no answer for, so a caller can keep an earlier
# scrape's figures instead of replacing them with these nulls.
#
# Deliberately these four and not "every null a feed row carries". A null
# injury_status is a real answer — the player is no longer questionable — and
# keeping the old "Q" over it would be worse than useless. These four are
# columns the feed does not have at all, which is a different thing from a
# column whose current value is nothing.
#
# Module level rather than an attribute of the scraper, because it describes
# the feed rather than the object that reads it — and because a name on the
# class is one a test can replace wholesale, which is how this was first
# written and how it silently stopped preserving anything.
FEED_BLIND_FIELDS = ('season_avg', 'l5_avg', 'l10_avg', 'over_under')


class DFFAccountGate(RuntimeError):
    """The projections page served its logged-out preview instead of the slate."""



class DFFSalariesScraper:
    """Scraper for DailyFantasyFuel DraftKings NFL projections and salaries"""
    
    def __init__(self, cookie=None):
        self.base_url = "https://www.dailyfantasyfuel.com/nfl/projections/draftkings"
        self.slates_api_url = "https://www.dailyfantasyfuel.com/data/slates/recent/NFL/draftkings"
        self.session = requests.Session()
        # DailyFantasyFuel bounces an outdated browser to its homepage. The
        # Chrome 91 string that used to be here — a 2021 build — started getting
        # a 302 to "/" on the projections pages, which requests followed, so the
        # scrape parsed 307 KB of homepage, found no rows and reported "no
        # players found (this may be normal if data isn't available yet)". The
        # slates JSON is not gated, so slate discovery kept working and the logs
        # looked like the site simply had no data posted yet.
        #
        # Worth knowing if this returns: the page loads fine with no User-Agent
        # at all. It is specifically an old one that gets turned away.
        self.session.headers.update({
            'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
                          'AppleWebKit/537.36 (KHTML, like Gecko) '
                          'Chrome/131.0.0.0 Safari/537.36'
        })

        # A logged-in session, either handed in by the caller or found in
        # DFF_COOKIE.
        #
        # The site's own login is AWS Cognito — OAuth2 redirect, CSRF token and
        # device fingerprinting — which is automatable but brittle, and a login
        # from a datacentre IP is exactly what its risk scoring is looking for.
        # So this process never logs in: refresh_dff_cookie.py does it on a
        # laptop and leaves the cookie where the scrape can find it, and the
        # credentials stay off the server entirely.
        #
        # The parameter wins over the environment, because the stored cookie is
        # the fresh one and the environment variable is whatever was pasted in
        # last. Passing it rather than writing os.environ keeps the override
        # visible at the call site; there is no environment mutation anywhere
        # else in this codebase and a hidden one is unfindable later.
        #
        # Taken verbatim rather than one named cookie, because which of them
        # carries the session is DFF's business and may change.
        self.cookie_source = None
        if cookie and str(cookie).strip():
            self.cookie_source = 'store'
        else:
            cookie = os.environ.get('DFF_COOKIE', '')
            if cookie.strip():
                self.cookie_source = 'env'
        cookie = str(cookie or '').strip()

        # Quotes round the whole value are a .env convention — python-dotenv
        # eats them, a hosting panel's environment field does not — and this
        # value gets pasted into both. Left on, they land on whichever cookie
        # happens to sit at each end of the string: harmless when that is a
        # Google Analytics one, fatal when the browser ordered a session chunk
        # there instead, and the symptom is a silent return to the 25-row
        # preview. Not worth leaving to the order the cookies came out in.
        if len(cookie) >= 2 and cookie[0] == cookie[-1] and cookie[0] in ('"', "'"):
            cookie = cookie[1:-1].strip()

        self.has_cookie = bool(cookie)
        # Set when a slate had to be read from the feed instead of the page.
        self.used_feed_fallback = False
        if cookie:
            self.session.headers['Cookie'] = cookie
            logger.info(
                "Scraping as a logged-in session; cookie came from %s",
                "the stored refresh" if self.cookie_source == 'store' else "DFF_COOKIE",
            )

            # The session lives in an AWS load-balancer cookie, and the balancer
            # splits it across AWSELBAuthSessionCookie-0, -1 and so on when it
            # outgrows the 4 KB a cookie may hold. Copying only the first chunk
            # produces a value that looks complete and authenticates as nobody,
            # which is the likeliest way this gets set wrong.
            if 'AWSELBAuthSessionCookie' not in cookie:
                logger.warning(
                    "The cookie carries no AWSELBAuthSessionCookie — that is the "
                    "one holding the session, and it comes in numbered parts. "
                    "Copy the whole value, every part of it."
                )
    
    def get_active_main_slate(self, date: str = None) -> Optional[str]:
        """
        Get the active main slate URL from DFF API.
        Always selects the slate with the most teams (typically the main slate).
        NEVER returns showdown slates - only non-showdown slates are considered.
        If no slates found for the given date, tries recent dates.
        
        Args:
            date: Date in format YYYY-MM-DD (defaults to today)
            
        Returns:
            Slate URL string (e.g., "210E7") or None if not found (including if only showdown slates exist)
        """
        if not date:
            date = datetime.now().strftime("%Y-%m-%d")
        
        # Try the requested date first, then try future dates (tomorrow, day after) for current week slates
        dates_to_try = [date]
        
        # Add future dates to find current week's main slate
        from datetime import timedelta
        current_date = datetime.strptime(date, "%Y-%m-%d")
        for i in range(1, 4):  # Try next 3 days
            dates_to_try.append((current_date + timedelta(days=i)).strftime("%Y-%m-%d"))
        
        # Also try recent dates as fallback
        for i in range(1, 4):
            dates_to_try.append((current_date - timedelta(days=i)).strftime("%Y-%m-%d"))
        
        for try_date in dates_to_try:
            try:
                # Make request to slates API
                params = {'date': try_date}
                response = self.session.get(self.slates_api_url, params=params, timeout=10)
                response.raise_for_status()
                
                data = response.json()
                slates = data.get('slates', [])
                
                if not slates:
                    logger.warning(f"No slates found for date {try_date}")
                    continue
                
                # Filter out showdown slates - NEVER use showdown slates for prices
                non_showdown_slates = [s for s in slates if s.get('showdown_flag', 0) == 0]
                
                if not non_showdown_slates:
                    logger.warning(f"No non-showdown slates found for date {try_date} (only showdown slates available, skipping)")
                    continue
                
                # Find the slate with the most games (only from non-showdown slates)
                # Prioritize game_count over team_count to get the largest slate
                main_slate = max(non_showdown_slates, key=lambda s: (s.get('game_count', 0), s.get('team_count', 0)))
                
                slate_url = main_slate.get('url')
                team_count = main_slate.get('team_count', 0)
                slate_type = main_slate.get('slate_type', 'Unknown')
                
                game_count = main_slate.get('game_count', 0)
                logger.info(f"Selected main slate for {try_date}: {slate_type} with {game_count} games ({team_count} teams) (URL: {slate_url})")
                
                return slate_url
                
            except requests.RequestException as e:
                logger.warning(f"Error fetching slate data for {try_date}: {e}")
                continue
            except (KeyError, ValueError) as e:
                logger.warning(f"Error parsing slate data for {try_date}: {e}")
                continue
        
        logger.error(f"No slates found for any of the tried dates: {dates_to_try}")
        return None
    
    def get_active_main_slate_with_date_info(self, date: str = None) -> tuple:
        """
        Get the active main slate URL and date information from DFF API.
        Always selects the slate with the most teams (typically the main slate).
        NEVER returns showdown slates - only non-showdown slates are considered.
        If no slates found for the given date, tries future dates (tomorrow, day after) for current week slates.
        
        Args:
            date: Date in format YYYY-MM-DD (defaults to today)
            
        Returns:
            Tuple of (slate_url, slate_date_info) or (None, None) if not found (including if only showdown slates exist)
        """
        if not date:
            date = datetime.now().strftime("%Y-%m-%d")
        
        # Try the requested date first, then try future dates (tomorrow, day after) for current week slates
        dates_to_try = [date]
        
        # Add future dates to find current week's main slate
        from datetime import timedelta
        current_date = datetime.strptime(date, "%Y-%m-%d")
        for i in range(1, 4):  # Try next 3 days
            dates_to_try.append((current_date + timedelta(days=i)).strftime("%Y-%m-%d"))
        
        # Also try recent dates as fallback
        for i in range(1, 4):
            dates_to_try.append((current_date - timedelta(days=i)).strftime("%Y-%m-%d"))
        
        for try_date in dates_to_try:
            try:
                # Make request to slates API
                params = {'date': try_date}
                response = self.session.get(self.slates_api_url, params=params, timeout=10)
                response.raise_for_status()
                
                data = response.json()
                slates = data.get('slates', [])
                
                if not slates:
                    logger.warning(f"No slates found for date {try_date}")
                    continue
                
                # Filter out showdown slates - NEVER use showdown slates for prices
                non_showdown_slates = [s for s in slates if s.get('showdown_flag', 0) == 0]
                
                if not non_showdown_slates:
                    logger.warning(f"No non-showdown slates found for date {try_date} (only showdown slates available, skipping)")
                    continue
                
                # Find the slate with the most games (only from non-showdown slates)
                # Prioritize game_count over team_count to get the largest slate
                main_slate = max(non_showdown_slates, key=lambda s: (s.get('game_count', 0), s.get('team_count', 0)))
                
                slate_url = main_slate.get('url')
                team_count = main_slate.get('team_count', 0)
                slate_type = main_slate.get('slate_type', 'Unknown')
                
                game_count = main_slate.get('game_count', 0)
                logger.info(f"Selected main slate for {try_date}: {slate_type} with {game_count} games ({team_count} teams) (URL: {slate_url})")
                
                # Prepare slate date info
                slate_date_info = {
                    'date': try_date,
                    'slate_type': slate_type,
                    'start_hhmm': main_slate.get('start_hhmm', 'Unknown'),
                    'long_dow_name': main_slate.get('long_dow_name', 'Unknown'),
                    'month_daynum': main_slate.get('month_daynum', 'Unknown'),
                    'team_count': team_count,
                    'game_count': main_slate.get('game_count', 0),
                    'slate_dates': data.get('dates', [])  # Include the dates array from slate data
                }
                
                return slate_url, slate_date_info
                
            except requests.RequestException as e:
                logger.warning(f"Error fetching slate data for {try_date}: {e}")
                continue
            except (KeyError, ValueError) as e:
                logger.warning(f"Error parsing slate data for {try_date}: {e}")
                continue
        
        logger.error(f"No slates found for any of the tried dates: {dates_to_try}")
        return None, None
    
    def is_slate_showdown(self, slate_url: str, date: str) -> bool:
        """
        Check if a slate URL is a showdown slate.
        
        Args:
            slate_url: Slate URL to check (e.g., "21A90")
            date: Date in format YYYY-MM-DD
            
        Returns:
            True if the slate is a showdown, False otherwise
        """
        try:
            params = {'date': date}
            response = self.session.get(self.slates_api_url, params=params, timeout=10)
            response.raise_for_status()
            
            data = response.json()
            slates = data.get('slates', [])
            
            for slate in slates:
                if slate.get('url') == slate_url:
                    return slate.get('showdown_flag', 0) == 1
            
            return False
        except Exception as e:
            logger.warning(f"Error checking if slate {slate_url} is showdown: {e}")
            return False
    
    def get_main_slate_url_for_date(self, date: str) -> Optional[str]:
        """
        Get the main slate URL for a specific date.
        NEVER returns showdown slates - only non-showdown slates are considered.
        
        Args:
            date: Date in format YYYY-MM-DD
            
        Returns:
            Slate URL string (e.g., "21A10") or None if not found (including if only showdown slates exist)
        """
        try:
            params = {'date': date}
            response = self.session.get(self.slates_api_url, params=params, timeout=10)
            response.raise_for_status()
            
            data = response.json()
            slates = data.get('slates', [])
            
            if not slates:
                logger.warning(f"No slates found for date {date}")
                return None
            
            # Filter out showdown slates - NEVER use showdown slates for prices
            non_showdown_slates = [s for s in slates if s.get('showdown_flag', 0) == 0]
            
            if not non_showdown_slates:
                logger.warning(f"No non-showdown slates found for date {date} (only showdown slates available, skipping)")
                return None
            
            # Find the slate with the most games (only from non-showdown slates)
            # Prioritize game_count over team_count to get the largest slate
            main_slate = max(non_showdown_slates, key=lambda s: (s.get('game_count', 0), s.get('team_count', 0)))
            slate_url = main_slate.get('url')
            
            if slate_url:
                logger.info(f"Found main slate URL for {date}: {slate_url} (non-showdown)")
            
            return slate_url
            
        except Exception as e:
            logger.warning(f"Error getting main slate URL for {date}: {e}")
            return None
    
    def get_all_relevant_slate_urls_for_date(self, date: str, initial_slate_url: str = None) -> List[str]:
        """
        Get all non-showdown slate URLs for a specific date that match the date's month_daynum.
        Uses the initial_slate_url to query the API endpoint that returns all slates for that date.
        
        Args:
            date: Date in format YYYY-MM-DD
            initial_slate_url: Optional slate URL to use for querying (if provided, uses API endpoint with url param)
            
        Returns:
            List of slate URL strings (e.g., ["218FF", "21A90"])
        """
        try:
            from datetime import datetime
            
            # Parse the date to get month and day for matching
            date_obj = datetime.strptime(date, '%Y-%m-%d')
            target_month_day = date_obj.strftime('%b %d')  # e.g., "Nov 27"
            
            # If we have an initial slate URL, use the API endpoint with url parameter
            # This gives us all slates for that date
            if initial_slate_url:
                params = {'date': date, 'url': initial_slate_url}
            else:
                params = {'date': date}
            
            response = self.session.get(self.slates_api_url, params=params, timeout=10)
            response.raise_for_status()
            
            data = response.json()
            slates = data.get('slates', [])
            dates_array = data.get('dates', [])  # Get all dates covered by slates in this response
            
            if not slates:
                logger.warning(f"No slates found for date {date}")
                return []
            
            # Extract all dates from the dates array to check if target date is covered
            covered_dates = {d.get('start_date') for d in dates_array if d.get('start_date')}
            
            # Filter to get all non-showdown slates that either:
            # 1. Match the target date's month_daynum (single-day slates)
            # 2. Are part of a multi-day slate that covers the target date
            relevant_slates = []
            for slate in slates:
                # Skip showdown slates
                if slate.get('showdown_flag', 0) == 1:
                    continue
                
                slate_month_day = slate.get('month_daynum', '')
                slate_url = slate.get('url')
                
                if not slate_url:
                    continue
                
                # Check if this slate matches by month_daynum (single-day or first day of multi-day)
                matches_month_day = slate_month_day == target_month_day
                
                # Check if target date is in the covered dates (multi-day slates)
                date_in_slate = date in covered_dates
                
                # Include if either condition is true
                if matches_month_day or date_in_slate:
                    relevant_slates.append(slate_url)
                    logger.info(f"Found relevant slate for {date}: {slate_url} ({slate.get('slate_type', 'Unknown')}) - month_day match: {matches_month_day}, date in slate: {date_in_slate}")
            
            if not relevant_slates:
                logger.warning(f"No relevant non-showdown slates found for {date} matching {target_month_day}")
                # Fallback: try to get main slate, but NEVER use showdown slates
                non_showdown_slates = [s for s in slates if s.get('showdown_flag', 0) == 0]
                if non_showdown_slates:
                    main_slate = max(non_showdown_slates, key=lambda s: (s.get('game_count', 0), s.get('team_count', 0)))
                    if main_slate.get('url'):
                        logger.info(f"Using fallback main slate: {main_slate.get('url')} (non-showdown)")
                        return [main_slate.get('url')]
                else:
                    logger.warning(f"No non-showdown slates available for {date} (only showdown slates, skipping)")
                    return []
            
            logger.info(f"Found {len(relevant_slates)} relevant slate(s) for {date}: {relevant_slates}")
            return relevant_slates
            
        except Exception as e:
            logger.warning(f"Error getting all relevant slate URLs for {date}: {e}")
            # Fallback to main slate
            main_slate_url = self.get_main_slate_url_for_date(date)
            return [main_slate_url] if main_slate_url else []
    
    def get_game_showdown_info(self, date: str, team: str, opponent: str) -> Optional[Dict]:
        """
        Get specific showdown information for a game between two teams.
        
        Args:
            date: Date in format YYYY-MM-DD
            team: Team abbreviation (e.g., 'GB')
            opponent: Opponent team abbreviation (e.g., 'PIT')
            
        Returns:
            Dict with showdown info or None if not found
        """
        try:
            # First get all slates for the date to find the specific game
            params = {'date': date}
            response = self.session.get(self.slates_api_url, params=params, timeout=10)
            response.raise_for_status()
            
            data = response.json()
            slates = data.get('slates', [])
            
            # Look for showdown slates that match the teams
            for slate in slates:
                if slate.get('showdown_flag', 0) == 1:  # This is a showdown slate
                    slate_type = slate.get('slate_type', '')
                    # Check if this showdown matches our teams
                    if (team in slate_type and opponent in slate_type) or \
                       (opponent in slate_type and team in slate_type):
                        return {
                            'start_hhmm': slate.get('start_hhmm', 'Unknown'),
                            'long_dow_name': slate.get('long_dow_name', 'Unknown'),
                            'month_daynum': slate.get('month_daynum', 'Unknown'),
                            'slate_type': slate_type,
                            'url': slate.get('url', 'Unknown')
                        }
            
            # If no specific showdown found, return None
            return None
            
        except Exception as e:
            logger.debug(f"Error getting showdown info for {team} vs {opponent}: {e}")
            return None
    
    
    def normalize_name(self, name: str) -> str:
        """
        Normalize player names for matching.
        
        Args:
            name: Player name to normalize
            
        Returns:
            Normalized name in lowercase without special characters
        """
        # Remove suffixes like Jr., Sr., III, etc.
        name = re.sub(r'\s+(Jr\.?|Sr\.?|III|IV|V)$', '', name, flags=re.IGNORECASE)
        # Remove periods and special characters
        name = re.sub(r'[.\']', '', name)
        # Convert to lowercase and strip whitespace
        return name.lower().strip()
    
    def find_sleeper_id_by_name(self, dff_name: str, dff_team: str, filtered_players: Dict) -> Optional[str]:
        """
        Find Sleeper ID by matching DFF player name and team.
        
        Args:
            dff_name: Player name from DailyFantasyFuel
            dff_team: Team abbreviation from DailyFantasyFuel
            filtered_players: Dictionary of Sleeper players
            
        Returns:
            Sleeper ID if found, None otherwise
        """
        if not filtered_players:
            return None
        
        normalized_dff_name = self.normalize_name(dff_name)
        
        # Team name to abbreviation mapping for DST
        team_name_to_abbr = {
            'arizona cardinals': 'ARI', 'atlanta falcons': 'ATL', 'baltimore ravens': 'BAL',
            'buffalo bills': 'BUF', 'carolina panthers': 'CAR', 'chicago bears': 'CHI',
            'cincinnati bengals': 'CIN', 'cleveland browns': 'CLE', 'dallas cowboys': 'DAL',
            'denver broncos': 'DEN', 'detroit lions': 'DET', 'green bay packers': 'GB',
            'houston texans': 'HOU', 'indianapolis colts': 'IND', 'jacksonville jaguars': 'JAX',
            'kansas city chiefs': 'KC', 'las vegas raiders': 'LV', 'los angeles chargers': 'LAC',
            'los angeles rams': 'LAR', 'miami dolphins': 'MIA', 'minnesota vikings': 'MIN',
            'new england patriots': 'NE', 'new orleans saints': 'NO', 'new york giants': 'NYG',
            'new york jets': 'NYJ', 'philadelphia eagles': 'PHI', 'pittsburgh steelers': 'PIT',
            'san francisco 49ers': 'SF', 'seattle seahawks': 'SEA', 'tampa bay buccaneers': 'TB',
            'tennessee titans': 'TEN', 'washington commanders': 'WAS'
        }
        
        # Try DST team matching first
        if normalized_dff_name in team_name_to_abbr:
            team_abbr = team_name_to_abbr[normalized_dff_name]
            for sleeper_id, player_data in filtered_players.items():
                if (player_data.get('position') == 'DEF' and 
                    player_data.get('team') == team_abbr):
                    return sleeper_id
        
        # Try exact match with team
        for sleeper_id, player_data in filtered_players.items():
            sleeper_name = self.normalize_name(
                f"{player_data.get('first_name', '')} {player_data.get('last_name', '')}"
            )
            
            if (normalized_dff_name == sleeper_name and 
                player_data.get('team') == dff_team):
                return sleeper_id
        
        # Try partial match with team
        for sleeper_id, player_data in filtered_players.items():
            sleeper_name = self.normalize_name(
                f"{player_data.get('first_name', '')} {player_data.get('last_name', '')}"
            )
            
            if (normalized_dff_name in sleeper_name or sleeper_name in normalized_dff_name) and \
               player_data.get('team') == dff_team:
                return sleeper_id
        
        return None
    
    def scrape_dff_projections(self, slate_url: str = None, date: str = None) -> List[Dict]:
        """
        Scrape DFS salaries and projections from DailyFantasyFuel.
        
        Args:
            slate_url: Specific slate URL (e.g., "210E7"). If None, auto-detects the main slate.
            date: Date for the slate (e.g., "2025-10-26"). If None, uses today.
        
        Returns:
            List of dictionaries containing player data
        """
        # Get the main slate URL and date info if not provided
        if not slate_url or not date:
            slate_url, slate_info = self.get_active_main_slate_with_date_info()
            if not slate_url:
                logger.error("Could not determine active main slate")
                return []
            date = slate_info.get('date', datetime.now().strftime("%Y-%m-%d"))
        
        # Construct the URL with the date and slate parameter
        url = f"{self.base_url}/{date}?slate={slate_url}"
        logger.info(f"Scraping DFF projections from {url}")
        
        try:
            response = self.session.get(url, timeout=30)
            response.raise_for_status()

            # Being redirected off the projections page is not the same as the
            # page having nothing on it, and it used to read that way: the
            # redirect lands on the homepage, which answers 200, parses fine and
            # contains no rows. Said plainly so the next person does not spend
            # the afternoon believing the site has not posted its salaries.
            if urlparse(response.url).path.rstrip('/') != urlparse(url).path.rstrip('/'):
                logger.error(
                    f"Redirected away from the projections page: asked for {url}, "
                    f"served {response.url}. The site turns away outdated "
                    f"User-Agents — check the one this scraper sends."
                )
                return []

            # Being shown the first 25 of a slate is likewise not the same as
            # the page having nothing on it, and it reads even more innocently:
            # a 200, the usual 380 KB, unchanged markup, and every row that is
            # there parses perfectly. Three days of scrapes stored a quarter of
            # each slate and reported success.
            if GATE_TEXT_RE.search(response.text):
                # Two different problems wear the same page, and in a month's
                # time the difference is the whole diagnosis: never logged in,
                # or logged in with a cookie that has since lapsed.
                raise DFFAccountGate(
                    f"{url} served the logged-out preview. The DFF_COOKIE that "
                    f"was sent did not authenticate — it has most likely expired, "
                    f"or was copied in part: the session lives in "
                    f"AWSELBAuthSessionCookie, which comes in numbered parts and "
                    f"needs all of them. Paste a fresh one."
                    if self.has_cookie else
                    f"{url} served the logged-out preview. DailyFantasyFuel now "
                    f"shows only the top players without an account — set "
                    f"DFF_COOKIE to a logged-in session cookie."
                )

            # Parse the player rows, and nothing else.
            #
            # Every field below is read from a data-* attribute on the <tr>
            # itself, so the row bodies — which are most of the 1.4 MB a slate
            # page weighs — are never looked at. Handing the whole document to
            # BeautifulSoup cost 27.6 MB of tree per page and the scrape walks
            # about seven pages per run, which on a 512 MB instance was the
            # largest single allocation in the process and the one thing no job
            # handed back. Pulling the opening tags out of the text first and
            # parsing only those costs 1.6 MB for the same 362 rows, with
            # identical attributes on every one of them.
            #
            # Still BeautifulSoup rather than a pure regex so _parse_player_row
            # keeps receiving real Tag objects, which is what its tests feed it.
            #
            # SoupStrainer is the obvious way to do this and does not work here:
            # the live class attribute is " projections-listing " with
            # surrounding whitespace, and the strainer matches more strictly
            # than find_all does, so it finds nothing at all.

            row_tags = ROW_TAG_RE.findall(response.text)
            fragment = "".join(f"{tag}</tr>" for tag in row_tags)
            soup = BeautifulSoup(f"<table>{fragment}</table>", 'html.parser')

            players = []
            player_rows = soup.find_all('tr')

            logger.info(f"Found {len(player_rows)} player rows")
            
            for row in player_rows:
                try:
                    player_data = self._parse_player_row(row)
                    if player_data:
                        players.append(player_data)
                except Exception as e:
                    logger.debug(f"Error parsing player row: {e}")
                    continue
            
            logger.info(f"Successfully scraped {len(players)} players from DFF slate {slate_url}")
            return players
            
        except requests.RequestException as e:
            logger.error(f"Error fetching DFF projections: {e}")
            return []
    
    # The slate's own data feed, which the site's lineup optimiser runs on.
    #
    # Found while looking for a way round the account gate on the projections
    # page: the hub at /nfl renders a handful of players server-side and then
    # fetches the rest from here, so the whole slate arrives as JSON and — at
    # the time of writing — without needing an account at all.
    #
    # It is a better source than the page in two ways. The projection comes
    # through at full precision rather than rounded to the tenth the HTML
    # prints, and there are no missing kickoff times to reconstruct because
    # there are no kickoff times in it at all; the caller fills those from the
    # schedule we already hold, which covers every game rather than only the
    # ones DFF has got round to publishing.
    #
    # What it does not carry is the rolling averages — last five, last ten,
    # season — and the game total. Those columns are empty on a fallback run,
    # which is why this is the fallback and not the source.
    FEED_URL = "https://www.dailyfantasyfuel.com/data/playerdetails/nfl/dk/{slate}?x=1"


    def scrape_slate_feed(self, slate_url: str) -> List[Dict]:
        """Every player on a slate, from the JSON the optimiser uses."""
        url = self.FEED_URL.format(slate=slate_url)
        logger.info(f"Reading the slate feed for {slate_url}")

        response = self.session.get(url, timeout=30)
        response.raise_for_status()
        rows = response.json()
        if not isinstance(rows, list):
            logger.error(f"Slate feed for {slate_url} was not a list of players")
            return []

        players = [self._parse_feed_row(row) for row in rows]
        players = [p for p in players if p]
        logger.info(f"Slate feed gave {len(players)} players for {slate_url}")
        return players

    def _parse_feed_row(self, row: Dict) -> Optional[Dict]:
        """One feed entry, in the shape the page parser produces.

        Same keys so that everything downstream — the Sleeper matching, the
        storage keys, the kickoff check — cannot tell the two apart. The fields
        the feed has no answer for are None rather than absent, for the same
        reason: a missing key reads as a bug, a null reads as unknown.
        """
        try:
            name = f"{row.get('first_name') or ''} {row.get('last_name') or ''}".strip()
            if not name:
                return None

            position = (row.get('position_code') or '').strip().upper()
            if position == 'DEF':
                position = 'DST'

            salary = row.get('salary')
            return {
                'name': name,
                'position': position,
                'team': (row.get('team') or '').strip(),
                'salary': int(salary) if salary not in (None, '') else 0,
                'projected_points': _as_float(row.get('ppg')),
                'value_proj': _as_float(row.get('value')),
                'opponent': (row.get('opp') or '').strip(),
                # Not in the feed. The page's own columns, and the only reason
                # this is a fallback rather than a replacement.
                'season_avg': None,
                'l5_avg': None,
                'l10_avg': None,
                'week': None,
                'spread': _as_float(row.get('team_spread')),
                'over_under': None,
                'proj_team_score': _as_float(row.get('projected_team_score')),
                'opp_rank': row.get('opp_rank'),
                'injury_status': (row.get('injury_status') or '').strip() or None,
                'start_date': None,
            }
        except Exception as e:
            logger.debug(f"Error reading a slate feed row: {e}")
            return None

    def _parse_player_row(self, row) -> Optional[Dict]:
        """
        Parse a player row from the DFF table using data-* attributes.
        
        Args:
            row: BeautifulSoup row element
            
        Returns:
            Dictionary with player data or None
        """
        try:
            # Extract data from data-* attributes
            player_name = row.get('data-name', '').strip()
            if not player_name:
                return None
            
            position = row.get('data-pos', '').strip()
            team = row.get('data-team', '').strip()
            
            # Extract salary
            salary_str = row.get('data-salary', '0')
            try:
                salary = int(salary_str)
            except ValueError:
                salary = 0
            
            # Extract projected fantasy points
            ppg_proj_str = row.get('data-ppg_proj', '0')
            try:
                projected_points = float(ppg_proj_str)
            except ValueError:
                projected_points = 0.0
            
            # Extract value projection
            value_proj_str = row.get('data-value_proj', '0')
            try:
                value_proj = float(value_proj_str)
            except ValueError:
                value_proj = 0.0
            
            # Extract opponent
            opponent = row.get('data-opp', '').strip()
            
            # Extract season average
            szn_avg_str = row.get('data-szn_avg', '0')
            try:
                season_avg = float(szn_avg_str)
            except ValueError:
                season_avg = 0.0
            
            # Extract L5 average
            l5_avg_str = row.get('data-l5_avg', '0')
            try:
                l5_avg = float(l5_avg_str)
            except ValueError:
                l5_avg = 0.0
            
            # Extract L10 average
            l10_avg_str = row.get('data-l10_avg', '0')
            try:
                l10_avg = float(l10_avg_str)
            except ValueError:
                l10_avg = 0.0
            
            # Extract week
            week_str = row.get('data-week', '0')
            try:
                week = int(week_str)
            except ValueError:
                week = 0
            
            # Extract spread
            spread_str = row.get('data-spread', '0')
            try:
                spread = float(spread_str)
            except ValueError:
                spread = 0.0
            
            # Extract over/under
            ou_str = row.get('data-ou', '0')
            try:
                over_under = float(ou_str)
            except ValueError:
                over_under = 0.0
            
            # Extract projected team score
            proj_score_str = row.get('data-proj_score', '0')
            try:
                proj_team_score = float(proj_score_str)
            except ValueError:
                proj_team_score = 0.0
            
            # Extract opponent rank (DvP)
            opp_rank_str = row.get('data-opp_rank', '0')
            try:
                opp_rank = int(opp_rank_str)
            except ValueError:
                opp_rank = 0
            
            # Extract injury status
            injury_status = row.get('data-inj', '').strip()
            # Convert empty string to None for cleaner API responses
            if not injury_status:
                injury_status = None
            
            # Extract start_date (game date)
            start_date = row.get('data-start_date', '').strip()
            
            # Map DEF to DST
            if position == 'DEF':
                position = 'DST'
            
            return {
                'name': player_name,
                'position': position,
                'team': team,
                'salary': salary,
                'projected_points': projected_points,
                'value_proj': value_proj,
                'opponent': opponent,
                'season_avg': season_avg,
                'l5_avg': l5_avg,
                'l10_avg': l10_avg,
                'week': week,
                'spread': spread,
                'over_under': over_under,
                'proj_team_score': proj_team_score,
                'opp_rank': opp_rank,  # Defense vs Position rank (1-32, lower is worse matchup)
                'injury_status': injury_status,  # Q (Questionable), O (Out), IR (Injured Reserve), or None
                'start_date': start_date  # Game start date from the scraped data
            }
            
        except Exception as e:
            logger.debug(f"Error parsing player row: {e}")
            return None
    
    def get_salaries_with_sleeper_ids(self, filtered_players: Dict = None, date: str = None) -> List[Dict]:
        """
        Scrape DFF projections and match to Sleeper IDs.
        
        Args:
            filtered_players: Dictionary of Sleeper players to match against
            date: Date for slate selection (defaults to today)
            
        Returns:
            List of player dictionaries with Sleeper IDs
        """
        # Get slate URL and date info for the specified date
        slate_url, slate_date_info = self.get_active_main_slate_with_date_info(date)
        if not slate_url:
            logger.error("Could not determine active main slate")
            return []
        
        # Add slate date information to each player
        slate_dates = slate_date_info.get('slate_dates', [])
        
        # Step 1: Find the dates in the main slate
        logger.info(f"All slate_dates from main slate: {[d.get('start_date') for d in slate_dates]}")
        slate_date = slate_date_info.get('date', date)
        logger.info(f"Slate date (filter reference): {slate_date}")
        
        # Get all dates from the main slate (include all dates in the slate, not just >= slate_date)
        # This ensures we get Saturday games that are part of multi-day slates like "Sun-Mon"
        main_slate_dates = []
        for date_info in slate_dates:
            date_str = date_info.get('start_date')
            if date_str:
                main_slate_dates.append(date_str)
                logger.info(f"  Including date {date_str} (from main slate)")
        
        logger.info(f"Final main_slate_dates: {main_slate_dates}")
        
        # Step 1.5: Scrape DFF projections for EACH date in the main slate
        # Each date may have multiple relevant slates (e.g., "Thu" and "Thu-Fri"), so we get all of them
        all_players = []
        for game_date in main_slate_dates:
            logger.info(f"=== Scraping DFF projections for date: {game_date} ===")
            
            # First get the main slate URL to use for querying all slates
            main_slate_url = self.get_main_slate_url_for_date(game_date)
            if not main_slate_url:
                logger.warning(f"⚠️ Could not find main slate URL for {game_date}, skipping")
                continue
            
            # Get all relevant slate URLs for this date (non-showdown slates matching the date)
            relevant_slate_urls = self.get_all_relevant_slate_urls_for_date(game_date, main_slate_url)
            if not relevant_slate_urls:
                logger.warning(f"⚠️ Could not find any relevant slate URLs for {game_date}, skipping")
                continue
            
            # Scrape each relevant slate for this date
            date_players = []
            for slate_url in relevant_slate_urls:
                logger.info(f"Scraping slate {slate_url} for date {game_date}")
                try:
                    slate_players = self.scrape_dff_projections(slate_url, game_date)
                except DFFAccountGate as gate:
                    # The page is gated; the slate's own feed is not. Falling
                    # back loses the rolling averages and the game total and
                    # keeps everything a lineup is actually built from, which
                    # beats keeping a slate that is three days old.
                    logger.warning(f"{gate}")
                    logger.warning(f"Falling back to the slate feed for {slate_url}")
                    self.used_feed_fallback = True
                    slate_players = self.scrape_slate_feed(slate_url)
                if slate_players:
                    logger.info(f"✅ Found {len(slate_players)} players from slate {slate_url}")
                    # Tag each player with the date they were scraped from (for fallback if start_date is missing)
                    for player in slate_players:
                        player['_scraped_from_date'] = game_date
                    date_players.extend(slate_players)
                else:
                    logger.warning(f"⚠️ No players found for slate {slate_url} on {game_date}")
            
            logger.info(f"Scraping result for {game_date}: {len(date_players)} total players found from {len(relevant_slate_urls)} slate(s)")
            if date_players:
                logger.info(f"✅ Successfully scraped {len(date_players)} players for {game_date}")
                all_players.extend(date_players)
            else:
                logger.warning(f"⚠️ No players found for date {game_date} (this may be normal if data isn't available yet)")
        
        players = all_players
        
        if not players:
            logger.warning("No players scraped from DFF for any date in main slate")
            return []
        
        # Step 2: Make ONE call per date to get all showdowns
        showdown_data = {}  # date -> list of showdowns
        for game_date in main_slate_dates:
            try:
                params = {'date': game_date}
                response = self.session.get(self.slates_api_url, params=params, timeout=10)
                response.raise_for_status()
                
                data = response.json()
                slates = data.get('slates', [])
                
                # Get all showdown slates for this date
                showdowns = [s for s in slates if s.get('showdown_flag', 0) == 1]
                showdown_data[game_date] = showdowns
                
                logger.debug(f"Found {len(showdowns)} showdowns for {game_date}")
                
            except Exception as e:
                logger.debug(f"Error fetching showdowns for {game_date}: {e}")
                showdown_data[game_date] = []
        
        # Step 3: Map showdowns to players
        logger.info(f"Mapping showdowns to players. Main slate dates: {main_slate_dates}")
        logger.info(f"Showdown data summary: {[(date, len(showdowns)) for date, showdowns in showdown_data.items()]}")
        
        # Log all available showdowns for debugging
        for game_date_str in main_slate_dates:
            showdowns = showdown_data.get(game_date_str, [])
            logger.info(f"Showdowns for {game_date_str}:")
            for showdown in showdowns:
                logger.info(f"  - {showdown.get('slate_type', 'Unknown')} (day: {showdown.get('long_dow_name', 'Unknown')})")
        
        # Fetch current week from Sleeper API to use as fallback if week is missing
        current_week = None
        try:
            response = self.session.get("https://api.sleeper.com/v1/state/nfl", timeout=10)
            response.raise_for_status()
            data = response.json()
            current_week = data.get('week', None)
        except Exception as e:
            logger.debug(f"Could not fetch current week from Sleeper API: {e}")
        
        for player in players:
            player['slate_date'] = slate_date_info.get('date', date)
            player['slate_type'] = slate_date_info.get('slate_type', 'Unknown')
            player['slate_start_time'] = slate_date_info.get('start_hhmm', 'Unknown')
            player['slate_day'] = slate_date_info.get('long_dow_name', 'Unknown')
            player['slate_month_day'] = slate_date_info.get('month_daynum', 'Unknown')
            
            # Fix week if it's missing or 0 - use current week as fallback
            if player.get('week', 0) == 0 and current_week:
                player['week'] = current_week
                logger.debug(f"Fixed week for {player.get('name')} from 0 to {current_week}")
            
            # Get start_date from scraped data (this is the game date)
            scraped_start_date = player.get('start_date', '')
            team = player.get('team', '')
            opponent = player.get('opponent', '')
            game_date = None
            showdown_info = None
            
            # Use start_date from scraped data if available
            if scraped_start_date:
                game_date = scraped_start_date
                
                # Fetch showdown data for this date if not already fetched
                if game_date not in showdown_data:
                    try:
                        params = {'date': game_date}
                        response = self.session.get(self.slates_api_url, params=params, timeout=10)
                        response.raise_for_status()
                        data = response.json()
                        slates = data.get('slates', [])
                        showdowns = [s for s in slates if s.get('showdown_flag', 0) == 1]
                        showdown_data[game_date] = showdowns
                    except Exception as e:
                        logger.debug(f"Error fetching showdowns for {game_date}: {e}")
                        showdown_data[game_date] = []
                
                # Try to find showdown info for this date
                showdowns_for_date = showdown_data.get(game_date, [])
                
                for showdown in showdowns_for_date:
                    slate_type = showdown.get('slate_type', '')
                    if (team in slate_type and opponent in slate_type) or \
                       (opponent in slate_type and team in slate_type):
                        showdown_info = showdown
                        break
            else:
                # Fallback: Try to find game_date by matching team/opponent in showdowns
                # Check each date in main_slate_dates to see if this player's game is there
                for game_date_str in main_slate_dates:
                    showdowns = showdown_data.get(game_date_str, [])
                    for showdown in showdowns:
                        slate_type = showdown.get('slate_type', '')
                        if (team in slate_type and opponent in slate_type) or \
                           (opponent in slate_type and team in slate_type):
                            game_date = game_date_str
                            showdown_info = showdown
                            break
                    if showdown_info:
                        break
                
                # No fixture of this player's own, and no showdown that names
                # his game. The date of the slate page he was read from is NOT
                # an answer: a main slate spans the week — "Thu-Mon" carries all
                # sixteen games — and this loop walks it once per date in it, so
                # the same player is read on Thursday's page, Saturday's and
                # Sunday's alike. Stamping each copy with the page's date gave
                # one player three different game dates and three store keys,
                # and dated a Sunday game Thursday on a page that locks a lineup
                # at kickoff. The feed carries no date at all (see
                # _parse_feed_row), so a gated run hits this for every row.
                #
                # Leaving it empty is the honest answer, and the caller has a
                # better one: fill_times_from_schedule() looks the fixture up by
                # team in the published NFL schedule. _scraped_from_date stays
                # on the row as the diagnostic it is.
                if not game_date:
                    # Set to None rather than left absent: the caller reads it
                    # with a default, and an absent key would take that default.
                    player['game_date'] = None
                    logger.debug(
                        f"Player {player.get('name')} ({team} vs {opponent}) has no "
                        f"fixture on the slate; leaving the date for the schedule"
                    )
            
            # Update player data with game date and showdown info
            if game_date:
                player['game_date'] = game_date
                player['date'] = game_date  # Update the main date field
                
                # If no showdown found, infer game_day from game_date
                if not showdown_info:
                    try:
                        from datetime import datetime
                        game_datetime = datetime.strptime(game_date, '%Y-%m-%d')
                        day_names = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']
                        player['game_day'] = day_names[game_datetime.weekday()]
                        player['game_month_day'] = game_datetime.strftime('%b %d')
                    except Exception as e:
                        logger.debug(f"Error inferring game_day from game_date {game_date}: {e}")
                
            if showdown_info:
                player['game_start_time'] = showdown_info.get('start_hhmm', 'Unknown')
                player['game_day'] = showdown_info.get('long_dow_name', player.get('game_day', 'Unknown'))
                player['game_month_day'] = showdown_info.get('month_daynum', player.get('game_month_day', 'Unknown'))
                player['game_slate_type'] = showdown_info.get('slate_type', 'Unknown')
        
        # Match to Sleeper IDs if filtered_players provided
        if filtered_players:
            for player in players:
                sleeper_id = self.find_sleeper_id_by_name(
                    player['name'],
                    player['team'],
                    filtered_players
                )
                # Store player's full name if sleeper_id not found, otherwise store the sleeper_id
                player['sleeper_id'] = sleeper_id if sleeper_id else player['name']
        
        # Count matched players (those with numeric sleeper_id, not name)
        matched_count = sum(1 for p in players if p.get('sleeper_id') and p.get('sleeper_id').isdigit())
        logger.info(f"Matched {matched_count}/{len(players)} players to Sleeper IDs (others stored with player name)")
        
        return players


def main():
    """Test the DFF scraper"""
    scraper = DFFSalariesScraper()
    
    # Test scraping without Sleeper matching
    players = scraper.scrape_dff_projections()
    
    print(f"\n=== DFF Scraper Test ===")
    print(f"Total players scraped: {len(players)}")
    
    if players:
        print("\nSample players (first 10):")
        print(f"{'POS':<4} {'NAME':<25} {'TEAM':<4} {'SALARY':<7} {'PROJ':<6} {'VALUE':<6} {'OPP':<4} {'DvP':<4} {'O/U':<5} {'SPREAD':<7}")
        print("-" * 95)
        for player in players[:10]:
            print(f"{player['position']:<4} {player['name']:<25} {player['team']:<4} "
                  f"${player['salary']:<6} {player['projected_points']:<6.1f} "
                  f"{player['value_proj']:<6.2f} {player['opponent']:<4} "
                  f"{player['opp_rank']:<4} {player['over_under']:<5.1f} {player['spread']:<+7.1f}")
        
        # Count by position
        positions = {}
        for player in players:
            pos = player['position']
            positions[pos] = positions.get(pos, 0) + 1
        
        print("\nPlayers by position:")
        for pos, count in sorted(positions.items()):
            print(f"  {pos}: {count}")
        
        # Show week
        if players:
            print(f"\nProjections for Week: {players[0]['week']}")
    else:
        print("ERROR: No players scraped!")


if __name__ == '__main__':
    main()

