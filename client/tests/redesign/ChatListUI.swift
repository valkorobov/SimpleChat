import XCTest

// Run with fixtures.mjs --list on iPhone. The second row has two unread messages.
extension DesignUI {
    func waitForLabel(_ element: XCUIElement, _ label: String, present: Bool = true) {
        let match = NSPredicate(format: present ? "label CONTAINS %@" : "NOT (label CONTAINS %@)", label)
        expectation(for: match, evaluatedWith: element)
        waitForExpectations(timeout: 6)
    }

    func option(_ title: String) -> XCUIElement {
        app.descendants(matching: .any).matching(NSPredicate(format: "label == %@", title)).firstMatch
    }

    func openSearch() -> XCUIElement {
        let tab = app.buttons["tab-search"]
        XCTAssertTrue(tab.wait(for: \.isHittable, toEqual: true, timeout: 5))
        tab.tap()
        let search = app.searchFields.firstMatch
        XCTAssertTrue(search.wait(for: \.isHittable, toEqual: true, timeout: 5))
        if !app.keyboards.firstMatch.exists { search.tap() }
        return search
    }

    func returnToChats() {
        // The native close symbol uses the simulator's language on iOS 26+.
        let close = NSPredicate(format: "label IN %@", ["Отмена", "Закрыть", "Close", "Cancel"])
        let cancel = app.buttons.matching(close).firstMatch
        if cancel.exists { cancel.tap() }
        XCTAssertTrue(chatsTab.wait(for: \.isHittable, toEqual: true, timeout: 5))
        if !chatsTab.isSelected { chatsTab.tap() }
        XCTAssertTrue(app.buttons["Новый чат"].waitForExistence(timeout: 5))
    }

    @discardableResult
    func checkChatsHeader() -> CGRect {
        let bar = app.navigationBars.firstMatch
        let title = bar.staticTexts["Чаты"].firstMatch
        let create = bar.buttons["Новый чат"]
        XCTAssertTrue(title.waitForExistence(timeout: 5))
        XCTAssertTrue(create.isHittable)
        let left = title.frame
        let right = create.frame
        print("chats-header", bar.frame, left, right)
        XCTAssertLessThan(left.maxX, right.minX)
        XCTAssertEqual(left.midY, right.midY, accuracy: 1)
        return bar.frame
    }

    @MainActor
    func testListAccessibility() throws {
        XCTAssertTrue(row(200).waitForExistence(timeout: 30))
        sleep(1)
        capture("accessibility")
        try app.performAccessibilityAudit()
    }

    func testChatList() {
        let second = row(201)
        XCTAssertTrue(second.waitForExistence(timeout: 30))
        sleep(1)
        capture("list")
        XCTAssertTrue(chatsTab.isSelected)
        XCTAssertTrue(app.buttons["tab-settings"].isHittable)
        XCTAssertTrue(app.buttons["tab-search"].isHittable)
        XCTAssertFalse(app.searchFields.firstMatch.exists)
        XCTAssertTrue(app.buttons["Новый чат"].isHittable)
        XCTAssertTrue(row(200).label.contains("Закреплено"))
        XCTAssertTrue(second.label.contains("Непрочитанных: 2"))
        XCTAssertGreaterThanOrEqual(row(200).frame.minY, app.navigationBars.firstMatch.frame.maxY - 1)
        let header = checkChatsHeader()
        let start = second.coordinate(withNormalizedOffset: .init(dx: 0.6, dy: 0.5))
        let end = app.coordinate(withNormalizedOffset: .init(dx: 0.55, dy: 0.18))
        start.press(forDuration: 0.05, thenDragTo: end, withVelocity: .slow, thenHoldForDuration: 0.1)
        sleep(1)
        capture("collapsed")
        XCTAssertEqual(checkChatsHeader(), header)
        XCTAssertFalse(composer.exists)
        XCTAssertFalse(option("Закрепить").exists)
        XCTAssertFalse(second.label.contains("Закреплено"))
        XCTAssertFalse(app.buttons["Архив"].isHittable)
        app.swipeDown()
        let search = openSearch()
        capture("search")
        search.typeText("friend2")
        XCTAssertTrue(row(200).waitForNonExistence(timeout: 5))
        capture("results")
        XCTAssertTrue(second.isHittable)
        XCTAssertFalse(app.buttons["Архив"].exists)
        search.typeText("z")
        XCTAssertTrue(option("Чатов не найдено").waitForExistence(timeout: 5))
        capture("no-results")
        search.typeText(String(repeating: XCUIKeyboardKey.delete.rawValue, count: 2) + "30")
        XCTAssertTrue(row(229).waitForExistence(timeout: 5), "Search includes archived chats")
        returnToChats()
        XCTAssertTrue(row(200).waitForExistence(timeout: 5))
        sleep(1)
        capture("search-closed")
        app.buttons["Приглашения в группы"].tap()
        XCTAssertTrue(app.buttons["Вступить"].waitForExistence(timeout: 5))
        app.buttons["Закрыть"].tap()
        app.buttons["Архив"].tap()
        XCTAssertTrue(row(229).waitForExistence(timeout: 5))
        XCTAssertFalse(second.exists)
        capture("archive")
        app.buttons["К чатам"].tap()
        XCTAssertTrue(second.waitForExistence(timeout: 5))
        XCTAssertTrue(second.label.contains("Непрочитанных: 2"))
        app.buttons["Новый чат"].tap()
        XCTAssertTrue(app.buttons["Создать группу"].waitForExistence(timeout: 5))
        app.buttons["Закрыть"].tap()
        XCTAssertTrue(settings.waitForExistence(timeout: 5))
    }

    func testSearchLookup() {
        XCTAssertTrue(row(200).waitForExistence(timeout: 30))
        let search = openSearch()
        search.typeText("friend42")
        let find = app.buttons["Найти собеседника"]
        XCTAssertTrue(find.wait(for: \.isHittable, toEqual: true, timeout: 5))
        XCTAssertLessThanOrEqual(find.frame.maxY, search.frame.minY)
        capture("lookup")
        find.tap()
        let field = app.textFields["Поиск по имени"]
        XCTAssertTrue(field.waitForExistence(timeout: 5))
        XCTAssertEqual(field.value as? String, "friend42")
        XCTAssertTrue(app.buttons["Найти"].isEnabled)
    }

    func testSearchLookupLandscape() {
        XCTAssertTrue(row(200).waitForExistence(timeout: 30))
        let search = openSearch()
        search.typeText("friend42")
        let find = app.buttons["Найти собеседника"]
        XCTAssertTrue(find.waitForExistence(timeout: 5))
        defer { XCUIDevice.shared.orientation = .portrait }
        XCUIDevice.shared.orientation = .landscapeLeft
        sleep(1)
        let empty = option("Чатов не найдено")
        capture("landscape-lookup")
        XCTAssertGreaterThan(app.frame.width, app.frame.height)
        XCTAssertTrue(app.keyboards.firstMatch.exists)
        XCTAssertTrue(find.isHittable)
        XCTAssertLessThanOrEqual(max(find.frame.maxY, empty.frame.maxY), search.frame.minY)
        print("landscape lookup", empty.frame, find.frame, search.frame)
        find.tap()
        let field = app.textFields["Поиск по имени"]
        XCTAssertTrue(field.waitForExistence(timeout: 5))
        XCTAssertEqual(field.value as? String, "friend42")
        let submit = app.buttons["Найти"]
        XCTAssertTrue(submit.isHittable)
        XCTAssertLessThanOrEqual(field.frame.maxX, submit.frame.minX)
        XCTAssertLessThanOrEqual(submit.frame.maxY, field.frame.maxY + 1)
        capture("landscape-lookup-field")
    }

    // At the largest Dynamic Type size both labels can wrap to several lines.
    func testSearchLookupLargeText() {
        XCUIDevice.shared.orientation = .portrait
        XCTAssertTrue(row(200).waitForExistence(timeout: 30))
        let search = openSearch()
        search.typeText("friend42")
        let find = app.buttons["Найти собеседника"]
        XCTAssertTrue(find.waitForExistence(timeout: 5))
        let empty = option("Чатов не найдено")
        XCTAssertLessThanOrEqual(empty.frame.maxY, search.frame.minY)
        capture("large-lookup")
        if find.frame.maxY > search.frame.minY {
            let start = app.coordinate(withNormalizedOffset: .init(dx: 0.5, dy: 0.4))
            let end = app.coordinate(withNormalizedOffset: .init(dx: 0.5, dy: 0.06))
            start.press(forDuration: 0.05, thenDragTo: end)
        }
        XCTAssertTrue(find.wait(for: \.isHittable, toEqual: true, timeout: 5))
        XCTAssertLessThanOrEqual(find.frame.maxY, search.frame.minY)
        capture("large-lookup-action")
        print("large lookup", empty.frame, find.frame, search.frame)
    }

    func testRowActions() {
        let second = row(201)
        XCTAssertTrue(second.waitForExistence(timeout: 30))
        let unread = "Непрочитанных: 2"
        XCTAssertTrue(second.isHittable)
        XCTAssertTrue(second.label.contains(unread))
        func swipe(_ dx: CGFloat, velocity: XCUIGestureVelocity = .slow) {
            let start = second.coordinate(withNormalizedOffset: .init(dx: 0.8, dy: 0.5))
            let end = second.coordinate(withNormalizedOffset: .init(dx: dx, dy: 0.5))
            start.press(forDuration: 0.05, thenDragTo: end, withVelocity: velocity, thenHoldForDuration: 0.1)
        }
        func menu(_ title: String) {
            second.press(forDuration: 0.8)
            XCTAssertTrue(option(title).waitForExistence(timeout: 5))
            XCTAssertFalse(composer.exists)
        }
        swipe(0.7)
        XCTAssertFalse(second.label.contains("Закреплено"))
        swipe(0.25)
        waitForLabel(second, "Закреплено")
        XCTAssertLessThan(second.frame.minY, row(200).frame.minY)
        swipe(0.25, velocity: .fast)
        waitForLabel(second, "Закреплено", present: false)
        XCTAssertGreaterThan(second.frame.minY, row(200).frame.minY)
        swipe(0.25)
        waitForLabel(second, "Закреплено")
        XCTAssertTrue(second.label.contains(unread))
        menu("Открепить")
        XCTAssertTrue(option("Отключить уведомления").exists)
        XCTAssertTrue(option("В архив").exists)
        XCTAssertTrue(option("Сведения о чате").exists)
        capture("row-menu")
        option("Открепить").tap()
        waitForLabel(second, "Закреплено", present: false)
        menu("Отключить уведомления")
        option("Отключить уведомления").tap()
        waitForLabel(second, "Уведомления отключены")
        XCTAssertTrue(second.label.contains(unread))
        menu("Сведения о чате")
        option("Сведения о чате").tap()
        XCTAssertTrue(app.buttons["Закрыть"].waitForExistence(timeout: 5))
        XCTAssertTrue(app.buttons["Закрепить"].exists)
        app.buttons["Включить уведомления"].tap()
        waitForLabel(second, "Уведомления отключены", present: false)
        menu("В архив")
        option("В архив").tap()
        XCTAssertTrue(second.waitForNonExistence(timeout: 5))
        app.buttons["Архив"].tap()
        sleep(1)
        capture("archived-row")
        XCTAssertTrue(second.waitForExistence(timeout: 5))
        XCTAssertTrue(second.label.contains(unread))
        menu("Вернуть из архива")
        XCTAssertFalse(option("Закрепить").exists)
        option("Вернуть из архива").tap()
        XCTAssertTrue(second.waitForNonExistence(timeout: 5))
        app.buttons["К чатам"].tap()
        XCTAssertTrue(second.waitForExistence(timeout: 5))
        XCTAssertTrue(second.label.contains(unread))
        XCTAssertFalse(composer.exists)
    }

    func testMembershipChange() {
        let group = row(202)
        XCTAssertTrue(group.waitForExistence(timeout: 30))
        func rejoin() {
            var request = URLRequest(url: URL(string: "https://localhost:18443/fixture/rejoin")!)
            request.httpMethod = "POST"
            let done = expectation(description: "Simulate replacement membership")
            URLSession.shared.dataTask(with: request) { _, response, _ in
                XCTAssertEqual((response as? HTTPURLResponse)?.statusCode, 204)
                done.fulfill()
            }.resume()
            waitForExpectations(timeout: 6)
        }
        let previous = group.label
        group.press(forDuration: 0.8)
        let info = option("Сведения о чате")
        XCTAssertTrue(info.waitForExistence(timeout: 5))
        rejoin()
        sleep(1)
        capture("rejoined")
        XCTAssertTrue(info.waitForNonExistence(timeout: 5))
        XCTAssertNotEqual(group.label, previous)
        group.press(forDuration: 0.8)
        info.tap()
        let close = app.buttons["Закрыть"]
        XCTAssertTrue(close.waitForExistence(timeout: 5))
        rejoin()
        XCTAssertTrue(close.waitForNonExistence(timeout: 5))
        XCTAssertTrue(group.isHittable)
        XCTAssertFalse(composer.exists)
    }

    func testSecurityChat() {
        let security = app.buttons["security-row"]
        XCTAssertTrue(security.waitForExistence(timeout: 30))
        XCTAssertTrue(security.label.contains("Только для чтения"))
        XCTAssertTrue(security.label.contains("Непрочитанных: 1"))
        let height = security.frame.height
        security.tap()
        XCTAssertTrue(option("Только для чтения").waitForExistence(timeout: 5))
        // The footer renders immediately. Wait for the actual event to be visible before going back.
        let event = app.buttons.matching(NSPredicate(format: "label BEGINSWITH 'Новый вход, iPhone,'")).firstMatch
        XCTAssertTrue(event.waitForExistence(timeout: 5))
        XCTAssertTrue(event.isHittable)
        XCTAssertFalse(composer.exists)
        XCTAssertFalse(option("Закрепить").exists)
        app.buttons["К чатам"].tap()
        XCTAssertTrue(settings.waitForExistence(timeout: 5))
        waitForLabel(security, "Непрочитанных", present: false)
        XCTAssertEqual(security.frame.height, height, accuracy: 1)
        XCTAssertTrue(row(201).label.contains("Непрочитанных: 2"))
    }

    func testListNavigation() throws {
        XCTAssertTrue(row(200).waitForExistence(timeout: 30))
        let search = openSearch()
        search.typeText("friend7")
        let result = row(206)
        XCTAssertTrue(row(200).waitForNonExistence(timeout: 5))
        XCTAssertTrue(result.isHittable)
        result.tap()
        XCTAssertTrue(composer.waitForExistence(timeout: 8))
        XCTAssertTrue(app.tabBars.firstMatch.waitForNonExistence(timeout: 5))
        app.navigationBars.buttons.firstMatch.tap()
        XCTAssertTrue(result.waitForExistence(timeout: 5))
        XCTAssertTrue(search.waitForExistence(timeout: 5))
        sleep(1)
        capture("after-search")
        XCTAssertFalse(row(200).exists)
        XCTAssertTrue(search.isHittable)
        XCTAssertEqual(search.value as? String, "friend7")
        returnToChats()
        XCTAssertTrue(row(200).waitForExistence(timeout: 5))
        app.swipeUp(velocity: .slow)
        sleep(1)
        let rows = app.buttons.matching(NSPredicate(format: "identifier BEGINSWITH 'chat-row-'"))
        let target = app.frame.height * 0.4
        let middle = try XCTUnwrap(rows.allElementsBoundByIndex.first { $0.frame.midY > target && $0.isHittable })
        let name = middle.identifier
        let before = middle.frame.minY
        middle.tap()
        XCTAssertTrue(composer.waitForExistence(timeout: 8))
        XCTAssertTrue(app.tabBars.firstMatch.waitForNonExistence(timeout: 5))
        app.navigationBars.buttons.firstMatch.tap()
        let same = app.buttons[name]
        XCTAssertTrue(same.waitForExistence(timeout: 5))
        sleep(1)
        capture("back-scrolled")
        XCTAssertEqual(same.frame.minY, before, accuracy: 2)
    }
}
