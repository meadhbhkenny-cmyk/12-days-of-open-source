"""12 Days of Open Source: a small server for hosting the game on Aiven Runtime.

It serves the game page and gives it three things a static page cannot have:
  - the time from the server, so "on its day" cannot be changed on the player's device
  - saved progress per lead, so a player can come back on any device
  - a record of every event in the game, for reporting

Storage is Aiven for PostgreSQL when DATABASE_URL is set, otherwise a local SQLite file
(fine for trying it out, but it is lost when the container restarts).

Environment:
  PORT          port to listen on (default 8080)
  DATABASE_URL  PostgreSQL service URI, e.g. postgres://user:pass@host:port/defaultdb?sslmode=require
  ADMIN_KEY     secret for the export and summary endpoints; they are off when it is not set
  FAKE_NOW      optional ISO time for testing, e.g. 2026-12-09T10:00:00Z
"""
import csv, io, json, os, re, sqlite3, threading, time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
LID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_BODY = 16 * 1024
INJECT = "<script>window.TWELVE_DAYS={api:'/api'}</script>\n"
# Link previews in Slack, Teams, LinkedIn and X. Their crawlers need absolute URLs.
PUBLIC_URL = "https://12-days-of-open-source.aiven.io"
PREVIEW_DESCRIPTION = ("Visit one house each weekday from December 8 to 23 and answer its question about open source. "
                       "Light houses to fill three stockings with Aiven credits and a gift card.")
PREVIEW = """<meta name="description" content="{d}">
<meta property="og:type" content="website">
<meta property="og:site_name" content="Aiven">
<meta property="og:title" content="12 Days of Open Source">
<meta property="og:description" content="{d}">
<meta property="og:url" content="{u}/">
<meta property="og:image" content="{u}/og.png">
<meta property="og:image:type" content="image/png">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="630">
<meta property="og:image:alt" content="The 12 Days of Open Source title screen over a pixel-art winter street at night, with three stockings to fill">
<meta name="twitter:card" content="summary_large_image">
""".format(d=PREVIEW_DESCRIPTION, u=PUBLIC_URL)
# Must match the door dates in index.html. A house counts as lit "on its day" for 36 hours from 00:00 GMT.
DOOR_DAYS = ["2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11", "2026-12-14", "2026-12-15",
             "2026-12-16", "2026-12-17", "2026-12-18", "2026-12-21", "2026-12-22", "2026-12-23"]
DOOR_OPEN_MS = [int(datetime.fromisoformat(d + "T00:00:00+00:00").timestamp() * 1000) for d in DOOR_DAYS]
ON_DAY_MS = 36 * 3600 * 1000
# Saved for the reports, never sent back to the browser: anyone with a lead id can load its progress.
PRIVATE = ("email", "name")
# Must match the addLog() types in index.html.
EVENT_TYPES = {"page_view", "date_changed", "identity_confirmed", "identity_rejected", "identity_restored", "gate_passed",
               "story_started", "door_open", "choice_made", "door_lit", "story_read", "present_opened", "code_copied",
               "reward_unlocked", "reward_claimed", "reward_donated", "demo_requested", "referral_sent", "journey_complete"}


def now_ms():
    fake = os.environ.get("FAKE_NOW")
    if fake:
        return int(datetime.fromisoformat(fake.replace("Z", "+00:00")).timestamp() * 1000)
    return int(time.time() * 1000)


def obj(v):
    """Saved progress is whatever JSON the client sent, so any field can have any type."""
    return v if isinstance(v, dict) else {}


def door(k):
    """The door index for a progress key such as "3", or None."""
    k = str(k)
    return int(k) if k.isdecimal() and k == str(int(k)) and int(k) < 12 else None


def cell(v):
    """Spreadsheets run text starting with = + - @ as a formula, so player-written CSV values get a leading '."""
    return "'" + v if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


def is_num(v, lo, hi):
    return type(v) in (int, float) and lo <= v <= hi


def doors_of(v, ok=lambda x: x is True):
    return {k: x for k, x in obj(v).items() if door(k) is not None and ok(x)}


# Must match the fields and types of the KEEP list in index.html.
PROGRESS_FIELDS = {
    "started": lambda v: v is True or v is False,
    "known": lambda v: v is True or v is False,
    "wcPulled": lambda v: v is True or v is False,
    "crown": lambda v: v is True or v is False,
    "bookmarkShown": lambda v: v is True or v is False,
    "email": lambda v: isinstance(v, str) and len(v) <= 254 and (v == "" or re.match(r"^[^@\s]+@[^@\s]+$", v)),
    "name": lambda v: isinstance(v, str) and len(v) <= 40,
    "gift": lambda v: v in ("", "claimed", "donated"),
    "wcx": lambda v: is_num(v, -1e6, 1e6),
    "lastLit": lambda v: type(v) is int and door(v) is not None,
}


def valid_progress(p):
    """Keep only the fields the game saves, each with the type and size the game uses."""
    out = {k: v for k, v in p.items() if k in PROGRESS_FIELDS and PROGRESS_FIELDS[k](v)}
    for k in ("opened", "visited", "ontime", "crackers"):
        if k in p:
            out[k] = doors_of(p[k])
    if "g" in p:
        g = obj(p["g"])
        lean = obj(g.get("lean"))
        out["g"] = {"c": doors_of(g.get("c"), lambda x: type(x) is int and 0 <= x < 10),
                    "lean": {k: lean[k] if is_num(lean.get(k), 0, 1000) and type(lean[k]) is int else 0 for k in "osf"},
                    "finalSeen": g.get("finalSeen") is True}
    return out


def checked_progress(new, old):
    """Drop houses the player could not have lit by the server's clock. Houses already saved are kept."""
    now = now_ms()
    rules = {"opened": lambda o: now >= o, "ontime": lambda o: o <= now < o + ON_DAY_MS}
    for field, allowed in rules.items():
        saved = obj(old.get(field))
        new[field] = {k: v for k, v in obj(new.get(field)).items()
                      if k in saved or (door(k) is not None and allowed(DOOR_OPEN_MS[door(k)]))}
    for k in PRIVATE:
        if not new.get(k) and old.get(k):
            new[k] = old[k]
    return new


class Store:
    """Two tables: progress (one row per lead) and events (one row per thing that happened)."""

    def __init__(self):
        self.url = os.environ.get("DATABASE_URL", "")
        self.lock = threading.Lock()
        if self.url:
            import psycopg  # only needed with PostgreSQL
            self.pg = psycopg.connect(self.url, autocommit=True)
            self.ph = "%s"
        else:
            self.pg = None
            self.db = sqlite3.connect(os.path.join(os.environ.get("DATA_DIR", "/tmp"), "12days.db"), check_same_thread=False)
            self.ph = "?"
        self.run("CREATE TABLE IF NOT EXISTS progress (lid TEXT PRIMARY KEY, data TEXT NOT NULL, updated_ms BIGINT NOT NULL)")
        self.run("CREATE TABLE IF NOT EXISTS events (lid TEXT, type TEXT NOT NULL, detail TEXT, day TEXT, ts_ms BIGINT NOT NULL)")

    def run(self, sql, args=(), fetch=False):
        sql = sql.replace("?", self.ph)
        with self.lock:
            if self.pg:
                with self.pg.cursor() as cur:
                    cur.execute(sql, args)
                    return cur.fetchall() if fetch else None
            cur = self.db.execute(sql, args)
            rows = cur.fetchall() if fetch else None
            self.db.commit()
            return rows

    def get_progress(self, lid):
        rows = self.run("SELECT data FROM progress WHERE lid = ?", (lid,), fetch=True)
        return rows[0][0] if rows else "{}"

    def put_progress(self, lid, data):
        self.run("DELETE FROM progress WHERE lid = ?", (lid,))
        self.run("INSERT INTO progress (lid, data, updated_ms) VALUES (?, ?, ?)", (lid, data, now_ms()))

    def add_event(self, lid, typ, detail, day):
        self.run("INSERT INTO events (lid, type, detail, day, ts_ms) VALUES (?, ?, ?, ?, ?)", (lid, typ, detail, day, now_ms()))

    def events(self):
        return self.run("SELECT ts_ms, lid, type, detail, day FROM events ORDER BY ts_ms", fetch=True)

    def leads(self):
        """One row per player, built from saved progress plus their events."""
        ev = {}
        for ts, lid, typ, detail, day in self.events():
            e = ev.setdefault(lid, {"last": 0, "content": 0, "codes": 0, "claimed": 0, "demo": ""})
            e["last"] = max(e["last"], ts)
            if typ == "story_read": e["content"] += 1
            elif typ == "code_copied": e["codes"] += 1
            elif typ == "reward_claimed": e["claimed"] += 1
            elif typ == "demo_requested": e["demo"] = detail
        out = []
        for lid, data, updated in self.run("SELECT lid, data, updated_ms FROM progress ORDER BY updated_ms DESC", fetch=True):
            try:
                p = obj(json.loads(data))
            except Exception:
                p = {}
            lit, on_day = (sum(door(k) is not None for k in obj(p.get(f))) for f in ("opened", "ontime"))
            lean = {k: v for k, v in obj(obj(p.get("g")).get("lean")).items() if type(v) in (int, float)}
            top = max(lean.values()) if lean else 0
            best = [k for k, v in lean.items() if v == top] if top else []
            persona = {"o": "open", "s": "steady", "f": "fast"}.get(best[0], "") if len(best) == 1 else ("mixed" if lit else "")
            e = ev.get(lid, {"last": updated, "content": 0, "codes": 0, "claimed": 0, "demo": ""})
            out.append({"lead_id": lid, "name": p.get("name", ""), "email": p.get("email", ""), "houses_lit": lit, "lit_on_their_day": on_day,
                        "stocking_1": lit >= 3, "stocking_2": on_day >= 8, "stocking_3": on_day >= 12,
                        "content_opened": e["content"], "codes_copied": e["codes"], "gift_card": str(p.get("gift") or "earned") if on_day >= 12 else "",
                        "persona": persona, "demo_requested": "yes" if e["demo"] else "", "demo_detail": e["demo"],
                        "segment": "Finisher" if lit >= 8 else ("Player" if lit >= 1 else "Visited only"),
                        "last_active_utc": datetime.fromtimestamp(max(e["last"], updated) / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M")})
        return out

    def per_night(self):
        lit, on_day, content = [0] * 12, [0] * 12, [0] * 12
        for (data,) in self.run("SELECT data FROM progress", fetch=True):
            try:
                p = obj(json.loads(data))
            except Exception:
                continue
            for k in obj(p.get("opened")):
                if door(k) is not None: lit[door(k)] += 1
            for k in obj(p.get("ontime")):
                if door(k) is not None: on_day[door(k)] += 1
        for ts, lid, typ, detail, day in self.events():
            m = re.match(r"door (\d+)", detail or "")
            if typ == "story_read" and m and 1 <= int(m.group(1)) <= 12:
                content[int(m.group(1)) - 1] += 1
        return lit, on_day, content

    def summary(self):
        by_type = self.run("SELECT type, COUNT(*), COUNT(DISTINCT lid) FROM events GROUP BY type ORDER BY 2 DESC", fetch=True)
        players = self.run("SELECT COUNT(*) FROM progress", fetch=True)[0][0]
        return {"players_with_saved_progress": players, "events": [{"type": t, "count": c, "leads": l} for t, c, l in by_type]}


STORE = Store()

HOUSES = ["The Founder's Study", "The Counting House", "The Signal Box", "The Observatory", "The Gatehouse", "The Commons", "The Ferry", "The Workshop", "The Night Watch", "The Lab That Never Sleeps", "The Empty Plot", "The Town Hall"]


def report_html(key):
    """A plain page of numbers for someone who is not an engineer."""
    import html as H
    leads = STORE.leads()
    lit, on_day, content = STORE.per_night()
    n = len(leads)
    played = sum(1 for r in leads if r["houses_lit"] >= 1)
    tiles = [("Players who started", n), ("Lit at least one house", played),
             ("Stocking 1: $30 credits", sum(1 for r in leads if r["stocking_1"])),
             ("Stocking 2: $50 credits", sum(1 for r in leads if r["stocking_2"])),
             ("Stocking 3: gift card", sum(1 for r in leads if r["stocking_3"])),
             ("Gift cards claimed", sum(1 for r in leads if r["gift_card"] == "claimed")),
             ("Donated instead", sum(1 for r in leads if r["gift_card"] == "donated")),
             ("Demo requests", sum(1 for r in leads if r["demo_requested"])),
             ("Finishers (8+ houses)", sum(1 for r in leads if r["segment"] == "Finisher"))]
    k = H.escape(key)
    out = ["<!doctype html><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>12 Days of Open Source: report</title>",
           "<style>body{font:15px/1.5 system-ui,sans-serif;margin:0;padding:24px;background:#0B1026;color:#fff}h1{font-size:24px;margin:0 0 4px}h2{font-size:17px;margin:28px 0 8px}p{color:#b9c2e8;margin:0 0 12px}a{color:#5FFA74}.t{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px}.t div{background:#0E1430;border:1px solid #27305A;padding:12px}.t b{display:block;font-size:28px}.t span{color:#b9c2e8;font-size:13px}table{border-collapse:collapse;width:100%;font-size:14px}th,td{text-align:left;padding:6px 10px;border-bottom:1px solid #27305A;vertical-align:top}th{color:#b9c2e8;font-weight:600}.w{overflow-x:auto}</style>",
           "<h1>12 Days of Open Source: report</h1><p>Live numbers from the game. Refresh the page to update. Times are GMT.</p>",
           "<p><a href='/api/leads.csv?key=%s'>Download one row per player (for Pardot)</a> &nbsp;·&nbsp; <a href='/api/export.csv?key=%s'>Download every event</a></p>" % (k, k),
           "<div class='t'>" + "".join("<div><b>%d</b><span>%s</span></div>" % (v, H.escape(t)) for t, v in tiles) + "</div>",
           "<h2>By night</h2><div class='w'><table><tr><th>Night</th><th>House</th><th>Players who lit it</th><th>Lit on its day</th><th>Opened the content</th></tr>" +
           "".join("<tr><td>%d</td><td>%s</td><td>%d</td><td>%d</td><td>%s</td></tr>" % (i + 1, H.escape(HOUSES[i]), lit[i], on_day[i], content[i] if i < 11 else "") for i in range(12)) + "</table></div>",
           "<h2>Demo requests</h2><div class='w'><table><tr><th>Lead</th><th>Details</th></tr>" +
           ("".join("<tr><td>%s</td><td>%s</td></tr>" % (H.escape(r["lead_id"]), H.escape(r["demo_detail"])) for r in leads if r["demo_requested"]) or "<tr><td colspan='2'>None yet.</td></tr>") + "</table></div>",
           "<h2>Players</h2><div class='w'><table><tr><th>Lead</th><th>Segment</th><th>Houses lit</th><th>On their day</th><th>Stockings</th><th>Content opened</th><th>Gift card</th><th>Persona</th><th>Demo</th><th>Last active</th></tr>" +
           ("".join("<tr><td>%s</td><td>%s</td><td>%d</td><td>%d</td><td>%d of 3</td><td>%d</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
               H.escape(r["lead_id"]), r["segment"], r["houses_lit"], r["lit_on_their_day"], int(r["stocking_1"]) + int(r["stocking_2"]) + int(r["stocking_3"]),
               r["content_opened"], H.escape(r["gift_card"]), r["persona"], r["demo_requested"], r["last_active_utc"]) for r in leads[:500]) or "<tr><td colspan='10'>Nobody has played yet.</td></tr>") + "</table></div>"]
    return "".join(out)


class Handler(BaseHTTPRequestHandler):
    server_version = "TwelveDays/1"

    def send(self, code, body, ctype="application/json", extra=None):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if ctype.startswith("text/") or ctype == "application/json" else ""))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > MAX_BODY:
            return None
        return self.rfile.read(n).decode("utf-8", "replace")

    def admin(self, q):
        key = os.environ.get("ADMIN_KEY", "")
        return bool(key) and (q.get("key", [""])[0] == key)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            with open(os.path.join(HERE, "index.html"), "r", encoding="utf-8") as f:
                return self.send(200, INJECT + PREVIEW + f.read(), "text/html")
        if u.path == "/og.png":
            with open(os.path.join(HERE, "og.png"), "rb") as f:
                return self.send(200, f.read(), "image/png")
        if u.path == "/healthz":
            return self.send(200, json.dumps({"ok": True, "storage": "PostgreSQL" if STORE.pg else "temporary (no DATABASE_URL set)", "report_key_set": bool(os.environ.get("ADMIN_KEY"))}))
        if u.path == "/api/time":
            return self.send(200, json.dumps({"now": now_ms()}))
        m = re.match(r"^/api/progress/([^/]+)$", u.path)
        if m:
            if not LID.match(m.group(1)):
                return self.send(400, '{"error":"bad lead id"}')
            p = json.loads(STORE.get_progress(m.group(1)))
            return self.send(200, json.dumps({k: v for k, v in p.items() if k not in PRIVATE}))
        if u.path == "/api/summary":
            if not self.admin(q):
                return self.send(403, '{"error":"forbidden"}')
            return self.send(200, json.dumps(STORE.summary()))
        if u.path == "/report":
            if not self.admin(q):
                return self.send(403, "This page needs the key. Add ?key=YOUR_ADMIN_KEY to the address.", "text/plain")
            return self.send(200, report_html(q.get("key", [""])[0]), "text/html")
        if u.path == "/api/leads.csv":
            if not self.admin(q):
                return self.send(403, '{"error":"forbidden"}')
            rows = STORE.leads()
            out = io.StringIO()
            cols = ["lead_id", "name", "email", "segment", "houses_lit", "lit_on_their_day", "stocking_1", "stocking_2", "stocking_3", "content_opened", "codes_copied", "gift_card", "persona", "demo_requested", "demo_detail", "last_active_utc"]
            w = csv.DictWriter(out, fieldnames=cols)
            w.writeheader()
            for r in rows:
                w.writerow({k: cell(r[k]) for k in cols})
            return self.send(200, out.getvalue(), "text/csv", {"Content-Disposition": 'attachment; filename="12-days-leads.csv"'})
        if u.path == "/api/export.csv":
            if not self.admin(q):
                return self.send(403, '{"error":"forbidden"}')
            out = io.StringIO()
            w = csv.writer(out)
            w.writerow(["time_utc", "lead_id", "event", "detail", "game_day"])
            for ts, lid, typ, detail, day in STORE.events():
                w.writerow([datetime.fromtimestamp(ts / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), cell(lid), typ, cell(detail), day])
            return self.send(200, out.getvalue(), "text/csv", {"Content-Disposition": 'attachment; filename="12-days-events.csv"'})
        self.send(404, '{"error":"not found"}')

    do_HEAD = do_GET  # link preview crawlers, such as LinkedIn's, check the page with HEAD first

    def do_PUT(self):
        m = re.match(r"^/api/progress/([^/]+)$", urlparse(self.path).path)
        if not m or not LID.match(m.group(1)):
            return self.send(400, '{"error":"bad lead id"}')
        raw = self.body()
        try:
            data = json.loads(raw or "")
            assert isinstance(data, dict)
        except Exception:
            return self.send(400, '{"error":"bad body"}')
        old = json.loads(STORE.get_progress(m.group(1)))
        STORE.put_progress(m.group(1), json.dumps(checked_progress(valid_progress(data), old)))
        self.send(200, '{"ok":true}')

    def do_POST(self):
        if urlparse(self.path).path != "/api/events":
            return self.send(404, '{"error":"not found"}')
        try:
            e = obj(json.loads(self.body() or ""))
            typ, lid, detail, day = (e.get(k, "") for k in ("type", "lid", "detail", "day"))
            assert typ in EVENT_TYPES and isinstance(detail, str) and len(detail) <= 400
            assert isinstance(day, str) and re.match(r"^(\d{4}-\d\d-\d\d)?$", day)
        except Exception:
            return self.send(400, '{"error":"bad body"}')
        STORE.add_event(lid if isinstance(lid, str) and LID.match(lid) else "", typ, detail, day)
        self.send(200, '{"ok":true}')

    def log_message(self, fmt, *args):  # keep the container log quiet and free of lead ids
        pass


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    print("12 Days of Open Source listening on port %d, storage: %s" % (port, "PostgreSQL" if STORE.pg else "SQLite (not durable)"), flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
