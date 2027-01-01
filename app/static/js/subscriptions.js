/* СериалХаб — экран «Мои сериалы» (подписки и прогресс загрузок) */

import {
  api,
  confirmDialog,
  describeAirDate,
  downloadBadge,
  esc,
  formatDate,
  formatDateTime,
  icon,
  patchKeyed,
  pluralRu,
  posterHtml,
  qualityBadge,
  relativeTime,
  seasonsLabel,
  setLoading,
  toast,
} from "./core.js?v=1.6.3";
import {
  emit,
  on,
  refreshStats,
  refreshStatus,
  refreshSubscriptions,
  runCheckAll,
  state,
} from "./store.js?v=1.6.3";
import { downloadCardHtml } from "./overview.js?v=1.6.3";
import { openSubscribeModal } from "./subscribe.js?v=1.6.3";

export function registerSubscriptions(register) {
  register("subscriptions", {
    title: "Мои сериалы и фильмы",
    nav: "subscriptions",
    render: renderSubscriptions,
  });
}

let filter = "all";

function localToday() {
  const d = new Date();
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

function airedCountOf(sub) {
  const meta = sub.metadata || {};
  const airdates = meta.season_episode_airdates || {};
  const counts = meta.season_episode_counts || {};
  const seasons = (sub.seasons || []).map(Number);
  const today = localToday();
  let total = 0;
  let hasInfo = false;
  for (const [season, list] of Object.entries(airdates)) {
    if (seasons.length && !seasons.includes(Number(season))) continue;
    if (!Array.isArray(list) || !list.length) continue;
    const dated = list.filter((d) => Boolean(d));
    if (!dated.length) continue;
    hasInfo = true;
    total += dated.filter((d) => d <= today).length;
  }
  if (!hasInfo) {
    for (const [season, count] of Object.entries(counts)) {
      if (seasons.length && !seasons.includes(Number(season))) continue;
      total += Number(count || 0);
    }
  }
  return total;
}

function filterSubs(items) {
  switch (filter) {
    case "active": return items.filter((s) => s.monitored && s.last_status !== "error");
    case "paused": return items.filter((s) => !s.monitored);
    case "error": return items.filter((s) => s.last_status === "error");
    default: return items;
  }
}

function nextEpisodeHtml(sub) {
  const ep = sub.next_episode;
  if (!ep) return "";
  const today = localToday();
  const hasDate = Boolean(ep.air_date);
  const isToday = hasDate && ep.air_date === today;
  const label = hasDate ? describeAirDate(ep.air_date) : "дата уточняется";
  const dateSuffix = hasDate ? ` <span class="muted">(${esc(formatDate(ep.air_date, { short: true }))})</span>` : "";
  return `
    <div class="sub-next ${isToday ? "is-today" : ""}">
      ${icon("calendar")}
      <span>Следующая серия: <strong>С${esc(ep.season_number)}E${esc(String(ep.episode_number).padStart(2, "0"))}</strong>${ep.name ? ` — ${esc(ep.name)}` : ""} · ${esc(label)}${dateSuffix}</span>
    </div>`;
}

function subCardHtml(sub) {
  const isMovie = (sub.media_type || "series") === "movie";
  const downloads = sub.downloads || [];
  const aired = isMovie ? 0 : airedCountOf(sub);
  const covered = Number(sub.covered_episodes || 0);
  let pct = aired > 0 ? Math.min(100, Math.round((covered / aired) * 100)) : 0;
  const checked = sub.last_checked_at ? `Проверено ${relativeTime(sub.last_checked_at)}` : "Ещё не проверялось";
  const nextCheck = sub.monitored && sub.next_check_at ? `следующая проверка ${relativeTime(sub.next_check_at)}` : "автопроверки выключены";
  const isError = sub.last_status === "error";
  const note = sub.last_error;

  const chips = [
    `<span class="sub-chip">${icon(isMovie ? "film" : "tv")} ${esc(isMovie ? "Фильм" : seasonsLabel(sub.seasons))}</span>`,
    `<span class="sub-chip">${icon("clock")} ${esc(checked)}</span>`,
    `<span class="sub-chip">${icon("refresh")} ${esc(nextCheck)}</span>`,
  ];
  if (sub.status_label) chips.push(`<span class="sub-chip">${icon("activity")} ${esc(sub.status_label)}</span>`);

  const metaSource = sub.metadata_source === "kinopoisk" || (!sub.metadata_source && sub.kinopoisk_id && !sub.tmdb_id) ? "kinopoisk" : "tmdb";
  const metaId = metaSource === "kinopoisk"
    ? (sub.kinopoisk_id ? `Кинопоиск #${esc(sub.kinopoisk_id)}` : null)
    : (sub.tmdb_id ? `TMDB #${esc(sub.tmdb_id)}` : null);
  let progressLabel;
  if (isMovie) {
    const completedMovie = downloads.some((d) => d.status === "completed");
    const latestMovie = downloads
      .slice()
      .sort((a, b) => String(b.added_at || "").localeCompare(String(a.added_at || "")))[0];
    if (completedMovie) {
      pct = 100;
      progressLabel = "Фильм скачан и готов для Jellyfin";
    } else if (latestMovie) {
      pct = Math.max(1, Math.round((Number(latestMovie.progress) || 0) * 100));
      progressLabel = `Загрузка фильма: <strong>${pct}%</strong>`;
    } else if (sub.movie_downloaded) {
      pct = 100;
      progressLabel = "Раздача фильма добавлена в загрузки";
    } else {
      pct = 0;
      progressLabel = "Раздача фильма ещё не найдена";
    }
  } else {
    progressLabel = aired > 0
      ? `Покрыто <strong>${covered}</strong> из <strong>${aired}</strong> ${pluralRu(aired, "вышедшей серии", "вышедших серий", "вышедших серий")}`
      : `Скачано серий: <strong>${covered}</strong>${metaId ? " · данные о сериях появятся после проверки источника метаданных" : ""}`;
  }
  const jf = sub.jellyfin || null;
  const jfConfigured = Boolean(state.status?.jellyfin?.configured);
  const jfChip = jf
    ? `<span class="sub-chip" title="${esc(jf.ok ? `Метаданные применены ${formatDateTime(jf.applied_at)}${jf.warnings?.length ? ` · ${jf.warnings.join("; ")}` : ""}` : (jf.error || "Ошибка Jellyfin"))}">${icon(jf.ok ? "check" : "alert-triangle")} Jellyfin${jf.ok ? " · применено" : " · ошибка"}</span>`
    : "";

  return `
    <div class="sub-card ${isError ? "is-error" : ""}">
      <div class="sub-poster">${posterHtml(sub.poster_path, sub.title)}</div>
      <div class="sub-main">
        <div class="sub-head">
          <div class="sub-title-wrap">
            <h2 class="sub-title">${esc(sub.title)}</h2>
            <div class="sub-sub">
              ${sub.year ? `<span>${esc(sub.year)}</span>` : ""}
              ${metaId ? `<span>· ${esc(metaId)}</span>` : `<span>· ручной поиск: «${esc(sub.search_query)}»</span>`}
              <span>· добавлен ${esc(formatDate(sub.created_at, { short: true }))}</span>
            </div>
          </div>
          <div class="sub-actions">
            <button class="btn btn-sm btn-soft" type="button" data-action="check" data-id="${esc(sub.id)}" title="${isMovie ? "Проверить наличие раздачи сейчас" : "Проверить новые серии сейчас"}">${icon("refresh")} Проверить</button>
            <button class="btn btn-sm" type="button" data-action="edit" data-id="${esc(sub.id)}" title="${isMovie ? "Изменить качество и сидеров" : "Изменить сезоны, качество и сидеров"}">${icon("sliders")} Настроить</button>
            <button class="btn btn-sm" type="button" data-action="toggle" data-id="${esc(sub.id)}" title="${sub.monitored ? "Приостановить автопроверки" : "Возобновить автопроверки"}">${icon(sub.monitored ? "pause" : "play")} ${sub.monitored ? "Пауза" : "Включить"}</button>
            ${jfConfigured ? `<button class="btn btn-sm" type="button" data-action="jellyfin" data-id="${esc(sub.id)}" title="Проставить название, постер, год и описание в Jellyfin">${icon("tv")} Jellyfin</button>` : ""}
            <button class="icon-btn" type="button" data-action="delete" data-id="${esc(sub.id)}" title="Удалить подписку" aria-label="Удалить подписку">${icon("trash")}</button>
          </div>
        </div>

        <div class="sub-chips">
          ${qualityBadge(sub.quality, sub.quality_label)}
          <span class="sub-chip">${icon("users")} сидов от ${Number(sub.min_seeders || 0)}</span>
          ${chips.join("")}
          ${jfChip}
        </div>

        <div class="sub-progress-row">
          <div class="sub-progress-top">
            <span>${progressLabel}</span>
            <span>${sub.monitored ? `<span class="badge badge-green">${icon("bell")} Следим</span>` : `<span class="badge">${icon("bell-off")} На паузе</span>`}</span>
          </div>
          <div class="progress progress-lg"><div class="progress-bar ${pct >= 100 ? "is-done" : ""}" style="width:${pct}%"></div></div>
        </div>

        ${isMovie ? "" : nextEpisodeHtml(sub)}

        ${note
          ? `<div class="sub-error ${isError ? "" : "is-warn"}">${icon(isError ? "alert-circle" : "alert-triangle")}<span>${esc(note)}</span></div>`
          : ""}

        ${downloads.length
          ? `<div class="sub-downloads">
              <div class="sub-downloads-label">Загрузки · ${downloads.length}</div>
              ${downloads.map((dl) => downloadCardHtml(dl)).join("")}
            </div>`
          : `<div class="dl-empty small">Загрузок по этой подписке пока нет.${sub.monitored ? (isMovie ? " Нажмите «Проверить», чтобы найти раздачу фильма." : " Нажмите «Проверить», чтобы найти вышедшие серии.") : ""}</div>`}
      </div>
    </div>`;
}

function emptyStateHtml() {
  return `
    <div class="empty">
      <div class="empty-icon">${icon("tv")}</div>
      <h3>Пока нет подписок</h3>
      <p>Найдите сериал или фильм в каталоге либо через поиск раздач и нажмите «Отслеживать». СериалХаб скачает вышедшие серии и фильмы, а новые серии будет автоматически добавлять.</p>
      <div class="form-actions" style="justify-content:center">
        <a class="btn btn-primary" href="#/catalog">${icon("tv")} Открыть каталог</a>
        <a class="btn" href="#/catalog?tab=torrents">${icon("magnet")} Искать раздачи</a>
      </div>
    </div>`;
}

async function renderSubscriptions(root) {
  if (!state.subscriptions) await refreshSubscriptions();
  let alive = true;

  root.innerHTML = `
    <div class="page-head">
      <div>
        <div class="eyebrow">Библиотека</div>
        <h1>Мои сериалы и фильмы</h1>
        <p>Подписки проверяются автоматически. Здесь видно, какие серии и фильмы уже скачаны, что происходит в qBittorrent и когда выйдет следующая серия.</p>
      </div>
      <div class="page-head-actions">
        <button class="btn" type="button" data-refresh-list>${icon("refresh")} Обновить</button>
        <button class="btn btn-primary" type="button" data-check-all>${icon("zap")} Проверить все</button>
      </div>
    </div>

    <div class="subs-toolbar">
      <div class="chip-row" data-filters></div>
      <span class="small muted" data-summary></span>
    </div>

    <div data-subs-list></div>`;

  const listEl = root.querySelector("[data-subs-list]");
  const filtersEl = root.querySelector("[data-filters]");
  const summaryEl = root.querySelector("[data-summary]");

  const paint = () => {
    if (!alive) return;
    const items = state.subscriptions?.items || [];
    const counts = {
      all: items.length,
      active: items.filter((s) => s.monitored && s.last_status !== "error").length,
      paused: items.filter((s) => !s.monitored).length,
      error: items.filter((s) => s.last_status === "error").length,
    };
    const filterDefs = [
      ["all", "Все"],
      ["active", "Активные"],
      ["paused", "На паузе"],
      ["error", "С ошибкой"],
    ];
    filtersEl.innerHTML = filterDefs
      .map(
        ([key, label]) =>
          `<button class="chip ${filter === key ? "active" : ""}" type="button" data-filter="${key}">${label} <span class="chip-count">${counts[key]}</span></button>`
      )
      .join("");
    filtersEl.hidden = items.length === 0;

    const visible = filterSubs(items);
    summaryEl.textContent = items.length
      ? `Показано ${visible.length} из ${items.length} · скачивается сейчас: ${items.reduce((n, s) => n + (s.downloads || []).filter((d) => ["downloading", "pending", "moving"].includes(d.status)).length, 0)}`
      : "";

    if (!items.length) {
      listEl.innerHTML = emptyStateHtml();
      return;
    }
    let container = listEl.querySelector("[data-cards]");
    if (!container) {
      listEl.innerHTML = `<div class="subs-list" data-cards></div>`;
      container = listEl.querySelector("[data-cards]");
    }
    if (!visible.length) {
      if (container) container.remove();
      if (!listEl.querySelector("[data-filter-empty]")) {
        listEl.insertAdjacentHTML(
          "beforeend",
          `<div class="empty" data-filter-empty style="padding:34px 20px"><div class="empty-icon">${icon("filter")}</div><h3>Здесь пусто</h3><p>В этой категории нет подписок. Переключите фильтр, чтобы увидеть остальные.</p></div>`
        );
      }
      return;
    }
    const existingEmpty = listEl.querySelector("[data-filter-empty]");
    if (existingEmpty) existingEmpty.remove();
    if (!container.isConnected) listEl.prepend(container);
    patchKeyed(container, visible, {
      key: (sub) => sub.id,
      html: (sub) => subCardHtml(sub),
    });
  };

  const findSub = (id) => (state.subscriptions?.items || []).find((s) => s.id === Number(id));

  filtersEl.addEventListener("click", (event) => {
    const chip = event.target.closest("[data-filter]");
    if (!chip) return;
    filter = chip.dataset.filter;
    paint();
  });

  root.querySelector("[data-check-all]").addEventListener("click", async (event) => {
    const btn = event.currentTarget;
    await runCheckAll(btn);
  });

  const doRefresh = async (btn) => {
    setLoading(btn, true);
    try {
      await Promise.all([refreshSubscriptions(), refreshStats(), refreshStatus()]);
      toast("Список подписок обновлён", "success", 2600);
    } finally {
      setLoading(btn, false);
    }
  };
  root.querySelector("[data-refresh-list]").addEventListener("click", (event) => doRefresh(event.currentTarget));

  listEl.addEventListener("click", async (event) => {
    const control = event.target.closest("[data-action]");
    if (!control) return;
    const id = Number(control.dataset.id);
    const sub = findSub(id);
    if (!sub) return;
    const action = control.dataset.action;

    if (action === "check") {
      setLoading(control, true, "Проверяем…");
      try {
        const result = await api(`/subscriptions/${id}/check`, { method: "POST" });
        const check = result.check || {};
        if (check.status === "error") {
          toast(`Проверка не удалась: ${check.message || "неизвестная ошибка"}`, "error", 6500);
        } else if (check.grabbed?.length) {
          toast(`«${sub.title}»: добавлено новых раздач — ${check.grabbed.length}`, "success", 5500);
        } else if ((sub.media_type || "series") === "movie") {
          toast(`«${sub.title}»: раздача фильма не найдена`, "info", 4200);
        } else {
          toast(`«${sub.title}»: новых серий не найдено`, "info", 4200);
        }
        await Promise.all([refreshSubscriptions(), refreshStats(), refreshStatus()]);
        emit("refresh");
      } catch (err) {
        toast(err.message || "Не удалось проверить подписку", "error", 6500);
        setLoading(control, false);
      }
      return;
    }

    if (action === "edit") {
      openSubscribeModal({ existing: sub });
      return;
    }

    if (action === "jellyfin") {
      setLoading(control, true, "Применяем…");
      try {
        const res = await api(`/subscriptions/${id}/jellyfin`, { method: "POST" });
        const jf = res.jellyfin || {};
        if (jf.ok) {
          const extras = [jf.poster ? "постер" : null, jf.found > 1 ? `карточек: ${jf.found}` : null].filter(Boolean).join(", ");
          toast(`«${sub.title}»: метаданные применены в Jellyfin${extras ? ` (${extras})` : ""}`, "success", 5500);
        } else {
          toast(jf.error || "Не удалось применить метаданные в Jellyfin", "error", 7000);
        }
        await Promise.all([refreshSubscriptions(), refreshStatus()]);
        emit("refresh");
      } catch (err) {
        toast(err.message || "Не удалось применить метаданные в Jellyfin", "error", 7000);
      } finally {
        setLoading(control, false);
      }
      return;
    }

    if (action === "toggle") {
      setLoading(control, true);
      try {
        await api(`/subscriptions/${id}`, { method: "PATCH", body: { monitored: !sub.monitored } });
        await refreshSubscriptions();
        emit("refresh");
        toast(sub.monitored ? `Автопроверки для «${sub.title}» приостановлены` : `Автопроверки для «${sub.title}» возобновлены`, "success", 3600);
      } catch (err) {
        toast(err.message || "Не удалось изменить подписку", "error", 5500);
        setLoading(control, false);
      }
      return;
    }

    if (action === "delete") {
      const ok = await confirmDialog({
        title: `Удалить «${sub.title}»?`,
        text: "Подписка и её история загрузок в СериалХаб будут удалены. Раздачи в qBittorrent останутся нетронутыми.",
        confirmText: "Удалить подписку",
        danger: true,
        iconName: "trash",
      });
      if (!ok) return;
      setLoading(control, true);
      try {
        await api(`/subscriptions/${id}`, { method: "DELETE" });
        toast(`Подписка «${sub.title}» удалена`, "success", 3600);
        await Promise.all([refreshSubscriptions(), refreshStats()]);
        emit("refresh");
      } catch (err) {
        toast(err.message || "Не удалось удалить подписку", "error", 5500);
        setLoading(control, false);
      }
    }
  });

  const offSubs = on("subscriptions", paint);
  const offStats = on("stats", paint);

  paint();

  return () => {
    alive = false;
    offSubs();
    offStats();
  };
}
