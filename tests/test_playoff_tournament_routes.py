"""
A playoff as the app sees it: created, listed, advanced, and not deleted early.

The ladder itself is exercised in test_playoff_ladder.py. What is under test
here is the wiring — the route that creates one, the weekly pass that moves it
along, and above all the cleanup, because the rule it used to apply would have
destroyed a running playoff on the first Thursday of its first week.
"""

from unittest.mock import patch

import pytest

import nfl_helper as nh
import playoff_tournaments as pt
from conftest import admin_post


SETUP = {
    'name': 'Big Playoff',
    'type': 'playoff',
    'leagues': [
        {'league_id': 'L1', 'name': 'Alpha'},
        {'league_id': 'L2', 'name': 'Beta'},
    ],
    'qualify': {'mode': 'per_league', 'count': 4},
    'start_week': 15,
    'num_weeks': 3,
    'advance_counts': [4, 2],
}


def standings(league_id, name, teams):
    return {
        'league_id': league_id,
        'name': name,
        'teams': [{'owner_id': o, 'display_name': n, 'roster_id': i + 1,
                   'points': p}
                  for i, (o, n, p) in enumerate(teams)],
    }


TWO_LEAGUES = {
    'L1': standings('L1', 'Alpha', [
        ('a1', 'anna', 1500.0), ('a2', 'bjorn', 1400.0),
        ('a3', 'carl', 1300.0), ('a4', 'dina', 1200.0), ('a5', 'erik', 1100.0),
    ]),
    'L2': standings('L2', 'Beta', [
        ('b1', 'frida', 1450.0), ('b2', 'gustav', 1350.0),
        ('b3', 'hanna', 1250.0), ('b4', 'ivar', 1150.0), ('b5', 'johan', 1050.0),
    ]),
}

# Distinct points so every cut is unambiguous.
WEEK_POINTS = {
    'L1': {'a1': 180.0, 'a2': 170.0, 'a3': 120.0, 'a4': 110.0},
    'L2': {'b1': 175.0, 'b2': 165.0, 'b3': 115.0, 'b4': 105.0},
}


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Serve the fixed standings and points instead of calling Sleeper.

    Autouse since creating a playoff works out a provisional field, which reads
    the standings — without this, every creation test made live HTTP calls for
    league ids that do not exist, and only passed because the failure is
    handled. A test that wants the read to fail patches it again itself.
    """
    monkeypatch.setattr(pt, "fetch_standings",
                        lambda lid, **k: TWO_LEAGUES[lid])
    monkeypatch.setattr(pt, "fetch_team_points",
                        lambda lid, week, **k: dict(WEEK_POINTS.get(lid, {})))
    monkeypatch.setattr(nh.FantasyDataScraper, "get_league_week",
                        lambda self: 12)


@pytest.fixture
def at_week(monkeypatch):
    """Put Sleeper's calendar on a given week for the pass to read."""
    def put(week, season_type="regular"):
        class Response:
            @staticmethod
            def raise_for_status():
                return None

            @staticmethod
            def json():
                return {'week': week, 'season_type': season_type}

        monkeypatch.setattr(nh.requests, "get", lambda *a, **k: Response())
    return put


def a_playoff(**overrides):
    """Insert a validated playoff straight into the store."""
    entry, error = pt.validate_setup({**SETUP, **overrides})
    assert error is None, error
    entry['id'] = 'T1'
    nh.tournament_data['T1'] = entry
    return entry


class TestCreatingOne:
    def test_a_playoff_is_created_scheduled_and_empty(self, client):
        resp = client.post('/tournament', json=SETUP)
        assert resp.status_code == 201
        body = resp.get_json()
        assert body['type'] == 'playoff'
        assert body['status'] == 'scheduled'
        assert body['participants'] == []
        assert body['field_size'] == 8
        assert body['week'] == 15
        assert body['id'].startswith('T')
        assert nh.tournament_data[body['id']]['name'] == 'Big Playoff'

    def test_it_needs_no_week_of_its_own(self, client):
        # The single-week path demands `week`; a playoff carries start_week
        # instead, and demanding both would be a field with nothing to put in it.
        assert 'week' not in SETUP
        assert client.post('/tournament', json=SETUP).status_code == 201

    def test_a_bad_ladder_is_refused_with_a_reason(self, client):
        resp = client.post('/tournament',
                           json={**SETUP, 'advance_counts': [2, 4]})
        assert resp.status_code == 400
        assert "fewer teams than the week before" in resp.get_json()['error']
        assert nh.tournament_data == {}

    def test_a_playoff_running_past_week_eighteen_is_refused(self, client):
        resp = client.post('/tournament', json={
            **SETUP, 'start_week': 17, 'num_weeks': 3, 'advance_counts': [4, 2]})
        assert resp.status_code == 400
        assert "week 18 is the last one played" in resp.get_json()['error']

    def test_an_unknown_type_now_names_all_three(self, client):
        resp = client.post('/tournament', json={'week': 5, 'name': 'x',
                                                'type': 'knockout'})
        assert resp.status_code == 400
        assert "'h2h', 'pts' or 'playoff'" in resp.get_json()['error']

    def test_the_single_week_path_still_works(self, client):
        # The whole point of branching early rather than widening the old checks.
        resp = client.post('/tournament', json={
            'week': 12, 'name': 'One Week', 'type': 'pts',
            'players': [{'league_name': 'Alpha', 'leagie_position': '1',
                         'league': 'L1', 'playername': 'anna',
                         'playerid': 'a1'}],
        })
        assert resp.status_code == 201
        assert resp.get_json()['type'] == 'pts'


class TestListingOne:
    def test_a_scheduled_playoff_lists_its_field_before_it_has_one(self, client):
        a_playoff()
        row = client.get('/tournament/list').get_json()['tournaments'][0]
        assert row['type'] == 'playoff'
        assert row['status'] == 'scheduled'
        # The field it will have, so the row is not a bare "0 entries".
        assert row['participants'] == 8
        assert row['start_week'] == 15
        assert row['end_week'] == 17
        assert row['alive'] == 0

    def test_a_running_playoff_reports_how_many_are_left(self, client, no_network):
        entry = a_playoff()
        pt.resolve_field(entry, TWO_LEAGUES)
        pt.score_week(entry, WEEK_POINTS)

        row = client.get('/tournament/list').get_json()['tournaments'][0]
        assert row['status'] == 'running'
        # Entries is the field; alive is what is left of it.
        assert row['participants'] == 8
        assert row['alive'] == 4
        assert row['progress'] == {'week': 2, 'num_weeks': 3}

    def test_a_single_week_tournament_still_lists_as_before(self, client):
        nh.tournament_data['T9'] = {
            'id': 'T9', 'name': 'One Week', 'week': 12, 'type': 'pts',
            'players': [{'playerid': 'a1'}, {'playerid': 'a2'}],
        }
        row = client.get('/tournament/list').get_json()['tournaments'][0]
        assert row['participants'] == 2
        assert row['type'] == 'pts'
        # None of the playoff-only keys leak onto it.
        assert 'advance_counts' not in row

    def test_the_whole_entry_is_readable_by_id(self, client, no_network):
        entry = a_playoff()
        pt.resolve_field(entry, TWO_LEAGUES)
        body = client.get('/tournament/T1').get_json()
        assert len(body['participants']) == 8
        assert body['participants'][0]['seed'] == 1


class TestTheWeeklyPass:
    def test_it_settles_the_field_when_the_start_week_arrives(
            self, no_network, at_week):
        entry = a_playoff()
        at_week(15)

        nh.advance_playoff_tournaments()

        assert entry['status'] == 'running'
        assert len(entry['participants']) == 8
        # Week 15 is being played, not scored: nothing is out yet.
        assert entry['week'] == 15
        assert len(pt.alive_participants(entry)) == 8

    def test_it_leaves_a_playoff_alone_before_its_start_week(
            self, no_network, at_week):
        entry = a_playoff()
        at_week(13)

        nh.advance_playoff_tournaments()

        assert entry['status'] == 'scheduled'
        assert entry['participants'] == []

    def test_a_missed_start_week_is_still_settled_later(
            self, no_network, at_week):
        # The pass could have failed, or the host could have been down. A
        # playoff must not stay scheduled for ever because one Wednesday was
        # missed.
        entry = a_playoff()
        at_week(16)

        nh.advance_playoff_tournaments()

        assert entry['status'] == 'running'
        # And it catches up: week 15 is behind us, so it was scored too.
        assert '15' in entry['results']
        assert entry['week'] == 16

    def test_a_finished_week_is_scored_and_the_cut_applied(
            self, no_network, at_week):
        entry = a_playoff()
        pt.resolve_field(entry, TWO_LEAGUES)
        at_week(16)

        nh.advance_playoff_tournaments()

        assert len(pt.alive_participants(entry)) == 4
        assert {p['playername'] for p in pt.alive_participants(entry)} == {
            'anna', 'bjorn', 'frida', 'gustav'}
        assert entry['week'] == 16

    def test_nothing_happens_mid_week(self, no_network, at_week):
        entry = a_playoff()
        pt.resolve_field(entry, TWO_LEAGUES)
        at_week(15)

        notes = nh.advance_playoff_tournaments()

        assert notes == []
        assert entry['results'] == {}
        assert len(pt.alive_participants(entry)) == 8

    def test_it_catches_up_several_weeks_in_one_pass(self, no_network, at_week):
        entry = a_playoff()
        pt.resolve_field(entry, TWO_LEAGUES)
        at_week(18)

        nh.advance_playoff_tournaments()

        # Weeks 15, 16 and 17 all finished, so all three are scored and the
        # playoff is over rather than stuck a fortnight behind.
        assert sorted(entry['results']) == ['15', '16', '17']
        assert entry['status'] == 'finished'
        assert entry['winner']['playername'] == 'anna'

    def test_the_final_week_scores_once_the_postseason_starts(
            self, no_network, at_week):
        # A playoff ending in week 18 has no week 19 for Sleeper's counter to
        # climb to; what changes instead is season_type. Without this the final
        # would sit unscored.
        entry = a_playoff(start_week=17, num_weeks=2, advance_counts=[4])
        pt.resolve_field(entry, TWO_LEAGUES)
        entry['week'] = 18
        at_week(18, season_type="post")

        nh.advance_playoff_tournaments()

        assert entry['status'] == 'finished'
        assert entry['winner'] is not None

    def test_an_unreadable_sleeper_stops_the_pass_without_damage(
            self, no_network, monkeypatch):
        entry = a_playoff()
        pt.resolve_field(entry, TWO_LEAGUES)

        def boom(*a, **k):
            raise RuntimeError("sleeper unreachable")

        monkeypatch.setattr(nh.requests, "get", boom)
        assert nh.advance_playoff_tournaments() == []
        assert entry['results'] == {}
        assert len(pt.alive_participants(entry)) == 8

    def test_a_field_that_cannot_be_read_stays_scheduled(
            self, monkeypatch, at_week):
        # Settling from one league of two would lock in a playoff missing half
        # its qualifiers, and a week played is a week that cannot be undone.
        entry = a_playoff()
        at_week(15)

        def only_one(league_id, **kwargs):
            if league_id == 'L1':
                return TWO_LEAGUES['L1']
            raise RuntimeError("league unreachable")

        monkeypatch.setattr(pt, "fetch_standings", only_one)
        nh.advance_playoff_tournaments()

        assert entry['status'] == 'scheduled'
        assert entry['participants'] == []

    def test_one_broken_playoff_does_not_stop_another(
            self, no_network, at_week, monkeypatch):
        good = a_playoff()
        broken, _ = pt.validate_setup(SETUP)
        broken['id'] = 'T2'
        broken['advance_counts'] = "not a list at all"
        nh.tournament_data['T2'] = broken
        pt.resolve_field(good, TWO_LEAGUES)
        pt.resolve_field(broken, TWO_LEAGUES)
        at_week(16)

        nh.advance_playoff_tournaments()

        assert '15' in good['results'], "the healthy one was still scored"

    def test_a_single_week_tournament_is_not_touched(self, no_network, at_week):
        nh.tournament_data['T9'] = {
            'id': 'T9', 'name': 'One Week', 'week': 12, 'type': 'pts',
            'players': [],
        }
        at_week(16)
        nh.advance_playoff_tournaments()
        assert nh.tournament_data['T9'] == {
            'id': 'T9', 'name': 'One Week', 'week': 12, 'type': 'pts',
            'players': [],
        }


class TestAdvancingByHand:
    def test_an_organiser_can_push_a_playoff_along(
            self, client, no_network, at_week):
        entry = a_playoff()
        pt.resolve_field(entry, TWO_LEAGUES)
        at_week(16)

        body = admin_post(client, '/admin/tournament/T1/advance').get_json()

        assert body['week'] == 16
        assert body['alive'] == 4
        assert body['did'], "it says what it did"

    def test_pushing_a_playoff_that_owes_nothing_is_not_an_error(
            self, client, no_network, at_week):
        entry = a_playoff()
        pt.resolve_field(entry, TWO_LEAGUES)
        at_week(15)

        resp = admin_post(client, '/admin/tournament/T1/advance')
        assert resp.status_code == 200
        assert resp.get_json()['did'] == []

    def test_a_single_week_tournament_cannot_be_advanced(self, client):
        nh.tournament_data['T9'] = {'id': 'T9', 'name': 'x', 'week': 12,
                                    'type': 'pts', 'players': []}
        resp = admin_post(client, '/admin/tournament/T9/advance')
        assert resp.status_code == 400
        assert "only a playoff advances" in resp.get_json()['error']

    def test_an_unknown_id_is_a_404(self, client):
        assert admin_post(client, '/admin/tournament/nope/advance').status_code == 404

    def test_it_is_for_organisers_only(self, client):
        # Also covered by the URL-map walk in test_admin_gating.py; stated here
        # because a route that advances a competition is worth saying twice.
        a_playoff()
        assert client.post('/admin/tournament/T1/advance').status_code == 403


class TestTheWeeklyCleanup:
    """
    The rule that mattered most. clear_tournament_data deleted anything whose
    week was behind the league week, which for a playoff meant the first
    Thursday after its opening week took it away, standings and all.
    """

    def _at_league_week(self, monkeypatch, week):
        monkeypatch.setattr(nh.FantasyDataScraper, "get_league_week",
                            lambda self: week)

    def test_a_running_playoff_survives_its_own_weeks(
            self, monkeypatch, no_network):
        entry = a_playoff()
        pt.resolve_field(entry, TWO_LEAGUES)
        pt.score_week(entry, WEEK_POINTS)   # now on week 16 of 15-17

        self._at_league_week(monkeypatch, 16)
        nh.clear_tournament_data()

        assert 'T1' in nh.tournament_data

    def test_a_playoff_that_fell_behind_is_kept_not_deleted(
            self, monkeypatch, no_network):
        # A failed Wednesday pass leaves the week behind the league week. That
        # is the moment the playoff most needs keeping, and the old rule
        # deleted it.
        entry = a_playoff()
        pt.resolve_field(entry, TWO_LEAGUES)
        assert entry['week'] == 15

        self._at_league_week(monkeypatch, 17)
        nh.clear_tournament_data()

        assert 'T1' in nh.tournament_data
        assert nh.tournament_data['T1']['status'] == 'running'

    def test_a_scheduled_playoff_waiting_for_its_start_week_survives(
            self, monkeypatch):
        a_playoff()
        self._at_league_week(monkeypatch, 12)
        nh.clear_tournament_data()
        assert 'T1' in nh.tournament_data

    def test_a_finished_playoff_lingers_one_week_for_its_standings(
            self, monkeypatch, no_network):
        entry = a_playoff()
        pt.resolve_field(entry, TWO_LEAGUES)
        for _ in range(3):
            pt.score_week(entry, WEEK_POINTS)
        assert entry['status'] == 'finished'

        # Week 18: one past its last. The results page is still wanted.
        self._at_league_week(monkeypatch, 18)
        nh.clear_tournament_data()
        assert 'T1' in nh.tournament_data

        # Week 19: the grace week is over.
        self._at_league_week(monkeypatch, 19)
        nh.clear_tournament_data()
        assert 'T1' not in nh.tournament_data

    def test_an_old_single_week_tournament_still_goes(self, monkeypatch):
        nh.tournament_data['T9'] = {'id': 'T9', 'name': 'Old', 'week': 11,
                                    'type': 'pts', 'players': []}
        self._at_league_week(monkeypatch, 12)
        nh.clear_tournament_data()
        assert 'T9' not in nh.tournament_data

    def test_a_current_single_week_tournament_stays(self, monkeypatch):
        nh.tournament_data['T9'] = {'id': 'T9', 'name': 'Now', 'week': 12,
                                    'type': 'pts', 'players': []}
        self._at_league_week(monkeypatch, 12)
        nh.clear_tournament_data()
        assert 'T9' in nh.tournament_data

    def test_a_playoff_with_unreadable_weeks_is_rubbish_not_immortal(
            self, monkeypatch):
        nh.tournament_data['T1'] = {'id': 'T1', 'name': 'Broken',
                                    'type': 'playoff', 'start_week': 'fifteen'}
        self._at_league_week(monkeypatch, 15)
        nh.clear_tournament_data()
        assert 'T1' not in nh.tournament_data

    def test_an_unreadable_league_week_changes_nothing(self, monkeypatch):
        a_playoff()
        monkeypatch.setattr(nh.FantasyDataScraper, "get_league_week",
                            lambda self: None)
        nh.clear_tournament_data()
        assert 'T1' in nh.tournament_data


class TestTheCap:
    def test_a_running_playoff_is_never_dropped_to_make_room(
            self, client, monkeypatch, no_network):
        entry = a_playoff()
        pt.resolve_field(entry, TWO_LEAGUES)
        # Fill every other slot with spent single-week tournaments.
        for i in range(nh.TOURNAMENT_LIMIT - 1):
            nh.tournament_data[f"S{i}"] = {'id': f"S{i}", 'name': f"old {i}",
                                           'week': 9, 'type': 'pts',
                                           'players': []}
        monkeypatch.setattr(nh.FantasyDataScraper, "get_league_week",
                            lambda self: 15)

        resp = client.post('/tournament', json={**SETUP, 'name': 'Another'})

        assert resp.status_code == 201
        assert 'T1' in nh.tournament_data, "the running playoff was kept"
        assert not any(k.startswith('S') for k in nh.tournament_data), \
            "the spent ones made way"

    def test_a_full_shelf_of_live_playoffs_refuses_rather_than_evicting(
            self, client, monkeypatch, no_network):
        for i in range(nh.TOURNAMENT_LIMIT):
            entry, _ = pt.validate_setup(SETUP)
            entry['id'] = f"P{i}"
            nh.tournament_data[f"P{i}"] = entry
        monkeypatch.setattr(nh.FantasyDataScraper, "get_league_week",
                            lambda self: 15)

        resp = client.post('/tournament', json={**SETUP, 'name': 'One too many'})

        assert resp.status_code == 400
        assert "Maximum of 10" in resp.get_json()['error']
        assert len(nh.tournament_data) == nh.TOURNAMENT_LIMIT


class TestDeletingOne:
    def test_an_organiser_can_delete_an_invalid_playoff(self, client):
        a_playoff()
        with patch.object(nh, "verify_sleeper_token",
                          return_value={"user_id": "1",
                                        "display_name": "carnade"}):
            resp = client.delete('/admin/tournament/T1',
                                 headers={"Authorization": "tok"})
        assert resp.status_code == 200
        assert 'T1' not in nh.tournament_data

    def test_nobody_else_can(self, client):
        a_playoff()
        assert client.delete('/admin/tournament/T1').status_code == 403
        assert 'T1' in nh.tournament_data


class TestTheProvisionalField:
    """
    Who *would* qualify, for a playoff that has not started.

    A playoff set up in week 12 for week 15 correctly has nobody in it, which
    is unhelpful for three weeks. This is the answer to the question worth
    asking meanwhile, kept plainly apart from the real field so nothing can
    mistake one for the other.
    """

    def test_creating_one_works_out_who_is_in_line(self, client):
        body = client.post('/tournament', json=SETUP).get_json()

        # Still nobody actually in it.
        assert body['participants'] == []
        assert body['status'] == 'scheduled'
        # But it can say who would be.
        assert len(body['provisional']['teams']) == 8
        assert body['provisional']['as_of_week'] == 12
        assert body['provisional']['computed_at']

    def test_the_provisional_field_is_picked_by_the_same_rules(self, client):
        body = client.post('/tournament', json=SETUP).get_json()
        teams = body['provisional']['teams']

        # Top four of each league, seeded across both — exactly what resolving
        # would produce from the same standings.
        assert [t['playername'] for t in teams] == [
            'anna', 'frida', 'bjorn', 'gustav', 'carl', 'hanna', 'dina', 'ivar']
        assert [t['seed'] for t in teams] == list(range(1, 9))
        assert 'erik' not in {t['playername'] for t in teams}

    def test_it_is_refreshed_while_the_playoff_waits(self, at_week, monkeypatch):
        entry = a_playoff()
        entry.pop('provisional', None)
        at_week(13)

        notes = nh.advance_playoff_tournaments()

        assert any('provisional' in note for note in notes)
        assert len(pt.provisional_field(entry)) == 8
        assert entry['provisional']['as_of_week'] == 13
        # And it has still not started.
        assert entry['status'] == 'scheduled'
        assert entry['participants'] == []

    def test_a_later_pass_replaces_the_earlier_answer(self, at_week, monkeypatch):
        entry = a_playoff()
        at_week(13)
        nh.advance_playoff_tournaments()

        # erik overtakes dina for the last place in Alpha.
        moved = dict(TWO_LEAGUES)
        moved['L1'] = standings('L1', 'Alpha', [
            ('a1', 'anna', 1500.0), ('a2', 'bjorn', 1400.0),
            ('a3', 'carl', 1300.0), ('a5', 'erik', 1260.0), ('a4', 'dina', 1200.0),
        ])
        monkeypatch.setattr(pt, "fetch_standings", lambda lid, **k: moved[lid])
        at_week(14)
        nh.advance_playoff_tournaments()

        names = {t['playername'] for t in pt.provisional_field(entry)}
        assert 'erik' in names, "the provisional field tracks the standings"
        assert 'dina' not in names
        assert entry['provisional']['as_of_week'] == 14

    def test_settling_the_field_clears_the_provisional_one(self, at_week):
        entry = a_playoff()
        at_week(13)
        nh.advance_playoff_tournaments()
        assert entry.get('provisional')

        at_week(15)
        nh.advance_playoff_tournaments()

        # Two answers to "who is in it" on one page would be worse than none.
        assert entry['status'] == 'running'
        assert 'provisional' not in entry
        assert len(entry['participants']) == 8

    def test_a_running_playoff_is_never_given_one(self, at_week):
        entry = a_playoff()
        pt.resolve_field(entry, TWO_LEAGUES)
        at_week(16)

        nh.advance_playoff_tournaments()

        assert 'provisional' not in entry

    def test_unreadable_standings_cost_the_preview_and_nothing_else(
            self, client, monkeypatch):
        def boom(league_id, **kwargs):
            raise RuntimeError("sleeper unreachable")

        monkeypatch.setattr(pt, "fetch_standings", boom)

        resp = client.post('/tournament', json=SETUP)

        # The playoff is created regardless — it just cannot say who is in line.
        assert resp.status_code == 201
        assert resp.get_json().get('provisional') in (None, {})

    def test_a_partial_read_gives_no_provisional_field_at_all(
            self, client, monkeypatch):
        # Half a field would read as though a league had no qualifiers.
        def only_one(league_id, **kwargs):
            if league_id == 'L1':
                return TWO_LEAGUES['L1']
            raise RuntimeError("unreachable")

        monkeypatch.setattr(pt, "fetch_standings", only_one)
        body = client.post('/tournament', json=SETUP).get_json()
        assert body.get('provisional') in (None, {})

    def test_the_listing_reports_it(self, client):
        body = client.post('/tournament', json=SETUP).get_json()
        row = next(r for r in client.get('/tournament/list').get_json()['tournaments']
                   if r['id'] == body['id'])
        assert row['provisional_count'] == 8
        assert row['provisional_as_of_week'] == 12

    def test_the_listing_says_nothing_for_a_playoff_without_one(self, client):
        entry = a_playoff()
        entry.pop('provisional', None)
        row = client.get('/tournament/list').get_json()['tournaments'][0]
        assert row['provisional_count'] == 0
        assert row['provisional_as_of_week'] is None

    def test_an_organiser_can_refresh_it_by_hand(self, client, at_week):
        entry = a_playoff()
        entry.pop('provisional', None)
        at_week(13)

        body = admin_post(client, '/admin/tournament/T1/advance').get_json()

        # Advance on a waiting playoff is how you refresh the provisional field
        # rather than doing nothing at all.
        assert body['did'], "it says what it did"
        assert len(pt.provisional_field(entry)) == 8


class TestTheTuesdayPass:
    """
    Reads each running playoff's finished week and cuts nobody. Monday night
    ends about 04:30 UTC, so by Tuesday morning the games are played — but stat
    corrections run into midweek and the cut cannot be undone.
    """

    def running(self):
        entry = a_playoff()
        pt.resolve_field(entry, TWO_LEAGUES)
        return entry

    def test_it_reads_a_finished_week(self, at_week):
        entry = self.running()
        at_week(16)

        notes = nh.read_playoff_weeks()

        assert any('preliminary' in note for note in notes)
        preliminary = pt.preliminary_reckoning(entry)
        assert preliminary['week'] == 15
        assert preliminary['advancing'] == 4
        assert len(preliminary['rows']) == 8

    def test_it_cuts_nobody_and_does_not_advance(self, at_week):
        entry = self.running()
        at_week(16)

        nh.read_playoff_weeks()

        assert len(pt.alive_participants(entry)) == 8
        assert entry['week'] == 15
        assert entry['results'] == {}

    def test_it_leaves_a_week_still_in_progress_alone(self, at_week):
        entry = self.running()
        at_week(15)

        assert nh.read_playoff_weeks() == []
        assert pt.preliminary_reckoning(entry) is None

    def test_a_scheduled_playoff_has_no_week_to_read(self, at_week):
        entry = a_playoff()
        at_week(16)
        assert nh.read_playoff_weeks() == []
        assert 'preliminary' not in entry

    def test_a_finished_playoff_has_no_week_to_read(self, at_week):
        entry = self.running()
        entry['status'] = 'finished'
        at_week(18)
        assert nh.read_playoff_weeks() == []

    def test_the_wednesday_pass_then_settles_it_and_clears_the_reading(
            self, at_week):
        entry = self.running()
        at_week(16)
        nh.read_playoff_weeks()
        assert pt.preliminary_reckoning(entry) is not None

        nh.advance_playoff_tournaments()

        assert len(pt.alive_participants(entry)) == 4
        assert entry['week'] == 16
        assert '15' in entry['results']
        # Otherwise the page would show week 15 twice, settled and not.
        assert pt.preliminary_reckoning(entry) is None

    def test_an_unreadable_sleeper_stops_it_without_damage(self, monkeypatch):
        entry = self.running()

        def boom(*a, **k):
            raise RuntimeError("sleeper unreachable")

        monkeypatch.setattr(nh.requests, "get", boom)
        assert nh.read_playoff_weeks() == []
        assert pt.preliminary_reckoning(entry) is None

    def test_one_broken_playoff_does_not_stop_another(self, at_week):
        good = self.running()
        broken, _ = pt.validate_setup(SETUP)
        broken['id'] = 'T2'
        pt.resolve_field(broken, TWO_LEAGUES)
        broken['advance_counts'] = "not a list at all"
        nh.tournament_data['T2'] = broken
        at_week(16)

        nh.read_playoff_weeks()

        assert pt.preliminary_reckoning(good) is not None

    def test_a_single_week_tournament_is_not_touched(self, at_week):
        nh.tournament_data['T9'] = {'id': 'T9', 'name': 'One Week', 'week': 12,
                                    'type': 'pts', 'players': []}
        at_week(16)
        nh.read_playoff_weeks()
        assert 'preliminary' not in nh.tournament_data['T9']

    def test_the_listing_says_which_week_has_been_read(self, client, at_week):
        self.running()
        at_week(16)
        nh.read_playoff_weeks()

        row = client.get('/tournament/list').get_json()['tournaments'][0]
        assert row['preliminary_week'] == 15

    def test_the_listing_says_nothing_when_none_has_been(self, client):
        self.running()
        row = client.get('/tournament/list').get_json()['tournaments'][0]
        assert row['preliminary_week'] is None


class TestReadingAWeekByHand:
    def test_an_organiser_can_read_a_finished_week(self, client, at_week):
        entry = a_playoff()
        pt.resolve_field(entry, TWO_LEAGUES)
        at_week(16)

        body = admin_post(client, '/admin/tournament/T1/preliminary').get_json()

        assert body['preliminary_week'] == 15
        assert body['advancing'] == 4
        assert body['scored'] == 8
        assert body['did']
        # And still nobody out.
        assert len(pt.alive_participants(entry)) == 8

    def test_reading_a_week_still_in_progress_is_not_an_error(
            self, client, at_week):
        entry = a_playoff()
        pt.resolve_field(entry, TWO_LEAGUES)
        at_week(15)

        resp = admin_post(client, '/admin/tournament/T1/preliminary')
        assert resp.status_code == 200
        assert resp.get_json()['did'] == []

    def test_a_single_week_tournament_has_no_weeks_to_read(self, client):
        nh.tournament_data['T9'] = {'id': 'T9', 'name': 'x', 'week': 12,
                                    'type': 'pts', 'players': []}
        resp = admin_post(client, '/admin/tournament/T9/preliminary')
        assert resp.status_code == 400
        assert "only a playoff" in resp.get_json()['error']

    def test_an_unknown_id_is_a_404(self, client):
        assert admin_post(
            client, '/admin/tournament/nope/preliminary').status_code == 404

    def test_it_is_for_organisers_only(self, client):
        a_playoff()
        assert client.post('/admin/tournament/T1/preliminary').status_code == 403
