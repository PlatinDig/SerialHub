/* СериалХаб — экран «Настройки» */

import { api, esc, icon, setLoading, toast } from "./core.js?v=1.6.6";
import { on, refreshSettings, refreshStatus, state, updateChrome } from "./store.js?v=1.6.6";

export function registerSettings(register) {
  register("settings", {
    title: "Настройки",
    nav: "settings",
    render: renderSettings,
  });
}

const SECRET_FIELDS = [
  "qbittorrent_password",
  "qbittorrent_api_key",
  "tmdb_api_key",
  "kinopoisk_api_key",
  "prowlarr_api_key",
  "jellyfin_api_key",
  "rutracker_password",
  "rutracker_cookie",
];
const SECRET_PLACEHOLDERS = {
  qbittorrent_password: "Пароль WebUI qBittorrent",
  qbittorrent_api_key: "API-ключ из qBittorrent 5.2+",
  tmdb_api_key: "API-ключ v3 или Read Access Token v4",
  kinopoisk_api_key: "Токен poiskkino.dev или kinopoiskapiunofficial.tech",
  prowlarr_api_key: "API-ключ Prowlarr",
  jellyfin_api_key: "API-ключ из Jellyfin (Dashboard → API Keys)",
  rutracker_password: "Пароль аккаунта RuTracker",
  rutracker_cookie: "Cookie из браузера (bb_session, cf_clearance)",
};
const TEST_SERVICES = [
  { key: "qbittorrent", label: "Проверить qBittorrent" },
  { key: "tmdb", label: "Проверить TMDB" },
  { key: "kinopoisk", label: "Проверить Кинопоиск" },
  { key: "rutor", label: "Проверить Rutor" },
  { key: "rutracker", label: "Проверить RuTracker" },
  { key: "megapeer", label: "Проверить MegaPeer" },
  { key: "torrentgalaxy", label: "Проверить TorrentGalaxy" },
  { key: "piratebay", label: "Проверить Pirate Bay" },
  { key: "prowlarr", label: "Проверить Prowlarr" },
  { key: "jellyfin", label: "Проверить Jellyfin" },
];

function textField({ name, label, value = "", placeholder = "", hint = "", type = "text", span = false, secretSet = false, secret = false, clearable = false, autocomplete = "off", attrs = "" }) {
  const id = `set-${name}`;
  let labelRight = "";
  if (secret) {
    labelRight = `<span class="secret-set" data-secret-badge="${name}" ${secretSet ? "" : "hidden"}>${icon("shield")} Сохранён</span>`;
  }
  if (secret && clearable) {
    labelRight = `<span style="display:inline-flex;align-items:center;gap:8px">${labelRight}<button class="btn btn-ghost btn-sm" type="button" data-clear-secret="${name}" ${secretSet ? "" : "hidden"} style="height:24px;padding:0 8px;font-size:11.5px">Очистить</button></span>`;
  }
  const input = secret
    ? `<div class="input-group">
         ${icon("lock")}
         <input class="input input-action" id="${id}" name="${name}" type="password" value="" placeholder="${esc(secretSet ? "Сохранён — оставьте пустым, чтобы не менять" : placeholder)}" autocomplete="new-password" spellcheck="false" ${attrs}>
         <button class="input-action-btn" type="button" data-toggle-secret="${name}" aria-label="Показать или скрыть значение" title="Показать или скрыть">${icon("eye")}</button>
       </div>`
    : `<input class="input" id="${id}" name="${name}" type="${type}" value="${esc(value)}" placeholder="${esc(placeholder)}" autocomplete="${autocomplete}" spellcheck="false" ${attrs}>`;
  return `
    <div class="field ${span ? "span-2" : ""}">
      <label class="field-label" for="${id}"><span>${esc(label)}</span>${labelRight}</label>
      ${input}
      ${hint ? `<div class="field-hint">${hint}</div>` : ""}
    </div>`;
}

function selectField({ name, label, value = "", options = [], hint = "", span = false }) {
  const id = `set-${name}`;
  return `
    <div class="field ${span ? "span-2" : ""}">
      <label class="field-label" for="${id}"><span>${esc(label)}</span></label>
      <select class="select" id="${id}" name="${name}">
        ${options
          .map(
            (opt) =>
              `<option value="${esc(opt.value)}" ${String(opt.value) === String(value) ? "selected" : ""}>${esc(opt.label)}</option>`
          )
          .join("")}
      </select>
      ${hint ? `<div class="field-hint">${hint}</div>` : ""}
    </div>`;
}

function switchField({ name, label, text, checked }) {
  return `
    <label class="switch">
      <input type="checkbox" name="${name}" ${checked ? "checked" : ""}>
      <span class="switch-track"></span>
      <span class="switch-text"><strong>${esc(label)}</strong><span>${esc(text)}</span></span>
    </label>`;
}

function testRow(service, label) {
  return `
    <div style="display:flex;flex-direction:column;gap:2px">
      <div>
        <button class="btn btn-sm" type="button" data-test="${service}">${icon("wifi")} ${esc(label)}</button>
      </div>
      <div class="test-result" data-test-result="${service}" hidden></div>
    </div>`;
}

function asideHtml(status) {
  const qbit = status?.qbittorrent || {};
  const tmdb = status?.tmdb || {};
  const kinopoisk = status?.kinopoisk || {};
  const meta = status?.metadata || {};
  const prowlarr = status?.prowlarr || {};
  const rutracker = status?.rutracker || {};
  const megapeer = status?.megapeer || {};
  const torrentgalaxy = status?.torrentgalaxy || {};
  const piratebay = status?.piratebay || {};
  const jellyfin = status?.jellyfin || {};
  const monitor = status?.monitor || {};
  const tmdbActive = meta.provider === "tmdb" && tmdb.configured;
  const kinopoiskActive = meta.provider === "kinopoisk" && kinopoisk.configured;
  const badge = (ok, okText, failText) =>
    ok
      ? `<span class="badge badge-green">${icon("check")} ${esc(okText)}</span>`
      : `<span class="badge badge-red">${icon("x")} ${esc(failText)}</span>`;

  return `
    <section class="panel">
      <div class="panel-head">
        <h2 class="panel-title">Состояние сервисов</h2>
        <button class="icon-btn" type="button" data-refresh-status title="Обновить состояние" aria-label="Обновить состояние">${icon("refresh")}</button>
      </div>
      <div class="aside-list">
        <div class="aside-status-row"><span>qBittorrent</span><strong>${qbit.ok ? badge(true, qbit.version || "на связи", "") : badge(false, "", "нет связи")}</strong></div>
        <div class="aside-status-row"><span>TMDB</span><strong>${badge(Boolean(tmdb.configured), tmdbActive ? "основной" : "ключ задан", "нет ключа")}</strong></div>
        <div class="aside-status-row"><span>Кинопоиск</span><strong>${badge(Boolean(kinopoisk.configured), kinopoiskActive ? "основной" : "ключ задан", "нет ключа")}</strong></div>
        <div class="aside-status-row"><span>Rutor</span><strong>${badge(true, "встроен", "")}</strong></div>
        <div class="aside-status-row"><span>RuTracker</span><strong>${rutracker.configured ? badge(true, "подключён", "") : `<span class="badge">не настроен</span>`}</strong></div>
        <div class="aside-status-row"><span>MegaPeer</span><strong>${megapeer.configured ? badge(true, "включён", "") : megapeer.enabled === false ? `<span class="badge">выключен</span>` : `<span class="badge">не настроен</span>`}</strong></div>
        <div class="aside-status-row"><span>TorrentGalaxy</span><strong>${torrentgalaxy.configured ? badge(true, "включён", "") : torrentgalaxy.enabled === false ? `<span class="badge">выключен</span>` : `<span class="badge">не настроен</span>`}</strong></div>
        <div class="aside-status-row"><span>The Pirate Bay</span><strong>${piratebay.configured ? badge(true, "включён", "") : piratebay.enabled === false ? `<span class="badge">выключен</span>` : `<span class="badge">не настроен</span>`}</strong></div>
        <div class="aside-status-row"><span>Prowlarr</span><strong>${prowlarr.configured ? badge(true, "подключён", "") : `<span class="badge">не настроен</span>`}</strong></div>
        <div class="aside-status-row"><span>Jellyfin</span><strong>${jellyfin.configured ? badge(true, "подключён", "") : `<span class="badge">не настроен</span>`}</strong></div>
        <div class="aside-status-row"><span>Автопроверки</span><strong>${badge(Boolean(monitor.enabled), `каждые ${Number(monitor.interval_minutes || 30)} мин`, "выключены")}</strong></div>
      </div>
      ${qbit.error ? `<div class="sub-error" style="margin-top:12px">${icon("alert-circle")}<span>${esc(qbit.error)}</span></div>` : ""}
    </section>
    ${status?.auth?.enabled ? `
    <section class="panel">
      <div class="panel-head"><h2 class="panel-title">Доступ</h2></div>
      <p class="muted" style="margin:0 0 12px;font-size:13px">Вход по паролю включён (переменная окружения <code>SERIALHUB_PASSWORD</code>).</p>
      <button class="btn btn-ghost btn-sm" type="button" data-logout>${icon("key")} Выйти</button>
    </section>` : ""}
    <section class="panel">
      <div class="panel-head"><h2 class="panel-title">Как это работает</h2></div>
      <div class="aside-list">
        <div class="aside-tip"><strong>qBittorrent.</strong> Включите WebUI: «Настройки → Веб-интерфейс». В qBittorrent 5.2+ можно вместо логина и пароля указать API-ключ (WebUI → API-ключи). Если СериалХаб запущен в Docker, адрес локального qBittorrent — <code>http://host.docker.internal:8080</code>, а не <code>localhost</code>.</div>
        <div class="aside-tip"><strong>Jellyfin.</strong> В медиатеки «Сериалы» и «Фильмы» добавляйте ту же папку, что указана в «Папке сохранения» (или папку загрузок qBittorrent по умолчанию). Каждая раздача ложится туда отдельной папкой с названием сериала или фильма — не выбирайте промежуточную папку вроде «Сериалы» внутри библиотеки, иначе Jellyfin покажет её как сериал. Если указать адрес и API-ключ Jellyfin, СериалХаб после завершения загрузки сам обновит библиотеку и проставит сериалу или фильму название, постер, год, описание и жанры.</div>
        <div class="aside-tip"><strong>TMDB.</strong> Бесплатный ключ выдаётся в личном кабинете <a class="link" href="https://www.themoviedb.org/settings/api" target="_blank" rel="noopener noreferrer">themoviedb.org → API</a>. Подойдёт ключ v3 или токен v4.</div>
        <div class="aside-tip"><strong>Кинопоиск.</strong> Альтернативный источник метаданных. Поддерживаются два сервиса: <a class="link" href="https://dashboard.poiskkino.dev" target="_blank" rel="noopener noreferrer">Kinopoisk Dev</a> (<code>api.poiskkino.dev</code>) и <a class="link" href="https://kinopoiskapiunofficial.tech" target="_blank" rel="noopener noreferrer">Kinopoisk API Unofficial</a> (<code>kinopoiskapiunofficial.tech</code>). Выберите сервис и вставьте токен от него.</div>
        <div class="aside-tip"><strong>RuTracker.</strong> Необязательный встроенный источник: нужен аккаунт RuTracker (логин и пароль) или Cookie из браузера, если сайт закрыт Cloudflare-проверкой. Magnet-ссылки СериалХаб получает со страницы темы на сервере перед добавлением в qBittorrent.</div>
        <div class="aside-tip"><strong>MegaPeer, TorrentGalaxy и The Pirate Bay.</strong> Публичные встроенные источники без регистрации — работают сразу. Для MegaPeer magnet-ссылка берётся со страницы раздачи на сервере, у TorrentGalaxy и Pirate Bay magnet уже есть в результатах поиска. Адреса и зеркала можно изменить в настройках.</div>
        <div class="aside-tip"><strong>Prowlarr.</strong> Необязателен: если он у вас есть, СериалХаб будет искать раздачи и через него, объединяя результаты с Rutor, RuTracker, MegaPeer, TorrentGalaxy и Pirate Bay.</div>
      </div>
    </section>`;
}

async function renderSettings(root) {
  let values;
  try {
    values = state.settings || (await refreshSettings());
  } catch (err) {
    root.innerHTML = `<div class="page-head"><div><div class="eyebrow">Система</div><h1>Настройки</h1></div></div><div class="error-box">${icon("alert-circle")}<span>${esc(err.message || "Не удалось загрузить настройки")}</span></div>`;
    return () => {};
  }
  if (!state.status) {
    try { await refreshStatus(); } catch { /* ignore */ }
  }
  const status = state.status || {};

  const qbitSet = Boolean(values.qbittorrent_password_set);
  const qbitApiKeySet = Boolean(values.qbittorrent_api_key_set);
  const tmdbSet = Boolean(values.tmdb_api_key_set);
  const kinopoiskSet = Boolean(values.kinopoisk_api_key_set);
  const prowlarrSet = Boolean(values.prowlarr_api_key_set);
  const jellyfinSet = Boolean(values.jellyfin_api_key_set);
  const rutrackerPasswordSet = Boolean(values.rutracker_password_set);
  const rutrackerCookieSet = Boolean(values.rutracker_cookie_set);

  root.innerHTML = `
    <div class="page-head">
      <div>
        <div class="eyebrow">Система</div>
        <h1>Настройки</h1>
        <p>Подключение qBittorrent и Jellyfin, источники метаданных (TMDB и Кинопоиск), источники раздач, расписание мониторинга и кэширование. Пароли и ключи хранятся локально и не показываются после сохранения.</p>
      </div>
    </div>

    <div class="settings-layout">
      <form data-settings-form novalidate>
        <section class="panel">
          <div class="settings-section-head">
            <div class="settings-section-icon">${icon("server")}</div>
            <div>
              <h2>qBittorrent</h2>
              <p>Куда добавлять раздачи. Нужен включённый WebUI qBittorrent (обычно порт 8080). Авторизация — по API-ключу (qBittorrent 5.2+) или по логину и паролю.</p>
            </div>
          </div>
          <div class="form-grid">
            ${textField({ name: "qbittorrent_url", label: "Адрес WebUI", value: values.qbittorrent_url, placeholder: "http://localhost:8080", span: true, hint: "Полный URL с http:// или https://. В Docker для qBittorrent на хосте используйте <code>http://host.docker.internal:8080</code>." })}
            ${textField({ name: "qbittorrent_api_key", label: "API-ключ (необязательно)", secret: true, clearable: true, secretSet: qbitApiKeySet, spellcheck: "false", span: true, placeholder: SECRET_PLACEHOLDERS.qbittorrent_api_key, hint: "Если указан, СериалХаб авторизуется по API-ключу (заголовок <code>Authorization: Bearer</code>) без входа по логину и паролю. Ключ создаётся в qBittorrent 5.2+: «Настройки → WebUI → API-ключи» (или через <code>POST /api/v2/app/rotateAPIKey</code>). Если ключ не подойдёт, используется логин и пароль ниже." })}
            ${textField({ name: "qbittorrent_username", label: "Логин", value: values.qbittorrent_username, placeholder: "admin", autocomplete: "username" })}
            ${textField({ name: "qbittorrent_password", label: "Пароль", secret: true, clearable: true, secretSet: qbitSet, spellcheck: "false", placeholder: SECRET_PLACEHOLDERS.qbittorrent_password })}
            ${textField({ name: "qbittorrent_save_path", label: "Папка сохранения", value: values.qbittorrent_save_path, placeholder: "Например, /downloads (корень медиатеки Jellyfin)", hint: "Путь на стороне qBittorrent. Должен совпадать с папкой медиатек Jellyfin (её корнем): каждая раздача сохраняется сюда отдельной папкой с названием сериала или фильма. Пусто — папка загрузок qBittorrent по умолчанию (тоже без промежуточной папки «Сериалы»)." })}
            ${textField({ name: "qbittorrent_category", label: "Категория", value: values.qbittorrent_category, placeholder: "Необязательно", hint: "Метка для фильтрации в qBittorrent. Создаётся автоматически, если её ещё нет; на папку сохранения не влияет." })}
            ${textField({ name: "qbittorrent_tags", label: "Дополнительные теги", value: values.qbittorrent_tags, placeholder: "serialhub", span: true, hint: "Через запятую. Тег <code>serialhub</code> добавляется всегда, чтобы отслеживать прогресс." })}
            <div class="field span-2">
              ${switchField({ name: "qbittorrent_verify_ssl", label: "Проверять SSL-сертификат", text: "Отключите только если qBittorrent использует самоподписанный сертификат.", checked: Boolean(values.qbittorrent_verify_ssl) })}
            </div>
          </div>
          <div style="margin-top:18px">${testRow("qbittorrent", "Проверить qBittorrent")}</div>
        </section>

        <section class="panel" style="margin-top:18px">
          <div class="settings-section-head">
            <div class="settings-section-icon" style="background:var(--purple-soft);color:var(--purple)">${icon("sliders")}</div>
            <div>
              <h2>Источник метаданных</h2>
              <p>Откуда брать каталог, постеры, сезоны и даты выхода серий. Если у основного источника нет ключа, СериалХаб использует второй настроенный.</p>
            </div>
          </div>
          <div class="form-grid">
            ${selectField({ name: "metadata_provider", label: "Основной источник", value: values.metadata_provider || "tmdb", options: [{ value: "tmdb", label: "TMDB" }, { value: "kinopoisk", label: "Кинопоиск" }], span: true, hint: "В каталоге можно переключаться между TMDB и Кинопоиском, если настроены оба ключа." })}
          </div>
        </section>

        <section class="panel" style="margin-top:18px">
          <div class="settings-section-head">
            <div class="settings-section-icon" style="background:var(--blue-soft);color:var(--blue)">${icon("key")}</div>
            <div>
              <h2>TMDB</h2>
              <p>Каталог российских и иностранных сериалов и фильмов, постеры, описания, сезоны и даты выхода новых серий.</p>
            </div>
          </div>
          <div class="form-grid">
            ${textField({ name: "tmdb_api_key", label: "API-ключ", secret: true, clearable: true, secretSet: tmdbSet, placeholder: SECRET_PLACEHOLDERS.tmdb_api_key, span: true, hint: `Подойдёт ключ v3 (32 символа) или Read Access Token v4 (начинается с <code>eyJ…</code>). Получить: <a class="link" href="https://www.themoviedb.org/settings/api" target="_blank" rel="noopener noreferrer">themoviedb.org/settings/api</a>. Без ключа работает только прямой поиск раздач.` })}
          </div>
          <div style="margin-top:18px">${testRow("tmdb", "Проверить TMDB")}</div>
        </section>

        <section class="panel" style="margin-top:18px">
          <div class="settings-section-head">
            <div class="settings-section-icon" style="background:var(--amber-soft);color:var(--amber)">${icon("film")}</div>
            <div>
              <h2>Кинопоиск</h2>
              <p>Альтернативный источник метаданных: каталог российских и иностранных сериалов и фильмов, постеры, сезоны, серии и даты выхода.</p>
            </div>
          </div>
          <div class="form-grid">
            ${selectField({ name: "kinopoisk_api", label: "Сервис API", value: values.kinopoisk_api || "poiskkino", options: [{ value: "poiskkino", label: "Kinopoisk Dev (api.poiskkino.dev)" }, { value: "kinopoiskapiunofficial", label: "Kinopoisk API Unofficial (kinopoiskapiunofficial.tech)" }], span: true, hint: "Выберите сервис, в котором получен токен. Адрес API определяется автоматически по выбранному сервису или по домену в поле «Адрес API»." })}
            ${textField({ name: "kinopoisk_api_key", label: "API-ключ (токен)", secret: true, clearable: true, secretSet: kinopoiskSet, placeholder: SECRET_PLACEHOLDERS.kinopoisk_api_key, span: true, hint: `Токен выдаётся в <a class="link" href="https://dashboard.poiskkino.dev" target="_blank" rel="noopener noreferrer">dashboard.poiskkino.dev</a> (Kinopoisk Dev) или на <a class="link" href="https://kinopoiskapiunofficial.tech" target="_blank" rel="noopener noreferrer">kinopoiskapiunofficial.tech</a> (Kinopoisk API Unofficial). На бесплатном тарифе Kinopoisk Dev доступны первые 10 страниц каталога, у Kinopoisk API Unofficial — 500 запросов в сутки.` })}
            ${textField({ name: "kinopoisk_base_url", label: "Адрес API", value: values.kinopoisk_base_url || "https://api.poiskkino.dev", placeholder: "https://api.poiskkino.dev", span: true, hint: "Обычно менять не нужно. Для Kinopoisk Dev можно указать зеркало <code>https://eu-api.poiskkino.dev</code>, для Kinopoisk API Unofficial — <code>https://kinopoiskapiunofficial.tech</code>." })}
          </div>
          <div style="margin-top:18px">${testRow("kinopoisk", "Проверить Кинопоиск")}</div>
        </section>

        <section class="panel" style="margin-top:18px">
          <div class="settings-section-head">
            <div class="settings-section-icon" style="background:var(--green-soft);color:var(--green)">${icon("tv")}</div>
            <div>
              <h2>Jellyfin</h2>
              <p>Автоматически проставляет скачанным сериалам и фильмам правильные название, постер, год, описание и жанры в библиотеке Jellyfin.</p>
            </div>
          </div>
          <div class="form-grid">
            ${textField({ name: "jellyfin_url", label: "Адрес Jellyfin", value: values.jellyfin_url, placeholder: "http://localhost:8096", span: true, hint: "Полный URL с <code>http://</code> или <code>https://</code>. В Docker для Jellyfin на том же хосте используйте <code>http://host.docker.internal:8096</code>." })}
            ${textField({ name: "jellyfin_api_key", label: "API-ключ", secret: true, clearable: true, secretSet: jellyfinSet, placeholder: SECRET_PLACEHOLDERS.jellyfin_api_key, span: true, hint: "Создайте в Jellyfin: <strong>Dashboard → API Keys → +</strong>, затем скопируйте ключ сюда. Когда загрузка завершится, СериалХаб обновит библиотеку Jellyfin и применит метаданные; для уже скачанных сериалов и фильмов нажмите кнопку «Jellyfin» в карточке подписки." })}
          </div>
          <div style="margin-top:18px">${testRow("jellyfin", "Проверить Jellyfin")}</div>
        </section>

        <section class="panel" style="margin-top:18px">
          <div class="settings-section-head">
            <div class="settings-section-icon" style="background:var(--green-soft);color:var(--green)">${icon("magnet")}</div>
            <div>
              <h2>Источники раздач</h2>
              <p>Rutor встроен и работает сразу. MegaPeer, TorrentGalaxy и The Pirate Bay — публичные встроенные источники без регистрации (можно включать и выключать). RuTracker и Prowlarr подключаются как дополнительные.</p>
            </div>
          </div>
          <div class="form-grid">
            ${textField({ name: "rutor_base_url", label: "Основной адрес Rutor", value: values.rutor_base_url, placeholder: "https://rutor.info", span: true, hint: "Поиск идёт по всем разделам Rutor (сериалы и фильмы). Если адрес недоступен, СериалХаб автоматически попробует зеркала из списка ниже." })}
            ${textField({ name: "rutor_mirrors", label: "Зеркала Rutor", value: values.rutor_mirrors, placeholder: "https://rutor.info, https://rutor.is", span: true, hint: "Дополнительные адреса через запятую (в переменной окружения можно и с новой строки). Используются по очереди, если основной адрес не отвечает, возвращает ошибку или закрыт Cloudflare-проверкой. Рабочее зеркало запоминается до перезапуска." })}
            ${textField({ name: "rutracker_base_url", label: "Основной адрес RuTracker", value: values.rutracker_base_url, placeholder: "https://rutracker.org", span: true, hint: "Поиск идёт по разделам кино, сериалов, мультфильмов и аниме RuTracker. Если адрес недоступен, СериалХаб автоматически попробует зеркала из списка ниже." })}
            ${textField({ name: "rutracker_mirrors", label: "Зеркала RuTracker", value: values.rutracker_mirrors, placeholder: "https://rutracker.org, https://rutracker.net", span: true, hint: "Дополнительные адреса через запятую. Используются по очереди, если основной адрес не отвечает или закрыт Cloudflare-проверкой." })}
            ${textField({ name: "rutracker_username", label: "Логин RuTracker", value: values.rutracker_username, placeholder: "Ваш логин на форуме", hint: "Необязательно, если указан Cookie. Поиск RuTracker доступен только после входа." })}
            ${textField({ name: "rutracker_password", label: "Пароль RuTracker", secret: true, clearable: true, secretSet: rutrackerPasswordSet, placeholder: SECRET_PLACEHOLDERS.rutracker_password, hint: "Пароль от аккаунта RuTracker. Хранится локально и не показывается после сохранения." })}
            ${textField({ name: "rutracker_cookie", label: "Cookie RuTracker", secret: true, clearable: true, secretSet: rutrackerCookieSet, placeholder: SECRET_PLACEHOLDERS.rutracker_cookie, span: true, hint: "Альтернатива логину и паролю, помогает обойти Cloudflare-проверку. Скопируйте заголовок Cookie из браузера после входа на rutracker.org (нужны как минимум <code>bb_session</code> и <code>cf_clearance</code>). Сессия используется только на сервере СериалХаб." })}
            <div class="field span-2">
              ${switchField({ name: "megapeer_enabled", label: "MegaPeer", text: "Публичный русский трекер: фильмы и сериалы, мультипликация. Без регистрации; magnet получается со страницы раздачи на сервере.", checked: Boolean(values.megapeer_enabled) })}
            </div>
            ${textField({ name: "megapeer_base_url", label: "Основной адрес MegaPeer", value: values.megapeer_base_url, placeholder: "https://megapeer.vip", span: true, hint: "Поиск идёт по разделам «Наши фильмы», «Зарубежные фильмы», «Наши сериалы», «Зарубежные сериалы» и «Мультипликация». Если адрес недоступен, СериалХаб попробует зеркала из списка ниже." })}
            ${textField({ name: "megapeer_mirrors", label: "Зеркала MegaPeer", value: values.megapeer_mirrors, placeholder: "https://megapeer.vip, https://megapeer.top", span: true, hint: "Дополнительные адреса через запятую. Используются по очереди, если основной адрес не отвечает или возвращает ошибку. MegaPeer ограничивает частоту запросов — поиск выполняется последовательно." })}
            <div class="field span-2">
              ${switchField({ name: "torrentgalaxy_enabled", label: "TorrentGalaxy", text: "Публичный трекер с англоязычными и международными раздачами. Magnet-ссылка уже есть в результатах поиска.", checked: Boolean(values.torrentgalaxy_enabled) })}
            </div>
            ${textField({ name: "torrentgalaxy_base_url", label: "Основной адрес TorrentGalaxy", value: values.torrentgalaxy_base_url, placeholder: "https://torrentgalaxy.one", span: true, hint: "Поиск идёт по категориям Movies и TV (для мультипликации — по всей выдаче). Если адрес недоступен, СериалХаб попробует зеркала из списка ниже." })}
            ${textField({ name: "torrentgalaxy_mirrors", label: "Зеркала TorrentGalaxy", value: values.torrentgalaxy_mirrors, placeholder: "https://torrentgalaxy.one, https://torrentgalaxy.online, https://torrentgalaxy.info", span: true, hint: "Дополнительные адреса через запятую. Если основной адрес недоступен или возвращает JS-проверку, поиск автоматически идёт через зеркала." })}
            <div class="field span-2">
              ${switchField({ name: "piratebay_enabled", label: "The Pirate Bay", text: "Публичный трекер (JSON API apibay.org): фильмы и сериалы, magnet строится по info-hash раздачи.", checked: Boolean(values.piratebay_enabled) })}
            </div>
            ${textField({ name: "piratebay_base_url", label: "Основной адрес Pirate Bay", value: values.piratebay_base_url, placeholder: "https://apibay.org", span: true, hint: "Адрес JSON API apibay.org. Если он недоступен, СериалХаб попробует зеркала из списка ниже." })}
            ${textField({ name: "piratebay_mirrors", label: "Зеркала Pirate Bay", value: values.piratebay_mirrors, placeholder: "https://apibay.org", span: true, hint: "Дополнительные адреса через запятую. Указывайте только зеркала с совместимым API apibay (<code>/q.php</code>)." })}
            ${textField({ name: "prowlarr_url", label: "Адрес Prowlarr", value: values.prowlarr_url, placeholder: "http://localhost:9696", hint: "Необязательно. Например, http://host.docker.internal:9696 из Docker." })}
            ${textField({ name: "prowlarr_api_key", label: "API-ключ Prowlarr", secret: true, clearable: true, secretSet: prowlarrSet, placeholder: SECRET_PLACEHOLDERS.prowlarr_api_key, hint: "Находится в Prowlarr: Settings → General → API Key." })}
          </div>
          <div style="margin-top:18px;display:flex;gap:14px;flex-wrap:wrap">
            ${testRow("rutor", "Проверить Rutor")}
            ${testRow("rutracker", "Проверить RuTracker")}
            ${testRow("megapeer", "Проверить MegaPeer")}
            ${testRow("torrentgalaxy", "Проверить TorrentGalaxy")}
            ${testRow("piratebay", "Проверить Pirate Bay")}
            ${testRow("prowlarr", "Проверить Prowlarr")}
          </div>
        </section>

        <section class="panel" style="margin-top:18px">
          <div class="settings-section-head">
            <div class="settings-section-icon" style="background:var(--purple-soft);color:var(--purple)">${icon("bell")}</div>
            <div>
              <h2>Мониторинг</h2>
              <p>Как часто СериалХаб проверяет подписки и ищет новые серии.</p>
            </div>
          </div>
          <div class="form-grid">
            <div class="field span-2">
              ${switchField({ name: "monitor_enabled", label: "Автоматически проверять подписки", text: "Фоновые проверки по расписанию. Ручная кнопка «Проверить» работает в любом случае.", checked: Boolean(values.monitor_enabled) })}
            </div>
            ${textField({ name: "monitor_interval_minutes", label: "Интервал проверки, минут", value: values.monitor_interval_minutes, type: "number", hint: "От 5 до 1440 минут. Новое значение применяется без перезапуска.", attrs: 'min="5" max="1440" step="1" inputmode="numeric"' })}
            ${textField({ name: "min_seeders_default", label: "Минимум сидеров для новых подписок", value: values.min_seeders_default, type: "number", hint: "От 0 до 1000. Можно изменить отдельно для каждой подписки.", attrs: 'min="0" max="1000" step="1" inputmode="numeric"' })}
          </div>
        </section>

        <section class="panel" style="margin-top:18px">
          <div class="settings-section-head">
            <div class="settings-section-icon" style="background:var(--green-soft);color:var(--green)">${icon("database")}</div>
            <div>
              <h2>Кэширование</h2>
              <p>Сохранённые ответы трекеров и метаданных уменьшают число внешних запросов и помогают переживать блокировки и временные сбои. При недоступности сервиса используется последняя удачная копия. Значение 0 отключает кэш.</p>
            </div>
          </div>
          <div class="form-grid">
            ${textField({ name: "search_cache_minutes", label: "Кэш поиска раздач, минут", value: values.search_cache_minutes, type: "number", hint: "От 0 до 1440. Одинаковые запросы к Rutor, RuTracker, MegaPeer, TorrentGalaxy, Pirate Bay и Prowlarr не повторяются до истечения срока. Пустая выдача и ошибки кэшируются короче.", attrs: 'min="0" max="1440" step="1" inputmode="numeric"' })}
            ${textField({ name: "metadata_cache_minutes", label: "Кэш метаданных и дат выхода, минут", value: values.metadata_cache_minutes, type: "number", hint: "От 0 до 10080. Карточки сериалов/фильмов и обновление дат выхода в мониторинге (TMDB, Кинопоиск) запрашиваются не чаще указанного интервала. Магнит-ссылки тем кэшируются надолго.", attrs: 'min="0" max="10080" step="1" inputmode="numeric"' })}
            ${textField({ name: "catalog_cache_minutes", label: "Кэш каталога, минут", value: values.catalog_cache_minutes, type: "number", hint: "От 0 до 1440. Страницы каталога и поиска по названию (TMDB, Кинопоиск) сохраняются локально.", attrs: 'min="0" max="1440" step="1" inputmode="numeric"' })}
          </div>
        </section>

        <div class="settings-actions-bar">
          <div data-dirty-note class="saved-note">${icon("check-circle")} Все изменения сохранены</div>
          <div class="form-actions">
            <button class="btn btn-ghost" type="button" data-reset-settings disabled>Сбросить</button>
            <button class="btn btn-primary" type="submit" data-save-settings disabled>${icon("check")} Сохранить настройки</button>
          </div>
        </div>
      </form>

      <aside class="settings-aside" data-settings-aside>${asideHtml(status)}</aside>
    </div>`;

  const form = root.querySelector("[data-settings-form]");
  const aside = root.querySelector("[data-settings-aside]");
  const dirtyNote = root.querySelector("[data-dirty-note]");
  const saveBtn = root.querySelector("[data-save-settings]");
  const resetBtn = root.querySelector("[data-reset-settings]");
  const clearSet = new Set();
  let savedSnapshot = "";
  let saving = false;

  const inputOf = (name) => form.elements.namedItem(name);

  const collect = () => {
    const out = {};
    for (const name of Object.keys(values)) {
      if (SECRET_FIELDS.includes(name)) continue;
      const el = inputOf(name);
      if (!el) continue;
      if (el.type === "checkbox") out[name] = el.checked;
      else if (el.type === "number") out[name] = el.value === "" ? "" : Number(el.value);
      else out[name] = String(el.value).trim();
    }
    return out;
  };

  const secretInputs = () => SECRET_FIELDS.map((name) => inputOf(name)).filter(Boolean);
  const hasSecretInput = () => secretInputs().some((el) => el.value.trim() !== "");

  const isDirty = () => JSON.stringify(collect()) !== savedSnapshot || clearSet.size > 0 || hasSecretInput();

  const updateDirty = () => {
    const dirty = isDirty();
    saveBtn.disabled = !dirty || saving;
    resetBtn.disabled = !dirty || saving;
    if (dirty) {
      dirtyNote.className = "dirty-note";
      dirtyNote.innerHTML = `${icon("alert-triangle")} Есть несохранённые изменения`;
    } else {
      dirtyNote.className = "saved-note";
      dirtyNote.innerHTML = `${icon("check-circle")} Все изменения сохранены`;
    }
  };

  const setPlaceholder = (name) => {
    const el = inputOf(name);
    if (!el) return;
    const flagName = `${name}_set`;
    const stored = Boolean(values[flagName]);
    if (clearSet.has(name)) {
      el.placeholder = "Будет очищено после сохранения";
    } else {
      el.placeholder = stored ? "Сохранён — оставьте пустым, чтобы не менять" : SECRET_PLACEHOLDERS[name];
    }
  };

  const updateSecretUi = () => {
    for (const name of SECRET_FIELDS) {
      const el = inputOf(name);
      if (!el) continue;
      const stored = Boolean(values[`${name}_set`]);
      const badge = form.querySelector(`[data-secret-badge="${name}"]`);
      const clearBtn = form.querySelector(`[data-clear-secret="${name}"]`);
      if (badge) badge.hidden = !stored || clearSet.has(name);
      if (clearBtn) {
        clearBtn.hidden = !stored;
        clearBtn.textContent = clearSet.has(name) ? "Вернуть" : "Очистить";
      }
      setPlaceholder(name);
    }
  };

  const hydrateAside = () => {
    aside.innerHTML = asideHtml(state.status || {});
    const refreshBtn = aside.querySelector("[data-refresh-status]");
    if (refreshBtn) {
      refreshBtn.addEventListener("click", async () => {
        await refreshStatus();
        hydrateAside();
      });
    }
  };
  hydrateAside();

  aside.addEventListener("click", async (event) => {
    if (!event.target.closest("[data-logout]")) return;
    try {
      await api("/auth/logout", { method: "POST" });
    } catch {
      /* reload will show the login screen anyway */
    }
    window.location.reload();
  });

  savedSnapshot = JSON.stringify(collect());
  updateDirty();

  form.addEventListener("input", (event) => {
    const target = event.target;
    if (target?.name && SECRET_FIELDS.includes(target.name) && target.value.trim() !== "") {
      // Typing a new secret overrides a pending clear.
      if (clearSet.has(target.name)) {
        clearSet.delete(target.name);
        updateSecretUi();
      }
    }
    updateDirty();
  });
  form.addEventListener("change", (event) => {
    const target = event.target;
    if (target?.name === "kinopoisk_api") {
      const baseEl = inputOf("kinopoisk_base_url");
      if (baseEl) {
        const current = String(baseEl.value || "").trim().replace(/\/+$/, "");
        if (target.value === "kinopoiskapiunofficial") {
          if (!current || current === "https://api.poiskkino.dev" || current === "https://eu-api.poiskkino.dev") {
            baseEl.value = "https://kinopoiskapiunofficial.tech";
          }
        } else if (target.value === "poiskkino") {
          if (!current || current === "https://kinopoiskapiunofficial.tech") {
            baseEl.value = "https://api.poiskkino.dev";
          }
        }
      }
    }
    updateDirty();
  });

  form.addEventListener("click", (event) => {
    const toggle = event.target.closest("[data-toggle-secret]");
    if (toggle) {
      const el = inputOf(toggle.dataset.toggleSecret);
      if (!el) return;
      const reveal = el.type === "password";
      el.type = reveal ? "text" : "password";
      toggle.innerHTML = icon(reveal ? "eye-off" : "eye");
      return;
    }
    const clearBtn = event.target.closest("[data-clear-secret]");
    if (clearBtn) {
      const name = clearBtn.dataset.clearSecret;
      const el = inputOf(name);
      if (clearSet.has(name)) {
        clearSet.delete(name);
        updateSecretUi();
        updateDirty();
      } else {
        clearSet.add(name);
        if (el) el.value = "";
        updateSecretUi();
        updateDirty();
      }
    }
  });

  form.addEventListener("focusout", (event) => {
    const target = event.target;
    if (!target?.name || !SECRET_FIELDS.includes(target.name)) return;
    if (clearSet.has(target.name) && target.value.trim() !== "") {
      clearSet.delete(target.name);
      updateSecretUi();
      updateDirty();
    }
  });

  const validate = () => {
    const data = collect();
    for (const [name, value] of Object.entries(data)) {
      if (typeof value === "string" && value === "" && ["qbittorrent_url", "rutor_base_url", "rutracker_base_url", "megapeer_base_url", "torrentgalaxy_base_url", "piratebay_base_url"].includes(name)) {
        const labels = {
          qbittorrent_url: "Укажите адрес WebUI qBittorrent",
          rutor_base_url: "Укажите адрес Rutor",
          rutracker_base_url: "Укажите адрес RuTracker",
          megapeer_base_url: "Укажите адрес MegaPeer",
          torrentgalaxy_base_url: "Укажите адрес TorrentGalaxy",
          piratebay_base_url: "Укажите адрес Pirate Bay",
        };
        return { field: name, message: labels[name] };
      }
      if (typeof value === "string" && value !== "" && ["qbittorrent_url", "rutor_base_url", "rutracker_base_url", "megapeer_base_url", "torrentgalaxy_base_url", "piratebay_base_url", "prowlarr_url", "kinopoisk_base_url", "jellyfin_url"].includes(name)) {
        if (!/^https?:\/\/[^\s/]+/i.test(value)) {
          return { field: name, message: "Адрес должен начинаться с http:// или https:// и содержать домен" };
        }
      }
      if (name.endsWith("_mirrors") && typeof value === "string" && value.trim() !== "") {
        const mirrors = value.split(/[\s,;]+/).map((part) => part.trim()).filter(Boolean);
        if (mirrors.length > 10) {
          return { field: name, message: "Можно указать не более 10 зеркал" };
        }
        for (const mirror of mirrors) {
          if (!/^https?:\/\/[^\s/]+/i.test(mirror)) {
            return { field: name, message: "Каждое зеркало должно начинаться с http:// или https:// и содержать домен" };
          }
        }
      }
      if (name === "monitor_interval_minutes" && (value === "" || !Number.isFinite(value) || value < 5 || value > 1440)) {
        return { field: name, message: "Интервал проверки должен быть числом от 5 до 1440 минут" };
      }
      if (name === "min_seeders_default" && (value === "" || !Number.isFinite(value) || value < 0 || value > 1000)) {
        return { field: name, message: "Минимум сидеров должен быть числом от 0 до 1000" };
      }
      const cacheLimits = {
        search_cache_minutes: { min: 0, max: 1440, label: "Кэш поиска раздач" },
        metadata_cache_minutes: { min: 0, max: 10080, label: "Кэш метаданных" },
        catalog_cache_minutes: { min: 0, max: 1440, label: "Кэш каталога" },
      };
      if (cacheLimits[name] && (value === "" || !Number.isFinite(value) || value < cacheLimits[name].min || value > cacheLimits[name].max)) {
        return { field: name, message: `${cacheLimits[name].label} должен быть числом от ${cacheLimits[name].min} до ${cacheLimits[name].max} минут` };
      }
    }
    return null;
  };

  const clearFieldError = () => {
    form.querySelectorAll(".field-error[data-client-error]").forEach((el) => el.remove());
  };

  const resetForm = () => {
    clearFieldError();
    clearSet.clear();
    for (const [name, value] of Object.entries(values)) {
      const el = inputOf(name);
      if (!el) continue;
      if (SECRET_FIELDS.includes(name)) {
        el.value = "";
        el.type = "password";
        const toggle = form.querySelector(`[data-toggle-secret="${name}"]`);
        if (toggle) toggle.innerHTML = icon("eye");
      } else if (el.type === "checkbox") {
        el.checked = Boolean(value);
      } else {
        el.value = value ?? "";
      }
    }
    updateSecretUi();
    updateDirty();
  };

  resetBtn.addEventListener("click", resetForm);

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    clearFieldError();
    const problem = validate();
    if (problem) {
      const el = inputOf(problem.field);
      const field = el?.closest(".field");
      if (field) {
        const note = document.createElement("div");
        note.className = "field-error";
        note.dataset.clientError = "1";
        note.textContent = problem.message;
        field.appendChild(note);
      }
      toast(problem.message, "error", 5500);
      if (el) el.focus();
      return;
    }

    const data = collect();
    const body = {};
    for (const [name, value] of Object.entries(data)) {
      if (name.endsWith("_set")) continue;
      body[name] = value;
    }
    for (const name of SECRET_FIELDS) {
      const el = inputOf(name);
      if (el && el.value.trim() !== "") body[name] = el.value.trim();
    }
    body.clear_fields = Array.from(clearSet);

    saving = true;
    updateDirty();
    setLoading(saveBtn, true, "Сохраняем…");
    try {
      const res = await api("/settings", { method: "PUT", body });
      values = res.values;
      state.settings = res.values;
      clearSet.clear();
      for (const name of SECRET_FIELDS) {
        const el = inputOf(name);
        if (el) {
          el.value = "";
          el.type = "password";
          const toggle = form.querySelector(`[data-toggle-secret="${name}"]`);
          if (toggle) toggle.innerHTML = icon("eye");
        }
      }
      for (const name of ["qbittorrent_url", "rutor_base_url", "rutor_mirrors", "rutracker_base_url", "rutracker_mirrors", "rutracker_username", "megapeer_base_url", "megapeer_mirrors", "torrentgalaxy_base_url", "torrentgalaxy_mirrors", "piratebay_base_url", "piratebay_mirrors", "prowlarr_url", "kinopoisk_base_url", "kinopoisk_api", "jellyfin_url", "metadata_provider", "monitor_interval_minutes", "min_seeders_default"]) {
        const el = inputOf(name);
        if (el) el.value = values[name] ?? "";
      }
      savedSnapshot = JSON.stringify(collect());
      updateSecretUi();
      saving = false;
      setLoading(saveBtn, false);
      updateDirty();
      toast("Настройки сохранены", "success");
      await refreshStatus();
      updateChrome();
      hydrateAside();
    } catch (err) {
      saving = false;
      setLoading(saveBtn, false);
      updateDirty();
      toast(err.message || "Не удалось сохранить настройки", "error", 6500);
    }
  });

  // Connection tests ------------------------------------------------------
  const testOverrides = (service) => {
    const data = collect();
    const overrides = {};
    if (service === "qbittorrent") {
      overrides.qbittorrent_url = data.qbittorrent_url;
      overrides.qbittorrent_username = data.qbittorrent_username;
      overrides.qbittorrent_verify_ssl = data.qbittorrent_verify_ssl;
      const pw = inputOf("qbittorrent_password")?.value.trim();
      if (pw) overrides.qbittorrent_password = pw;
      const apiKey = inputOf("qbittorrent_api_key")?.value.trim();
      if (apiKey) overrides.qbittorrent_api_key = apiKey;
    } else if (service === "tmdb") {
      const key = inputOf("tmdb_api_key")?.value.trim();
      if (key) overrides.tmdb_api_key = key;
    } else if (service === "kinopoisk") {
      const key = inputOf("kinopoisk_api_key")?.value.trim();
      if (key) overrides.kinopoisk_api_key = key;
      overrides.kinopoisk_base_url = data.kinopoisk_base_url;
      overrides.kinopoisk_api = data.kinopoisk_api;
    } else if (service === "rutor") {
      overrides.rutor_base_url = data.rutor_base_url;
      overrides.rutor_mirrors = data.rutor_mirrors;
    } else if (service === "rutracker") {
      overrides.rutracker_base_url = data.rutracker_base_url;
      overrides.rutracker_mirrors = data.rutracker_mirrors;
      overrides.rutracker_username = data.rutracker_username;
      const password = inputOf("rutracker_password")?.value.trim();
      if (password) overrides.rutracker_password = password;
      const cookie = inputOf("rutracker_cookie")?.value.trim();
      if (cookie) overrides.rutracker_cookie = cookie;
    } else if (service === "megapeer" || service === "torrentgalaxy" || service === "piratebay") {
      overrides[`${service}_base_url`] = data[`${service}_base_url`];
      overrides[`${service}_mirrors`] = data[`${service}_mirrors`];
    } else if (service === "prowlarr") {
      overrides.prowlarr_url = data.prowlarr_url;
      const key = inputOf("prowlarr_api_key")?.value.trim();
      if (key) overrides.prowlarr_api_key = key;
    } else if (service === "jellyfin") {
      overrides.jellyfin_url = data.jellyfin_url;
      const key = inputOf("jellyfin_api_key")?.value.trim();
      if (key) overrides.jellyfin_api_key = key;
    }
    return overrides;
  };

  form.addEventListener("click", async (event) => {
    const btn = event.target.closest("[data-test]");
    if (!btn) return;
    const service = btn.dataset.test;
    const resultEl = form.querySelector(`[data-test-result="${service}"]`);
    const showResult = (stateName, text) => {
      if (!resultEl) return;
      resultEl.hidden = false;
      resultEl.className = `test-result ${stateName}`;
      const ic = stateName === "ok" ? "check-circle" : stateName === "fail" ? "alert-circle" : null;
      resultEl.innerHTML = ic ? `${icon(ic)}<span>${esc(text)}</span>` : `<span class="spinner spinner-sm"></span><span>${esc(text)}</span>`;
    };
    showResult("pending", "Проверяем подключение…");
    setLoading(btn, true);
    try {
      const res = await api("/settings/test", { method: "POST", body: { service, overrides: testOverrides(service) } });
      showResult(res.ok ? "ok" : "fail", res.message || (res.ok ? "Подключение работает" : "Проверка не удалась"));
      if (res.ok && service === "qbittorrent") {
        await refreshStatus();
        hydrateAside();
      }
    } catch (err) {
      showResult("fail", err.message || "Не удалось выполнить проверку");
    } finally {
      setLoading(btn, false);
    }
  });

  // Keep the aside in sync when status changes elsewhere in the app.
  const offStatus = on("status", () => hydrateAside());

  return () => {
    offStatus();
  };
}
