"""Melvin Downloader 3.0 - free & open source (MIT). IDM-style layout."""
import json, os, queue, random, re, subprocess, sys, threading, time
import tkinter as tk
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from tkinter import ttk, filedialog, messagebox
from urllib.parse import urlparse, unquote
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler
import base64

APP, VERSION, PORT = "Melvin Downloader", "3.0", 9614
BUF, MIN_SPLIT = 65536, 524288
UA = "Mozilla/5.0 (compatible; MelvinDownloader/3.0)"
HOME = os.path.join(os.path.expanduser("~"), ".melvin_downloader")
SESSION, CFG = os.path.join(HOME, "session.json"), os.path.join(HOME, "settings.json")

BG, BG2, PANEL, HOVER = "#262626", "#303030", "#1b1b1b", "#3a3a3a"
FG, MUTED, ACCENT, GREEN, RED, SEL, BORDER = "#e8e8e8", "#9a9a9a", "#3b82f6", "#2e9e49", "#e5484d", "#2f4f7f", "#444444"

CATS = {
    "Compressed": "zip rar 7z gz tar bz2 xz tgz cab arj lzh",
    "Documents": "pdf doc docx xls xlsx ppt pptx txt epub odt rtf csv",
    "Music": "mp3 flac wav aac m4a ogg wma opus",
    "Programs": "exe msi apk dmg deb rpm iso appx msix",
    "Video": "mp4 mkv avi mov wmv flv webm m4v mpg mpeg 3gp ts",
}
DEF = dict(folder=os.path.join(os.path.expanduser("~"), "Downloads"), conns=8, max_active=3,
           ask_info=True, show_progress=True, complete_dialog=True, limit=0, startup=False,
           sound_done=True, sound_fail=True, proxy="", exts=CATS, cat_dirs={}, use_cat_dirs=False, logins={})
cfg = dict(DEF)


def load_cfg():
    try:
        with open(CFG) as f:
            cfg.update(json.load(f))
    except Exception:
        pass
    for k, v in CATS.items():
        cfg["exts"].setdefault(k, v)


def save_cfg():
    os.makedirs(HOME, exist_ok=True)
    with open(CFG, "w") as f:
        json.dump(cfg, f, indent=1)


def fmt(n):
    n = float(n)
    if n < 1024:
        return "%d Bytes" % n
    for u in ("KB", "MB", "GB", "TB"):
        n /= 1024
        if n < 1024 or u == "TB":
            return "%.2f %s" % (n, u)


def fmt_eta(s):
    if not s or s <= 0 or s > 8640000:
        return ""
    s = int(s)
    if s < 60:
        return "%d sec" % s
    if s < 3600:
        return "%d min %d sec" % (s // 60, s % 60)
    return "%d hour %d min" % (s // 3600, s % 3600 // 60)


def safe_name(n):
    n = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", n).strip(" .")
    return n or "download"


def unique_name(folder, name):
    base, ext = os.path.splitext(name)
    out, i = name, 1
    while os.path.exists(os.path.join(folder, out)) or os.path.exists(os.path.join(folder, out + ".part")):
        out = "%s_%d%s" % (base, i, ext)
        i += 1
    return out


def category(name):
    ext = os.path.splitext(name)[1].lstrip(".").lower()
    for c, e in cfg["exts"].items():
        if ext and ext in e.lower().replace(",", " ").split():
            return c
    return ""


def open_path(p):
    try:
        os.startfile(p)
    except Exception:
        pass


def reveal(p):
    try:
        if os.path.exists(p):
            subprocess.Popen(["explorer", "/select,", os.path.normpath(p)])
        else:
            os.startfile(os.path.dirname(p))
    except Exception:
        pass


def beep(kind):
    try:
        import winsound
        winsound.MessageBeep(winsound.MB_OK if kind == "ok" else winsound.MB_ICONHAND)
    except Exception:
        pass


def open_url(req, timeout=25):
    h = [ProxyHandler({"http": cfg["proxy"], "https": cfg["proxy"]})] if cfg.get("proxy") else []
    host = urlparse(req.full_url).hostname or ""
    lg = cfg.get("logins", {}).get(host)
    if lg and not req.has_header("Authorization"):
        tok = base64.b64encode(("%s:%s" % (lg[0], lg[1])).encode()).decode()
        req.add_header("Authorization", "Basic " + tok)
    return build_opener(*h).open(req, timeout=timeout)


class Seg:
    __slots__ = ("start", "end", "pos", "owner")

    def __init__(s, start, end, pos=None):
        s.start, s.end, s.owner = start, end, None
        s.pos = start if pos is None else pos


class Download:
    _ids = 0

    def __init__(s, url, folder, conns=8, referer="", cookie="", ua=""):
        Download._ids += 1
        s.id = Download._ids
        s.url, s.eff, s.folder, s.conns = url, url, folder, conns
        s.hdr = {"User-Agent": ua or UA}
        if referer:
            s.hdr["Referer"] = referer
        if cookie:
            s.hdr["Cookie"] = cookie
        s.name = safe_name(unquote(os.path.basename(urlparse(url).path)))
        s.size, s.segs, s.ranged, s.ready, s.fixed = 0, [], False, False, False
        s.state, s.error, s.desc = "Queued", "", ""
        s.stop, s.lock, s.thread = threading.Event(), threading.Lock(), None
        s.speed, s._last, s.q, s.limit = 0.0, (time.time(), 0), False, 0
        s.added, s.tried, s.conn, s.after, s.notified = time.time(), 0, [], "", False
        s.total_bytes, s._t0 = 0, time.time()

    path = property(lambda s: os.path.join(s.folder, s.name))
    part = property(lambda s: s.path + ".part")

    def done(s):
        return sum(g.pos - g.start for g in s.segs)

    def pct(s):
        return min(100.0, s.done() * 100.0 / s.size) if s.size else 0.0

    def eta(s):
        return (s.size - s.done()) / s.speed if s.speed > 1 and s.size else 0

    def tick(s):
        now, cur = time.time(), s.done()
        dt = now - s._last[0]
        if dt >= 0.5:
            s.speed = max(0.0, (cur - s._last[1]) / dt) if s.state == "Downloading" else 0.0
            s._last = (now, cur)

    # ---- info / allocation ----
    def probe(s):
        h = dict(s.hdr)
        h["Range"] = "bytes=0-0"
        with open_url(Request(s.url, headers=h), 20) as r:
            s.eff = r.geturl()
            cd = r.headers.get("Content-Disposition", "")
            m = re.search(r"filename\*\s*=\s*(?:UTF-8'')?([^;]+)", cd, re.I) or re.search(r'filename\s*=\s*"?([^";]+)"?', cd, re.I)
            if m:
                s.name = safe_name(unquote(m.group(1).strip().strip('"')))
            else:
                s.name = safe_name(unquote(os.path.basename(urlparse(s.eff).path))) or s.name
            cr = r.headers.get("Content-Range", "")
            if r.status == 206 and "/" in cr and cr.rsplit("/", 1)[1].isdigit():
                s.size, s.ranged = int(cr.rsplit("/", 1)[1]), True
            else:
                s.size, s.ranged = int(r.headers.get("Content-Length") or 0), False

    def allocate(s):
        os.makedirs(s.folder, exist_ok=True)
        if not s.fixed:
            s.name = unique_name(s.folder, s.name)
        with open(s.part, "wb") as f:
            if s.size:
                f.truncate(s.size)
        if s.ranged and s.size:
            n = max(1, min(s.conns, s.size // MIN_SPLIT))
            c = s.size // n
            s.segs = [Seg(i * c, s.size if i == n - 1 else (i + 1) * c) for i in range(n)]
        else:
            s.segs = [Seg(0, s.size or 0)]
        s.ready = s.fixed = True

    # ---- control ----
    def start(s):
        if s.state == "Done" or (s.thread and s.thread.is_alive()):
            return
        s.stop.clear()
        s.state, s.error, s.tried = "Downloading", "", time.time()
        s.total_bytes, s._t0 = 0, time.time()
        s.thread = threading.Thread(target=s._run, daemon=True)
        s.thread.start()

    def pause(s):
        s.stop.set()
        if s.state in ("Downloading", "Queued"):
            s.state = "Paused"

    def _run(s):
        try:
            if not s.ready:
                s.probe()
                s.allocate()
            s._run_ranged() if s.ranged else s._run_single()
            if s.error:
                s.state = "Error"
            elif s.stop.is_set():
                s.state = "Paused"
            else:
                s._finish()
        except Exception as e:
            s._fail(str(e))

    def _fail(s, msg):
        s.error = msg or "Failed"
        s.stop.set()
        s.state = "Error"

    def _finish(s):
        os.replace(s.part, s.path)
        if not s.size:
            s.size = s.done()
        s.state, s.speed = "Done", 0.0
        s.tried = time.time()

    def _run_ranged(s):
        left = sum(g.end - g.pos for g in s.segs)
        n = max(1, min(s.conns, max(len(s.segs), left // MIN_SPLIT)))
        s.conn = [{"dl": 0, "info": "Connecting..."} for _ in range(n)]
        for g in s.segs:
            g.owner = None
        ths = [threading.Thread(target=s._worker, args=(i,), daemon=True) for i in range(n)]
        for t in ths:
            t.start()
            time.sleep(0.05)
        for t in ths:
            t.join()

    def _worker(s, i):
        try:
            with open(s.part, "r+b") as f:
                while not s.stop.is_set():
                    g = s._claim(i)
                    if not g:
                        break
                    s.conn[i]["dl"] = 0
                    ok = s._fetch(i, g, f)
                    g.owner = None
                    if not ok:
                        break
        except Exception as e:
            s._fail(str(e))
        finally:
            s.conn[i]["info"] = "Disconnect." if s.stop.is_set() else "Done"

    def _claim(s, i):
        with s.lock:
            for g in s.segs:
                if g.owner is None and g.pos < g.end:
                    g.owner = i
                    return g
            busy = [g for g in s.segs if g.owner is not None and g.end - g.pos >= 2 * MIN_SPLIT]
            if busy:
                b = max(busy, key=lambda g: g.end - g.pos)
                mid = b.pos + (b.end - b.pos) // 2
                g = Seg(mid, b.end)
                b.end, g.owner = mid, i
                s.segs.append(g)
                return g
        return None

    def _throttle(s):
        lim = min([x for x in (s.limit, cfg.get("limit", 0)) if x and x > 0], default=0)
        if lim:
            need = s.total_bytes / (lim * 1024.0)
            el = time.time() - s._t0
            if need > el:
                time.sleep(min(need - el, 1))

    def _fetch(s, i, g, f):
        fails = 0
        while not s.stop.is_set() and g.pos < g.end:
            try:
                h = dict(s.hdr)
                h["Range"] = "bytes=%d-%d" % (g.pos, g.end - 1)
                s.conn[i]["info"] = "Send GET..."
                with open_url(Request(s.eff, headers=h)) as r:
                    if r.status != 206:
                        raise IOError("Server does not support resume")
                    s.conn[i]["info"] = "Receiving data..."
                    rd = getattr(r, "read1", r.read)
                    while not s.stop.is_set():
                        buf = rd(BUF)
                        if not buf:
                            break
                        with s.lock:
                            n = min(len(buf), g.end - g.pos)
                            if n <= 0:
                                return True
                            f.seek(g.pos)
                            f.write(buf[:n])
                            g.pos += n
                            s.total_bytes += n
                            s.conn[i]["dl"] += n
                            fin = g.pos >= g.end
                        s._throttle()
                        if fin:
                            return True
            except Exception as e:
                fails += 1
                s.conn[i]["info"] = "Connecting..."
                if fails > 6:
                    s._fail(str(e))
                    return False
                time.sleep(min(2 * fails, 8))
        return True

    def _run_single(s):
        s.segs = [Seg(0, 0)]
        s.conn = [{"dl": 0, "info": "Receiving data..."}]
        with open_url(Request(s.eff, headers=dict(s.hdr))) as r, open(s.part, "wb") as f:
            rd = getattr(r, "read1", r.read)
            while not s.stop.is_set():
                buf = rd(BUF)
                if not buf:
                    break
                f.write(buf)
                s.segs[0].pos += len(buf)
                s.total_bytes += len(buf)
                s.conn[0]["dl"] += len(buf)
                s._throttle()
        if s.stop.is_set():
            s.segs = [Seg(0, 0)]

    # ---- persistence ----
    def to_json(s):
        return dict(id=s.id, url=s.url, folder=s.folder, name=s.name, size=s.size, ranged=s.ranged, conns=s.conns,
                    state=s.state, referer=s.hdr.get("Referer", ""), cookie=s.hdr.get("Cookie", ""),
                    ua=s.hdr.get("User-Agent", ""), fixed=s.fixed, q=s.q, limit=s.limit, added=s.added,
                    tried=s.tried, desc=s.desc, notified=s.notified,
                    segs=[[g.start, g.end, g.pos] for g in s.segs])

    @classmethod
    def from_json(cls, j):
        d = cls(j["url"], j.get("folder", cfg["folder"]), j.get("conns", 8), j.get("referer", ""), j.get("cookie", ""), j.get("ua", ""))
        d.name, d.size, d.ranged = j.get("name", d.name), j.get("size", 0), j.get("ranged", False)
        d.fixed, d.q, d.limit = j.get("fixed", True), j.get("q", False), j.get("limit", 0)
        d.added, d.tried, d.desc, d.notified = j.get("added", time.time()), j.get("tried", 0), j.get("desc", ""), j.get("notified", True)
        d.segs = [Seg(a, b, c) for a, b, c in j.get("segs", [])]
        d.ready = bool(d.segs)
        d.state = "Done" if j.get("state") == "Done" else "Paused"
        if j.get("id"):
            d.id = j["id"]
            Download._ids = max(Download._ids, d.id)
        return d


def start_server(q):
    class H(BaseHTTPRequestHandler):
        def _ok(self):
            o = self.headers.get("Origin", "")
            return self.headers.get("X-Melvin") == "1" and (not o or o.startswith(("chrome-extension://", "moz-extension://")))

        def _send(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/ping" and self._ok():
                return self._send(200, {"app": "melvin", "version": VERSION})
            self._send(403, {"error": "forbidden"})

        def do_POST(self):
            if self.path != "/add" or not self._ok():
                return self._send(403, {"error": "forbidden"})
            try:
                j = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 65536)))
                url = str(j.get("url", ""))
                if not url.startswith(("http://", "https://")):
                    raise ValueError
                q.put(dict(url=url, referer=str(j.get("referer", "")), cookie=str(j.get("cookie", ""))[:16000], ua=str(j.get("ua", ""))[:400]))
                self._send(200, {"ok": True})
            except Exception:
                self._send(400, {"error": "bad request"})

        def log_message(self, *a):
            pass

    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return True
    except OSError:
        return False


# =====================  UI  =====================
TIPS = ["Right-click any link in Chrome and choose 'Download link with Melvin'.",
        "Melvin splits a file into several connections and re-splits the biggest part when one finishes.",
        "Use Downloads > Scheduler to start your queue at night.",
        "Set a speed limit per download in its progress window (Speed Limiter tab).",
        "Paused downloads resume where they stopped, even after restarting Melvin."]


def style(root):
    s = ttk.Style(root)
    s.theme_use("clam")
    s.configure(".", background=BG, foreground=FG, fieldbackground=PANEL, bordercolor=BORDER, lightcolor=BG, darkcolor=BG, font=("Segoe UI", 9))
    s.configure("TFrame", background=BG)
    s.configure("TLabel", background=BG, foreground=FG)
    s.configure("Muted.TLabel", foreground=MUTED)
    s.configure("TCheckbutton", background=BG, foreground=FG)
    s.map("TCheckbutton", background=[("active", BG)])
    s.configure("TRadiobutton", background=BG, foreground=FG)
    s.configure("TEntry", fieldbackground=PANEL, foreground=FG, insertcolor=FG)
    s.configure("TSpinbox", fieldbackground=PANEL, foreground=FG, arrowcolor=FG)
    s.configure("TCombobox", fieldbackground=PANEL, foreground=FG, arrowcolor=FG)
    s.map("TCombobox", fieldbackground=[("readonly", PANEL)], foreground=[("readonly", FG)])
    s.configure("TButton", background=BG2, foreground=FG, padding=(10, 4), borderwidth=1)
    s.map("TButton", background=[("active", HOVER)])
    s.configure("Accent.TButton", background=ACCENT, foreground="white")
    s.map("Accent.TButton", background=[("active", "#5b9bff")])
    s.configure("TNotebook", background=BG, borderwidth=0)
    s.configure("TNotebook.Tab", background=BG2, foreground=FG, padding=(8, 3))
    s.map("TNotebook.Tab", background=[("selected", BG)], foreground=[("selected", "white")])
    s.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=FG, rowheight=22, borderwidth=0)
    s.map("Treeview", background=[("selected", SEL)], foreground=[("selected", "white")])
    s.configure("Treeview.Heading", background=BG2, foreground=FG, relief="flat", padding=(4, 3))
    s.map("Treeview.Heading", background=[("active", HOVER)])
    s.configure("green.Horizontal.TProgressbar", background=GREEN, troughcolor="#d9d9d9", bordercolor=BORDER, thickness=14)
    s.configure("TPanedwindow", background=BG)
    s.configure("Vertical.TScrollbar", background=BG2, troughcolor=PANEL, arrowcolor=FG)


def mkdlg(parent, title, w, h, modal=True):
    t = tk.Toplevel(parent)
    t.title(title)
    t.configure(bg=BG)
    t.transient(parent)
    x = parent.winfo_rootx() + max(0, (parent.winfo_width() - w) // 2)
    y = parent.winfo_rooty() + max(0, (parent.winfo_height() - h) // 3)
    t.geometry("%dx%d+%d+%d" % (w, h, x, y))
    if modal:
        t.grab_set()
    try:
        t.iconbitmap(resource("icon.ico"))
    except Exception:
        pass
    return t


def resource(name):
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


class DlDialog:
    """IDM-style download progress window."""

    def __init__(s, app, d):
        s.app, s.d, s.details = app, d, True
        t = s.t = mkdlg(app.root, d.name, 470, 520, modal=False)
        t.protocol("WM_DELETE_WINDOW", s.close)
        nb = s.nb = ttk.Notebook(t)
        nb.pack(fill="x", padx=6, pady=(6, 0))
        f1, f2, f3 = ttk.Frame(nb), ttk.Frame(nb), ttk.Frame(nb)
        nb.add(f1, text="Download status")
        nb.add(f2, text="Speed Limiter")
        nb.add(f3, text="Options on completion")
        s.url = ttk.Label(f1, text=d.url, wraplength=430)
        s.url.grid(row=0, column=0, columnspan=2, sticky="w", padx=8, pady=6)
        s.v = {}
        for i, k in enumerate(("Status", "File size", "Downloaded", "Transfer rate", "Time left", "Resume capability")):
            ttk.Label(f1, text=k).grid(row=i + 1, column=0, sticky="w", padx=8, pady=1)
            s.v[k] = ttk.Label(f1, text="")
            s.v[k].grid(row=i + 1, column=1, sticky="w", padx=8)
        f1.columnconfigure(1, weight=1)
        s.pb = ttk.Progressbar(t, style="green.Horizontal.TProgressbar", maximum=100)
        s.pb.pack(fill="x", padx=10, pady=8)
        bar = ttk.Frame(t)
        bar.pack(fill="x", padx=10)
        s.hide = ttk.Button(bar, text="<< Hide details", command=s.toggle)
        s.hide.pack(side="left")
        ttk.Button(bar, text="Cancel", command=s.cancel).pack(side="right")
        s.pbtn = ttk.Button(bar, text="Pause", command=s.pause_start)
        s.pbtn.pack(side="right", padx=6)
        s.low = ttk.Frame(t)
        s.low.pack(fill="both", expand=True, padx=10, pady=6)
        ttk.Label(s.low, text="Start positions and download progress by connections").pack()
        s.cv = tk.Canvas(s.low, height=14, bg="#e8eefc", highlightthickness=1, highlightbackground=BORDER)
        s.cv.pack(fill="x", pady=4)
        s.tv = ttk.Treeview(s.low, columns=("n", "dl", "info"), show="headings", height=8)
        for c, w, txt in (("n", 40, "N."), ("dl", 110, "Downloaded"), ("info", 250, "Info")):
            s.tv.heading(c, text=txt)
            s.tv.column(c, width=w, anchor="w")
        s.tv.pack(fill="both", expand=True)
        # speed limiter
        s.lim_on = tk.BooleanVar(value=d.limit > 0)
        s.lim = tk.IntVar(value=d.limit or 100)
        ttk.Checkbutton(f2, text="Use speed limiter", variable=s.lim_on, command=s.apply_limit).grid(row=0, column=0, padx=10, pady=12, sticky="w")
        ttk.Label(f2, text="Maximum download speed (KB/s)").grid(row=1, column=0, padx=10, sticky="w")
        sp = ttk.Spinbox(f2, from_=1, to=1000000, width=8, textvariable=s.lim, command=s.apply_limit)
        sp.grid(row=1, column=1)
        sp.bind("<FocusOut>", lambda e: s.apply_limit())
        # completion
        s.after = tk.StringVar(value=d.after)
        for i, (txt, val) in enumerate((("Do nothing", ""), ("Open folder when done", "folder"), ("Exit Melvin when done", "exit"), ("Turn off computer when done", "shutdown"))):
            ttk.Radiobutton(f3, text=txt, value=val, variable=s.after, command=lambda: setattr(d, "after", s.after.get())).grid(row=i, column=0, sticky="w", padx=10, pady=4)
        s.update()

    def toggle(s):
        s.details = not s.details
        if s.details:
            s.low.pack(fill="both", expand=True, padx=10, pady=6)
            s.hide.config(text="<< Hide details")
            s.t.geometry("470x520")
        else:
            s.low.pack_forget()
            s.hide.config(text="Show details >>")
            s.t.geometry("470x230")

    def apply_limit(s):
        try:
            s.d.limit = int(s.lim.get()) if s.lim_on.get() else 0
        except Exception:
            pass

    def pause_start(s):
        if s.d.state == "Downloading":
            s.d.pause()
        else:
            s.d.start()

    def cancel(s):
        if s.d.state == "Downloading":
            s.d.pause()
        s.close()

    def close(s):
        s.app.dialogs.pop(s.d.id, None)
        s.t.destroy()

    def update(s):
        d = s.d
        p = d.pct()
        st = {"Downloading": "Receiving data..." if d.speed > 0 else "Connecting...", "Paused": "Pause", "Done": "Complete", "Error": "Error: " + d.error}.get(d.state, d.state)
        s.t.title(("%d%% " % p if d.size else "") + d.name)
        s.v["Status"].config(text=st)
        s.v["File size"].config(text=fmt(d.size) if d.size else "Unknown")
        s.v["Downloaded"].config(text="%s ( %.2f %% )" % (fmt(d.done()), p))
        s.v["Transfer rate"].config(text="%s/sec" % fmt(d.speed))
        s.v["Time left"].config(text=fmt_eta(d.eta()))
        s.v["Resume capability"].config(text="Yes" if d.ranged else "No")
        s.pb["value"] = p
        s.pbtn.config(text="Pause" if d.state == "Downloading" else "Start")
        if d.state == "Done":
            s.close()
            return
        if s.details:
            s.cv.delete("all")
            w = max(s.cv.winfo_width(), 10)
            if d.size:
                for g in list(d.segs):
                    x1, x2 = g.start * w / d.size, g.pos * w / d.size
                    s.cv.create_rectangle(x1, 2, max(x2, x1 + 1), 12, fill=ACCENT, outline="")
                    s.cv.create_line(g.start * w / d.size, 0, g.start * w / d.size, 14, fill="#8aa")
            rows = list(enumerate(d.conn, 1))
            kids = s.tv.get_children()
            for i, c in rows:
                vals = (i, fmt(c["dl"]) if c["dl"] else "", c["info"])
                if str(i) in kids:
                    s.tv.item(str(i), values=vals)
                else:
                    s.tv.insert("", "end", iid=str(i), values=vals)


class App:
    COLS = (("name", "File Name", 230), ("q", "Q", 26), ("size", "Size", 80), ("status", "Status", 80),
            ("left", "Time left", 90), ("rate", "Transfer rate", 90), ("last", "Last Try...", 120), ("desc", "Description", 140))

    def __init__(s):
        load_cfg()
        s.root = tk.Tk()
        s.root.title("%s %s" % (APP, VERSION))
        s.root.geometry("1000x560")
        s.root.configure(bg=BG)
        try:
            s.root.iconbitmap(resource("icon.ico"))
        except Exception:
            pass
        style(s.root)
        s.items, s.dialogs, s.filter, s.q = {}, {}, "all", queue.Queue()
        s.queue_on, s.sched, s._saved, s._sig = False, {"start": "", "stop": "", "exit": False, "off": False, "on": False}, 0, None
        s.integration = start_server(s.q)
        s._menu()
        s._toolbar()
        s._body()
        s._status()
        s._load()
        s.rebuild()
        s.root.protocol("WM_DELETE_WINDOW", s.close)
        if "--minimized" in sys.argv:
            s.root.iconify()
        s.root.after(500, s.refresh)

    # ---------- menus / toolbar ----------
    def _menu(s):
        def M(parent=None):
            return tk.Menu(parent or s.root, tearoff=0, bg=BG2, fg=FG, activebackground=SEL, activeforeground="white", bd=0)
        bar = M()
        tasks = M(bar)
        tasks.add_command(label="Add new download", command=s.add_dialog)
        tasks.add_command(label="Add batch download", command=s.batch_dialog)
        tasks.add_command(label="Add batch download from clipboard", command=s.batch_clipboard)
        tasks.add_separator()
        tasks.add_command(label="Export links to file...", command=s.export)
        tasks.add_command(label="Import links from file...", command=s.import_)
        tasks.add_separator()
        tasks.add_command(label="Exit", command=s.close)
        fl = M(bar)
        fl.add_command(label="Open", command=s.open_file)
        fl.add_command(label="Open folder", command=s.open_folder)
        fl.add_command(label="Copy address to clipboard", command=s.copy_link)
        fl.add_command(label="Properties", command=s.show_dialog)
        dl = M(bar)
        dl.add_command(label="Resume", command=s.resume)
        dl.add_command(label="Stop", command=s.pause)
        dl.add_command(label="Stop All", command=s.pause_all)
        dl.add_separator()
        dl.add_command(label="Delete", command=lambda: s.remove(False))
        dl.add_command(label="Delete and remove file", command=lambda: s.remove(True))
        dl.add_command(label="Delete all completed", command=s.clear_done)
        dl.add_separator()
        dl.add_command(label="Scheduler", command=s.scheduler)
        dl.add_command(label="Start queue", command=s.start_queue)
        dl.add_command(label="Stop queue", command=s.stop_queue)
        dl.add_separator()
        dl.add_command(label="Options", command=s.options)
        s.show_cats = tk.BooleanVar(value=True)
        vw = M(bar)
        vw.add_checkbutton(label="Categories", variable=s.show_cats, command=s.toggle_cats)
        hp = M(bar)
        hp.add_command(label="Tip of the Day", command=s.tip)
        hp.add_command(label="Melvin home page", command=lambda: s.say("Melvin Downloader is free and open source (MIT).\nYour code lives on your GitHub repo."))
        hp.add_separator()
        hp.add_command(label="About Melvin", command=s.about)
        hp.add_command(label="Tell a friend", command=s.tell)
        for n, m in (("Tasks", tasks), ("File", fl), ("Downloads", dl), ("View", vw), ("Help", hp)):
            bar.add_cascade(label=n, menu=m)
        s.root.config(menu=bar)

    def _toolbar(s):
        tb = tk.Frame(s.root, bg=BG)
        tb.pack(fill="x")
        for ico, txt, cmd in (("＋", "Add URL", s.add_dialog), ("▶", "Resume", s.resume), ("■", "Stop", s.pause), ("▣", "Stop All", s.pause_all),
                              ("✖", "Delete", lambda: s.remove(False)), ("☑", "Delete C...", s.clear_done), ("⚙", "Options", s.options),
                              ("⏰", "Scheduler", s.scheduler), ("⏩", "Start Queue", s.start_queue), ("⏹", "Stop Queue", s.stop_queue), ("✉", "Tell a Friend", s.tell)):
            f = tk.Frame(tb, bg=BG, padx=8, pady=3, cursor="hand2")
            a = tk.Label(f, text=ico, bg=BG, fg=ACCENT, font=("Segoe UI Symbol", 17))
            b = tk.Label(f, text=txt, bg=BG, fg=FG, font=("Segoe UI", 8))
            a.pack()
            b.pack()
            for w in (f, a, b):
                w.bind("<Button-1>", lambda e, c=cmd: c())
                w.bind("<Enter>", lambda e, f=f, a=a, b=b: [x.config(bg=HOVER) for x in (f, a, b)])
                w.bind("<Leave>", lambda e, f=f, a=a, b=b: [x.config(bg=BG) for x in (f, a, b)])
            f.pack(side="left")
        tk.Frame(s.root, bg=BORDER, height=1).pack(fill="x")

    def _body(s):
        s.pw = ttk.PanedWindow(s.root, orient="horizontal")
        s.pw.pack(fill="both", expand=True)
        s.cat = ttk.Treeview(s.pw, show="tree", selectmode="browse")
        s.cat.insert("", "end", "all", text="All Downloads", open=True)
        for c in CATS:
            s.cat.insert("all", "end", "c:" + c, text=c)
        s.cat.insert("", "end", "unf", text="Unfinished")
        s.cat.insert("", "end", "fin", text="Finished")
        s.cat.insert("", "end", "qs", text="Queues", open=True)
        s.cat.insert("qs", "end", "q:main", text="Main download queue")
        s.cat.selection_set("all")
        s.cat.bind("<<TreeviewSelect>>", s.on_cat)
        s.pw.add(s.cat, weight=0)
        right = ttk.Frame(s.pw)
        s.tv = ttk.Treeview(right, columns=[c[0] for c in s.COLS], show="headings", selectmode="extended")
        for k, t, w in s.COLS:
            s.tv.heading(k, text=t)
            s.tv.column(k, width=w, anchor="w", stretch=(k == "name"))
        sb = ttk.Scrollbar(right, orient="vertical", command=s.tv.yview)
        s.tv.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        s.tv.pack(fill="both", expand=True)
        s.pw.add(right, weight=1)
        s.tv.bind("<Double-1>", lambda e: s.dbl())
        s.tv.bind("<Button-3>", s.ctx)
        s.tv.bind("<Delete>", lambda e: s.remove(False))
        s.root.after(50, lambda: s.pw.sashpos(0, 170))
        s.cmenu = tk.Menu(s.root, tearoff=0, bg=BG2, fg=FG, activebackground=SEL, activeforeground="white")
        for lbl, cmd in (("Open", s.open_file), ("Open folder", s.open_folder), (None, None), ("Resume", s.resume), ("Stop", s.pause),
                         ("Show progress window", s.show_dialog), (None, None), ("Copy address to clipboard", s.copy_link),
                         ("Delete", lambda: s.remove(False)), ("Delete and remove file", lambda: s.remove(True))):
            s.cmenu.add_separator() if lbl is None else s.cmenu.add_command(label=lbl, command=cmd)

    def _status(s):
        s.sb = tk.Label(s.root, text="", bg=BG, fg=MUTED, anchor="w", padx=8)
        s.sb.pack(fill="x", side="bottom")

    # ---------- list handling ----------
    def toggle_cats(s):
        if s.show_cats.get():
            s.pw.insert(0, s.cat, weight=0)
        else:
            s.pw.forget(s.cat)

    def on_cat(s, e=None):
        sel = s.cat.selection()
        s.filter = sel[0] if sel else "all"
        s.rebuild()

    def match(s, d):
        f = s.filter
        if f == "all":
            return True
        if f == "unf":
            return d.state != "Done"
        if f == "fin":
            return d.state == "Done"
        if f == "q:main" or f == "qs":
            return d.q
        if f.startswith("c:"):
            return category(d.name) == f[2:]
        return True

    def rebuild(s):
        s.tv.delete(*s.tv.get_children())
        for d in sorted(s.items.values(), key=lambda d: d.added):
            if s.match(d):
                s.tv.insert("", "end", iid=str(d.id), values=s.vals(d))
        s._sig = tuple(sorted(s.items))

    def vals(s, d):
        st = {"Done": "Complete", "Error": "Error", "Paused": "%.2f%%" % d.pct() if d.size and d.done() else "Paused",
              "Queued": "Queued"}.get(d.state, "%.2f%%" % d.pct() if d.size else "Receiving")
        last = time.strftime("%b %d %H:%M:%S", time.localtime(d.tried)) if d.tried else ""
        return (d.name, "●" if d.q else "", fmt(d.size) if d.size else "", st,
                fmt_eta(d.eta()) if d.state == "Downloading" else "", "%s/s" % fmt(d.speed) if d.state == "Downloading" and d.speed else "",
                last, d.error if d.state == "Error" else d.desc)

    def sel(s):
        return [s.items[int(i)] for i in s.tv.selection() if int(i) in s.items]

    def ctx(s, e):
        i = s.tv.identify_row(e.y)
        if i:
            if i not in s.tv.selection():
                s.tv.selection_set(i)
            s.cmenu.tk_popup(e.x_root, e.y_root)

    def dbl(s):
        for d in s.sel():
            if d.state == "Done":
                open_path(d.path)
            else:
                s.show_dialog()

    # ---------- adding ----------
    def clip_url(s):
        try:
            c = s.root.clipboard_get().strip()
            return c if c.startswith(("http://", "https://")) and "\n" not in c else ""
        except Exception:
            return ""

    def add_dialog(s):
        t = mkdlg(s.root, "Enter new address to download", 520, 140)
        ttk.Label(t, text="Address").pack(anchor="w", padx=14, pady=(14, 2))
        v = tk.StringVar(value=s.clip_url())
        e = ttk.Entry(t, textvariable=v)
        e.pack(fill="x", padx=14)
        e.focus_set()
        e.select_range(0, "end")

        def go(ev=None):
            u = v.get().strip()
            t.destroy()
            if u.startswith(("http://", "https://")):
                s.new_download(u)
            elif u:
                messagebox.showwarning(APP, "Only http(s) links are supported.")
        b = ttk.Frame(t)
        b.pack(fill="x", padx=14, pady=14)
        ttk.Button(b, text="Cancel", command=t.destroy).pack(side="right")
        ttk.Button(b, text="OK", style="Accent.TButton", command=go).pack(side="right", padx=6)
        t.bind("<Return>", go)

    def new_download(s, url, referer="", cookie="", ua=""):
        d = Download(url, cfg["folder"], cfg["conns"], referer, cookie, ua)
        d.limit = 0
        if not cfg["ask_info"]:
            s.register(d)
            d.start()
            s.after_start(d)
            return
        # probe in background, then show File Info dialog
        res = {}

        def work():
            try:
                d.probe()
                res["ok"] = True
            except Exception as ex:
                res["err"] = str(ex)
        th = threading.Thread(target=work, daemon=True)
        th.start()

        def wait():
            if th.is_alive():
                s.root.after(100, wait)
            elif "err" in res:
                messagebox.showerror(APP, "Cannot get file info:\n%s" % res["err"])
            else:
                s.info_dialog(d)
        s.root.after(100, wait)

    def info_dialog(s, d):
        t = mkdlg(s.root, "Download File Info", 560, 300)
        cat0 = category(d.name)
        v_name, v_cat = tk.StringVar(value=d.name), tk.StringVar(value=cat0 or "General")
        ttk.Label(t, text=d.url, wraplength=530).grid(row=0, column=0, columnspan=3, sticky="w", padx=14, pady=10)
        ttk.Label(t, text="Category").grid(row=1, column=0, sticky="w", padx=14)
        ttk.Combobox(t, textvariable=v_cat, values=["General"] + list(CATS), state="readonly", width=20).grid(row=1, column=1, sticky="w")
        v_dir = tk.StringVar()

        def pick_dir(*a):
            c = v_cat.get()
            v_dir.set(cfg["cat_dirs"].get(c, "") if cfg["use_cat_dirs"] and cfg["cat_dirs"].get(c) else cfg["folder"])
        pick_dir()
        v_cat.trace_add("write", pick_dir)
        ttk.Label(t, text="Save As").grid(row=2, column=0, sticky="w", padx=14, pady=8)
        ttk.Entry(t, textvariable=v_dir, width=50).grid(row=2, column=1, columnspan=2, sticky="ew")
        ttk.Button(t, text="...", width=3, command=lambda: v_dir.set(filedialog.askdirectory(initialdir=v_dir.get()) or v_dir.get())).grid(row=2, column=3, padx=6)
        ttk.Label(t, text="File name").grid(row=3, column=0, sticky="w", padx=14)
        ttk.Entry(t, textvariable=v_name, width=50).grid(row=3, column=1, columnspan=2, sticky="ew")
        ttk.Label(t, text="Size: %s    Resume: %s" % (fmt(d.size) if d.size else "unknown", "Yes" if d.ranged else "No"), style="Muted.TLabel").grid(row=4, column=0, columnspan=3, sticky="w", padx=14, pady=10)
        t.columnconfigure(2, weight=1)

        def commit(start):
            d.name, d.folder = safe_name(v_name.get()), v_dir.get()
            d.fixed = False
            t.destroy()
            s.register(d)
            if start:
                d.start()
                s.after_start(d)
            else:
                d.q = True
                d.state = "Queued"
        b = ttk.Frame(t)
        b.grid(row=5, column=0, columnspan=4, sticky="e", padx=14, pady=14)
        ttk.Button(b, text="Cancel", command=t.destroy).pack(side="right")
        ttk.Button(b, text="Start Download", style="Accent.TButton", command=lambda: commit(True)).pack(side="right", padx=6)
        ttk.Button(b, text="Download Later", command=lambda: commit(False)).pack(side="right")

    def register(s, d):
        s.items[d.id] = d
        s.rebuild()
        s.save()

    def after_start(s, d):
        if cfg["show_progress"]:
            s.show_dialog(d)

    def batch_dialog(s, text=""):
        t = mkdlg(s.root, "Add batch download", 560, 340)
        ttk.Label(t, text="One link per line").pack(anchor="w", padx=14, pady=(12, 2))
        box = tk.Text(t, bg=PANEL, fg=FG, insertbackground=FG, relief="flat", height=12)
        box.pack(fill="both", expand=True, padx=14)
        box.insert("1.0", text)

        def go():
            urls = [u.strip() for u in box.get("1.0", "end").splitlines() if u.strip().startswith(("http://", "https://"))]
            t.destroy()
            for u in urls:
                d = Download(u, cfg["folder"], cfg["conns"])
                d.q = True
                s.items[d.id] = d
            s.rebuild()
            s.save()
            if urls:
                s.start_queue()
        b = ttk.Frame(t)
        b.pack(fill="x", padx=14, pady=10)
        ttk.Button(b, text="Cancel", command=t.destroy).pack(side="right")
        ttk.Button(b, text="OK (start queue)", style="Accent.TButton", command=go).pack(side="right", padx=6)

    def batch_clipboard(s):
        try:
            s.batch_dialog(s.root.clipboard_get())
        except Exception:
            s.batch_dialog()

    def export(s):
        p = filedialog.asksaveasfilename(defaultextension=".txt", filetypes=[("Text", "*.txt")])
        if p:
            with open(p, "w") as f:
                f.write("\n".join(d.url for d in s.items.values()))

    def import_(s):
        p = filedialog.askopenfilename(filetypes=[("Text", "*.txt"), ("All", "*.*")])
        if p:
            with open(p) as f:
                s.batch_dialog(f.read())

    # ---------- actions ----------
    def resume(s):
        for d in s.sel():
            d.start()
            s.after_start(d)

    def pause(s):
        for d in s.sel():
            d.pause()

    def pause_all(s):
        for d in s.items.values():
            d.pause()
        s.queue_on = False

    def remove(s, delete_file=False):
        sel = s.sel()
        if not sel:
            return
        if not messagebox.askyesno(APP, "Do you want to delete %d download(s)%s?" % (len(sel), " and their files" if delete_file else "")):
            return
        for d in sel:
            d.pause()
            if delete_file:
                for p in (d.path, d.part):
                    try:
                        os.remove(p)
                    except Exception:
                        pass
            s.items.pop(d.id, None)
        s.rebuild()
        s.save()

    def clear_done(s):
        for i in [i for i, d in s.items.items() if d.state == "Done"]:
            s.items.pop(i)
        s.rebuild()
        s.save()

    def open_file(s):
        for d in s.sel():
            open_path(d.path)

    def open_folder(s):
        for d in s.sel():
            reveal(d.path)

    def copy_link(s):
        s.root.clipboard_clear()
        s.root.clipboard_append("\n".join(d.url for d in s.sel()))

    def show_dialog(s, d=None):
        for d in ([d] if d else s.sel()):
            if d.state == "Done":
                continue
            if d.id in s.dialogs:
                s.dialogs[d.id].t.lift()
            else:
                s.dialogs[d.id] = DlDialog(s, d)

    # ---------- queue / scheduler ----------
    def start_queue(s):
        s.queue_on = True

    def stop_queue(s):
        s.queue_on = False
        for d in s.items.values():
            if d.q and d.state == "Downloading":
                d.pause()

    def scheduler(s):
        t = mkdlg(s.root, "Scheduler", 380, 260)
        on, st, sp = tk.BooleanVar(value=s.sched["on"]), tk.StringVar(value=s.sched["start"] or "23:00"), tk.StringVar(value=s.sched["stop"] or "06:00")
        ex, off = tk.BooleanVar(value=s.sched["exit"]), tk.BooleanVar(value=s.sched["off"])
        ttk.Checkbutton(t, text="Enable scheduler for the main queue", variable=on).pack(anchor="w", padx=14, pady=(14, 6))
        r = ttk.Frame(t)
        r.pack(anchor="w", padx=14)
        ttk.Label(r, text="Start download at (HH:MM)").grid(row=0, column=0, sticky="w", pady=3)
        ttk.Entry(r, textvariable=st, width=8).grid(row=0, column=1, padx=8)
        ttk.Label(r, text="Stop download at (HH:MM)").grid(row=1, column=0, sticky="w", pady=3)
        ttk.Entry(r, textvariable=sp, width=8).grid(row=1, column=1, padx=8)
        ttk.Checkbutton(t, text="Exit Melvin when done", variable=ex).pack(anchor="w", padx=14, pady=(10, 0))
        ttk.Checkbutton(t, text="Turn off computer when done", variable=off).pack(anchor="w", padx=14)

        def ok():
            s.sched.update(on=on.get(), start=st.get().strip(), stop=sp.get().strip(), exit=ex.get(), off=off.get())
            t.destroy()
        b = ttk.Frame(t)
        b.pack(fill="x", padx=14, pady=14, side="bottom")
        ttk.Button(b, text="Cancel", command=t.destroy).pack(side="right")
        ttk.Button(b, text="OK", style="Accent.TButton", command=ok).pack(side="right", padx=6)

    def _schedule_tick(s):
        if s.sched["on"]:
            now = time.strftime("%H:%M")
            if now == s.sched["start"] and not s.queue_on and s._last_min != now:
                s.queue_on = True
            if now == s.sched["stop"] and s._last_min != now:
                s.stop_queue()
            s._last_min = now

    _last_min = ""

    def _queue_tick(s):
        if not s.queue_on:
            return
        waiting = [d for d in sorted(s.items.values(), key=lambda d: d.added) if d.q and d.state in ("Queued", "Paused") and not d.stop.is_set() or (d.q and d.state == "Queued")]
        active = sum(1 for d in s.items.values() if d.q and d.state == "Downloading")
        for d in waiting:
            if active >= cfg["max_active"]:
                break
            d.start()
            active += 1
        if not waiting and active == 0:
            s.queue_on = False
            if s.sched["on"] and s.sched["off"]:
                subprocess.Popen(["shutdown", "/s", "/t", "60"])
            if s.sched["on"] and s.sched["exit"]:
                s.close()

    # ---------- options ----------
    def options(s):
        t = mkdlg(s.root, "Options", 700, 470)
        nb = ttk.Notebook(t)
        nb.pack(fill="both", expand=True, padx=8, pady=8)
        V = {}
        pages = {}
        for n in ("General", "File types", "Save to", "Downloads", "Connection", "Proxy / Logins", "Sounds"):
            pages[n] = ttk.Frame(nb, padding=12)
            nb.add(pages[n], text=n)

        def chk(page, key, text, row):
            V[key] = tk.BooleanVar(value=bool(cfg[key]))
            ttk.Checkbutton(page, text=text, variable=V[key]).grid(row=row, column=0, columnspan=3, sticky="w", pady=3)

        def ent(page, key, text, row, w=40, browse=False, var=None):
            ttk.Label(page, text=text).grid(row=row, column=0, sticky="w", pady=4)
            V[key] = var or tk.StringVar()
            ttk.Entry(page, textvariable=V[key], width=w).grid(row=row, column=1, sticky="w", padx=6)
            if browse:
                ttk.Button(page, text="...", width=3, command=lambda: V[key].set(filedialog.askdirectory(initialdir=V[key].get()) or V[key].get())).grid(row=row, column=2)

        g = pages["General"]
        chk(g, "startup", "Launch Melvin Downloader on Windows startup", 0)
        chk(g, "ask_info", "Show 'Download File Info' dialog before downloading", 1)
        chk(g, "show_progress", "Show the download progress window when a download starts", 2)
        chk(g, "complete_dialog", "Show 'Download complete' dialog", 3)
        ttk.Label(g, text="Browser integration: %s (127.0.0.1:%d)\nInstall the Melvin Chrome extension to capture downloads." % ("on" if s.integration else "OFF - port busy", PORT), style="Muted.TLabel").grid(row=4, column=0, columnspan=3, sticky="w", pady=14)
        ft = pages["File types"]
        ttk.Label(ft, text="Extensions per category (space separated)", style="Muted.TLabel").grid(row=0, column=0, columnspan=2, sticky="w")
        for i, c in enumerate(CATS, 1):
            ent(ft, "x:" + c, c, i, 50, var=tk.StringVar(value=cfg["exts"].get(c, "")))
        sv = pages["Save to"]
        ent(sv, "folder", "Default folder", 0, 40, True, tk.StringVar(value=cfg["folder"]))
        chk(sv, "use_cat_dirs", "Use a separate folder for each category", 1)
        for i, c in enumerate(CATS, 2):
            ent(sv, "d:" + c, c, i, 40, True, tk.StringVar(value=cfg["cat_dirs"].get(c, "")))
        dw = pages["Downloads"]
        ttk.Label(dw, text="Connections per download").grid(row=0, column=0, sticky="w", pady=6)
        V["conns"] = tk.IntVar(value=cfg["conns"])
        ttk.Spinbox(dw, from_=1, to=32, width=6, textvariable=V["conns"]).grid(row=0, column=1, sticky="w", padx=6)
        ttk.Label(dw, text="Simultaneous downloads in queue").grid(row=1, column=0, sticky="w", pady=6)
        V["max_active"] = tk.IntVar(value=cfg["max_active"])
        ttk.Spinbox(dw, from_=1, to=10, width=6, textvariable=V["max_active"]).grid(row=1, column=1, sticky="w", padx=6)
        ttk.Label(dw, text="Overall speed limit, KB/s (0 = none)").grid(row=2, column=0, sticky="w", pady=6)
        V["limit"] = tk.IntVar(value=cfg["limit"])
        ttk.Spinbox(dw, from_=0, to=1000000, width=8, textvariable=V["limit"]).grid(row=2, column=1, sticky="w", padx=6)
        ttk.Label(dw, text="More connections is not always faster - many servers limit each IP to 8-16.", style="Muted.TLabel").grid(row=3, column=0, columnspan=3, sticky="w", pady=10)
        cn = pages["Connection"]
        ttk.Label(cn, text="Melvin uses your system network settings.\nSet a proxy on the next tab if you need one.", style="Muted.TLabel").pack(anchor="w")
        px = pages["Proxy / Logins"]
        ent(px, "proxy", "HTTP proxy (host:port)", 0, 30, var=tk.StringVar(value=cfg["proxy"].replace("http://", "")))
        ttk.Label(px, text="Sites logins (one per line: host user password)").grid(row=1, column=0, columnspan=3, sticky="w", pady=(12, 2))
        lg = tk.Text(px, bg=PANEL, fg=FG, insertbackground=FG, relief="flat", height=8, width=60)
        lg.grid(row=2, column=0, columnspan=3)
        lg.insert("1.0", "\n".join("%s %s %s" % (h, u[0], u[1]) for h, u in cfg["logins"].items()))
        sd = pages["Sounds"]
        chk(sd, "sound_done", "Play a sound when a download completes", 0)
        chk(sd, "sound_fail", "Play a sound when a download fails", 1)

        def save():
            for k in ("startup", "ask_info", "show_progress", "complete_dialog", "use_cat_dirs", "sound_done", "sound_fail"):
                cfg[k] = bool(V[k].get())
            cfg["folder"] = V["folder"].get() or DEF["folder"]
            for c in CATS:
                cfg["exts"][c] = V["x:" + c].get()
                cfg["cat_dirs"][c] = V["d:" + c].get()
            for k in ("conns", "max_active", "limit"):
                try:
                    cfg[k] = int(V[k].get())
                except Exception:
                    pass
            p = V["proxy"].get().strip()
            cfg["proxy"] = ("http://" + p) if p and "://" not in p else p
            cfg["logins"] = {}
            for line in lg.get("1.0", "end").splitlines():
                parts = line.split(None, 2)
                if len(parts) == 3:
                    cfg["logins"][parts[0]] = [parts[1], parts[2]]
            save_cfg()
            s.set_startup(cfg["startup"])
            s.rebuild()
            t.destroy()
        b = ttk.Frame(t)
        b.pack(fill="x", padx=12, pady=(0, 12))
        ttk.Button(b, text="Cancel", command=t.destroy).pack(side="right")
        ttk.Button(b, text="OK", style="Accent.TButton", command=save).pack(side="right", padx=6)

    def set_startup(s, on):
        try:
            import winreg
            k = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_SET_VALUE)
            if on:
                exe = sys.executable if getattr(sys, "frozen", False) else '"%s" "%s"' % (sys.executable, os.path.abspath(__file__))
                winreg.SetValueEx(k, "MelvinDownloader", 0, winreg.REG_SZ, '"%s" --minimized' % exe if getattr(sys, "frozen", False) else exe + " --minimized")
            else:
                try:
                    winreg.DeleteValue(k, "MelvinDownloader")
                except FileNotFoundError:
                    pass
        except Exception:
            pass

    # ---------- misc dialogs ----------
    def say(s, msg):
        messagebox.showinfo(APP, msg)

    def tip(s):
        s.say("Tip of the Day\n\n" + random.choice(TIPS))

    def about(s):
        s.say("%s %s\nFree and open source (MIT license).\nIDM-style layout. Browser integration on 127.0.0.1:%d" % (APP, VERSION, PORT))

    def tell(s):
        msg = "I'm using Melvin Downloader - a free, open source download manager!"
        s.root.clipboard_clear()
        s.root.clipboard_append(msg)
        s.say("Message copied to clipboard:\n\n" + msg)

    def complete_dialog(s, d):
        t = mkdlg(s.root, "Download complete", 440, 190, modal=False)
        ttk.Label(t, text="Download complete", font=("Segoe UI", 11, "bold")).pack(anchor="w", padx=14, pady=(14, 4))
        ttk.Label(t, text="%s\n%s    %s" % (d.name, fmt(d.size), d.folder), wraplength=410).pack(anchor="w", padx=14)
        ttk.Label(t, text="Address: " + d.url[:70], style="Muted.TLabel").pack(anchor="w", padx=14, pady=4)
        b = ttk.Frame(t)
        b.pack(side="bottom", fill="x", padx=14, pady=12)
        ttk.Button(b, text="Close", command=t.destroy).pack(side="right")
        ttk.Button(b, text="Open folder", command=lambda: (reveal(d.path), t.destroy())).pack(side="right", padx=6)
        ttk.Button(b, text="Open", style="Accent.TButton", command=lambda: (open_path(d.path), t.destroy())).pack(side="right")

    # ---------- main loop ----------
    def refresh(s):
        try:
            while True:
                j = s.q.get_nowait()
                s.new_download(j["url"], j["referer"], j["cookie"], j["ua"])
                s.root.deiconify()
                s.root.lift()
        except queue.Empty:
            pass
        s._schedule_tick()
        s._queue_tick()
        speed, active = 0.0, 0
        for d in list(s.items.values()):
            d.tick()
            if d.state == "Downloading":
                active += 1
                speed += d.speed
            if d.state in ("Done", "Error") and not d.notified:
                d.notified = True
                s.on_finished(d)
        for iid in s.tv.get_children():
            d = s.items.get(int(iid))
            if d:
                s.tv.item(iid, values=s.vals(d))
        for dlg in list(s.dialogs.values()):
            try:
                dlg.update()
            except tk.TclError:
                s.dialogs.pop(dlg.d.id, None)
        s.sb.config(text="↓ %s/s  •  %d active  •  %d total      Browser integration: %s (127.0.0.1:%d)  •  %s" % (
            fmt(speed), active, len(s.items), "on" if s.integration else "OFF", PORT, cfg["folder"]))
        if time.time() - s._saved > 5:
            s.save()
        s.root.after(500, s.refresh)

    def on_finished(s, d):
        if d.state == "Done":
            if cfg["sound_done"]:
                beep("ok")
            if d.id in s.dialogs:
                s.dialogs[d.id].close()
            if cfg["complete_dialog"] and not d.after:
                s.complete_dialog(d)
            if d.after == "folder":
                reveal(d.path)
            elif d.after == "exit":
                s.close()
            elif d.after == "shutdown":
                subprocess.Popen(["shutdown", "/s", "/t", "60"])
        elif cfg["sound_fail"]:
            beep("fail")
        s.rebuild()
        s.save()

    # ---------- persistence ----------
    def save(s):
        s._saved = time.time()
        try:
            os.makedirs(HOME, exist_ok=True)
            with open(SESSION + ".tmp", "w") as f:
                json.dump([d.to_json() for d in s.items.values()], f)
            os.replace(SESSION + ".tmp", SESSION)
        except Exception:
            pass

    def _load(s):
        try:
            with open(SESSION) as f:
                data = json.load(f)
            if isinstance(data, dict):
                data = list(data.values())
            for j in data:
                d = Download.from_json(j)
                if d.id in s.items:
                    Download._ids += 1
                    d.id = Download._ids
                s.items[d.id] = d
        except Exception:
            pass

    def close(s):
        for d in s.items.values():
            d.pause()
        s.save()
        s.root.destroy()


if __name__ == "__main__":
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    App().root.mainloop()
