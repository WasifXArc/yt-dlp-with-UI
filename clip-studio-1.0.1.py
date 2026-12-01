#!/usr/bin/env python3
"""Clip Studio: preview a YouTube video, pick in/out points visually, download just that clip (yt-dlp + FFmpeg).
Run:  python clip_studio.py     Needs: yt-dlp and ffmpeg on PATH."""
import ctypes, json, os, re, shutil, subprocess, tempfile, threading, time, uuid, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

NOWIN = 0x08000000 if os.name == "nt" else 0
JOBS, PING = {}, [0.0]
YTDLP_UPDATE_DONE = threading.Event()
DEFAULT_DIR = "D:\\" if os.name == "nt" else os.path.join(os.path.expanduser("~"), "Downloads", "Clips")

def update_ytdlp():
    try:
        if shutil.which("yt-dlp"):
            p = subprocess.run(["yt-dlp", "-U"], capture_output=True, text=True, encoding="utf-8",
                               errors="replace", creationflags=NOWIN)
            if p.returncode:
                details = (p.stderr or p.stdout).strip().splitlines()
                print("yt-dlp auto-update failed: %s" % (details[-1] if details else "unknown error"))
    except Exception as ex:
        print("yt-dlp auto-update failed: %s" % ex)
    finally:
        YTDLP_UPDATE_DONE.set()

def info(url):
    YTDLP_UPDATE_DONE.wait()
    p = subprocess.run(["yt-dlp", "-J", "--no-playlist", "--no-warnings", url], capture_output=True,
                       text=True, encoding="utf-8", errors="replace", creationflags=NOWIN)
    if p.returncode:
        err = [l for l in p.stderr.splitlines() if l.strip()]
        raise RuntimeError(err[-1] if err else "yt-dlp failed")
    d = json.loads(p.stdout)
    hs = sorted({f["height"] for f in d.get("formats", []) if f.get("height") and f.get("vcodec") not in (None, "none")}, reverse=True)
    return {"id": d.get("id"), "title": d.get("title"), "duration": d.get("duration") or 0,
            "channel": d.get("uploader"), "heights": hs, "live": bool(d.get("is_live"))}

def tag(t):
    t = int(t); return "%02dh%02dm%02ds" % (t // 3600, t % 3600 // 60, t % 60)

def stop_proc(proc):
    if not proc or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=2)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=2)
        except Exception:
            pass

def run_job(jid, o):
    j = JOBS[jid]
    tmp, temp_dir = "", None
    proc_ref = [None]
    j["_stop"] = lambda: stop_proc(proc_ref[0])
    try:
        YTDLP_UPDATE_DONE.wait()
        if j.get("cancelled"):
            j["state"] = "cancelled"
            j["status"] = "Download cancelled."
            return
        s, e, h = float(o["start"]), float(o["end"]), o.get("height")
        folder = o.get("dir") or DEFAULT_DIR
        os.makedirs(folder, exist_ok=True)
        tmp = os.path.join(tempfile.gettempdir(), "clip_%s.txt" % jid)
        out = os.path.join(folder, "%%(title).80s [%s-%s].%%(ext)s" % (tag(s), tag(e)))
        hybrid = bool(o.get("fast") and not o.get("live") and 0 < float(o.get("duration") or 0) <= 900)
        temp_dir = tempfile.mkdtemp(prefix="clip_%s_" % jid) if hybrid else None
        temp_input = ""
        cmd = ["yt-dlp", "--no-playlist", "--newline", "--progress", "--no-colors",
               "-o", out, "--print-to-file", "after_move:filepath", tmp]
        if not hybrid:
            cmd += ["--download-sections", "*%.2f-%.2f" % (s, e),
                    "--downloader-args", "ffmpeg_i:-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 -rw_timeout 15000000"]
        else:
            cmd[cmd.index("-o") + 1] = os.path.join(temp_dir, "%%(title).80s [%s-%s].%%(ext)s" % (tag(s), tag(e)))
        if o.get("audio"):
            cmd += ["-f", "ba/b", "-x", "--audio-format", "mp3"]
        else:
            cap = "[height<=%s]" % h if h else ""
            f = "bv*%s[vcodec^=avc1]+ba[ext=m4a]/bv*%s+ba/b%s" % (cap, cap, cap) if o.get("h264") else "bv*%s+ba/b%s" % (cap, cap)
            cmd += ["-f", f, "--merge-output-format", "mp4"]
        if o.get("fast"):
            cmd += ["-N", "8"]
        cmd.append(o["url"])
        last_ffmpeg_size, last_ffmpeg_update = 0, time.time()
        clip_duration = max(e - s, 0.1)
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                             errors="replace", bufsize=1, creationflags=NOWIN)
        proc_ref[0] = p
        for line in p.stdout:
            if j.get("cancelled"):
                break
            line = line.strip()
            match = re.search(r"(\d+(?:\.\d+)?)%\s+of\s+(~\s*[\d.]+\s*\w+|[\d.]+\s*\w+|Unknown)\s+at\s+([\d.]+\s*\w+/s)\s+ETA\s+(\S+)", line)
            if match:
                j["pct"] = float(match.group(1))
                j["total"] = re.sub(r"^~\s*", "~", match.group(2).strip())
                j["speed"], j["eta"] = match.group(3).strip(), match.group(4).strip()
                j["status"] = "Downloading: %.0f%% • %s • %s • ETA %s" % (j["pct"], j["speed"], j["total"], j["eta"])
            elif line.startswith("[download]") and "%" in line:
                pct = re.search(r"(\d+(?:\.\d+)?)%", line)
                tot = re.search(r"of\s+(~\s*[\d.]+\s*\w+|[\d.]+\s*\w+)", line)
                if tot:
                    j["total"] = re.sub(r"^~\s*", "~", tot.group(1).strip())
                if pct:
                    j["pct"] = float(pct.group(1))
                    j["status"] = ("Downloading: %.0f%% • %s" % (j["pct"], j["total"])) if j.get("total") else ("Downloading: %.0f%%" % j["pct"])
            ffmpeg = re.search(r"size=\s*(\d+)\s*kB\s+time=(\d+):(\d+):([\d.]+)\s+bitrate=\s*([\d.]+)\s*kbits/s", line)
            if ffmpeg:
                total_size = int(ffmpeg.group(1)) * 1024
                elapsed = int(ffmpeg.group(2)) * 3600 + int(ffmpeg.group(3)) * 60 + float(ffmpeg.group(4))
                now = time.time()
                speed = (total_size - last_ffmpeg_size) / max(now - last_ffmpeg_update, 0.1)
                last_ffmpeg_size, last_ffmpeg_update = total_size, now
                j["pct"] = min(99, elapsed / clip_duration * 100)
                j["speed"] = "%.2f MB/s" % (max(0, speed) / 1000000)
                j["total"] = "%.2f MB" % (total_size / 1000000)
                j["status"] = "Downloading: %.0f%% • %s • %s • clip %s/%s" % (
                    j["pct"], j["speed"], j["total"], tag(elapsed), tag(clip_duration))
            elif line:
                j["last"] = line
        p.wait()
        proc_ref[0] = None
        if j.get("cancelled"):
            j["state"] = "cancelled"
            j["status"] = "Download cancelled."
            return
        if p.returncode == 0:
            try:
                temp_input = open(tmp, encoding="utf-8").read().strip().splitlines()[-1]
            except (OSError, IndexError):
                raise RuntimeError("yt-dlp finished without reporting the downloaded file.")
            if hybrid:
                target = os.path.join(folder, os.path.basename(temp_input))
                j["status"], j["pct"] = "Trimming clip…", None
                trim = ["ffmpeg", "-y"]
                if not o.get("accurate"):
                    trim += ["-ss", "%.3f" % s, "-to", "%.3f" % e, "-i", temp_input]
                else:
                    trim += ["-i", temp_input, "-ss", "%.3f" % s, "-to", "%.3f" % e]
                trim += ["-c", "copy"] if not o.get("accurate") else (
                    ["-c:a", "libmp3lame", "-q:a", "2"] if o.get("audio") else
                    ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-c:a", "aac", "-b:a", "192k"])
                trim += ["-stats_period", "1", target]
                j["status"] = "Trimming clip…"
                proc = subprocess.Popen(trim, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                        bufsize=0, creationflags=NOWIN)
                proc_ref[0] = proc
                pending = b""
                previous_size, previous_time = 0, time.time()
                for chunk in iter(lambda: proc.stderr.read(1), b""):
                    if j.get("cancelled"):
                        break
                    if chunk not in (b"\r", b"\n"):
                        pending += chunk
                        continue
                    line, pending = pending.decode("utf-8", "replace"), b""
                    tm = re.search(r"time=(\d+):(\d+):([\d.]+)", line)
                    size = re.search(r"size=\s*(\d+)\s*kB", line)
                    if tm:
                        elapsed = int(tm.group(1)) * 3600 + int(tm.group(2)) * 60 + float(tm.group(3))
                        j["pct"] = min(99, elapsed / max(e - s, 0.1) * 100)
                        now = time.time()
                        speed = ((int(size.group(1)) * 1024 - previous_size) / max(now - previous_time, 0.1)
                                 if size else 0)
                        if size:
                            previous_size, previous_time = int(size.group(1)) * 1024, now
                        j["speed"] = "%.2f MB/s" % (max(0, speed) / 1000000)
                        j["status"] = "Trimming clip: %.0f%% • %s • clip %s/%s" % (
                            j["pct"], j["speed"], tag(elapsed), tag(e - s))
                if pending and not j.get("cancelled"):
                    j["last"] = pending.decode("utf-8", "replace").strip()
                proc.wait()
                proc_ref[0] = None
                if j.get("cancelled"):
                    try:
                        if os.path.exists(target):
                            os.remove(target)
                    except OSError:
                        pass
                    j["state"] = "cancelled"
                    j["status"] = "Download cancelled."
                    return
                if proc.returncode:
                    raise RuntimeError(j.get("last") or "FFmpeg could not trim the downloaded video.")
                os.remove(temp_input)
            j["file"] = target if hybrid else temp_input
            size = os.path.getsize(j["file"])
            j["state"], j["pct"] = "done", 100
            j["total"] = "%.2f MB" % (size / 1000000)
            j["status"] = "Download complete! · %.2f MB" % (size / 1000000)
        else:
            j["state"], j["error"] = "error", j.get("last", "Download failed")
    except Exception as ex:
        if j.get("cancelled"):
            j["state"] = "cancelled"
            j["status"] = "Download cancelled."
        else:
            j["state"], j["error"] = "error", str(ex)
    finally:
        j["_stop"] = None
        try:
            if tmp: os.remove(tmp)
        except OSError:
            pass
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)

def fix_path():
    """Add winget install folders to this process's PATH so new tools work without a restart."""
    base = os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet")
    dirs = [os.path.join(base, "Links")]
    pk = os.path.join(base, "Packages")
    if os.path.isdir(pk):
        for root, _, files in os.walk(pk):
            if "ffmpeg.exe" in files or "yt-dlp.exe" in files:
                dirs.append(root)
    for d in dirs:
        if os.path.isdir(d) and d.lower() not in os.environ["PATH"].lower():
            os.environ["PATH"] = d + os.pathsep + os.environ["PATH"]

def run_install(jid, tools):
    j = JOBS[jid]
    ids = {"yt-dlp": "yt-dlp.yt-dlp", "ffmpeg": "Gyan.FFmpeg"}
    try:
        if not shutil.which("winget"):
            raise RuntimeError("winget isn't available on this PC. Install App Installer from the Microsoft Store, then try again.")
        if not isinstance(tools, list) or not tools or any(t not in ids for t in tools):
            raise RuntimeError("No valid tools were selected for installation.")
        for n, t in enumerate(tools, 1):
            j["step"] = "Installing %s (%d of %d)…" % ("FFmpeg" if t == "ffmpeg" else t, n, len(tools))
            p = subprocess.Popen(["winget", "install", "-e", "--id", ids[t], "--silent",
                                  "--accept-source-agreements", "--accept-package-agreements"],
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                 encoding="utf-8", errors="replace", creationflags=NOWIN)
            p.communicate()
            fix_path()
            if not shutil.which(t):
                raise RuntimeError("%s didn't install. Run the command below in PowerShell, then reopen the app." % t)
        j["state"] = "done"
    except Exception as ex:
        j["state"], j["error"] = "error", str(ex)

def serialize_job(jid):
    j = JOBS.get(jid)
    if not j:
        return {"state": "error", "error": "Unknown job"}
    return {k: v for k, v in j.items() if not k.startswith("_")}

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def send(self, obj, code=200, ctype="application/json"):
        b = obj.encode() if isinstance(obj, str) else json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(b)))
        self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/": return self.send(PAGE, ctype="text/html; charset=utf-8")
        if u.path == "/api/ping": PING[0] = time.time(); return self.send({"ok": 1})
        if u.path == "/api/status":
            fix_path()
            return self.send({"ytdlp": bool(shutil.which("yt-dlp")), "ffmpeg": bool(shutil.which("ffmpeg")), "dir": DEFAULT_DIR})
        if u.path == "/api/browse":
            path = os.path.abspath(os.path.expanduser(parse_qs(u.query).get("path", [DEFAULT_DIR])[0]))
            if not os.path.isdir(path): return self.send({"error": "That folder does not exist."}, 400)
            try:
                folders = sorted((entry.name for entry in os.scandir(path) if entry.is_dir()), key=str.casefold)
                if os.name == "nt":
                    mask = ctypes.windll.kernel32.GetLogicalDrives()
                    roots = [chr(65 + i) + ":\\" for i in range(26) if mask & (1 << i)]
                else:
                    roots = [os.path.abspath(os.sep)]
                parent = os.path.dirname(path) or path
                return self.send({"path": path, "parent": parent, "folders": folders, "roots": roots})
            except OSError as ex:
                return self.send({"error": str(ex)}, 400)
        if u.path == "/api/suggest":
            partial = os.path.expanduser(parse_qs(u.query).get("path", [""])[0])
            parent, prefix = os.path.split(partial)
            parent = os.path.abspath(parent or os.curdir)
            if not os.path.isdir(parent): return self.send({"suggestions": []})
            try:
                suggestions = sorted((os.path.join(parent, entry.name) for entry in os.scandir(parent)
                                      if entry.is_dir() and entry.name.casefold().startswith(prefix.casefold())),
                                     key=str.casefold)[:12]
                return self.send({"suggestions": suggestions})
            except OSError as ex:
                return self.send({"error": str(ex)}, 400)
        if u.path == "/api/job": return self.send(serialize_job(parse_qs(u.query).get("id", [""])[0]))
        self.send({"error": "not found"}, 404)
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        try:
            if self.path == "/api/info": return self.send(info(body["url"]))
            if self.path == "/api/download":
                jid = uuid.uuid4().hex[:8]
                JOBS[jid] = {"state": "running", "pct": None, "speed": "", "eta": "", "total": "", "status": "Starting…", "file": "", "error": "", "cancelled": False}
                threading.Thread(target=run_job, args=(jid, body), daemon=True).start()
                return self.send({"id": jid})
            if self.path == "/api/cancel":
                jid = body.get("id", "")
                j = JOBS.get(jid)
                if not j:
                    return self.send({"error": "Unknown job"}, 404)
                j["cancelled"] = True
                j["status"] = "Cancelling…"
                stop_fn = j.get("_stop")
                if callable(stop_fn):
                    stop_fn()
                return self.send({"ok": 1})
            if self.path == "/api/mkdir":
                parent = os.path.abspath(os.path.expanduser(body.get("path", DEFAULT_DIR)))
                name = body.get("name", "").strip()
                if not os.path.isdir(parent): return self.send({"error": "That folder does not exist."}, 400)
                if not name or name in (".", "..") or os.path.basename(name) != name:
                    return self.send({"error": "Enter a valid folder name."}, 400)
                os.mkdir(os.path.join(parent, name))
                return self.send({"ok": 1})
            if self.path == "/api/install":
                jid = uuid.uuid4().hex[:8]
                JOBS[jid] = {"state": "running", "step": "Starting…", "error": ""}
                threading.Thread(target=run_install, args=(jid, body.get("tools", [])), daemon=True).start()
                return self.send({"id": jid})
            if self.path == "/api/open":
                p = body.get("path", "")
                if os.name == "nt":
                    if os.path.isfile(p): subprocess.Popen(["explorer", "/select,", p])
                    else: os.startfile(p)
                return self.send({"ok": 1})
        except Exception as ex:
            return self.send({"error": str(ex)}, 400)
        self.send({"error": "not found"}, 404)

def watchdog():
    while True:
        time.sleep(5)
        busy = any(j["state"] == "running" for j in JOBS.values())
        if PING[0] and time.time() - PING[0] > 180 and not busy: os._exit(0)

def launch(url):
    cands = [r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe", r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe",
             r"%ProgramFiles%\Google\Chrome\Application\chrome.exe", r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
             r"%LocalAppData%\Google\Chrome\Application\chrome.exe"]
    for c in map(os.path.expandvars, cands):
        if os.path.exists(c):
            subprocess.Popen([c, "--app=" + url, "--window-size=1320,860"]); return
    webbrowser.open(url)

def main():
    fix_path()
    threading.Thread(target=update_ytdlp, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    url = "http://localhost:%d/" % srv.server_address[1]
    threading.Thread(target=watchdog, daemon=True).start()
    threading.Timer(0.4, launch, args=(url,)).start()
    print("Clip Studio running at", url, "(close the window to quit)")
    try: srv.serve_forever()
    except KeyboardInterrupt: pass

PAGE = r'''<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Clip Studio</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bg:#16181d;--panel:#1e2128;--line:#2c313b;--tx:#e9e7e2;--mut:#8b919d;--in:#4fd1c5;--out:#ff7b6b;--sel:#f3b94d;color-scheme:dark}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--tx);font:14px/1.45 "Segoe UI Variable","Segoe UI",system-ui,sans-serif;height:100vh;display:flex;flex-direction:column}
.mono,input.t{font-family:"Cascadia Mono",Consolas,monospace;font-variant-numeric:tabular-nums}
header{display:flex;align-items:center;gap:14px;padding:12px 20px;border-bottom:1px solid var(--line)}
h1{font-size:17px;margin:0;font-weight:650;letter-spacing:-.01em}.chip{font-size:12px;color:var(--mut);padding:2px 9px;border:1px solid var(--line);border-radius:99px}.chip.bad{color:var(--out);border-color:var(--out)}
.urlbar{display:flex;gap:10px;padding:14px 20px}.urlbar input{flex:1}
input,select{background:var(--panel);color:var(--tx);border:1px solid var(--line);border-radius:8px;padding:9px 12px;font:inherit;outline:none}
input:focus,select:focus,button:focus-visible{border-color:var(--sel);box-shadow:0 0 0 2px #f3b94d33}
button{font:inherit;color:var(--tx);background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:8px 13px;cursor:pointer}
button:hover{border-color:#454c59}button:disabled{opacity:.45;cursor:default}
button.primary{background:var(--sel);color:#1b1608;border-color:var(--sel);font-weight:650}
button.danger{color:var(--out);border-color:#6b2f2f}
button.danger:hover:not(:disabled){border-color:var(--out);background:#2b1a1a}
.dlrow{display:flex;gap:8px}
.dlrow #go{flex:1}
main{flex:1;min-height:0;display:grid;grid-template-columns:minmax(0,1fr) 340px;gap:18px;padding:0 20px 18px}
.left{display:flex;flex-direction:column;gap:12px;min-height:0;overflow:auto}
.player{position:relative;aspect-ratio:16/9;background:#0c0d10;border-radius:10px;overflow:hidden;max-height:56vh;align-self:center;width:100%}
.player iframe{position:absolute;inset:0;width:100%;height:100%}
#empty{position:absolute;inset:0;display:grid;place-items:center;color:var(--mut);text-align:center;padding:20px;pointer-events:none}
#title{font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.tl{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px 16px 10px}
#track{position:relative;height:44px;background:#14161b;border-radius:6px;cursor:pointer;touch-action:none;user-select:none}
#sel{position:absolute;top:0;bottom:0;background:#f3b94d2e;border-top:3px solid var(--sel);border-bottom:3px solid var(--sel)}
#head{position:absolute;top:-4px;bottom:-4px;width:2px;background:#fff;pointer-events:none}
.hd{position:absolute;top:-6px;bottom:-6px;width:14px;margin-left:-7px;border-radius:4px;cursor:ew-resize}
.hd.s{background:var(--in)}.hd.e{background:var(--out)}
.hd::after{content:"";position:absolute;left:5px;right:5px;top:14px;bottom:14px;border-left:1px solid #0006;border-right:1px solid #0006}
.rng{display:flex;justify-content:space-between;color:var(--mut);font-size:12px;margin-top:8px}
.bar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:10px}.bar label{color:var(--mut);display:flex;gap:6px;align-items:center}
aside{display:flex;flex-direction:column;gap:12px;overflow:auto;min-height:0}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px}
.card h2{font-size:13px;margin:0 0 10px;font-weight:650}
.pt{display:grid;grid-template-columns:auto 1fr;gap:8px 10px;align-items:center}
.dot{width:10px;height:10px;border-radius:3px}input.t{width:100%;text-align:center;font-size:15px}
.nudge{grid-column:1/-1;display:flex;gap:6px}.nudge button{flex:1;padding:5px 0;font-size:12px}
.len{display:flex;justify-content:space-between;margin-top:10px;color:var(--mut)}.len b{color:var(--sel);font-size:16px}
.row{display:flex;gap:8px;align-items:center;margin-bottom:9px;color:var(--mut)}.row>*:last-child{margin-left:auto}.row select{max-width:160px}
.row input[type=checkbox]{accent-color:var(--sel);width:16px;height:16px}.sub{font-size:12px;color:var(--mut);margin:-4px 0 9px}
#pb{height:8px;background:#14161b;border-radius:9px;overflow:hidden;margin:12px 0 6px}#pf{height:100%;width:0;background:var(--sel);transition:width .3s}
#pf.ind{width:35%!important;animation:sl 1.1s ease-in-out infinite alternate}@keyframes sl{to{margin-left:65%}}
#st{font-size:13px;color:var(--mut);min-height:20px}#st.err{color:var(--out)}
.hist{display:flex;justify-content:space-between;gap:8px;align-items:center;padding:7px 0;border-top:1px solid var(--line);font-size:12px}
.hist span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.hist button{padding:3px 9px;font-size:12px}
.destination{display:flex;gap:8px}.destination input{min-width:0;flex:1}
.picker{position:fixed;inset:0;z-index:5;display:grid;place-items:center;padding:18px;background:#0009}
.picker[hidden]{display:none}.pickerbox{width:min(560px,100%);max-height:84vh;display:flex;flex-direction:column;background:var(--panel);border:1px solid var(--line);border-radius:12px;box-shadow:0 20px 70px #0009}
.pickerhead,.pickerfoot{display:flex;align-items:center;gap:8px;padding:12px 14px}
.pickerhead{border-bottom:1px solid var(--line)}.pickerhead strong{flex:1;font-size:14px}.pickerpath{flex:1;min-width:0}
.pickerpathrow{display:flex;gap:8px;padding:10px 14px 0}.pickerroots{display:flex;gap:6px;flex-wrap:wrap;padding:9px 14px 0}
.pickerroots button{padding:4px 9px;font-size:12px}.folderlist{overflow:auto;max-height:34vh;min-height:110px;padding:8px 14px}
.folderitem{display:flex;width:100%;text-align:left;align-items:center;gap:8px;padding:5px 8px;margin:1px 0}
.folderitem::before{content:"📁";font-size:15px}.emptyfolders{color:var(--mut);padding:16px 10px}
.newfolder{display:flex;gap:8px;padding:0 14px 10px}.newfolder input{flex:1;min-width:0}
.pickerfoot{border-top:1px solid var(--line)}.pickerfoot span{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--mut);font-size:12px}
kbd{background:#14161b;border:1px solid var(--line);border-radius:4px;padding:0 5px;font:12px "Cascadia Mono",monospace}
@media(max-width:900px){main{grid-template-columns:1fr;overflow:auto}}
@media(prefers-reduced-motion:reduce){#pf{transition:none}#pf.ind{animation:none}}
.tb{display:grid;grid-template-columns:1fr auto;gap:10px 16px;align-items:center;margin:14px 20px 0;padding:12px 16px;background:#2a2417;border:1px solid #5a4a22;border-radius:10px}
.tb.ok{background:#16281f;border-color:#2f6b4a}.tb.bad{background:#2b1a1a;border-color:#6b2f2f}
.tb[hidden],.tb [hidden]{display:none!important}.tb b{margin-right:6px}.tb span{color:var(--mut)}
.tbp{grid-column:1/-1;height:6px;background:#14161b;border-radius:9px;overflow:hidden}
.tbp div{height:100%;width:35%;background:var(--sel);animation:sl 1.1s ease-in-out infinite alternate}
.tbm{grid-column:1/-1;font-size:12px;color:var(--mut);display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.tbm code{background:#14161b;border:1px solid var(--line);border-radius:6px;padding:3px 8px;color:var(--tx);font-family:"Cascadia Mono",Consolas,monospace}
.tbm button{padding:3px 10px;font-size:12px}
@media(prefers-reduced-motion:reduce){.tbp div{animation:none}}
</style></head><body>
<header><h1>Clip Studio</h1><span id="c1" class="chip">yt-dlp</span><span id="c2" class="chip">FFmpeg</span></header>
<div id="tb" class="tb" role="status" aria-live="polite" hidden>
  <div><b id="tbh"></b><span id="tbs"></span></div>
  <button id="tbi" class="primary">Install now</button>
  <div id="tbp" class="tbp" hidden><div></div></div>
  <div id="tbm" class="tbm" hidden><span>Or run this in PowerShell:</span><code id="tbc"></code><button id="tbcp">Copy</button></div>
</div>
<div class="urlbar"><input id="url" placeholder="Paste a YouTube link and press Enter" autofocus><button id="load" class="primary">Load video</button></div>
<main>
<section class="left">
  <div class="player"><div id="yt"></div><div id="empty">Paste a link above to preview the video here.<br>Then mark your clip on the timeline.</div></div>
  <div id="title" class="mono"></div>
  <div class="tl">
    <div id="track"><div id="sel"></div><div id="head"></div><div id="hs" class="hd s" title="Clip start"></div><div id="he" class="hd e" title="Clip end"></div></div>
    <div class="rng mono"><span id="vL">0:00:00</span><span id="pos"></span><span id="vR">0:00:00</span></div>
    <div class="bar">
      <button id="play">Play / pause</button><button id="prev" class="primary">Preview clip</button>
      <label><input type="checkbox" id="loop" style="accent-color:#f3b94d"> Loop</label>
      <span style="flex:1"></span><button id="zc">Zoom to clip</button><button id="zf">Show full</button>
    </div>
    <div class="rng" style="margin-top:10px"><span><kbd>Space</kbd> play · <kbd>S</kbd> set start · <kbd>E</kbd> set end · <kbd>←</kbd><kbd>→</kbd> seek 5s (hold Shift: 1s) · <kbd>P</kbd> preview</span></div>
  </div>
</section>
<aside>
  <div class="card"><h2>Clip range</h2><div class="pt">
    <span class="dot" style="background:var(--in)"></span><input id="ts" class="t" spellcheck="false">
    <div class="nudge" id="ns"><button data-d="-5">-5s</button><button data-d="-1">-1s</button><button data-d="1">+1s</button><button data-d="5">+5s</button><button id="ss">Use playhead</button></div>
    <span class="dot" style="background:var(--out)"></span><input id="te" class="t" spellcheck="false">
    <div class="nudge" id="ne"><button data-d="-5">-5s</button><button data-d="-1">-1s</button><button data-d="1">+1s</button><button data-d="5">+5s</button><button id="se">Use playhead</button></div>
  </div><div class="len"><span>Clip length</span><b id="len" class="mono">0:00:00</b></div></div>
  <div class="card"><h2>Output</h2>
    <div class="row">Type<select id="kind"><option value="v">Video (MP4)</option><option value="a">Audio only (MP3)</option></select></div>
    <div class="row" id="rq">Quality<select id="q"><option value="">Best available</option></select></div>
    <div class="row" id="rh"><span>Editor-friendly H.264</span><input type="checkbox" id="h264"></div>
    <div class="sub" id="hs2">Opens smoothly in Premiere and After Effects. Falls back if H.264 isn't offered.</div>
    <div class="row"><span>Fast download (8 parts)</span><input type="checkbox" id="fast" checked></div>
    <div class="row"><span>Frame-accurate cuts</span><input type="checkbox" id="acc"></div>
    <div class="sub">Accurate cuts re-encode the edges, so they take longer.</div>
    <div class="destination"><input id="dir" title="Save folder" spellcheck="false" aria-label="Save folder"><button id="browse">Browse folders</button></div>
  </div>
  <div class="dlrow">
    <button id="go" class="primary" style="padding:12px" disabled>Download clip</button>
    <button id="cancel" class="danger" style="padding:12px" disabled>Cancel</button>
  </div>
  <div><div id="pb"><div id="pf"></div></div><div id="st"></div></div>
  <div class="card" id="hc" style="display:none"><h2>Saved clips</h2><div id="hl"></div></div>
</aside></main>
<div id="picker" class="picker" hidden>
  <section class="pickerbox" role="dialog" aria-modal="true" aria-labelledby="pickerTitle">
    <div class="pickerhead"><strong id="pickerTitle">Choose save folder</strong><button id="pickerClose" aria-label="Close">✕</button></div>
    <div class="pickerpathrow"><button id="up" title="Go to parent folder">↑ Back</button><input id="pickerPath" class="pickerpath mono" aria-label="Folder path" list="pathSuggestions"><datalist id="pathSuggestions"></datalist><button id="pickerGo">Go</button></div>
    <div id="pickerRoots" class="pickerroots"></div><div id="folderList" class="folderlist"></div>
    <div class="newfolder"><input id="newFolderName" placeholder="New folder name"><button id="createFolder">Create folder</button></div>
    <div class="pickerfoot"><span id="pickerStatus"></span><button id="pickerCancel">Cancel</button><button id="pickerSelect" class="primary">Use this folder</button></div>
  </section>
</div>
<script>
const $=id=>document.getElementById(id);let dur=0,vs=0,ve=0,S=0,E=0,vid="",player=null,previewing=false,job=null,meta={};
const fmt=t=>{t=Math.max(0,t);const h=Math.floor(t/3600),m=Math.floor(t%3600/60),s=t%60;return h+":"+String(m).padStart(2,"0")+":"+(s<10?"0":"")+s.toFixed(1)};
const parse=s=>{const p=s.trim().split(":").map(Number);if(!p.length||p.some(isNaN))return null;return p.reduce((a,x)=>a*60+x,0)};
const api=(u,b)=>fetch(u,b===undefined?{}:{method:"POST",body:JSON.stringify(b)}).then(r=>r.json());
const cl=(x,a,b)=>Math.min(b,Math.max(a,x));
function pct(t){return (t-vs)/(ve-vs)*100}
function draw(){
  $("ts").value=fmt(S);$("te").value=fmt(E);$("len").textContent=fmt(E-S);
  $("vL").textContent=fmt(vs);$("vR").textContent=fmt(ve);
  const a=cl(pct(S),0,100),b=cl(pct(E),0,100);$("sel").style.left=a+"%";$("sel").style.width=(b-a)+"%";
  $("hs").style.left=pct(S)+"%";$("he").style.left=pct(E)+"%";
  $("hs").style.display=S>=vs&&S<=ve?"":"none";$("he").style.display=E>=vs&&E<=ve?"":"none";
  const running=!!(job&&job.running);
  $("go").disabled=!(dur&&E>S)||!tools.ytdlp||!tools.ffmpeg||running;
  $("cancel").disabled=!running||!!(job&&job.cancelling);
}
function setS(t){S=cl(t,0,E-0.2);draw()}function setE(t){E=cl(t,S+0.2,dur);draw()}
function cur(){try{return player.getCurrentTime()}catch(e){return 0}}
function seek(t){try{player.seekTo(cl(t,0,dur),true)}catch(e){}}
function tFromX(x){const r=$("track").getBoundingClientRect();return vs+cl((x-r.left)/r.width,0,1)*(ve-vs)}
function drag(el,fn){el.addEventListener("pointerdown",e=>{e.stopPropagation();el.setPointerCapture(e.pointerId);const mv=ev=>{fn(tFromX(ev.clientX));seek(tFromX(ev.clientX))};el.addEventListener("pointermove",mv);el.addEventListener("pointerup",()=>el.removeEventListener("pointermove",mv),{once:true})})}
drag($("hs"),setS);drag($("he"),setE);
$("track").addEventListener("pointerdown",e=>{if(dur)seek(tFromX(e.clientX))});
$("ts").onchange=()=>{const v=parse($("ts").value);v==null?draw():(setS(v),seek(S))};
$("te").onchange=()=>{const v=parse($("te").value);v==null?draw():(setE(v),seek(Math.max(S,E-3)))};
document.querySelectorAll("#ns [data-d]").forEach(b=>b.onclick=()=>{setS(S+ +b.dataset.d);seek(S)});
document.querySelectorAll("#ne [data-d]").forEach(b=>b.onclick=()=>{setE(E+ +b.dataset.d);seek(Math.max(S,E-3))});
$("ss").onclick=()=>setS(cur());$("se").onclick=()=>setE(cur());
$("zc").onclick=()=>{const p=Math.max(5,(E-S)*.25);vs=Math.max(0,S-p);ve=Math.min(dur,E+p);draw()};
$("zf").onclick=()=>{vs=0;ve=dur;draw()};
function toggle(){try{player.getPlayerState()===1?player.pauseVideo():player.playVideo()}catch(e){}}
function preview(){previewing=true;seek(S);try{player.playVideo()}catch(e){}}
$("play").onclick=toggle;$("prev").onclick=preview;
document.addEventListener("keydown",e=>{if(/INPUT|SELECT/.test(e.target.tagName)&&e.target.type!=="checkbox")return;
  const k=e.key.toLowerCase();if(k===" "){e.preventDefault();toggle()}else if(k==="s")setS(cur());else if(k==="e")setE(cur());else if(k==="p")preview();
  else if(k==="arrowleft"){e.preventDefault();seek(cur()-(e.shiftKey?1:5))}else if(k==="arrowright"){e.preventDefault();seek(cur()+(e.shiftKey?1:5))}});
setInterval(()=>{if(!player||!dur)return;const t=cur();$("head").style.left=pct(t)+"%";$("head").style.display=t>=vs&&t<=ve?"":"none";$("pos").textContent="Playhead "+fmt(t);
  if(previewing&&t>=E){if($("loop").checked)seek(S);else{previewing=false;try{player.pauseVideo()}catch(e){}}}},100);
window.onYouTubeIframeAPIReady=()=>{window.ytReady=true;if(vid)mount()};
const ytScript=document.createElement("script");ytScript.src="https://www.youtube.com/iframe_api";document.head.appendChild(ytScript);
function mount(){if(player){player.loadVideoById(vid);return}
  player=new YT.Player("yt",{videoId:vid,playerVars:{rel:0,playsinline:1,origin:location.origin},events:{onError:()=>{$("empty").style.display="grid";$("empty").textContent="This video can't be previewed here (embedding is off). You can still type the times and download."}}})}
async function load(){
  const url=$("url").value.trim();if(!url)return;$("load").disabled=true;$("load").textContent="Loading…";$("st").className="";$("st").textContent="";
  const r=await api("/api/info",{url});$("load").disabled=false;$("load").textContent="Load video";
  if(r.error){$("st").className="err";$("st").textContent=r.error;return}
  if(r.live||!r.duration){$("st").className="err";$("st").textContent="This stream is still live. Clips can be cut once it has ended.";return}
  meta=r;vid=r.id;dur=r.duration;vs=0;ve=dur;S=0;E=Math.min(30,dur);$("title").textContent=r.title+"  ·  "+fmt(dur);
  $("q").innerHTML='<option value="">Best available</option>'+r.heights.map(h=>`<option value="${h}">${h}p</option>`).join("");
  $("empty").style.display="none";if(window.ytReady)mount();draw();$("st").textContent="Drag the markers, or press S and E while the video plays."}
$("load").onclick=load;
$("kind").onchange=()=>{const a=$("kind").value==="a";["rq","rh","hs2"].forEach(i=>$(i).style.display=a?"none":"")};
$("go").onclick=async()=>{
  const r=await api("/api/download",{url:$("url").value.trim(),start:S,end:E,height:$("q").value,audio:$("kind").value==="a",h264:$("h264").checked,fast:$("fast").checked,accurate:$("acc").checked,dir:$("dir").value.trim(),duration:meta.duration,live:meta.live});
  job={id:r.id,running:true,cancelling:false};$("st").className="";$("st").textContent="Starting…";draw();poll()};
$("cancel").onclick=async()=>{
  if(!job||!job.running||job.cancelling)return;
  job.cancelling=true;$("st").className="";$("st").textContent="Cancelling…";draw();
  await api("/api/cancel",{id:job.id});
};
async function poll(){const j=await api("/api/job?id="+job.id),pf=$("pf");
  if(j.state==="running"){
    if(j.pct==null){pf.className="ind";document.title="Trimming… · Clip Studio"}
    else{pf.className="";pf.style.width=j.pct+"%";document.title=j.pct.toFixed(0)+"% · Clip Studio"}
    const parts=[];
    if(j.pct!=null)parts.push(j.pct.toFixed(0)+"%");
    if(j.speed&&j.speed!="N/A")parts.push(j.speed);
    if(j.total)parts.push(j.total);
    if(j.eta&&j.eta!="N/A")parts.push("ETA "+j.eta);
    $("st").textContent=parts.length?("Downloading: "+parts.join(" • ")):(j.status||"Working…");
    return setTimeout(poll,600)}
  job.running=false;job.cancelling=false;pf.className="";document.title="Clip Studio";draw();
  if(j.state==="done"){pf.style.width="100%";$("st").textContent=j.status||"Download complete!";addHist(j.file)}
  else if(j.state==="cancelled"){pf.style.width="0";$("st").className="";$("st").textContent=j.status||"Download cancelled."}
  else{pf.style.width="0";$("st").className="err";$("st").textContent=j.error}}
function addHist(f){$("hc").style.display="";const d=document.createElement("div");d.className="hist";
  const n=document.createElement("span");n.textContent=f.split(/[\\/]/).pop();n.title=f;const b=document.createElement("button");b.textContent="Show in folder";b.onclick=()=>api("/api/open",{path:f});
  d.append(n,b);$("hl").prepend(d)}
let pickerPath="",pickerParent="";
async function browse(path){
  $("pickerStatus").textContent="Loading folders…";
  const r=await api("/api/browse?path="+encodeURIComponent(path));
  if(r.error){$("pickerStatus").textContent=r.error;return}
  pickerPath=r.path;pickerParent=r.parent;$("pickerPath").value=r.path;$("pickerStatus").textContent="";
  $("up").disabled=r.parent===r.path;
  const roots=$("pickerRoots");roots.replaceChildren();
  r.roots.forEach(root=>{const b=document.createElement("button");b.textContent=root;b.onclick=()=>browse(root);roots.append(b)});
  const list=$("folderList");list.replaceChildren();
  if(!r.folders.length){const empty=document.createElement("div");empty.className="emptyfolders";empty.textContent="No folders here.";list.append(empty)}
  r.folders.forEach(name=>{const b=document.createElement("button");b.className="folderitem";b.textContent=name;b.onclick=()=>browse(joinPath(r.path,name));list.append(b)});
}
function joinPath(base,name){return base.replace(/[\\/]+$/,"")+(base.includes("\\")?"\\":"/")+name}
function openPicker(){ $("picker").hidden=false;browse($("dir").value.trim()||"D:\\").then(()=> $("pickerPath").focus()) }
function closePicker(){ $("picker").hidden=true;$("pickerStatus").textContent="" }
$("browse").onclick=openPicker;$("pickerClose").onclick=closePicker;$("pickerCancel").onclick=closePicker;
$("picker").addEventListener("click",e=>{if(e.target===$("picker"))closePicker()});
$("up").onclick=()=>browse(pickerParent);
$("pickerGo").onclick=()=>browse($("pickerPath").value.trim());
$("pickerPath").onkeydown=e=>{if(e.key==="Enter")browse($("pickerPath").value.trim())};
let suggestTimer;
$("pickerPath").oninput=()=>{
  clearTimeout(suggestTimer);
  const query=$("pickerPath").value;
  suggestTimer=setTimeout(async()=>{
    try{
      const r=await api("/api/suggest?path="+encodeURIComponent(query));
      if(r.error){$("pickerStatus").textContent=r.error;return}
      const list=$("pathSuggestions");list.replaceChildren();
      r.suggestions.forEach(path=>{const option=document.createElement("option");option.value=path;list.append(option)});
    }catch(ex){$("pickerStatus").textContent=String(ex)}
  },120);
};
$("pickerSelect").onclick=()=>{$("dir").value=pickerPath;closePicker()};
$("createFolder").onclick=async()=>{
  const name=$("newFolderName").value.trim();if(!name){$("pickerStatus").textContent="Enter a folder name.";return}
  const r=await api("/api/mkdir",{path:pickerPath,name});
  if(r.error){$("pickerStatus").textContent=r.error;return}
  $("newFolderName").value="";await browse(pickerPath);
};
document.addEventListener("keydown",e=>{if(e.key==="Escape"&&!$("picker").hidden)closePicker()});
let tools={ytdlp:false,ffmpeg:false};
const need=()=>[!tools.ytdlp&&"yt-dlp",!tools.ffmpeg&&"ffmpeg"].filter(Boolean);
const cmdFor=()=>need().map(t=>"winget install "+(t==="ffmpeg"?"Gyan.FFmpeg":"yt-dlp.yt-dlp")).join("; ");
function banner(kind,head,sub,o={}){const tb=$("tb");tb.hidden=false;tb.className="tb "+kind;$("tbh").textContent=head;$("tbs").textContent=sub;
  $("tbi").hidden=!o.btn;$("tbi").textContent=o.btn||"";$("tbp").hidden=!o.prog;$("tbm").hidden=!o.manual;if(o.manual)$("tbc").textContent=cmdFor()}
async function refreshTools(quiet){
  tools=await api("/api/status");
  if(tools.error)throw new Error(tools.error);
  if(!$("dir").value)$("dir").value=tools.dir;
  [["c1",tools.ytdlp,"yt-dlp"],["c2",tools.ffmpeg,"FFmpeg"]].forEach(([id,ok,n])=>{$(id).classList.toggle("bad",!ok);$(id).textContent=n+(ok?" ready":" missing")});
  $("load").disabled=!tools.ytdlp;draw();
  if(!quiet&&need().length){const m=need().map(t=>t==="ffmpeg"?"FFmpeg":t);
    banner("","Setup needed:",m.join(" and ")+(m.length>1?" are":" is")+" required to download clips. One-time install, about a minute.",{btn:"Install now"})}}
$("tbi").onclick=async()=>{
  banner("","Installing…","Keep this window open. Windows may ask for permission.",{prog:true});
  const r=await api("/api/install",{tools:need()});
  if(r.error){banner("bad","Install couldn't start.",r.error,{btn:"Try again",manual:true});return}
  pollInstall(r.id)};
async function pollInstall(id){
  const j=await api("/api/job?id="+id);
  if(j.state==="running"){$("tbs").textContent=j.step+" Windows may ask for permission.";return setTimeout(()=>pollInstall(id),800)}
  await refreshTools(true);
  if(j.state==="done"&&!need().length){banner("ok","All set.","yt-dlp and FFmpeg are installed.");setTimeout(()=>{$("tb").hidden=true},4000)}
  else banner("bad","Install didn't finish.",j.error||"Something went wrong.",{btn:"Try again",manual:true})}
$("tbcp").onclick=()=>{navigator.clipboard.writeText($("tbc").textContent);$("tbcp").textContent="Copied";setTimeout(()=>$("tbcp").textContent="Copy",1500)};
$("url").onkeydown=e=>{if(e.key==="Enter"&&tools.ytdlp)load()};
refreshTools();
setInterval(()=>fetch("/api/ping"),5000);draw();
</script></body></html>'''


if __name__ == "__main__":
    main()