/* Nternal dashboard — vanilla JS, no build step, no dependencies. */
(() => {
  "use strict";

  const $ = (sel, root = document) => root.querySelector(sel);
  const byId = (id) => document.getElementById(id);

  const token = $('meta[name="nternal-token"]').content;
  const version = $('meta[name="nternal-version"]').content;

  const ESCAPES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
  const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (ch) => ESCAPES[ch]);

  const state = {
    data: null,
    live: false,
    busy: new Set(),
    es: null,
    retry: 900,
    editing: null,
    filterSites: "",
    filterListeners: "",
    webOnly: false,
    logs: { siteId: null, name: "", after: 0, timer: null },
    lastFetch: 0,
    quitting: false,
  };

  // ---------------------------------------------------------------------
  // Helpers
  // ---------------------------------------------------------------------

  function node(html) {
    const template = document.createElement("template");
    template.innerHTML = html.trim();
    return template.content.firstElementChild;
  }

  function setText(element, text) {
    const value = String(text ?? "");
    if (element && element.textContent !== value) element.textContent = value;
  }

  function setHTML(element, html) {
    if (element && element.dataset.sig !== html) {
      element.innerHTML = html;
      element.dataset.sig = html;
    }
  }

  const STATUS_LABEL = {
    running: "running",
    starting: "starting",
    stopped: "stopped",
    crashed: "crashed",
    unresponsive: "unresponsive",
    disabled: "disabled",
  };

  const COLOURS = [
    ["red", "Red"],
    ["orange", "Orange"],
    ["yellow", "Yellow"],
    ["green", "Green"],
    ["blue", "Blue"],
    ["purple", "Purple"],
  ];

  function statusLabel(site) {
    if (site.status === "running" && !site.healthy) return "starting";
    return STATUS_LABEL[site.status] || site.status;
  }

  function toneFor(kind) {
    return { ok: "ok", err: "err" }[kind] || "info";
  }

  function toast(message, kind = "info", ms = 4500) {
    const wrap = byId("toasts");
    while (wrap.children.length >= 4) wrap.firstElementChild.remove();
    const mark = kind === "ok" ? "ok" : kind === "err" ? "err" : "note";
    const item = node(`<div class="toast" data-kind="${toneFor(kind)}">
      <span class="t-mark">${mark}</span><span class="t-body"></span></div>`);
    item.querySelector(".t-body").textContent = String(message);
    wrap.appendChild(item);
    setTimeout(() => {
      item.style.opacity = "0";
      item.style.transition = "opacity .2s";
      setTimeout(() => item.remove(), 220);
    }, ms);
  }

  async function api(path, options = {}) {
    const method = options.method || "POST";
    const headers = { "X-Nternal-Token": token };
    let body;
    if (options.body !== undefined) {
      headers["Content-Type"] = "application/json";
      body = JSON.stringify(options.body);
    }
    const response = await fetch(path, { method, headers, body });
    let data = null;
    try {
      data = await response.json();
    } catch (_) {
      data = { ok: false, error: `Unexpected response (${response.status})` };
    }
    if (!response.ok || data.ok === false) {
      throw new Error(data.error || `Request failed (${response.status})`);
    }
    if (data.state) applyState(data.state);
    return data;
  }

  async function withBusy(key, button, fn) {
    if (state.busy.has(key)) return;
    state.busy.add(key);
    if (button) button.disabled = true;
    try {
      return await fn();
    } catch (error) {
      toast(error.message, "err", 6500);
    } finally {
      state.busy.delete(key);
      if (button && button.isConnected) button.disabled = false;
      renderSites();
      renderListeners();
    }
  }

  // ---------------------------------------------------------------------
  // State
  // ---------------------------------------------------------------------

  function applyState(data) {
    if (!data || !Array.isArray(data.sites)) return;
    state.data = data;
    state.lastFetch = Date.now();
    if (document.hidden) return;
    renderAll();
    if (state.logs.siteId) refreshLogsState();
  }

  function renderAll() {
    renderStats();
    renderConflicts();
    renderSites();
    renderListeners();
    renderSystem();
    scheduleFit();
  }

  async function poll() {
    if (state.quitting) return;
    try {
      const response = await fetch("/api/state", { headers: { "X-Nternal-Token": token } });
      if (!response.ok) return;
      applyState(await response.json());
    } catch (_) {
      /* offline */
    }
  }

  function setLive(on) {
    state.live = on;
    const dot = byId("live-dot");
    dot.dataset.live = on ? "on" : "off";
    setText(byId("live-label"), on ? "live" : "reconnecting");
  }

  function connect() {
    if (state.quitting) return;
    if (state.es) {
      try { state.es.close(); } catch (_) {}
    }
    setLive(false);
    const source = new EventSource(`/api/events?token=${encodeURIComponent(token)}`);
    state.es = source;
    source.addEventListener("state", (event) => {
      try {
        applyState(JSON.parse(event.data));
        setLive(true);
        state.retry = 900;
      } catch (error) {
        console.warn("bad state frame", error);
      }
    });
    source.onopen = () => setLive(true);
    source.onerror = () => {
      setLive(false);
      source.close();
      state.es = null;
      if (state.quitting) return;
      setTimeout(connect, state.retry);
      state.retry = Math.min(state.retry * 1.7, 8000);
      poll();
    };
  }

  // ---------------------------------------------------------------------
  // Stats
  // ---------------------------------------------------------------------

  function renderStats() {
    const data = state.data;
    if (!data) return;
    const summary = data.summary || {};
    setText(byId("stat-running"), `${summary.running || 0}/${summary.enabled || 0}`);
    const keep = (data.sites || []).filter((site) => site.keep_running && site.enabled).length;
    setText(byId("stat-running-sub"), `${keep} kept alive · ${summary.stopped || 0} stopped`);

    setText(byId("stat-conflicts"), summary.conflicts || 0);
    setText(
      byId("stat-conflicts-sub"),
      summary.critical ? `${summary.critical} critical` : "none critical"
    );

    setText(byId("stat-listeners"), summary.listeners || 0);
    setText(byId("stat-listeners-sub"), `${summary.web || 0} web app${summary.web === 1 ? "" : "s"}`);

    const watchdog = data.watchdog || {};
    setText(byId("stat-watchdog"), watchdog.enabled ? "On" : "Off");
    setText(
      byId("stat-watchdog-sub"),
      watchdog.enabled ? `every ${watchdog.interval}s` : "background restarts paused"
    );
    byId("stat-watchdog").classList.toggle("text", true);
  }

  // ---------------------------------------------------------------------
  // Conflicts
  // ---------------------------------------------------------------------

  function conflictActions(conflict) {
    const site = (state.data?.sites || []).find((item) =>
      (conflict.site_ids || []).includes(item.id)
    );
    const buttons = [];
    if (conflict.pids && conflict.pids.length) {
      buttons.push(
        `<button class="btn ghost small" data-act="kill-pid" data-pid="${conflict.pids[0]}"
           data-port="${conflict.port}">Stop blocker</button>`
      );
    }
    if (site) {
      if (conflict.kind === "not-listening") {
        buttons.push(
          `<button class="btn ghost small" data-act="restart-site" data-site="${esc(site.id)}">Restart site</button>`
        );
      } else if (conflict.kind === "duplicate-port") {
        buttons.push(
          `<button class="btn ghost small" data-act="edit-site" data-site="${esc(site.id)}">Edit site</button>`
        );
      }
    }
    return buttons.join("");
  }

  function renderConflicts() {
    const data = state.data;
    if (!data) return;
    const list = data.conflicts || [];
    const section = byId("conflict-section");
    section.hidden = list.length === 0;
    setText(byId("conflict-count"), list.length);
    const container = byId("conflict-list");
    const signature = JSON.stringify(list.map((item) => [item.id, item.severity, item.message, item.pids]));
    if (container.dataset.sig === signature) return;
    container.dataset.sig = signature;
    container.innerHTML = list
      .map(
        (conflict) => `<div class="conflict" data-sev="${esc(conflict.severity)}">
          <span class="sev">${esc(conflict.severity)}</span>
          <div class="msg">${esc(conflict.message)}</div>
          <div class="fix">${conflictActions(conflict)}</div>
        </div>`
      )
      .join("");
  }

  // ---------------------------------------------------------------------
  // Sites
  // ---------------------------------------------------------------------

  function siteRow(site) {
    return node(`<article class="site" data-id="${esc(site.id)}">
      <div class="status" data-role="status">
        <span class="dot"></span><span data-role="status-text"></span>
      </div>
      <div class="site-main">
        <div class="site-name">
          <span class="name" data-role="name"></span>
          <span class="tag" data-role="keep" hidden>keep</span>
          <span class="tag warn" data-role="off" hidden>disabled</span>
        </div>
        <div class="site-meta" data-role="meta"></div>
      </div>
      <div class="site-cmd" data-role="cmd"></div>
      <div class="site-actions">
        <a class="btn ghost small" data-role="open" target="_blank" rel="noopener noreferrer">Open</a>
        <button class="btn ghost small" data-act="toggle" data-role="toggle">Start</button>
        <button class="btn ghost small" data-act="restart">Restart</button>
        <button class="btn ghost small" data-act="logs">Logs</button>
        <button class="btn ghost small" data-act="edit">Edit</button>
      </div>
    </article>`);
  }

  function updateSiteRow(row, site) {
    row.dataset.status = site.status;
    const status = row.querySelector('[data-role="status"]');
    status.dataset.status = statusLabel(site);
    setText(status.querySelector('[data-role="status-text"]'), statusLabel(site));

    setText(row.querySelector('[data-role="name"]'), site.name);
    row.querySelector('[data-role="keep"]').hidden = !site.keep_running;
    row.querySelector('[data-role="off"]').hidden = site.enabled;

    const busy = state.busy.has(`site:${site.id}`);
    const alive = Boolean(site.alive);
    const port = site.port;

    let meta = `<a href="${esc(site.url)}" target="_blank" rel="noopener noreferrer"
      >localhost:${esc(port)}</a><span class="sep">·</span>`;
    if (site.pid) {
      meta += `<span class="mono">pid ${esc(site.pid)}</span>`;
      if (site.uptime) meta += `<span class="sep">·</span><span class="mono">up ${esc(site.uptime)}</span>`;
    } else {
      meta += `<span>${alive ? "no pid" : "not running"}</span>`;
    }
    if (site.restarts > 0) {
      meta += `<span class="sep">·</span><span class="${site.restarts > 3 ? "warn-text" : ""}">${site.restarts} restart${site.restarts === 1 ? "" : "s"}</span>`;
    }
    if (site.retry_in > 0 && !alive) {
      meta += `<span class="sep">·</span><span class="warn-text">retry in ${site.retry_in}s</span>`;
    }
    if (site.last_error && !alive) {
      meta += `<span class="sep">·</span><span class="err-text" title="${esc(site.last_error)}">${esc(site.last_error.slice(0, 90))}${site.last_error.length > 90 ? "…" : ""}</span>`;
    }
    setHTML(row.querySelector('[data-role="meta"]'), meta);

    const cmd = row.querySelector('[data-role="cmd"]');
    cmd.textContent = site.command || "adopted process — no start command";
    cmd.classList.toggle("empty", !site.command);
    cmd.title = site.command || "";

    const open = row.querySelector('[data-role="open"]');
    if (alive) {
      open.href = site.url;
      open.removeAttribute("aria-disabled");
      open.style.opacity = "";
      open.style.pointerEvents = "";
    } else {
      open.removeAttribute("href");
      open.setAttribute("aria-disabled", "true");
      open.style.opacity = "0.4";
      open.style.pointerEvents = "none";
    }

    const toggle = row.querySelector('[data-role="toggle"]');
    row.querySelectorAll("button[data-act]").forEach((button) => {
      button.disabled = busy;
    });
    toggle.textContent = alive ? "Stop" : "Start";
    toggle.disabled = busy || (!site.command && !alive);
    toggle.title = !site.command && !alive ? "Adopted process has no start command" : "";
    row.querySelector('[data-act="restart"]').disabled = busy || !site.command;
    row.classList.toggle("busy", busy);
  }

  function renderSites() {
    const data = state.data;
    if (!data) return;
    const all = data.sites || [];
    const query = state.filterSites.trim().toLowerCase();
    const sites = query
      ? all.filter((site) =>
          `${site.name} ${site.port} ${site.command} ${site.status}`.toLowerCase().includes(query)
        )
      : all;

    const list = byId("site-list");
    const existing = new Map(Array.from(list.children).map((child) => [child.dataset.id, child]));
    let cursor = 0;
    for (const site of sites) {
      let row = existing.get(site.id);
      if (!row) row = siteRow(site);
      updateSiteRow(row, site);
      existing.delete(site.id);
      const current = list.children[cursor];
      if (current !== row) list.insertBefore(row, current || null);
      cursor += 1;
    }
    existing.forEach((row) => row.remove());

    byId("sites-count").textContent = String(all.length);
    byId("sites-empty").hidden = all.length > 0;
    byId("sites-no-match").hidden = !(all.length > 0 && sites.length === 0);
    byId("site-filter").placeholder = all.length
      ? `Filter ${all.length} site${all.length === 1 ? "" : "s"}…`
      : "Filter sites…";
  }

  // ---------------------------------------------------------------------
  // Listeners
  // ---------------------------------------------------------------------

  function listenerRow(item) {
    return node(`<article class="port" data-key="${esc(item.key)}">
      <div class="port-head">
        <label class="pin" data-role="pin" title="Pin this port to the top">
          <input type="checkbox" data-act="favorite" data-role="favorite">
          <span>Pin</span>
        </label>
        <span class="port-num"></span>
        <select class="colour" data-role="colour" title="Highlight colour" aria-label="Highlight colour">
          <option value="">Colour</option>
          ${COLOURS.map(([value, label]) => `<option value="${value}">${label}</option>`).join("")}
        </select>
      </div>
      <div class="port-title">
        <span class="port-name" data-role="name"></span>
        <span class="port-tags">
          <span class="badge http" data-role="web" hidden></span>
          <span class="badge self" data-role="self" hidden>nternal</span>
          <span class="badge managed" data-role="managed" hidden>managed</span>
        </span>
      </div>
      <div class="port-sub" data-role="sub" hidden></div>
      <div class="port-cmd" data-role="cmd"></div>
      <dl class="port-meta">
        <dt>PID</dt><dd data-role="pid"></dd>
        <dt>User</dt><dd data-role="user"></dd>
        <dt>Address</dt><dd data-role="addr"></dd>
      </dl>
      <div class="port-actions">
        <button class="btn small ghost" data-act="rename" data-role="rename">Rename</button>
        <button class="btn small ghost" data-act="detect" data-role="detect">Identify</button>
        <button class="btn small ghost" data-act="adopt" data-role="adopt">Adopt</button>
        <button class="btn small ghost danger" data-act="kill" data-role="kill">Stop</button>
      </div>
    </article>`);
  }

  function updateListenerRow(row, item) {
    const site = (state.data.sites || []).find((entry) => entry.id === item.site_id);
    const software = (item.software || "").trim();
    const derived = software && software !== item.process;
    const name = item.custom_name
      || (item.is_self ? "Nternal dashboard" : "")
      || (site ? site.name : "")
      || (derived ? software : item.title)
      || item.process
      || "unknown process";

    row.dataset.color = item.color || "";
    const favorite = item.favorite === true;
    row.dataset.favorite = favorite ? "true" : "false";
    const pin = row.querySelector('[data-role="favorite"]');
    pin.checked = favorite;
    pin.title = favorite ? "Unpin this port" : "Pin this port to the top";
    const colour = row.querySelector('[data-role="colour"]');
    colour.value = item.color || "";
    colour.title = item.color ? `Highlight: ${item.color}` : "Highlight colour";

    row.querySelector(".port-num").textContent = item.port;
    setText(row.querySelector('[data-role="name"]'), name);

    let sub = "";
    if (item.title && item.title !== name) sub = item.title;
    else if (software && software !== name) sub = software;
    else if (item.process && item.process !== name) sub = item.process;
    const subNode = row.querySelector('[data-role="sub"]');
    subNode.hidden = !sub;
    setText(subNode, sub);

    const cmd = row.querySelector('[data-role="cmd"]');
    const cmdText = item.cmdline || (item.web ? "HTTP server" : "");
    cmd.hidden = !cmdText;
    cmd.textContent = cmdText;
    cmd.title = cmdText;
    setText(row.querySelector('[data-role="pid"]'), item.pid ?? "—");
    setText(row.querySelector('[data-role="user"]'), item.user || "—");
    setText(row.querySelector('[data-role="addr"]'), item.address);

    const web = row.querySelector('[data-role="web"]');
    web.hidden = !item.web;
    if (item.web) {
      web.textContent = item.http_status ? `http ${item.http_status}` : "web";
      web.title = item.title ? `${item.title}${item.process ? " - " + item.process : ""}` : "";
    }
    row.querySelector('[data-role="self"]').hidden = !item.is_self;
    const managed = row.querySelector('[data-role="managed"]');
    managed.hidden = !site || item.is_self;
    managed.textContent = "managed";

    const busy = state.busy.has(`listener:${item.key}`);
    const rename = row.querySelector('[data-role="rename"]');
    rename.disabled = busy;
    rename.title = item.custom_name
      ? "Change or clear the saved name for this port"
      : "Save a name for this port";

    const detect = row.querySelector('[data-role="detect"]');
    detect.hidden = item.web || !item.pid;
    detect.disabled = busy || !item.pid;
    const adopt = row.querySelector('[data-role="adopt"]');
    adopt.hidden = Boolean(site) || item.is_self;
    adopt.disabled = busy || !item.pid;
    const kill = row.querySelector('[data-role="kill"]');
    kill.hidden = item.is_self;
    kill.disabled = busy || !item.pid || !item.can_kill;
    kill.title = !item.pid
      ? "Nternal cannot see the owner of this socket"
      : !item.can_kill
      ? "Owned by another user - admin rights would be required"
      : "Terminate this process";
  }

  function renderListeners() {
    const data = state.data;
    if (!data) return;
    const all = data.listeners || [];
    const query = state.filterListeners.trim().toLowerCase();
    const items = all.filter((item) => {
      if (state.webOnly && !item.web) return false;
      if (!query) return true;
      const haystack = `${item.port} ${item.process} ${item.software} ${item.name} ${item.title} ${item.cmdline} ${item.user} ${item.pid}`;
      return haystack.toLowerCase().includes(query);
    }).sort((a, b) =>
      (Number(Boolean(b.favorite)) - Number(Boolean(a.favorite))) || (a.port - b.port)
    );

    const body = byId("listener-body");
    const existing = new Map(Array.from(body.children).map((child) => [child.dataset.key, child]));
    let cursor = 0;
    for (const item of items) {
      let row = existing.get(item.key);
      if (!row) row = listenerRow(item);
      updateListenerRow(row, item);
      existing.delete(item.key);
      const current = body.children[cursor];
      if (current !== row) body.insertBefore(row, current || null);
      cursor += 1;
    }
    existing.forEach((row) => row.remove());

    byId("listeners-count").textContent = String(all.length);
    const empty = byId("listeners-empty");
    empty.hidden = items.length > 0;
    empty.querySelector("p").textContent = all.length
      ? "No listeners match the current filter."
      : "No listening TCP sockets found.";
    scheduleFit();
  }

  // Fit every port box into the panel without page scrolling: choose as many
  // columns as the width allows, then squeeze rows to the remaining height.
  let fitFrame = 0;

  function scheduleFit() {
    if (!fitFrame) fitFrame = requestAnimationFrame(fitPorts);
  }

  function fitPorts() {
    fitFrame = 0;
    const grid = byId("listener-body");
    if (!grid) return;
    const style = getComputedStyle(grid);
    const colGap = parseFloat(style.columnGap) || 8;
    const rowGap = parseFloat(style.rowGap) || 8;
    const padX = (parseFloat(style.paddingLeft) || 0) + (parseFloat(style.paddingRight) || 0);
    const padY = (parseFloat(style.paddingTop) || 0) + (parseFloat(style.paddingBottom) || 0);
    const width = grid.clientWidth - padX;
    const height = grid.clientHeight - padY;
    if (width <= 0 || height <= 0) return;

    const count = grid.querySelectorAll(".port").length;
    let min = width < 900 ? 178 : 235;
    let cols = 1;
    let rows = 1;
    let rowHeight = height;
    // When there are more boxes than the height allows, trade width for extra
    // columns until the boxes are still usable. A crowded machine then never
    // spills out of the panel.
    for (;;) {
      cols = Math.max(1, Math.floor((width + colGap) / (min + colGap)));
      if (count > 0) cols = Math.min(cols, count);
      rows = Math.max(1, Math.ceil(count / cols));
      rowHeight = (height - rowGap * (rows - 1)) / rows;
      if (rowHeight >= 64 || min <= 148 || cols >= Math.max(count, 1)) break;
      min -= 12;
    }

    grid.style.gridTemplateColumns = `repeat(${cols}, minmax(0, 1fr))`;
    grid.style.gridAutoRows = `${Math.max(0, rowHeight)}px`;
    grid.dataset.density =
      rowHeight >= 225 ? "full"
      : rowHeight >= 198 ? "tight"
      : rowHeight >= 150 ? "compact"
      : rowHeight >= 88 ? "dense"
      : rowHeight >= 64 ? "mini"
      : "micro";
  }

  // ---------------------------------------------------------------------
  // System / footer
  // ---------------------------------------------------------------------

  function renderSystem() {
    const data = state.data;
    if (!data) return;
    const system = data.system || {};
    setText(byId("sys-host"), system.hostname || "—");
    setText(byId("sys-platform"), `${system.platform || ""} · python ${system.python || ""}`);
    setText(byId("version"), version);
    setText(byId("footer-uptime"), `manager up ${system.manager_uptime || "0s"} · ${system.user || ""}`);
  }

  // ---------------------------------------------------------------------
  // Site form
  // ---------------------------------------------------------------------

  function suggestPort() {
    const used = new Set([
      ...(state.data?.listeners || []).map((item) => item.port),
      ...(state.data?.sites || []).map((site) => site.port),
    ]);
    let port = 8000;
    while (used.has(port) && port < 9000) port += 1;
    return port;
  }

  function openSiteDialog(site, prefill) {
    const dialog = byId("site-dialog");
    const form = byId("site-form");
    form.reset();
    byId("site-error").hidden = true;
    state.editing = site ? site.id : null;
    setText(byId("site-dialog-title"), site ? `Edit ${site.name}` : "Add site");
    byId("site-delete").hidden = !site;

    if (site) {
      form.elements.name.value = site.name;
      form.elements.port.value = site.port;
      form.elements.command.value = site.command || "";
      form.elements.cwd.value = site.cwd || "";
      form.elements.health_path.value = site.health_path || "/";
      form.elements.probe.value = site.probe || "auto";
      form.elements.env.value = Object.entries(site.env || {}).map(([key, value]) => `${key}=${value}`).join("\n");
      form.elements.keep_running.checked = Boolean(site.keep_running);
      form.elements.enabled.checked = Boolean(site.enabled);
    } else {
      const data = prefill || {};
      form.elements.port.value = data.port || suggestPort();
      form.elements.name.value = data.name || "";
      form.elements.command.value = data.command || "";
      form.elements.cwd.value = data.cwd || "";
      form.elements.health_path.value = data.health_path || "/";
      form.elements.probe.value = data.probe || "auto";
      form.elements.keep_running.checked = false;
      form.elements.enabled.checked = true;
      setTimeout(() => form.elements.name.focus(), 40);
    }
    updatePortHint();
    dialog.showModal();
  }

  function updatePortHint() {
    const form = byId("site-form");
    const hint = byId("port-hint");
    const port = Number(form.elements.port.value);
    hint.classList.remove("bad", "warn");
    if (!port) {
      hint.textContent = "";
      return;
    }
    const listener = (state.data?.listeners || []).find((item) => item.port === port);
    const clash = (state.data?.sites || []).find(
      (site) => site.port === port && site.id !== state.editing
    );
    if (listener) {
      const owner = listener.name || listener.process || "a process";
      hint.textContent = `In use now by ${owner}${listener.pid ? ` (pid ${listener.pid})` : ""}.`;
      hint.classList.add("bad");
    } else if (clash) {
      hint.textContent = `Also configured for "${clash.name}".`;
      hint.classList.add("warn");
    } else {
      hint.textContent = "Free right now.";
    }
  }

  function parseEnv(text) {
    const env = {};
    for (const raw of String(text || "").split(/\r?\n/)) {
      const line = raw.trim();
      if (!line || line.startsWith("#")) continue;
      const index = line.indexOf("=");
      if (index < 1) throw new Error(`Invalid environment line: ${line}`);
      env[line.slice(0, index).trim()] = line.slice(index + 1).trim();
    }
    return env;
  }

  async function submitSite(event) {
    event.preventDefault();
    const form = byId("site-form");
    const errorBox = byId("site-error");
    errorBox.hidden = true;
    const save = byId("site-save");
    const fields = form.elements;
    const payload = {
      name: fields.name.value.trim(),
      port: Number(fields.port.value),
      command: fields.command.value.trim(),
      cwd: fields.cwd.value.trim(),
      health_path: fields.health_path.value.trim() || "/",
      probe: fields.probe.value,
      keep_running: fields.keep_running.checked,
      enabled: fields.enabled.checked,
    };
    try {
      payload.env = parseEnv(fields.env.value);
      if (!payload.name) throw new Error("Give the site a name.");
      if (!payload.port || payload.port < 1 || payload.port > 65535) throw new Error("Port must be 1-65535.");
      if (!payload.command) throw new Error("A start command is required.");
    } catch (error) {
      errorBox.textContent = error.message;
      errorBox.hidden = false;
      return;
    }
    save.disabled = true;
    save.textContent = "Saving…";
    try {
      if (state.editing) {
        await api(`/api/sites/${encodeURIComponent(state.editing)}`, {
          method: "PATCH",
          body: payload,
        });
        toast("Site updated.", "ok");
      } else {
        await api("/api/sites", { body: payload });
        toast(`Added "${payload.name}".`, "ok");
      }
      byId("site-dialog").close();
    } catch (error) {
      errorBox.textContent = error.message;
      errorBox.hidden = false;
    } finally {
      save.disabled = false;
      save.textContent = "Save site";
    }
  }

  // ---------------------------------------------------------------------
  // Logs
  // ---------------------------------------------------------------------

  async function openLogs(site) {
    state.logs.siteId = site.id;
    state.logs.name = site.name;
    state.logs.after = 0;
    setText(byId("logs-title"), `Logs — ${site.name}`);
    refreshLogsState();
    const pre = byId("logs-pre");
    pre.textContent = "";
    byId("logs-dialog").showModal();
    await fetchLogs(true);
    clearInterval(state.logs.timer);
    state.logs.timer = setInterval(() => {
      if (state.logs.siteId) fetchLogs(false);
    }, 1200);
  }

  function refreshLogsState() {
    const site = (state.data?.sites || []).find((item) => item.id === state.logs.siteId);
    if (!site) return;
    const badge = byId("logs-state");
    badge.textContent = site.status;
    badge.className = "count";
  }

  async function fetchLogs(initial) {
    const id = state.logs.siteId;
    if (!id) return;
    try {
      const response = await fetch(
        `/api/sites/${encodeURIComponent(id)}/logs?after=${state.logs.after}`,
        { headers: { "X-Nternal-Token": token } }
      );
      if (!response.ok) return;
      const data = await response.json();
      if (id !== state.logs.siteId) return;
      if (data.lines && data.lines.length) {
        const pre = byId("logs-pre");
        const follow = byId("logs-follow").checked;
        const atBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 30;
        const text = data.lines.map((line) => line.text).join("\n") + "\n";
        pre.textContent += text;
        if (pre.textContent.length > 400_000) {
          pre.textContent = pre.textContent.slice(-300_000);
        }
        state.logs.after = data.next;
        if (follow && (initial || atBottom)) pre.scrollTop = pre.scrollHeight;
      }
    } catch (_) {
      /* ignore transient log fetch errors */
    }
  }

  function closeLogs() {
    clearInterval(state.logs.timer);
    state.logs.timer = null;
    state.logs.siteId = null;
    state.logs.after = 0;
  }

  // ---------------------------------------------------------------------
  // Actions
  // ---------------------------------------------------------------------

  const siteActionPaths = {
    start: "start",
    stop: "stop",
    restart: "restart",
  };

  async function siteAction(site, action, button) {
    if (!siteActionPaths[action]) return;
    await withBusy(`site:${site.id}`, button, async () => {
      const data = await api(`/api/sites/${encodeURIComponent(site.id)}/${siteActionPaths[action]}`);
      toast(data.message || `Site ${action} requested.`, "ok");
    });
  }

  async function killListener(item, button) {
    const label = item.name || item.process || `pid ${item.pid}`;
    if (!confirm(`Stop ${label} on port ${item.port}?`)) return;
    await withBusy(`listener:${item.key}`, button, async () => {
      const data = await api("/api/listeners/kill", { body: { pid: item.pid, port: item.port } });
      toast(data.message || "Process stopped.", "ok");
    });
  }

  async function adoptListener(item, button) {
    const guess = item.custom_name || item.software || item.title || item.process || `Port ${item.port}`;
    const name = prompt(`Add port ${item.port} as a managed site. Name:`, guess);
    if (name === null) return;
    await withBusy(`listener:${item.key}`, button, async () => {
      const data = await api("/api/sites/adopt", {
        body: { pid: item.pid, port: item.port, name: name.trim() || undefined },
      });
      toast(data.message || "Added to managed sites.", "ok");
    });
  }

  async function renameListener(item) {
    const label = item.software || item.process || `port ${item.port}`;
    const name = prompt(
      `Name for port ${item.port} (${label}).\nLeave blank to clear the saved name.`,
      item.custom_name || ""
    );
    if (name === null) return;
    await withBusy(`listener:${item.key}`, null, async () => {
      const data = await api("/api/listeners/name", {
        body: { port: item.port, name: name.trim() },
      });
      toast(data.message || "Name saved.", "ok");
    });
  }

  async function toggleFavorite(item, button) {
    await withBusy(`listener:${item.key}`, button, async () => {
      const data = await api("/api/listeners/favorite", {
        body: { port: item.port, favorite: !item.favorite },
      });
      toast(data.message || "Updated.", "ok");
    });
  }

  async function setListenerColor(item, color, button) {
    await withBusy(`listener:${item.key}`, button, async () => {
      const data = await api("/api/listeners/color", {
        body: { port: item.port, color },
      });
      toast(data.message || "Colour saved.", "ok");
    });
  }

  async function identifyListener(item, button) {
    await withBusy(`listener:${item.key}`, button, async () => {
      const data = await api("/api/listeners/probe", { body: { port: item.port } });
      const probe = data.probe || {};
      if (probe.web) toast(`Port ${item.port}: HTTP ${probe.status} ${probe.title || ""}`.trim(), "ok");
      else toast(`Port ${item.port} did not answer HTTP.`, "err");
    });
  }

  function findSite(id) {
    return (state.data?.sites || []).find((site) => site.id === id);
  }

  function findListener(key) {
    return (state.data?.listeners || []).find((item) => item.key === key);
  }

  // ---------------------------------------------------------------------
  // Wiring
  // ---------------------------------------------------------------------

  function wire() {
    window.addEventListener("resize", scheduleFit);
    if (typeof ResizeObserver === "function") {
      new ResizeObserver(scheduleFit).observe(byId("listeners-panel"));
    }

    byId("btn-add").addEventListener("click", () => openSiteDialog(null));
    byId("btn-add-empty").addEventListener("click", () => openSiteDialog(null));
    byId("btn-ensure").addEventListener("click", (event) =>
      withBusy("global:ensure", event.currentTarget, async () => {
        const data = await api("/api/ensure");
        const started = data.started || [];
        const failed = data.failed || [];
        if (failed.length) {
          toast(`${failed.length} site${failed.length === 1 ? "" : "s"} could not start: ${failed[0].error}`, "err", 8000);
        } else {
          toast(started.length ? `Started ${started.join(", ")}.` : "Everything was already running.", "ok");
        }
      })
    );
    byId("btn-scan").addEventListener("click", (event) =>
      withBusy("global:scan", event.currentTarget, async () => {
        await api("/api/scan");
        toast("Rescanned ports.", "ok");
      })
    );
    byId("btn-start-all").addEventListener("click", (event) =>
      withBusy("global:start-all", event.currentTarget, async () => {
        const data = await api("/api/sites/start-all");
        toast(`Started ${(data.started || []).length} site(s).`, data.ok ? "ok" : "err");
      })
    );
    byId("btn-stop-all").addEventListener("click", (event) =>
      withBusy("global:stop-all", event.currentTarget, async () => {
        const sites = (state.data?.sites || []).filter((site) => site.alive);
        if (!sites.length) return toast("Nothing is running.");
        if (!confirm(`Stop ${sites.length} running site(s)?`)) return;
        const data = await api("/api/sites/stop-all");
        toast(`Stopped ${(data.stopped || []).length} site(s).`, "ok");
      })
    );

    byId("btn-demo").addEventListener("click", (event) =>
      withBusy("global:demo", event.currentTarget, async () => {
        const data = await api("/api/demo");
        toast(data.message || "Demo site added.", "ok");
      })
    );

    byId("site-filter").addEventListener("input", (event) => {
      state.filterSites = event.currentTarget.value;
      renderSites();
    });
    byId("listener-filter").addEventListener("input", (event) => {
      state.filterListeners = event.currentTarget.value;
      renderListeners();
    });
    byId("web-only").addEventListener("change", (event) => {
      state.webOnly = event.currentTarget.checked;
      renderListeners();
    });

    byId("site-form").addEventListener("submit", submitSite);
    byId("site-form").elements.port?.addEventListener("input", updatePortHint);
    byId("site-delete").addEventListener("click", async () => {
      const site = findSite(state.editing);
      if (!site) return;
      if (!confirm(`Delete "${site.name}"? The process will be stopped and the site removed.`)) return;
      try {
        await api(`/api/sites/${encodeURIComponent(site.id)}`, { method: "DELETE" });
        byId("site-dialog").close();
        toast(`Deleted "${site.name}".`, "ok");
      } catch (error) {
        toast(error.message, "err");
      }
    });

    byId("logs-dialog").addEventListener("close", closeLogs);
    byId("logs-clear").addEventListener("click", async () => {
      const id = state.logs.siteId;
      if (!id) return;
      try {
        await api(`/api/sites/${encodeURIComponent(id)}/logs/clear`);
        byId("logs-pre").textContent = "";
        state.logs.after = 0;
        toast("Log buffer cleared.", "ok");
      } catch (error) {
        toast(error.message, "err");
      }
    });

    byId("btn-quit").addEventListener("click", () => {
      byId("quit-form").elements.stop_sites.checked = false;
      byId("quit-dialog").showModal();
    });
    byId("quit-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      const stopSites = byId("quit-form").elements.stop_sites.checked;
      try {
        const data = await api("/api/shutdown", { body: { stop_sites: stopSites } });
        state.quitting = true;
        byId("quit-dialog").close();
        if (state.es) {
          state.es.close();
          state.es = null;
        }
        setLive(false);
        setText(byId("live-label"), "shut down");
        byId("btn-quit").disabled = true;
        toast(data.message || "Nternal is shutting down.", "ok", 8000);
      } catch (error) {
        toast(error.message, "err");
      }
    });

    byId("btn-settings").addEventListener("click", () => {
      const watchdog = state.data?.watchdog || {};
      const form = byId("settings-form");
      form.elements.enabled.checked = Boolean(watchdog.enabled);
      form.elements.interval.value = watchdog.interval ?? 5;
      form.elements.max_restarts.value = watchdog.max_restarts ?? 6;
      byId("settings-dialog").showModal();
    });
    byId("settings-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      const form = byId("settings-form");
      try {
        await api("/api/settings", {
          body: {
            enabled: form.elements.enabled.checked,
            interval: Number(form.elements.interval.value),
            max_restarts: Number(form.elements.max_restarts.value),
          },
        });
        byId("settings-dialog").close();
        toast("Settings saved.", "ok");
      } catch (error) {
        toast(error.message, "err");
      }
    });

    document.addEventListener("change", async (event) => {
      const colour = event.target.closest('[data-role="colour"]');
      if (!colour) return;
      const listener = findListener(colour.closest("[data-key]")?.dataset.key);
      if (!listener) return;
      await setListenerColor(listener, colour.value, colour);
    });

    document.addEventListener("click", async (event) => {
      const closer = event.target.closest("[data-close]");
      if (closer) {
        closer.closest("dialog")?.close();
        return;
      }
      const button = event.target.closest("[data-act]");
      if (!button) return;
      const action = button.dataset.act;
      const row = button.closest("[data-id]");
      const site = row ? findSite(row.dataset.id) : null;

      if (action === "toggle" && site) {
        await siteAction(site, site.alive ? "stop" : "start", button);
      } else if (action === "restart" && site) {
        await siteAction(site, "restart", button);
      } else if (action === "logs" && site) {
        await openLogs(site);
      } else if (action === "edit" && site) {
        openSiteDialog(site);
      } else if (action === "kill-pid") {
        const port = Number(button.dataset.port);
        const pid = Number(button.dataset.pid);
        if (!confirm(`Terminate pid ${pid} on port ${port}?`)) return;
        await withBusy(`blk:${pid}`, button, async () => {
          const data = await api("/api/listeners/kill", { body: { pid, port } });
          toast(data.message || "Stopped.", "ok");
        });
      } else if (action === "restart-site") {
        const target = findSite(button.dataset.site);
        if (target) await siteAction(target, "restart", button);
      } else if (action === "edit-site") {
        const target = findSite(button.dataset.site);
        if (target) openSiteDialog(target);
      } else if (action === "kill" || action === "adopt" || action === "detect"
        || action === "rename" || action === "favorite") {
        const listener = findListener(button.closest("[data-key]")?.dataset.key);
        if (!listener) return;
        if (action === "kill") await killListener(listener, button);
        else if (action === "adopt") await adoptListener(listener, button);
        else if (action === "rename") await renameListener(listener);
        else if (action === "favorite") await toggleFavorite(listener, button);
        else await identifyListener(listener, button);
      }
    });

    document.addEventListener("keydown", (event) => {
      const target = event.target;
      const typing =
        target && (target.tagName === "INPUT" || target.tagName === "TEXTAREA" ||
          target.tagName === "SELECT" || target.isContentEditable);
      const dialogOpen = Boolean(document.querySelector("dialog[open]"));
      if (event.key === "Escape" && !dialogOpen && typing) {
        target.blur();
        return;
      }
      if (typing || dialogOpen || event.metaKey || event.ctrlKey || event.altKey) return;
      if (event.key === "n" || event.key === "N") {
        event.preventDefault();
        openSiteDialog(null);
      } else if (event.key === "r" || event.key === "R") {
        event.preventDefault();
        byId("btn-scan").click();
      } else if (event.key === "/") {
        event.preventDefault();
        byId("site-filter").focus();
      }
    });

    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) {
        poll();
        renderAll();
      }
    });
  }

  // ---------------------------------------------------------------------
  // Boot
  // ---------------------------------------------------------------------

  wire();
  connect();
  poll();
  setInterval(() => {
    if (!state.live) poll();
    else if (Date.now() - state.lastFetch > 12000) poll();
  }, 5000);
})();
