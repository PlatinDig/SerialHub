/* СериалХаб — экран «Журнал» */

import { api, esc, eventMeta, icon, setLoading, toast } from "./core.js?v=1.6.2";
import { on } from "./store.js?v=1.6.2";
import { journalListHtml } from "./overview.js?v=1.6.2";

export function registerJournal(register) {
  register("journal", {
    title: "Журнал",
    nav: "journal",
    render: renderJournal,
  });
}

let journalFilter = "all";

const FILTERS = [
  ["all", "Все"],
  ["grab", "Загрузки"],
  ["jellyfin", "Jellyfin"],
  ["subscribe", "Подписки"],
  ["delete", "Удаления"],
  ["error", "Ошибки"],
  ["info", "Информация"],
];

async function renderJournal(root) {
  let alive = true;
  let events = [];
  let loading = true;
  let error = null;

  root.innerHTML = `
    <div class="page-head">
      <div>
        <div class="eyebrow">История</div>
        <h1>Журнал событий</h1>
        <p>Что нашёл и скачал СериалХаб: новые подписки на сериалы и фильмы, добавленные в qBittorrent раздачи, ошибки источников и проверки. Хранятся последние 500 событий.</p>
      </div>
      <div class="page-head-actions">
        <button class="btn" type="button" data-journal-refresh>${icon("refresh")} Обновить</button>
      </div>
    </div>
    <div class="journal-filters" data-journal-filters></div>
    <div class="panel" data-journal-panel><div class="page-loading" style="min-height:180px"><div class="spinner"></div><span>Загружаем журнал…</span></div></div>`;

  const filtersEl = root.querySelector("[data-journal-filters]");
  const panel = root.querySelector("[data-journal-panel]");
  const refreshBtn = root.querySelector("[data-journal-refresh]");

  const paint = () => {
    if (!alive) return;
    const counts = { all: events.length };
    for (const ev of events) counts[ev.kind] = (counts[ev.kind] || 0) + 1;
    filtersEl.innerHTML = FILTERS.filter(([key]) => key === "all" || counts[key])
      .map(
        ([key, label]) =>
          `<button class="chip ${journalFilter === key ? "active" : ""}" type="button" data-jfilter="${key}">${esc(label)} <span class="chip-count">${counts[key] || 0}</span></button>`
      )
      .join("");
    filtersEl.hidden = events.length === 0 && !loading;

    if (loading) {
      panel.innerHTML = `<div class="page-loading" style="min-height:180px"><div class="spinner"></div><span>Загружаем журнал…</span></div>`;
      return;
    }
    if (error) {
      panel.innerHTML = `<div class="error-box">${icon("alert-circle")}<span>${esc(error.message || "Не удалось загрузить журнал")}</span></div>`;
      return;
    }
    if (!events.length) {
      panel.innerHTML = `
        <div class="empty" style="border:0;background:transparent;padding:34px 16px">
          <div class="empty-icon">${icon("history")}</div>
          <h3>Событий пока нет</h3>
          <p>Как только вы добавите подписку или скачаете раздачу, здесь появятся записи о каждой загрузке и проверке.</p>
          <div class="form-actions" style="justify-content:center">
            <a class="btn btn-primary" href="#/catalog">${icon("tv")} Открыть каталог</a>
          </div>
        </div>`;
      return;
    }
    const visible = journalFilter === "all" ? events : events.filter((ev) => ev.kind === journalFilter);
    if (!visible.length) {
      panel.innerHTML = `<div class="dl-empty">В этой категории событий нет. Выберите другой фильтр.</div>`;
      return;
    }
    panel.innerHTML = journalListHtml(visible);
  };

  const load = async ({ silent = false } = {}) => {
    if (!silent) {
      loading = true;
      error = null;
      paint();
    }
    try {
      const data = await api("/events", { query: { limit: 200 } });
      if (!alive) return;
      events = data.items || [];
      error = null;
    } catch (err) {
      if (!alive) return;
      error = err;
    }
    loading = false;
    paint();
  };

  filtersEl.addEventListener("click", (event) => {
    const chip = event.target.closest("[data-jfilter]");
    if (!chip) return;
    journalFilter = chip.dataset.jfilter;
    paint();
  });

  refreshBtn.addEventListener("click", async () => {
    setLoading(refreshBtn, true, "Обновляем…");
    await load();
    setLoading(refreshBtn, false);
    if (!error) toast("Журнал обновлён", "success", 2400);
  });

  // New grabs/checks update subscriptions → refresh the journal gently in background.
  let pending = null;
  const offSubs = on("subscriptions", () => {
    if (pending) return;
    pending = setTimeout(() => {
      pending = null;
      load({ silent: true });
    }, 600);
  });

  await load();

  return () => {
    alive = false;
    offSubs();
    if (pending) clearTimeout(pending);
  };
}
