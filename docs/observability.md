# Наблюдаемость SimpleChat

Команда `./simplechat observability` из корня проекта включает [локальный профиль Compose](../backend/observability.compose.yaml) и экспорт по OTLP/HTTP из [десяти сервисов](adr/ADR-010-kafka-redis.md#границы-сервисов). Приложения используют ограниченные очереди SDK и не ждут подтверждений телеметрии в обработчике запроса. При долгом сбое Collector часть телеметрии может потеряться. Доставка сообщений от Collector не зависит.

В браузере откройте [панель SimpleChat](http://127.0.0.1:3000/d/simplechat). После первого запуска дождитесь двух циклов сбора метрик. Графики задержек появляются при наличии запросов. Сопоставьте доступность сервисов, число сокетов, p95 и ответы 5xx с возрастом outbox, отставанием групп Kafka и ошибками транспорта.

## Как читать доступность

В Prometheus запрос `max by (job) (simplechat_service_up)` показывает последнее состояние каждой роли. В [правиле ServiceUnavailable](../backend/observability/alerts.yaml) указан полный список имён с префиксом `simplechat/`. Правило срабатывает, если в течение минуты для одной из ролей нет ряда со значением 1. При переходе со стенда с пятью сервисами проверьте появление `presence`, `file-delivery`, `profile` и `inbox`.

| Сервис | Что проверяет `simplechat_service_up` | Что проверить дополнительно |
|---|---|---|
| Identity, Chat, Media | Чтение собственного outbox в PostgreSQL | `simplechat_outbox_pending`, `simplechat_outbox_oldest_seconds` и подтверждения Kafka |
| Notifications | Доступ к PostgreSQL | Отставание `notifications.v1` и результат внешней доставки проверяются отдельно |
| Presence | Доступ к PostgreSQL в `realtime_db` | Внутренний `/health` проверяет также Redis. Проверьте снимок статусов и продление после `pong` |
| Realtime | Состояние подписки Redis Pub/Sub | Число активных WebSocket, отправленные сигналы и отставание `realtime.v1` |
| File Delivery | Работу процесса | Запросите вложение с действующим доступом. Проверку прав в Chat и чтение S3 выполняет сам запрос |
| Profile, Inbox | Доступ к собственной БД | После запуска внутренний `/health` у этих ролей остаётся успешным при отказе локальной БД. Проверьте ответы через Identity и Chat |

Маршрут `/health` на шлюзе отвечает за сам Caddy. Для диагностики конкретного приложения используйте его проверку в Compose и [метрики зависимостей](../backend/src/simplechat/bootstrap/observability.py). При старте каждая из семи ролей с PostgreSQL проверяет имя базы, логин и привязку к владельцу.

После запуска Docker опрашивает `/health` каждого приложения через `curl` раз в 30 секунд. Для статуса `unhealthy` нужны три последовательные ошибки. [Проверка Kafka](../backend/kafka-health.sh) отправляет запрос Metadata для одного брокера и проверяет выбранный контроллер. На этапе `kafka-init` штатная утилита Kafka по-прежнему проверяет список топиков и создаёт недостающие. При обновлении образа Kafka проверьте наличие Bash, `dd` и `xxd` и совместимость ответа Metadata с проверкой.

## Как найти задержку

1. Отправьте сообщение при подключённом получателе. В Network возьмите `X-Trace-Id` ответа `POST /v1/chats/{chat_id}/messages`. В Explore выберите Tempo, вставьте идентификатор и выполните запрос. Для обзора откройте [Traces Drilldown](http://127.0.0.1:3000/a/grafana-exploretraces-app/). Фильтр TraceQL для медленных запросов Chat — `{ resource.service.name = "chat" && span:kind = server && duration > 300ms }`.
2. В дереве сравните длительность запроса и HTTP-проверки сессии, время до `kafka.publish`, интервал до `kafka.process` в Realtime, спаны `redis.publish`, `redis.receive`, запросы авторизации и `websocket.send`. Параллельная ветка Notifications обрабатывает команду push. Время отправки сокетом не включает загрузку дельты и отрисовку на устройстве. После объединения нескольких сигналов спан отправки связан с последней переданной позицией.
3. Для поиска события в Loki используйте `{service_name="chat"} | trace_id="<идентификатор>"`. Поле `trace_id` связано с Tempo. Нажмите ссылку Trace в деталях записи. Для поиска сбоев по всем сервисам используйте `{service_namespace="simplechat"} | severity_text="ERROR"`.
4. Если Kafka недоступна, проверьте `simplechat_outbox_pending` и `simplechat_outbox_oldest_seconds`. При доступном брокере сравните отставание по группам с Kafbat UI и скоростью обработки. При недоступном Redis клиент должен восстановить состояние по HTTP.

Для [шести групп Kafka](adr/ADR-010-kafka-redis.md#группы-потребителей) смотрите отставание отдельно по `group`. Например, `profile.directory.v1` и `chat.profiles.v1` обновляют разные копии публичных профилей. Для Presence, File Delivery и Inbox группы Kafka не создаются.

### Проверки очередей в простое

При включённом OTLP сравните скорость роста счётчиков за одинаковые интервалы. Метка `queue` принимает значения `outbox`, `media`, `apns`, `web`. Вне эксперимента экспорт можно отключить.

| Инструмент OpenTelemetry | Что измеряет |
|---|---|
| `simplechat.queue.checks` | Число выборок. `empty` означает отсутствие доступных заданий, `claimed` — захват задания или пакета outbox, `busy` — конкуренцию издателей, `exhausted` — исчерпанные попытки push |
| `simplechat.queue.wakes` | Возобновление работы по локальному сигналу (`source=signal`) или таймеру (`source=timer`) |
| `simplechat.queue.wait` | Секунды от `available_at` до захвата задания. Для outbox — возраст первой записи каждого пакета. Внешняя доставка push учитывается отдельно |
| `simplechat.consumer.polls` | Результаты вызовов `getmany` по группе (`empty` или `records`). Для подсчёта сетевых запросов нужен отдельный счётчик брокера `FetchConsumer` |

В простое ожидаются примерно две проверки outbox в секунду на издателя, одна проверка Media за две секунды и одна проверка в секунду на каждый включённый канал push в каждой реплике. При отключённых провайдерах их очереди не опрашиваются. Запланированные повторы Media могут срабатывать раньше таймера.

### Очередь уведомлений

После обработки команды в Kafka каждое устройство получает отдельное задание. В Prometheus метка `channel` разделяет `apns` и `web`. Доставка вызовов через PushKit идёт отдельно.

- `simplechat_push_ready` показывает число заданий, доступных для отправки. `simplechat_push_oldest_seconds` измеряет ожидание с момента готовности. Время активной аренды и пауза перед повтором в ожидание не входят. При задержке свыше минуты срабатывает [PushDeliveryDelayed](../backend/observability/alerts.yaml).
- `sum by (channel, result) (increase(simplechat_push_attempt_duration_seconds_count[5m]))` показывает исходы попыток за пять минут. `accepted` означает, что запрос приняла служба доставки. Отображение уведомления проверяйте на устройстве. После двух ошибок `auth_error` за пять минут срабатывает `WebPushAuthorizationFailed`. Проверьте идентификаторы действующего и предыдущего ключей VAPID в Notifications. Сохраняйте подписки при смене конфигурации.
- Для сравнения p95 до и во время пилота выполните `histogram_quantile(0.95, sum by (le, channel) (rate(simplechat_push_attempt_duration_seconds_bucket{result="accepted"}[5m])))`. Длительность охватывает проверки прав, отправку и фиксацию результата. Время до постановки задания ищите в исходящем журнале сервиса и отставании группы `notifications.v1`.

### Фоновые звонки Web

Приглашения идут отдельно от обычной очереди. Для [пилота](calls.md#фоновые-звонки-в-браузере) в Prometheus сравните три показателя.

- `sum by (event) (increase(simplechat_calls_total{event=~"web_.*"}[5m]))` показывает подтверждения видимых вкладок и причины пропусков в Calls.
- `sum by (result) (increase(simplechat_call_web_invites_total[5m]))` показывает результаты в Notifications. Проверьте `busy` при насыщении пула, `timeout` при задержке, `auth_error` при ошибке VAPID и `expired_subscription` при недействительной подписке.
- `histogram_quantile(0.95, sum by (le) (rate(simplechat_call_web_acceptance_seconds_bucket[5m])))` измеряет p95 от создания звонка до принятия запроса провайдером с учётом секунды на показ вкладки. Начальная цель стенда — до трёх секунд. Проверьте синхронизацию часов сервисов. Задержку показа и ответ пользователя проверяйте на устройстве отдельно.

### Диагностика операций чтения

В Grafana Explore выберите Prometheus и выполните `sum by (job, component) (increase(simplechat_failures_total[5m]))`. Ошибки локального чтения могут расти даже при успешных ответах HTTP.

| Симптом | Куда смотреть |
|---|---|
| Чат работает, звонки недоступны | Проверьте `simplechat/calls`, доступ к Redis и [флаги в ответе Calls](calls.md#диагностика-и-откат). В Realtime проверьте ошибки `calls.health`. В Calls — события `invalid_configuration`, `invalid_video_configuration` и задержки запросов к Chat и Identity |
| Пропали статусы, сообщения приходят | В Realtime проверьте `presence.queue` и `http.presence`. В Presence сравните длительность `POST /internal/presence/renew` и `GET /v1/presence`. При потере подписки Redis появится `redis.listen`, число сокетов упадёт |
| Поиск или `GET /v1/me` замедлился | В трейсе проверьте `POST /internal/profiles/lookup` в Identity. Каждый запрос подтверждает текущие данные у владельца |
| После правки в чате видно прежнее имя | Сравните отставание обеих групп профилей, ошибки `profile.reconcile`, `chat.profiles.reconcile` и ответы `POST /internal/profiles/snapshot`. В Loki ищите `profile.reconciled` после сверки Profile и `chat.profiles.reconciled` после загрузки при запуске Chat |
| Долго открывается список | В трейсе `GET /v1/chats` проверьте `/internal/security-preview` и `/internal/inbox/snapshot`. Ошибки кэша отмечены как `inbox.read`, `inbox.write` и `inbox.cleanup` |
| Не открывается файл | Проверьте `/internal/files/resolve` в Chat. Ошибка `file.open` возникает при открытии объекта, `file.stream` — во время передачи. Если заголовки уже ушли, в метрике HTTP может остаться 200 или 206 |

## Запуск проверки

Только на отдельном стенде с синтетическими аккаунтами выполните `./simplechat observability`, затем `./simplechat check-services --media --traces`. Если звонки включены для тестовых аккаунтов, добавьте `--calls`. [Команда](../ops/check-services.py) создаёт двух пользователей, отправляет сообщение, ждёт WebSocket и через Grafana проверяет трейс со связями, TraceQL Metrics, запись Loki и доступность всех десяти сервисов по именам в Prometheus. При включённом пилоте добавьте `--calls` для проверки звонка через Caddy. Встроенная проверка ищет текст, идентификатор чата, билет, идентификатор сессии и токен в полученных данных. Для теста нужен коэффициент выборки 1. Для проверки файла требуется готовый ClamAV. При одновременном использовании `--media` и `--traces` скрипт также проверяет, что в одной трассе скачивания есть запрос к File Delivery и оба внутренних запроса к Identity и Chat. В трассе не должно быть имени файла, идентификаторов сообщения и вложения, токена и идентификатора сессии.

Для [нагрузочного сценария](../ops/load/README.md) флаг `--trace-ratio` включает экспорт и задаёт долю новых трейсов. В отчёте `sampled_peaks` показаны максимумы, зафиксированные при опросах Prometheus. Проверки отказов, возврата маршрутов и срабатывания `DeadLetterPublished` описаны в [инструкции по восстановлению](delivery-recovery.md#наблюдение-и-проверка).

## Настройки и ограничения

- [Collector](../backend/observability/collector.yaml) передаёт трейсы в [Tempo](../backend/observability/tempo.yaml) и логи в [Loki](../backend/observability/loki.yaml). [Prometheus](../backend/observability/prometheus.yaml) читает метрики приложений и Kafka из Collector. Целевой срок хранения на локальных томах — 48 часов, очистка асинхронная.
- `SIMPLECHAT_GRAFANA_PORT` меняет порт 3000. Только Grafana публикуется на loopback. У локального пользователя роль Viewer с возможностью выполнять запросы Explore без сохранения изменений. Стенд предназначен для доверенной машины, любой её пользователь может читать телеметрию. Не публикуйте его через внешний прокси.
- `SIMPLECHAT_TRACE_RATIO` задаёт долю новых трейсов от 0 до 1. Внутренние вызовы наследуют решение. По умолчанию сохраняются все трейсы. Для ручного запуска приложений через Compose задайте `SIMPLECHAT_OTLP_ENDPOINT=http://collector:4318`. Команда `./simplechat observability-stop` отключает экспорт и останавливает профиль с сохранением томов. После изменения режима приложения переподключают WebSocket.
- [Инструментирование](../backend/src/simplechat/shared/telemetry.py) передаёт только сформированный SDK `traceparent`. Публичный клиент не выбирает серверный идентификатор. Транспорт не пересылает baggage и tracestate. Логи содержат тип операции, шаблон маршрута, статус, длительность и класс ошибки. Экспорт произвольного вывода, SQL, параметров, заголовков, сообщений исключений, содержимого Kafka, файлов и тел запросов отключён.
- Публичные сервисы не принимают запросы к Grafana от имени пользователя. Связь между компонентами внутри локального Compose работает без TLS. В рабочем окружении необходимы управление доступом, лимиты хранения и отдельная политика выборки.

См. [требования Traces Drilldown](https://grafana.com/docs/grafana/latest/visualizations/simplified-exploration/traces/access/), [настройку TraceQL Metrics](https://grafana.com/docs/tempo/latest/metrics-from-traces/metrics-queries/configure-traceql-metrics/) и [приём OTLP в Loki](https://grafana.com/docs/loki/latest/send-data/otel/).
