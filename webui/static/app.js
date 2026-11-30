"use strict";

const $ = (id) => document.getElementById(id);
let status = null;

// ---------------------------------------------------------------- helpers
async function api(path, body) {
  const opts = body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Requested-With": "webui" },
    body: JSON.stringify(body),
  };
  const res = await fetch(path, opts);
  let data = {};
  try { data = await res.json(); } catch (_) { /* empty */ }
  if (!res.ok) throw new Error(data.error || `Request failed (${res.status})`);
  return data;
}

let toastTimer;
function toast(msg, isError) {
  const t = $("toast");
  t.textContent = msg;
  t.className = "toast show" + (isError ? " error" : "");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.className = "toast"; }, isError ? 5000 : 2500);
}

async function act(path, body, okMsg) {
  try {
    await api(path, body || {});
    if (okMsg) toast(okMsg);
    setTimeout(refreshStatus, 400);
    return true;
  } catch (e) {
    toast(e.message, true);
    return false;
  }
}

function duration(sec) {
  if (sec == null || sec < 0) return "–";
  sec = Math.floor(sec);
  const d = Math.floor(sec / 86400), h = Math.floor(sec % 86400 / 3600), m = Math.floor(sec % 3600 / 60);
  if (d) return `${d}d ${h}h`;
  if (h) return `${h}h ${m}m`;
  if (m) return `${m}m`;
  return `${sec}s`;
}

function ago(ts) {
  if (!ts) return "never";
  return duration(Date.now() / 1000 - ts) + " ago";
}

function bytes(n) {
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(i > 2 ? 1 : 0)} ${u[i]}`;
}

function el(tag, attrs, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k === "class") e.className = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else e.setAttribute(k, v);
  }
  for (const k of kids) e.append(k);
  return e;
}

// ---------------------------------------------------------------- tabs
function showTab(name) {
  document.querySelectorAll(".tabs button").forEach((b) => b.setAttribute("aria-selected", String(b.dataset.tab === name)));
  document.querySelectorAll(".tab").forEach((s) => { s.hidden = s.id !== "tab-" + name; });
  try { localStorage.setItem("tab", name); } catch (_) { /* ignore */ }
  if (name === "console") { scrollConsole(true); $("cmd-input").focus(); }
  if (name === "files" && !filesLoaded) loadFiles();
  if (name === "settings") loadSettings();
}
document.querySelectorAll(".tabs button").forEach((b) => b.addEventListener("click", () => showTab(b.dataset.tab)));

// ---------------------------------------------------------------- status
async function refreshStatus() {
  try {
    status = await api("/api/status");
  } catch (e) {
    $("state-pill").textContent = "offline";
    $("state-pill").className = "pill crashed";
    $("subtitle").textContent = "Cannot reach the container.";
    return;
  }
  renderStatus();
}

function renderStatus() {
  const s = status, srv = s.server, q = s.query;
  let state = srv.state;
  if (state === "starting" && !s.installed) state = "installing";
  $("state-pill").textContent = state;
  $("state-pill").className = "pill " + (state === "installing" ? "starting" : state);

  $("title").textContent = q ? q.name : "Black Mesa Co-op";
  document.title = (q ? q.name : "Black Mesa Co-op") + " – Server manager";
  $("subtitle").textContent = q ? `${q.game} · port ${s.game_port}${q.password ? " · password protected" : " · open server"}`
    : srv.state === "starting" ? (s.installed ? "Server is starting…" : "Installing the game server (about 30 GB on first start)…")
    : srv.pid ? "Server is running, but not answering status queries, so map and players are unknown."
    : srv.state === "crashed" ? "Server is not running. Check the console." : "Server is not running.";
  $("subtitle").title = s.query_error ? "Status query: " + s.query_error : "";

  $("st-map").textContent = q ? q.map : "–";
  $("st-players").textContent = q ? `${q.players - q.bots} / ${q.max_players}` : "–";
  $("st-uptime").textContent = srv.started_at ? duration(s.now - srv.started_at) : "–";
  $("st-join").textContent = `${location.hostname}:${s.game_port}`;
  $("st-join").title = "LAN address. Friends outside your network use your public IP.";

  const running = !!srv.pid, game = srv.game_running;
  $("btn-start").disabled = running;
  $("btn-stop").disabled = !running;
  $("btn-restart").disabled = !running && srv.state !== "crashed" && srv.state !== "stopped";
  $("btn-quick").disabled = !running && srv.state !== "crashed" && srv.state !== "stopped";
  for (const id of ["btn-map", "btn-save", "say-input"]) $(id).disabled = !game;
  $("say-form").querySelector("button").disabled = !game;

  // Players
  const rows = $("player-rows");
  rows.replaceChildren();
  $("player-count").textContent = s.players.length ? `(${s.players.length})` : "";
  if (!s.players.length) {
    rows.append(el("tr", {}, el("td", { colspan: "4", class: "empty" }, q ? "No players online." : "Server is offline.")));
  }
  for (const p of s.players) {
    rows.append(el("tr", {},
      el("td", {}, p.name),
      el("td", { class: "num" }, String(p.score)),
      el("td", { class: "num" }, duration(p.time)),
      el("td", {}, el("button", { class: "small danger", onclick: () => kick(p.name) }, "Kick"))));
  }

  // Autosave
  const a = s.autosave;
  $("as-enabled").textContent = a.enabled ? (a.resume ? "On, resumes after restart" : "On, resume disabled") : "Off";
  $("as-map").textContent = a.map || "none";
  $("as-players").textContent = String(a.players_saved);
  $("as-updated").textContent = ago(a.updated);
  $("btn-save").disabled = !game || !a.enabled;

  // Versions
  const v = s.versions;
  $("v-game").textContent = q ? q.version : "–";
  $("v-metamod").textContent = (v.metamod || "–").replace(/^mmsource-|-linux\.tar\.gz$/g, "");
  $("v-sourcemod").textContent = (v.sourcemod || "–").replace(/^.*\/|^sourcemod-|-linux\.tar\.gz$/g, "");
  $("v-sourcecoop").textContent = v.sourcecoop || "–";
  $("v-accelerator").textContent = (v.accelerator || "not installed").replace(/^accelerator-|-linux\.zip$/g, "");
  $("v-disk").textContent = s.disk ? `${bytes(s.disk.free)} free of ${bytes(s.disk.total)}` : "–";

  // Banner
  const banner = $("banner");
  if (!s.auth) {
    banner.hidden = false;
    banner.innerHTML = "No web UI password is set, so anyone on your network can control this server. " +
      "Set <b>WEBUI_PASSWORD</b> in the container settings to require one.";
  } else banner.hidden = true;

  updateMapSelect(q && q.map);
}

// ---------------------------------------------------------------- controls
$("btn-start").onclick = () => act("/api/server/start", {}, "Starting server…");
$("btn-stop").onclick = () => { if (confirm("Stop the game server? Players will be disconnected.")) act("/api/server/stop", {}, "Stopping server…"); };
$("btn-restart").onclick = () => { if (confirm("Restart the server and check for updates? Players will be disconnected.")) act("/api/server/restart", {}, "Restarting…"); };
$("btn-quick").onclick = () => { if (confirm("Restart the server now? Players will be disconnected.")) act("/api/server/restart", { quick: true }, "Restarting…"); };
$("btn-save").onclick = () => act("/api/autosave/save", {}, "Saved.");
$("btn-reset").onclick = () => {
  if (confirm("Delete the saved map and every player's saved gear? The campaign will start over the next time the server starts.\n\nThis cannot be undone."))
    act("/api/autosave/reset", {}, "Saved progress deleted.");
};
$("btn-map").onclick = () => {
  const m = $("map-select").value;
  if (m && confirm(`Change the map to ${m}? Everyone will load into the new map.`)) act("/api/map", { map: m }, `Changing map to ${m}…`);
};
$("say-form").onsubmit = async (e) => {
  e.preventDefault();
  const msg = $("say-input").value.trim();
  if (msg && await act("/api/say", { message: msg }, "Message sent.")) $("say-input").value = "";
};
function kick(name) {
  const reason = prompt(`Kick ${name}? Reason (optional):`, "");
  if (reason !== null) act("/api/kick", { name, reason }, `Kicked ${name}.`);
}

let mapsLoaded = null;
async function loadMaps() {
  try { mapsLoaded = await api("/api/maps"); } catch (_) { return; }
  const sel = $("map-select");
  sel.replaceChildren();
  const cycle = new Set(mapsLoaded.cycle);
  if (mapsLoaded.cycle.length) {
    const g = el("optgroup", { label: "Campaign (mapcycle.txt)" });
    mapsLoaded.cycle.forEach((m) => g.append(el("option", { value: m }, m)));
    sel.append(g);
  }
  const other = mapsLoaded.installed.filter((m) => !cycle.has(m));
  if (other.length) {
    const g = el("optgroup", { label: "Other installed maps" });
    other.forEach((m) => g.append(el("option", { value: m }, m)));
    sel.append(g);
  }
  updateMapSelect(status && status.query && status.query.map, true);
}
let lastMap = null;
function updateMapSelect(current, force) {
  if (!current || (current === lastMap && !force)) return;
  lastMap = current;
  const sel = $("map-select");
  const opts = [...sel.options].map((o) => o.value);
  const list = mapsLoaded ? mapsLoaded.cycle : [];
  const i = list.indexOf(current);
  const next = i >= 0 && i + 1 < list.length ? list[i + 1] : current;
  if (opts.includes(next)) sel.value = next;
}

// ---------------------------------------------------------------- console
const consoleEl = $("console");
let logSeq = 0;
const MAX_CONSOLE_LINES = 3000;

function lineClass(t) {
  if (t.startsWith("[webui]")) return "webui";
  if (/^\[start\] ERROR|error|failed|crash/i.test(t) && !/0 errors?/i.test(t)) return "err";
  if (/WARNING|warn/i.test(t)) return "warn";
  if (/^\s*>|^\]/.test(t)) return "cmd";
  return "";
}

function scrollConsole(force) {
  if (force || $("autoscroll").checked) consoleEl.scrollTop = consoleEl.scrollHeight;
}

async function pollLogs() {
  for (;;) {
    try {
      const data = await api(`/api/logs?after=${logSeq}&wait=${logSeq ? 20 : 0}`);
      if (data.seq < logSeq) { consoleEl.replaceChildren(); logSeq = 0; continue; }
      if (data.lines.length) {
        const frag = document.createDocumentFragment();
        for (const l of data.lines) {
          const cls = lineClass(l.text);
          frag.append(cls ? el("span", { class: cls }, l.text + "\n") : document.createTextNode(l.text + "\n"));
        }
        consoleEl.append(frag);
        while (consoleEl.childNodes.length > MAX_CONSOLE_LINES) consoleEl.firstChild.remove();
        scrollConsole();
        if (data.lines.some((l) => /changelevel|Server is hibernating|VAC secure mode/i.test(l.text))) setTimeout(refreshStatus, 1500);
      }
      logSeq = data.seq;
    } catch (_) {
      await new Promise((r) => setTimeout(r, 3000));
    }
  }
}

consoleEl.addEventListener("scroll", () => {
  const atBottom = consoleEl.scrollHeight - consoleEl.scrollTop - consoleEl.clientHeight < 30;
  $("autoscroll").checked = atBottom;
});

const cmdHistory = [];
let histPos = 0;
async function runCommand(cmd) {
  cmd = cmd.trim();
  if (!cmd) return;
  if (cmdHistory[cmdHistory.length - 1] !== cmd) cmdHistory.push(cmd);
  histPos = cmdHistory.length;
  $("autoscroll").checked = true;
  try { await api("/api/command", { command: cmd }); } catch (e) { toast(e.message, true); }
}
$("cmd-form").onsubmit = (e) => {
  e.preventDefault();
  const input = $("cmd-input");
  runCommand(input.value);
  input.value = "";
};
$("cmd-input").addEventListener("keydown", (e) => {
  if (e.key === "ArrowUp" && histPos > 0) { histPos--; e.target.value = cmdHistory[histPos]; e.preventDefault(); }
  if (e.key === "ArrowDown") {
    histPos = Math.min(cmdHistory.length, histPos + 1);
    e.target.value = cmdHistory[histPos] || "";
    e.preventDefault();
  }
});
document.querySelectorAll(".quick button").forEach((b) => b.addEventListener("click", () => runCommand(b.dataset.cmd)));

// ---------------------------------------------------------------- files
let filesLoaded = false, currentFile = null, savedContent = "";

async function loadFiles() {
  let data;
  try { data = await api("/api/files"); } catch (e) { toast(e.message, true); return; }
  filesLoaded = true;
  const list = $("file-list");
  list.replaceChildren();
  for (const f of data.files) {
    const b = el("button", { "data-id": f.id, class: f.exists ? "" : "missing", onclick: () => openFile(f.id) },
      el("span", { class: "fname" }, f.id), el("span", { class: "flabel" }, f.label));
    list.append(el("li", {}, b));
  }
  if (!currentFile && data.files.length) openFile(data.files[0].id);
}

function isDirty() { return currentFile && $("editor").value !== savedContent; }

async function openFile(id) {
  if (isDirty() && !confirm("Discard your unsaved changes?")) return;
  let f;
  try { f = await api("/api/file?id=" + encodeURIComponent(id)); } catch (e) { toast(e.message, true); return; }
  currentFile = f;
  savedContent = f.content;
  const ed = $("editor");
  ed.value = f.content;
  ed.disabled = false;
  ed.readOnly = !f.editable;
  $("file-label").textContent = f.id + (f.editable ? "" : " (read-only)");
  $("file-path").textContent = "appdata/" + f.path + (f.exists ? "" : " – not created yet");
  $("btn-file-save").disabled = !f.editable;
  $("btn-revert").disabled = !f.editable;
  document.querySelectorAll("#file-list button").forEach((b) => b.setAttribute("aria-current", String(b.dataset.id === id)));
  updateDirty();
}

function updateDirty() { $("file-dirty").hidden = !isDirty(); }
$("editor").addEventListener("input", updateDirty);
$("editor").addEventListener("keydown", (e) => {
  if (e.key === "Tab" && !e.target.readOnly) {
    e.preventDefault();
    const t = e.target, s = t.selectionStart;
    t.setRangeText("\t", s, t.selectionEnd, "end");
    updateDirty();
  }
});

async function saveFile() {
  if (!currentFile || !currentFile.editable) return;
  const content = $("editor").value;
  if (await act("/api/file", { id: currentFile.id, content }, `Saved ${currentFile.id}.`)) {
    savedContent = content;
    updateDirty();
    if (currentFile.id === "mapcycle.txt") loadMaps();
  }
}
$("btn-file-save").onclick = saveFile;
$("btn-revert").onclick = () => { if (currentFile) { $("editor").value = savedContent; updateDirty(); } };
document.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s" && !$("tab-files").hidden) { e.preventDefault(); saveFile(); }
});
window.addEventListener("beforeunload", (e) => { if (isDirty()) { e.preventDefault(); e.returnValue = ""; } });

// ---------------------------------------------------------------- settings
async function loadSettings() {
  let data;
  try { data = await api("/api/settings"); } catch (e) { toast(e.message, true); return; }
  const rows = $("settings-rows");
  rows.replaceChildren();
  for (const s of data.settings) {
    rows.append(el("tr", {}, el("td", {}, s.name), el("td", { class: s.value ? "" : "unset" }, s.value || "(empty)")));
  }
}

// ---------------------------------------------------------------- start
let saved = "overview";
try { saved = localStorage.getItem("tab") || "overview"; } catch (_) { /* ignore */ }
showTab(document.querySelector(`.tabs button[data-tab="${saved}"]`) ? saved : "overview");
refreshStatus().then(loadMaps);
setInterval(refreshStatus, 5000);
setInterval(() => { if (!mapsLoaded || !mapsLoaded.cycle.length) loadMaps(); }, 30000);
pollLogs();
