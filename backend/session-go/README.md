# Session

Внутренний сервис проверки сессий Web и iOS. Пилот включается [через Compose](../../docs/backend-migration.md#session). В исходной конфигурации оба обращения Inbox выполняет Identity на Python. [План и критерии](../../docs/session-go-plan.md) · [Нагрузочные тесты](../../ops/load/README.md#сравнение-session).

| Маршрут | Доступ и результат |
|---|---|
| `POST /internal/resolve` | Именной ключ вызывающего сервиса. Возвращает сессию без данных устройства |
| `POST /internal/resolve-inbox` | Только ключ Inbox. Возвращает `session` и `preview` для её владельца. `null` означает отсутствие важных событий |
| `GET /health` | Внутренняя проверка доступности PostgreSQL |
| `GET /internal/stats` | Счётчики проверок, обновлений активности и пула с момента запуска |

Адрес по умолчанию внутри сети Compose — `http://session:8000`. Клиенты передают `X-Internal-Token` из `SIMPLECHAT_SESSION_RPC_KEY`. У каждого клиента свой ключ. Публичных маршрутов и хранилища токенов у Session нет. Оба POST принимают `access_token`, `client`, `activity`, `expected_id` и `ip`. Последние два поля могут содержать `null`. Повтор разрешён только при `activity=false`.

Сервис сверяет роль `sc_session` с [требуемыми правами](internal/server/grants.sql) при открытии каждого соединения с `identity_db`. Первая транзакция проверяет актуальность сессии и при необходимости записывает активность. Отдельная транзакция читает системное превью. При отказе второй операции возвращается ошибка, зафиксированная активность сохраняется. Identity управляет выпуском, обновлением и отзывом токенов.

## Проверки из корня проекта

```sh
go -C backend/session-go vet ./...
SIMPLECHAT_TEST_SESSION_POSTGRES=1 go -C backend/session-go test -race -count=1 ./...
backend/.venv/bin/python ops/load/session_check.py
```

Первый набор тестов с PostgreSQL создаёт одноразовый контейнер. Последняя команда поднимает отдельный локальный стенд, проверяет отказ и восстановление Session, переводит клиентов обратно на Identity, отключает роль и удаляет стенд. Для проверки клиентских сценариев с работающим Go Session на отдельной установке используйте `./simplechat check-services --session go`. Если оба чтения обслуживает Chat Read, добавьте `--chat-read both`.
