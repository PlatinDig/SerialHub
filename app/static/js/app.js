/* СериалХаб — точка входа: роутер, опрос состояния, каркас */

import { api, esc, hydrateIcons, icon, hasOpenModal, toast } from "./core.js?v=1.6.3";
import {
  emit,
  refreshSettings,
  refreshStats,
  refreshStatus,
  refreshSubscriptions,
  runCheckAll,
  state,
  updateChrome,
} from "./store.js?v=1.6.3";
import { registerOverview } from "./overview.js?v=1.6.3";
import { registerCatalogViews } from "./catalog.js?v=1.6.3";
import { registerSubscriptions } from "./subscriptions.js?v=1.6.3";
import { registerJournal } from "./journal.js?v=1.6.3";
import { registerSettings } from "./settings.js?v=1.6.3";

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
        <p>${esc(String(err.message || err))}</p>
        <button class="btn btn-primary" type="button" data-action="reload-app">${icon("refresh")} Перезагрузить</button>
      </div>`;
  }
}

/* ---------- login (optional SERIALHUB_PASSWORD) ---------- */

let loginShown = false;

function showLogin(message = "") {
  if (loginShown) return;
  loginShown = true;
  activeRoute = null;
  if (typeof activeCleanup === "function") {
    try { activeCleanup(); } catch (err) { console.warn(err); }
    activeCleanup = null;
  }
  document.body.classList.remove("sidebar-open");
  document.getElementById("topbar-title").textContent = "Вход";
  document.title = "Вход — СериалХаб";
  const root = viewEl();
  root.innerHTML = `
    <div class="empty" style="max-width:440px;margin:8vh auto">
      <div class="empty-icon">${icon("shield")}</div>
      <h3>Вход в СериалХаб</h3>
      <p>Введите пароль доступа. Он задаётся переменной окружения <code>SERIALHUB_PASSWORD</code>.</p>
      <form data-login-form style="display:flex;flex-direction:column;gap:12px;width:100%;max-width:320px;margin:16px auto 0" novalidate>
        <input class="input" type="password" name="password" autocomplete="current-password" placeholder="Пароль" aria-label="Пароль" autofocus>
        <div class="field-error" data-login-error hidden></div>
        <button class="btn btn-primary" type="submit">${icon("shield")} Войти</button>
      </form>
    </div>`;
  const form = root.querySelector("[data-login-form]");
  const errorBox = root.querySelector("[data-login-error]");
  if (message) {
    errorBox.textContent = message;
    errorBox.hidden = false;
  }
  const input = form.querySelector('input[name="password"]');
  try { input.focus({ preventScroll: true }); } catch { /* ignore */ }
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    errorBox.hidden = true;
    const password = String(input.value || "");
    if (!password) {
      errorBox.textContent = "Введите пароль";
      errorBox.hidden = false;
      input.focus();
      return;
    }
    const submit = form.querySelector('button[type="submit"]');
    submit.disabled = true;
    try {
      await api("/auth/login", { method: "POST", body: { password } });
      window.location.reload();
    } catch (err) {
      submit.disabled = false;
      errorBox.textContent = err.message || "Не удалось войти";
      errorBox.hidden = false;
      input.select();
    }
  });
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

  document.addEventListener("click", (event) => {
    const target = event.target instanceof Element ? event.target.closest('[data-action="reload-app"]') : null;
    if (target) window.location.reload();
  });
}

/* ---------- polling ---------- */

function setupPolling() {
  let busy = false;
  const tick = async () => {
    if (busy || loginShown || document.visibilityState !== "visible" || hasOpenModal()) return;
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

  try {
    const auth = await api("/auth/status");
    if (auth?.enabled && !auth.authenticated) {
      showLogin();
      return;
    }
  } catch (err) {
    if (err && err.name === "AbortError") return;
    // The server may be starting up; the regular views will show the connection error.
  }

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

window.addEventListener("serialhub-unauthorized", () => {
  showLogin("Сессия истекла. Войдите снова.");
});

/* Images first retry the direct host URL (when the same-origin cache proxy errors),
 * then fall back to the poster placeholder; CSP forbids inline onerror handlers. */
window.addEventListener(
  "error",
  (event) => {
    const target = event.target;
    if (!target || target.tagName !== "IMG") return;
    const fallback = target.dataset?.fallback;
    if (fallback && target.dataset.fallbackApplied !== "1") {
      target.dataset.fallbackApplied = "1";
      target.src = fallback;
      return;
    }
    target.remove();
  },
  true,
);

boot();
