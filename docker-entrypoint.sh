#!/bin/sh
# СериалХаб — точка входа контейнера.
#
# Старые образы (до 1.2.1 включительно) работали от root и создавали
# ./data/serialhub.db с владельцем root. С 1.2.1 приложение работает от
# непривилегированного пользователя serialhub (uid 1000), поэтому после
# обновления база может оказаться недоступной для записи.
#
# Если контейнер запущен от root (docker-compose.yml задаёт user: "0:0" и
# оставляет только нужные capabilities), entrypoint исправляет владельца
# каталога данных и сразу сбрасывает привилегии до PUID:PGID (по умолчанию
# 1000:1000). Если контейнер запущен от непривилегированного пользователя,
# entrypoint только проверяет доступность каталога и печатает понятную
# инструкцию при ошибке.
set -eu

PUID="${PUID:-1000}"
PGID="${PGID:-1000}"
DATABASE_PATH="${DATABASE_PATH:-/data/serialhub.db}"
DATA_DIR="$(dirname "$DATABASE_PATH")"

if [ "$(id -u)" = "0" ]; then
  if ! mkdir -p "$DATA_DIR" 2>/dev/null; then
    echo "СериалХаб: не удалось создать каталог данных $DATA_DIR." >&2
    echo "Корневая файловая система контейнера доступна только для чтения." >&2
    echo "Смонтируйте том с данными: -v ./data:/data (или volumes: ./data:/data в docker-compose.yml) и перезапустите контейнер." >&2
    exit 1
  fi

  # chown нужен только при обновлении со старых образов; на каждый запуск
  # это один системный вызов для каталога и нескольких файлов SQLite.
  chown "$PUID:$PGID" "$DATA_DIR" 2>/dev/null || true
  for entry in "$DATA_DIR"/* "$DATA_DIR"/.[!.]* "$DATA_DIR"/..?*; do
    [ -e "$entry" ] || continue
    chown "$PUID:$PGID" "$entry" 2>/dev/null || true
  done

  if ! su-exec "$PUID:$PGID" test -w "$DATA_DIR"; then
    echo "СериалХаб: каталог данных $DATA_DIR недоступен для записи пользователю $PUID:$PGID." >&2
    echo "Проверьте, что каталог ./data на хосте смонтирован в контейнер с правом записи." >&2
    exit 1
  fi

  exec su-exec "$PUID:$PGID" "$@"
fi

if ! test -w "$DATA_DIR" || { [ -e "$DATABASE_PATH" ] && [ ! -w "$DATABASE_PATH" ]; }; then
  echo "СериалХаб: нет прав на запись в базу данных $DATABASE_PATH (uid $(id -u))." >&2
  echo "Скорее всего, каталог ./data создан старой версией образа (от root)." >&2
  echo "Исправьте владельца каталога на хосте: sudo chown -R 1000:1000 ./data" >&2
  echo "или обновите docker-compose.yml из репозитория — entrypoint исправит права автоматически." >&2
  exit 1
fi

exec "$@"
