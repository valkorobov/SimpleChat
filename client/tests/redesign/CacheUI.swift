import UIKit
import XCTest

// Use a disposable install, --cache fixture and a Metro copy with a 30 s
// lifetime. Each cold start below kills the app process, including QueryClient.
extension DesignUI {
    private func localRow(_ number: Int) -> XCUIElement {
        app.buttons[String(format: "offline-chat-00000000-0000-4000-8000-%012d", number)]
    }

    private var cachedRow: XCUIElement { localRow(200) }

    private var cachedText: XCUIElement {
        // Never check the list preview in place of a persisted message.
        message("Красиво! Особенно сочетание цветов.")
    }

    private var expired: XCUIElement {
        app.descendants(matching: .any)["cache-expired"]
    }

    private var connection: XCUIElement { app.buttons["offline-retry"] }
    private var readOnly: XCUIElement { app.staticTexts["offline-composer"] }
    private var viewport: XCUIElement { app.descendants(matching: .any)["message-history"] }

    private func bubble(_ id: Int) -> XCUIElement {
        app.descendants(matching: .any)[String(format: "message-00000000-0000-4000-8000-%012d", id)]
    }

    private func hold(_ mode: String) {
        addTeardownBlock { self.fixture("cache/online") }
        fixture("cache/" + mode)
    }

    private func restartCached(_ mode: String) {
        app.terminate()
        hold(mode)
        app.launch()
        XCTAssertTrue(cachedRow.waitForExistence(timeout: 9))
        XCTAssertTrue(connection.waitForExistence(timeout: 5))
        XCTAssertTrue(settings.isHittable)
        XCTAssertFalse(row(200).exists)
    }

    private func startCold(_ mode: String) {
        openThread()
        XCTAssertTrue(cachedText.waitForExistence(timeout: 5))
        restartCached(mode)
        cachedRow.tap()
        XCTAssertTrue(cachedText.waitForExistence(timeout: 5))
        XCTAssertFalse(composer.exists)
        XCTAssertTrue(readOnly.waitForExistence(timeout: 5))
        XCTAssertTrue(app.buttons["Сведения о чате"].isHittable)
        XCTAssertFalse(app.buttons["Отправить"].exists)
    }

    private func checkOfflineAction(_ label: String) {
        app.buttons[label].tap()
        let alert = app.alerts["Нет соединения"]
        XCTAssertTrue(alert.waitForExistence(timeout: 5))
        alert.buttons["Закрыть"].tap()
        XCTAssertFalse(composer.exists)
    }

    private var tablet: Bool { UIDevice.current.userInterfaceIdiom == .pad }

    @discardableResult
    private func checkOfflineHeader() -> CGRect {
        let frame = checkChatsHeader()
        guard !tablet else { return frame }
        let bar = app.navigationBars.firstMatch
        let title = bar.staticTexts["Чаты"].firstMatch.frame
        let create = bar.buttons["Новый чат"].frame
        XCTAssertTrue(connection.isHittable)
        let status = connection.frame
        print("offline-retry", status)
        XCTAssertEqual(status.midX, frame.midX, accuracy: 1)
        XCTAssertEqual(status.midY, create.midY, accuracy: 1)
        XCTAssertLessThanOrEqual(title.maxX, status.minX)
        XCTAssertLessThanOrEqual(status.maxX, create.minX)
        return frame
    }

    func testCacheNavigation() {
        openThread()
        let live = viewport.frame
        let last = bubble(100087).frame
        restartCached("offline")
        checkOfflineHeader()
        capture("offline-list")
        checkOfflineAction("Новый чат")
        cachedRow.tap()
        XCTAssertTrue(cachedText.waitForExistence(timeout: 5))
        XCTAssertTrue(readOnly.waitForExistence(timeout: 5))
        XCTAssertEqual(readOnly.label, "Только чтение")
        XCTAssertFalse(composer.exists)
        sleep(1)
        capture("offline-thread")
        let saved = viewport.frame
        XCTAssertEqual(saved.minY, live.minY, accuracy: 1)
        XCTAssertEqual(saved.maxY, live.maxY, accuracy: 1)
        XCTAssertEqual(bubble(100087).frame.midY, last.midY, accuracy: 1)
        XCTAssertEqual(readOnly.frame.minY, saved.maxY, accuracy: 1)
        checkOfflineAction("Сведения о чате")
        if tablet {
            XCTAssertTrue(cachedRow.isSelected)
            XCTAssertLessThan(cachedRow.frame.maxX, saved.minX)
            XCTAssertTrue(app.buttons["Скрыть список чатов"].isHittable)
        } else {
            app.navigationBars.buttons.firstMatch.tap()
            XCTAssertTrue(cachedRow.waitForExistence(timeout: 5))
            XCTAssertFalse(readOnly.exists)
            XCTAssertTrue(chatsTab.isSelected)
        }
        fixture("cache/session-only")
        fixture("cache/hold-refresh")
        connection.tap()
        fixture("cache/session-only")
        fixture("cache/online")
        XCTAssertTrue(row(200).waitForExistence(timeout: 12))
        XCTAssertFalse(connection.exists)
        if tablet {
            XCTAssertTrue(composer.waitForExistence(timeout: 5))
            XCTAssertTrue(row(200).isSelected)
        } else {
            XCTAssertFalse(composer.exists)
            XCTAssertTrue(chatsTab.isSelected)
        }
    }

    private func warmList() {
        XCTAssertTrue(row(200).waitForExistence(timeout: 15))
        sleep(2) // The first list render does not wait for the SQLite commit.
    }

    func testCacheArchive() {
        warmList()
        let header = checkChatsHeader()
        capture("online-list")
        restartCached("hold-refresh")
        XCTAssertEqual(checkOfflineHeader(), header)
        XCTAssertTrue(app.buttons["Архив"].isHittable)
        app.buttons["Архив"].tap()
        XCTAssertTrue(localRow(229).waitForExistence(timeout: 5))
        XCTAssertFalse(cachedRow.exists)
        capture("offline-archive")
        app.buttons["К чатам"].tap()
        XCTAssertTrue(cachedRow.waitForExistence(timeout: 5))
        XCTAssertEqual(checkOfflineHeader(), header)
        fixture("cache/session-only")
    }

    func testCacheTabs() {
        warmList()
        restartCached("hold-refresh")
        if !tablet { XCTAssertTrue(chatsTab.isSelected) }
        let search = tablet ? app.descendants(matching: .any)["sidebar-search"] : openSearch()
        if tablet { search.tap() }
        search.typeText("friend2")
        XCTAssertTrue(cachedRow.waitForNonExistence(timeout: 5))
        XCTAssertTrue(localRow(201).isHittable)
        XCTAssertFalse(app.buttons["Найти собеседника"].exists)
        capture("offline-search")
        if tablet { app.buttons["Очистить поиск"].tap() }
        else { returnToChats() }
        XCTAssertTrue(cachedRow.waitForExistence(timeout: 5))

        settings.tap()
        let devices = app.buttons["Устройства"]
        XCTAssertTrue(devices.waitForExistence(timeout: 5))
        XCTAssertFalse(devices.isEnabled)
        XCTAssertTrue(app.buttons["Данные и память"].isEnabled)
        XCTAssertTrue(app.buttons["Оформление"].isEnabled)
        XCTAssertFalse(app.buttons["Выйти"].exists)
        capture("offline-settings")
        if tablet { app.buttons["Закрыть"].tap() }
        else { chatsTab.tap() }
        XCTAssertTrue(cachedRow.waitForExistence(timeout: 5))
        fixture("cache/session-only")
    }

    func testCacheSettingsReconnect() {
        warmList()
        restartCached("hold-refresh")
        settings.tap()
        let devices = app.buttons["Устройства"]
        XCTAssertTrue(devices.waitForExistence(timeout: 5))
        XCTAssertFalse(devices.isEnabled)
        fixture("cache/session-only")
        fixture("cache/hold-list")
        sleep(1)
        if tablet { XCTAssertTrue(app.buttons["Закрыть"].isHittable) }
        else { XCTAssertTrue(settings.isSelected) }
        XCTAssertFalse(devices.isEnabled)
        fixture("cache/list-only")
        fixture("cache/online")
        XCTAssertTrue(devices.wait(for: \.isEnabled, toEqual: true, timeout: 8))
        if tablet { XCTAssertTrue(app.buttons["Закрыть"].isHittable) }
        else { XCTAssertTrue(settings.isSelected) }
        XCTAssertFalse(connection.exists)
        capture("settings-reconnected")
        if tablet { app.buttons["Закрыть"].tap() }
        else { chatsTab.tap() }
        XCTAssertTrue(row(200).waitForExistence(timeout: 5))
    }

    func testCacheSearchReconnect() {
        warmList()
        restartCached("hold-refresh")
        let search = openSearch()
        search.typeText("friend2")
        XCTAssertTrue(cachedRow.waitForNonExistence(timeout: 5))
        XCTAssertTrue(localRow(201).isHittable)
        fixture("cache/session-only")
        fixture("cache/hold-list")
        sleep(1)
        XCTAssertEqual(search.value as? String, "friend2")
        fixture("cache/list-only")
        fixture("cache/online")
        XCTAssertTrue(row(201).waitForExistence(timeout: 8))
        capture("search-reconnected")
        XCTAssertEqual(search.value as? String, "friend2")
        XCTAssertFalse(row(200).exists)
    }

    func testCacheOfflineClear() {
        startCold("offline")
        if !tablet { app.navigationBars.buttons.firstMatch.tap() }
        XCTAssertTrue(settings.wait(for: \.isHittable, toEqual: true, timeout: 5))
        settings.tap()
        app.buttons["Данные и память"].tap()
        let clear = app.buttons["Очистить кэш"]
        XCTAssertTrue(clear.waitForExistence(timeout: 5))
        if !clear.isHittable { app.swipeUp() }
        clear.tap()
        app.alerts.buttons["Очистить"].tap()
        XCTAssertTrue(app.buttons["Попробовать снова"].waitForExistence(timeout: 8))
        XCTAssertFalse(cachedRow.exists)
        XCTAssertFalse(cachedText.exists)
        XCTAssertFalse(readOnly.exists)
        fixture("cache/session-only")
        app.terminate()
        fixture("cache/hold-refresh")
        app.launch()
        XCTAssertFalse(cachedRow.waitForExistence(timeout: 3))
        fixture("cache/session-only")
        fixture("cache/online")
        XCTAssertTrue(row(200).waitForExistence(timeout: 10))
        row(200).tap()
        XCTAssertTrue(composer.waitForExistence(timeout: 5))
        XCTAssertTrue(cachedText.waitForExistence(timeout: 5))
        fixture("cache/refetched")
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

    func testCacheDrafts() {
        let text = "Local draft 42"
        let cancel = app.buttons["Отменить ответ"]
        XCTAssertTrue(row(203).waitForExistence(timeout: 15))
        row(203).tap()
        XCTAssertTrue(bubble(400006).waitForExistence(timeout: 6))
        bubble(400006).press(forDuration: 0.8)
        option("Ответить").tap()
        XCTAssertTrue(cancel.waitForExistence(timeout: 5))
        XCTAssertTrue(app.keyboards.firstMatch.waitForExistence(timeout: 5))
        composer.typeText(text)
        XCTAssertEqual(composer.value as? String, text)
        sleep(1)

        restartCached("hold-refresh")
        localRow(203).tap()
        XCTAssertTrue(bubble(400006).waitForExistence(timeout: 5))
        XCTAssertFalse(composer.exists)
        XCTAssertFalse(message(text).exists)
        fixture("cache/session-only")
        fixture("cache/hold-list")
        sleep(1)
        XCTAssertFalse(composer.exists)
        XCTAssertFalse(cancel.exists)
        fixture("cache/list-only")
        fixture("cache/online")
        XCTAssertTrue(cancel.waitForExistence(timeout: 8))
        XCTAssertEqual(composer.value as? String, text)

        // The text and reply belong to the outbox from this point on.
        // Terminate while the server is withholding the acknowledgement.
        fixture("cache/hold-send")
        app.buttons["Отправить"].tap()
        sleep(1)
        fixture("cache/sent-once")
        app.terminate()
        fixture("cache/online")
        app.launch()
        XCTAssertTrue(row(203).waitForExistence(timeout: 10))
        row(203).tap()
        XCTAssertTrue(bubble(400008).waitForExistence(timeout: 6))
        XCTAssertTrue(composer.waitForExistence(timeout: 6))
        XCTAssertNotEqual(composer.value as? String, text)
        XCTAssertFalse(cancel.exists)
        fixture("cache/sent-once")
    }

    func testCacheMedia() {
        let file = "00000000-0000-4000-8000-000000100085"
        let preview = app.descendants(matching: .any)["offline-preview-" + file]
        let full = app.buttons["offline-photo-" + file]
        let viewer = app.descendants(matching: .any)["viewer-image"]
        startCold("hold-refresh")
        // A previous run may already have viewed this photo.
        XCTAssertTrue(preview.waitForExistence(timeout: 5) || full.exists)
        fixture("cache/session-only")
        fixture("cache/online")
        XCTAssertTrue(composer.waitForExistence(timeout: 8))
        fixture("cache/reused-preview")
        app.buttons["Открыть example.png"].tap()
        XCTAssertTrue(viewer.waitForExistence(timeout: 6))
        sleep(1)

        restartCached("offline")
        cachedRow.tap()
        XCTAssertTrue(full.waitForExistence(timeout: 5))
        full.tap()
        XCTAssertTrue(viewer.waitForExistence(timeout: 5))
        XCTAssertFalse(composer.exists)
        fixture("cache/session-only")
        capture("cache-photo")
    }

    func testCachePosition() throws {
        openThread()
        let anchor = try scrollForAnchor()
        restartCached("hold-refresh")
        fixture("cache/online")
        XCTAssertTrue(row(200).waitForExistence(timeout: 10))
        row(200).tap()
        XCTAssertTrue(composer.waitForExistence(timeout: 6))
        checkAnchor(anchor)
        fixture("cache/unchanged")
        app.buttons["К последнему сообщению"].tap()
        sleep(1)
    }

    func testCacheStorage() throws {
        openThread()
        composer.tap()
        // A prior clear deliberately retains the previous draft.
        let previous = composer.value as? String
        composer.typeText("Keep draft 17")
        let text = try XCTUnwrap(composer.value as? String)
        XCTAssertNotEqual(text, previous)
        XCTAssertTrue(text.contains("Keep draft 17"))
        sleep(1)
        app.terminate()
        app.launch()
        XCTAssertTrue(settings.waitForExistence(timeout: 10))
        XCTAssertTrue(row(200).waitForExistence(timeout: 10))
        settings.tap()
        let data = app.buttons["Данные и память"]
        XCTAssertTrue(data.waitForExistence(timeout: 6))
        data.tap()
        let clear = app.buttons["Очистить кэш"]
        XCTAssertTrue(clear.waitForExistence(timeout: 6))
        for label in ["Чаты и сообщения", "Превью", "Аватары"] {
            XCTAssertTrue(message(label + ", ").label.contains("КиБ"), label)
        }
        let limit = app.buttons["Лимит медиа"]
        limit.tap()
        option("512 МиБ").tap()
        XCTAssertEqual(limit.value as? String, "512 МиБ")
        let days = app.buttons["Срок хранения"]
        days.tap()
        option("7 дней").tap()
        XCTAssertEqual(days.value as? String, "7 дней")
        capture("cache-storage")
        hold("offline") // No periodic poll can replenish the list during clear.
        if !clear.isHittable { app.swipeUp() }
        clear.tap()
        app.alerts.buttons["Очистить"].tap()
        XCTAssertTrue(app.descendants(matching: .any)["cache-cleared"].waitForExistence(timeout: 6))
        app.terminate()
        fixture("cache/hold-refresh")
        app.launch()
        XCTAssertFalse(cachedRow.waitForExistence(timeout: 3))
        XCTAssertFalse(message(text).exists)
        fixture("cache/session-only")
        fixture("cache/online")
        XCTAssertTrue(row(200).waitForExistence(timeout: 10))
        row(200).tap()
        XCTAssertTrue(composer.waitForExistence(timeout: 6))
        expectation(for: NSPredicate(format: "value == %@", text), evaluatedWith: composer)
        waitForExpectations(timeout: 5)
        XCTAssertTrue(cachedText.waitForExistence(timeout: 5))
        fixture("cache/refetched")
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
        let row = localRow(201)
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
        if !tablet {
            app.navigationBars.buttons.firstMatch.tap()
            XCTAssertTrue(row(200).waitForExistence(timeout: 5))
            XCTAssertTrue(chatsTab.isSelected)
            XCTAssertTrue(settings.isHittable)
            XCTAssertTrue(app.buttons["tab-search"].isHittable)
        }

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
