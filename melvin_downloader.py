#!/usr/bin/env python3
"""Melvin Downloader 2 - free, open-source, multi-connection download manager.
License: MIT.  Pure Python 3.8+ (tkinter), no third-party dependencies."""
import json, os, queue, re, subprocess, sys, threading, time, tkinter as tk
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from tkinter import ttk, filedialog, messagebox
from urllib.parse import urlparse, unquote
from urllib.request import Request, urlopen

APP, VERSION, PORT = "Melvin Downloader", "2.0", 9614
BUF = 256 * 1024            # read size per chunk
MIN_SPLIT = 512 * 1024      # smallest piece worth splitting again
UA = "Mozilla/5.0 (compatible; MelvinDownloader/2.0)"
HOME = os.path.join(os.path.expanduser("~"), ".melvin_downloader")
SESSION, CFG = os.path.join(HOME, "session.json"), os.path.join(HOME, "settings.json")

# ---------- colours ----------
BG, BG2, PANEL, PANEL2, HOVER = "#12141a", "#0d0f14", "#1a1d26", "#242836", "#2e3346"
BORDER, FG, MUTED = "#2a2f3d", "#e8eaf0", "#8b93a7"
ACCENT, ACCENT_H, GREEN, RED, SEL = "#4f8cff", "#6aa0ff", "#3ecf8e", "#ff5d6c", "#2a3a5e"
ICONS = {}
for _e, _i in {"🎬": ".mp4 .mkv .avi .mov .webm .flv", "🎵": ".mp3 .flac .wav .m4a .ogg .aac",
               "🖼": ".jpg .jpeg .png .gif .webp .bmp .svg", "📦": ".zip .rar .7z .tar .gz .xz .bz2",
               "💿": ".iso .img .dmg", "⚙": ".exe .msi .apk .deb .rpm", "📕": ".pdf .epub .doc .docx .xls .xlsx .ppt .pptx"}.items():
    for _x in _i.split():
        ICONS[_x] = _e


def fmt(n):
    n = float(n)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.1f} PB"


def fmt_eta(s):
    if s <= 0 or s > 8_640_000:
        return ""
    h, r = divmod(int(s), 3600)
    m, sec = divmod(r, 60)
    return f"{h}h {m:02d}m" if h else (f"{m}m {sec:02d}s" if m else f"{sec}s")


def safe_name(n):
    return re.sub(r'[\\/:*?"<>|\r\n\t]', "_", n).strip(" .")[:180] or "download.bin"


def unique_name(folder, name):
    base, ext = os.path.splitext(name)
    n, i = name, 1
    while os.path.exists(os.path.join(folder, n)) or os.path.exists(os.path.join(folder, n + ".part")):
        n, i = f"{base} ({i}){ext}", i + 1
    return n


def open_path(p):
    try:
        if sys.platform.startswith("win"):
            os.startfile(p)
        else:
            subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", p])
    except Exception:
        pass


def reveal(p):
    try:
        if sys.platform.startswith("win") and os.path.exists(p):
            subprocess.Popen(["explorer", "/select,", os.path.normpath(p)])
        else:
            open_path(os.path.dirname(p) if os.path.exists(p) else p)
    except Exception:
        pass


def load_cfg():
    c = {"folder": os.path.join(os.path.expanduser("~"), "Downloads"), "conns": 16, "max_active": 3}
    try:
        with open(CFG) as f:
            c.update(json.load(f))
    except Exception:
        pass
    return c


# =====================================================================
#  Download engine: dynamic segmentation (idle connections split the
#  biggest remaining piece, so all connections stay busy to the end)
# =====================================================================
class Seg:
    __slots__ = ("start", "pos", "end", "claimed")

    def __init__(s, start, end, pos=None):
        s.start, s.end, s.claimed = start, end, False
        s.pos = start if pos is None else pos

    @property
    def done(s):
        return s.pos > s.end

    def got(s):
        return max(0, min(s.pos, s.end + 1) - s.start)


class Download:
    _ids = 0

    def __init__(self, url, folder, conns=16, referer="", cookie="", ua=""):
        Download._ids += 1
        self.id, self.url, self.eff, self.folder, self.conns = Download._ids, url, url, folder, conns
        self.hdr = {"User-Agent": ua or UA}
        if referer:
            self.hdr["Referer"] = referer
        if cookie:
            self.hdr["Cookie"] = cookie
        self.name = safe_name(unquote(os.path.basename(urlparse(url).path)))
        self.size, self.segs, self.ranged, self.single = 0, [], False, 0
        self.ready = self.fixed = False
        self.state, self.error = "Queued", ""
        self.stop, self.lock, self.thread = threading.Event(), threading.Lock(), None
        self.speed, self._last = 0.0, (time.time(), 0)

    # ----- properties -----
    path = property(lambda s: os.path.join(s.folder, s.name))
    part = property(lambda s: s.path + ".part")
    alive = property(lambda s: bool(s.thread and s.thread.is_alive()))

    @property
    def done(self):
        if self.state == "Done" and self.size:
            return self.size
        return sum(s.got() for s in list(self.segs)) if self.ranged else self.single

    # ----- control -----
    def start(self):
        if self.alive:
            return
        self.stop.clear()
        self.state, self.error = "Connecting", ""
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def pause(self):
        self.stop.set()
        if self.state in ("Queued", "Connecting", "Downloading"):
            self.state = "Paused"

    def tick(self):
        now, d = time.time(), self.done
        t0, d0 = self._last
        if now - t0 >= 0.5:
            inst = max(0.0, (d - d0) / (now - t0))
            self.speed = inst if self.speed == 0 else self.speed * 0.6 + inst * 0.4
            self._last = (now, d)
        if self.state != "Downloading":
            self.speed = 0.0

    # ----- persistence -----
    def to_json(self):
        return {"url": self.url, "folder": self.folder, "name": self.name, "size": self.size,
                "ranged": self.ranged, "conns": self.conns, "state": self.state,
                "referer": self.hdr.get("Referer", ""), "fixed": self.fixed,
                "segs": [[s.start, s.end, s.pos] for s in list(self.segs)]}

    @classmethod
    def from_json(cls, j):
        d = cls(j["url"], j["folder"], j.get("conns", 16), j.get("referer", ""))
        d.name, d.size, d.ranged, d.fixed = j["name"], j.get("size", 0), j.get("ranged", False), True
        d.segs = [Seg(a, b, c) for a, b, c in j.get("segs", [])]
        d.ready = bool(d.ranged and d.segs)
        d.state = "Done" if j.get("state") == "Done" else "Paused"
        return d

    # ----- internals -----
    def _run(self):
        try:
            if not self.ready:
                self._prepare()
            if self.stop.is_set():
                self.state = "Paused"
                return
            self.state = "Downloading"
            self._run_ranged() if self.ranged else self._run_single()
            if self.state == "Error":
                return
            if self.stop.is_set():
                self.state = "Paused"
                return
            self._finish()
        except Exception as e:
            self.state, self.error = "Error", str(e)

    def _prepare(self):
        req = Request(self.url, headers={**self.hdr, "Range": "bytes=0-0"})
        with urlopen(req, timeout=20) as r:
            self.eff = r.geturl()
            cd = r.headers.get("Content-Disposition", "")
            m = re.search(r"filename\*\s*=\s*(?:UTF-8'')?([^;]+)", cd, re.I) or \
                re.search(r'filename\s*=\s*"?([^";]+)"?', cd, re.I)
            if m:
                self.name = safe_name(unquote(m.group(1)).strip().strip('"'))
            cr = r.headers.get("Content-Range", "")
            if r.status == 206 and "/" in cr and cr.rsplit("/", 1)[1].isdigit():
                self.size, self.ranged = int(cr.rsplit("/", 1)[1]), True
            else:
                self.size, self.ranged = int(r.headers.get("Content-Length") or 0), False
        os.makedirs(self.folder, exist_ok=True)
        if not self.fixed:
            self.name, self.fixed = unique_name(self.folder, self.name), True
        self.ranged = self.ranged and self.size > 0
        if self.ranged:
            n = max(1, min(self.conns, self.size // MIN_SPLIT))
            step = self.size // n
            self.segs = [Seg(i * step, (i + 1) * step - 1 if i < n - 1 else self.size - 1) for i in range(n)]
            with open(self.part, "wb") as f:
                f.truncate(self.size)
        else:
            self.segs = []
            open(self.part, "wb").close()
        self.ready = True

    def _run_ranged(self):
        for s in self.segs:
            s.claimed = False
        n = self.conns if self.size > MIN_SPLIT else 1
        ts = [threading.Thread(target=self._worker, daemon=True) for _ in range(n)]
        [t.start() for t in ts]
        [t.join() for t in ts]

    def _worker(self):
        try:
            with open(self.part, "r+b") as f:
                while not self.stop.is_set():
                    seg = self._claim()
                    if seg is None:
                        return
                    self._fetch(seg, f)
        except Exception as e:
            self._fail(str(e))

    def _claim(self):
        with self.lock:
            for s in self.segs:
                if not s.claimed and not s.done:
                    s.claimed = True
                    return s
            best, rem = None, 0
            for s in self.segs:
                r = s.end - s.pos + 1
                if s.claimed and r > rem:
                    best, rem = s, r
            if best is None or rem < MIN_SPLIT:
                return None
            mid = best.pos + rem // 2          # steal the back half of the biggest piece
            new = Seg(mid, best.end)
            new.claimed = True
            best.end = mid - 1
            self.segs.append(new)
            return new

    def _fetch(self, seg, f):
        fails = 0
        while seg.pos <= seg.end and not self.stop.is_set():
            p0 = seg.pos
            try:
                req = Request(self.eff, headers={**self.hdr, "Range": f"bytes={seg.pos}-{seg.end}"})
                with urlopen(req, timeout=15) as r:
                    if r.status != 206:
                        raise IOError("Server stopped honoring ranges")
                    while not self.stop.is_set():
                        n = seg.end - seg.pos + 1
                        if n <= 0:
                            return
                        data = r.read(min(BUF, n))
                        if not data:
                            break
                        f.seek(seg.pos)
                        f.write(data)
                        seg.pos += len(data)
                if seg.pos <= seg.end and not self.stop.is_set():
                    raise IOError("Connection closed early")
            except Exception as e:
                fails = 0 if seg.pos > p0 else fails
                fails += 1
                if fails >= 6:
                    self._fail(str(e))
                    return
                time.sleep(min(fails, 4))

    def _run_single(self):
        self.single = 0
        with urlopen(Request(self.eff, headers=self.hdr), timeout=15) as r, open(self.part, "wb") as f:
            while not self.stop.is_set():
                data = r.read(BUF)
                if not data:
                    return
                f.write(data)
                self.single += len(data)
        self.ready = False      # server can't resume: restart from zero next time

    def _fail(self, msg):
        if self.state != "Paused":
            self.state, self.error = "Error", msg
        self.stop.set()

    def _finish(self):
        if self.ranged and not all(s.done for s in self.segs):
            self.state, self.error = "Error", "Incomplete download"
            return
        if not self.size:
            self.size = self.single
        os.replace(self.part, self.path)
        self.state, self.speed = "Done", 0.0


# =====================================================================
#  Browser integration: local-only server used by the extension
# =====================================================================
def start_server(q):
    class H(BaseHTTPRequestHandler):
        def _ok(self):
            o = self.headers.get("Origin", "")
            return self.headers.get("X-Melvin") == "1" and (
                not o or o.startswith(("chrome-extension://", "moz-extension://")))

        def _send(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self._send(200, {"app": "melvin", "version": VERSION}) if self.path == "/ping" and self._ok() \
                else self._send(403, {"error": "forbidden"})

        def do_POST(self):
            if self.path != "/add" or not self._ok():
                return self._send(403, {"error": "forbidden"})
            try:
                n = int(self.headers.get("Content-Length", 0))
                j = json.loads(self.rfile.read(min(n, 65536)))
                url = str(j.get("url", ""))
                if not url.startswith(("http://", "https://")):
                    raise ValueError
                q.put({"url": url, "referer": str(j.get("referer", "")),
                       "cookie": str(j.get("cookie", ""))[:16000], "ua": str(j.get("ua", ""))[:400]})
                self._send(200, {"ok": True})
            except Exception:
                self._send(400, {"error": "bad request"})

        def log_message(self, *a):
            pass

    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    except OSError:
        return False
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return True


# =====================================================================
#  GUI
# =====================================================================
class App(tk.Tk):
    FILTERS = [("all", "☰  All downloads"), ("active", "⬇  Downloading"),
               ("done", "✔  Completed"), ("stopped", "⏸  Paused / Failed")]

    def __init__(self):
        super().__init__()
        self.title(f"{APP} {VERSION}")
        self.geometry("1060x660")
        self.minsize(860, 500)
        self.configure(bg=BG)
        self.cfg, self.items, self.q = load_cfg(), [], queue.Queue()
        self.filter, self._n = "all", 0
        self.listening = False
        try:
            base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
            self.iconbitmap(os.path.join(base, "icon.ico"))
        except Exception:
            pass
        self._style()
        self._build()
        self._load_session()
        self.listening = start_server(self.q)
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.bind("<Delete>", lambda e: self.remove())
        self.bind("<Control-n>", lambda e: self.add_dialog())
        self.after(300, self.refresh)

    # ----- styling -----
    def _style(self):
        st = ttk.Style(self)
        st.theme_use("clam")
        f = ("Segoe UI", 10)
        st.configure(".", background=BG, foreground=FG, fieldbackground=PANEL2, bordercolor=BORDER,
                     lightcolor=BG, darkcolor=BG, troughcolor=BG, font=f)
        st.configure("TLabel", background=BG, foreground=FG)
        st.configure("Muted.TLabel", foreground=MUTED)
        st.configure("Side.TFrame", background=BG2)
        st.configure("Panel.TFrame", background=PANEL)
        st.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=FG, rowheight=36,
                     borderwidth=0, font=f)
        st.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        st.map("Treeview", background=[("selected", SEL)], foreground=[("selected", "#ffffff")])
        st.configure("Treeview.Heading", background=BG2, foreground=MUTED, relief="flat",
                     font=("Segoe UI", 9, "bold"), padding=(8, 7))
        st.map("Treeview.Heading", background=[("active", BG2)])
        st.configure("TButton", background=PANEL2, foreground=FG, padding=(13, 7), borderwidth=0,
                     relief="flat", focuscolor=PANEL2)
        st.map("TButton", background=[("active", HOVER)])
        st.configure("Accent.TButton", background=ACCENT, foreground="#ffffff", focuscolor=ACCENT)
        st.map("Accent.TButton", background=[("active", ACCENT_H)])
        st.configure("Side.TButton", background=BG2, foreground=MUTED, anchor="w", padding=(18, 11),
                     focuscolor=BG2)
        st.map("Side.TButton", background=[("active", PANEL)], foreground=[("active", FG)])
        st.configure("SideSel.TButton", background="#1b2640", foreground=ACCENT_H, anchor="w",
                     padding=(18, 11), focuscolor="#1b2640")
        st.map("SideSel.TButton", background=[("active", "#1b2640")])
        st.configure("TEntry", fieldbackground=PANEL2, foreground=FG, insertcolor=FG, borderwidth=0, padding=7)
        st.configure("TSpinbox", fieldbackground=PANEL2, foreground=FG, arrowcolor=FG, borderwidth=0, padding=5)
        st.configure("Vertical.TScrollbar", background=PANEL2, troughcolor=PANEL, bordercolor=PANEL,
                     lightcolor=PANEL2, darkcolor=PANEL2, arrowcolor=MUTED, borderwidth=0, gripcount=0)
        st.map("Vertical.TScrollbar", background=[("active", HOVER)])

    # ----- layout -----
    def _build(self):
        self.columnconfigure(1, weight=1)
        self.rowconfigure(0, weight=1)
        side = ttk.Frame(self, style="Side.TFrame", width=210)
        side.grid(row=0, column=0, sticky="ns")
        side.grid_propagate(False)
        tk.Label(side, text="⬇  Melvin", bg=BG2, fg=ACCENT_H, font=("Segoe UI", 18, "bold"),
                 anchor="w").pack(fill="x", padx=18, pady=(22, 0))
        tk.Label(side, text=f"Downloader {VERSION}  •  free & open source", bg=BG2, fg=MUTED,
                 font=("Segoe UI", 8), anchor="w").pack(fill="x", padx=18, pady=(0, 20))
        self.fbtns = {}
        for key, label in self.FILTERS:
            b = ttk.Button(side, text=label, style="Side.TButton", command=lambda k=key: self.set_filter(k))
            b.pack(fill="x")
            self.fbtns[key] = b
        ttk.Button(side, text="⚙  Settings", style="Side.TButton", command=self.settings_dialog).pack(
            fill="x", side="bottom", pady=(0, 14))
        ttk.Button(side, text="🧹  Clear completed", style="Side.TButton", command=self.clear_done).pack(
            fill="x", side="bottom")

        main = ttk.Frame(self)
        main.grid(row=0, column=1, sticky="nsew")
        main.columnconfigure(0, weight=1)
        main.rowconfigure(1, weight=1)
        bar = ttk.Frame(main)
        bar.grid(row=0, column=0, sticky="ew", padx=14, pady=12)
        ttk.Button(bar, text="＋  Add URL", style="Accent.TButton", command=self.add_dialog).pack(side="left")
        for t, c in [("▶  Resume", self.resume), ("⏸  Pause", self.pause),
                     ("⏹  Pause all", self.pause_all), ("🗑  Remove", self.remove)]:
            ttk.Button(bar, text=t, command=c).pack(side="left", padx=(8, 0))
        self.qvar = tk.StringVar()
        self.qvar.trace_add("write", lambda *a: self._rebuild())
        ttk.Entry(bar, textvariable=self.qvar, width=22).pack(side="right")
        ttk.Label(bar, text="🔍", style="Muted.TLabel").pack(side="right", padx=(0, 6))

        box = ttk.Frame(main, style="Panel.TFrame")
        box.grid(row=1, column=0, sticky="nsew", padx=14)
        box.columnconfigure(0, weight=1)
        box.rowconfigure(0, weight=1)
        cols = (("name", "Name", 230), ("size", "Size", 80), ("progress", "Progress", 185),
                ("speed", "Speed", 85), ("eta", "Time left", 75), ("status", "Status", 150))
        self.tree = ttk.Treeview(box, columns=[c[0] for c in cols], show="headings", selectmode="extended")
        for k, t, w in cols:
            self.tree.heading(k, text=t, anchor="w")
            self.tree.column(k, width=w, minwidth=(185 if k == "progress" else 60), anchor="w", stretch=(k in ("name", "status")))
        sb = ttk.Scrollbar(box, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")
        for tag, col in [("Done", GREEN), ("Error", RED), ("Paused", MUTED), ("Queued", MUTED),
                         ("Connecting", ACCENT_H), ("Downloading", FG)]:
            self.tree.tag_configure(tag, foreground=col)
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._detail())
        self.tree.bind("<Double-1>", lambda e: self.open_file())
        self.tree.bind("<Button-3>", self._ctx)
        self.tree.bind("<Button-2>", self._ctx)

        det = ttk.Frame(main, style="Panel.TFrame")
        det.grid(row=2, column=0, sticky="ew", padx=14, pady=12)
        det.columnconfigure(0, weight=1)
        self.d_title = tk.Label(det, text="", bg=PANEL, fg=FG, font=("Segoe UI", 11, "bold"), anchor="w")
        self.d_title.grid(row=0, column=0, sticky="ew", padx=14, pady=(10, 0))
        self.d_url = tk.Label(det, text="", bg=PANEL, fg=MUTED, font=("Segoe UI", 8), anchor="w")
        self.d_url.grid(row=1, column=0, sticky="ew", padx=14)
        self.map = tk.Canvas(det, height=16, bg=BG2, highlightthickness=0)
        self.map.grid(row=2, column=0, sticky="ew", padx=14, pady=8)
        self.d_stats = tk.Label(det, text="", bg=PANEL, fg=MUTED, font=("Segoe UI", 9), anchor="w")
        self.d_stats.grid(row=3, column=0, sticky="ew", padx=14, pady=(0, 10))

        foot = tk.Frame(self, bg=BG2)
        foot.grid(row=1, column=0, columnspan=2, sticky="ew")
        self.st_l = tk.Label(foot, bg=BG2, fg=MUTED, font=("Segoe UI", 9), anchor="w")
        self.st_l.pack(side="left", padx=14, pady=5)
        self.st_r = tk.Label(foot, bg=BG2, fg=MUTED, font=("Segoe UI", 9), anchor="e")
        self.st_r.pack(side="right", padx=14)

        self.menu = tk.Menu(self, tearoff=0, bg=PANEL2, fg=FG, activebackground=ACCENT,
                            activeforeground="#ffffff", bd=0, relief="flat")
        for entry in [("Open file", self.open_file), ("Open folder", self.open_folder),
                      ("Copy link", self.copy_link), None, ("Resume", self.resume), ("Pause", self.pause),
                      None, ("Remove from list", self.remove),
                      ("Remove and delete file", lambda: self.remove(True))]:
            if entry is None:
                self.menu.add_separator()
            else:
                self.menu.add_command(label=entry[0], command=entry[1])
        self.set_filter("all")

    # ----- filters / selection -----
    def set_filter(self, key):
        self.filter = key
        for k, b in self.fbtns.items():
            b.configure(style="SideSel.TButton" if k == key else "Side.TButton")
        self._rebuild()

    def _match(self, d):
        f = self.filter
        ok = (f == "all" or (f == "active" and d.state in ("Queued", "Connecting", "Downloading"))
              or (f == "done" and d.state == "Done") or (f == "stopped" and d.state in ("Paused", "Error")))
        q = self.qvar.get().strip().lower()
        return ok and (not q or q in d.name.lower() or q in d.url.lower())

    def _rebuild(self):
        if hasattr(self, "tree"):
            self.tree.delete(*self.tree.get_children())
            self.refresh(once=True)

    def _sel(self):
        ids = {str(d.id): d for d in self.items}
        return [ids[i] for i in self.tree.selection() if i in ids]

    def _ctx(self, e):
        iid = self.tree.identify_row(e.y)
        if iid and iid not in self.tree.selection():
            self.tree.selection_set(iid)
        if iid:
            try:
                self.menu.tk_popup(e.x_root, e.y_root)
            finally:
                self.menu.grab_release()

    # ----- actions -----
    def add_url(self, url, referer="", cookie="", ua=""):
        url = url.strip()
        if any(d.url == url and d.state != "Done" for d in self.items):
            return
        self.items.append(Download(url, self.cfg["folder"], int(self.cfg["conns"]), referer, cookie, ua))

    def add_dialog(self):
        top = tk.Toplevel(self)
        top.title("Add downloads")
        top.configure(bg=BG, padx=18, pady=16)
        top.geometry("580x330")
        top.transient(self)
        ttk.Label(top, text="Paste one or more links (one per line)").pack(anchor="w")
        txt = tk.Text(top, height=10, bg=PANEL, fg=FG, insertbackground=FG, relief="flat", wrap="none",
                      highlightthickness=1, highlightbackground=BORDER, highlightcolor=ACCENT,
                      font=("Consolas", 10), padx=8, pady=8)
        txt.pack(fill="both", expand=True, pady=10)
        try:
            clip = self.clipboard_get().strip()
            if clip.lower().startswith(("http://", "https://")):
                txt.insert("1.0", clip)
        except tk.TclError:
            pass
        txt.focus_set()
        row = ttk.Frame(top)
        row.pack(fill="x")

        def go():
            bad = 0
            for line in txt.get("1.0", "end").splitlines():
                line = line.strip()
                if not line:
                    continue
                if line.lower().startswith(("http://", "https://")):
                    self.add_url(line)
                else:
                    bad += 1
            top.destroy()
            if bad:
                messagebox.showwarning(APP, f"{bad} line(s) skipped - only http(s) links are supported.")
        ttk.Button(row, text="Download", style="Accent.TButton", command=go).pack(side="right")
        ttk.Button(row, text="Cancel", command=top.destroy).pack(side="right", padx=8)
        top.grab_set()

    def settings_dialog(self):
        top = tk.Toplevel(self)
        top.title("Settings")
        top.configure(bg=BG, padx=20, pady=18)
        top.transient(self)
        top.columnconfigure(1, weight=1)
        folder = tk.StringVar(value=self.cfg["folder"])
        conns = tk.IntVar(value=int(self.cfg["conns"]))
        maxa = tk.IntVar(value=int(self.cfg["max_active"]))
        ttk.Label(top, text="Save to").grid(row=0, column=0, sticky="w", pady=6)
        ttk.Entry(top, textvariable=folder, width=42).grid(row=0, column=1, sticky="ew", padx=8)
        ttk.Button(top, text="Browse", command=lambda: folder.set(
            filedialog.askdirectory(initialdir=folder.get()) or folder.get())).grid(row=0, column=2)
        ttk.Label(top, text="Connections per download").grid(row=1, column=0, sticky="w", pady=6)
        ttk.Spinbox(top, from_=1, to=32, width=6, textvariable=conns).grid(row=1, column=1, sticky="w", padx=8)
        ttk.Label(top, text="Simultaneous downloads").grid(row=2, column=0, sticky="w", pady=6)
        ttk.Spinbox(top, from_=1, to=10, width=6, textvariable=maxa).grid(row=2, column=1, sticky="w", padx=8)
        ttk.Label(top, text="Applies to new downloads. More connections is not always faster -\n"
                            "many servers limit each IP to 8-16.", style="Muted.TLabel").grid(
            row=3, column=0, columnspan=3, sticky="w", pady=(6, 14))

        def save():
            try:
                self.cfg.update(folder=folder.get(), conns=max(1, min(32, conns.get())),
                                max_active=max(1, min(10, maxa.get())))
                os.makedirs(HOME, exist_ok=True)
                with open(CFG, "w") as f:
                    json.dump(self.cfg, f)
            except Exception as e:
                messagebox.showerror(APP, str(e))
            top.destroy()
        ttk.Button(top, text="Save", style="Accent.TButton", command=save).grid(row=4, column=2, sticky="e")
        ttk.Button(top, text="Cancel", command=top.destroy).grid(row=4, column=1, sticky="e", padx=8)
        top.grab_set()

    def resume(self):
        for d in self._sel():
            if d.state in ("Paused", "Error"):
                d.error, d.state = "", "Queued"

    def pause(self):
        [d.pause() for d in self._sel()]

    def pause_all(self):
        [d.pause() for d in self.items if d.state != "Done"]

    def remove(self, delete_file=False):
        sel = self._sel()
        if delete_file and sel and not messagebox.askyesno(APP, f"Delete {len(sel)} file(s) from disk too?"):
            return
        for d in sel:
            d.pause()
            self.items.remove(d)
            paths = [d.part] + ([d.path] if delete_file else [])
            for p in paths:
                try:
                    os.remove(p)
                except OSError:
                    pass
        self._rebuild()

    def clear_done(self):
        self.items = [d for d in self.items if d.state != "Done"]
        self._rebuild()

    def open_file(self):
        for d in self._sel()[:1]:
            if d.state == "Done":
                open_path(d.path)

    def open_folder(self):
        for d in self._sel()[:1]:
            reveal(d.path if d.state == "Done" else d.folder)

    def copy_link(self):
        s = self._sel()
        if s:
            self.clipboard_clear()
            self.clipboard_append("\n".join(d.url for d in s))

    # ----- periodic refresh -----
    def _vals(self, d):
        icon = ICONS.get(os.path.splitext(d.name)[1].lower(), "📄")
        pct = 100 if d.state == "Done" else (min(100, d.done * 100 // d.size) if d.size else 0)
        bar = ("█" * (pct // 10) + "░" * (10 - pct // 10) + f" {pct}%") if d.size or \
            d.state == "Done" else (fmt(d.done) if d.done else "")
        eta = fmt_eta((d.size - d.done) / d.speed) if d.state == "Downloading" and d.speed > 0 and d.size else ""
        st = d.state + (": " + d.error[:48] if d.state == "Error" else "")
        return (f"{icon}  {d.name}", fmt(d.size) if d.size else "—", bar,
                f"{fmt(d.speed)}/s" if d.speed > 1 else "", eta, st)

    def refresh(self, once=False):
        try:
            try:
                while True:
                    self.add_url(**self.q.get_nowait())
            except queue.Empty:
                pass
            active = sum(1 for d in self.items if d.state in ("Connecting", "Downloading"))
            for d in self.items:
                if d.state == "Queued" and not d.alive and active < int(self.cfg["max_active"]):
                    d.start()
                    active += 1
            total = 0.0
            for d in self.items:
                d.tick()
                total += d.speed
                iid = str(d.id)
                if self._match(d):
                    if self.tree.exists(iid):
                        self.tree.item(iid, values=self._vals(d), tags=(d.state,))
                    else:
                        self.tree.insert("", "end", iid=iid, values=self._vals(d), tags=(d.state,))
                elif self.tree.exists(iid):
                    self.tree.delete(iid)
            cnt = {"all": len(self.items),
                   "active": sum(d.state in ("Queued", "Connecting", "Downloading") for d in self.items),
                   "done": sum(d.state == "Done" for d in self.items),
                   "stopped": sum(d.state in ("Paused", "Error") for d in self.items)}
            for k, label in self.FILTERS:
                self.fbtns[k].configure(text=f"{label}   ({cnt[k]})")
            self.st_l.config(text=f"⬇ {fmt(total)}/s   •   {active} active   •   {len(self.items)} total")
            self.st_r.config(text=(f"Browser integration: on (127.0.0.1:{PORT})" if self.listening else
                                   f"Browser integration OFF - port {PORT} busy") + f"   •   {self.cfg['folder']}")
            self._detail()
            self._n += 1
            if self._n % 6 == 0:
                self._save()
        finally:
            if not once:
                self.after(500, self.refresh)

    def _detail(self):
        s = self._sel()
        d = s[0] if s else None
        c = self.map
        c.delete("all")
        w, h = c.winfo_width(), c.winfo_height()
        if not d:
            self.d_title.config(text="Select a download to see its connections")
            self.d_url.config(text="")
            self.d_stats.config(text="")
            return
        self.d_title.config(text=d.name)
        self.d_url.config(text=d.url[:140])
        if d.state == "Done":
            c.create_rectangle(0, 0, w, h, fill=GREEN, outline="")
        elif d.size and d.ranged:
            for sg in list(d.segs):
                a, b = sg.start / d.size * w, min(sg.pos, sg.end + 1) / d.size * w
                if b > a:
                    c.create_rectangle(a, 0, b, h, fill=ACCENT, outline="")
                c.create_line(sg.start / d.size * w, 0, sg.start / d.size * w, h, fill=BG2)
        n = sum(1 for sg in list(d.segs) if sg.claimed and not sg.done) if d.state == "Downloading" else 0
        self.d_stats.config(text=f"{fmt(d.done)} of {fmt(d.size) if d.size else '?'}   •   "
                                 f"{n} active connections   •   {d.folder}")

    # ----- session -----
    def _save(self):
        try:
            os.makedirs(HOME, exist_ok=True)
            with open(SESSION + ".tmp", "w") as f:
                json.dump([d.to_json() for d in self.items], f)
            os.replace(SESSION + ".tmp", SESSION)
        except Exception:
            pass

    def _load_session(self):
        try:
            with open(SESSION) as f:
                self.items = [Download.from_json(j) for j in json.load(f)]
        except Exception:
            self.items = []

    def _close(self):
        for d in self.items:
            if d.state != "Done":
                d.pause()
        self._save()
        self.destroy()


if __name__ == "__main__":
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    App().mainloop()
