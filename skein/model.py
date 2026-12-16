"""Turns the PipeWire graph + BlueZ devices + Skein's config into the nodes
and wires shown on the canvas, and turns wire edits back into PipeWire
commands."""

import json
import os
import re
import time

from gi.repository import GLib, GObject

from . import eq as eqmod
from .history import History, undoable
from .pwgraph import BUS_PREFIX, SILENCE_NAME, VMIC_PREFIX

CONFIG_DIR = os.path.join(GLib.get_user_config_dir(), "skein")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")

DEFAULT_CONFIG = {
    "buses": [{"id": "bluetooth", "name": "Bluetooth", "icon": "bluetooth-active-symbolic"}],
    "vmics": [],
    "eqs": [],                # [{id, name, gains[10]}]
    "routes": {},             # wired source/bus key -> [destination keys]
    "positions": {},
    "view": None,
}


class CNode:
    def __init__(self, key, kind, title, subtitle="", icon=None):
        self.key = key
        self.kind = kind          # stream | source | bus | eq | sink | bt | vmic | recorder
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

    @property
    def has_in(self):
        return self.kind in ("bus", "eq", "sink", "bt", "vmic", "recorder")

    @property
    def has_out(self):
        return self.kind in ("stream", "source", "bus", "eq", "vmic")

    @property
    def saved_routes(self):
        """Buses, EQs and mics: Skein owns their wiring and keeps it in config."""
        return self.kind in ("bus", "eq", "source")

    @property
    def meter_id(self):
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
        for b in self.config.get({"bus": "buses", "vmic": "vmics", "eq": "eqs"}.get(kind, ""), []):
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
            if name.startswith("skein.meter."):
                continue
            if mc == "Stream/Output/Audio":
                app = p.get("application.name") or p.get("node.description") or name
                c = CNode(f"stream:{n['id']}", "stream", app, p.get("media.name", ""),
                          p.get("application.icon-name") or "audio-x-generic-symbolic")
                c.app = app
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
                    c = CNode(f"eq:{eid}", "eq", cfg.get("name") or p.get("node.description", eid),
                              "Equalizer", "multimedia-equalizer-symbolic")
                    c.gains = list(cfg.get("gains") or [0] * 10)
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
                c = nodes[key] = CNode(key, "eq", b["name"], "Starting…", "multimedia-equalizer-symbolic")
                c.gains = list(b.get("gains") or [0] * 10)
            out = eq_outs.get(b["id"])
            if out and nodes[key].pw_id is not None:
                nodes[key].out_id = out["id"]
                by_id[out["id"]] = nodes[key]
                if (out.get("info") or {}).get("state") == "running":
                    nodes[key].active = True

        # stream numbering when an app has several
        counts = {}
        apps = [c for c in nodes.values() if c.kind in ("stream", "recorder")]
        for c in sorted(apps, key=lambda c: c.pw_id):
            k = (c.kind, c.app)
            counts[k] = counts.get(k, 0) + 1
            c.app_index = counts[k]
        for c in apps:
            if counts[(c.kind, c.app)] > 1 and not getattr(c, "tab_named", False):
                c.title = f"{c.app} {c.app_index}"

        # wires from real links
        agg = {}
        ports = {o["id"]: o for o in g.objects.values() if o.get("type", "").endswith(":Port")}
        for l in g.links():
            info = l.get("info") or {}
            a, b = by_id.get(info.get("output-node-id")), by_id.get(info.get("input-node-id"))
            if not a or not b or not a.has_out or not b.has_in or a is b:
                continue
            if a.kind == "vmic" and b.kind != "recorder":
                continue
            if a.kind == "eq" and info.get("output-node-id") != a.out_id:
                continue   # links out of the EQ's input side (monitor) aren't wires
            if a.kind == "bus":
                port = ports.get(info.get("output-port-id"))
                if port and not P(port).get("port.monitor"):
                    continue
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
            g.create_null_sink(SILENCE_NAME, "Nowhere (Skein)", hidden=True)
        for b in self.config["buses"]:
            if not g.node_by_name(BUS_PREFIX + b["id"]) and self._try("bus:" + b["id"], 5):
                g.create_null_sink(BUS_PREFIX + b["id"], b["name"])
        for b in self.config["eqs"]:
            if not g.node_by_name(eqmod.PREFIX + b["id"]) and self._try("eq:" + b["id"], 8):
                eqmod.spawn(b["id"], b["name"], b.get("gains") or [0] * 10)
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
        return False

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
        if dst.kind == "recorder":
            return src.kind in ("source", "vmic")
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
        if dst.pw_id is None:
            if dst.kind == "bt":
                self.pending[src.pw_id] = (dst_key, add, time.time())
                self.bt.connect_device(dst.mac)
                self.emit("message", f"Connecting to {dst.title}…")
                self.rebuild()
            return
        self._connect_stream(src, dst, add)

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
        if src.saved_routes:
            if self._bus_reaches(new_key, src_key):
                self.emit("message", "That would make a loop.")
                return
            self.disconnect(src_key, old_key)
            self.wire(src_key, new_key, add=True)
            return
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
        icon = "bluetooth-active-symbolic" if "bluetooth" in name.lower() else "media-playlist-shuffle-symbolic"
        self.config["buses"].append({"id": bid, "name": name, "icon": icon})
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

    def set_eq_gain(self, key, band, gain, live=True):
        b = self.virt_cfg(key)
        n = self.nodes.get(key)
        if not b:
            return
        gain = max(-eqmod.MAX_DB, min(eqmod.MAX_DB, round(gain * 2) / 2))
        gains = b.setdefault("gains", [0] * 10)
        gains[band] = gain
        if n:
            n.gains = list(gains)
            if n.pw_id is not None:
                self._eq_setter.set(n.pw_id, band, gain)
        self.save()
        self.emit("changed")

    def set_eq_preset(self, key, gains, label=None):
        for i, g in enumerate(gains):
            self.set_eq_gain(key, i, g)

    def rename_bus(self, key, name):
        b = self.virt_cfg(key)
        if b and name.strip():
            b["name"] = name.strip()
            self.save()
            self.rebuild()

    def delete_bus(self, key):
        """Delete a bus or virtual mic."""
        kind, _, vid = key.partition(":")
        lst = {"bus": "buses", "vmic": "vmics", "eq": "eqs"}[kind]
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
        n = self.nodes.get(key)
        return n.title if n else key.partition(":")[2]

    def make_default(self, key):
        """Default output for outputs; default microphone for mics."""
        n = self.nodes.get(key)
        if n and n.pw_id is not None:
            self.g.set_default(n.pw_id)

    def set_volume(self, key, v):
        n = self.nodes.get(key)
        if n and n.pw_id is not None:
            n.volume = v
            self.g.set_volume(n.pw_id, v)
            self.emit("changed")

    def toggle_mute(self, key):
        n = self.nodes.get(key)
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
    "rename_bus": lambda m, k, name: f"Rename {m._t(k)} to “{name.strip()}”",
    "delete_bus": lambda m, k: f"Delete {m._t(k)}",
    "make_default": lambda m, k: f"Make {m._t(k)} the default",
    "toggle_mute": lambda m, k: f"{'Unmute' if m.nodes.get(k) and m.nodes[k].muted else 'Mute'} {m._t(k)}",
    "set_eq_preset": lambda m, k, gains, label=None: label or f"EQ preset on {m._t(k)}",
}
for _name, _fn in _UNDOABLE.items():
    setattr(Model, _name, undoable(_fn)(getattr(Model, _name)))
