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
        print("send-hittable", send.isHittable, "gap", app.keyboards.firstMatch.frame.minY - send.frame.maxY)
    }
}
