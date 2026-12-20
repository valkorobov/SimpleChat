# Проверки интерфейса SimpleChat на симуляторе и в браузере

Для [проверки Web](#этап-9) достаточно тестового стенда и браузеров Playwright. Остальные разделы описывают работу с симулятором.

Нужны macOS, Xcode с указанным runtime, Node 24, OpenSSL 3+, Ruby с `xcodeproj` (входит в CocoaPods), установленные зависимости клиента и Debug-сборка для симулятора. Запускайте из корня репозитория в отдельной оболочке. Для исходной версии клиента и измерительных вставок используйте отдельный git worktree на `7321cce`. При сборке применяйте настройки подписи из команды ниже, иначе Keychain может оказаться недоступен. В этом сценарии реальные сервисы проекта не используются.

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
bash "$qa/run.sh" "$device" baseline testLogin testSettings testMeasure
node "$qa/report.mjs" baseline fixture.log
```

Снимки находятся в каталоге результата и в `.xcresult`. Время свайпов и ввода фиксирует [probe.js](probe.js), RSS процесса симулятора — [run.sh](run.sh). Значения и ограничения описаны в [отчёте](../../../docs/redesign/README.md). [fixtures.mjs](fixtures.mjs) обслуживает только сценарии этих проверок. Использовать его как реальный backend нельзя.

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
bash "$qa/run.sh" "$device" navigation testListNavigation testCompose testSettings
```

В `testRowActions` второй диалог заканчивается на `0201`. При выполнении команд в логе для него должны быть только запросы `PATCH … preferences`. Тест `testMembershipChange` через локальный `POST /fixture/rejoin` дважды меняет идентификатор членства. Первый раз открыто системное меню, второй раз показаны сведения. Маршрут есть только в тестовом сервере с флагом `--list`.

Для прогона на iPad см. [этап 8](#этап-8). Для проверки размера текста на iPhone повторите `testListAccessibility` с `xcrun simctl ui "$device" content_size accessibility-large`. Приложение на устройстве с VoiceOver нужно дополнительно проверить вручную. Выберите строку, перейдите к действиям ротора и проверьте доступность тех же команд, что в меню.

## Этап 5

Для [проверок переписки](ThreadUI.swift) используйте исходники без измерительных вставок, как на этапе 4. При генерации проекта `setup.rb` копирует все три файла Swift. Запустите сервер с флагом `--thread` вместо `--list`. Этот набор добавляет входящие сообщения по WebSocket, реакции и управляемую проверку загружаемого файла. Все устройства используют один тестовый аккаунт. Завершайте приложение на остальных симуляторах, иначе второй экран может подтвердить прочтение.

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

Для системного выбора фото нужен симулятор с английским интерфейсом. Тест выбирает первый снимок во временной медиатеке. Сервер отбрасывает содержимое файла, оставляет загрузку в состоянии проверки и по команде `/fixture/finish` проверяет, что после отмены жеста назад сохранилась ровно одна передача. Команды `/fixture/unread` и `/fixture/read` проверяют состояние на сервере. Во время жеста назад сервер отдельно фиксирует преждевременный запрос прочтения. Эти маршруты доступны только на локальном тестовом стенде.

Перед повторным прогоном перезапустите `fixtures.mjs`, чтобы вернуть начальные счётчики и состояние загрузки. На iPhone с размером текста `accessibility-large` повторите `testReading testThreadAccessibility`. На iPad в портретной ориентации запустите `testInputHeight testReading`. Для замеров по методике этапа 1 используйте сервер без флагов и временную копию с `instrument.mjs`.

На Web [проверка доставки](../../e2e/direct.spec.ts) сравнивает прочтение двух соседних сообщений, пока нижнее перекрыто панелью. [Проверка переписки](../../e2e/thread.spec.ts) меняет ширину окна, проверяет положение сообщения, рост поля и один ручной повтор отправки после возвращения сети. Оба сценария работают с локальным backend.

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

## Вход и настройки на iPhone

Используйте одноразовый симулятор без сессии. Для ранее выполненного `testLogin` сначала запустите `testSignOut`. Нужна пересборка приложения с регистрацией `ChatPrivacySubscriber` через CocoaPods. Обновления Metro достаточно только для следующих правок TypeScript.

Запускайте проверки с `--settings` последовательно. Сценарии меняют состояние одного синтетического аккаунта. Режим включает тестовые чаты, отдельную сессию браузера, журнал и переключение ограничений. Он не реализует серверную проверку пароля, TOTP и подписей.

```bash
kill "$api"
node "$qa/fixtures.mjs" key.pem cert.pem --settings > fixture-settings.log 2>&1 &
api=$!
bash "$qa/run.sh" "$device" access testAccessForms testRegistration
bash "$qa/run.sh" "$device" preferences testSettingsJourney testThemeChoice testSettingsAccessibility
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
bash "$qa/run.sh" "$device" mini-widths testTabletCollapse testTabletUpload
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

## Завершение

По завершении остановите тестовые процессы, удалите **только созданный для этого прогона** симулятор и временную папку с ключами.

```bash
kill "$metro" "$api"
xcrun simctl shutdown "$device"
xcrun simctl delete "$device"
printf 'Временная папка для удаления: %s\n' "$tmp"
```
