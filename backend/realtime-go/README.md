# Realtime

Сервис обслуживает WebSocket `/v1/events` для Web и iOS. Identity однократно погашает билет при подключении. Затем Realtime проверяет сессии через [Session](../session-go/). При недоступности Session проверка завершается ошибкой.

По умолчанию `SIMPLECHAT_CHAT_ACCESS_OWNER=chat`. Значение `chat-read` переводит проверки прав чтения (`readers`) и получателя сигнала «Печатает…» (`typing-peer`) вместе с запросами Presence (`peers`) на [Chat Read](../chat-read-go/). Адрес задаётся в `SIMPLECHAT_CHAT_READ_URL` и по умолчанию равен `http://chat-read:8000`. Realtime использует два отдельных ключа `SIMPLECHAT_CHAT_READ_READERS_RPC_KEY` и `SIMPLECHAT_CHAT_READ_TYPING_RPC_KEY`, Presence использует `SIMPLECHAT_CHAT_READ_PRESENCE_RPC_KEY`. При ошибке второго владельца не опрашиваем. Маршруты истории и снимков Inbox задаются независимо.

Realtime и Session требуют общий для этой пары ключ `SIMPLECHAT_SESSION_REALTIME_RPC_KEY` длиной от 32 печатных ASCII-символов без пробелов. Используйте отдельное значение, отличное от остальных ключей RPC и внутреннего токена.

Realtime читает события Kafka группой `realtime.v1` и распространяет уведомления через Redis. Для повторной обработки сообщений из очереди ошибок сохраните прежний `SIMPLECHAT_REALTIME_DLQ_KEY` при обновлении. Команда `dlq show` выводит только метаданные.

## Проверки из корня проекта

```sh
go -C backend/realtime-go vet ./...
go -C backend/realtime-go test -race -count=1 ./...
```

Для запущенного сервиса `GET /health` проверяет готовность подписки Redis. Проверить доступ к Session отдельно можно командой `/usr/local/bin/realtime -check-active` внутри контейнера Realtime. Она запрашивает случайный UUID и ожидает пустой список сессий.

Для проверки адресов и ключей выполните `/usr/local/bin/realtime -check-access` в контейнере Realtime и `/usr/local/bin/presence -check-access` в контейнере Presence. Обе команды отправляют случайные UUID и проверяют, что сервер вернул пустой результат. Для Chat Read проверка `typing-peer` выполняется даже при выключенном индикаторе.

[Браузерный тест](../../ops/load/realtime_browser.py) запускает временный проект Compose и два профиля Chromium. Он проверяет повторное подключение при перезапусках Realtime, включая доставку сообщений, отправленных во время остановки сервиса.
