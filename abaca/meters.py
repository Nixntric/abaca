"""Live level meters: one tiny capture stream (pw-cat) per node, linked
passively to the node's output ports, so metering never wakes a device or
keeps a mic open by itself. Only runs while the window is visible."""

import array
import ctypes
import math
import os
import signal
import subprocess
import threading
import time

from gi.repository import GLib

RATE = 16000
CHUNK = RATE // 25          # 40 ms
PREFIX = "abaca.meter."


def _die_with_parent():
    try:
        ctypes.CDLL("libc.so.6").prctl(1, signal.SIGTERM)   # PR_SET_PDEATHSIG
    except OSError:
        pass


def _kill_orphans():
    """Meters left behind by an Abaca that crashed: parent is gone (reparented)."""
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmd = f.read()
            if b"node.name=" + PREFIX.encode() not in cmd or not cmd.startswith(b"pw-cat"):
                continue
            with open(f"/proc/{pid}/stat") as f:
                ppid = int(f.read().rsplit(")", 1)[1].split()[1])
            with open(f"/proc/{ppid}/cmdline", "rb") as f:
                parent = f.read()
            if b"abaca" not in parent:
                os.kill(int(pid), signal.SIGTERM)
        except (OSError, ValueError, IndexError):
            continue


class Meters:
    def __init__(self, graph):
        self.g = graph
        self.enabled = False
        self.procs = {}          # target node id -> Popen
        self.peaks = {}          # target node id -> latest peak (0..1+)
        self.linked = {}         # target node id -> meter node id when linked
        self._lock = threading.Lock()
        _kill_orphans()

    # ------------------------------------------------------------ control
    def set_enabled(self, on):
        if on == self.enabled:
            return
        self.enabled = on
        if not on:
            for tid in list(self.procs):
                self._stop(tid)

    def sync(self, targets):
        """targets: set of PipeWire node ids to meter."""
        if not self.enabled:
            return
        for tid in list(self.procs):
            if tid not in targets:
                self._stop(tid)
        for tid in targets:
            if tid not in self.procs:
                self._start(tid)
        self._link_pending()

    def level(self, node_id):
        """0..1 on a -60..0 dB scale."""
        p, t = self.peaks.get(node_id, (0.0, 0.0))
        if p <= 1e-6 or time.time() - t > 0.25:   # no data = silent/idle
            return 0.0
        return max(0.0, min(1.0, (20 * math.log10(p) + 60) / 60))

    def stop_all(self):
        self.set_enabled(False)

    # ------------------------------------------------------------ processes
    def _start(self, tid):
        props = ("{ node.name=%s%d node.autoconnect=false stream.monitor=true node.passive=true "
                 "node.dont-reconnect=true media.name=\"Abaca meter\" application.name=\"Abaca meter\" "
                 # GNOME's mic indicator ignores level meters only by this id (its own
                 # sound panel's). Meters are passive, so they never open a mic themselves.
                 "application.id=org.gnome.VolumeControl node.virtual=true }" % (PREFIX, tid))
        try:
            p = subprocess.Popen(
                ["pw-cat", "-r", "-a", "--format", "f32", "--rate", str(RATE), "--channels", "1",
                 "--latency", "40ms", "-P", props, "-"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, preexec_fn=_die_with_parent)
        except OSError:
            return
        self.procs[tid] = p
        self.linked.pop(tid, None)
        threading.Thread(target=self._read, args=(tid, p), daemon=True).start()

    def _stop(self, tid):
        p = self.procs.pop(tid, None)
        self.linked.pop(tid, None)
        self.peaks.pop(tid, None)
        if p:
            try:
                p.terminate()
            except OSError:
                pass

    def _read(self, tid, p):
        f = p.stdout
        nbytes = CHUNK * 4
        while True:
            buf = f.read(nbytes)
            if not buf:
                break
            a = array.array("f")
            a.frombytes(buf[: len(buf) // 4 * 4])
            peak = max((abs(x) for x in a), default=0.0)
            self.peaks[tid] = (peak, time.time())
        self.peaks.pop(tid, None)

    def _link_pending(self):
        g = self.g
        for tid in list(self.procs):
            if tid in self.linked:
                # re-link if the meter or its links vanished (after a grace period)
                mid, t = self.linked[tid]
                if time.time() - t < 3:
                    continue
                if mid not in g.objects or not any(
                        (l.get("info") or {}).get("input-node-id") == mid for l in g.links()):
                    self.linked.pop(tid)
                else:
                    continue
            meter = g.node_by_name(f"{PREFIX}{tid}")
            if not meter:
                continue
            ins = g.ports(meter["id"], "input")
            outs = g.ports(tid, "output")
            if not ins or not outs:
                continue
            for o in outs:
                g._run("pw-link", "-P", str(o["id"]), str(ins[0]["id"]))
            self.linked[tid] = (meter["id"], time.time())
