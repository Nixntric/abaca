"""Pinned apps and websites: blocks that exist before the app makes a sound.

A pin remembers how to recognise an app's audio streams (a few name tokens
taken from its .desktop file or from a stream it played before) or a website
(a hostname, matched through the browser extension's tab info). Streams that
match fold into the pin's block and follow its wiring."""

import os
import re
from urllib.parse import urlparse

import gi
from gi.repository import Gio

try:
    gi.require_version("GioUnix", "2.0")
    from gi.repository import GioUnix
    DesktopAppInfo = GioUnix.DesktopAppInfo
except (ValueError, ImportError):
    DesktopAppInfo = Gio.DesktopAppInfo

# launchers whose basename says nothing about the app
_GENERIC_EXEC = {"env", "sh", "bash", "flatpak", "snap", "python", "python3", "gtk-launch",
                 "gapplication", "sudo", "pkexec", "dbus-launch", "java", "electron", "mono"}


# names shared by many unrelated apps: never used to recognise one
GENERIC_TOKENS = {"electron", "chromium", "chrome", "python", "python3", "java", "mono", "wine",
                  "pipewire", "pulseaudio", "alsa", "gst", "gstreamer", "playback"}


def norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def app_tokens(info):
    """Name tokens for a Gio.AppInfo."""
    toks = set()
    aid = info.get_id() or ""
    stem = aid[:-8] if aid.endswith(".desktop") else aid
    toks.add(stem)
    toks.add(info.get_name() or "")
    exe = os.path.basename(info.get_executable() or "")
    if exe and exe not in _GENERIC_EXEC:
        toks.add(exe)
    if hasattr(info, 'get_startup_wm_class'):
        toks.add(info.get_startup_wm_class() or "")
        cmd = info.get_commandline() or ""
        m = re.search(r"(?:flatpak run|--command=)\S*\s*(?:--\S+\s+)*([\w.]+)", cmd)
        if m:
            toks.add(m.group(1))
    return sorted(t for t in {norm(t) for t in toks} if len(t) >= 3)


def stream_tokens(props):
    keys = ("application.process.binary", "application.name", "application.id",
            "pipewire.access.portal.app_id", "application.process.id_name")
    return {norm(props.get(k)) for k in keys if props.get(k)} - {""}


def tokens_match(pin_toks, s_toks):
    for s in s_toks:
        for p in pin_toks:
            if s == p:
                return True
            # "brave" ~ "bravebrowser", "signal" ~ "signaldesktop"
            if len(s) >= 4 and len(p) >= 4 and (p.startswith(s) or s.startswith(p)):
                return True
    return False


def host_of_text(text):
    """A website hostname from a URL or bare domain, or None."""
    t = (text or "").strip().splitlines()[0].strip() if (text or "").strip() else ""
    if not t or " " in t:
        return None
    if "://" not in t:
        if "." not in t or t.startswith("/"):
            return None
        t = "https://" + t
    u = urlparse(t)
    if u.scheme not in ("http", "https") or not u.hostname or "." not in u.hostname:
        return None
    h = u.hostname.lower()
    return h[4:] if h.startswith("www.") else h


def host_matches(pin_host, tab_host):
    if not pin_host or not tab_host:
        return False
    tab_host = tab_host.lower()
    return tab_host == pin_host or tab_host.endswith("." + pin_host)


def icon_name(info):
    icon = info.get_icon() if info else None
    if icon is None:
        return None
    if isinstance(icon, Gio.ThemedIcon):
        names = icon.get_names()
        return names[0] if names else None
    if isinstance(icon, Gio.FileIcon):
        return icon.get_file().get_path()
    return icon.to_string()


def installed_apps():
    apps = [a for a in Gio.AppInfo.get_all() if a.should_show()]
    seen, out = set(), []
    for a in sorted(apps, key=lambda a: (a.get_name() or "").lower()):
        if (a.get_name() or "").lower() in seen:
            continue
        seen.add((a.get_name() or "").lower())
        out.append(a)
    return out


def app_from_desktop_path(path):
    try:
        return DesktopAppInfo.new_from_filename(path)
    except TypeError:
        return None


def app_by_id(app_id):
    try:
        return DesktopAppInfo.new(app_id)
    except TypeError:
        return None
