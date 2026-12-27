import UIKit
import XCTest

// Run on a disposable phone against fixtures.mjs --settings. Do not retain
// attachments from a real account, especially when working with recovery codes.
extension DesignUI {
    private var samplePassword: String { "local-qa-test-only" }
    private var sampleSecret: String { "EXAMPLE2EXAMPLE3EXAMPLE4EXAMPLE5" }

    private func tapSetting(_ label: String) {
        let button = app.buttons[label]
        XCTAssertTrue(button.waitForExistence(timeout: 8), label)
        button.tap()
    }

    private func openPreferences(_ label: String? = nil) {
        XCTAssertTrue(settings.waitForExistence(timeout: 45))
        XCTAssertTrue(settings.wait(for: \.isHittable, toEqual: true, timeout: 10))
        settings.tap()
        XCTAssertTrue(app.buttons["Профиль"].waitForExistence(timeout: 5))
        if let label { tapSetting(label) }
    }

    private func backFrom(_ title: String) {
        let bar = app.navigationBars[title]
        XCTAssertTrue(bar.waitForExistence(timeout: 5), title)
        bar.buttons.firstMatch.tap()
        XCTAssertTrue(bar.waitForNonExistence(timeout: 5), title)
    }

    // Run after testLogin on a fresh iOS 17+ simulator. APNs is unavailable
    // there, but the switch still uses the app's shared Keychain group.
    func testNotificationPreviews() {
        openPreferences("Уведомления")
        let previews = app.switches["Показывать превью"]
        XCTAssertTrue(previews.waitForExistence(timeout: 8))
        XCTAssertEqual(previews.value as? String, "1")
        capture("previews-enabled")
        previews.tap()
        expectation(for: NSPredicate(format: "value == '0'"), evaluatedWith: previews)
        waitForExpectations(timeout: 5)
        app.terminate()
        app.launch()
        openPreferences("Уведомления")
        XCTAssertTrue(previews.waitForExistence(timeout: 8))
        XCTAssertEqual(previews.value as? String, "0")
        capture("previews-hidden")
        previews.tap()
        expectation(for: NSPredicate(format: "value == '1'"), evaluatedWith: previews)
        waitForExpectations(timeout: 5)
    }

    private func enter(_ value: String, into field: XCUIElement) {
        XCTAssertTrue(field.waitForExistence(timeout: 8))
        field.tap()
        field.typeText(value)
    }

    private func checkConfirmation(_ title: String) {
        let keyboard = app.keyboards.firstMatch
        XCTAssertTrue(keyboard.waitForExistence(timeout: 5))
        let action = app.buttons[title]
        XCTAssertTrue(action.waitForExistence(timeout: 5))
        XCTAssertTrue(action.isHittable, title)
        XCTAssertLessThanOrEqual(action.frame.maxY, keyboard.frame.minY + 1, title)
    }

    private func verifyIdentity() {
        enter(samplePassword, into: app.secureTextFields["Текущий пароль"])
        checkConfirmation("Подтвердить паролем")
        tapSetting("Подтвердить паролем")
    }

    func testAccessForms() throws {
        let invite = app.buttons["У меня есть приглашение"]
        XCTAssertTrue(invite.waitForExistence(timeout: 45))
        capture("sign-in")
        try app.performAccessibilityAudit()
        tapSetting("Восстановить доступ")
        let privateLogin = app.textFields["Приватный логин"]
        XCTAssertTrue(privateLogin.waitForExistence(timeout: 8))
        capture("restore-access")
        enter("UserMobile", into: privateLogin)
        checkConfirmation("Резервный код")
        tapSetting("Закрыть")
        tapSetting("У меня есть приглашение")
        XCTAssertTrue(app.textFields["Код приглашения"].waitForExistence(timeout: 8))
        capture("join")
        try app.performAccessibilityAudit()
        let login = app.textFields["Логин"]
        enter("Draft", into: login)
        tapSetting("Закрыть")
        tapSetting("Продолжить правку")
        XCTAssertEqual(login.value as? String, "Draft")
        tapSetting("Закрыть")
        tapSetting("Выйти без сохранения")
        XCTAssertTrue(invite.waitForExistence(timeout: 5))
    }

    // On a phone with a home indicator, inspect the actual SpringBoard card
    // while a synthetic QR and its manual-entry string are on a native sheet.
    func testSwitcherPrivacy() throws {
        try XCTSkipIf(app.frame.height < app.frame.width * 2, "Requires a home indicator")
        fixture("settings-reset")
        openPreferences("Безопасность")
        tapSetting("Подключить TOTP")
        verifyIdentity()
        tapSetting("Показать секрет")
        XCTAssertTrue(app.staticTexts[sampleSecret].waitForExistence(timeout: 5))
        let start = app.coordinate(withNormalizedOffset: .init(dx: 0.5, dy: 0.999))
        let end = app.coordinate(withNormalizedOffset: .init(dx: 0.5, dy: 0.47))
        start.press(forDuration: 0.05, thenDragTo: end, withVelocity: .slow, thenHoldForDuration: 1)
        sleep(2)
        capture("app-switcher")
        let image = try XCTUnwrap(XCUIScreen.main.screenshot().image.cgImage)
        let area = CGRect(x: CGFloat(image.width) * 0.22, y: CGFloat(image.height) * 0.24,
                          width: CGFloat(image.width) * 0.4, height: CGFloat(image.height) * 0.5)
        let card = try XCTUnwrap(image.cropping(to: area))
        let gray = try XCTUnwrap(CGContext(data: nil, width: 100, height: 100, bitsPerComponent: 8, bytesPerRow: 100,
                                          space: CGColorSpaceCreateDeviceGray(), bitmapInfo: CGImageAlphaInfo.none.rawValue))
        gray.draw(card, in: CGRect(x: 0, y: 0, width: 100, height: 100))
        let bytes = try XCTUnwrap(gray.data).bindMemory(to: UInt8.self, capacity: 10000)
        // A uniform background with a small lock. A QR alone would occupy
        // much more than two percent of this central part of the card.
        let different = (0..<10000).filter { abs(Int(bytes[$0]) - Int(bytes[0])) > 8 }
        XCTAssertLessThan(different.count, 200)
        app.activate()
        XCTAssertTrue(app.buttons["Показать секрет"].waitForExistence(timeout: 8))
        XCTAssertFalse(app.staticTexts[sampleSecret].exists)
    }

    // Start signed out. Exercise the new-password field across a focus change.
    func testRegistration() {
        let invite = app.buttons["У меня есть приглашение"]
        XCTAssertTrue(invite.waitForExistence(timeout: 55))
        capture("login")
        invite.tap()
        XCTAssertTrue(app.textFields["Код приглашения"].waitForExistence(timeout: 5))
        capture("registration")
        enter("example", into: app.textFields["Код приглашения"])
        enter("MockSender", into: app.textFields["Логин"])
        let password = app.secureTextFields.firstMatch
        enter(samplePassword, into: password)
        let username = app.textFields["Публичное имя"]
        enter("MockSender", into: username)
        XCTAssertEqual((password.value as? String)?.count, samplePassword.count)
        // The last field may start below the fold on a small phone. Use Next
        // and make sure the keyboard stays attached to the new first responder.
        username.typeText("\n")
        app.textFields["Отображаемое имя"].typeText("Alex")
        checkConfirmation("Создать аккаунт")
        capture("registration-keyboard")
        tapSetting("Создать аккаунт")
        XCTAssertTrue(settings.waitForExistence(timeout: 15))
    }

    func testSignOut() {
        openPreferences()
        // Let the large title collapse before tapping the row above the tab bar.
        app.swipeUp()
        tapSetting("Выйти из аккаунта")
        app.swipeUp()
        tapSetting("Выйти")
        XCTAssertTrue(app.buttons["Войти"].waitForExistence(timeout: 10))
        XCTAssertFalse(chatsTab.exists)
    }

    // Fresh install with EXPO_PUBLIC_API_URL set to the empty string in Debug.
    func testFirstServer() {
        let address = app.textFields["Адрес сервера"]
        XCTAssertTrue(address.waitForExistence(timeout: 45))
        XCTAssertFalse(app.secureTextFields.firstMatch.exists)
        capture("first-server")
        enter("https://localhost:18443", into: address)
        checkConfirmation("Продолжить")
        tapSetting("Продолжить")
        let server = app.buttons["Сервер"]
        XCTAssertTrue(server.waitForExistence(timeout: 8))
        XCTAssertEqual(server.value as? String, "localhost:18443")
        XCTAssertTrue(app.secureTextFields.firstMatch.exists)
    }

    // Stop the fixture after signing in on the disposable simulator.
    func testUnreachableServer() {
        let back = "Вернуться ко входу"
        // A valid snapshot keeps the chat tabs mounted. Only an expired or
        // missing snapshot offers local sign-out directly on the retry screen.
        let cached = settings.waitForExistence(timeout: 6)
        if cached { openPreferences() }
        let forget = app.buttons[cached ? "offline-forget" : back]
        XCTAssertTrue(forget.waitForExistence(timeout: 45))
        if cached && !forget.isHittable { app.swipeUp() }
        XCTAssertTrue(forget.wait(for: \.isEnabled, toEqual: true, timeout: 5))
        forget.tap()
        app.alerts.buttons["Отмена"].tap()
        XCTAssertTrue(app.buttons[cached ? "Данные и память" : "Попробовать снова"].exists)
        XCTAssertTrue(forget.wait(for: \.isEnabled, toEqual: true, timeout: 5))
        forget.tap()
        app.alerts.buttons[back].tap()
        XCTAssertTrue(app.buttons["Сервер"].waitForExistence(timeout: 8))
        app.terminate()
        app.launch()
        XCTAssertTrue(app.buttons["Сервер"].waitForExistence(timeout: 45))
    }

    // Start signed out with a localhost default. The fixture certificate
    // covers both hostnames, so we can also test restoring a custom address.
    func testServerSelection() throws {
        let server = app.buttons["Сервер"]
        XCTAssertTrue(server.waitForExistence(timeout: 45))
        capture("server-login")
        tapSetting("Сервер")
        let field = app.textFields["Адрес сервера"]
        XCTAssertTrue(field.waitForExistence(timeout: 8))
        let original = try XCTUnwrap(field.value as? String)
        capture("server-edit")
        field.tap()
        field.typeText("/v1")
        tapSetting("Сохранить")
        let invalid = app.staticTexts.matching(NSPredicate(format: "label BEGINSWITH 'Введите HTTPS'")).firstMatch
        XCTAssertTrue(invalid.waitForExistence(timeout: 5))
        tapSetting("Закрыть")
        tapSetting("Сервер")
        XCTAssertTrue(field.waitForExistence(timeout: 8))
        XCTAssertEqual(field.value as? String, original)
        field.tap()
        field.typeText(String(repeating: XCUIKeyboardKey.delete.rawValue, count: original.count))
        field.typeText("https://127.0.0.1:18443/")
        checkConfirmation("Сохранить")
        tapSetting("Сохранить")
        XCTAssertTrue(server.waitForExistence(timeout: 8))
        XCTAssertEqual(server.value as? String, "127.0.0.1:18443")
        app.terminate()
        app.launch()
        XCTAssertTrue(server.waitForExistence(timeout: 45))
        XCTAssertEqual(server.value as? String, "127.0.0.1:18443")
        enter("UserMobile", into: app.textFields["Логин"])
        enter(samplePassword, into: app.secureTextFields.firstMatch)
        tapSetting("Войти")
        XCTAssertTrue(settings.waitForExistence(timeout: 15))
        app.terminate()
        app.launch()
        openPreferences("Выйти из аккаунта")
        tapSetting("Выйти")
        XCTAssertTrue(server.waitForExistence(timeout: 10))
        XCTAssertEqual(server.value as? String, "127.0.0.1:18443")
    }

    func testSignInCode() {
        let login = app.textFields["Логин"]
        XCTAssertTrue(login.waitForExistence(timeout: 45))
        enter("UserTOTP", into: login)
        enter(samplePassword, into: app.secureTextFields.firstMatch)
        checkConfirmation("Войти")
        tapSetting("Войти")
        // iOS may offer to save this synthetic password when the field leaves the hierarchy.
        let later = app.buttons.matching(NSPredicate(format: "label IN %@", ["Not Now", "Не сейчас"])).firstMatch
        if later.waitForExistence(timeout: 3) { later.tap() }
        // The text field already exists while the system password prompt is
        // dismissing. A tap at that point can miss the field on iOS 27.
        let code = app.textFields["Код из приложения"]
        XCTAssertTrue(code.wait(for: \.isHittable, toEqual: true, timeout: 8))
        enter("123456", into: code)
        checkConfirmation("Войти")
        tapSetting("Войти")
        XCTAssertTrue(settings.waitForExistence(timeout: 15))
    }

    func testSettingsJourney() {
        openPreferences()
        capture("preferences")
        for (label, title) in [("Профиль", "Профиль"), ("Оформление", "Оформление"),
                               ("Уведомления", "Уведомления"), ("Заблокированные пользователи", "Заблокированные")] {
            tapSetting(label)
            if label == "Профиль" { capture("profile") }
            if label == "Уведомления" { capture("notifications") }
            backFrom(title)
        }
        tapSetting("Журнал безопасности")
        let login = app.buttons.matching(NSPredicate(format: "label BEGINSWITH %@", "Новый вход")).firstMatch
        XCTAssertTrue(login.waitForExistence(timeout: 8))
        capture("journal")
        login.tap()
        XCTAssertTrue(app.staticTexts["192.0.2.5"].waitForExistence(timeout: 5))
        capture("event")
        tapSetting("Проверить устройства")
        backFrom("Устройства")
        backFrom("Запись журнала")
        backFrom("Журнал")
        XCTAssertTrue(chatsTab.wait(for: \.isHittable, toEqual: true, timeout: 5))
        chatsTab.tap()
        XCTAssertTrue(app.buttons["Новый чат"].waitForExistence(timeout: 5))
    }

    func testFactorFlow() {
        fixture("settings-reset")
        defer { fixture("settings-reset") }
        openPreferences("Безопасность")
        XCTAssertTrue(app.buttons["Подключить TOTP"].waitForExistence(timeout: 8))
        capture("factors")
        tapSetting("Ключи доступа (Passkey)")
        let addKey = app.buttons["Добавить ключ доступа"]
        XCTAssertTrue(addKey.waitForExistence(timeout: 5))
        XCTAssertFalse(addKey.isEnabled)
        capture("local-passkey")
        backFrom("Ключи доступа")
        tapSetting("Подключить TOTP")
        verifyIdentity()
        let reveal = app.buttons["Показать секрет"]
        XCTAssertTrue(reveal.waitForExistence(timeout: 8))
        let secret = app.staticTexts[sampleSecret]
        XCTAssertFalse(secret.exists)
        reveal.tap()
        XCTAssertTrue(secret.waitForExistence(timeout: 5))
        XCUIDevice.shared.press(.home)
        app.activate()
        XCTAssertTrue(reveal.waitForExistence(timeout: 8))
        XCTAssertFalse(secret.exists)
        let field = app.textFields["Код из приложения"]
        enter("000000", into: field)
        checkConfirmation("Завершить настройку")
        tapSetting("Завершить настройку")
        XCTAssertTrue(app.staticTexts["Проверьте код и время на устройстве."].waitForExistence(timeout: 5))
        enter("123456", into: field)
        tapSetting("Завершить настройку")
        XCTAssertTrue(app.buttons["Заменить TOTP"].waitForExistence(timeout: 8))
        XCTAssertFalse(reveal.exists)
    }

    func testDevices() {
        fixture("settings-reset")
        defer { fixture("settings-reset") }
        openPreferences("Устройства")
        let revoke = app.buttons["Завершить сессию"]
        XCTAssertTrue(revoke.waitForExistence(timeout: 8))
        capture("devices")
        revoke.tap()
        tapSetting("Отмена")
        revoke.tap()
        tapSetting("Завершить")
        XCTAssertTrue(app.staticTexts["Других активных сессий нет."].waitForExistence(timeout: 8))
        XCTAssertFalse(revoke.exists)
    }

    func testRestrictions() {
        fixture("settings-lock")
        defer { fixture("settings-reset") }
        openPreferences("Устройства")
        XCTAssertTrue(app.buttons["Подтверждение устройства"].waitForExistence(timeout: 8))
        XCTAssertFalse(app.staticTexts["2001:db8:1234:abcd:9876:fedc:face:5678"].exists)
        XCTAssertFalse(app.buttons["Завершить сессию"].isEnabled)
        tapSetting("Подтверждение устройства")
        XCTAssertTrue(app.buttons["Добавить доверенное устройство"].waitForExistence(timeout: 8))
        backFrom("Доверенные устройства")
        backFrom("Устройства")
        tapSetting("Безопасность")
        let refresh = app.buttons["Проверить доступ"]
        XCTAssertTrue(refresh.waitForExistence(timeout: 8))
        let change = app.buttons["Изменить пароль"]
        XCTAssertFalse(change.isEnabled)
        capture("restrictions")
        fixture("settings-reset")
        refresh.tap()
        XCTAssertTrue(refresh.waitForNonExistence(timeout: 5))
        XCTAssertTrue(change.isEnabled)
    }

    func testRecoveryFlow() {
        fixture("settings-reset")
        defer { fixture("settings-reset") }
        openPreferences("Восстановление доступа")
        XCTAssertTrue(app.buttons["Получить коды"].waitForExistence(timeout: 8))
        capture("recovery")
        tapSetting("Добавить контакт")
        backFrom("Новый контакт")
        tapSetting("Получить коды")
        verifyIdentity()
        let activate = app.buttons["Активировать коды"]
        XCTAssertTrue(activate.waitForExistence(timeout: 8))
        XCTAssertFalse(activate.isEnabled)
        let visible = app.descendants(matching: .any).matching(NSPredicate(format: "label CONTAINS %@", "example-code-"))
        XCTAssertEqual(visible.count, 0)
        tapSetting("Показать коды")
        XCTAssertTrue(visible.firstMatch.waitForExistence(timeout: 5))
        XCTAssertEqual(visible.count, 10)
        for index in 0..<10 {
            XCTAssertTrue(visible["Код \(index + 1) из 10, example-code-\(index)"].exists)
        }
        tapSetting("Скрыть коды")
        XCTAssertTrue(visible.firstMatch.waitForNonExistence(timeout: 5))
        let saved = app.descendants(matching: .any)["Я сохранил коды"]
        saved.tap()
        XCTAssertTrue(activate.isEnabled)
        saved.tap()
        XCTAssertFalse(activate.isEnabled)
        saved.tap()
        activate.tap()
        XCTAssertTrue(app.buttons["Заменить коды"].waitForExistence(timeout: 8))
        XCTAssertFalse(activate.exists)
    }

    func testDismissPendingCodes() {
        fixture("settings-hold")
        defer { fixture("settings-reset") }
        openPreferences("Восстановление доступа")
        tapSetting("Получить коды")
        verifyIdentity()
        backFrom("Подтверждение")
        tapSetting("Добавить контакт")
        fixture("settings-release")
        XCTAssertFalse(app.buttons["Активировать коды"].waitForExistence(timeout: 3))
        XCTAssertTrue(app.textFields["Публичное имя контакта"].exists)
    }

    func testEmergency() {
        fixture("settings-reset")
        defer { fixture("settings-reset") }
        openPreferences("Экстренная защита")
        XCTAssertTrue(app.secureTextFields["Текущий пароль"].waitForExistence(timeout: 8))
        capture("emergency")
        verifyIdentity()
        let finish = app.buttons["Закончить проверку"]
        XCTAssertTrue(finish.waitForExistence(timeout: 8))
        XCTAssertFalse(finish.isEnabled)
        let checks = app.descendants(matching: .any).matching(NSPredicate(format: "label BEGINSWITH %@", "Проверено · "))
        XCTAssertEqual(checks.count, 4)
        for i in 0..<4 { checks.element(boundBy: i).tap() }
        XCTAssertTrue(finish.isEnabled)
        finish.tap()
        XCTAssertTrue(app.buttons["Подключить TOTP"].waitForExistence(timeout: 8))
    }

    func testSettingsAccessibility() throws {
        openPreferences()
        try app.performAccessibilityAudit()
        tapSetting("Безопасность")
        XCTAssertTrue(app.buttons["Подключить TOTP"].waitForExistence(timeout: 8))
        try app.performAccessibilityAudit()
    }
}
