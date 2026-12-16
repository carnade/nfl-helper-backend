"""
Multi-week elimination playoffs across several Sleeper leagues.

The problem this solves: several best-ball leagues run in parallel all season
and each crowns its own winner, which leaves nothing to play for between the
leagues. A playoff consolidates them — the best teams from every league qualify
into one bracket-less ladder, and each week the lowest scorers drop out until
one is left.

Two things make it different from the single-week tournament that already
exists (`type: 'h2h'` and `type: 'pts'` in nfl-helper.py):

**The field is not known when the playoff is created.** The point is to set the
schedule up in week 12 for a playoff that starts in week 15, and who qualifies
depends on games that have not been played yet. So a playoff is created as a set
of rules — these leagues, top four in each, four weeks, these cuts — and sits in
`status: 'scheduled'` with no participants at all. A scheduled pass resolves the
field from the standings once the start week arrives. Snapshotting the field at
creation was the alternative and it is wrong for the same reason: whoever is
fourth in week 12 is often not fourth in week 14.

**Each week stands alone.** Survivors are the top scorers *of that week*, not on
a running total. A team can qualify as top seed, score 140 in week 15 and still
go out in week 16 with a bad Sunday. Totals are still recorded for the results
page, but they decide nothing.

Everything here is pure except the two `fetch_*` functions. The state
transitions take data that has already been fetched, so the ladder logic — which
is the part with judgement in it — is testable without a network or a clock.
"""

import datetime

import requests

# Start weeks offered. Below 12 there is too much season left for a playoff to
# mean anything, and above 17 there is no room for more than one week.
MIN_START_WEEK = 12
MAX_START_WEEK = 17

# The regular season ends here, and so must any playoff: week 19 onwards is the
# NFL's own postseason, where most fantasy leagues have no scoring at all.
LAST_PLAYABLE_WEEK = 18

# How the field is chosen.
#   per_league — top N of every chosen league, so every league is represented
#   overall    — top N across all chosen leagues pooled, so the strongest teams
#                qualify even if four of them share a league
QUALIFY_MODES = ('per_league', 'overall')

# How close a non-qualifier has to be to the cut to be worth listing as a
# chaser. Each league's nearest miss is always shown whatever its gap — a league
# with nobody within reach still has a next-in-line — and anyone else inside
# this many points joins it.
#
# Sixty, measured rather than guessed. A team scores between 80 and 206 in a
# week (the real spread across these five leagues in week 12, median 137), so
# sixty points of season total is about the difference between a median week and
# a poor one: the distance a chasing team can still make up in one Sunday.
# Twenty was tried first and is far too tight at this scale — season totals run
# to ~1700, so it is barely 1% and showed no chasers at all beyond the five
# nearest misses, while sixty shows four real ones.
BUBBLE_WITHIN_POINTS = 60.0

# A playoff week with one team in it is not a final. Two is the smallest real
# contest, so that is the floor for the last cut.
MIN_FINALISTS = 2

SLEEPER_API = 'https://api.sleeper.app/v1'


def end_week(entry):
    """The last week this playoff plays, or None if it is not readable."""
    try:
        return int(entry['start_week']) + int(entry['num_weeks']) - 1
    except (KeyError, TypeError, ValueError):
        return None


def has_finished(entry):
    """
    Whether every week has been played.

    Read off the recorded status rather than the week, because the week keeps
    advancing into the grace week the entry sits in so its final standings can
    still be read.
    """
    return entry.get('status') == 'finished'


def progress(entry):
    """
    How far along the playoff is, as {'week': i, 'num_weeks': n}.

    1-based within the playoff, so a playoff starting in week 15 and now
    playing week 16 reads as 2 of 4. Clamped, because the entry sits one week
    past its end during the grace week and "5 of 4" is not a thing to show
    anyone.
    """
    try:
        num_weeks = int(entry['num_weeks'])
        index = int(entry['week']) - int(entry['start_week']) + 1
    except (KeyError, TypeError, ValueError):
        return None
    return {'week': max(1, min(index, num_weeks)), 'num_weeks': num_weeks}


def field_size(mode, count, league_count):
    """How many teams qualify, given the mode."""
    count, league_count = int(count), int(league_count)
    return count * league_count if mode == 'per_league' else count


def default_advance_counts(size, num_weeks):
    """
    A sensible ladder for a field of `size` over `num_weeks` weeks: halve each
    week, never below MIN_FINALISTS, and never flat.

    Only a starting suggestion — the organiser sets the real numbers. It exists
    so the create form arrives with something valid in it rather than with
    blanks that fail validation on first submit.
    """
    counts = []
    remaining = int(size)
    for _ in range(max(0, int(num_weeks) - 1)):
        remaining = max(MIN_FINALISTS, remaining // 2)
        counts.append(remaining)

    # Halving bottoms out at MIN_FINALISTS and then repeats it, which is flat and
    # therefore invalid. Walk back up from the end so the sequence descends.
    for i in range(len(counts) - 2, -1, -1):
        if counts[i] <= counts[i + 1]:
            counts[i] = counts[i + 1] + 1

    # If that pushed the first cut up to or past the field, there is no room for
    # this many weeks and validation will say so. Leave it visibly wrong rather
    # than silently trimming a week the organiser asked for.
    return counts


def validate_setup(data):
    """
    Check a playoff's rules and return (clean, None) or (None, error).

    Everything is checked here rather than in the route so the same rules apply
    to a hand-written request and to a future edit, and so the whole set can be
    tested without a Flask client.
    """
    name = (data.get('name') or '').strip()
    if not name:
        return None, "name is required"
    if len(name) > 60:
        return None, "name cannot exceed 60 characters"

    leagues, error = _clean_leagues(data.get('leagues'))
    if error:
        return None, error

    qualify = data.get('qualify') or {}
    mode = (qualify.get('mode') or '').strip().lower()
    if mode not in QUALIFY_MODES:
        return None, f"qualify.mode must be one of {', '.join(QUALIFY_MODES)}"

    count, error = _positive_int(qualify.get('count'), 'qualify.count')
    if error:
        return None, error

    start_week, error = _positive_int(data.get('start_week'), 'start_week')
    if error:
        return None, error
    if not (MIN_START_WEEK <= start_week <= MAX_START_WEEK):
        return None, (f"start_week must be between {MIN_START_WEEK} and "
                      f"{MAX_START_WEEK}")

    num_weeks, error = _positive_int(data.get('num_weeks'), 'num_weeks')
    if error:
        return None, error
    if num_weeks < 2:
        return None, "num_weeks must be at least 2"
    if start_week + num_weeks - 1 > LAST_PLAYABLE_WEEK:
        return None, (f"a playoff starting in week {start_week} can run for at "
                      f"most {LAST_PLAYABLE_WEEK - start_week + 1} weeks — "
                      f"week {LAST_PLAYABLE_WEEK} is the last one played")

    size = field_size(mode, count, len(leagues))
    if size < MIN_FINALISTS:
        return None, f"the field must hold at least {MIN_FINALISTS} teams"

    advance_counts, error = _clean_advance_counts(
        data.get('advance_counts'), size, num_weeks)
    if error:
        return None, error

    return {
        'name': name,
        'type': 'playoff',
        'leagues': leagues,
        'qualify': {'mode': mode, 'count': count},
        'start_week': start_week,
        'num_weeks': num_weeks,
        'advance_counts': advance_counts,
        'field_size': size,
        # The week being played. It starts at the start week and is only moved
        # by the weekly pass, so "which week are we on" has one answer.
        'week': start_week,
        'status': 'scheduled',
        'participants': [],
        'results': {},
        'winner': None,
    }, None


def _positive_int(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None, f"{label} must be a whole number"
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None, f"{label} must be a whole number"
    if number < 1:
        return None, f"{label} must be at least 1"
    return number, None


def _clean_leagues(raw):
    """Normalise the leagues list to [{'league_id', 'name'}], de-duplicated."""
    if not isinstance(raw, list) or not raw:
        return None, "leagues must be a non-empty array"

    cleaned, seen = [], set()
    for i, item in enumerate(raw):
        if isinstance(item, str):
            league_id, league_name = item.strip(), ''
        elif isinstance(item, dict):
            league_id = str(item.get('league_id') or '').strip()
            league_name = str(item.get('name') or '').strip()
        else:
            return None, f"leagues[{i}] must be an id or an object"

        if not league_id:
            return None, f"leagues[{i}] has no league_id"
        # Entering the same league twice would qualify its teams twice over and
        # inflate the field past what was asked for.
        if league_id in seen:
            return None, f"league {league_id} is listed more than once"
        seen.add(league_id)
        cleaned.append({'league_id': league_id,
                        'name': league_name or f"League {league_id}"})
    return cleaned, None


def _clean_advance_counts(raw, size, num_weeks):
    """
    Check the per-week cuts.

    One number per week except the last, since the final week produces a winner
    rather than a set of survivors. The sequence has to descend strictly: a flat
    step is a week that eliminates nobody, which is a week of nothing happening,
    and a rising one cannot be honoured at all.
    """
    expected = num_weeks - 1
    if not isinstance(raw, list):
        return None, f"advance_counts must be an array of {expected} numbers"
    if len(raw) != expected:
        return None, (f"advance_counts needs {expected} numbers for a "
                      f"{num_weeks}-week playoff, got {len(raw)}")

    counts = []
    for i, value in enumerate(raw):
        number, error = _positive_int(value, f"advance_counts[{i}]")
        if error:
            return None, error
        counts.append(number)

    if counts[-1] < MIN_FINALISTS:
        return None, (f"the last cut must leave at least {MIN_FINALISTS} teams "
                      f"for the final week, got {counts[-1]}")

    previous, previous_label = size, "the field"
    for i, number in enumerate(counts):
        if number >= previous:
            return None, (f"advance_counts[{i}] is {number}, which does not cut "
                          f"{previous_label} of {previous} — each week must keep "
                          f"fewer teams than the week before")
        previous, previous_label = number, f"week {i + 1}"

    return counts, None


# ── Ranking and the cut ──────────────────────────────────────────────────────

def rank_rows(rows):
    """
    Order a week's scores, best first, and stamp each with its rank.

    Sorted on points, then on the points that qualified the team, then on seed.
    The second and third keys exist so the cut is deterministic: two teams tied
    on the week decide a place between them on how they got here, rather than on
    whatever order a dict happened to iterate in. Every seed is unique, so there
    is always an answer.

    `tied` marks a row that shares its score with another, so the results page
    can show that a tiebreak was used rather than leaving it looking arbitrary.
    """
    ordered = sorted(
        rows,
        key=lambda r: (-_as_float(r.get('points')),
                       -_as_float(r.get('qualifying_points')),
                       _as_int(r.get('seed'), default=10 ** 6)),
    )

    counts = {}
    for row in ordered:
        counts[_as_float(row.get('points'))] = \
            counts.get(_as_float(row.get('points')), 0) + 1

    for position, row in enumerate(ordered, start=1):
        row['rank'] = position
        row['tied'] = counts[_as_float(row.get('points'))] > 1
    return ordered


def _as_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# ── Fetching from Sleeper ────────────────────────────────────────────────────
#
# Sleeper is free and unmetered, so these can be called as needed. Both take
# the whole league in as few requests as possible anyway, because a playoff
# across four 12-team leagues would otherwise be fifty round trips.

def fetch_standings(league_id, timeout=10):
    """
    A league's teams with their season points, best first.

    Ranked on `fpts` plus `fpts_decimal` rather than `fpts` alone. Sleeper
    splits a score across the two — 741 and 50 is 741.50 — so reading only the
    first truncates every team to a whole number. For a display rank that is
    cosmetic; for a cut that decides who is in a playoff and who is not, two
    teams a tenth of a point apart must not come out equal.

    Owner names come from the league's own users call, one request for the whole
    league. A roster with no owner — an unclaimed or bot seat — is skipped: it
    cannot qualify for anything.
    """
    league = requests.get(f"{SLEEPER_API}/league/{league_id}",
                          timeout=timeout)
    league.raise_for_status()
    league_name = (league.json() or {}).get('name') or f"League {league_id}"

    rosters = requests.get(f"{SLEEPER_API}/league/{league_id}/rosters",
                           timeout=timeout)
    rosters.raise_for_status()

    users = requests.get(f"{SLEEPER_API}/league/{league_id}/users",
                         timeout=timeout)
    users.raise_for_status()
    names = {u.get('user_id'): (u.get('display_name') or u.get('user_id'))
             for u in (users.json() or [])}

    teams = []
    for roster in (rosters.json() or []):
        owner_id = roster.get('owner_id')
        if not owner_id:
            continue
        settings = roster.get('settings') or {}
        points = (_as_float(settings.get('fpts'))
                  + _as_float(settings.get('fpts_decimal')) / 100)
        teams.append({
            'owner_id': str(owner_id),
            'display_name': names.get(owner_id) or str(owner_id),
            'roster_id': roster.get('roster_id'),
            'points': round(points, 2),
        })

    # owner_id as the second key so two teams level on the season come out in
    # the same order however Sleeper happened to return the rosters.
    teams.sort(key=lambda t: (-t['points'], t['owner_id']))
    return {'league_id': str(league_id), 'name': league_name, 'teams': teams}


def fetch_team_points(league_id, week, timeout=10):
    """
    What each team in a league scored in one week, as {owner_id: points}.

    `matchup.points` is the team's actual score with the lineup it started —
    which in a best-ball league is already the optimal one. It is the same
    figure the single-week tournament's results page shows, deliberately: two
    tournaments on the same page disagreeing about what a team scored would be
    worse than either being imperfect.
    """
    rosters = requests.get(f"{SLEEPER_API}/league/{league_id}/rosters",
                           timeout=timeout)
    rosters.raise_for_status()
    owner_of = {r.get('roster_id'): str(r.get('owner_id'))
                for r in (rosters.json() or []) if r.get('owner_id')}

    matchups = requests.get(
        f"{SLEEPER_API}/league/{league_id}/matchups/{week}", timeout=timeout)
    matchups.raise_for_status()

    points = {}
    for matchup in (matchups.json() or []):
        owner_id = owner_of.get(matchup.get('roster_id'))
        if owner_id:
            points[owner_id] = _as_float(matchup.get('points'))
    return points


# ── State transitions ───────────────────────────────────────────────────────
#
# Both take data already fetched, so a test can drive a whole four-week playoff
# through them without touching the network.

def select_field(entry, standings_by_league):
    """
    Who would qualify from these standings, seeded, best first.

    Pure selection and nothing else — no status, no storing. Shared by
    resolve_field(), which settles the real field when the start week arrives,
    and preview_field(), which shows how it stands meanwhile. One function so
    the preview cannot drift from the thing it is previewing: a provisional
    field picked by different rules would be worse than none.

    Raises ValueError if nothing qualified.
    """
    mode = (entry.get('qualify') or {}).get('mode')
    count = int((entry.get('qualify') or {}).get('count') or 0)

    qualified = []
    if mode == 'per_league':
        # Every league sends its best, so each is represented whatever the
        # relative strength of the leagues.
        for league in entry.get('leagues') or []:
            standings = standings_by_league.get(league['league_id'])
            if not standings:
                continue
            for position, team in enumerate(standings['teams'][:count], start=1):
                qualified.append(_participant(team, standings, position))
    else:
        # One pool. A league can send all of them or none.
        pool = []
        for league in entry.get('leagues') or []:
            standings = standings_by_league.get(league['league_id'])
            if not standings:
                continue
            pool.extend((team, standings) for team in standings['teams'])
        # Same tiebreak as within a league, so the qualifying cut does not
        # depend on the order the leagues were listed in.
        pool.sort(key=lambda pair: (-pair[0]['points'], pair[0]['owner_id']))
        for position, (team, standings) in enumerate(pool[:count], start=1):
            qualified.append(_participant(team, standings, position))

    if not qualified:
        raise ValueError(
            "no teams qualified — the leagues returned no standings, so the "
            "field cannot be settled yet")

    # Seeded on qualifying points across the whole field, which is what breaks a
    # tie on any week's score. In per-league mode leagie_position is the rank
    # within the team's own league, so a row still shows how it got in.
    qualified.sort(key=lambda p: -p['qualifying_points'])
    for seed, participant in enumerate(qualified, start=1):
        participant['seed'] = seed
    return qualified


def resolve_field(entry, standings_by_league, as_of_week=None):
    """
    Decide who is in, and move the playoff from scheduled to running.

    Called once, when the start week arrives — not at creation. The standings
    passed in are those through the week before the playoff starts, which is
    the whole reason this is deferred: a field picked in week 12 for a week-15
    playoff is picked on two weeks of results that do not count.

    Returns a note for the log. Raises ValueError if the field would be empty,
    which leaves the playoff scheduled so the next pass can retry rather than
    starting a competition with nobody in it.
    """
    # Read before the provisional goes: this is the one reckoning that decides
    # anything, and it was the one with no record of itself. The weekly previews
    # each said who had come in and who had dropped out since the last, and then
    # the final move — the one that actually put a team in a playoff or left it
    # out — was the only one nobody could look up afterwards. A team that held
    # fourth place for three weeks and lost it on the last Sunday simply
    # vanished from the page.
    previous = provisional_field(entry)
    previous_week = (entry.get('provisional') or {}).get('as_of_week')

    qualified = select_field(entry, standings_by_league)

    entry['participants'] = qualified
    entry['status'] = 'running'
    entry['field_resolved_at'] = datetime.datetime.now().isoformat()

    # With the points as they stand, for the same reason preview_field passes
    # them: a team that fell out is not in the new selection, so its only copy
    # is last week's and its total would be a week stale.
    movement = field_movement(previous, qualified, previous_week,
                              season_points_by_key(standings_by_league))
    if movement or previous:
        entry['final_cut'] = {
            'since_week': movement['since_week'] if movement else previous_week,
            # Which standings settled it, which is a different question from
            # which week it is compared against and both are worth saying.
            'as_of_week': int(as_of_week) if as_of_week is not None else None,
            'in': movement['in'] if movement else [],
            'out': movement['out'] if movement else [],
            # Who finished just outside, kept for the same reason. Once the
            # field is fixed nobody is chasing any more, but "missed by four
            # points" is exactly the thing worth remembering about a cut.
            'bubble': bubble_teams(entry, standings_by_league, qualified),
        }

    # The provisional field has been overtaken by the real one. Keeping both
    # would leave two answers to "who is in it" on the same page.
    entry.pop('provisional', None)

    mode = (entry.get('qualify') or {}).get('mode')
    count = (entry.get('qualify') or {}).get('count')
    moved = ''
    if movement and (movement['in'] or movement['out']):
        moved = (f", {len(movement['in'])} in and {len(movement['out'])} out "
                 f"since week {movement['since_week']}")
    return (f"field of {len(qualified)} settled for '{entry.get('name')}' "
            f"({mode}, top {count}){moved}")


def bubble_teams(entry, standings_by_league, qualified):
    """
    The nearest miss in each league, and how far behind it is.

    "Who is closest to getting in" is the question a provisional field invites,
    and a list of qualifiers cannot answer it — the team one point outside looks
    exactly like the team two hundred points outside, which is to say it does
    not appear at all.

    The threshold depends on the mode, and getting that wrong would make the
    gaps meaningless:

    - per_league: each league has its own cut, so the gap is to that league's
      own last qualifier.
    - overall: there is one cut across the pool, so every league's nearest miss
      is measured against the same line.

    Each league's nearest miss is always listed, whatever its gap, so every
    league has a next-in-line. Anyone else within BUBBLE_WITHIN_POINTS of the
    cut joins it, so a league with three teams in a pile-up shows all three
    rather than hiding two behind the first. Teams below a league's cut run in
    descending order of points, so once one is too far back every later one is
    too — hence the early stop.

    A league all of whose teams qualified has no nearest miss and is left out
    rather than given an empty row.
    """
    mode = (entry.get('qualify') or {}).get('mode')
    count = int((entry.get('qualify') or {}).get('count') or 0)
    qualified_keys = {participant_key(p) for p in qualified}

    overall_cut = None
    if mode != 'per_league' and qualified:
        # qualified is sorted best first, so the last one in is the line.
        overall_cut = _as_float(qualified[-1].get('qualifying_points'))

    bubble = []
    for league in entry.get('leagues') or []:
        standings = standings_by_league.get(league['league_id'])
        if not standings:
            continue
        teams = standings['teams']

        if mode == 'per_league':
            if len(teams) <= count:
                continue
            cut = _as_float(teams[count - 1]['points']) if count >= 1 else None
        else:
            cut = overall_cut
        if cut is None:
            continue

        chasing = 0
        for position, team in enumerate(teams, start=1):
            if f"{standings['league_id']}:{team['owner_id']}" in qualified_keys:
                continue
            behind = round(cut - _as_float(team['points']), 2)
            # The first one goes in regardless; the rest only while they are
            # close enough to be chasing rather than merely present.
            if chasing and behind > BUBBLE_WITHIN_POINTS:
                break
            bubble.append({
                'league': standings['league_id'],
                'league_name': standings['name'],
                'leagie_position': str(position),
                'playername': team['display_name'],
                'playerid': team['owner_id'],
                'key': f"{standings['league_id']}:{team['owner_id']}",
                'qualifying_points': team['points'],
                'behind': behind,
                'nearest': chasing == 0,
            })
            chasing += 1

    # Closest first across every league, so the real contenders are at the top
    # whichever league they are in.
    bubble.sort(key=lambda t: t['behind'])
    return bubble


def field_movement(previous, qualified, since_week, points_now=None):
    """
    What changed since the last provisional field: who came in, who fell out.

    Returns None when there is nothing to compare against — on the very first
    reckoning every team is "in", which says nothing and would read as though
    twenty teams had just arrived.

    Matched on participant_key, so one owner's two teams move independently:
    the whole point of a playoff across leagues someone is in is that their
    BB60-1 side can climb in while their BB60-4 side drops out.

    `points_now` maps a key to that team's season points as they stand, and is
    what keeps a dropped team's figure honest. A team that came in is read from
    the new selection and so is current by construction; a team that fell out
    is, by definition, not in the new selection, so its only copy is the one
    from last week — and showing last week's total beside this week's is how
    a team read 1382.0 in the out list and 1448.8 in the chasing list on the
    same page.
    """
    if not previous:
        return None

    was = {participant_key(t): t for t in previous}
    now = {participant_key(t): t for t in qualified}
    points_now = points_now or {}

    came_in = [now[key] for key in now if key not in was]

    fell_out = []
    for key in was:
        if key in now:
            continue
        row = dict(was[key])
        if key in points_now:
            row['qualifying_points'] = points_now[key]
        fell_out.append(row)

    if not came_in and not fell_out:
        return {'since_week': since_week, 'in': [], 'out': []}

    came_in.sort(key=lambda t: _as_int(t.get('seed'), 10 ** 6))
    fell_out.sort(key=lambda t: -_as_float(t.get('qualifying_points')))
    return {'since_week': since_week, 'in': came_in, 'out': fell_out}


def season_points_by_key(standings_by_league):
    """Every team's season points as they stand, keyed as a participant is."""
    points = {}
    for standings in (standings_by_league or {}).values():
        if not standings:
            continue
        for team in standings.get('teams') or []:
            points[f"{standings['league_id']}:{team['owner_id']}"] = team['points']
    return points


def preview_field(entry, standings_by_league, as_of_week=None):
    """
    How the field stands now, for a playoff that has not started.

    A playoff set up in week 12 for week 15 has nobody in it, which is correct
    but unhelpful: the interesting question in the meantime is who *would* get
    in. This answers it from today's standings and stores it as `provisional`,
    plainly separate from `participants` so nothing downstream can mistake one
    for the other.

    Refreshed whenever the weekly pass runs, which is the right cadence rather
    than a limitation: standings only move when games are played, and the pass
    runs Wednesday, after a week has finished and before the next has begun. So
    a provisional field always reads "as things stand after week N" rather than
    flickering while a Sunday is in progress.

    Returns a note for the log, or raises ValueError if nothing qualified.
    """
    # Read before overwriting: the movement is against what was there.
    previous = provisional_field(entry)
    previous_week = (entry.get('provisional') or {}).get('as_of_week')

    qualified = select_field(entry, standings_by_league)
    movement = field_movement(previous, qualified, previous_week,
                              season_points_by_key(standings_by_league))

    entry['provisional'] = {
        'teams': qualified,
        'bubble': bubble_teams(entry, standings_by_league, qualified),
        'changes': movement,
        'computed_at': datetime.datetime.now().isoformat(timespec='seconds'),
        'as_of_week': int(as_of_week) if as_of_week is not None else None,
    }

    moved = ''
    if movement and (movement['in'] or movement['out']):
        moved = (f", {len(movement['in'])} in and {len(movement['out'])} out "
                 f"since week {movement['since_week']}")
    return (f"provisional field of {len(qualified)} for "
            f"'{entry.get('name')}' (starts week {entry.get('start_week')})"
            f"{moved}")


def provisional_field(entry):
    """The stored provisional field's teams, or an empty list."""
    provisional = entry.get('provisional') or {}
    teams = provisional.get('teams')
    return teams if isinstance(teams, list) else []


def _participant(team, standings, position):
    """
    One qualified team, in the shape the rest of the tournament code uses.

    The five keys every participant has had since the single-week tournament —
    including the misspelled `leagie_position` — so the results page renders a
    playoff row with the components it already has. Renaming it would be a
    migration of stored data for no gain.
    """
    return {
        'league_name': standings['name'],
        'leagie_position': str(position),
        'league': standings['league_id'],
        'playername': team['display_name'],
        'playerid': team['owner_id'],
        # League and owner together. Two teams of the same owner, from two
        # leagues, are two entries and must survive or go out separately.
        'key': f"{standings['league_id']}:{team['owner_id']}",
        'qualifying_points': team['points'],
        'seed': None,
        'eliminated_week': None,
    }


def participant_key(row):
    """
    A field entry's identity: its league *and* its owner, never the owner alone.

    `playerid` is a Sleeper owner id, and one person can own a team in several
    of the chosen leagues — which is normal when the leagues are all one
    person's. Two of their teams can therefore both qualify, and they are two
    separate entries that have to rise and fall separately.

    Keyed on playerid alone, a cut let every copy of a surviving owner through:
    a field of 12 cut to 6 left 8 standing, because two owners each had two
    teams in it and one of each pair made the top six. The survivor set
    contained the owner, so the other team matched it too.

    Derived rather than stored-only, so playoffs written before this existed
    are keyed correctly on their next pass without a migration.
    """
    if not isinstance(row, dict):
        return None
    stored = row.get('key')
    if stored:
        return stored
    return f"{row.get('league')}:{row.get('playerid')}"


def alive_participants(entry):
    """The teams still in it."""
    return [p for p in (entry.get('participants') or [])
            if p.get('eliminated_week') is None]


def score_week(entry, points_by_league):
    """
    Score the week just played, make the cut, and move to the next week.

    `points_by_league` is {league_id: {owner_id: points}}. A team whose league
    is missing from it scores zero rather than being skipped, because skipping
    it would quietly shrink the field and leave a team in the playoff without
    ever having had to survive a week.

    Returns a note for the log.
    """
    week = int(entry['week'])
    survivors_wanted = _cut_for(entry, week)

    rows = []
    for participant in alive_participants(entry):
        league_points = points_by_league.get(participant['league']) or {}
        rows.append({
            'key': participant_key(participant),
            'playerid': participant['playerid'],
            'playername': participant['playername'],
            'league': participant['league'],
            'league_name': participant['league_name'],
            'leagie_position': participant.get('leagie_position'),
            'seed': participant.get('seed'),
            'qualifying_points': participant.get('qualifying_points'),
            'points': round(_as_float(league_points.get(participant['playerid'])), 2),
        })

    ranked = rank_rows(rows)

    if survivors_wanted is None:
        # The final week. Nobody is eliminated — they got here — so the week is
        # recorded as a ranking and the top row is the winner.
        for row in ranked:
            row['advanced'] = False
        entry['winner'] = ({'key': ranked[0].get('key'),
                            'playerid': ranked[0]['playerid'],
                            'playername': ranked[0]['playername'],
                            'league_name': ranked[0]['league_name'],
                            'points': ranked[0]['points']} if ranked else None)
        entry['status'] = 'finished'
        note = (f"'{entry.get('name')}' is won by "
                f"{entry['winner']['playername'] if entry['winner'] else 'nobody'} "
                f"in week {week}")
    else:
        # By key, not by owner. See participant_key() — this set is what let a
        # cut of 6 leave 8 teams standing.
        surviving = {row['key'] for row in ranked[:survivors_wanted]}
        for row in ranked:
            row['advanced'] = row['key'] in surviving
        for participant in alive_participants(entry):
            if participant_key(participant) not in surviving:
                participant['eliminated_week'] = week
        note = (f"week {week} of '{entry.get('name')}': "
                f"{len(surviving)} of {len(ranked)} advance")

    entry.setdefault('results', {})[str(week)] = ranked
    entry['week'] = week + 1
    return note


def _cut_for(entry, week):
    """
    How many teams survive this week, or None on the final week.

    Indexed off the start week rather than counted, so a playoff resumed after
    a missed pass still applies the cut belonging to the week it is scoring.
    """
    index = week - int(entry['start_week'])
    counts = entry.get('advance_counts') or []
    if 0 <= index < len(counts):
        return int(counts[index])
    return None
