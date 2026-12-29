# TURN для голосовых и видеозвонков

Оба примера используют [официальный образ coturn](https://github.com/coturn/coturn/tree/master/docker/coturn) с зафиксированной версией. Calls и coturn получают общий секрет. Участники принятого вызова получают только временные имя и пароль. Синхронизируйте часы серверов. Секреты и закрытые ключи храните вне репозитория.

## Проверка на одном компьютере

Нужны Docker Compose, зависимости проекта в `backend/.venv` и `client/node_modules`, а также Chromium для Playwright. Команды запускаются из корня проекта в одной оболочке. При необходимости установите браузер командой `pnpm --dir client exec playwright install chromium`.

Создайте тестовый секрет в отдельном каталоге с доступом только для владельца. Контейнер запускается от UID 65534 и получает файл через монтирование только для чтения.

```sh
turn_test="$(mktemp -d)"
openssl rand -hex 32 > "$turn_test/turn.secret"
chmod 0444 "$turn_test/turn.secret"
(
  umask 077
  {
    printf 'TURN_SECRET_FILE=%s/turn.secret\n' "$turn_test"
    printf 'SIMPLECHAT_TURN_SECRET=%s\n' "$(cat "$turn_test/turn.secret")"
    printf 'SIMPLECHAT_TURN_URLS=turn:127.0.0.1:55347?transport=udp,turn:127.0.0.1:55347?transport=tcp\n'
  } > "$turn_test/turn.env"
)
docker compose -p simplechat-turn-test --env-file "$turn_test/turn.env" -f ops/turn/compose.yaml up -d
node --env-file="$turn_test/turn.env" ops/turn/check.mjs
```

[Проверка](check.mjs) локально создаёт временные учётные данные через [CallConfig](../../backend/src/simplechat/calls/infrastructure/config.py) из сервиса Calls. Она отключает прямой UDP в Chromium и оставляет WebRTC автоматический выбор маршрута. Тест проходит, когда оба участника видят выбранную пару `relay` ↔ `relay`, подключены к TURN по TCP и приняли больше десяти аудиопакетов и декодировали больше десяти видеокадров. Виртуальные микрофон, камера и локальный обмен SDP позволяют проверить ретрансляцию отдельно от входа в чат, сигналинга и APNs.

Стенд публикует только `127.0.0.1:55347` по UDP и TCP. Клиенты подключаются с этого компьютера. TURN разрешает пересылку только между собственными выделенными адресами. Для проверки через интерфейс включите [пилот звонков](../../docs/calls.md#настройки-пилота) на отдельном стенде. Передайте `SIMPLECHAT_TURN_URLS` и `SIMPLECHAT_TURN_SECRET` из `turn.env` и `SIMPLECHAT_TURN_RELAY_ONLY=1` только в Calls. При подключении физического iPhone используйте отдельный узел, доступный телефону.

После проверки остановите тестовый проект и удалите созданный для этой проверки временный каталог.

```sh
docker compose -p simplechat-turn-test --env-file "$turn_test/turn.env" -f ops/turn/compose.yaml down
```

## Пример для выделенного узла Linux

[production.yaml](production.yaml) рассчитан на отдельный сервер с публичным IPv4 непосредственно на интерфейсе. Из-за `network_mode: host` сервис слушает указанный адрес прямо на хосте. Перед запуском настройте DNS, межсетевой экран и сертификат TLS. При размещении за NAT потребуется отдельно настроить [`external-ip` и отображение портов](https://github.com/coturn/coturn/blob/master/examples/etc/turnserver.conf).

| Назначение | Входящие порты |
|---|---|
| STUN и TURN | 3478/UDP и 3478/TCP |
| TURN через TLS | 5349/TCP |
| Передача пакетов между TURN и участниками | 49160–49259/UDP |

Подготовьте файл `/etc/simplechat/turn.env` для Compose и замените демонстрационные значения. В `turn.secret` сохраните отдельную строку из 64 шестнадцатеричных символов, полученную через `openssl rand -hex 32`. Предоставьте контейнеру с UID и GID 65534 доступ на чтение к смонтированным файлам. Ограничьте доступ к каталогу и файлам на хосте.

```dotenv
TURN_REALM=turn.example.com
TURN_IP=203.0.113.10
TURN_CERT=/etc/simplechat/turn/fullchain.pem
TURN_KEY=/etc/simplechat/turn/privkey.pem
TURN_SECRET_FILE=/etc/simplechat/turn/turn.secret
TURN_MAX_BPS=393216
```

```sh
docker compose -p simplechat-turn --env-file /etc/simplechat/turn.env -f ops/turn/production.yaml up -d
```

В окружении Calls укажите `SIMPLECHAT_TURN_SECRET` со значением из `turn.secret` и задайте адреса сервера.

```dotenv
SIMPLECHAT_TURN_URLS=stun:turn.example.com:3478,turn:turn.example.com:3478?transport=udp,turn:turn.example.com:3478?transport=tcp,turns:turn.example.com:5349?transport=tcp
SIMPLECHAT_TURN_RELAY_ONLY=0
```

Для пилота задайте `SIMPLECHAT_CALLS=1` и одинаковый непустой список `SIMPLECHAT_CALLS_ACCOUNTS` в Calls, Realtime и Notifications. Изменения только в настройках TURN можно применить через [обновление Calls](../../docs/calls.md#обновить-calls-и-возобновить-звонки). Проверьте TLS, двусторонний звук на разных сетях и отдельный вызов с принудительной ретрансляцией. После проверки верните автоматический выбор маршрута. При обновлении сертификата пересоздайте контейнер с новыми файлами в согласованное окно обслуживания.

[Конфигурация](start.sh) ограничивает число одновременных выделений адресов и пропускную способность каждого из них. `TURN_MAX_BPS` задаёт положительный лимит в байтах в секунду на каждое направление одной сессии. Без настройки производственный шаблон сохраняет прежние 131072 Б/с, около 1,05 Мбит/с. Тестовый шаблон и пример для видео используют 393216 Б/с, около 3,15 Мбит/с. Сохраняйте запас для голоса и служебного трафика. Если coturn уже установлен отдельно, аналогичная настройка в `turnserver.conf` называется `max-bps`. Лимит задаётся в окружении coturn.

Подберите лимиты под ожидаемую нагрузку. Добавьте к запретам адресов назначения все служебные сети вашей инфраструктуры. Не открывайте административные интерфейсы coturn и не сохраняйте адреса участников или учётные данные в журналах.
