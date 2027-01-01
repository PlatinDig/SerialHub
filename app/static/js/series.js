/* СериалХаб — карточка сериала или фильма (детали TMDB / Кинопоиска + раздачи + сезоны) */

import {
  api,
  backdropHtml,
  describeAirDate,
  esc,
  formatBytes,
  formatDate,
  icon,
  openModal,
  parsedSummary,
  pluralRu,
  posterHtml,
  qualityBadge,
  safeHttpUrl,
  toast,
} from "./core.js?v=1.6.5";
import { emit, refreshSubscriptions, state } from "./store.js?v=1.6.5";
import { openSubscribeModal } from "./subscribe.js?v=1.6.5";

function localToday() {
  const d = new Date();
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

function seedersClass(n) {
  if (n <= 0) return "seeders-zero";
  if (n < 3) return "seeders-low";
  return "seeders-strong";
}

function subSource(sub) {
  if (sub.metadata_source === "kinopoisk" || sub.metadata_source === "tmdb") return sub.metadata_source;
  return sub.kinopoisk_id && !sub.tmdb_id ? "kinopoisk" : "tmdb";
}

function trackedSubFor(source, seriesId, mediaType = "series") {
  const key = source === "kinopoisk" ? "kinopoisk" : "tmdb";
  const field = key === "kinopoisk" ? "kinopoisk_id" : "tmdb_id";
  const wantedType = mediaType === "movie" ? "movie" : "series";
  return (
    (state.subscriptions?.items || []).find(
      (s) =>
        subSource(s) === key &&
        (s.media_type || "series") === wantedType &&
        Number(s[field]) === Number(seriesId)
    ) || null
  );
}

function formatRuntime(minutes) {
  const value = Number(minutes);
  if (!Number.isFinite(value) || value <= 0) return "";
  const hours = Math.floor(value / 60);
  const mins = Math.round(value % 60);
  if (hours && mins) return `${hours} ч ${mins} мин`;
  if (hours) return `${hours} ч`;
  return `${mins} мин`;
}

function episodeItemHtml(ep, today) {
  const future = Boolean(ep.air_date && ep.air_date > today);
  const dateLabel = ep.air_date ? formatDate(ep.air_date, { short: true }) : "дата уточняется";
  return `
    <div class="episode-item ${future ? "is-future" : "is-aired"}">
      <div class="episode-top"><span>Серия ${esc(ep.episode_number)}</span><span>${esc(dateLabel)}</span></div>
      <div class="episode-name" title="${esc(ep.name || "")}">${esc(ep.name || "Без названия")}</div>
    </div>`;
}

export function openSeriesDetail(seriesId, source = "tmdb", mediaType = "series") {
  const metaSource = source === "kinopoisk" ? "kinopoisk" : "tmdb";
  const metaMediaType = mediaType === "movie" ? "movie" : "series";
  const isMovie = metaMediaType === "movie";
  const entry = openModal({
    size: "modal-xl",
    label: isMovie ? "Фильм" : "Сериал",
    html: `
      <button class="icon-btn detail-close" type="button" data-close-modal aria-label="Закрыть">${icon("x")}</button>
      <div data-detail-root>
        <div class="detail-hero">
          <div class="skel" style="width:150px;aspect-ratio:2/3;border-radius:16px;flex:none"></div>
          <div class="detail-info" style="display:flex;flex-direction:column;gap:10px">
            <div class="skel" style="height:26px;width:60%"></div>
            <div class="skel" style="height:14px;width:35%"></div>
            <div class="skel" style="height:14px;width:90%"></div>
            <div class="skel" style="height:14px;width:80%"></div>
            <div class="skel" style="height:14px;width:50%"></div>
          </div>
        </div>
        <div class="detail-body"><div class="page-loading" style="min-height:160px"><div class="spinner"></div><span>Загружаем данные ${isMovie ? "фильма" : "сериала"}…</span></div></div>
      </div>`,
    onMount({ modal, close }) {
      const root = modal.querySelector("[data-detail-root]");
      let details = null;
      let selectedSeason = null;
      let releasesData = null;

      const detailMediaType = () =>
        (details?.media_type || metaMediaType) === "movie" ? "movie" : "series";

      const subFor = () =>
        trackedSubFor(details?.source || metaSource, details?.source_id ?? seriesId, detailMediaType());

      const syncTracked = () => {
        if (!details) return;
        const sub = subFor();
        const btn = root.querySelector("[data-track-btn]");
        if (!btn) return;
        const noun = detailMediaType() === "movie" ? "фильм" : "сериал";
        if (sub) {
          btn.className = "btn btn-success";
          btn.innerHTML = `${icon("check")} ${sub.monitored ? "Уже отслеживается" : "Подписка приостановлена"} · настроить`;
          btn.dataset.mode = "edit";
          btn.dataset.subId = String(sub.id);
        } else {
          btn.className = "btn btn-primary";
          btn.innerHTML = `${icon("bell")} Отслеживать ${noun}`;
          btn.dataset.mode = "create";
          delete btn.dataset.subId;
        }
      };

      const renderEpisodes = () => {
        const wrap = root.querySelector("[data-episodes-wrap]");
        const seasonInfo = (details.seasons || []).find((s) => Number(s.season_number) === Number(selectedSeason));
        if (!wrap || !seasonInfo) return;
        const episodes = seasonInfo.episodes || [];
        const today = localToday();
        const dated = episodes.filter((ep) => Boolean(ep.air_date));
        const airedCount = dated.filter((ep) => ep.air_date <= today).length;
        const episodesSummary = dated.length
          ? `Вышло серий: ${airedCount} из ${episodes.length}`
          : `Серий: ${episodes.length}`;
        wrap.innerHTML = episodes.length
          ? `<div class="episode-list">${episodes.map((ep) => episodeItemHtml(ep, today)).join("")}</div>
             <div class="field-hint" style="margin-top:10px">${episodesSummary}${seasonInfo.air_date ? ` · премьера ${esc(formatDate(seasonInfo.air_date, { short: true }))}` : ""}</div>`
          : `<div class="field-hint">${esc(seasonInfo.overview || "Список серий этого сезона пока недоступен.")}</div>`;
        root.querySelectorAll("[data-series-season]").forEach((chip) => {
          chip.classList.toggle("active", Number(chip.dataset.seriesSeason) === Number(selectedSeason));
        });
      };

      const renderTrackedNote = (sub) => {
        const box = root.querySelector("[data-tracked-note]");
        if (!box) return;
        if (sub) {
          box.hidden = false;
          if ((sub.media_type || detailMediaType()) === "movie") {
            const stateText = sub.movie_downloaded ? "раздача фильма добавлена в загрузки" : "раздача фильма пока не найдена";
            box.innerHTML = `${icon("check-circle")}<span>В подписках: фильм · ${esc(stateText)}</span>`;
          } else {
            const nextDate = sub.next_episode
              ? ` · следующая серия ${sub.next_episode.air_date ? esc(formatDate(sub.next_episode.air_date, { short: true })) : "дата уточняется"}`
              : "";
            box.innerHTML = `${icon("check-circle")}<span>В подписках: ${esc(pluralLabel(sub))} · скачано серий: ${Number(sub.covered_episodes || 0)}${nextDate}</span>`;
          }
        } else {
          box.hidden = true;
          box.innerHTML = "";
        }
      };

      const pluralLabel = (sub) => {
        const seasons = sub.seasons || [];
        if (!seasons.length) return "все сезоны";
        if (seasons.length === 1) return `сезон ${seasons[0]}`;
        return `сезоны ${seasons.join(", ")}`;
      };

      const renderDetails = () => {
        const d = details;
        const dSource = d.source || metaSource;
        const dId = d.source_id ?? seriesId;
        const dIsMovie = (d.media_type || metaMediaType) === "movie";
        const noun = dIsMovie ? "фильм" : "сериал";
        const externalLink = dSource === "kinopoisk"
          ? `<a class="btn btn-ghost" href="https://www.kinopoisk.ru/${dIsMovie ? "film" : "series"}/${Number(dId)}/" target="_blank" rel="noopener noreferrer">${icon("external")} Кинопоиск</a>`
          : `<a class="btn btn-ghost" href="https://www.themoviedb.org/${dIsMovie ? "movie" : "tv"}/${Number(dId)}?language=ru-RU" target="_blank" rel="noopener noreferrer">${icon("external")} TMDB</a>`;
        const backdrop = backdropHtml(d.backdrop_path, "w1280");
        const seasons = (d.seasons || []).slice().sort((a, b) => Number(a.season_number) - Number(b.season_number));
        const facts = [];
        if (d.year) facts.push(`<span class="badge">${esc(d.year)}</span>`);
        if (d.status_label) facts.push(`<span class="badge badge-blue">${esc(d.status_label)}</span>`);
        if (dIsMovie) {
          const runtime = formatRuntime(d.runtime);
          if (runtime) facts.push(`<span class="badge">${esc(runtime)}</span>`);
        } else {
          if (d.number_of_seasons) facts.push(`<span class="badge">${esc(d.number_of_seasons)} ${pluralRu(d.number_of_seasons, "сезон", "сезона", "сезонов")}</span>`);
          if (d.number_of_episodes) facts.push(`<span class="badge">${esc(d.number_of_episodes)} ${pluralRu(d.number_of_episodes, "серия", "серии", "серий")}</span>`);
        }
        if (d.vote_average) facts.push(`<span class="badge badge-amber">${icon("star")} ${Number(d.vote_average).toFixed(1)}</span>`);
        (d.genres || []).slice(0, 4).forEach((g) => facts.push(`<span class="badge">${esc(g)}</span>`));

        const nextEp = d.next_episode_to_air;
        const nextAirLabel = nextEp?.air_date ? describeAirDate(nextEp.air_date) : "дата уточняется";
        const nextLine = !dIsMovie && nextEp
          ? `<div class="sub-next ${nextEp.air_date === localToday() ? "is-today" : ""}" style="margin-bottom:14px">${icon("calendar")}<span>Следующая серия: <strong>С${esc(nextEp.season_number)}E${esc(String(nextEp.episode_number).padStart(2, "0"))}</strong>${nextEp.name ? ` — ${esc(nextEp.name)}` : ""} · ${esc(nextAirLabel)}${nextEp.air_date ? ` (${esc(formatDate(nextEp.air_date, { short: true }))})` : ""}</span></div>`
          : "";

        const seasonsSection = dIsMovie
          ? ""
          : `<section>
              <div class="detail-section-head">
                <h3>Сезоны и серии</h3>
                <span class="muted">${seasons.length ? `Сезонов: ${seasons.length}` : ""}</span>
              </div>
              ${seasons.length
                ? `<div class="season-chips" style="margin-bottom:14px">${seasons
                    .map(
                      (s) =>
                        `<button type="button" class="season-chip" data-series-season="${Number(s.season_number)}">Сезон ${Number(s.season_number)}${s.episode_count ? ` <small>${Number(s.episode_count)}</small>` : ""}</button>`
                    )
                    .join("")}</div>
                   <div data-episodes-wrap></div>`
                : `<div class="field-hint">Информация о сезонах пока недоступна.</div>`}
            </section>`;

        root.innerHTML = `
          <div class="detail-hero">
            ${backdrop}
            <div class="detail-poster">${posterHtml(d.poster_path, d.title)}</div>
            <div class="detail-info">
              <h2>${esc(d.title)}</h2>
              ${d.original_title && d.original_title !== d.title ? `<div class="detail-original">${esc(d.original_title)}${d.networks?.length ? ` · ${esc(d.networks.join(", "))}` : ""}</div>` : d.networks?.length ? `<div class="detail-original">${esc(d.networks.join(", "))}</div>` : ""}
              <div class="detail-facts">${facts.join("")}</div>
              <p class="detail-overview">${esc(d.overview || "Описание пока не заполнено на русском языке.")}</p>
              <div class="hero-actions">
                <button class="btn btn-primary" type="button" data-track-btn data-mode="create">${icon("bell")} Отслеживать ${noun}</button>
                ${externalLink}
              </div>
              <div class="info-box" data-tracked-note hidden style="margin-top:14px;padding:10px 12px;font-size:12.5px"></div>
            </div>
          </div>
          <div class="detail-body">
            ${nextLine}
            ${seasonsSection}
            <section>
              <div class="detail-section-head">
                <h3>Раздачи на трекерах</h3>
                <span class="muted" data-releases-meta>Ищем подходящие раздачи…</span>
              </div>
              <div data-releases-wrap>
                <div class="dl-list">
                  ${[0, 1, 2].map(() => `<div class="skel" style="height:82px;border-radius:16px"></div>`).join("")}
                </div>
              </div>
            </section>
          </div>`;

        selectedSeason = seasons.length ? Number(seasons[seasons.length - 1].season_number) : null;
        renderEpisodes();
        syncTracked();
        renderTrackedNote(subFor());

        root.querySelectorAll("[data-series-season]").forEach((chip) => {
          chip.addEventListener("click", () => {
            selectedSeason = Number(chip.dataset.seriesSeason);
            renderEpisodes();
          });
        });

        root.querySelector("[data-track-btn]").addEventListener("click", () => {
          const sub = subFor();
          openSubscribeModal({
            series: d,
            existing: sub,
            onDone: async () => {
              await refreshSubscriptions();
              syncTracked();
              renderTrackedNote(subFor());
              if (releasesData) renderReleases(releasesData);
            },
          });
        });
      };

      const renderReleases = (data, error) => {
        const wrap = root.querySelector("[data-releases-wrap]");
        const meta = root.querySelector("[data-releases-meta]");
        if (!wrap) return;
        if (error) {
          if (meta) meta.textContent = "";
          wrap.innerHTML = `<div class="error-box">${icon("alert-circle")}<span>${esc(error.message || "Не удалось загрузить раздачи")}</span></div>`;
          return;
        }
        const releases = data?.results || [];
        const downloads = subFor()?.downloads || [];
        const downloadedIds = new Set(downloads.map((x) => x.release_id));
        const downloadedHashes = new Set(downloads.map((x) => (x.info_hash || "").toLowerCase()).filter(Boolean));
        const warnings = data?.warnings || [];

        if (meta) {
          const names = { rutor: "Rutor", rutracker: "RuTracker", megapeer: "MegaPeer", torrentgalaxy: "TorrentGalaxy", piratebay: "The Pirate Bay", prowlarr: "Prowlarr" };
          const parts = Object.entries(data?.providers || {}).map(([name, info]) => `${names[name] || name}: ${info.ok ? info.count : "ошибка"}`);
          meta.textContent = releases.length ? `Подходящих раздач: ${releases.length}${parts.length ? ` · ${parts.join(" · ")}` : ""}` : "";
        }

        const warningsHtml = warnings.length
          ? `<div class="warn-box" style="margin-bottom:12px">${icon("alert-triangle")}<span>${warnings.map((w) => esc(w.message)).join("<br>")}</span></div>`
          : "";

        if (!releases.length) {
          const noun = detailMediaType() === "movie" ? "фильма" : "сериала";
          wrap.innerHTML = `${warningsHtml}
            <div class="empty" style="padding:30px 20px">
              <div class="empty-icon">${icon("search")}</div>
              <h3>Раздачи не найдены</h3>
              <p>В настроенных источниках не нашлось подходящих раздач по названию ${noun}. Попробуйте поиск по раздачам вручную — возможно, ${noun} записан там иначе.</p>
              <button class="btn btn-soft btn-sm" type="button" data-goto-torrents>${icon("magnet")} Искать в раздачах</button>
            </div>`;
        } else {
          wrap.innerHTML = `${warningsHtml}<div class="detail-releases">${releases
            .map((r) => {
              const downloaded = downloadedIds.has(r.id) || (r.info_hash && downloadedHashes.has(r.info_hash.toLowerCase()));
              const safeUrl = safeHttpUrl(r.url);
              return `
              <div class="torrent-row" style="padding:13px 14px">
                <div class="torrent-main">
                  <div class="torrent-title">${esc(r.title)}</div>
                  <div class="torrent-tags">
                    ${qualityBadge(r.quality, r.quality_label)}
                    ${r.parsed?.seasons?.length ? `<span class="badge">${esc(parsedSummary(r.parsed))}</span>` : ""}
                    ${r.source_label ? `<span class="badge">${esc(r.source_label)}</span>` : ""}
                    ${r.group ? `<span class="badge">${esc(r.group)}</span>` : ""}
                  </div>
                  <div class="torrent-meta">
                    <span>${icon("users")} <b class="${seedersClass(Number(r.seeders || 0))}">${Number(r.seeders || 0)}</b> сидов</span>
                    <span>${icon("drive")} ${esc(r.size || formatBytes(r.size_bytes))}</span>
                    ${r.published_at ? `<span>${icon("calendar")} ${esc(formatDate(r.published_at, { short: true, year: false }))}</span>` : ""}
                  </div>
                </div>
                <div class="torrent-actions">
                  ${downloaded
                    ? `<span class="torrent-downloaded">${icon("check-circle")} Уже скачано</span>`
                    : `<button class="btn btn-primary btn-sm" type="button" data-grab-release="${esc(r.id)}">${icon("download")} Скачать</button>`}
                  ${safeUrl ? `<a class="icon-btn" href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer" title="Открыть на трекере">${icon("external")}</a>` : ""}
                </div>
              </div>`;
            })
            .join("")}</div>`;
        }

        const byId = new Map(releases.map((r) => [r.id, r]));
        wrap.querySelectorAll("[data-grab-release]").forEach((btn) => {
          btn.addEventListener("click", () => {
            const release = byId.get(btn.dataset.grabRelease);
            if (!release) return;
            openSubscribeModal({
              series: details,
              mediaType: detailMediaType(),
              release,
              onDone: async () => {
                await refreshSubscriptions();
                renderReleases(data);
                renderTrackedNote(subFor());
                syncTracked();
              },
            });
          });
        });
        const goto = wrap.querySelector("[data-goto-torrents]");
        if (goto) {
          goto.addEventListener("click", () => {
            close();
            window.location.hash = `#/catalog?tab=torrents&q=${encodeURIComponent(details.title)}`;
          });
        }
      };

      (async () => {
        try {
          details = await api(`/series/${Number(seriesId)}`, {
            query: { source: metaSource, media_type: metaMediaType },
          });
          if (!modal.isConnected) return;
          if (!state.subscriptions) await refreshSubscriptions();
          renderDetails();
        } catch (err) {
          if (!modal.isConnected) return;
          root.innerHTML = `<div class="detail-body"><div class="error-box">${icon("alert-circle")}<span>${esc(err.message || `Не удалось загрузить ${isMovie ? "фильм" : "сериал"}`)}</span></div></div>`;
          return;
        }
        try {
          const releases = await api(`/series/${Number(seriesId)}/releases`, {
            query: { source: metaSource, media_type: metaMediaType },
          });
          if (!modal.isConnected) return;
          releasesData = releases;
          renderReleases(releases);
        } catch (err) {
          if (!modal.isConnected) return;
          renderReleases(null, err);
        }
      })();
    },
  });
  return entry;
}

/* Re-export for other modules that show a quick toast after an action. */
export function notify(text, type = "info") {
  toast(text, type);
  emit("refresh");
}
