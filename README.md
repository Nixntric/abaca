# Abaca

![Abaca routing apps, mics, buses, an EQ and a virtual mic to speakers, headphones, a TV and a Bluetooth speaker](docs/screenshot.png)

Abaca is a node editor for routing audio on PipeWire. Apps (and browser
tabs, where the browser gives each its own stream) are nodes on the left,
outputs on the right, and buses in between. Drag wires to route.

* Drag an app's socket to an output: it moves there.
* Shift+drag: also send it to another output.
* Drag a wire's end off an output to re-plug it; drop on empty space to unplug.
* Ctrl+drag across wires to cut them. Right-click anything for a menu.
* **Buses** are junctions (`+ Bus`, or Shift+A). The default *Bluetooth* bus
  lets you wire app → Bluetooth → speaker. Bus wiring is saved and re-applied
  when a device reconnects.
* Paired Bluetooth speakers show even when disconnected; wiring to one (or
  double-clicking it) connects it, and the app moves over once it's up.
* An app with no wires is silent (routed to a hidden "Nowhere" sink).

Your microphones appear on the left. **Virtual mics** (Add → Virtual mic, or
Shift+M) are fake microphones other apps (Discord, OBS, Zoom…) can select;
wire a mic, an app or a bus into one. Mic wiring is saved like bus wiring.

Apps that are recording (calls, OBS…) appear on the far right, wired from
the mic they listen to; drag a different mic onto one to switch it.

## Equalizers and level bars

**Add → Equalizer** (Shift+E) adds a bus with a 10-band EQ (31 Hz–16 kHz,
±12 dB): wire apps in, wire it to outputs, drag the bars. Right-click for
presets; double-click a bar to zero it. Each EQ is a small `pipewire -c`
filter-chain process (config in `~/.config/abaca/eq-<id>.conf`) that keeps
running when Abaca is closed. Deleting a bus or EQ moves the apps that were
playing into it to its first output.

Every block has a thin live level bar. Meters are passive capture streams
that only run while the window is visible; they never wake a device or open
a mic. They use GNOME's sound-panel app id so GNOME's "recording" indicator
ignores them, just as it ignores its own level meters.

## Browser tabs by name (Brave/Chrome/Chromium)

Chromium browsers give every playing tab its own audio stream but call them
all "Playback". Install the small extension in `browser-extension/` and Abaca
names each one after its tab: open `brave://extensions`, turn on Developer
mode, click **Load unpacked** and pick the `browser-extension` folder. It only
talks to Abaca on 127.0.0.1. Abaca matches a tab to a stream by when each
starts playing, so a tab gets its name a moment after its sound starts.
Firefox already labels its streams with tab titles; no extension needed.

Run `bin/abaca`. Closing the window keeps it running in the background to
maintain bus routes; Quit is in the menu. "Start at login" is in the menu too.

Needs: PipeWire + WirePlumber (`pw-dump`, `pw-link`, `pw-metadata`, `pw-cli`,
`wpctl`), BlueZ, Python 3 with PyGObject, GTK 4 and libadwaita. No other deps.

Config: `~/.config/abaca/config.json`.

## Undo

Ctrl+Z undoes, Ctrl+Shift+Z (or Ctrl+Y) redoes: wiring, buses, EQs and their bands, virtual mics, volumes, mutes, block moves and default devices. The clock button in the header shows the timeline since Abaca opened; click any step to jump there. EQ blocks have Reset (back to flat) and Presets buttons.

## Apps before they play

Every app and website that plays gets a block. Once you wire it somewhere it stays
on the canvas until you delete it, showing "Not playing" when it's quiet; a block
you never wire disappears 3 minutes after it stops (moving it, changing its volume
or renaming it restarts the 3 minutes). When it plays again it comes back
into the same block, wired the same way. Two tabs on the same site get two blocks,
never grouped. Add → App or website (Shift+S) makes one ahead of time. Wire a mic
into a block to choose what a calling app records.

Abaca also remembers where each site or app last played: a brand-new block (or one
after you deleted the old) starts out wired there. Delete keeps that memory;
right-click a block → "Forget where … plays" clears it.

Drag a web link (the site icon in the address bar) or a .desktop file from Files
onto Abaca to add one. Dragging straight from the dock or app grid needs the
small GNOME Shell extension in `gnome-extension/abaca-drop@nick.local`
(copy it to `~/.local/share/gnome-shell/extensions/`, enable it, log out and in).

