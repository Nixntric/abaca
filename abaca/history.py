"""Undo/redo timeline.

Every user edit stores a snapshot of the whole setup taken just before it:
wiring (app streams, recorders, saved bus/mic routes), buses/EQs/virtual
mics and their settings, volumes and mutes, block positions and the default
devices. Undo/redo/jump restore a snapshot by diffing it against the live
graph. PipeWire applies changes asynchronously, so stream wiring that points
at something still being (re)created is retried for a few seconds."""

from .log import log
import copy
import functools

from gi.repository import GLib

from .pwgraph import SILENCE_NAME

CFG_KEYS = ("buses", "vmics", "eqs", "pins", "routes", "memory", "positions")
MAX_STEPS = 150


def undoable(label_fn):
    """Decorator for Model methods: one timeline step per outermost call."""
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(self, *a, **kw):
            h = getattr(self, "history", None)
            if h is None or h.depth or h.restoring:
                return fn(self, *a, **kw)
            try:
                label = label_fn(self, *a, **kw)
            except Exception:
                label = fn.__name__.replace("_", " ").capitalize()
            log(f"USER             {label}")
            h.begin()
            h.depth += 1
            try:
                return fn(self, *a, **kw)
            finally:
                h.depth -= 1
                h.commit(label)
        return wrapper
    return deco


class History:
    def __init__(self, model):
        self.m = model
        self.states = [None]     # snapshots; None = "the live state, not captured yet"
        self.labels = []         # labels[i] = edit leading from states[i] to states[i+1]
        self.cur = 0
        self.depth = 0
        self.restoring = False
        self._pending = None
        self._retry_id = 0
        self.listeners = []

    # ------------------------------------------------------------ recording
    def begin(self):
        if self._pending is None:
            self._pending = self.capture()

    def commit(self, label, changed=True):
        before, self._pending = self._pending, None
        if changed == "auto":     # gestures whose effect is visible immediately
            changed = before is not None and before != self.capture()
        if before is None or not changed:
            return
        del self.states[self.cur + 1:]
        del self.labels[self.cur:]
        self.states[self.cur] = before
        self.states.append(None)
        self.labels.append(label)
        self.cur += 1
        if len(self.labels) > MAX_STEPS:
            self.states.pop(0)
            self.labels.pop(0)
            self.cur -= 1
        self._notify()

    def cancel(self):
        self._pending = None

    @property
    def can_undo(self):
        return self.cur > 0

    @property
    def can_redo(self):
        return self.cur < len(self.states) - 1

    def undo(self):
        if self.can_undo:
            label = self.labels[self.cur - 1]
            log(f"USER             Undo {label}")
            self.jump(self.cur - 1)
            return label
        return None

    def redo(self):
        if self.can_redo:
            label = self.labels[self.cur]
            log(f"USER             Redo {label}")
            self.jump(self.cur + 1)
            return label
        return None

    def jump(self, idx):
        if idx == self.cur or not (0 <= idx < len(self.states)):
            return
        if self.states[self.cur] is None:
            self.states[self.cur] = self.capture()
        target = self.states[idx]
        self.cur = idx
        if target is not None:
            self.restore(target)
        self._notify()

    def _notify(self):
        for fn in self.listeners:
            fn()

    # ------------------------------------------------------------ snapshot
    def capture(self):
        m = self.m
        st = {"config": {k: copy.deepcopy(m.config.get(k)) for k in CFG_KEYS},
              "streams": {}, "recorders": {}, "volumes": {},
              "defaults": (m.g.default_sink_name(), m.g.default_source_name())}
        for n in m.nodes.values():
            if n.volume is not None and (n.pw_id is not None or n.kind == "app"):
                st["volumes"][n.key] = (round(n.volume, 3), bool(n.muted))
            if n.kind == "stream" and n.pw_id is not None:
                dsts = sorted(w.dst for w in m.wires_from(n.key))
                owned = m._owned_target(n)
                okey = next((d for d in dsts if m.nodes.get(d) and m.nodes[d].name == owned), None)
                st["streams"][n.pw_id] = {"dsts": dsts, "owned": okey}
            elif n.kind == "recorder" and n.pw_id is not None:
                src = next((w.src for w in m.wires_to(n.key)), None)
                if src and m.nodes.get(src):
                    st["recorders"][n.pw_id] = m.nodes[src].name
        return st

    # ------------------------------------------------------------ restore
    def restore(self, st):
        m, g = self.m, self.m.g
        self.restoring = True
        try:
            cfg = m.config
            old = st["config"]
            # buses / virtual mics / EQs that exist now but not in the snapshot
            for lst, kind in (("buses", "bus"), ("vmics", "vmic"), ("eqs", "eq")):
                keep = {b["id"] for b in old[lst]}
                for b in list(cfg[lst]):
                    if b["id"] not in keep:
                        m._remove_virtual(f"{kind}:{b['id']}")
            # EQ gains that differ: apply live
            now_eq = {b["id"]: b for b in cfg["eqs"]}
            for b in old["eqs"]:
                cur = now_eq.get(b["id"])
                if cur:
                    for i, (a, c) in enumerate(zip(b.get("gains") or [0] * 10, cur.get("gains") or [0] * 10)):
                        if a != c:
                            m.set_eq_gain(f"eq:{b['id']}", i, a)
            # saved routes that are going away: unplug them now
            old_routes = {(s, d) for s, ds in old["routes"].items() for d in ds}
            for s, ds in cfg["routes"].items():
                for d in ds:
                    if (s, d) not in old_routes:
                        for w in m.wires:
                            if w.src == s and w.dst == d:
                                for lid in w.link_ids:
                                    g.unlink(lid)
            for k in CFG_KEYS:
                cfg[k] = copy.deepcopy(old[k])
            m._attempts.clear()
            m.save()
            # volumes, mutes, defaults
            for key, (vol, muted) in st["volumes"].items():
                n = m.nodes.get(key)
                if not n or (n.pw_id is None and n.kind != "app") or n.volume is None:
                    continue
                if abs(n.volume - vol) > 0.005:
                    m.set_volume(key, vol)
                if bool(n.muted) != muted:
                    m.toggle_mute(key)
            for name, cur in zip(st["defaults"], (g.default_sink_name(), g.default_source_name())):
                if name and name != cur:
                    node = g.node_by_name(name)
                    if node:
                        g.set_default(node["id"])
        finally:
            self.restoring = False
        m.rebuild()
        self._restore_wiring(st, tries=12)

    def _restore_wiring(self, st, tries):
        """Stream + recorder wiring. Retries while targets are being created."""
        if self._retry_id:
            GLib.source_remove(self._retry_id)
            self._retry_id = 0
        m, g = self.m, self.m.g
        waiting = False
        self.restoring = True
        try:
            for sid, info in st["streams"].items():
                n = m.nodes.get(f"stream:{sid}")
                if not n or n.pw_id is None:
                    continue
                want = set(info["dsts"])
                if any(not m.nodes.get(d) or m.nodes[d].pw_id is None for d in want):
                    waiting = True
                    continue
                cur = {w.dst for w in m.wires_from(n.key)}
                if cur == want:
                    continue
                if not want:
                    if cur:
                        m.silence(n.key)
                    continue
                owned = info["owned"] if info["owned"] in want else sorted(want)[0]
                cur_owned = m._owned_target(n)
                for w in m.wires_from(n.key):
                    dn = m.nodes.get(w.dst)
                    if w.dst not in want and dn and dn.name != cur_owned:
                        for lid in w.link_ids:
                            g.unlink(lid)
                if m.nodes[owned].name != cur_owned:
                    g.set_target(n.pw_id, m.nodes[owned].name)
                for d in want - cur - {owned}:
                    g.link_nodes(n.pw_id, m.nodes[d].pw_id)
                waiting = True     # check again once PipeWire has caught up
            for rid, src_name in st["recorders"].items():
                r = m.nodes.get(f"rec:{rid}")
                if not r or r.pw_id is None:
                    continue
                cur = next((m.nodes[w.src].name for w in m.wires_to(r.key) if w.src in m.nodes), None)
                if cur != src_name and g.node_by_name(src_name):
                    g.set_target(r.pw_id, src_name)
        finally:
            self.restoring = False
        if waiting and tries > 0:
            self._retry_id = GLib.timeout_add(600, lambda: (self._retry_off(), self._restore_wiring(st, tries - 1), False)[2])

    def _retry_off(self):
        self._retry_id = 0
