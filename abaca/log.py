"""Plain-text activity log at ~/.cache/abaca/abaca.log: every change Abaca makes to
the audio graph and why, so "it moved by itself" can be traced afterwards."""

import inspect
import os
import threading
import time

from gi.repository import GLib

PATH = os.path.join(GLib.get_user_cache_dir(), "abaca", "abaca.log")
_lock = threading.Lock()


def log(msg):
    line = time.strftime("%H:%M:%S") + f".{int(time.time() * 1000) % 1000:03d} " + msg + "\n"
    with _lock:
        try:
            os.makedirs(os.path.dirname(PATH), exist_ok=True)
            if os.path.exists(PATH) and os.path.getsize(PATH) > 2_000_000:
                os.replace(PATH, PATH + ".1")
            with open(PATH, "a") as f:
                f.write(line)
        except OSError:
            pass


def caller():
    """The Model method that asked for a change (for the log)."""
    for fr in inspect.stack()[2:12]:
        if fr.filename.endswith(("model.py", "history.py", "canvas.py", "main.py")):
            return fr.function
    return "?"
