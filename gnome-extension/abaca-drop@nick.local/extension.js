// Lets app icons dragged from the dash / dock / app grid be dropped on Abaca.
// GNOME Shell keeps those drags to itself (apps never see them), so this
// watches drops and, when one lands on an Abaca window, tells Abaca over D-Bus
// (org.freedesktop.Application.ActivateAction "drop-app").
import GLib from 'gi://GLib';
import Gio from 'gi://Gio';
import * as DND from 'resource:///org/gnome/shell/ui/dnd.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const ABACA_ID = /^io\.github\.nixntric\.Abaca/;

function appOf(source) {
    if (!source)
        return null;
    return source.app ?? source._app ?? source.child?._delegate?.app ?? null;
}

export default class AbacaDrop extends Extension {
    enable() {
        this._app = null;
        this._monitor = {
            dragMotion: ev => {
                this._app = appOf(ev.source) ?? this._app;
                return DND.DragMotionResult.CONTINUE;
            },
            dragDrop: ev => this._drop(ev),
        };
        DND.addDragMonitor(this._monitor);
    }

    disable() {
        if (this._monitor)
            DND.removeDragMonitor(this._monitor);
        this._monitor = null;
        this._app = null;
    }

    _abacaAt(x, y, target) {
        if (Main.overview.visible) {
            // a window thumbnail in the overview
            for (let a = target; a; a = a.get_parent()) {
                const w = a.metaWindow ?? a._delegate?.metaWindow;
                if (w)
                    return ABACA_ID.test(w.get_wm_class() ?? '') ? [w, null] : null;
            }
            return null;
        }
        const actors = global.get_window_actors().slice().reverse();   // topmost first
        for (const actor of actors) {
            const w = actor.meta_window;
            if (!w || w.minimized || !actor.visible)
                continue;
            const r = w.get_frame_rect();
            if (x < r.x || y < r.y || x >= r.x + r.width || y >= r.y + r.height)
                continue;
            if (!ABACA_ID.test(w.get_wm_class() ?? ''))
                return null;      // another window is on top here
            const b = w.get_buffer_rect();
            return [w, [x - b.x, y - b.y]];
        }
        return null;
    }

    _drop(ev) {
        const app = this._app;
        this._app = null;
        if (!app)
            return DND.DragDropResult.CONTINUE;
        const [x, y] = global.get_pointer();
        const hit = this._abacaAt(x, y, ev.targetActor);
        if (!hit)
            return DND.DragDropResult.CONTINUE;
        const [win, rel] = hit;
        const appId = win.get_wm_class();
        const path = '/' + appId.replace(/\./g, '/');
        const pos = rel ?? [-1, -1];
        Gio.DBus.session.call(
            appId, path, 'org.freedesktop.Application', 'ActivateAction',
            new GLib.Variant('(sava{sv})', ['drop-app',
                [new GLib.Variant('(sdd)', [app.get_id(), pos[0], pos[1]])], {}]),
            null, Gio.DBusCallFlags.NONE, -1, null,
            (conn, res) => {
                try {
                    conn.call_finish(res);
                } catch (e) {
                    console.warn(`abaca-drop: ${e.message}`);
                }
            });
        // CONTINUE: let the shell finish the drag normally (the icon flies home)
        GLib.idle_add(GLib.PRIORITY_DEFAULT, () => {
            if (Main.overview.visible)
                Main.overview.hide();
            win.activate(global.get_current_time());
            return GLib.SOURCE_REMOVE;
        });
        return DND.DragDropResult.CONTINUE;
    }
}
