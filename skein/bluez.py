"""Paired Bluetooth audio devices from BlueZ over D-Bus (live)."""

from gi.repository import Gio, GLib, GObject

AUDIO_SINK_UUIDS = {
    "0000110b-0000-1000-8000-00805f9b34fb",  # A2DP Audio Sink
    "0000110d-0000-1000-8000-00805f9b34fb",  # A2DP
    "0000184e-0000-1000-8000-00805f9b34fb",  # LE Audio stream control
}


class BtDevice:
    def __init__(self, path, props):
        self.path = path
        self.mac = props.get("Address", "")
        self.name = props.get("Alias") or props.get("Name") or self.mac
        self.connected = bool(props.get("Connected"))
        self.paired = bool(props.get("Paired"))
        self.icon = props.get("Icon") or "audio-speakers"
        self.audio = bool(AUDIO_SINK_UUIDS & {u.lower() for u in props.get("UUIDs", [])})


class Bluez(GObject.Object):
    __gsignals__ = {
        "changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "message": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
    }

    def __init__(self):
        super().__init__()
        self.devices = {}  # mac -> BtDevice
        self.connecting = set()
        self._mgr = None
        try:
            self._mgr = Gio.DBusObjectManagerClient.new_for_bus_sync(
                Gio.BusType.SYSTEM, Gio.DBusObjectManagerClientFlags.NONE,
                "org.bluez", "/", None, None, None)
            self._mgr.connect("object-added", lambda *a: self._refresh())
            self._mgr.connect("object-removed", lambda *a: self._refresh())
            self._mgr.connect("interface-proxy-properties-changed", lambda *a: self._refresh())
        except GLib.Error as e:
            print("skein: no bluez:", e.message)
        self._refresh()

    def _refresh(self):
        devs = {}
        if self._mgr:
            for obj in self._mgr.get_objects():
                itf = obj.get_interface("org.bluez.Device1")
                if not itf:
                    continue
                props = {}
                for k in ("Address", "Alias", "Name", "Connected", "Paired", "Icon", "UUIDs"):
                    v = itf.get_cached_property(k)
                    if v is not None:
                        props[k] = v.unpack()
                d = BtDevice(obj.get_object_path(), props)
                if d.paired and d.audio:
                    devs[d.mac] = d
        for mac, d in devs.items():
            if d.connected:
                self.connecting.discard(mac)
        self.devices = devs
        self.emit("changed")

    def _call(self, mac, method, verb):
        d = self.devices.get(mac)
        if not d:
            return
        proxy = Gio.DBusProxy.new_for_bus_sync(
            Gio.BusType.SYSTEM, Gio.DBusProxyFlags.NONE, None,
            "org.bluez", d.path, "org.bluez.Device1", None)

        def done(p, res):
            try:
                p.call_finish(res)
            except GLib.Error as e:
                self.connecting.discard(mac)
                msg = e.message.split(":")[-1].strip()
                self.emit("message", f"Couldn't {verb} {d.name}: {msg}. Is it switched on?")
                self.emit("changed")

        proxy.call(method, None, Gio.DBusCallFlags.NONE, 30000, None, done)

    def connect_device(self, mac):
        if mac in self.connecting:
            return
        self.connecting.add(mac)
        self.emit("changed")
        self._call(mac, "Connect", "connect")

    def disconnect_device(self, mac):
        self._call(mac, "Disconnect", "disconnect")
