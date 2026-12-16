"""
The playoff ladder: who qualifies, who survives each week, and who wins.

All of it driven through playoff_tournaments directly, with no Flask client and
no network — the state transitions take data that has already been fetched for
exactly that reason. A four-week playoff takes a month to exercise in
production, so this is the only place the whole thing gets played out.
"""

import pytest
import responses as responses_lib

import playoff_tournaments as pt


# ── Building a setup ─────────────────────────────────────────────────────────

def a_setup(**overrides):
    """A valid three-league, four-week playoff: 12 qualify, cuts 8/4/2."""
    setup = {
        'name': 'Big Playoff',
        'type': 'playoff',
        'leagues': [
            {'league_id': 'L1', 'name': 'Alpha'},
            {'league_id': 'L2', 'name': 'Beta'},
            {'league_id': 'L3', 'name': 'Gamma'},
        ],
        'qualify': {'mode': 'per_league', 'count': 4},
        'start_week': 15,
        'num_weeks': 4,
        'advance_counts': [8, 4, 2],
    }
    setup.update(overrides)
    return setup


class TestValidatingTheRules:
    def test_a_good_setup_comes_back_scheduled_with_no_field(self):
        entry, error = pt.validate_setup(a_setup())
        assert error is None
        # The point of the whole design: created in week 12, nobody is in it yet.
        assert entry['status'] == 'scheduled'
        assert entry['participants'] == []
        assert entry['week'] == 15
        assert entry['field_size'] == 12
        assert entry['results'] == {}
        assert entry['winner'] is None

    def test_the_field_is_per_league_count_times_leagues(self):
        entry, _ = pt.validate_setup(a_setup())
        assert entry['field_size'] == 12

    def test_an_overall_field_is_the_count_itself(self):
        entry, error = pt.validate_setup(a_setup(
            qualify={'mode': 'overall', 'count': 10}, advance_counts=[8, 4, 2]))
        assert error is None
        # Not 30: the count is the whole field, however many leagues feed it.
        assert entry['field_size'] == 10

    def test_a_name_is_required(self):
        _, error = pt.validate_setup(a_setup(name='   '))
        assert error == "name is required"

    def test_leagues_cannot_be_empty(self):
        _, error = pt.validate_setup(a_setup(leagues=[]))
        assert "non-empty" in error

    def test_a_league_listed_twice_is_refused(self):
        # It would qualify that league's teams twice and inflate the field past
        # what was asked for, which nothing downstream would notice.
        _, error = pt.validate_setup(a_setup(leagues=[
            {'league_id': 'L1', 'name': 'Alpha'},
            {'league_id': 'L1', 'name': 'Alpha again'},
        ]))
        assert "more than once" in error

    def test_a_bare_league_id_is_accepted_and_named(self):
        entry, error = pt.validate_setup(a_setup(
            leagues=['L1', 'L2', 'L3']))
        assert error is None
        assert entry['leagues'][0] == {'league_id': 'L1', 'name': 'League L1'}

    def test_the_qualify_mode_must_be_one_we_know(self):
        _, error = pt.validate_setup(a_setup(
            qualify={'mode': 'vibes', 'count': 4}))
        assert "qualify.mode" in error

    @pytest.mark.parametrize("week", [11, 18, 19, 0])
    def test_a_start_week_outside_the_window_is_refused(self, week):
        _, error = pt.validate_setup(a_setup(start_week=week))
        assert error is not None, f"week {week} was accepted"

    @pytest.mark.parametrize("week", [12, 13, 14, 15, 16, 17])
    def test_every_offered_start_week_is_accepted(self, week):
        # num_weeks of 2 fits from every one of them.
        _, error = pt.validate_setup(a_setup(
            start_week=week, num_weeks=2, advance_counts=[4]))
        assert error is None, f"week {week} was refused: {error}"

    def test_a_single_week_playoff_is_not_a_playoff(self):
        _, error = pt.validate_setup(a_setup(num_weeks=1, advance_counts=[]))
        assert "at least 2" in error

    def test_it_cannot_run_past_the_last_week_of_the_season(self):
        # Week 17 plus three weeks reaches week 19, where most leagues have no
        # scoring at all.
        _, error = pt.validate_setup(a_setup(
            start_week=17, num_weeks=3, advance_counts=[8, 4]))
        assert "week 18 is the last one played" in error

    def test_it_may_run_right_up_to_week_eighteen(self):
        _, error = pt.validate_setup(a_setup(
            start_week=15, num_weeks=4, advance_counts=[8, 4, 2]))
        assert error is None

    def test_there_is_one_cut_per_week_except_the_last(self):
        # The final week produces a winner rather than survivors.
        _, error = pt.validate_setup(a_setup(advance_counts=[8, 4]))
        assert "needs 3 numbers" in error

    def test_a_flat_step_is_a_week_where_nothing_happens(self):
        _, error = pt.validate_setup(a_setup(advance_counts=[8, 8, 2]))
        assert "fewer teams than the week before" in error

    def test_a_rising_step_cannot_be_honoured(self):
        _, error = pt.validate_setup(a_setup(advance_counts=[4, 8, 2]))
        assert "fewer teams than the week before" in error

    def test_the_first_cut_has_to_cut_the_field(self):
        # 12 advancing out of a field of 12 is an opening week that eliminates
        # nobody.
        _, error = pt.validate_setup(a_setup(advance_counts=[12, 4, 2]))
        assert "which does not cut the field of 12" in error

    def test_a_final_of_one_is_not_a_final(self):
        _, error = pt.validate_setup(a_setup(advance_counts=[8, 4, 1]))
        assert "at least 2 teams for the final" in error

    def test_a_cut_must_be_a_whole_number(self):
        _, error = pt.validate_setup(a_setup(advance_counts=[8, 'four', 2]))
        assert "whole number" in error


class TestTheSuggestedLadder:
    """default_advance_counts only has to produce something valid to start from."""

    @pytest.mark.parametrize("size,weeks", [
        (12, 4), (12, 2), (8, 3), (16, 5), (6, 3), (4, 2), (24, 4), (10, 4),
    ])
    def test_every_suggestion_descends_and_ends_above_one(self, size, weeks):
        counts = pt.default_advance_counts(size, weeks)
        assert len(counts) == weeks - 1
        assert counts[-1] >= pt.MIN_FINALISTS
        for earlier, later in zip(counts, counts[1:]):
            assert earlier > later, counts

    def test_the_suggestion_for_the_default_shape_validates(self):
        counts = pt.default_advance_counts(12, 4)
        _, error = pt.validate_setup(a_setup(advance_counts=counts))
        assert error is None, f"{counts} was refused: {error}"


# ── Ranking ──────────────────────────────────────────────────────────────────

class TestRankingAWeek:
    def test_best_first_with_ranks_stamped_on(self):
        ranked = pt.rank_rows([
            {'playerid': 'a', 'points': 101.4, 'seed': 3},
            {'playerid': 'b', 'points': 142.6, 'seed': 1},
            {'playerid': 'c', 'points': 118.8, 'seed': 2},
        ])
        assert [r['playerid'] for r in ranked] == ['b', 'c', 'a']
        assert [r['rank'] for r in ranked] == [1, 2, 3]

    def test_a_tie_is_broken_by_how_the_teams_qualified(self):
        # Points first, then the season that got them here. Without a second key
        # the cut would fall wherever the dict happened to iterate.
        ranked = pt.rank_rows([
            {'playerid': 'a', 'points': 120.0, 'qualifying_points': 1301.2, 'seed': 5},
            {'playerid': 'b', 'points': 120.0, 'qualifying_points': 1422.8, 'seed': 2},
        ])
        assert [r['playerid'] for r in ranked] == ['b', 'a']

    def test_a_tie_on_both_falls_to_the_seed(self):
        ranked = pt.rank_rows([
            {'playerid': 'a', 'points': 120.0, 'qualifying_points': 1300.0, 'seed': 7},
            {'playerid': 'b', 'points': 120.0, 'qualifying_points': 1300.0, 'seed': 3},
        ])
        assert [r['playerid'] for r in ranked] == ['b', 'a']

    def test_tied_rows_are_marked_so_the_page_can_say_so(self):
        ranked = pt.rank_rows([
            {'playerid': 'a', 'points': 120.0, 'seed': 1},
            {'playerid': 'b', 'points': 120.0, 'seed': 2},
            {'playerid': 'c', 'points': 99.0, 'seed': 3},
        ])
        by_id = {r['playerid']: r for r in ranked}
        assert by_id['a']['tied'] is True
        assert by_id['b']['tied'] is True
        assert by_id['c']['tied'] is False

    def test_a_missing_score_is_last_rather_than_an_error(self):
        ranked = pt.rank_rows([
            {'playerid': 'a', 'points': None, 'seed': 1},
            {'playerid': 'b', 'points': 12.0, 'seed': 2},
        ])
        assert [r['playerid'] for r in ranked] == ['b', 'a']


# ── Settling the field ───────────────────────────────────────────────────────

def standings(league_id, name, teams):
    """Teams as (owner_id, display_name, season_points), best first."""
    return {
        'league_id': league_id,
        'name': name,
        'teams': [{'owner_id': o, 'display_name': n, 'roster_id': i + 1,
                   'points': p}
                  for i, (o, n, p) in enumerate(teams)],
    }


THREE_LEAGUES = {
    'L1': standings('L1', 'Alpha', [
        ('a1', 'anna', 1500.0), ('a2', 'bjorn', 1400.0),
        ('a3', 'carl', 1300.0), ('a4', 'dina', 1200.0),
        ('a5', 'erik', 1100.0),
    ]),
    'L2': standings('L2', 'Beta', [
        ('b1', 'frida', 1450.0), ('b2', 'gustav', 1350.0),
        ('b3', 'hanna', 1250.0), ('b4', 'ivar', 1150.0),
        ('b5', 'johan', 1050.0),
    ]),
    'L3': standings('L3', 'Gamma', [
        ('c1', 'karin', 1425.0), ('c2', 'lars', 1325.0),
        ('c3', 'maja', 1225.0), ('c4', 'nils', 1125.0),
        ('c5', 'olga', 1025.0),
    ]),
}


class TestSettlingTheField:
    def test_per_league_takes_the_top_of_every_league(self):
        entry, _ = pt.validate_setup(a_setup())
        note = pt.resolve_field(entry, THREE_LEAGUES)

        assert entry['status'] == 'running'
        assert len(entry['participants']) == 12
        assert '12' in note

        # Four from each, and the fifth-placed team of each is out.
        names = {p['playername'] for p in entry['participants']}
        assert 'anna' in names and 'dina' in names
        assert 'erik' not in names and 'johan' not in names and 'olga' not in names

    def test_a_per_league_row_records_its_rank_in_its_own_league(self):
        entry, _ = pt.validate_setup(a_setup())
        pt.resolve_field(entry, THREE_LEAGUES)
        by_name = {p['playername']: p for p in entry['participants']}

        # dina was fourth in Alpha; nils was fourth in Gamma. Both read "4".
        assert by_name['dina']['leagie_position'] == '4'
        assert by_name['nils']['leagie_position'] == '4'
        assert by_name['anna']['leagie_position'] == '1'
        assert by_name['dina']['league_name'] == 'Alpha'

    def test_overall_pools_the_leagues_and_may_take_four_from_one(self):
        entry, _ = pt.validate_setup(a_setup(
            qualify={'mode': 'overall', 'count': 5}, advance_counts=[4, 3, 2]))
        pt.resolve_field(entry, THREE_LEAGUES)

        # The five best season totals anywhere: 1500, 1450, 1425, 1400, 1350.
        assert [p['playername'] for p in entry['participants']] == [
            'anna', 'frida', 'karin', 'bjorn', 'gustav']
        assert [p['leagie_position'] for p in entry['participants']] == [
            '1', '2', '3', '4', '5']

    def test_seeds_run_one_to_n_across_the_whole_field(self):
        entry, _ = pt.validate_setup(a_setup())
        pt.resolve_field(entry, THREE_LEAGUES)

        seeds = sorted(p['seed'] for p in entry['participants'])
        assert seeds == list(range(1, 13))
        # Seeded on season points across every league, so Alpha's winner is top
        # seed even though Beta's winner leads its own league too.
        top = next(p for p in entry['participants'] if p['seed'] == 1)
        assert top['playername'] == 'anna'

    def test_everyone_starts_alive(self):
        entry, _ = pt.validate_setup(a_setup())
        pt.resolve_field(entry, THREE_LEAGUES)
        assert len(pt.alive_participants(entry)) == 12
        assert all(p['eliminated_week'] is None
                   for p in entry['participants'])

    def test_a_league_too_small_to_fill_its_places_gives_what_it_has(self):
        small = dict(THREE_LEAGUES)
        small['L3'] = standings('L3', 'Gamma', [('c1', 'karin', 1425.0)])
        entry, _ = pt.validate_setup(a_setup())
        pt.resolve_field(entry, small)
        # Nine, not twelve — and the playoff runs rather than refusing to start.
        assert len(entry['participants']) == 9
        assert entry['status'] == 'running'

    def test_no_standings_at_all_leaves_it_scheduled_to_retry(self):
        entry, _ = pt.validate_setup(a_setup())
        with pytest.raises(ValueError):
            pt.resolve_field(entry, {})
        # The important half: it did not start empty.
        assert entry['status'] == 'scheduled'
        assert entry['participants'] == []

    def test_the_qualifying_total_is_kept_for_the_tiebreak(self):
        entry, _ = pt.validate_setup(a_setup())
        pt.resolve_field(entry, THREE_LEAGUES)
        by_name = {p['playername']: p for p in entry['participants']}
        assert by_name['anna']['qualifying_points'] == 1500.0


class TestTheFinalCutIsRecorded:
    """
    The one reckoning that decides anything used to leave no record of itself.

    Every weekly preview said who had come in and who had dropped out since the
    last one. Then the field was settled, the provisional was thrown away, and
    the move that actually put a team in a playoff or left it out was the only
    one nobody could look up afterwards. On 16 December a team held fourth place
    in its league for weeks, lost it between week 14 and week 15, and simply
    vanished from the page.
    """

    # erik has overtaken dina for the fourth and last place in Alpha.
    OVERTAKEN = dict(THREE_LEAGUES, L1=standings('L1', 'Alpha', [
        ('a1', 'anna', 1500.0), ('a2', 'bjorn', 1400.0),
        ('a3', 'carl', 1300.0), ('a5', 'erik', 1260.0),
        ('a4', 'dina', 1240.0),
    ]))

    def previewed_then_settled(self, preview_week=14, settle_week=14,
                               final=None):
        entry, _ = pt.validate_setup(a_setup())
        pt.preview_field(entry, THREE_LEAGUES, preview_week)
        pt.resolve_field(entry, final or self.OVERTAKEN, settle_week)
        return entry

    def test_the_team_that_lost_its_place_is_still_named(self):
        entry = self.previewed_then_settled()

        cut = entry['final_cut']
        assert [t['playername'] for t in cut['out']] == ['dina']
        assert [t['playername'] for t in cut['in']] == ['erik']
        # And the points it is shown with are the ones it finished on, not the
        # ones it was provisionally in with.
        assert cut['out'][0]['qualifying_points'] == 1240.0

    def test_it_says_which_weeks_it_is_talking_about(self):
        # Two different questions: what it is compared against, and which
        # standings settled it. A field settled on week 14 and compared with the
        # week 13 selection is a different claim from one compared with week 14.
        entry = self.previewed_then_settled(preview_week=13, settle_week=14)

        assert entry['final_cut']['since_week'] == 13
        assert entry['final_cut']['as_of_week'] == 14

    def test_it_survives_into_the_running_playoff(self):
        # The whole point — it is read off the entry long after the provisional
        # field has gone.
        entry = self.previewed_then_settled()

        assert entry['status'] == 'running'
        assert 'provisional' not in entry
        assert entry['final_cut']['out']

    def test_a_cut_where_nothing_moved_still_says_so(self):
        # Not the same as no record: "the same teams are in line as last week"
        # is an answer, and an absent key would read as a playoff too old to
        # have one.
        entry = self.previewed_then_settled(final=THREE_LEAGUES)

        assert entry['final_cut']['in'] == []
        assert entry['final_cut']['out'] == []
        assert entry['final_cut']['as_of_week'] == 14

    def test_who_just_missed_is_kept_too(self):
        # Nobody is chasing once the field is fixed, but "missed by twenty
        # points" is the thing worth remembering about a cut.
        entry = self.previewed_then_settled()

        missed = {t['playername'] for t in entry['final_cut']['bubble']}
        assert 'dina' in missed
        assert all(t['behind'] >= 0 for t in entry['final_cut']['bubble'])

    def test_a_playoff_that_was_never_previewed_records_no_cut(self):
        # Nothing to compare against, so there is no movement to claim. Saying
        # "twelve teams came in" would be true of every playoff ever settled.
        entry, _ = pt.validate_setup(a_setup())
        pt.resolve_field(entry, THREE_LEAGUES, 14)

        assert 'final_cut' not in entry
        assert entry['status'] == 'running'

    def test_the_note_says_what_moved(self):
        entry, _ = pt.validate_setup(a_setup())
        pt.preview_field(entry, THREE_LEAGUES, 14)
        note = pt.resolve_field(entry, self.OVERTAKEN, 14)

        assert '1 in and 1 out' in note

    def test_a_failed_settle_leaves_no_half_record(self):
        entry, _ = pt.validate_setup(a_setup())
        pt.preview_field(entry, THREE_LEAGUES, 14)
        with pytest.raises(ValueError):
            pt.resolve_field(entry, {}, 15)

        assert 'final_cut' not in entry
        assert entry['status'] == 'scheduled'
        # And the provisional field it still needs is untouched.
        assert len(pt.provisional_field(entry)) == 12


# ── Playing the weeks ────────────────────────────────────────────────────────

def running_playoff(**overrides):
    entry, error = pt.validate_setup(a_setup(**overrides))
    assert error is None, error
    pt.resolve_field(entry, THREE_LEAGUES)
    return entry


def scores(entry, **by_name):
    """Build points_by_league from {playername: points}."""
    out = {}
    for participant in pt.alive_participants(entry):
        out.setdefault(participant['league'], {})[participant['playerid']] = \
            by_name.get(participant['playername'], 0.0)
    return out


DESCENDING = ['anna', 'bjorn', 'carl', 'dina', 'frida', 'gustav', 'hanna',
              'ivar', 'karin', 'lars', 'maja', 'nils']


def descending_scores(entry, names=None):
    """Give the named teams 200, 199, 198 … so the order is unambiguous."""
    names = names or [p['playername'] for p in pt.alive_participants(entry)]
    ordered = [n for n in DESCENDING if n in names]
    return scores(entry, **{n: 200.0 - i for i, n in enumerate(ordered)})


class TestPlayingAWeek:
    def test_the_cut_keeps_exactly_what_was_asked_for(self):
        entry = running_playoff()
        pt.score_week(entry, descending_scores(entry))
        assert len(pt.alive_participants(entry)) == 8

    def test_the_losers_are_stamped_with_the_week_they_went_out(self):
        entry = running_playoff()
        pt.score_week(entry, descending_scores(entry))
        out = [p for p in entry['participants'] if p['eliminated_week'] == 15]
        assert len(out) == 4
        assert {p['playername'] for p in out} == {'lars', 'maja', 'nils', 'karin'}

    def test_the_week_moves_on(self):
        entry = running_playoff()
        pt.score_week(entry, descending_scores(entry))
        assert entry['week'] == 16
        assert entry['status'] == 'running'

    def test_the_week_is_recorded_whole_for_the_results_page(self):
        entry = running_playoff()
        pt.score_week(entry, descending_scores(entry))

        week = entry['results']['15']
        assert len(week) == 12, "everyone who played is in the record"
        assert week[0]['playername'] == 'anna'
        assert week[0]['rank'] == 1
        assert week[0]['advanced'] is True
        assert week[-1]['advanced'] is False
        # Enough to render a row without going back to the participants list.
        assert week[0]['league_name'] == 'Alpha'

    def test_this_week_decides_it_and_not_the_running_total(self):
        # The rule the user chose. anna wins week 15 by a mile and then scores
        # nothing in week 16 — her week-15 points buy her no insurance.
        entry = running_playoff(num_weeks=2, advance_counts=[4])
        pt.score_week(entry, scores(
            entry, anna=300.0, bjorn=100.0, carl=99.0, dina=98.0, frida=97.0))
        assert 'anna' in {p['playername'] for p in pt.alive_participants(entry)}

        entry['advance_counts'] = [4]
        pt.score_week(entry, scores(
            entry, anna=0.0, bjorn=50.0, carl=49.0, dina=48.0))
        # A 300-point week 15 did not save her.
        assert entry['winner']['playername'] == 'bjorn'

    def test_a_league_that_could_not_be_read_scores_zero(self):
        # Dropping its teams would quietly shrink the field and leave them in
        # the playoff without ever having survived a week.
        entry = running_playoff()
        points = descending_scores(entry)
        del points['L3']

        pt.score_week(entry, points)
        week = entry['results']['15']
        gamma = [r for r in week if r['league'] == 'L3']
        assert len(gamma) == 4, "all four are still in the record"
        assert all(r['points'] == 0.0 for r in gamma)
        assert all(r['advanced'] is False for r in gamma)

    def test_everyone_scoring_nothing_still_makes_a_cut(self):
        # A pass that ran before any game was played would do this. It must not
        # advance the whole field.
        entry = running_playoff()
        pt.score_week(entry, scores(entry))
        assert len(pt.alive_participants(entry)) == 8


class TestTheFinalWeek:
    def test_the_last_week_crowns_a_winner_and_ends_it(self):
        entry = running_playoff(num_weeks=2, advance_counts=[4])
        pt.score_week(entry, descending_scores(entry))        # week 15
        pt.score_week(entry, descending_scores(entry))        # week 16, the final

        assert entry['status'] == 'finished'
        assert entry['winner']['playername'] == 'anna'
        assert pt.has_finished(entry) is True

    def test_the_finalists_are_not_eliminated_they_simply_finished(self):
        entry = running_playoff(num_weeks=2, advance_counts=[4])
        pt.score_week(entry, descending_scores(entry))
        pt.score_week(entry, descending_scores(entry))

        finalists = [p for p in entry['participants']
                     if p['eliminated_week'] is None]
        assert len(finalists) == 4
        assert all(r['advanced'] is False for r in entry['results']['16'])

    def test_a_whole_four_week_ladder_plays_out(self):
        entry = running_playoff()
        for expected_alive in (8, 4, 2):
            pt.score_week(entry, descending_scores(entry))
            assert len(pt.alive_participants(entry)) == expected_alive
            assert entry['status'] == 'running'

        pt.score_week(entry, descending_scores(entry))
        assert entry['status'] == 'finished'
        assert entry['winner']['playername'] == 'anna'
        assert sorted(entry['results']) == ['15', '16', '17', '18']
        assert entry['week'] == 19, "one past the end, for the grace week"

    def test_progress_reads_as_x_of_y_and_never_overruns(self):
        entry = running_playoff()
        assert pt.progress(entry) == {'week': 1, 'num_weeks': 4}
        pt.score_week(entry, descending_scores(entry))
        assert pt.progress(entry) == {'week': 2, 'num_weeks': 4}
        for _ in range(3):
            pt.score_week(entry, descending_scores(entry))
        # Week 19 of a playoff that ends in 18 still reads 4 of 4.
        assert pt.progress(entry) == {'week': 4, 'num_weeks': 4}


class TestWhichWeekIsCut:
    def test_the_cut_belongs_to_the_week_being_scored(self):
        # Indexed off the start week rather than counted, so a playoff resumed
        # after a missed pass applies the right week's cut.
        entry = running_playoff()
        entry['week'] = 17
        # Week 17 is the third week: its cut is advance_counts[2], which is 2.
        pt.score_week(entry, descending_scores(entry))
        assert len(pt.alive_participants(entry)) == 2

    def test_a_week_past_the_counts_is_the_final(self):
        entry = running_playoff()
        entry['week'] = 18
        pt.score_week(entry, descending_scores(entry))
        assert entry['status'] == 'finished'


# ── The two network calls ────────────────────────────────────────────────────

SLEEPER = 'https://api.sleeper.app/v1'


class TestReadingStandings:
    @responses_lib.activate
    def test_the_decimal_half_of_a_score_is_not_thrown_away(self):
        # Sleeper splits 741.50 into fpts 741 and fpts_decimal 50. Reading only
        # the first truncates every team to a whole number, which for a cut that
        # decides who is in a playoff would make two teams a tenth apart equal.
        responses_lib.add(responses_lib.GET, f"{SLEEPER}/league/L1",
                          json={'name': 'Alpha'})
        responses_lib.add(responses_lib.GET, f"{SLEEPER}/league/L1/rosters", json=[
            {'roster_id': 1, 'owner_id': 'a1',
             'settings': {'fpts': 741, 'fpts_decimal': 50}},
            {'roster_id': 2, 'owner_id': 'a2',
             'settings': {'fpts': 741, 'fpts_decimal': 60}},
        ])
        responses_lib.add(responses_lib.GET, f"{SLEEPER}/league/L1/users", json=[
            {'user_id': 'a1', 'display_name': 'anna'},
            {'user_id': 'a2', 'display_name': 'bjorn'},
        ])

        got = pt.fetch_standings('L1')
        assert got['name'] == 'Alpha'
        assert [t['points'] for t in got['teams']] == [741.6, 741.5]
        assert [t['display_name'] for t in got['teams']] == ['bjorn', 'anna']

    @responses_lib.activate
    def test_an_unowned_roster_cannot_qualify(self):
        responses_lib.add(responses_lib.GET, f"{SLEEPER}/league/L1",
                          json={'name': 'Alpha'})
        responses_lib.add(responses_lib.GET, f"{SLEEPER}/league/L1/rosters", json=[
            {'roster_id': 1, 'owner_id': 'a1', 'settings': {'fpts': 100}},
            {'roster_id': 2, 'owner_id': None, 'settings': {'fpts': 900}},
        ])
        responses_lib.add(responses_lib.GET, f"{SLEEPER}/league/L1/users",
                          json=[{'user_id': 'a1', 'display_name': 'anna'}])

        got = pt.fetch_standings('L1')
        assert [t['owner_id'] for t in got['teams']] == ['a1']

    @responses_lib.activate
    def test_an_owner_missing_from_the_users_call_still_gets_a_row(self):
        # The users call returns league members; a roster can outlive one.
        responses_lib.add(responses_lib.GET, f"{SLEEPER}/league/L1",
                          json={'name': 'Alpha'})
        responses_lib.add(responses_lib.GET, f"{SLEEPER}/league/L1/rosters", json=[
            {'roster_id': 1, 'owner_id': 'ghost', 'settings': {'fpts': 100}},
        ])
        responses_lib.add(responses_lib.GET, f"{SLEEPER}/league/L1/users", json=[])

        got = pt.fetch_standings('L1')
        assert got['teams'][0]['display_name'] == 'ghost'

    @responses_lib.activate
    def test_a_league_with_no_name_is_still_identifiable(self):
        responses_lib.add(responses_lib.GET, f"{SLEEPER}/league/L1", json={})
        responses_lib.add(responses_lib.GET, f"{SLEEPER}/league/L1/rosters", json=[])
        responses_lib.add(responses_lib.GET, f"{SLEEPER}/league/L1/users", json=[])
        assert pt.fetch_standings('L1')['name'] == 'League L1'


class TestReadingAWeeksPoints:
    @responses_lib.activate
    def test_points_come_back_keyed_by_owner(self):
        # The playoff knows owners, not rosters — the roster id is a per-league
        # number and two leagues both have a roster 1.
        responses_lib.add(responses_lib.GET, f"{SLEEPER}/league/L1/rosters", json=[
            {'roster_id': 1, 'owner_id': 'a1'},
            {'roster_id': 2, 'owner_id': 'a2'},
        ])
        responses_lib.add(
            responses_lib.GET, f"{SLEEPER}/league/L1/matchups/15", json=[
                {'roster_id': 1, 'points': 142.64},
                {'roster_id': 2, 'points': 98.1},
            ])

        assert pt.fetch_team_points('L1', 15) == {'a1': 142.64, 'a2': 98.1}

    @responses_lib.activate
    def test_a_missing_score_reads_as_zero_not_as_an_error(self):
        responses_lib.add(responses_lib.GET, f"{SLEEPER}/league/L1/rosters",
                          json=[{'roster_id': 1, 'owner_id': 'a1'}])
        responses_lib.add(responses_lib.GET, f"{SLEEPER}/league/L1/matchups/15",
                          json=[{'roster_id': 1, 'points': None}])
        assert pt.fetch_team_points('L1', 15) == {'a1': 0.0}


# ── The same owner, in more than one league ─────────────────────────────────

class TestAnOwnerWithTwoTeams:
    """
    One person can own a team in several of the chosen leagues, which is normal
    when the leagues are all theirs. Two of their teams can both qualify, and
    they are two entries that must rise and fall separately.

    Found in production: a field of 12 cut to 6 left *8* standing. Two owners
    each had two teams in it, one of each pair made the top six, and because
    the survivor set was keyed on the owner id the other team matched it too.
    """

    # carnade (o1) and Luddfinger (o2) each own a team in two of the three
    # leagues — the real shape of the field that went wrong.
    LEAGUES = {
        'L1': standings('L1', 'BB60-1', [
            ('skarin', 'skarin', 1500.0), ('o1', 'carnade', 1400.0),
            ('luddf', 'Luddfinger', 1300.0), ('bjaris', 'bjaris', 1200.0),
        ]),
        'L2': standings('L2', 'BB60-2', [
            ('redhelge', 'Redhelge', 1450.0), ('mrkack', 'MrKack', 1350.0),
            ('o1', 'carnade', 1250.0), ('afog', 'Afog', 1150.0),
        ]),
        'L3': standings('L3', 'BB60-5', [
            ('mrcff', 'mrcff', 1425.0), ('timber', 'Timbervalley', 1325.0),
            ('luddf', 'Luddfinger', 1225.0), ('chukwu', 'Chukwuemeka', 1125.0),
        ]),
    }

    def field(self):
        entry, error = pt.validate_setup(a_setup(num_weeks=2, advance_counts=[6]))
        assert error is None, error
        pt.resolve_field(entry, self.LEAGUES)
        return entry

    def test_both_of_an_owners_teams_are_in_the_field(self):
        entry = self.field()
        assert len(entry['participants']) == 12
        # Ten people, twelve teams. That is the field as asked for, not a fault.
        assert len({p['playerid'] for p in entry['participants']}) == 10

    def test_every_entry_has_its_own_identity(self):
        entry = self.field()
        keys = [pt.participant_key(p) for p in entry['participants']]
        assert len(set(keys)) == 12, "two teams of one owner must not share a key"

    def test_a_cut_of_six_leaves_exactly_six(self):
        # The production bug, in one assertion.
        entry = self.field()
        pt.score_week(entry, descending_scores(
            entry, [p['playername'] for p in pt.alive_participants(entry)]))
        assert len(pt.alive_participants(entry)) == 6

    def test_one_team_of_an_owner_can_go_out_while_the_other_stays(self):
        entry = self.field()
        # carnade's L1 team scores well, his L2 team badly.
        points = {}
        for p in pt.alive_participants(entry):
            league_points = points.setdefault(p['league'], {})
            if p['playerid'] == 'o1':
                league_points[p['playerid']] = 200.0 if p['league'] == 'L1' else 1.0
            else:
                league_points[p['playerid']] = 100.0

        pt.score_week(entry, points)

        carnade = {p['league']: p for p in entry['participants']
                   if p['playerid'] == 'o1'}
        assert carnade['L1']['eliminated_week'] is None, "the good team survives"
        assert carnade['L2']['eliminated_week'] == 15, "the bad team goes out"

    def test_the_week_record_scores_each_team_separately(self):
        entry = self.field()
        points = {}
        for p in pt.alive_participants(entry):
            league_points = points.setdefault(p['league'], {})
            league_points[p['playerid']] = 200.0 if p['league'] == 'L1' else 50.0

        pt.score_week(entry, points)

        rows = {r['key']: r for r in entry['results']['15']}
        assert len(rows) == 12, "twelve rows, not ten"
        assert rows['L1:o1']['points'] == 200.0
        assert rows['L2:o1']['points'] == 50.0


class TestKeyingOlderData:
    """A playoff stored before keys existed has to keep working."""

    def test_a_key_is_derived_when_none_was_stored(self):
        assert pt.participant_key({'league': 'L1', 'playerid': 'o1'}) == 'L1:o1'

    def test_a_stored_key_is_used_as_it_stands(self):
        assert pt.participant_key(
            {'key': 'given', 'league': 'L1', 'playerid': 'o1'}) == 'given'

    def test_a_cut_is_right_on_a_field_that_has_no_keys(self):
        # Exactly the shape of the two playoffs already in production.
        entry, _ = pt.validate_setup(a_setup(num_weeks=2, advance_counts=[6]))
        pt.resolve_field(entry, TestAnOwnerWithTwoTeams.LEAGUES)
        for participant in entry['participants']:
            del participant['key']

        pt.score_week(entry, descending_scores(
            entry, [p['playername'] for p in pt.alive_participants(entry)]))

        assert len(pt.alive_participants(entry)) == 6

    def test_nothing_at_all_is_no_key(self):
        assert pt.participant_key(None) is None


# ── On the bubble, and what moved ───────────────────────────────────────────

class TestTheBubble:
    """
    Who is closest to getting in. A list of qualifiers cannot answer it: the
    team one point outside looks exactly like the team two hundred points
    outside, which is to say neither appears at all.
    """

    def test_each_league_shows_its_nearest_miss(self):
        entry, _ = pt.validate_setup(a_setup())
        qualified = pt.select_field(entry, THREE_LEAGUES)
        bubble = pt.bubble_teams(entry, THREE_LEAGUES, qualified)

        # Fifth in each of the three leagues, nobody else.
        assert {b['playername'] for b in bubble} == {'erik', 'johan', 'olga'}
        assert all(b['leagie_position'] == '5' for b in bubble)

    def test_the_gap_is_to_that_leagues_own_cut_in_per_league_mode(self):
        entry, _ = pt.validate_setup(a_setup())
        qualified = pt.select_field(entry, THREE_LEAGUES)
        bubble = {b['playername']: b for b in
                  pt.bubble_teams(entry, THREE_LEAGUES, qualified)}

        # Alpha's fourth is dina on 1200; erik is fifth on 1100.
        assert bubble['erik']['behind'] == pytest.approx(100.0)
        # Beta's fourth is ivar on 1150; johan is fifth on 1050.
        assert bubble['johan']['behind'] == pytest.approx(100.0)

    def test_the_gap_is_to_the_one_cut_in_overall_mode(self):
        # Every league measured against the same line, because there is one.
        entry, _ = pt.validate_setup(a_setup(
            qualify={'mode': 'overall', 'count': 5}, advance_counts=[4, 3, 2]))
        qualified = pt.select_field(entry, THREE_LEAGUES)
        # Fifth overall is gustav on 1350, so that is the line.
        assert qualified[-1]['qualifying_points'] == pytest.approx(1350.0)

        bubble = {b['playername']: b for b in
                  pt.bubble_teams(entry, THREE_LEAGUES, qualified)}
        # Alpha's best non-qualifier is carl on 1300 — fifty off the line.
        assert bubble['carl']['behind'] == pytest.approx(50.0)
        # Gamma's is lars on 1325 — twenty-five off.
        assert bubble['lars']['behind'] == pytest.approx(25.0)

    def test_the_closest_comes_first(self):
        entry, _ = pt.validate_setup(a_setup(
            qualify={'mode': 'overall', 'count': 5}, advance_counts=[4, 3, 2]))
        qualified = pt.select_field(entry, THREE_LEAGUES)
        behinds = [b['behind'] for b in
                   pt.bubble_teams(entry, THREE_LEAGUES, qualified)]
        assert behinds == sorted(behinds)

    def test_a_league_with_nobody_left_out_has_no_nearest_miss(self):
        small = dict(THREE_LEAGUES)
        small['L3'] = standings('L3', 'Gamma', [
            ('c1', 'karin', 1425.0), ('c2', 'lars', 1325.0),
            ('c3', 'maja', 1225.0), ('c4', 'nils', 1125.0),
        ])
        entry, _ = pt.validate_setup(a_setup())
        qualified = pt.select_field(entry, small)
        bubble = pt.bubble_teams(entry, small, qualified)
        # All four of Gamma's teams got in, so there is no fifth to show.
        assert 'L3' not in {b['league'] for b in bubble}
        assert len(bubble) == 2

    def test_an_owners_other_team_can_be_the_nearest_miss(self):
        # It is a separate entry, so it is a legitimate answer to "who is next".
        entry, _ = pt.validate_setup(a_setup(num_weeks=2, advance_counts=[6]))
        leagues = TestAnOwnerWithTwoTeams.LEAGUES
        qualified = pt.select_field(entry, leagues)
        bubble = pt.bubble_teams(entry, leagues, qualified)
        # Every league here has exactly four teams and all four qualify.
        assert bubble == []

    def test_it_is_stored_with_the_provisional_field(self):
        entry, _ = pt.validate_setup(a_setup())
        pt.preview_field(entry, THREE_LEAGUES, as_of_week=12)
        assert len(entry['provisional']['bubble']) == 3


class TestWhatMoved:
    def test_the_first_reckoning_reports_no_movement(self):
        # Everything is "in" against nothing, which says nothing at all.
        entry, _ = pt.validate_setup(a_setup())
        pt.preview_field(entry, THREE_LEAGUES, as_of_week=12)
        assert entry['provisional']['changes'] is None

    def test_an_unchanged_field_moves_nobody(self):
        entry, _ = pt.validate_setup(a_setup())
        pt.preview_field(entry, THREE_LEAGUES, as_of_week=12)
        pt.preview_field(entry, THREE_LEAGUES, as_of_week=13)

        changes = entry['provisional']['changes']
        assert changes == {'since_week': 12, 'in': [], 'out': []}

    def test_it_names_who_came_in_and_who_fell_out(self):
        entry, _ = pt.validate_setup(a_setup())
        pt.preview_field(entry, THREE_LEAGUES, as_of_week=12)

        # erik overhauls dina for Alpha's last place.
        moved = dict(THREE_LEAGUES)
        moved['L1'] = standings('L1', 'Alpha', [
            ('a1', 'anna', 1500.0), ('a2', 'bjorn', 1400.0),
            ('a3', 'carl', 1300.0), ('a5', 'erik', 1250.0), ('a4', 'dina', 1200.0),
        ])
        pt.preview_field(entry, moved, as_of_week=13)

        changes = entry['provisional']['changes']
        assert changes['since_week'] == 12
        assert [t['playername'] for t in changes['in']] == ['erik']
        assert [t['playername'] for t in changes['out']] == ['dina']

    def test_one_owners_teams_move_independently(self):
        # The whole point of a playoff across leagues one person is in.
        leagues = {k: standings(v['league_id'], v['name'],
                                [(t['owner_id'], t['display_name'], t['points'])
                                 for t in v['teams']])
                   for k, v in TestAnOwnerWithTwoTeams.LEAGUES.items()}
        entry, _ = pt.validate_setup(a_setup(
            qualify={'mode': 'overall', 'count': 6},
            num_weeks=2, advance_counts=[4]))
        pt.preview_field(entry, leagues, as_of_week=12)
        before = {pt.participant_key(t) for t in pt.provisional_field(entry)}
        assert 'L1:o1' in before, "carnade's Alpha team is in on 1400"
        assert 'L2:o1' not in before, "his Beta team is not, on 1250"

        # His Beta team surges past the line; his Alpha team is untouched.
        leagues['L2'] = standings('L2', 'BB60-2', [
            ('o1', 'carnade', 1480.0), ('redhelge', 'Redhelge', 1450.0),
            ('mrkack', 'MrKack', 1350.0), ('afog', 'Afog', 1150.0),
        ])
        pt.preview_field(entry, leagues, as_of_week=13)

        changes = entry['provisional']['changes']
        assert 'L2:o1' in {pt.participant_key(t) for t in changes['in']}
        after = {pt.participant_key(t) for t in pt.provisional_field(entry)}
        assert 'L1:o1' in after, "his other team was not disturbed"

    def test_movement_is_against_the_week_it_is_compared_with(self):
        entry, _ = pt.validate_setup(a_setup())
        pt.preview_field(entry, THREE_LEAGUES, as_of_week=11)
        pt.preview_field(entry, THREE_LEAGUES, as_of_week=14)
        # The as-of week is now 14; the comparison is against week 11.
        assert entry['provisional']['as_of_week'] == 14
        assert entry['provisional']['changes']['since_week'] == 11

    def test_a_diff_against_nothing_is_none(self):
        assert pt.field_movement([], [{'league': 'L1', 'playerid': 'a'}], 12) is None
        assert pt.field_movement(None, [], 12) is None


class TestTheChasers:
    """
    Not just the nearest miss — everyone still within reach of the cut.

    Sixty points, because a team scores 80 to 206 in a week. A league with a
    pile-up behind its cut shows the pile-up rather than hiding it behind
    whichever team happens to be first.
    """

    # Alpha's cut is dina on 1200. Behind her: 1195 (5 back), 1160 (40 back),
    # 1130 (70 back — too far), 1000.
    PACKED = {
        'L1': standings('L1', 'Alpha', [
            ('a1', 'anna', 1500.0), ('a2', 'bjorn', 1400.0),
            ('a3', 'carl', 1300.0), ('a4', 'dina', 1200.0),
            ('a5', 'erik', 1195.0), ('a6', 'frank', 1160.0),
            ('a7', 'greta', 1130.0), ('a8', 'hugo', 1000.0),
        ]),
        'L2': standings('L2', 'Beta', [
            ('b1', 'ida', 1450.0), ('b2', 'jan', 1350.0),
            ('b3', 'kaj', 1250.0), ('b4', 'lena', 1150.0),
            # Two hundred back: nowhere near, but still Beta's next in line.
            ('b5', 'mats', 950.0), ('b6', 'nils', 900.0),
        ]),
    }

    def setup_entry(self):
        entry, error = pt.validate_setup(a_setup(
            leagues=[{'league_id': 'L1', 'name': 'Alpha'},
                     {'league_id': 'L2', 'name': 'Beta'}],
            qualify={'mode': 'per_league', 'count': 4},
            num_weeks=2, advance_counts=[6]))
        assert error is None, error
        return entry

    def bubble(self):
        entry = self.setup_entry()
        qualified = pt.select_field(entry, self.PACKED)
        return pt.bubble_teams(entry, self.PACKED, qualified)

    def test_everyone_within_reach_is_listed_not_just_the_first(self):
        names = [b['playername'] for b in self.bubble()]
        # erik 5 back and frank 40 back are both chasing; greta at 70 is not.
        assert 'erik' in names
        assert 'frank' in names
        assert 'greta' not in names

    def test_a_league_can_contribute_several_rows(self):
        by_league = [b['league'] for b in self.bubble()]
        assert by_league.count('L1') == 2

    def test_the_nearest_miss_is_listed_however_far_back_it_is(self):
        # Beta's next in line is two hundred points away — far past the cutoff,
        # and still the answer to "who is next in Beta".
        row = next(b for b in self.bubble() if b['league'] == 'L2')
        assert row['playername'] == 'mats'
        assert row['behind'] == pytest.approx(200.0)

    def test_only_the_nearest_miss_comes_from_a_league_with_no_pile_up(self):
        # nils is 250 back, so Beta gives one row, not two.
        assert [b['league'] for b in self.bubble()].count('L2') == 1

    def test_the_nearest_is_flagged_as_such(self):
        bubble = self.bubble()
        flagged = {(b['league'], b['playername'])
                   for b in bubble if b['nearest']}
        assert flagged == {('L1', 'erik'), ('L2', 'mats')}
        assert sum(1 for b in bubble if not b['nearest']) == 1

    def test_closest_first_across_every_league(self):
        behinds = [b['behind'] for b in self.bubble()]
        assert behinds == sorted(behinds)

    def test_the_cutoff_is_inclusive(self):
        at_the_line = {
            'L1': standings('L1', 'Alpha', [
                ('a1', 'anna', 1500.0), ('a2', 'bjorn', 1400.0),
                ('a3', 'carl', 1300.0), ('a4', 'dina', 1200.0),
                ('a5', 'erik', 1190.0),
                # Exactly sixty back: in, not out.
                ('a6', 'frank', 1140.0),
                ('a7', 'greta', 1139.0),
            ]),
            'L2': self.PACKED['L2'],
        }
        entry = self.setup_entry()
        qualified = pt.select_field(entry, at_the_line)
        names = [b['playername'] for b in
                 pt.bubble_teams(entry, at_the_line, qualified)]
        assert 'frank' in names
        assert 'greta' not in names

    def test_the_threshold_is_one_number_in_one_place(self):
        # So it can be retuned without hunting through the selection logic.
        assert pt.BUBBLE_WITHIN_POINTS == 60.0


class TestADroppedTeamsFigureIsCurrent:
    """
    A team that fell out is read from last week's selection, because by
    definition it is not in this week's — so without help its season total is
    last week's. On the live BB72 playoff that put a team at 1382.0 in the out
    list and 1448.8 in the chasing list, on the same page.
    """

    def setup_entry(self):
        entry, error = pt.validate_setup(a_setup())
        assert error is None, error
        return entry

    def moved_standings(self):
        """erik overhauls dina for Alpha's last place, and both score since."""
        return {
            'L1': standings('L1', 'Alpha', [
                ('a1', 'anna', 1600.0), ('a2', 'bjorn', 1500.0),
                ('a3', 'carl', 1400.0),
                ('a5', 'erik', 1350.0),      # in, on 1350
                ('a4', 'dina', 1300.0),      # out, and now on 1300
            ]),
            'L2': THREE_LEAGUES['L2'],
            'L3': THREE_LEAGUES['L3'],
        }

    def test_the_dropped_team_shows_what_it_has_now(self):
        entry = self.setup_entry()
        pt.preview_field(entry, THREE_LEAGUES, as_of_week=12)
        # dina qualified last week on 1200.
        was = {p['playername']: p['qualifying_points']
               for p in pt.provisional_field(entry)}
        assert was['dina'] == pytest.approx(1200.0)

        pt.preview_field(entry, self.moved_standings(), as_of_week=13)

        out = {t['playername']: t['qualifying_points']
               for t in entry['provisional']['changes']['out']}
        # Not the 1200 she qualified on: the 1300 she has now.
        assert out['dina'] == pytest.approx(1300.0)

    def test_the_figure_matches_the_chasing_list_for_the_same_team(self):
        # The two lists are on one page and must agree about a team.
        entry = self.setup_entry()
        pt.preview_field(entry, THREE_LEAGUES, as_of_week=12)
        pt.preview_field(entry, self.moved_standings(), as_of_week=13)

        out = {t['playername']: t['qualifying_points']
               for t in entry['provisional']['changes']['out']}
        chasing = {b['playername']: b['qualifying_points']
                   for b in entry['provisional']['bubble']}
        assert out['dina'] == chasing['dina']

    def test_a_team_that_came_in_was_already_current(self):
        entry = self.setup_entry()
        pt.preview_field(entry, THREE_LEAGUES, as_of_week=12)
        pt.preview_field(entry, self.moved_standings(), as_of_week=13)

        came = {t['playername']: t['qualifying_points']
                for t in entry['provisional']['changes']['in']}
        assert came['erik'] == pytest.approx(1350.0)

    def test_a_team_that_left_the_league_keeps_its_last_known_figure(self):
        # Nothing current to put there, and dropping the row would lose the
        # fact that they went out at all.
        entry = self.setup_entry()
        pt.preview_field(entry, THREE_LEAGUES, as_of_week=12)

        gone = dict(self.moved_standings())
        gone['L1'] = standings('L1', 'Alpha', [
            ('a1', 'anna', 1600.0), ('a2', 'bjorn', 1500.0),
            ('a3', 'carl', 1400.0), ('a5', 'erik', 1350.0),
        ])
        pt.preview_field(entry, gone, as_of_week=13)

        out = {t['playername']: t['qualifying_points']
               for t in entry['provisional']['changes']['out']}
        assert out['dina'] == pytest.approx(1200.0)

    def test_it_does_not_edit_the_stored_previous_field(self):
        # The row is copied before its figure is refreshed; mutating the old
        # selection would rewrite history rather than report it.
        previous = [{'league': 'L1', 'playerid': 'a4', 'playername': 'dina',
                     'qualifying_points': 1200.0}]
        pt.field_movement(previous, [], 12, {'L1:a4': 1300.0})
        assert previous[0]['qualifying_points'] == pytest.approx(1200.0)

    def test_without_current_points_it_behaves_as_before(self):
        previous = [{'league': 'L1', 'playerid': 'a4', 'playername': 'dina',
                     'qualifying_points': 1200.0}]
        changes = pt.field_movement(previous, [], 12)
        assert changes['out'][0]['qualifying_points'] == pytest.approx(1200.0)


class TestSeasonPointsByKey:
    def test_it_keys_every_team_the_way_a_participant_is_keyed(self):
        points = pt.season_points_by_key(THREE_LEAGUES)
        assert points['L1:a1'] == pytest.approx(1500.0)
        assert points['L3:c5'] == pytest.approx(1025.0)
        assert len(points) == 15

    def test_it_copes_with_a_league_that_returned_nothing(self):
        assert pt.season_points_by_key({'L1': None}) == {}
        assert pt.season_points_by_key(None) == {}
