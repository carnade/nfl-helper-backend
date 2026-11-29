import importlib.util
import sys
import base64
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

PROJECT_ROOT = Path(__file__).parent.parent


def _load_nfl_helper():
    mock_scheduler = MagicMock()
    with patch("apscheduler.schedulers.background.BackgroundScheduler", return_value=mock_scheduler):
        spec = importlib.util.spec_from_file_location(
            "nfl_helper",
            PROJECT_ROOT / "nfl-helper.py",
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules["nfl_helper"] = module
        spec.loader.exec_module(module)
    return module


nfl_helper = _load_nfl_helper()

GLOBAL_DICTS = [
    "all_players", "filtered_players", "scraped_ranks", "teams_data",
    "picks_data", "fantasy_points_data", "dfs_salaries_data",
    "tinyurl_data", "tournament_data", "points_overrides",
]


@pytest.fixture(autouse=True)
def no_shared_writes(monkeypatch, tmp_path):
    """Keep every test's writes off the shared stores.

    nfl-helper.py calls load_dotenv() at import, so a developer's real
    SUPABASE_URL and SUPABASE_KEY are in the environment while the suite runs.
    Nothing used to reach a save, so this never mattered; adding one call to
    _save_store on a path a test exercises was enough to have pytest writing
    to the database, which showed up as a deprecation warning from the
    Supabase client rather than as anything that looked like a mistake.

    Read-only is the switch the application already has for exactly this, and
    it sends writes to a file instead — pointed here at a per-test temporary
    directory. Tests that set either of these themselves still override it.
    """
    monkeypatch.setattr(nfl_helper, "SUPABASE_READ_ONLY", True, raising=False)
    monkeypatch.setattr(nfl_helper, "DATA_DIR", tmp_path, raising=False)


@pytest.fixture(autouse=True)
def no_stored_cookie(monkeypatch):
    """No test reaches Supabase looking for a DFF cookie unless it means to.

    The scrape reads the stored cookie on every run, which is the point of it —
    but in the suite that turned every call to update_dfs_salaries_data into a
    live round trip to the database, slowing the run and making it depend on the
    network. A test that wants the stored path patches this itself.
    """
    monkeypatch.setattr(nfl_helper, "stored_dff_cookie", lambda: None, raising=False)


@pytest.fixture(scope="session")
def flask_app():
    nfl_helper.app.config["TESTING"] = True
    return nfl_helper.app


@pytest.fixture
def client(flask_app):
    with flask_app.test_client() as c:
        yield c


@pytest.fixture(autouse=True)
def reset_globals():
    for name in GLOBAL_DICTS:
        getattr(nfl_helper, name).clear()
    with patch.object(nfl_helper, "save_tinyurl_data"), \
         patch.object(nfl_helper, "save_tournament_data"), \
         patch.object(nfl_helper, "save_points_overrides"), \
         patch.object(nfl_helper, "save_dfs_salaries_data"):
        yield
    for name in GLOBAL_DICTS:
        getattr(nfl_helper, name).clear()


def admin_post(client, path, **kwargs):
    """POST an /admin route as an organiser.

    Every /admin route is gated on a verified Sleeper login belonging to an
    organiser, so a test driving one has to present itself as one. The patch is
    scoped to the call so it does not disturb whatever identity the test is
    otherwise using.
    """
    with patch.object(nfl_helper, "verify_sleeper_token",
                      return_value={"user_id": "1", "display_name": "carnade"}):
        headers = {"Authorization": "tok", **kwargs.pop("headers", {})}
        return client.post(path, headers=headers, **kwargs)


def admin_get(client, path, **kwargs):
    """GET an /admin route as an organiser. The twin of admin_post."""
    with patch.object(nfl_helper, "verify_sleeper_token",
                      return_value={"user_id": "1", "display_name": "carnade"}):
        headers = {"Authorization": "tok", **kwargs.pop("headers", {})}
        return client.get(path, headers=headers, **kwargs)


def make_lineup_string(week: int, player_entries: list) -> str:
    """Build a lineup data string the backend can decode.
    player_entries: list like ["12345:QB", "67890:RB"]

    Free to be as short as the test needs — the scoring path sums whatever it is
    given. Anything posted to /add needs make_full_lineup_string instead, since
    that route now insists on a complete lineup.
    """
    content = ",".join(player_entries)
    encoded = base64.b64encode(content.encode()).decode()
    return f"{week}|{encoded}"


def make_full_lineup_string(week: int, first_id: str = "11111") -> str:
    """A lineup with all nine slots filled, which is what /add will accept.

    The first id is settable so a test can still say which player is in it; the
    rest are filler, because only the count is under test here.
    """
    entries = [f"{first_id}-5000"]
    entries += [f"{2000 + i}-4000" for i in range(nfl_helper.DFS_LINEUP_SLOTS - 2)]
    entries.append("CHI-3000")
    assert len(entries) == nfl_helper.DFS_LINEUP_SLOTS
    return make_lineup_string(week, entries)


def create_entry(name="testleague", week=8, allowed_names=None, entry_type="single",
                 num_weeks=None, start_week=None):
    """Directly insert a tinyurl_data entry, bypassing the HTTP layer."""
    import datetime
    normalized = nfl_helper.normalize_tinyurl_name(name)
    entry = {
        "name": name,
        "week": week,
        "type": entry_type,
        "allowed_names": allowed_names or ["alice", "bob"],
        "user_submissions": {},
        "data": None,
        "created_at": datetime.datetime.now().isoformat(),
    }
    if entry_type == "multiweek_dfs":
        entry["standings"] = {}
        if num_weeks is not None:
            entry["num_weeks"] = num_weeks
        if start_week is not None:
            entry["start_week"] = start_week
    nfl_helper.tinyurl_data[normalized] = entry
    return normalized
