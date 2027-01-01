/* СериалХаб — модалка подписки / ручной загрузки раздачи */

import {
  api,
  esc,
  formatBytes,
  icon,
  openModal,
  parsedSummary,
  pluralRu,
  qualityBadge,
  setLoading,
  toast,
} from "./core.js?v=1.6.2";
import { emit, refreshSettings, refreshStats, refreshStatus, refreshSubscriptions, state } from "./store.js?v=1.6.2";

const QUALITY_CHOICES = [
  { value: "any", label: "Любое" },
  { value: "2160p", label: "2160p" },
  { value: "1080p", label: "1080p" },
  { value: "720p", label: "720p" },
  { value: "sd", label: "SD" },
];

const VALID_QUALITIES = new Set(QUALITY_CHOICES.map((q) => q.value));

function releasePayload(release) {
  return {
    id: release.id,
    source: release.source,
    source_label: release.source_label,
    title: release.title,
    url: release.url,
    magnet: release.magnet,
    download_url: release.download_url,
    info_hash: release.info_hash,
    size_bytes: release.size_bytes,
    size: release.size,
    seeders: release.seeders,
    leechers: release.leechers,
    published_at: release.published_at,
    quality: release.quality,
    source_type: release.source_type,
    group: release.group,
  };
}

function seasonNumbersFromSeries(series) {
  return (series?.seasons || [])
    .map((s) => Number(s.season_number))
    .filter((n) => Number.isFinite(n) && n >= 1)
    .sort((a, b) => a - b);
}

/**
 * @param {object} opts
 * @param {object} [opts.series]   сериал из каталога (объект из /api/series/{id} с source/source_id) или ручной {title, search_query}
 * @param {object} [opts.release]  выбранная раздача (тогда она скачивается сразу)
 * @param {object} [opts.existing] существующая подписка (режим редактирования)
 * @param {string} [opts.presetTitle]
 * @param {string} [opts.presetQuery]
 * @param {function} [opts.onDone]
 */
export async function openSubscribeModal(opts = {}) {
  const { release = null, existing = null, onDone } = opts;
  const series = opts.series || null;
  const editing = Boolean(existing);
  const mediaType = series?.media_type === "movie" || opts.mediaType === "movie" ? "movie" : "series";
  const isMovie = mediaType === "movie";

  if (!state.settings) {
    try {
      await refreshSettings();
    } catch {
      /* defaults will be used */
    }
  }
  const settings = state.settings || {};
  const interval = Number(settings.monitor_interval_minutes || 30);

  if (editing) {
    return openEditModal(existing, onDone);
  }

  const title = (series?.title || opts.presetTitle || "").trim();
  const searchQuery = (series?.search_query || opts.presetQuery || title).trim();
  const seriesSource =
    series?.metadata_source ||
    series?.source ||
    (series?.kinopoisk_id && !series?.tmdb_id ? "kinopoisk" : "tmdb");
  const hasSeries = Boolean(series?.tmdb_id || series?.kinopoisk_id || series?.source_id);
  const seasonsAvailable = isMovie ? [] : seasonNumbersFromSeries(series);

  // Defaults -------------------------------------------------------------
  let selectedSeasons = new Set();
  if (seasonsAvailable.length) {
    if (release) {
      const releaseSeasons = (release.parsed?.seasons || []).filter((n) => seasonsAvailable.includes(Number(n)));
      if (releaseSeasons.length) releaseSeasons.forEach((n) => selectedSeasons.add(Number(n)));
      else selectedSeasons.add(Math.max(...seasonsAvailable));
    } else {
      selectedSeasons.add(Math.max(...seasonsAvailable));
    }
  } else if (release) {
    (release.parsed?.seasons || []).forEach((n) => selectedSeasons.add(Number(n)));
  }

  let quality = editing ? existing.quality : "1080p";
  if (!editing) {
    if (release && VALID_QUALITIES.has(release.quality) && release.quality !== "unknown") {
      quality = release.quality;
    }
  }
  const minSeedersDefault = Number(settings.min_seeders_default ?? 1);
  const minSeeders = release ? Math.min(minSeedersDefault, Number(release.seeders || 0)) : minSeedersDefault;

  const manualTitle = editing ? existing.title : title;
  const manualQuery = editing ? existing.search_query : searchQuery;

  const seasonChipsHtml = () => {
    if (!seasonsAvailable.length) {
      if (selectedSeasons.size) {
        const list = Array.from(selectedSeasons).sort((a, b) => a - b);
        return `<div class="season-chips">${list
          .map((n) => `<span class="season-chip active" style="cursor:default">Сезон ${n}</span>`)
          .join("")}</div>
          <div class="field-hint" style="margin-top:8px">Сезоны определены по названию раздачи. Подписка будет искать только эти сезоны.</div>`;
      }
      return `<div class="field-hint">В названии раздачи не указан сезон — подписка будет отслеживать все сезоны, подходящие под название.</div>`;
    }
    return `<div class="season-chips" data-season-chips>
      ${seasonsAvailable
        .map((n) => {
          const info = (series.seasons || []).find((s) => Number(s.season_number) === n);
          const episodes = Number(info?.episode_count || 0);
          const count = episodes ? `<small>${episodes} ${pluralRu(episodes, "серия", "серии", "серий")}</small>` : "";
          return `<button type="button" class="season-chip ${selectedSeasons.has(n) ? "active" : ""}" data-season="${n}" aria-pressed="${selectedSeasons.has(n)}">Сезон ${n} ${count}</button>`;
        })
        .join("")}
    </div>
    <div class="field-hint" style="margin-top:8px">Можно выбрать несколько сезонов. Ничего не выбрано — отслеживать все сезоны.</div>`;
  };

  const releaseHtml = release
    ? `
      <div class="selected-release">
        <div class="small muted" style="font-weight:700;text-transform:uppercase;letter-spacing:.08em;font-size:10.5px">Выбранная раздача</div>
        <strong>${esc(release.title)}</strong>
        <div class="selected-release-meta">
          ${qualityBadge(release.quality, release.quality_label)}
          ${release.parsed ? `<span class="badge">${esc(parsedSummary(release.parsed) || "Без разбивки")}</span>` : ""}
          ${release.size_bytes ? `<span class="badge">${esc(formatBytes(release.size_bytes))}</span>` : ""}
          <span class="badge badge-green">${icon("users")} ${Number(release.seeders || 0)}</span>
        </div>
      </div>`
    : "";

  const noun = isMovie ? "фильм" : "сериал";
  const nounCap = isMovie ? "Фильм" : "Сериал";
  const seriesLine = hasSeries
    ? `${esc(title)}${series.year ? ` · ${esc(series.year)}` : ""}${isMovie ? " · фильм" : seasonsAvailable.length ? ` · ${seasonsAvailable.length} ${pluralRu(seasonsAvailable.length, "сезон", "сезона", "сезонов")}` : ""}`
    : `«${esc(manualTitle || nounCap)}»`;

  const submitLabel = isMovie
    ? (release ? "Скачать фильм" : "Добавить фильм")
    : (release ? "Скачать и подписаться" : "Создать подписку");
  const summaryText = isMovie
    ? (release
      ? `Фильм сразу отправится в qBittorrent. Слежение поможет найти другую раздачу фильма, если текущая окажется недоступна.`
      : `СериалХаб сразу поищет раздачи фильма по выбранному качеству, добавит лучшую в qBittorrent и применит метаданные в Jellyfin.`)
    : (release
      ? `Раздача сразу отправится в qBittorrent, а покрытые серии будут отмечены как скачанные. Дальше СериалХаб будет проверять новые серии каждые ${interval} ${pluralRu(interval, "минуту", "минуты", "минут")}.`
      : `СериалХаб сразу поищет раздачи по выбранным сезонам и качеству, добавит лучшие в qBittorrent и будет проверять новые серии каждые ${interval} ${pluralRu(interval, "минуту", "минуты", "минут")}.`);

  const seasonsField = isMovie
    ? ""
    : `<div class="field" style="margin-bottom:16px">
        <div class="field-label"><span>Сезоны</span></div>
        <div data-seasons-wrap>${seasonChipsHtml()}</div>
      </div>`;

  const html = `
    <div class="modal-head">
      <div>
        <div class="eyebrow">${release ? "Загрузка раздачи" : "Новая подписка"}</div>
        <h2>${release ? (isMovie ? "Скачать фильм" : "Скачать раздачу") : `Отслеживать ${noun}`}</h2>
        <p>${seriesLine}</p>
      </div>
      <button class="icon-btn modal-close" type="button" data-close-modal aria-label="Закрыть">${icon("x")}</button>
    </div>
    <form class="modal-body" data-subscribe-form novalidate>
      ${releaseHtml}
      <input type="hidden" name="title" value="${esc(manualTitle)}">
      ${hasSeries ? "" : `
        <div class="field" style="margin-bottom:16px">
          <label class="field-label" for="sub-title-input">Название ${isMovie ? "фильма" : "сериала"} для поиска</label>
          <input class="input" id="sub-title-input" name="titleInput" type="text" value="${esc(manualTitle)}" placeholder="${isMovie ? "Например, Дюна" : "Например, Мажор"}" autocomplete="off" maxlength="300">
          <div class="field-hint">По этому названию СериалХаб ищет раздачи. Пишите так, как ${noun} называется на трекерах.</div>
        </div>`}

      ${seasonsField}

      <div class="field" style="margin-bottom:16px">
        <div class="field-label"><span>Качество</span></div>
        <div class="quality-options" role="radiogroup" aria-label="Качество">
          ${QUALITY_CHOICES.map(
            (q) => `
            <label class="quality-option">
              <input type="radio" name="quality" value="${q.value}" ${q.value === quality ? "checked" : ""}>
              <span>${q.label}</span>
            </label>`
          ).join("")}
        </div>
        <div class="field-hint">${isMovie ? (release ? "Если включено слежение, по этому качеству будет искаться замена раздаче." : "«Любое» берёт максимальное доступное качество.") : (release ? "Для будущих серий подписка будет искать раздачи выбранного качества." : "«Любое» берёт максимальное доступное качество.")}</div>
      </div>

      <div class="field" style="margin-bottom:16px">
        <label class="field-label" for="sub-min-seeders"><span>Минимум сидеров</span></label>
        <input class="input" id="sub-min-seeders" name="minSeeders" type="number" min="0" max="1000" step="1" value="${minSeeders}" style="max-width:160px">
        <div class="field-hint">Раздачи с меньшим числом сидеров будут пропущены.</div>
      </div>

      <label class="switch" style="margin-bottom:4px">
        <input type="checkbox" name="monitored" checked>
        <span class="switch-track"></span>
        <span class="switch-text">
          <strong>${isMovie ? "Следить за наличием раздачи" : "Следить за новыми сериями"}</strong>
          <span>Если выключить, раздача просто скачается, а фоновые проверки выполняться не будут.</span>
        </span>
      </label>

      <div class="subscribe-summary">${icon("info")}<span>${summaryText}</span></div>

      <div class="field-error" data-form-error hidden style="margin-top:12px"></div>
      <div class="modal-foot" style="margin:18px -24px -24px">
        <button class="btn btn-ghost" type="button" data-close-modal>Отмена</button>
        <button class="btn btn-primary" type="submit" data-submit>
          ${icon(release ? "download" : "bell")}
          <span>${submitLabel}</span>
        </button>
      </div>
    </form>`;

  return openModal({
    html,
    size: "",
    label: release ? "Скачать раздачу" : `Отслеживать ${noun}`,
    onMount({ modal, close }) {
      const form = modal.querySelector("[data-subscribe-form]");
      const errorBox = modal.querySelector("[data-form-error]");
      const submit = modal.querySelector("[data-submit]");
      const showError = (message) => {
        errorBox.textContent = message;
        errorBox.hidden = false;
      };

      if (hasSeries && seasonsAvailable.length) {
        modal.addEventListener("click", (event) => {
          const chip = event.target.closest("[data-season]");
          if (!chip) return;
          const num = Number(chip.dataset.season);
          if (selectedSeasons.has(num)) selectedSeasons.delete(num);
          else selectedSeasons.add(num);
          chip.classList.toggle("active", selectedSeasons.has(num));
          chip.setAttribute("aria-pressed", String(selectedSeasons.has(num)));
        });
      }

      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        errorBox.hidden = true;

        const titleInput = form.querySelector('[name="titleInput"]');
        const finalTitle = (titleInput ? titleInput.value : form.querySelector('[name="title"]').value || "").trim();
        if (!finalTitle) {
          showError(`Укажите название ${noun}`);
          if (titleInput) titleInput.focus();
          return;
        }
        const qualityValue = form.querySelector('input[name="quality"]:checked')?.value || "1080p";
        const minSeedersValue = Math.max(0, Math.min(1000, parseInt(form.querySelector('[name="minSeeders"]').value, 10) || 0));
        const monitored = form.querySelector('[name="monitored"]').checked;
        const seasons = Array.from(selectedSeasons).sort((a, b) => a - b);

        const body = {
          title: finalTitle,
          original_title: series?.original_title || null,
          metadata_source: hasSeries ? seriesSource : null,
          tmdb_id: hasSeries && seriesSource === "tmdb" ? (series.tmdb_id ?? series.source_id) : null,
          kinopoisk_id: hasSeries && seriesSource === "kinopoisk" ? (series.kinopoisk_id ?? series.source_id) : null,
          media_type: mediaType,
          is_animation: Boolean(series?.is_animation || opts.animation),
          year: series?.year || null,
          poster_path: series?.poster_path || null,
          search_query: finalTitle,
          seasons: isMovie ? [] : seasons,
          quality: qualityValue,
          min_seeders: minSeedersValue,
          monitored,
        };
        if (release) body.release = releasePayload(release);

        setLoading(submit, true, release ? "Добавляем…" : "Создаём…");
        try {
          const result = await api("/subscriptions", { method: "POST", body });
          const sub = result.subscription;
          close();

          const check = result.check;
          if (check) {
            if (check.status === "error") {
              toast(`Подписка создана, но автопоиск не удался: ${check.message}`, "error", 7000);
            } else if (check.grabbed?.length) {
              toast(`Подписка создана. Добавлено раздач в qBittorrent: ${check.grabbed.length}`, "success", 6000);
            } else {
              toast("Подписка создана. Подходящих новых раздач пока нет — проверки продолжаются.", "success", 6000);
            }
          } else if (release) {
            toast(`«${release.title.slice(0, 80)}» добавлена в qBittorrent`, "success", 5500);
          } else {
            toast("Подписка сохранена", "success");
          }

          await Promise.all([refreshSubscriptions(), refreshStats(), refreshStatus()]);
          emit("subscription-created", sub);
          emit("refresh");
          if (onDone) onDone(sub);
        } catch (err) {
          setLoading(submit, false);
          if (err.status === 409) {
            showError(err.message || (isMovie ? "Этот фильм уже отслеживается" : "Этот сериал уже отслеживается"));
          } else {
            showError(err.message || "Не удалось создать подписку");
          }
        }
      });
    },
  });
}

/* ---------------------------------------------------------------------- */
/* Edit existing subscription                                              */
/* ---------------------------------------------------------------------- */

function openEditModal(existing, onDone) {
  const isMovie = (existing.media_type || "series") === "movie";
  const meta = existing.metadata || {};
  const counts = meta.season_episode_counts || {};
  const seasonNums = isMovie ? [] : Object.keys(counts)
    .map(Number)
    .filter((n) => Number.isFinite(n) && n >= 1)
    .sort((a, b) => a - b);
  const selected = new Set((existing.seasons || []).map(Number));

  const chips = seasonNums.length
    ? `<div class="season-chips" data-season-chips>
        ${seasonNums
          .map((n) => {
            const count = Number(counts[String(n)] || 0);
            return `<button type="button" class="season-chip ${selected.has(n) ? "active" : ""}" data-season="${n}" aria-pressed="${selected.has(n)}">Сезон ${n} ${count ? `<small>${count} ${pluralRu(count, "серия", "серии", "серий")}</small>` : ""}</button>`;
          })
          .join("")}
      </div>
      <div class="field-hint" style="margin-top:8px">Ничего не выбрано — все сезоны.</div>`
    : `<div class="field-hint">Список сезонов появится после первого обновления данных ${existing.metadata_source === "kinopoisk" ? "Кинопоиска" : existing.tmdb_id ? "TMDB" : "источника метаданных"}. Сейчас: ${esc(
        (existing.seasons || []).length ? existing.seasons.join(", ") : "все сезоны"
      )}.</div>`;

  const html = `
    <div class="modal-head">
      <div>
        <div class="eyebrow">${isMovie ? "Настройки фильма" : "Настройки подписки"}</div>
        <h2>${esc(existing.title)}</h2>
        <p>${esc(existing.search_query || existing.title)}</p>
      </div>
      <button class="icon-btn modal-close" type="button" data-close-modal aria-label="Закрыть">${icon("x")}</button>
    </div>
    <form class="modal-body" data-edit-form novalidate>
      ${isMovie ? "" : `<div class="field" style="margin-bottom:16px">
        <div class="field-label"><span>Сезоны</span></div>
        ${chips}
      </div>`}
      <div class="field" style="margin-bottom:16px">
        <div class="field-label"><span>Качество</span></div>
        <div class="quality-options" role="radiogroup" aria-label="Качество">
          ${QUALITY_CHOICES.map(
            (q) => `<label class="quality-option"><input type="radio" name="quality" value="${q.value}" ${q.value === existing.quality ? "checked" : ""}><span>${q.label}</span></label>`
          ).join("")}
        </div>
      </div>
      <div class="field" style="margin-bottom:16px">
        <label class="field-label" for="edit-min-seeders"><span>Минимум сидеров</span></label>
        <input class="input" id="edit-min-seeders" name="minSeeders" type="number" min="0" max="1000" step="1" value="${Number(existing.min_seeders || 0)}" style="max-width:160px">
      </div>
      <label class="switch">
        <input type="checkbox" name="monitored" ${existing.monitored ? "checked" : ""}>
        <span class="switch-track"></span>
        <span class="switch-text">
          <strong>${isMovie ? "Следить за наличием раздачи" : "Следить за новыми сериями"}</strong>
          <span>Выключите, чтобы приостановить фоновые проверки подписки.</span>
        </span>
      </label>
      <div class="field-error" data-form-error hidden style="margin-top:12px"></div>
      <div class="modal-foot" style="margin:18px -24px -24px">
        <button class="btn btn-ghost" type="button" data-close-modal>Отмена</button>
        <button class="btn btn-primary" type="submit" data-submit>${icon("check")}<span>Сохранить</span></button>
      </div>
    </form>`;

  return openModal({
    html,
    label: isMovie ? "Настройки фильма" : "Настройки подписки",
    onMount({ modal, close }) {
      const form = modal.querySelector("[data-edit-form]");
      const errorBox = modal.querySelector("[data-form-error]");
      const submit = modal.querySelector("[data-submit]");

      if (seasonNums.length) {
        modal.addEventListener("click", (event) => {
          const chip = event.target.closest("[data-season]");
          if (!chip) return;
          const num = Number(chip.dataset.season);
          if (selected.has(num)) selected.delete(num);
          else selected.add(num);
          chip.classList.toggle("active", selected.has(num));
          chip.setAttribute("aria-pressed", String(selected.has(num)));
        });
      }

      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        errorBox.hidden = true;
        const body = {
          quality: form.querySelector('input[name="quality"]:checked')?.value || existing.quality,
          min_seeders: Math.max(0, Math.min(1000, parseInt(form.querySelector('[name="minSeeders"]').value, 10) || 0)),
          monitored: form.querySelector('[name="monitored"]').checked,
        };
        if (seasonNums.length) body.seasons = Array.from(selected).sort((a, b) => a - b);

        setLoading(submit, true, "Сохраняем…");
        try {
          await api(`/subscriptions/${existing.id}`, { method: "PATCH", body });
          close();
          toast("Подписка обновлена", "success");
          await Promise.all([refreshSubscriptions(), refreshStats()]);
          emit("subscription-updated", existing.id);
          emit("refresh");
          if (onDone) onDone();
        } catch (err) {
          setLoading(submit, false);
          errorBox.textContent = err.message || "Не удалось сохранить изменения";
          errorBox.hidden = false;
        }
      });
    },
  });
}
