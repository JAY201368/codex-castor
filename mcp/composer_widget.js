(() => {
  "use strict";

  const WIDGET_VERSION = "1.0.1";
  if (globalThis.__codexCastorWidget?.version === WIDGET_VERSION) return;
  globalThis.__codexCastorWidget?.dispose();

  const rootSelector = '[data-codex-castor-root="composer"]';
  const cardSelector = ".surface-composer-card";
  const modelSelector = '[data-testid="model-selector-trigger"]';
  const portalId = "codex-castor-composer-popover";
  const ownSelector = `${rootSelector}, #${portalId}`;
  const mounts = new Map();
  const pending = new Map();
  const requestPrefix = `${Date.now()}-${Math.random().toString(36).slice(2)}`;
  let nextRequest = 0;
  let state = { settings: { fast_mode: false }, quota: null };
  let active = null;
  let refreshing = false;
  let pendingFast = null;
  let quotaError = "";
  let fastError = "";
  let frame = 0;
  let observer;
  let disposed = false;

  const style = document.createElement("style");
  style.textContent = `
    ${ownSelector} {
      --cc-popover: var(--popover, #fff);
      --cc-foreground: var(--popover-foreground, var(--foreground, #182336));
      --cc-muted: var(--muted-foreground, #606d7f);
      --cc-border: var(--border, #e4e8ee);
      --cc-hover: var(--accent, #f2f4f7);
      --cc-track: #e4e8ee;
      --cc-fast: #a65008;
      --cc-switch-on: #9b510e;
      --cc-error: #b91c1c;
      --cc-quota-green: #1e9e4a;
      --cc-quota-blue: #2f7cf6;
      --cc-quota-yellow: #d99100;
      --cc-quota-red: #dc362e;
      --cc-sans: "Google Sans Flex", "Google Sans", system-ui, -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
      font-family: var(--cc-sans);
    }
    ${rootSelector}[data-cc-theme="dark"], #${portalId}[data-cc-theme="dark"] {
      --cc-popover: var(--popover, #1b2029);
      --cc-foreground: var(--popover-foreground, var(--foreground, #ecf0f5));
      --cc-muted: var(--muted-foreground, #9ca9ba);
      --cc-border: var(--border, #394351);
      --cc-hover: var(--accent, #242b36);
      --cc-track: #394351;
      --cc-fast: #fbbf24;
      --cc-switch-on: #b96b14;
      --cc-error: #f87171;
      --cc-quota-green: #4ade80;
      --cc-quota-blue: #60a5fa;
      --cc-quota-yellow: #facc15;
      --cc-quota-red: #f87171;
    }
    ${rootSelector} { display: inline-flex; align-items: center; flex: none; }
    ${rootSelector} .cc-trigger, #${portalId} button {
      appearance: none; border: 0; background: transparent; color: inherit;
      font: inherit; cursor: pointer; box-sizing: border-box;
    }
    ${rootSelector} .cc-trigger {
      display: inline-flex; align-items: center; justify-content: center; gap: 4px;
      height: 28px; min-width: 28px; padding: 0 6px; border-radius: 6px;
      border: 1px solid transparent; color: var(--cc-muted);
    }
    ${rootSelector} .cc-trigger:hover, ${rootSelector} .cc-trigger[aria-expanded="true"] {
      background: var(--cc-hover);
    }
    ${rootSelector} .cc-trigger[data-fast="true"] { color: var(--cc-fast); }
    ${rootSelector} .cc-trigger-label { font-size: 11px; font-weight: 550; }
    ${rootSelector} [hidden], #${portalId} [hidden] { display: none !important; }
    ${rootSelector} button:focus-visible, #${portalId} button:focus-visible {
      outline: 2px solid var(--cc-foreground); outline-offset: 2px;
    }
    #${portalId} {
      position: fixed; z-index: 2147483000; box-sizing: border-box;
      width: 276px; max-width: calc(100vw - 16px); max-height: calc(100vh - 16px);
      overflow: auto; padding: 12px; border: 1px solid var(--cc-border); border-radius: 10px;
      background: var(--cc-popover); color: var(--cc-foreground);
      box-shadow: 0 5px 16px rgb(0 0 0 / 0.16);
      line-height: 1.4; font-size: 12.5px;
    }
    #${portalId} .cc-header, #${portalId} .cc-fast-row {
      display: flex; justify-content: space-between; align-items: center; gap: 8px;
    }
    #${portalId} .cc-title { font-weight: 600; }
    #${portalId} .cc-time, #${portalId} .cc-subtitle { color: var(--cc-muted); font-size: 11px; }
    #${portalId} .cc-time, #${portalId} .cc-percent { font-variant-numeric: tabular-nums; }
    #${portalId} .cc-quota {
      width: 100%; display: block; margin-top: 4px; padding: 6px 0;
      text-align: start; border-radius: 4px;
    }
    #${portalId} .cc-quota:hover { background: var(--cc-hover); }
    #${portalId} .cc-windows {
      display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); row-gap: 8px;
    }
    #${portalId} .cc-windows > :nth-child(even) {
      border-inline-start: 1px solid var(--cc-border); padding-inline-start: 8px;
    }
    #${portalId} .cc-window {
      display: inline-flex; align-items: center; gap: 5px; white-space: nowrap; font-size: 11px;
    }
    #${portalId} .cc-window[data-tier="green"] { --cc-quota-color: var(--cc-quota-green); }
    #${portalId} .cc-window[data-tier="blue"] { --cc-quota-color: var(--cc-quota-blue); }
    #${portalId} .cc-window[data-tier="yellow"] { --cc-quota-color: var(--cc-quota-yellow); }
    #${portalId} .cc-window[data-tier="red"] { --cc-quota-color: var(--cc-quota-red); }
    #${portalId} .cc-label, #${portalId} .cc-empty { color: var(--cc-muted); }
    #${portalId} .cc-percent { color: var(--cc-quota-color); font-family: var(--cc-sans); }
    #${portalId} .cc-quota-meter {
      width: 24px; min-width: 8px; height: 4px; border-radius: 4px;
      overflow: hidden; background: var(--cc-track);
    }
    #${portalId} .cc-quota-fill {
      display: block; height: 100%; border-radius: inherit; background: var(--cc-quota-color);
      transition: width 240ms ease, background-color 240ms ease;
    }
    #${portalId} .cc-divider { border-top: 1px solid var(--cc-border); margin: 10px 0; }
    #${portalId} .cc-fast-label { font-weight: 550; }
    #${portalId} .cc-switch {
      position: relative; flex: none; width: 34px; height: 19px; padding: 0;
      border-radius: 10px; background: var(--cc-muted);
      transition: background-color 150ms ease;
    }
    #${portalId} .cc-switch[aria-checked="true"] { background: var(--cc-switch-on); }
    #${portalId} .cc-switch::before {
      content: ""; position: absolute; top: 3px; left: 3px; width: 13px; height: 13px;
      border-radius: 50%; background: #fff; transition: transform 150ms ease;
    }
    #${portalId} .cc-switch[aria-checked="true"]::before { transform: translateX(15px); }
    #${portalId} button[aria-busy="true"] { cursor: progress; }
    #${portalId} .cc-error { color: var(--cc-error); font-size: 11px; margin: 4px 0 0; }
    #${portalId} ::selection { background: var(--cc-hover); color: var(--cc-foreground); }
    @media (max-width: 225px) {
      #${portalId} .cc-windows { grid-template-columns: 1fr; }
      #${portalId} .cc-windows > :nth-child(even) { border-inline-start: 0; padding-inline-start: 0; }
    }
    @media (prefers-reduced-motion: reduce) {
      #${portalId} .cc-quota-fill, #${portalId} .cc-switch, #${portalId} .cc-switch::before { transition: none; }
    }
  `;

  function node(tag, className, text) {
    const element = document.createElement(tag);
    element.className = className;
    if (text !== undefined) element.textContent = text;
    return element;
  }

  const portal = node("div", "cc-popover");
  portal.id = portalId;
  portal.setAttribute("role", "dialog");
  portal.setAttribute("aria-label", "Codex");
  const header = node("div", "cc-header");
  const updated = node("span", "cc-time");
  updated.setAttribute("role", "status");
  header.append(node("span", "cc-title", "Codex"), updated);
  const quota = node("button", "cc-quota");
  quota.type = "button";
  const windows = node("span", "cc-windows");
  const empty = node("span", "cc-empty", "Quota unavailable — click to refresh");
  quota.append(windows, empty);
  quota.addEventListener("click", refreshQuota);
  const quotaNotice = node("p", "cc-error");
  quotaNotice.setAttribute("role", "alert");
  const fastRow = node("div", "cc-fast-row");
  const fastCopy = node("div", "cc-fast-copy");
  const subtitle = node("div", "cc-subtitle", "2x speed · higher usage");
  subtitle.id = "codex-castor-fast-description";
  fastCopy.append(node("div", "cc-fast-label", "Fast mode"), subtitle);
  const fastSwitch = node("button", "cc-switch");
  fastSwitch.type = "button";
  fastSwitch.setAttribute("role", "switch");
  fastSwitch.setAttribute("aria-label", "Fast mode");
  fastSwitch.setAttribute("aria-describedby", subtitle.id);
  fastSwitch.dataset.testid = "codex-castor-fast-switch";
  fastSwitch.addEventListener("click", toggleFast);
  fastRow.append(fastCopy, fastSwitch);
  const fastNotice = node("p", "cc-error");
  fastNotice.setAttribute("role", "alert");
  portal.append(header, quota, quotaNotice, node("div", "cc-divider"), fastRow, fastNotice);

  function request(method, params = {}) {
    return new Promise((resolve, reject) => {
      const id = `${requestPrefix}-${++nextRequest}`;
      const timeout = setTimeout(() => {
        pending.delete(id);
        reject(new Error("Castor did not respond"));
      }, 16000);
      pending.set(id, { resolve, reject, timeout });
      try {
        globalThis.__codexCastorHost(JSON.stringify({ id, method, params }));
      } catch (error) {
        pending.delete(id);
        clearTimeout(timeout);
        reject(error);
      }
    });
  }

  function onHostReply(id, ok, data) {
    const entry = pending.get(id);
    if (!entry) return;
    pending.delete(id);
    clearTimeout(entry.timeout);
    if (ok) entry.resolve(data);
    else entry.reject(new Error(data?.message));
  }

  function onHostState(data) {
    if (!data || disposed) return;
    if (data.settings) state.settings = data.settings;
    if (Object.hasOwn(data, "quota")) {
      const current = Date.parse(state.quota?.updated_at);
      const incoming = Date.parse(data.quota?.updated_at);
      if (!(incoming < current)) state.quota = data.quota;
    }
    render();
  }

  function quotaWindows() {
    return Array.isArray(state.quota?.windows)
      ? state.quota.windows.filter(window => Number.isFinite(window?.remaining_percent))
      : [];
  }

  function isFast() {
    return pendingFast ?? Boolean(state.settings.fast_mode);
  }

  function render() {
    const available = quotaWindows();
    const fast = isFast();
    const summary = ["Codex", ...available.map(window => `${window.label} ${window.remaining_percent}%`),
      `Fast ${fast ? "ON" : "OFF"}`].join(" · ");
    for (const mount of mounts.values()) {
      mount.button.title = summary;
      mount.button.setAttribute("aria-label", summary);
      mount.button.dataset.fast = fast;
      mount.label.hidden = !fast;
    }
    if (!active) return;

    const timestamp = new Date(state.quota?.updated_at);
    updated.textContent = refreshing ? "Refreshing…" : Number.isFinite(timestamp.getTime())
      ? timestamp.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hourCycle: "h23" }) : "";
    quota.setAttribute("aria-busy", String(refreshing));
    while (windows.childElementCount > available.length) windows.lastElementChild.remove();
    const tooltip = [state.quota?.plan_type ? `Codex quota (${state.quota.plan_type})` : "Codex quota"];
    available.forEach((window, index) => {
      let item = windows.children[index];
      if (!item) {
        item = node("span", "cc-window");
        const meter = node("span", "cc-quota-meter");
        meter.setAttribute("aria-hidden", "true");
        meter.append(node("span", "cc-quota-fill"));
        item.append(node("span", "cc-label"), node("span", "cc-percent"), meter);
        windows.append(item);
      }
      const remaining = Math.max(0, Math.min(100, window.remaining_percent));
      const [label, percent, meter] = item.children;
      item.dataset.tier = remaining >= 75 ? "green" : remaining >= 45 ? "blue" : remaining >= 20 ? "yellow" : "red";
      label.textContent = window.label;
      percent.textContent = `${remaining}%`;
      meter.firstElementChild.style.width = `${remaining}%`;
      const reset = new Date(window.resets_at * 1000);
      const resetText = Number.isFinite(window.resets_at) && Number.isFinite(reset.getTime())
        ? `, resets ${reset.toLocaleString()}` : "";
      tooltip.push(`${window.label}: ${remaining}% left (${window.used_percent}% used)${resetText}`);
    });
    windows.hidden = available.length === 0;
    empty.hidden = available.length > 0;
    if (!available.length) tooltip.push("Quota unavailable");
    tooltip.push("Click to refresh");
    quota.title = tooltip.join("\n");
    quota.setAttribute("aria-label", tooltip.join(". "));
    quotaNotice.hidden = !quotaError;
    quotaNotice.textContent = quotaError;
    fastSwitch.setAttribute("aria-checked", String(fast));
    fastSwitch.setAttribute("aria-busy", String(pendingFast !== null));
    fastNotice.hidden = !fastError;
    fastNotice.textContent = fastError;
    position();
  }

  async function refreshQuota() {
    if (refreshing || disposed) return;
    refreshing = true;
    quotaError = "";
    render();
    try {
      onHostState(await request("refresh_quota"));
    } catch {
      quotaError = "Could not refresh quota. Try again.";
    } finally {
      refreshing = false;
      if (!disposed) render();
    }
  }

  async function toggleFast() {
    if (pendingFast !== null || disposed) return;
    pendingFast = !isFast();
    fastError = "";
    render();
    try {
      onHostState(await request("set_fast_mode", { fast_mode: pendingFast }));
    } catch {
      fastError = "Could not save Fast mode. Try again.";
    } finally {
      pendingFast = null;
      if (!disposed) render();
    }
  }

  function theme(card) {
    const root = document.documentElement;
    for (const element of [root, document.body]) {
      if (element.classList.contains("dark") || element.dataset.theme === "dark") return "dark";
      if (element.classList.contains("light") || element.dataset.theme === "light") return "light";
    }
    const scheme = getComputedStyle(card).colorScheme.match(/\b(dark|light)\b/g) || [];
    if (scheme.length === 1) return scheme[0];
    for (const element of [card, document.body, root]) {
      const color = getComputedStyle(element).backgroundColor;
      const channels = color.startsWith("rgb") ? color.match(/[\d.]+/g)?.map(Number) : null;
      if (!channels || channels.length < 3 || channels[3] === 0) continue;
      const [red, green, blue] = channels.slice(0, 3).map(value => {
        const srgb = value / 255;
        return srgb <= 0.04045 ? srgb / 12.92 : ((srgb + 0.055) / 1.055) ** 2.4;
      });
      return 0.2126 * red + 0.7152 * green + 0.0722 * blue < 0.22 ? "dark" : "light";
    }
    return preference.matches ? "dark" : "light";
  }

  function position() {
    if (!active?.mount.button.isConnected) return;
    const rect = active.mount.button.getBoundingClientRect();
    const width = portal.offsetWidth;
    const height = portal.offsetHeight;
    const viewportWidth = document.documentElement.clientWidth;
    const viewportHeight = document.documentElement.clientHeight;
    const margin = 8;
    const gap = 6;
    const above = rect.top - height - gap;
    const below = rect.bottom + gap;
    const preferred = above >= margin || below + height > viewportHeight - margin ? above : below;
    portal.style.left = `${Math.max(margin, Math.min(rect.left, viewportWidth - width - margin))}px`;
    portal.style.top = `${Math.max(margin, Math.min(preferred, viewportHeight - height - margin))}px`;
  }

  async function open(mount, keyboard) {
    const opening = { mount, keyboard };
    active = opening;
    mount.button.setAttribute("aria-expanded", "true");
    portal.dataset.ccTheme = mount.host.dataset.ccTheme;
    quotaError = "";
    fastError = "";
    document.body.append(portal);
    render();
    if (keyboard) quota.focus({ preventScroll: true });
    try {
      onHostState(await request("state"));
      if (active === opening && !quotaWindows().length) refreshQuota();
    } catch {
      if (active !== opening) return;
      quotaError = "Could not reach Castor. Try again.";
      render();
    }
  }

  function close(restoreFocus = false) {
    if (!active) return;
    const { mount } = active;
    active = null;
    mount.button.setAttribute("aria-expanded", "false");
    portal.remove();
    if (restoreFocus && mount.button.isConnected) mount.button.focus({ preventScroll: true });
  }

  function outside(event) {
    if (active && !event.composedPath().includes(portal) && !event.composedPath().includes(active.mount.host)) close();
  }

  function escape(event) {
    if (!active || event.key !== "Escape") return;
    event.preventDefault();
    event.stopPropagation();
    close(active.keyboard || portal.contains(document.activeElement));
  }

  function mountButton() {
    const host = node("span", "cc-composer");
    host.dataset.codexCastorRoot = "composer";
    const button = node("button", "cc-trigger");
    button.type = "button";
    button.dataset.testid = "codex-castor-trigger";
    button.setAttribute("aria-haspopup", "dialog");
    button.setAttribute("aria-expanded", "false");
    button.setAttribute("aria-controls", portal.id);
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    for (const [name, value] of Object.entries({
      width: 15, height: 15, viewBox: "0 0 24 24", fill: "none", stroke: "currentColor",
      "stroke-width": 1.7, "stroke-linecap": "round", "stroke-linejoin": "round", "aria-hidden": "true",
    })) svg.setAttribute(name, value);
    const bolt = document.createElementNS(svg.namespaceURI, "path");
    bolt.setAttribute("d", "M13 2.75 5.5 13h5.3l-.8 8.25L18.5 11h-5.3z");
    svg.append(bolt);
    const label = node("span", "cc-trigger-label", "Fast");
    button.append(svg, label);
    host.append(button);
    const mount = { host, button, label };
    button.addEventListener("click", event => {
      if (active?.mount === mount) close();
      else {
        close();
        open(mount, event.detail === 0);
      }
    });
    return mount;
  }

  function composerAnchor(model, card) {
    for (let anchor = model; anchor && anchor !== card; anchor = anchor.parentElement) {
      const parent = getComputedStyle(anchor.parentElement);
      if (parent.display === "flex" && parent.flexDirection.startsWith("row")) return anchor;
    }
    return null;
  }

  function reconcile() {
    frame = 0;
    if (disposed) return;
    const seen = new Set();
    let added = false;
    for (const model of document.querySelectorAll(`${cardSelector} ${modelSelector}`)) {
      const card = model.closest(cardSelector);
      const anchor = composerAnchor(model, card);
      if (!anchor) continue;
      seen.add(model);
      let mount = mounts.get(model);
      if (!mount) {
        mount = mountButton();
        mounts.set(model, mount);
        added = true;
      }
      let adjacent = anchor;
      const ringSelector = '[data-agy-powertools-root="ring"]';
      while (adjacent.nextElementSibling?.matches(ringSelector)) adjacent = adjacent.nextElementSibling;
      if (adjacent.nextElementSibling !== mount.host) adjacent.after(mount.host);
      const mode = theme(card);
      if (mount.host.dataset.ccTheme !== mode) mount.host.dataset.ccTheme = mode;
      if (active?.mount === mount) portal.dataset.ccTheme = mode;
    }
    for (const [model, mount] of mounts) {
      if (seen.has(model)) continue;
      if (active?.mount === mount) close();
      mount.host.remove();
      mounts.delete(model);
    }
    if (added) render();
    else position();
  }

  function schedule() {
    if (!frame && !disposed) frame = requestAnimationFrame(reconcile);
  }

  const preference = matchMedia("(prefers-color-scheme: dark)");
  function start() {
    if (disposed) return;
    document.head.append(style);
    observer = new MutationObserver(records => {
      if (records.some(({ target }) => !target.closest?.(ownSelector))) schedule();
    });
    observer.observe(document.body, { childList: true, subtree: true, attributes: true,
      attributeFilter: ["class", "data-theme", "style", "data-testid", "data-agy-powertools-root"] });
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ["class", "data-theme", "style"] });
    document.addEventListener("pointerdown", outside, true);
    document.addEventListener("keydown", escape, true);
    window.addEventListener("resize", schedule);
    window.addEventListener("scroll", position, true);
    preference.addEventListener("change", schedule);
    reconcile();
    request("state").then(onHostState).catch(() => {});
  }

  function dispose() {
    disposed = true;
    document.removeEventListener("DOMContentLoaded", start);
    observer?.disconnect();
    if (frame) cancelAnimationFrame(frame);
    document.removeEventListener("pointerdown", outside, true);
    document.removeEventListener("keydown", escape, true);
    window.removeEventListener("resize", schedule);
    window.removeEventListener("scroll", position, true);
    preference.removeEventListener("change", schedule);
    close();
    for (const { host } of mounts.values()) host.remove();
    mounts.clear();
    style.remove();
    for (const { timeout, reject } of pending.values()) {
      clearTimeout(timeout);
      reject(new Error("Castor widget was replaced"));
    }
    pending.clear();
    delete globalThis.__codexCastorWidget;
  }

  globalThis.__codexCastorWidget = { version: WIDGET_VERSION, dispose, onHostReply, onHostState };
  onHostState(globalThis.__codexCastorInitialState);
  if (document.body) start();
  else document.addEventListener("DOMContentLoaded", start, { once: true });
})();
