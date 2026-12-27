# Проверки интерфейса SimpleChat на симуляторе и в браузере

Для [проверки Web](#этап-9) достаточно тестового стенда и браузеров Playwright. Остальные разделы описывают работу с симулятором.

Нужны macOS, Xcode с указанным runtime, Node 24, OpenSSL 3+, Ruby с `xcodeproj` (входит в CocoaPods), установленные зависимости клиента и Debug-сборка для симулятора. Запускайте из корня репозитория в отдельной оболочке. Для исходной версии клиента и измерительных вставок используйте [отдельные копии](#сравнение-с-исходной-версией). При сборке применяйте настройки подписи из команды ниже, иначе Keychain может оказаться недоступен. В этом сценарии реальные сервисы проекта не используются.

## Одноразовый стенд

```bash
root="$PWD/client"
# При первом запуске нужен сгенерированный проект. Для существующего обновляем только Pods.
if [ ! -d "$root/ios" ]; then (cd "$root" && pnpm exec expo prebuild --platform ios --no-install); fi
(cd "$root/ios" && pod install)
qa="$root/tests/redesign"
tmp=$(mktemp -d /private/tmp/simplechat-design.XXXXXX)
device=$(xcrun simctl create "SimpleChat Design QA" com.apple.CoreSimulator.SimDeviceType.iPhone-17-Pro-Max com.apple.CoreSimulator.SimRuntime.iOS-26-5)
xcrun simctl bootstatus "$device" -b
xcodebuild -workspace "$root/ios/SimpleChat.xcworkspace" -scheme SimpleChat -configuration Debug \
  -destination "id=$device" -derivedDataPath "$tmp/Derived" -quiet build
xcrun simctl install "$device" "$tmp/Derived/Build/Products/Debug-iphonesimulator/SimpleChat.app"
cd "$tmp"
mkdir client
cp -cR "$root/node_modules" client/
node "$qa/instrument.mjs" "$tmp/client"
GEM_HOME=$(echo /opt/homebrew/Cellar/cocoapods/*/libexec) ruby "$qa/setup.rb"
```

Если Ruby уже видит `xcodeproj`, достаточно `ruby "$qa/setup.rb"`. Измерительные вызовы добавляются только во временную копию клиента. Для iOS 27 замените окончание идентификатора runtime на `iOS-27-0`.

Локальный удостоверяющий центр действует два дня. Устанавливайте его только на этот одноразовый симулятор.

```bash
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj '/CN=SimpleChat Test' \
  -keyout ca.key -out ca.pem -addext "basicConstraints=critical,CA:TRUE"
openssl req -new -newkey rsa:2048 -nodes -subj '/CN=localhost' -keyout key.pem -out host.csr
printf "subjectAltName=DNS:localhost,IP:127.0.0.1\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\n" > cfg
openssl x509 -req -in host.csr -CA ca.pem -CAkey ca.key -CAcreateserial -days 2 -extfile cfg -out cert.pem
openssl x509 -in ca.pem -outform DER -out ca.cer
xcrun simctl keychain "$device" add-root-cert ca.cer
node "$qa/fixtures.mjs" key.pem cert.pem > fixture.log 2>&1 &
api=$!
(cd client && EXPO_PUBLIC_API_URL=https://localhost:18443 EXPO_OFFLINE=1 exec ./node_modules/.bin/expo start --localhost --port 18181) > metro.log 2>&1 &
metro=$!
```

## Прогон

Дождитесь готовности обоих процессов в логах. В симуляторе должна быть экранная клавиатура. На новом устройстве `testLogin` выполнит вход. Для повторного прогона опустите его, выберите новое имя результата и перезапустите сервер с новым логом для сброса состояния. Для каждого отчёта нужен лог только одного `testMeasure`.

```bash
bash "$qa/run.sh" "$device" prepare testLogin testSettings
# Отделяем показ клавиатуры при входе от замера в чате.
kill "$api"
node "$qa/fixtures.mjs" key.pem cert.pem > baseline-api.log 2>&1 &
api=$!
bash "$qa/run.sh" "$device" baseline testMeasure
node "$qa/report.mjs" baseline baseline-api.log
```

Снимки находятся в каталоге результата и в `.xcresult`. Время свайпов и ввода фиксирует [probe.js](probe.js), RSS процесса симулятора — [run.sh](run.sh). Значения и ограничения описаны в [отчёте](../../../docs/redesign/README.md). [fixtures.mjs](fixtures.mjs) обслуживает только сценарии этих проверок. Использовать его как реальный backend нельзя.

## Локальная переписка на iOS

Для [этапов 1–5](../../../docs/ios-cache-plan.md) подготовьте [одноразовый стенд](#одноразовый-стенд) на новом симуляторе iPhone или iPad. Используйте сборку после `expo prebuild --platform ios --no-install` и `pod install` с включённым SQLCipher. В первой команде `instrument.mjs` добавьте флаг `--cache`, при запуске `fixtures.mjs` тоже добавьте `--cache`. Остальные параметры оставьте прежними. Запускайте по одному устройству на свежем сервере.

Только во временной копии срок чтения сокращается с 24 часов до 30 секунд. Для одного тестового события вставка приостанавливает запись внутри транзакции после `INSERT`. Стенд по отдельности задерживает ответы на восстановление сессии, загрузку списка и получение событий. Недоступность сервера имитирует HTTP 503. Metro и управляющие запросы остаются доступны.

```bash
bash "$qa/run.sh" "$device" login testLogin
bash "$qa/run.sh" "$device" navigation testCacheNavigation testCacheArchive testCacheTabs \
  testCacheOfflineClear testCacheSettingsReconnect
# Только iPhone. На iPad у списка своя панель поиска и кнопка настроек.
bash "$qa/run.sh" "$device" tabs testCacheSearchReconnect
bash "$qa/run.sh" "$device" local-state testCacheDrafts testCacheMedia testCachePosition

# Приложение завершено. Обычный SQLite должен отвергнуть обе базы.
data=$(xcrun simctl get_app_container "$device" dev.simplechat.mobile data)
storage="$data/Library/Application Support/SimpleChat"
media="$data/Library/Caches/SimpleChatMedia"
for db in "$storage/history.sqlite" "$storage/drafts.sqlite"; do
  stat -f %z "$db"
  sqlite3 -readonly "$db" 'PRAGMA user_version' 2>&1 | grep 'file is not a database'
done
# У зашифрованных файлов sips не должен распознать формат JPEG или PNG.
du -sh "$media"
sips -g format "$media"/*

bash "$qa/run.sh" "$device" storage testCacheStorage
bash "$qa/run.sh" "$device" cache testCacheBackgroundExpiry testCacheExpiry \
  testCacheInterruptedWrite testCacheReadOnly

# Подтверждённый отзыв завершает сессию и удаляет обе базы и медиа.
bash "$qa/run.sh" "$device" revoked testCacheRevoke
test ! -e "$storage/history.sqlite" && test ! -e "$storage/drafts.sqlite" && test ! -e "$media"
```

[CacheUI.swift](CacheUI.swift) завершает процесс и проверяет, что список и сообщение видны до ответа сервера. До подтверждения списка нет действий с перепиской и запросов за вложениями. При совпадении курсоров нет запроса истории, при отставании запрашивается только разница. Пока ответ с изменениями задержан, старая лента остаётся доступной для чтения без загрузки вложений и отправки квитанций. После остановки процесса во время записи на диске остаётся предыдущая целая страница. Тесты срока проверяют активное чтение, повторный запуск и возврат из фона с открытым фото. После отзыва новый запуск без сети снова показывает вход.

Для повторной проверки навигации запускайте сценарии до `testCacheReadOnly`, пока в тестовом чате не появились новые сообщения или черновики.

- `testCacheNavigation` сравнивает границы ленты и положение последнего сообщения с допуском 1 pt. До подтверждения сессии «Новый чат» и «Сведения о чате» открывают предупреждение. При подключении iPhone остаётся в списке после возврата, на iPad сохраняется выбранный диалог.
- `testCacheArchive` и `testCacheTabs` проверяют нативную панель «Чаты», архив, поиск и настройки при задержке восстановления сессии. Доступны только локальные настройки. Сервер получает только запросы восстановления сессии.
- `testCacheSearchReconnect` и `testCacheSettingsReconnect` проверяют выбранную вкладку и введённый фильтр при переходе к сетевым данным. На iPad окно настроек остаётся открытым. Пока сервер не вернул список, действия с аккаунтом недоступны.
- `testCacheOfflineClear` очищает кэш из локальных настроек при недоступном сервере. После перезапуска не должно быть сохранённых чатов. Тест проверяет повторную загрузку истории и превью при подключении.

Дополнительные сценарии выполняются на синтетических данных. Для повтора с теми же номерами сообщений используйте свежий сервер.

- `testCacheDrafts` восстанавливает текст и исходное сообщение ответа только после проверки участия. Затем стенд принимает отправку, задерживает квитанцию и даёт тесту завершить процесс. При новом запуске нет повторной отправки и старого черновика.
- `testCacheMedia` проверяет превью до ответа сервера. После просмотра фотографии онлайн тест снова завершает процесс и открывает полное фото без сети. Счётчик запросов исключает повторную загрузку изображения.
- `testCachePosition` сравнивает смещение первого видимого сообщения до и после холодного запуска с допуском 2 pt. Клиент обходится без дополнительных запросов истории.
- `testCacheStorage` проверяет размеры в разделе «Данные и память», меняет лимит и срок хранения медиа. После очистки без сети список недоступен. При подключении список, история и превью загружаются заново, черновик сохраняется.

На симуляторах iPhone 17 Pro Max и iPad Pro 11″ (M5) с iOS 26.5 прошли все четыре дополнительных сценария. После просмотра фотографии на каждом устройстве осталось 11 файлов, для которых `sips` не распознал формат изображения. Обычный SQLite отверг обе базы. Сразу после очистки каталог медиа был пуст, размер базы черновиков сохранился на уровне 16 КиБ. Это наблюдения для тестовой переписки.

### Контрольный замер холодного запуска

Для отдельного замера на свежем сервере `--cache` выполните `testLogin`, затем `testCacheMeasure`. Тест сначала открывает чат для прогрева Metro и сохранения истории. После завершения процесса стенд задерживает ответ на `/sessions/refresh` на 4 секунды. XCTest измеряет время с запуска второго процесса до появления строки чата и сообщения в дереве доступности. Время до сообщения включает автоматическое нажатие на чат. Подсчёт трафика завершается через две секунды после обнаружения поля ввода. В логе стенда учитываются HTTP-запросы к `/v1/` и размеры тел ответов JSON без заголовков, изображений и WebSocket.

```bash
bash "$qa/run.sh" "$device" cold testCacheMeasure
grep -E 'cache-(list|thread)-ms' cold.log
grep cache-report fixture.log
```

Для сравнения с прежним клиентом используйте ту же нативную сборку и отдельный каталог для Metro с прежними исходниками. После `testCacheRevoke` перезапустите сервер с исходными данными и Metro из `$tmp/base/client`. Запустите `testLogin` и `testCacheMeasure` из `$tmp` с новыми именами результатов.

```bash
mkdir "$tmp/base"
git -C "$root/.." archive 1ee03f7 client | tar -xf - -C "$tmp/base"
cp -cR "$root/node_modules" "$tmp/base/client/"
```

Один контрольный прогон 27 декабря 2026 г. на симуляторе iPhone 17 Pro Max, iOS 26.5, Debug, с одинаковыми данными и нативной сборкой дал следующие результаты. Задержка искусственная. На физическом устройстве время запуска и число запросов могут отличаться.

| Код клиента | Список, мс | Сообщение, мс | HTTP-запросов | JSON, байт | База, байт |
|---|---:|---:|---:|---:|---:|
| `1ee03f7` | 5 937 | 7 509 | 30 | 113 971 | — |
| Этапы 1–3 | 2 070 | 2 430 | 9 | 57 026 | 94 208 |

## Этап 2

Соберите Debug после установки зависимостей. Для замера сплошной подложки на том же устройстве включите в Settings → Accessibility → Display & Text Size функцию Reduce Transparency. Перезапустите сервер с чистым логом и повторите `testMeasure`. После замера верните исходную настройку.

Проверки поведения запускайте после замеров. На тестовом устройстве с английским интерфейсом iOS тест `testToggle` меняет системную настройку прозрачности в обе стороны и восстанавливает её. `testCompose` отправляет тестовое сообщение, поэтому повторная проверка исходной истории требует перезапуска сервера.

```bash
bash "$qa/run.sh" "$device" controls testCompose testReading testToggle
xcrun simctl ui "$device" appearance dark
xcrun simctl ui "$device" content_size extra-extra-extra-large
bash "$qa/run.sh" "$device" large testReading
```

В итоговом прогоне без измерительных вставок скопируйте в каталог `client` приложения файлы `package.json`, `app.json`, `app.config.js`, `tsconfig.json` и папку `src` вместо вызова `instrument.mjs`.

## Этап 3

Используйте одноразовый симулятор с английским интерфейсом iOS, экранной клавиатурой и системной темой в SimpleChat. Вход на новом устройстве выполните отдельной командой до остальных тестов. XCTest запускает методы в алфавитном порядке.

```bash
bash "$qa/run.sh" "$device" login testLogin
bash "$qa/run.sh" "$device" appearance testAppearance testThemeChoice testToggle
```

`testAppearance` набирает черновик, переключает светлую и тёмную темы, Increase Contrast и Reduce Motion в обе стороны. `testToggle` меняет Reduce Transparency. После каждого переключения тест читает текст, проверяет клавиатуру и дописывает символ без повторного касания. Исходные параметры iOS восстанавливаются. `testThemeChoice` переключает оформление в настройках самого приложения и возвращает системную тему.

При смене темы XCTest проверяет также яркость снимка. Эта проверка рассчитана на содержимое тестового диалога и меню. Сравните снимки `theme-light`, `theme-dark`, `contrast-on` и `contrast-off` из результата. Проверьте фон, шапку, клавиатуру и рамку панели.

Если `simctl ui "$device" appearance` показывает новую тему, а снимок по-прежнему светлый, проверьте смену темы в системных «Настройках» этого же симулятора. При таком же сбое в «Настройках» перезапустите одноразовый симулятор, убедитесь в смене фона системы и повторите весь сценарий с другим именем. Сравнение снимков оставьте включённым.

На Web [сценарий Playwright](../../e2e/appearance.spec.ts) проверяет цвет текста поля, его фокус, черновик, адрес чата и выбранную тему в меню. Используйте тот же локальный стенд и переменные окружения, что и для остальных E2E.

## Этап 4

Для [проверок списка](ChatListUI.swift) используйте текущую версию клиента без измерительных вставок. Вместо `node "$qa/instrument.mjs" "$tmp/client"` скопируйте исходники в созданный выше каталог.

```bash
cp "$root"/{package.json,app.json,app.config.js,tsconfig.json} "$tmp/client/"
cp -R "$root/src" "$tmp/client/"
```

При запуске тестового сервера добавьте `--list`. Этот набор включает локальные фотографии макета, группы, приглашение, архив, системный чат и непрочитанные. Запускайте сценарии на одном симуляторе за раз, так как они меняют общий список. При необходимости перезапустите процесс `fixtures.mjs`, чтобы сбросить тестовые данные.

```bash
# Вместо обычного запуска fixtures.mjs
node "$qa/fixtures.mjs" key.pem cert.pem --list > fixture.log 2>&1 &
api=$!

# После запуска Metro. На уже авторизованном устройстве пропустите login.
bash "$qa/run.sh" "$device" login testLogin
bash "$qa/run.sh" "$device" list testChatList testListAccessibility testRowActions testMembershipChange testSecurityChat
bash "$qa/run.sh" "$device" navigation testListNavigation testSearchLookup testCompose testSettings
```

На iPhone `testChatList` проверяет три нативные вкладки и поиск по архиву. До и после прокрутки центры заголовка «Чаты» и кнопки «Новый чат» должны совпадать по вертикали с допуском 1 pt. Ищите в журнале `chats-header` с координатами панели, заголовка и кнопки.

`testListNavigation` открывает переписку из поиска и из прокрученного списка, проверяет скрытие вкладок и возврат к прежнему запросу или позиции. На iOS 26.5 `testSearchLookup` проверяет, что при пустой выдаче кнопка «Найти собеседника» помещается над полем поиска, а введённое имя переносится в «Новый чат».

В `testRowActions` второй диалог заканчивается на `0201`. При выполнении команд в логе для него должны быть только запросы `PATCH … preferences`. Тест `testMembershipChange` через локальный `POST /fixture/rejoin` дважды меняет идентификатор членства. Первый раз открыто системное меню, второй раз показаны сведения. Маршрут есть только в тестовом сервере с флагом `--list`.

Для прогона на iPad см. [этап 8](#этап-8). Для проверки размера текста на iPhone повторите `testListAccessibility` с `xcrun simctl ui "$device" content_size accessibility-large`. Приложение на устройстве с VoiceOver нужно дополнительно проверить вручную. Выберите строку, перейдите к действиям ротора и проверьте доступность тех же команд, что в меню.

## Этап 5

Для [проверок переписки](ThreadUI.swift) используйте исходники без измерительных вставок, как на этапе 4. При генерации проекта `setup.rb` копирует исходники XCTest. Запустите сервер с флагом `--thread` вместо `--list`. Этот набор добавляет входящие сообщения по WebSocket, реакции и управляемую проверку загружаемого файла. Все устройства используют один тестовый аккаунт. Завершайте приложение на остальных симуляторах, иначе второй экран может подтвердить прочтение.

```bash
# Вместо обычного запуска fixtures.mjs
node "$qa/fixtures.mjs" key.pem cert.pem --thread > fixture.log 2>&1 &
api=$!

# После запуска Metro и testLogin на новом устройстве
xcrun simctl addmedia "$device" "$root/../docs/redesign/photo-1.jpg"
bash "$qa/run.sh" "$device" input testInputHeight testLandscapeInput testReading testReturnToHistory testThreadAccessibility
bash "$qa/run.sh" "$device" history testFirstUnreadPage testGroupComposer testReadWhileTyping testUploadAndCancelBack
bash "$qa/run.sh" "$device" receipts testReadGuards
```

Для iPhone SE с iOS 26.5 и `--thread` проверьте пустую выдачу в обеих ориентациях, а затем выбор участника и чтение сообщения об отсутствии стикеров с максимальным размером текста.

```bash
xcrun simctl ui "$device" content_size large
bash "$qa/run.sh" "$device" phone-search testSearchLookup testSearchLookupLandscape
xcrun simctl ui "$device" content_size accessibility-extra-extra-extra-large
bash "$qa/run.sh" "$device" phone-large testSearchLookupLargeText testLargeComposerPickers
xcrun simctl ui "$device" content_size large
```

На снимке `landscape-lookup` статус и кнопка должны полностью помещаться над полем поиска при открытой клавиатуре. На снимках `large-mention-list` и `large-mention-second` проверьте имена `@friend3` и `@friend33`. У участников совпадают имя и фамилия. После выбора второго участника и закрытия списка стикеров текст с упоминанием остаётся в поле ввода.

В `testLandscapeInput` поле и кнопка отправки должны быть видны и после открытия стикеров. При повороте с шестью строками в фокусе остаётся последняя строка. Проверьте снимки `landscape` и `landscape-stickers`. Повторите на iPhone SE с `large`, `accessibility-large` и `accessibility-extra-extra-extra-large` через `xcrun simctl ui "$device" content_size`. Для проверки прокрутки к курсору пересоберите нативное приложение с актуальной версией [модуля ввода](../../modules/chat-interactions/ios/TabletWindowView.swift).

Для системного выбора фото нужен симулятор с английским интерфейсом. Тест выбирает первый снимок во временной медиатеке. Сервер отбрасывает содержимое файла, оставляет загрузку в состоянии проверки и по команде `/fixture/finish` проверяет, что после отмены жеста назад сохранилась ровно одна передача. Команды `/fixture/unread` и `/fixture/read` проверяют состояние на сервере. Во время жеста назад сервер отдельно фиксирует преждевременный запрос прочтения. Эти маршруты доступны только на локальном тестовом стенде.

`testFirstUnreadPage` загружает 205 сообщений за пять запросов и возвращается к сообщению за пределами первых 52 отрисованных строк. В логе `history-position` сравните положение строки до и после перехода. Допуск составляет 2 pt. Чтобы повторить исходный случай со 105 сообщениями, запустите этот же тест на свежем сервере `--list`.

Перед повторным прогоном перезапустите `fixtures.mjs`, чтобы вернуть начальные счётчики и состояние загрузки. На iPhone с размером текста `accessibility-large` повторите `testReading testThreadAccessibility`. На iPad в портретной ориентации запустите `testInputHeight testReading`. Для замеров по методике этапа 1 используйте сервер без флагов и временную копию с `instrument.mjs`.

Для [статусов собеседника](../../../docs/presence/README.md) после входа запустите свежий сервер с `--thread` и выполните `bash "$qa/run.sh" "$device" presence testPresence`. Тест проверяет доступную подпись строки, заголовок, смену статуса в открытых сведениях, секунды, минуты, часы, сутки и возврат к `@username`. Сохраняет снимки `presence-list`, `presence-online`, `presence-info` и `presence-seconds`. Для следующего устройства перезапустите сервер.

Для [отметок о прочтении](../../../docs/read-receipts/README.md) запустите свежий сервер с `--thread` и выполните `bash "$qa/run.sh" "$device" marks testReadReceipts` после входа. На iPhone и iPad тест добавляет два исходящих сообщения, подтверждает их по очереди, проверяет размер первого сообщения, доступные подписи и обновление списка чатов. Снимки `receipts` и `receipt-list` показывают промежуточный и конечный результат. Перед сменой устройства перезапустите сервер.

На Web [проверка доставки](../../e2e/direct.spec.ts) сравнивает прочтение двух соседних сообщений, пока нижнее перекрыто панелью. [Проверка переписки](../../e2e/thread.spec.ts) меняет ширину окна, проверяет положение сообщения, рост поля и один ручной повтор отправки после возвращения сети. Оба сценария работают с локальным backend.

### Ответы и переход к оригиналу

Для [двух сценариев ответов](ThreadUI.swift) запустите отдельный сервер с `--replies`. Нужны экранная клавиатура и нативное меню из этапа 6. При повторном использовании стенда обновите исходники клиента и копию `ThreadUI.swift` в проекте XCTest.

```bash
# Вместо обычного запуска fixtures.mjs, в каталоге одноразового стенда
node "$qa/fixtures.mjs" key.pem cert.pem --replies > replies-api.log 2>&1 &
api=$!

# После запуска Metro и testLogin на новом устройстве
bash "$qa/run.sh" "$device" replies testMessageReply testReplyContext
```

`testMessageReply` выбирает своё сообщение через меню, проверяет фокус ввода и отменяет ответ с сохранением черновика. Короткий свайп по входящему сообщению оставляет черновик без цитаты, полный свайп влево выбирает это сообщение для ответа. На iPhone тест отправляет ответ кнопкой, на iPad сочетанием ⌘+Enter. Затем проверяет, что сервер получил один ответ на нужное сообщение, и переходит к оригиналу и обратно.

На iPad тест вводит последнюю цифру черновика через `typeKey`, затем проверяет ⌘+Enter после смены цитаты. В симуляторе iPadOS 26.5 при вводе всего черновика через `typeText` первое сочетание ⌘+Enter иногда добавляло перенос строки. На реальном устройстве отдельно проверьте переход от экранной клавиатуры к внешней, когда ⌘+Enter служит первым нажатием.

`testReplyContext` открывает в группе цитату к первому фото из 88 сообщений, проверяет подпись и открывает фото на весь экран. Первый переход должен запросить контекст ровно один раз. После возврата положение цитаты должно совпадать с исходным с допуском 2 pt. При повторном переходе тест отвечает на фото из открытого фрагмента истории и проверяет связь на сервере. Перед следующим прогоном или сменой устройства перезапустите сервер и смените имя прогона.

## Этап 6

Для [меню, медиа и групп](../../../docs/redesign/media/README.md) нужна пересборка Debug с [локальным модулем UIKit](../../modules/chat-interactions/ios/ChatInteractionsModule.swift). Выполните `pod install` в `client/ios` и соберите приложение по инструкции в начале файла. Старые бинарные сборки сохраняют запасное меню без нативного предпросмотра. Переустанавливать зависимости JavaScript не требуется.

Подготовьте копию клиента без измерительных вставок, как на этапе 4. Скрипт `setup.rb` включает [MediaUI.swift](MediaUI.swift) в отдельный проект XCTest. Используйте один симулятор на экземпляр сервера. Для теста с медиатекой нужны английский интерфейс iOS, экранная клавиатура и тестовое фото.

```bash
# Вместо обычного запуска fixtures.mjs
node "$qa/fixtures.mjs" key.pem cert.pem --media > fixture.log 2>&1 &
api=$!

# После запуска Metro и testLogin на новом устройстве
xcrun simctl addmedia "$device" "$root/../docs/redesign/photo-1.jpg"
bash "$qa/run.sh" "$device" menus testGroupSheet testInviteRoleChange testMemberMenuRoleChange testNewGroupBack testMessageCommands testSheetDismissal
bash "$qa/run.sh" "$device" photos testPhotoAndReturn testPortraitViewer testUploadAndCancelBack testViewerAccessLoss testMessageMenuAccessLoss
bash "$qa/run.sh" "$device" audit testGroupAccessibility testMediaAccessibility testMediaPreferences
bash "$qa/run.sh" "$device" changes testRejoinWhileEditing testRowActions testReadGuards
```

Флаг `--media` включает сценарии `--thread`. Тесты меняют роль, удаляют пользователя из второй группы и заменяют членство. Данные живут в памяти. Перед повтором перезапустите сервер. Для крупных шрифтов установите `xcrun simctl ui "$device" content_size accessibility-large` и повторите оба аудита, `testMessageCommands` и `testPhotoAndReturn`.

`testMediaPreferences` уходит в системные настройки с открытым фото, включает Reduce Transparency, Increase Contrast и Reduce Motion, затем возвращается к фото. Проверяет увеличение, закрытие, выбор источника и выполняет два аудита XCTest. В конце восстанавливает исходные значения переключателей.

Для замеров перезапустите сервер без флагов. При обычном прогоне `testMeasure` утилита `report.mjs` выводит также RSS после закрытия фотографии. Для серии из 36 просмотров за один запуск приложения используйте отдельный сценарий. Он снимает показания после первого и каждого четвёртого закрытия.

```bash
bash "$qa/run.sh" "$device" repeated testRepeatViewer
node "$qa/report.mjs" repeated
```

Для сравнения в Release оставьте сервер без флагов на том же порту. Сборка получает адрес при компиляции и работает без Metro. Установите её поверх Debug на том же одноразовом симуляторе после тестового входа. Приложение использует установленный на нём тестовый сертификат.

```bash
xcodebuild -workspace "$root/ios/SimpleChat.xcworkspace" -scheme SimpleChat -configuration Release \
  -destination "id=$device" -derivedDataPath "$tmp/Derived" EXPO_PUBLIC_API_URL=https://localhost:18443 \
  EXPO_OFFLINE=1 EXPO_NO_DOTENV=1 -quiet build
xcrun simctl install "$device" "$tmp/Derived/Build/Products/Release-iphonesimulator/SimpleChat.app"
bash "$qa/run.sh" "$device" release testMessageCommands testPhotoAndReturn testRepeatViewer
node "$qa/report.mjs" release
```

На отдельном локальном backend выполните [проверку вложений](../../e2e/attachments.spec.ts) и [проверки ролей](../../e2e/groups.spec.ts) в Chromium и WebKit. При использовании `SIMPLECHAT_E2E_CLI` новые одноразовые коды выдаются автоматически. Без CLI добавьте коды `SIMPLECHAT_INVITE_AE` и `SIMPLECHAT_INVITE_AF` для вложений, `SIMPLECHAT_INVITE_AG` и `SIMPLECHAT_INVITE_AH` для передачи владения.

Для ручной проверки на iPhone с настоящим сервером создайте тестовую группу. Отправьте фото с подписью, увеличьте и закройте его. Затем выберите то же фото, нажмите «Отправить файлом» и дождитесь повторной проверки. Скачайте документ, выберите «Сохранить в Файлы» и снова прикрепите его через «Файлы». В переписке он должен появиться как скачиваемый документ.

### Ссылки в сообщении и подписи к фото

Для [testMessageLinks](MediaUI.swift) используйте отдельный запуск с `--links` вместо `--media`. Этот режим меняет два сообщения в первом диалоге. Для проверки жестов на ссылках при включённых ответах передайте оба флага `--links --replies`. Нужны обновлённые исходники клиента, свежая копия `MediaUI.swift` в проекте XCTest и одноразовый симулятор с установленным тестовым сертификатом. Оставьте Safari браузером по умолчанию и заранее закройте его экран приветствия, если он появляется. Метки страниц проверяются в Safari, обе страницы обслуживает тот же локальный сервер HTTPS.

```bash
# Вместо обычного запуска fixtures.mjs, в каталоге одноразового стенда
node "$qa/fixtures.mjs" key.pem cert.pem --links > links-api.log 2>&1 &
api=$!

# После запуска Metro и testLogin на новом устройстве
bash "$qa/run.sh" "$device" links testMessageLinks
```

XCTest находит ссылки по отдельным элементам доступности с точным адресом без внешних скобок и точки. Свайп по ссылке оставляет чат открытым. Удержание ссылки в сообщении и в подписи в ленте открывает меню сообщения. До первого нажатия сервер проверяет, что страницы ещё не запрашивали.

Далее тест открывает ссылки из ленты и из просмотрщика, проверяет страницу в Safari и возвращается в SimpleChat. При возврате в просмотрщик фото должно оставаться открытым. Затем сервер имитирует правку сообщения собеседником. Тест проверяет, что старый адрес исчез, оба новых доступны и переходы по ним сохраняют черновик. Перед повтором перезапустите сервер и смените имя прогона. На физическом устройстве отдельно проверьте переход к каждой ссылке с VoiceOver.

## Вход и настройки на iPhone

Используйте одноразовый симулятор без сессии. Для ранее выполненного `testLogin` сначала запустите `testSignOut`. Нужна пересборка приложения с регистрацией `ChatPrivacySubscriber` через CocoaPods. Обновления Metro достаточно только для следующих правок TypeScript.

Для проверки первого запуска без адреса на чистом симуляторе запустите Metro с `EXPO_PUBLIC_API_URL=''` и выполните `bash "$qa/run.sh" "$device" setup testFirstServer`. Для проверки недоступного сервера после тестового входа остановите только процесс `fixtures.mjs`, оставьте Metro запущенным и выполните `bash "$qa/run.sh" "$device" offline testUnreachableServer`. С действующим снимком тест открывает «Вернуться ко входу» в настройках, без него — на экране повтора. Тест проверяет отмену, затем подтверждение удаления локальной сессии и повторный запуск. На Web [проверка адреса](../../e2e/server.spec.ts) перехватывает запросы API и не требует приглашений.

Запускайте проверки с `--settings` последовательно. Сценарии меняют состояние одного синтетического аккаунта. Режим включает тестовые чаты, отдельную сессию браузера, журнал и переключение ограничений. Он не реализует серверную проверку пароля, TOTP и подписей.

```bash
kill "$api"
node "$qa/fixtures.mjs" key.pem cert.pem --settings > fixture-settings.log 2>&1 &
api=$!
# Меняет localhost на 127.0.0.1, проверяет перезапуск до и после входа и выходит из аккаунта.
bash "$qa/run.sh" "$device" server testServerSelection
bash "$qa/run.sh" "$device" access testAccessForms testRegistration
bash "$qa/run.sh" "$device" preferences testSettingsJourney testThemeChoice testSettingsAccessibility
# На iOS 17+ с исходным выбором превью и активной сессией.
bash "$qa/run.sh" "$device" previews testNotificationPreviews
bash "$qa/run.sh" "$device" security testDevices testRestrictions testFactorFlow testRecoveryFlow \
  testDismissPendingCodes testEmergency
# Только на iPhone с индикатором «Домой».
bash "$qa/run.sh" "$device" privacy testSwitcherPrivacy
bash "$qa/run.sh" "$device" logout testSignOut
bash "$qa/run.sh" "$device" second-factor testSignInCode
```

Для iPhone SE повторите вход и регистрацию с `xcrun simctl ui "$device" content_size accessibility-large`. В конце верните `large`. Для проверки тёмного режима используйте `xcrun simctl ui "$device" appearance dark`. Каждый запуск требует нового имени результата.

- `testAccessForms` проверяет сохранение черновика при отмене закрытия и проводит аудит входа и регистрации. `testRegistration` проверяет длину пароля после смены фокуса и переход с помощью «Далее». Проверки клавиатуры сравнивают нижнюю границу кнопки с верхней границей клавиатуры. Если симулятор использует аппаратную клавиатуру, отключите её для этого прогона.
- `testRestrictions` намеренно получает синтетический IP-адрес даже с ограничением и проверяет, что клиент его скрывает. `testDismissPendingCodes` задерживает выдачу кодов до перехода к другой форме. После ответа сервера эта форма должна остаться открытой.
- `testSwitcherPrivacy` раскрывает тестовый секрет и переводит приложение в переключатель. Сценарий проверяет однородность центральной части карточки и скрытие секрета при возврате. На снимке `app-switcher` должен остаться замок. Сохраняйте результаты XCTest только для синтетических данных. В видеозаписях и вложениях при ошибках могут остаться секреты.

Для сквозной проверки используйте изолированный backend и одноразовые приглашения. Проверьте [вход с TOTP и ключом](../../e2e/factors.spec.ts), [подтверждение и защиту](../../e2e/approvals.spec.ts), [восстановление](../../e2e/recovery.spec.ts) и [отзыв сессий](../../e2e/security.spec.ts). Для проверки между платформами включите одобрение на доверенном устройстве в браузере, запросите вход с iPhone, сверьте фразы и подтвердите вход. Отзовите с телефона сессию браузера и проверьте, что тот вернулся ко входу. Для проверки ключа непосредственно на iOS нужен [подготовленный домен](../../../docs/ios-factors.md).

## Этап 8

Подготовьте [одноразовый стенд](#одноразовый-стенд) без измерительных вставок, [как на этапе 4](#этап-4). После добавления `TabletWindowView.swift` обновите Pods и пересоберите приложение. Для iPad Air используйте тип `com.apple.CoreSimulator.SimDeviceType.iPad-Air-11-inch-M4` с iOS 26.5, для iPad mini — `com.apple.CoreSimulator.SimDeviceType.iPad-mini-A17-Pro` с iOS 27.0. Интерфейс симулятора английский, экранная клавиатура включена. Перед каждым прогоном загрузки запустите свежий сервер с флагом `--media`. Он проверяет, что получил ровно один PUT. Пока тест проверяет прочтение, на других устройствах тестовый клиент должен быть закрыт.

```bash
kill "$api"
node "$qa/fixtures.mjs" key.pem cert.pem --media > fixture-ipad.log 2>&1 &
api=$!
xcrun simctl addmedia "$device" "$root/../docs/redesign/photo-1.jpg"
# Один раз после установки приложения и сертификата на каждый симулятор.
bash "$qa/run.sh" "$device" ipad-login testLogin
```

Для проверки в Release после входа выполните команды `xcodebuild` и `xcrun simctl install` из [этапа 6](#этап-6). Оставьте сервер в режиме `--media`.

На iPad Air включите в Settings → Multitasking & Gestures режим Windowed Apps и разверните SimpleChat на весь экран в книжной ориентации. Два теста с `Window` в названии перетаскивают системный маркер изменения размера и возвращают прежнюю ширину. Для этих тестов в симуляторе должна быть видна кнопка скрытия экранной клавиатуры.

```bash
bash "$qa/run.sh" "$device" ipad-list testListAccessibility testTabletList testTabletPointer \
  testTabletSecurity testTabletShare testSettings
bash "$qa/run.sh" "$device" ipad-reading testTabletReading testTabletWindowResize testTabletWindowUpload
bash "$qa/run.sh" "$device" ipad-input testInputHeight testTabletReadGuards testTabletKeyboard
```

На iPad mini начните с полноэкранного окна в книжной ориентации. Поворот должен переключить стек в две колонки и обратно.

```bash
xcrun simctl ui "$device" appearance dark
bash "$qa/run.sh" "$device" mini-widths testTabletCollapse testTabletArchiveResize testTabletUpload
xcrun simctl ui "$device" content_size accessibility-large
bash "$qa/run.sh" "$device" mini-large testTabletLargeText
xcrun simctl ui "$device" content_size large
bash "$qa/run.sh" "$device" mini-regression testRowActions testMembershipChange \
  testInputHeight testReading testPhotoAndReturn
```

[Сценарии iPad](TabletUI.swift) сравнивают положение первого видимого сообщения относительно верхней границы ленты с допуском 2 pt. Для проверки меню учитывают положение кнопки вложений и карточки документа. Тест системного меню общего доступа закрывает его, не отправляя документ. Для проверки на устройстве подключите клавиатуру и трекпад. Выберите чат, прокрутите историю, введите подпись и прикрепите фото. Вызовите меню соседнего чата вторичным щелчком, закройте его и измените ширину окна. Проверьте позицию, подпись, вложение и видимость кнопки отправки. В поле сообщения Return добавляет строку, ⌘Return отправляет готовое сообщение.

## Этап 9

Используйте отдельный тестовый сервер с актуальной сборкой Web. Сценарии создают одноразовые приглашения, аккаунты, чаты и вложения. Из корня проекта на чистом локальном стенде запустите

```bash
./simplechat up
(cd client && pnpm exec playwright install chromium webkit)
./simplechat e2e e2e/web.spec.ts
```

[Три сценария Web](../../e2e/web.spec.ts) проходят в обоих движках. Они проверяют ширины 320, 839, 840 и 1440, прямую ссылку, переходы по истории, возврат фокуса, ввод и загрузку файла. На узком сенсорном экране проверьте, что при отпускании пальца меню остаётся открытым. В Chromium тест посылает отдельные события касания и отпускания, в WebKit удерживает кнопку указателя. Обычные касания выполняются в обоих браузерах.

Для воспроизводимой проверки увеличения тест задаёт область 720 × 450 CSS-пикселей с коэффициентом 2. Дополнительно откройте окно 1440 × 900 и установите масштаб страницы 200% средствами браузера. Пройдите настройки, список, меню сообщения и ввод с помощью `Tab`, `Shift+Tab`, `Enter`, `Shift+F10`, стрелок и `Escape`. На длинной переписке перейдите от заголовка к полю ввода, минуя историю. Проверьте ввод через системную IME и перетаскивание файла из файлового менеджера отдельно от синтетических событий Playwright.

Для полного прогона используйте `./simplechat e2e`. [Результаты и снимки](../../../docs/redesign/web/README.md) сделаны отдельно от рабочих данных.

## Этап 10

Сначала проверьте клиент из корня репозитория и [прогоните Playwright](#этап-9) на отдельном локальном сервере. Полный прогон создаёт тестовые аккаунты. На нём должны работать выдача приглашений, хранилище файлов и сканирование вложений.

```bash
docker compose -f backend/compose.yaml exec -T identity python -m simplechat.openapi | cmp - contracts/openapi.json
(cd client && pnpm run typecheck && pnpm exec tsc --noEmit --noUnusedLocals --noUnusedParameters &&
  pnpm test && pnpm run check:api && pnpm run build:web && pnpm run export:ios)
./simplechat e2e
```

Для [проверки нескольких сессий](../../e2e/avatars.spec.ts) используем две сессии одного человека и третью у собеседника. Дважды смените аватар до отправки сообщений. Затем собеседник отправляет первое сообщение. Закрепите чат в первой сессии и открепите во второй. Счётчик в обеих остаётся равен единице, у собеседника закрепления нет. Поведение при обрыве связи проверяют [доставка](../../e2e/direct.spec.ts) и [повтор отправки](../../e2e/thread.spec.ts). Второй сценарий в этом файле отправляет 205 сообщений и трижды возвращается к сообщению № 185. При ручной выдаче приглашений для него нужны переменные `SIMPLECHAT_INVITE_AO` и `SIMPLECHAT_INVITE_AP`.

### Проверка сборки под iPhone

После подготовки [стенда](#одноразовый-стенд) проверьте отдельно сборку под iOS без запуска на телефоне. Команда использует SDK устройства и временный каталог Xcode. Подпись отключена только для этой проверки компиляции.

```bash
xcodebuild -workspace "$root/ios/SimpleChat.xcworkspace" -scheme SimpleChat -configuration Release \
  -destination 'generic/platform=iOS' -derivedDataPath "$tmp/Device" \
  CODE_SIGNING_ALLOWED=NO CODE_SIGNING_REQUIRED=NO EXPO_PUBLIC_API_URL=https://localhost:8443 \
  EXPO_OFFLINE=1 EXPO_NO_DOTENV=1 -quiet build
app="$tmp/Device/Build/Products/Release-iphoneos/SimpleChat.app"
xcrun vtool -show-build "$app/SimpleChat"
plutil -extract MinimumOSVersion raw "$app/Info.plist"
```

Для [проверки на телефоне](../../../docs/redesign/release/README.md#отдельно-на-физическом-iphone) нужна подписанная сборка с адресом тестового сервера, доступным с iPhone.

### Возврат из фона и уведомления

Используйте [одноразовый стенд](#одноразовый-стенд) на английском с включённой экранной клавиатурой. После `testLogin` в Debug остановите его Metro и сервер. Оставайтесь в каталоге `$tmp`. Чтобы получить системное разрешение на баннеры в симуляторе, меняем только временную копию. Регистрация устройства и запрос токена не выполняются.

```bash
kill "$metro" "$api"
node "$qa/instrument.mjs" "$tmp/client" --alerts
node "$qa/fixtures.mjs" key.pem cert.pem --media > tap-api.log 2>&1 &
api=$!
(cd client && EXPO_PUBLIC_API_URL=https://localhost:18443 EXPO_OFFLINE=1 exec ./node_modules/.bin/expo start --localhost --port 18181) > tap-metro.log 2>&1 &
metro=$!
# Дождитесь готовности обоих процессов. Разрешение выдаётся один раз.
bash "$qa/run.sh" "$device" grant testAllowSimulatorAlerts
kill "$metro"
unset metro
```

Установите **Release поверх Debug** по командам сборки и установки из [этапа 6](#этап-6), сохранив сессию и сервер `--media`. В Release используется исходный обработчик уведомлений. Не запускайте другие тесты на том же сервере одновременно.

```bash
bash "$qa/push.sh" "$device" notifications
bash "$qa/run.sh" "$device" release-ui testForegroundDelivery testReleaseTargets
bash "$qa/run.sh" "$device" images testComposerImages
```

- [push.sh](push.sh) передаёт два сообщения через `simctl push`. [XCTest](ReleaseUI.swift) нажимает баннеры SpringBoard. Первое нажатие закрывает настройки и открывает диалог с Максимом. Второе уведомление ведёт в другой чат с устаревшим идентификатором членства. Диалог с Максимом и черновик должны сохраниться. Тест не обращается к APNs.
- `testForegroundDelivery` отправляет сообщение в фоне. До возврата оно остаётся непрочитанным, затем появляется ровно один раз и получает квитанцию. Черновик сохраняется. Перед повтором запустите свежий сервер `--media`.
- `testReleaseTargets` проверяет минимальную область касания 44 × 44 pt. Для системных кнопок «Новый чат» и «Сведения о чате» нажимает четыре угловые точки внутри этой области. Поле ввода должно иметь одну подпись «Сообщение» в пустом и заполненном состоянии.
- `testComposerImages` открывает три переписки с цветным, светлым и тёмным фото. Сравните `draft-color`, `draft-light` и `draft-dark` с такими же снимками из прогона без API стекла. Проверьте читаемость введённого текста и доступность кнопки отправки над клавиатурой.
- В сценариях [этапа 6](#этап-6) проверяйте `viewer-access`, `viewer-light-image` и `viewer-dark-image`. Управление просмотром остаётся выше изображения. Сравните с `testMediaPreferences`, в котором отключена прозрачность. На ранней iOS проверьте сплошную панель и системные значки.

### Сплошные панели при недоступном API

Если раннего runtime нет, в отдельной копии Debug вместо обычной вставки используйте `node "$qa/instrument.mjs" "$tmp/client" --no-glass`. Перезапустите тестовый Metro и сервер с флагом `--media`. Оставьте обычный контраст и разрешите прозрачность. В этом режиме меняется только результат проверки доступности API собственного материала.

```bash
bash "$qa/run.sh" "$device" fallback-images testComposerImages
bash "$qa/run.sh" "$device" fallback testCompose testThreadAccessibility testMediaAccessibility testSettings
```

Сравните фон панели ввода на снимке `typing` и кнопки просмотра на `viewer-access` с обычным режимом. Проверьте отправку, смену фокуса и доступность управления. Для проверки совместимости UIKit и системных панелей нужна сама ранняя iOS.

### Сравнение с исходной версией

На одном симуляторе оставьте одинаковые размер шрифта, тему, клавиатуру и Debug-сборку. Проводите измерения отдельно от сборок и остальных тестов. Используйте [прогон](#прогон) без флагов сервера и без `--alerts`. Перед серией откройте настройки для прогрева. Для каждой версии выполните по три `testMeasure` с отдельными именами и логами. Перед сравнением убедитесь, что в каждом логе шесть свайпов, 11 событий ввода и одно открытие клавиатуры.

Для исходной версии возьмите `client` из `7321cce`. Код приложения совпадает с `b623eab`. Используйте ту же нативную сборку и каталог зависимостей для двух отдельных копий Metro. Из каталога `$tmp` подготовьте вторую копию без изменения рабочей ветки. После этих команд запустите в `client-old` Metro с теми же параметрами, что в [инструкции](#одноразовый-стенд).

```bash
mkdir source-old client-old
git -C "$root/.." archive 7321cce client | tar -xf - -C source-old
cp -cR "$root/node_modules" client-old/
node source-old/client/tests/redesign/instrument.mjs "$tmp/client-old"
cp "$qa/probe.js" client-old/src/features/thread/probe.js
```

Запускайте один и тот же сценарий XCTest из текущей версии. На исходной версии ожидается ошибка проверки доступности кнопки отправки. Проверьте, что причиной остановки стала именно проверка `XCTAssertTrue(send.isHittable)` после снимка `keyboard`. Замеры до неё и строка `send-hittable` сохраняются в логах. Если `run.sh` остановился на этой проверке, извлеките снимки вручную, подставив имя прогона. Для обеих версий запускайте текущий [report.mjs](report.mjs) с именем прогона и логом сервера.

```bash
xcrun xcresulttool export attachments --path before-1.xcresult --output-path before-1 --filter '*.png'
node "$qa/report.mjs" before-1 before-1-api.log
```

Для каждого прогона сохраните отдельный лог сервера с именем `<прогон>-api.log` вместе с одноимёнными `.log` и `.rss` от XCTest. Сведите по три прогона для каждой версии.

```bash
node "$qa/report.mjs" --series before-1 before-2 before-3
node "$qa/report.mjs" --series after-1 after-2 after-3
```

Для контрольной серии со сплошной подложкой выполните `node "$qa/instrument.mjs" "$tmp/client" --no-glass --measure` и перезапустите Metro. Системные материалы навигации и настройки симулятора останутся прежними.

Скрипт считает медиану и p95 по объединённым интервалам каждого вида. Для памяти берёт медиану в каждом двухсекундном окне, затем медиану прогонов. Прирост после закрытия считает отдельно в каждом прогоне до объединения. Показ клавиатуры измеряется между событиями `keyboardWillShow` и `keyboardDidShow`.

Отдельно в Release выполните [серию из 36 просмотров](#этап-6) на свежем сервере без флагов. Для дополнительного показателя `Physical footprint` во втором терминале перейдите в каталог прогона и следите за `repeated.log`. Снимайте сводку при появлении меток `rss-before`, `rss-after-1`, `rss-after-12`, `rss-after-28` и `rss-after-36`. Второй столбец `repeated.rss` содержит PID процесса приложения тестового симулятора.

```bash
pid=$(tail -n 1 repeated.rss | awk '{print $2}')
case "$(ps -p "$pid" -o comm=)" in
  */SimpleChat.app/SimpleChat) vmmap -summary "$pid" | grep -E '^(Physical footprint:|Image IO)' ;;
esac
```

[Результаты и проверки на физическом iPhone](../../../docs/redesign/release/README.md).

## Завершение

По завершении остановите тестовые процессы, удалите **только созданный для этого прогона** симулятор и временную папку с ключами.

```bash
if [ -n "${metro:-}" ]; then kill "$metro"; fi
kill "$api"
xcrun simctl shutdown "$device"
xcrun simctl delete "$device"
printf 'Временная папка для удаления: %s\n' "$tmp"
```
