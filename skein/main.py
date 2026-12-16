"""Skein: route app audio to outputs by dragging wires between nodes."""

import os
import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402

from .bluez import Bluez  # noqa: E402
from .eq import PRESETS as EQ_PRESETS  # noqa: E402
from .canvas import Canvas  # noqa: E402
from .model import Model  # noqa: E402
from .pwgraph import PwGraph  # noqa: E402
from .meters import Meters  # noqa: E402
from .tabs import TabTracker  # noqa: E402

APP_ID = os.environ.get("SKEIN_APP_ID", "io.github.nixntric.Skein")  # override for testing
AUTOSTART = os.path.join(GLib.get_user_config_dir(), "autostart", "skein.desktop")
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

HELP = """<b>Wires</b>
• Drag from an app's yellow socket to an output to send it there (moves it).
• <b>Shift</b>+drag to send it to another output as well.
• Drag the end of a wire off an output to move it; drop it on empty space to disconnect.
• <b>Ctrl</b>+drag across wires (left or right button) to cut them.
• Right-click a wire, node or the background for more.

<b>Buses</b>
A bus is a junction: wire apps into it, then wire it to one or more outputs. \
Plain drags from a bus add outputs instead of replacing them. Skein remembers \
bus wiring and puts it back when a device reconnects.

<b>Equalizers</b>
Add → Equalizer (Shift+E) makes a bus with a 10-band EQ. Wire apps into it \
and wire it to outputs, then drag the bars up or down (±12 dB). Right-click \
it for presets. Double-click a bar to reset it.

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

<b>Bluetooth</b>
Paired speakers show even when off. Wire to one (or double-click it) to connect.

<b>Moving around</b>
Drag empty space or middle-drag to pan. Touchpad scroll pans, pinch or \
Ctrl+scroll zooms; a mouse wheel zooms. <b>Home</b> frames everything, \
<b>Shift+A</b> adds a bus, <b>Shift+M</b> a virtual mic, <b>Delete</b> removes the selected one.

An app with no wires is silent. Closing the window keeps Skein running so \
bus routes stay in place; use Quit in the menu to stop it."""


class Window(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Skein")
        self.app = app
        self.set_default_size(1180, 720)
        m = app.model

        self.canvas = Canvas(m, self.show_menu)
        self.toasts = Adw.ToastOverlay(child=self.canvas)
        m.connect("message", lambda _m, msg: self.toast(msg))

        header = Adw.HeaderBar()
        addm = Gio.Menu()
        addm.append("Bus  (Shift+A)", "win.add-bus")
        addm.append("Equalizer  (Shift+E)", "win.add-eq")
        addm.append("Virtual mic  (Shift+M)", "win.add-vmic")
        add = Gtk.MenuButton(menu_model=addm, tooltip_text="Add a bus or virtual mic")
        add.set_child(Adw.ButtonContent(icon_name="list-add-symbolic", label="Add"))
        header.pack_start(add)
        fit = Gtk.Button(icon_name="zoom-fit-best-symbolic", tooltip_text="Frame all (Home)")
        fit.connect("clicked", lambda *_: self.canvas.frame_all())
        header.pack_start(fit)

        menu = Gio.Menu()
        menu.append("Tidy layout", "win.arrange")
        menu.append("Start at login", "app.autostart")
        menu.append("Help", "win.help")
        menu.append("Quit Skein", "app.quit")
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu))

        tv = Adw.ToolbarView(content=self.toasts)
        tv.add_top_bar(header)
        self.set_content(tv)

        for name, cb in (("arrange", lambda *_: self.canvas.auto_arrange()),
                         ("add-bus", lambda *_: self.add_bus_dialog()),
                         ("add-vmic", lambda *_: self.add_vmic_dialog()),
                         ("add-eq", lambda *_: self.add_eq_dialog()),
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
            GLib.timeout_add(600, lambda: (self.canvas.frame_all(), False)[1])

    def _on_close(self, *_):
        self.set_visible(False)
        return True

    def toast(self, msg):
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(msg), timeout=4))

    def _key(self, c, keyval, code, state):
        from gi.repository import Gdk
        name = Gdk.keyval_name(keyval) or ""
        shift = state & Gdk.ModifierType.SHIFT_MASK
        if name in ("A", "a") and shift:
            self.add_bus_dialog()
            return True
        if name in ("E", "e") and shift:
            self.add_eq_dialog()
            return True
        if name in ("M", "m") and shift:
            self.add_vmic_dialog()
            return True
        if name == "Home":
            self.canvas.frame_all()
            return True
        if name in ("Delete", "x", "BackSpace") and self.canvas.selected:
            n = self.app.model.nodes.get(self.canvas.selected)
            if n and n.kind in ("bus", "vmic", "eq"):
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
        self._entry_dialog("New virtual mic", "Skein Mic", "Add", made)

    def add_eq_dialog(self):
        def made(name):
            self.canvas.selected = self.app.model.add_eq(name)
        self._entry_dialog("New equalizer", "Equalizer", "Add", made)

    def show_help(self):
        d = Adw.AlertDialog(heading="Using Skein", body=HELP, body_use_markup=True)
        d.add_response("ok", "Got it")
        d.present(self)

    # ------------------------------------------------------------ context menus
    def show_menu(self, kind, target, x, y):
        m = self.app.model
        items = []
        if kind == "canvas":
            items = [("Add bus…", self.add_bus_dialog),
                     ("Add equalizer…", self.add_eq_dialog),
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
            elif n.kind == "bus":
                items = [("Rename…", lambda: self._entry_dialog(
                            "Rename bus", n.title, "Rename", lambda t: m.rename_bus(n.key, t))),
                         ("Unplug outputs", lambda: m.silence(n.key)),
                         ("Delete bus", lambda: m.delete_bus(n.key))]
            elif n.kind == "eq":
                items = [(f"Preset: {name}", (lambda g=g: m.set_eq_preset(n.key, g)))
                         for name, g in EQ_PRESETS.items()]
                items += [("Rename…", lambda: self._entry_dialog(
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
                f.write("[Desktop Entry]\nType=Application\nName=Skein\n"
                        f"Exec={os.path.join(HERE, 'bin', 'skein')} --background\n"
                        "Icon=audio-card\nX-GNOME-Autostart-enabled=true\nNoDisplay=true\n")
        elif os.path.exists(AUTOSTART):
            os.remove(AUTOSTART)
        action.set_state(value)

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
