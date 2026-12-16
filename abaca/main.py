"""Abaca: route app audio to outputs by dragging wires between nodes."""

import os
import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402

from . import pins as pinmod  # noqa: E402
from .bluez import Bluez  # noqa: E402
from .eq import PRESETS as EQ_PRESETS  # noqa: E402
from .canvas import Canvas  # noqa: E402
from .model import Model  # noqa: E402
from .pwgraph import PwGraph  # noqa: E402
from .meters import Meters  # noqa: E402
from .tabs import TabTracker  # noqa: E402

APP_ID = os.environ.get("ABACA_APP_ID", "io.github.nixntric.Abaca")  # override for testing
AUTOSTART = os.path.join(GLib.get_user_config_dir(), "autostart", "abaca.desktop")
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

HELP = """<b>Wires</b>
• Drag from an app's yellow socket to an output to send it there (moves it).
• <b>Shift</b>+drag to send it to another output as well.
• Drag the end of a wire off an output to move it; drop it on empty space to disconnect.
• <b>Ctrl</b>+drag across wires (left or right button) to cut them.
• Right-click a wire, node or the background for more.

<b>Buses</b>
A bus is a junction: wire apps into it, then wire it to one or more outputs. \
Plain drags from a bus add outputs instead of replacing them. Abaca remembers \
bus wiring and puts it back when a device reconnects.

<b>Equalizers</b>
Add → Equalizer (Shift+E) makes a bus with a 10-band EQ. Wire apps into it \
and wire it to outputs, then drag the bars up or down (±12 dB). Right-click \
it for presets. Double-click a bar to reset it.

<b>Volume boosters</b>
Add → Volume booster (Shift+B) makes a bus that turns sound up past 100%, \
up to +24 dB. Wire a quiet app into it and wire it to an output, then drag \
its Boost bar. Very loud boosts clip (distort) on loud parts; the bar turns \
orange above +12 dB. Double-click the bar to reset it to 0 dB.

<b>Level bars</b>
The thin bar under each block's subtitle shows the sound passing through it \
right now. Meters only watch, they never switch a device or mic on.

<b>Mics and virtual mics</b>
Your microphones are the red nodes on the left. A virtual mic (Add → Virtual \
mic, or Shift+M) is a fake microphone that other apps such as Discord, OBS or \
Zoom can pick. Wire a real mic, an app or a bus into it to send that sound to \
them. Wiring an app into a virtual mic adds a copy, so you still hear it. \
Mic wiring is saved like bus wiring.

Apps that are recording (a call, OBS…) appear on the far right with a wire \
from the mic they listen to. Drag from a mic or virtual mic onto one, or drag \
backwards from its socket to a mic, to switch what it records.

<b>App and website blocks</b>
Every app and website that plays gets a block (two tabs on a site = two \
blocks). Wired blocks stay until deleted; unwired ones go 3 minutes after they stop. When it plays again it comes back into the \
same block, wired the same way. Add → App or website (Shift+S) makes one ahead \
of time. A new block starts wired where that site/app last played; Delete keeps \
that memory, right-click → Forget clears it. Wire a mic into a block to choose \
what a calling app (Signal, Discord…) records.

<b>Bluetooth</b>
Paired speakers show even when off. Wire to one (or double-click it) to connect.

<b>Undo</b>
Ctrl+Z undoes, Ctrl+Shift+Z (or Ctrl+Y) redoes. The clock button lists every \
step since Abaca opened; click one to jump straight there.

<b>Moving around</b>
Drag empty space or middle-drag to pan. Touchpad scroll pans, pinch or \
Ctrl+scroll zooms; a mouse wheel zooms. <b>Home</b> frames everything, \
<b>Shift+A</b> adds a bus, <b>Shift+M</b> a virtual mic, <b>Delete</b> removes the selected one.

An app with no wires is silent. Closing the window keeps Abaca running so \
bus routes stay in place; use Quit in the menu to stop it."""


class Window(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Abaca")
        self.app = app
        self.set_default_size(1180, 720)
        m = app.model

        self.canvas = Canvas(m, self.show_menu)
        self.canvas.on_drop = self._on_drop
        self.toasts = Adw.ToastOverlay(child=self.canvas)
        m.connect("message", lambda _m, msg: self.toast(msg))

        header = Adw.HeaderBar()
        addm = Gio.Menu()
        addm.append("App or website  (Shift+S)", "win.add-pin")
        addm.append("Bus  (Shift+A)", "win.add-bus")
        addm.append("Equalizer  (Shift+E)", "win.add-eq")
        addm.append("Volume booster  (Shift+B)", "win.add-boost")
        addm.append("Virtual mic  (Shift+M)", "win.add-vmic")
        add = Gtk.MenuButton(menu_model=addm, tooltip_text="Add an app, bus, equalizer, volume booster or virtual mic")
        add.set_child(Adw.ButtonContent(icon_name="list-add-symbolic", label="Add"))
        header.pack_start(add)
        self.undo_btn = Gtk.Button(icon_name="edit-undo-symbolic", tooltip_text="Undo (Ctrl+Z)")
        self.undo_btn.connect("clicked", lambda *_: self.undo())
        self.redo_btn = Gtk.Button(icon_name="edit-redo-symbolic", tooltip_text="Redo (Ctrl+Shift+Z)")
        self.redo_btn.connect("clicked", lambda *_: self.redo())
        self.hist_btn = Gtk.MenuButton(icon_name="document-open-recent-symbolic", tooltip_text="History")
        self.hist_pop = Gtk.Popover()
        self.hist_pop.connect("show", lambda *_: self._fill_history())
        self.hist_btn.set_popover(self.hist_pop)
        ub = Gtk.Box(css_classes=["linked"])
        for b in (self.undo_btn, self.redo_btn, self.hist_btn):
            ub.append(b)
        header.pack_start(ub)
        m.history.listeners.append(self._history_changed)
        self._history_changed()
        fit = Gtk.Button(icon_name="zoom-fit-best-symbolic", tooltip_text="Frame all (Home)")
        fit.connect("clicked", lambda *_: self.canvas.frame_all())
        header.pack_start(fit)

        menu = Gio.Menu()
        menu.append("Tidy layout", "win.arrange")
        menu.append("Start at login", "app.autostart")
        menu.append("Help", "win.help")
        menu.append("Quit Abaca", "app.quit")
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu))

        tv = Adw.ToolbarView(content=self.toasts)
        tv.add_top_bar(header)
        self.set_content(tv)

        for name, cb in (("arrange", lambda *_: self.canvas.auto_arrange()),
                         ("add-bus", lambda *_: self.add_bus_dialog()),
                         ("add-pin", lambda *_: self.add_pin_dialog()),
                         ("add-vmic", lambda *_: self.add_vmic_dialog()),
                         ("add-eq", lambda *_: self.add_eq_dialog()),
                         ("add-boost", lambda *_: self.add_boost_dialog()),
                         ("help", lambda *_: self.show_help())):
            a = Gio.SimpleAction.new(name, None)
            a.connect("activate", cb)
            self.add_action(a)

        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._key)
        self.add_controller(keys)

        self.connect("close-request", self._on_close)
        # meters only run while the window is on screen
        self.connect("map", lambda *_: (app.model.meters.set_enabled(True), app.model.rebuild()))
        self.connect("unmap", lambda *_: app.model.meters.set_enabled(False))
        self._popover = None
        if not m.config.get("view"):
            self.canvas.need_frame = True     # fit everything once the window has its size

    # ------------------------------------------------------------ undo / redo
    def undo(self):
        label = self.app.model.history.undo()
        if label:
            self.toast(f"Undid: {label}")

    def redo(self):
        label = self.app.model.history.redo()
        if label:
            self.toast(f"Redid: {label}")

    def _history_changed(self):
        h = self.app.model.history
        self.undo_btn.set_sensitive(h.can_undo)
        self.redo_btn.set_sensitive(h.can_redo)
        self.undo_btn.set_tooltip_text(f"Undo {h.labels[h.cur - 1]} (Ctrl+Z)" if h.can_undo else "Nothing to undo")
        self.redo_btn.set_tooltip_text(f"Redo {h.labels[h.cur]} (Ctrl+Shift+Z)" if h.can_redo else "Nothing to redo")
        if self.hist_pop.get_visible():
            self._fill_history()

    def _fill_history(self):
        h = self.app.model.history
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, margin_top=6, margin_bottom=6,
                      margin_start=6, margin_end=6)
        box.append(Gtk.Label(label="History", css_classes=["heading"], xalign=0, margin_bottom=4,
                             margin_start=6))
        rows = ["Start (when Abaca opened)"] + h.labels
        lst = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        for i, text in enumerate(rows):
            b = Gtk.Button(has_frame=False)
            lab = Gtk.Label(label=("●  " if i == h.cur else "    ") + text, xalign=0,
                            ellipsize=3, width_chars=34, max_width_chars=48)
            if i > h.cur:
                lab.add_css_class("dim-label")     # undone steps you can redo
            if i == h.cur:
                lab.add_css_class("heading")
            b.set_child(lab)
            b.connect("clicked", lambda _b, i=i: (h.jump(i), self.hist_pop.popdown()))
            lst.append(b)
        sc = Gtk.ScrolledWindow(child=lst, propagate_natural_height=True, max_content_height=420,
                                hscrollbar_policy=Gtk.PolicyType.NEVER)
        box.append(sc)
        self.hist_pop.set_child(box)
        # keep the newest steps in view
        GLib.idle_add(lambda: (sc.get_vadjustment().set_value(sc.get_vadjustment().get_upper()), False)[1])

    def _on_close(self, *_):
        self.set_visible(False)
        return True

    def toast(self, msg):
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(msg), timeout=4))

    def _key(self, c, keyval, code, state):
        from gi.repository import Gdk
        name = Gdk.keyval_name(keyval) or ""
        shift = state & Gdk.ModifierType.SHIFT_MASK
        ctrl = state & Gdk.ModifierType.CONTROL_MASK
        if ctrl and name in ("z", "Z"):
            self.redo() if shift else self.undo()
            return True
        if ctrl and name in ("y", "Y"):
            self.redo()
            return True
        if ctrl:
            return False
        if name in ("S", "s") and shift:
            self.add_pin_dialog()
            return True
        if name in ("A", "a") and shift:
            self.add_bus_dialog()
            return True
        if name in ("E", "e") and shift:
            self.add_eq_dialog()
            return True
        if name in ("B", "b") and shift:
            self.add_boost_dialog()
            return True
        if name in ("M", "m") and shift:
            self.add_vmic_dialog()
            return True
        if name == "Home":
            self.canvas.frame_all()
            return True
        if name in ("Delete", "x", "BackSpace") and self.canvas.selected:
            n = self.app.model.nodes.get(self.canvas.selected)
            if n and n.kind in ("bus", "vmic", "eq", "app"):
                self.app.model.delete_bus(n.key)
                return True
        return False

    # ------------------------------------------------------------ dialogs
    def _entry_dialog(self, heading, text, ok_label, cb):
        d = Adw.AlertDialog(heading=heading)
        entry = Gtk.Entry(text=text, activates_default=True)
        d.set_extra_child(entry)
        d.add_response("cancel", "Cancel")
        d.add_response("ok", ok_label)
        d.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)
        d.set_default_response("ok")
        d.connect("response", lambda _d, r: r == "ok" and cb(entry.get_text()))
        d.present(self)
        entry.grab_focus()

    def add_bus_dialog(self):
        def made(name):
            key = self.app.model.add_bus(name)
            self.canvas.selected = key
        self._entry_dialog("New bus", "Bus", "Add", made)

    def add_vmic_dialog(self):
        def made(name):
            self.canvas.selected = self.app.model.add_vmic(name)
            self.toast(f"“{name.strip() or 'Virtual mic'}” now shows up as a microphone in other apps")
        self._entry_dialog("New virtual mic", "Abaca Mic", "Add", made)

    def add_eq_dialog(self):
        def made(name):
            self.canvas.selected = self.app.model.add_eq(name)
        self._entry_dialog("New equalizer", "Equalizer", "Add", made)

    def add_boost_dialog(self):
        def made(name):
            self.canvas.selected = self.app.model.add_boost(name)
        self._entry_dialog("New volume booster", "Booster", "Add", made)

    # ------------------------------------------------------------ pinned apps
    def add_pin_dialog(self, pos=None):
        m = self.app.model
        d = Adw.Dialog(title="Add an app or website", content_width=440, content_height=600)
        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar())
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin_top=6,
                      margin_bottom=12, margin_start=12, margin_end=12)
        box.append(Gtk.Label(
            label="Its block waits on the canvas. Wire it now and the sound goes there as soon "
                  "as the app plays. You can also drag an app or a web link onto Abaca.",
            wrap=True, xalign=0, css_classes=["dim-label"]))
        search = Gtk.SearchEntry(placeholder_text="Search apps, or type a website (youtube.com)")
        box.append(search)
        lb = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, css_classes=["boxed-list"])
        box.append(Gtk.ScrolledWindow(child=lb, vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER))
        tv.set_content(box)
        d.set_child(tv)
        apps = pinmod.installed_apps()
        rows = []

        def pick(fn):
            d.close()
            key = fn()
            if key:
                self.canvas.selected = key
                self.canvas.queue_draw()

        def row(title, sub, icon, fn):
            r = Adw.ActionRow(title=GLib.markup_escape_text(title), subtitle=GLib.markup_escape_text(sub or ""),
                              activatable=True, subtitle_lines=1)
            img = Gtk.Image(pixel_size=32)
            if isinstance(icon, Gio.Icon):
                img.set_from_gicon(icon)
            elif icon and icon.startswith("/"):
                img.set_from_file(icon)
            else:
                img.set_from_icon_name(icon or "application-x-executable")
            r.add_prefix(img)
            r.connect("activated", lambda *_: pick(fn))
            lb.append(r)
            rows.append(r)

        def fill(*_):
            lb.remove_all()
            rows.clear()
            q = search.get_text().strip().lower()
            host = pinmod.host_of_text(q)
            if host:
                row(f"Website: {host}", "Browser tabs on this site", "web-browser",
                    lambda: m.add_pin(host, host=host, pos=pos))
            for n in [n for n in m.nodes.values() if n.kind == "stream"]:
                h = m.tabs.host_of(n.pw_id) if m.tabs else None
                if h and (not q or q in h or q in n.title.lower()):
                    row(h, f"Playing now in {n.app}", "web-browser",
                        lambda n=n: m.pin_stream(n.key, site=True))
                if not q or q in (n.app or "").lower():
                    row(n.app or n.title, "Playing now", n.icon, lambda n=n: m.pin_stream(n.key))
            shown = 0
            for a in apps:
                name = a.get_name() or ""
                if q and q not in name.lower() and q not in (a.get_id() or "").lower():
                    continue
                row(name, a.get_description() or "", a.get_icon(),
                    lambda a=a: m.add_pin(a.get_name(), match=pinmod.app_tokens(a),
                                          icon=pinmod.icon_name(a), pos=pos))
                shown += 1
                if shown >= 120:
                    break

        search.connect("search-changed", fill)
        search.connect("activate", lambda *_: rows and rows[0].emit("activated"))
        fill()
        d.present(self)
        search.grab_focus()

    def _on_drop(self, value, wx, wy):
        from gi.repository import Gdk
        m = self.app.model
        pos = [wx, wy]
        texts = []
        if isinstance(value, Gdk.FileList):
            texts = [f.get_uri() for f in value.get_files()]
        elif isinstance(value, str):
            texts = [t.strip() for t in value.splitlines() if t.strip() and not t.startswith("#")]
        for t in texts:
            info = None
            if t.endswith(".desktop"):
                path = Gio.File.new_for_uri(t).get_path() if "://" in t else t
                info = (pinmod.app_from_desktop_path(path) if path and path.startswith("/")
                        else pinmod.app_by_id(os.path.basename(t)))
            if info:
                self.canvas.selected = m.add_pin(info.get_name(), match=pinmod.app_tokens(info),
                                                 icon=pinmod.icon_name(info), pos=pos)
                return True
            host = pinmod.host_of_text(t)
            if host:
                self.canvas.selected = m.add_pin(host, host=host, pos=pos)
                return True
        self.toast("Drop an app (from Files or the app grid) or a web link here")
        return False

    def show_help(self):
        d = Adw.AlertDialog(heading="Using Abaca", body=HELP, body_use_markup=True)
        d.add_response("ok", "Got it")
        d.present(self)

    # ------------------------------------------------------------ context menus
    def show_menu(self, kind, target, x, y):
        m = self.app.model
        items = []
        if kind == "eq-presets":
            items = [(name, (lambda name=name, g=g: m.set_eq_preset(
                         target, g, label=f"{name} preset on {m._t(target)}")))
                     for name, g in EQ_PRESETS.items()]
        elif kind == "canvas":
            items = [("Add app or website…", lambda: self.add_pin_dialog(pos=list(self.canvas.to_world(x, y)))),
                     ("Add bus…", self.add_bus_dialog),
                     ("Add equalizer…", self.add_eq_dialog),
                     ("Add volume booster…", self.add_boost_dialog),
                     ("Add virtual mic…", self.add_vmic_dialog),
                     ("Frame all", self.canvas.frame_all),
                     ("Tidy layout", self.canvas.auto_arrange)]
        elif kind == "wire":
            w = target
            items = [("Disconnect", lambda: m.disconnect(w.src, w.dst))]
        elif kind == "node":
            n = m.nodes.get(target)
            if not n:
                return
            if n.kind == "stream":
                items = [("Send to default output", lambda: m.to_default(n.key)),
                         ("Silence (unplug)", lambda: m.silence(n.key))]
                pk = getattr(n, "pin_key", None)
                if pk:
                    items.append((f"Forget where {m._t(pk)} plays", lambda: m.forget_pin(pk)))
                else:
                    items.append((f"Keep a block for {n.app}", lambda: m.pin_stream(n.key)))
                    h = m.tabs.host_of(n.pw_id) if m.tabs else None
                    if h:
                        items.append((f"Keep a block for {h}", lambda: m.pin_stream(n.key, site=True)))
            elif n.kind == "app":
                items = [("Rename…", lambda: self._entry_dialog(
                            "Rename", n.title, "Rename", lambda t: m.rename_bus(n.key, t))),
                         ("Unplug outputs (play normally)", lambda: m.silence(n.key))]
                items += [("Delete block (still remembers where it plays)", lambda: m.delete_bus(n.key)),
                          (f"Forget where {n.title} plays", lambda: m.forget_pin(n.key))]
            elif n.kind == "bus":
                items = [("Rename…", lambda: self._entry_dialog(
                            "Rename bus", n.title, "Rename", lambda t: m.rename_bus(n.key, t))),
                         ("Unplug outputs", lambda: m.silence(n.key)),
                         ("Delete bus", lambda: m.delete_bus(n.key))]
            elif n.kind == "eq" and getattr(n, "boost", False):
                items = [(f"Boost +{db} dB", (lambda db=db: m.set_eq_preset(
                             n.key, [db], label=f"Boost {n.title} +{db} dB")))
                         for db in (0, 6, 12, 18, 24)]
                items += [("Rename…", lambda: self._entry_dialog(
                              "Rename volume booster", n.title, "Rename", lambda t: m.rename_bus(n.key, t))),
                          ("Unplug outputs", lambda: m.silence(n.key)),
                          ("Delete volume booster", lambda: m.delete_bus(n.key))]
            elif n.kind == "eq":
                items = [(f"Preset: {name}", (lambda name=name, g=g: m.set_eq_preset(
                             n.key, g, label=f"{name} preset on {n.title}")))
                          for name, g in EQ_PRESETS.items()]
                items += [("Reset to flat", lambda: m.set_eq_preset(n.key, [0] * 10, label=f"Reset {n.title}")),
                          ("Rename…", lambda: self._entry_dialog(
                              "Rename equalizer", n.title, "Rename", lambda t: m.rename_bus(n.key, t))),
                          ("Unplug outputs", lambda: m.silence(n.key)),
                          ("Delete equalizer", lambda: m.delete_bus(n.key))]
            elif n.kind == "source":
                items = [("Make default microphone", lambda: m.make_default(n.key)),
                         ("Unplug all", lambda: m.silence(n.key))]
            elif n.kind == "vmic":
                items = [("Rename…", lambda: self._entry_dialog(
                            "Rename virtual mic", n.title, "Rename", lambda t: m.rename_bus(n.key, t))),
                         ("Make default microphone", lambda: m.make_default(n.key)),
                         ("Delete virtual mic", lambda: m.delete_bus(n.key))]
            elif n.kind == "sink":
                items = [("Make default output", lambda: m.make_default(n.key))]
            elif n.kind == "bt":
                items = [("Disconnect device" if n.connected else "Connect device",
                          lambda: m.bt_toggle(n.key))]
                if n.connected:
                    items.append(("Make default output", lambda: m.make_default(n.key)))
            if n.volume is not None:
                items.append(("Unmute" if n.muted else "Mute", lambda: m.toggle_mute(n.key)))
        if not items:
            return
        if self._popover:
            self._popover.unparent()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        pop = Gtk.Popover(child=box, has_arrow=False)
        for label, fn in items:
            b = Gtk.Button(label=label, has_frame=False)
            b.get_child().set_xalign(0)

            def clicked(_b, fn=fn):
                pop.popdown()
                fn()
            b.connect("clicked", clicked)
            box.append(b)
        pop.set_parent(self.canvas)
        from gi.repository import Gdk
        r = Gdk.Rectangle()
        r.x, r.y, r.width, r.height = int(x), int(y), 1, 1
        pop.set_pointing_to(r)
        pop.set_position(Gtk.PositionType.BOTTOM)
        self._popover = pop
        pop.popup()


class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.model = None
        self.win = None
        self._held = False

    def do_startup(self):
        Adw.Application.do_startup(self)
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        self.graph = PwGraph()
        self.bluez = Bluez()
        self.tabs = TabTracker()
        self.model = Model(self.graph, self.bluez, self.tabs)
        self.model.meters = Meters(self.graph)
        self.graph.start()

        q = Gio.SimpleAction.new("quit", None)
        q.connect("activate", lambda *_: self.quit())
        self.add_action(q)
        self.set_accels_for_action("app.quit", ["<Control>q"])
        # the abaca-drop GNOME Shell extension calls this when an app icon from
        # the dock / app grid is dropped on Abaca: (desktop id, x, y in the surface)
        da = Gio.SimpleAction.new("drop-app", GLib.VariantType.new("(sdd)"))
        da.connect("activate", self._drop_app)
        self.add_action(da)
        a = Gio.SimpleAction.new_stateful("autostart", None, GLib.Variant.new_boolean(os.path.exists(AUTOSTART)))
        a.connect("change-state", self._autostart)
        self.add_action(a)
        # keep running when the window is closed, so bus routes are maintained
        self.hold()

    def do_shutdown(self):
        if self.model and self.model.meters:
            self.model.meters.stop_all()
        Adw.Application.do_shutdown(self)

    def _autostart(self, action, value):
        on = value.get_boolean()
        if on:
            os.makedirs(os.path.dirname(AUTOSTART), exist_ok=True)
            with open(AUTOSTART, "w") as f:
                f.write("[Desktop Entry]\nType=Application\nName=Abaca\n"
                        f"Exec={os.path.join(HERE, 'bin', 'abaca')} --background\n"
                        "Icon=audio-card\nX-GNOME-Autostart-enabled=true\nNoDisplay=true\n")
        elif os.path.exists(AUTOSTART):
            os.remove(AUTOSTART)
        action.set_state(value)

    def _drop_app(self, action, param):
        app_id, x, y = param.unpack()
        self.do_activate()
        info = pinmod.app_by_id(app_id)
        if not info:
            self.win.toast(f"Couldn't find the app {app_id}")
            return
        pos = None
        if x >= 0:
            from gi.repository import Graphene
            tx, ty = self.win.get_surface_transform()
            ok, pt = self.win.compute_point(self.win.canvas, Graphene.Point().init(x - tx, y - ty))
            if ok:
                wx, wy = self.win.canvas.to_world(pt.x, pt.y)
                pos = [wx - 112, wy - 15]
        self.win.canvas.selected = self.model.add_pin(info.get_name(), match=pinmod.app_tokens(info),
                                                      icon=pinmod.icon_name(info), pos=pos)

    def do_command_line(self, cmd):
        args = cmd.get_arguments()[1:]
        if "--background" in args and self.win is None:
            return 0
        self.do_activate()
        return 0

    def do_activate(self):
        if not self.win:
            self.win = Window(self)
        self.win.present()


def main():
    return App().run(sys.argv)
