#!/usr/bin/env python3
"""
app.py -- the library app in your browser. Runs only on your Mac (http://127.0.0.1:8765).

    Double-click "Library App" in the project folder (or its icon in your Dock), or:
    python scripts/app.py              # starts the app and opens your browser
    python scripts/app.py --port 9000  # another port
    Stop it with the "Quit app" button in the page (or Ctrl+C in Terminal).

What you can do in it:
  Scan      run the club-ready check + drift (scan.py) and the Discogs ID pass
            (discogs_pass.py) on a folder, with a progress bar. Both only READ your music.
  Library   filter by club-ready, tempo drift, style, label, BPM, format, text; tick tracks
            and add them to playlists; open a track to see its problems and drift curve
  Playlists build, reorder, rename, delete; export to rekordbox XML (one or all, or
            "one playlist per style" from what you've filtered)
  Review    confirm Discogs IDs: verify, pick another candidate, type an ID, or mark "no match"

It reads library.db (filled by scan.py and discogs_pass.py). It never changes your music
files. Exports are written to reports/rekordbox/ and logged in reports/change_log.csv.

rekordbox: Preferences > View > Layout > tick "rekordbox xml", then Preferences > Advanced >
Database > rekordbox xml > Imported Library = the exported file. The playlists then show up
under "rekordbox xml" in the sidebar; drag them into your collection.
"""
import argparse
import collections
import hashlib
import shutil
import urllib.request
import glob
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from common import PROJECT_DIR, REPORTS_DIR, SCRIPT_DIR, log_change, nfc
import library_db as L
import rekordbox_xml
from tools import ffmpeg_problem

_tools = {"t": 0, "problem": None}


def tools_problem():
    if time.time() - _tools["t"] > 20:
        _tools["problem"], _tools["t"] = ffmpeg_problem(), time.time()
    return _tools["problem"]

WEB_DIR = os.path.join(SCRIPT_DIR, "web")


def code_version():
    """Fingerprint of the app's own code, so an old copy still running can be spotted and replaced."""
    h = hashlib.md5()
    # index.html is read fresh on every request, so only the Python files need a restart.
    for f in sorted(glob.glob(os.path.join(SCRIPT_DIR, "*.py"))):
        try:
            with open(f, "rb") as fh:
                h.update(fh.read())
        except OSError:
            pass
    return h.hexdigest()[:12]


CODE_VERSION = code_version()
EXPORT_DIR = os.path.join(REPORTS_DIR, "rekordbox")
_lock = threading.Lock()
USB_CSV = os.path.join(REPORTS_DIR, "dry_run_results_usb.csv")   # only ever read
_server = None


# --------------------------------------------------------------------------
# Background jobs: the same scripts you'd run in Terminal, run for you
# --------------------------------------------------------------------------

class Job:
    def __init__(self, kind, label, args):
        self.kind, self.label = kind, label
        self.cmd = [sys.executable, "-u"] + args
        if sys.platform == "darwin" and shutil.which("caffeinate"):
            self.cmd = ["caffeinate", "-i"] + self.cmd     # keep the Mac awake while it works
        self.lines = collections.deque(maxlen=300)
        self.done = self.total = 0
        self.stage = ""
        self.eta = ""
        self.status = "running"
        self.cancelled = False
        self.started, self.ended = time.time(), None
        env = dict(os.environ, PYTHONUNBUFFERED="1")
        self.proc = subprocess.Popen(self.cmd, cwd=PROJECT_DIR, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, text=True, bufsize=1, env=env,
                                     start_new_session=True)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.proc.stdout:
            line = line.rstrip()
            if not line:
                continue
            self.lines.append(line)
            m = re.search(r"\[(\d+)/(\d+)", line)
            if m:
                self.done, self.total = int(m.group(1)), int(m.group(2))
                e = re.search(r"~(\d+) min left", line)
                self.eta = f"about {e.group(1)} min left" if e else ""
            elif not line.startswith(" "):
                self.stage = line
                m = re.search(r"(\d+) to analyse", line)
                if m:
                    self.done, self.total = 0, int(m.group(1))
        rc = self.proc.wait()
        self.status = "cancelled" if self.cancelled else \
            ("finished" if rc == 0 else ("drive_lost" if rc == 2 and self.kind == "scan" else "failed"))
        self.ended = time.time()

    def cancel(self):
        if self.status == "running":
            self.cancelled = True
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)   # also stops the worker processes
            except Exception:  # noqa: BLE001
                self.proc.terminate()

    def info(self):
        return {"kind": self.kind, "label": self.label, "status": self.status, "done": self.done,
                "total": self.total, "stage": self.stage, "eta": self.eta,
                "elapsed": round((self.ended or time.time()) - self.started),
                "lines": list(self.lines)[-60:]}


_job = None


def start_job(kind, label, args):
    global _job
    if _job and _job.status == "running":
        raise RuntimeError(f"Already running: {_job.label}. Wait for it to finish or press Cancel.")
    _job = Job(kind, label, args)
    return _job


def folder_suggestions(db):
    out = []
    for r in db.execute("SELECT library, COUNT(*) n FROM releases WHERE missing=0 GROUP BY library ORDER BY n DESC"):
        if r["library"] and os.path.isdir(r["library"]):
            out.append({"path": r["library"], "note": f"{r['n']} releases in the app"})
    for v in sorted(glob.glob("/Volumes/*")):
        if os.path.isdir(v) and not os.path.islink(v) and v not in [o["path"] for o in out]:
            out.append({"path": v, "note": "drive"})
    test = os.path.join(PROJECT_DIR, "Test")
    if os.path.isdir(test) and test not in [o["path"] for o in out]:
        out.append({"path": test, "note": "test folder"})
    return out


def pick_folder():
    """Native macOS 'Choose a folder' window (runs on the Mac, so we get the real path)."""
    if sys.platform != "darwin":
        raise RuntimeError("The folder picker only works on the Mac. Type the path instead.")
    r = subprocess.run(["osascript", "-e",
                        'POSIX path of (choose folder with prompt "Choose a music folder")'],
                       capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        return None   # cancelled
    return r.stdout.strip().rstrip("/") or "/"

LIST_COLS = ("t.id, t.release_id, t.file, t.path, t.artist, t.title, t.album, t.genre, t.grouping, "
             "t.format, t.sample_rate, t.bit_depth, t.bitrate_kbps, t.duration_s, t.check_status, "
             "t.club, t.cdj, t.lossless_check, t.lufs, t.true_peak, t.bpm, t.tag_bpm, t.drift_class, "
             "t.grid_off_ms, t.jitter_ms, t.bpm_min, t.bpm_max, t.check_problems, t.drift_note, "
             "t.label AS tag_label, t.style_override, t.codec, "
             "t.key_camelot, t.key_name, t.key_source, t.tag_key, t.key_detected, t.energy, t.vocal, "
             "t.artwork, t.intro_s, t.intro_bars, t.outro_s, t.outro_bars, t.first_downbeat_s, "
             "r.name AS release_name, r.styles, r.label AS d_label, r.catalog, r.year AS d_year, "
             "r.verified, r.match_status, r.discogs_id, r.d_artist")


# ---------- playback: the browser plays these as they are; the rest goes through ffmpeg -> MP3
DIRECT_TYPES = {".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".mp4": "audio/mp4", ".aac": "audio/aac",
                ".wav": "audio/wav", ".wave": "audio/wav", ".flac": "audio/flac", ".ogg": "audio/ogg",
                ".opus": "audio/ogg"}


def stream_kind(t):
    """'direct' (browser plays the file itself, seeking is instant) or 'transcode' (AIFF, ALAC...)."""
    ext = os.path.splitext(t.get("path") or "")[1].lower()
    if ext in DIRECT_TYPES and (t.get("codec") or "").lower() != "alac":
        return "direct"
    return "transcode"


def rows(db, sql, args=()):
    return [dict(r) for r in db.execute(sql, args)]


class Handler(BaseHTTPRequestHandler):
    server_version = "LibraryApp/1"

    def log_message(self, fmt, *args):  # keep Terminal quiet
        pass

    # ---------- helpers
    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path):
        """The audio file as it is, with Range support so the browser can seek. Read only."""
        size = os.path.getsize(path)
        ctype = DIRECT_TYPES.get(os.path.splitext(path)[1].lower(), "application/octet-stream")
        start, end = 0, size - 1
        rng = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range") or "")
        if rng and (rng.group(1) or rng.group(2)):
            if rng.group(1):
                start = int(rng.group(1))
                end = min(int(rng.group(2)), size - 1) if rng.group(2) else size - 1
            else:
                start = max(0, size - int(rng.group(2)))
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        try:
            with open(path, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(256 * 1024, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass   # the browser stopped listening (seek / next track): fine

    def send_transcoded(self, path, at=0.0):
        """AIFF / ALAC etc: decode with ffmpeg into an MP3 stream on the fly. Nothing is written to disk."""
        cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-v", "error"]
        if at > 0:
            cmd += ["-ss", f"{at:.2f}"]
        cmd += ["-i", path, "-map", "0:a:0", "-vn", "-c:a", "libmp3lame", "-b:a", "320k", "-f", "mp3", "pipe:1"]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            while True:
                chunk = proc.stdout.read(64 * 1024)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            proc.kill()
            proc.wait()

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def fail(self, msg, code=400):
        self.send_json({"error": msg}, code)

    # ---------- GET
    def do_GET(self):
        u = urlparse(self.path)
        p = u.path
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if p in ("/", "/index.html"):
            with open(os.path.join(WEB_DIR, "index.html"), "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        db = L.connect()
        try:
            if p == "/api/library":
                tracks = rows(db, f"SELECT {LIST_COLS} FROM tracks t LEFT JOIN releases r ON r.id=t.release_id "
                                  "WHERE t.missing=0 ORDER BY r.name, t.file")
                for t in tracks:
                    t["style"], t["style_source"] = L.effective_style(t)
                    t["stream"] = stream_kind(t)
                self.send_json({"tracks": tracks, "target": _target(), "players": _players()})
            elif m := re.fullmatch(r"/api/audio/(\d+)", p):
                t = db.execute("SELECT path, codec FROM tracks WHERE id=?", (int(m.group(1)),)).fetchone()
                db.close()
                if not t or not os.path.exists(t["path"]):
                    return self.fail("file not found (drive not plugged in?)", 404)
                if stream_kind(dict(t)) == "direct" and q.get("mp3") != "1":
                    return self.send_file(t["path"])
                return self.send_transcoded(t["path"], float(q.get("t") or 0))
            elif m := re.fullmatch(r"/api/track/(\d+)", p):
                t = db.execute("SELECT t.*, r.name AS release_name, r.styles, r.discogs_url, r.verified, "
                               "r.discogs_id, r.label AS d_label "
                               "FROM tracks t LEFT JOIN releases r ON r.id=t.release_id WHERE t.id=?",
                               (int(m.group(1)),)).fetchone()
                if not t:
                    return self.fail("no such track", 404)
                d = dict(t)
                d.pop("check_raw", None)
                d["style"], d["style_source"] = L.effective_style(d)
                d["stream"] = stream_kind(d)
                d.pop("fingerprint", None)
                for k in ("drift_curve", "bpm_curve", "drift_regions", "waveform", "energy_detail"):
                    d[k] = json.loads(d[k]) if d.get(k) else None
                self.send_json(d)
            elif p == "/api/playlists":
                pls = rows(db, "SELECT * FROM playlists ORDER BY name COLLATE NOCASE")
                for pl in pls:
                    pl["track_ids"] = [r[0] for r in db.execute(
                        "SELECT track_id FROM playlist_tracks WHERE playlist_id=? ORDER BY pos", (pl["id"],))]
                self.send_json(pls)
            elif p == "/api/version":
                self.send_json({"version": CODE_VERSION, "on_disk": code_version()})
            elif p == "/api/job":
                self.send_json({"job": _job.info() if _job else None,
                                "folders": folder_suggestions(db),
                                "usb_csv": os.path.exists(USB_CSV),
                                "tools_problem": tools_problem()})
            elif p == "/api/releases":
                where = {"todo": "verified=0 AND missing=0",
                         "review": "verified=0 AND match_status='review' AND missing=0",
                         "matched": "verified=0 AND match_status='matched' AND missing=0",
                         "none": "verified=0 AND (match_status='none' OR match_status IS NULL) AND missing=0",
                         "verified": "verified=1 AND missing=0",
                         "all": "missing=0"}.get(q.get("status", "todo"), "verified=0")
                rs = rows(db, f"SELECT r.*, (SELECT COUNT(*) FROM tracks t WHERE t.release_id=r.id AND t.missing=0) "
                              f"AS n_tracks FROM releases r WHERE {where} ORDER BY "
                              f"CASE match_status WHEN 'review' THEN 0 WHEN 'matched' THEN 1 ELSE 2 END, name")
                for r in rs:
                    r["candidates"] = json.loads(r["candidates"]) if r.get("candidates") else []
                counts = {k: db.execute(f"SELECT COUNT(*) FROM releases WHERE {w}").fetchone()[0] for k, w in {
                    "review": "verified=0 AND match_status='review' AND missing=0",
                    "matched": "verified=0 AND match_status='matched' AND missing=0",
                    "none": "verified=0 AND (match_status='none' OR match_status IS NULL) AND missing=0",
                    "verified": "verified=1 AND missing=0"}.items()}
                self.send_json({"releases": rs, "counts": counts})
            else:
                self.fail("not found", 404)
        finally:
            db.close()

    # ---------- POST
    def do_POST(self):
        p = urlparse(self.path).path
        data = self.body()
        with _lock:
            db = L.connect()
            try:
                self._post(db, p, data)
            except Exception as e:  # noqa: BLE001
                self.fail(str(e), 500)
            finally:
                db.close()

    def _post(self, db, p, data):
        now = L.now()
        if p == "/api/pick_folder":
            try:
                return self.send_json({"path": pick_folder()})
            except Exception as e:  # noqa: BLE001
                return self.fail(str(e))
        if p in ("/api/job/scan", "/api/job/discogs"):
            folder = os.path.abspath(os.path.expanduser((data.get("folder") or "").strip()))
            if not data.get("folder") or not os.path.isdir(folder):
                return self.fail("That folder doesn't exist (is the drive plugged in?)")
            try:
                if p == "/api/job/scan":
                    _tools["t"] = 0
                    if tools_problem():
                        return self.fail(tools_problem())
                    args = [os.path.join(SCRIPT_DIR, "scan.py"), folder]
                    if not data.get("drift", True):
                        args.append("--no-drift")
                    job = start_job("scan", f"Check{' + drift' if data.get('drift', True) else ''}: {folder}", args)
                else:
                    args = [os.path.join(SCRIPT_DIR, "discogs_pass.py"), folder]
                    if data.get("usb_csv"):
                        args += ["--from-csv", USB_CSV]
                    if data.get("search"):
                        args.append("--search")
                    job = start_job("discogs", f"Discogs IDs: {folder}", args)
            except RuntimeError as e:
                return self.fail(str(e), 409)
            return self.send_json({"job": job.info()})
        if p == "/api/player":
            import check
            import scan
            target = (data.get("target") or "").strip()
            cfg = check.load_config()
            if target not in cfg["profiles"]:
                return self.fail("Unknown player")
            if _job and _job.status == "running":
                return self.fail("A scan is running. Change the player when it has finished (or after pressing Cancel).", 409)
            old = cfg["target"]
            tmp = check.PLAYER_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"target": target}, f)
            os.replace(tmp, check.PLAYER_PATH)
            cfg = check.load_config()
            before = dict(db.execute("SELECT id, club FROM tracks WHERE check_raw IS NOT NULL").fetchall())
            for row in db.execute("SELECT * FROM tracks WHERE check_raw IS NOT NULL").fetchall():
                scan.reevaluate(db, row, cfg)
            db.commit()
            after = dict(db.execute("SELECT id, club FROM tracks WHERE check_raw IS NOT NULL").fetchall())
            changed = sum(1 for k, v in after.items() if before.get(k) != v)
            log_change("app.py", "set target player", old, target, "WRITTEN", f"{changed} track verdict(s) changed")
            return self.send_json({"target": target, "changed": changed, "tracks": len(after)})
        if p == "/api/job/cancel":
            if _job:
                _job.cancel()
            return self.send_json({"ok": True})
        if p == "/api/shutdown":
            if _job:
                _job.cancel()
            self.send_json({"ok": True})
            threading.Thread(target=_server.shutdown, daemon=True).start()
            return
        if p == "/api/playlists":
            name = nfc((data.get("name") or "").strip())
            if not name:
                return self.fail("give the playlist a name")
            if db.execute("SELECT 1 FROM playlists WHERE name=?", (name,)).fetchone():
                return self.fail(f'there is already a playlist called "{name}"')
            cur = db.execute("INSERT INTO playlists (name, created, updated) VALUES (?,?,?)", (name, now, now))
            pid = cur.lastrowid
            self._add(db, pid, data.get("track_ids") or [])
            db.commit()
            return self.send_json({"id": pid})
        if m := re.fullmatch(r"/api/playlists/(\d+)/(add|remove|set|rename|delete)", p):
            pid, action = int(m.group(1)), m.group(2)
            if not db.execute("SELECT 1 FROM playlists WHERE id=?", (pid,)).fetchone():
                return self.fail("no such playlist", 404)
            ids = [int(x) for x in data.get("track_ids") or []]
            if action == "add":
                self._add(db, pid, ids)
            elif action == "remove":
                db.executemany("DELETE FROM playlist_tracks WHERE playlist_id=? AND track_id=?", [(pid, i) for i in ids])
            elif action == "set":  # new order
                db.execute("DELETE FROM playlist_tracks WHERE playlist_id=?", (pid,))
                db.executemany("INSERT OR IGNORE INTO playlist_tracks VALUES (?,?,?)",
                               [(pid, t, n) for n, t in enumerate(ids)])
            elif action == "rename":
                name = nfc((data.get("name") or "").strip())
                if not name or db.execute("SELECT 1 FROM playlists WHERE name=? AND id<>?", (name, pid)).fetchone():
                    return self.fail("that name is empty or already used")
                db.execute("UPDATE playlists SET name=? WHERE id=?", (name, pid))
            elif action == "delete":
                db.execute("DELETE FROM playlist_tracks WHERE playlist_id=?", (pid,))
                db.execute("DELETE FROM playlists WHERE id=?", (pid,))
            db.execute("UPDATE playlists SET updated=? WHERE id=?", (now, pid))
            db.commit()
            return self.send_json({"ok": True})
        if p == "/api/tracks/style":
            ids = [int(x) for x in data.get("track_ids") or []]
            style = nfc((data.get("style") or "").strip()) or None
            style = "; ".join(x.strip() for x in re.split(r"[;,]", style) if x.strip()) if style else None
            db.executemany("UPDATE tracks SET style_override=? WHERE id=?", [(style, i) for i in ids])
            db.commit()
            return self.send_json({"ok": True, "updated": len(ids)})
        if p == "/api/export":
            return self._export(db, data)
        if m := re.fullmatch(r"/api/releases/(\d+)/(verify|unverify|pick|nomatch)", p):
            rid, action = int(m.group(1)), m.group(2)
            r = db.execute("SELECT * FROM releases WHERE id=?", (rid,)).fetchone()
            if not r:
                return self.fail("no such release", 404)
            if action == "verify":
                if not r["discogs_id"]:
                    return self.fail("pick a Discogs release first")
                db.execute("UPDATE releases SET verified=1, match_status='matched' WHERE id=?", (rid,))
            elif action == "unverify":
                db.execute("UPDATE releases SET verified=0 WHERE id=?", (rid,))
            elif action == "nomatch":
                db.execute("""UPDATE releases SET discogs_id=NULL, master_id=NULL, styles=NULL, proposed_name=NULL,
                              match_status='none', match_source='manual', verified=1, discogs_updated=NULL,
                              match_notes='not on Discogs (your call)' WHERE id=?""", (rid,))
            elif action == "pick":
                did = data.get("discogs_id")
                did = re.search(r"\d+", str(did or ""))
                if not did:
                    return self.fail("enter a Discogs release number or link")
                from discogs_pass import fill_details
                try:
                    fill_details(db, rid, int(did.group(0)))
                except Exception as e:  # noqa: BLE001
                    return self.fail(f"couldn't fetch that release from Discogs: {e}")
                db.execute("UPDATE releases SET match_source='manual', match_status='matched', verified=1 WHERE id=?",
                           (rid,))
            db.commit()
            out = dict(db.execute("SELECT * FROM releases WHERE id=?", (rid,)).fetchone())
            out["candidates"] = json.loads(out["candidates"]) if out.get("candidates") else []
            return self.send_json(out)
        return self.fail("not found", 404)

    def _add(self, db, pid, ids):
        start = db.execute("SELECT COALESCE(MAX(pos), -1) + 1 FROM playlist_tracks WHERE playlist_id=?",
                           (pid,)).fetchone()[0]
        n = 0
        for t in ids:
            cur = db.execute("INSERT OR IGNORE INTO playlist_tracks VALUES (?,?,?)", (pid, int(t), start + n))
            n += cur.rowcount

    def _export(self, db, data):
        """data: {playlist_ids: [...]} and/or {by_style: {track_ids: [...], folder: "By style"}}"""
        lists = []
        for pid in data.get("playlist_ids") or []:
            pl = db.execute("SELECT * FROM playlists WHERE id=?", (int(pid),)).fetchone()
            if pl:
                ids = [r[0] for r in db.execute(
                    "SELECT track_id FROM playlist_tracks WHERE playlist_id=? ORDER BY pos", (pl["id"],))]
                lists.append((None, pl["name"], ids))
        bs = data.get("by_style")
        if bs and bs.get("track_ids"):
            folder = (bs.get("folder") or "By style").strip()
            groups = {}
            for r in db.execute("SELECT t.*, r.styles, r.discogs_id, r.label AS d_label FROM tracks t LEFT JOIN releases r "
                                "ON r.id=t.release_id WHERE t.id IN (%s)" % ",".join("?" * len(bs["track_ids"])),
                                [int(i) for i in bs["track_ids"]]):
                styles = L.effective_style(dict(r))[0]
                for s in [x.strip() for x in re.split(r"[;,/]", styles) if x.strip()] or ["(no style)"]:
                    groups.setdefault(s, []).append(r["id"])
            for s in sorted(groups, key=str.lower):
                lists.append((folder, s, groups[s]))
        if not lists:
            return self.fail("nothing to export: pick a playlist, or filter some tracks")
        all_ids = sorted({i for _, _, ids in lists for i in ids})
        tracks = {r["id"]: dict(r) for r in db.execute(
            "SELECT t.*, r.styles, r.discogs_id, r.label AS d_label, r.year AS d_year, r.d_artist, r.d_title "
            "FROM tracks t LEFT JOIN releases r ON r.id=t.release_id WHERE t.id IN (%s)" % ",".join("?" * len(all_ids)),
            all_ids)} if all_ids else {}
        for t in tracks.values():
            t["style"] = L.effective_style(t)[0]
        name = data.get("filename") or (lists[0][1] if len(lists) == 1 else "playlists")
        safe = re.sub(r"[^\w\- ]+", "", nfc(name)).strip().replace(" ", "_")[:50] or "playlists"
        os.makedirs(EXPORT_DIR, exist_ok=True)
        out = os.path.join(EXPORT_DIR, f"{datetime.now():%Y%m%d-%H%M%S}_{safe}.xml")
        info = rekordbox_xml.write(out, tracks, lists, comments=bool(data.get("comments")),
                                   cues=bool(data.get("cues")))
        log_change("app.py", "export rekordbox xml", f"{len(lists)} playlist(s), {len(all_ids)} track(s)", out, "WRITTEN",
                   "; ".join(n for _, n, _ in lists)[:500])
        return self.send_json({"path": out, **info})


def _target():
    try:
        import check
        return check.load_config()["target"]
    except Exception:  # noqa: BLE001
        return ""


def _players():
    try:
        import check
        return {k: {"formats": v.get("formats", []), "sample_rates": v.get("sample_rates", []),
                    "bit_depths": v.get("bit_depths", [])} for k, v in sorted(check.load_config()["profiles"].items())}
    except Exception:  # noqa: BLE001
        return {}


def _get(url, timeout=2):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def replace_old_copy(url, port):
    """
    The app is already running. If it's an older version of the code (an update was installed
    since it started) and it isn't busy with a scan, stop it and start this one instead.
    Returns the new server, or None to keep the running one.
    """
    try:
        old = _get(url + "api/version").get("version")
    except Exception:  # noqa: BLE001  (404 = a version from before this check existed)
        old = None
    if old == CODE_VERSION:
        return None
    try:
        job = _get(url + "api/job").get("job") or {}
        if job.get("status") == "running":
            print("An older version is running a scan: leaving it alone. Restart the app after the scan.")
            return None
        req = urllib.request.Request(url + "api/shutdown", data=b"{}", method="POST",
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=3).read()
    except Exception:  # noqa: BLE001
        return None
    for _ in range(40):
        time.sleep(0.25)
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        except OSError:
            continue
        print("Replaced the older running copy with the updated app.")
        return srv
    return None


def main():
    ap = argparse.ArgumentParser(description="Library app in your browser.")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()
    if not os.path.exists(L.DB_PATH):
        print("No library.db yet - run scan.py first (see README). Starting anyway with an empty library.")
    L.connect().close()
    global _server
    url = f"http://127.0.0.1:{args.port}/"
    try:
        srv = _server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    except OSError:
        srv = replace_old_copy(url, args.port)
        if srv is None:
            # Already running this version (or busy with a scan): just open the page.
            print(f"The app is already running - opening {url}")
            if not args.no_browser:
                webbrowser.open(url)
            return 0
        _server = srv
    print(f"Library app running at {url}  (Ctrl+C to stop)")
    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    if _job:
        _job.cancel()


if __name__ == "__main__":
    sys.exit(main())
