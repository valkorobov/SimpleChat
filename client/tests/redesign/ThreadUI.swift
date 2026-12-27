import UIKit
import XCTest

extension DesignUI {
    private var keyboard: XCUIElement { app.keyboards.firstMatch }
    private var send: XCUIElement { app.buttons["Отправить"] }

    func fixture(_ action: String) {
        var request = URLRequest(url: URL(string: "https://localhost:18443/fixture/" + action)!)
        request.httpMethod = "POST"
        let done = expectation(description: action)
        URLSession.shared.dataTask(with: request) { _, response, _ in
            XCTAssertEqual((response as? HTTPURLResponse)?.statusCode, 204, action)
            done.fulfill()
        }.resume()
        waitForExpectations(timeout: 5)
    }

    private func cancelBack(hold: TimeInterval = 0.4) {
        let start = app.coordinate(withNormalizedOffset: .init(dx: 0.001, dy: 0.33))
        let end = app.coordinate(withNormalizedOffset: .init(dx: 0.17, dy: 0.33))
        start.press(forDuration: 0.05, thenDragTo: end, withVelocity: .slow, thenHoldForDuration: hold)
        XCTAssertTrue(composer.waitForExistence(timeout: 5))
    }

    func message(_ text: String) -> XCUIElement {
        app.descendants(matching: .any).matching(NSPredicate(format: "label CONTAINS %@", text)).firstMatch
    }

    // Both reply scenarios run against a fresh --replies fixture.
    private func quoteButton(_ text: String) -> XCUIElement {
        app.buttons.matching(NSPredicate(
            format: "label BEGINSWITH 'Перейти к сообщению, ' AND label CONTAINS %@", text
        )).firstMatch
    }

    func testMessageReply() {
        openThread()
        let cancel = app.buttons["Отменить ответ"]
        let mine = message("Красиво! Особенно сочетание цветов.")
        mine.press(forDuration: 0.8)
        let reply = option("Ответить")
        XCTAssertTrue(reply.waitForExistence(timeout: 5))
        reply.tap()
        XCTAssertTrue(cancel.waitForExistence(timeout: 5))
        XCTAssertTrue(keyboard.waitForExistence(timeout: 5))
        // No tap on the field. Closing the menu should focus the composer.
        let draft = "Friday 42"
        let tablet = UIDevice.current.userInterfaceIdiom == .pad
        if tablet {
            // Exercise the hardware keyboard before switching the reply target.
            composer.typeText("Friday 4")
            composer.typeKey("2", modifierFlags: [])
        } else {
            composer.typeText(draft)
        }
        XCTAssertEqual(composer.value as? String, draft)
        cancel.tap()
        XCTAssertTrue(cancel.waitForNonExistence(timeout: 5))
        XCTAssertEqual(composer.value as? String, draft)

        let question = "Тогда оставляем этот вариант?"
        let target = app.descendants(matching: .any).matching(NSPredicate(
            format: "label BEGINSWITH %@", "Анна Соколова, " + question
        )).firstMatch
        func swipeLeft(_ points: CGFloat) {
            XCTAssertTrue(target.wait(for: \.isHittable, toEqual: true, timeout: 5))
            let start = target.coordinate(withNormalizedOffset: .init(dx: 0.8, dy: 0.5))
            start.press(forDuration: 0.05, thenDragTo: start.withOffset(.init(dx: -points, dy: 0)),
                        withVelocity: .slow, thenHoldForDuration: 0.1)
        }
        swipeLeft(24)
        XCTAssertFalse(cancel.waitForExistence(timeout: 0.5))
        swipeLeft(110)
        XCTAssertTrue(cancel.waitForExistence(timeout: 5))
        XCTAssertTrue(keyboard.waitForExistence(timeout: 5))
        XCTAssertEqual(composer.value as? String, draft)
        XCTAssertLessThanOrEqual(send.frame.maxY, keyboard.frame.minY)
        capture("reply-composer")
        if tablet {
            composer.typeKey("\n", modifierFlags: .command)
        } else {
            send.tap()
        }
        XCTAssertTrue(cancel.waitForNonExistence(timeout: 5))
        let quote = quoteButton(question)
        XCTAssertTrue(quote.wait(for: \.isHittable, toEqual: true, timeout: 6))
        XCTAssertTrue(quote.label.contains("Анна Соколова"))
        XCTAssertTrue(message(draft).waitForExistence(timeout: 5))
        fixture("reply-sent")
        capture("reply-sent")
        quote.tap()
        let back = app.buttons["Вернуться к ответу"]
        XCTAssertTrue(back.waitForExistence(timeout: 5))
        XCTAssertTrue(target.wait(for: \.isHittable, toEqual: true, timeout: 5))
        back.tap()
        XCTAssertTrue(back.waitForNonExistence(timeout: 5))
        XCTAssertTrue(quote.wait(for: \.isHittable, toEqual: true, timeout: 5))
    }

    func testReplyContext() {
        let group = row(202)
        XCTAssertTrue(group.waitForExistence(timeout: 30))
        group.tap()
        let quote = quoteButton("Тропа через лес")
        XCTAssertTrue(quote.wait(for: \.isHittable, toEqual: true, timeout: 8))
        XCTAssertTrue(quote.label.contains("Полина Морозова"))
        let y = quote.frame.minY
        quote.tap()
        let context = app.descendants(matching: .any).matching(identifier: "reply-context").firstMatch
        XCTAssertTrue(context.waitForExistence(timeout: 6))
        let back = app.buttons["Вернуться к ответу"]
        XCTAssertTrue(back.waitForExistence(timeout: 5))
        let photo = app.buttons["Открыть Маршрут.png"]
        XCTAssertTrue(photo.wait(for: \.isHittable, toEqual: true, timeout: 5))
        XCTAssertTrue((photo.value as? String)?.contains("Тропа через лес") == true)
        fixture("reply-context")
        capture("reply-context")
        photo.tap()
        let image = app.descendants(matching: .any).matching(identifier: "viewer-image").firstMatch
        XCTAssertTrue(image.waitForExistence(timeout: 5))
        app.buttons["Закрыть"].tap()
        XCTAssertTrue(back.wait(for: \.isHittable, toEqual: true, timeout: 5))
        back.tap()
        XCTAssertTrue(context.waitForNonExistence(timeout: 5))
        XCTAssertTrue(quote.wait(for: \.isHittable, toEqual: true, timeout: 5))
        XCTAssertEqual(quote.frame.minY, y, accuracy: 2)

        // A message outside the normal feed can itself be the target of a new reply.
        quote.tap()
        XCTAssertTrue(photo.wait(for: \.isHittable, toEqual: true, timeout: 5))
        photo.press(forDuration: 0.8)
        let reply = option("Ответить")
        XCTAssertTrue(reply.waitForExistence(timeout: 5))
        reply.tap()
        XCTAssertTrue(app.buttons["Отменить ответ"].waitForExistence(timeout: 5))
        XCTAssertTrue(keyboard.waitForExistence(timeout: 5))
        composer.typeText("Great trail")
        send.tap()
        XCTAssertTrue(context.waitForNonExistence(timeout: 5))
        XCTAssertTrue(message("Great trail").wait(for: \.isHittable, toEqual: true, timeout: 6))
        fixture("reply-photo-sent")
    }

    func testInputHeight() {
        openThread()
        composer.tap()
        XCTAssertTrue(keyboard.waitForExistence(timeout: 5))
        composer.typeText("First")
        sleep(1)
        let line = composer.frame
        let sixLines = "First\n2\n3\n4\n5\n6"
        composer.typeText(String(sixLines.dropFirst(5)))
        sleep(1)
        let six = composer.frame
        capture("six-lines")
        composer.typeText("\n7\n8")
        sleep(1)
        capture("overflow")
        print("input frames", line, six, composer.frame, "keyboard", keyboard.frame)
        XCTAssertEqual(composer.value as? String, sixLines + "\n7\n8")
        XCTAssertGreaterThan(six.height, line.height + 80)
        XCTAssertEqual(composer.frame.height, six.height, accuracy: 2)
        XCTAssertLessThanOrEqual(send.frame.maxY, keyboard.frame.minY)
        XCTAssertLessThanOrEqual(composer.frame.maxY, keyboard.frame.minY)
        XCTAssertTrue(send.isHittable)
        // A batch of backspaces used to leave a spare line intermittently on iOS 27.
        let erase = String(repeating: XCUIKeyboardKey.delete.rawValue, count: 14)
        for iteration in 0..<3 {
            if iteration > 0 {
                composer.typeText(String(sixLines.dropFirst(5)) + "\n7\n8")
                XCTAssertEqual(composer.frame.height, six.height, accuracy: 2)
            }
            composer.typeText(erase)
            sleep(1)
            XCTAssertEqual(composer.value as? String, "First")
            XCTAssertEqual(composer.frame.height, line.height, accuracy: 2)
            XCTAssertTrue(keyboard.exists)
        }
        composer.typeText("\n")
        XCTAssertGreaterThan(composer.frame.height, line.height + 16)
    }

    func testLandscapeInput() {
        openThread()
        composer.tap()
        let draft = "First\n2\n3\n4\n5\n6"
        composer.typeText(draft)
        let device = XCUIDevice.shared
        defer { device.orientation = .portrait }
        device.orientation = .landscapeLeft
        sleep(2)
        XCTAssertGreaterThan(app.frame.width, app.frame.height)
        func checkEditor(_ name: String) {
            capture(name)
            let field = composer.frame
            let button = send.frame
            print(name, "field", field, "send", button)
            XCTAssertTrue(keyboard.exists)
            XCTAssertEqual(composer.value as? String, draft)
            XCTAssertGreaterThanOrEqual(field.minY, app.navigationBars.firstMatch.frame.maxY)
            // The prediction strip can obscure part of a hittable button
            // without being included in the keyboard frame reported by XCTest.
            XCTAssertGreaterThanOrEqual(field.height, 44)
            XCTAssertTrue(send.isHittable)
            XCTAssertLessThanOrEqual(button.maxY, field.maxY + 1)
            XCTAssertLessThanOrEqual(field.maxY, keyboard.frame.minY)
        }
        checkEditor("landscape")
        app.buttons["Стикеры"].tap()
        let stickers = option("Нет доступных стикеров.")
        XCTAssertTrue(stickers.waitForExistence(timeout: 5))
        XCTAssertTrue(stickers.isHittable)
        checkEditor("landscape-stickers")
        composer.typeText("X")
        XCTAssertEqual(composer.value as? String, draft + "X")
        composer.typeText(XCUIKeyboardKey.delete.rawValue)
        device.orientation = .portrait
        sleep(1)
        XCTAssertEqual(composer.value as? String, draft)
        XCTAssertTrue(send.isHittable)
    }

    @MainActor
    func testThreadAccessibility() throws {
        openThread()
        let photo = app.buttons["Открыть example.png"]
        XCTAssertTrue((photo.value as? String)?.contains("Анна Соколова") == true)
        try app.performAccessibilityAudit()
    }

    func testPresence() throws {
        let chat = row(201)
        XCTAssertTrue(chat.waitForExistence(timeout: 30))
        func checkTitle(_ status: String) {
            XCTAssertTrue(app.buttons["Максим Лебедев, " + status].waitForExistence(timeout: 6))
        }
        fixture("presence-online")
        expectation(for: NSPredicate(format: "label BEGINSWITH 'Максим Лебедев, Онлайн,'"), evaluatedWith: chat)
        waitForExpectations(timeout: 6)
        capture("presence-list")
        chat.tap()
        XCTAssertTrue(composer.waitForExistence(timeout: 6))
        checkTitle("Онлайн")
        capture("presence-online")
        fixture("typing-start")
        checkTitle("Печатает…")
        fixture("typing-stop")
        checkTitle("Онлайн")
        app.buttons["Сведения о чате"].tap()
        let info = app.staticTexts["info-presence"]
        XCTAssertTrue(info.waitForExistence(timeout: 6))
        XCTAssertEqual(info.label, "Онлайн")
        XCTAssertTrue(app.staticTexts["@friend2"].exists)
        fixture("presence-minutes")
        let minutes = "Был в сети 22 минуты назад"
        XCTAssertTrue(info.wait(for: \.label, toEqual: minutes, timeout: 6))
        capture("presence-info")
        app.buttons["Закрыть"].tap()
        checkTitle(minutes)
        fixture("presence-hours")
        checkTitle("Был в сети 5 часов назад")
        fixture("presence-days")
        checkTitle("Был в сети 2 суток назад")
        fixture("presence-seconds")
        let seconds = NSPredicate(format: "label MATCHES 'Максим Лебедев, Был в сети [0-9]+ секунд[ыу]? назад'")
        XCTAssertTrue(app.buttons.matching(seconds).firstMatch.waitForExistence(timeout: 6))
        capture("presence-seconds")
        try app.performAccessibilityAudit()
        fixture("presence-hidden")
        checkTitle("@friend2")
        if !app.buttons["Скрыть список чатов"].exists { app.navigationBars.buttons.firstMatch.tap() }
        XCTAssertTrue(chat.waitForExistence(timeout: 6))
        XCTAssertFalse(chat.label.contains("Онлайн"))
    }

    func testReadReceipts() throws {
        let chat = row(201)
        XCTAssertTrue(chat.waitForExistence(timeout: 30))
        func checkRow(_ status: String) {
            expectation(for: NSPredicate(format: "label ENDSWITH %@", "Буду в семь, " + status), evaluatedWith: chat)
            waitForExpectations(timeout: 6)
        }
        func outgoing(_ text: String, _ status: String) -> XCUIElement {
            app.descendants(matching: .any).matching(NSPredicate(
                format: "label BEGINSWITH %@ AND label ENDSWITH %@", "Вы, " + text + ",", ", " + status
            )).firstMatch
        }
        fixture("receipt-pair")
        checkRow("Отправлено")
        chat.tap()
        XCTAssertTrue(composer.waitForExistence(timeout: 6))
        let first = "Встретимся у моста?"
        let second = "Буду в семь"
        XCTAssertTrue(outgoing(first, "Отправлено").waitForExistence(timeout: 6))
        XCTAssertTrue(outgoing(second, "Отправлено").wait(for: \.isHittable, toEqual: true, timeout: 6))
        let before = outgoing(first, "Отправлено").frame.size
        fixture("receipt-first")
        let read = outgoing(first, "Прочитано")
        XCTAssertTrue(read.waitForExistence(timeout: 6))
        XCTAssertEqual(read.frame.size, before)
        XCTAssertTrue(outgoing(second, "Отправлено").isHittable)
        capture("receipts")
        try app.performAccessibilityAudit()
        let split = app.buttons["Скрыть список чатов"].exists
        if !split { app.navigationBars.buttons.firstMatch.tap() }
        checkRow("Отправлено")
        fixture("receipt-both")
        checkRow("Прочитано")
        capture("receipt-list")
        if !split { chat.tap() }
        XCTAssertTrue(outgoing(second, "Прочитано").waitForExistence(timeout: 6))
    }

    private func startReading() throws -> XCUIElement {
        let start = app.coordinate(withNormalizedOffset: .init(dx: 0.39, dy: 0.25))
        let end = app.coordinate(withNormalizedOffset: .init(dx: 0.39, dy: 0.74))
        start.press(forDuration: 0.05, thenDragTo: end, withVelocity: .slow, thenHoldForDuration: 0.1)
        XCTAssertTrue(app.buttons["К последнему сообщению"].waitForExistence(timeout: 5))
        let top = app.navigationBars.firstMatch.frame.maxY
        let predicate = NSPredicate(format: "identifier BEGINSWITH 'message-000'")
        let cells = app.descendants(matching: .any).matching(predicate).allElementsBoundByIndex
        let first = try XCTUnwrap(cells.first { $0.frame.maxY > top && $0.frame.minY < top + 60 })
        return app.descendants(matching: .any).matching(identifier: first.identifier).firstMatch
    }

    private func checkReturn(to chat: XCUIElement) throws {
        let anchor = try startReading()
        let y = anchor.frame.minY
        app.navigationBars.buttons.firstMatch.tap()
        XCTAssertTrue(chat.waitForExistence(timeout: 5))
        if !chat.isHittable { app.swipeUp(velocity: .slow) }
        chat.tap()
        XCTAssertTrue(app.buttons["К последнему сообщению"].waitForExistence(timeout: 5))
        sleep(2)
        let restored = anchor.frame.minY
        print("history-position", y, restored)
        XCTAssertEqual(restored, y, accuracy: 2)
    }

    func testReturnToHistory() throws {
        openThread()
        try checkReturn(to: row(200))
    }

    func testReadWhileTyping() throws {
        openThread()
        let anchor = try startReading()
        let y = anchor.frame.minY
        composer.tap()
        XCTAssertTrue(keyboard.waitForExistence(timeout: 5))
        composer.typeText("First\n2\n3\n4\n5\n6")
        sleep(1)
        XCTAssertEqual(anchor.frame.minY, y, accuracy: 2)
        fixture("arrive")
        let jump = app.buttons["К новым сообщениям, 1"]
        XCTAssertTrue(jump.waitForExistence(timeout: 6))
        sleep(1)
        fixture("unread")
        XCTAssertEqual(anchor.frame.minY, y, accuracy: 2)
        XCTAssertLessThanOrEqual(jump.frame.maxY, composer.frame.minY)
        capture("reading-arrival")
        jump.tap()
        XCTAssertTrue(jump.waitForNonExistence(timeout: 5))
        sleep(1)
        let delivered = app.descendants(matching: .any).matching(NSPredicate(
            format: "label CONTAINS 'Ещё одно сообщение'"
        )).allElementsBoundByIndex
        XCTAssertTrue(try XCTUnwrap(delivered.last).isHittable)
        fixture("read")
    }

    func testReadGuards() {
        openThread()
        let stickers = app.buttons["Стикеры"]
        stickers.tap()
        XCTAssertTrue(option("Нет доступных стикеров.").waitForExistence(timeout: 5))
        fixture("arrive")
        sleep(2)
        fixture("unread")
        stickers.tap()
        sleep(2)
        fixture("read")
        let last = message("Ещё одно сообщение")
        XCTAssertTrue(last.isHittable)
        last.press(forDuration: 0.8)
        let copy = option("Скопировать")
        XCTAssertTrue(copy.waitForExistence(timeout: 5))
        fixture("arrive")
        sleep(2)
        fixture("unread")
        app.coordinate(withNormalizedOffset: .init(dx: 0.06, dy: 0.14)).tap()
        XCTAssertTrue(copy.waitForNonExistence(timeout: 5))
        sleep(2)
        fixture("read")
        composer.tap()
        composer.typeText("Draft 42")
        fixture("during-pop")
        cancelBack(hold: 2)
        sleep(2)
        fixture("read")
        XCTAssertEqual(composer.value as? String, "Draft 42")
    }

    func testGroupComposer() {
        let group = row(202)
        XCTAssertTrue(group.waitForExistence(timeout: 30))
        group.tap()
        XCTAssertTrue(composer.waitForExistence(timeout: 8))
        sleep(2)
        XCTAssertTrue(option("Новые сообщения").exists)
        capture("group")
        composer.tap()
        composer.typeText("Hey @fri")
        let choice = app.buttons["Упомянуть @friend3"]
        XCTAssertTrue(choice.waitForExistence(timeout: 5))
        XCTAssertLessThanOrEqual(choice.frame.maxY, composer.frame.minY)
        XCTAssertLessThanOrEqual(send.frame.maxY, keyboard.frame.minY)
        capture("mention")
        choice.tap()
        XCTAssertTrue(choice.waitForNonExistence(timeout: 5))
        XCTAssertTrue((composer.value as? String)?.contains("@friend3") == true)
        XCTAssertTrue(keyboard.exists)
    }

    // Run on iPhone SE at the largest Dynamic Type size with --thread.
    func testLargeComposerPickers() {
        XCUIDevice.shared.orientation = .portrait
        let group = row(202)
        XCTAssertTrue(group.waitForExistence(timeout: 30))
        if !group.isHittable { app.swipeUp(velocity: .slow) }
        group.tap()
        XCTAssertTrue(composer.waitForExistence(timeout: 8))
        composer.tap()
        for letter in "Hey @fri" { composer.typeText(String(letter)) }
        let expand = app.buttons["Развернуть список участников"]
        XCTAssertTrue(expand.wait(for: \.isHittable, toEqual: true, timeout: 5))
        XCTAssertLessThanOrEqual(expand.frame.maxY, composer.frame.minY)
        capture("large-mention")
        defer { XCUIDevice.shared.orientation = .portrait }
        XCUIDevice.shared.orientation = .landscapeLeft
        sleep(1)
        XCTAssertTrue(keyboard.exists)
        XCTAssertGreaterThanOrEqual(expand.frame.width, 44)
        XCTAssertGreaterThanOrEqual(expand.frame.height, 44)
        XCTAssertLessThanOrEqual(expand.frame.maxX, composer.frame.minX)
        capture("large-mention-side")
        expand.tap()
        let close = app.buttons["Закрыть"]
        XCTAssertTrue(close.waitForExistence(timeout: 5))
        let first = app.buttons["Упомянуть @friend3"]
        let second = app.buttons["Упомянуть @friend33"]
        XCTAssertEqual(first.value as? String, "Полина Морозова")
        XCTAssertEqual(second.value as? String, "Полина Морозова")
        capture("large-mention-list")
        if !second.isHittable { app.swipeUp(velocity: .slow) }
        XCTAssertTrue(second.isHittable)
        capture("large-mention-second")
        second.tap()
        XCTAssertTrue(close.waitForNonExistence(timeout: 5))
        XCTAssertTrue(keyboard.waitForExistence(timeout: 5))
        XCTAssertEqual(composer.value as? String, "Hey @friend33 ")
        app.buttons["Стикеры"].tap()
        let openStickers = app.buttons["Развернуть стикеры"]
        XCTAssertTrue(openStickers.wait(for: \.isHittable, toEqual: true, timeout: 5))
        openStickers.tap()
        XCTAssertTrue(close.waitForExistence(timeout: 5))
        let empty = option("Нет доступных стикеров.")
        XCTAssertTrue(empty.wait(for: \.isHittable, toEqual: true, timeout: 5))
        XCTAssertLessThanOrEqual(empty.frame.maxY, app.frame.height)
        capture("large-empty-stickers")
        close.tap()
        XCTAssertTrue(keyboard.waitForExistence(timeout: 5))
        XCTAssertEqual(composer.value as? String, "Hey @friend33 ")
    }

    func testFirstUnreadPage() throws {
        let chat = row(207)
        XCTAssertTrue(chat.waitForExistence(timeout: 30))
        if !chat.isHittable { app.swipeUp(velocity: .slow) }
        chat.tap()
        let jump = app.buttons["К первому непрочитанному"]
        XCTAssertTrue(jump.waitForExistence(timeout: 6))
        jump.tap()
        let divider = option("Новые сообщения")
        XCTAssertTrue(divider.waitForExistence(timeout: 6))
        sleep(1)
        capture("first-unread")
        XCTAssertTrue(divider.isHittable)
        let end = app.buttons["К последнему сообщению"]
        XCTAssertTrue(end.isHittable)
        end.tap()
        XCTAssertTrue(end.waitForNonExistence(timeout: 5))
        sleep(2)
        // The fixture loads five pages. Reopening must cross multiple render
        // batches without saving an intermediate scroll offset.
        try checkReturn(to: chat)
        capture("restored-history")
    }

    func testUploadAndCancelBack() {
        openThread()
        app.buttons["Прикрепить файл"].tap()
        let photos = app.buttons["Фото и видео"]
        XCTAssertTrue(photos.waitForExistence(timeout: 4))
        XCTAssertTrue(app.buttons["Файлы"].isHittable)
        capture("sources")
        photos.tap()
        let photo = app.images.matching(NSPredicate(format: "label BEGINSWITH 'Photo,'")).firstMatch
        XCTAssertTrue(photo.waitForExistence(timeout: 5))
        // The iOS 26 picker exposes an image inside a tappable grid cell.
        let frame = photo.frame
        do {
            fixture("hold-transfer")
            defer { fixture("release-transfer") }
            app.coordinate(withNormalizedOffset: .zero).withOffset(.init(dx: frame.midX, dy: frame.midY)).tap()
            let meter = option("Загрузка")
            XCTAssertTrue(meter.waitForExistence(timeout: 10))
            let percentage = meter.value as? String
            XCTAssertNotNil(percentage?.range(of: #"^(100|[0-9]{1,2})\s*%$"#, options: .regularExpression))
        }
        let uploading = option("Проверяем файл")
        XCTAssertTrue(uploading.waitForExistence(timeout: 10))
        composer.tap()
        composer.typeText("Cover 42")
        XCTAssertFalse(send.isEnabled)
        capture("upload")
        cancelBack()
        XCTAssertTrue(uploading.isHittable)
        XCTAssertEqual(composer.value as? String, "Cover 42")
        fixture("finish")
        XCTAssertTrue(message("Файл готов").waitForExistence(timeout: 6))
        XCTAssertTrue(send.isEnabled)
        XCTAssertLessThanOrEqual(send.frame.maxY, keyboard.frame.minY)
        capture("upload-ready")
        app.buttons["Убрать вложение"].tap()
        XCTAssertEqual(composer.value as? String, "Cover 42")
    }
}
