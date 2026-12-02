"""
/getplayers/bestball returns a player's NFL team.

It returned name and position only, so a caller holding player ids could not
tell which game a player was in — and therefore could not tell whether they had
played yet. filtered_players has carried `team` all along; only this projection
left it out.
"""

import nfl_helper as nh


def a_player(pid, first, last, position, team):
    nh.filtered_players[pid] = {
        "first_name": first, "last_name": last,
        "position": position, "team": team,
    }


class TestTheTeamIsReturned:
    def test_a_player_comes_back_with_their_team(self, client):
        a_player("7523", "Trevor", "Lawrence", "QB", "JAX")

        body = client.post('/getplayers/bestball',
                           json={"playerlist": ["7523"]}).get_json()

        assert body["players"] == [{
            "id": "7523", "name": "Trevor Lawrence",
            "position": "QB", "team": "JAX",
        }]

    def test_several_players_keep_their_own_teams(self, client):
        a_player("1", "Derrick", "Henry", "RB", "BAL")
        a_player("2", "Travis", "Etienne Jr.", "RB", "JAX")

        body = client.post('/getplayers/bestball',
                           json={"playerlist": ["1", "2"]}).get_json()

        assert {p["id"]: p["team"] for p in body["players"]} == {
            "1": "BAL", "2": "JAX"}

    def test_a_free_agent_has_no_team_rather_than_a_missing_key(self, client):
        # A caller reading .team must get null, not undefined, or it cannot
        # tell "no team" from "this endpoint does not say".
        a_player("3", "Someone", "Unsigned", "WR", None)

        body = client.post('/getplayers/bestball',
                           json={"playerlist": ["3"]}).get_json()

        assert body["players"][0]["team"] is None
        assert "team" in body["players"][0]

    def test_the_other_fields_are_untouched(self, client):
        a_player("4", "Brock", "Bowers", "TE", "LV")
        body = client.post('/getplayers/bestball',
                           json={"playerlist": ["4"]}).get_json()
        player = body["players"][0]
        assert player["name"] == "Brock Bowers"
        assert player["position"] == "TE"

    def test_an_unknown_id_is_left_out(self, client):
        body = client.post('/getplayers/bestball',
                           json={"playerlist": ["nobody"]}).get_json()
        assert body["players"] == []

    def test_a_bad_request_still_complains(self, client):
        resp = client.post('/getplayers/bestball',
                           json={"playerlist": "not a list"})
        assert resp.status_code == 400
