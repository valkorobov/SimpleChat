import UIKit
import XCTest

final class DesignUI: XCTestCase {
    let app = XCUIApplication(bundleIdentifier: "dev.simplechat.mobile")
    private lazy var prefs = XCUIApplication(bundleIdentifier: "com.apple.Preferences")
    var settings: XCUIElement {
        // iPad and the pre-tabs baseline use a profile button in the list header.
        app.buttons.matching(NSPredicate(format: "identifier == 'tab-settings' OR label == 'Настройки'")).firstMatch
    }
    var chatsTab: XCUIElement { app.buttons["tab-chats"] }
    var composer: XCUIElement { app.textViews.firstMatch }

    override func setUpWithError() throws {
        continueAfterFailure = false
        app.launchArguments = ["-RCT_jsLocation", "localhost:18181"]
        app.launch()
    }

    override func tearDown() {
        // A simulator left on an open thread can acknowledge the next device's fixture messages.
        app.terminate()
        super.tearDown()
    }

    func capture(_ name: String, dark: Bool? = nil) {
        let screen = XCUIScreen.main.screenshot()
        let shot = XCTAttachment(screenshot: screen)
        shot.name = name
        shot.lifetime = .keepAlways
        add(shot)
        // Check the visible UI as well as the device setting. With these fixtures the
        // background and keyboard dominate the frame in both light and dark mode.
        guard let dark else { return }
        guard let image = screen.image.cgImage,
              let gray = CGContext(data: nil, width: 1, height: 1, bitsPerComponent: 8, bytesPerRow: 0,
                                   space: CGColorSpaceCreateDeviceGray(), bitmapInfo: CGImageAlphaInfo.none.rawValue),
              let pixel = gray.data else { return XCTFail("Could not read " + name) }
        gray.interpolationQuality = .high
        gray.draw(image, in: CGRect(x: 0, y: 0, width: 1, height: 1))
        XCTAssertEqual(pixel.load(as: UInt8.self) < 128, dark, name)
    }

    func testLogin() {
        let login = app.textFields.firstMatch
        XCTAssertTrue(login.waitForExistence(timeout: 45))
        login.tap()
        XCTAssertTrue(app.keyboards.firstMatch.waitForExistence(timeout: 5))
        for letter in "UserMobile" { login.typeText(String(letter)) }
        XCTAssertEqual(login.value as? String, "UserMobile")
        let password = app.secureTextFields.firstMatch
        password.tap()
        password.typeText("local-qa-test-only")
        app.buttons["Войти"].tap()
        XCTAssertTrue(settings.waitForExistence(timeout: 15))
    }

    func row(_ number: Int) -> XCUIElement {
        let id = String(format: "chat-row-00000000-0000-4000-8000-%012d", number)
        return app.buttons.matching(NSPredicate(format: "identifier == %@", id)).firstMatch
    }

    func openThread() {
        XCTAssertTrue(settings.waitForExistence(timeout: 30))
        let row = row(200)
        XCTAssertTrue(row.waitForExistence(timeout: 10))
        sleep(1)
        capture("chats")
        row.tap()
        XCTAssertTrue(composer.waitForExistence(timeout: 10))
        sleep(2)
        capture("thread")
    }

    func testSettings() {
        XCTAssertTrue(settings.waitForExistence(timeout: 30))
        settings.tap()
        XCTAssertTrue(app.buttons["Устройства"].waitForExistence(timeout: 5))
        sleep(1)
        capture("settings")
    }

    // This fixture starts in system mode. Leave it there for the other tests.
    func testThemeChoice() {
        XCTAssertTrue(settings.waitForExistence(timeout: 30))
        settings.tap()
        XCTAssertTrue(app.buttons["Устройства"].waitForExistence(timeout: 5))
        let appearance = app.buttons["Оформление"]
        let separatePage = appearance.exists
        if separatePage { appearance.tap() }
        for (label, name) in [("Светлая", "light"), ("Тёмная", "dark"), ("Системная", "system")] {
            let option = app.descendants(matching: .any).matching(NSPredicate(format: "label == %@", label)).firstMatch
            XCTAssertTrue(option.waitForExistence(timeout: 5))
            if !option.isHittable { app.swipeUp() }
            option.tap()
            XCTAssertTrue(option.isHittable)
            sleep(1)
            capture("choice-" + name, dark: name == "system" ? XCUIDevice.shared.appearance == .dark : name == "dark")
        }
        if separatePage { app.navigationBars["Оформление"].buttons.firstMatch.tap() }
        XCTAssertTrue(app.buttons["Устройства"].waitForExistence(timeout: 5))
        if chatsTab.exists { chatsTab.tap() }
        else { app.buttons["Закрыть"].tap() } // iPad and the pre-tabs baseline
        XCTAssertTrue(app.buttons["Новый чат"].waitForExistence(timeout: 5))
    }

    func testMeasure() {
        openThread()
        let photo = app.buttons["Открыть example.png"]
        XCTAssertTrue(photo.waitForExistence(timeout: 10))
        print("rss-before", Date().timeIntervalSince1970)
        sleep(2)
        photo.tap()
        let close = app.buttons["Закрыть"]
        XCTAssertTrue(close.waitForExistence(timeout: 5))
        sleep(1)
        print("rss-open", Date().timeIntervalSince1970)
        sleep(2)
        capture("photo")
        close.tap()
        sleep(1)
        print("rss-after", Date().timeIntervalSince1970)
        sleep(2)

        let top = app.coordinate(withNormalizedOffset: CGVector(dx: 0.42, dy: 0.24))
        let bottom = app.coordinate(withNormalizedOffset: CGVector(dx: 0.42, dy: 0.69))
        for _ in 0..<3 {
            top.press(forDuration: 0.05, thenDragTo: bottom, withVelocity: .slow, thenHoldForDuration: 0.1)
            sleep(1)
            bottom.press(forDuration: 0.05, thenDragTo: top, withVelocity: .slow, thenHoldForDuration: 0.1)
            sleep(1)
        }
        let jump = app.buttons["К последнему сообщению"]
        if jump.isHittable { jump.tap() }
        composer.tap()
        XCTAssertTrue(app.keyboards.firstMatch.waitForExistence(timeout: 5))
        for letter in "Great shot" { composer.typeText(String(letter)) }
        sleep(2)
        capture("keyboard")
        let send = app.buttons["Отправить"]
        print("send-hittable", send.isHittable, "gap", app.keyboards.firstMatch.frame.minY - send.frame.maxY)
        XCTAssertTrue(send.isHittable)
        XCTAssertLessThanOrEqual(send.frame.maxY, app.keyboards.firstMatch.frame.minY)
        let last = app.descendants(matching: .any).matching(NSPredicate(
            format: "label CONTAINS 'Тогда оставляем этот вариант?'"
        )).firstMatch
        XCTAssertTrue(last.isHittable)
        XCTAssertLessThanOrEqual(last.frame.maxY, composer.frame.minY)
    }
}

extension DesignUI {
    func testCompose() {
        openThread()
        let info = app.buttons["Сведения о чате"]
        XCTAssertTrue(info.isHittable)
        info.tap()
        let close = app.buttons["Закрыть"]
        XCTAssertTrue(close.waitForExistence(timeout: 5))
        close.tap()
        composer.tap()
        XCTAssertTrue(app.keyboards.firstMatch.waitForExistence(timeout: 5))
        composer.typeText("Great shot")
        sleep(1)
        capture("typing")
        let send = app.buttons["Отправить"]
        XCTAssertTrue(send.isHittable)
        XCTAssertLessThanOrEqual(send.frame.maxY, app.keyboards.firstMatch.frame.minY)
        send.tap()
        sleep(1)
        capture("sent")
        XCTAssertFalse(send.isEnabled)
        XCTAssertTrue(app.keyboards.firstMatch.exists)
        let start = app.coordinate(withNormalizedOffset: CGVector(dx: 0.001, dy: 0.36))
        let end = app.coordinate(withNormalizedOffset: CGVector(dx: 0.93, dy: 0.36))
        start.press(forDuration: 0.05, thenDragTo: end)
        XCTAssertTrue(settings.waitForExistence(timeout: 5))
        sleep(1)
        capture("back")
        if app.navigationBars.firstMatch.exists {
            XCTAssertGreaterThanOrEqual(row(200).frame.minY, app.navigationBars.firstMatch.frame.maxY - 1)
        }
    }
}

extension DesignUI {
    func testReading() {
        openThread()
        let start = app.coordinate(withNormalizedOffset: CGVector(dx: 0.001, dy: 0.4))
        let cancel = app.coordinate(withNormalizedOffset: CGVector(dx: 0.16, dy: 0.4))
        start.press(forDuration: 0.05, thenDragTo: cancel, withVelocity: .slow, thenHoldForDuration: 0.3)
        XCTAssertTrue(composer.isHittable)
        let top = app.coordinate(withNormalizedOffset: CGVector(dx: 0.48, dy: 0.27))
        let bottom = app.coordinate(withNormalizedOffset: CGVector(dx: 0.48, dy: 0.76))
        top.press(forDuration: 0.05, thenDragTo: bottom, withVelocity: .slow, thenHoldForDuration: 0.1)
        let jump = app.buttons["К последнему сообщению"]
        XCTAssertTrue(jump.waitForExistence(timeout: 5))
        composer.tap()
        XCTAssertTrue(app.keyboards.firstMatch.waitForExistence(timeout: 5))
        capture("reading")
        XCTAssertTrue(jump.isHittable)
        jump.tap()
        XCTAssertTrue(jump.waitForNonExistence(timeout: 5))
        let line = "Great shot! I really like this one. We could use it for the cover."
        // A single copy fits the 11-inch iPad in portrait. Exercise automatic wrapping there too.
        composer.typeText(String(repeating: line + " ", count: app.frame.width > 600 ? 4 : 1))
        sleep(1)
        capture("multiline")
        let send = app.buttons["Отправить"]
        XCTAssertTrue(send.isHittable)
        XCTAssertLessThanOrEqual(send.frame.maxY, app.keyboards.firstMatch.frame.minY)
        XCTAssertGreaterThan(composer.frame.height, 65)
        let header = app.navigationBars.firstMatch
        let headerBottom = header.exists ? header.frame.maxY : app.buttons["Сведения о чате"].frame.maxY
        XCTAssertGreaterThanOrEqual(composer.frame.minY, headerBottom)
    }
}

// English Settings on the isolated simulator. Preserve the original value even if a check fails.
extension DesignUI {
    private enum AccessibilitySetting: String {
        case transparency = "Reduce Transparency"
        case contrast = "Increase Contrast"
        case motion = "Reduce Motion"

        var page: String { self == .motion ? "Motion" : "Display & Text Size" }
    }

    private func accessibilitySwitch(_ setting: AccessibilitySetting, in settings: XCUIApplication) throws -> XCUIElement {
        settings.activate()
        let toggle = settings.switches.matching(NSPredicate(
            format: "label BEGINSWITH[c] %@ OR identifier == %@", setting.rawValue, setting.rawValue
        )).firstMatch
        func open(_ name: String) throws {
            let rows = [settings.buttons[name], settings.staticTexts[name], settings.cells[name]]
            for _ in 0..<4 {
                if let row = rows.first(where: { $0.exists && $0.isHittable }) {
                    // A tap immediately after scrolling large text can stop the scroll.
                    // Confirm navigation before looking for a switch on the next page.
                    row.tap()
                    if settings.navigationBars[name].waitForExistence(timeout: 3) { return }
                } else {
                    settings.swipeUp(velocity: .slow)
                }
            }
            capture("missing-" + name)
            throw NSError(domain: "DesignUI", code: 1, userInfo: [
                NSLocalizedDescriptionKey: "Missing Settings row " + name
            ])
        }
        if !toggle.exists && !settings.navigationBars[setting.page].exists {
            // Settings retains its last page between changes.
            let previous = setting == .motion ? "Display & Text Size" : "Motion"
            if settings.navigationBars[previous].exists {
                settings.navigationBars[previous].buttons.firstMatch.tap()
                _ = settings.navigationBars["Accessibility"].waitForExistence(timeout: 3)
            }
            if !settings.navigationBars["Accessibility"].exists { try open("Accessibility") }
            try open(setting.page)
        }
        for _ in 0..<4 {
            if toggle.exists && toggle.isHittable { return toggle }
            settings.swipeUp(velocity: .slow)
        }
        capture("missing-" + setting.rawValue)
        throw NSError(domain: "DesignUI", code: 2, userInfo: [
            NSLocalizedDescriptionKey: "Missing " + setting.rawValue
        ])
    }

    private func set(_ setting: AccessibilitySetting, to value: Bool, in settings: XCUIApplication) throws {
        let expected = value ? "1" : "0"
        // Settings can still be resuming on iOS 27. Re-read the switch before retrying a missed tap.
        for _ in 0..<2 {
            let control = try accessibilitySwitch(setting, in: settings)
            guard control.value as? String != expected else { return }
            let x: CGFloat = control.frame.width > 100 ? 0.91 : 0.5
            control.coordinate(withNormalizedOffset: CGVector(dx: x, dy: 0.5)).tap()
            let deadline = Date().addingTimeInterval(3)
            repeat {
                if control.value as? String == expected { return }
                Thread.sleep(forTimeInterval: 0.2)
            } while Date() < deadline
        }
        throw NSError(domain: "DesignUI", code: 3, userInfo: [
            NSLocalizedDescriptionKey: "Could not change " + setting.rawValue
        ])
    }

    private func startDraft(_ screenshot: String) -> String {
        openThread()
        composer.tap()
        XCTAssertTrue(app.keyboards.firstMatch.waitForExistence(timeout: 5))
        let draft = "Draft 42"
        composer.typeText(draft)
        XCTAssertEqual(composer.value as? String, draft)
        capture(screenshot)
        continueAfterFailure = true
        return draft
    }

    private func checkDraft(_ draft: inout String, screenshot: String, suffix: String, dark: Bool? = nil) {
        XCTAssertTrue(composer.waitForExistence(timeout: 8))
        let keyboard = app.keyboards.firstMatch.waitForExistence(timeout: 5)
        sleep(1)
        capture(screenshot, dark: dark)
        XCTAssertEqual(composer.value as? String, draft, screenshot)
        XCTAssertTrue(keyboard, screenshot)
        guard keyboard else { return }
        // No tap or explicit focus after a change. The same field must still accept typing.
        composer.typeText(suffix)
        draft += suffix
        XCTAssertEqual(composer.value as? String, draft, screenshot)
    }

    private func exercise(_ setting: AccessibilitySetting, draft: inout String, on: String, off: String) throws {
        let control = try accessibilitySwitch(setting, in: prefs)
        let value = try XCTUnwrap(control.value as? String)
        guard value == "0" || value == "1" else {
            throw NSError(domain: "DesignUI", code: 4, userInfo: [
                NSLocalizedDescriptionKey: "Unknown initial state for " + setting.rawValue
            ])
        }
        let initial = value == "1"
        var restored = false
        defer {
            if !restored {
                do { try set(setting, to: initial, in: prefs) }
                catch { XCTFail("Could not restore \(setting.rawValue): \(error)") }
                app.activate()
            }
        }
        for enabled in [!initial, initial] {
            try set(setting, to: enabled, in: prefs)
            restored = enabled == initial
            XCTAssertNotEqual(app.state, .notRunning)
            app.activate()
            checkDraft(&draft, screenshot: enabled ? on : off, suffix: enabled ? "1" : "2")
        }
    }

    func testToggle() throws {
        var draft = startDraft("transparency-before")
        try exercise(.transparency, draft: &draft, on: "reduced", off: "regular")
    }

    @MainActor
    func testMediaPreferences() throws {
        openThread()
        let open = app.buttons["Открыть example.png"]
        XCTAssertTrue(open.waitForExistence(timeout: 6))
        open.tap()
        let image = app.descendants(matching: .any).matching(identifier: "viewer-image").firstMatch
        XCTAssertTrue(image.waitForExistence(timeout: 6))
        // On iOS 26.5 a reused Settings process can report a hittable Motion
        // row that no longer opens. Start each Motion scenario independently.
        prefs.terminate()
        var saved: [(AccessibilitySetting, Bool)] = []
        continueAfterFailure = true
        defer {
            for (setting, value) in saved.reversed() {
                do { try set(setting, to: value, in: prefs) }
                catch { XCTFail("Could not restore \(setting.rawValue): \(error)") }
            }
            app.activate()
        }
        for setting in [AccessibilitySetting.transparency, .contrast, .motion] {
            let control = try accessibilitySwitch(setting, in: prefs)
            let value = try XCTUnwrap(control.value as? String)
            guard value == "0" || value == "1" else { return XCTFail("Unknown switch value") }
            saved.append((setting, value == "1"))
            try set(setting, to: true, in: prefs)
        }
        app.activate()
        XCTAssertTrue(image.waitForExistence(timeout: 8))
        try app.performAccessibilityAudit()
        let width = image.frame.width
        app.buttons["Увеличить"].tap()
        XCTAssertTrue(app.buttons["Уменьшить"].waitForExistence(timeout: 5))
        XCTAssertGreaterThan(image.frame.width, width * 1.5)
        app.buttons["Закрыть"].tap()
        XCTAssertTrue(open.waitForExistence(timeout: 5))
        app.buttons["Прикрепить файл"].tap()
        XCTAssertTrue(app.buttons["Файлы"].waitForExistence(timeout: 5))
        try app.performAccessibilityAudit()
        app.buttons["Закрыть"].tap()
        XCTAssertTrue(open.waitForExistence(timeout: 5))
    }

    func testAppearance() throws {
        prefs.terminate()
        var draft = startDraft("appearance-before")
        let device = XCUIDevice.shared
        let initial = device.appearance
        defer { device.appearance = initial }
        let other: XCUIDevice.Appearance = initial == .dark ? .light : .dark
        for mode in [other, initial] {
            device.appearance = mode
            XCTAssertEqual(device.appearance, mode)
            checkDraft(&draft, screenshot: mode == .dark ? "theme-dark" : "theme-light",
                       suffix: mode == .dark ? "3" : "4", dark: mode == .dark)
        }
        try exercise(.contrast, draft: &draft, on: "contrast-on", off: "contrast-off")
        try exercise(.motion, draft: &draft, on: "motion-reduced", off: "motion-regular")
    }
}
