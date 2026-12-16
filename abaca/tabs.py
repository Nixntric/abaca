"""Name browser streams after their tabs.

Chromium-based browsers open one PipeWire stream per playing tab but label
every one "Playback". The companion extension (browser-extension/) posts the
browser's tabs and the moments each one started making sound; we pair those
moments with the moments streams appear or un-pause."""

from .log import log
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from gi.repository import GLib, GObject

PORT = int(os.environ.get("ABACA_TAB_PORT", "47817"))
WINDOW = 4.0          # seconds between "tab got loud" and "stream started"
BROWSER_BINARIES = {"brave", "chrome", "chromium", "google-chrome", "chromium-browser", "vivaldi-bin",
                    "opera", "msedge"}


class TabTracker(GObject.Object):
    __gsignals__ = {"changed": (GObject.SignalFlags.RUN_FIRST, None, ())}

    def __init__(self):
        super().__init__()
        self.browsers = {}        # name -> {"tabs": {id: tab}, "seen": t}
        self.tab_events = []      # (t, browser, tab_id)
        self.stream_events = []   # (t, stream_id)
        self.streams = {}         # stream_id -> {"browser":, "corked":, "first": t}
        self.mapping = {}         # stream_id -> (browser, tab_id)
        self._seen_events = set()
        self.listening = False
        threading.Thread(target=self._serve, daemon=True).start()

    # ------------------------------------------------------------ server
    def _serve(self):
        tracker = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                origin = self.headers.get("Origin", "")
                if not origin.startswith("chrome-extension://") or self.path != "/tabs":
                    self.send_response(403)
                    self.end_headers()
                    return
                n = min(int(self.headers.get("Content-Length", 0)), 2_000_000)
                try:
                    data = json.loads(self.rfile.read(n))
                except ValueError:
                    self.send_response(400)
                    self.end_headers()
                    return
                GLib.idle_add(tracker._on_report, data)
                self.send_response(204)
                self.send_header("Access-Control-Allow-Origin", origin)
                self.end_headers()

            def log_message(self, *a):
                pass

        try:
            srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
        except OSError as e:
            print(f"abaca: tab-name listener not started (port {PORT}: {e.strerror})")
            return
        self.listening = True
        srv.serve_forever()

    def _on_report(self, data):
        name = str(data.get("browser") or "Chromium")
        tabs = {}
        for t in data.get("tabs") or []:
            try:
                tabs[int(t["id"])] = {"title": str(t.get("title") or ""), "audible": bool(t.get("audible")),
                                      "muted": bool(t.get("muted")), "host": str(t.get("host") or "")}
            except (KeyError, ValueError, TypeError):
                continue
        self.browsers[name] = {"tabs": tabs, "seen": time.time()}
        for e in data.get("events") or []:
            try:
                key = (name, int(e["tab"]), float(e["t"]))
            except (KeyError, ValueError, TypeError):
                continue
            if key in self._seen_events:
                continue
            self._seen_events.add(key)
            if e.get("audible"):
                self.tab_events.append((key[2] / 1000.0, name, key[1]))
        # forget tabs that closed
        for sid, (b, tid) in list(self.mapping.items()):
            if b == name and tid not in tabs:
                del self.mapping[sid]
        self._resolve()
        self.emit("changed")
        return False

    # ------------------------------------------------------------ streams
    def is_browser(self, props):
        return (props.get("application.process.binary") or "").lower() in BROWSER_BINARIES

    def _browser_for(self, props):
        app = (props.get("application.name") or "").lower()
        for name in self.browsers:
            if name.lower() in app or app in name.lower():
                return name
        return props.get("application.name") or "Browser"

    def update_streams(self, nodes):
        """nodes: [(id, props)] of browser playback streams (each rebuild)."""
        now = time.time()
        live = set()
        for sid, p in nodes:
            live.add(sid)
            corked = bool(p.get("pulse.corked"))
            st = self.streams.get(sid)
            if st is None:
                self.streams[sid] = {"browser": self._browser_for(p), "corked": corked, "first": now}
                if not corked:
                    self.stream_events.append((now, sid))
            else:
                st["browser"] = self._browser_for(p)
                if st["corked"] and not corked:
                    self.stream_events.append((now, sid))
                st["corked"] = corked
        for sid in list(self.streams):
            if sid not in live:
                del self.streams[sid]
                self.mapping.pop(sid, None)
        self._resolve()

    # ------------------------------------------------------------ pairing
    def _resolve(self):
        now = time.time()
        self.tab_events = [e for e in self.tab_events if now - e[0] < 30]
        self.stream_events = [e for e in self.stream_events if now - e[0] < 30 and e[1] in self.streams]

        # 1. timing: a stream starting within WINDOW of exactly one tab getting loud
        for ts, sid in list(self.stream_events):
            br = self.streams[sid]["browser"]
            cands = {(b, tid) for t, b, tid in self.tab_events if b == br and abs(t - ts) <= WINDOW}
            if len(cands) != 1:
                continue
            b, tid = next(iter(cands))
            rivals = {s for t2, s in self.stream_events
                      if abs(t2 - ts) <= WINDOW and self.streams.get(s, {}).get("browser") == br}
            if len(rivals) != 1:
                continue
            self._pair(sid, b, tid, "timing")
            self.stream_events = [e for e in self.stream_events if e[1] != sid]
            self.tab_events = [e for e in self.tab_events if not (e[1] == b and e[2] == tid)]

        # 2. elimination: one unexplained stream and one unexplained loud tab
        for name, info in self.browsers.items():
            mapped_tabs = {tid for b, tid in self.mapping.values() if b == name}
            loose_streams = [s for s, st in self.streams.items()
                             if st["browser"] == name and s not in self.mapping and not st["corked"]]
            loud = [tid for tid, t in info["tabs"].items() if t["audible"] and tid not in mapped_tabs]
            if len(loose_streams) == 1 and len(loud) == 1:
                self._pair(loose_streams[0], name, loud[0], "elimination")

    def _pair(self, sid, browser, tid, how=""):
        for s, v in list(self.mapping.items()):
            if v == (browser, tid) and s != sid:
                del self.mapping[s]
                log(f"tabs             stream {s} unpaired (tab {tid} went to stream {sid})")
        if self.mapping.get(sid) != (browser, tid):
            tab = (self.browsers.get(browser) or {}).get("tabs", {}).get(tid) or {}
            log(f"tabs             stream {sid} = tab {tid} {tab.get('host')!r} {tab.get('title', '')[:40]!r} by {how}")
        self.mapping[sid] = (browser, tid)

    # ------------------------------------------------------------ lookup
    def host_of(self, sid):
        """Website of the tab a browser stream belongs to, once it's known."""
        st, m = self.streams.get(sid), self.mapping.get(sid)
        if not st or not m:
            return None
        tab = (self.browsers.get(st["browser"]) or {}).get("tabs", {}).get(m[1])
        return (tab or {}).get("host") or None

    def describe(self, sid):
        """(title, subtitle) for a browser stream, or None if unknown."""
        st = self.streams.get(sid)
        if not st:
            return None
        info = self.browsers.get(st["browser"])
        if not info:
            return None
        m = self.mapping.get(sid)
        if m:
            tab = info["tabs"].get(m[1])
            if tab:
                sub = f"{st['browser']} tab" + (f" · {tab['host']}" if tab["host"] else "")
                if tab["muted"]:
                    sub += " · muted in browser"
                return tab["title"] or tab["host"] or "Tab", sub
        mapped = {tid for b, tid in self.mapping.values() if b == st["browser"]}
        loud = [t for tid, t in info["tabs"].items() if t["audible"] and tid not in mapped]
        if loud:
            names = " / ".join((t["title"] or t["host"])[:28] for t in loud[:2])
            return f"{st['browser']}: {names}" + (" …" if len(loud) > 2 else ""), "Not sure which tab yet"
        return None
