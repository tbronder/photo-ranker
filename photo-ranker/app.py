#!/usr/bin/env python3
"""Photo Ranker - local webapp for scoring, reviewing, and ranking photos.

Reads the scoring rubric live from photo-scoring-system.html in the data dir,
scores photos via the Claude API, stores full score history in photo_rankings.db.
"""
import base64, json, os, re, sqlite3, threading, hashlib, subprocess
import urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from PIL import Image, ImageOps
Image.MAX_IMAGE_PIXELS = None
try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
except ImportError:
    pass

DATA    = os.environ.get("DATA_DIR", "/data")
PORT    = int(os.environ.get("PORT", "8080"))
MODEL   = os.environ.get("SCORING_MODEL", "claude-sonnet-5")  # default; selectable per batch in UI
MAX_TOKENS = int(os.environ.get("MAX_TOKENS", "800"))  # cap on model reply length per photo
KNOWN_MODELS = ["claude-fable-5", "claude-opus-4-8", "claude-sonnet-5", "claude-haiku-4-5-20251001"]
API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
PHOTOS  = os.path.join(DATA, "photos")
DB_PATH = os.path.join(DATA, "photo_rankings.db")
THUMBS  = os.path.join(DATA, ".thumbs")
RUBRIC  = os.path.join(DATA, "photo-scoring-system.html")
EXTS    = {".jpg", ".jpeg", ".heic", ".png", ".webp"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS photos (
  id INTEGER PRIMARY KEY, rel_path TEXT UNIQUE NOT NULL, year TEXT,
  file_size INTEGER, taken_ts TEXT, gps_lat REAL, gps_lon REAL, people TEXT);
CREATE TABLE IF NOT EXISTS scores (
  id INTEGER PRIMARY KEY, photo_id INTEGER NOT NULL REFERENCES photos(id),
  scored_at TEXT NOT NULL DEFAULT (datetime('now')), algo_version TEXT NOT NULL,
  quality REAL, uniqueness REAL, composite REAL, tier INTEGER,
  confidence TEXT, justification TEXT, sharpness REAL, clip_pct REAL);
CREATE INDEX IF NOT EXISTS idx_scores_photo ON scores(photo_id);
CREATE TABLE IF NOT EXISTS batches (
  id INTEGER PRIMARY KEY, started_at TEXT DEFAULT (datetime('now')),
  size INTEGER, repeat_pct REAL, model TEXT, algo_version TEXT,
  status TEXT, done INTEGER DEFAULT 0, errors INTEGER DEFAULT 0, tier_changes INTEGER DEFAULT 0);
"""

_lock = threading.Lock()

def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with _lock, db() as c:
        c.executescript(SCHEMA)
        try: c.execute("ALTER TABLE scores ADD COLUMN batch_id INTEGER")
        except sqlite3.OperationalError: pass

# ---------- rubric ----------
from html.parser import HTMLParser
class TextExtract(HTMLParser):
    def __init__(self):
        super().__init__(); self.parts = []; self.skip = 0
    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script"): self.skip += 1
        if tag in ("p","tr","h1","h2","h3","li","table"): self.parts.append("\n")
        if tag == "td": self.parts.append(" | ")
    def handle_endtag(self, tag):
        if tag in ("style", "script"): self.skip -= 1
    def handle_data(self, d):
        if not self.skip: self.parts.append(d)

def load_rubric(raw=None):
    if raw is None:
        with open(RUBRIC, encoding="utf-8") as f:
            raw = f.read()
    p = TextExtract(); p.feed(raw)
    text = re.sub(r"\n{3,}", "\n\n", "".join(p.parts)).strip()
    ver = re.search(r"Algorithm version:\s*\|?\s*([0-9][0-9.]*)", text)
    t1 = re.search(r"Tier 1[^\n]*?[≥>=]+\s*([0-9.]+)", text)
    t2 = re.search(r"Tier 2[^\n]*?([0-9.]+)\s*[–-]", text)
    return {
        "text": text,
        "version": ver.group(1) if ver else "unknown",
        "t1": float(t1.group(1)) if t1 else 7.0,
        "t2": float(t2.group(1)) if t2 else 6.0,
    }

# ---------- rubric file versioning (git) ----------
def git_cmd(*args):
    try:
        r = subprocess.run(["git", "-C", DATA] + list(args), capture_output=True, text=True, timeout=30)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except Exception as e:
        return 1, "", str(e)

def rubric_history():
    code, out, _ = git_cmd("log", "--follow", "--format=%h|%ad|%s",
                           "--date=format:%Y-%m-%d %H:%M", "--", os.path.basename(RUBRIC))
    if code != 0: return []
    return [dict(zip(("rev", "date", "message"), l.split("|", 2))) for l in out.splitlines() if l]

def rubric_payload(rev=None):
    if rev:
        if not re.fullmatch(r"[0-9a-f]{4,40}", rev): raise ValueError("bad revision id")
        code, out, err = git_cmd("show", f"{rev}:" + os.path.basename(RUBRIC))
        if code != 0: raise ValueError(err or "revision not found")
        raw = out
    else:
        with open(RUBRIC, encoding="utf-8") as f:
            raw = f.read()
    meta = load_rubric(raw)
    return {"raw": raw, "version": meta["version"],
            "thresholds": {"t1": meta["t1"], "t2": meta["t2"]},
            "history": rubric_history(), "rev": rev}

def rubric_save(payload):
    text = payload.get("text", "")
    if "<html" not in text.lower():
        raise ValueError("content does not look like the scoring HTML document")
    with open(RUBRIC, "w", encoding="utf-8") as f:
        f.write(text)
    msg = (payload.get("message") or "").strip() or "Update scoring rubric via Photo Ranker UI"
    git_cmd("add", os.path.basename(RUBRIC))
    code, out, err = git_cmd("-c", "user.name=Photo Ranker", "-c", "user.email=photo-ranker@local",
                             "commit", "-m", msg, "--", os.path.basename(RUBRIC))
    return {"ok": True, "committed": code == 0, "git_msg": err or out, "history": rubric_history()}

# ---------- photo index ----------
_index = {"files": [], "by_year": {}}
def year_of(rel):
    m = re.search(r"Photos from (\d{4})", rel)
    return m.group(1) if m else "unknown"

def scan_photos():
    files, by_year = [], {}
    if os.path.isdir(PHOTOS):
        for d in sorted(os.listdir(PHOTOS)):
            if not re.fullmatch(r"Photos from \d{4}", d): continue
            for dp, _, fns in os.walk(os.path.join(PHOTOS, d)):
                for fn in fns:
                    if os.path.splitext(fn)[1].lower() in EXTS:
                        files.append(os.path.relpath(os.path.join(dp, fn), DATA).replace(os.sep, "/"))
    for f in files:
        y = year_of(f)
        by_year[y] = by_year.get(y, 0) + 1
    _index["files"], _index["by_year"] = files, by_year

def sidecar(rel):
    base = os.path.join(DATA, rel)
    for cand in (base + ".json", base + ".supplemental-metadata.json",
                 os.path.splitext(base)[0] + ".json"):
        if os.path.exists(cand):
            try:
                with open(cand, encoding="utf-8") as f: return json.load(f)
            except Exception: pass
    import glob as _g
    hits = _g.glob(os.path.join(os.path.dirname(base),
                                os.path.basename(base)[:40] + "*json"))
    for h in hits:
        try:
            with open(h, encoding="utf-8") as f: return json.load(f)
        except Exception: pass
    return {}

# ---------- thumbnails ----------
def thumb_path(rel, suffix=""):
    return os.path.join(THUMBS, hashlib.sha1(rel.encode()).hexdigest() + suffix + ".jpg")

def ensure_thumb(rel, size=1024, suffix=""):
    os.makedirs(THUMBS, exist_ok=True)
    tp = thumb_path(rel, suffix)
    if not os.path.exists(tp):
        img = ImageOps.exif_transpose(Image.open(os.path.join(DATA, rel))).convert("RGB")
        img.thumbnail((size, size))
        img.save(tp, "JPEG", quality=80)
    return tp

# ---------- claude scoring ----------
PROMPT_TAIL = """
You are scoring one personal photo against the rubric above.
Photo metadata: {meta}

Respond with ONLY a JSON object, no other text:
{{"quality": <0-10>, "uniqueness": <0-10>, "boost": <0.0-1.5 automatic boost per rubric, else 0>,
"auto_tier3": <true if rubric says this photo type is automatic Tier 3>,
"confidence": "High|Medium|Low", "justification": "<one concise sentence>"}}
"""

def call_claude(rel, rubric, model):
    tp = ensure_thumb(rel)
    with open(tp, "rb") as f:
        img_b64 = base64.b64encode(f.read()).decode()
    meta = sidecar(rel)
    m = {"taken": meta.get("photoTakenTime", {}).get("formatted", "unknown"),
         "gps": bool((meta.get("geoData") or {}).get("latitude")),
         "people": [p.get("name") for p in meta.get("people", []) if isinstance(p, dict)],
         "path": rel}
    body = {
        "model": model, "max_tokens": MAX_TOKENS,
        "messages": [{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": img_b64}},
            {"type": "text", "text": rubric["text"] + PROMPT_TAIL.format(meta=json.dumps(m))},
        ]}],
    }
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=json.dumps(body).encode(),
        headers={"x-api-key": API_KEY, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        out = json.load(r)
    text = "".join(b.get("text", "") for b in out.get("content", []))
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        stop = out.get("stop_reason", "?")
        raise ValueError(f"no JSON in model reply (stop_reason={stop}): {text.strip()[:200]!r}")
    return json.loads(m.group(0))

def objective_metrics(rel):
    try:
        img = ImageOps.exif_transpose(Image.open(os.path.join(DATA, rel))).convert("L")
        img.thumbnail((1200, 1200))
        import numpy as np
        g = np.asarray(img, dtype=float)
        lap = (g[:-2,1:-1] + g[2:,1:-1] + g[1:-1,:-2] + g[1:-1,2:] - 4*g[1:-1,1:-1])
        return float(lap.var()), float(((g < 5).mean() + (g > 250).mean()) * 100)
    except Exception:
        return None, None

# ---------- batch ----------
BATCH = {"running": False, "done": 0, "total": 0, "errors": 0,
         "tier_changes": 0, "current": "", "id": None, "log": [], "model": ""}

def latest_scores_map(c):
    rows = c.execute("""SELECT s.photo_id, s.tier, s.composite FROM scores s
        JOIN (SELECT photo_id, MAX(id) mid FROM scores GROUP BY photo_id) t
        ON s.id = t.mid""").fetchall()
    return {r["photo_id"]: r for r in rows}

def run_batch(size, repeat_pct, model):
    import random
    try:
        rubric = load_rubric()
        algo = rubric["version"] + "-api"
        scan_photos()
        with _lock, db() as c:
            scored = {r["rel_path"]: r["id"] for r in
                      c.execute("SELECT p.rel_path, p.id FROM photos p JOIN scores s ON s.photo_id=p.id GROUP BY p.id")}
            cur = c.execute("INSERT INTO batches(size,repeat_pct,model,algo_version,status) VALUES(?,?,?,?,'running')",
                            (size, repeat_pct, model, algo))
            BATCH["id"] = cur.lastrowid
        unscored = [f for f in _index["files"] if f not in scored]
        n_rep = min(int(round(size * repeat_pct / 100)), len(scored))
        picks = random.sample(unscored, min(size - n_rep, len(unscored))) + \
                random.sample(list(scored.keys()), n_rep)
        random.shuffle(picks)
        BATCH.update(done=0, total=len(picks), errors=0, tier_changes=0, log=[], model=model)
        for rel in picks:
            BATCH["current"] = rel
            try:
                res = call_claude(rel, rubric, model)
                q, u = float(res["quality"]), float(res["uniqueness"])
                boost = max(0.0, min(1.5, float(res.get("boost", 0))))
                comp = round(min(10.0, 0.7 * q + 0.3 * u + boost), 2)
                tier = 3 if res.get("auto_tier3") else (1 if comp >= rubric["t1"] else 2 if comp >= rubric["t2"] else 3)
                sharp, clip = objective_metrics(rel)
                with _lock, db() as c:
                    row = c.execute("SELECT id, year FROM photos WHERE rel_path=?", (rel,)).fetchone()
                    if row: pid = row["id"]
                    else:
                        meta = sidecar(rel)
                        geo = meta.get("geoData") or {}
                        pid = c.execute(
                            "INSERT INTO photos(rel_path,year,file_size,taken_ts,gps_lat,gps_lon,people) VALUES(?,?,?,?,?,?,?)",
                            (rel, year_of(rel), os.path.getsize(os.path.join(DATA, rel)),
                             meta.get("photoTakenTime", {}).get("formatted", ""),
                             geo.get("latitude"), geo.get("longitude"),
                             ",".join(p.get("name", "") for p in meta.get("people", []) if isinstance(p, dict)))
                        ).lastrowid
                    prev = c.execute("SELECT tier FROM scores WHERE photo_id=? ORDER BY id DESC LIMIT 1", (pid,)).fetchone()
                    c.execute("""INSERT INTO scores(photo_id,algo_version,quality,uniqueness,composite,tier,confidence,justification,sharpness,clip_pct,batch_id)
                                 VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                              (pid, algo, q, u, comp, tier, res.get("confidence", "Medium"),
                               res.get("justification", ""), sharp, clip, BATCH["id"]))
                    if prev and prev["tier"] != tier:
                        BATCH["tier_changes"] += 1
                        BATCH["log"].append(f"TIER CHANGE {rel}: {prev['tier']} -> {tier}")
            except Exception as e:
                BATCH["errors"] += 1
                BATCH["log"].append(f"ERROR {rel}: {e}")
            BATCH["done"] += 1
        with _lock, db() as c:
            c.execute("UPDATE batches SET status='done', done=?, errors=?, tier_changes=? WHERE id=?",
                      (BATCH["done"], BATCH["errors"], BATCH["tier_changes"], BATCH["id"]))
    except Exception as e:
        BATCH["errors"] += 1
        BATCH["log"].append(f"ERROR batch aborted: {e}")
        if BATCH["id"] is not None:
            try:
                with _lock, db() as c:
                    c.execute("UPDATE batches SET status='error', done=?, errors=?, tier_changes=? WHERE id=?",
                              (BATCH["done"], BATCH["errors"], BATCH["tier_changes"], BATCH["id"]))
            except Exception:
                pass
    finally:
        BATCH["running"] = False
        BATCH["current"] = ""

# ---------- api helpers ----------
def photos_payload(qs):
    with _lock, db() as c:
        rows = c.execute("""SELECT p.id pid, p.rel_path, p.year, s.* FROM photos p
            JOIN scores s ON s.photo_id = p.id ORDER BY p.id, s.id""").fetchall()
    by = {}
    for r in rows: by.setdefault(r["pid"], []).append(r)
    out = []
    for pid, hist in by.items():
        latest = hist[-1]
        prev_tier = hist[-2]["tier"] if len(hist) > 1 else None
        item = {
            "photo_id": pid, "rel": latest["rel_path"], "year": latest["year"],
            "quality": latest["quality"], "uniqueness": latest["uniqueness"],
            "composite": latest["composite"], "tier": latest["tier"],
            "confidence": latest["confidence"], "justification": latest["justification"],
            "version": latest["algo_version"], "scored_at": latest["scored_at"],
            "n_scores": len(hist), "prev_tier": prev_tier,
            "changed": prev_tier is not None and prev_tier != latest["tier"],
            "overridden": any(h["algo_version"].startswith(("user", "1.0-user")) for h in hist),
            "batch_ids": sorted({h["batch_id"] for h in hist if h["batch_id"] is not None}),
            "history": [{"at": h["scored_at"], "v": h["algo_version"], "tier": h["tier"],
                         "composite": h["composite"], "just": h["justification"]} for h in hist],
        }
        out.append(item)
    if qs.get("tier"):    out = [o for o in out if str(o["tier"]) == qs["tier"][0]]
    if qs.get("batch"):   out = [o for o in out if int(qs["batch"][0]) in o["batch_ids"]]
    if qs.get("year"):    out = [o for o in out if o["year"] == qs["year"][0]]
    if qs.get("changed"): out = [o for o in out if o["changed"]]
    if qs.get("overridden"): out = [o for o in out if o["overridden"]]
    if qs.get("conf"):    out = [o for o in out if (o["confidence"] or "") == qs["conf"][0]]
    out.sort(key=lambda o: -(o["composite"] or 0))
    total = len(out)
    off = int(qs.get("offset", ["0"])[0]); lim = int(qs.get("limit", ["60"])[0])
    return {"total": total, "items": out[off:off + lim]}

def stats_payload():
    scan_photos()
    with _lock, db() as c:
        lat = latest_scores_map(c)
        scored_years = {r["year"]: r["n"] for r in c.execute(
            """SELECT p.year, COUNT(DISTINCT p.id) n FROM photos p
               JOIN scores s ON s.photo_id=p.id GROUP BY p.year""")}
        tiers = {1: 0, 2: 0, 3: 0}
        for v in lat.values(): tiers[v["tier"]] = tiers.get(v["tier"], 0) + 1
        n_over = c.execute("SELECT COUNT(DISTINCT photo_id) FROM scores WHERE algo_version LIKE '%user%'").fetchone()[0]
        batches = [dict(r) for r in c.execute("SELECT * FROM batches ORDER BY id DESC LIMIT 10")]
    rubric = load_rubric()
    total_scored = len(lat)
    return {
        "eligible_by_year": _index["by_year"],
        "scored_by_year": scored_years,
        "total_eligible": len(_index["files"]), "total_scored": total_scored,
        "tiers": tiers,
        "tier_pct": {k: round(100 * v / total_scored, 1) if total_scored else 0 for k, v in tiers.items()},
        "targets": {"1": "10-20%", "2": "20-30%", "3": "50-60%"},
        "overridden": n_over, "batches": batches,
        "rubric_version": rubric["version"], "thresholds": {"t1": rubric["t1"], "t2": rubric["t2"]},
        "model": MODEL, "models": sorted(set(KNOWN_MODELS + [MODEL])), "api_key_set": bool(API_KEY),
    }

def do_override(payload):
    pid, tier = int(payload["photo_id"]), int(payload["tier"])
    reason = (payload.get("reason") or "").strip() or "User override (no reason given)"
    with _lock, db() as c:
        prev = c.execute("SELECT * FROM scores WHERE photo_id=? ORDER BY id DESC LIMIT 1", (pid,)).fetchone()
        c.execute("""INSERT INTO scores(photo_id,algo_version,quality,uniqueness,composite,tier,confidence,justification,sharpness,clip_pct)
                     VALUES(?,?,?,?,?,?,?,?,?,?)""",
                  (pid, "user-override", prev["quality"], prev["uniqueness"], prev["composite"],
                   tier, "High", "User: " + reason, prev["sharpness"], prev["clip_pct"]))
    return {"ok": True}

def feedback_payload():
    with _lock, db() as c:
        rows = c.execute("""SELECT p.rel_path, s.scored_at, s.tier, s.justification FROM scores s
            JOIN photos p ON p.id=s.photo_id WHERE s.algo_version LIKE '%user%' ORDER BY s.id""").fetchall()
    return [dict(r) for r in rows]

# ---------- http ----------
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui.html"), encoding="utf-8") as _f:
    PAGE = _f.read()

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)): body = json.dumps(body).encode()
        elif isinstance(body, str): body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path); qs = parse_qs(u.query)
        try:
            if u.path == "/": self._send(200, PAGE, "text/html; charset=utf-8")
            elif u.path == "/api/stats": self._send(200, stats_payload())
            elif u.path == "/api/photos": self._send(200, photos_payload(qs))
            elif u.path == "/api/batch/status": self._send(200, BATCH)
            elif u.path == "/api/batches":
                with _lock, db() as c:
                    self._send(200, [dict(r) for r in c.execute(
                        "SELECT id,started_at,size,repeat_pct,model,algo_version,status FROM batches ORDER BY id DESC")])
            elif u.path == "/api/feedback.json": self._send(200, feedback_payload())
            elif u.path == "/api/rubric":
                try:
                    self._send(200, rubric_payload(qs.get("rev", [None])[0]))
                except ValueError as e:
                    self._send(400, {"error": str(e)})
            elif u.path.startswith("/api/thumb/"):
                pid = int(u.path.rsplit("/", 1)[1])
                with _lock, db() as c:
                    row = c.execute("SELECT rel_path FROM photos WHERE id=?", (pid,)).fetchone()
                if not row: return self._send(404, {"error": "not found"})
                with open(ensure_thumb(row["rel_path"]), "rb") as f:
                    self._send(200, f.read(), "image/jpeg")
            elif u.path.startswith("/api/full/"):
                pid = int(u.path.rsplit("/", 1)[1])
                with _lock, db() as c:
                    row = c.execute("SELECT rel_path FROM photos WHERE id=?", (pid,)).fetchone()
                if not row: return self._send(404, {"error": "not found"})
                with open(ensure_thumb(row["rel_path"], size=2048, suffix="-full"), "rb") as f:
                    self._send(200, f.read(), "image/jpeg")
            else: self._send(404, {"error": "not found"})
        except Exception as e:
            self._send(500, {"error": str(e)})

    def do_POST(self):
        u = urlparse(self.path)
        try:
            payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0)) or 0) or b"{}")
            if u.path == "/api/override":
                self._send(200, do_override(payload))
            elif u.path == "/api/rubric":
                try:
                    self._send(200, rubric_save(payload))
                except ValueError as e:
                    self._send(400, {"error": str(e)})
            elif u.path == "/api/batch/start":
                if BATCH["running"]: return self._send(409, {"error": "batch already running"})
                model = (payload.get("model") or MODEL).strip()
                if not re.fullmatch(r"claude-[a-z0-9.-]+", model):
                    return self._send(400, {"error": "invalid model name: " + model})
                if not API_KEY: return self._send(400, {"error": "ANTHROPIC_API_KEY not set"})
                size = max(1, min(1000, int(payload.get("size", 100))))
                pct = max(0.0, min(50.0, float(payload.get("repeat_pct", 10))))
                # mark running *before* the thread starts: run_batch scans ~21k files
                # before it has real totals, and the UI polls immediately.
                BATCH.update(running=True, done=0, total=0, errors=0, tier_changes=0,
                             current="preparing batch…", id=None, log=[], model=model)
                threading.Thread(target=run_batch, args=(size, pct, model), daemon=True).start()
                self._send(200, {"ok": True})
            else: self._send(404, {"error": "not found"})
        except Exception as e:
            self._send(500, {"error": str(e)})

if __name__ == "__main__":
    git_cmd("config", "--global", "--add", "safe.directory", DATA)
    init_db()
    scan_photos()
    print(f"Photo Ranker on :{PORT}  data={DATA}  model={MODEL}  "
          f"eligible={len(_index['files'])}  api_key={'set' if API_KEY else 'MISSING'}")
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
# v1.1-layout: photos under photos/
