import XCTest

final class FieldUITests: XCTestCase {
    @MainActor func testQuickStartOpensNode() {
        let app = XCUIApplication()
        app.launch()
        app.buttons["start-node"].tap()
        XCTAssertTrue(app.navigationBars["Локальный узел"].waitForExistence(timeout: 8))
    }

    @MainActor func testPrivacyAndSupportOpenInsideTheApp() {
        let app = XCUIApplication()
        app.launch()
        for id in ["privacy-policy", "field-support"] {
            let item = app.descendants(matching: .any)[id].firstMatch
            XCTAssertTrue(item.waitForExistence(timeout: 8))
            item.tap()
            let address = NSPredicate(format: "label CONTAINS %@", "9218907903@mail.ru")
            XCTAssertTrue(app.descendants(matching: .any).matching(address).firstMatch.waitForExistence(timeout: 8))
            app.navigationBars.buttons.element(boundBy: 0).tap()
        }
    }

    @MainActor func testBundledDocumentsLinkToEachOther() {
        let app = XCUIApplication()
        app.launch()
        app.descendants(matching: .any)["privacy-policy"].firstMatch.tap()
        for (label, title) in [("Поддержка OpenRadioInspector", "Поддержка"),
                               ("Политика конфиденциальности", "Конфиденциальность")] {
            let link = app.links.matching(NSPredicate(format: "label CONTAINS %@", label)).firstMatch
            for _ in 0..<12 {
                if link.exists && link.isHittable { break }
                app.scrollViews.firstMatch.swipeUp()
            }
            XCTAssertTrue(link.isHittable)
            link.tap()
            XCTAssertTrue(app.navigationBars[title].waitForExistence(timeout: 8))
        }
    }

    @MainActor func testOfflineDemoNavigatesFromNoteToOriginalValuesAndGPS() throws {
        let app = XCUIApplication()
        app.launch()
        XCTAssertTrue(app.descendants(matching: .any)["privacy-policy"].firstMatch.waitForExistence(timeout: 8))
        app.buttons["open-demo"].tap()
        let note = app.buttons["row-note"]
        XCTAssertTrue(note.waitForExistence(timeout: 15))
        let archive = XCTAttachment(data: app.screenshot().pngRepresentation, uniformTypeIdentifier: "public.png")
        archive.name = "Field-synthetic-archive.png"
        archive.lifetime = .keepAlways
        add(archive)
        note.tap()
        let original = app.buttons["linked-sweep"]
        if !original.isHittable { app.swipeUp() }
        original.tap()
        let values = app.buttons["source-values"]
        if !values.isHittable { app.swipeUp() }
        values.tap()
        XCTAssertTrue(app.staticTexts.containing(NSPredicate(format: "label CONTAINS %@", "-100.125")).firstMatch.waitForExistence(timeout: 8))
        app.navigationBars.buttons.element(boundBy: 0).tap()
        let fix = app.buttons["linked-gps"]
        if !fix.isHittable { app.swipeUp() }
        fix.tap()
        XCTAssertTrue(app.staticTexts["-0.25, 0.125"].waitForExistence(timeout: 8))
        app.terminate()
        app.launch()
        app.buttons["open-demo"].tap()
        let observation = app.buttons["row-observation"]
        XCTAssertTrue(observation.waitForExistence(timeout: 10))
        observation.tap()
        XCTAssertTrue(app.staticTexts.containing(NSPredicate(format: "label CONTAINS %@", "S-метр")).firstMatch.waitForExistence(timeout: 8))
        XCTAssertTrue(app.staticTexts.containing(NSPredicate(format: "label CONTAINS %@", "s_meter_count")).firstMatch.waitForExistence(timeout: 8))
    }
}
