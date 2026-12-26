import UIKit
import XCTest

extension DesignUI {
    private var hideList: XCUIElement { app.buttons["Скрыть список чатов"] }
    private var showList: XCUIElement { app.buttons["Показать список чатов"] }
    private var info: XCUIElement { app.buttons["Сведения о чате"] }
    private var history: XCUIElement { app.descendants(matching: .any)["message-history"] }
    private var send: XCUIElement { app.buttons["Отправить"] }

    private func waitForDraft(_ value: String) {
        expectation(for: NSPredicate(format: "value == %@", value), evaluatedWith: composer)
        waitForExpectations(timeout: 5)
    }

    private func split() {
        XCTAssertTrue(hideList.waitForExistence(timeout: 5))
        XCTAssertTrue(row(200).isHittable)
        XCTAssertTrue(row(200).isSelected)
        XCTAssertLessThan(row(200).frame.maxX, composer.frame.minX)
        XCTAssertGreaterThanOrEqual(composer.frame.width, 200)
        XCTAssertTrue(info.isHittable)
        XCTAssertFalse(app.buttons["К чатам"].exists)
    }

    func testTabletList() {
        XCTAssertTrue(row(200).waitForExistence(timeout: 30))
        XCTAssertTrue(option("Выберите чат").waitForExistence(timeout: 5))
        let search = app.descendants(matching: .any)["sidebar-search"]
        XCTAssertTrue(search.isHittable)
        capture("empty-detail")
        row(200).tap()
        XCTAssertTrue(composer.waitForExistence(timeout: 10))
        split()
        sleep(1)
        capture("sidebar")
        composer.tap()
        composer.typeText("Unsaved")
        row(200).tap()
        XCTAssertEqual(composer.value as? String, "Unsaved")
        search.tap()
        search.typeText("friend7")
        XCTAssertTrue(row(200).waitForNonExistence(timeout: 5))
        XCTAssertTrue(row(206).isHittable)
        XCTAssertEqual(composer.value as? String, "Unsaved")
        capture("filter")
        // A hardware shortcut belongs to the field that currently has focus.
        search.typeKey("\n", modifierFlags: .command)
        XCTAssertEqual(composer.value as? String, "Unsaved")
        app.buttons["Очистить поиск"].tap()
        XCTAssertTrue(row(200).waitForExistence(timeout: 5))
        app.buttons["Архив"].tap()
        XCTAssertTrue(row(229).waitForExistence(timeout: 5))
        XCTAssertEqual(composer.value as? String, "Unsaved")
        app.buttons["К чатам"].tap()
        XCTAssertTrue(row(200).waitForExistence(timeout: 5))
        row(203).tap()
        XCTAssertTrue(row(203).wait(for: \.isSelected, toEqual: true, timeout: 5))
        XCTAssertNotEqual(composer.value as? String, "Unsaved")
        row(200).tap()
        waitForDraft("Unsaved")
        split()
    }

    func testTabletPointer() {
        openThread()
        split()
        composer.click()
        composer.typeText("Do not send")
        let second = row(201)
        second.hover()
        second.rightClick()
        XCTAssertTrue(option("Закрепить").waitForExistence(timeout: 5))
        capture("pointer-menu")
        // The menu and toolbar both have an Info action.
        let items = app.descendants(matching: .any).matching(NSPredicate(format: "label == 'Сведения о чате'"))
        let action = items.allElementsBoundByIndex.first { $0.frame.midX < composer.frame.minX && $0.isHittable }
        XCTAssertNotNil(action)
        action?.tap()
        let close = app.buttons["Закрыть"]
        XCTAssertTrue(close.waitForExistence(timeout: 5))
        XCTAssertTrue(message("Максим Лебедев").exists)
        close.click()
        XCTAssertTrue(close.waitForNonExistence(timeout: 5))
        split()
        XCTAssertTrue(second.label.contains("Непрочитанных: 2"))
        XCTAssertEqual(composer.value as? String, "Do not send")
        row(203).click()
        XCTAssertTrue(row(203).wait(for: \.isSelected, toEqual: true, timeout: 5))
        row(200).click()
        waitForDraft("Do not send")
        split()
    }

    func testTabletKeyboard() {
        openThread()
        composer.tap()
        composer.typeText("First")
        // XCTest maps the line feed to the physical Return key on iPadOS.
        composer.typeKey("\n", modifierFlags: [])
        composer.typeText("Second")
        XCTAssertEqual(composer.value as? String, "First\nSecond")
        XCTAssertTrue(send.isHittable)
        let keyboard = app.keyboards.firstMatch
        if keyboard.exists {
            XCTAssertLessThanOrEqual(send.frame.maxY, keyboard.frame.minY)
        }
        capture("keyboard")
        composer.typeKey("\n", modifierFlags: .command)
        XCTAssertTrue(message("First\nSecond").waitForExistence(timeout: 6))
        XCTAssertFalse(send.isEnabled)
        composer.typeText("Next draft")
        XCTAssertEqual(composer.value as? String, "Next draft")
        split()
    }

    @MainActor
    func testTabletLargeText() throws {
        let device = XCUIDevice.shared
        device.orientation = .landscapeLeft
        defer { device.orientation = .portrait }
        openThread()
        split()
        capture("large-sidebar")
        try app.performAccessibilityAudit()
        composer.tap()
        composer.typeText("First\nSecond")
        XCTAssertTrue(send.isHittable)
        XCTAssertTrue(app.buttons["Прикрепить файл"].isHittable)
        XCTAssertTrue(app.buttons["Стикеры"].isHittable)
        XCTAssertLessThanOrEqual(send.frame.maxY, app.keyboards.firstMatch.frame.minY)
        capture("large-input")
    }

    func testTabletReadGuards() {
        openThread()
        split()
        row(201).press(forDuration: 0.8)
        let pin = option("Закрепить")
        XCTAssertTrue(pin.waitForExistence(timeout: 5))
        fixture("arrive")
        sleep(1)
        fixture("unread")
        app.coordinate(withNormalizedOffset: .init(dx: 0.92, dy: 0.22)).tap()
        XCTAssertTrue(pin.waitForNonExistence(timeout: 5))
        sleep(1)
        fixture("read")
        split()
        app.buttons["Прикрепить файл"].tap()
        let files = app.buttons["Файлы"]
        XCTAssertTrue(files.waitForExistence(timeout: 5))
        fixture("arrive")
        sleep(1)
        fixture("unread")
        app.coordinate(withNormalizedOffset: .init(dx: 0.92, dy: 0.22)).tap()
        XCTAssertTrue(files.waitForNonExistence(timeout: 5))
        sleep(1)
        fixture("read")
        split()
    }

    func testTabletSecurity() {
        let security = app.buttons["security-row"]
        XCTAssertTrue(security.waitForExistence(timeout: 30))
        security.tap()
        XCTAssertTrue(option("Только для чтения").waitForExistence(timeout: 5))
        XCTAssertTrue(security.isSelected)
        XCTAssertFalse(composer.exists)
        hideList.tap()
        XCTAssertTrue(showList.waitForExistence(timeout: 4))
        showList.tap()
        XCTAssertTrue(security.isHittable)
        row(200).tap()
        XCTAssertTrue(composer.waitForExistence(timeout: 5))
        split()
    }

    private func startTabletReading() throws -> (XCUIElement, CGFloat) {
        let start = history.coordinate(withNormalizedOffset: .init(dx: 0.6, dy: 0.15))
        let end = history.coordinate(withNormalizedOffset: .init(dx: 0.6, dy: 0.78))
        start.press(forDuration: 0.05, thenDragTo: end, withVelocity: .slow, thenHoldForDuration: 0.25)
        XCTAssertTrue(app.buttons["К последнему сообщению"].waitForExistence(timeout: 6))
        sleep(1)
        let top = history.frame.minY
        let rows = app.descendants(matching: .any).matching(NSPredicate(format: "identifier BEGINSWITH 'message-000'"))
        let first = try XCTUnwrap(rows.allElementsBoundByIndex.first { $0.frame.maxY > top && $0.frame.minY < top + 60 })
        let fixed = app.descendants(matching: .any).matching(identifier: first.identifier).firstMatch
        return (fixed, fixed.frame.minY - top)
    }

    private func checkAnchor(_ anchor: (XCUIElement, CGFloat)) {
        sleep(1)
        XCTAssertTrue(anchor.0.exists)
        let visible = history.frame
        let window = app.windows.firstMatch.frame
        var cell = anchor.0.frame
        // XCTest on iPadOS 26 returns window coordinates for an element whose
        // top is above the window, while the history stays in screen coordinates.
        if cell.minY < 0 && window.minY > 0 {
            cell = cell.offsetBy(dx: window.minX, dy: window.minY)
        }
        XCTAssertTrue(visible.intersects(cell))
        XCTAssertEqual(cell.minY - visible.minY, anchor.1, accuracy: 2)
        XCTAssertTrue(app.buttons["К последнему сообщению"].exists)
    }

    func testTabletReading() throws {
        openThread()
        split()
        let anchor = try startTabletReading()
        composer.tap()
        composer.typeText("Reading above")
        checkAnchor(anchor)
        hideList.tap()
        XCTAssertTrue(showList.waitForExistence(timeout: 5))
        XCTAssertFalse(row(200).isHittable)
        checkAnchor(anchor)
        capture("detail-only")
        showList.tap()
        split()
        checkAnchor(anchor)
        let device = XCUIDevice.shared
        defer { device.orientation = .portrait }
        device.orientation = .landscapeLeft
        checkAnchor(anchor)
        XCTAssertGreaterThan(app.frame.width, app.frame.height)
        XCTAssertEqual(composer.value as? String, "Reading above")
        split()
        capture("landscape")
        device.orientation = .portrait
        checkAnchor(anchor)
        XCTAssertEqual(composer.value as? String, "Reading above")
        split()
    }

    // On iPad mini the portrait and landscape scenes straddle the split threshold.
    func testTabletArchiveResize() {
        let device = XCUIDevice.shared
        device.orientation = .landscapeLeft
        defer { device.orientation = .portrait }
        let sidebar = app.descendants(matching: .any)["sidebar-search"]
        XCTAssertTrue(sidebar.waitForExistence(timeout: 30))
        app.buttons["Архив"].tap()
        XCTAssertTrue(row(229).waitForExistence(timeout: 5))
        sidebar.tap()
        sidebar.typeText("friend3")
        XCTAssertEqual(sidebar.value as? String, "friend3")

        device.orientation = .portrait
        XCTAssertTrue(sidebar.waitForNonExistence(timeout: 5))
        let search = app.searchFields.firstMatch
        XCTAssertTrue(search.waitForExistence(timeout: 5))
        expectation(for: NSPredicate(format: "value == 'friend3'"), evaluatedWith: search)
        waitForExpectations(timeout: 5)
        XCTAssertTrue(row(229).isHittable)
        search.tap()
        search.typeText("0")
        XCTAssertEqual(search.value as? String, "friend30")

        device.orientation = .landscapeLeft
        XCTAssertTrue(sidebar.waitForExistence(timeout: 5))
        XCTAssertEqual(sidebar.value as? String, "friend30")
        XCTAssertTrue(row(229).isHittable)
        app.buttons["Очистить поиск"].tap()
        XCTAssertTrue(row(229).isHittable)
        app.buttons["К чатам"].tap()
        XCTAssertTrue(row(200).waitForExistence(timeout: 5))
    }

    func testTabletCollapse() throws {
        let device = XCUIDevice.shared
        device.orientation = .portrait
        openThread()
        XCTAssertFalse(hideList.exists)
        let anchor = try startTabletReading()
        composer.tap()
        composer.typeText("Across widths")
        defer { device.orientation = .portrait }
        device.orientation = .landscapeLeft
        checkAnchor(anchor)
        split()
        XCTAssertEqual(composer.value as? String, "Across widths")
        capture("expanded")
        // Continue typing without tapping or refocusing the field after rotation.
        composer.typeText(" again")
        XCTAssertEqual(composer.value as? String, "Across widths again")
        device.orientation = .portrait
        checkAnchor(anchor)
        XCTAssertFalse(hideList.exists)
        XCTAssertEqual(composer.value as? String, "Across widths again")
        capture("collapsed")
        app.navigationBars.buttons.firstMatch.tap()
        XCTAssertTrue(row(200).waitForExistence(timeout: 5))
        row(200).tap()
        XCTAssertTrue(composer.waitForExistence(timeout: 5))
        checkAnchor(anchor)
        XCTAssertEqual(composer.value as? String, "Across widths again")
    }

    // Enable Windowed Apps on the disposable iPad Air before this test.
    // Drag the actual scene handle so the window also moves relative to the display.
    private func maximize() {
        let window = app.windows.firstMatch
        if window.frame.width >= 760 { return }
        window.coordinate(withNormalizedOffset: .zero).withOffset(.init(dx: 38, dy: 31)).tap()
        let zoom = XCUIApplication(bundleIdentifier: "com.apple.springboard").buttons["Zoom-button"]
        XCTAssertTrue(zoom.waitForExistence(timeout: 4))
        zoom.tap()
        sleep(1)
        XCTAssertGreaterThanOrEqual(window.frame.width, 760)
        let bar = XCUIApplication(bundleIdentifier: "com.apple.springboard").statusBars.firstMatch
        if bar.exists {
            XCTAssertGreaterThanOrEqual(settings.frame.minY, bar.frame.maxY)
            if info.exists { XCTAssertGreaterThanOrEqual(info.frame.minY, bar.frame.maxY) }
        }
    }

    private func resizeWindow() {
        // The docked keyboard sits on top of the system resize handle.
        let dismiss = app.buttons["Hide keyboard"]
        if dismiss.exists { dismiss.tap() }
        let window = app.windows.firstMatch
        let corner = window.coordinate(withNormalizedOffset: .init(dx: 1, dy: 1)).withOffset(.init(dx: -6, dy: -6))
        let end = window.coordinate(withNormalizedOffset: .init(dx: 0.72, dy: 0.78))
        corner.press(forDuration: 0.3, thenDragTo: end, withVelocity: .slow, thenHoldForDuration: 0.4)
        sleep(1)
        XCTAssertLessThan(window.frame.width, 760)
        XCTAssertFalse(hideList.exists)
    }

    func testTabletWindowResize() throws {
        XCTAssertTrue(row(200).waitForExistence(timeout: 30))
        maximize()
        openThread()
        split()
        let anchor = try startTabletReading()
        composer.tap()
        composer.typeText("Resized draft")
        resizeWindow()
        checkAnchor(anchor)
        XCTAssertEqual(composer.value as? String, "Resized draft")
        XCTAssertTrue(send.isHittable)
        XCTAssertLessThanOrEqual(send.frame.maxY, app.windows.firstMatch.frame.maxY)
        capture("windowed")
        // The system handle requires dismissing the keyboard. Tap the empty
        // area past the last character and wait for the keyboard to settle.
        composer.coordinate(withNormalizedOffset: .init(dx: 0.94, dy: 0.5)).tap()
        let keyboard = app.keyboards.firstMatch
        XCTAssertTrue(keyboard.waitForExistence(timeout: 5))
        XCTAssertLessThanOrEqual(send.frame.maxY, keyboard.frame.minY)
        composer.typeText(" again")
        XCTAssertEqual(composer.value as? String, "Resized draft again")
        checkAnchor(anchor)
        capture("window-keyboard")
        maximize()
        split()
        checkAnchor(anchor)
        XCTAssertEqual(composer.value as? String, "Resized draft again")
    }

    func testTabletShare() {
        XCTAssertTrue(row(204).waitForExistence(timeout: 30))
        row(204).tap()
        let file = app.buttons["Скачать План.txt"]
        XCTAssertTrue(file.waitForExistence(timeout: 8))
        let source = file.frame
        file.click()
        let popup = app.popovers.firstMatch
        XCTAssertTrue(popup.waitForExistence(timeout: 10))
        XCTAssertTrue(app.otherElements["ActivityListView"].waitForExistence(timeout: 5))
        XCTAssertTrue(popup.frame.intersects(source.insetBy(dx: -44, dy: -44)))
        capture("share")
        app.coordinate(withNormalizedOffset: .init(dx: 0.97, dy: 0.22)).tap()
        XCTAssertTrue(popup.waitForNonExistence(timeout: 5))
        XCTAssertTrue(row(204).isSelected)
        XCTAssertTrue(file.isHittable)
    }

    private func pickCover() {
        let attach = app.buttons["Прикрепить файл"]
        let photos = app.buttons["Фото и видео"]
        attach.tap()
        XCTAssertTrue(photos.waitForExistence(timeout: 5))
        XCTAssertTrue(app.buttons["Файлы"].isHittable)
        XCTAssertLessThan(abs(photos.frame.midX - attach.frame.midX), 170)
        capture("attachment-menu")
        photos.tap()
        let image = app.images.matching(NSPredicate(format: "label BEGINSWITH 'Photo,'")).firstMatch
        XCTAssertTrue(image.waitForExistence(timeout: 7))
        app.coordinate(withNormalizedOffset: .zero).withOffset(.init(dx: image.frame.midX, dy: image.frame.midY)).tap()
        XCTAssertTrue(option("Проверяем файл").waitForExistence(timeout: 10))
        composer.tap()
        composer.typeText("Cover 42")
        XCTAssertFalse(send.isEnabled)
        row(200).tap()
    }

    private func finishUpload() {
        XCTAssertTrue(option("Проверяем файл").isHittable)
        XCTAssertEqual(composer.value as? String, "Cover 42")
        capture("checking")
        // The fixture rejects a second PUT, including a retry after a remount.
        fixture("finish")
        XCTAssertTrue(message("Файл готов").waitForExistence(timeout: 6))
    }

    private func verifyAttachment() {
        split()
        XCTAssertTrue(send.isEnabled)
        XCTAssertTrue(send.isHittable)
        XCTAssertEqual(composer.value as? String, "Cover 42")
        capture("attachment")
        app.buttons["Убрать вложение"].tap()
        XCTAssertEqual(composer.value as? String, "Cover 42")
    }

    func testTabletUpload() {
        let device = XCUIDevice.shared
        device.orientation = .landscapeLeft
        defer { device.orientation = .portrait }
        openThread()
        split()
        pickCover()
        device.orientation = .portrait
        sleep(1)
        finishUpload()
        device.orientation = .landscapeLeft
        sleep(1)
        verifyAttachment()
    }

    func testTabletWindowUpload() throws {
        XCTAssertTrue(row(200).waitForExistence(timeout: 30))
        maximize()
        openThread()
        split()
        let anchor = try startTabletReading()
        pickCover()
        row(201).rightClick()
        let pin = option("Закрепить")
        XCTAssertTrue(pin.waitForExistence(timeout: 5))
        app.coordinate(withNormalizedOffset: .init(dx: 0.96, dy: 0.22)).tap()
        XCTAssertTrue(pin.waitForNonExistence(timeout: 5))
        checkAnchor(anchor)
        resizeWindow()
        checkAnchor(anchor)
        finishUpload()
        maximize()
        checkAnchor(anchor)
        verifyAttachment()
    }
}
