"""The node editor: Blender-style boxes and wires, drawn with GTK4 snapshots."""

import math
import time

from gi.repository import Gdk, Gio, GLib, GObject, Graphene, Gsk, Gtk, Pango

from .eq import BOOST_MAX_DB, LABELS as EQ_LABELS, MAX_DB as EQ_MAX

W = 224          # node width (world units)
HEAD = 30        # header height
H = 98           # node height
SOCK_DY = HEAD + 19
SOCK_R = 7
SLIDER = (10, HEAD + 36, W - 20, 22)
METER = (10, HEAD + 27, W - 20, 4)
EQ_H = 138       # extra height of an equalizer block
EQ_AREA = (10, H - 4, W - 20, 92)   # band sliders (x, y, w, h) inside the block
EQ_BTNS = (H + 112, 20)              # (y, height) of the Reset / Presets row
BOOST_H = 34     # extra height of a volume booster block
BOOST_AREA = (10, H - 2, W - 20, 22)  # its gain slider (x, y, w, h)


def eq_buttons():
    """[(name, x, w)] of the buttons under an EQ's bands (block coordinates)."""
    half = (W - 20 - 6) / 2
    return [("reset", 10, half), ("presets", 10 + half + 6, half)]


def is_boost(n):
    return n.kind == "eq" and getattr(n, "boost", False)


def node_h(n):
    if n.kind != "eq":
        return H
    return H + (BOOST_H if is_boost(n) else EQ_H)
COLS = {"app": 40, "stream": 40, "source": 40, "bus": 400, "eq": 400, "sink": 760, "bt": 760, "vmic": 760, "recorder": 1120}

HEADER_COL = {
    "stream": (0.16, 0.42, 0.37),
    "app": (0.16, 0.42, 0.37),
    "bus": (0.36, 0.25, 0.55),
    "sink": (0.55, 0.30, 0.19),
    "bt": (0.18, 0.35, 0.58),
    "source": (0.55, 0.22, 0.32),
    "vmic": (0.27, 0.45, 0.20),
    "recorder": (0.42, 0.36, 0.14),
    "eq": (0.13, 0.40, 0.52),
}
ANIM_US = 33_000              # animation frame interval (µs)
SOCKET_COL = (0.78, 0.78, 0.16)
SELECT_COL = (1.0, 0.63, 0.16)
ACCENT = (0.28, 0.45, 0.70)


_RGBA = {}   # colour cache: building a Gdk.RGBA is slow in Python


def _rgb(cr, c, a=1.0):
    cr.set_source_rgba(c[0], c[1], c[2], a)


def _rrect(cr, x, y, w, h, r, top_only=False):
    if hasattr(cr, "rrect"):
        cr.rrect(x, y, w, h, r, top_only)
        return
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    if top_only:
        cr.line_to(x + w, y + h)
        cr.line_to(x, y + h)
    else:
        cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
        cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


def _bezier_pts(x1, y1, x2, y2):
    d = max(50.0, abs(x2 - x1) * 0.5)
    return (x1, y1), (x1 + d, y1), (x2 - d, y2), (x2, y2)


def _bez_at(p, t):
    (x0, y0), (x1, y1), (x2, y2), (x3, y3) = p
    u = 1 - t
    return (u**3 * x0 + 3 * u * u * t * x1 + 3 * u * t * t * x2 + t**3 * x3,
            u**3 * y0 + 3 * u * u * t * y1 + 3 * u * t * t * y2 + t**3 * y3)


def _seg_cross(a, b, c, d):
    def ccw(p, q, r):
        return (r[1] - p[1]) * (q[0] - p[0]) - (q[1] - p[1]) * (r[0] - p[0])
    return (ccw(a, b, c) > 0) != (ccw(a, b, d) > 0) and (ccw(c, d, a) > 0) != (ccw(c, d, b) > 0)


class Pen:
    """The small slice of the cairo API this file uses, drawn with Gsk paths
    on a Gtk.Snapshot (so no pycairo/gi-cairo bridge is needed)."""

    def __init__(self, snap, widget):
        self.s = snap
        self.w = widget
        self.b = Gsk.PathBuilder.new()
        self.cur = (0.0, 0.0)
        self.rgba = Gdk.RGBA()
        self.lw = 1.0
        self.dash = ([], 0.0)
        self.stack = []
        self.clips = 0
        self._sub = False
        self._open = False
        # the path so far, if it is one plain shape GTK can draw natively:
        # None = empty, ("rect", Rect) / ("rrect", RoundedRect), False = a real path.
        # Native colour/border nodes are drawn on the GPU; arbitrary Gsk paths
        # get rasterised on the CPU every frame, which is what made Abaca lag.
        self.shape = None

    def _mark(self, shape=False):
        self.shape = shape if self.shape is None else False

    # state
    def save(self):
        self.s.save()
        self.stack.append((self.rgba, self.lw, self.dash, self.clips))
        self.clips = 0

    def restore(self):
        for _ in range(self.clips):
            self.s.pop()
        self.rgba, self.lw, self.dash, self.clips = self.stack.pop()
        self.s.restore()

    def translate(self, x, y):
        self.s.translate(Graphene.Point().init(x, y))

    def scale(self, x, y):
        self.s.scale(x, y)

    def set_source_rgba(self, r, g, b, a=1.0):
        k = (r, g, b, a)
        c = _RGBA.get(k)
        if c is None:
            if len(_RGBA) > 4000:
                _RGBA.clear()
            c = _RGBA[k] = Gdk.RGBA()
            c.red, c.green, c.blue, c.alpha = r, g, b, a
        self.rgba = c    # shared and never changed in place

    def set_source_rgb(self, r, g, b):
        self.set_source_rgba(r, g, b, 1.0)

    def set_line_width(self, w):
        self.lw = w

    def set_dash(self, d, offset=0.0):
        self.dash = (list(d), offset)

    # path
    def move_to(self, x, y):
        self.shape = False
        self._open = True
        self.b.move_to(x, y)
        self.cur = (x, y)

    def line_to(self, x, y):
        self.shape = False
        self.b.line_to(x, y)
        self.cur = (x, y)

    def curve_to(self, x1, y1, x2, y2, x3, y3):
        self.shape = False
        self.b.cubic_to(x1, y1, x2, y2, x3, y3)
        self.cur = (x3, y3)

    def rectangle(self, x, y, w, h):
        r = Graphene.Rect().init(x, y, w, h)
        self._mark(("rect", r))
        self.b.add_rect(r)

    def rrect(self, x, y, w, h, r, top_only=False):
        # GTK's own rounded rectangle: much cheaper than four arcs built in Python
        rr = Gsk.RoundedRect()
        c, z = Graphene.Size().init(r, r), Graphene.Size().init(0, 0)
        rr.init(Graphene.Rect().init(x, y, w, h), c, c, z if top_only else c, z if top_only else c)
        self._mark(("rrect", rr))
        self.b.add_rounded_rect(rr)
        self._sub = False
        self._open = False

    def new_sub_path(self):
        self._sub = True

    def close_path(self):
        self.shape = False
        self.b.close()

    def arc(self, cx, cy, r, a1, a2):
        if a2 - a1 >= 2 * math.pi - 1e-6:
            rr = Gsk.RoundedRect()
            rr.init_from_rect(Graphene.Rect().init(cx - r, cy - r, 2 * r, 2 * r), r)
            self._mark(("rrect", rr))
            self.b.add_circle(Graphene.Point().init(cx, cy), r)
            return
        self.shape = False
        sx, sy = cx + r * math.cos(a1), cy + r * math.sin(a1)
        if self._sub or not self._open:
            self.b.move_to(sx, sy)
        else:
            self.b.line_to(sx, sy)
        self._sub = False
        self._open = True
        n = max(1, int(math.ceil((a2 - a1) / (math.pi / 2))))
        step = (a2 - a1) / n
        k = 4 / 3 * math.tan(step / 4)
        a = a1
        for _ in range(n):
            b = a + step
            x0, y0 = cx + r * math.cos(a), cy + r * math.sin(a)
            x3, y3 = cx + r * math.cos(b), cy + r * math.sin(b)
            self.b.cubic_to(x0 - k * r * math.sin(a), y0 + k * r * math.cos(a),
                            x3 + k * r * math.sin(b), y3 - k * r * math.cos(b), x3, y3)
            a = b
        self.cur = (cx + r * math.cos(a2), cy + r * math.sin(a2))

    def _take(self, keep):
        path = self.b.to_path()      # this also empties the builder
        self.b = Gsk.PathBuilder.new()
        if keep:
            self.b.add_path(path)
        else:
            self._sub = False
            self._open = False
            self.shape = None
        return path

    def _native(self, keep):
        """The plain shape to draw natively (clearing the path unless kept), or None."""
        sh = self.shape
        if not sh:
            return None
        if not keep:
            self.b = Gsk.PathBuilder.new()
            self._sub = False
            self._open = False
            self.shape = None
        return sh

    def fill(self, keep=False):
        sh = self._native(keep)
        if sh and sh[0] == "rect":
            self.s.append_color(self.rgba, sh[1])
        elif sh:
            self.s.push_rounded_clip(sh[1])
            self.s.append_color(self.rgba, sh[1].bounds)
            self.s.pop()
        else:
            self.s.append_fill(self._take(keep), Gsk.FillRule.WINDING, self.rgba)

    def fill_preserve(self):
        self.fill(keep=True)

    def stroke(self, keep=False):
        if self.shape and not self.dash[0]:
            # an outline centred on the shape's edge, as a native border
            sh = self._native(keep)
            h = self.lw / 2
            rr = Gsk.RoundedRect()
            if sh[0] == "rect":
                b = sh[1]
                rr.init_from_rect(Graphene.Rect().init(b.get_x() - h, b.get_y() - h,
                                                       b.get_width() + self.lw, b.get_height() + self.lw), 0)
            else:
                rr.init(sh[1].bounds, *(Graphene.Size().init(c.width, c.height) for c in sh[1].corner))
                rr.shrink(-h, -h, -h, -h)
            self.s.append_border(rr, [self.lw] * 4, [self.rgba] * 4)
            return
        st = Gsk.Stroke.new(self.lw)
        st.set_line_cap(Gsk.LineCap.ROUND)
        if self.dash[0]:
            st.set_dash(self.dash[0])
            st.set_dash_offset(self.dash[1])
        self.s.append_stroke(self._take(keep), st, self.rgba)

    def stroke_preserve(self):
        self.stroke(keep=True)

    def clip(self):
        sh = self._native(False)
        if sh and sh[0] == "rect":
            self.s.push_clip(sh[1])
        elif sh:
            self.s.push_rounded_clip(sh[1])
        else:
            self.s.push_fill(self._take(False), Gsk.FillRule.WINDING)
        self.clips += 1

    def paint(self):
        self.s.append_color(self.rgba, Graphene.Rect().init(-1e5, -1e5, 2e5, 2e5))

    def show_layout(self, layout):
        self.s.save()
        self.translate(*self.cur)
        self.s.append_layout(layout, self.rgba)
        self.s.restore()


class Canvas(Gtk.Widget):
    def __init__(self, model, on_menu):
        super().__init__()
        self.m = model
        self.on_menu = on_menu       # callback(kind, key_or_wire, x, y)
        self.set_focusable(True)
        self.set_hexpand(True)
        self.set_vexpand(True)
        view = model.config.get("view") or [40, 30, 1.0]
        self.ox, self.oy, self.zoom = view
        self.auto_pos = {}
        self._fresh = []             # nodes placed since the last frame
        self._node_cache = {}        # node key -> (state it was drawn with, Gsk.RenderNode)
        self._node_cache_used = set()
        self._bg_cache = (None, None)
        self.need_frame = False
        self.selected = None
        self.hover = None
        self.drag = None             # dict describing the gesture in progress
        self.pointer = (0, 0)
        self._icons = {}
        self._tick = None
        self._phase = 0.0
        self._meter_disp = {}        # node key -> smoothed level shown
        self._layouts = {}           # (text, size, bold, width) -> Pango layout
        self._anim_t = 0             # frame time of the last animation redraw
        self._meter_t = time.monotonic()

        model.connect("changed", lambda *_: self.queue_draw())

        d = Gtk.GestureDrag(button=1)
        d.connect("drag-begin", self._l_begin)
        d.connect("drag-update", self._l_update)
        d.connect("drag-end", self._l_end)
        self.add_controller(d)

        mid = Gtk.GestureDrag(button=2)
        mid.connect("drag-begin", lambda g, x, y: self._start_pan(x, y))
        mid.connect("drag-update", self._pan_update)
        mid.connect("drag-end", lambda *a: self._end_pan())
        self.add_controller(mid)

        r = Gtk.GestureDrag(button=3)
        r.connect("drag-begin", self._r_begin)
        r.connect("drag-update", self._r_update)
        r.connect("drag-end", self._r_end)
        self.add_controller(r)

        dbl = Gtk.GestureClick(button=1)
        dbl.connect("pressed", self._l_pressed)
        self.add_controller(dbl)

        mo = Gtk.EventControllerMotion()
        mo.connect("motion", self._motion)
        self.add_controller(mo)

        sc = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.BOTH_AXES)
        sc.connect("scroll", self._scroll)
        self.add_controller(sc)

        z = Gtk.GestureZoom()
        z.connect("begin", self._zoom_begin)
        z.connect("scale-changed", self._zoom_changed)
        self.add_controller(z)

        # drop an app (.desktop file) or a web link to keep a block for it
        self.on_drop = None          # callback(value, wx, wy) -> bool
        drop = Gtk.DropTarget.new(GObject.TYPE_NONE, Gdk.DragAction.COPY | Gdk.DragAction.LINK | Gdk.DragAction.MOVE)
        drop.set_gtypes([Gdk.FileList, GObject.TYPE_STRING])
        drop.connect("drop", self._on_drop)
        self.add_controller(drop)

        self._tick = self.add_tick_callback(self._on_tick)

    # ------------------------------------------------------------ geometry
    def to_world(self, x, y):
        return (x - self.ox) / self.zoom, (y - self.oy) / self.zoom

    def to_screen(self, x, y):
        return x * self.zoom + self.ox, y * self.zoom + self.oy

    def pos_key(self, n):
        if n.kind in ("stream", "recorder"):
            return f"{'app' if n.kind == 'stream' else 'rec'}:{n.app}#{getattr(n, 'app_index', 1)}"
        return n.key

    def pos(self, n):
        pk = self.pos_key(n)
        p = self.m.config["positions"].get(pk) or self.auto_pos.get(pk)
        if p:
            return p
        # find a free spot in the node's column
        x = COLS[n.kind]
        y = {"bus": 150, "eq": 150, "source": 330}.get(n.kind, 40)
        home = self.m.config["positions"].get(getattr(n, "pin_key", None) or "")
        if home:   # a remembered app/site opens where its block was
            x, y = home
        others = [(*self.pos(o), node_h(o)) for o in self.m.nodes.values()
                  if o is not n and (self.pos_key(o) in self.m.config["positions"] or self.pos_key(o) in self.auto_pos)]
        while any(abs(ox - x) < W and oy - node_h(n) - 16 < y < oy + oh + 16 for ox, oy, oh in others):
            y += 24
        self._fresh.append((x, y))
        if n.kind in ("stream", "recorder"):
            self.auto_pos[pk] = [x, y]       # apps come and go: session only
        else:
            self.m.config["positions"][pk] = [x, y]   # devices/buses: keep put
            self.m.save()
        return [x, y]

    def layout(self):
        """Place new nodes in a stable order (outputs, buses, then apps)."""
        for n in sorted(self.ordered_nodes(), key=lambda n: n.kind in ("stream", "recorder")):
            self.pos(n)

    def ordered_nodes(self):
        order = {"app": 0, "stream": 0, "source": 1, "bus": 2, "eq": 2, "sink": 3, "bt": 4, "vmic": 5, "recorder": 6}
        return sorted(self.m.nodes.values(), key=lambda n: (order[n.kind], n.pw_id is None, n.pw_id or 0, n.key))

    def sock(self, n, side):
        x, y = self.pos(n)
        return (x if side == "in" else x + W, y + SOCK_DY)

    def node_at(self, wx, wy, pad=0):
        for n in reversed(self.ordered_nodes()):
            x, y = self.pos(n)
            if x - pad <= wx <= x + W + pad and y - pad <= wy <= y + node_h(n) + pad:
                return n
        return None

    def socket_at(self, wx, wy, radius=14):
        best = None
        for n in self.m.nodes.values():
            for side, ok in (("in", n.has_in), ("out", n.has_out)):
                if not ok:
                    continue
                sx, sy = self.sock(n, side)
                d = math.hypot(sx - wx, sy - wy)
                if d <= radius / max(self.zoom, 0.5) * 1.0 + 4 and (best is None or d < best[2]):
                    best = (n, side, d)
        return best[:2] if best else (None, None)

    def wire_pts(self, w):
        a, b = self.m.nodes.get(w.src), self.m.nodes.get(w.dst)
        if not a or not b:
            return None
        return _bezier_pts(*self.sock(a, "out"), *self.sock(b, "in"))

    def wire_at(self, wx, wy, tol=7):
        for w in self.m.wires:
            p = self.wire_pts(w)
            if not p:
                continue
            for i in range(41):
                x, y = _bez_at(p, i / 40)
                if math.hypot(x - wx, y - wy) < tol / self.zoom:
                    return w
        return None

    def frame_all(self):
        ns = list(self.m.nodes.values())
        if not ns:
            return
        ps = [self.pos(n) for n in ns]
        x0 = min(p[0] for p in ps) - 40
        y0 = min(p[1] for p in ps) - 40
        x1 = max(p[0] for p in ps) + W + 40
        y1 = max(self.pos(n)[1] + node_h(n) for n in ns) + 40
        vw, vh = max(self.get_width(), 200), max(self.get_height(), 200)
        self.zoom = max(0.35, min(1.4, vw / (x1 - x0), vh / (y1 - y0)))
        self.ox = (vw - (x1 - x0) * self.zoom) / 2 - x0 * self.zoom
        self.oy = (vh - (y1 - y0) * self.zoom) / 2 - y0 * self.zoom
        self._save_view()
        self.queue_draw()

    def _reframe_if_hidden(self, fresh):
        vw, vh = self.get_width(), self.get_height()
        still = [p for p in fresh if any(list(self.pos(n)) == list(p) for n in self.m.nodes.values())]
        off = any(not (0 <= sx and sx + W * self.zoom <= vw and 0 <= sy and sy + H * self.zoom <= vh)
                  for sx, sy in (self.to_screen(x, y) for x, y in still))
        if off and not self.drag and vw > 1:
            self.frame_all()
        return False

    def auto_arrange(self):
        self.m.config["positions"].clear()
        self.auto_pos.clear()
        self.m.save()
        self.frame_all()

    def _save_view(self):
        self.m.config["view"] = [self.ox, self.oy, self.zoom]
        self.m.save()

    # ------------------------------------------------------------ input
    def _mods(self, g):
        return g.get_current_event_state()

    def _l_pressed(self, g, n_press, x, y):
        self.grab_focus()
        if n_press == 2:
            wx, wy = self.to_world(x, y)
            n = self.node_at(wx, wy)
            if n and is_boost(n):
                nx, ny = self.pos(n)
                if self._boost_at(n, wx - nx, wy - ny):
                    self.m.history.cancel()
                    self.drag = None
                    self.m.history.begin()
                    self.m.set_eq_gain(n.key, 0, 0)
                    self.m.history.commit(f"Reset {n.title} to 0 dB", changed="auto")
                    return
            elif n and n.kind == "eq":
                nx, ny = self.pos(n)
                band = self._eq_band_at(n, wx - nx, wy - ny)
                if band is not None:
                    self.m.history.cancel()     # the press already began a band drag
                    if self.drag and self.drag.get("mode") == "eq":
                        self.drag = None
                    self.m.history.begin()
                    self.m.set_eq_gain(n.key, band, 0)
                    self.m.history.commit(f"Reset EQ {EQ_LABELS[band]} on {n.title}", changed="auto")
                    return
            if n and n.kind == "bt" and not n.connected:
                self.m.bt_toggle(n.key)

    def _l_begin(self, g, x, y):
        self.grab_focus()
        wx, wy = self.to_world(x, y)
        mods = self._mods(g)
        shift = bool(mods & Gdk.ModifierType.SHIFT_MASK)
        ctrl = bool(mods & Gdk.ModifierType.CONTROL_MASK)
        self.pointer = (x, y)
        n, side = self.socket_at(wx, wy)
        if n and side == "out":
            self.drag = {"mode": "wire", "from": n, "side": "out", "shift": shift}
            return
        if n and side == "in":
            ws = self.m.wires_to(n.key)
            if ws and n.kind != "recorder":
                w = ws[-1]
                self.drag = {"mode": "wire", "from": self.m.nodes[w.src], "side": "out",
                             "pickup": w, "shift": shift}
            else:
                self.drag = {"mode": "wire", "from": n, "side": "in", "shift": shift}
            self.queue_draw()
            return
        n = self.node_at(wx, wy)
        if n:
            self.selected = n.key
            nx, ny = self.pos(n)
            lx, ly = wx - nx, wy - ny
            sx, sy, sw, sh = SLIDER
            if n.volume is not None and sx <= lx <= sx + sw and sy <= ly <= sy + sh:
                self.m.history.begin()
                self.drag = {"mode": "volume", "node": n}
                self._set_vol_from(n, lx)
                return
            if n.volume is not None and W - 34 <= lx <= W - 4 and ly <= HEAD:
                self.drag = {"mode": "mute", "node": n}
                return
            if self._boost_at(n, lx, ly):
                self.m.history.begin()
                self.drag = {"mode": "boost", "node": n}
                self._set_boost_from(n, lx)
                return
            btn = self._eq_button_at(n, lx, ly)
            if btn:
                self.drag = {"mode": "button", "node": n, "button": btn}
                self.queue_draw()
                return
            band = self._eq_band_at(n, lx, ly)
            if band is not None:
                self.m.history.begin()
                # gains change on drag, not on press, so a double-click can reset cleanly
                self.drag = {"mode": "eq", "node": n, "band": band}
                return
            self.m.history.begin()
            self.drag = {"mode": "move", "node": n, "start": (nx, ny)}
            self.queue_draw()
            return
        self.selected = None
        if ctrl:
            self.drag = {"mode": "cut", "pts": [(wx, wy)]}
        else:
            self._start_pan(x, y)
        self.queue_draw()

    def _boost_at(self, n, lx, ly):
        if not is_boost(n):
            return False
        bx, by, bw, bh = BOOST_AREA
        return bx <= lx <= bx + bw and by - 4 <= ly <= by + bh + 4

    def _set_boost_from(self, n, lx):
        bx, _, bw, _ = BOOST_AREA
        self.m.set_eq_gain(n.key, 0, max(0.0, min(1.0, (lx - bx) / bw)) * BOOST_MAX_DB)

    def _eq_button_at(self, n, lx, ly):
        if n.kind != "eq" or is_boost(n):
            return None
        by, bh = EQ_BTNS
        if not by <= ly <= by + bh:
            return None
        for name, bx, bw in eq_buttons():
            if bx <= lx <= bx + bw:
                return name
        return None

    def _eq_band_at(self, n, lx, ly):
        if n.kind != "eq" or is_boost(n):
            return None
        ex, ey, ew, eh = EQ_AREA
        if not (ex <= lx <= ex + ew and ey <= ly <= ey + eh + 14):
            return None
        return max(0, min(9, int((lx - ex) / (ew / 10))))

    def _set_band_from(self, n, band, ly):
        ex, ey, ew, eh = EQ_AREA
        frac = 1 - (ly - ey) / eh           # 1 = top (+12), 0 = bottom (-12)
        self.m.set_eq_gain(n.key, band, (max(0.0, min(1.0, frac)) * 2 - 1) * EQ_MAX)

    def _set_vol_from(self, n, lx):
        sx, _, sw, _ = SLIDER
        v = max(0.0, min(1.0, (lx - sx) / sw))
        self.m.set_volume(n.key, v)

    def _l_update(self, g, dx, dy):
        ok, sx, sy = g.get_start_point()
        x, y = sx + dx, sy + dy
        self.pointer = (x, y)
        d = self.drag
        if not d:
            return
        wx, wy = self.to_world(x, y)
        if d["mode"] == "move":
            n = d["node"]
            nx, ny = d["start"][0] + dx / self.zoom, d["start"][1] + dy / self.zoom
            self.m.config["positions"][self.pos_key(n)] = [round(nx), round(ny)]
        elif d["mode"] == "volume":
            nx, _ = self.pos(d["node"])
            self._set_vol_from(d["node"], wx - nx)
        elif d["mode"] == "boost":
            nx, _ = self.pos(d["node"])
            self._set_boost_from(d["node"], wx - nx)
        elif d["mode"] == "eq":
            _, ny = self.pos(d["node"])
            self._set_band_from(d["node"], d["band"], wy - ny)
        elif d["mode"] == "pan":
            self._pan_update(g, dx, dy)
        elif d["mode"] == "cut":
            d["pts"].append((wx, wy))
        elif d["mode"] == "wire":
            d["target"] = self._drop_target(d, wx, wy)
        self.queue_draw()

    def _drop_target(self, d, wx, wy):
        n, side = self.socket_at(wx, wy, radius=26)
        want = "in" if d["side"] == "out" else "out"
        if n is None or side != want:
            n = self.node_at(wx, wy, pad=10)
        if not n or n is d["from"]:
            return None
        src, dst = (d["from"], n) if want == "in" else (n, d["from"])
        return n if self.m.can_link(src, dst) else None

    def _l_end(self, g, dx, dy):
        d, self.drag = self.drag, None
        if not d:
            return
        moved = math.hypot(dx, dy) > 4
        if d["mode"] == "move":
            self.m.touch(d["node"].key)
            if moved:
                self.m.save()
            self.m.history.commit(f"Move {d['node'].title}", changed=moved)
        elif d["mode"] == "volume":
            self.m.history.commit(f"Volume of {d['node'].title}", changed="auto")
        elif d["mode"] == "boost":
            self.m.history.commit(f"Boost on {d['node'].title}", changed="auto")
        elif d["mode"] == "eq":
            from .eq import LABELS
            self.m.history.commit(f"EQ {LABELS[d['band']]} on {d['node'].title}", changed="auto")
        elif d["mode"] == "button" and not moved:
            n = d["node"]
            if d["button"] == "reset":
                self.m.set_eq_preset(n.key, [0] * 10, label=f"Reset {n.title}")
            else:
                ok, sx, sy = g.get_start_point()
                self.on_menu("eq-presets", n.key, sx, sy)
        elif d["mode"] == "mute" and not moved:
            self.m.toggle_mute(d["node"].key)
        elif d["mode"] == "pan":
            self._end_pan()
        elif d["mode"] == "cut":
            self._apply_cut(d["pts"])
        elif d["mode"] == "wire":
            self._finish_wire(d)
        self.queue_draw()

    def _finish_wire(self, d):
        tgt = d.get("target")
        src = d["from"]
        if d["side"] == "in":
            if tgt:
                self.m.wire(tgt.key, src.key, add=d["shift"] or (tgt.saved_routes and tgt.kind != "app"))
            return
        pick = d.get("pickup")
        if pick:
            if tgt is None:
                self.m.disconnect(pick.src, pick.dst)
            elif tgt.key != pick.dst:
                self.m.reroute(pick.src, pick.dst, tgt.key)
            return
        if tgt:
            self.m.wire(src.key, tgt.key, add=d["shift"] or (src.saved_routes and src.kind != "app"))

    def _apply_cut(self, pts):
        if len(pts) < 2:
            return
        cut = []
        for w in self.m.wires:
            p = self.wire_pts(w)
            if not p:
                continue
            curve = [_bez_at(p, i / 30) for i in range(31)]
            hit = any(_seg_cross(curve[i], curve[i + 1], pts[j], pts[j + 1])
                      for i in range(30) for j in range(len(pts) - 1))
            if hit:
                cut.append(w)
        for w in cut:
            self.m.disconnect(w.src, w.dst)

    def _start_pan(self, x, y):
        self.drag = {"mode": "pan", "o": (self.ox, self.oy)}

    def _pan_update(self, g, dx, dy):
        d = self.drag
        if d and d["mode"] == "pan":
            self.ox, self.oy = d["o"][0] + dx, d["o"][1] + dy
            self.queue_draw()

    def _end_pan(self):
        self.drag = None
        self._save_view()

    def _r_begin(self, g, x, y):
        self.grab_focus()
        wx, wy = self.to_world(x, y)
        if self._mods(g) & Gdk.ModifierType.CONTROL_MASK:
            self.drag = {"mode": "cut", "pts": [(wx, wy)]}
        else:
            self.drag = {"mode": "rclick", "at": (x, y)}

    def _r_update(self, g, dx, dy):
        d = self.drag
        if d and d["mode"] == "cut":
            ok, sx, sy = g.get_start_point()
            d["pts"].append(self.to_world(sx + dx, sy + dy))
            self.queue_draw()

    def _r_end(self, g, dx, dy):
        d, self.drag = self.drag, None
        if not d:
            return
        if d["mode"] == "cut":
            self._apply_cut(d["pts"])
        elif d["mode"] == "rclick" and math.hypot(dx, dy) < 6:
            x, y = d["at"]
            wx, wy = self.to_world(x, y)
            n = self.node_at(wx, wy)
            if n:
                self.selected = n.key
                self.on_menu("node", n.key, x, y)
            else:
                w = self.wire_at(wx, wy)
                self.on_menu("wire" if w else "canvas", w, x, y)
        self.queue_draw()

    def _motion(self, c, x, y):
        self.pointer = (x, y)
        wx, wy = self.to_world(x, y)
        n, side = self.socket_at(wx, wy)
        h = (n.key, side) if n else None
        if not h:
            nn = self.node_at(wx, wy)
            h = (nn.key, None) if nn else None
        if h != self.hover:
            self.hover = h
            self.queue_draw()

    def _zoom_at(self, x, y, factor):
        nz = max(0.3, min(2.5, self.zoom * factor))
        f = nz / self.zoom
        self.ox = x - (x - self.ox) * f
        self.oy = y - (y - self.oy) * f
        self.zoom = nz
        self.queue_draw()

    def _scroll(self, c, dx, dy):
        x, y = self.pointer
        ctrl = c.get_current_event_state() & Gdk.ModifierType.CONTROL_MASK
        if c.get_unit() == Gdk.ScrollUnit.WHEEL or ctrl:
            self._zoom_at(x, y, 1.1 ** (-dy if c.get_unit() == Gdk.ScrollUnit.WHEEL else -dy / 10))
        else:
            self.ox -= dx
            self.oy -= dy
            self.queue_draw()
        GLib.timeout_add(500, lambda: (self._save_view(), False)[1])
        return True

    def _zoom_begin(self, g, seq):
        self._z0 = self.zoom

    def _zoom_changed(self, g, scale):
        ok, cx, cy = g.get_bounding_box_center()
        self._zoom_at(cx, cy, (self._z0 * scale) / self.zoom)

    def _on_tick(self, widget, clock):
        if (any(w.active for w in self.m.wires) or any(n.connecting for n in self.m.nodes.values())
                or any(v > 0.001 for v in self._meter_disp.values())):
            # animate at ~30 fps, not at the monitor's rate (165 Hz here): a full
            # redraw every frame kept the main thread busy and made the app lag
            ft = clock.get_frame_time()
            if ft - self._anim_t >= ANIM_US:
                self._anim_t = ft
                self._phase = ft / 1e6
                self.queue_draw()
        return True

    # ------------------------------------------------------------ drawing
    def _on_drop(self, target, value, x, y):
        if not self.on_drop:
            return False
        wx, wy = self.to_world(x, y)
        return bool(self.on_drop(value, wx - W / 2, wy - 15))

    def _icon(self, name, px):
        key = (name, px)
        if key not in self._icons and name and name.startswith("/"):
            try:
                self._icons[key] = Gtk.IconPaintable.new_for_file(Gio.File.new_for_path(name), px,
                                                                 self.get_scale_factor())
            except Exception:
                self._icons[key] = None
            return self._icons[key]
        if key not in self._icons:
            theme = Gtk.IconTheme.get_for_display(self.get_display())
            # (with a fallback list GTK may pick the symbolic fallback over a
            # full-colour app icon, so only fall back when the name is missing)
            names = [name] if name and theme.has_icon(name) else ["audio-x-generic-symbolic"]
            self._icons[key] = theme.lookup_icon(names[0], names[1:], px, self.get_scale_factor(),
                                                 Gtk.TextDirection.NONE, 0)
        return self._icons[key]

    def _layout(self, cr, text, size, bold=False, width=None):
        # layouts are cached: shaping text every frame was a big part of each redraw
        k = (text, size, bold, width)
        lay = self._layouts.get(k)
        if lay is not None:
            return lay
        if len(self._layouts) > 600:
            self._layouts.clear()
        lay = self._layouts[k] = self._make_layout(text, size, bold, width)
        return lay

    def _make_layout(self, text, size, bold, width):
        lay = self.create_pango_layout(None)
        fd = self.get_pango_context().get_font_description().copy()
        fd.set_absolute_size(size * Pango.SCALE)
        if bold:
            fd.set_weight(Pango.Weight.BOLD)
        lay.set_font_description(fd)
        lay.set_text(text, -1)
        if width:
            lay.set_width(int(width * Pango.SCALE))
            lay.set_ellipsize(Pango.EllipsizeMode.END)
        return lay

    def do_snapshot(self, snap):
        vw, vh = self.get_width(), self.get_height()
        font = (self.get_pango_context().get_font_description().to_string(), self.get_scale_factor())
        if font != getattr(self, "_layout_font", None):
            self._layout_font, self._layouts = font, {}
        self.layout()
        if self.need_frame and vw > 300 and vh > 200 and len(self.m.nodes) > 1:
            self.need_frame = False
            GLib.idle_add(lambda: (self.frame_all(), False)[1])
        now = time.monotonic()
        self._meter_dt, self._meter_t = min(0.2, now - self._meter_t), now
        if self._fresh:
            fresh, self._fresh = self._fresh, []
            # wait a moment: short-lived streams (a quick recording) shouldn't yank the view
            GLib.timeout_add(1500, self._reframe_if_hidden, fresh)
        snap.push_clip(Graphene.Rect().init(0, 0, vw, vh))
        cr = Pen(snap, self)
        self._draw_bg(cr, vw, vh)
        cr.save()
        cr.translate(self.ox, self.oy)
        cr.scale(self.zoom, self.zoom)
        hot = self.selected or (self.hover[0] if self.hover else None)
        for w in self.m.wires:
            if self.drag and self.drag.get("pickup") is w:
                continue
            self._draw_wire(cr, w, hot)
        self._node_cache_used = set()
        for n in self.ordered_nodes():
            self._draw_node(cr, n)
        for k in set(self._node_cache) - self._node_cache_used:
            del self._node_cache[k]
        cr.restore()

        # icons on top of headers
        for n in self.ordered_nodes():
            x, y = self.pos(n)
            px = max(8, int(round(18 * self.zoom)))
            sx, sy = self.to_screen(x + 9, y + 6)
            icon = self._icon(n.icon, px)
            if not icon:
                continue
            snap.save()
            snap.translate(Graphene.Point().init(sx, sy))
            if n.icon.endswith("-symbolic"):
                c = Gdk.RGBA()
                c.parse("rgba(255,255,255,0.92)")
                try:
                    icon.snapshot_symbolic(snap, px, px, [c])
                except Exception:
                    icon.snapshot(snap, px, px)
            else:
                icon.snapshot(snap, px, px)
            snap.restore()

        cr.save()
        cr.translate(self.ox, self.oy)
        cr.scale(self.zoom, self.zoom)
        self._draw_overlay(cr)
        cr.restore()
        snap.pop()

    def _draw_bg(self, cr, vw, vh):
        key = (vw, vh, self.ox, self.oy, self.zoom)
        if self._bg_cache[0] != key:
            sub = Gtk.Snapshot()
            self._draw_grid(Pen(sub, self), vw, vh)
            self._bg_cache = (key, sub.to_node())
        if self._bg_cache[1] is not None:
            cr.s.append_node(self._bg_cache[1])

    def _draw_grid(self, cr, vw, vh):
        cr.set_source_rgb(0.114, 0.114, 0.114)
        cr.paint()
        step = 25 * self.zoom
        if step < 8:
            return
        for big, col in ((False, 0.145), (True, 0.17)):
            s = step * (5 if big else 1)
            cr.set_source_rgb(col, col, col)
            cr.set_line_width(1)
            # 1 px colour rectangles: native GPU nodes, unlike stroked paths
            x = self.ox % s
            while x < vw:
                cr.rectangle(int(x), 0, 1, vh)
                cr.fill()
                x += s
            y = self.oy % s
            while y < vh:
                cr.rectangle(0, int(y), vw, 1)
                cr.fill()
                y += s

    def _draw_wire(self, cr, w, hot):
        p = self.wire_pts(w)
        if not p:
            return
        is_hot = hot in (w.src, w.dst)
        (x0, y0), (x1, y1), (x2, y2), (x3, y3) = p
        cr.move_to(x0, y0)
        cr.curve_to(x1, y1, x2, y2, x3, y3)
        cr.set_source_rgba(0, 0, 0, 0.5)
        cr.set_line_width(5)
        cr.stroke_preserve()
        if w.dashed:
            cr.set_dash([7, 6], -self._phase * 30)
        if is_hot:
            _rgb(cr, SELECT_COL)
        elif w.active:
            cr.set_source_rgb(0.86, 0.86, 0.86)
        else:
            cr.set_source_rgb(0.52, 0.52, 0.52)
        cr.set_line_width(2.6 if (w.active or is_hot) else 2)
        cr.stroke()
        cr.set_dash([])
        if w.active and not w.dashed:
            # little pulses travelling along the wire while audio plays
            for k in range(3):
                t = ((self._phase * 0.6) + k / 3) % 1.0
                x, y = _bez_at(p, t)
                cr.arc(x, y, 3, 0, 2 * math.pi)
                cr.set_source_rgba(1, 1, 1, 0.75)
                cr.fill()

    def _draw_node(self, cr, n):
        """A block's static look is drawn once into a render node and reused every
        frame until something it shows changes; only the level meter is per-frame."""
        x, y = self.pos(n)
        drag = self.drag
        sel = self.selected == n.key
        target = bool(drag and drag.get("mode") == "wire" and drag.get("target") is n)
        hov = self.hover[1] if self.hover and self.hover[0] == n.key else None
        btn = drag.get("button") if drag and drag.get("mode") == "button" and drag.get("node") is n else None
        key = (n.kind, n.title, n.subtitle, None if n.volume is None else round(n.volume, 3), n.muted,
               n.is_default, n.live, n.active, getattr(n, "connected", None), getattr(n, "connecting", None),
               tuple(getattr(n, "gains", None) or ()), getattr(n, "boost", False), n.has_in, n.has_out,
               sel, target, hov, btn, getattr(self, "_layout_font", None))
        c = self._node_cache.get(n.key)
        if c is None or c[0] != key:
            sub = Gtk.Snapshot()
            self._draw_node_body(Pen(sub, self), n, sel, target)
            c = self._node_cache[n.key] = (key, sub.to_node())
        self._node_cache_used.add(n.key)
        if c[1] is not None:
            cr.s.save()
            cr.translate(x, y)
            cr.s.append_node(c[1])
            cr.s.restore()
        self._draw_meter(cr, n, x, y, not n.live)

    def _draw_node_body(self, cr, n, sel, target):
        """Everything of a block but its meter, drawn at (0, 0)."""
        x = y = 0
        ox, oy = self.pos(n)
        dim = not n.live

        # shadow
        NH = node_h(n)
        _rrect(cr, x + 2, y + 4, W, NH, 7)
        cr.set_source_rgba(0, 0, 0, 0.35)
        cr.fill()
        # body
        _rrect(cr, x, y, W, NH, 7)
        cr.set_source_rgba(0.19, 0.19, 0.19, 0.6 if dim else 0.97)
        cr.fill()
        # header
        _rrect(cr, x, y, W, HEAD, 7, top_only=True)
        _rgb(cr, HEADER_COL[n.kind], 0.45 if dim else 1)
        cr.fill()
        # outline
        _rrect(cr, x, y, W, NH, 7)
        if sel or target:
            _rgb(cr, SELECT_COL)
            cr.set_line_width(2)
        else:
            cr.set_source_rgb(0.08, 0.08, 0.08)
            cr.set_line_width(1.2)
        cr.stroke()

        # title
        lay = self._layout(cr, n.title, 13, bold=True, width=W - 70)
        cr.move_to(x + 34, y + 6)
        cr.set_source_rgba(1, 1, 1, 0.6 if dim else 0.95)
        cr.show_layout(lay)

        # default marker / mute glyph
        if n.volume is not None:
            self._draw_speaker(cr, x + W - 26, y + 8, n.muted)
        if n.is_default:
            cr.arc(x + W - 36, y + HEAD / 2, 3.5, 0, 2 * math.pi)
            _rgb(cr, SELECT_COL)
            cr.fill()

        # subtitle row
        sub = n.subtitle or ""
        if n.kind == "stream":
            sub = (sub or "Audio") + ("" if n.active else "  · idle")
        elif n.is_default:
            sub = (sub + " · default").strip(" ·")
        lay = self._layout(cr, sub, 11.5, width=W - 36)
        cr.move_to(x + 18, y + HEAD + 10)
        cr.set_source_rgba(0.8, 0.8, 0.8, 0.5 if dim else 0.85)
        cr.show_layout(lay)

        # volume slider
        sx, sy, sw, sh = SLIDER
        _rrect(cr, x + sx, y + sy, sw, sh, 5)
        cr.set_source_rgb(*((0.33,) * 3 if not dim else (0.25,) * 3))
        cr.fill()
        if n.volume is not None:
            frac = max(0.0, min(1.0, n.volume))
            if frac > 0:
                cr.save()
                _rrect(cr, x + sx, y + sy, sw, sh, 5)
                cr.clip()
                cr.rectangle(x + sx, y + sy, sw * frac, sh)
                _rgb(cr, (0.4, 0.4, 0.4) if n.muted else ACCENT)
                cr.fill()
                cr.restore()
            label = "Muted" if n.muted else f"Volume  {round(n.volume * 100)}%"
        elif n.kind == "bt" and not n.connected:
            label = "Connecting…" if n.connecting else "Double-click or wire to connect"
        else:
            label = "—"
        lay = self._layout(cr, label, 11)
        _, lr = lay.get_pixel_extents()
        cr.move_to(x + sx + (sw - lr.width) / 2, y + sy + (sh - lr.height) / 2 - 1)
        cr.set_source_rgba(1, 1, 1, 0.5 if dim else 0.9)
        cr.show_layout(lay)

        if is_boost(n):
            self._draw_boost(cr, n, x, y, dim)
        elif n.kind == "eq":
            self._draw_eq(cr, n, x, y, dim)

        # sockets
        for side, ok in (("in", n.has_in), ("out", n.has_out)):
            if not ok:
                continue
            sx2, sy2 = self.sock(n, side)
            sx2, sy2 = sx2 - ox, sy2 - oy
            hov = self.hover == (n.key, side)
            cr.arc(sx2, sy2, SOCK_R + (1.5 if hov else 0), 0, 2 * math.pi)
            _rgb(cr, SOCKET_COL, 0.55 if dim else 1)
            cr.fill_preserve()
            cr.set_source_rgb(0.08, 0.08, 0.08)
            cr.set_line_width(1.4)
            cr.stroke()

    def _draw_meter(self, cr, n, x, y, dim):
        meters = self.m.meters
        if n.kind == "recorder" or not meters or not meters.enabled or n.meter_id is None:
            return
        target = meters.level(n.meter_id)
        shown = self._meter_disp.get(n.key, 0.0)
        # fast attack, ~1.2 s fall from full scale
        shown = target if target >= shown else max(target, shown - self._meter_dt / 1.2)
        self._meter_disp[n.key] = shown
        mx, my, mw, mh = METER
        _rrect(cr, x + mx, y + my, mw, mh, 2)
        cr.set_source_rgba(0, 0, 0, 0.35)
        cr.fill()
        if shown <= 0.002:
            return
        # green to -12 dB, amber to -3 dB, red above
        for lo, hi, col in ((0.0, 0.8, (0.35, 0.78, 0.35)), (0.8, 0.95, (0.90, 0.75, 0.20)),
                            (0.95, 1.0, (0.92, 0.30, 0.25))):
            if shown <= lo:
                break
            seg = min(shown, hi) - lo
            cr.rectangle(x + mx + mw * lo, y + my, mw * seg, mh)
            _rgb(cr, col, 0.5 if dim else 0.95)
            cr.fill()

    def _draw_boost(self, cr, n, x, y, dim):
        bx, by, bw, bh = BOOST_AREA
        bx, by = x + bx, y + by
        db = (getattr(n, "gains", None) or [0])[0]
        frac = max(0.0, min(1.0, db / BOOST_MAX_DB))
        _rrect(cr, bx, by, bw, bh, 5)
        cr.set_source_rgba(0, 0, 0, 0.3)
        cr.fill()
        if frac > 0:
            _rrect(cr, bx, by, max(10.0, bw * frac), bh, 5)
            # turns warmer as the boost gets large enough to clip easily
            col = (0.38, 0.70, 0.82) if db <= 12 else (0.85, 0.55, 0.25)
            _rgb(cr, col, 0.45 if dim else 0.85)
            cr.fill()
        lay = self._layout(cr, f"Boost +{db:g} dB  (×{10 ** (db / 20):.1f})", 10.5)
        _, lr = lay.get_pixel_extents()
        cr.move_to(bx + (bw - lr.width) / 2, by + (bh - lr.height) / 2 - 1)
        cr.set_source_rgba(1, 1, 1, 0.5 if dim else 0.95)
        cr.show_layout(lay)

    def _draw_eq(self, cr, n, x, y, dim):
        ex, ey, ew, eh = EQ_AREA
        ex, ey = x + ex, y + ey
        _rrect(cr, ex - 2, ey - 4, ew + 4, eh + 22, 5)
        cr.set_source_rgba(0, 0, 0, 0.25)
        cr.fill()
        mid = ey + eh / 2
        cr.set_source_rgba(1, 1, 1, 0.18)
        cr.set_line_width(1)
        cr.move_to(ex, mid)
        cr.line_to(ex + ew, mid)
        cr.stroke()
        bw = ew / 10
        gains = getattr(n, "gains", [0] * 10)
        pts = []
        for i, g in enumerate(gains):
            cx = ex + bw * i + bw / 2
            gy = mid - (g / EQ_MAX) * (eh / 2)
            cr.rectangle(cx - bw * 0.3, min(mid, gy), bw * 0.6, max(1.0, abs(gy - mid)))
            _rgb(cr, (0.38, 0.70, 0.82) if g >= 0 else (0.30, 0.50, 0.70), 0.45 if dim else 0.9)
            cr.fill()
            cr.arc(cx, gy, 3.2, 0, 2 * math.pi)
            cr.set_source_rgba(1, 1, 1, 0.5 if dim else 0.95)
            cr.fill()
            pts.append((cx, gy))
            lay = self._layout(cr, EQ_LABELS[i], 8.5)
            _, lr = lay.get_pixel_extents()
            cr.move_to(cx - lr.width / 2, ey + eh + 3)
            cr.set_source_rgba(1, 1, 1, 0.55)
            cr.show_layout(lay)
        # a smooth curve through the band points
        cr.move_to(*pts[0])
        for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
            cr.curve_to((x0 + x1) / 2, y0, (x0 + x1) / 2, y1, x1, y1)
        cr.set_source_rgba(1, 1, 1, 0.35)
        cr.set_line_width(1.3)
        cr.stroke()
        by, bh = EQ_BTNS
        pressed = self.drag and self.drag.get("mode") == "button" and self.drag.get("node") is n
        flat = all(g == 0 for g in gains)
        for name, bx, bw in eq_buttons():
            down = pressed and self.drag.get("button") == name
            _rrect(cr, x + bx, y + by, bw, bh, 5)
            cr.set_source_rgb(*((0.22,) * 3 if down else (0.33,) * 3))
            cr.fill()
            text = "Reset" if name == "reset" else "Presets ▾"
            lay = self._layout(cr, text, 10.5)
            _, lr = lay.get_pixel_extents()
            cr.move_to(x + bx + (bw - lr.width) / 2, y + by + (bh - lr.height) / 2 - 1)
            cr.set_source_rgba(1, 1, 1, 0.4 if (name == "reset" and flat) or dim else 0.9)
            cr.show_layout(lay)
        for lbl, yy in (("+12", ey), ("-12", ey + eh - 9)):
            lay = self._layout(cr, lbl, 7.5)
            cr.move_to(ex + ew - 18, yy)
            cr.set_source_rgba(1, 1, 1, 0.3)
            cr.show_layout(lay)

    def _draw_speaker(self, cr, x, y, muted):
        cr.save()
        cr.set_source_rgba(1, 1, 1, 0.85)
        cr.move_to(x, y + 5)
        cr.line_to(x + 4, y + 5)
        cr.line_to(x + 9, y + 1)
        cr.line_to(x + 9, y + 13)
        cr.line_to(x + 4, y + 9)
        cr.line_to(x, y + 9)
        cr.close_path()
        cr.fill()
        cr.set_line_width(1.6)
        if muted:
            cr.move_to(x + 12, y + 4)
            cr.line_to(x + 18, y + 10)
            cr.move_to(x + 18, y + 4)
            cr.line_to(x + 12, y + 10)
        else:
            cr.arc(x + 9, y + 7, 5, -0.8, 0.8)
            cr.new_sub_path()
            cr.arc(x + 9, y + 7, 9, -0.8, 0.8)
        cr.stroke()
        cr.restore()

    def _draw_overlay(self, cr):
        d = self.drag
        if not d:
            return
        if d["mode"] == "wire":
            src = d["from"]
            px, py = self.to_world(*self.pointer)
            tgt = d.get("target")
            if d["side"] == "out":
                a = self.sock(src, "out")
                b = self.sock(tgt, "in") if tgt else (px, py)
            else:
                a = self.sock(tgt, "out") if tgt else (px, py)
                b = self.sock(src, "in")
            p = _bezier_pts(*a, *b)
            cr.move_to(*p[0])
            cr.curve_to(*p[1], *p[2], *p[3])
            cr.set_source_rgba(0, 0, 0, 0.5)
            cr.set_line_width(5)
            cr.stroke_preserve()
            _rgb(cr, SELECT_COL if tgt else (0.9, 0.9, 0.9))
            cr.set_line_width(2.6)
            cr.stroke()
            if d.get("pickup") and not tgt:
                lay = self._layout(cr, "release to disconnect", 11)
                cr.move_to(px + 12, py + 8)
                cr.set_source_rgba(1, 1, 1, 0.7)
                cr.show_layout(lay)
            elif d.get("shift") and tgt:
                lay = self._layout(cr, "+ also send here", 11)
                cr.move_to(px + 12, py + 8)
                cr.set_source_rgba(1, 1, 1, 0.7)
                cr.show_layout(lay)
        elif d["mode"] == "cut" and len(d["pts"]) > 1:
            cr.move_to(*d["pts"][0])
            for p in d["pts"][1:]:
                cr.line_to(*p)
            cr.set_dash([5, 4])
            cr.set_source_rgba(1, 0.4, 0.3, 0.9)
            cr.set_line_width(1.6 / self.zoom)
            cr.stroke()
            cr.set_dash([])
