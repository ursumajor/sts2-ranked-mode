from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from ranked_server.app import create_app
from ranked_server.config import Settings
from ranked_server.validation import decode_daily_score, encode_daily_score

ADMIN = {"X-Admin-Key": "secret"}
# 2026-11-25 19:00 UTC: inside the default 18:00-22:00 daily window.
T_OPEN = int(datetime(2026, 11, 25, 19, 0, tzinfo=timezone.utc).timestamp())
T_CLOSED = int(datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc).timestamp())


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def clock():
    return Clock(T_OPEN)


@pytest.fixture
def client(clock):
    settings = Settings(
        db_path=":memory:",
        admin_key="secret",
        daily_start="18:00",
        daily_duration_minutes=240,
        submit_grace_minutes=180,
        game_version="v0.113.1",
        characters=("CHARACTER.IRONCLAD",),
    )
    return TestClient(create_app(settings, clock=clock))


def register(client, steam_id="76561190000000001", name="Ironclad Main"):
    r = client.post("/api/v1/register", json={"steam_id": steam_id, "name": name})
    assert r.status_code == 201, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def make_run(seed, *, floors=(3, 2), start_time=T_OPEN, run_time=600, reloads=0, victory=False, character="CHARACTER.IRONCLAD"):
    history = [[{"map_point_type": "monster", "rooms": [{"room_type": "monster"}], "player_stats": []}] * n for n in floors]
    return {
        "rng": {"seed": seed, "rngs": {}},
        "players": [{"character_id": character, "net_id": 1}],
        "game_mode": "dread",
        "ascension": 4,
        "map_point_history": history,
        "start_time": start_time,
        "run_time": run_time,
        "win_time": run_time if victory else 0,
        "num_reloads": reloads,
        "is_custom_game": False,
        "extra_fields": {},
    }


def start(client, auth):
    status = client.get("/api/v1/status", headers=auth).json()
    window = status["current_window"]
    r = client.post(
        "/api/v1/runs/start",
        headers=auth,
        json={"window_id": window["id"], "game_version": "v0.113.1", "mod_version": "0.1.0"},
    )
    return r


def finish(client, auth, run_id, run, *, victory=False, abandoned=False, badges=3):
    floors = sum(len(a) for a in run["map_point_history"])
    rt = run["win_time"] if victory else run["run_time"]
    return client.post(
        f"/api/v1/runs/{run_id}/finish",
        headers=auth,
        json={
            "victory": victory,
            "abandoned": abandoned,
            "score": encode_daily_score(victory, floors, badges, rt),
            "game_version": "v0.113.1",
            "mod_version": "0.1.0",
            "run": run,
        },
    )


def test_score_roundtrip():
    s = encode_daily_score(True, 51, 7, 3120)
    assert decode_daily_score(s) == {"valid": True, "victory": True, "floors": 51, "badges": 7, "run_time": 3120}


def test_status_hides_seed_during_window(client):
    s = client.get("/api/v1/status").json()
    w = s["current_window"]
    assert w["id"] == "daily-2026-11-25"
    assert "setup_key" in w and "seed" not in w
    assert s["next_window"]["id"] == "daily-2026-11-26"
    assert "setup_key" not in s["next_window"]


def test_closed_window(client, clock):
    clock.t = T_CLOSED
    auth = register(client)
    s = client.get("/api/v1/status").json()
    assert s["current_window"] is None
    r = client.post(
        "/api/v1/runs/start", headers=auth, json={"window_id": "daily-2026-11-25", "game_version": "v0.113.1", "mod_version": "0.1.0"}
    )
    assert r.status_code == 403


def test_register_twice_conflicts(client):
    register(client)
    r = client.post("/api/v1/register", json={"steam_id": "76561190000000001", "name": "x"})
    assert r.status_code == 409


def test_full_run_and_leaderboard(client, clock):
    a, b = register(client, "1", "Alice"), register(client, "2", "Bob")
    ra, rb = start(client, a).json(), start(client, b).json()
    assert ra["seed"] == rb["seed"]  # everyone plays the same seed
    assert client.get("/api/v1/status", headers=a).json()["current_window"]["your_run"]["status"] == "in_progress"

    clock.t += 700
    res = finish(client, a, ra["run_id"], make_run(ra["seed"], floors=(17, 10)), badges=2).json()
    assert res["valid"] and res["rank"] == 1 and res["flags"] == []
    res = finish(client, b, rb["run_id"], make_run(rb["seed"], floors=(17, 17, 10), victory=True), victory=True).json()
    assert res["valid"] and res["rank"] == 1

    mine = client.get("/api/v1/status", headers=a).json()["current_window"]["your_run"]
    assert mine["status"] == "finished" and not mine["victory"] and not mine["abandoned"]
    assert (mine["floors"], mine["act"], mine["player_name"]) == (27, 2, "Alice")
    assert mine["view_url"] == f"/runs/{ra['run_id']}/view"
    assert client.get("/api/v1/status", headers=b).json()["current_window"]["your_run"]["victory"] is True

    board = client.get("/api/v1/leaderboard").json()
    assert [e["player"] for e in board["entries"]] == ["Bob", "Alice"]
    assert "seed" not in board["window"]
    assert "Bob" in client.get("/").text

    clock.t = board["window"]["submit_deadline"] + 1
    assert client.get("/api/v1/leaderboard?window_id=daily-2026-11-25").json()["window"]["seed"] == ra["seed"]


def test_one_attempt_per_window(client):
    a = register(client)
    assert start(client, a).status_code == 201
    r = start(client, a)
    assert r.status_code == 409


def test_finish_twice_conflicts(client, clock):
    a = register(client)
    r = start(client, a).json()
    clock.t += 700
    assert finish(client, a, r["run_id"], make_run(r["seed"])).status_code == 200
    assert finish(client, a, r["run_id"], make_run(r["seed"])).status_code == 409


def test_wrong_seed_rejected(client, clock):
    a = register(client)
    r = start(client, a).json()
    clock.t += 700
    assert finish(client, a, r["run_id"], make_run("ABCDEFGHJKLM")).status_code == 422


def test_other_players_run_is_404(client, clock):
    a, b = register(client, "1", "A"), register(client, "2", "B")
    r = start(client, a).json()
    assert finish(client, b, r["run_id"], make_run(r["seed"])).status_code == 404


@pytest.mark.parametrize(
    "mutate,flag",
    [
        (lambda run: run.update(num_reloads=1), "reloaded"),
        (lambda run: run.update(start_time=T_OPEN - 3600), "start_time_mismatch"),
        (lambda run: run.update(run_time=99999), "run_time_exceeds_wall_clock"),
        (lambda run: run["extra_fields"].update(used_debug_command=True), "debug_command"),
    ],
)
def test_suspicious_runs_flagged(client, clock, mutate, flag):
    a = register(client)
    r = start(client, a).json()
    clock.t += 700
    run = make_run(r["seed"])
    mutate(run)
    res = finish(client, a, r["run_id"], run).json()
    assert not res["valid"] and flag in res["flags"]
    assert client.get("/api/v1/leaderboard").json()["entries"] == []


def test_lying_about_floors_flagged(client, clock):
    a = register(client)
    r = start(client, a).json()
    clock.t += 700
    run = make_run(r["seed"], floors=(3,))
    res = client.post(
        f"/api/v1/runs/{r['run_id']}/finish",
        headers=a,
        json={
            "victory": False,
            "abandoned": False,
            "score": encode_daily_score(False, 40, 5, 600),
            "game_version": "v0.113.1",
            "mod_version": "0.1.0",
            "run": run,
        },
    ).json()
    assert "score_mismatch" in res["flags"] and not res["valid"]


def test_late_submission_flagged(client, clock):
    a = register(client)
    r = start(client, a).json()
    clock.t = r["window"]["submit_deadline"] + 10
    res = finish(client, a, r["run_id"], make_run(r["seed"])).json()
    assert "late" in res["flags"]


def test_version_pin(client):
    a = register(client)
    w = client.get("/api/v1/status").json()["current_window"]
    r = client.post("/api/v1/runs/start", headers=a, json={"window_id": w["id"], "game_version": "v0.114.0", "mod_version": "0.1.0"})
    assert r.status_code == 409


def test_admin_windows(client, clock):
    assert client.post("/api/v1/admin/windows", json={"starts_at": 1, "ends_at": 2}).status_code == 403
    # Overlaps today's daily window.
    r = client.post("/api/v1/admin/windows", headers=ADMIN, json={"starts_at": T_OPEN, "ends_at": T_OPEN + 60})
    assert r.status_code == 409
    start_ = T_OPEN + 6 * 3600  # 01:00 next day, after the daily window
    r = client.post(
        "/api/v1/admin/windows",
        headers=ADMIN,
        json={"id": "tourney-1", "starts_at": start_, "ends_at": start_ + 3600, "seed": "TESTSEED1234"},
    )
    assert r.status_code == 201, r.text
    clock.t = start_ + 10
    s = client.get("/api/v1/status").json()
    assert s["current_window"]["id"] == "tourney-1"
    a = register(client)
    assert start(client, a).json()["seed"] == "TESTSEED1234"
    assert client.delete("/api/v1/admin/windows/tourney-1", headers=ADMIN).status_code == 409


def test_window_assigns_character_and_rejects_others(client, clock):
    w = client.get("/api/v1/status").json()["current_window"]
    assert w["character"] == "CHARACTER.IRONCLAD" and w["game_mode"] == "dread"
    a = register(client)
    r = start(client, a).json()
    clock.t += 700
    assert finish(client, a, r["run_id"], make_run(r["seed"], character="CHARACTER.SILENT")).status_code == 422


def test_non_dread_rejected(client, clock):
    a = register(client)
    r = start(client, a).json()
    clock.t += 700
    run = make_run(r["seed"])
    run["game_mode"] = "daily"
    assert finish(client, a, r["run_id"], run).status_code == 422


def test_admin_sets_character(client, clock):
    start_ = T_OPEN + 6 * 3600
    r = client.post(
        "/api/v1/admin/windows",
        headers=ADMIN,
        json={"id": "fool-night", "starts_at": start_, "ends_at": start_ + 3600, "character": "CHARACTER.FOOL"},
    )
    assert r.status_code == 201 and r.json()["character"] == "CHARACTER.FOOL"


def finish_with(client, auth, run_id, run, **extra):
    floors = sum(len(a) for a in run["map_point_history"])
    body = {"victory": False, "abandoned": False, "score": encode_daily_score(False, floors, 3, run["run_time"]),
            "game_version": "v0.113.1", "mod_version": "0.5.0-beta", "run": run, **extra}
    return client.post(f"/api/v1/runs/{run_id}/finish", headers=auth, json=body)


def test_mod_continues_allow_reloads(client, clock):
    a = register(client)
    r = start(client, a).json()
    clock.t += 700
    res = finish_with(client, a, r["run_id"], make_run(r["seed"], reloads=2), continues=2,
                      resume_log=[{"ok": True, "replayed": 14}]).json()
    assert res["valid"] and res["flags"] == []


def test_reloads_beyond_mod_continues_flagged(client, clock):
    a = register(client)
    r = start(client, a).json()
    clock.t += 700
    res = finish_with(client, a, r["run_id"], make_run(r["seed"], reloads=3), continues=1).json()
    assert not res["valid"] and "reloaded" in res["flags"]


def test_failed_resume_is_flagged_for_review_only(client, clock):
    a = register(client)
    r = start(client, a).json()
    clock.t += 700
    res = finish_with(client, a, r["run_id"], make_run(r["seed"], reloads=1), continues=1,
                      resume_log=[{"ok": False, "error": "timed out"}]).json()
    assert res["valid"] and res["flags"] == ["resume_failed"]


def test_live_progress_and_view(client, clock):
    a, b = register(client, "1", "Alice"), register(client, "2", "Bob")
    r = start(client, a).json()
    rid = r["run_id"]
    assert client.get(f"/runs/{rid}/live").status_code == 404  # nothing sent yet

    snap = make_run(r["seed"], floors=(5,))
    snap["players"][0].update(current_hp=61, max_hp=80, gold=123)
    assert client.post(f"/api/v1/runs/{rid}/progress", headers=b, json={"run": snap}).status_code == 404
    res = client.post(f"/api/v1/runs/{rid}/progress", headers=a, json={"run": snap, "mod_version": "0.5.0-beta"})
    assert res.json() == {"accepted": True}

    live = client.get(f"/runs/{rid}/live.json").json()
    assert live["run"]["live"] and live["run"]["floors"] == 5 and live["run"]["player"] == "Alice"
    assert (live["run"]["hp"], live["run"]["max_hp"], live["run"]["gold"]) == (61, 80, 123)
    assert live["run"]["seed"] is None and r["seed"] not in client.get(f"/runs/{rid}/live.json").text
    assert "live.json" in client.get(f"/runs/{rid}/live").text

    window_id = client.get("/api/v1/status").json()["current_window"]["id"]
    page = client.get(f"/windows/{window_id}").text
    assert "Playing now" in page and f"/runs/{rid}/live" in page and "floor 5" in page

    # Once finished, the live page shows the final run (still without the seed) and snapshots are ignored.
    clock.t += 700
    assert finish(client, a, rid, make_run(r["seed"], floors=(6,))).json()["valid"]
    final = client.get(f"/runs/{rid}/live.json").json()
    assert final["run"]["finished"] and not final["run"]["live"] and final["run"]["seed"] is None
    assert client.post(f"/api/v1/runs/{rid}/progress", headers=a, json={"run": snap}).json() == {"accepted": False}
    assert "Playing now" not in client.get(f"/windows/{window_id}").text
