/* СериалХаб — ядро интерфейса: API, иконки, форматирование, модалки, тосты */

export const API_BASE = "/api";

const ICON_PATHS = {
  brand: '<path d="M9 5.5v13a1 1 0 0 0 1.5.86l11-6.5a1 1 0 0 0 0-1.72l-11-6.5A1 1 0 0 0 9 5.5Z" fill="currentColor" stroke="none"/>',
  home: '<path d="M3 10.5 12 3l9 7.5"/><path d="M5 9.5V21h14V9.5"/><path d="M9.5 21v-6h5v6"/>',
  compass: '<circle cx="12" cy="12" r="9"/><path d="m15.5 8.5-2 5-5 2 2-5z"/>',
  tv: '<rect x="2.5" y="6" width="19" height="14" rx="3"/><path d="m8 2.5 4 3.5 4-3.5"/><path d="M8 14.5h.01M12 14.5h.01M16 14.5h.01"/>',
  history: '<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/><path d="M12 7.5v5l3 2"/>',
  sliders: '<path d="M4 6h10M18 6h2M4 12h2M10 12h10M4 18h8M16 18h4"/><circle cx="16" cy="6" r="2"/><circle cx="8" cy="12" r="2"/><circle cx="14" cy="18" r="2"/>',
  "chevron-right": '<path d="m9 6 6 6-6 6"/>',
  "chevron-left": '<path d="m15 6-6 6 6 6"/>',
  "chevron-down": '<path d="m6 9 6 6 6-6"/>',
  menu: '<path d="M4 7h16M4 12h16M4 17h16"/>',
  refresh: '<path d="M20 11a8 8 0 0 0-14.9-3M4 4v4h4"/><path d="M4 13a8 8 0 0 0 14.9 3M20 20v-4h-4"/>',
  search: '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/>',
  x: '<path d="M6 6l12 12M18 6 6 18"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  download: '<path d="M12 3v12"/><path d="m7 10 5 5 5-5"/><path d="M4 20h16"/>',
  check: '<path d="m5 12.5 4.5 4.5L19 7.5"/>',
  "alert-triangle": '<path d="M12 3.5 2.8 19.5h18.4z"/><path d="M12 9.5v4.5M12 17h.01"/>',
  "alert-circle": '<circle cx="12" cy="12" r="9"/><path d="M12 7.5V13M12 16.5h.01"/>',
  info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v5.5M12 7.5h.01"/>',
  star: '<path d="m12 3 2.7 5.6 6.1.9-4.4 4.3 1 6.1L12 17l-5.4 2.9 1-6.1L3.2 9.5l6.1-.9z" fill="currentColor" stroke="none"/>',
  calendar: '<rect x="3" y="5" width="18" height="16" rx="3"/><path d="M8 3v4M16 3v4M3 10h18"/>',
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3.2 2"/>',
  users: '<circle cx="9" cy="8" r="3.5"/><path d="M2.5 20a6.5 6.5 0 0 1 13 0"/><path d="M16 5a3.5 3.5 0 0 1 0 7M18.5 14.5a6 6 0 0 1 3 5.5"/>',
  drive: '<rect x="3" y="5" width="18" height="14" rx="3"/><path d="M3 13h18"/><path d="M7 16.5h.01M10.5 16.5h.01"/>',
  film: '<rect x="3" y="4" width="18" height="16" rx="2.5"/><path d="M7 4v16M17 4v16M3 9h4M3 15h4M17 9h4M17 15h4"/>',
  trash: '<path d="M4 7h16M9.5 7V4.5h5V7M6.5 7l.8 13h9.4l.8-13"/><path d="M10 11v5.5M14 11v5.5"/>',
  edit: '<path d="M4 20h4L19.5 8.5l-4-4L4 16z"/><path d="m13.5 6.5 4 4"/>',
  pause: '<rect x="6" y="5" width="4" height="14" rx="1" fill="currentColor" stroke="none"/><rect x="14" y="5" width="4" height="14" rx="1" fill="currentColor" stroke="none"/>',
  play: '<path d="M7 4.5v15l12-7.5z" fill="currentColor" stroke="none"/>',
  bell: '<path d="M6 9a6 6 0 0 1 12 0c0 5 2 6 2 6H4s2-1 2-6"/><path d="M10 19a2 2 0 0 0 4 0"/>',
  "bell-off": '<path d="M6 9a6 6 0 0 1 12 0c0 5 2 6 2 6H4s2-1 2-6"/><path d="M10 19a2 2 0 0 0 4 0"/><path d="M4 4l16 16"/>',
  external: '<path d="M14 4h6v6M20 4l-9 9"/><path d="M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5"/>',
  server: '<rect x="3" y="4" width="18" height="7" rx="2"/><rect x="3" y="13" width="18" height="7" rx="2"/><path d="M7 7.5h.01M7 16.5h.01"/>',
  key: '<circle cx="8" cy="15" r="4"/><path d="m11 12 8-8M16 7l3 3M13.5 9.5l2 2"/>',
  shield: '<path d="M12 3 4.5 6v5.5c0 4.5 3 8 7.5 9.5 4.5-1.5 7.5-5 7.5-9.5V6z"/><path d="m9 12 2 2 4-4"/>',
  sparkles: '<path d="m12 3 1.8 4.7L18.5 9.5l-4.7 1.8L12 16l-1.8-4.7L5.5 9.5l4.7-1.8z"/><path d="M19 15l.8 2.2L22 18l-2.2.8L19 21l-.8-2.2L16 18l2.2-.8z"/>',
  "arrow-right": '<path d="M5 12h14M13 6l6 6-6 6"/>',
  eye: '<path d="M2.5 12S6 5.5 12 5.5 21.5 12 21.5 12 18 18.5 12 18.5 2.5 12 2.5 12z"/><circle cx="12" cy="12" r="3"/>',
  "eye-off": '<path d="M4 4l16 16"/><path d="M9.9 5.8A9.6 9.6 0 0 1 12 5.5c6 0 9.5 6.5 9.5 6.5a17 17 0 0 1-3 3.9M6.3 7.6A16.6 16.6 0 0 0 2.5 12S6 18.5 12 18.5c1.2 0 2.4-.2 3.5-.6"/><path d="M10 10a3 3 0 0 0 4 4"/>',
  copy: '<rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V6a2 2 0 0 1 2-2h9"/>',
  magnet: '<path d="M6 3v8a6 6 0 0 0 12 0V3h-4v8a2 2 0 0 1-4 0V3z"/><path d="M6 7h4M14 7h4"/>',
  list: '<path d="M8 6h13M8 12h13M8 18h13M3.5 6h.01M3.5 12h.01M3.5 18h.01"/>',
  zap: '<path d="M13 2.5 4 14h6.5L10 21.5 20 10h-6.5z"/>',
  "check-circle": '<circle cx="12" cy="12" r="9"/><path d="m8 12.5 2.8 2.8L16 9.5"/>',
  activity: '<path d="M3 12h4l2.5-7 5 14 2.5-7h4"/>',
  wifi: '<path d="M2.5 9a14 14 0 0 1 19 0M5.5 12.5a9.5 9.5 0 0 1 13 0M8.5 16a5 5 0 0 1 7 0"/><circle cx="12" cy="19.2" r="1" fill="currentColor" stroke="none"/>',
  globe: '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18"/>',
  bookmark: '<path d="M6 4h12v17l-6-4-6 4z"/>',
  folder: '<path d="M3 7a2 2 0 0 1 2-2h4.5l2 2.5H19a2 2 0 0 1 2 2V18a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
  database: '<ellipse cx="12" cy="5.5" rx="8" ry="3"/><path d="M4 5.5V12c0 1.7 3.6 3 8 3s8-1.3 8-3V5.5M4 12v6.5c0 1.7 3.6 3 8 3s8-1.3 8-3V12"/>',
  filter: '<path d="M3 5h18l-7 8v6l-4 2v-8z"/>',
};

export function icon(name, className = "") {
  const paths = ICON_PATHS[name] || ICON_PATHS.info;
  return `<svg class="${className}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${paths}</svg>`;
}

export function hydrateIcons(root = document) {
  root.querySelectorAll("[data-icon]").forEach((el) => {
    if (el.dataset.iconDone) return;
    el.innerHTML = icon(el.dataset.icon);
    el.dataset.iconDone = "1";
  });
}

/* ---------- escaping ---------- */

export function esc(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

/* ---------- API ---------- */

export class ApiError extends Error {
  constructor(message, status, data) {
    super(message);
    this.status = status;
    this.data = data;
  }
}

function extractDetail(data, status) {
  if (!data) return `Сервер ответил ошибкой ${status}`;
  if (typeof data.detail === "string") return data.detail;
  if (Array.isArray(data.detail)) {
    const first = data.detail[0];
    if (first && typeof first.msg === "string") {
      const field = Array.isArray(first.loc) ? first.loc[first.loc.length - 1] : "";
      return field ? `Проверьте поле «${field}»: ${first.msg}` : first.msg;
    }
  }
  if (typeof data.message === "string") return data.message;
  return `Сервер ответил ошибкой ${status}`;
}

export async function api(path, { method = "GET", body, query, signal } = {}) {
  let url = API_BASE + path;
  if (query) {
    const params = new URLSearchParams();
    for (const [key, value] of Object.entries(query)) {
      if (value !== undefined && value !== null && value !== "") params.set(key, String(value));
    }
    const qs = params.toString();
    if (qs) url += `?${qs}`;
  }
  const options = { method, signal, credentials: "same-origin", headers: { Accept: "application/json" } };
  if (body !== undefined) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(url, options);
  } catch (err) {
    if (err && err.name === "AbortError") throw err;
    throw new ApiError("Нет соединения с сервером СериалХаб. Проверьте, что приложение запущено.", 0, null);
  }
  let data = null;
  const text = await response.text();
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = null;
    }
  }
  if (!response.ok) {
    if (response.status === 401 && path !== "/auth/login") {
      window.dispatchEvent(new CustomEvent("serialhub-unauthorized"));
    }
    throw new ApiError(extractDetail(data, response.status), response.status, data);
  }
  return data;
}

/* ---------- formatting ---------- */

export function pluralRu(n, one, few, many) {
  const abs = Math.abs(Number(n) || 0);
  const mod10 = abs % 10;
  const mod100 = abs % 100;
  if (mod10 === 1 && mod100 !== 11) return one;
  if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) return few;
  return many;
}

export function formatBytes(bytes) {
  const value = Number(bytes);
  if (!value || value <= 0) return "—";
  const units = ["Б", "КБ", "МБ", "ГБ", "ТБ"];
  let size = value;
  let idx = 0;
  while (size >= 1024 && idx < units.length - 1) {
    size /= 1024;
    idx += 1;
  }
  const digits = size >= 100 || idx === 0 ? 0 : size >= 10 ? 1 : 2;
  return `${size.toFixed(digits).replace(".", ",")} ${units[idx]}`;
}

export function formatSpeed(bytesPerSec) {
  const value = Number(bytesPerSec);
  if (!value || value <= 0) return "0 Б/с";
  return `${formatBytes(value)}/с`;
}

export function formatEta(seconds) {
  const value = Number(seconds);
  if (value === null || value === undefined || !Number.isFinite(value) || value < 0 || value > 8640000) return null;
  if (value < 60) return `${Math.max(1, Math.round(value))} с`;
  if (value < 3600) return `${Math.round(value / 60)} мин`;
  if (value < 86400) return `${Math.floor(value / 3600)} ч ${Math.round((value % 3600) / 60)} мин`;
  return `${Math.floor(value / 86400)} д ${Math.floor((value % 86400) / 3600)} ч`;
}

const MONTHS_SHORT = ["янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"];
const MONTHS_FULL = [
  "января", "февраля", "марта", "апреля", "мая", "июня",
  "июля", "августа", "сентября", "октября", "ноября", "декабря",
];

function parseDate(value) {
  if (!value) return null;
  if (value instanceof Date) return Number.isNaN(value.getTime()) ? null : value;
  const str = String(value);
  // "YYYY-MM-DD" is a calendar date, not UTC midnight — parse as local.
  if (/^\d{4}-\d{2}-\d{2}$/.test(str)) {
    const [y, m, d] = str.split("-").map(Number);
    return new Date(y, m - 1, d);
  }
  const dt = new Date(str);
  return Number.isNaN(dt.getTime()) ? null : dt;
}

export function formatDate(value, { year = true, short = false } = {}) {
  const dt = parseDate(value);
  if (!dt) return "—";
  if (short) {
    const parts = [String(dt.getDate()), MONTHS_SHORT[dt.getMonth()]];
    if (year) parts.push(String(dt.getFullYear()));
    return parts.join(" ");
  }
  const parts = [String(dt.getDate()), MONTHS_FULL[dt.getMonth()]];
  if (year) parts.push(String(dt.getFullYear()));
  return parts.join(" ");
}

export function formatDateTime(value) {
  const dt = parseDate(value);
  if (!dt) return "—";
  const time = dt.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" });
  return `${formatDate(dt, { short: true })}, ${time}`;
}

export function relativeTime(value) {
  const dt = parseDate(value);
  if (!dt) return "—";
  const diff = Date.now() - dt.getTime();
  const future = diff < 0;
  const abs = Math.abs(diff);
  const minutes = Math.floor(abs / 60000);
  if (minutes < 1) return future ? "через несколько секунд" : "только что";
  const fmt = (n, one, few, many) => `${n} ${pluralRu(n, one, few, many)}`;
  let text;
  if (minutes < 60) text = fmt(minutes, "минуту", "минуты", "минут");
  else if (minutes < 1440) text = fmt(Math.round(minutes / 60), "час", "часа", "часов");
  else text = fmt(Math.round(minutes / 1440), "день", "дня", "дней");
  if (future) return `через ${text}`;
  if (minutes < 1440) return `${text} назад`;
  return formatDate(dt, { short: true });
}

function daysUntil(value) {
  const dt = parseDate(value);
  if (!dt) return null;
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  dt.setHours(0, 0, 0, 0);
  return Math.round((dt.getTime() - today.getTime()) / 86400000);
}

export function describeAirDate(dateStr) {
  const days = daysUntil(dateStr);
  if (days === null) return "";
  if (days === 0) return "сегодня";
  if (days === 1) return "завтра";
  if (days === -1) return "вчера";
  if (days > 1 && days <= 7) return `через ${days} ${pluralRu(days, "день", "дня", "дней")}`;
  return formatDate(dateStr, { short: true });
}

/* ---------- media / labels ---------- */

const TMDB_IMG = "https://image.tmdb.org/t/p";
const UNSAFE_URL_CHARS = /[\u0000-\u001f\u007f\s"'()\\<>]/;

/** Return a normalized http(s) URL or null. Rejects javascript:, data:, quotes,
 *  parentheses, whitespace and control characters so the value is safe both in
 *  href/src attributes and inside CSS url('...'). */
export function safeHttpUrl(value, { allowRelative = false } = {}) {
  const raw = String(value ?? "").trim();
  if (!raw || raw.length > 4096 || UNSAFE_URL_CHARS.test(raw)) return null;
  try {
    const parsed = new URL(raw, window.location.origin);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
    if (allowRelative && raw.startsWith("/") && !raw.startsWith("//")) {
      return parsed.pathname + parsed.search;
    }
    if (!/^https?:\/\//i.test(raw)) return null;
    return parsed.href;
  } catch {
    return null;
  }
}

function mediaSource(path) {
  if (!path) return null;
  let raw = String(path).trim();
  // Avoid mixed-content blocking when SerialHub is served over HTTPS.
  if (/^http:\/\//i.test(raw)) raw = `https://${raw.slice(7)}`;
  if (/^https?:\/\//i.test(raw)) return safeHttpUrl(raw);
  const relative = safeHttpUrl(raw, { allowRelative: true });
  if (!relative || !relative.startsWith("/")) return null;
  return relative;
}

/** Direct image host URL (used as the browser-side fallback if SerialHub's proxy fails). */
export function mediaFallbackUrl(path, size = "w342") {
  const source = mediaSource(path);
  if (!source) return null;
  if (/^https?:\/\//i.test(source)) return source;
  return `${TMDB_IMG}/${size}${source}`;
}

function mediaUrl(path, size) {
  const source = mediaSource(path);
  if (!source) return null;
  const params = new URLSearchParams({ path: source, size });
  return `/api/images?${params.toString()}`;
}

export function posterUrl(path, size = "w342") {
  return mediaUrl(path, size);
}

export function backdropUrl(path, size = "w1280") {
  return mediaUrl(path, size);
}

function fallbackAttr(path, size, url) {
  const fallback = mediaFallbackUrl(path, size);
  if (!fallback || fallback === url) return "";
  return ` data-fallback="${esc(fallback)}"`;
}

export function backdropHtml(path, size = "w1280") {
  const url = backdropUrl(path, size);
  if (!url) return "";
  return `<div class="detail-backdrop"><img src="${esc(url)}"${fallbackAttr(path, size, url)} alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer"></div>`;
}

export const QUALITY_LABELS = {
  any: "Любое",
  "2160p": "2160p / 4K",
  "1080p": "1080p",
  "720p": "720p",
  sd: "SD",
  unknown: "Не указано",
};

export function qualityBadge(quality, label) {
  const q = QUALITY_LABELS[quality] ? quality : "unknown";
  const text = label || QUALITY_LABELS[q] || "—";
  const short = q === "any" ? "Любое" : text;
  return `<span class="badge badge-q badge-q-${q}">${esc(short)}</span>`;
}

export function posterBlock(posterPath, title, { size = "w342", showShade = true } = {}) {
  const url = posterUrl(posterPath, size);
  const fallback = `<div class="poster-fallback">${icon("film")}<span>${esc(title || "Без постера")}</span></div>`;
  if (!url) return fallback;
  return `<img src="${esc(url)}"${fallbackAttr(posterPath, size, url)} alt="Постер «${esc(title)}»" loading="lazy" decoding="async" referrerpolicy="no-referrer">${fallback}${showShade ? '<div class="poster-shade"></div>' : ""}`;
}

/* The fallback sits behind the image (z-index) and stays visible if loading fails.
 * The global error listener first retries the direct image-host URL, then removes
 * the broken <img> so the placeholder shows through. */
export function posterHtml(posterPath, title) {
  const url = posterUrl(posterPath, "w342");
  if (!url) {
    return `<div class="poster-fallback">${icon("film")}<span>${esc(title || "Без постера")}</span></div>`;
  }
  return `<div class="poster-fallback">${icon("film")}<span>${esc(title || "Без постера")}</span></div><img src="${esc(url)}"${fallbackAttr(posterPath, "w342", url)} alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer">`;
}

export function parsedSummary(parsed) {
  if (!parsed) return "";
  const parts = [];
  for (const [season, start, end] of parsed.ranges || []) {
    parts.push(`С${String(season).padStart(2, "0")} · ${start === end ? `серия ${start}` : `серии ${start}–${end}`}`);
  }
  for (const season of parsed.full_seasons || []) {
    parts.push(`С${String(season).padStart(2, "0")} · полный сезон`);
  }
  if (!parts.length && (parsed.seasons || []).length) {
    parts.push(`Сезон ${parsed.seasons.join(", ")}`);
  }
  return parts.join(" · ");
}

export function seasonsLabel(seasons) {
  if (!seasons || !seasons.length) return "все сезоны";
  if (seasons.length === 1) return `${seasons[0]}-й сезон`;
  return `сезоны ${seasons.join(", ")}`;
}

const DOWNLOAD_TONE = {
  completed: "green",
  downloading: "blue",
  pending: "amber",
  paused: "amber",
  moving: "blue",
  not_found: "red",
  replaced: "",
  error: "red",
};

export function downloadBadge(dl) {
  const tone = DOWNLOAD_TONE[dl.status] || "";
  return `<span class="badge ${tone ? `badge-${tone}` : ""}">${esc(dl.status_label || dl.status || "—")}</span>`;
}

export function eventMeta(kind) {
  switch (kind) {
    case "grab": return { icon: "download", label: "Загрузка" };
    case "subscribe": return { icon: "bookmark", label: "Подписка" };
    case "error": return { icon: "alert-triangle", label: "Ошибка" };
    case "delete": return { icon: "trash", label: "Удаление" };
    case "jellyfin": return { icon: "tv", label: "Jellyfin" };
    default: return { icon: "info", label: "Событие" };
  }
}

/* ---------- toasts ---------- */

const TOAST_ICONS = {
  success: "check-circle",
  error: "alert-circle",
  info: "info",
  warning: "alert-triangle",
};

export function toast(message, type = "info", timeout = 4600) {
  const root = document.getElementById("toast-root");
  if (!root) return;
  const el = document.createElement("div");
  el.className = `toast toast-${type}`;
  el.setAttribute("role", type === "error" ? "alert" : "status");
  el.innerHTML = `${icon(TOAST_ICONS[type] || "info", "toast-icon")}<div class="toast-text">${esc(message)}</div>`;
  root.appendChild(el);
  const remove = () => {
    if (!el.isConnected) return;
    el.classList.add("leaving");
    setTimeout(() => el.remove(), 260);
  };
  const timer = setTimeout(remove, timeout);
  el.addEventListener("click", () => {
    clearTimeout(timer);
    remove();
  });
  while (root.children.length > 4) root.firstElementChild.remove();
}

/* ---------- buttons ---------- */

export function setLoading(button, loading, loadingText = "") {
  if (!button) return;
  if (loading) {
    if (!button.dataset.originalHtml) button.dataset.originalHtml = button.innerHTML;
    button.disabled = true;
    button.innerHTML = `<span class="spinner spinner-sm"></span>${loadingText ? `<span>${esc(loadingText)}</span>` : ""}`;
  } else {
    button.disabled = false;
    if (button.dataset.originalHtml) {
      button.innerHTML = button.dataset.originalHtml;
      delete button.dataset.originalHtml;
    }
  }
}

/* ---------- modals ---------- */

const modalStack = [];

function refreshBodyLock() {
  document.body.style.overflow = modalStack.length ? "hidden" : "";
}

export function openModal({ html, size = "", closeOnOverlay = true, onMount, onClose, label = "" }) {
  const overlay = document.createElement("div");
  overlay.className = "modal-overlay";
  overlay.innerHTML = `<div class="modal ${size}" role="dialog" aria-modal="true" aria-label="${esc(label)}">${html}</div>`;
  const modal = overlay.firstElementChild;
  const root = document.getElementById("modal-root");
  root.appendChild(overlay);

  let closed = false;
  const entry = {
    overlay,
    modal,
    close() {
      if (closed) return;
      closed = true;
      overlay.remove();
      const idx = modalStack.indexOf(entry);
      if (idx >= 0) modalStack.splice(idx, 1);
      refreshBodyLock();
      document.removeEventListener("keydown", onKey);
      if (onClose) onClose();
    },
  };

  function onKey(event) {
    if (event.key === "Escape" && modalStack[modalStack.length - 1] === entry) {
      event.preventDefault();
      entry.close();
    }
  }
  document.addEventListener("keydown", onKey);
  overlay.addEventListener("mousedown", (event) => {
    if (event.target === overlay && closeOnOverlay) entry.close();
  });
  modal.addEventListener("click", (event) => {
    const target = event.target.closest("[data-close-modal]");
    if (target && modal.contains(target)) entry.close();
  });

  modalStack.push(entry);
  refreshBodyLock();
  const previousFocus = document.activeElement;
  const origClose = entry.close;
  entry.close = () => {
    origClose();
    if (previousFocus && typeof previousFocus.focus === "function" && previousFocus.isConnected) {
      try { previousFocus.focus({ preventScroll: true }); } catch { /* ignore */ }
    }
  };
  if (onMount) onMount({ overlay, modal, close: () => entry.close() });
  const focusable = modal.querySelector("[autofocus], input:not([type=hidden]), select, textarea, button");
  if (focusable && !modal.contains(document.activeElement)) {
    try { focusable.focus({ preventScroll: true }); } catch { /* ignore */ }
  }
  return entry;
}

export function hasOpenModal() {
  return modalStack.length > 0;
}

export function confirmDialog({
  title,
  text,
  confirmText = "Подтвердить",
  cancelText = "Отмена",
  danger = false,
  iconName = "",
}) {
  return new Promise((resolve) => {
    let result = false;
    const entry = openModal({
      size: "",
      label: title,
      html: `
        <div class="modal-body" style="padding-top:24px">
          <div style="display:flex;gap:14px;align-items:flex-start">
            <div class="stat-icon ${danger ? "tone-accent" : "tone-blue"}" style="margin:0;flex:none;width:42px;height:42px;border-radius:13px">${icon(iconName || (danger ? "alert-triangle" : "info"))}</div>
            <div>
              <h2 style="margin:0 0 6px;font-family:var(--display);font-size:18px;letter-spacing:-0.02em">${esc(title)}</h2>
              <p class="muted" style="margin:0;font-size:13.5px">${esc(text)}</p>
            </div>
          </div>
        </div>
        <div class="modal-foot">
          <button class="btn btn-ghost" type="button" data-close-modal>${esc(cancelText)}</button>
          <button class="btn ${danger ? "btn-danger" : "btn-primary"}" type="button" data-confirm>${esc(confirmText)}</button>
        </div>`,
      onMount({ modal, close }) {
        modal.querySelector("[data-confirm]").addEventListener("click", () => {
          result = true;
          close();
        });
      },
      onClose() {
        resolve(result);
      },
    });
    return entry;
  });
}

/* ---------- misc ---------- */

export function debounce(fn, delay = 300) {
  let timer = null;
  return (...args) => {
    clearTimeout(timer);
    timer = setTimeout(() => fn(...args), delay);
  };
}

export function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) {
    return navigator.clipboard.writeText(text).then(() => true).catch(() => false);
  }
  const area = document.createElement("textarea");
  area.value = text;
  area.style.position = "fixed";
  area.style.opacity = "0";
  document.body.appendChild(area);
  area.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch { ok = false; }
  area.remove();
  return Promise.resolve(ok);
}

/** Replace children of `container` keyed by id; unchanged items are left in the DOM
 *  so polling never steals focus or flickers. */
export function patchKeyed(container, items, { key, html, className = "" }) {
  const existing = new Map();
  for (const node of Array.from(container.children)) {
    if (node.dataset.key !== undefined) existing.set(node.dataset.key, node);
  }
  const keep = new Set();
  let cursor = container.firstElementChild;
  for (const item of items) {
    const itemKey = String(key(item));
    keep.add(itemKey);
    let node = existing.get(itemKey);
    const markup = html(item);
    if (node) {
      if (node.dataset.markup !== markup) {
        // Do not swap a card out from under the user's pointer / focus.
        const active = document.activeElement;
        if (active && node.contains(active)) {
          continue;
        }
        node.innerHTML = markup;
        node.dataset.markup = markup;
      }
    } else {
      node = document.createElement("div");
      if (className) node.className = className;
      node.dataset.key = itemKey;
      node.dataset.markup = markup;
      node.innerHTML = markup;
    }
    if (node === cursor) {
      cursor = cursor.nextElementSibling;
    } else {
      container.insertBefore(node, cursor);
    }
  }
  for (const [itemKey, node] of existing) {
    if (!keep.has(itemKey)) node.remove();
  }
}
