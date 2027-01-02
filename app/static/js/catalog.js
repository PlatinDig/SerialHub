/* СериалХаб — каталог сериалов и фильмов (TMDB / Кинопоиск) и поиск раздач */

import {
  api,
  debounce,
  esc,
  formatBytes,
  formatDate,
  icon,
  parsedSummary,
  pluralRu,
  posterHtml,
  qualityBadge,
  safeHttpUrl,
  toast,
} from "./core.js?v=1.6.6";
import { emit, on, refreshStatus, refreshSubscriptions, state } from "./store.js?v=1.6.6";
import { openSeriesDetail } from "./series.js?v=1.6.6";
import { openSubscribeModal } from "./subscribe.js?v=1.6.6";

const catalogState = {
  tab: "series",
  mediaType: "series",
  category: "russian",
  source: null,
  query: "",
  sort: "popular",
  page: 1,
  data: null,
  loading: false,
  error: null,
  reqId: 0,
};

const PROVIDER_LABELS = { tmdb: "TMDB", kinopoisk: "Кинопоиск" };
const MEDIA_TYPES = new Set(["series", "movie"]);
const CATEGORIES = new Set(["russian", "foreign", "all"]);
const CATEGORY_LABELS = { russian: "Российские", foreign: "Иностранные", all: "Все" };

function categoryAdjective(category, capitalized = false) {
  const map = { russian: "российск", foreign: "иностранн", all: "" };
  const base = map[category] ?? "российск";
  const prefix = base ? `${base}${category === "russian" ? "ие" : "ые"}` : "";
  if (!prefix) return capitalized ? "Все" : "все";
  return capitalized ? prefix.charAt(0).toUpperCase() + prefix.slice(1) : prefix;
}

function mediaNoun(mediaType, { capitalized = false, genitive = false } = {}) {
  const forms = mediaType === "movie"
    ? { nom: "фильмы", gen: "фильмов" }
    : { nom: "сериалы", gen: "сериалов" };
  const word = genitive ? forms.gen : forms.nom;
  return capitalized ? word.charAt(0).toUpperCase() + word.slice(1) : word;
}

function catalogTitle(mediaType, category) {
  if (category === "all") return `Все ${mediaNoun(mediaType)}`;
  return `${categoryAdjective(category, true)} ${mediaNoun(mediaType)}`;
}

function catalogSubtitle(mediaType) {
  return mediaType === "movie"
    ? "Найдите фильм в базе TMDB или Кинопоиска, посмотрите описание и раздачи на трекерах — и добавьте его в отслеживание или скачайте сразу."
    : "Найдите сериал в базе TMDB или Кинопоиска, посмотрите сезоны, даты выхода серий и раздачи на трекерах — и добавьте его в отслеживание.";
}

const torrentState = {
  query: "",
  mediaType: "",
  category: "",
  animation: "",
  season: "",
  quality: "",
  minSeeders: "",
  data: null,
  loading: false,
  error: null,
  searched: false,
  reqId: 0,
};

const SUGGESTIONS = ["Мажор", "Хирург", "Первый отдел", "Полицейский с Рублёвки", "Кибердеревня", "Слово пацана"];

/* ---------------------------------------------------------------------- */
/* Helpers                                                                 */
/* ---------------------------------------------------------------------- */

function providerConfigured(source) {
  return Boolean(state.status?.[source]?.configured);
}

function configuredSources() {
  return ["tmdb", "kinopoisk"].filter((source) => providerConfigured(source));
}

function activeSource() {
  const configured = configuredSources();
  if (catalogState.source && configured.includes(catalogState.source)) return catalogState.source;
  const preferred = state.status?.metadata?.provider;
  const fallback = configured.includes(preferred) ? preferred : configured[0] || null;
  catalogState.source = fallback;
  return fallback;
}

function providerLabel(source = catalogState.source) {
  return PROVIDER_LABELS[source] || "TMDB";
}

function subSource(sub) {
  if (sub.metadata_source === "kinopoisk" || sub.metadata_source === "tmdb") return sub.metadata_source;
  return sub.kinopoisk_id && !sub.tmdb_id ? "kinopoisk" : "tmdb";
}

function subSourceId(sub, source = subSource(sub)) {
  return source === "kinopoisk" ? sub.kinopoisk_id : sub.tmdb_id;
}

function itemSourceId(item) {
  const source = item.source || "tmdb";
  return source === "kinopoisk" ? (item.source_id ?? item.kinopoisk_id) : (item.source_id ?? item.tmdb_id);
}

function trackedMap() {
  const map = new Map();
  for (const sub of state.subscriptions?.items || []) {
    const source = subSource(sub);
    const id = subSourceId(sub, source);
    const mediaType = sub.media_type === "movie" ? "movie" : "series";
    if (id) map.set(`${source}:${mediaType}:${Number(id)}`, sub);
  }
  return map;
}

function catalogTabLabel(mediaType, source) {
  const label = providerLabel(source);
  const configured = configuredSources().length > 0;
  const noun = mediaType === "movie" ? "Фильмы" : "Сериалы";
  return configured ? `${noun} ${label}` : noun;
}

function downloadedSets() {
  const ids = new Set();
  const hashes = new Set();
  for (const sub of state.subscriptions?.items || []) {
    for (const dl of sub.downloads || []) {
      if (dl.release_id) ids.add(dl.release_id);
      if (dl.info_hash) hashes.add(dl.info_hash.toLowerCase());
    }
  }
  return { ids, hashes, count: ids.size + hashes.size };
}

function isDownloaded(release, sets) {
  return sets.ids.has(release.id) || Boolean(release.info_hash && sets.hashes.has(release.info_hash.toLowerCase()));
}

function seedersClass(n) {
  if (n <= 0) return "seeders-zero";
  if (n < 3) return "seeders-low";
  return "seeders-strong";
}

function torrentRowHtml(r, sets) {
  const downloaded = isDownloaded(r, sets);
  const lazySource = r.source === "rutracker" || r.source === "megapeer";
  const canGrab = Boolean(r.magnet || r.download_url || (lazySource && r.url));
  const safeUrl = safeHttpUrl(r.url);
  const title = safeUrl
    ? `<a class="torrent-title" href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer">${esc(r.title)}</a>`
    : `<div class="torrent-title">${esc(r.title)}</div>`;
  return `
    <div class="torrent-row">
      <div class="torrent-main">
        ${title}
        <div class="torrent-tags">
          ${qualityBadge(r.quality, r.quality_label)}
          ${r.parsed?.seasons?.length ? `<span class="badge">${esc(parsedSummary(r.parsed))}</span>` : `<span class="badge badge-amber">Сезон не распознан</span>`}
          ${r.source_label ? `<span class="badge badge-blue">${esc(r.source_label)}</span>` : ""}
          ${r.group ? `<span class="badge badge-purple">${esc(r.group)}</span>` : ""}
          ${r.source_type ? `<span class="badge">${esc(r.source_type)}</span>` : ""}
        </div>
        <div class="torrent-meta">
          <span>${icon("users")} <b class="${seedersClass(r.seeders)}">${Number(r.seeders || 0)}</b> сидов${r.leechers ? ` · ${Number(r.leechers)} пиров` : ""}</span>
          <span>${icon("drive")} ${esc(r.size || formatBytes(r.size_bytes))}</span>
          ${r.published_at ? `<span>${icon("calendar")} ${esc(formatDate(r.published_at, { short: true }))}</span>` : ""}
        </div>
      </div>
      <div class="torrent-actions">
        ${downloaded
          ? `<span class="torrent-downloaded">${icon("check-circle")} Уже скачано</span>`
          : canGrab
            ? `<button class="btn btn-primary btn-sm" type="button" data-grab-release="${esc(r.id)}">${icon("download")} Скачать</button>`
            : `<button class="btn btn-sm" type="button" disabled title="Нет magnet-ссылки или торрент-файла">${icon("download")} Недоступно</button>`}
        ${safeUrl ? `<a class="icon-btn" href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer" title="Открыть на трекере">${icon("external")}</a>` : ""}
      </div>
    </div>`;
}

const SOURCE_LABELS = {
  rutor: "Rutor",
  rutracker: "RuTracker",
  megapeer: "MegaPeer",
  torrentgalaxy: "TorrentGalaxy",
  piratebay: "The Pirate Bay",
  prowlarr: "Prowlarr",
};

function sourceLabel(name) {
  return SOURCE_LABELS[name] || name;
}

function providersSummary(providers) {
  const parts = [];
  for (const [name, info] of Object.entries(providers || {})) {
    parts.push(`${sourceLabel(name)}: ${info.ok ? `${info.count} раздач` : "недоступен"}`);
  }
  return parts.join(" · ");
}

function warningsHtml(warnings) {
  if (!warnings?.length) return "";
  return `<div class="warn-box" style="margin-bottom:14px">${icon("alert-triangle")}<span>${warnings.map((w) => esc(w.message)).join("<br>")}</span></div>`;
}

/* ---------------------------------------------------------------------- */
/* Catalog view                                                            */
/* ---------------------------------------------------------------------- */

export function registerCatalogViews(register) {
  register("catalog", {
    title: "Каталог",
    nav: "catalog",
    render: renderCatalog,
  });
}

async function renderCatalog(root, params) {
  const wantedTab = params.tab === "torrents" ? "torrents" : (params.tab === "movie" || params.tab === "movies") ? "movie" : "series";
  catalogState.tab = wantedTab;
  if (wantedTab !== "torrents") catalogState.mediaType = wantedTab;
  if (CATEGORIES.has(params.category)) catalogState.category = params.category;
  const cleanups = [];

  if (!state.status) await refreshStatus();
  if (!state.subscriptions) await refreshSubscriptions();

  if (catalogState.tab === "torrents") {
    if (params.q && params.q !== torrentState.query) {
      torrentState.query = params.q;
      torrentState.searched = true;
      torrentState.data = null;
    }
    return renderTorrents(root, cleanups);
  }
  if (params.q) {
    catalogState.query = params.q;
    catalogState.page = 1;
    catalogState.data = null;
  }
  return renderCatalogSearch(root, cleanups);
}

/* ---------- series / movie catalog tab ---------- */

function renderCatalogSearch(root, cleanups) {
  const sources = configuredSources();
  const source = activeSource();
  const mediaType = catalogState.mediaType;
  const category = catalogState.category;
  const isMovie = mediaType === "movie";

  const sourceSwitch = sources.length > 1
    ? `<div class="source-switch" role="group" aria-label="Источник метаданных">
        ${sources
          .map(
            (key) =>
              `<button class="btn btn-sm ${key === source ? "btn-primary" : "btn-ghost"}" type="button" data-catalog-source="${key}" aria-pressed="${key === source}">${icon(key === "kinopoisk" ? "film" : "tv")} ${PROVIDER_LABELS[key]}</button>`
          )
          .join("")}
      </div>`
    : "";

  const categorySwitch = `<div class="source-switch category-switch" role="group" aria-label="Категория">
        ${["russian", "foreign", "all"]
          .map(
            (key) =>
              `<button class="btn btn-sm ${key === category ? "btn-primary" : "btn-ghost"}" type="button" data-catalog-category="${key}" aria-pressed="${key === category}">${icon(key === "russian" ? "tv" : key === "foreign" ? "globe" : "list")} ${CATEGORY_LABELS[key]}</button>`
          )
          .join("")}
      </div>`;

  root.innerHTML = `
    <div class="page-head">
      <div>
        <div class="eyebrow">Каталог</div>
        <h1 data-catalog-title>${esc(catalogTitle(mediaType, category))}</h1>
        <p data-catalog-subtitle>${esc(catalogSubtitle(mediaType))}</p>
      </div>
    </div>
    <div class="catalog-bar">
      <div class="tabs" role="tablist">
        <button class="tab ${!isMovie ? "active" : ""}" type="button" data-catalog-tab="series">${icon("tv")} ${esc(catalogTabLabel("series", source))}</button>
        <button class="tab ${isMovie ? "active" : ""}" type="button" data-catalog-tab="movie">${icon("film")} ${esc(catalogTabLabel("movie", source))}</button>
        <button class="tab" type="button" data-catalog-tab="torrents">${icon("magnet")} Поиск раздач</button>
      </div>
      <div class="catalog-switches">
        ${categorySwitch}
        ${sourceSwitch}
      </div>
    </div>
    <div data-series-panel></div>`;

  root.querySelector('[data-catalog-tab="series"]').addEventListener("click", () => {
    window.location.hash = "#/catalog";
  });
  root.querySelector('[data-catalog-tab="movie"]').addEventListener("click", () => {
    window.location.hash = "#/catalog?tab=movies";
  });
  root.querySelector('[data-catalog-tab="torrents"]').addEventListener("click", () => {
    window.location.hash = "#/catalog?tab=torrents";
  });

  const panel = root.querySelector("[data-series-panel]");

  if (!sources.length) {
    panel.innerHTML = `
      <div class="empty" style="padding:56px 24px">
        <div class="empty-icon">${icon("key")}</div>
        <h3>Для каталога нужен API-ключ TMDB или Кинопоиска</h3>
        <p>Без ключа СериалХаб не может загрузить постеры, описания и даты выхода. Добавьте бесплатный ключ TMDB или токен Кинопоиска в настройках — или начните с поиска раздач, он работает сразу.</p>
        <div class="form-actions" style="justify-content:center">
          <a class="btn btn-primary" href="#/settings">${icon("key")} Открыть настройки</a>
          <button class="btn" type="button" data-open-torrents>${icon("magnet")} Искать раздачи</button>
        </div>
      </div>`;
    panel.querySelector("[data-open-torrents]").addEventListener("click", () => {
      window.location.hash = "#/catalog?tab=torrents";
    });
    return (() => {})();
  }

  let { data, loading, error } = catalogState;
  if (data && data.sort !== catalogState.sort) data = null;
  if (data && (data.source || "tmdb") !== source) data = null;
  if (data && (data.query !== undefined && (data.query || "") !== catalogState.query.trim())) data = null;
  if (data && data.media_type && data.media_type !== mediaType) data = null;
  if (data && data.category && data.category !== category) data = null;

  panel.innerHTML = `
    <form class="catalog-bar" data-series-search-form role="search">
      <div class="input-group catalog-search">
        ${icon("search")}
        <input class="input" type="search" name="q" placeholder="${isMovie ? "Название фильма: «Мастер и Маргарита», «Дюна»…" : "Название сериала: «Мажор», «Слово пацана»…"}" value="${esc(catalogState.query)}" autocomplete="off" aria-label="${isMovie ? "Поиск фильмов в каталоге" : "Поиск сериалов в каталоге"}">
      </div>
      <div class="catalog-controls">
        <select class="select" name="sort" aria-label="Сортировка">
          <option value="popular" ${catalogState.sort === "popular" ? "selected" : ""}>По популярности</option>
          <option value="new" ${catalogState.sort === "new" ? "selected" : ""}>Новые</option>
          <option value="rating" ${catalogState.sort === "rating" ? "selected" : ""}>По рейтингу</option>
        </select>
        <button class="btn btn-primary" type="submit">${icon("search")} Найти</button>
      </div>
    </form>
    <div data-series-results></div>
    <div class="pagination" data-series-pagination hidden></div>`;

  const form = panel.querySelector("[data-series-search-form]");
  const results = panel.querySelector("[data-series-results]");
  const pagination = panel.querySelector("[data-series-pagination]");
  const input = form.querySelector('input[name="q"]');

  const rerenderCards = () => {
    if (!catalogState.data) return;
    results.innerHTML = cardsHtml(catalogState.data.results || [], catalogState.data.source);
  };

  const unbindCreated = on("subscription-created", rerenderCards);
  const unbindUpdated = on("subscription-updated", rerenderCards);
  cleanups.push(unbindCreated, unbindUpdated);
  cleanups.push(() => {
    catalogState.reqId += 1;
  });

  const doSearch = async ({ resetScroll = false } = {}) => {
    const reqId = ++catalogState.reqId;
    catalogState.loading = true;
    catalogState.error = null;
    renderSeriesResults(results, pagination, { loading: true, query: catalogState.query });
    try {
      const res = await api("/series/search", {
        query: {
          q: catalogState.query.trim(),
          page: catalogState.page,
          sort: catalogState.sort,
          source: catalogState.source,
          media_type: catalogState.mediaType,
          category: catalogState.category,
        },
      });
      if (reqId !== catalogState.reqId) return;
      catalogState.data = res;
      catalogState.loading = false;
      catalogState.data.query = catalogState.query.trim();
      catalogState.data.media_type = res.media_type || catalogState.mediaType;
      catalogState.data.category = res.category || catalogState.category;
      renderSeriesResults(results, pagination, { data: res });
      if (resetScroll) window.scrollTo({ top: 0, behavior: "smooth" });
    } catch (err) {
      if (reqId !== catalogState.reqId) return;
      catalogState.loading = false;
      catalogState.error = err;
      renderSeriesResults(results, pagination, { error: err });
    }
  };
  catalogState._search = doSearch;

  const debouncedLive = debounce(() => {
    if (!catalogState.query.trim()) {
      catalogState.page = 1;
      doSearch();
    }
  }, 400);

  input.addEventListener("input", () => {
    catalogState.query = input.value;
    catalogState.page = 1;
    if (input.value.trim().length === 0) debouncedLive();
  });
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    catalogState.query = input.value;
    catalogState.page = 1;
    doSearch({ resetScroll: true });
  });
  form.querySelector('select[name="sort"]').addEventListener("change", (event) => {
    catalogState.sort = event.target.value;
    catalogState.page = 1;
    doSearch({ resetScroll: true });
  });

  root.querySelectorAll("[data-catalog-category]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const next = btn.dataset.catalogCategory;
      if (!CATEGORIES.has(next) || next === catalogState.category) return;
      catalogState.category = next;
      catalogState.page = 1;
      catalogState.data = null;
      root.querySelectorAll("[data-catalog-category]").forEach((other) => {
        const active = other.dataset.catalogCategory === next;
        other.classList.toggle("btn-primary", active);
        other.classList.toggle("btn-ghost", !active);
        other.setAttribute("aria-pressed", String(active));
      });
      const titleEl = root.querySelector("[data-catalog-title]");
      if (titleEl) titleEl.textContent = catalogTitle(mediaType, next);
      renderSeriesResults(results, pagination, { loading: true, query: catalogState.query });
      doSearch({ resetScroll: true });
    });
  });

  root.querySelectorAll("[data-catalog-source]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const next = btn.dataset.catalogSource;
      if (!next || next === catalogState.source) return;
      catalogState.source = next;
      catalogState.page = 1;
      catalogState.data = null;
      const seriesTab = root.querySelector('[data-catalog-tab="series"]');
      const movieTab = root.querySelector('[data-catalog-tab="movie"]');
      if (seriesTab) seriesTab.innerHTML = `${icon("tv")} ${esc(catalogTabLabel("series", next))}`;
      if (movieTab) movieTab.innerHTML = `${icon("film")} ${esc(catalogTabLabel("movie", next))}`;
      root.querySelectorAll("[data-catalog-source]").forEach((other) => {
        const active = other.dataset.catalogSource === next;
        other.classList.toggle("btn-primary", active);
        other.classList.toggle("btn-ghost", !active);
        other.setAttribute("aria-pressed", String(active));
      });
      renderSeriesResults(results, pagination, { loading: true, query: catalogState.query });
      doSearch({ resetScroll: true });
    });
  });

  results.addEventListener("click", (event) => {
    const card = event.target.closest("[data-series-id]");
    if (card) {
      openSeriesDetail(
        Number(card.dataset.seriesId),
        card.dataset.seriesSource || "tmdb",
        card.dataset.seriesMedia || "series",
      );
    }
  });
  pagination.addEventListener("click", (event) => {
    const btn = event.target.closest("[data-page]");
    if (!btn || btn.disabled) return;
    catalogState.page = Number(btn.dataset.page);
    doSearch({ resetScroll: true });
  });

  if (!data) {
    doSearch();
  } else {
    renderSeriesResults(results, pagination, { data });
  }

  return () => {
    for (const fn of cleanups) {
      if (typeof fn === "function") fn();
    }
  };
}

function cardsHtml(items, source = null) {
  const tracked = trackedMap();
  if (!items.length) {
    const label = source ? providerLabel(source) : "Источник";
    const category = catalogState.category;
    const mediaType = catalogState.mediaType;
    const genitiveAdjective = { russian: "российских ", foreign: "иностранных ", all: "" }[category] ?? "";
    return `
      <div class="empty">
        <div class="empty-icon">${icon("search")}</div>
        <h3>Ничего не нашлось</h3>
        <p>${esc(label)} не нашёл ${esc(genitiveAdjective)}${esc(mediaNoun(mediaType, { genitive: true }))} по этому запросу. Попробуйте другое название, смените категорию или поищите раздачи.</p>
      </div>`;
  }
  return `<div class="series-grid">${items
    .map((item) => {
      const sourceKey = item.source || "tmdb";
      const seriesId = itemSourceId(item);
      const mediaType = item.media_type === "movie" ? "movie" : "series";
      const sub = tracked.get(`${sourceKey}:${mediaType}:${Number(seriesId)}`);
      const rating = Number(item.vote_average || 0);
      const isRussian = typeof item.is_russian === "boolean"
        ? item.is_russian
        : Boolean(item.origin_country?.includes("RU") || item.original_language === "ru");
      const meta = [item.year || "год неизвестен", isRussian ? "Россия" : "Зарубежное"].filter(Boolean).join(" · ");
      return `
        <button class="series-card" type="button" data-series-id="${Number(seriesId)}" data-series-source="${esc(sourceKey)}" data-series-media="${esc(mediaType)}" aria-label="${esc(item.title)}">
          <div class="poster">
            ${posterHtml(item.poster_path, item.title)}
            <div class="poster-badges">
              ${rating > 0 ? `<span class="rating-pill">${icon("star")} ${rating.toFixed(1)}</span>` : "<span></span>"}
              ${sub ? `<span class="poster-tracked" title="Уже в подписках">${icon("check")} В подписках</span>` : ""}
            </div>
          </div>
          <div class="series-card-body">
            <div class="series-card-title">${esc(item.title)}</div>
            <div class="series-card-meta">${esc(meta)}</div>
            <div class="series-card-overview text-clamp-2">${esc(item.overview || "Описание пока не заполнено.")}</div>
          </div>
        </button>`;
    })
    .join("")}</div>`;
}

function renderSeriesResults(results, pagination, { loading, data, error, query }) {
  if (loading) {
    results.innerHTML = `<div class="series-grid">${Array.from({ length: 12 })
      .map(
        () => `<div class="skeleton-card"><div class="skel skel-poster"></div><div class="skel-lines"><div class="skel" style="height:14px;width:85%"></div><div class="skel" style="height:11px;width:45%"></div><div class="skel" style="height:11px;width:95%"></div></div></div>`
      )
      .join("")}</div>`;
    pagination.hidden = true;
    return;
  }
  if (error) {
    results.innerHTML = `<div class="error-box">${icon("alert-circle")}<span>${esc(error.message || "Не удалось загрузить каталог")}</span></div>`;
    pagination.hidden = true;
    return;
  }
  if (!data) return;
  const items = data.results || [];
  const label = data.provider_label || providerLabel(data.source);
  const foundLabel = data.source === "kinopoisk" ? "Найдено в Кинопоиске" : `Найдено в ${label}`;
  const mediaType = data.media_type === "movie" ? "movie" : "series";
  const category = CATEGORIES.has(data.category) ? data.category : "russian";
  const queryText = String(data.query || "").trim();
  const heading = queryText
    ? foundLabel
    : `Популярные ${category === "all" ? "" : `${categoryAdjective(category)} `}${mediaNoun(mediaType)}`;
  results.innerHTML = `
    <div class="results-head">
      <span>${esc(heading.replace(/^./, (c) => c.toUpperCase()))}: <strong>${items.length}</strong> на странице</span>
      ${data.total_pages > 1 ? `<span>Страница ${data.page} из ${data.total_pages}</span>` : ""}
    </div>
    ${cardsHtml(items, data.source)}`;

  if (data.total_pages > 1) {
    pagination.hidden = false;
    pagination.innerHTML = `
      <button class="btn btn-sm" type="button" data-page="${data.page - 1}" ${data.page <= 1 ? "disabled" : ""}>${icon("chevron-left")} Назад</button>
      <span class="pagination-info">${data.page} / ${data.total_pages}</span>
      <button class="btn btn-sm" type="button" data-page="${data.page + 1}" ${data.page >= data.total_pages ? "disabled" : ""}>Вперёд ${icon("chevron-right")}</button>`;
  } else {
    pagination.hidden = true;
    pagination.innerHTML = "";
  }
}

/* ---------- torrents tab ---------- */

function renderTorrents(root, cleanups) {
  const initialQuery = torrentState.query || "";

  root.innerHTML = `
    <div class="page-head">
      <div>
        <div class="eyebrow">Раздачи</div>
        <h1>Поиск раздач</h1>
        <p>Прямой поиск по Rutor, MegaPeer, TorrentGalaxy, The Pirate Bay, RuTracker и подключённым источникам. Выберите выпуск и скачайте его в qBittorrent — с отслеживанием новых серий или разово.</p>
      </div>
    </div>

    <div class="panel" style="padding:18px;margin-bottom:20px">
      <div class="tabs" role="tablist" style="margin-bottom:16px">
        <button class="tab" type="button" data-catalog-tab="series">${icon("tv")} ${esc(catalogTabLabel("series", activeSource()))}</button>
        <button class="tab" type="button" data-catalog-tab="movie">${icon("film")} ${esc(catalogTabLabel("movie", activeSource()))}</button>
        <button class="tab active" type="button" data-catalog-tab="torrents">${icon("magnet")} Поиск раздач</button>
      </div>
      <form class="torrent-search-bar" data-torrent-form role="search">
        <div class="input-group">
          ${icon("search")}
          <input class="input" type="search" name="q" placeholder="Название сериала или фильма на трекерах: «Мажор», «Дюна»…" value="${esc(initialQuery)}" autocomplete="off" aria-label="Поиск раздач" required>
        </div>
        <button class="btn btn-primary" type="submit">${icon("search")} Найти раздачи</button>
      </form>
      <div class="torrent-filters">
        <span class="filter-label">Тип</span>
        <select class="select" name="mediaType" aria-label="Тип">
          <option value="">Все</option>
          <option value="series" ${torrentState.mediaType === "series" ? "selected" : ""}>Сериалы</option>
          <option value="movie" ${torrentState.mediaType === "movie" ? "selected" : ""}>Фильмы</option>
        </select>
        <span class="filter-label">Категория</span>
        <select class="select" name="category" aria-label="Категория">
          <option value="">Все</option>
          <option value="russian" ${torrentState.category === "russian" ? "selected" : ""}>Российские</option>
          <option value="foreign" ${torrentState.category === "foreign" ? "selected" : ""}>Иностранные</option>
        </select>
        <span class="filter-label">Контент</span>
        <select class="select" name="animation" aria-label="Мультфильмы и аниме">
          <option value="">Любой</option>
          <option value="true" ${torrentState.animation === "true" ? "selected" : ""}>Мультфильмы и аниме</option>
        </select>
        <span class="filter-label">Сезон</span>
        <select class="select" name="season" aria-label="Сезон">
          <option value="">Любой</option>
          ${Array.from({ length: 12 }, (_, i) => i + 1)
            .map((n) => `<option value="${n}" ${String(torrentState.season) === String(n) ? "selected" : ""}>${n}</option>`)
            .join("")}
        </select>
        <span class="filter-label">Качество</span>
        <select class="select" name="quality" aria-label="Качество">
          <option value="">Любое</option>
          ${["2160p", "1080p", "720p", "sd"]
            .map((q) => `<option value="${q}" ${torrentState.quality === q ? "selected" : ""}>${q === "sd" ? "SD" : q}</option>`)
            .join("")}
        </select>
        <span class="filter-label">Мин. сидов</span>
        <input class="input" type="number" name="minSeeders" min="0" max="10000" step="1" placeholder="0" value="${esc(torrentState.minSeeders)}" aria-label="Минимум сидеров">
        <button class="btn btn-ghost btn-sm" type="button" data-reset-filters>${icon("x")} Сбросить</button>
      </div>
    </div>

    <div data-torrent-results></div>`;

  root.querySelector('[data-catalog-tab="series"]').addEventListener("click", () => {
    window.location.hash = "#/catalog";
  });
  root.querySelector('[data-catalog-tab="movie"]').addEventListener("click", () => {
    window.location.hash = "#/catalog?tab=movies";
  });

  const form = root.querySelector("[data-torrent-form]");
  const results = root.querySelector("[data-torrent-results]");
  const mediaTypeSel = root.querySelector('select[name="mediaType"]');
  const categorySel = root.querySelector('select[name="category"]');
  const animationSel = root.querySelector('select[name="animation"]');
  const seasonSel = root.querySelector('select[name="season"]');
  const qualitySel = root.querySelector('select[name="quality"]');
  const seedersInput = root.querySelector('input[name="minSeeders"]');
  const input = form.querySelector('input[name="q"]');
  let debounceTimer = null;

  cleanups.push(() => {
    torrentState.reqId += 1;
    clearTimeout(debounceTimer);
  });

  const tracker = { timer: null };

  const rerenderResults = () => {
    if (!torrentState.searched) {
      renderTorrentPlaceholder(results);
      return;
    }
    renderTorrentsResults(results, {
      loading: torrentState.loading,
      data: torrentState.data,
      error: torrentState.error,
    });
  };

  const loadTorrents = async () => {
    const query = torrentState.query.trim();
    if (!query) {
      torrentState.searched = false;
      torrentState.data = null;
      renderTorrentPlaceholder(results);
      return;
    }
    const reqId = ++torrentState.reqId;
    torrentState.loading = true;
    torrentState.error = null;
    torrentState.searched = true;
    renderTorrentsResults(results, { loading: true });
    try {
      const res = await api("/torrents/search", {
        query: {
          q: query,
          media_type: torrentState.mediaType || undefined,
          category: torrentState.category || undefined,
          animation: torrentState.animation === "true" ? true : undefined,
          season: torrentState.season || undefined,
          quality: torrentState.quality || undefined,
          min_seeders: torrentState.minSeeders === "" ? undefined : torrentState.minSeeders,
        },
      });
      if (reqId !== torrentState.reqId) return;
      torrentState.data = res;
      torrentState.loading = false;
      renderTorrentsResults(results, { data: res });
    } catch (err) {
      if (reqId !== torrentState.reqId) return;
      torrentState.loading = false;
      torrentState.error = err;
      renderTorrentsResults(results, { error: err, query });
    }
  };

  const debouncedLoad = () => {
    clearTimeout(tracker.timer);
    tracker.timer = setTimeout(() => {
      if (torrentState.searched || torrentState.query.trim()) loadTorrents();
    }, 350);
  };

  const unbindSubs = [on("subscription-created", rerenderResults), on("subscription-updated", rerenderResults)];
  cleanups.push(...unbindSubs);

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    torrentState.query = input.value;
    if (!torrentState.query.trim()) {
      input.focus();
      toast("Введите название сериала или фильма для поиска", "info");
      return;
    }
    loadTorrents();
  });

  mediaTypeSel.addEventListener("change", () => {
    torrentState.mediaType = mediaTypeSel.value;
    if (torrentState.query.trim()) {
      torrentState.searched = true;
      loadTorrents();
    }
  });
  categorySel.addEventListener("change", () => {
    torrentState.category = categorySel.value;
    if (torrentState.query.trim()) {
      torrentState.searched = true;
      loadTorrents();
    }
  });
  animationSel.addEventListener("change", () => {
    torrentState.animation = animationSel.value;
    if (torrentState.query.trim()) {
      torrentState.searched = true;
      loadTorrents();
    }
  });
  seasonSel.addEventListener("change", () => {
    torrentState.season = seasonSel.value;
    if (torrentState.query.trim()) {
      torrentState.searched = true;
      loadTorrents();
    }
  });
  qualitySel.addEventListener("change", () => {
    torrentState.quality = qualitySel.value;
    if (torrentState.query.trim()) {
      torrentState.searched = true;
      loadTorrents();
    }
  });
  seedersInput.addEventListener("input", () => {
    torrentState.minSeeders = seedersInput.value.trim();
    if (torrentState.query.trim()) {
      torrentState.searched = true;
      debouncedLoad();
    }
  });
  root.querySelector("[data-reset-filters]").addEventListener("click", () => {
    mediaTypeSel.value = "";
    categorySel.value = "";
    animationSel.value = "";
    seasonSel.value = "";
    qualitySel.value = "";
    seedersInput.value = "";
    torrentState.mediaType = "";
    torrentState.category = "";
    torrentState.animation = "";
    torrentState.season = "";
    torrentState.quality = "";
    torrentState.minSeeders = "";
    if (torrentState.query.trim()) loadTorrents();
  });

  results.addEventListener("click", (event) => {
    const suggestion = event.target.closest("[data-suggestion]");
    if (suggestion) {
      input.value = suggestion.dataset.suggestion;
      torrentState.query = input.value;
      loadTorrents();
      return;
    }
    const grabBtn = event.target.closest("[data-grab-release]");
    if (grabBtn) {
      const release = (torrentState.data?.results || []).find((r) => r.id === grabBtn.dataset.grabRelease);
      if (!release) return;
      const manualMediaType = torrentState.mediaType === "movie" ? "movie" : "series";
      openSubscribeModal({
        series: {
          title: torrentState.query.trim(),
          search_query: torrentState.query.trim(),
          media_type: manualMediaType,
          is_animation: torrentState.animation === "true",
        },
        mediaType: manualMediaType,
        animation: torrentState.animation === "true",
        release,
        presetTitle: torrentState.query.trim(),
        presetQuery: torrentState.query.trim(),
        onDone: async () => {
          await refreshSubscriptions();
          rerenderResults();
        },
      });
      return;
    }
    const retry = event.target.closest("[data-retry]");
    if (retry) loadTorrents();
  });

  // initial state
  if (torrentState.searched) {
    if (torrentState.loading) loadTorrents();
    else renderTorrentsResults(results, { data: torrentState.data, error: torrentState.error });
  } else {
    renderTorrentPlaceholder(results);
  }
}

function renderTorrentPlaceholder(results) {
  results.innerHTML = `
    <div class="empty">
      <div class="empty-icon">${icon("magnet")}</div>
      <h3>Найдите раздачи сериала или фильма</h3>
      <p>Введите название так, как оно пишется на трекерах. По умолчанию поиск идёт по Rutor, MegaPeer, TorrentGalaxy и The Pirate Bay (российские и иностранные сериалы и фильмы, мультипликация), а также по RuTracker и Prowlarr, если они настроены.</p>
      <div class="chip-row" style="justify-content:center">
        ${SUGGESTIONS.map((s) => `<button class="chip" type="button" data-suggestion="${esc(s)}">${icon("search")} ${esc(s)}</button>`).join("")}
      </div>
    </div>`;
}

function renderTorrentsResults(container, { loading, data, error, query }) {
  if (loading) {
    container.innerHTML = `
      <div class="dl-list" aria-live="polite">
        ${[0, 1, 2, 3].map(() => `<div class="skel" style="height:98px;border-radius:16px"></div>`).join("")}
      </div>
      <div class="page-loading" style="min-height:80px"><div class="spinner"></div><span>Ищем раздачи на трекерах…</span></div>`;
    return;
  }
  if (error) {
    container.innerHTML = `
      <div class="error-box" style="margin-bottom:14px">${icon("alert-circle")}<span>${esc(error.message || "Поиск раздач завершился ошибкой")}</span></div>
      <button class="btn btn-sm" type="button" data-retry>${icon("refresh")} Повторить поиск</button>`;
    return;
  }
  if (!data) return;
  const results = data.results || [];
  const sets = downloadedSets();
  const summary = providersSummary(data.providers);
  const filtersActive = catalogStateFilter();

  container.innerHTML = `
    ${warningsHtml(data.warnings)}
    <div class="results-head">
      <span>По запросу «<strong>${esc(data.query || query || "")}</strong>» найдено раздач: <strong>${results.length}</strong>${summary ? ` · ${esc(summary)}` : ""}${filtersActive ? " · с учётом фильтров" : ""}</span>
      ${results.length ? `<span>Сортировка: качество, сиды, свежесть</span>` : ""}
    </div>
    ${results.length
      ? `<div class="torrent-list">${results.map((r) => `<div data-torrent-id="${esc(r.id)}">${torrentRowHtml(r, sets)}</div>`).join("")}</div>`
      : `<div class="empty">
          <div class="empty-icon">${icon("search")}</div>
          <h3>Подходящих раздач нет</h3>
          <p>${filtersActive ? "Попробуйте снять фильтры по типу, категории, контенту, сезону, качеству или сидерам." : "Проверьте написание названия — на трекерах сериал или фильм может называться иначе. Например, без приставки или с латинским названием."}</p>
        </div>`}`;
}

function catalogStateFilter() {
  return Boolean(
    torrentState.mediaType ||
      torrentState.category ||
      torrentState.animation ||
      torrentState.season ||
      torrentState.quality ||
      torrentState.minSeeders
  );
}
