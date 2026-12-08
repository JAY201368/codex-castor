(() => {
  "use strict";

  const WIDGET_VERSION = "1.1.4";
  if (globalThis.__codexCastorWidget?.version === WIDGET_VERSION) return;
  globalThis.__codexCastorWidget?.dispose();

  const rootSelector = '[data-codex-castor-root="composer"]';
  const monitorIconSelector = '[data-codex-castor-root="monitor-icon"]';
  const cardSelector = ".surface-composer-card";
  const modelSelector = '[data-testid="model-selector-trigger"]';
  const portalId = "codex-castor-composer-popover";
  const tooltipId = "codex-castor-composer-tooltip";
  const ownSelector = `${rootSelector}, #${portalId}, #${tooltipId}, ${monitorIconSelector}`;
  const mounts = new Map();
  const monitorIcons = new Map();
  const pending = new Map();
  const permissionOptions = [
    { value: "full_access", label: "Full access", description: "No sandbox · skip all approvals" },
    { value: "approve_for_me", label: "Approve for me", description: "Workspace sandbox · auto-review escalations" },
    { value: "workspace_write", label: "Workspace write", description: "Write in workspace only · no escalations" },
    { value: "read_only", label: "Read only", description: "Inspect files only · no edits" },
  ];
  const requestPrefix = `${Date.now()}-${Math.random().toString(36).slice(2)}`;
  let nextRequest = 0;
  let nextMount = 0;
  const state = { settings: { fast_mode: false, permission_mode: "full_access" }, quota: null };
  let active = null;
  let currentSummary = "";
  let tooltipMount = null;
  let tooltipTimer;
  let refreshing = false;
  let pendingFast = null;
  let pendingPermission = null;
  let quotaError = "";
  let fastError = "";
  let permissionError = "";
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
      --cc-logo: url("data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAMAAACdt4HsAAABgFBMVEVaZG4VZvQcKTYZKC2XnaZ3lZmIj5eTmqFxe4YkYutRXWgdKzcsOkZzdZLj5Oean6d7g4xncHoqP78lZO4vR1A8SVR7hY4AAFVCT1p1fYdqav///wAjMT4AP//Q5+f/AAAlY+gAAADHyc7S09h+fn+xtbtUVFW4vMKlqrGNk5tye4Q7PT6DipOUmqJ6g4z///+boak5RlNaZG86R1Q8PHlLWGQ5R1RLWGRpcnu9wcYtO0g/f39WY28qOUYAAgkOGCcqOEU5RlLc3eFMWGRMWGUXJjNPWmYmZ/Nia3bm5+pKV2Q3RVM1RFEIGScAAP8Af38ZKDRNWmZZZXEAAH9YZHGqqqpEUV1ZZXAtOUksOUYmZfAaKTZVqqoZKDEtO0dATlojY+xibXcAVVVBTlpFUVxZZXJDUF1WZG5FUV1UXG95hJEbKTYKGipBTltncX0ACBFocn15goszZmZVVapye4VBTlsjMT0GFhkA//9ibHZhanWDipKEjJVFUl5ud4GTlZi1KV5MAAAAgHRSTlMdDl0jHhRgmGOY4pfXEf7RpogEzBDwbwNYjgIB3QQLAWcA/v4D/gP+/v37Bvz9+gH+y/CsBK6Nz/n9TQSxMSwVb23981QrLfr4/JROMy4BAlNwjwJvA8/NFY8TbwMTr81QsAO17UuNMbERTI1Kj2xFsM0FA85zkQ4By3Cwz3OoCkuMwPgAAAeqSURBVHjanVdne9pKEwXjbqffJLe9ZVZtJSQhCUsCDKZjwMY27iVuiXucuKT3v35nRcekPHf9Abxoj860Mzs+uLnEiffwy8vXe0vk/zUAP1eNH57iJ/9vGfDgZIsvZpHFD47N/cgEHlIKVeyfQPwAABF2KBGU8joEv3dsc64bgBcnJyf5iSDz3tNQxZKiRLBi3+Xw/80OgPmOH19N8mAKkkAkK9XT/v/4/Q82/f4OBv3HM7nl6vKXmdmkx2dMI4IQjUac0HwvjJHpkTYG7+F3N1tUdPxTZU0f3a9WYEOLCoIgET1cs2KpFVT/5t7I9PT0iH/T32SwHttwVYkjAjUMKkhUdf9GL9YQnLonJycmPKi5zb0H02w92PPPzbVFYeuhzOEikiHLlFBVFqISIkQjKRBFmCnUklz0vOzH83sdUXgaDEFlXOUIIQxDVtACVSaE2ZHN45GZ7OLym5mGEbDXPN9gwMPh6fY4ZQgeBtVlTlDwf0kywu/KPujL6rJu2vHUi/j6+/t/jmz6N0f80DRBhEN3GyoHpLE4juJxBUmgGwKOtZh2FVkzJINK0jN4Mrd3HxhAk4HIr+Z9BXguc7XTyIEjxUhGkSWJndgpqrKiSxlJiFJ9AyZgszOVRShvwGIhVClyNQNkVZVV+WGRKEQgxnOAqb6+0YiKfOTVVLKeT/ebADz4VmH4I37L4nFBVg2B4UgRS1AxISNTLBdWFUXXqBHuVY0i2LH+ffaUi8c1qW6CFdWpLAjEAphYSlEucnAwvoPfb1QjEjDhXo79YkmUy3jBJFyEcppMNYkBhMDNEFmZ6l3Ok7CY6o8DH4RYtqgbxHt9RkOHShFOl4gy9RckIyWBfmAv66UHAy58/II0IRGrnG8caAxBUlg8IsSQibEBkC+WBOkDMukBMAmHYXDXW1tvFQRQKQOQ5ZJCiVWBQBb5qL1NYC4sPPOKbkmcF7F0nqsZyUtrVARyO6LRXQCTcJTYsNLLhNNdqL5pqdfSKzCjBq1lpGZJJU1Wds4PuNuUyL0Y8FAwARW0JRxBWNA1LxIEda2olTC2WSOTkQhd4AcGugFEyIUD5nr73v/gAOVA0wTCRQnRIwLJcJTlFu3rwWACjpy82bVr6u7Y27c7FjOEU3WC+ZiRNKKVBwcHu0Lpu4ajVMzkr9s3J3a3vM/AWIR5UieEareJSnVBU4yPcKuLQXgmFu4kEMR6CfrYm8Z0LC2B41SZkw01ezQFaaPQwcEXhHAsFvYddzXoeXxodsYxKfOkJCiCXBxdwDwI9emaL8R3ASRGs6vbnQAAKddSNS8ZBMnAShbkO/QRQOKo+Ht7x2ImxGZ3upwYhHw4YrBAEsGgVLNcXb+6/LJIhwow2xfs8oEzMxvuzPIgnGfxOJYy5uKa/aYZvTDd7xFGJ70e7miCQdhSJC4qKEzXFhq7IX7CFzDLcN3Zq9AH6fA7c77D/gWdyTF6jpA+CK3wTfT1fPIGg3mYNcH8rb25V/A8+kwZV4XMkNj/0/vBuomp0IotD2uYfkZEc+FCzVz10oBOAOzls+kXTakTYQOZqyZRAT5JygLwPwMIguME7UY1PkUDsIDgEw3cuqNVf3z4N7EmaQkTnhVgydt7AmGJU6cOjWWwo4tdlzW+4/YnwjJmtafKZiJdbtoQ4aSxQWEft1/Ig+3BrR1+1cb+K/+eMcBAOrA6MF9PAY1TprTPnu9m6J3P1ZoTvEjmzyttiKHhe6wlsK/b5rqz7FEIMheG4cNd+MaopXXF9gAQLhWPYIPWF7e9thSCU/jkqwOgG4+S7i3R2z8hxhbk1HpEF1KBemmtGVGqRixLsfKItgIvj/vvMo31GIS2zVPH8wID0M4B6NDsN6YswW3vBVO2geq4wWR94cBEZ0L/JRJgZV3vzmkbdo/xjSsQJqh8gUtBtgP1FJqEhIX96W3D9vEEDIReFwa/eiLfuGCYhYSLr/KBE0UfDIAdP6mnENqhcNHsBfJ5zGIPfSke/rjney3yS607EiR2wYmjEaGKnMEm+m0mH/AyQwxBSi1JJiNSX8kgDL6Gr9VaZHyNpHBsWF2EuAO7HLfazBUk4WglAwUn0AofnL2GR/t1go1rHgpTFZ5dmsnQhVLCSw06eoX5ILEmleSxzuQfiATPRt+tdN3WMR9zRw+Zy59rpahV05FEXCOcstVekdiLrcTAh/VG8bRd95OjoxB6DNesud6mypodv9JISXAvsEAaC7+9dN/1W4mmhLUAnkJy9WVtWOqzvGtOqYTXhA1oaTCL/74LZ9ZsSwLbGDAErL8Cbk3tWCqqsWrtYO48bvPo8NobuOfm2yS0fWLBsD2LDyTXhvDJqYWtra2LVvWJLIqDlzb8d9/umIW6R560+xJeXg01hPAWDjI874H0D8fjCXi0loa6dPQEeAL5k7hve/jznaH+9h56mluMl/NwtmYn21zaiwGSi5n24Xbu7tXnobt/DH9cXl5etHd3nRiEzuJ2341R7ubU9idCnLjlXCJxnKuWHcf5Uo0lk9+Gv66VA3DzktRj7BNZ2qRPXLtczeV8heNcbjluu2U2LYSWfmluhHnPzHws/SLMlpOOVepZ9GuDp0ej++lJ8dcn1yZI8BqnUZy2gk+//9A/OW2f2ujd0TsAAAAASUVORK5CYII=");
      --cc-switch-on: #9b510e;
      --cc-error: #b91c1c;
      --cc-quota-green: #1e9e4a;
      --cc-quota-blue: #2f7cf6;
      --cc-quota-yellow: #d99100;
      --cc-quota-red: #dc362e;
      font-family: inherit;
    }
    ${rootSelector}[data-cc-theme="dark"], #${portalId}[data-cc-theme="dark"],
    #${tooltipId}[data-cc-theme="dark"], ${monitorIconSelector}[data-cc-theme="dark"] {
      --cc-popover: var(--popover, #1b2029);
      --cc-foreground: var(--popover-foreground, var(--foreground, #ecf0f5));
      --cc-muted: var(--muted-foreground, #9ca9ba);
      --cc-border: var(--border, #394351);
      --cc-hover: var(--accent, #242b36);
      --cc-track: #394351;
      --cc-fast: #fbbf24;
      --cc-logo: url("data:image/png;base64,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");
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
    ${rootSelector} .cc-trigger:hover, ${rootSelector} .cc-trigger:active,
    ${rootSelector} .cc-trigger[aria-expanded="true"] {
      background: var(--cc-hover); color: var(--cc-foreground);
    }
    ${rootSelector} .cc-trigger[data-fast="true"] .cc-trigger-label { color: var(--cc-fast); }
    ${rootSelector} .cc-logo { display: inline-block; width: 20px; height: 20px; flex: none; background: var(--cc-logo) center / contain no-repeat; }
    [data-cc-replaced-icon="true"] { display: none !important; }
    ${monitorIconSelector} {
      display: inline-block; width: var(--cc-monitor-icon-size, 18px);
      height: var(--cc-monitor-icon-size, 18px); flex: none; vertical-align: middle;
      background: var(--cc-logo) center / contain no-repeat;
    }
    ${rootSelector} .cc-trigger-label { font-size: 11px; font-weight: 550; }
    ${rootSelector} [hidden], #${portalId} [hidden] { display: none !important; }
    ${rootSelector} button:focus-visible, #${portalId} button:focus-visible {
      outline: 2px solid var(--cc-foreground); outline-offset: 2px;
    }
    #${portalId} {
      position: fixed; z-index: 2147483000; box-sizing: border-box;
      width: 284px; max-width: calc(100vw - 16px); max-height: calc(100vh - 16px);
      overflow: auto; padding: 12px; border: 1px solid var(--cc-border); border-radius: 10px;
      background: var(--cc-popover); color: var(--cc-foreground);
      box-shadow: 0 5px 16px rgb(0 0 0 / 0.16);
      line-height: 1.4; font-size: 12.5px;
    }
    #${tooltipId} {
      position: fixed; z-index: 2147483001; box-sizing: border-box; pointer-events: none;
      padding: 5px 12px; border-radius: 9999px;
      border: 1px solid var(--cc-border); background: var(--cc-popover); color: var(--cc-foreground);
      box-shadow: 0 4px 12px rgb(0 0 0 / 0.10), 0 1px 3px rgb(0 0 0 / 0.06);
      font-size: 12px; font-weight: 400; line-height: 1.3; white-space: nowrap;
      width: max-content; max-width: calc(100vw - 16px); overflow: hidden; text-overflow: ellipsis;
      opacity: 0; transform: translateY(2px);
      transition: opacity 110ms ease, transform 110ms cubic-bezier(0.16, 1, 0.3, 1);
    }
    #${tooltipId}[data-cc-theme="dark"] {
      box-shadow: 0 6px 18px rgb(0 0 0 / 0.36), 0 1px 4px rgb(0 0 0 / 0.22);
    }
    #${tooltipId}[data-open="true"] { opacity: 1; transform: translateY(0); }
    #${portalId} .cc-header, #${portalId} .cc-fast-row {
      display: flex; justify-content: space-between; align-items: center; gap: 8px;
    }
    #${portalId} .cc-title { font-weight: 500; }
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
    #${portalId} .cc-percent { color: var(--cc-quota-color); }
    #${portalId} .cc-quota-meter {
      width: 24px; min-width: 8px; height: 4px; border-radius: 4px;
      overflow: hidden; background: var(--cc-track);
    }
    #${portalId} .cc-quota-fill {
      display: block; height: 100%; border-radius: inherit; background: var(--cc-quota-color);
      transition: width 240ms ease, background-color 240ms ease;
    }
    #${portalId} .cc-divider { border-top: 1px solid var(--cc-border); margin: 10px 0; }
    #${portalId} .cc-fast-label { font-weight: 400; }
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
    #${portalId} .cc-section-label { margin-bottom: 4px; color: var(--cc-muted); font-size: 11px; font-weight: 500; }
    #${portalId} .cc-permissions { display: grid; gap: 2px; }
    #${portalId} .cc-permission-option {
      display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center; gap: 8px;
      width: 100%; padding: 5px 8px; border-radius: 5px; text-align: start;
    }
    #${portalId} .cc-permission-option:hover,
    #${portalId} .cc-permission-option[aria-checked="true"] { background: var(--cc-hover); }
    #${portalId} .cc-permission-title { display: block; font-size: 12.5px; font-weight: 400; }
    #${portalId} .cc-permission-desc { display: block; font-size: 11px; color: var(--cc-muted); }
    #${portalId} .cc-permission-option[aria-checked="false"] svg { visibility: hidden; }
    #${portalId} button[aria-busy="true"],
    #${portalId} .cc-permission-option[aria-disabled="true"] { cursor: progress; }
    #${portalId} .cc-error { color: var(--cc-error); font-size: 11px; margin: 4px 0 0; }
    #${portalId} ::selection { background: var(--cc-hover); color: var(--cc-foreground); }
    @media (max-width: 225px) {
      #${portalId} .cc-windows { grid-template-columns: 1fr; }
      #${portalId} .cc-windows > :nth-child(even) { border-inline-start: 0; padding-inline-start: 0; }
    }
    @media (prefers-reduced-motion: reduce) {
      #${portalId} .cc-quota-fill, #${portalId} .cc-switch, #${portalId} .cc-switch::before,
      #${tooltipId} { transition: none; }
    }
  `;

  function node(tag, className, text) {
    const element = document.createElement(tag);
    element.className = className;
    if (text !== undefined) element.textContent = text;
    return element;
  }

  function svgNode(tag, attributes, ...children) {
    const element = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [name, value] of Object.entries(attributes)) element.setAttribute(name, value);
    element.append(...children);
    return element;
  }

  const triggerTooltip = node("div", "cc-tooltip");
  triggerTooltip.id = tooltipId;
  triggerTooltip.setAttribute("role", "tooltip");
  triggerTooltip.dataset.open = "false";

  const portal = node("div", "cc-popover");
  portal.id = portalId;
  portal.setAttribute("role", "dialog");
  portal.setAttribute("aria-label", "Codex Castor");
  const header = node("div", "cc-header");
  const updated = node("span", "cc-time");
  updated.setAttribute("role", "status");
  header.append(node("span", "cc-title", "Codex Castor"), updated);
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
  const permissions = node("div", "cc-permissions");
  permissions.setAttribute("role", "radiogroup");
  permissions.setAttribute("aria-label", "Permissions");
  permissions.dataset.testid = "codex-castor-permissions";
  const permissionButtons = permissionOptions.map(({ value, label, description }, index) => {
    const button = node("button", "cc-permission-option");
    button.type = "button";
    button.setAttribute("role", "radio");
    button.dataset.permissionMode = value;
    button.dataset.testid = `codex-castor-permission-${value}`;
    const copy = node("span", "cc-permission-copy");
    const title = node("span", "cc-permission-title", label);
    const desc = node("span", "cc-permission-desc", description);
    title.id = `${button.dataset.testid}-title`;
    desc.id = `${button.dataset.testid}-description`;
    button.setAttribute("aria-labelledby", title.id);
    button.setAttribute("aria-describedby", desc.id);
    copy.append(title, desc);
    const check = svgNode("svg", { width: 14, height: 14, viewBox: "0 0 14 14", "aria-hidden": "true" },
      svgNode("path", { d: "m3 7 2.5 2.5L11 4", fill: "none", stroke: "currentColor",
        "stroke-width": 1.5, "stroke-linecap": "round", "stroke-linejoin": "round" }));
    button.append(copy, check);
    button.addEventListener("click", () => selectPermission(value));
    button.addEventListener("keydown", event => {
      const offset = { ArrowDown: 1, ArrowUp: -1, ArrowRight: 1, ArrowLeft: -1 }[event.key];
      if (!offset) return;
      event.preventDefault();
      event.stopPropagation();
      if (pendingPermission !== null) return;
      const next = (index + offset + permissionOptions.length) % permissionOptions.length;
      permissionButtons[next].focus();
      selectPermission(permissionOptions[next].value);
    });
    return button;
  });
  permissions.append(...permissionButtons);
  const permissionNotice = node("p", "cc-error");
  permissionNotice.setAttribute("role", "alert");
  portal.append(header, quota, quotaNotice, node("div", "cc-divider"), fastRow, fastNotice,
    node("div", "cc-divider"), node("div", "cc-section-label", "Permissions"), permissions, permissionNotice);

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

  function currentPermissionMode() {
    return permissionOptions.find(option => option.value === state.settings.permission_mode)?.value ?? "full_access";
  }

  function render() {
    const available = quotaWindows();
    const fast = isFast();
    const mode = pendingPermission ?? currentPermissionMode();
    const permission = permissionOptions.find(option => option.value === mode);
    currentSummary = ["Codex Castor", ...available.map(window => `${window.label} ${window.remaining_percent}%`),
      `Fast ${fast ? "ON" : "OFF"}`, permission.label].join(" · ");
    for (const mount of mounts.values()) {
      mount.button.setAttribute("aria-label", currentSummary);
      mount.button.dataset.fast = fast;
      mount.label.hidden = !fast;
    }
    if (triggerTooltip.isConnected) {
      triggerTooltip.textContent = currentSummary;
      positionTooltip();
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
    permissions.setAttribute("aria-busy", String(pendingPermission !== null));
    for (const button of permissionButtons) {
      const selected = button.dataset.permissionMode === mode;
      button.setAttribute("aria-checked", String(selected));
      button.setAttribute("aria-disabled", String(pendingPermission !== null));
      button.tabIndex = selected ? 0 : -1;
    }
    permissionNotice.hidden = !permissionError;
    permissionNotice.textContent = permissionError;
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

  async function selectPermission(mode) {
    if (pendingPermission !== null || disposed || mode === currentPermissionMode()) return;
    pendingPermission = mode;
    permissionError = "";
    render();
    try {
      onHostState(await request("set_permission_mode", { permission_mode: mode }));
    } catch {
      permissionError = "Could not save permission mode. Try again.";
    } finally {
      pendingPermission = null;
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

  function positionTooltip() {
    if (!triggerTooltip.isConnected || !tooltipMount?.button.isConnected) return;
    triggerTooltip.dataset.ccTheme = tooltipMount.host.dataset.ccTheme;
    const rect = tooltipMount.button.getBoundingClientRect();
    const width = triggerTooltip.offsetWidth;
    const height = triggerTooltip.offsetHeight;
    const viewportWidth = document.documentElement.clientWidth;
    const viewportHeight = document.documentElement.clientHeight;
    const margin = 8;
    const gap = 8;
    const center = rect.left + (rect.width - width) / 2;
    const above = rect.top - height - gap;
    const below = rect.bottom + gap;
    const preferred = above >= margin || below + height > viewportHeight - margin ? above : below;
    triggerTooltip.style.left = `${Math.max(margin, Math.min(center, viewportWidth - width - margin))}px`;
    triggerTooltip.style.top = `${Math.max(margin, Math.min(preferred, viewportHeight - height - margin))}px`;
  }

  function hideTooltip() {
    if (!tooltipMount) return;
    clearTimeout(tooltipTimer);
    tooltipTimer = undefined;
    triggerTooltip.dataset.open = "false";
    tooltipMount.button.removeAttribute("aria-describedby");
    tooltipMount = null;
    triggerTooltip.remove();
  }

  function showTooltip(mount, delay) {
    if (disposed || active?.mount === mount) return;
    if (tooltipMount === mount && triggerTooltip.isConnected) return;
    hideTooltip();
    tooltipMount = mount;
    const show = () => {
      tooltipTimer = undefined;
      if (disposed || active?.mount === mount || !mount.button.isConnected) {
        hideTooltip();
        return;
      }
      triggerTooltip.textContent = currentSummary;
      document.body.append(triggerTooltip);
      positionTooltip();
      triggerTooltip.dataset.open = "true";
      mount.button.setAttribute("aria-describedby", tooltipId);
    };
    if (delay) tooltipTimer = setTimeout(show, delay);
    else show();
  }

  function onScroll() {
    position();
    positionTooltip();
  }

  async function open(mount, keyboard) {
    hideTooltip();
    const opening = { mount, keyboard };
    active = opening;
    mount.button.setAttribute("aria-expanded", "true");
    portal.dataset.ccTheme = mount.host.dataset.ccTheme;
    quotaError = "";
    fastError = "";
    permissionError = "";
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
    if (event.key !== "Escape") return;
    if (active) {
      event.preventDefault();
      event.stopPropagation();
      close(active.keyboard || portal.contains(document.activeElement));
    }
    hideTooltip();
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
    const logo = node("span", "cc-logo");
    logo.setAttribute("aria-hidden", "true");
    const label = node("span", "cc-trigger-label", "Fast");
    button.append(logo, label);
    host.append(button);
    const mount = { host, button, label };
    const dismissTooltip = () => {
      if (tooltipMount === mount) hideTooltip();
    };
    button.addEventListener("pointerenter", () => showTooltip(mount, 150));
    button.addEventListener("pointerleave", dismissTooltip);
    button.addEventListener("blur", dismissTooltip);
    button.addEventListener("pointerdown", dismissTooltip);
    button.addEventListener("focus", () => {
      let focusVisible;
      try {
        focusVisible = button.matches?.(":focus-visible");
      } catch {
        return;
      }
      if (focusVisible) showTooltip(mount, 0);
    });
    button.addEventListener("click", event => {
      dismissTooltip();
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

  function leadingMonitorSvg(control) {
    let svg;
    function reachesText(element) {
      if (element.localName === "svg") {
        const button = element.closest?.('button, [role="button"]');
        // Nested action buttons retain their icons. A decorative wrapper can hold the leading icon.
        if (!button || button === control || !control.contains(button) ||
            button.getAttribute("aria-hidden") === "true") svg ??= element;
        return false;
      }
      if (element.nodeType === 3) return Boolean(element.textContent.trim());
      if (element.nodeType === 8) return false;
      const children = element.childNodes ?? element.children ?? [];
      if (children.length === 0) return Boolean(element.textContent?.trim());
      return Array.from(children).some(reachesText);
    }
    return reachesText(control) ? svg : undefined;
  }

  function restoreMonitorIcon(svg, { badge }) {
    svg.removeAttribute("data-cc-replaced-icon");
    badge.remove();
  }

  function reconcileMonitorIcons() {
    const seenSvgs = new Set();
    for (const control of document.querySelectorAll('button, a, [role="tab"], [role="menuitem"], [role="option"], [role="treeitem"]')) {
      if (control.closest?.(ownSelector) || control.textContent?.trim() !== "Codex Monitor") continue;
      const svg = leadingMonitorSvg(control);
      if (!svg || seenSvgs.has(svg)) continue;
      seenSvgs.add(svg);
      let entry = monitorIcons.get(svg);
      if (!entry) {
        const badge = node("span", "cc-monitor-icon");
        badge.dataset.codexCastorRoot = "monitor-icon";
        badge.setAttribute("aria-hidden", "true");
        // Measure before hiding the SVG so later reconciliations keep the original size.
        const width = svg.getBoundingClientRect?.().width || Number(svg.getAttribute?.("width"));
        const size = width > 0 ? Math.max(16, Math.min(22, width + 2)) : 18;
        if (badge.style.setProperty) badge.style.setProperty("--cc-monitor-icon-size", `${size}px`);
        else badge.style.width = badge.style.height = `${size}px`;
        entry = { badge, control };
        monitorIcons.set(svg, entry);
      }
      entry.control = control;
      const { badge } = entry;
      if (svg.getAttribute("data-cc-replaced-icon") !== "true") svg.setAttribute("data-cc-replaced-icon", "true");
      if (svg.nextElementSibling !== badge) svg.after(badge);
      const mode = theme(entry.control);
      if (badge.dataset.ccTheme !== mode) badge.dataset.ccTheme = mode;
    }
    for (const [svg, entry] of monitorIcons) {
      if (seenSvgs.has(svg)) continue;
      restoreMonitorIcon(svg, entry);
      monitorIcons.delete(svg);
    }
  }

  function reconcile() {
    frame = 0;
    if (disposed) return;
    reconcileMonitorIcons();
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
      if (tooltipMount === mount) hideTooltip();
      mount.host.remove();
      mounts.delete(model);
    }
    if (added) render();
    else {
      position();
      positionTooltip();
    }
  }

  function schedule() {
    if (!frame && !disposed) frame = requestAnimationFrame(reconcile);
  }

  const preference = matchMedia("(prefers-color-scheme: dark)");
  function start() {
    if (disposed) return;
    document.head.append(style);
    observer = new MutationObserver(records => {
      if (records.some(({ target }) => !(target.nodeType === 3 ? target.parentElement : target)?.closest?.(ownSelector))) {
        schedule();
      }
    });
    observer.observe(document.body, { childList: true, subtree: true, characterData: true, attributes: true,
      attributeFilter: ["class", "data-theme", "style", "role", "aria-hidden", "data-testid", "data-agy-powertools-root"] });
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ["class", "data-theme", "style"] });
    document.addEventListener("pointerdown", outside, true);
    document.addEventListener("keydown", escape, true);
    window.addEventListener("resize", schedule);
    window.addEventListener("scroll", onScroll, true);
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
    window.removeEventListener("scroll", onScroll, true);
    preference.removeEventListener("change", schedule);
    hideTooltip();
    close();
    for (const { host } of mounts.values()) host.remove();
    mounts.clear();
    for (const [svg, entry] of monitorIcons) restoreMonitorIcon(svg, entry);
    monitorIcons.clear();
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
