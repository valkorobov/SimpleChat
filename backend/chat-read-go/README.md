# Chat Read на Go

Отдельный контейнер `chat-read` собирается только из этого модуля Go. Скрипт `./simplechat` выбирает профиль `chat-read` в [Compose](../compose.yaml), если хотя бы один из параметров `SIMPLECHAT_CHAT_READ_OWNER`, `SIMPLECHAT_INBOX_SNAPSHOT_OWNER` или `SIMPLECHAT_CHAT_ACCESS_OWNER` равен `chat-read`. По умолчанию все три группы запросов обслуживает Chat. Список для клиентов собирает Inbox. См. [включение и откат](../../docs/backend-migration.md#пилот-chat-read), [команды замеров](../../ops/load/README.md#сравнение-python-и-go-в-chat-read) и [результаты](../../ops/load/REPORT.md#chat-read-на-go).

## Контракт

- Публичные чтения истории, контекста, журнала и источников пересылок проверяют сессию в Identity или [Go Session](../../docs/backend-migration.md#session). Проверка с признаком активности выполняется один раз. При обычном чтении допускается один повтор в пределах общего тайм-аута 4 с.
- Только ключ `SIMPLECHAT_INBOX_RPC_KEY` открывает оба внутренних маршрута снимков. Версии от Inbox помогают пропустить повторные вычисления. Участие в чате, права и видимость вычисляются заново.
- В каждом соединении проверяются `sc_chat_read`, `chat_db`, привязка роли и [права на таблицы](internal/server/grants.sql). Для всех SQL-запросов одного ответа используется одна транзакция `REPEATABLE READ, READ ONLY`. Обновляя схему или правила чтения Chat, синхронно меняйте обработчики Chat, запросы Go и [тесты совместимости](../tests/integration/test_chat_read.py).
- В Compose порт 8000 доступен внутри сети. Контейнер запускается от UID 10001, проверка готовности выполняет `chat-read -healthcheck`. Сервису не нужны ключи Kafka, Redis, S3 или пароль на запись в Chat.

## Проверки доступа

`SIMPLECHAT_CHAT_ACCESS_OWNER=chat-read` направляет [три внутренних POST](internal/server/access.go) в Chat Read независимо от истории и снимков Inbox. Каждый из них читает [актуальные права](internal/query/access.go) за один SELECT. Эти запросы не продлевают сессию и не требуют ключей пользователя.

| Путь под `/internal/realtime/` | Клиент | Ключ `X-Internal-Token` | Результат |
|---|---|---|---|
| `readers` | Realtime | `SIMPLECHAT_CHAT_READ_READERS_RPC_KEY` | Массив ID получателей события чата или `[]` |
| `peers` | Presence | `SIMPLECHAT_CHAT_READ_PRESENCE_RPC_KEY` | Пары ID личного чата и собеседника для показа статуса или `{}` |
| `typing-peer` | Realtime | `SIMPLECHAT_CHAT_READ_TYPING_RPC_KEY` | ID собеседника при действующем участии автора или `null` |

Запустите `./simplechat prepare-env` до обновления. У читателя без новых ключей и с владельцем `chat` эти методы отсутствуют. Полный комплект уникальных ключей позволяет проверить обработчики до переключения маршрута. Неполный комплект, повторное использование ключа или отсутствие ключей у выбранного читателя прерывают запуск. [План сравнения и проверки отказов](../../docs/chat-read-access-plan.md).

## Диагностика на одноразовом стенде

При `SIMPLECHAT_CHAT_ACCESS_STATS=1` внутренний `GET /internal/access-stats` по ключу Inbox отдаёт накопленные счётчики `readers`, `peers` и `typing_peer`. Для каждого метода указаны число проверенных запросов, сумма возвращённых ID или пар (`_results`), число ошибок (`_failures`) и суммарные микросекунды ожидания пула (`_pool_us`), запроса с чтением строк (`_sql_us`) и всей обработки после валидации (`_rpc_us`). На обычной установке маршрут отсутствует.

При `SIMPLECHAT_INBOX_DIAGNOSTICS=1` читатель измеряет запросы истории и снимков Inbox обеих версий с единственным заголовком `X-Load-Trace` из 32 строчных шестнадцатеричных символов. Для истории этот же идентификатор передаётся при проверке сессии. Внутренний `GET /internal/diagnostics` возвращает до 2 048 записей без сброса. Повторный запрос с тем же идентификатором обновляет запись. Без флага маршрут отсутствует.

Длительности указаны в микросекундах. Общее время `total` включает проверку сессии `identity` или чтение тела снимка `decode`, получение соединения `pool_acquire`, начало транзакции `begin`, обработку `query`, фиксацию `commit`, кодирование ответа `encode` и передачу в HTTP-сервер `write`. Установка и проверка нового соединения входят в `pool_acquire`.

Внутри `query` измеряется `sql` с передачей и обработкой строк до закрытия курсора. Для снимков в `sql` входят получение чатов `entries`, аватара `avatar` и превью `previews`. Эти вложенные интервалы нельзя суммировать с общим временем. `rows` и поля с окончанием `_rows` показывают число прочитанных строк, `response_bytes` — размер тела ответа в байтах, `status` — HTTP-код.

## Локальные проверки

Из корня репозитория выполните команды ниже. Для интеграционных тестов нужны отдельные одноразовые PostgreSQL 18 и Redis, переменные `SIMPLECHAT_TEST_DATABASE_URL` и `SIMPLECHAT_TEST_REDIS_URL` и установленное окружение бэкенда. Для PostgreSQL укажите `postgresql+asyncpg://…@127.0.0.1:порт/postgres` с правами создания баз и роли. Фикстура откажется работать при наличии `chat_db` или ролей `sc_chat`, `sc_chat_read`, `sc_chat_write`. Запускайте тесты последовательно.

```sh
go -C backend/chat-read-go vet ./...
go -C backend/chat-read-go test -race ./...
BIN=$(mktemp -d)/chat-read
go -C backend/chat-read-go build -mod=readonly -o "$BIN" ./cmd/chat-read
SIMPLECHAT_TEST_CHAT_READ_GO="$BIN" backend/.venv/bin/python -m pytest -q \
  backend/tests/integration/test_chat_read.py backend/tests/integration/test_inbox_v2.py \
  backend/tests/integration/test_api.py::test_event_page_uses_one_snapshot_during_a_concurrent_send
backend/.venv/bin/python ops/load/chat_read_check.py
```

Первая интеграционная проверка сравнивает ответы запущенного бинарника и Chat на одних данных. Для неё адрес прослушивания и адрес тестового Identity задаются через `SIMPLECHAT_CHAT_READ_LISTEN` и `SIMPLECHAT_IDENTITY_URL`. Последняя команда отдельно поднимает временный проект Compose и проверяет маршрутизацию, отказ читателя и возврат чтений в Chat.
