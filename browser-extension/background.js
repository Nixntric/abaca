// Skein tab names: report audible tabs (title + when they started making
// sound) to Skein on 127.0.0.1. Nothing leaves this computer.
const URL_ = "http://127.0.0.1:47817/tabs";
const BROWSER = (navigator.brave ? "Brave"
  : (navigator.userAgentData?.brands || []).some(b => b.brand === "Google Chrome") ? "Google Chrome"
  : "Chromium");

let events = [];      // [{tab, audible, t}]
let timer = null;

async function push() {
  timer = null;
  const tabs = await chrome.tabs.query({});
  const body = {
    browser: BROWSER,
    now: Date.now(),
    tabs: tabs.map(t => ({ id: t.id, title: t.title || "", audible: !!t.audible,
                           muted: !!t.mutedInfo?.muted, host: hostOf(t.url) })),
    events,
  };
  try {
    await fetch(URL_, { method: "POST", body: JSON.stringify(body),
                        headers: { "Content-Type": "application/json" } });
    events = [];
  } catch (e) {
    events = events.slice(-50);   // Skein not running; keep a few for later
  }
}

function hostOf(u) {
  try { return new URL(u).hostname.replace(/^www\./, ""); } catch { return ""; }
}

function soon(ms = 150) {
  if (!timer) timer = setTimeout(push, ms);
}

chrome.tabs.onUpdated.addListener((id, info) => {
  if ("audible" in info) {
    events.push({ tab: id, audible: info.audible, t: Date.now() });
    soon(50);
  } else if ("title" in info || "mutedInfo" in info) {
    soon();
  }
});
chrome.tabs.onRemoved.addListener(() => soon());
chrome.runtime.onStartup.addListener(() => soon());
chrome.runtime.onInstalled.addListener(() => soon());
chrome.alarms.create("skein", { periodInMinutes: 0.5 });
chrome.alarms.onAlarm.addListener(() => soon(0));
soon(0);
