const BASE = document.querySelector('meta[name="toothless-base-path"]').content;
const THEME_KEY = "toothless-console-theme";
const LAYOUT_KEY = `toothless-status-layout-v1:${BASE}`;
const $ = (id) => document.getElementById(id);

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function stateClass(value) {
  const state = String(value ?? "").toLowerCase();
  if (/\b(unhealthy|failed|failure|error|unavailable|denied|disabled|false|stopped)\b/.test(state)) return "status-negative";
  if (/\b(degraded|stale|warning|recovering|pending|queued|awaiting)\b/.test(state)) return "status-warning";
  if (/\b(healthy|ready|connected|succeeded|success|completed|available|verified|running|enabled|true)\b/.test(state)) return "status-positive";
  return "";
}

function card(label, value, detail = "") {
  return { label, value: value ?? "Unknown", detail };
}

function directItems(container, selector) {
  return Array.from(container.children).filter((child) => child.matches(selector));
}

function layoutIds(container, selector) {
  return directItems(container, selector).map((item) => item.dataset.layoutId);
}

function applyLayoutOrder(container, selector, ids) {
  const items = directItems(container, selector);
  const byId = new Map(items.map((item) => [item.dataset.layoutId, item]));
  const ordered = [...ids.map((id) => byId.get(id)).filter(Boolean), ...items.filter((item) => !ids.includes(item.dataset.layoutId))];
  if (ordered.every((item, index) => item === items[index])) return;
  const anchor = items.at(-1)?.nextSibling ?? null;
  const fragment = document.createDocumentFragment();
  for (const item of ordered) fragment.append(item);
  container.insertBefore(fragment, anchor);
}

function readLayout() {
  try {
    const value = JSON.parse(localStorage.getItem(LAYOUT_KEY) || "{}");
    return value && typeof value === "object" && !Array.isArray(value) ? value : {};
  } catch {
    return {};
  }
}

function saveLayout(container, selector) {
  try {
    const layout = readLayout();
    layout[container.dataset.sortKey] = layoutIds(container, selector);
    localStorage.setItem(LAYOUT_KEY, JSON.stringify(layout));
  } catch {
    // Keep the current arrangement if browser storage is unavailable.
  }
}

function announceMove(item, container, selector) {
  const items = directItems(container, selector);
  const position = items.indexOf(item) + 1;
  const label = item.dataset.layoutLabel || item.dataset.layoutId || "Dashboard item";
  $("layout-announcement").textContent = `${label} moved to position ${position} of ${items.length}.`;
}

function registerSortable(container, selector, key, axis) {
  container.dataset.sortKey = key;
  container.dataset.sortSelector = selector;
  container.dataset.sortAxis = axis;
  for (const item of directItems(container, selector)) item.dataset.sortItem = "true";
  const layout = readLayout();
  if (Array.isArray(layout[key])) applyLayoutOrder(container, selector, layout[key].filter((id) => typeof id === "string"));
}

let activeDrag = null;
function finishDrag() {
  if (!activeDrag) return;
  const { container, selector, item, moved } = activeDrag;
  item.classList.remove("is-layout-dragging");
  container.querySelectorAll(".is-drop-before, .is-drop-after").forEach((node) => node.classList.remove("is-drop-before", "is-drop-after"));
  document.body.classList.remove("status-layout-dragging");
  if (moved) {
    saveLayout(container, selector);
    announceMove(item, container, selector);
  }
  activeDrag = null;
}

document.addEventListener("pointerdown", (event) => {
  const handle = event.target.closest(".layout-drag-handle");
  const item = handle?.closest("[data-sort-item='true']");
  const container = item?.parentElement;
  if (!handle || !item || !container?.dataset.sortKey || !event.isPrimary || event.button !== 0) return;
  activeDrag = {
    pointerId: event.pointerId, handle, item, container,
    selector: container.dataset.sortSelector, axis: container.dataset.sortAxis,
    startX: event.clientX, startY: event.clientY, moved: false,
  };
});

document.addEventListener("pointermove", (event) => {
  if (!activeDrag || event.pointerId !== activeDrag.pointerId) return;
  const drag = activeDrag;
  const deltaX = event.clientX - drag.startX;
  const deltaY = event.clientY - drag.startY;
  if (!drag.moved && Math.hypot(deltaX, deltaY) < 7) return;
  event.preventDefault();
  if (!drag.moved) {
    drag.moved = true;
    drag.item.classList.add("is-layout-dragging");
    document.body.classList.add("status-layout-dragging");
  }
  const hit = document.elementFromPoint(event.clientX, event.clientY);
  const target = hit?.closest("[data-sort-item='true']");
  if (!target || target === drag.item || target.parentElement !== drag.container) return;
  const rect = target.getBoundingClientRect();
  const before = drag.axis === "grid"
    ? Math.abs(event.clientX - (rect.left + rect.width / 2)) > Math.abs(event.clientY - (rect.top + rect.height / 2))
      ? event.clientX < rect.left + rect.width / 2
      : event.clientY < rect.top + rect.height / 2
    : event.clientY < rect.top + rect.height / 2;
  target.classList.remove("is-drop-before", "is-drop-after");
  target.classList.add(before ? "is-drop-before" : "is-drop-after");
  const insertionPoint = before ? target : target.nextSibling;
  if (insertionPoint !== drag.item && insertionPoint !== drag.item.nextSibling) {
    drag.container.insertBefore(drag.item, insertionPoint);
    drag.container.querySelectorAll(".is-drop-before, .is-drop-after").forEach((node) => node.classList.remove("is-drop-before", "is-drop-after"));
    target.classList.add(before ? "is-drop-before" : "is-drop-after");
  }
}, { passive: false });

document.addEventListener("pointerup", (event) => {
  if (activeDrag && event.pointerId === activeDrag.pointerId) finishDrag();
});
document.addEventListener("pointercancel", (event) => {
  if (activeDrag && event.pointerId === activeDrag.pointerId) finishDrag();
});

document.addEventListener("keydown", (event) => {
  const handle = event.target.closest(".layout-drag-handle");
  const item = handle?.closest("[data-sort-item='true']");
  const container = item?.parentElement;
  if (!handle || !item || !container?.dataset.sortKey) return;
  const direction = event.key === "ArrowUp" || event.key === "ArrowLeft" ? -1
    : event.key === "ArrowDown" || event.key === "ArrowRight" ? 1 : 0;
  if (!direction) return;
  const selector = container.dataset.sortSelector;
  const items = directItems(container, selector);
  const index = items.indexOf(item);
  const destination = index + direction;
  if (destination < 0 || destination >= items.length) return;
  event.preventDefault();
  const reordered = [...items];
  reordered.splice(index, 1);
  reordered.splice(destination, 0, item);
  applyLayoutOrder(container, selector, reordered.map((entry) => entry.dataset.layoutId));
  saveLayout(container, selector);
  announceMove(item, container, selector);
});

const cardSets = new Map();
function updateCards(target, specifications) {
  const container = $(target);
  let cards = cardSets.get(target);
  if (!cards) {
    cards = new Map();
    cardSets.set(target, cards);
  }
  for (const specification of specifications) {
    let parts = cards.get(specification.label);
    if (!parts) {
      const node = element("article", "status-card");
      node.dataset.layoutId = specification.label;
      node.dataset.layoutLabel = specification.label;
      node.dataset.sortItem = "true";
      const heading = element("div", "status-card-heading");
      const handle = element("button", "layout-drag-handle card-drag-handle");
      handle.type = "button";
      handle.title = "Drag to reorder card";
      handle.setAttribute("aria-label", `Drag ${specification.label} card; use arrow keys to reorder`);
      handle.innerHTML = '<svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="5" cy="3" r="1"/><circle cx="11" cy="3" r="1"/><circle cx="5" cy="8" r="1"/><circle cx="11" cy="8" r="1"/><circle cx="5" cy="13" r="1"/><circle cx="11" cy="13" r="1"/></svg>';
      const label = element("span", "label", specification.label);
      const value = element("strong", "status-value");
      const detail = element("small", "");
      heading.append(handle, label);
      node.append(heading, value, detail);
      container.append(node);
      parts = { node, value, detail };
      cards.set(specification.label, parts);
    }
    parts.value.textContent = String(specification.value ?? "Unknown");
    parts.value.className = `status-value ${stateClass(specification.value)}`.trim();
    parts.detail.textContent = specification.detail || "";
    parts.detail.hidden = !specification.detail;
  }
}

function renderCardPlaceholders() {
  updateCards("overview", [
    "Overall health", "Mac host", "Ubuntu VM", "Execution policy", "Website runs awaiting approval",
    "Website runs unresolved", "Telegram active · recent 100", "Telegram approved queued · recent 100",
  ].map((label) => card(label, "Loading…")));
  updateCards("worker-resources", [
    "Guest vCPU / CPU", "Guest memory", "Guest swap", "Guest root disk", "Guest uptime / processes",
    "Guest network · cumulative", "Mac root disk", "Mac load average · 1/5/15 min",
  ].map((label) => card(label, "Loading…")));
  updateCards("runtime", [
    "Worker supervisor", "Supervisor monitor", "Desired worker policy", "VM readiness", "softnet policy",
    "dns relay", "guest dns", "opencode auth", "execution agent", "workspace profile", "browser profile",
    "Supervisor retry", "Last startup failure", "Sanitized failure detail",
  ].map((label) => card(label, "Loading…")));
}

function initializeLayout() {
  registerSortable(document.querySelector(".status-main"), ".status-section", "sections", "vertical");
  registerSortable($("overview"), ".status-card", "overview-cards", "grid");
  registerSortable($("worker-resources"), ".status-card", "worker-resource-cards", "grid");
  registerSortable($("runtime"), ".status-card", "runtime-cards", "grid");
  registerSortable(document.querySelector(".status-columns"), ".status-panel", "task-panels", "grid");
  registerSortable(document.querySelector('[data-layout-id="performance"]'), ".status-panel", "performance-cards", "vertical");
  registerSortable($("performance-summary"), ".status-card", "performance-cards", "grid");
  registerSortable(document.querySelector('[data-layout-id="events"] .status-columns'), ".status-panel", "event-cards", "grid");
}

function rows(target, items, emptyText) {
  const container = $(target);
  container.replaceChildren();
  if (!items.length) {
    container.append(element("p", "status-muted", emptyText));
    return;
  }
  for (const item of items) {
    const row = element("article", "status-row");
    const summary = element("strong", "");
    summary.append(element("span", stateClass(item.status), item.status || "unknown"), document.createTextNode(` · ${item.description || item.id}`));
    row.append(summary);
    const timing = item.timings ? Object.entries(item.timings).map(([key, value]) => `${key.replaceAll("_seconds", "").replaceAll("_", " ")}: ${value}s`).join(" · ") : "";
    const metadata = [item.id, item.updated_at && `updated ${new Date(item.updated_at).toLocaleString()}`, item.execution_id && `execution ${item.execution_id}`, item.error_category && `error ${item.error_category}`, item.queue_reason, item.model && `model ${item.model}`, item.attempts != null && `attempts ${item.attempts}`, item.latency_ms != null && `latency ${item.latency_ms}ms`, item.input_tokens != null && `input ${item.input_tokens}`, item.output_tokens != null && `output ${item.output_tokens}`, item.detail, timing].filter(Boolean).join(" · ");
    if (metadata) row.append(element("small", "", metadata));
    if (item.conversation_id) {
      const link = element("a", "", "Open conversation");
      link.href = `${BASE}/app/chat/${encodeURIComponent(item.conversation_id)}`;
      row.append(link);
    }
    container.append(row);
  }
}

function bytes(value) {
  if (!Number.isFinite(value)) return "Unavailable";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let size = value; let unit = 0;
  while (size >= 1024 && unit < units.length - 1) { size /= 1024; unit += 1; }
  return `${size.toFixed(unit ? 1 : 0)} ${units[unit]}`;
}

function setTheme() {
  let theme = "g100";
  try { theme = localStorage.getItem(THEME_KEY) || "g100"; } catch { /* Keep page default. */ }
  applyTheme(theme);
}

function applyTheme(theme, persist = false) {
  const selected = theme === "g10" ? "g10" : "g100";
  document.documentElement.dataset.carbonTheme = selected;
  document.querySelector('meta[name="color-scheme"]')?.setAttribute("content", selected === "g10" ? "light" : "dark");
  const nextTheme = selected === "g10" ? "dark" : "light";
  const button = $("theme-toggle");
  button?.setAttribute("aria-label", "Switch to " + nextTheme + " mode");
  if (button) {
    button.title = "Switch to " + nextTheme + " mode";
    button.querySelector("span").textContent = nextTheme[0].toUpperCase() + nextTheme.slice(1) + " mode";
    button.querySelector("svg").innerHTML = nextTheme === "light"
      ? '<circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M4.93 4.93l1.42 1.42m11.3 11.3 1.42 1.42M2 12h2m16 0h2M4.93 19.07l1.42-1.42m11.3-11.3 1.42-1.42"/>'
      : '<path d="M20.9 13A8.5 8.5 0 0 1 11 3.1 8.5 8.5 0 1 0 20.9 13Z"/>';
  }
  if (persist) {
    try { localStorage.setItem(THEME_KEY, selected); } catch { /* Keep the selected theme for this page view. */ }
  }
}

function render(data) {
  const health = $("health");
  health.textContent = data.health;
  health.className = `status-badge ${stateClass(data.health) || "status-neutral"}`;
  const host = data.host || {};
  const counts = data.counts || {};
  const guest = data.worker?.guest_resources;
  updateCards("overview", [
    card("Overall health", data.health, `Database: ${data.database}`),
    card("Mac host", host.state, host.uptime_seconds == null ? "Uptime not captured" : `Uptime ${Math.round(host.uptime_seconds / 3600)} h`),
    card("Ubuntu VM", data.worker?.vm, `Worker ready: ${data.worker?.ready ? "yes" : "no"}`),
    card("Execution policy", data.execution_policy, "Policy is displayed; this page cannot change it."),
    card("Website runs awaiting approval", counts.web_awaiting_approval ?? "Unavailable"),
    card("Website runs unresolved", counts.web_unresolved ?? "Unavailable"),
    card("Telegram runtime", data.telegram?.state || "unknown", data.telegram?.detail || "Separate from the web queue."),
  ]);
  updateCards("worker-resources", [
    card("Guest vCPU / CPU", guest ? `${guest.allocated_vcpus} vCPU · ${guest.cpu_utilization_percent.toFixed(1)}%` : "Unavailable", guest ? `Load average ${guest.load_average.join(" / ")}` : "No fresh guest telemetry sample; host utilization is not substituted."),
    card("Guest memory", guest ? `${bytes(guest.memory_used_bytes)} used of ${bytes(guest.memory_total_bytes)}` : "Unavailable", guest ? `${bytes(guest.memory_available_bytes)} available` : "Guest memory is not inferred from host allocation."),
    card("Guest swap", guest ? `${bytes(guest.swap_used_bytes)} used of ${bytes(guest.swap_total_bytes)}` : "Unavailable"),
    card("Guest root disk", guest ? `${bytes(guest.disk_used_bytes)} used of ${bytes(guest.disk_total_bytes)}` : "Unavailable", guest ? `${bytes(guest.disk_free_bytes)} free` : "Guest disk is not inferred from host disk."),
    card("Guest uptime / processes", guest ? `${Math.floor(guest.uptime_seconds / 3600)} h · ${guest.process_count} processes` : "Unavailable"),
    card("Guest network · cumulative", guest ? `RX ${bytes(guest.network_rx_bytes)} · TX ${bytes(guest.network_tx_bytes)}` : "Unavailable"),
    card("Mac root disk", host.disk ? `${bytes(host.disk.free_bytes)} free` : "Unavailable", host.disk ? `${bytes(host.disk.used_bytes)} used of ${bytes(host.disk.total_bytes)}` : "Host disk probe failed."),
    card("Mac load average · 1/5/15 min", Array.isArray(host.load_average) ? host.load_average.join(" / ") : "Unavailable"),
  ]);
  const supervisor = data.supervisor || {};
  const policy = supervisor.policy;
  updateCards("runtime", [
    ...Object.entries(data.services || {}).map(([name, service]) => card(`${name} service`, service.state, `PID ${service.pid} · uptime ${service.uptime_seconds}s · heartbeat ${service.heartbeat_age_seconds}s ago`)),
    card("Effective OpenCode model", data.execution_configuration?.effective_model || "not reported"),
    card("OpenCode execution limits", `${data.execution_configuration?.timeout_seconds ?? "?"}s · ${data.execution_configuration?.max_steps ?? "?"} steps`, `Profile ${data.execution_configuration?.profile || "unknown"} · binary version ${data.execution_configuration?.opencode_version || "not captured"}`),
    card("Worker supervisor", supervisor.state || "unknown", supervisor.reason || "No current lifecycle reason"),
    card("Supervisor monitor", supervisor.monitor_healthy === true ? "Healthy" : supervisor.monitor_healthy === false ? "Failed / recovering" : "Unknown", `Heartbeat age ${supervisor.heartbeat_age_seconds == null ? "unknown" : `${supervisor.heartbeat_age_seconds}s`}${supervisor.monitor_failure_type ? ` · ${supervisor.monitor_failure_type}` : ""}`),
    card("Desired worker policy", policy ? `always_on=${policy.always_on}; maintenance=${policy.maintenance}` : "Unavailable"),
    card("VM readiness", data.worker?.ready ? "Ready" : "Unavailable", `Observed VM state: ${data.worker?.vm || "unknown"}`),
    ...[
      "softnet_policy", "dns_relay", "guest_dns", "opencode_auth", "execution_agent", "workspace_profile", "browser_profile",
    ].map((name) => card(name.replaceAll("_", " "), data.worker?.readiness?.[name] || "unknown")),
    card("Supervisor retry", `${supervisor.retry_count ?? "unknown"}`, supervisor.next_retry_at ? `Next retry ${new Date(supervisor.next_retry_at * 1000).toLocaleString()}` : "No retry deadline recorded"),
    card("Failure handling", supervisor.operator_attention_required ? "Operator attention required" : "Automatic recovery", supervisor.persistent_failure_count ? `${supervisor.persistent_failure_count} matching persistent virtualization failures` : "No repeated persistent failure signature"),
    card("Last startup failure", supervisor.failure_category || "None recorded", [supervisor.failed_stage, supervisor.exit_code != null && `exit ${supervisor.exit_code}`].filter(Boolean).join(" · ")),
    card("Sanitized failure detail", supervisor.last_failure_message || "None recorded"),
  ]);
  const webRuns = data.web_runs || [];
  rows("web-runs", webRuns, "No pending-approval, queued one-shot, or unresolved website runs returned.");
  rows("telegram-tasks", data.telegram_historical_tasks || [], "No historical Telegram task records in the bounded recent window.");
  $("task-count").textContent = `${webRuns.length} active/pending website runs · ${counts.telegram_historical_records || 0} historical Telegram records (read-only)`;
  $("performance-policy").textContent = `Execution policy: ${data.execution_policy}. Only recorded stages are reported; missing observations are omitted.`;
  const limitations = $("limitations");
  limitations.replaceChildren(...(data.limitations || []).map((text) => element("li", "", text)));
  const timestamp = new Date(data.generated_at * 1000).toLocaleString();
  $("updated-at").textContent = `Updated ${timestamp}`;
  $("updated-footer").dateTime = new Date(data.generated_at * 1000).toISOString();
  $("updated-footer").textContent = timestamp;
  $("status-error").hidden = true;
  $("account-menu-wrap").classList.remove("hidden");
}

let historyCursor = null;
let historyLoaded = false;
let historyUpdatedAt = 0;
let supportingHistoryUpdatedAt = 0;
async function loadHistory(append = false) {
  const target = $("execution-history");
  if (!append) { historyCursor = null; target.replaceChildren(); }
  const query = new URLSearchParams({limit: "25"});
  if (append && historyCursor) query.set("cursor", historyCursor);
  const response = await fetch(`${BASE}/app/api/system-status/history?${query}`, {credentials: "same-origin", cache: "no-store"});
  if (response.status === 401) { location.assign(`${BASE}/app/login`); return; }
  if (!response.ok) throw new Error(`Execution history request failed (${response.status})`);
  const data = await response.json();
  const fragment = document.createDocumentFragment();
  for (const run of data.runs || []) {
    const row = element("article", "status-row");
    const summary = element("strong", "");
    summary.append(element("span", stateClass(run.state), run.state || "unknown"), document.createTextNode(` · ${run.objective || run.id}`));
    row.append(summary);
    const detail = [run.id, run.execution_id && `execution ${run.execution_id}`, run.updated_at && new Date(run.updated_at).toLocaleString(), run.error_category && `error ${run.error_category}`,
      run.timings && Object.entries(run.timings).map(([key, value]) => `${key.replaceAll("_seconds", "").replaceAll("_", " ")} ${value}s`).join(" · "),
      run.operation_durations_ms && Object.entries(run.operation_durations_ms).map(([key, value]) => `${key.replaceAll("_", " ")} ${value}ms`).join(" · ")].filter(Boolean).join(" · ");
    row.append(element("small", "", detail));
    if (run.conversation_id) {
      const link = element("a", "", "Open conversation");
      link.href = `${BASE}/app/chat/${encodeURIComponent(run.conversation_id)}`;
      row.append(link);
    }
    fragment.append(row);
  }
  if (!append && !(data.runs || []).length) target.append(element("p", "status-muted", "No web executions have been recorded."));
  target.append(fragment);
  historyCursor = data.next_cursor;
  $("history-more").hidden = !historyCursor;
  historyLoaded = true;
  historyUpdatedAt = Date.now();
}

async function loadSupportingHistory() {
  const requests = ["performance", "events", "titles"].map(async (name) => {
    const response = await fetch(`${BASE}/app/api/system-status/${name}?limit=25`, {credentials: "same-origin", cache: "no-store"});
    if (response.status === 401) { location.assign(`${BASE}/app/login`); throw new Error("Session expired"); }
    if (!response.ok) throw new Error(`${name} history request failed (${response.status})`);
    return [name, await response.json()];
  });
  for (const [name, data] of await Promise.all(requests)) {
    if (name === "performance") {
      $("performance-policy").textContent = `${data.note || "Recorded timing percentiles."} Sampled ${data.sample_count ?? 0} recent run records${data.sample_capped ? " (cap reached; window may be incomplete)" : ""}. Agent token usage is not reported by the current run ledger.`;
      const cards = [];
      for (const [windowName, stages] of Object.entries(data.windows || {})) {
        for (const [stage, values] of Object.entries(stages)) {
          cards.push(card(`${windowName} · ${stage.replaceAll("_seconds", "").replaceAll("_", " ")} median / P95`, `${values.median_seconds ?? "—"}s / ${values.p95_seconds ?? "—"}s`, `n=${values.count}`));
        }
      }
      updateCards("performance-summary", cards.length ? cards : [card("Timing percentiles", "Not captured", data.note || "No matching completed timing pairs yet.")]);
    } else if (name === "events") {
      rows("system-events", (data.events || []).map((event) => {
        const metadata = event.metadata || {};
        const detail = [metadata.vm && `VM ${metadata.vm}`, metadata.worker_ready != null && `worker ${metadata.worker_ready ? "ready" : "not ready"}`, metadata.softnet_status && `Softnet ${metadata.softnet_status}`, metadata.dns_relay_status && `DNS ${metadata.dns_relay_status}`, metadata.failed_stage && `stage ${metadata.failed_stage}`, metadata.failure_category && `failure ${metadata.failure_category}`, metadata.exit_code != null && `exit ${metadata.exit_code}`, metadata.retry_count != null && `retry ${metadata.retry_count}`, metadata.backoff_seconds != null && `backoff ${metadata.backoff_seconds}s`, metadata.attempt_duration_ms != null && `attempt ${metadata.attempt_duration_ms}ms`, metadata.next_retry_at && `next retry ${new Date(metadata.next_retry_at * 1000).toLocaleString()}`].filter(Boolean).join(" · ");
        return {status: event.category === "worker_lifecycle" ? metadata.state || event.category : event.category, description: `${event.service}: ${event.summary}`, updated_at: new Date(event.occurred_at * 1000).toLocaleString(), id: `event ${event.event_id}`, detail};
      }), "No structured runtime events recorded yet.");
    } else {
      rows("title-attempts", (data.titles || []).map((title) => ({status: title.state, description: `${title.model} · ${title.usage_status}`, id: title.conversation_id, updated_at: new Date(title.updated_at * 1000).toLocaleString(), attempts: title.attempts, latency_ms: title.latency_ms, input_tokens: title.input_tokens, output_tokens: title.output_tokens})), "No title attempts recorded yet.");
    }
  }
}

async function refresh() {
  try {
    const response = await fetch(`${BASE}/app/api/system-status`, { credentials: "same-origin", cache: "no-store" });
    if (response.status === 401) { location.assign(`${BASE}/app/login`); return; }
    if (!response.ok) throw new Error(`Status request failed (${response.status})`);
    render(await response.json());
    if (!historyLoaded || Date.now() - historyUpdatedAt >= 30_000) await loadHistory();
    if (Date.now() - supportingHistoryUpdatedAt >= 30_000) {
      await loadSupportingHistory();
      supportingHistoryUpdatedAt = Date.now();
    }
  } catch (error) {
    $("status-error").textContent = error instanceof Error ? error.message : "Status could not be loaded.";
    $("status-error").hidden = false;
  }
}

setTheme();
renderCardPlaceholders();
initializeLayout();
window.addEventListener("storage", (event) => { if (event.key === THEME_KEY) applyTheme(event.newValue || "g100"); });
$("theme-toggle").addEventListener("click", () => {
  applyTheme(document.documentElement.dataset.carbonTheme === "g10" ? "g100" : "g10", true);
});
function closeAccountMenu(restoreFocus = false) {
  $("account-menu").classList.add("hidden");
  $("account-avatar").setAttribute("aria-expanded", "false");
  if (restoreFocus) $("account-avatar").focus();
}
$("account-avatar").addEventListener("click", () => {
  const opening = $("account-menu").classList.contains("hidden");
  $("account-menu").classList.toggle("hidden", !opening);
  $("account-avatar").setAttribute("aria-expanded", String(opening));
  if (opening) $("account-menu").querySelector("button")?.focus();
});
document.addEventListener("pointerdown", (event) => {
  if (!$("account-menu").classList.contains("hidden")
      && !$("account-menu").contains(event.target)
      && !$("account-avatar").contains(event.target)) closeAccountMenu();
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && !$("account-menu").classList.contains("hidden")) closeAccountMenu(true);
});
function cookieValue(name) {
  const prefix = name + "=";
  const cookie = document.cookie.split(";").map((item) => item.trim()).find((item) => item.startsWith(prefix));
  return cookie ? decodeURIComponent(cookie.slice(prefix.length)) : "";
}
async function logoutCurrentSession() {
  closeAccountMenu();
  const csrf = cookieValue("toothless_web_csrf");
  if (!csrf) throw new Error("Your session cannot be safely ended here. Open Console and try again.");
  const response = await fetch(BASE + "/app/api/auth/logout", {
    method: "POST", credentials: "same-origin", cache: "no-store", headers: { "X-Toothless-CSRF": csrf },
  });
  if (!response.ok) throw new Error("Could not log out. Please retry.");
  await fetch(BASE + "/logout", { method: "POST", credentials: "same-origin", cache: "no-store" });
  location.assign(BASE + "/app/login");
}
$("logout").addEventListener("click", () => void logoutCurrentSession().catch((error) => {
  $("status-error").textContent = error instanceof Error ? error.message : "Could not log out.";
  $("status-error").hidden = false;
}));
$("logout-all").addEventListener("click", async () => {
  closeAccountMenu();
  if (!window.confirm("Log out Toothless on every device?")) return;
  const csrf = cookieValue("toothless_web_csrf");
  if (!csrf) {
    $("status-error").textContent = "Your session cannot be safely ended here. Open Console and try again.";
    $("status-error").hidden = false;
    return;
  }
  try {
    const response = await fetch(BASE + "/app/api/auth/logout-all", {
      method: "POST", credentials: "same-origin", cache: "no-store", headers: { "X-Toothless-CSRF": csrf },
    });
    if (!response.ok) throw new Error("Could not end all sessions. Please retry.");
    await fetch(BASE + "/logout", { method: "POST", credentials: "same-origin", cache: "no-store" });
    location.assign(BASE + "/app/login");
  } catch (error) {
    $("status-error").textContent = error instanceof Error ? error.message : "Could not end all sessions.";
    $("status-error").hidden = false;
  }
});
$("refresh").addEventListener("click", refresh);
$("history-more").addEventListener("click", () => void loadHistory(true).catch((error) => {
  $("status-error").textContent = error instanceof Error ? error.message : "Execution history could not be loaded.";
  $("status-error").hidden = false;
}));
refresh();
window.setInterval(refresh, 5000);
