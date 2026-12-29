/* СериалХаб — экран «Обзор» */

import {
  api,
  describeAirDate,
  downloadBadge,
  esc,
  eventMeta,
  formatBytes,
  formatDate,
  formatDateTime,
  formatEta,
  formatSpeed,
  icon,
  relativeTime,
} from "./core.js?v=1.6.1";
import { emit, on, refreshStats, refreshSubscriptions, state } from "./store.js?v=1.6.1";

export function registerOverview(register) {
  register("overview", {
    title: "Обзор",
    nav: "overview",
    render: renderOverview,
  });
}

const MONTHS_SHORT = ["янв", "фев", "мар", "апр", "май", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"];

export function journalListHtml(events, { compact = false } = {}) {
  if (!events.length) {
    return `<div class="dl-empty">${compact ? "Событий пока нет." : "Журнал пуст — здесь появятся загрузки, проверки и ошибки."}</div>`;
  }
  return `<div class="journal-list">${events
    .map((ev) => {
      const meta = eventMeta(ev.kind);
      return `
        <div class="journal-item kind-${esc(ev.kind || "info")}">
          <div class="journal-icon kind-${esc(ev.kind || "info")}">${icon(meta.icon)}</div>
          <div class="journal-body">
            <div class="journal-text">${esc(ev.message)}</div>
            <div class="journal-meta">
              <span>${esc(formatDateTime(ev.created_at))}</span>
              <span class="dot-sep"></span>
              <span title="${esc(formatDateTime(ev.created_at))}">${esc(relativeTime(ev.created_at))}</span>
              ${ev.subscription_title ? `<span class="dot-sep"></span><span>${esc(ev.subscription_title)}</span>` : ""}
            </div>
          </div>
        </div>`;
    })
    .join("")}</div>`;
}

function onboardingHtml({ qbitOk, metaOk, hasSubs }) {
  if (qbitOk && metaOk && hasSubs) return "";
  const steps = [
    { done: qbitOk, title: "Подключить qBittorrent", text: "Адрес WebUI, API-ключ или логин и пароль в настройках" },
    { done: metaOk, title: "Добавить ключ метаданных", text: "TMDB или Кинопоиск: каталог сериалов и фильмов, постеры и даты выхода" },
    { done: hasSubs, title: "Выбрать сериал или фильм", text: "Подписка сама найдёт и скачает вышедшие серии или фильм" },
    { done: false, title: "Подключить Jellyfin", text: "Укажите папку сохранения как корень медиатеки" },
  ];
  let title = "Настройте СериалХаб за пару минут";
  let text = "Осталось подключить сервисы — и новые серии любимых сериалов и фильмы будут появляться в Jellyfin без вашего участия.";
  let actions = `<a class="btn btn-primary" href="#/settings">${icon("sliders")} Открыть настройки</a><a class="btn" href="#/catalog?tab=torrents">${icon("magnet")} Поиск раздач</a>`;
  if (qbitOk && metaOk && !hasSubs) {
    title = "Всё готово для первой подписки";
    text = "Найдите сериал или фильм в каталоге либо через поиск раздач, нажмите «Отслеживать» — СериалХаб скачает вышедшие серии и будет следить за новыми.";
    actions = `<a class="btn btn-primary" href="#/catalog">${icon("tv")} Выбрать сериал или фильм</a><a class="btn" href="#/catalog?tab=torrents">${icon("magnet")} Искать раздачи</a>`;
  } else if (qbitOk && !metaOk) {
    actions = `<a class="btn btn-primary" href="#/settings">${icon("key")} Добавить ключ метаданных</a><a class="btn" href="#/catalog?tab=torrents">${icon("magnet")} Искать раздачи</a>`;
  } else if (!qbitOk) {
    actions = `<a class="btn btn-primary" href="#/settings">${icon("server")} Настроить qBittorrent</a><a class="btn" href="#/settings">${icon("key")} Настройки метаданных</a>`;
  }
  return `
    <section class="onboarding">
      <div class="eyebrow">Быстрый старт</div>
      <h2>${esc(title)}</h2>
      <p>${esc(text)}</p>
      <div class="onboarding-steps">
        ${steps
          .map(
            (s, i) => `
          <div class="ob-step ${s.done ? "done" : ""}">
            <span class="ob-num">${s.done ? icon("check") : i + 1}</span>
            <div><strong>${esc(s.title)}</strong><span>${esc(s.text)}</span></div>
          </div>`
          )
          .join("")}
      </div>
      <div class="hero-actions">${actions}</div>
    </section>`;
}

function heroHtml() {
  return `
    <section class="hero">
      <div>
        <div class="eyebrow">СериалХаб · qBittorrent · Jellyfin</div>
        <h1>Сериалы и фильмы качаются сами.<br><em>Новые серии — без рутины.</em></h1>
        <p>Ищите российские и иностранные сериалы и фильмы, отправляйте раздачи в qBittorrent одним кликом. СериалХаб следит за выходом новых серий и докачивает только то, чего ещё нет.</p>
        <div class="hero-actions">
          <a class="btn btn-primary btn-lg" href="#/catalog">${icon("tv")} Открыть каталог</a>
          <a class="btn btn-lg" href="#/catalog?tab=torrents">${icon("magnet")} Искать раздачи</a>
        </div>
      </div>
      <div class="hero-art" aria-hidden="true">
        <div class="hero-reel">${icon("play")}</div>
        <div class="hero-tile hero-tile-1">${icon("check-circle")} Серия найдена</div>
        <div class="hero-tile hero-tile-2">${icon("download")} qBittorrent · добавлено</div>
        <div class="hero-tile hero-tile-3">${icon("tv")} Jellyfin обновит библиотеку</div>
      </div>
    </section>`;
}

function statsHtml(stats) {
  if (!stats) {
    return `<div class="stats-grid">${[0, 1, 2, 3].map(() => `<div class="skel" style="height:132px;border-radius:20px"></div>`).join("")}</div>`;
  }
  const cards = [
    {
      tone: "accent",
      icon: "bookmark",
      value: stats.subscriptions_total,
      label: "Сериалов в подписках",
      extra: stats.subscriptions_active < stats.subscriptions_total ? `Активных: ${stats.subscriptions_active}` : "Все следят за новинками",
    },
    {
      tone: "blue",
      icon: "download",
      value: stats.downloads_downloading,
      label: "Скачивается сейчас",
      extra: `Всего раздач: ${stats.downloads_total}`,
    },
    {
      tone: "green",
      icon: "check-circle",
      value: stats.episodes_downloaded,
      label: "Серий скачано",
      extra: `Учтено по покрытию сезонов · фильмов: ${Number(stats.movies_downloaded || 0)}`,
    },
    {
      tone: "purple",
      icon: "film",
      value: stats.downloads_completed,
      label: "Раздач завершено",
      extra: "Готовы для Jellyfin",
    },
  ];
  return `<div class="stats-grid">${cards
    .map(
      (c) => `
      <div class="stat-card">
        <div class="stat-icon tone-${c.tone}">${icon(c.icon)}</div>
        <div class="stat-value">${Number(c.value || 0)}</div>
        <div class="stat-label">${esc(c.label)}</div>
        <div class="stat-extra">${esc(c.extra)}</div>
      </div>`
    )
    .join("")}</div>`;
}

function allDownloads() {
  const items = state.subscriptions?.items || [];
  const rows = [];
  for (const sub of items) {
    for (const dl of sub.downloads || []) {
      rows.push({ ...dl, subscription_title: sub.title, subscription_poster: sub.poster_path, subscription_id: sub.id });
    }
  }
  const rank = { downloading: 0, moving: 0, pending: 1, paused: 2, error: 3, completed: 4, replaced: 5, not_found: 5 };
  rows.sort((a, b) => {
    const ra = rank[a.status] ?? 9;
    const rb = rank[b.status] ?? 9;
    if (ra !== rb) return ra - rb;
    return String(b.added_at || "").localeCompare(String(a.added_at || ""));
  });
  return rows;
}

export function downloadCardHtml(dl, { showSub = false } = {}) {
  const pct = Math.round((Number(dl.progress) || 0) * 100);
  const eta = formatEta(dl.eta);
  const barClass = dl.status === "completed" ? "is-done" : dl.status === "error" ? "is-err" : dl.status === "paused" ? "is-paused" : "";
  const meta = [];
  if (dl.episodes_label && dl.episodes_label !== "Без разбивки по сериям") meta.push(esc(dl.episodes_label));
  if (showSub && dl.subscription_title) meta.push(esc(dl.subscription_title));
  return `
    <div class="dl-card">
      <div class="dl-card-top">
        <div class="dl-card-title">
          <strong>${esc(dl.title)}</strong>
          <div class="dl-card-badges">
            ${downloadBadge(dl)}
            ${dl.quality_label ? `<span class="badge">${esc(dl.quality_label)}</span>` : ""}
            ${dl.size ? `<span class="badge">${esc(dl.size)}</span>` : ""}
          </div>
        </div>
        <div class="dl-card-side">
          <span class="dl-card-pct">${pct}%</span>
          <small>${dl.status === "completed" ? "готово" : dl.downloaded_label ? `${esc(dl.downloaded_label)} из ${esc(dl.size || "—")}` : "ожидает данных"}</small>
        </div>
      </div>
      <div class="progress"><div class="progress-bar ${barClass}" style="width:${pct}%"></div></div>
      <div class="dl-card-foot">
        <span>${icon("calendar")} ${esc(relativeTime(dl.added_at))}</span>
        ${dl.status === "downloading" ? `<span>${icon("activity")} ${esc(formatSpeed(dl.download_speed))}${eta ? ` · осталось ${esc(eta)}` : ""}${dl.num_seeds !== null && dl.num_seeds !== undefined ? ` · сидов: ${Number(dl.num_seeds)}` : ""}</span>` : ""}
        ${dl.status === "error" ? `<span style="color:#ff8a94">${esc(dl.qbit_state || "ошибка qBittorrent")}</span>` : ""}
        <span>${esc(dl.source_label || "Rutor")}</span>
      </div>
    </div>`;
}

function downloadsPanelHtml() {
  const downloads = allDownloads();
  if (!downloads.length) {
    return `<div class="dl-empty">Загрузок пока нет. Добавьте раздачу из каталога или поиска раздач — прогресс появится здесь.</div>`;
  }
  return `<div class="dl-list">${downloads.slice(0, 4).map((dl) => downloadCardHtml(dl, { showSub: true })).join("")}</div>`;
}

function upcomingHtml(upcoming) {
  if (!upcoming || !upcoming.length) {
    return `<div class="dl-empty">Ближайших премьер нет. Даты следующих серий подтягиваются из TMDB или Кинопоиска для отслеживаемых сериалов.</div>`;
  }
  return `<div class="upcoming-list">${upcoming
    .map((item) => {
      const hasDate = Boolean(item.air_date);
      const dt = hasDate ? new Date(`${item.air_date}T00:00:00`) : null;
      const validDate = Boolean(dt && !Number.isNaN(dt.getTime()));
      const day = validDate ? dt.getDate() : "—";
      const month = validDate ? MONTHS_SHORT[dt.getMonth()] : "дата";
      const isToday = hasDate && describeAirDate(item.air_date) === "сегодня";
      const airLabel = hasDate ? describeAirDate(item.air_date) : "дата уточняется";
      return `
        <a class="upcoming-item" href="#/subscriptions">
          <div class="upcoming-date ${isToday ? "is-today" : ""}"><strong>${day}</strong><span>${month}</span></div>
          <div class="upcoming-info">
            <strong>${esc(item.title)}</strong>
            <span>С${esc(item.season_number)}E${esc(String(item.episode_number).padStart(2, "0"))}${item.episode_name ? ` · ${esc(item.episode_name)}` : ""} · ${esc(airLabel)}</span>
          </div>
        </a>`;
    })
    .join("")}</div>`;
}

async function renderOverview(root) {
  let events = [];
  let alive = true;
  let refreshing = null;

  root.innerHTML = `
    <div data-onboarding></div>
    ${heroHtml()}
    <div data-stats>${statsHtml(null)}</div>
    <div class="overview-grid">
      <section class="panel">
        <div class="panel-head">
          <h2 class="panel-title">Загрузки в qBittorrent</h2>
          <a class="link small" href="#/subscriptions">Все подписки ${icon("arrow-right")}</a>
        </div>
        <div data-downloads><div class="dl-empty">Загружаем состояние загрузок…</div></div>
      </section>
      <div class="stack">
        <section class="panel">
          <div class="panel-head">
            <h2 class="panel-title">Ближайшие серии</h2>
            <span class="badge badge-blue">${icon("calendar")} Расписание</span>
          </div>
          <div data-upcoming><div class="dl-empty">Загружаем расписание…</div></div>
        </section>
        <section class="panel">
          <div class="panel-head">
            <h2 class="panel-title">Последние события</h2>
            <a class="link small" href="#/journal">Журнал ${icon("arrow-right")}</a>
          </div>
          <div data-events></div>
        </section>
      </div>
    </div>`;

  if (!state.subscriptions) await refreshSubscriptions();
  if (!state.stats) await refreshStats();

  const paint = () => {
    if (!alive) return;
    const qbitOk = Boolean(state.status?.qbittorrent?.ok);
    const metaOk = Boolean(state.status?.tmdb?.configured || state.status?.kinopoisk?.configured);
    const hasSubs = (state.subscriptions?.items || []).length > 0;

    root.querySelector("[data-onboarding]").innerHTML = onboardingHtml({ qbitOk, metaOk, hasSubs });
    root.querySelector("[data-stats]").innerHTML = statsHtml(state.stats);
    root.querySelector("[data-downloads]").innerHTML = downloadsPanelHtml();
    root.querySelector("[data-upcoming]").innerHTML = upcomingHtml(state.stats?.upcoming);
    root.querySelector("[data-events]").innerHTML = journalListHtml(events.slice(0, 6), { compact: true });
  };

  const reload = async ({ eventsToo = true } = {}) => {
    if (refreshing) return refreshing;
    refreshing = (async () => {
      try {
        const jobs = [refreshSubscriptions(), refreshStats()];
        if (eventsToo) jobs.push(api("/events", { query: { limit: 8 } }).then((d) => { events = d.items || []; }));
        await Promise.allSettled(jobs);
        paint();
      } finally {
        refreshing = null;
      }
    })();
    return refreshing;
  };

  try {
    const eventsData = await api("/events", { query: { limit: 8 } });
    events = eventsData.items || [];
  } catch {
    events = [];
  }
  if (!alive) return () => {};
  paint();

  const offRefresh = on("refresh", () => reload());
  const offPoll = on("poll", () => reload());
  const offStats = on("stats", () => paint());
  const offSubs = on("subscriptions", () => paint());

  return () => {
    alive = false;
    offRefresh();
    offPoll();
    offStats();
    offSubs();
  };
}
