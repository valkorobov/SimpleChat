import XCTest

// Use a fresh --media fixture for each run. These checks exercise the app's
// actual accessibility tree, lifecycle and notification response handler.
extension DesignUI {
    private func checkTarget(_ control: XCUIElement, _ name: String) {
        XCTAssertTrue(control.waitForExistence(timeout: 6), name)
        XCTAssertTrue(control.isHittable, name)
        let frame = control.frame
        print("target", name, frame.width, frame.height)
        XCTAssertGreaterThanOrEqual(frame.width, 44, name)
        XCTAssertGreaterThanOrEqual(frame.height, 44, name)
    }

    // UIKit's reported icon frame can be smaller than its interactive area.
    // Probe the corners of a 44 pt square using taps in screen coordinates.
    private func checkBarButton(_ control: XCUIElement) {
        XCTAssertTrue(control.waitForExistence(timeout: 6))
        XCTAssertTrue(control.isHittable)
        let close = app.buttons["Закрыть"]
        for x in [-21.5, 21.5] {
            for y in [-21.5, 21.5] {
                let center = control.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.5))
                center.withOffset(CGVector(dx: x, dy: y)).tap()
                XCTAssertTrue(close.waitForExistence(timeout: 4), "\(control.label) at \(x), \(y)")
                close.tap()
                XCTAssertTrue(close.waitForNonExistence(timeout: 4))
            }
        }
    }

    func testReleaseTargets() {
        XCTAssertTrue(row(200).waitForExistence(timeout: 30))
        checkTarget(settings, "settings")
        checkBarButton(app.buttons["Новый чат"])
        checkTarget(row(200), "conversation")
        row(200).tap()
        XCTAssertTrue(composer.waitForExistence(timeout: 10))
        checkBarButton(app.buttons["Сведения о чате"])
        checkTarget(app.buttons["Прикрепить файл"], "attach")
        checkTarget(app.buttons["Стикеры"], "stickers")
        checkTarget(composer, "input")
        XCTAssertEqual(composer.label, "Сообщение")
        composer.tap()
        XCTAssertTrue(app.keyboards.firstMatch.waitForExistence(timeout: 5))
        composer.typeText("Test")
        XCTAssertEqual(composer.label, "Сообщение")
        checkTarget(app.buttons["Отправить"], "send")
        XCTAssertLessThanOrEqual(app.buttons["Отправить"].frame.maxY, app.keyboards.firstMatch.frame.minY)
    }

    func testForegroundDelivery() {
        openThread()
        composer.tap()
        composer.typeText("Draft 42")
        let incoming = app.descendants(matching: .any).matching(NSPredicate(
            format: "label CONTAINS 'Ещё одно сообщение'"
        ))
        XCTAssertEqual(incoming.count, 0)
        XCUIDevice.shared.press(.home)
        XCTAssertTrue(app.wait(for: .runningBackground, timeout: 5) || app.state == .runningBackgroundSuspended)
        fixture("arrive")
        sleep(2)
        fixture("unread")
        app.activate()
        XCTAssertTrue(incoming.firstMatch.waitForExistence(timeout: 10))
        sleep(2)
        XCTAssertEqual(incoming.count, 1)
        XCTAssertTrue(incoming.firstMatch.isHittable)
        XCTAssertEqual(composer.value as? String, "Draft 42")
        fixture("read")
    }

    // Permission is requested once by the disposable Metro copy, never by
    // the shipping client on a simulator. Install Release over it afterwards.
    func testAllowSimulatorAlerts() {
        let system = XCUIApplication(bundleIdentifier: "com.apple.springboard")
        let allow = system.alerts.buttons["Allow"]
        XCTAssertTrue(allow.waitForExistence(timeout: 25))
        allow.tap()
        XCTAssertTrue(settings.waitForExistence(timeout: 10))
    }

    private func openNotification(_ kind: String) {
        XCUIDevice.shared.press(.home)
        XCTAssertTrue(app.wait(for: .runningBackground, timeout: 5) || app.state == .runningBackgroundSuspended)
        print("push-ready", kind)
        let system = XCUIApplication(bundleIdentifier: "com.apple.springboard")
        let banner = system.descendants(matching: .any).matching(NSPredicate(
            format: "label CONTAINS 'Новое сообщение'"
        )).firstMatch
        XCTAssertTrue(banner.waitForExistence(timeout: 15))
        banner.tap()
        XCTAssertTrue(app.wait(for: .runningForeground, timeout: 6))
    }

    func testNotificationRoute() {
        XCTAssertTrue(row(201).waitForExistence(timeout: 30))
        settings.tap()
        let profile = app.buttons["Профиль"]
        XCTAssertTrue(profile.waitForExistence(timeout: 5))
        profile.tap()
        XCTAssertTrue(app.buttons["Закрыть"].waitForExistence(timeout: 5))
        openNotification("current")
        let title = app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Максим Лебедев,'")).firstMatch
        XCTAssertTrue(composer.waitForExistence(timeout: 10))
        XCTAssertTrue(title.exists)
        XCTAssertFalse(app.buttons["Закрыть"].exists)
        composer.tap()
        composer.typeText("Stay here")
        openNotification("stale")
        sleep(2)
        XCTAssertTrue(title.exists)
        XCTAssertEqual(composer.value as? String, "Stay here")
    }
}
