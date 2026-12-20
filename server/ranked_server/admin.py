"""Browser admin panel at /admin.

Log in with RANKED_ADMIN_KEY, then manage recurring schedules and fixed one-off windows.

- Session: an HMAC-signed, HttpOnly, SameSite=Strict cookie (12 h), keyed on the admin key, so changing the
  key logs everyone out.
- Every form carries a CSRF token derived from the session.
- Failed logins are rate-limited per client IP (Cloudflare's CF-Connecting-IP when present).
- Window times are stored as UTC timestamps. The page's small script shows them in the browser's local time and
  converts the fixed-window inputs from local time. Each recurring schedule has its own IANA time zone
  (defaulting to the browser's), so its windows follow that zone's local time across DST changes.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import time
import uuid
from datetime import date, datetime, timedelta
from collections import defaultdict, deque
from typing import Callable
from urllib.parse import parse_qs, urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from . import windows as win
from .config import DEFAULT_CHARACTERS, Settings
from .db import Database
from .pages import VIEWER_HTML, run_file_response

COOKIE = "ranked_admin"
SESSION_SECONDS = 12 * 3600
MAX_FAILURES = 5
FAILURE_WINDOW_SECONDS = 15 * 60
MAX_FORM_BYTES = 64 * 1024

e = html.escape
json_loads = json.loads


# The time zone dropdown: one zone per standard UTC offset, normally the biggest city on it. Where that city
# doesn't follow the same daylight saving as the region most players live in, the zone people expect wins
# (Chicago/Denver rather than Mexico City/Phoenix, Paris rather than Lagos), so schedules shift with DST.
TIME_ZONES = [
    "Pacific/Pago_Pago", "Pacific/Honolulu", "America/Anchorage", "America/Los_Angeles", "America/Denver",
    "America/Chicago", "America/New_York", "America/Caracas", "America/St_Johns", "America/Sao_Paulo",
    "America/Noronha", "Atlantic/Azores", "Europe/London", "Europe/Paris", "Africa/Cairo", "Europe/Istanbul",
    "Asia/Tehran", "Asia/Dubai", "Asia/Kabul", "Asia/Karachi", "Asia/Kolkata", "Asia/Kathmandu", "Asia/Dhaka",
    "Asia/Yangon", "Asia/Jakarta", "Asia/Shanghai", "Asia/Tokyo", "Australia/Adelaide", "Australia/Sydney",
    "Pacific/Noumea", "Pacific/Auckland", "Pacific/Tongatapu",
]


def _standard_offset(zone: str) -> int:
    """Minutes east of UTC outside daylight saving (the smaller of the January and July offsets)."""
    tz = ZoneInfo(zone)
    return min(int(datetime(2026, m, 1, tzinfo=tz).utcoffset().total_seconds() // 60) for m in (1, 7))


def _zone_label(zone: str) -> str:
    off = _standard_offset(zone)
    city = zone.split("/")[-1].replace("_", " ")
    sign = "+" if off >= 0 else "−"
    return f"UTC{sign}{abs(off) // 60:02d}:{abs(off) % 60:02d} {city}" if zone != "UTC" else "UTC"


ZONE_OPTIONS = [(z, _standard_offset(z), _zone_label(z)) for z in TIME_ZONES]


def _duration(minutes: int) -> str:
    h, m = divmod(minutes, 60)
    return f"{h}h {m:02d}m" if h else f"{m}m"


def _hm(minutes: int) -> str:
    minutes %= 1440
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _pretty_character(model_id: str | None) -> str:
    return model_id.split(".", 1)[-1].title() if model_id else "Random"


def mount_admin(app: FastAPI, db: Database, settings: Settings, clock: Callable[[], int]) -> None:
    failures: dict[str, deque] = defaultdict(deque)
    all_characters = list(dict.fromkeys(list(DEFAULT_CHARACTERS) + list(settings.characters)))

    # ---------- auth helpers ----------

    def sign(purpose: str, value: str) -> str:
        return hmac.new(settings.admin_key.encode(), f"{purpose}:{value}".encode(), hashlib.sha256).hexdigest()

    def session_of(request: Request) -> str | None:
        if not settings.admin_key:
            return None
        raw = request.cookies.get(COOKIE)
        if not raw or "." not in raw:
            return None
        exp, mac = raw.split(".", 1)
        if not exp.isdigit() or int(exp) < clock():
            return None
        return raw if hmac.compare_digest(mac, sign("session", exp)) else None

    def csrf_for(session: str) -> str:
        return sign("csrf", session)

    def client_ip(request: Request) -> str:
        return request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "?")

    def too_many_failures(ip: str) -> bool:
        q = failures[ip]
        cutoff = time.monotonic() - FAILURE_WINDOW_SECONDS
        while q and q[0] < cutoff:
            q.popleft()
        return len(q) >= MAX_FAILURES

    def harden(resp: Response) -> Response:
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "same-origin"
        return resp

    def redirect(msg: str | None = None, err: str | None = None) -> Response:
        q = {k: v for k, v in (("msg", msg), ("err", err)) if v}
        return harden(RedirectResponse("/admin" + ("?" + urlencode(q) if q else ""), status_code=303))

    async def read_form(request: Request) -> dict[str, list[str]]:
        body = await request.body()
        if len(body) > MAX_FORM_BYTES:
            return {}
        return parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True)

    async def authed_form(request: Request) -> tuple[dict[str, list[str]] | None, Response | None]:
        session = session_of(request)
        if not session:
            return None, redirect(err="Please log in.")
        form = await read_form(request)
        token = (form.get("csrf") or [""])[0]
        if not hmac.compare_digest(token, csrf_for(session)):
            return None, redirect(err="That form expired. Please try again.")
        return form, None

    def first(form: dict[str, list[str]], key: str) -> str:
        return (form.get(key) or [""])[0].strip()

    # ---------- form parsing ----------

    def parse_int(form, key: str, lo: int, hi: int, label: str) -> int:
        raw = first(form, key)
        if not raw.lstrip("-").isdigit() or not lo <= int(raw) <= hi:
            raise ValueError(f"{label} must be a whole number from {lo} to {hi}.")
        return int(raw)

    def parse_characters(form) -> str | None:
        chosen = [c for c in form.get("characters", []) if c in all_characters]
        if not chosen:
            raise ValueError("Pick at least one character.")
        return None if set(chosen) == set(settings.characters) else ",".join(chosen)

    def parse_version(form) -> str | None:
        v = first(form, "game_version")
        if len(v) > 64:
            raise ValueError("Game version is too long.")
        return v or None

    def parse_hm(form, key: str, label: str, max_hours: int) -> int:
        """Minutes from a pair of hour/minute number boxes (key_h, key_m)."""
        h, m = first(form, key + "_h") or "0", first(form, key + "_m") or "0"
        if not (h.isdigit() and m.isdigit() and int(h) <= max_hours and int(m) <= 59):
            raise ValueError(f"{label}: hours must be 0–{max_hours} and minutes 0–59.")
        return int(h) * 60 + int(m)

    def parse_time(form, key: str, label: str) -> str:
        """A time of day, HH:MM: from hour/minute boxes, or a plain HH:MM field."""
        if key in form:
            v = first(form, key)
            if not win.TIME_PATTERN.match(v):
                raise ValueError(f"{label} time must be HH:MM.")
            return v
        return _hm(parse_hm(form, key, label + " time", 23))

    def parse_tz(form) -> str:
        tz = first(form, "timezone") or "UTC"
        try:
            if len(tz) > 64 or ".." in tz:
                raise ValueError
            ZoneInfo(tz)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError(f"Unknown time zone '{tz}'.")
        return tz

    def parse_local_moment(form, prefix: str, label: str, tz: str) -> int:
        """A date box plus hour/minute boxes, in time zone tz, as a UTC timestamp."""
        try:
            day = date.fromisoformat(first(form, prefix + "_date"))
        except ValueError:
            raise ValueError(f"{label} date is missing or invalid.")
        hm = parse_time(form, prefix + "_time", label)
        return int(datetime(day.year, day.month, day.day, int(hm[:2]), int(hm[3:]), tzinfo=ZoneInfo(tz)).timestamp())

    def parse_schedule(form, *, new: bool) -> dict:
        out: dict = {}
        if new:
            slug = first(form, "slug").lower()
            if not win.SLUG_PATTERN.match(slug):
                raise ValueError("Name must be 1–32 lowercase letters, digits or dashes (it prefixes window ids).")
            out["slug"] = slug
        out["start_time"] = parse_time(form, "start_time", "Start")
        if "duration_minutes" in form:  # plain minute fields
            out["duration_minutes"] = parse_int(form, "duration_minutes", 1, 24 * 60, "Open for")
            out["submit_grace_minutes"] = parse_int(form, "submit_grace_minutes", 0, 7 * 24 * 60, "Submit grace")
        else:
            out["duration_minutes"] = parse_hm(form, "duration", "Open for", 24)
            if not 1 <= out["duration_minutes"] <= 24 * 60:
                raise ValueError("Open for must be between 1 minute and 24 hours.")
            out["submit_grace_minutes"] = parse_hm(form, "submit_grace", "Submit grace", 7 * 24)
            if out["submit_grace_minutes"] > 7 * 24 * 60:
                raise ValueError("Submit grace can be at most 7 days.")
        tz = parse_tz(form)
        out["timezone"] = None if tz == "UTC" else tz
        days = "".join(sorted({d for d in form.get("weekdays", []) if d in "0123456" and len(d) == 1}))
        if not days:
            raise ValueError("Pick at least one weekday.")
        out["weekdays"] = days
        out["characters"] = parse_characters(form)
        out["game_version"] = parse_version(form)
        out["enabled"] = 1 if first(form, "enabled") else 0
        out["early_view"] = 1 if first(form, "early_view") == "1" else 0
        return out

    # ---------- routes ----------

    @app.get("/admin", response_class=HTMLResponse)
    def admin_page(request: Request, msg: str = "", err: str = ""):
        if not settings.admin_key:
            return harden(HTMLResponse(page("Admin disabled", "<p>Set <code>RANKED_ADMIN_KEY</code> to enable the admin panel.</p>"), 503))
        session = session_of(request)
        if not session:
            return harden(HTMLResponse(login_page(err)))
        return harden(HTMLResponse(dashboard(csrf_for(session), msg, err)))

    @app.post("/admin/login")
    async def admin_login(request: Request):
        if not settings.admin_key:
            return redirect()
        ip = client_ip(request)
        if too_many_failures(ip):
            return redirect(err="Too many failed attempts. Try again in 15 minutes.")
        key = first(await read_form(request), "key")
        if not hmac.compare_digest(key.encode(), settings.admin_key.encode()):
            failures[ip].append(time.monotonic())
            return redirect(err="Wrong admin key.")
        failures.pop(ip, None)
        exp = str(clock() + SESSION_SECONDS)
        resp = redirect()
        resp.set_cookie(
            COOKIE,
            f"{exp}.{sign('session', exp)}",
            max_age=SESSION_SECONDS,
            httponly=True,
            secure=settings.cookie_secure,
            samesite="strict",
            path="/admin",
        )
        return resp

    @app.post("/admin/logout")
    async def admin_logout(request: Request):
        form, bad = await authed_form(request)
        resp = redirect(msg="Logged out.") if form is not None else bad
        resp.delete_cookie(COOKIE, path="/admin")
        return resp

    @app.post("/admin/schedules")
    async def create_schedule(request: Request):
        form, bad = await authed_form(request)
        if bad:
            return bad
        try:
            s = parse_schedule(form, new=True)
        except ValueError as ex:
            return redirect(err=str(ex))
        with db.lock:
            if db.one("SELECT 1 FROM schedules WHERE slug = ?", (s["slug"],)):
                return redirect(err=f"A schedule named '{s['slug']}' already exists.")
            db.execute(
                "INSERT INTO schedules (slug, start_time, timezone, duration_minutes, submit_grace_minutes, weekdays,"
                " characters, game_version, enabled, early_view, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (s["slug"], s["start_time"], s["timezone"], s["duration_minutes"], s["submit_grace_minutes"],
                 s["weekdays"], s["characters"], s["game_version"], s["enabled"], s["early_view"], clock()),
            )
            win.ensure_recurring_windows(db, settings, clock())
        return redirect(msg=f"Schedule '{s['slug']}' created.")

    @app.post("/admin/schedules/{sid}/update")
    async def update_schedule(request: Request, sid: int):
        form, bad = await authed_form(request)
        if bad:
            return bad
        try:
            s = parse_schedule(form, new=False)
        except ValueError as ex:
            return redirect(err=str(ex))
        with db.lock:
            row = db.one("SELECT slug FROM schedules WHERE id = ?", (sid,))
            if row is None:
                return redirect(err="That schedule no longer exists.")
            db.execute(
                "UPDATE schedules SET start_time = ?, timezone = ?, duration_minutes = ?, submit_grace_minutes = ?,"
                " weekdays = ?, characters = ?, game_version = ?, enabled = ?, early_view = ? WHERE id = ?",
                (s["start_time"], s["timezone"], s["duration_minutes"], s["submit_grace_minutes"], s["weekdays"],
                 s["characters"], s["game_version"], s["enabled"], s["early_view"], sid),
            )
            dropped = win.drop_unstarted_windows(db, sid, clock())
            win.ensure_recurring_windows(db, settings, clock())
        note = f" {dropped} upcoming window(s) regenerated." if dropped else ""
        return redirect(msg=f"Schedule '{row['slug']}' saved.{note}")

    @app.post("/admin/schedules/{sid}/delete")
    async def delete_schedule(request: Request, sid: int):
        form, bad = await authed_form(request)
        if bad:
            return bad
        with db.lock:
            row = db.one("SELECT slug FROM schedules WHERE id = ?", (sid,))
            if row is None:
                return redirect(err="That schedule no longer exists.")
            dropped = win.drop_unstarted_windows(db, sid, clock())
            db.execute("DELETE FROM schedules WHERE id = ?", (sid,))
        return redirect(msg=f"Schedule '{row['slug']}' deleted ({dropped} upcoming window(s) removed; past and open ones kept).")

    @app.post("/admin/windows/{wid}/early-viewing")
    async def set_early_viewing(request: Request, wid: str):
        form, bad = await authed_form(request)
        if bad:
            return bad
        on = first(form, "on") == "1"
        if db.execute("UPDATE windows SET early_view = ? WHERE id = ?", (1 if on else 0, wid)).rowcount == 0:
            return redirect(err="That window no longer exists.")
        return redirect(msg=f"{wid}: finished runs are now viewable before results are final." if on
                        else f"{wid}: runs are now hidden until the submit deadline.")

    @app.post("/admin/windows")
    async def create_fixed_window(request: Request):
        form, bad = await authed_form(request)
        if bad:
            return bad
        try:
            if "start_date" in form:  # the admin page's date + time boxes + time zone
                tz = parse_tz(form)
                starts_at = parse_local_moment(form, "start", "Start", tz)
                ends_at = parse_local_moment(form, "end", "End", tz)
            else:  # raw timestamps
                starts_at = parse_int(form, "starts_at", 0, 2**40, "Start")
                ends_at = parse_int(form, "ends_at", 0, 2**40, "End")
            if ends_at <= starts_at:
                raise ValueError("The end must be after the start.")
            if ends_at <= clock():
                raise ValueError("That window would already be over.")
            grace = parse_int(form, "submit_grace_minutes", 0, 7 * 24 * 60, "Submit grace")
            wid = first(form, "id")
            if wid and not win.WINDOW_ID_PATTERN.match(wid):
                raise ValueError("Window id may only use letters, digits, '-' and '_' (max 64).")
            character = first(form, "character")
            if character and character not in all_characters:
                raise ValueError("Unknown character.")
            seed = first(form, "seed").upper()
            if seed and not win.SEED_PATTERN.match(seed):
                raise ValueError("Seed must be 4–32 characters from 0-9 and A-Z, without O or I.")
            version = parse_version(form)
            early_view = first(form, "early_view") == "1"
        except ValueError as ex:
            return redirect(err=str(ex))
        wid = wid or f"fixed-{uuid.uuid4().hex[:8]}"
        with db.lock:
            win.ensure_recurring_windows(db, settings, clock())
            if db.one("SELECT 1 FROM windows WHERE id = ?", (wid,)):
                return redirect(err=f"A window called '{wid}' already exists.")
            clash = win.overlapping(db, starts_at, ends_at)
            if clash:
                return redirect(err=f"Overlaps window '{clash[0]['id']}'. Delete it first or pick another time.")
            win.create_window(
                db,
                settings,
                window_id=wid,
                kind=win.KIND_FIXED,
                starts_at=starts_at,
                ends_at=ends_at,
                game_version=version,
                seed=seed or None,
                character=character or None,
                submit_grace_minutes=grace,
                early_view=early_view,
            )
        return redirect(msg=f"Window '{wid}' created.")

    @app.post("/admin/windows/{wid}/delete")
    async def delete_window(request: Request, wid: str):
        form, bad = await authed_form(request)
        if bad:
            return bad
        with db.lock:
            if db.one("SELECT 1 FROM runs WHERE window_id = ?", (wid,)):
                return redirect(err=f"'{wid}' already has runs, so it can't be deleted.")
            row = db.one("SELECT schedule_id, starts_at FROM windows WHERE id = ?", (wid,))
            if row is None:
                return redirect(err="That window no longer exists.")
            db.execute("DELETE FROM windows WHERE id = ?", (wid,))
        note = ""
        if row["schedule_id"] is not None:
            note = " Its schedule will recreate it on the next status check unless you disable or edit the schedule."
        return redirect(msg=f"Window '{wid}' deleted.{note}")

    @app.get("/admin/runs/{run_id}.run")
    def admin_run_file(request: Request, run_id: str):
        if not session_of(request):
            return redirect(err="Please log in.")
        row = db.one(
            "SELECT r.run_file, r.window_id, p.name FROM runs r JOIN players p ON p.id = r.player_id WHERE r.id = ?",
            (run_id,),
        )
        if row is None or row["run_file"] is None:
            return redirect(err="That run has no .run file.")
        return harden(run_file_response(row["run_file"], row["window_id"], row["name"]))

    @app.get("/admin/runs/{run_id}/viewer.json")
    def admin_viewer_json(request: Request, run_id: str):
        if not session_of(request):
            return redirect(err="Please log in.")
        data = app.state.viewer_data(run_id, public=False)
        if data is None:
            return harden(Response("no run data", status_code=404))
        return harden(JSONResponse(data))

    @app.get("/admin/runs/{run_id}/view", response_class=HTMLResponse)
    def admin_viewer_page(request: Request, run_id: str):
        if not session_of(request):
            return redirect(err="Please log in.")
        return harden(HTMLResponse(VIEWER_HTML))

    @app.get("/admin/windows/{wid}", response_class=HTMLResponse)
    def admin_window_runs(request: Request, wid: str):
        session = session_of(request)
        if not session:
            return redirect(err="Please log in.")
        w = db.one("SELECT * FROM windows WHERE id = ?", (wid,))
        if w is None:
            return redirect(err="That window no longer exists.")
        runs = db.all(
            "SELECT r.*, r.run_file IS NOT NULL AS has_file, p.name, p.steam_id FROM runs r"
            " JOIN players p ON p.id = r.player_id WHERE r.window_id = ?"
            " ORDER BY r.status = 'finished' DESC, r.valid DESC, r.score DESC, r.started_at",
            (wid,),
        )
        rows = ""
        for r in runs:
            if r["status"] != "finished":
                result = "<span class=muted>in progress</span>"
            else:
                result = "Victory" if r["victory"] else ("Abandoned" if r["abandoned"] else "Defeat")
            flags = ", ".join(json_loads(r["flags"])) if r["flags"] else ""
            valid = "" if r["status"] != "finished" else ("<span class='tag open'>valid</span>" if r["valid"]
                                                          else f"<span class=err>flagged</span> <small>{e(flags)}</small>")
            dl = (f"<a href='/admin/runs/{e(r['id'])}/view'>View</a>" if r["status"] == "finished" else "") + (
                f" · <a href='/admin/runs/{e(r['id'])}.run'>.run</a>" if r["has_file"] else "")
            raw = f"<small><code>{e(r['id'][:8])}</code></small>"
            rows += (
                f"<tr><td>{e(r['name'])}<br><small class=muted>{e(r['steam_id'])}</small></td><td>{result}</td>"
                f"<td class=n>{r['floors'] if r['floors'] is not None else '-'}</td><td><time data-ts={r['started_at']}></time></td>"
                f"<td>{valid}</td><td>{e(r['mod_version'] or '')}</td><td>{dl}</td><td>{raw}</td></tr>"
            )
        if not rows:
            rows = "<tr><td colspan=8 class=empty>No runs yet.</td></tr>"
        body = f"""
<header><h1>{e(wid)}</h1><nav><a href="/admin">← Admin</a><a href="/windows/{e(wid)}">Public page</a></nav></header>
<p class=muted>{e(_pretty_character(w['character']))} · <time data-ts={w['starts_at']}></time> → <time data-ts={w['ends_at']}></time>
 · seed <code>{e(w['seed'])}</code></p>
<table><thead><tr><th>Player</th><th>Result</th><th class=n>Floors</th><th>Started</th><th>Check</th><th>Mod</th>
<th>File</th><th>Run id</th></tr></thead><tbody>{rows}</tbody></table>"""
        return harden(HTMLResponse(page(f"{wid} · Ranked admin", body)))

    # ---------- rendering ----------

    def login_page(err: str) -> str:
        body = f"""
<form method=post action=/admin/login class=card style="max-width:380px">
  <h1>Ranked admin</h1>
  {f'<p class=err>{e(err)}</p>' if err else ''}
  <label>Admin key<input type=password name=key autocomplete=current-password required autofocus></label>
  <button>Log in</button>
</form>"""
        return page("Ranked admin · login", body)

    def character_checkboxes(selected: set[str]) -> str:
        return "".join(
            f"<label class=chk><input type=checkbox name=characters value='{e(c)}'{' checked' if c in selected else ''}>"
            f"{e(_pretty_character(c))}</label>"
            for c in all_characters
        )

    def weekday_checkboxes(selected: str) -> str:
        return "".join(
            f"<label class=chk><input type=checkbox name=weekdays value={i}{' checked' if str(i) in selected else ''}>{d}</label>"
            for i, d in enumerate(win.WEEKDAY_NAMES)
        )

    def schedule_fields(s: dict | None) -> str:
        s = s or {}
        pool = set(s["characters"].split(",")) if s.get("characters") else set(settings.characters)
        start = s.get("start_time", "18:00")
        return f"""
  <div class=grid>
    <div class=field><span>Starts</span>{clock_input("start_time", int(start[:2]) * 60 + int(start[3:]))}</div>
    <div class=field><span>Open for</span>{duration_input("duration", s.get("duration_minutes", 240), 24)}
      <small>how long players can <b>start</b> a run</small></div>
    <div class=field><span>Submit grace</span>{duration_input("submit_grace", s.get("submit_grace_minutes", settings.submit_grace_minutes), 168)}
      <small>extra time to finish after it closes</small></div>
    <label>Time zone{tz_picker(s.get("timezone") or "UTC" if s else None)}</label>
    <label>Game version<input name=game_version placeholder="any" value="{e(s.get('game_version') or '')}">
      <small>e.g. v0.113.1, blank = any</small></label>
    <label>Runs viewable{visibility_select(bool(s.get('early_view')))}
      <small>for the windows this schedule creates</small></label>
  </div>
  <fieldset><legend>Days</legend>{weekday_checkboxes(s.get('weekdays', '0123456'))}</fieldset>
  <fieldset><legend>Character pool (one is picked per window)</legend>{character_checkboxes(pool)}</fieldset>
  <label class=chk><input type=checkbox name=enabled value=1{' checked' if s.get('enabled', 1) else ''}>Enabled</label>"""

    def tz_picker(selected: str | None) -> str:
        """Time zone dropdown; selected=None picks the browser's zone (matched by offset in the page script)."""
        opts = [(z, off, label) for z, off, label in ZONE_OPTIONS]
        if selected and selected not in TIME_ZONES:  # saved with a zone that isn't in the short list
            opts.insert(0, (selected, _standard_offset(selected), _zone_label(selected) + f" ({selected})"))
        html_opts = "".join(
            f"<option value='{e(z)}' data-std={off}{' selected' if z == selected else ''}>{e(label)}</option>"
            for z, off, label in opts
        )
        return f"<select name=timezone{' data-browser-tz' if selected is None else ''}>{html_opts}</select>"

    def visibility_select(early: bool) -> str:
        return (f"<select name=early_view><option value=0{'' if early else ' selected'}>After deadline</option>"
                f"<option value=1{' selected' if early else ''}>Early (as soon as each run finishes)</option></select>")

    def clock_input(name: str, minutes: int) -> str:
        """A time of day as hour and minute number boxes (they stop at 23 / 59 instead of wrapping)."""
        return (f"<span class=hm><input type=number name={name}_h min=0 max=23 required value={minutes // 60:02d} aria-label=Hour>"
                f"<b>:</b><input type=number name={name}_m min=0 max=59 required value={minutes % 60:02d} aria-label=Minute></span>")

    def duration_input(name: str, minutes: int, max_hours: int) -> str:
        return (f"<span class=hm><input type=number name={name}_h min=0 max={max_hours} required value={minutes // 60} aria-label=Hours>"
                f"<i>h</i><input type=number name={name}_m min=0 max=59 required value={minutes % 60} aria-label=Minutes><i>m</i></span>")

    def next_start(s: dict) -> int:
        """The schedule's next start at or after now (ignoring weekdays and enabled), for display."""
        now = clock()
        today = datetime.fromtimestamp(now, tz=win.schedule_zone(s)).date()
        return next(t for t in (win.schedule_start(s, today + timedelta(days=d)) for d in range(8)) if t >= now)

    def dashboard(csrf: str, msg: str, err: str) -> str:
        now = clock()
        win.ensure_recurring_windows(db, settings, now)
        hidden = f"<input type=hidden name=csrf value='{csrf}'>"

        schedules = [dict(r) for r in db.all("SELECT * FROM schedules ORDER BY start_time, slug")]
        sched_rows = ""
        for s in schedules:
            days = "Every day" if s["weekdays"] == "0123456" else ", ".join(win.WEEKDAY_NAMES[int(d)] for d in s["weekdays"])
            pool = "All" if not s["characters"] else ", ".join(_pretty_character(c) for c in s["characters"].split(","))
            sched_rows += f"""
<tr class="{'' if s['enabled'] else 'muted'}">
  <td><b>{e(s['slug'])}</b>{'' if s['enabled'] else ' <span class=tag>disabled</span>'}</td>
  <td>{e(s['start_time'])}<br><small class=muted>next: <time data-ts={next_start(s)}></time></small></td>
  <td>{_duration(s['duration_minutes'])}</td><td>{_duration(s['submit_grace_minutes'])}</td>
  <td>{days}</td><td>{e(pool)}</td><td>{e(s['game_version'] or 'any')}</td>
  <td><div class=actions>
    <button type=button class=secondary data-edit="sched-{s['id']}" aria-expanded=false>Edit</button>
    <form method=post action="/admin/schedules/{s['id']}/delete" onsubmit="return confirm('Delete schedule {e(s['slug'])}? Upcoming windows without runs are removed.')">{hidden}<button class=danger>Delete</button></form>
  </div></td>
</tr>
<tr id="sched-{s['id']}" class=edit-row hidden><td colspan=8>
  <form method=post action="/admin/schedules/{s['id']}/update" class=card>{hidden}{schedule_fields(s)}
    <button>Save</button>
    <small>Saving regenerates this schedule's upcoming windows that have no runs (new seed and character).</small>
  </form>
</td></tr>"""
        if not sched_rows:
            sched_rows = "<tr><td colspan=8 class=empty>No recurring schedules. Add one below.</td></tr>"

        rows = db.all(
            "SELECT w.*, s.slug AS schedule_slug,"
            " (SELECT COUNT(*) FROM runs r WHERE r.window_id = w.id) AS runs,"
            " (SELECT COUNT(*) FROM runs r WHERE r.window_id = w.id AND r.status = 'finished') AS finished"
            " FROM windows w LEFT JOIN schedules s ON s.id = w.schedule_id"
            " WHERE w.ends_at > ? ORDER BY w.starts_at LIMIT 100",
            (now - 7 * 24 * 3600,),
        )
        win_rows = ""
        for w in rows:
            state = ("upcoming" if now < w["starts_at"] else "open" if now < w["ends_at"]
                     else "grace" if now < w["submit_deadline"] else "closed")
            state_label = "grace period" if state == "grace" else state
            source = f"recurring · {e(w['schedule_slug'])}" if w["kind"] == win.KIND_RECURRING and w["schedule_slug"] else (
                "recurring" if w["kind"] == win.KIND_RECURRING else "fixed")
            delete = (
                f"<form method=post action='/admin/windows/{e(w['id'])}/delete' onsubmit=\"return confirm('Delete window {e(w['id'])}?')\">"
                f"{hidden}<button class=danger>Delete</button></form>"
                if w["runs"] == 0 else ""
            )
            if state == "closed":
                visibility = "<span class=muted>public</span>"
            else:
                visibility = (
                    f"<form method=post action='/admin/windows/{e(w['id'])}/early-viewing'>{hidden}"
                    f"<input type=hidden name=on value={0 if w['early_view'] else 1}>"
                    f"<button class=\"toggle{' on' if w['early_view'] else ''}\" title='{'Viewable now; click to hide until results are final' if w['early_view'] else 'Hidden until results are final; click to show finished runs now'}'>"
                    f"{'Early' if w['early_view'] else 'After deadline'}</button></form>"
                )
            win_rows += f"""
<tr>
  <td><a href="/admin/windows/{e(w['id'])}">{e(w['id'])}</a></td><td><span class="tag {state}">{state_label}</span></td><td>{source}</td>
  <td><time data-ts={w['starts_at']}></time></td><td><time data-ts={w['ends_at']}></time></td>
  <td>{e(_pretty_character(w['character']))}</td><td>{e(w['game_version'] or 'any')}</td>
  <td class=n>{w['finished']}/{w['runs']}</td>
  <td><details><summary>show</summary><code>{e(w['seed'])}</code></details></td>
  <td>{visibility}</td>
  <td><div class=actions>{delete}</div></td>
</tr>"""
        if not win_rows:
            win_rows = "<tr><td colspan=11 class=empty>No windows.</td></tr>"

        char_options = "<option value=''>Random</option>" + "".join(
            f"<option value='{e(c)}'>{e(_pretty_character(c))}</option>" for c in all_characters
        )
        body = f"""
<header><h1>Ranked admin</h1>
  <nav><a href="/">Leaderboard</a>
  <form method=post action=/admin/logout>{hidden}<button class=link>Log out</button></form></nav></header>
{f'<p class=ok>{e(msg)}</p>' if msg else ''}{f'<p class=err>{e(err)}</p>' if err else ''}
<p class=muted>Your time zone: <span class=tz></span>. All times are in your local time.</p>

<h2>Recurring schedules</h2>
<table><thead><tr><th>Name</th><th>Starts</th><th>Open for</th><th>Submit grace</th><th>Days</th><th>Characters</th><th>Version</th><th></th></tr></thead>
<tbody>{sched_rows}</tbody></table>
<details class=add><summary>Add recurring schedule</summary>
  <form method=post action=/admin/schedules class=card>{hidden}
    <label>Name<input name=slug required pattern="[a-z0-9][a-z0-9-]{{0,31}}" placeholder="e.g. weekend">
      <small>lowercase; window ids become name-YYYY-MM-DD</small></label>
    {schedule_fields(None)}
    <button>Create schedule</button>
  </form>
</details>

<h2>Add fixed window</h2>
<form method=post action=/admin/windows class=card>{hidden}
  <div class=grid>
    <div class="field wide"><span>Starts</span><span class=dt><input type=date name=start_date required aria-label="Start date">{clock_input("start_time", 18 * 60)}</span></div>
    <div class="field wide"><span>Ends</span><span class=dt><input type=date name=end_date required aria-label="End date">{clock_input("end_time", 22 * 60)}</span></div>
    <label>Time zone{tz_picker(None)}</label>
    <label>Character<select name=character>{char_options}</select></label>
    <label>Submit grace (minutes)<input type=number name=submit_grace_minutes min=0 max=10080 value="{settings.submit_grace_minutes}" required></label>
    <label>Game version<input name=game_version placeholder="any" value="{e(settings.game_version)}"></label>
    <label>Window id<input name=id placeholder="auto" pattern="[A-Za-z0-9_-]{{1,64}}"></label>
    <label>Seed<input name=seed placeholder="random" pattern="[0-9A-HJ-NP-Za-hj-np-z]{{4,32}}"></label>
    <label>Runs viewable{visibility_select(False)}</label>
  </div>
  <button>Create window</button>
</form>

<h2>Windows</h2>
<p class=muted>Open, upcoming, and the last 7 days. Recurring windows are created up to a day ahead. Windows with runs can't be deleted.
<br><b>Runs viewable</b>: "After deadline" hides runs until results are final; "Early" shows finished runs on the leaderboard
right away (spoilers for players who haven't started). The seed and .run downloads always wait for the deadline.</p>
<table><thead><tr><th>Id</th><th>State</th><th>Source</th><th>Starts</th><th>Ends</th><th>Character</th><th>Version</th>
<th class=n>Done/runs</th><th>Seed</th><th>Runs viewable</th><th></th></tr></thead><tbody>{win_rows}</tbody></table>
"""
        return page("Ranked admin", body)

    def page(title: str, body: str) -> str:
        return f"""<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><meta name=robots content=noindex><title>{e(title)}</title>
<style>{ADMIN_CSS}</style></head><body>{body}<script>{ADMIN_JS}</script></body></html>"""


ADMIN_CSS = """
:root{color-scheme:light dark;--fg:#1d1b18;--bg:#f7f4ee;--card:#fffdf9;--muted:#6b645a;--line:#ddd5c8;--accent:#9c3d1f;--ok:#2f6b3a;--err:#a32020}
@media(prefers-color-scheme:dark){:root{--fg:#ece6dc;--bg:#191714;--card:#221f1b;--muted:#a39a8c;--line:#3a342c;--accent:#e0875e;--ok:#7fc28c;--err:#ff8a80}}
*{box-sizing:border-box} body{font:15px/1.5 system-ui,sans-serif;color:var(--fg);background:var(--bg);max-width:1180px;margin:2rem auto;padding:0 1rem}
header{display:flex;justify-content:space-between;align-items:center} nav{display:flex;gap:1rem;align-items:center}
h1{font-size:1.5rem;margin:.2rem 0} h2{font-size:1.15rem;margin:2rem 0 .5rem}
a{color:var(--accent)} code{font-size:.9em}
table{width:100%;border-collapse:collapse} th,td{padding:.4rem .5rem;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
th{font-size:.75rem;text-transform:uppercase;letter-spacing:.04em;color:var(--muted)} .n{text-align:right;font-variant-numeric:tabular-nums}
.empty,.muted{color:var(--muted)} tr.muted td{opacity:.6}
.card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:1rem;margin:.6rem 0;display:flex;flex-direction:column;gap:.7rem}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:.7rem}
label{display:flex;flex-direction:column;gap:.2rem;font-size:.85rem;color:var(--muted)} label small{font-size:.75rem}
label.chk{flex-direction:row;align-items:center;gap:.35rem;color:var(--fg);display:inline-flex;margin-right:.9rem}
input,select{font:inherit;color:var(--fg);background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:.35rem .5rem}
input[type=checkbox]{padding:0} fieldset{border:1px solid var(--line);border-radius:6px;padding:.5rem .7rem} legend{font-size:.8rem;color:var(--muted)}
button{font:inherit;cursor:pointer;background:var(--accent);color:#fff;border:0;border-radius:6px;padding:.4rem .9rem;align-self:flex-start}
button.danger{background:transparent;color:var(--err);border:1px solid var(--err);padding:.2rem .6rem}
button.link{background:none;color:var(--accent);padding:0;text-decoration:underline}
.actions{display:flex;gap:.5rem;align-items:flex-start;justify-content:flex-end}
button.toggle{background:transparent;color:var(--muted);border:1px solid var(--line);padding:.1rem .55rem;font-size:.8rem;white-space:nowrap}
button.toggle.on{color:var(--ok);border-color:var(--ok)}
button.secondary{background:transparent;color:var(--accent);border:1px solid var(--accent);padding:.2rem .6rem}
tr.edit-row>td{padding:0 0 .8rem;border-bottom:1px solid var(--line)} tr.edit-row .card{margin:0}
.field{display:flex;flex-direction:column;gap:.2rem;font-size:.85rem;color:var(--muted)} .field small{font-size:.75rem}
.hm{display:flex;align-items:center;gap:.3rem;color:var(--fg)} .hm input{width:4.2em;text-align:right} .hm i{font-style:normal;color:var(--muted)}
.field.wide{grid-column:span 2} @media(max-width:560px){.field.wide{grid-column:auto}}
.dt{display:flex;gap:.5rem;flex-wrap:wrap;align-items:center} .dt input[type=date]{flex:1;min-width:9em}
details summary{cursor:pointer;color:var(--accent)} details.add{margin-top:.6rem}
.tag{font-size:.75rem;border:1px solid var(--line);border-radius:999px;padding:0 .45rem}
.tag.open{color:var(--ok);border-color:var(--ok)} .tag.upcoming{color:var(--accent);border-color:var(--accent)}
.tag.grace{color:var(--ok);border-color:var(--ok);border-style:dashed}
.ok{color:var(--ok)} .err{color:var(--err)}
"""

ADMIN_JS = """
const fmt = {weekday:'short', month:'short', day:'numeric', hour:'2-digit', minute:'2-digit'};
document.querySelectorAll('time[data-ts]').forEach(el => {
  const d = new Date(el.dataset.ts * 1000); el.textContent = d.toLocaleString([], fmt); el.title = d.toISOString();
});
document.querySelectorAll('.tz').forEach(el => el.textContent = Intl.DateTimeFormat().resolvedOptions().timeZone);
const browserTz = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
// Edit opens the schedule's form in a full-width row under it.
document.querySelectorAll('button[data-edit]').forEach(btn => btn.addEventListener('click', () => {
  const row = document.getElementById(btn.dataset.edit);
  row.hidden = !row.hidden;
  btn.setAttribute('aria-expanded', String(!row.hidden));
  btn.textContent = row.hidden ? 'Edit' : 'Close';
}));
// New schedules and windows default to the browser's time zone, or the listed zone on the same offset.
const year = new Date().getFullYear();
const browserStd = -Math.max(new Date(year, 0, 1).getTimezoneOffset(), new Date(year, 6, 1).getTimezoneOffset());
document.querySelectorAll('select[data-browser-tz]').forEach(sel => {
  const opts = [...sel.options];
  const match = opts.find(o => o.value === browserTz) || opts.find(o => +o.dataset.std === browserStd);
  if (match) sel.value = match.value;
  else { sel.add(new Option(browserTz, browserTz), 0); sel.value = browserTz; }
});
"""
