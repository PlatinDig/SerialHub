/* СериалХаб — точка входа: роутер, опрос состояния, каркас */

import { hydrateIcons, icon, hasOpenModal, toast } from "./core.js";
import {
  emit,
  refreshSettings,
  refreshStats,
  refreshStatus,
  refreshSubscriptions,
  runCheckAll,
  state,
  updateChrome,
} from "./store.js";
import { registerOverview } from "./overview.js";
import { registerCatalogViews } from "./catalog.js";
import { registerSubscriptions } from "./subscriptions.js";
import { registerJournal } from "./journal.js";
import { registerSettings } from "./settings.js";

const routes = new Map();

function register(name, config) {
  routes.set(name, config);
}

registerOverview(register);
registerCatalogViews(register);
registerSubscriptions(register);
registerJournal(register);
registerSettings(register);

/* ---------- hash router ---------- */

function parseHash() {
  const raw = window.location.hash.replace(/^#\/?/, "");
  const [pathPart, queryPart = ""] = raw.split("?");
  const view = pathPart.split("/")[0] || "overview";
  const params = {};
  for (const [key, value] of new URLSearchParams(queryPart)) params[key] = value;
  return { view: routes.has(view) ? view : "overview", params, raw };
}

let activeCleanup = null;
let activeRoute = null;
let renderToken = 0;
const viewEl = () => document.getElementById("view");

function setActiveNav(nav) {
  document.querySelectorAll(".nav-item").forEach((item) => {
    const active = item.dataset.nav === nav;
    item.classList.toggle("active", active);
    if (active) item.setAttribute("aria-current", "page");
    else item.removeAttribute("aria-current");
  });
}

async function renderRoute() {
  const { view, params, raw } = parseHash();
  if (raw === activeRoute) return;
  activeRoute = raw;
  const token = ++renderToken;

  if (typeof activeCleanup === "function") {
    try { activeCleanup(); } catch (err) { console.warn(err); }
  }
  activeCleanup = null;

  const config = routes.get(view);
  state.route = view;
  setActiveNav(config.nav || view);
  const title = config.title || "СериалХаб";
  document.getElementById("topbar-title").textContent = title;
  document.title = `${title} — СериалХаб`;
  document.body.classList.remove("sidebar-open");

  const root = viewEl();
  root.classList.remove("page-enter");
  root.innerHTML = `<div class="page-loading"><div class="spinner"></div><span>Загружаем…</span></div>`;
  void root.offsetWidth;
  root.classList.add("page-enter");

  try {
    const cleanup = await config.render(root, params);
    if (token !== renderToken) {
      if (typeof cleanup === "function") cleanup();
      return;
    }
    activeCleanup = typeof cleanup === "function" ? cleanup : null;
  } catch (err) {
    if (token !== renderToken) return;
    console.error(err);
    root.innerHTML = `
      <div class="empty">
        <div class="empty-icon">${icon("alert-triangle")}</div>
        <h3>Не удалось открыть раздел</h3>
        <p>${String(err.message || err)}</p>
        <button class="btn btn-primary" type="button" onclick="location.reload()">${icon("refresh")} Перезагрузить</button>
      </div>`;
  }
}

/* ---------- sidebar ---------- */

function setupChrome() {
  hydrateIcons();
  document.querySelector('[data-action="toggle-sidebar"]')?.addEventListener("click", () => {
    document.body.classList.toggle("sidebar-open");
  });
  document.getElementById("sidebar-backdrop")?.addEventListener("click", () => {
    document.body.classList.remove("sidebar-open");
  });
  document.querySelectorAll(".nav-item").forEach((link) => {
    link.addEventListener("click", () => document.body.classList.remove("sidebar-open"));
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") document.body.classList.remove("sidebar-open");
  });

  const checkAll = document.getElementById("topbar-check-all");
  checkAll?.addEventListener("click", async () => {
    await runCheckAll(checkAll);
  });
}

/* ---------- polling ---------- */

function setupPolling() {
  let busy = false;
  const tick = async () => {
    if (busy || document.visibilityState !== "visible" || hasOpenModal()) return;
    busy = true;
    try {
      const jobs = [refreshStatus(), refreshSubscriptions()];
      if (state.route === "overview" || state.route === "subscriptions") jobs.push(refreshStats());
      await Promise.allSettled(jobs);
      if (state.route === "overview") emit("poll");
    } catch (err) {
      console.warn("poll failed", err);
    } finally {
      busy = false;
    }
  };
  setInterval(tick, 6000);
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") tick();
  });
}

/* ---------- boot ---------- */

async function boot() {
  setupChrome();
  window.addEventListener("hashchange", renderRoute);

  if (!window.location.hash) {
    window.history.replaceState(null, "", "#/overview");
  }

  // Preload shared state; failures are non-fatal for the initial route.
  const preload = Promise.allSettled([refreshStatus(), refreshSubscriptions(), refreshStats()]);
  renderRoute();
  preload.then(() => {
    updateChrome();
    // If the overview rendered before status arrived, repaint its onboarding block.
    if (state.route === "overview") emit("refresh");
  });

  setupPolling();
}

window.addEventListener("unhandledrejection", (event) => {
  const reason = event.reason;
  if (reason && reason.name === "AbortError") return;
  console.error("Unhandled rejection", reason);
  if (reason && typeof reason.message === "string" && reason.message.includes("Нет соединения")) {
    toast(reason.message, "error");
  }
});

boot();
