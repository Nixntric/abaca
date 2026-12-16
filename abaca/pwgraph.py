"""Live view of the PipeWire graph (via `pw-dump --monitor`) plus the
commands Abaca uses to change it (pw-metadata, pw-link, pw-cli, wpctl)."""

from .log import log, caller
import json
import queue
import subprocess
import threading
import time

from gi.repository import GLib, GObject

SILENCE_NAME = "abaca.silence"
BUS_PREFIX = "abaca.bus."
VMIC_PREFIX = "abaca.vmic."


def _spa_str(s):
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


class PwGraph(GObject.Object):
    __gsignals__ = {"changed": (GObject.SignalFlags.RUN_FIRST, None, ())}

    def __init__(self):
        super().__init__()
        self.objects = {}
        self._proc = None
        self._changed_pending = False
        self._cmds = queue.Queue()
        self._vol_lock = threading.Lock()
        self._vol_pending = {}
        threading.Thread(target=self._cmd_worker, daemon=True).start()

    # ------------------------------------------------------------ monitor
    def start(self):
        threading.Thread(target=self._monitor_loop, daemon=True).start()

    def _monitor_loop(self):
        while True:
            try:
                self._proc = subprocess.Popen(
                    ["pw-dump", "--monitor", "--no-colors"],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)
                dec = json.JSONDecoder()
                buf = ""
                fresh = True
                for line in self._proc.stdout:
                    buf += line
                    # each update is one JSON array; try to decode once it closes
                    if not line.startswith("]"):
                        continue
                    try:
                        data, end = dec.raw_decode(buf.lstrip())
                    except ValueError:
                        continue
                    buf = ""
                    GLib.idle_add(self._apply, data, fresh)
                    fresh = False
            except Exception as e:  # pragma: no cover
                print("abaca: pw-dump monitor failed:", e)
            time.sleep(2)  # pipewire restarted? reconnect

    def _apply(self, items, fresh):
        if fresh:
            self.objects = {}
        for o in items:
            oid = o.get("id")
            if o.get("info", 1) is None or (o.get("type") is None and "metadata" not in o):
                self.objects.pop(oid, None)
                continue
            old = self.objects.get(oid)
            if (not fresh and old is not None and "metadata" in o
                    and o.get("type", "").endswith(":Metadata")):
                # metadata updates arrive as deltas; value None = key removed
                merged = {(m.get("subject"), m.get("key")): m for m in old.get("metadata") or []}
                for m in o.get("metadata") or []:
                    k = (m.get("subject"), m.get("key"))
                    if m.get("value") is None:
                        merged.pop(k, None)
                    else:
                        merged[k] = m
                o = dict(o, metadata=list(merged.values()))
            self.objects[oid] = o
        self.emit("changed")
        return False

    # ------------------------------------------------------------ queries
    def nodes(self):
        return [o for o in self.objects.values() if o.get("type", "").endswith(":Node")]

    def links(self):
        return [o for o in self.objects.values() if o.get("type", "").endswith(":Link")]

    @staticmethod
    def props(o):
        return ((o or {}).get("info") or {}).get("props") or {}

    def node_by_name(self, name):
        for n in self.nodes():
            if self.props(n).get("node.name") == name:
                return n
        return None

    def ports(self, node_id, direction, monitor=None):
        out = []
        for o in self.objects.values():
            if not o.get("type", "").endswith(":Port"):
                continue
            info = o.get("info") or {}
            p = info.get("props") or {}
            if p.get("node.id") != node_id or info.get("direction") != direction:
                continue
            is_mon = bool(p.get("port.monitor"))
            if monitor is not None and is_mon != monitor:
                continue
            out.append(o)
        out.sort(key=lambda o: o["id"])
        return out

    def metadata(self, name="default"):
        for o in self.objects.values():
            if o.get("type", "").endswith(":Metadata") and (o.get("props") or {}).get("metadata.name") == name:
                return o.get("metadata") or []
        return []

    def stream_target(self, node_id):
        for m in self.metadata():
            if m.get("subject") == node_id and m.get("key") in ("target.object", "target.node"):
                v = m.get("value")
                if isinstance(v, dict):
                    v = v.get("name")
                return str(v) if v is not None else None
        return None

    def default_sink_name(self):
        for m in self.metadata():
            if m.get("subject") == 0 and m.get("key") == "default.audio.sink":
                v = m.get("value")
                return v.get("name") if isinstance(v, dict) else v
        return None

    def default_source_name(self):
        for m in self.metadata():
            if m.get("subject") == 0 and m.get("key") == "default.audio.source":
                v = m.get("value")
                return v.get("name") if isinstance(v, dict) else v
        return None

    def volume(self, node):
        """(volume 0..1 in wpctl's cubic scale, muted) or (None, None)."""
        params = (node.get("info") or {}).get("params") or {}
        for p in params.get("Props") or []:
            cv = p.get("channelVolumes")
            if cv:
                lin = sum(cv) / len(cv)
                return max(0.0, lin) ** (1 / 3), bool(p.get("mute"))
        return None, None

    # ------------------------------------------------------------ commands
    def _run(self, *argv):
        if not callable(argv[0]):
            def nm(a):
                n = self.objects.get(int(a)) if a.isdigit() else None
                return f"{a}({self.props(n).get('node.name') or self.props(n).get('port.alias') or ''})" if n else a
            log(f"{caller():<16} {' '.join(nm(a) for a in argv)}")
        self._cmds.put(list(argv))

    def _cmd_worker(self):
        while True:
            argv = self._cmds.get()
            if callable(argv[0]):
                try:
                    argv[0]()
                except Exception as e:
                    print("abaca: callback failed:", e)
                continue
            try:
                r = subprocess.run(argv, capture_output=True, text=True, timeout=10)
                if r.returncode != 0 and "File exists" not in r.stderr and "No such file" not in r.stderr:
                    print("abaca:", " ".join(argv), "->", r.stderr.strip())
            except Exception as e:
                print("abaca:", argv, e)

    def set_target(self, node_id, target_name):
        self._run("pw-metadata", str(node_id), "target.object", target_name)

    def clear_target(self, node_id):
        """Forget a stream's chosen output, so it follows the default again."""
        self._run("pw-metadata", "-d", str(node_id), "target.object")

    def unlink(self, link_id):
        self._run("pw-link", "-d", str(link_id))

    def link_nodes(self, out_id, in_id, monitor=False):
        outs = self.ports(out_id, "output", monitor=True if monitor else False)
        ins = self.ports(in_id, "input")
        for a, b in self.pair_ports(outs, ins):
            self._run("pw-link", str(a), str(b))

    @staticmethod
    def pair_ports(outs, ins):
        if not outs or not ins:
            return []
        ch = lambda p: (p["info"].get("props") or {}).get("audio.channel")
        pairs = []
        if len(outs) == 1:
            return [(outs[0]["id"], i["id"]) for i in ins]
        if len(ins) == 1:
            return [(o["id"], ins[0]["id"]) for o in outs]
        by_ch = {ch(i): i for i in ins}
        for idx, o in enumerate(outs):
            tgt = by_ch.get(ch(o)) or ins[idx % len(ins)]
            pairs.append((o["id"], tgt["id"]))
        return pairs

    def create_null_sink(self, name, description, hidden=False, media_class="Audio/Sink"):
        props = {
            "factory.name": "support.null-audio-sink",
            "node.name": _spa_str(name),
            "node.description": _spa_str(description),
            "media.class": _spa_str(media_class),
            "object.linger": "true",
            "audio.position": "[ FL FR ]",
            "priority.session": "0",
            "priority.driver": "0",
            "monitor.channel-volumes": "true",
            "device.icon-name": _spa_str("audio-input-microphone" if "Source" in media_class else "audio-card"),
        }
        if hidden:
            props["node.virtual"] = "true"
        spa = "{ " + " ".join(f"{k}={v}" for k, v in props.items()) + " }"
        self._run("pw-cli", "create-node", "adapter", spa)

    def destroy(self, obj_id):
        self._run("pw-cli", "destroy", str(obj_id))

    def set_default(self, node_id):
        self._run("wpctl", "set-default", str(node_id))

    def toggle_mute(self, node_id):
        self._run("wpctl", "set-mute", str(node_id), "toggle")

    def set_mute(self, node_id, muted):
        self._run("wpctl", "set-mute", str(node_id), "1" if muted else "0")

    def set_volume(self, node_id, vol):
        """Coalesced: rapid slider drags only send the latest value."""
        with self._vol_lock:
            first = not self._vol_pending
            self._vol_pending[node_id] = vol
        if first:
            self._cmds.put([self._flush_volumes])

    def _flush_volumes(self):
        time.sleep(0.03)
        with self._vol_lock:
            pend, self._vol_pending = self._vol_pending, {}
        for nid, v in pend.items():
            n = self.objects.get(nid)
            log(f"volume           {nid}({self.props(n).get('node.name') or ''}) -> {max(0.0, min(1.5, v)):.3f}")
            subprocess.run(["wpctl", "set-volume", str(nid), f"{max(0.0, min(1.5, v)):.3f}"],
                           capture_output=True, timeout=5)

    def call_later(self, fn):
        """Run fn in the command thread after the commands queued so far."""
        self._cmds.put([fn])
