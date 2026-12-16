"""Turns the PipeWire graph + BlueZ devices + Abaca's config into the nodes
and wires shown on the canvas, and turns wire edits back into PipeWire
commands."""

from .log import log
import json
import os
import re
import time

from gi.repository import GLib, GObject

from . import eq as eqmod
from . import pins as pinmod
from .history import History, undoable
from .pwgraph import BUS_PREFIX, SILENCE_NAME, VMIC_PREFIX

TEMP_SECS = 180          # an unwired app/site block disappears after this long unused
OUT_KINDS = ("sink", "bt", "bus", "eq", "vmic")
CONFIG_DIR = os.path.join(GLib.get_user_config_dir(), "abaca")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")

DEFAULT_CONFIG = {
    "buses": [],
    "vmics": [],
    "eqs": [],                # [{id, name, gains[10]}]
    "pins": [],               # [{id, name, match[tokens], host, icon}] apps/sites kept on the canvas
    "routes": {},             # wired source/bus key -> [destination keys]
    "memory": {},             # site:<host> / app:<name> -> where it last played (routes)
    "positions": {},
    "view": None,
}


class CNode:
    def __init__(self, key, kind, title, subtitle="", icon=None):
        self.key = key
        self.kind = kind          # stream | source | bus | eq | sink | bt | vmic | recorder | app
        self.out_id = None        # eq: the node whose outputs carry the processed sound
        self.title = title
        self.subtitle = subtitle
        self.icon = icon
        self.pw_id = None
        self.name = None          # pipewire node.name
        self.active = False
        self.volume = None
        self.muted = False
        self.mac = None
        self.connected = True
        self.connecting = False
        self.is_default = False
        self.app = None
        self.props = {}
        self.follow = []          # app pins: the live streams folded into this block
        self.rec_follow = []      # app pins: the app's live recordings (calls)
        self.pin = None

    @property
    def has_in(self):
        return self.kind in ("bus", "eq", "sink", "bt", "vmic", "recorder", "app")

    @property
    def has_out(self):
        return self.kind in ("stream", "source", "bus", "eq", "vmic", "app")

    @property
    def saved_routes(self):
        """Buses, EQs, mics and pinned apps: Abaca keeps their wiring in config."""
        return self.kind in ("bus", "eq", "source", "app")

    @property
    def live(self):
        if self.kind == "app":
            return bool(self.follow or self.rec_follow)
        return self.pw_id is not None

    @property
    def meter_id(self):
        if self.kind == "app":
            return self.follow[0].pw_id if self.follow else None
        return self.out_id if self.kind == "eq" else self.pw_id


class Wire:
    def __init__(self, src, dst, link_ids=(), dashed=False, active=False):
        self.src, self.dst = src, dst
        self.link_ids = list(link_ids)
        self.dashed = dashed
        self.active = active


def _slug(name):
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "bus"
    return s


class Model(GObject.Object):
    __gsignals__ = {
        "changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "message": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
    }

    def __init__(self, graph, bluez, tabs=None):
        super().__init__()
        self.g = graph
        self.bt = bluez
        self.tabs = tabs
        self.meters = None        # set by the app (Meters)
        self.history = History(self)
        self.config = self._load()
        self.nodes = {}
        self.wires = []
        self.pending = {}         # stream pw id -> (dst_key, add, t)
        self._attempts = {}       # key -> last attempt time
        self._eq_setter = eqmod.GainSetter()
        self._enforce_id = 0
        self._save_id = 0
        self._no_remember = False
        self._warned_browser = False
        self._seen_apps = {}
        self.assign = {}          # live stream id -> the block (pin key) it plays in
        self._index = {}          # stream id -> ((kind, app), number), stable while it lives
        self._vol_applied = set()  # stream ids that got their app block's saved volume
        self.pins = {}            # pin key -> CNode
        self.hidden = {}          # stream id -> live stream/recorder of a remembered app
        self.follow_links = {}    # remembered stream id -> {dst key: [link ids]}
        self.rec_srcs = {}        # folded recorder id -> {src keys}
        GLib.timeout_add_seconds(15, self._expire_tick)
        graph.connect("changed", lambda *_: self.rebuild())
        bluez.connect("changed", lambda *_: self.rebuild())
        bluez.connect("message", lambda _b, m: self.emit("message", m))
        if tabs:
            tabs.connect("changed", lambda *_: self.rebuild())

    # ------------------------------------------------------------ config
    def _load(self):
        try:
            with open(CONFIG_PATH) as f:
                cfg = json.load(f)
        except (OSError, ValueError):
            cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        for k, v in DEFAULT_CONFIG.items():
            cfg.setdefault(k, json.loads(json.dumps(v)))
        for bid, dsts in cfg.pop("bus_routes", {}).items():   # pre-1.1 config
            cfg["routes"].setdefault(f"bus:{bid}", []).extend(dsts)
        # hidden (memory-only) blocks from before 1.3 become plain memory
        for pc in list(cfg["pins"]):
            if pc.get("match"):
                pc["match"] = [t for t in pc["match"] if t not in pinmod.GENERIC_TOKENS]
            ident = f"site:{pc['host']}" if pc.get("host") else "app:" + pinmod.norm(pc["name"])
            r = cfg["routes"].get(f"pin:{pc['id']}")
            if r:
                cfg["memory"].setdefault(ident, list(r))
            if pc.pop("hidden", None):
                cfg["pins"].remove(pc)
                cfg["routes"].pop(f"pin:{pc['id']}", None)
            # automatic blocks that were never wired become temporary
            elif pc.get("ident") and not r and not pc.get("temp") \
                    and not any(f"pin:{pc['id']}" in ds for ds in cfg["routes"].values()):
                pc.update(temp=True, seen=time.time())
        return cfg

    def save(self):
        if self._save_id:
            return

        def do():
            self._save_id = 0
            os.makedirs(CONFIG_DIR, exist_ok=True)
            tmp = CONFIG_PATH + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.config, f, indent=1)
            os.replace(tmp, CONFIG_PATH)
            return False

        self._save_id = GLib.timeout_add(400, do)

    def bus_cfg(self, bus_id):
        for b in self.config["buses"]:
            if b["id"] == bus_id:
                return b
        return None

    def virt_cfg(self, key):
        """Config entry for a bus:… or vmic:… key."""
        kind, _, vid = key.partition(":")
        for b in self.config.get({"bus": "buses", "vmic": "vmics", "eq": "eqs", "pin": "pins"}.get(kind, ""), []):
            if b["id"] == vid:
                return b
        return None

    def routes(self, key):
        return self.config["routes"].get(key, [])

    # ------------------------------------------------------------ build view
    def rebuild(self):
        g = self.g
        P = g.props
        nodes = {}
        by_id = {}
        default = g.default_sink_name()
        default_src = g.default_source_name()
        bt_seen = set()
        if self.tabs:
            self.tabs.update_streams([
                (n["id"], P(n)) for n in g.nodes()
                if P(n).get("media.class") == "Stream/Output/Audio" and self.tabs.is_browser(P(n))])

        eq_outs = {}
        for n in g.nodes():
            p = P(n)
            mc = p.get("media.class", "")
            name = p.get("node.name", "")
            state = (n.get("info") or {}).get("state")
            c = None
            if name.startswith(eqmod.PREFIX) and name.endswith(".out"):
                eq_outs[name[len(eqmod.PREFIX):-4]] = n
                continue
            if name.startswith("abaca.meter."):
                continue
            if mc == "Stream/Output/Audio":
                app = p.get("application.name") or p.get("node.description") or name
                c = CNode(f"stream:{n['id']}", "stream", app, p.get("media.name", ""),
                          p.get("application.icon-name") or "audio-x-generic-symbolic")
                c.app = app
                c.props = p
                d = self.tabs.describe(n["id"]) if self.tabs else None
                if d:
                    c.title, c.subtitle = d
                    c.tab_named = True
            elif mc == "Stream/Input/Audio":
                if p.get("stream.monitor") or p.get("media.name") == "Peak detect":
                    continue  # volume-meter taps, not real recordings
                app = p.get("application.name") or p.get("node.description") or name
                c = CNode(f"rec:{n['id']}", "recorder", app, p.get("media.name", "") or "Recording",
                          p.get("application.icon-name") or "audio-input-microphone-symbolic")
                c.app = app
                c.props = p
            elif mc == "Audio/Source" and not p.get("node.name", "").startswith(VMIC_PREFIX):
                desc = p.get("node.description") or name
                low = (desc + name).lower()
                icon = "audio-input-microphone-symbolic"
                if "bluez" in low or "bluetooth" in low:
                    icon = "bluetooth-active-symbolic"
                elif "headset" in low or "headphone" in low:
                    icon = "audio-headset-symbolic"
                c = CNode(f"source:{name}", "source", desc, "Input", icon)
            elif mc == "Audio/Source/Virtual" and name.startswith(VMIC_PREFIX):
                vid = name[len(VMIC_PREFIX):]
                cfg = self.virt_cfg(f"vmic:{vid}") or {}
                c = CNode(f"vmic:{vid}", "vmic", cfg.get("name") or p.get("node.description", vid),
                          "Virtual mic", "audio-input-microphone-symbolic")
            elif mc == "Audio/Sink":
                if name == SILENCE_NAME:
                    continue
                if name.startswith(eqmod.PREFIX):
                    eid = name[len(eqmod.PREFIX):]
                    cfg = self.virt_cfg(f"eq:{eid}") or {}
                    boost = cfg.get("type") == "boost"
                    c = CNode(f"eq:{eid}", "eq", cfg.get("name") or p.get("node.description", eid),
                              "Volume booster" if boost else "Equalizer",
                              "audio-volume-high-symbolic" if boost else "multimedia-equalizer-symbolic")
                    c.boost = boost
                    c.gains = list(cfg.get("gains") or [0] * (1 if boost else 10))
                elif name.startswith(BUS_PREFIX):
                    bid = name[len(BUS_PREFIX):]
                    cfg = self.bus_cfg(bid) or {}
                    c = CNode(f"bus:{bid}", "bus", cfg.get("name") or p.get("node.description", bid),
                              "Bus", cfg.get("icon") or "media-playlist-shuffle-symbolic")
                elif name.startswith("bluez_output.") or p.get("api.bluez5.address"):
                    mac = p.get("api.bluez5.address") or name.split(".")[1].replace("_", ":")
                    mac = mac.upper()
                    bt_seen.add(mac)
                    c = CNode(f"bt:{mac}", "bt", p.get("node.description") or mac, "Bluetooth · connected",
                              "bluetooth-active-symbolic")
                    c.mac = mac
                else:
                    desc = p.get("node.description") or name
                    icon = "audio-speakers-symbolic"
                    low = (desc + name).lower()
                    if "hdmi" in low or "displayport" in low:
                        icon = "video-display-symbolic"
                    elif "headphone" in low or "headset" in low:
                        icon = "audio-headphones-symbolic"
                    elif "usb" in low:
                        icon = "audio-card-symbolic"
                    c = CNode(f"sink:{name}", "sink", desc, "Output", icon)
            if c is None:
                continue
            c.pw_id = n["id"]
            c.name = name
            c.active = state == "running"
            c.volume, c.muted = g.volume(n)
            c.is_default = ((c.kind in ("sink", "bt", "bus") and name == default)
                            or (c.kind in ("source", "vmic") and name == default_src))
            nodes[c.key] = c
            by_id[n["id"]] = c

        # paired Bluetooth audio devices that aren't connected
        for mac, d in self.bt.devices.items():
            key = f"bt:{mac.upper()}"
            if key in nodes:
                nodes[key].title = d.name
                continue
            c = CNode(key, "bt", d.name, "", "bluetooth-disabled-symbolic")
            c.mac = mac.upper()
            c.connected = False
            c.connecting = mac in self.bt.connecting or (d.connected and mac.upper() not in bt_seen)
            c.subtitle = "Connecting…" if c.connecting else "Not connected"
            nodes[key] = c

        # buses / virtual mics still being created
        for b in self.config["buses"]:
            key = f"bus:{b['id']}"
            if key not in nodes:
                c = CNode(key, "bus", b["name"], "Starting…", b.get("icon") or "media-playlist-shuffle-symbolic")
                nodes[key] = c
        for b in self.config["vmics"]:
            key = f"vmic:{b['id']}"
            if key not in nodes:
                nodes[key] = CNode(key, "vmic", b["name"], "Starting…", "audio-input-microphone-symbolic")
        for b in self.config["eqs"]:
            key = f"eq:{b['id']}"
            if key not in nodes:
                boost = b.get("type") == "boost"
                c = nodes[key] = CNode(key, "eq", b["name"], "Starting…",
                                       "audio-volume-high-symbolic" if boost else "multimedia-equalizer-symbolic")
                c.boost = boost
                c.gains = list(b.get("gains") or [0] * (1 if boost else 10))
            out = eq_outs.get(b["id"])
            if out and nodes[key].pw_id is not None:
                nodes[key].out_id = out["id"]
                by_id[out["id"]] = nodes[key]
                if (out.get("info") or {}).get("state") == "running":
                    nodes[key].active = True

        # stream numbering when an app has several
        # each stream keeps its number for as long as it lives (no renumbering when
        # another one stops, so blocks don't swap names or places)
        counts = {}
        apps = [c for c in nodes.values() if c.kind in ("stream", "recorder")]
        live = {c.pw_id for c in apps}
        self._index = {sid: v for sid, v in self._index.items() if sid in live}
        for c in sorted(apps, key=lambda c: c.pw_id):
            k = (c.kind, c.app)
            counts[k] = counts.get(k, 0) + 1
            v = self._index.get(c.pw_id)
            if not v or v[0] != k:
                used = {i for kk, i in self._index.values() if kk == k}
                v = self._index[c.pw_id] = (k, next(i for i in range(1, 999) if i not in used))
            c.app_index = v[1]
        for c in apps:
            if (counts[(c.kind, c.app)] > 1 or c.app_index > 1) and not getattr(c, "tab_named", False):
                c.title = f"{c.app} {c.app_index}"

        # app / website blocks stay on the canvas until deleted. Each holds at most
        # one live stream (two tabs on a site = two blocks, never grouped); a new
        # stream takes a free block of its site/app, or gets a new block wired from
        # memory (where that site/app was last put).
        hidden = {}
        pins = {}
        self._assign_streams([c for c in apps if c.kind == "stream"])
        for pc in self.config["pins"]:
            key = f"pin:{pc['id']}"
            c = CNode(key, "app", pc["name"], "",
                      pc.get("icon") or ("web-browser-symbolic" if pc.get("host") else "application-x-executable-symbolic"))
            c.pin = pc
            pins[key] = nodes[key] = c
        for c in sorted(apps, key=lambda c: c.pw_id):
            pk = self.assign.get(c.pw_id) if c.kind == "stream" else self._pin_for(c)
            if not pk or pk not in pins:
                continue
            c.pin_key = pk
            pin = pins[pk]
            (pin.follow if c.kind == "stream" else pin.rec_follow).append(c)
            hidden[c.pw_id] = c
            del nodes[c.key]
            by_id[c.pw_id] = pin
        now = time.time()
        self._vol_applied &= {c.pw_id for c in apps}
        for pin in pins.values():
            if pin.pin.get("temp") and (pin.follow or pin.rec_follow):
                pin.pin["seen"] = now       # the timeout counts from when it stops
            pin.active = any(x.active for x in pin.follow + pin.rec_follow)
            # the block's own volume/mute (set even while idle) is given to
            # each stream that joins it
            pvol, pmute = pin.pin.get("volume"), bool(pin.pin.get("muted"))
            for s in pin.follow:
                if s.pw_id in self._vol_applied or s.volume is None:
                    continue
                self._vol_applied.add(s.pw_id)
                if pvol is not None and abs(s.volume - pvol) > 0.005:
                    g.set_volume(s.pw_id, pvol)
                    s.volume = pvol
                if "muted" in pin.pin and bool(s.muted) != pmute:
                    g.set_mute(s.pw_id, pmute)
                    s.muted = pmute
            if pin.follow:
                s0 = pin.follow[0]
                pin.volume, pin.muted = s0.volume, s0.muted
                if getattr(s0, "tab_named", False):
                    pin.subtitle = s0.title
                else:
                    pin.subtitle = "Playing" + (f": {s0.subtitle}" if s0.subtitle else "")
            elif pin.rec_follow:
                pin.subtitle = "Using a microphone"
            else:
                pin.subtitle = "Not playing"
            if not pin.follow:
                pin.volume = 1.0 if pvol is None else pvol
                pin.muted = pmute
        seen = {c.pw_id: (c.kind, c.title, getattr(c, "pin_key", None)) for c in apps}
        for sid, v in seen.items():
            if self._seen_apps.get(sid) != v:
                log(f"graph            {v[0]} {sid} {v[1]!r} remembered-as={v[2]}")
        for sid in set(self._seen_apps) - set(seen):
            log(f"graph            {self._seen_apps[sid][0]} {sid} {self._seen_apps[sid][1]!r} gone")
        self._seen_apps = seen
        self.pins = pins
        self.hidden = hidden
        follow_links, rec_srcs = {}, {}

        # wires from real links
        agg = {}
        ports = {o["id"]: o for o in g.objects.values() if o.get("type", "").endswith(":Port")}
        for l in g.links():
            info = l.get("info") or {}
            a, b = by_id.get(info.get("output-node-id")), by_id.get(info.get("input-node-id"))
            if not a or not b or not a.has_out or not b.has_in or a is b:
                continue
            if a.kind == "vmic" and b.kind not in ("recorder", "app"):
                continue
            if a.kind == "eq" and info.get("output-node-id") != a.out_id:
                continue   # links out of the EQ's input side (monitor) aren't wires
            if a.kind == "bus":
                port = ports.get(info.get("output-port-id"))
                if port and not P(port).get("port.monitor"):
                    continue
            oid, iid = info.get("output-node-id"), info.get("input-node-id")
            if oid in hidden:
                follow_links.setdefault(oid, {}).setdefault(b.key, []).append(l["id"])
            if iid in hidden:
                rec_srcs.setdefault(iid, set()).add(a.key)
            w = agg.get((a.key, b.key))
            if not w:
                w = agg[(a.key, b.key)] = Wire(a.key, b.key)
            w.link_ids.append(l["id"])
            if info.get("state") == "active" and a.active:
                w.active = True
        wires = list(agg.values())

        # saved bus / mic routes not (yet) realised
        for sk, dsts in self.config["routes"].items():
            for dk in dsts:
                if (sk, dk) not in agg and sk in nodes and dk in nodes:
                    wires.append(Wire(sk, dk, dashed=True))
        # stream moves waiting on a Bluetooth connection
        now = time.time()
        for sid, (dk, add, t) in list(self.pending.items()):
            sk = f"stream:{sid}"
            if sk not in nodes or now - t > 45:
                del self.pending[sid]
                continue
            dn = nodes.get(dk)
            if dn and dn.pw_id is None and not dn.connecting:
                del self.pending[sid]  # connect failed
                continue
            if (sk, dk) not in agg:
                wires.append(Wire(sk, dk, dashed=True))

        self.nodes, self.wires = nodes, wires
        self.follow_links, self.rec_srcs = follow_links, rec_srcs
        if self.meters:
            self.meters.sync({n.meter_id for n in nodes.values()
                              if n.meter_id is not None and n.kind != "recorder"})
        self.emit("changed")
        self._schedule_enforce()

    # ------------------------------------------------------------ enforcement
    def _try(self, key, every=3.0):
        now = time.time()
        if now - self._attempts.get(key, 0) < every:
            return False
        self._attempts[key] = now
        return True

    def _schedule_enforce(self):
        if not self._enforce_id:
            self._enforce_id = GLib.timeout_add(250, self._enforce)

    def _enforce(self):
        self._enforce_id = 0
        g = self.g
        if not g.objects:
            return False
        if not g.node_by_name(SILENCE_NAME) and self._try("silence", 5):
            g.create_null_sink(SILENCE_NAME, "Nowhere (Abaca)", hidden=True)
        for b in self.config["buses"]:
            if not g.node_by_name(BUS_PREFIX + b["id"]) and self._try("bus:" + b["id"], 5):
                g.create_null_sink(BUS_PREFIX + b["id"], b["name"])
        for b in self.config["eqs"]:
            if not g.node_by_name(eqmod.PREFIX + b["id"]) and self._try("eq:" + b["id"], 8):
                boost = b.get("type") == "boost"
                eqmod.spawn(b["id"], b["name"], b.get("gains") or [0] * (1 if boost else 10), boost)
        for b in self.config["vmics"]:
            if not g.node_by_name(VMIC_PREFIX + b["id"]) and self._try("vmic:" + b["id"], 5):
                g.create_null_sink(VMIC_PREFIX + b["id"], b["name"], media_class="Audio/Source/Virtual")
        have = {(w.src, w.dst) for w in self.wires if not w.dashed}
        for sk, dsts in self.config["routes"].items():
            src = self.nodes.get(sk)
            for dk in dsts:
                dst = self.nodes.get(dk)
                if not src or not dst or src.pw_id is None or dst.pw_id is None:
                    continue
                out_id = src.out_id if src.kind == "eq" else src.pw_id
                if out_id is None:
                    continue
                if (src.key, dk) not in have and self._try(("route", src.key, dk)):
                    g.link_nodes(out_id, dst.pw_id, monitor=src.kind == "bus")
        for sid, (dk, add, t) in list(self.pending.items()):
            dst = self.nodes.get(dk)
            if dst and dst.pw_id is not None:
                del self.pending[sid]
                self._connect_stream(self.nodes.get(f"stream:{sid}"), dst, add)
        for pin in self.pins.values():
            self._steer_pin(pin)
        return False

    def _ident(self, pc=None, stream=None):
        """What memory is keyed by: site:<host> or app:<name>."""
        if pc is not None:
            return pc.get("ident") or (f"site:{pc['host']}" if pc.get("host") else "app:" + pinmod.norm(pc["name"]))
        host = self.tabs.host_of(stream.pw_id) if self.tabs else None
        if host:
            return f"site:{host}"
        if self.tabs and self.tabs.is_browser(stream.props or {}):
            # a tab whose website isn't known (yet): it waits in a browser block
            return "browser:" + pinmod.norm((stream.props or {}).get("application.name") or stream.app)
        return "app:" + pinmod.norm((stream.props or {}).get("application.name") or stream.app)

    def _note(self, pk):
        """The user wired a block: its site/app goes there from now on, and the block
        is kept. A block left with no wires is temporary again."""
        pc = self.virt_cfg(pk)
        if pc:
            self.config["memory"][self._ident(pc)] = list(self.routes(pk))
            self._keep(pk, bool(self.routes(pk)))

    def _keep(self, pk, keep):
        pc = self.virt_cfg(pk)
        if not pc:
            return
        if keep:
            pc.pop("temp", None)
        elif not any(pk in ds for ds in self.config["routes"].values()):   # no mic wired in either
            pc["temp"] = True
            pc["seen"] = time.time()

    def touch(self, key):
        """Something was done to a block: restart its timeout."""
        pc = self.virt_cfg(key) if key.startswith("pin:") else None
        if pc and pc.get("temp"):
            pc["seen"] = time.time()

    def _expire(self):
        """Drop temporary (never wired) app/site blocks unused for TEMP_SECS."""
        now = time.time()
        busy = set(self.assign.values())
        gone = [pc for pc in self.config["pins"] if pc.get("temp") and f"pin:{pc['id']}" not in busy
                and now - pc.get("seen", 0) > TEMP_SECS]
        for pc in gone:
            key = f"pin:{pc['id']}"
            self.config["pins"].remove(pc)
            self.config["routes"].pop(key, None)
            self.config["positions"].pop(key, None)
            log(f"blocks           {key} timed out (never wired)")
        if gone:
            self.save()
        return bool(gone)

    def _expire_tick(self):
        if self._expire():
            self.rebuild()
        return True

    def _assign_streams(self, streams):
        live = {c.pw_id for c in streams}
        ids = {f"pin:{p['id']}" for p in self.config["pins"]}
        self.assign = {sid: pk for sid, pk in self.assign.items() if sid in live and pk in ids}
        self._expire()
        by_key = {f"pin:{p['id']}": p for p in self.config["pins"]}
        for c in sorted(streams, key=lambda c: c.pw_id):
            ident = self._ident(stream=c)
            host = ident[5:] if ident and ident.startswith("site:") else None
            pk = self.assign.get(c.pw_id)
            if pk:
                pc = by_key[pk]
                waiting = (pc.get("ident") or "").startswith("browser:")
                if not host or (pc.get("host") and pinmod.host_matches(pc["host"], host)) \
                        or (not pc.get("host") and not waiting):
                    continue
                # the tab turned out to be (or navigated to) another site
                log(f"blocks           stream {c.pw_id} leaves {pk}: now {ident}")
                del self.assign[c.pw_id]
            toks = pinmod.stream_tokens(c.props or {}) - pinmod.GENERIC_TOKENS
            taken = set(self.assign.values())
            if ident.startswith("browser:"):
                cands = [f"pin:{p['id']}" for p in self.config["pins"] if p.get("ident") == ident]
            else:
                cands = [f"pin:{p['id']}" for p in self.config["pins"]
                         if (pinmod.host_matches(p["host"], host) if p.get("host") and host
                             else (not p.get("host") and not host and not (p.get("ident") or "").startswith("browser:")
                                   and pinmod.tokens_match(p.get("match") or [], toks)))]
            free = [k for k in cands if k not in taken]
            if free:
                self.assign[c.pw_id] = free[0]
                continue
            p = c.props or {}
            name = host or p.get("application.name") or c.app
            pid, i = _slug(host or name), 2
            while self.virt_cfg(f"pin:{pid}"):
                pid, i = f"{_slug(host or name)}-{i}", i + 1
            n = sum(1 for k in cands) + 1
            self.config["pins"].append({"id": pid, "name": name if n == 1 else f"{name} {n}",
                                        "match": [] if host else sorted(toks), "host": host,
                                        "icon": None if host else p.get("application.icon-name"),
                                        "ident": ident})
            key = f"pin:{pid}"
            if self.config["memory"].get(ident):
                self.config["routes"][key] = list(self.config["memory"][ident])
            else:
                self.config["pins"][-1].update(temp=True, seen=time.time())
            self.assign[c.pw_id] = key
            log(f"blocks           new block {key} for stream {c.pw_id} ({ident}) routes={self.config['routes'].get(key)}")
            self.save()

    def _pin_for(self, c):
        """Key of the pin a stream/recorder belongs to (a website pin beats an app pin)."""
        host = self.tabs.host_of(c.pw_id) if (self.tabs and c.kind == "stream") else None
        toks = pinmod.stream_tokens(c.props)
        best = None
        for p in self.config["pins"]:
            if p.get("host"):
                if host and pinmod.host_matches(p["host"], host):
                    return f"pin:{p['id']}"
            elif best is None and pinmod.tokens_match(p.get("match") or [], toks):
                best = f"pin:{p['id']}"
        return best

    def _steer_pin(self, pin):
        """Make the pin's live streams (and recordings) follow the pin's wiring."""
        g = self.g
        want = [self.nodes[d] for d in self.routes(pin.key)
                if d in self.nodes and self.nodes[d].pw_id is not None]
        if want:
            wk = {d.key for d in want}
            mains = [d for d in want if d.kind != "vmic"]
            for s in pin.follow:
                have = self.follow_links.get(s.pw_id, {})
                cur = self._owned_target(s)
                # the output WirePlumber keeps it on: the first wired output, unless it
                # is already on one of them (only virtual mics wired: leave it be)
                keep = mains[0].name if mains and cur not in {d.name for d in mains} else cur
                keep_key = next((k for k in have if self.nodes.get(k) and self.nodes[k].name == keep), None)
                goal = wk | ({keep_key} if keep_key and not mains else set())
                if keep == cur and (set(have) == goal or not have):
                    continue   # in place (or paused: nothing linked until it plays)
                self._recheck_soon()
                if not self._try(("pin", s.pw_id), 0.8):
                    continue
                # leave the link to the current output alone: WirePlumber moves it
                # (removing it ourselves can leave the app linked nowhere)
                for dk, lids in have.items():
                    dn = self.nodes.get(dk)
                    if dk not in wk and dn and dn.name != cur:
                        for lid in lids:
                            g.unlink(lid)
                if keep != cur:
                    g.set_target(s.pw_id, keep)
                for d in want:
                    if d.name != keep and d.key not in have:
                        g.link_nodes(s.pw_id, d.pw_id)
        mic = next((k for k, ds in self.config["routes"].items() if pin.key in ds), None)
        mn = self.nodes.get(mic) if mic else None
        if mn and mn.pw_id is not None:
            for r in pin.rec_follow:
                if mic not in self.rec_srcs.get(r.pw_id, set()):
                    self._recheck_soon()
                    if self._try(("pinrec", r.pw_id), 2):
                        g.set_target(r.pw_id, mn.name)

    def _recheck_soon(self):
        """PipeWire may not report anything after our change: look again shortly."""
        if not getattr(self, "_recheck_id", 0):
            def go():
                self._recheck_id = 0
                self._schedule_enforce()
                return False
            self._recheck_id = GLib.timeout_add(900, go)

    # ------------------------------------------------------------ helpers
    def wires_from(self, key, solid=True):
        return [w for w in self.wires if w.src == key and (not solid or not w.dashed)]

    def wires_to(self, key):
        return [w for w in self.wires if w.dst == key]

    def _owned_target(self, stream):
        """The sink WirePlumber itself keeps this stream linked to."""
        t = self.g.stream_target(stream.pw_id)
        if t and self.g.node_by_name(t):
            return t
        return self.g.default_sink_name()

    def _bus_reaches(self, start_key, goal_key):
        seen, todo = set(), [start_key]
        while todo:
            k = todo.pop()
            if k == goal_key:
                return True
            if k in seen or not k.startswith(("bus:", "eq:")):
                continue
            seen.add(k)
            todo.extend(self.routes(k))
        return False

    # ------------------------------------------------------------ actions
    @staticmethod
    def can_link(src, dst):
        if not src or not dst or src is dst or not src.has_out or not dst.has_in:
            return False
        if dst.kind in ("recorder", "app"):
            return src.kind in ("source", "vmic")      # which mic the app records from
        return src.kind != "vmic"

    def wire(self, src_key, dst_key, add=False):
        src, dst = self.nodes.get(src_key), self.nodes.get(dst_key)
        if not self.can_link(src, dst):
            return
        if dst.kind == "recorder":
            # point the recording app at this mic (it records from one at a time)
            if src.pw_id is not None and dst.pw_id is not None:
                self.g.set_target(dst.pw_id, src.name)
                self.emit("message", f"{dst.title} now records from {src.title}")
                pk = getattr(dst, "pin_key", None)
                if pk and self.virt_cfg(pk):   # remembered app: keep this mic for next time
                    for k, ds in self.config["routes"].items():
                        if pk in ds and k != src_key:
                            ds.remove(pk)
                    r = self.config["routes"].setdefault(src_key, [])
                    if pk not in r:
                        r.append(pk)
                    self.save()
            return
        if dst.kind == "app":
            # one mic per app: it records from the mic wired into its block
            for k, ds in self.config["routes"].items():
                if dst_key in ds and k != src_key:
                    ds.remove(dst_key)
            r = self.config["routes"].setdefault(src_key, [])
            if dst_key not in r:
                r.append(dst_key)
            self._keep(dst_key, True)
            for rec in dst.rec_follow:
                self._attempts.pop(("pinrec", rec.pw_id), None)
            self.save()
            self.rebuild()
            return
        if src.kind == "app":
            r = self.config["routes"].setdefault(src_key, [])
            if add or dst.kind == "vmic":
                if dst_key not in r:
                    r.append(dst_key)
            else:   # a plain drag moves the app, like dragging a live app's wire
                r[:] = [d for d in r if d.startswith("vmic:")] + [dst_key]
            for st in src.follow:
                self._attempts.pop(("pin", st.pw_id), None)
            self._note(src_key)
            self.save()
            if dst.kind == "bt" and not dst.connected:
                self.bt.connect_device(dst.mac)
            self.rebuild()
            return
        if src.saved_routes:
            if self._bus_reaches(dst_key, src_key):
                self.emit("message", "That would make a loop.")
                return
            routes = self.config["routes"].setdefault(src.key, [])
            if dst_key not in routes:
                routes.append(dst_key)
            self.save()
            if dst.kind == "bt" and not dst.connected:
                self.bt.connect_device(dst.mac)
            self._attempts.pop(("route", src.key, dst_key), None)
            self.rebuild()
            return
        # a stream
        if src.pw_id is None:
            return
        cur = self._stream_outs(src_key)
        if add or dst.kind == "vmic":
            routes = cur + [dst_key]
        else:
            routes = [d for d in cur if d.startswith("vmic:")] + [dst_key]
        if dst.pw_id is None:
            if dst.kind == "bt":
                self.pending[src.pw_id] = (dst_key, add, time.time())
                self.bt.connect_device(dst.mac)
                self.emit("message", f"Connecting to {dst.title}…")
                self.rebuild()
                self._remember(src, routes)
            return
        self._connect_stream(src, dst, add)
        self._remember(src, routes)

    def _stream_outs(self, key):
        return list(dict.fromkeys(w.dst for w in self.wires_from(key) if w.dst.split(":")[0] in OUT_KINDS))

    def _remember(self, src, routes):
        """Loose streams are only browser tabs whose website isn't known yet."""
        if self._no_remember or src.kind != "stream":
            return
        if self.tabs and self.tabs.is_browser(src.props or {}) and not self._warned_browser:
            self._warned_browser = True
            self.emit("message", "Abaca doesn't know which website this tab is yet, so it can't remember it.")

    def _connect_stream(self, src, dst, add):
        if not src or src.pw_id is None or dst.pw_id is None:
            return
        g = self.g
        current = self.wires_from(src.key)
        if any(w.dst == dst.key for w in current) and add:
            return
        if (add and current) or dst.kind == "vmic":
            # extra outputs, and anything into a virtual mic, are plain links:
            # the app keeps playing where it was
            g.link_nodes(src.pw_id, dst.pw_id)
            return
        owned = self._owned_target(src)
        for w in current:
            dn = self.nodes.get(w.dst)
            if dn and dn.name != owned and w.dst != dst.key:
                for lid in w.link_ids:
                    g.unlink(lid)
        g.set_target(src.pw_id, dst.name)

    def disconnect(self, src_key, dst_key):
        src, dst = self.nodes.get(src_key), self.nodes.get(dst_key)
        if not src or not dst:
            return
        if dst.kind == "recorder":
            self.emit("message", f"To change what {dst.title} hears, drag its wire to another mic.")
            return
        if dst.kind == "app":
            ds = self.config["routes"].get(src_key, [])
            if dst_key in ds:
                ds.remove(dst_key)
                self.save()
            self.rebuild()
            return
        if src.kind == "app":
            r = self.config["routes"].get(src_key, [])
            if dst_key in r:
                r.remove(dst_key)
                self._note(src_key)
                self.save()
            for st in src.follow:
                self._attempts.pop(("pin", st.pw_id), None)
                if not r:
                    self.g.clear_target(st.pw_id)    # no wires: back to the normal output
                elif dst.name != self._owned_target(st):
                    # extra links go now; the main one is moved by WirePlumber
                    for lid in self.follow_links.get(st.pw_id, {}).get(dst_key, []):
                        self.g.unlink(lid)
            self.rebuild()
            return
        if src.saved_routes:
            routes = self.routes(src.key)
            if dst_key in routes:
                routes.remove(dst_key)
                self.save()
            for w in self.wires:
                if w.src == src_key and w.dst == dst_key:
                    for lid in w.link_ids:
                        self.g.unlink(lid)
            self.rebuild()
            return
        if src.pw_id in self.pending and self.pending[src.pw_id][0] == dst_key:
            del self.pending[src.pw_id]
            self.rebuild()
            return
        wire = next((w for w in self.wires_from(src_key) if w.dst == dst_key), None)
        if not wire:
            return
        others = [w for w in self.wires_from(src_key) if w.dst != dst_key]
        if dst.name == self._owned_target(src):
            if others:
                nxt = self.nodes[others[0].dst]
                for lid in others[0].link_ids:
                    self.g.unlink(lid)
                self.g.set_target(src.pw_id, nxt.name)
            else:
                self.g.set_target(src.pw_id, SILENCE_NAME)
        else:
            for lid in wire.link_ids:
                self.g.unlink(lid)

    def reroute(self, src_key, old_key, new_key):
        """Move one existing wire's far end from old_key to new_key."""
        src, old, new = (self.nodes.get(k) for k in (src_key, old_key, new_key))
        if not src or not old or not new or not self.can_link(src, new):
            return
        if old.kind == "recorder" or new.kind == "recorder":
            self.wire(src_key, new_key)
            return
        if src.kind == "app":
            r = self.config["routes"].setdefault(src_key, [])
            r[:] = list(dict.fromkeys(new_key if d == old_key else d for d in r))
            if new_key not in r:
                r.append(new_key)
            for st in src.follow:
                self._attempts.pop(("pin", st.pw_id), None)
            self._note(src_key)
            self.save()
            self.rebuild()
            return
        if old.kind == "app" or new.kind == "app":
            self.disconnect(src_key, old_key)
            self.wire(src_key, new_key)
            return
        if src.saved_routes:
            if self._bus_reaches(new_key, src_key):
                self.emit("message", "That would make a loop.")
                return
            self.disconnect(src_key, old_key)
            self.wire(src_key, new_key, add=True)
            return
        if src.kind == "stream":
            routes = [new_key if d == old_key else d for d in self._stream_outs(src_key)]
            self._no_remember = True
            try:
                self._reroute_stream(src, old, new)
            finally:
                self._no_remember = False
            self._remember(src, routes + [new_key])
            return

    def _reroute_stream(self, src, old, new):
        src_key, old_key, new_key = src.key, old.key, new.key
        others = [w for w in self.wires_from(src_key) if w.dst != old_key]
        if old.kind == "vmic" or new.kind == "vmic":
            self.disconnect(src_key, old_key)
            self.wire(src_key, new_key, add=True)
            return
        if not others or new.pw_id is None:
            self.wire(src_key, new_key)
            return
        if old.name == self._owned_target(src):
            for w in others:
                if w.dst == new_key:
                    for lid in w.link_ids:
                        self.g.unlink(lid)
            self.g.set_target(src.pw_id, new.name)
        else:
            wire = next((w for w in self.wires_from(src_key) if w.dst == old_key), None)
            for lid in (wire.link_ids if wire else []):
                self.g.unlink(lid)
            if not any(w.dst == new_key for w in others):
                self.g.link_nodes(src.pw_id, new.pw_id)

    def silence(self, key):
        n = self.nodes.get(key)
        if not n:
            return
        if n.kind == "stream" and n.pw_id is not None:
            for w in self.wires_from(key):
                dn = self.nodes.get(w.dst)
                if dn and dn.name != self._owned_target(n):
                    for lid in w.link_ids:
                        self.g.unlink(lid)
            self.g.set_target(n.pw_id, SILENCE_NAME)
        elif n.saved_routes:
            for dk in list(self.routes(key)):
                self.disconnect(key, dk)

    def to_default(self, key):
        n = self.nodes.get(key)
        d = self.g.node_by_name(self.g.default_sink_name() or "")
        if n and d:
            self.wire(key, next((c.key for c in self.nodes.values() if c.pw_id == d["id"]), ""))

    def add_bus(self, name):
        name = name.strip() or "Bus"
        base = _slug(name)
        bid, i = base, 2
        while self.bus_cfg(bid):
            bid, i = f"{base}-{i}", i + 1
        self.config["buses"].append({"id": bid, "name": name, "icon": "media-playlist-shuffle-symbolic"})
        self.save()
        self._attempts.pop("bus:" + bid, None)
        self.rebuild()
        return f"bus:{bid}"

    def add_vmic(self, name):
        name = name.strip() or "Virtual mic"
        base = _slug(name)
        vid, i = base, 2
        while self.virt_cfg(f"vmic:{vid}"):
            vid, i = f"{base}-{i}", i + 1
        self.config["vmics"].append({"id": vid, "name": name})
        self.save()
        self._attempts.pop("vmic:" + vid, None)
        self.rebuild()
        return f"vmic:{vid}"

    def add_eq(self, name):
        name = name.strip() or "Equalizer"
        base = _slug(name)
        eid, i = base, 2
        while self.virt_cfg(f"eq:{eid}"):
            eid, i = f"{base}-{i}", i + 1
        self.config["eqs"].append({"id": eid, "name": name, "gains": [0] * 10})
        self.save()
        self._attempts.pop("eq:" + eid, None)
        self.rebuild()
        return f"eq:{eid}"

    def add_boost(self, name):
        """A volume booster: an EQ-style filter bus with one flat gain stage (0..+24 dB)."""
        name = name.strip() or "Booster"
        base = _slug(name)
        eid, i = base, 2
        while self.virt_cfg(f"eq:{eid}"):
            eid, i = f"{base}-{i}", i + 1
        self.config["eqs"].append({"id": eid, "name": name, "type": "boost", "gains": [6.0]})
        self.save()
        self._attempts.pop("eq:" + eid, None)
        self.rebuild()
        return f"eq:{eid}"

    def set_eq_gain(self, key, band, gain, live=True):
        b = self.virt_cfg(key)
        n = self.nodes.get(key)
        if not b:
            return
        boost = b.get("type") == "boost"
        if boost:
            band = 0
            gain = max(0.0, min(eqmod.BOOST_MAX_DB, round(gain * 2) / 2))
        else:
            gain = max(-eqmod.MAX_DB, min(eqmod.MAX_DB, round(gain * 2) / 2))
        gains = b.setdefault("gains", [0] * (1 if boost else 10))
        gains[band] = gain
        if n:
            n.gains = list(gains)
            if n.pw_id is not None:
                self._eq_setter.set(n.pw_id, "boost" if boost else band, gain)
        self.save()
        self.emit("changed")

    def set_eq_preset(self, key, gains, label=None):
        for i, g in enumerate(gains):
            self.set_eq_gain(key, i, g)

    def rename_bus(self, key, name):
        self.touch(key)
        b = self.virt_cfg(key)
        if b and name.strip():
            b["name"] = name.strip()
            self.save()
            self.rebuild()

    def delete_bus(self, key, forget=False):
        """Delete a bus, EQ or virtual mic; take a remembered app's block off the canvas."""
        kind, _, vid = key.partition(":")
        if kind == "pin" and forget:
            pc = self.virt_cfg(key)
            if pc:
                self.config["memory"].pop(self._ident(pc), None)
        lst = {"bus": "buses", "vmic": "vmics", "eq": "eqs", "pin": "pins"}[kind]
        # apps playing into it follow its first output, so deleting a bus or EQ
        # never sends their sound somewhere unexpected (like the default speaker)
        if kind in ("bus", "eq"):
            outs = [d for d in self.routes(key) if self.nodes.get(d) and self.nodes[d].pw_id is not None]
            for w in list(self.wires_to(key)):
                src = self.nodes.get(w.src)
                if not src or src.kind != "stream" or src.pw_id is None:
                    continue
                if outs:
                    self._connect_stream(src, self.nodes[outs[0]], add=False)
                else:
                    self.g.set_target(src.pw_id, SILENCE_NAME)
        if kind == "eq":
            self.g.call_later(lambda: (time.sleep(0.3), eqmod.kill(vid)))
        self.config[lst] = [b for b in self.config[lst] if b["id"] != vid]
        self.config["routes"].pop(key, None)
        for dsts in self.config["routes"].values():
            if key in dsts:
                dsts.remove(key)
        self.config["positions"].pop(key, None)
        self.save()
        n = self.nodes.get(key)
        if n and n.pw_id is not None and kind != "eq":
            self.g.destroy(n.pw_id)
        self.rebuild()

    def add_pin(self, name, match=None, host=None, icon=None, routes=None, pos=None):
        """Keep a block for an app (by name tokens) or a website (by hostname)."""
        match = sorted(set(match or []))
        for p in self.config["pins"]:
            if (host and p.get("host") == host) or (not host and not p.get("host") and set(p.get("match") or []) & set(match)):
                self.emit("message", f"{p['name']} already has a block")
                return f"pin:{p['id']}"
        base = _slug(host or name)
        pid, i = base, 2
        while self.virt_cfg(f"pin:{pid}"):
            pid, i = f"{base}-{i}", i + 1
        self.config["pins"].append({"id": pid, "name": name, "match": match, "host": host, "icon": icon})
        key = f"pin:{pid}"
        if routes:
            self.config["routes"][key] = list(routes)
            self._note(key)
        if pos:
            self.config["positions"][key] = list(pos)
        self.save()
        self.rebuild()
        return key

    def pin_stream(self, key, site=False):
        """Make a block for a live app (or its website) that keeps its current wiring."""
        n = self.nodes.get(key)
        if not n or n.kind != "stream":
            return None
        routes = [w.dst for w in self.wires_from(key) if w.dst.split(":")[0] in ("sink", "bt", "bus", "eq", "vmic")]
        x = None
        if site:
            host = self.tabs.host_of(n.pw_id) if self.tabs else None
            if not host:
                return None
            x = self.add_pin(host, host=host, routes=routes)
        else:
            p = n.props
            x = self.add_pin(p.get("application.name") or n.app or n.title, match=pinmod.stream_tokens(p),
                             icon=p.get("application.icon-name"), routes=routes)
        return x

    def forget_pin(self, key):
        """Delete a block and forget where its app/site plays (plain delete keeps that)."""
        if self.virt_cfg(key):
            self.delete_bus(key, forget=True)

    def _remove_virtual(self, key):
        """Tear down a bus / virtual mic / EQ's PipeWire side (no config change)."""
        kind, _, vid = key.partition(":")
        if kind == "eq":
            eqmod.kill(vid)
            return
        n = self.nodes.get(key)
        if n and n.pw_id is not None:
            self.g.destroy(n.pw_id)

    def _t(self, key):
        n = self.nodes.get(key) or self.pins.get(key)
        return n.title if n else key.partition(":")[2]

    def make_default(self, key):
        """Default output for outputs; default microphone for mics."""
        n = self.nodes.get(key)
        if n and n.pw_id is not None:
            self.g.set_default(n.pw_id)

    def set_volume(self, key, v):
        self.touch(key)
        n = self.nodes.get(key)
        if n and n.kind == "app":
            for st in n.follow:
                self.g.set_volume(st.pw_id, v)
                self._vol_applied.add(st.pw_id)
            n.volume = v
            n.pin["volume"] = round(v, 3)
            self.save()
            self.emit("changed")
            return
        if n and n.pw_id is not None:
            n.volume = v
            self.g.set_volume(n.pw_id, v)
            self.emit("changed")

    def toggle_mute(self, key):
        self.touch(key)
        n = self.nodes.get(key)
        if n and n.kind == "app":
            new = not n.muted
            for st in n.follow:
                if bool(st.muted) != new:
                    self.g.set_mute(st.pw_id, new)
                self._vol_applied.add(st.pw_id)
            n.pin["muted"] = new
            n.muted = new
            self.save()
            self.emit("changed")
            return
        if n and n.pw_id is not None:
            self.g.toggle_mute(n.pw_id)

    def bt_toggle(self, key):
        n = self.nodes.get(key)
        if not n or not n.mac:
            return
        if n.connected:
            self.bt.disconnect_device(n.mac)
        else:
            self.bt.connect_device(n.mac)
            self.emit("message", f"Connecting to {n.title}…")


# ---------------------------------------------------------------- undo labels
_UNDOABLE = {
    "wire": lambda m, s, d, add=False: f"Wire {m._t(s)} → {m._t(d)}",
    "disconnect": lambda m, s, d: f"Unplug {m._t(s)} → {m._t(d)}",
    "reroute": lambda m, s, o, n: f"Move {m._t(s)} from {m._t(o)} to {m._t(n)}",
    "silence": lambda m, k: f"Silence {m._t(k)}",
    "to_default": lambda m, k: f"{m._t(k)} → default output",
    "add_bus": lambda m, name: f"Add bus “{name.strip() or 'Bus'}”",
    "add_vmic": lambda m, name: f"Add virtual mic “{name.strip() or 'Virtual mic'}”",
    "add_eq": lambda m, name: f"Add equalizer “{name.strip() or 'Equalizer'}”",
    "add_boost": lambda m, name: f"Add volume booster “{name.strip() or 'Booster'}”",
    "rename_bus": lambda m, k, name: f"Rename {m._t(k)} to “{name.strip()}”",
    "delete_bus": lambda m, k: f"{'Remove' if k.startswith('pin:') else 'Delete'} {m._t(k)}",
    "add_pin": lambda m, name, **kw: f"Add block for {name}",
    "pin_stream": lambda m, k, site=False: f"Keep a block for {m._t(k)}",
    "forget_pin": lambda m, k: f"Forget where {m._t(k)} plays",
    "make_default": lambda m, k: f"Make {m._t(k)} the default",
    "toggle_mute": lambda m, k: f"{'Unmute' if m.nodes.get(k) and m.nodes[k].muted else 'Mute'} {m._t(k)}",
    "set_eq_preset": lambda m, k, gains, label=None: label or f"EQ preset on {m._t(k)}",
}
for _name, _fn in _UNDOABLE.items():
    setattr(Model, _name, undoable(_fn)(getattr(Model, _name)))
