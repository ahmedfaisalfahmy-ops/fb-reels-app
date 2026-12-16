"""Reels — Facebook reels viewer + background downloader (standalone app)."""
import hmac, json, os, re, subprocess, sys, threading, time, uuid, zipfile
from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from pathlib import Path

import requests
from flask import (Flask, Response, abort, jsonify, redirect, render_template,
                   render_template_string, request, send_file, send_from_directory)

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
FILES = DATA_DIR / "files"
STATE_PATH = DATA_DIR / "state.json"
FILES.mkdir(parents=True, exist_ok=True)

ACCESS_CODE = os.environ.get("ACCESS_CODE", "reels")
APP_SECRET = os.environ.get("APP_SECRET", "") or ("fb-reels::" + ACCESS_CODE)
KEEP_HOURS = float(os.environ.get("KEEP_HOURS", "24"))
MAX_STORE_MB = float(os.environ.get("MAX_STORE_MB", "1200"))
PUBLIC_URL = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "")
GOOGLE_REFRESH_TOKEN = os.environ.get("GOOGLE_REFRESH_TOKEN", "")
DRIVE_TOKEN_PATH = DATA_DIR / "drive_token.json"
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.file"
DRIVE_FOLDER = "ريلز"
LIBRARY_FILE = "reels-library.json"
DRIVE_CACHE = {}

BASE_DIR = Path(__file__).resolve().parent
app = Flask(__name__, template_folder=str(BASE_DIR), static_folder=None)
LOCK = threading.RLock()
JOBS = {}
CATEGORIES = []
WAKE = threading.Event()
DEFAULT_CATEGORIES = ["قرآن", "أفلام عربية", "أفلام أجنبية", "أفلام مترجمة", "كوميدي", "رياضة", "معلومات عامة", "تشطيبات", "AI"]
RETIRED_CATEGORIES = ["عطور"]
LEGACY_CATEGORIES = ["تصميمات", "تنفيذ وموقع", "قبل وبعد", "مراجع وأفكار", "محتوى سوشيال"]
REFRESH = {"requested_at": 0, "last_at": 0, "count": 0, "day": ""}
REFRESH_COOLDOWN = int(os.environ.get("REFRESH_COOLDOWN_MIN", "15"))
REFRESH_DAILY_CAP = int(os.environ.get("REFRESH_DAILY_CAP", "6"))

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
UA_MOBILE = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
             "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")
REEL_RE = re.compile(r"(?:^|/)(?:reel|reels)/(\d{8,25})")
PROG_RE = re.compile(
    r"\[download\]\s+(\d+(?:\.\d+)?)%\s+of\s+~?\s*([\d.]+\s*[KMG]?i?B)"
    r"(?:\s+at\s+([\d.]+\s*[KMG]?i?B/s))?(?:\s+ETA\s+([\d:]+))?"
)


# ---------------- GitHub release-asset storage (durable library) ----------------
GH_TOKEN = os.environ.get("GITHUB_TOKEN", "")
GH_REPO = os.environ.get("GITHUB_REPO", "")
GH_API = "https://api.github.com"
GH_TAG_PREFIX = "reel-"
GH_TIMEOUT = int(os.environ.get("GH_TIMEOUT", "120"))


GH_PUBLIC = {"value": None}


def gh_is_public():
    if GH_PUBLIC["value"] is not None:
        return GH_PUBLIC["value"]
    if not gh_enabled():
        return False
    try:
        r = requests.get("%s/repos/%s" % (GH_API, GH_REPO), headers=gh_headers(), timeout=20)
        if r.status_code == 200:
            GH_PUBLIC["value"] = not bool(r.json().get("private"))
    except Exception:
        pass
    return bool(GH_PUBLIC["value"])


def gh_direct_url(job, name):
    rid = str(job.get("rid") or job.get("id"))
    return "https://github.com/%s/releases/download/%s/%s" % (GH_REPO, GH_TAG_PREFIX + rid, name)


STATE_REMOTE = "state/library.json"
STATE_LOCK = threading.Lock()
STATE_LAST = [0.0]


def gh_push_state(force=False):
    """Keep a copy of the library index in the repo so a restart cannot lose queued work."""
    if not gh_enabled():
        return False
    now = time.time()
    with STATE_LOCK:
        if not force and now - STATE_LAST[0] < 8:
            return False
        STATE_LAST[0] = now
    try:
        with LOCK:
            slim = []
            for j in JOBS.values():
                drop = ("file", "thumb_file", "title", "author", "duration", "thumb")
                jj = {k: v for k, v in j.items() if k not in drop}
                slim.append(jj)
            payload = {"jobs": slim, "categories": CATEGORIES, "refresh": REFRESH,
                       "saved": time.time()}
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        import base64 as _b64
        content = _b64.b64encode(body).decode()
        url = "%s/repos/%s/contents/%s" % (GH_API, GH_REPO, STATE_REMOTE)
        cur = requests.get(url, headers=gh_headers(), timeout=20)
        sha = None
        if cur.status_code == 200:
            sha = cur.json().get("sha")
        data = {"message": "library state", "content": content, "branch": "main"}
        if sha:
            data["sha"] = sha
        r = requests.put(url, headers=gh_headers(), json=data, timeout=30)
        return r.status_code in (200, 201)
    except Exception:
        return False


def gh_pull_state():
    """Restore the library index saved in the repo before the boot rebuild runs."""
    global CATEGORIES
    if not gh_enabled():
        return 0
    try:
        r = requests.get("%s/repos/%s/contents/%s" % (GH_API, GH_REPO, STATE_REMOTE),
                         headers=gh_headers(), timeout=30)
        if r.status_code != 200:
            return 0
        import base64 as _b64
        raw = json.loads(_b64.b64decode(r.json().get("content") or "").decode("utf-8"))
    except Exception:
        return 0
    restored = 0
    try:
        cats = [str(c) for c in (raw.get("categories") or []) if str(c).strip()]
        if cats:
            with LOCK:
                for c in cats:
                    if c not in CATEGORIES:
                        CATEGORIES.append(c)
        rf = raw.get("refresh") or {}
        if isinstance(rf, dict):
            REFRESH.update({k: rf.get(k, REFRESH[k]) for k in REFRESH})
        for job in (raw.get("jobs") or []):
            if not isinstance(job, dict) or not job.get("id"):
                continue
            with LOCK:
                cur = JOBS.get(job["id"])
                if cur is None:
                    JOBS[job["id"]] = job
                    restored += 1
                else:
                    for k, v in job.items():
                        if k not in ("file", "thumb_file") and cur.get(k) in (None, "", 0):
                            cur[k] = v
        if restored:
            save_state()
            with LOCK:
                need = [j for j in JOBS.values() if j.get("status") in ("queued", "downloading") and not j.get("title")]
            for j in need[:20]:
                ENRICH_Q.put(j)
    except Exception:
        pass
    return restored


def gh_enabled():
    return bool(GH_TOKEN and GH_REPO)


def gh_headers(extra=None):
    h = {"Authorization": "Bearer " + GH_TOKEN,
         "Accept": "application/vnd.github+json",
         "X-GitHub-Api-Version": "2022-11-28"}
    if extra:
        h.update(extra)
    return h


def gh_meta_of(job):
    return {"title": job.get("title") or "ريل", "author": job.get("author") or "",
            "category": job.get("category") or "", "language": job.get("language") or "",
            "source": job.get("source") or "feed", "duration": job.get("duration") or 0,
            "rid": job.get("rid") or "", "url": job.get("url") or "",
            "jid": job.get("id") or ""}


def frame_stats(path):
    """(mean brightness 0-255, share of pixels that are not near-black) for an image or frame."""
    try:
        r = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-vf", "scale=8:8",
                            "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                           capture_output=True, timeout=40)
        px = list(r.stdout or b"")
        if px:
            return sum(px) / float(len(px)), sum(1 for v in px if v > 40) / float(len(px))
    except Exception:
        pass
    return -1.0, 0.0


def frame_mean(path):
    return frame_stats(path)[0]


def make_thumb(path, jid):
    """Grab the most visible frame, not just the first one: many reels open on black."""
    out = FILES / (jid + ".jpg")
    dur = 0.0
    try:
        p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=nw=1:nk=1", str(path)],
                           capture_output=True, timeout=40)
        dur = float((p.stdout or b"0").strip() or 0)
    except Exception:
        dur = 0.0
    if dur > 2.0:
        marks = [dur * f for f in (0.06, 0.18, 0.32, 0.48, 0.64, 0.8)]
    else:
        marks = [0.0, 0.3]
    best = None
    made = []
    for i, t in enumerate(marks):
        cand = FILES / ("%s.cand%d.jpg" % (jid, i))
        made.append(cand)
        try:
            subprocess.run(["ffmpeg", "-y", "-ss", "%.2f" % t, "-i", str(path), "-frames:v", "1",
                            "-vf", "scale=360:-2", "-q:v", "6", str(cand)],
                           capture_output=True, timeout=60)
        except Exception:
            continue
        if not cand.exists() or cand.stat().st_size == 0:
            continue
        m = frame_mean(cand)
        if best is None or m > best[0]:
            best = (m, cand)
        if m >= 78:
            break
    for c in made:
        if best and c == best[1]:
            continue
        try:
            c.unlink()
        except Exception:
            pass
    if not best:
        return None
    try:
        best[1].replace(out)
    except Exception:
        return None
    return out


def gh_upload(job, path, thumb_path=None):
    """Store one reel as a release asset in the private store repo."""
    if not gh_enabled():
        return None
    rid = job.get("rid") or job.get("id")
    tag = GH_TAG_PREFIX + str(rid)
    name = str(rid) + ".mp4"
    try:
        rel = None
        r = requests.get("%s/repos/%s/releases/tags/%s" % (GH_API, GH_REPO, tag),
                         headers=gh_headers(), timeout=30)
        if r.status_code == 200:
            rel = r.json()
            for a in rel.get("assets", []):
                if a.get("name") in (name, str(rid) + ".jpg"):
                    requests.delete("%s/repos/%s/releases/assets/%s" % (GH_API, GH_REPO, a["id"]),
                                    headers=gh_headers(), timeout=30)
            requests.patch("%s/repos/%s/releases/%s" % (GH_API, GH_REPO, rel["id"]),
                           headers=gh_headers(),
                           json={"body": json.dumps(gh_meta_of(job), ensure_ascii=False)},
                           timeout=30)
        else:
            r = requests.post("%s/repos/%s/releases" % (GH_API, GH_REPO), headers=gh_headers(),
                              json={"tag_name": tag,
                                    "name": (job.get("title") or "ريل")[:120],
                                    "body": json.dumps(gh_meta_of(job), ensure_ascii=False)},
                              timeout=60)
            if r.status_code == 422 and "empty" in (r.text or "").lower():
                try:
                    requests.put("%s/repos/%s/contents/README.md" % (GH_API, GH_REPO),
                                 headers=gh_headers(),
                                 json={"message": "init store",
                                       "content": "cmVlbHMgc3RvcmUK"}, timeout=30)
                except Exception:
                    pass
                r = requests.post("%s/repos/%s/releases" % (GH_API, GH_REPO), headers=gh_headers(),
                                  json={"tag_name": tag,
                                        "name": (job.get("title") or "ريل")[:120],
                                        "body": json.dumps(gh_meta_of(job), ensure_ascii=False)},
                                  timeout=60)
            if r.status_code not in (200, 201):
                return None
            rel = r.json()
        with open(path, "rb") as fh:
            up = requests.post("https://uploads.github.com/repos/%s/releases/%s/assets" % (GH_REPO, rel["id"]),
                               params={"name": name},
                               headers=gh_headers({"Content-Type": "video/mp4"}),
                               data=fh, timeout=GH_TIMEOUT)
        if up.status_code not in (200, 201):
            return None
        asset = up.json()
        stored = {"gh_release_id": rel["id"], "gh_asset_id": asset["id"], "gh_name": name,
                  "gh_bytes": asset.get("size") or 0}
        if thumb_path and Path(str(thumb_path)).exists():
            try:
                with open(str(thumb_path), "rb") as tf:
                    up2 = requests.post("https://uploads.github.com/repos/%s/releases/%s/assets" % (GH_REPO, rel["id"]),
                                        params={"name": str(rid) + ".jpg"},
                                        headers=gh_headers({"Content-Type": "image/jpeg"}),
                                        data=tf, timeout=60)
                if up2.status_code in (200, 201):
                    stored["gh_thumb_asset_id"] = up2.json()["id"]
            except Exception:
                pass
        return stored
    except Exception:
        return None


def gh_sync():
    """Rebuild the library from the store repo. Called on every boot."""
    if not gh_enabled():
        return 0
    added = 0
    page = 1
    while page <= 6:
        try:
            r = requests.get("%s/repos/%s/releases" % (GH_API, GH_REPO),
                             params={"per_page": 100, "page": page},
                             headers=gh_headers(), timeout=60)
        except Exception:
            break
        if r.status_code != 200:
            break
        rels = r.json()
        if not rels:
            break
        for rel in rels:
            tag = rel.get("tag_name") or ""
            if not tag.startswith(GH_TAG_PREFIX):
                continue
            assets = rel.get("assets") or []
            if not assets:
                continue
            try:
                meta = json.loads(rel.get("body") or "{}")
            except Exception:
                meta = {}
            a = assets[0]
            vid = None
            pic = None
            for cand in assets:
                if (cand.get("name") or "").lower().endswith(".jpg"):
                    pic = cand
                elif vid is None:
                    vid = cand
            if vid is None:
                continue
            a = vid
            rid = str(meta.get("rid") or tag[len(GH_TAG_PREFIX):])
            jid = str(meta.get("jid") or rid)
            with LOCK:
                job = JOBS.get(jid) or JOBS.get(rid)
                if job is None:
                    job = {"id": jid, "created": time.time()}
                    JOBS[jid] = job
                    added += 1
                job.update({
                    "url": meta.get("url") or job.get("url", ""),
                    "rid": rid,
                    "title": meta.get("title") or job.get("title") or "ريل",
                    "author": meta.get("author") or job.get("author", ""),
                    "category": meta.get("category") or job.get("category", ""),
                    "language": meta.get("language") or job.get("language", ""),
                    "source": meta.get("source") or job.get("source", "feed"),
                    "duration": meta.get("duration") or job.get("duration", 0),
                    "status": "done",
                    "progress": 100.0,
                    "bytes": a.get("size") or job.get("bytes") or 0,
                    "gh_asset_id": a["id"],
                    "gh_release_id": rel["id"],
                    "gh_name": a.get("name") or "",
                    "note": "",
                    "error": "",
                })
                if pic:
                    job["gh_thumb_asset_id"] = pic["id"]
                    job["thumb"] = "/t/" + jid
                f = job.get("file")
                if f and not Path(f).exists():
                    job["file"] = ""
        page += 1
    with LOCK:
        for j in JOBS.values():
            c = (j.get("category") or "").strip()
            if c and c not in CATEGORIES:
                CATEGORIES.append(c)
    save_state()
    return added


def gh_upload_thumb_only(job, jpg_path):
    """Attach a poster JPEG to an existing reel release."""
    if not gh_enabled():
        return None
    rid = str(job.get("rid") or job.get("id"))
    tag = GH_TAG_PREFIX + rid
    try:
        r = requests.get("%s/repos/%s/releases/tags/%s" % (GH_API, GH_REPO, tag),
                         headers=gh_headers(), timeout=30)
        if r.status_code != 200:
            return None
        rel = r.json()
        for a in rel.get("assets", []):
            if a.get("name") == rid + ".jpg":
                requests.delete("%s/repos/%s/releases/assets/%s" % (GH_API, GH_REPO, a["id"]),
                                headers=gh_headers(), timeout=30)
        with open(str(jpg_path), "rb") as fh:
            up = requests.post("https://uploads.github.com/repos/%s/releases/%s/assets" % (GH_REPO, rel["id"]),
                               params={"name": rid + ".jpg"},
                               headers=gh_headers({"Content-Type": "image/jpeg"}),
                               data=fh, timeout=90)
        if up.status_code in (200, 201):
            return up.json()["id"]
    except Exception:
        return None
    return None


def gh_fetch_to_file(job, dest):
    h = {"Authorization": "Bearer " + GH_TOKEN, "Accept": "application/octet-stream"}
    try:
        with requests.get("%s/repos/%s/releases/assets/%s" % (GH_API, GH_REPO, job["gh_asset_id"]),
                          headers=h, stream=True, timeout=GH_TIMEOUT, allow_redirects=True) as r:
            if r.status_code != 200:
                return False
            with open(str(dest), "wb") as fh:
                for chunk in r.iter_content(65536):
                    if chunk:
                        fh.write(chunk)
        return Path(str(dest)).exists() and Path(str(dest)).stat().st_size > 0
    except Exception:
        return False


def backfill_thumb(job):
    """Build a poster for a reel that was stored before posters existed."""
    if not gh_enabled() or not job.get("gh_asset_id") or job.get("gh_thumb_asset_id"):
        return False
    tmp = FILES / ("bf-" + str(job.get("id")) + ".mp4")
    try:
        if not gh_fetch_to_file(job, tmp):
            return False
        jpg = make_thumb(tmp, "bf-" + str(job.get("id")))
        if not jpg:
            return False
        asset = gh_upload_thumb_only(job, jpg)
        if asset:
            with LOCK:
                job["gh_thumb_asset_id"] = asset
                job["thumb"] = "/t/" + str(job.get("id"))
            save_state()
            return True
        return False
    finally:
        for p in (tmp, FILES / ("bf-" + str(job.get("id")) + ".jpg")):
            try:
                Path(p).unlink()
            except Exception:
                pass


def _gh_asset_to_file(asset_id, dest):
    h = {"Authorization": "Bearer " + GH_TOKEN, "Accept": "application/octet-stream"}
    try:
        with requests.get("%s/repos/%s/releases/assets/%s" % (GH_API, GH_REPO, asset_id),
                          headers=h, stream=True, timeout=GH_TIMEOUT, allow_redirects=True) as r:
            if r.status_code != 200:
                return False
            with open(dest, "wb") as f:
                for chunk in r.iter_content(65536):
                    if chunk:
                        f.write(chunk)
            return True
    except Exception:
        return False


def fix_dark_thumbs(limit=25):
    """Replace a poster that is essentially black with a real frame from the video."""
    fixed = 0
    for job in list(JOBS.values()):
        if fixed >= limit:
            return fixed
        if job.get("status") != "done" or not job.get("gh_asset_id") or not job.get("gh_thumb_asset_id"):
            continue
        jid = str(job.get("id"))
        probe = FILES / ("fx-%s.jpg" % jid)
        tmp = FILES / ("fx-%s.mp4" % jid)
        try:
            if not _gh_asset_to_file(job["gh_thumb_asset_id"], probe):
                continue
            pm, pb = frame_stats(probe)
            if pm >= 22 or pb >= 0.05:
                continue
            if not gh_fetch_to_file(job, tmp):
                continue
            jpg = make_thumb(tmp, "fx-" + jid)
            if not jpg:
                continue
            asset = gh_upload_thumb_only(job, jpg)
            if not asset:
                continue
            with LOCK:
                job["gh_thumb_asset_id"] = asset
                job["thumb"] = "/t/" + jid
                job["thumb_v"] = int(time.time())
            save_state()
            fixed += 1
        except Exception:
            continue
        finally:
            for p in (probe, tmp, FILES / ("fx-%s.jpg" % jid)):
                try:
                    Path(p).unlink()
                except Exception:
                    pass
    return fixed


def thumb_backfill_loop():
    time.sleep(20)
    while True:
        todo = None
        with LOCK:
            for j in JOBS.values():
                if j.get("status") == "done" and j.get("gh_asset_id") and not j.get("gh_thumb_asset_id"):
                    todo = j
                    break
        if todo is None:
            time.sleep(120)
            continue
        ok = backfill_thumb(todo)
        time.sleep(2 if ok else 15)


def gh_delete(job):
    """Remove the stored copy so a deleted reel does not come back on the next boot."""
    if not gh_enabled():
        return False
    rid = job.get("rid") or job.get("id")
    rel = job.get("gh_release_id")
    try:
        if rel:
            r = requests.delete("%s/repos/%s/releases/%s" % (GH_API, GH_REPO, rel),
                                headers=gh_headers(), timeout=60)
            return r.status_code in (200, 204)
        tag = GH_TAG_PREFIX + str(rid)
        r = requests.get("%s/repos/%s/releases/tags/%s" % (GH_API, GH_REPO, tag),
                         headers=gh_headers(), timeout=30)
        if r.status_code == 200:
            rel = r.json()["id"]
            r = requests.delete("%s/repos/%s/releases/%s" % (GH_API, GH_REPO, rel),
                                headers=gh_headers(), timeout=60)
            return r.status_code in (200, 204)
    except Exception:
        return False
    return False


def gh_stream(job, as_attachment=False, asset_key="gh_asset_id", content_type="video/mp4"):
    """Stream a stored reel through the app so the private repo stays private."""
    rng = request.headers.get("Range")
    h = {"Authorization": "Bearer " + GH_TOKEN, "Accept": "application/octet-stream"}
    if rng:
        h["Range"] = rng
    up = requests.get("%s/repos/%s/releases/assets/%s" % (GH_API, GH_REPO, job[asset_key]),
                      headers=h, stream=True, timeout=GH_TIMEOUT, allow_redirects=True)
    if up.status_code not in (200, 206):
        up.close()
        abort(502)
    headers = {"Content-Type": content_type,
               "Accept-Ranges": "bytes",
               "Cache-Control": "private, max-age=2592000"}
    for k in ("Content-Length", "Content-Range"):
        if up.headers.get(k):
            headers[k] = up.headers[k]
    if as_attachment:
        fname = job.get("filename") or job.get("gh_name") or "reel.mp4"
        headers["Content-Disposition"] = 'attachment; filename="%s"' % fname

    def gen():
        try:
            for chunk in up.iter_content(65536):
                if chunk:
                    yield chunk
        finally:
            up.close()

    return Response(gen(), status=up.status_code, headers=headers, direct_passthrough=True)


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
        rf = raw.get("refresh") or {}
        if isinstance(rf, dict):
            REFRESH.update({k: rf.get(k, REFRESH[k]) for k in REFRESH})
        raw = raw.get("jobs") or {}
    else:
        CATEGORIES = []
    if not CATEGORIES or all(c in LEGACY_CATEGORIES or c == "من الفيد" for c in CATEGORIES):
        CATEGORIES = list(DEFAULT_CATEGORIES)
    else:
        for c in DEFAULT_CATEGORIES:
            if c not in CATEGORIES:
                CATEGORIES.append(c)
    for jid, job in raw.items():
        if not isinstance(job, dict):
            continue
        if job.get("status") in ("downloading", "resolving"):
            job["status"] = "queued"
            job["progress"] = 0.0
            job["note"] = "resuming after restart"
        JOBS[jid] = job
    seen = {}
    for jid in list(JOBS.keys()):
        j = JOBS[jid]
        k = j.get("rid") or reel_id(j.get("url", ""))
        if not k:
            continue
        j["rid"] = k
        if k in seen:
            other = JOBS[seen[k]]
            keep, drop = (j, other) if (j.get("drive") or j.get("file")) and not (other.get("drive") or other.get("file")) else (other, j)
            JOBS[seen[k]] = keep
            if drop is not other or drop is not keep:
                JOBS.pop(drop["id"], None)
            seen[k] = keep["id"]
        else:
            seen[k] = jid


def retire_categories():
    """Move reels off a retired category instead of dropping them with it."""
    changed = False
    with LOCK:
        for c in RETIRED_CATEGORIES:
            if c in CATEGORIES:
                CATEGORIES.remove(c)
                changed = True
        for j in JOBS.values():
            if (j.get("category") or "") in RETIRED_CATEGORIES:
                j["category"] = ""
                changed = True
    if changed:
        save_state()
    return changed


def save_state():
    with LOCK:
        try:
            tmp = STATE_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps({"jobs": JOBS, "categories": CATEGORIES,
                                       "refresh": REFRESH}, ensure_ascii=False), "utf-8")
            tmp.replace(STATE_PATH)
            threading.Thread(target=gh_push_state, daemon=True).start()
        except Exception:
            pass

# ---------------------------------------------------------------- google drive
def drive_token():
    if GOOGLE_REFRESH_TOKEN:
        return GOOGLE_REFRESH_TOKEN
    try:
        return json.loads(DRIVE_TOKEN_PATH.read_text("utf-8")).get("refresh_token", "")
    except Exception:
        return ""


def drive_save_token(refresh_token):
    try:
        DRIVE_TOKEN_PATH.write_text(json.dumps({"refresh_token": refresh_token}), "utf-8")
    except Exception:
        pass


def drive_connected():
    return bool(drive_token() and GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET)


def drive_access():
    tok = drive_token()
    if not tok:
        return ""
    r = requests.post("https://oauth2.googleapis.com/token", data={
        "client_id": GOOGLE_CLIENT_ID, "client_secret": GOOGLE_CLIENT_SECRET,
        "refresh_token": tok, "grant_type": "refresh_token"}, timeout=25)
    if r.status_code != 200:
        return ""
    return r.json().get("access_token", "")


def drive_folder_id(access):
    if DRIVE_CACHE.get("folder"):
        return DRIVE_CACHE["folder"]
    q = ("name = '%s' and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
         % DRIVE_FOLDER)
    r = requests.get("https://www.googleapis.com/drive/v3/files",
                     params={"q": q, "fields": "files(id,name)"},
                     headers={"Authorization": "Bearer " + access}, timeout=25)
    files = (r.json() or {}).get("files") or []
    if files:
        DRIVE_CACHE["folder"] = files[0]["id"]
        return files[0]["id"]
    r = requests.post("https://www.googleapis.com/drive/v3/files",
                      json={"name": DRIVE_FOLDER, "mimeType": "application/vnd.google-apps.folder"},
                      headers={"Authorization": "Bearer " + access}, timeout=25)
    fid = (r.json() or {}).get("id", "")
    DRIVE_CACHE["folder"] = fid
    return fid


def drive_upload_file(path, name, mimetype="video/mp4"):
    access = drive_access()
    if not access:
        return None
    folder = drive_folder_id(access)
    meta = {"name": name, "parents": [folder]} if folder else {"name": name}
    body = (b"--reels\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
            + json.dumps(meta, ensure_ascii=False).encode() +
            b"\r\n--reels\r\nContent-Type: " + mimetype.encode() + b"\r\n\r\n")
    with open(path, "rb") as fh:
        body += fh.read()
    body += b"\r\n--reels--"
    r = requests.post("https://www.googleapis.com/upload/drive/v3/files",
                      params={"uploadType": "multipart", "fields": "id,webViewLink,name"},
                      data=body,
                      headers={"Authorization": "Bearer " + access,
                               "Content-Type": "multipart/related; boundary=reels"},
                      timeout=600)
    if r.status_code not in (200, 201):
        return None
    return r.json()


def drive_find_library(access):
    q = "name = '%s' and trashed = false" % LIBRARY_FILE
    r = requests.get("https://www.googleapis.com/drive/v3/files",
                     params={"q": q, "fields": "files(id,name)"},
                     headers={"Authorization": "Bearer " + access}, timeout=25)
    files = (r.json() or {}).get("files") or []
    return files[0]["id"] if files else ""


def drive_pull_library():
    global JOBS, CATEGORIES
    access = drive_access()
    if not access:
        return False
    fid = drive_find_library(access)
    if not fid:
        return False
    r = requests.get("https://www.googleapis.com/drive/v3/files/" + fid,
                     params={"alt": "media"}, headers={"Authorization": "Bearer " + access},
                     timeout=60)
    if r.status_code != 200:
        return False
    try:
        data = json.loads(r.text)
    except Exception:
        return False
    with LOCK:
        cats = [str(c) for c in (data.get("categories") or []) if str(c).strip()]
        if cats:
            CATEGORIES[:] = cats
        for jid, job in (data.get("jobs") or {}).items():
            if jid in JOBS:
                for k in ("category", "drive", "drive_link", "title", "thumb", "author"):
                    if job.get(k):
                        JOBS[jid][k] = job[k]
            else:
                job.setdefault("status", "done")
                job.setdefault("progress", 100.0)
                job["server_expired"] = True
                JOBS[jid] = job
    save_state()
    return True


def drive_push_library():
    access = drive_access()
    if not access:
        return False
    with LOCK:
        keep = {}
        for jid, job in JOBS.items():
            keep[jid] = {k: job.get(k) for k in
                         ("id", "url", "title", "author", "thumb", "duration", "category",
                          "bytes", "drive", "drive_link", "created", "finished", "source")}
        payload = {"categories": list(CATEGORIES), "jobs": keep,
                   "updated": time.time()}
    folder = drive_folder_id(access)
    meta = {"name": LIBRARY_FILE}
    if folder:
        meta["parents"] = [folder]
    boundary = "reelslib"
    body = (("--%s\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n" % boundary).encode()
            + json.dumps(meta, ensure_ascii=False).encode()
            + ("\r\n--%s\r\nContent-Type: application/json\r\n\r\n" % boundary).encode()
            + json.dumps(payload, ensure_ascii=False).encode()
            + ("\r\n--%s--" % boundary).encode())
    fid = drive_find_library(access)
    if fid:
        # updating: never resend parents, Google rejects parent changes on update
        meta = {"name": LIBRARY_FILE}
        body = (("--%s\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n" % boundary).encode()
                + json.dumps(meta, ensure_ascii=False).encode()
                + ("\r\n--%s\r\nContent-Type: application/json\r\n\r\n" % boundary).encode()
                + json.dumps(payload, ensure_ascii=False).encode()
                + ("\r\n--%s--" % boundary).encode())
        r = requests.patch("https://www.googleapis.com/upload/drive/v3/files/" + fid,
                           params={"uploadType": "multipart", "fields": "id"},
                           data=body,
                           headers={"Authorization": "Bearer " + access,
                                    "Content-Type": "multipart/related; boundary=" + boundary},
                           timeout=60)
    else:
        r = requests.post("https://www.googleapis.com/upload/drive/v3/files",
                          params={"uploadType": "multipart", "fields": "id"},
                          data=body,
                          headers={"Authorization": "Bearer " + access,
                                   "Content-Type": "multipart/related; boundary=" + boundary},
                          timeout=60)
    return r.status_code in (200, 201)


def drive_backup_job(job):
    f = job.get("file")
    if not f or not Path(f).exists() or not drive_connected():
        return
    try:
        res = drive_upload_file(f, job.get("filename") or (job["id"] + ".mp4"))
    except Exception:
        res = None
    with LOCK:
        if res and res.get("id"):
            job["drive"] = res["id"]
            job["drive_link"] = res.get("webViewLink", "")
            job["note"] = "محفوظ في درايف"
        else:
            job["note"] = "الرفع على درايف فشل"
    save_state()
    try:
        drive_push_library()
    except Exception:
        pass



def token_for(code):
    return hmac.new(APP_SECRET.encode(), ("v1:" + code).encode(), "sha256").hexdigest()


def is_authed():
    if request.cookies.get("rk") == token_for(ACCESS_CODE):
        return True
    key = request.headers.get("X-Api-Key", "")
    return bool(key) and hmac.compare_digest(key, ACCESS_CODE)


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
        proc = ytdlp(["--skip-download", "--no-warnings", "--print",
                      "%(.{id,title,uploader,channel,thumbnail,duration,webpage_url})j", url])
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


RID_RE = re.compile(r"(?:/reel/|/reels/|/videos/)(\d{8,25})|[?&]v=(\d{8,25})")


def reel_id(url):
    m = RID_RE.search(url or "")
    if not m:
        return ""
    return m.group(1) or m.group(2) or ""


def is_reel(u):
    # one rule for both the form and the ingest: anything we can pull an id out of is a reel,
    # whatever tracking parameters Facebook glued around it
    return (bool(reel_id(u)) or bool(REEL_RE.search(u))
            or "fb.watch" in u or "/share/" in u)

ENRICH_Q = Queue()
MAX_QUEUE = int(os.environ.get("MAX_QUEUE", "40"))
IDLE_KILL_SECONDS = int(os.environ.get("IDLE_KILL_SECONDS", "120"))
MAX_FILE_MB = int(os.environ.get("MAX_FILE_MB", "1000"))
MAX_HEIGHT = int(os.environ.get("MAX_HEIGHT", "720"))
MAX_DOWNLOAD_SECONDS = int(os.environ.get("MAX_DOWNLOAD_SECONDS", "900"))
ENRICH_WORKERS = max(1, int(os.environ.get("ENRICH_WORKERS", "2")))


def enrich_worker():
    while True:
        job = ENRICH_Q.get()
        try:
            enrich_job(job)
        except Exception:
            pass
        finally:
            ENRICH_Q.task_done()


def start_enrich_workers():
    for _ in range(ENRICH_WORKERS):
        threading.Thread(target=enrich_worker, daemon=True).start()


def normalise_lang(v):
    v = str(v or "").strip().lower().replace("_", "-")
    if not v:
        return ""
    if v.startswith("ar") or v in ("arabic", "العربية", "عربي"):
        return "ar"
    return v.split("-")[0][:8]


def enrich_job(job):
    try:
        meta = resolve_meta(job["url"])
    except Exception:
        meta = None
    if not meta:
        return
    preview_path = None
    src_thumb = (meta or {}).get("thumb") or ""
    if src_thumb and not str(job.get("thumb") or "").startswith("/t/"):
        try:
            r = requests.get(src_thumb, timeout=15,
                             headers={"User-Agent": "Mozilla/5.0 (compatible; reels/1.0)"})
            if r.status_code == 200 and r.content[:2] == b"\xff\xd8":
                cand = FILES / (job["id"] + ".preview.jpg")
                cand.write_bytes(r.content)
                # a black preview makes the card look broken, so keep it out of the grid
                cm, cb = frame_stats(cand)
                if cm >= 18 and cb >= 0.04:
                    preview_path = cand
                else:
                    try:
                        cand.unlink()
                    except Exception:
                        pass
        except Exception:
            preview_path = None
    with LOCK:
        if preview_path is not None:
            job["thumb_file"] = str(preview_path)
            job["thumb"] = "/t/" + job["id"]
            job["thumb_source"] = "preview"
        elif not job.get("thumb") and src_thumb:
            job["thumb"] = src_thumb
        if (job.get("title") or "") in ("", "reel"):
            job["title"] = meta.get("title") or job.get("title")
        if not job.get("author"):
            job["author"] = meta.get("author") or ""
        if not job.get("duration"):
            job["duration"] = meta.get("duration") or 0
    save_state()


def run_download(job):
    jid = job["id"]
    out_tmpl = str(FILES / (jid + ".%(ext)s"))
    fmt = "b[width<=%d]/hd/sd/bv*[width<=%d]+ba/b" % (MAX_HEIGHT, MAX_HEIGHT)
    cmd = ([sys.executable, "-m", "yt_dlp", "--no-warnings", "--no-playlist",
            "--socket-timeout", "20", "--retries", "5", "--fragment-retries", "5"] +
           ["-f", fmt,
            "--merge-output-format", "mp4", "-o", out_tmpl,
            "--newline", "--no-mtime", "-c", job["url"]])
    err_tail = ""
    last_line = [time.time()]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, bufsize=1)

        def pump():
            nonlocal err_tail
            for line in proc.stdout:
                last_line[0] = time.time()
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

        reader = threading.Thread(target=pump, daemon=True)
        reader.start()
        hard_deadline = time.time() + MAX_DOWNLOAD_SECONDS
        while proc.poll() is None:
            if time.time() - last_line[0] > IDLE_KILL_SECONDS:
                err_tail = "stalled: no output for %ds" % IDLE_KILL_SECONDS
                proc.kill()
                break
            if time.time() > hard_deadline:
                err_tail = "timeout: over %ds" % MAX_DOWNLOAD_SECONDS
                proc.kill()
                break
            time.sleep(1)
        try:
            proc.wait(timeout=15)
        except Exception:
            pass
        reader.join(timeout=5)
        code = proc.returncode if proc.returncode is not None else 1
    except Exception as exc:
        code = 1
        err_tail = str(exc)[:400]
    if code == 0:
        found = [p for p in FILES.glob(jid + ".*")
                 if p.suffix.lower() in (".mp4", ".mkv", ".webm", ".m4a", ".mp3")]
        found.sort(key=lambda p: p.stat().st_size, reverse=True)
        if found:
            path = found[0]
            if path.stat().st_size > MAX_FILE_MB * 1024 * 1024:
                for p in found:
                    try:
                        p.unlink()
                    except Exception:
                        pass
                with LOCK:
                    job.update({"status": "skipped", "progress": 0.0, "file": "", "bytes": 0,
                                "note": "الملف أكبر من %d ميجا" % MAX_FILE_MB, "error": ""})
                save_state()
                return
            safe = re.sub(r'[\\/:*?"<>|]+', " ", job.get("title") or "reel").strip()[:70] or "reel"
            with LOCK:
                job.update({"status": "done", "progress": 100.0, "file": str(path),
                            "filename": safe + path.suffix, "bytes": path.stat().st_size,
                            "finished": time.time(), "speed": "", "eta": "", "error": ""})
            save_state()
            thumb_path = make_thumb(path, jid)
            if thumb_path:
                with LOCK:
                    job["thumb"] = "/t/" + jid
                    job["thumb_file"] = str(thumb_path)
                save_state()
            else:
                existing = job.get("thumb_file")
                if existing and Path(str(existing)).exists():
                    thumb_path = Path(str(existing))
            stored = gh_upload(job, path, thumb_path)
            with LOCK:
                if stored:
                    job.update(stored)
                elif gh_enabled():
                    job["note"] = "اتحفظ على السيرفر بس مش اترفع على GitHub"
            save_state()
            threading.Thread(target=drive_backup_job, args=(job,), daemon=True).start()
            return
        err_tail = "download finished but no file was produced"
    low = (err_tail or "").lower()
    skipped = ("max-filesize" in low or "larger than max" in low or
               "requested format is not available" in low or
               "no video formats found" in low)
    with LOCK:
        if skipped:
            job["status"] = "skipped"
            job["note"] = "مفيش نسخة تحت %d ميجا و%dp" % (MAX_FILE_MB, MAX_HEIGHT)
            job["error"] = ""
        else:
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


def fair_evict_order():
    """Order finished reels for deletion so categories shrink together, not one at a time.

    Each step takes the oldest reel from whichever category is currently furthest above its
    own share (remaining / original), so five long Quran videos and two short comedy clips
    lose reels in proportion. A category holding its last reel is protected while any other
    category still has more than one, so nothing is emptied down to zero.
    """
    by_cat = {}
    for j in JOBS.values():
        if j.get("status") == "done" and not j.get("gh_asset_id"):
            by_cat.setdefault(j.get("category") or "", []).append(j)
    orig = {c: len(v) for c, v in by_cat.items()}
    for c in by_cat:
        by_cat[c].sort(key=lambda x: x.get("finished") or 0)
    order = []
    while True:
        live = [c for c, v in by_cat.items() if v]
        if not live:
            return order
        protected = set()
        if len(live) > 1:
            for c in live:
                if len(by_cat[c]) == 1 and any(len(by_cat[o]) > 1 for o in live if o != c):
                    protected.add(c)
        pool = [c for c in live if c not in protected] or live
        pool.sort(key=lambda k: (-(len(by_cat[k]) / float(orig[k])), -len(by_cat[k]),
                                 by_cat[k][0].get("finished") or 0))
        order.append(by_cat[pool[0]].pop(0))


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
                    if job.get("gh_asset_id"):
                        job.update({"file": "", "note": "النسخة المحلية اتمسحت، الفيديو محفوظ"})
                    elif job.get("drive"):
                        job.update({"file": "", "note": "النسخة المؤقتة اتمسحت، الفيديو في درايف"})
                    else:
                        job.update({"status": "expired", "file": "",
                                    "note": "deleted after retention window"})
                    changed = True
            total = 0
            for j in JOBS.values():
                f = j.get("file")
                if j.get("status") == "done" and not j.get("gh_asset_id") and f and Path(f).exists():
                    total += j.get("bytes", 0)
            if total > MAX_STORE_MB * 1024 * 1024:
                for job in fair_evict_order():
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


@app.get("/privacy")
def privacy():
    return render_template_string(
        "<html dir=rtl lang=ar><head><meta charset=utf-8><title>الخصوصية - ريلز</title>"
        "<style>body{background:#0E1B2B;color:#F7F3EA;font-family:system-ui,sans-serif;"
        "max-width:720px;margin:0 auto;padding:40px 20px;line-height:1.9}"
        "h1{color:#E4C55C;font-size:24px}h2{font-size:17px;margin-top:26px}</style></head><body>"
        "<h1>سياسة الخصوصية — ريلز</h1>"
        "<p>تطبيق ريلز أداة شخصية لعرض وتحميل مقاطع فيسبوك التي يختارها صاحب الحساب.</p>"
        "<h2>ما الذي نخزنه</h2>"
        "<p>روابط المقاطع، وعناوينها، وصورها المصغرة، والتصنيفات التي يضعها المستخدم، "
        "وملفات الفيديو التي حمّلها. تُخزّن هذه البيانات على خادم التطبيق، وإذا ربط المستخدم "
        "حساب جوجل تُنسخ إلى مجلد «ريلز» في Google Drive الخاص به.</p>"
        "<h2>صلاحية جوجل</h2>"
        "<p>يطلب التطبيق صلاحية drive.file فقط، وهي تسمح له بإنشاء الملفات التي يرفعها "
        "وقراءتها، ولا تسمح له بالوصول إلى أي ملف آخر في Drive المستخدم.</p>"
        "<h2>ما لا نفعله</h2>"
        "<p>لا نبيع البيانات ولا نشاركها مع أي طرف ثالث، ولا ننشر أي شيء على حسابات المستخدم.</p>"
        "<h2>الحذف</h2>"
        "<p>يمكن للمستخدم حذف أي فيديو من التطبيق في أي وقت، ويمكنه فصل جلسة جوجل من داخل التطبيق "
        "أو من إعدادات حساب جوجل.</p>"
        "<h2>التواصل</h2>"
        "<p>ahmed.faisal.fahmy@gmail.com</p>"
        "<p><a href='/' style='color:#E4C55C'>رجوع للتطبيق</a></p></body></html>")


STATIC_FILES = {
    "style.css": "text/css; charset=utf-8",
    "app.js": "application/javascript; charset=utf-8",
    "manifest.webmanifest": "application/manifest+json; charset=utf-8",
    "icon-192.png": "image/png",
    "icon-512.png": "image/png",
    "icon-180.png": "image/png",
    "icon-maskable-512.png": "image/png",
}


@app.get("/static/<path:name>")
def static_files(name):
    mime = STATIC_FILES.get(name)
    if not mime:
        abort(404)
    resp = send_from_directory(BASE_DIR, name, mimetype=mime)
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.get("/sw.js")
def service_worker():
    resp = send_from_directory(BASE_DIR, "sw.js", mimetype="application/javascript")
    resp.headers["Service-Worker-Allowed"] = "/"
    resp.headers["Cache-Control"] = "no-cache"
    return resp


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
        # every reel the library holds, newest first: no ceiling, the index never trims
        jobs = [public_job(j) for j in sorted(JOBS.values(), key=lambda x: x.get("created", 0), reverse=True)]
    return jsonify({"jobs": jobs, "categories": CATEGORIES,
                    "drive": {"connected": drive_connected(),
                              "ready": bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET)},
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
    skipped = 0
    dropped = 0
    with LOCK:
        active = sum(1 for j in JOBS.values() if j.get("status") in ("queued", "downloading"))
        room = max(0, MAX_QUEUE - active)
        existing = {}
        for j in JOBS.values():
            k = j.get("rid") or reel_id(j.get("url", ""))
            if k:
                existing[k] = j
        for it in (body.get("items") or []):
            if not isinstance(it, dict) or not it.get("url"):
                continue
            rid = reel_id(it["url"])
            if rid and rid in existing:
                skipped += 1
                continue
            if room <= 0:
                dropped += 1
                continue
            room -= 1
            jid = uuid.uuid4().hex[:12]
            job = {"id": jid, "url": it["url"], "title": it.get("title") or "reel",
                   "author": it.get("author") or "", "thumb": it.get("thumb") or "",
                   "duration": it.get("duration") or 0, "status": "queued",
                   "progress": 0.0, "created": time.time(), "bytes": 0, "file": "",
                   "error": "", "note": "", "category": it.get("category") or "",
                   "source": (it.get("source") or "link"),
                   "language": normalise_lang(it.get("language"))}
            job["rid"] = rid
            if rid:
                existing[rid] = job
            cat = job.get("category") or ""
            if cat and cat not in CATEGORIES:
                CATEGORIES.append(cat)
            JOBS[jid] = job
            created.append(job)
        for u in (body.get("urls") or []):
            u = normalise_url(u)
            if not u:
                continue
            rid = reel_id(u)
            if rid and rid in existing:
                skipped += 1
                continue
            if room <= 0:
                dropped += 1
                continue
            room -= 1
            jid = uuid.uuid4().hex[:12]
            job = {"id": jid, "url": u, "title": "reel", "author": "", "thumb": "",
                   "duration": 0, "status": "queued", "progress": 0.0,
                   "created": time.time(), "bytes": 0, "file": "", "error": "", "note": "",
                   "category": "", "source": "link", "rid": rid, "language": ""}
            if rid:
                existing[rid] = job
            JOBS[jid] = job
            created.append(job)
    save_state()
    for job in created:
        if not job.get("thumb"):
            ENRICH_Q.put(job)
    WAKE.set()
    return jsonify({"ok": True, "jobs": created, "skipped_duplicates": skipped,
                    "dropped_over_cap": dropped, "queue_cap": MAX_QUEUE})


def is_playable(job):
    if job.get("status") != "done":
        return False
    if job.get("gh_asset_id"):
        return True
    f = job.get("file")
    if not f:
        return False
    try:
        return Path(f).exists() and Path(f).stat().st_size > 0
    except Exception:
        return False


def public_job(job):
    j = dict(job)
    if not j.get("title"):
        j["title"] = "ريل"
    if gh_is_public() and job.get("gh_asset_id"):
        j["media_url"] = gh_direct_url(job, str(job.get("rid") or job.get("id")) + ".mp4")
        if job.get("gh_thumb_asset_id"):
            j["thumb_url"] = gh_direct_url(job, str(job.get("rid") or job.get("id")) + ".jpg")
            if job.get("thumb_v"):
                j["thumb_v"] = job["thumb_v"]
    ok = is_playable(job)
    j["playable"] = ok
    if j.get("thumb") and str(j["thumb"]).startswith("/t/") and not (job.get("gh_thumb_asset_id") or job.get("thumb_file")):
        j["thumb"] = ""
    if job.get("status") == "done" and not ok:
        j["status"] = "expired"
        j["note"] = j.get("note") or "الملف مش موجود على السيرفر"
    return j


@app.get("/api/jobs")
def api_jobs():
    require_auth()
    with LOCK:
        jobs = sorted(JOBS.values(), key=lambda x: x.get("created", 0), reverse=True)
        out = [public_job(j) for j in jobs]
    return jsonify({"jobs": out})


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
    if job and job.get("gh_asset_id"):
        gh_delete(job)
    save_state()
    return jsonify({"ok": True})


@app.delete("/api/jobs/all")
def api_jobs_clear_all():
    require_auth()
    body = request.get_json(silent=True) or {}
    wipe_drive = bool(body.get("drive"))
    removed_files = 0
    drive_ids = []
    gh_ids = []
    with LOCK:
        for job in JOBS.values():
            f = job.get("file")
            if f and Path(f).exists():
                try:
                    Path(f).unlink()
                    removed_files += 1
                except Exception:
                    pass
            if wipe_drive and job.get("drive"):
                drive_ids.append(job["drive"])
            if job.get("gh_asset_id"):
                gh_ids.append(dict(job))
        JOBS.clear()
    gh_removed = 0
    for job in gh_ids:
        if gh_delete(job):
            gh_removed += 1
    drive_removed = 0
    if wipe_drive and drive_ids:
        access = drive_access()
        if access:
            for fid in drive_ids:
                try:
                    r = requests.delete("https://www.googleapis.com/drive/v3/files/" + fid,
                                        headers={"Authorization": "Bearer " + access}, timeout=30)
                    if r.status_code in (200, 204):
                        drive_removed += 1
                except Exception:
                    pass
    save_state()
    if wipe_drive:
        try:
            drive_push_library()
        except Exception:
            pass
    return jsonify({"ok": True, "server_files_removed": removed_files,
                    "stored_removed": gh_removed, "drive_files_removed": drive_removed})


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


@app.post("/api/thumbs/fix")
def api_thumbs_fix():
    require_auth()
    body = request.get_json(silent=True) or {}
    limit = max(1, min(80, int(body.get("limit") or 25)))
    threading.Thread(target=fix_dark_thumbs, args=(limit,), daemon=True).start()
    return jsonify({"ok": True, "started": True, "limit": limit})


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
    if not is_playable(job):
        abort(404)
    f = job.get("file")
    if f and Path(f).exists():
        return send_file(f, conditional=True)
    if job.get("gh_asset_id"):
        return gh_stream(job, as_attachment=False)
    abort(404)


@app.get("/t/<jid>")
def thumb_inline(jid):
    require_auth()
    job = JOBS.get(jid) or {}
    tf = job.get("thumb_file")
    if tf and Path(tf).exists():
        return send_file(tf, mimetype="image/jpeg", conditional=True)
    pv = FILES / (jid + ".preview.jpg")
    if pv.exists():
        return send_file(str(pv), mimetype="image/jpeg", conditional=True)
    if job.get("gh_thumb_asset_id"):
        return gh_stream(job, asset_key="gh_thumb_asset_id", content_type="image/jpeg")
    abort(404)


@app.get("/d/<jid>")
def file_download(jid):
    require_auth()
    job = JOBS.get(jid) or {}
    if not is_playable(job):
        abort(404)
    f = job.get("file")
    if f and Path(f).exists():
        return send_file(f, as_attachment=True,
                         download_name=job.get("filename") or Path(f).name, conditional=True)
    if job.get("gh_asset_id"):
        return gh_stream(job, as_attachment=True)
    abort(404)


@app.post("/api/jobs/<jid>/language")
def api_job_language(jid):
    require_auth()
    body = request.get_json(silent=True) or {}
    with LOCK:
        job = JOBS.get(jid)
        if not job:
            return jsonify({"error": "no such job"}), 404
        job["language"] = normalise_lang(body.get("language"))
        job["updated"] = time.time()
    save_state()
    return jsonify({"ok": True, "language": job["language"]})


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


@app.get("/oauth/start")
def oauth_start():
    if not (GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET):
        return "Drive is not configured yet.", 503
    redirect_uri = (PUBLIC_URL or request.host_url.rstrip("/")) + "/oauth/callback"
    params = {
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": DRIVE_SCOPE,
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": token_for(ACCESS_CODE)[:32],
    }
    url = "https://accounts.google.com/o/oauth2/v2/auth?" + "&".join(
        "%s=%s" % (k, requests.utils.quote(str(v), safe="")) for k, v in params.items())
    return redirect(url)


@app.get("/oauth/callback")
def oauth_callback():
    err = request.args.get("error")
    if err:
        return render_template_string(
            "<h3 dir=rtl style='font-family:sans-serif'>مرفوض: {{e}}</h3>", e=err)
    code = request.args.get("code", "")
    redirect_uri = (PUBLIC_URL or request.host_url.rstrip("/")) + "/oauth/callback"
    r = requests.post("https://oauth2.googleapis.com/token", data={
        "code": code, "client_id": GOOGLE_CLIENT_ID, "client_secret": GOOGLE_CLIENT_SECRET,
        "redirect_uri": redirect_uri, "grant_type": "authorization_code"}, timeout=30)
    data = r.json() if r.content else {}
    rt = data.get("refresh_token", "")
    if not rt:
        return render_template_string(
            "<h3 dir=rtl style='font-family:sans-serif'>مفيش توكن. جرّب تاني من /oauth/start</h3>")
    drive_save_token(rt)
    try:
        drive_push_library()
    except Exception:
        pass
    return render_template_string(
        "<html dir=rtl><body style=\"background:#0E1B2B;color:#F7F3EA;font-family:sans-serif;"
        "display:flex;align-items:center;justify-content:center;height:100vh;margin:0\">"
        "<div style='text-align:center'><h2>تم ربط درايف ✅</h2>"
        "<p>الفيديوهات المحفوظة هتترفع على درايف وتفضل في المكتبة.</p>"
        "<a href='/' style='color:#E4C55C'>ارجع للتطبيق</a></div></body></html>")


@app.get("/api/drive")
def api_drive():
    require_auth()
    return jsonify({"connected": drive_connected(),
                    "ready": bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET)})


@app.delete("/api/drive")
def api_drive_disconnect():
    require_auth()
    try:
        DRIVE_TOKEN_PATH.unlink()
    except Exception:
        pass
    return jsonify({"ok": True})


@app.get("/api/drive/token")
def api_drive_token():
    require_auth()
    return jsonify({"refresh_token": drive_token()})


@app.post("/api/drive/sync")
def api_drive_sync():
    require_auth()
    ok = drive_push_library()
    return jsonify({"ok": bool(ok)})

@app.post("/api/refresh")
def api_refresh():
    require_auth()
    now = time.time()
    today = time.strftime("%Y-%m-%d", time.gmtime(now))
    with LOCK:
        if REFRESH.get("day") != today:
            REFRESH["day"] = today
            REFRESH["count"] = 0
        wait = REFRESH_COOLDOWN * 60 - (now - (REFRESH.get("requested_at") or 0))
        if wait > 0:
            return jsonify({"ok": False, "reason": "cooldown",
                            "wait_seconds": int(wait)}), 429
        if REFRESH.get("count", 0) >= REFRESH_DAILY_CAP:
            return jsonify({"ok": False, "reason": "daily_cap"}), 429
        REFRESH["requested_at"] = now
        REFRESH["count"] = REFRESH.get("count", 0) + 1
    save_state()
    return jsonify({"ok": True, "requested_at": REFRESH["requested_at"],
                    "left_today": REFRESH_DAILY_CAP - REFRESH["count"]})


@app.get("/api/refresh")
def api_refresh_status():
    require_auth()
    with LOCK:
        now = time.time()
        pending = (REFRESH.get("requested_at") or 0) > (REFRESH.get("last_at") or 0)
        wait = max(0, REFRESH_COOLDOWN * 60 - (now - (REFRESH.get("requested_at") or 0)))
        return jsonify({"pending": pending, "requested_at": REFRESH.get("requested_at"),
                        "last_at": REFRESH.get("last_at"), "wait_seconds": int(wait),
                        "left_today": max(0, REFRESH_DAILY_CAP - (REFRESH.get("count") or 0))})


@app.post("/api/refresh/ack")
def api_refresh_ack():
    require_auth()
    with LOCK:
        REFRESH["last_at"] = time.time()
        REFRESH["requested_at"] = 0
    save_state()
    return jsonify({"ok": True})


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
    try:
        gh_pull_state()
    except Exception:
        pass
    try:
        gh_sync()
    except Exception:
        pass
    try:
        retire_categories()
    except Exception:
        pass
    threading.Thread(target=worker_loop, daemon=True).start()
    threading.Thread(target=cleanup_loop, daemon=True).start()
    threading.Thread(target=keepalive_loop, daemon=True).start()
    start_enrich_workers()
    threading.Thread(target=thumb_backfill_loop, daemon=True).start()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), threaded=True)
else:
    load_state()
    try:
        gh_pull_state()
    except Exception:
        pass
    try:
        gh_sync()
    except Exception:
        pass
    try:
        retire_categories()
    except Exception:
        pass
    if drive_connected():
        try:
            drive_pull_library()
        except Exception:
            pass
    threading.Thread(target=worker_loop, daemon=True).start()
    threading.Thread(target=cleanup_loop, daemon=True).start()
    threading.Thread(target=keepalive_loop, daemon=True).start()
    start_enrich_workers()
    threading.Thread(target=thumb_backfill_loop, daemon=True).start()
