from datetime import datetime, timezone

from fastapi.testclient import TestClient

from ranked_server.app import create_app
from ranked_server.config import Settings
from ranked_server.validation import encode_daily_score

T = int(datetime(2026, 11, 25, 19, 0, tzinfo=timezone.utc).timestamp())  # inside 18:00-22:00


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def client(clock):
    s = Settings(db_path=":memory:", admin_key="k", daily_start="18:00", daily_duration_minutes=240,
                 submit_grace_minutes=180, game_version="", characters=("CHARACTER.IRONCLAD",))
    return TestClient(create_app(s, clock=clock), follow_redirects=False)


def section(page, title):
    start = page.index(f"<h2>{title}</h2>")
    end = page.find("<h2>", start + 1)
    return page[start:end if end != -1 else None]


def test_home_groups_windows():
    c = client(Clock(T))
    page = c.get("/").text
    assert "daily-2026-11-25" in section(page, "Open now")
    assert "daily-2026-11-26" in section(page, "Upcoming")
    assert "daily-2026-11-24" in section(page, "Completed")
    assert "data-countdown" in section(page, "Open now")
    assert "Ironclad" in page


def test_home_shows_leader_and_window_page():
    clock = Clock(T)
    c = client(clock)
    tok = c.post("/api/v1/register", json={"steam_id": "1", "name": "Alice"}).json()["token"]
    auth = {"Authorization": f"Bearer {tok}"}
    start = c.post("/api/v1/runs/start", headers=auth,
                   json={"window_id": "daily-2026-11-25", "game_version": "v", "mod_version": "m"}).json()
    clock.t += 600
    run = {"rng": {"seed": start["seed"]}, "players": [{"character_id": "CHARACTER.IRONCLAD"}], "game_mode": "dread",
           "map_point_history": [[{}] * 12], "start_time": T, "run_time": 500, "win_time": 0, "num_reloads": 0}
    r = c.post(f"/api/v1/runs/{start['run_id']}/finish", headers=auth, json={
        "victory": False, "abandoned": False, "score": encode_daily_score(False, 12, 0, 500),
        "game_version": "v", "mod_version": "m", "run": run})
    assert r.json()["valid"]
    open_now = section(c.get("/").text, "Open now")
    assert "Alice" in open_now and "floor 12" in open_now
    page = c.get("/windows/daily-2026-11-25")
    assert page.status_code == 200 and "Alice" in page.text and "tag open" in page.text


def test_old_links_redirect_and_404():
    c = client(Clock(T))
    r = c.get("/?window_id=daily-2026-11-25")
    assert r.status_code == 301 and r.headers["location"] == "/windows/daily-2026-11-25"
    assert c.get("/windows/nope").status_code == 404


def test_window_in_grace_period_is_not_completed():
    # 22:00 close + 180 min grace: at 23:00 no new runs can start, but results aren't final until 01:00.
    clock = Clock(int(datetime(2026, 11, 25, 23, 0, tzinfo=timezone.utc).timestamp()))
    c = client(clock)
    home = c.get("/").text
    assert "daily-2026-11-25" in section(home, "Open now")
    assert "daily-2026-11-25" not in section(home, "Completed")
    page = c.get("/windows/daily-2026-11-25").text
    assert "tag grace" in page and "grace period" in page and "tag completed" not in page
    clock.t = int(datetime(2026, 11, 26, 1, 0, tzinfo=timezone.utc).timestamp())  # deadline passed
    assert "daily-2026-11-25" in section(c.get("/").text, "Completed")
    assert "tag completed" in c.get("/windows/daily-2026-11-25").text


def test_unsubmitted_runs_stop_counting_as_playing_once_results_are_final():
    clock = Clock(T)
    c = client(clock)
    tok = c.post("/api/v1/register", json={"steam_id": "1", "name": "Alice"}).json()["token"]
    c.post("/api/v1/runs/start", headers={"Authorization": f"Bearer {tok}"},
           json={"window_id": "daily-2026-11-25", "game_version": "v", "mod_version": "m"})
    assert "(+1 playing)" in section(c.get("/").text, "Open now")
    assert "1 in progress" in c.get("/windows/daily-2026-11-25").text
    clock.t = int(datetime(2026, 11, 26, 1, 0, tzinfo=timezone.utc).timestamp())  # past the submit deadline
    assert "playing" not in section(c.get("/").text, "Completed")
    assert "in progress" not in c.get("/windows/daily-2026-11-25").text


def test_home_links_to_mod_download():
    page = client(Clock(T)).get("/").text
    assert "href='https://github.com/ursumajor/sts2-ranked-mode/releases/latest'>Download the mod</a>" in page


def test_completed_shows_ten_with_show_more():
    c = client(Clock(T))
    for day in range(1, 16):  # 15 completed fixed windows earlier in November
        start = int(datetime(2026, 11, day, 1, 0, tzinfo=timezone.utc).timestamp())
        c.post("/api/v1/admin/windows", headers={"X-Admin-Key": "k"},
               json={"id": f"old-{day:02d}", "starts_at": start, "ends_at": start + 3600, "submit_deadline": start + 3600})
    done = section(c.get("/").text, "Completed")
    assert done.count("<tr><td><span class='tag completed'>") == 10
    assert "old-15" in done and "href='/?completed=30'>Show more</a>" in done
    more = section(c.get("/?completed=30").text, "Completed")
    assert "old-01" in more and "id=more-completed" not in more


def test_same_result_and_floor_share_a_rank():
    clock = Clock(T)
    c = client(clock)
    results = {}
    for steam, name, floors, run_time in (("1", "Alice", 12, 500), ("2", "Bob", 12, 900), ("3", "Cara", 15, 999),
                                          ("4", "Dan", 3, 100)):
        tok = c.post("/api/v1/register", json={"steam_id": steam, "name": name}).json()["token"]
        auth = {"Authorization": f"Bearer {tok}"}
        start = c.post("/api/v1/runs/start", headers=auth,
                       json={"window_id": "daily-2026-11-25", "game_version": "v", "mod_version": "m"}).json()
        started = clock.t
        clock.t += 1000
        run = {"rng": {"seed": start["seed"]}, "players": [{"character_id": "CHARACTER.IRONCLAD"}], "game_mode": "dread",
               "map_point_history": [[{}] * floors], "start_time": started, "run_time": run_time, "win_time": 0, "num_reloads": 0}
        r = c.post(f"/api/v1/runs/{start['run_id']}/finish", headers=auth, json={
            "victory": False, "abandoned": False, "score": encode_daily_score(False, floors, 0, run_time),
            "game_version": "v", "mod_version": "m", "run": run}).json()
        results[name] = r["rank"]
    assert results == {"Alice": 1, "Bob": 1, "Cara": 1, "Dan": 4}  # rank at the moment each one submitted
    board = c.get("/api/v1/leaderboard?window_id=daily-2026-11-25").json()["entries"]
    assert [(e["player"], e["rank"]) for e in board] == [("Cara", 1), ("Alice", 2), ("Bob", 2), ("Dan", 4)]
