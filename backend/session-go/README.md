# Session

Внутренний сервис проверки сессий Web и iOS. [Realtime](../realtime-go/) всегда использует Session для проверки открытых WebSocket-соединений. [Маршрутизация HTTP-клиентов](../../docs/backend-migration.md#session) настраивается отдельно. [Нагрузочные тесты](../../ops/load/README.md#сравнение-session).

| Маршрут | Доступ и результат |
|---|---|
| `POST /internal/realtime/active` | Только ключ Realtime. Возвращает тройки `[account_id, session_id, generation]` для действующих сессий |
| `POST /internal/resolve` | Именной ключ HTTP-клиента. Возвращает сессию без данных устройства |
| `POST /internal/resolve-inbox` | Только ключ Inbox. Возвращает `session` и `preview` для её владельца. `null` означает отсутствие важных событий |
| `GET /health` | Внутренняя проверка доступности PostgreSQL |
| `GET /internal/stats` | Счётчики проверок, обновлений активности и пула с момента запуска |

Адрес по умолчанию внутри сети Compose — `http://session:8000`. Каждый клиент передаёт свой ключ в `X-Internal-Token`. Публичных маршрутов и хранилища токенов у Session нет.

Realtime использует отдельный обязательный ключ `SIMPLECHAT_SESSION_REALTIME_RPC_KEY`. Он подходит только для `active`. Запрос содержит `{"ids": [...]}` со списком UUID сессий. Session исключает отозванные, просроченные и неактивные сессии одним запросом без обновления активности. Realtime сверяет все три поля результата с данными, полученными при погашении билета в Identity.

HTTP-клиенты используют `SIMPLECHAT_SESSION_RPC_KEY`. Методы `resolve` и `resolve-inbox` принимают `access_token`, `client`, `activity`, `expected_id` и `ip`. Последние два поля могут содержать `null`. Повтор разрешён только при `activity=false`.

Сервис сверяет роль `sc_session` с [требуемыми правами](internal/server/grants.sql) при открытии каждого соединения с `identity_db`. Первая транзакция проверяет актуальность сессии и при необходимости записывает активность. Отдельная транзакция читает системное превью. При отказе второй операции возвращается ошибка, зафиксированная активность сохраняется. Identity управляет выпуском, обновлением и отзывом токенов.

## Проверки из корня проекта

```sh
go -C backend/session-go vet ./...
SIMPLECHAT_TEST_SESSION_POSTGRES=1 go -C backend/session-go test -race -count=1 ./...
backend/.venv/bin/python ops/load/session_check.py
```

Тесты с PostgreSQL создают одноразовый контейнер. Последняя команда поднимает отдельный локальный стенд, проверяет отказ и восстановление Session, возвращает HTTP-клиентов на Identity и проверяет, что Realtime по-прежнему обращается к Session. После проверки стенд удаляется.
