import XCTest

final class DesignUI: XCTestCase {
    let app = XCUIApplication(bundleIdentifier: "dev.simplechat.mobile")
    var settings: XCUIElement { app.buttons["Настройки"] }
    var composer: XCUIElement { app.textViews.firstMatch }

    override func setUpWithError() throws {
        continueAfterFailure = false
        app.launchArguments = ["-RCT_jsLocation", "localhost:18181"]
        app.launch()
    }

    func capture(_ name: String) {
        let shot = XCTAttachment(screenshot: XCUIScreen.main.screenshot())
        shot.name = name
        shot.lifetime = .keepAlways
        add(shot)
    }

    func testLogin() {
        let login = app.textFields.firstMatch
        XCTAssertTrue(login.waitForExistence(timeout: 45))
        login.tap()
        login.typeText("UserMobile")
        let password = app.secureTextFields.firstMatch
        password.tap()
        password.typeText("local-qa-test-only")
        app.buttons["Войти"].tap()
        XCTAssertTrue(settings.waitForExistence(timeout: 15))
    }

    func openThread() {
        XCTAssertTrue(settings.waitForExistence(timeout: 30))
        let row = app.buttons.matching(NSPredicate(format: "identifier == 'chat-row-00000000-0000-4000-8000-000000000200'")).firstMatch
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
        XCTAssertTrue(app.buttons["Закрыть"].waitForExistence(timeout: 5))
        sleep(1)
        capture("settings")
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
        capture("back")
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
        composer.typeText("Great shot! I really like this one. We could use it for the cover.")
        sleep(1)
        capture("multiline")
        let send = app.buttons["Отправить"]
        XCTAssertTrue(send.isHittable)
        XCTAssertLessThanOrEqual(send.frame.maxY, app.keyboards.firstMatch.frame.minY)
        XCTAssertGreaterThan(composer.frame.height, 65)
        XCTAssertGreaterThanOrEqual(composer.frame.minY, app.navigationBars.firstMatch.frame.maxY)
    }
}

// English Settings on the isolated simulator. Preserve the original value even if a check fails.
extension DesignUI {
    private func transparencySwitch(_ settings: XCUIApplication) throws -> XCUIElement {
        settings.activate()
        let display = "Display & Text Size"
        let toggle = settings.switches.matching(NSPredicate(
            format: "label BEGINSWITH[c] 'Reduce Transparency' OR identifier == 'Reduce Transparency'"
        )).firstMatch
        func open(_ name: String) throws {
            for _ in 0..<4 {
                for row in [settings.staticTexts[name], settings.buttons[name], settings.cells[name]] {
                    if row.exists && row.isHittable {
                        row.tap()
                        _ = settings.navigationBars[name].waitForExistence(timeout: 3)
                        return
                    }
                }
                settings.swipeUp(velocity: .slow)
            }
            throw NSError(domain: "DesignUI", code: 1, userInfo: [
                NSLocalizedDescriptionKey: "Missing Settings row " + name
            ])
        }
        if !toggle.exists && !settings.navigationBars[display].exists {
            if !settings.navigationBars["Accessibility"].exists { try open("Accessibility") }
            try open(display)
        }
        for _ in 0..<4 {
            if toggle.exists && toggle.isHittable { return toggle }
            settings.swipeUp(velocity: .slow)
        }
        throw NSError(domain: "DesignUI", code: 2, userInfo: [
            NSLocalizedDescriptionKey: "Missing Reduce Transparency"
        ])
    }

    private func setReduced(_ value: Bool, in settings: XCUIApplication) throws {
        let control = try transparencySwitch(settings)
        let expected = value ? "1" : "0"
        guard control.value as? String != expected else { return }
        let x: CGFloat = control.frame.width > 100 ? 0.91 : 0.5
        control.coordinate(withNormalizedOffset: CGVector(dx: x, dy: 0.5)).tap()
        let deadline = Date().addingTimeInterval(5)
        repeat {
            if control.value as? String == expected { return }
            Thread.sleep(forTimeInterval: 0.2)
        } while Date() < deadline
        XCTFail("Could not change Reduce Transparency")
    }

    func testToggle() throws {
        openThread()
        composer.tap()
        var draft = "Draft 42"
        composer.typeText(draft)
        capture("transparency-before")
        let prefs = XCUIApplication(bundleIdentifier: "com.apple.Preferences")
        let initial = try transparencySwitch(prefs).value as? String == "1"
        var restored = false
        defer {
            if !restored {
                do { try setReduced(initial, in: prefs) }
                catch { XCTFail("Could not restore Reduce Transparency: \(error)") }
                app.activate()
            }
        }
        continueAfterFailure = true
        for enabled in [!initial, initial] {
            try setReduced(enabled, in: prefs)
            restored = enabled == initial
            XCTAssertNotEqual(app.state, .notRunning)
            app.activate()
            XCTAssertTrue(composer.waitForExistence(timeout: 8))
            XCTAssertTrue(app.keyboards.firstMatch.waitForExistence(timeout: 5))
            sleep(1)
            capture(enabled ? "reduced" : "regular")
            XCTAssertEqual(composer.value as? String, draft)
            let suffix = enabled ? "1" : "2"
            composer.typeText(suffix)
            draft += suffix
            XCTAssertEqual(composer.value as? String, draft)
        }
    }
}
