const $ = (id) => document.getElementById(id);
const BASE = document.querySelector('meta[name="toothless-base-path"]').content;
const PAGE_SIZE = 50;
const THEME_STORAGE_KEY = "toothless-console-theme";
const topbarContext = $("topbar-context");
const workspaceHeader = document.querySelector(".workspace-header");
if (topbarContext && workspaceHeader) {
  const heading = workspaceHeader.querySelector(".workspace-heading");
  heading?.querySelector(".cds--eyebrow")?.remove();
  $("connection-pill")?.remove();
  topbarContext.append(...workspaceHeader.childNodes);
  workspaceHeader.remove();
}
const themeToggle = $("theme-toggle");
const accountMenu = $("account-menu");
if (themeToggle && accountMenu) {
  accountMenu.insertBefore(themeToggle, accountMenu.querySelector("#security-button"));
  document.querySelector(".cds--header-actions")?.remove();
}
$("account-avatar")?.classList.add("cds--icon-button");
const NEW_DRAFT_KEY = "toothless:console:new-conversation";
const THEME_ICONS = {
  light: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M4.93 4.93l1.42 1.42m11.3 11.3 1.42 1.42M2 12h2m16 0h2M4.93 19.07l1.42-1.42m11.3-11.3 1.42-1.42"/>',
  dark: '<path d="M20.9 13A8.5 8.5 0 0 1 11 3.1 8.5 8.5 0 1 0 20.9 13Z"/>',
};
function applyTheme(theme, persist = false) {
  const selected = theme === "g10" ? "g10" : "g100";
  document.documentElement.dataset.carbonTheme = selected;
  const scheme = selected === "g10" ? "light" : "dark";
  document.querySelector('meta[name="color-scheme"]').content = scheme;
  const button = $("theme-toggle");
  const nextTheme = selected === "g10" ? "dark" : "light";
  const label = `Switch to ${nextTheme} mode`;
  button.setAttribute("aria-label", label);
  button.title = label;
  button.querySelector("span").textContent = `${nextTheme[0].toUpperCase()}${nextTheme.slice(1)} mode`;
  button.querySelector("svg").innerHTML = THEME_ICONS[nextTheme];
  if (persist) {
    try { localStorage.setItem(THEME_STORAGE_KEY, selected); } catch { /* Theme remains active for this page view. */ }
  }
}
try { applyTheme(localStorage.getItem(THEME_STORAGE_KEY) || "g100"); } catch { applyTheme("g100"); }
window.addEventListener("storage", (event) => {
  if (event.key === THEME_STORAGE_KEY) applyTheme(event.newValue || "g100");
});
$("theme-toggle").addEventListener("click", () => {
  applyTheme(document.documentElement.dataset.carbonTheme === "g10" ? "g100" : "g10", true);
});
let conversationId = "";
let isNewConversation = false;
let selectedProjectId = "";
let selectedProjectName = "";
let conversationCursor = null;
let messageCursor = null;
let conversations = new Map();
let drafts = new Map();
let pendingSends = new Map();
const sendQueues = new Map();
const conversationCreates = new Map();
const conversationCreationSpecs = new Map();
const inFlightSends = new Map();
let loadGeneration = 0;
let deleteTarget = "";
let editingId = "";
let editingTitle = "";
let editingExpectedAt = "";
let editingError = "";
let savingRename = false;
let activeHistoryMenu = null;
let activeRunStream = null;
let streamedAssistant = null;
let streamedAssistantText = "";
let streamRenderTimer = 0;
let activeRunId = "";
let activeRunState = "";
let liveActivityCard = null;
let liveActivityCount = 0;
let runTimingLogCount = 0;
let automaticExecutionEnabled = false;
const ACTIVITY_LABELS = Object.freeze({
  queued: "Queued", dispatching: "Starting", running: "Working", cancelling: "Stopping",
  working: "Working", tool: "Using a tool", awaiting_approval: "Waiting for approval", awaiting_input: "Waiting for input",
  paused: "Paused", completed: "Completed", incomplete: "Incomplete", failed: "Failed", cancelled: "Cancelled", uncertain: "Needs reconciliation",
});

function logRunTiming(stage, detail = {}) {
  if (runTimingLogCount >= 80) return;
  runTimingLogCount += 1;
  console.info("[Toothless run timing]", { stage, ...detail });
}

function appPath(id = "") { return `${BASE}/app/${id ? `chat/${encodeURIComponent(id)}` : ""}`; }
function messageLane() { return $("message-lane") || $("messages"); }
function setStatus(message, kind = "") {
  const target = $("chat-status");
  target.textContent = message;
  target.dataset.state = kind;
}
function setHistoryStatus(message, kind = "") {
  const target = $("history-status");
  if (target) { target.textContent = message; target.dataset.state = kind; }
  $("retry-history").classList.toggle("hidden", kind !== "error");
}
function friendlyError(error) {
  if (navigator.onLine === false) return "Offline. Your message is preserved on this device; reconnect and retry.";
  if (error instanceof TypeError) return "Connection lost. Check your network and retry.";
  return error.message || "The request could not be completed.";
}
function notify(message, kind = "success") {
  const toast = document.createElement("div"); toast.className = `toast toast-${kind}`; toast.textContent = message;
  $("toast-root").append(toast);
  window.setTimeout(() => toast.remove(), 4200);
}
function iconSvg(name) {
  const drawings = {
    more: '<circle cx="5" cy="12" r="1"/><circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/>',
    rename: '<path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L8 18l-4 1 1-4Z"/>',
    copy: '<rect x="8" y="8" width="12" height="12" rx="1"/><path d="M16 8V5a1 1 0 0 0-1-1H5a1 1 0 0 0-1 1v10a1 1 0 0 0 1 1h3"/>',
    delete: '<path d="M3 6h18"/><path d="M8 6V4h8v2"/><path d="m19 6-1 14H6L5 6"/><path d="M10 11v5m4-5v5"/>',
  };
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24"); svg.setAttribute("aria-hidden", "true"); svg.setAttribute("focusable", "false");
  svg.innerHTML = drawings[name] || "";
  return svg;
}
function closeHistoryMenu(restoreFocus = false) {
  if (!activeHistoryMenu) return;
  const { trigger, menu } = activeHistoryMenu;
  menu.remove(); trigger.setAttribute("aria-expanded", "false"); activeHistoryMenu = null;
  if (restoreFocus && trigger.isConnected) trigger.focus();
}
function positionMenuNearTrigger(menu, trigger) {
  const rect = trigger.getBoundingClientRect();
  const width = menu.offsetWidth; const height = menu.offsetHeight; const gap = 4; const margin = 8;
  const left = Math.max(margin, Math.min(rect.right - width, window.innerWidth - width - margin));
  const below = rect.bottom + gap;
  const top = below + height <= window.innerHeight - margin
    ? below : Math.max(margin, rect.top - height - gap);
  menu.style.left = `${left}px`; menu.style.top = `${top}px`;
}
function showHistoryMenu(trigger, item) {
  if (activeHistoryMenu?.trigger === trigger) { closeHistoryMenu(true); return; }
  closeHistoryMenu();
  const menu = document.createElement("div"); menu.className = "history-action-menu"; menu.setAttribute("role", "menu");
  const actions = [
    ["Rename", "rename", () => beginRename(item)],
    ["Copy link", "copy", () => void copyLink(item.id)],
    ["Delete", "delete", () => showDelete(item)],
  ];
  for (const [label, icon, action] of actions) {
    const button = document.createElement("button"); button.type = "button"; button.setAttribute("role", "menuitem");
    button.append(iconSvg(icon)); const text = document.createElement("span"); text.textContent = label; button.append(text);
    button.addEventListener("click", () => { closeHistoryMenu(); action(); }); menu.append(button);
  }
  document.body.append(menu); activeHistoryMenu = { trigger, menu }; trigger.setAttribute("aria-expanded", "true");
  positionMenuNearTrigger(menu, trigger); menu.querySelector("button")?.focus();
}
document.addEventListener("pointerdown", (event) => {
  if (activeHistoryMenu && !activeHistoryMenu.menu.contains(event.target) && !activeHistoryMenu.trigger.contains(event.target)) closeHistoryMenu();
});
document.addEventListener("keydown", (event) => { if (event.key === "Escape") closeHistoryMenu(true); });
window.addEventListener("scroll", () => closeHistoryMenu(), true);
window.addEventListener("resize", () => closeHistoryMenu());
const NON_STOPPABLE_RUN_STATES = new Set(["", "awaiting_approval", "completed", "incomplete", "failed", "cancelled", "uncertain"]);
function updateComposerAction() {
  const button = $("composer-action");
  const canStop = Boolean(activeRunId) && !NON_STOPPABLE_RUN_STATES.has(activeRunState);
  button.type = canStop ? "button" : "submit";
  button.dataset.action = canStop ? "stop" : "send";
  button.classList.toggle("composer-stop", canStop);
  button.innerHTML = canStop
    ? '<svg viewBox="0 0 24 24" aria-hidden="true" focusable="false"><rect x="6" y="6" width="12" height="12" rx="1"/></svg>'
    : '<svg viewBox="0 0 24 24" aria-hidden="true" focusable="false"><path d="M12 19V5"/><path d="m5 12 7-7 7 7"/></svg>';
  const label = canStop ? (activeRunState === "cancelling" ? "Stopping run" : "Stop run") : (automaticExecutionEnabled ? "Send message" : "Request one-run approval");
  button.setAttribute("aria-label", label);
  button.title = label;
  button.disabled = !(conversationId || isNewConversation) || activeRunState === "cancelling";
}
function setRunState(state, detail = "", record = false) {
  activeRunState = state;
  updateComposerAction();
  if (state && state !== "awaiting_approval") renderAgentActivity(state, detail, record);
}
function renderAgentActivity(state, detail = "", record = false) {
  if (!Object.prototype.hasOwnProperty.call(ACTIVITY_LABELS, state)) return null;
  if (!liveActivityCard || !liveActivityCard.isConnected) {
    liveActivityCard = $("activity-template").content.firstElementChild.cloneNode(true);
    liveActivityCount = 0;
    messageLane().append(liveActivityCard);
  }
  liveActivityCard.dataset.state = state;
  liveActivityCard.querySelector(".activity-title").textContent = ACTIVITY_LABELS[state];
  liveActivityCard.querySelector(".activity-detail").textContent = detail;
  if (record && detail) {
    const entry = document.createElement("li");
    entry.textContent = detail;
    liveActivityCard.querySelector(".activity-log").append(entry);
    liveActivityCount += 1;
    liveActivityCard.querySelector(".activity-count").textContent = `${liveActivityCount} ${liveActivityCount === 1 ? "update" : "updates"}`;
  }
  return liveActivityCard;
}
function closeRunStream() {
  if (activeRunStream) activeRunStream.close();
  activeRunStream = null; streamedAssistant = null; streamedAssistantText = "";
  if (streamRenderTimer) window.clearTimeout(streamRenderTimer);
  streamRenderTimer = 0; activeRunId = "";
  activeRunState = "";
  liveActivityCard?.remove(); liveActivityCard = null; liveActivityCount = 0;
  updateComposerAction();
  $("run-approval").classList.add("hidden");
}
function attachRunStream(runId, objective = "") {
  if (!/^[0-9a-f-]{36}$/i.test(runId) || typeof EventSource === "undefined") return;
  closeRunStream();
  runTimingLogCount = 0;
  activeRunId = runId;
  $("run-approval-objective").textContent = objective;
  setRunState("queued", "Queued; reading the worker and dispatch status.", true);
  const source = new EventSource(`${BASE}/app/api/runs/${encodeURIComponent(runId)}/events`, { withCredentials: true });
  activeRunStream = source;
  source.onopen = () => logRunTiming("browser_connected", {
    run: runId.slice(0, 8), browser_received_at_ms: Date.now(), browser_elapsed_ms: performance.now(),
  });
  source.addEventListener("replay_complete", (event) => {
    try {
      const replay = JSON.parse(event.data);
      logRunTiming("browser_replay_complete", {
        run: runId.slice(0, 8), last_sequence: replay.last_sequence,
        replayed_count: replay.replayed_count, reconnect: replay.reconnect,
        server_sent_at_ms: replay.sent_at_ms, browser_received_at_ms: Date.now(),
        browser_elapsed_ms: performance.now(),
      });
    } catch { logRunTiming("browser_replay_metadata_invalid", { run: runId.slice(0, 8) }); }
  });
  source.addEventListener("snapshot", (event) => {
    try {
      const snapshot = JSON.parse(event.data);
      const labels = { queued: "Queued", dispatching: "Starting", running: "Working", cancelling: "Stopping", awaiting_approval: "Waiting for approval", awaiting_input: "Waiting for input" };
      if (labels[snapshot.state]) setStatus(labels[snapshot.state], "loading");
      const approvalPending = snapshot.state === "awaiting_approval";
      $("run-approval").classList.toggle("hidden", !approvalPending);
      setRunState(snapshot.state, `Host reports: ${labels[snapshot.state] || snapshot.state}.`, false);
    } catch { setStatus("Run status could not be read.", "error"); }
  });
  source.addEventListener("worker_status", (event) => {
    try {
      const item = JSON.parse(event.data);
      const state = String(item.state || "unavailable");
      const detail = String(item.detail || "Worker lifecycle status is unavailable; the request remains queued.");
      const kind = state === "failed" || state === "unavailable" || state === "attention_required" ? "error" : "loading";
      setStatus(detail, kind);
      renderAgentActivity(state === "failed" || state === "attention_required" ? "failed" : "queued", detail, false);
      logRunTiming("worker_status", { run: runId.slice(0, 8), state, queued_seconds: item.queued_seconds });
    } catch { setStatus("Worker status could not be read; the request remains queued.", "error"); }
  });
  source.addEventListener("agent", (event) => {
    try {
      const item = JSON.parse(event.data);
      logRunTiming("browser_event_received", {
        run: runId.slice(0, 8), sequence: item.sequence, event_type: item.type,
        guest_emitted_at_ms: item.metadata?.guest_emitted_at_ms,
        host_received_at_ms: item.metadata?.host_received_at_ms,
        host_persisted_at: item.created_at, sse_sent_at_ms: item.sse_sent_at_ms,
        browser_received_at_ms: Date.now(), browser_elapsed_ms: performance.now(),
      });
      if (item.type === "assistant_delta" && typeof item.text === "string") {
        if (!streamedAssistant) {
          streamedAssistant = document.createElement("article"); streamedAssistant.className = "message assistant";
          const header = document.createElement("header"); const label = document.createElement("small"); label.textContent = "TOOTHLESS · LIVE";
          const body = document.createElement("div"); body.className = "message-body"; streamedAssistant.append(header, body); header.append(label); messageLane().append(streamedAssistant);
        }
        streamedAssistantText += item.text;
        if (!streamRenderTimer) streamRenderTimer = window.setTimeout(() => {
          streamRenderTimer = 0;
          if (!streamedAssistant?.isConnected) return;
          const body = streamedAssistant.querySelector(".message-body");
          const nearBottom = isNearMessagesBottom();
          body.replaceChildren(); renderMarkdown(body, streamedAssistantText);
          if (nearBottom) $("messages").scrollTop = $("messages").scrollHeight;
        }, 80);
      } else if (item.type === "tool") {
        const status = item.status === "error" ? "failed" : "tool";
        renderAgentActivity(status, `${String(item.tool_name || "Tool")} · ${String(item.status || "running")}`, true);
      } else if (item.type === "progress") {
        const activityLabels = {
          starting: "Starting OpenCode", thinking: "Thinking", generating: "Generating a response",
          executing_tool: "Running a tool", waiting_for_subprocess: "Waiting for a subprocess",
          retrying: "Retrying the provider", potentially_stalled: "Checking for a stalled session",
          monitoring_unavailable: "Activity details unavailable; task remains bounded",
        };
        const detail = item.status ? activityLabels[item.status] || "OpenCode reported progress." : "OpenCode reported a new step.";
        renderAgentActivity("working", detail, true);
      } else if (item.type === "error") {
        const detail = `Tool error · ${String(item.error_category || "unknown")}`;
        setStatus(detail, "error"); renderAgentActivity("failed", detail, true);
      } else if (item.type === "state" && item.status) {
        const stateLabels = { queued: "Queued", dispatching: "Starting", running: "Working", cancelling: "Stopping", completed: "Completed", incomplete: "Incomplete", failed: "Failed", cancelled: "Cancelled", uncertain: "Needs reconciliation" };
        setStatus(stateLabels[item.status] || "Run updated.", ["failed", "incomplete", "uncertain"].includes(item.status) ? "error" : "loading");
        $("run-approval").classList.toggle("hidden", item.status !== "awaiting_approval");
        setRunState(item.status, stateLabels[item.status] || "Run state updated.", true);
      }
      if (isNearMessagesBottom()) $("messages").scrollTop = $("messages").scrollHeight;
    } catch { setStatus("A live event could not be displayed.", "error"); }
  });
  source.addEventListener("terminal", () => {
    const finalConversationId = conversationId;
    const liveMessage = streamedAssistant;
    const streamedText = streamedAssistantText;
    closeRunStream();
    if (finalConversationId && conversationId === finalConversationId && liveMessage?.isConnected) {
      setStatus("Generation completed. Confirming response save…", "loading");
      void (async () => {
        try {
          const page = await request(`/app/api/conversations/${encodeURIComponent(finalConversationId)}/messages`);
          if (conversationId !== finalConversationId || !liveMessage.isConnected) return;
          const saved = (page.messages || []).find((message) =>
            message.role === "assistant" && message.associated_run_id === runId
          );
          if (!saved) {
            liveMessage.querySelector("header small").textContent = "TOOTHLESS · SAVE UNCONFIRMED";
            setStatus("The response was generated, but its database save is not yet confirmed. Refresh to check persistence.", "error");
            return;
          }
          const body = liveMessage.querySelector(".message-body");
          if (saved.content !== streamedText) { body.replaceChildren(); renderMarkdown(body, saved.content); }
          liveMessage.dataset.messageId = saved.id;
          liveMessage.dataset.content = saved.content;
          liveMessage.querySelector("header small").textContent = "TOOTHLESS";
          const header = liveMessage.querySelector("header");
          const time = document.createElement("time"); time.dateTime = saved.created_at;
          time.textContent = new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit" }).format(new Date(saved.created_at));
          const copy = document.createElement("button"); copy.className = "copy-message"; copy.type = "button"; copy.textContent = "Copy";
          copy.addEventListener("click", async () => {
            try { await navigator.clipboard.writeText(saved.content); notify("Message copied."); }
            catch { notify("Clipboard access is unavailable.", "error"); }
          });
          const tools = document.createElement("div"); tools.className = "message-tools"; tools.append(time, copy); header.append(tools);
          setStatus("Response generated and saved.", "success");
        } catch (error) {
          if (conversationId === finalConversationId) setStatus(`Response generated; persistence could not be confirmed. ${friendlyError(error)}`, "error");
        }
      })();
    }
  });
  source.onerror = () => {
    if (activeRunStream === source) {
      logRunTiming("browser_reconnect_pending", {
        run: runId.slice(0, 8), last_sequence: source.lastEventId || null,
        browser_received_at_ms: Date.now(), browser_elapsed_ms: performance.now(),
      });
      setStatus("Live updates reconnecting…", "loading");
    }
  };
}
async function decideRunApproval(decision) {
  const runId = activeRunId;
  if (!/^[0-9a-f-]{36}$/i.test(runId) || !["approve", "reject"].includes(decision)) return;
  const approve = $("approve-run"); const reject = $("reject-run"); const status = $("run-approval-status");
  approve.disabled = true; reject.disabled = true; status.textContent = decision === "approve" ? "Recording exact one-run approval…" : "Rejecting request…";
  try {
    const result = await request(`/app/api/runs/${encodeURIComponent(runId)}/${decision}`, csrfOptions("POST", {}));
    $("run-approval").classList.add("hidden");
    setStatus(decision === "approve" ? "Approved once. The request is queued; no other message was authorized." : "Request rejected. Nothing was started.", "success");
    notify(decision === "approve" ? "One run approved." : "Request rejected.");
    if (result.run?.state === "queued") setRunState("queued", "Run queued after approval.", true);
    else closeRunStream();
  } catch (error) {
    status.textContent = friendlyError(error);
    if (error.status === 409) { $("run-approval").classList.add("hidden"); void openConversation(conversationId, { push: false }); }
    else { approve.disabled = false; reject.disabled = false; }
  }
}
async function request(path, options = {}) {
  const response = await fetch(`${BASE}${path}`, { credentials: "same-origin", cache: "no-store", ...options });
  if (response.status === 401) {
    $("console").classList.add("hidden"); $("login").classList.remove("hidden");
    const error = new Error("Your session expired. Sign in again to continue."); error.status = 401;
    $("password-login-error").textContent = error.message;
    throw error;
  }
  if (!response.ok) {
    const detail = (await response.text()).slice(0, 300);
    const error = new Error(detail || `Request failed (${response.status})`);
    error.status = response.status;
    throw error;
  }
  return response.status === 204 ? {} : response.json();
}
function csrfOptions(method, body) {
  const token = document.cookie.split("; ").find((part) => part.startsWith("toothless_web_csrf="))?.split("=").slice(1).join("=") || "";
  return { method, headers: { "Content-Type": "application/json", "X-Toothless-CSRF": decodeURIComponent(token) }, body: JSON.stringify(body) };
}
function dateGroup(value) {
  const date = new Date(value); const today = new Date();
  const start = (item) => new Date(item.getFullYear(), item.getMonth(), item.getDate()).getTime();
  const days = Math.round((start(today) - start(date)) / 86400000);
  if (days === 0) return "Today";
  if (days === 1) return "Yesterday";
  if (days <= 7) return "Previous 7 days";
  return "Older";
}
function isNearMessagesBottom() {
  const root = $("messages");
  return root.scrollHeight - root.scrollTop - root.clientHeight < 120;
}
function conversationLink(id) { return `${location.origin}${appPath(id)}`; }
function fallbackConversationTitle(message) {
  const normalized = String(message).split(/\s+/).filter(Boolean).join(" ");
  return normalized.slice(0, 77).trimEnd() + (normalized.length > 77 ? "…" : "");
}
async function refreshGeneratedTitle(id, initialTitle) {
  for (let attempt = 0; attempt < 20; attempt += 1) {
    await new Promise((resolve) => window.setTimeout(resolve, 1000));
    try {
      const detail = await request(`/app/api/conversations/${encodeURIComponent(id)}`);
      const current = detail.conversation;
      if (current.title !== initialTitle) {
        conversations.set(id, current);
        if (conversationId === id) $("chat-title").textContent = current.title;
        updateHistoryEntry(current);
        return;
      }
    } catch { return; }
  }
}
function draftKey(id) { return `toothless:console:draft:${id}`; }
function pendingKey(id) { return `toothless:console:pending:${id}`; }
function readSession(key) { try { return sessionStorage.getItem(key); } catch { return null; } }
function writeSession(key, value) { try { if (value === null) sessionStorage.removeItem(key); else sessionStorage.setItem(key, value); } catch { /* Browser storage can be disabled; the live draft still remains in memory. */ } }
function pendingForConversation(id) {
  let pending = pendingSends.get(id);
  if (pending) return pending;
  try {
    const stored = JSON.parse(readSession(pendingKey(id)) || "[]");
    const records = Array.isArray(stored) ? stored : [stored];
    pending = new Map(records.filter((item) => item && typeof item.requestId === "string" && typeof item.content === "string").map((item) => [item.requestId, item]));
  } catch { pending = new Map(); }
  pendingSends.set(id, pending);
  return pending;
}
function savePending(id) {
  const pending = pendingForConversation(id);
  writeSession(pendingKey(id), pending.size ? JSON.stringify([...pending.values()]) : null);
}
function optimisticMessage(id, pending) {
  const root = messageLane();
  let item = [...root.querySelectorAll("[data-client-request-id]")].find((candidate) => candidate.dataset.clientRequestId === pending.requestId);
  if (item) return item;
  item = document.createElement("article"); item.className = `message user message-pending${pending.error ? " message-pending-failed" : ""}`;
  item.dataset.clientRequestId = pending.requestId;
  const header = document.createElement("header"); const label = document.createElement("small"); label.textContent = "YOU";
  const state = document.createElement("span"); state.className = "message-save-state"; state.textContent = pending.error ? "Not saved" : "Saving…"; state.title = pending.error || "";
  header.append(label, state);
  const body = document.createElement("div"); body.className = "message-body"; renderMarkdown(body, pending.content);
  const retry = document.createElement("button"); retry.className = `cds--button cds--button--tertiary pending-retry${pending.error ? "" : " hidden"}`; retry.type = "button"; retry.textContent = "Retry save";
  retry.addEventListener("click", () => void persistPendingMessage(id, pending));
  root.querySelector(".welcome")?.remove();
  item.append(header, body, retry); root.append(item);
  if (conversationId === id && isNearMessagesBottom()) $("messages").scrollTop = $("messages").scrollHeight;
  return item;
}
function markPendingMessage(id, pending, state, detail = "") {
  if (conversationId !== id) return;
  const item = [...messageLane().querySelectorAll("[data-client-request-id]")].find((candidate) => candidate.dataset.clientRequestId === pending.requestId);
  if (!item) return;
  item.classList.toggle("message-pending-failed", state === "failed");
  const label = item.querySelector(".message-save-state");
  label.textContent = state === "saved" ? "Saved" : state === "saving" ? "Saving…" : "Not saved";
  label.title = detail;
  item.querySelector(".pending-retry").classList.toggle("hidden", state !== "failed");
}
function ensureConversationCreated(id, creation) {
  if (!conversationCreates.has(id)) {
    const requestPromise = request("/app/api/conversations", csrfOptions("POST", {
      id, title: creation.title, project_id: creation.projectId || null,
    })).then((result) => {
      if (result.id !== id) throw new Error("The server returned a different conversation ID.");
      writeSession(NEW_DRAFT_KEY, null);
      conversationCreationSpecs.delete(id);
      return result;
    }).catch((error) => { conversationCreates.delete(id); throw error; });
    conversationCreates.set(id, requestPromise);
  }
  return conversationCreates.get(id);
}
function persistPendingMessage(id, pending) {
  const sendKey = `${id}:${pending.requestId}`;
  if (inFlightSends.has(sendKey)) return inFlightSends.get(sendKey);
  const item = optimisticMessage(id, pending);
  const queue = sendQueues.get(id) || Promise.resolve();
  const operation = queue.catch(() => {}).then(async () => {
    markPendingMessage(id, pending, "saving");
    if (pending.creation) await ensureConversationCreated(id, pending.creation);
    const saved = await request(`/app/api/conversations/${encodeURIComponent(id)}/messages`, csrfOptions("POST", {
      content: pending.content, client_request_id: pending.requestId,
    }));
    const pendingItems = pendingForConversation(id); pendingItems.delete(pending.requestId); savePending(id);
    item.dataset.messageId = saved.message?.id || "";
    markPendingMessage(id, pending, "saved");
    const conversation = conversations.get(id);
    if (conversation) {
      conversation.updated_at = new Date().toISOString();
      conversations.set(id, conversation);
      updateHistoryEntry(conversation);
    }
    if (saved.execution === "queued" && saved.run?.id) {
      if (conversationId === id) { setStatus("Run queued. Connecting to live updates…", "loading"); attachRunStream(saved.run.id, pending.content); }
      notify("Run queued.");
    } else if (saved.execution === "awaiting_approval" && saved.run?.id) {
      if (conversationId === id) { setStatus("Review this exact request below. Nothing has started.", "success"); attachRunStream(saved.run.id, pending.content); }
      notify("Request saved; awaiting your approval here.");
    } else {
      if (conversationId === id) { setStatus("Message saved as a note. No work was started.", "success"); appendSavedNotice(); }
    }
    if (saved.title_generation_scheduled) void refreshGeneratedTitle(id, fallbackConversationTitle(pending.content));
  }).catch((error) => {
    pending.error = friendlyError(error); savePending(id);
    markPendingMessage(id, pending, "failed", friendlyError(error));
    if (conversationId === id) setStatus(`${friendlyError(error)} Your message is preserved; Retry save uses the same request ID.`, "error");
  });
  sendQueues.set(id, operation);
  inFlightSends.set(sendKey, operation);
  operation.finally(() => {
    if (sendQueues.get(id) === operation) sendQueues.delete(id);
    if (inFlightSends.get(sendKey) === operation) inFlightSends.delete(sendKey);
  });
  return operation;
}
function appendSavedNotice() {
  const root = messageLane();
  const item = document.createElement("article"); item.className = "message system-visible-event";
  const label = document.createElement("small"); label.textContent = "STATUS";
  const body = document.createElement("div"); body.className = "message-body";
  body.textContent = "Message saved. Agent execution is not enabled; no work was started.";
  item.append(label, body); root.append(item);
  if (isNearMessagesBottom()) $("messages").scrollTop = $("messages").scrollHeight;
}
function renderHistory(items, append = false) {
  const root = $("history");
  if (!append) root.replaceChildren();
  const renderedIds = new Set([...root.querySelectorAll(".history-row")].map((row) => row.dataset.id));
  for (const item of items) {
    if (renderedIds.has(item.id)) continue;
    renderedIds.add(item.id);
    conversations.set(item.id, item);
    const group = dateGroup(item.updated_at || item.created_at);
    let section = [...root.children].find((child) => child.dataset.group === group);
    if (!section) {
      section = document.createElement("section"); section.className = "history-group"; section.dataset.group = group;
      const heading = document.createElement("p"); heading.className = "history-date"; heading.textContent = group;
      section.append(heading); root.append(section);
    }
    const row = document.createElement("div"); row.className = "history-row"; row.dataset.id = item.id;
    if (item.id === editingId) {
      row.classList.add("history-row-editing");
      const form = document.createElement("form"); form.className = "inline-rename";
      const input = document.createElement("input"); input.className = "cds--text-input"; input.type = "text"; input.maxLength = 200; input.required = true; input.value = editingTitle; input.setAttribute("aria-label", "Conversation title"); input.setAttribute("aria-describedby", `rename-error-${item.id}`);
      input.addEventListener("input", () => { editingTitle = input.value; });
      input.addEventListener("keydown", (event) => { if (event.key === "Escape") { event.preventDefault(); cancelRename(); } });
      form.addEventListener("submit", (event) => { event.preventDefault(); void saveRename(item.id); });
      const actions = document.createElement("div"); actions.className = "inline-rename-actions";
      const save = document.createElement("button"); save.className = "cds--button cds--button--primary"; save.type = "submit"; save.disabled = savingRename; save.textContent = savingRename ? "Saving…" : "Save";
      const cancel = document.createElement("button"); cancel.className = "cds--button cds--button--secondary"; cancel.type = "button"; cancel.disabled = savingRename; cancel.textContent = "Cancel"; cancel.addEventListener("click", cancelRename);
      const error = document.createElement("span"); error.id = `rename-error-${item.id}`; error.className = "inline-rename-error"; error.setAttribute("role", "alert"); error.textContent = editingError;
      actions.append(save, cancel); form.append(input, actions, error); row.append(form);
    } else {
      const open = document.createElement("button"); open.className = "history-open"; open.type = "button";
      open.textContent = item.title; open.title = item.title; open.setAttribute("aria-current", item.id === conversationId ? "page" : "false");
      open.addEventListener("click", () => { void openConversation(item.id, { push: true }); closeMobileSidebar(); });
      const menuButton = document.createElement("button"); menuButton.className = "history-menu-trigger"; menuButton.type = "button";
      menuButton.setAttribute("aria-label", `Actions for ${item.title}`); menuButton.setAttribute("aria-haspopup", "menu"); menuButton.setAttribute("aria-expanded", "false");
      menuButton.append(iconSvg("more")); menuButton.addEventListener("click", () => showHistoryMenu(menuButton, item));
      row.append(open, menuButton);
    }
    section.append(row);
  }
  if (!items.length && !append) {
    const empty = document.createElement("p"); empty.className = "history-empty"; empty.textContent = "Your conversations will appear here."; root.append(empty);
  }
  $("more-conversations").classList.toggle("hidden", !conversationCursor);
}
function updateHistoryEntry(item) {
  const row = [...$("history").querySelectorAll(".history-row")].find((candidate) => candidate.dataset.id === item.id);
  if (!row) { renderHistory([item], true); return; }
  const open = row.querySelector(".history-open");
  if (open) { open.textContent = item.title; open.title = item.title; }
  const menu = row.querySelector(".history-menu-trigger");
  if (menu) menu.setAttribute("aria-label", `Actions for ${item.title}`);
}
async function loadHistory({ append = false } = {}) {
  const root = $("history");
  const showSkeleton = !append && !root.childElementCount;
  if (showSkeleton) {
    root.setAttribute("aria-busy", "true");
    for (let index = 0; index < 5; index += 1) { const skeleton = document.createElement("div"); skeleton.className = "history-skeleton"; root.append(skeleton); }
  }
  try {
    const url = `/app/api/conversations?limit=${PAGE_SIZE}${append && conversationCursor ? `&cursor=${encodeURIComponent(conversationCursor)}` : ""}`;
    const data = await request(url);
    conversationCursor = data.next_cursor || null;
    renderHistory(data.conversations || [], append);
    setHistoryStatus("");
    if (!append && !conversationId && !isNewConversation && !history.state?.newConversation && !history.state?.returnConversationId && (data.conversations || []).length && !location.pathname.includes("/chat/")) {
      await openConversation(data.conversations[0].id, { push: false });
    }
  } catch (error) { if (showSkeleton) root.replaceChildren(); setHistoryStatus(friendlyError(error), "error"); }
  finally { root.removeAttribute("aria-busy"); }
}
function welcome({ draft = false } = {}) {
  const root = messageLane(); root.replaceChildren();
  const box = document.createElement("div"); box.className = "welcome";
  const description = draft ? "Send a message to create this conversation." : "Choose a project or start a new conversation.";
  for (const [tag, className, value] of [["div", "welcome-mark", "T"], ["p", "cds--eyebrow", "CONVERSATION NOTES"], ["h1", "", "A clear place to think."], ["p", "", description], ["span", "", "Requests wait for one-run owner approval before execution."]]) {
    const element = document.createElement(tag); if (className) element.className = className; element.textContent = value; box.append(element);
  }
  root.append(box); $("chat-title").textContent = selectedProjectName ? `${selectedProjectName} · New conversation` : "New conversation"; conversationId = ""; isNewConversation = draft;
  $("conversation-menu-button").classList.add("hidden"); $("load-older-messages").classList.add("hidden");
  $("message").disabled = !draft; $("composer").querySelector("button").disabled = !draft; $("message").value = "";
  if (draft) {
    try { $("message").value = JSON.parse(readSession(NEW_DRAFT_KEY) || "{}").content || ""; } catch { /* Start with an empty draft when saved browser state is invalid. */ }
  }
  resizeComposer(); setStatus(""); updateJumpButton();
}
function startNewConversation() {
  if (conversationId && $("message").value.trim()) {
    drafts.set(conversationId, $("message").value);
    writeSession(draftKey(conversationId), $("message").value);
  }
  closeRunStream(); loadGeneration += 1;
  const returnConversationId = conversationId || history.state?.returnConversationId || "";
  welcome({ draft: true });
  const draftState = { newConversation: true, returnConversationId };
  if (location.pathname === appPath()) {
    if (history.state?.newConversation) history.replaceState(draftState, "", appPath());
    else if (returnConversationId) {
      history.replaceState({ returnConversationId }, "", appPath());
      history.pushState(draftState, "", appPath());
    } else history.replaceState(draftState, "", appPath());
  } else history.pushState(draftState, "", appPath());
  closeMobileSidebar(); $("message").focus();
}
function renderMarkdown(container, source) {
  if (!window.marked?.parse) { container.textContent = source; return; }
  try {
    const parsed = new DOMParser().parseFromString(window.marked.parse(source, { gfm: true, breaks: false }), "text/html");
    const allowed = new Set(["A", "BLOCKQUOTE", "BR", "CODE", "DEL", "EM", "H1", "H2", "H3", "H4", "H5", "H6", "HR", "LI", "OL", "P", "PRE", "STRONG", "TABLE", "TBODY", "TD", "TH", "THEAD", "TR", "UL"]);
    const sanitize = (node) => {
      for (const child of [...node.children]) {
        if (!allowed.has(child.tagName)) { child.replaceWith(document.createTextNode(child.textContent || "")); continue; }
        const href = child.tagName === "A" ? child.getAttribute("href") : null;
        const codeClass = child.tagName === "CODE" ? child.className.match(/^language-[a-zA-Z0-9_+-]{1,40}$/)?.[0] : null;
        for (const attribute of [...child.attributes]) child.removeAttribute(attribute.name);
        if (href) {
          try {
            const url = new URL(href, location.href);
            if (["https:", "mailto:"].includes(url.protocol) && !url.username && !url.password) {
              child.href = url.href; child.target = "_blank"; child.rel = "noopener noreferrer";
            } else child.replaceWith(document.createTextNode(child.textContent || ""));
          } catch { child.replaceWith(document.createTextNode(child.textContent || "")); }
        }
        if (codeClass) child.className = codeClass;
        sanitize(child);
      }
    };
    sanitize(parsed.body);
    container.replaceChildren(...[...parsed.body.childNodes].map((node) => document.importNode(node, true)));
    for (const pre of container.querySelectorAll("pre")) {
      const wrapper = document.createElement("div"); wrapper.className = "code-block";
      const copy = document.createElement("button"); copy.type = "button"; copy.className = "copy-code"; copy.textContent = "Copy code";
      copy.addEventListener("click", async () => {
        try { await navigator.clipboard.writeText(pre.textContent || ""); copy.textContent = "Copied"; }
        catch { copy.textContent = "Copy unavailable"; }
        window.setTimeout(() => { copy.textContent = "Copy code"; }, 1200);
      });
      pre.replaceWith(wrapper); wrapper.append(copy, pre);
    }
  } catch { container.textContent = source; }
}
function failureReason(category) {
  const reasons = {
    authentication: "The worker could not authenticate with its configured OpenCode provider.",
    timeout: "The run exceeded its allowed time limit.",
    network: "The worker encountered a network or DNS failure.",
    cancellation: "The run was cancelled before it completed.",
    objective_incomplete: "The run ended without verifying the requested result.",
    model_policy_mismatch: "The worker rejected the request because its model or profile did not match the installed policy.",
    worker_failure: "The worker reported an execution failure, but a more specific reason was not retained for this run.",
    scope_mismatch: "The run did not match its authorized execution scope.",
    invalid_objective: "The saved request was invalid for execution.",
    worker_not_ready: "The protected worker was not ready to execute the request.",
  };
  return reasons[category] || "Failure details are unavailable for this run.";
}
function renderMessages(root, items, { appendOlder = false, scrollToBottom = true, preserveTop = 0 } = {}) {
  if (!appendOlder) root.replaceChildren();
  const scroller = $("messages");
  const previousHeight = scroller.scrollHeight; const previousTop = scroller.scrollTop;
  let group = "";
  for (const message of items) {
    const day = dateGroup(message.created_at);
    if (day !== group) { group = day; const divider = document.createElement("div"); divider.className = "message-date"; divider.textContent = day; root.append(divider); }
    const item = document.createElement("article"); item.className = `message ${message.role}`;
    if (message.id) item.dataset.messageId = message.id;
    if (message.content) item.dataset.content = message.content;
    const header = document.createElement("header");
    const label = document.createElement("small"); label.textContent = message.role === "user" ? "YOU" : message.role === "system-visible-event" ? "STATUS" : "TOOTHLESS";
    const time = document.createElement("time"); time.dateTime = message.created_at; time.textContent = new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit" }).format(new Date(message.created_at));
    const tools = document.createElement("div"); tools.className = "message-tools"; tools.append(time);
    const copy = document.createElement("button"); copy.className = "copy-message"; copy.type = "button"; copy.textContent = "Copy"; copy.setAttribute("aria-label", "Copy message");
    copy.addEventListener("click", async () => { try { await navigator.clipboard.writeText(message.content); notify("Message copied."); } catch { notify("Clipboard access is unavailable.", "error"); } });
    tools.append(copy); header.append(label, tools); const body = document.createElement("div"); body.className = "message-body"; renderMarkdown(body, message.content); item.append(header, body);
    if (message.role === "user" && message.status === "failed" && message.associated_run_id) {
      const failure = document.createElement("div"); failure.className = "message-failure";
      const failedLabel = document.createElement("strong"); failedLabel.textContent = "Failed";
      const info = document.createElement("button"); info.type = "button"; info.className = "failure-info";
      info.setAttribute("aria-label", "Show failure reason"); info.setAttribute("aria-expanded", "false");
      info.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true" focusable="false"><circle cx="12" cy="12" r="9"/><path d="M12 11v5m0-8h.01"/></svg>';
      const reason = document.createElement("span"); reason.className = "failure-reason"; reason.hidden = true;
      reason.textContent = failureReason(message.error_category);
      info.addEventListener("click", () => {
        reason.hidden = !reason.hidden;
        info.setAttribute("aria-expanded", String(!reason.hidden));
      });
      failure.append(failedLabel, info, reason);
      if (["workspace-v1", "workspace-v1-once"].includes(message.permission_scope)) {
        const retry = document.createElement("button"); retry.type = "button";
        retry.className = "cds--button cds--button--tertiary retry-run"; retry.textContent = "Retry";
        retry.addEventListener("click", () => void retryFailedRun(message.associated_run_id, retry));
        failure.append(retry);
      }
      item.append(failure);
    }
    root.append(item);
  }
  if (appendOlder) scroller.scrollTop = scroller.scrollHeight - previousHeight + previousTop;
  else if (root === messageLane()) scroller.scrollTop = scrollToBottom ? scroller.scrollHeight : Math.min(preserveTop, Math.max(0, scroller.scrollHeight - scroller.clientHeight));
}
const retryRequestIds = new Map();
async function retryFailedRun(runId, button) {
  if (!conversationId || button.disabled) return;
  const key = `toothless:console:retry:${runId}`;
  let requestId = retryRequestIds.get(runId) || readSession(key);
  if (!requestId) requestId = crypto.randomUUID();
  retryRequestIds.set(runId, requestId); writeSession(key, requestId);
  button.disabled = true; button.textContent = "Submitting…";
  try {
    const result = await request(`/app/api/runs/${encodeURIComponent(runId)}/retry`, csrfOptions("POST", { client_request_id: requestId }));
    retryRequestIds.delete(runId); writeSession(key, null);
    await openConversation(conversationId, { push: false });
    if (result.execution === "awaiting_approval") {
      setStatus("Retry submitted for one-run approval. Nothing will start until you approve it.", "success");
      notify("Retry is awaiting your approval.");
    } else {
      const state = result.execution || result.run?.state || "already recorded";
      setStatus(`This retry request already exists (${state}); no duplicate was created.`, "success");
      notify("Existing retry request restored.");
    }
  } catch (error) {
    setStatus(`${friendlyError(error)} Your retry request is safe to submit again.`, "error");
    button.disabled = false; button.textContent = "Retry";
  }
}
function showMessageSkeleton(root) {
  root.replaceChildren();
  for (let index = 0; index < 4; index += 1) { const skeleton = document.createElement("div"); skeleton.className = `message-skeleton ${index % 2 ? "message-skeleton-user" : ""}`; root.append(skeleton); }
}
function updateJumpButton() {
  const root = $("messages"); const away = root.scrollHeight - root.scrollTop - root.clientHeight > 120;
  $("jump-latest").classList.toggle("hidden", !away || !conversationId);
}
async function openConversation(id, { push = false } = {}) {
  closeRunStream();
  const generation = ++loadGeneration;
  isNewConversation = false;
  const preservePosition = conversationId === id;
  const currentMessages = $("messages");
  const previousTop = currentMessages.scrollTop;
  const wasNearBottom = currentMessages.scrollHeight - currentMessages.scrollTop - currentMessages.clientHeight < 120;
  const item = conversations.get(id);
  conversationId = id;
  if (push && location.pathname !== appPath(id)) history.pushState({ conversationId: id }, "", appPath(id));
  $("chat-title").textContent = item?.title || "Loading conversation…";
  $("messages").setAttribute("aria-busy", "true"); showMessageSkeleton(messageLane()); setStatus("Loading conversation…", "loading");
  $("retry-conversation").classList.add("hidden");
  $("conversation-menu-button").classList.remove("hidden");
  $("message").disabled = true; $("composer").querySelector("button").disabled = true;
  try {
    const [detail, data] = await Promise.all([
      request(`/app/api/conversations/${encodeURIComponent(id)}`),
      request(`/app/api/conversations/${encodeURIComponent(id)}/messages`),
    ]);
    if (generation !== loadGeneration) return;
    conversationId = id; messageCursor = data.next_cursor || null;
    const conversation = detail.conversation; conversations.set(id, conversation); $("chat-title").textContent = conversation.title;
    $("messages").setAttribute("aria-busy", "false");
    const savedMessages = data.messages || [];
    renderMessages(messageLane(), savedMessages, { scrollToBottom: !preservePosition || wasNearBottom, preserveTop: previousTop });
    const savedRequestIds = new Set(savedMessages.map((message) => message.client_request_id).filter(Boolean));
    for (const pending of pendingForConversation(id).values()) {
      if (!savedRequestIds.has(pending.requestId)) {
        optimisticMessage(id, pending);
        if (!pending.error) persistPendingMessage(id, pending);
      }
    }
    const activeMessage = (data.messages || []).find((message) => message.associated_run_id && ["awaiting_approval", "queued", "dispatching", "running", "working", "cancelling"].includes(message.status));
    if (activeMessage) attachRunStream(activeMessage.associated_run_id, activeMessage.content);
    $("load-older-messages").classList.toggle("hidden", !messageCursor);
    $("message").disabled = false; $("composer").querySelector("button").disabled = false;
    $("message").value = drafts.get(id) ?? readSession(draftKey(id)) ?? ""; resizeComposer(); setStatus(""); updateJumpButton(); $("retry-message").classList.add("hidden");
    renderHistory([...conversations.values()].sort((a, b) => b.updated_at.localeCompare(a.updated_at)));
  } catch (error) {
    if (generation !== loadGeneration) return;
    let localCreation = null;
    try { localCreation = JSON.parse(readSession(NEW_DRAFT_KEY) || "null"); } catch { localCreation = null; }
    if (error.status === 404 && localCreation?.id === id && pendingForConversation(id).size > 0) {
      conversationCreationSpecs.set(id, localCreation);
      conversationId = id; isNewConversation = false;
      conversations.set(id, { id, title: localCreation.title || "New conversation", updated_at: new Date().toISOString() });
      $("chat-title").textContent = localCreation.title || "New conversation";
      $("conversation-menu-button").classList.add("hidden");
      messageLane().replaceChildren();
      for (const pending of pendingForConversation(id).values()) {
        optimisticMessage(id, pending);
        if (!pending.error) persistPendingMessage(id, pending);
      }
      $("message").disabled = false; $("composer-action").disabled = false;
      setStatus("Restoring your unsaved conversation…", "loading");
      return;
    }
    $("messages").setAttribute("aria-busy", "false"); messageLane().replaceChildren();
    const notFound = document.createElement("div"); notFound.className = "empty-state";
    const title = document.createElement("h2"); title.textContent = error.status === 404 ? "Conversation not found" : "Could not load conversation";
    const detail = document.createElement("p"); detail.textContent = error.status === 404 ? "It may have been deleted or the link may be incorrect." : friendlyError(error);
    notFound.append(title, detail); messageLane().append(notFound); setStatus(friendlyError(error), "error");
    if (error.status === 404) { conversations.delete(id); $("conversation-menu-button").classList.add("hidden"); renderHistory([...conversations.values()]); }
    else $("retry-conversation").classList.remove("hidden");
    $("message").disabled = true; $("composer").querySelector("button").disabled = true;
  }
}
async function loadOlderMessages() {
  if (!conversationId || !messageCursor) return;
  const button = $("load-older-messages"); button.disabled = true; button.textContent = "Loading…";
  try {
    const data = await request(`/app/api/conversations/${encodeURIComponent(conversationId)}/messages?before=${encodeURIComponent(messageCursor)}`);
    messageCursor = data.next_cursor || null;
    const older = data.messages || [];
    const root = messageLane(); const scroller = $("messages"); const height = scroller.scrollHeight; const top = scroller.scrollTop;
    const current = [...root.querySelectorAll("article.message")];
    const fragment = document.createDocumentFragment();
    renderMessages(fragment, older);
    const firstMessage = current[0];
    if (firstMessage) {
      const currentDate = firstMessage.previousElementSibling?.classList.contains("message-date") ? firstMessage.previousElementSibling : null;
      const priorDates = [...fragment.querySelectorAll(".message-date")];
      const repeatedDate = currentDate && priorDates.at(-1)?.textContent === currentDate.textContent;
      if (repeatedDate) currentDate.remove();
      root.insertBefore(fragment, repeatedDate ? firstMessage : currentDate || firstMessage);
    } else root.append(fragment);
    scroller.scrollTop = scroller.scrollHeight - height + top;
    $("load-older-messages").classList.toggle("hidden", !messageCursor);
  } catch (error) { setStatus(friendlyError(error), "error"); }
  finally { button.disabled = false; button.textContent = "Load earlier messages"; }
}
function resizeComposer() {
  const field = $("message"); field.style.height = "auto"; field.style.height = `${Math.min(field.scrollHeight, 192)}px`; field.style.overflowY = field.scrollHeight > 192 ? "auto" : "hidden";
}
function beginRename(item) {
  if (!item) return;
  editingId = item.id; editingTitle = item.title; editingExpectedAt = item.updated_at; editingError = ""; savingRename = false;
  if (matchMedia("(max-width: 760px)").matches) { $("sidebar-content").classList.add("sidebar-expanded"); $("sidebar-toggle").setAttribute("aria-expanded", "true"); }
  renderHistory([...conversations.values()].sort((a, b) => b.updated_at.localeCompare(a.updated_at)));
  requestAnimationFrame(() => { const input = $("history").querySelector(`[data-id="${CSS.escape(item.id)}"] input`); input?.focus(); input?.select(); });
}
function cancelRename() {
  editingId = ""; editingTitle = ""; editingExpectedAt = ""; editingError = ""; savingRename = false;
  renderHistory([...conversations.values()].sort((a, b) => b.updated_at.localeCompare(a.updated_at)));
}
async function saveRename(id) {
  if (id !== editingId || savingRename) return;
  const title = editingTitle.trim();
  if (!title || title.length > 200) { editingError = "Enter a title between 1 and 200 characters."; renderHistory([...conversations.values()]); return; }
  savingRename = true; editingError = ""; renderHistory([...conversations.values()]);
  try {
    const result = await request(`/app/api/conversations/${encodeURIComponent(id)}`, csrfOptions("PATCH", { title, expected_updated_at: editingExpectedAt }));
    conversations.set(id, result.conversation);
    if (conversationId === id) $("chat-title").textContent = result.conversation.title;
    editingId = ""; editingTitle = ""; editingExpectedAt = ""; editingError = ""; notify("Conversation renamed.");
  } catch (error) {
    savingRename = false;
    if (error.status === 409) {
      conversationCursor = null; await loadHistory();
      const latest = conversations.get(id);
      if (latest) editingExpectedAt = latest.updated_at;
      editingError = "This title changed elsewhere. Review your text, then press Save again to apply it.";
    } else editingError = friendlyError(error);
  } finally {
    savingRename = false;
    renderHistory([...conversations.values()].sort((a, b) => b.updated_at.localeCompare(a.updated_at)));
    requestAnimationFrame(() => { const input = $("history").querySelector(`[data-id="${CSS.escape(id)}"] input`); input?.focus(); input?.setSelectionRange(input.value.length, input.value.length); });
  }
}
function showDelete(item) {
  if (!item) return;
  deleteTarget = item.id; $("delete-title").textContent = `Delete “${item.title}”?`; $("delete-error").textContent = ""; $("confirm-delete").disabled = false; $("confirm-dialog").showModal();
}
async function copyLink(id) {
  try { await navigator.clipboard.writeText(conversationLink(id)); setStatus("Conversation link copied.", "success"); notify("Conversation link copied."); }
  catch { setStatus("Could not copy the link. You can copy it from the address bar.", "error"); }
}
function closeConversationMenu(restoreFocus = false) {
  const menu = $("conversation-menu"); const button = $("conversation-menu-button");
  menu.classList.add("hidden"); button.setAttribute("aria-expanded", "false");
  if (restoreFocus) button.focus();
}
function openConversationMenu() {
  const menu = $("conversation-menu"); const button = $("conversation-menu-button");
  menu.classList.remove("hidden"); button.setAttribute("aria-expanded", "true");
  positionMenuNearTrigger(menu, button);
}
function closeMobileSidebar() {
  if (matchMedia("(max-width: 760px)").matches) { $("sidebar-content").classList.remove("sidebar-expanded"); $("sidebar-toggle").setAttribute("aria-expanded", "false"); }
}
async function status() {
  const data = await request("/app/api/status");
  const connected = data.database === "connected";
  $("storage-gate").classList.toggle("hidden", connected);
  $("chat").classList.toggle("hidden", !connected);
  const agentEnabled = connected && data.agent_execution === "enabled";
  automaticExecutionEnabled = agentEnabled;
  const autonomousEnabled = data.execution_policy === "vm-autonomous-v1";
  $("autonomous-policy-label").textContent = autonomousEnabled ? "VM automatic execution · on" : "VM automatic execution";
  $("disable-autonomous-policy").classList.toggle("hidden", !autonomousEnabled);
  const policyCopy = autonomousEnabled
    ? "New requests queue automatically on the protected Ubuntu VM. You can revoke this in Account options."
    : "Requests wait for your one-run approval in this chat. Automatic execution is off.";
  const welcomeNotice = document.querySelector(".welcome > span");
  if (welcomeNotice) welcomeNotice.textContent = policyCopy;
  const disclaimer = document.querySelector(".disclaimer");
  if (disclaimer) disclaimer.textContent = autonomousEnabled
    ? "This VM profile includes native OpenCode tools and shell commands, public outbound network access, and guest-local OpenCode authentication. It is not a hard sandbox against external side effects. Do not submit publishing, deployment, or other external-action requests through standing authorization."
    : "Requests wait for your approval in this chat. VM automatic execution remains disabled until you explicitly enable it in Account options.";
  $("message").placeholder = agentEnabled ? "Message Toothless…" : "Message Toothless… A one-run approval is required.";
  updateComposerAction();
  if (connected) await loadHistory();
}

$("login-form").addEventListener("submit", async (event) => {
  event.preventDefault(); $("login-error").textContent = "";
  try {
    const response = await fetch(`${BASE}/app/authorize`, { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ code: $("code").value }) });
    if (!response.ok) throw new Error("That one-use code is invalid or expired.");
    $("login").classList.add("hidden"); $("console").classList.remove("hidden"); await status();
  } catch (error) { $("login-error").textContent = error.message; }
});
$("password-login-form").addEventListener("submit", async (event) => {
  event.preventDefault(); $("password-login-error").textContent = "";
  try {
    const response = await fetch(`${BASE}/app/api/auth/login`, { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ username: $("username").value, password: $("password").value }) });
    $("password").value = ""; if (!response.ok) throw new Error("Username or password is incorrect.");
    $("login").classList.add("hidden"); $("console").classList.remove("hidden"); await status();
  } catch (error) { $("password-login-error").textContent = error.message; }
});
$("connect").addEventListener("click", async () => {
  const input = $("dsn"); const dsn = input.value; input.value = ""; $("connect-message").textContent = "Verifying TLS and database schema…";
  try { const result = await request("/app/api/connect", csrfOptions("POST", { dsn })); $("connect-message").textContent = `Connected. Runtime credential stored in ${result.secret_storage}.`; await status(); }
  catch (error) { $("connect-message").textContent = error.message; }
});
$("migrate-keychain").addEventListener("click", async () => {
  $("connect-message").textContent = "Checking for an existing legacy Keychain connection…";
  try { const result = await request("/app/api/migrate-keychain", csrfOptions("POST", {})); $("connect-message").textContent = `Connection migrated to ${result.secret_storage}. The legacy Keychain item was left unchanged.`; await status(); }
  catch (error) { $("connect-message").textContent = error.message; }
});
$("new-chat").addEventListener("click", () => startNewConversation());
$("composer").addEventListener("submit", async (event) => {
  event.preventDefault(); if (!conversationId && !isNewConversation) return;
  const text = $("message").value.trim(); if (!text) return;
  let id = conversationId; let creation = null;
  if (isNewConversation) {
    try { creation = JSON.parse(readSession(NEW_DRAFT_KEY) || "{}"); } catch { creation = {}; }
    creation.id ||= crypto.randomUUID(); creation.projectId = selectedProjectId || creation.projectId || null;
    creation.title ||= selectedProjectName ? `${selectedProjectName} conversation` : "New conversation";
    id = creation.id; conversationId = id; isNewConversation = false;
    conversationCreationSpecs.set(id, creation);
    history.replaceState({ conversationId: id }, "", appPath(id));
    $("chat-title").textContent = creation.title; $("conversation-menu-button").classList.remove("hidden");
    conversations.set(id, { id, title: creation.title, updated_at: new Date().toISOString() });
    writeSession(NEW_DRAFT_KEY, JSON.stringify({ ...creation, content: "" }));
    updateHistoryEntry(conversations.get(id));
  }
  if (creation) {
    const title = fallbackConversationTitle(text);
    const conversation = conversations.get(id) || { id, updated_at: new Date().toISOString() };
    conversation.title = title; conversations.set(id, conversation); $("chat-title").textContent = title;
    updateHistoryEntry(conversation);
  }
  creation ||= conversationCreationSpecs.get(id) || null;
  const pending = { requestId: crypto.randomUUID(), content: text, creation };
  pendingForConversation(id).set(pending.requestId, pending); savePending(id);
  drafts.delete(id); writeSession(draftKey(id), null);
  $("message").value = ""; resizeComposer(); updateComposerAction();
  optimisticMessage(id, pending);
  setStatus(automaticExecutionEnabled ? "Sending request…" : "Saving request for owner approval…", "loading");
  persistPendingMessage(id, pending);
});
$("message").addEventListener("input", () => {
  if (conversationId) { drafts.set(conversationId, $("message").value); writeSession(draftKey(conversationId), $("message").value); }
  else if (isNewConversation) { let state = {}; try { state = JSON.parse(readSession(NEW_DRAFT_KEY) || "{}"); } catch { state = {}; } state.content = $("message").value; writeSession(NEW_DRAFT_KEY, JSON.stringify(state)); }
  resizeComposer();
});
$("message").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing && !event.altKey && !event.ctrlKey && !event.metaKey) { event.preventDefault(); $("composer").requestSubmit(); }
});
$("retry-message").addEventListener("click", () => $("composer").requestSubmit());
$("approve-run").addEventListener("click", () => void decideRunApproval("approve"));
$("reject-run").addEventListener("click", () => void decideRunApproval("reject"));
$("composer-action").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  if (button.dataset.action !== "stop" || !activeRunId) return;
  const runId = activeRunId;
  const previousState = activeRunState;
  setRunState("cancelling", "Cancellation requested; waiting for the worker to confirm termination…", true);
  try {
    const result = await request(`/app/api/runs/${encodeURIComponent(runId)}/cancel`, csrfOptions("POST", {}));
    const state = result.run?.state;
    if (state === "cancelled") { setStatus("Queued run cancelled before dispatch.", "success"); closeRunStream(); }
    else if (state === "cancelling") { setStatus("Cancellation requested; waiting for the worker to confirm termination…", "loading"); setRunState("cancelling", "Waiting for the worker to confirm termination.", false); }
    else setStatus("Run state is uncertain; no retry was started.", "error");
  } catch (error) { setStatus(friendlyError(error), "error"); setRunState(previousState || "running", "Cancellation could not be confirmed. The run remains active.", true); }
});
$("retry-history").addEventListener("click", () => { conversationCursor = null; void loadHistory(); });
$("retry-conversation").addEventListener("click", () => { if (conversationId) void openConversation(conversationId, { push: false }); });
$("new-chat").addEventListener("contextmenu", (event) => event.preventDefault());
$("more-conversations").addEventListener("click", async () => { const button = $("more-conversations"); button.disabled = true; try { await loadHistory({ append: true }); } finally { button.disabled = false; } });
$("load-older-messages").addEventListener("click", () => { void loadOlderMessages(); });
$("messages").addEventListener("scroll", updateJumpButton, { passive: true });
$("jump-latest").addEventListener("click", () => $("messages").scrollTo({ top: $("messages").scrollHeight, behavior: "smooth" }));
$("sidebar-toggle").addEventListener("click", () => { const expanded = $("sidebar-content").classList.toggle("sidebar-expanded"); $("sidebar-toggle").setAttribute("aria-expanded", String(expanded)); });
$("rename-conversation").addEventListener("click", () => { closeConversationMenu(); beginRename(conversations.get(conversationId)); });
$("copy-conversation-link").addEventListener("click", () => { closeConversationMenu(); if (conversationId) void copyLink(conversationId); });
$("delete-conversation").addEventListener("click", () => { closeConversationMenu(); showDelete(conversations.get(conversationId)); });
$("conversation-menu-button").setAttribute("aria-controls", "conversation-menu");
$("conversation-menu-button").addEventListener("click", () => {
  if ($("conversation-menu").classList.contains("hidden")) openConversationMenu();
  else closeConversationMenu();
});
document.addEventListener("pointerdown", (event) => {
  if (!$("conversation-menu").classList.contains("hidden")
      && !$("conversation-menu").contains(event.target)
      && !$("conversation-menu-button").contains(event.target)) closeConversationMenu();
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && !$("conversation-menu").classList.contains("hidden")) closeConversationMenu(true);
});
window.addEventListener("scroll", () => closeConversationMenu(), true);
window.addEventListener("resize", () => closeConversationMenu());
$("cancel-delete").addEventListener("click", () => $("confirm-dialog").close());
$("confirm-delete").addEventListener("click", async () => {
  const id = deleteTarget; const button = $("confirm-delete"); button.disabled = true; $("delete-error").textContent = "Deleting…";
  try {
    await request(`/app/api/conversations/${encodeURIComponent(id)}`, csrfOptions("DELETE", {}));
    conversations.delete(id); drafts.delete(id); pendingSends.delete(id); writeSession(draftKey(id), null); writeSession(pendingKey(id), null); $("confirm-dialog").close();
    if (conversationId === id) { conversationId = ""; history.replaceState({}, "", appPath()); }
    conversationCursor = null; await loadHistory();
    const next = [...conversations.values()].sort((a, b) => b.updated_at.localeCompare(a.updated_at))[0];
    if (next) await openConversation(next.id, { push: false }); else welcome();
    setStatus("Conversation deleted. Project data and external files were not changed.", "success"); notify("Conversation deleted.");
  } catch (error) { $("delete-error").textContent = friendlyError(error); button.disabled = false; }
});
window.addEventListener("popstate", () => {
  const match = location.pathname.match(/\/app\/chat\/([0-9a-f-]{36})$/i);
  if (match) void openConversation(match[1], { push: false });
  else if (history.state?.newConversation) { loadGeneration += 1; welcome({ draft: true }); }
  else if (history.state?.returnConversationId) void openConversation(history.state.returnConversationId, { push: false });
  else { loadGeneration += 1; conversationId = ""; welcome(); void loadHistory(); }
});
$("logout").addEventListener("click", async () => { closeAccountMenu(); try { await request("/app/api/auth/logout", csrfOptions("POST", {})); } finally { location.reload(); } });
function closeAccountMenu(restoreFocus = false) {
  const menu = $("account-menu"); const button = $("account-avatar");
  menu.classList.add("hidden"); button.setAttribute("aria-expanded", "false");
  if (restoreFocus) button.focus();
}
$("account-avatar").addEventListener("click", () => {
  const menu = $("account-menu"); const button = $("account-avatar"); const opening = menu.classList.contains("hidden");
  menu.classList.toggle("hidden", !opening); button.setAttribute("aria-expanded", String(opening));
  if (opening) menu.querySelector("button")?.focus();
});
document.addEventListener("pointerdown", (event) => {
  if (!$("account-menu").classList.contains("hidden") && !$("account-menu").contains(event.target) && !$("account-avatar").contains(event.target)) closeAccountMenu();
});
document.addEventListener("keydown", (event) => { if (event.key === "Escape" && !$("account-menu").classList.contains("hidden")) closeAccountMenu(true); });
$("security-button").addEventListener("click", () => { closeAccountMenu(); $("security-dialog").showModal(); });
$("autonomous-policy-button").addEventListener("click", () => {
  closeAccountMenu();
  $("autonomous-policy-status").textContent = "Checking protected VM workspace readiness…";
  $("autonomous-policy-dialog").showModal();
  void status().then((data) => {
    const enabled = data.execution_policy === "vm-autonomous-v1";
    $("autonomous-policy-status").textContent = enabled
      ? "VM automatic authorization is active. New requests use the Ubuntu workspace profile without a per-run approval."
      : "Authorization is off. Enabling starts automatic tasks on Ubuntu using native tools and shell, public outbound network access, and guest-local OpenCode authentication. These capabilities are not an enforceable no-external-effects sandbox.";
    $("confirm-autonomous-policy").disabled = enabled;
  }).catch((error) => { $("autonomous-policy-status").textContent = friendlyError(error); });
});
$("close-autonomous-policy").addEventListener("click", () => $("autonomous-policy-dialog").close());
async function setAutonomousPolicy(enabled) {
  const buttons = [$("confirm-autonomous-policy"), $("disable-autonomous-policy")];
  buttons.forEach((button) => { button.disabled = true; });
  $("autonomous-policy-status").textContent = enabled ? "Verifying protected VM readiness…" : "Revoking automatic dispatch…";
  try {
    const result = await request("/app/api/autonomous-policy", csrfOptions("POST", { enabled }));
    $("autonomous-policy-status").textContent = result.execution_policy === "vm-autonomous-v1"
      ? "VM queue authorization is active."
      : "Authorization revoked. New automatic runs will not dispatch.";
    await status();
    notify(result.execution_policy === "vm-autonomous-v1" ? "VM automatic execution enabled." : "Automatic execution authorization revoked.");
  } catch (error) {
    $("autonomous-policy-status").textContent = friendlyError(error);
  } finally {
    buttons.forEach((button) => { button.disabled = false; });
    const enabled = $("autonomous-policy-label").textContent.endsWith("· on");
    $("disable-autonomous-policy").classList.toggle("hidden", !enabled);
    $("confirm-autonomous-policy").disabled = enabled;
  }
}
$("confirm-autonomous-policy").addEventListener("click", () => void setAutonomousPolicy(true));
$("disable-autonomous-policy").addEventListener("click", () => void setAutonomousPolicy(false));
$("close-security").addEventListener("click", () => $("security-dialog").close());
$("logout-all").addEventListener("click", async () => { closeAccountMenu(); if (!window.confirm("Log out Toothless on every device?")) return; try { await request("/app/api/auth/logout-all", csrfOptions("POST", {})); } finally { location.reload(); } });
$("password-form").addEventListener("submit", async (event) => { event.preventDefault(); $("security-message").textContent = ""; const current = $("current-password").value; const replacement = $("new-password").value; try { await request("/app/api/auth/password", csrfOptions("POST", { current_password: current, new_password: replacement })); $("password-form").reset(); $("security-message").textContent = "Password changed. Other sessions were revoked."; } catch (error) { $("security-message").textContent = error.message; } });
$("projects-button").addEventListener("click", async () => {
  const list = $("projects-list"); const button = $("projects-button"); button.disabled = true; button.textContent = "Loading projects…";
  list.replaceChildren(); list.classList.remove("hidden"); list.setAttribute("aria-busy", "true");
  for (let index = 0; index < 3; index += 1) { const skeleton = document.createElement("div"); skeleton.className = "history-skeleton project-skeleton"; list.append(skeleton); }
  try {
    const { projects } = await request("/app/api/projects"); list.replaceChildren();
    projects.forEach((project) => { const projectButton = document.createElement("button"); projectButton.textContent = project.name; projectButton.addEventListener("click", () => { selectedProjectId = project.id; selectedProjectName = project.name; $("chat-title").textContent = `${project.name} · New conversation`; closeMobileSidebar(); }); list.append(projectButton); });
    if (!projects.length) { const empty = document.createElement("p"); empty.className = "history-empty"; empty.textContent = "No projects yet."; list.append(empty); }
    $("new-project").classList.remove("hidden");
  } catch (error) { list.replaceChildren(); setHistoryStatus(friendlyError(error), "error"); }
  finally { list.removeAttribute("aria-busy"); button.disabled = false; button.textContent = "Projects"; }
});
$("new-project").addEventListener("click", async () => { const name = window.prompt("Project name"); if (!name?.trim()) return; try { const result = await request("/app/api/projects", csrfOptions("POST", { name: name.trim(), description: "" })); selectedProjectId = result.id || ""; selectedProjectName = name.trim(); $("projects-list").classList.add("hidden"); $("new-project").classList.add("hidden"); } catch (error) { setHistoryStatus(error.message, "error"); } });

(async () => {
  let authenticated = false;
  try {
    const response = await fetch(`${BASE}/app/api/auth/session`, { credentials: "same-origin", cache: "no-store" });
    if (response.ok) {
      const data = await response.json(); $("setup-link").classList.toggle("hidden", data.administrator_configured);
      if (!data.administrator_configured && data.storage === "connected") $("setup-link").classList.remove("hidden");
      if (data.authenticated) {
        $("session-check").classList.add("hidden");
        $("login").classList.add("hidden"); $("console").classList.remove("hidden"); topbarContext?.classList.remove("hidden"); await status();
        const match = location.pathname.match(/\/app\/chat\/([0-9a-f-]{36})$/i);
        if (match) await openConversation(match[1], { push: false });
        else if (history.state?.newConversation) welcome({ draft: true });
        else if (history.state?.returnConversationId) await openConversation(history.state.returnConversationId, { push: false });
        else if (!conversationId && !conversations.size) startNewConversation();
        authenticated = true;
      }
    }
  } catch { /* A missing database leaves the explicit owner login and storage setup available. */ }
  if (!authenticated) {
    $("session-check").classList.add("hidden");
    $("console").classList.add("hidden"); topbarContext?.classList.add("hidden");
    $("login").classList.remove("hidden");
  }
})();
