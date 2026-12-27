import XCTest

// Use a disposable install, --cache fixture and a Metro copy with a 30 s
// lifetime. Each cold start below kills the app process, including QueryClient.
extension DesignUI {
    private var cachedRow: XCUIElement {
        app.buttons["offline-chat-00000000-0000-4000-8000-000000000200"]
    }

    private var cachedText: XCUIElement {
        // Never check the list preview in place of a persisted message.
        message("Красиво! Особенно сочетание цветов.")
    }

    private var expired: XCUIElement {
        app.descendants(matching: .any)["cache-expired"]
    }

    private func bubble(_ id: Int) -> XCUIElement {
        app.descendants(matching: .any)[String(format: "message-00000000-0000-4000-8000-%012d", id)]
    }

    private func hold(_ mode: String) {
        addTeardownBlock { self.fixture("cache/online") }
        fixture("cache/" + mode)
    }

    private func startCold(_ mode: String) {
        openThread()
        XCTAssertTrue(cachedText.waitForExistence(timeout: 5))
        app.terminate()
        hold(mode)
        app.launch()
        XCTAssertTrue(cachedRow.waitForExistence(timeout: 9))
        XCTAssertFalse(settings.exists)
        cachedRow.tap()
        XCTAssertTrue(cachedText.waitForExistence(timeout: 5))
        XCTAssertFalse(composer.exists)
        XCTAssertFalse(app.buttons["Открыть example.png"].exists)
    }

    // Works on the baseline as well. Start with the same warm Metro and
    // authenticated session, and measure only the second app process.
    func testCacheMeasure() {
        openThread()
        app.terminate()
        fixture("cache/measure")
        defer { fixture("cache/report") }
        let start = ProcessInfo.processInfo.systemUptime
        func record(_ item: XCUIElement, _ event: String) {
            while !item.exists && ProcessInfo.processInfo.systemUptime - start < 20 { usleep(100_000) }
            let elapsed = ProcessInfo.processInfo.systemUptime - start
            XCTAssertTrue(item.exists)
            print(event, Int(elapsed * 1000))
        }
        app.launch()
        let entry = app.buttons.matching(NSPredicate(format: "identifier IN %@", [
            "chat-row-00000000-0000-4000-8000-000000000200", "offline-chat-00000000-0000-4000-8000-000000000200"
        ])).firstMatch
        record(entry, "cache-list-ms")
        entry.tap()
        record(cachedText, "cache-thread-ms")
        XCTAssertTrue(composer.waitForExistence(timeout: 12))
        sleep(2)
    }

    func testCacheBackgroundExpiry() {
        openThread()
        app.buttons["Открыть example.png"].tap()
        let photo = app.descendants(matching: .any)["viewer-image"]
        XCTAssertTrue(photo.waitForExistence(timeout: 6))
        XCUIDevice.shared.press(.home)
        XCTAssertTrue(app.wait(for: .runningBackground, timeout: 5) || app.state == .runningBackgroundSuspended)
        hold("offline")
        sleep(31)
        app.activate()
        XCTAssertTrue(expired.waitForExistence(timeout: 8))
        XCTAssertFalse(photo.exists)
        XCTAssertFalse(cachedText.exists)
        capture("cache-after-background")
    }

    func testCacheExpiry() {
        startCold("offline")
        fixture("cache/session-only")
        capture("cache-offline")
        XCTAssertTrue(expired.waitForExistence(timeout: 35))
        XCTAssertFalse(cachedText.exists)
        XCTAssertFalse(cachedRow.exists)
        capture("cache-expired")
        app.terminate()
        app.launch()
        XCTAssertTrue(expired.waitForExistence(timeout: 10))
        XCTAssertFalse(cachedRow.exists)
        XCTAssertTrue(app.buttons["Попробовать снова"].waitForExistence(timeout: 5))
        // Connectivity remains up on loopback. Recovery must retry without a tap.
        fixture("cache/online")
        XCTAssertTrue(row(200).waitForExistence(timeout: 15))
    }

    func testCacheInterruptedWrite() {
        XCTAssertTrue(row(201).waitForExistence(timeout: 15))
        row(201).tap()
        XCTAssertTrue(composer.waitForExistence(timeout: 6))
        XCTAssertTrue(message("До встречи!").waitForExistence(timeout: 6))
        sleep(1)
        fixture("cache/start-write")
        app.terminate()
        hold("hold-refresh")
        app.launch()
        let row = app.buttons["offline-chat-00000000-0000-4000-8000-000000000201"]
        XCTAssertTrue(row.waitForExistence(timeout: 9))
        row.tap()
        XCTAssertTrue(bubble(200007).waitForExistence(timeout: 5))
        XCTAssertFalse(bubble(200008).exists)
        fixture("cache/online")
        XCTAssertTrue(composer.waitForExistence(timeout: 10))
        XCTAssertTrue(bubble(200008).waitForExistence(timeout: 6))
        fixture("cache/rollback")
    }

    func testCacheReadOnly() {
        startCold("hold-refresh")
        fixture("cache/session-only")
        fixture("cache/hold-list")
        sleep(1)
        XCTAssertTrue(cachedText.exists)
        XCTAssertFalse(composer.exists)
        fixture("cache/list-only")
        fixture("cache/online")
        XCTAssertTrue(composer.waitForExistence(timeout: 12))
        XCTAssertTrue(cachedText.waitForExistence(timeout: 5))
        fixture("cache/unchanged")
        capture("cache-online")

        app.terminate()
        fixture("cache/hold-refresh")
        fixture("arrive")
        app.launch()
        XCTAssertTrue(cachedRow.waitForExistence(timeout: 9))
        cachedRow.tap()
        XCTAssertTrue(cachedText.waitForExistence(timeout: 5))
        XCTAssertFalse(bubble(100088).exists)
        fixture("cache/hold-events")
        XCTAssertTrue(app.descendants(matching: .any)["waiting-history"].waitForExistence(timeout: 5))
        XCTAssertTrue(cachedText.waitForExistence(timeout: 5))
        XCTAssertFalse(bubble(100088).exists)
        XCTAssertFalse(composer.exists)
        fixture("cache/pending")
        fixture("cache/online")
        XCTAssertTrue(composer.waitForExistence(timeout: 12))
        XCTAssertTrue(bubble(100088).waitForExistence(timeout: 6))
        fixture("cache/delta")
    }

    // Run last. A confirmed revoke removes the session even when the network
    // disappears before the following launch.
    func testCacheRevoke() {
        startCold("hold-refresh")
        fixture("cache/revoked")
        XCTAssertTrue(app.secureTextFields.firstMatch.waitForExistence(timeout: 12))
        XCTAssertFalse(cachedText.exists)
        app.terminate()
        fixture("cache/offline")
        app.launch()
        XCTAssertTrue(app.secureTextFields.firstMatch.waitForExistence(timeout: 12))
        XCTAssertFalse(cachedRow.exists)
    }
}
