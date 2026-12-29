# LiveKit для групповых звонков

[План](../../docs/group-calls-plan.md) · [Результаты измерений](REPORT.md) · [Личные звонки](../../docs/calls.md) · [Стенд с перепиской](../load/group_calls.py)

LiveKit включается отдельным [файлом Compose](../../backend/livekit.compose.yaml). Без него в стандартном стеке нет дополнительного контейнера. Используем [LiveKit 1.14.1](https://github.com/livekit/livekit/releases/tag/v1.14.1) с зафиксированным digest. Шлюз и SFU запускаются в одном контейнере с запретом записи и без привилегий. Падение шлюза завершает медиасервер. Комнаты не восстанавливаются из старых токенов.

**Режим доверия.** Узел SFU имеет доступ к передаваемому медиа. Запись и клиентское сквозное шифрование в этом пилоте отсутствуют. Не отправляйте реальные разговоры через тестовую заглушку, описанную ниже.

## Сервер SimpleChat

Для первого запуска на отдельном стенде из корня проекта нужны Docker Compose, Node и pnpm. Сначала ограничьте пилот тестовыми аккаунтами. Значения `SIMPLECHAT_GROUP_ACCOUNTS` и `SIMPLECHAT_GROUP_CHATS` задают UUID организаторов и групп через запятую. Пустой список снимает соответствующее ограничение.

```sh
export SIMPLECHAT_GROUP_CALLS=1
export SIMPLECHAT_GROUP_ACCOUNTS='UUID-организатора'
export SIMPLECHAT_GROUP_CHATS='UUID-группы'
export SIMPLECHAT_GROUP_LIMIT=3
export SIMPLECHAT_GROUP_MAX_ROOMS=1
export SIMPLECHAT_GROUP_VIDEO=1
./simplechat prepare-env
./simplechat up
curl -fsS http://127.0.0.1:17880/health
```

Сохраните переменные в окружении при последующих запусках. Для управления через Compose напрямую применяйте оба файла при сборке, запуске и обновлениях. Сервис `livekit` обязательно указывайте явно, он запускается независимо от Web.

```sh
docker compose --project-directory backend -f backend/compose.yaml -f backend/livekit.compose.yaml config --quiet
docker compose --project-directory backend -f backend/compose.yaml -f backend/livekit.compose.yaml up -d --wait --build web livekit
```

Для отдельного теста на одном компьютере подходят значения по умолчанию. Из приложения или браузера на другом устройстве понадобится публичный адрес по WSS и корректная маршрутизация медиа. Разрешайте по одному дополнительные режимы `SIMPLECHAT_GROUP_EXTERNAL`, `SIMPLECHAT_GROUP_GUESTS`, `SIMPLECHAT_GROUP_SCREEN` и `SIMPLECHAT_GROUP_INVITES` после проверки базового звонка.

| Настройка | Назначение |
|---|---|
| `SIMPLECHAT_LIVEKIT_KEY` | Идентификатор ключа LiveKit |
| `SIMPLECHAT_LIVEKIT_SECRET` | Подпись токенов, команд RoomService и обратных вызовов LiveKit |
| `SIMPLECHAT_SFU_SECRET` | Отдельный секрет проверки доступа через Calls |
| `SIMPLECHAT_WEB_ORIGIN` | Точный origin браузера со схемой и нестандартным портом, без пути и завершающего слеша |
| `SIMPLECHAT_LIVEKIT_URL` | Публичный URL сигнализации, без `/rtc`. По умолчанию `ws://127.0.0.1:17880` для локального теста |
| `SIMPLECHAT_SFU_PORT` | Порт шлюза на loopback хоста, по умолчанию 17880. Снаружи публикуйте его только через TLS |
| `SIMPLECHAT_SFU_BIND` | Адрес хоста для публикации портов медиа. По умолчанию `127.0.0.1` |
| `SIMPLECHAT_SFU_NODE_IP` | IP-адрес SFU, достижимый для клиента. По умолчанию `127.0.0.1` |
| `SIMPLECHAT_SFU_UDP_PORT`, `SIMPLECHAT_SFU_TCP_PORT` | Медиа по UDP 17882 и резервный путь ICE/TCP 17881 |
| `SIMPLECHAT_SFU_TURN`, `SIMPLECHAT_SFU_TURN_PORT` | Встроенный TURN/UDP с временными учётными данными LiveKit, по умолчанию выключен. Для включения установить `1` и открыть UDP 17883 |

Не передавайте ключи в клиент и не сохраняйте их в репозитории. Для двух секретов нужны разные случайные значения длиной от 32 байт. Синхронизируйте часы серверов. При ротации остановите выдачу новых допусков и дождитесь завершения активных звонков. Обновляйте ключи Calls и LiveKit одновременно.

### Публичный адрес и TLS

На узле с внешним обратным прокси выделите DNS-имя для сигнализации. В примере `meet.example.org` нужно заменить на свой домен. Прокси и порт 17880 здесь находятся на одном хосте. Публичный адрес Web остаётся обычным адресом SimpleChat.

```sh
export SIMPLECHAT_LIVEKIT_URL=wss://meet.example.org
export SIMPLECHAT_SFU_NODE_IP=203.0.113.12
export SIMPLECHAT_SFU_BIND=0.0.0.0
```

Пример Caddy для выделенного домена. Не включайте журнал запросов к этим маршрутам. При наличии общих логов, APM или прокси перед Caddy исключите исходный URI вместе с query string и заголовки авторизации из обычных запросов и сообщений об ошибках. SDK может помещать токен в `access_token`. До выпуска проверьте журналы на тестовых токенах, включая отказ и недоступность шлюза.

```caddy
meet.example.org {
    @signal path /rtc /rtc/validate /rtc/v1 /rtc/v1/validate
    handle @signal {
        reverse_proxy 127.0.0.1:17880 {
            header_up -Cookie
        }
    }
    respond 404
}
```

Вместо отдельного имени можно поместить тот же блок `handle @signal` перед обработчиком основного сайта и использовать `wss://<домен-Web>`. Служебные порты 7880, 7885 и 8080 в интернет не публикуются. Для публичной установки нужны доверенный сертификат и DNS. Пробросьте UDP/TCP-порты медиа с теми же номерами на узел SFU, минуя HTTP-прокси. Проверьте с внешней сети, из LAN за NAT и с мобильного оператора. Параметры [сетевых портов](https://docs.livekit.io/transport/self-hosting/ports-firewall/) и [размещение LiveKit](https://docs.livekit.io/transport/self-hosting/deployment/) различаются для облака и своего узла.

Встроенный TURN/UDP использует свой порт и временную авторизацию. Проверка принудительного relay на loopback использует только медиапорты этого контейнера. Для мобильных сетей с блокировкой UDP отдельно проверяйте ICE/TCP. TURN/TLS в этом профиле не настроен. [Существующий coturn](../turn/README.md) и ключи личных звонков остаются независимыми.

### Размещение SFU на отдельной машине

Для Raspberry Pi с ограниченным исходящим каналом предусмотрены два дополнительных файла Compose. Условие — существующая защищённая сеть между серверами. В примере внутренняя сторона чата доступна по VPN на `10.77.88.1`, медиасервер — на `10.77.88.2`. Подставьте адреса своих интерфейсов. Разрешите вход на приватные служебные порты только второму узлу. Внутренние запросы используют HTTP внутри защищённого канала. Не привязывайте служебные порты к внешнему адресу или `0.0.0.0`.

На обоих узлах задайте `SIMPLECHAT_CALLS_PRIVATE_IP`, `SIMPLECHAT_SFU_PRIVATE_IP`, один `SIMPLECHAT_WEB_ORIGIN`, три одинаковых значения для полей ключей из таблицы и один `SIMPLECHAT_LIVEKIT_URL`. Переносите только необходимые параметры. Ключи баз данных и остальной файл `backend/.env` медиасерверу не нужны.

1. На узле медиа примените настройки публичного IP, WSS, UDP и TCP из предыдущего раздела. Загрузите ключи в окружение и выполните `docker compose -p sc-media -f ops/livekit/remote/sfu.compose.yaml up -d --wait --build`. [Выделенный узел](remote/sfu.compose.yaml) публикует управление на приватном TCP 7880 и проверку доступности на TCP 8080. В контейнере имя `calls` указывает на VPN-адрес хоста чата.
2. На хосте чата подготовьте конфигурацию пилота. Для этой топологии применяйте [удалённый профиль](remote/chat.compose.yaml) командой `docker compose --project-directory backend -f backend/compose.yaml -f ops/livekit/remote/chat.compose.yaml up -d --wait --build web sfu-callback`. Обычная команда `./simplechat up` с групповыми звонками рассчитана на локальное размещение. На приватном TCP 8000 [Caddy](remote/Callback.Caddyfile) принимает только POST для авторизации и подписанных webhook.
3. До расширения пилота проверьте доступность из обеих сетей, потерю VPN, запрет повторного входа, фактическое завершение медиа и задержку внутреннего RPC. Для этого варианта проверены конфигурации Compose и Caddy. Испытание на двух физических хостах остаётся отдельной проверкой.

### Что проверяет шлюз

- Публичные обработчики разрешают только `GET /rtc`, `/rtc/v1` и их варианты `/validate`. Адрес `/health` оставьте для локальной диагностики. Проверяем Origin браузера, подпись, издателя, срок JWT, `roomJoin`, комнату и идентификатор участника. Каждый вход и восстановление подтверждаются у `POST /internal/group-calls/admit`. Разрешение на показ экрана проверяется отдельно.
- Шлюз исключает токен из query string и передаёт его в заголовке авторизации LiveKit. Сам сервер сигнализации слушает только `127.0.0.1:7885` внутри контейнера. Внутренний порт 7880 проксирует только RoomService. На нём доступен и `GET /metrics` с суммарными счётчиками допусков, отказов, ошибок Calls и принудительных отключений.
- Для [обновлённых токенов](https://docs.livekit.io/frontends/reference/tokens-grants/) действует та же проверка. Встроенный отзыв в версии 1.14.1 включён дополнительно. LiveKit отправляет подписанные события по `/internal/group-calls/webhook`. Наличие подключения сверяем напрямую через RoomService каждые 4 секунды для комнат, в которых были допущены клиенты.
- При отказе Calls в допуске вызываем `RemoveParticipant`. Если Calls не отвечает, после 15 секунд без подтверждения прав остаётся запас на следующий опрос и отключение до 30 секунд. Временная ошибка `ListParticipants` или `RemoveParticipant` допускает до двух повторов в пределах единого семисекундного окна. Если не удаётся прочитать состояние SFU или исключить клиента, шлюз завершает медиасервер. После такой остановки проверьте операцию в журнале, здоровье Calls, нагрузку узла и сеть перед повторным запуском.
- Для отката запретите новые входы, завершите комнаты и убедитесь в освобождении мест. Остановите `livekit` с теми же файлами Compose, отключите `SIMPLECHAT_GROUP_CALLS` и обновите Calls. Проверьте переписку и личный вызов. Остановка только контейнера SFU прерывает текущие групповые звонки.

## Изолированный тест без данных SimpleChat

Используется локальный mock Calls, который разрешает создавать произвольные тестовые комнаты. Запускайте только на своей машине, в отдельном проекте с одноразовыми ключами. Существующая установка SimpleChat для этого сценария не нужна. Установите зависимости в `client` и браузер `pnpm --dir client exec playwright install chromium`. Для запуска Go-тестов в `ops/livekit` выполните `go test -race -cover ./...` и `go vet ./...`.

Выполните из корня проекта в отдельной временной оболочке, чтобы сохранить рабочие ключи в основной сессии. Путь до [Compose заглушки](probe/compose.yaml) разрешается относительно первого файла Compose.

```sh
probe_name="sc-livekit-qa-$$"
export SIMPLECHAT_LIVEKIT_KEY="$(openssl rand -hex 12)"
export SIMPLECHAT_LIVEKIT_SECRET="$(openssl rand -hex 32)"
export SIMPLECHAT_SFU_SECRET="$(openssl rand -hex 32)"
export SIMPLECHAT_SFU_BIND=127.0.0.1 SIMPLECHAT_SFU_NODE_IP=127.0.0.1
export SIMPLECHAT_SFU_PROBE_CONTAINER="$probe_name-livekit-1"
probe_compose() {
  docker compose --env-file /dev/null -p "$probe_name" \
    -f backend/livekit.compose.yaml -f ops/livekit/probe/compose.yaml "$@"
}
probe_compose up -d --wait --build

node ops/livekit/probe/benchmark.mjs 3 10 video revoke
node ops/livekit/probe/benchmark.mjs 3 5 audio outage
node ops/livekit/probe/benchmark.mjs 3 5 video reconnect tcp
node ops/livekit/probe/benchmark.mjs 3 5 screen leave
export SIMPLECHAT_SFU_TURN=1
probe_compose up -d --wait livekit
node ops/livekit/probe/benchmark.mjs 3 5 video revoke turn
```

Аргументы — 3/4/6/8 участников, длительность в секундах, профиль `audio`, `one`, `video` или `screen`, сценарий `revoke`, `outage`, `reconnect` или `leave` и маршрут `auto`, `tcp` или `turn`. В профиле `screen` передаётся тестовое полотно без захвата рабочего стола. При `outage` стенд отвечает кодом 503 на проверку доступа. Тест TCP отбрасывает удалённые UDP-кандидаты и проверяет выбранную пару. Проверка TURN требует relay у каждого клиента. Одновременно изменяйте `SIMPLECHAT_SFU_PORT`, `SIMPLECHAT_SFU_PROBE_PORT` и медиапорты у Compose и генератора при конфликте локальных портов.

Для серии с минимум 30 измерениями времени до получения звука и видео на каждый размер комнаты предусмотрены повторные прогоны с чередованием порядка. Чтобы измерять ресурсы, задайте `SIMPLECHAT_SFU_PROBE_CONTAINER`, как в примере. Для контейнера берём `usage_usec` из cgroup v2 и PSS обоих процессов из `smaps_rollup`. В CPU входят короткие обращения за счётчиками. Пропущенные измерения PSS отмечаются `null`. Повторный запуск требует нового имени отчёта.

```sh
export SIMPLECHAT_SFU_TURN=0
probe_compose up -d --wait livekit
results="$(mktemp -d)"
python3 ops/livekit/probe/series.py --output "$results/series.json" --seconds 6
python3 ops/load/check_group_calls.py --acceptance "$results/series.json"
node ops/livekit/probe/benchmark.mjs 8 900 video revoke > "$results/long.json"
python3 ops/load/check_group_calls.py "$results/long.json"

probe_compose down
unset SIMPLECHAT_LIVEKIT_KEY SIMPLECHAT_LIVEKIT_SECRET SIMPLECHAT_SFU_SECRET
unset SIMPLECHAT_SFU_BIND SIMPLECHAT_SFU_NODE_IP SIMPLECHAT_SFU_PROBE_CONTAINER SIMPLECHAT_SFU_TURN
```

[Проверка результатов](../load/check_group_calls.py) также читает отчёт [полного стека](../load/group_calls.py) с ключом `group_call` и результат [клиентского теста](../../client/e2e/groupCallsBenchmark.spec.ts). Для полного стека выполняются все прежние проверки `check.violations`. Флаг `--acceptance` дополнительно требует хотя бы 30 наблюдений по каждому профилю и проверяет p95 звука, видео и восстановления. Проверка отдельной SFU не заменяет тест авторизации и переписки под нагрузкой.
