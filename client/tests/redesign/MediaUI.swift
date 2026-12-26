import UIKit
import XCTest

// Run on a disposable phone with fixtures.mjs --media, except for the baseline
// memory test. Only the local fixture implements the control endpoints.
extension DesignUI {
    private var photo: XCUIElement {
        app.descendants(matching: .any).matching(identifier: "viewer-image").firstMatch
    }

    private func tapButton(_ label: String, timeout: TimeInterval = 5) {
        let button = app.buttons[label]
        XCTAssertTrue(button.waitForExistence(timeout: timeout), label)
        XCTAssertTrue(button.isHittable, label)
        button.tap()
    }

    private func openConversation(_ number: Int) {
        XCTAssertTrue(settings.waitForExistence(timeout: 20))
        let item = row(number)
        XCTAssertTrue(item.waitForExistence(timeout: 6))
        if !item.isHittable { app.swipeUp(velocity: .slow) }
        item.tap()
        XCTAssertTrue(composer.waitForExistence(timeout: 6))
        sleep(1)
    }

    // Use a fresh --links fixture. Both pages are served by the loopback HTTPS server.
    func testMessageLinks() {
        openThread()
        let safari = XCUIApplication(bundleIdentifier: "com.apple.mobilesafari")
        let text = app.links["https://localhost:18443/m"]
        let caption = app.links["https://localhost:18443/c"]
        let image = app.buttons["Открыть example.png"]

        XCTAssertTrue(text.waitForExistence(timeout: 5))
        let start = text.coordinate(withNormalizedOffset: .init(dx: 0.8, dy: 0.5))
        start.press(forDuration: 0.05, thenDragTo: start.withOffset(.init(dx: -70, dy: 0)))
        XCTAssertEqual(app.state, .runningForeground)
        for link in [text, caption] {
            XCTAssertTrue(link.wait(for: \.isHittable, toEqual: true, timeout: 5))
            link.press(forDuration: 0.8)
            let copy = option("Скопировать")
            XCTAssertTrue(copy.waitForExistence(timeout: 5))
            XCTAssertTrue(option("Поставить реакцию 👍").exists)
            app.coordinate(withNormalizedOffset: .init(dx: 0.06, dy: 0.14)).tap()
            XCTAssertTrue(copy.waitForNonExistence(timeout: 5))
            XCTAssertEqual(app.state, .runningForeground)
            XCTAssertFalse(photo.exists)
        }
        fixture("links-unopened")
        capture("message-links")

        func follow(_ link: XCUIElement, page: String) {
            XCTAssertTrue(link.wait(for: \.isHittable, toEqual: true, timeout: 5))
            link.tap()
            XCTAssertTrue(safari.wait(for: .runningForeground, timeout: 8))
            XCTAssertTrue(safari.webViews.staticTexts[page].waitForExistence(timeout: 10), page)
            app.activate()
            XCTAssertTrue(app.wait(for: .runningForeground, timeout: 5))
        }

        // Alternate destinations so a previous Safari page cannot satisfy the next check.
        follow(caption, page: "SimpleChat caption")
        XCTAssertTrue(composer.waitForExistence(timeout: 5))
        XCTAssertFalse(photo.exists)
        follow(text, page: "SimpleChat message")
        XCTAssertTrue(image.wait(for: \.isHittable, toEqual: true, timeout: 5))
        image.tap()
        XCTAssertTrue(photo.waitForExistence(timeout: 5))
        // Metro's debug-only warning banner can cover the bottom two lines.
        let banner = message("Open debugger to view warnings.")
        if banner.exists { banner.coordinate(withNormalizedOffset: .init(dx: 0.95, dy: 0.5)).tap() }
        capture("viewer-link")
        follow(caption, page: "SimpleChat caption")
        XCTAssertTrue(photo.waitForExistence(timeout: 5))
        tapButton("Закрыть")
        XCTAssertTrue(composer.waitForExistence(timeout: 5))

        composer.tap()
        composer.typeText("Unsaved")
        fixture("edit-link")
        let updated = app.links["https://localhost:18443/m?v=2"]
        let second = app.links["https://localhost:18443/c?v=2"]
        XCTAssertTrue(updated.waitForExistence(timeout: 6))
        XCTAssertFalse(text.exists)
        XCTAssertTrue(second.exists)
        follow(updated, page: "SimpleChat message")
        XCTAssertEqual(composer.value as? String, "Unsaved")
        follow(second, page: "SimpleChat caption")
        XCTAssertEqual(composer.value as? String, "Unsaved")
    }

    func testMessageCommands() {
        openThread()
        let mine = message("Красиво! Особенно сочетание цветов.")
        let delete = option("Удалить для всех")
        mine.press(forDuration: 0.8)
        XCTAssertTrue(delete.waitForExistence(timeout: 5))
        XCTAssertTrue(option("Поставить реакцию 👍").exists)
        XCTAssertTrue(option("Скопировать").exists)
        capture("message-menu")
        option("Изменить").tap()
        let edit = app.textViews["Текст сообщения"]
        XCTAssertTrue(edit.waitForExistence(timeout: 5))
        edit.tap()
        edit.typeText(" +1")
        XCTAssertTrue((edit.value as? String)?.contains("+1") == true)
        XCTAssertTrue(app.buttons["Сохранить"].isHittable)
        capture("message-edit")
        tapButton("Закрыть")
        tapButton("Продолжить правку")
        XCTAssertTrue((edit.value as? String)?.contains("+1") == true)
        tapButton("Закрыть")
        tapButton("Выйти без сохранения")
        XCTAssertTrue(mine.waitForExistence(timeout: 5))
        mine.press(forDuration: 0.8)
        XCTAssertTrue(delete.waitForExistence(timeout: 5))
        delete.tap()
        XCTAssertTrue(option("Удалить сообщение для всех?").waitForExistence(timeout: 5))
        capture("delete")
        tapButton("Отмена")
        XCTAssertTrue(mine.waitForExistence(timeout: 5))
    }

    func testPhotoAndReturn() {
        openThread()
        let image = app.buttons["Открыть example.png"]
        XCTAssertTrue(image.waitForExistence(timeout: 6))
        let start = app.coordinate(withNormalizedOffset: .init(dx: 0.52, dy: 0.36))
        start.press(forDuration: 0.05, thenDragTo: app.coordinate(withNormalizedOffset: .init(dx: 0.52, dy: 0.47)),
                    withVelocity: .slow, thenHoldForDuration: 0.2)
        XCTAssertTrue(app.buttons["К последнему сообщению"].waitForExistence(timeout: 5))
        let y = image.frame.minY
        image.tap()
        XCTAssertTrue(photo.waitForExistence(timeout: 5))
        XCTAssertEqual(photo.label, "Фото")
        XCTAssertTrue(message("Файл example.png").exists)
        let width = photo.frame.width
        XCTAssertGreaterThan(width, 0)
        capture("viewer")
        tapButton("Увеличить")
        XCTAssertTrue(app.buttons["Уменьшить"].waitForExistence(timeout: 5))
        XCTAssertGreaterThan(photo.frame.width, width * 1.5)
        tapButton("Уменьшить")
        XCTAssertTrue(app.buttons["Увеличить"].waitForExistence(timeout: 5))
        XCTAssertEqual(photo.frame.width, width, accuracy: 1)
        tapButton("Закрыть")
        XCTAssertTrue(image.waitForExistence(timeout: 5))
        sleep(1)
        XCTAssertEqual(image.frame.minY, y, accuracy: 2)
        XCTAssertTrue(app.buttons["К последнему сообщению"].isHittable)
    }

    // On iPhone compare the same draft and keyboard next to each preview,
    // once with the regular material and once with the solid fallback.
    func testComposerImages() {
        let draft = "First draft\nAnother line\nSee you on Friday"
        for (chat, file, name) in [(200, "example.png", "color"), (203, "Афиша.png", "light"),
                                   (205, "Эскиз.png", "dark")] {
            openConversation(chat)
            let image = app.buttons["Открыть " + file]
            XCTAssertTrue(image.waitForExistence(timeout: 6))
            composer.tap()
            let keyboard = app.keyboards.firstMatch
            XCTAssertTrue(keyboard.waitForExistence(timeout: 5))
            composer.typeText(draft)
            sleep(1)
            // A long caption can push the whole picture above the viewport.
            let top = app.navigationBars.firstMatch.frame.maxY
            if image.frame.maxY < top + 110 {
                let start = app.coordinate(withNormalizedOffset: .init(dx: 0.6, dy: 0.24))
                start.press(forDuration: 0.05, thenDragTo: start.withOffset(.init(dx: 0, dy: 125)),
                            withVelocity: .slow, thenHoldForDuration: 0.2)
            }
            capture("draft-" + name)
            let send = app.buttons["Отправить"]
            XCTAssertEqual(composer.value as? String, draft)
            XCTAssertTrue(keyboard.exists)
            XCTAssertTrue(send.isHittable)
            XCTAssertLessThanOrEqual(send.frame.maxY, keyboard.frame.minY)
            XCTAssertTrue(app.buttons["Сведения о чате"].isHittable)
            XCTAssertGreaterThan(image.frame.maxY - max(image.frame.minY, top), 100)
            XCTAssertLessThanOrEqual(image.frame.maxY, composer.frame.minY)
            app.navigationBars.buttons.firstMatch.tap()
        }
    }

    // Use the ordinary baseline fixture (no flags) for both memory tests.
    // Record a few windows in one process so cold start costs are visible.
    func testRepeatViewer() {
        openThread()
        let open = app.buttons["Открыть example.png"]
        XCTAssertTrue(open.waitForExistence(timeout: 10))
        print("rss-before", Date().timeIntervalSince1970)
        sleep(2)
        for pass in 1...36 {
            open.tap()
            XCTAssertTrue(photo.waitForExistence(timeout: 5))
            app.buttons["Закрыть"].tap()
            XCTAssertTrue(open.exists || open.waitForExistence(timeout: 5))
            XCTAssertFalse(photo.exists)
            if pass == 1 || pass.isMultiple(of: 4) {
                sleep(1)
                print("rss-after-\(pass)", Date().timeIntervalSince1970)
                sleep(2)
            }
        }
    }

    @MainActor
    private func auditViewer(_ name: String) throws {
        for label in ["Закрыть", "Увеличить"] {
            let control = app.buttons[label]
            XCTAssertTrue(control.isHittable, label)
            XCTAssertGreaterThanOrEqual(control.frame.width, 44, label)
            XCTAssertGreaterThanOrEqual(control.frame.height, 44, label)
            XCTAssertLessThanOrEqual(control.frame.maxY, photo.frame.minY, label)
        }
        capture(name)
        try app.performAccessibilityAudit()
    }

    @MainActor
    func testPortraitViewer() throws {
        openConversation(203)
        tapButton("Открыть Афиша.png")
        XCTAssertTrue(photo.waitForExistence(timeout: 5))
        func checkFit() {
            XCTAssertEqual(photo.frame.midX, app.frame.midX, accuracy: 2)
            XCTAssertEqual(photo.frame.width / photo.frame.height, 450.0 / 1250.0, accuracy: 0.01)
            XCTAssertTrue(app.frame.contains(photo.frame))
        }
        checkFit()
        try auditViewer("viewer-light-image")
        defer { XCUIDevice.shared.orientation = .portrait }
        XCUIDevice.shared.orientation = .landscapeLeft
        sleep(1)
        XCTAssertGreaterThan(app.frame.width, app.frame.height)
        checkFit()
        tapButton("Закрыть")
        XCTAssertTrue(app.buttons["Открыть Афиша.png"].waitForExistence(timeout: 5))
    }

    @MainActor
    func testViewerAccessLoss() throws {
        openConversation(205)
        defer { fixture("restore") }
        tapButton("Открыть Эскиз.png")
        XCTAssertTrue(photo.waitForExistence(timeout: 6))
        XCTAssertEqual(photo.label, "Фото")
        XCTAssertTrue(message("Файл Эскиз.png").exists)
        try auditViewer("viewer-dark-image")
        tapButton("Показать подпись")
        XCTAssertTrue(app.buttons["Свернуть подпись"].waitForExistence(timeout: 5))
        capture("caption")
        fixture("kick")
        XCTAssertTrue(message("У вас больше нет доступа к группе").waitForExistence(timeout: 7))
        // The list has its own Close button to dismiss the access-loss notice.
        XCTAssertFalse(app.buttons["Увеличить"].exists)
        XCTAssertFalse(app.buttons["Свернуть подпись"].exists)
        XCTAssertFalse(photo.exists)
        XCTAssertFalse(row(205).exists)
        XCTAssertFalse(composer.exists)
    }

    func testMessageMenuAccessLoss() {
        openConversation(205)
        defer { fixture("restore") }
        let image = app.buttons["Открыть Эскиз.png"]
        XCTAssertTrue(image.waitForExistence(timeout: 5))
        image.press(forDuration: 0.8)
        let copy = option("Скопировать")
        XCTAssertTrue(copy.waitForExistence(timeout: 5))
        XCTAssertFalse(option("Удалить для всех").exists)
        fixture("kick")
        XCTAssertTrue(copy.waitForNonExistence(timeout: 5))
        XCTAssertTrue(message("У вас больше нет доступа к группе").waitForExistence(timeout: 6))
        XCTAssertFalse(image.exists)
        XCTAssertFalse(row(205).exists)
        XCTAssertFalse(composer.exists)
    }

    @MainActor
    func testGroupAccessibility() throws {
        openConversation(202)
        tapButton("Сведения о чате")
        XCTAssertTrue(app.buttons["Пригласить участника"].waitForExistence(timeout: 6))
        capture("group-access")
        try app.performAccessibilityAudit()
    }

    @MainActor
    func testMediaAccessibility() throws {
        openThread()
        tapButton("Прикрепить файл")
        XCTAssertTrue(app.buttons["Файлы"].waitForExistence(timeout: 6))
        capture("sources-access")
        try app.performAccessibilityAudit()
        tapButton("Закрыть")
        tapButton("Открыть example.png")
        XCTAssertTrue(photo.waitForExistence(timeout: 6))
        try auditViewer("viewer-access")
    }

    func testNewGroupBack() {
        tapButton("Новый чат", timeout: 20)
        let search = app.textFields["Поиск по имени"]
        XCTAssertTrue(search.waitForExistence(timeout: 5))
        search.tap()
        search.typeText("friend")
        tapButton("Создать группу")
        let title = app.textFields["Название группы"]
        XCTAssertTrue(title.waitForExistence(timeout: 5))
        XCTAssertEqual(app.textViews.firstMatch.label, "Описание")
        title.tap()
        title.typeText("New club")
        app.navigationBars["Создать группу"].buttons.firstMatch.tap()
        tapButton("Продолжить правку")
        XCTAssertEqual(title.value as? String, "New club")
        app.navigationBars["Создать группу"].buttons.firstMatch.tap()
        tapButton("Выйти без сохранения")
        XCTAssertTrue(search.waitForExistence(timeout: 5))
        XCTAssertEqual(search.value as? String, "friend")
        tapButton("Закрыть")
        XCTAssertTrue(settings.waitForExistence(timeout: 5))
    }

    func testSheetDismissal() {
        openThread()
        func dragDown(_ title: String) {
            let bar = app.navigationBars[title]
            XCTAssertTrue(bar.waitForExistence(timeout: 5))
            let start = bar.coordinate(withNormalizedOffset: .init(dx: 0.5, dy: 0.25))
            let end = app.coordinate(withNormalizedOffset: .init(dx: 0.5, dy: 0.98))
            start.press(forDuration: 0.05, thenDragTo: end, withVelocity: .fast, thenHoldForDuration: 0.1)
        }
        tapButton("Прикрепить файл")
        dragDown("Прикрепить файл")
        XCTAssertTrue(app.buttons["Файлы"].waitForNonExistence(timeout: 5))
        tapButton("Прикрепить файл")
        tapButton("Закрыть")
        let mine = message("Красиво! Особенно сочетание цветов.")
        mine.press(forDuration: 0.8)
        XCTAssertTrue(option("Изменить").waitForExistence(timeout: 5))
        option("Изменить").tap()
        let edit = app.textViews["Текст сообщения"]
        XCTAssertTrue(edit.waitForExistence(timeout: 5))
        edit.tap()
        edit.typeText(" +1")
        dragDown("Изменить")
        tapButton("Продолжить правку")
        XCTAssertTrue((edit.value as? String)?.contains("+1") == true)
        tapButton("Закрыть")
        tapButton("Выйти без сохранения")
        XCTAssertTrue(edit.waitForNonExistence(timeout: 5))
    }

    func testGroupSheet() {
        openConversation(202)
        tapButton("Сведения о чате")
        let person = app.buttons["Участник @friend3"]
        XCTAssertTrue(person.waitForExistence(timeout: 6))
        capture("group-info")
        tapButton("Изменить группу")
        let title = app.textFields["Название группы"]
        XCTAssertTrue(title.waitForExistence(timeout: 5))
        XCTAssertEqual(title.value as? String, "Выходные в горах")
        capture("group-edit")
        app.navigationBars["Изменить группу"].buttons.firstMatch.tap()
        XCTAssertTrue(person.waitForExistence(timeout: 5))
        if !person.isHittable { app.swipeUp(velocity: .slow) }
        person.press(forDuration: 0.8)
        XCTAssertTrue(option("Снять права администратора").waitForExistence(timeout: 5))
        XCTAssertTrue(option("Исключить из группы").exists)
        capture("member-menu")
        option("Передать владение").tap()
        XCTAssertTrue(message("Вы останетесь администратором").waitForExistence(timeout: 5))
        tapButton("Отмена")
        XCTAssertTrue(person.waitForExistence(timeout: 5))
        tapButton("Закрыть")
        XCTAssertTrue(composer.waitForExistence(timeout: 5))
    }

    func testInviteRoleChange() {
        openConversation(202)
        defer { fixture("restore") }
        tapButton("Сведения о чате")
        tapButton("Пригласить участника")
        let search = app.textFields["Поиск по имени"]
        XCTAssertTrue(search.waitForExistence(timeout: 5))
        search.tap()
        search.typeText("friend4")
        tapButton("Найти")
        let invite = app.buttons["Пригласить"]
        XCTAssertTrue(invite.waitForExistence(timeout: 5))
        XCTAssertTrue(message("увидит всю историю").exists)
        capture("invite")
        fixture("demote")
        XCTAssertTrue(invite.waitForNonExistence(timeout: 6))
        XCTAssertTrue(app.buttons["Покинуть группу"].waitForExistence(timeout: 6))
        XCTAssertFalse(app.buttons["Изменить группу"].exists)
        XCTAssertFalse(app.buttons["Пригласить участника"].exists)
        XCTAssertFalse(app.buttons["Участник @friend3"].exists)
        tapButton("Закрыть")
    }

    func testMemberMenuRoleChange() {
        openConversation(202)
        defer { fixture("restore") }
        tapButton("Сведения о чате")
        let member = app.buttons["Участник @friend3"]
        XCTAssertTrue(member.waitForExistence(timeout: 5))
        if !member.isHittable { app.swipeUp(velocity: .slow) }
        member.press(forDuration: 0.8)
        let remove = option("Исключить из группы")
        XCTAssertTrue(remove.waitForExistence(timeout: 5))
        fixture("demote")
        XCTAssertTrue(remove.waitForNonExistence(timeout: 5))
        XCTAssertFalse(option("Передать владение").exists)
        XCTAssertTrue(app.buttons["Покинуть группу"].waitForExistence(timeout: 6))
        tapButton("Закрыть")
    }

    func testRejoinWhileEditing() {
        openConversation(202)
        tapButton("Сведения о чате")
        tapButton("Изменить группу")
        let title = app.textFields["Название группы"]
        XCTAssertTrue(title.waitForExistence(timeout: 5))
        title.tap()
        title.typeText(" +1")
        fixture("rejoin")
        XCTAssertTrue(title.waitForNonExistence(timeout: 6))
        XCTAssertFalse(app.buttons["Сохранить"].exists)
        XCTAssertFalse(app.buttons["Продолжить правку"].exists)
        XCTAssertTrue(composer.waitForExistence(timeout: 6))
        tapButton("Сведения о чате")
        XCTAssertTrue(message("Выходные в горах ·").waitForExistence(timeout: 6))
        XCTAssertFalse(message("+1").exists)
    }
}
