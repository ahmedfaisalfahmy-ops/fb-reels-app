"""Reels — Facebook reels viewer + background downloader (standalone app)."""
import hmac, json, os, re, subprocess, sys, threading, time, uuid, zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests
from flask import Flask, abort, jsonify, render_template, request, send_file, send_from_directory

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
FILES = DATA_DIR / "files"
STATE_PATH = DATA_DIR / "state.json"
FILES.mkdir(parents=True, exist_ok=True)

ACCESS_CODE = os.environ.get("ACCESS_CODE", "reels")
APP_SECRET = os.environ.get("APP_SECRET", "") or ("fb-reels::" + ACCESS_CODE)
KEEP_HOURS = float(os.environ.get("KEEP_HOURS", "24"))
MAX_STORE_MB = float(os.environ.get("MAX_STORE_MB", "1200"))
PUBLIC_URL = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")

BASE_DIR = Path(__file__).resolve().parent
app = Flask(__name__, template_folder=str(BASE_DIR), static_folder=None)
LOCK = threading.RLock()
JOBS = {}
CATEGORIES = []
WAKE = threading.Event()
DEFAULT_CATEGORIES = ["تصميمات", "تنفيذ وموقع", "قبل وبعد", "مراجع وأفكار", "محتوى سوشيال"]

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
UA_MOBILE = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
             "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")
REEL_RE = re.compile(r"(?:^|/)(?:reel|reels)/(\d{8,25})")
PROG_RE = re.compile(
    r"\[download\]\s+(\d+(?:\.\d+)?)%\s+of\s+~?\s*([\d.]+\s*[KMG]?i?B)"
    r"(?:\s+at\s+([\d.]+\s*[KMG]?i?B/s))?(?:\s+ETA\s+([\d:]+))?"
)


def load_state():
    global CATEGORIES
    try:
        raw = json.loads(STATE_PATH.read_text("utf-8"))
    except Exception:
        CATEGORIES = list(DEFAULT_CATEGORIES)
        return
    if not isinstance(raw, dict):
        CATEGORIES = list(DEFAULT_CATEGORIES)
        return
    if "jobs" in raw or "categories" in raw:
        CATEGORIES = [str(c) for c in (raw.get("categories") or []) if str(c).strip()]
        raw = raw.get("jobs") or {}
    else:
        CATEGORIES = []
    if not CATEGORIES:
        CATEGORIES = list(DEFAULT_CATEGORIES)
    for jid, job in raw.items():
        if not isinstance(job, dict):
            continue
        if job.get("status") in ("downloading", "resolving"):
            job["status"] = "queued"
            job["progress"] = 0.0
            job["note"] = "resuming after restart"
        JOBS[jid] = job


def save_state():
    with LOCK:
        try:
            tmp = STATE_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps({"jobs": JOBS, "categories": CATEGORIES},
                                      ensure_ascii=False), "utf-8")
            tmp.replace(STATE_PATH)
        except Exception:
            pass

def token_for(code):
    return hmac.new(APP_SECRET.encode(), ("v1:" + code).encode(), "sha256").hexdigest()


def is_authed():
    return request.cookies.get("rk") == token_for(ACCESS_CODE)


def require_auth():
    if not is_authed():
        abort(401)


def ytdlp(args, timeout=90):
    cmd = [sys.executable, "-m", "yt_dlp", "--no-warnings", "--no-playlist",
           "--socket-timeout", "20", "--retries", "3"]
    cmd += args
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def resolve_meta(url):
    try:
        proc = ytdlp(["-J", url])
    except subprocess.TimeoutExpired:
        return None
    if proc.returncode != 0:
        return None
    try:
        info = json.loads(proc.stdout)
    except Exception:
        return None
    if not isinstance(info, dict):
        return None
    return {
        "url": url,
        "id": str(info.get("id") or ""),
        "title": (info.get("title") or info.get("description") or "reel")[:300],
        "author": info.get("uploader") or info.get("channel") or "",
        "thumb": info.get("thumbnail") or "",
        "duration": info.get("duration") or 0,
        "webpage_url": info.get("webpage_url") or url,
    }


def normalise_url(raw):
    u = (raw or "").strip()
    if not u:
        return ""
    if not re.match(r"^https?://", u, re.I):
        u = "https://" + u.lstrip("/")
    return u


def is_reel(u):
    return bool(REEL_RE.search(u)) or "watch/?v=" in u or "watch?v=" in u or "/videos/" in u or "fb.watch" in u

def run_download(job):
    jid = job["id"]
    out_tmpl = str(FILES / (jid + ".%(ext)s"))
    cmd = ([sys.executable, "-m", "yt_dlp", "--no-warnings", "--no-playlist",
            "--socket-timeout", "20", "--retries", "5", "--fragment-retries", "5"] +
           ["-f", "bv*+ba/b", "--merge-output-format", "mp4", "-o", out_tmpl,
            "--newline", "--no-mtime", "-c", job["url"]])
    err_tail = ""
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, bufsize=1)
        for line in proc.stdout:
            line = line.rstrip()
            m = PROG_RE.search(line)
            if m:
                with LOCK:
                    job["progress"] = float(m.group(1))
                    job["size"] = m.group(2)
                    job["speed"] = (m.group(3) or "").replace("iB", "B")
                    job["eta"] = m.group(4) or ""
                    job["updated"] = time.time()
                continue
            if line.startswith("ERROR"):
                err_tail = line[:400]
        proc.wait(timeout=60)
        code = proc.returncode
    except Exception as exc:
        code = 1
        err_tail = str(exc)[:400]
    if code == 0:
        found = [p for p in FILES.glob(jid + ".*")
                 if p.suffix.lower() in (".mp4", ".mkv", ".webm", ".m4a", ".mp3")]
        found.sort(key=lambda p: p.stat().st_size, reverse=True)
        if found:
            path = found[0]
            safe = re.sub(r'[\\/:*?"<>|]+', " ", job.get("title") or "reel").strip()[:70] or "reel"
            with LOCK:
                job.update({"status": "done", "progress": 100.0, "file": str(path),
                            "filename": safe + path.suffix, "bytes": path.stat().st_size,
                            "finished": time.time(), "speed": "", "eta": "", "error": ""})
            save_state()
            return
        err_tail = "download finished but no file was produced"
    with LOCK:
        job["status"] = "error"
        job["error"] = err_tail or "download failed"
        job["updated"] = time.time()
    save_state()


def worker_loop():
    while True:
        job = None
        with LOCK:
            for j in sorted(JOBS.values(), key=lambda x: x.get("created", 0)):
                if j.get("status") == "queued":
                    job = j
                    j.update({"status": "downloading", "progress": 0.0,
                              "started": time.time(), "error": ""})
                    break
        if job is None:
            WAKE.wait(4)
            WAKE.clear()
            continue
        save_state()
        run_download(job)


def cleanup_loop():
    while True:
        time.sleep(300)
        cutoff = time.time() - KEEP_HOURS * 3600
        with LOCK:
            changed = False
            for job in JOBS.values():
                if job.get("status") == "done" and (job.get("finished") or 0) < cutoff:
                    f = job.get("file")
                    if f and Path(f).exists():
                        try:
                            Path(f).unlink()
                        except Exception:
                            pass
                    job.update({"status": "expired", "file": "", "note": "deleted after retention window"})
                    changed = True
            total = sum(j.get("bytes", 0) for j in JOBS.values() if j.get("status") == "done")
            if total > MAX_STORE_MB * 1024 * 1024:
                for job in sorted([j for j in JOBS.values() if j.get("status") == "done"],
                                  key=lambda x: x.get("finished") or 0):
                    if total <= MAX_STORE_MB * 1024 * 1024 * 0.8:
                        break
                    f = job.get("file")
                    if f and Path(f).exists():
                        try:
                            Path(f).unlink()
                        except Exception:
                            pass
                    total -= job.get("bytes", 0)
                    job.update({"status": "expired", "file": "", "note": "deleted to free space"})
                    changed = True
            if changed:
                save_state()


def keepalive_loop():
    if not PUBLIC_URL:
        return
    while True:
        time.sleep(240)
        with LOCK:
            busy = any(j.get("status") in ("queued", "downloading") for j in JOBS.values())
        if not busy:
            continue
        try:
            requests.get(PUBLIC_URL + "/healthz", timeout=15)
        except Exception:
            pass


@app.get("/healthz")
def healthz():
    return jsonify({"ok": True, "jobs": len(JOBS)})


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/static/<path:name>")
def static_files(name):
    if name not in ("style.css", "app.js"):
        abort(404)
    return send_from_directory(BASE_DIR, name)


@app.post("/api/login")
def api_login():
    body = request.get_json(silent=True) or {}
    code = str(body.get("code", "")).strip()
    if not code or not hmac.compare_digest(code, ACCESS_CODE):
        return jsonify({"ok": False, "error": "wrong code"}), 403
    resp = jsonify({"ok": True})
    resp.set_cookie("rk", token_for(ACCESS_CODE), max_age=60 * 60 * 24 * 365,
                    httponly=True, samesite="Lax")
    return resp


@app.get("/api/state")
def api_state():
    require_auth()
    with LOCK:
        jobs = sorted(JOBS.values(), key=lambda x: x.get("created", 0), reverse=True)[:100]
    return jsonify({"jobs": jobs, "categories": CATEGORIES,
                    "config": {"keep_hours": KEEP_HOURS}})


@app.post("/api/resolve")
def api_resolve():
    require_auth()
    body = request.get_json(silent=True) or {}
    raw = body.get("url", "")
    urls = [normalise_url(x) for x in str(raw).split() if x.strip()][:12]
    if not urls:
        return jsonify({"status": "error", "items": [], "note": "no link"}), 400
    if len(urls) > 1:
        items = []
        with ThreadPoolExecutor(max_workers=4) as pool:
            for meta in pool.map(resolve_meta, urls):
                if meta:
                    items.append(meta)
        if not items:
            return jsonify({"status": "error", "items": [], "note": "could not read those links"})
        return jsonify({"status": "ok", "kind": "links", "items": items, "note": ""})
    u = urls[0]
    if "facebook.com" not in u and "fb.watch" not in u:
        return jsonify({"status": "unsupported", "items": [],
                        "note": "This app only shows Facebook reels."})
    if is_reel(u):
        meta = resolve_meta(u)
        if not meta:
            return jsonify({"status": "error", "items": [],
                            "note": "Could not read that reel. It may be private or need a login."})
        return jsonify({"status": "ok", "kind": "reel", "items": [meta], "note": ""})
    return jsonify({"status": "link_only", "items": [],
                    "note": "Open the video on Facebook, tap Share, Copy link, then paste it here."})


@app.post("/api/jobs")
def api_jobs_create():
    require_auth()
    body = request.get_json(silent=True) or {}
    created = []
    with LOCK:
        for it in (body.get("items") or []):
            if not isinstance(it, dict) or not it.get("url"):
                continue
            jid = uuid.uuid4().hex[:12]
            job = {"id": jid, "url": it["url"], "title": it.get("title") or "reel",
                   "author": it.get("author") or "", "thumb": it.get("thumb") or "",
                   "duration": it.get("duration") or 0, "status": "queued",
                   "progress": 0.0, "created": time.time(), "bytes": 0, "file": "",
                   "error": "", "note": "", "category": it.get("category") or ""}
            JOBS[jid] = job
            created.append(job)
        for u in (body.get("urls") or []):
            u = normalise_url(u)
            if not u:
                continue
            jid = uuid.uuid4().hex[:12]
            job = {"id": jid, "url": u, "title": "reel", "author": "", "thumb": "",
                   "duration": 0, "status": "queued", "progress": 0.0,
                   "created": time.time(), "bytes": 0, "file": "", "error": "", "note": "",
                   "category": ""}
            JOBS[jid] = job
            created.append(job)
    save_state()
    WAKE.set()
    return jsonify({"ok": True, "jobs": created})


@app.get("/api/jobs")
def api_jobs():
    require_auth()
    with LOCK:
        jobs = sorted(JOBS.values(), key=lambda x: x.get("created", 0), reverse=True)[:100]
    return jsonify({"jobs": jobs})


@app.delete("/api/jobs/<jid>")
def api_job_delete(jid):
    require_auth()
    with LOCK:
        job = JOBS.pop(jid, None)
    if job and job.get("file"):
        try:
            Path(job["file"]).unlink()
        except Exception:
            pass
    save_state()
    return jsonify({"ok": True})


@app.post("/api/jobs/clear")
def api_jobs_clear():
    require_auth()
    with LOCK:
        for jid, job in list(JOBS.items()):
            if job.get("status") in ("done", "error", "expired"):
                if job.get("file"):
                    try:
                        Path(job["file"]).unlink()
                    except Exception:
                        pass
                JOBS.pop(jid, None)
    save_state()
    return jsonify({"ok": True})


@app.get("/api/preview")
def api_preview():
    require_auth()
    url = normalise_url(request.args.get("url", ""))
    if not url:
        abort(400)
    try:
        proc = ytdlp(["-g", "-f", "b[ext=mp4]/b", url], timeout=60)
    except subprocess.TimeoutExpired:
        return jsonify({"ok": False, "error": "preview timed out"}), 504
    if proc.returncode != 0:
        return jsonify({"ok": False, "error": "preview unavailable"}), 502
    stream = [l.strip() for l in proc.stdout.splitlines() if l.strip().startswith("http")]
    if not stream:
        return jsonify({"ok": False, "error": "preview unavailable"}), 502
    return jsonify({"ok": True, "url": stream[0]})


@app.get("/f/<jid>")
def file_inline(jid):
    require_auth()
    job = JOBS.get(jid) or {}
    f = job.get("file")
    if not f or not Path(f).exists():
        abort(404)
    return send_file(f, conditional=True)


@app.get("/d/<jid>")
def file_download(jid):
    require_auth()
    job = JOBS.get(jid) or {}
    f = job.get("file")
    if not f or not Path(f).exists():
        abort(404)
    return send_file(f, as_attachment=True,
                     download_name=job.get("filename") or Path(f).name, conditional=True)


@app.post("/api/jobs/<jid>/category")
def api_job_category(jid):
    require_auth()
    body = request.get_json(silent=True) or {}
    cat = str(body.get("category", "")).strip()
    job = JOBS.get(jid)
    if not job:
        abort(404)
    job["category"] = cat
    save_state()
    return jsonify({"ok": True, "category": cat})


@app.get("/api/categories")
def api_categories():
    require_auth()
    counts = {}
    for j in JOBS.values():
        if j.get("status") == "done":
            counts[j.get("category") or ""] = counts.get(j.get("category") or "", 0) + 1
    return jsonify({"categories": CATEGORIES, "counts": counts})


@app.post("/api/categories")
def api_categories_add():
    require_auth()
    body = request.get_json(silent=True) or {}
    name = str(body.get("name", "")).strip()[:40]
    if not name:
        return jsonify({"ok": False, "error": "empty name"}), 400
    if name not in CATEGORIES:
        CATEGORIES.append(name)
        save_state()
    return jsonify({"ok": True, "categories": CATEGORIES})


@app.post("/api/categories/rename")
def api_categories_rename():
    require_auth()
    body = request.get_json(silent=True) or {}
    old = str(body.get("from", "")).strip()
    new = str(body.get("to", "")).strip()[:40]
    if old not in CATEGORIES or not new:
        return jsonify({"ok": False, "error": "not found"}), 400
    if new in CATEGORIES and new != old:
        return jsonify({"ok": False, "error": "exists"}), 400
    CATEGORIES[CATEGORIES.index(old)] = new
    for j in JOBS.values():
        if j.get("category") == old:
            j["category"] = new
    save_state()
    return jsonify({"ok": True, "categories": CATEGORIES})


@app.post("/api/categories/delete")
def api_categories_delete():
    require_auth()
    body = request.get_json(silent=True) or {}
    name = str(body.get("name", "")).strip()
    if name in CATEGORIES:
        CATEGORIES.remove(name)
        for j in JOBS.values():
            if j.get("category") == name:
                j["category"] = ""
        save_state()
    return jsonify({"ok": True, "categories": CATEGORIES})


@app.get("/api/zip")
def api_zip():
    require_auth()
    with LOCK:
        done = [j for j in JOBS.values() if j.get("status") == "done" and j.get("file")]
    if not done:
        abort(404)
    tmp = DATA_DIR / ("bundle-%d.zip" % int(time.time()))
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as zf:
        for job in done:
            f = Path(job["file"])
            if f.exists():
                zf.write(f, arcname=job.get("filename") or f.name)
    return send_file(tmp, as_attachment=True, download_name="reels.zip")
if __name__ == "__main__":
    load_state()
    threading.Thread(target=worker_loop, daemon=True).start()
    threading.Thread(target=cleanup_loop, daemon=True).start()
    threading.Thread(target=keepalive_loop, daemon=True).start()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), threaded=True)
else:
    load_state()
    threading.Thread(target=worker_loop, daemon=True).start()
    threading.Thread(target=cleanup_loop, daemon=True).start()
    threading.Thread(target=keepalive_loop, daemon=True).start()
