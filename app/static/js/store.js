/* СериалХаб — общее состояние клиента и синхронизация с сервером */

import { api, esc } from "./core.js?v=1.4.4";

export const state = {
  status: null,
  subscriptions: null, // { items: [], qbit: {...} }
  stats: null,
  settings: null,
  route: "overview",
};

const listeners = new Map();

export function on(event, handler) {
  if (!listeners.has(event)) listeners.set(event, new Set());
  listeners.get(event).add(handler);
  return () => listeners.get(event)?.delete(handler);
}

export function emit(event, payload) {
  const set = listeners.get(event);
  if (!set) return;
  for (const handler of Array.from(set)) {
    try {
      handler(payload);
    } catch (err) {
      console.error(`Listener for "${event}" failed`, err);
    }
  }
}

export function updateChrome() {
  const status = state.status;
  const orb = document.getElementById("qbit-orb");
  const sideText = document.getElementById("sidebar-qbit-text");
  const pill = document.getElementById("topbar-qbit");
  const pillText = document.getElementById("topbar-qbit-text");
  const version = document.getElementById("sidebar-version");

  if (version && status?.version) version.textContent = `v${status.version}`;

  if (status && orb && sideText && pill && pillText) {
    const qbit = status.qbittorrent || {};
    const cls = qbit.ok ? "is-ok" : qbit.configured === false ? "" : "is-err";
    const target = orb.closest(".sidebar-status");
    target.classList.remove("is-ok", "is-err", "is-warn");
    if (cls) target.classList.add(cls);
    pill.classList.remove("is-ok", "is-err", "is-warn");
    if (cls) pill.classList.add(cls);
    if (qbit.ok) {
      sideText.textContent = qbit.version ? `Версия ${qbit.version}` : "Подключён";
      pillText.textContent = qbit.version ? `qBittorrent ${qbit.version}` : "qBittorrent на связи";
      target.title = "qBittorrent на связи. Открыть настройки";
      pill.title = "qBittorrent на связи";
    } else {
      sideText.textContent = "Нет подключения";
      pillText.textContent = "qBittorrent недоступен";
      target.title = qbit.error || "qBittorrent недоступен";
      pill.title = qbit.error || "qBittorrent недоступен";
    }
  }

  const badge = document.getElementById("nav-subs-count");
  if (badge) {
    const count = state.subscriptions?.items?.length ?? state.stats?.subscriptions_total ?? 0;
    badge.textContent = String(count);
    badge.hidden = count === 0;
  }
}

export async function refreshStatus() {
  try {
    state.status = await api("/status");
  } catch (err) {
    // Keep the previous status if the server is briefly unavailable.
    if (!state.status) {
      state.status = { qbittorrent: { ok: false, error: err.message || "Сервер недоступен" } };
    }
  }
  updateChrome();
  emit("status", state.status);
  return state.status;
}

export async function refreshSubscriptions({ silent = true } = {}) {
  try {
    const data = await api("/subscriptions");
    state.subscriptions = data;
    updateChrome();
    emit("subscriptions", data);
    return data;
  } catch (err) {
    if (!silent) throw err;
    console.warn("Не удалось обновить подписки:", err.message);
    return state.subscriptions;
  }
}

export async function refreshStats({ silent = true } = {}) {
  try {
    const data = await api("/stats");
    state.stats = data;
    updateChrome();
    emit("stats", data);
    return data;
  } catch (err) {
    if (!silent) throw err;
    console.warn("Не удалось обновить статистику:", err.message);
    return state.stats;
  }
}

export async function refreshSettings() {
  const data = await api("/settings");
  state.settings = data.values;
  emit("settings", data.values);
  return data.values;
}

export async function runCheckAll(button) {
  const { setLoading, toast } = await import("./core.js");
  setLoading(button, true, "Проверяем…");
  try {
    const result = await api("/subscriptions/check-all", { method: "POST" });
    const grabbed = (result.results || []).reduce((sum, r) => sum + (r.grabbed?.length || 0), 0);
    const failed = (result.results || []).filter((r) => r.status === "error").length;
    if (!result.checked) {
      toast("Нет активных подписок для проверки", "info");
    } else if (grabbed > 0) {
      toast(`Проверено подписок: ${result.checked}. Новых раздач добавлено: ${grabbed}`, "success");
    } else if (failed > 0) {
      toast(`Проверено подписок: ${result.checked}, с ошибками: ${failed}. Подробности — в журнале.`, "error", 6000);
    } else {
      toast(`Проверено подписок: ${result.checked}. Новых серий нет.`, "info");
    }
    await Promise.all([refreshSubscriptions(), refreshStats(), refreshStatus()]);
    emit("refresh");
    return result;
  } catch (err) {
    toast(err.message || "Не удалось проверить подписки", "error", 6000);
    return null;
  } finally {
    setLoading(button, false);
  }
}

/** Small helper to keep the qBittorrent pill in sync right after settings changes. */
export function describeQbit(status) {
  const qbit = status?.qbittorrent;
  if (!qbit) return "qBittorrent";
  if (qbit.ok) return esc(qbit.version ? `qBittorrent ${qbit.version}` : "qBittorrent на связи");
  return "qBittorrent недоступен";
}
