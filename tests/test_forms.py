import pytest
from PySide6.QtCore import QDate, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QDialog, QMessageBox

from app.bootstrap import create_window
from app.database.connection import connect, initialize_database
from app.services.documents import Documents
from app.services.records import Records
from app.ui.vehicles import RepairDialog, VehicleCard, VehicleDialog


@pytest.fixture
def records(tmp_path):
    path = tmp_path / "forms.sqlite3"
    initialize_database(path)
    return Records(path)


def close_clean(dialog):
    if hasattr(dialog, "original"):
        dialog.original = dialog.state()
    dialog.reject()


def test_vehicle_and_repair_forms_persist_through_actual_buttons(application, records):
    vehicle = VehicleDialog(records)
    vehicle.show()
    application.processEvents()
    vehicle.fields["plate"].setText("ТЕСТ 777")
    vehicle.fields["make"].setText("Тестовая машина")
    QTest.mouseClick(vehicle.save_button, Qt.MouseButton.LeftButton)
    assert vehicle.result() == QDialog.DialogCode.Accepted
    car = vehicle.vehicle_id
    editor = RepairDialog(records, car)
    editor.show()
    application.processEvents()
    text = "Заменили масло.\nРекомендовано проверить тормоза.\n" * 20
    editor.description.setPlainText(text)
    editor.recommendations.setPlainText("Проверить ремень.\nОсмотреть ролики.")
    editor.mileage.setText("120 000")
    editor.amount.setText("1 500,50")
    QTest.mouseClick(editor.save_button, Qt.MouseButton.LeftButton)
    assert editor.result() == QDialog.DialogCode.Accepted
    saved = Records(records.path).repairs(car)[0]
    assert saved["description"] == text
    assert saved["completed"] == 0
    assert saved["amount_kopecks"] == 150050
    finished = RepairDialog(records, car, saved)
    finished.show()
    application.processEvents()
    QTest.mouseClick(finished.finish_button, Qt.MouseButton.LeftButton)
    assert Records(records.path).repairs(car)[0]["completed"] == 1
    card = VehicleCard(records, car)
    card.show()
    application.processEvents()
    assert card.history.rowCount() == 1
    assert (
        card.preview.toPlainText()
        == text + "\n\nРекомендации\nПроверить ремень.\nОсмотреть ролики."
    )
    assert "120 000" in card.summary.text()
    card.close()


def test_unsaved_cancel_discard_and_save_on_escape(application, records, monkeypatch):
    car = records.save_vehicle({"plate": "ТЕСТ"})
    editor = RepairDialog(records, car)
    editor.show()
    application.processEvents()
    editor.description.setPlainText("Не потерять этот текст")
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Cancel)
    QTest.keyClick(editor.description, Qt.Key.Key_Escape)
    assert editor.isVisible()
    assert editor.description.toPlainText() == "Не потерять этот текст"
    assert records.repairs(car) == []
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Save)
    editor.reject()
    assert not editor.isVisible()
    assert records.repairs(car)[0]["description"] == "Не потерять этот текст"
    discarded = RepairDialog(records, car)
    discarded.show()
    discarded.description.setPlainText("Не сохранять")
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Discard)
    discarded.close()
    assert not discarded.isVisible()
    assert len(records.repairs(car)) == 1


def test_invalid_input_keeps_form_and_duplicate_requires_confirmation(
    application, records, monkeypatch
):
    records.save_vehicle({"plate": "ТЕСТ"})
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[2]))

    def decline(prompt):
        assert prompt.text() == "Создать отдельную карточку автомобиля?"
        assert "госномер тест" in prompt.informativeText()
        assert prompt.defaultButton().text() == "Нет"
        prompt.defaultButton().click()

    monkeypatch.setattr(QMessageBox, "exec", decline)
    vehicle = VehicleDialog(records)
    vehicle.show()
    vehicle.fields["plate"].setText("ДРУГОЙ")
    vehicle.fields["year"].setText("abcd")
    vehicle.save()
    assert vehicle.isVisible()
    assert len(records.vehicles()) == 1
    vehicle.fields["year"].clear()
    vehicle.fields["plate"].setText("ТЕСТ")
    vehicle.save()
    assert vehicle.isVisible()
    assert len(records.vehicles()) == 1
    assert warnings
    close_clean(vehicle)


def test_edit_with_existing_matches_keeps_vehicle_and_history(application, records, monkeypatch):
    values = {"plate": "А123ВС00", "vin": "TESTVIN1", "contact_name": "А", "phone": "000-111"}
    car = records.save_vehicle(values)
    other = records.save_vehicle(values | {"make": "Учебная", "vin": "TESTVIN2"})
    with connect(records.path) as connection:
        connection.execute("UPDATE vehicles SET archived=1 WHERE id=?", (other,))
    repair = records.save_repair(car, {"visit_date": "2026-11-10", "description": "Осмотр"})
    documents = Documents(records.path)
    document = documents.create(repair)
    history = documents.history(repair)

    monkeypatch.setattr(QMessageBox, "exec", lambda *_: pytest.fail("Лишнее предупреждение"))
    editor = VehicleDialog(records, car)
    editor.notes.setPlainText("Новые сведения")
    editor.fields["plate"].setText("A123BC00")
    editor.save()
    assert editor.result() == QDialog.DialogCode.Accepted
    assert records.vehicle(car)["notes"] == "Новые сведения"
    assert len(records.contacts()) == 2

    decisions = iter(("Нет", "Да"))

    def decide(prompt):
        assert prompt.text() == "Сохранить изменения в этой карточке автомобиля?"
        details = prompt.informativeText()
        assert f"Карточка №{other}" in details and "в архиве" in details
        assert "VIN TESTVIN2" in details and "госномер" not in details
        assert "телефон" not in details
        assert prompt.defaultButton() == prompt.escapeButton()
        choice = next(decisions)
        next(button for button in prompt.buttons() if button.text() == choice).click()

    monkeypatch.setattr(QMessageBox, "exec", decide)
    editor = VehicleDialog(records, car)
    editor.fields["vin"].setText("testvin2")
    editor.save()
    assert records.vehicle(car)["vin"] == "TESTVIN1"
    editor.save()
    assert editor.result() == QDialog.DialogCode.Accepted and editor.vehicle_id == car
    reopened = Records(records.path)
    assert reopened.vehicle(car)["vin"] == "TESTVIN2"
    assert [row["id"] for row in reopened.vehicles()] == [car]
    assert [row["id"] for row in reopened.repairs(car)] == [repair]
    assert documents.history(repair) == history
    assert documents.get(document["id"])["payload"] == document["payload"]


def test_ctrl_f_and_ctrl_s(application, records):
    window = create_window(records.path)
    window.show()
    window.activateWindow()
    application.processEvents()
    QTest.keyClick(window, Qt.Key.Key_F, Qt.KeyboardModifier.ControlModifier)
    assert window.pages.currentWidget() is window.vehicles_page
    assert window.vehicles_page.search.hasFocus()
    car = records.save_vehicle({"plate": "ТЕСТ"})
    editor = RepairDialog(records, car, parent=window)
    editor.show()
    editor.activateWindow()
    application.processEvents()
    editor.description.setFocus()
    editor.description.setPlainText("Сохранено клавиатурой")
    QTest.keyClick(editor.description, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
    assert editor.result() == QDialog.DialogCode.Accepted
    assert records.repairs(car)[0]["description"] == "Сохранено клавиатурой"
    window.close()


def test_repair_vin_uses_current_card_for_new_and_saved_repair(application, records):
    car = records.save_vehicle({"plate": "ТЕСТ", "vin": "WVWTEST0000000001"})
    editor = RepairDialog(records, car)
    assert editor.vin.isReadOnly()
    editor.vin.selectAll()
    assert editor.vin.selectedText() == "WVWTEST0000000001"
    editor.copy_vin_button.click()
    assert application.clipboard().text() == editor.vin.text()
    assert editor.copy_vin_button.text() == "VIN скопирован"
    assert editor.state() == editor.original
    editor.description.setPlainText("Осмотр")
    editor.save()
    repair = records.repairs(car)[0]
    records.save_vehicle({"plate": "ТЕСТ", "vin": "WVWTEST0000000002"}, car)
    reopened = RepairDialog(records, car, repair)
    reopened.copy_vin_button.click()
    assert application.clipboard().text() == "WVWTEST0000000002"
    reopened.done(0)
    records.save_vehicle({"plate": "ТЕСТ"}, car)
    missing = RepairDialog(records, car, repair)
    assert not missing.vin.text() and missing.vin.placeholderText() == "Не указан"
    assert not missing.copy_vin_button.isEnabled()
    missing.copy_vin_button.click()
    assert application.clipboard().text() == "WVWTEST0000000002"
    missing.done(0)


def test_enter_saves_repair_without_completing_it(application, records):
    car = records.save_vehicle({"plate": "ТЕСТ"})
    editor = RepairDialog(records, car)
    editor.show()
    editor.amount.setFocus()
    editor.amount.setText("1500")
    application.processEvents()

    QTest.keyClick(editor.amount, Qt.Key.Key_Return)

    assert editor.result() == QDialog.DialogCode.Accepted
    repair = records.repairs(car)[0]
    assert repair["amount_kopecks"] == 150000
    assert not repair["completed"]


def test_repair_saved_for_document_appears_even_when_editor_is_closed(
    application, records, monkeypatch
):
    car = records.save_vehicle({"plate": "ТЕСТ"})
    card = VehicleCard(records, car)
    assert not card.document_button.isEnabled()
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
    editor = card.add_repair()
    editor.description.setPlainText("Диагностика")
    document = editor.open_documents()
    assert document.isVisible() and not document.isModal()
    assert card.history.rowCount() == 1
    assert editor.save_notice.text() == "Ремонт сохранён."
    editor.cancel_button.click()
    assert card.open_documents() is document

    assert card.document_button.isEnabled()
    assert card.save_notice.text() == "Ремонт сохранён."
    assert card.preview.toPlainText() == "Диагностика"
    assert len(records.repairs(car)) == 1
    document.close()
    card.close()


def test_edit_keeps_the_same_repair_selected_when_history_reorders(application, records):
    car = records.save_vehicle({"plate": "ТЕСТ"})
    edited = records.save_repair(car, {"visit_date": "2026-10-01", "description": "Старый"})
    records.save_repair(car, {"visit_date": "2026-10-10", "description": "Другой"})
    other = records.save_repair(car, {"visit_date": "2026-11-01", "description": "Новый"})
    card = VehicleCard(records, car)
    assert card.rows[card.history.currentRow()]["id"] == other
    card.history.selectRow(2)

    editor = card.open_repair()
    editor.visit_date.setDate(QDate(2026, 10, 15))
    editor.description.setPlainText("Проверено")
    editor.save_button.click()
    assert card.history.currentRow() == 1
    assert card.rows[card.history.currentRow()]["id"] == edited
    assert card.preview.toPlainText() == "Проверено"
    card.close()


def test_three_cars_can_be_edited_independently(application, tmp_path, monkeypatch):
    window = create_window(tmp_path / "parallel.sqlite3")
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Discard)
    window.show()
    try:
        page = window.vehicles_page
        for vehicle in (
            {"make": "Ford", "model": "Focus", "plate": "А123ВС98"},
            {"make": "Honda", "vin": "shhfk2760bu000002"},
            {"make": "Volkswagen", "model": "Golf"},
        ):
            window.records.save_vehicle(vehicle)
        page.refresh()
        cards = []
        repairs = []
        for index in range(3):
            page.table.selectRow(index)
            card = page.open_vehicle()
            cards.append(card)
            assert page.open_vehicle() is card
            editor = card.add_repair()
            repairs.append(editor)
            editor.description.setPlainText(f"Ремонт {index + 1}")
            assert card.add_repair() is editor
        assert len(window.workspace.dialogs) == 6
        assert window.isEnabled()
        assert all(not card.isVisible() for card in cards)
        assert all(dialog.isVisible() and not dialog.isModal() for dialog in repairs)
        assert page.open_vehicle() is repairs[2]
        assert [card.windowTitle() for card in cards] == [
            "а123вс98",
            "SHHFK2760BU000002",
            "Volkswagen Golf",
        ]

        vehicle_editor = cards[0].edit_vehicle()
        vehicle_editor.fields["plate"].setText("В456КМ98")
        vehicle_editor.save()
        assert cards[0].windowTitle() == "в456км98"
        window.list_work_windows()
        assert len(window.window_menu.actions()) == 3
        assert "в456км98" not in [action.text() for action in window.window_menu.actions()]

        assert repairs[1].save(close=False)
        assert cards[1].open_repair() is repairs[1]
        assert cards[1].preview.toPlainText() == "Ремонт 2"
        assert repairs[0].description.toPlainText() == "Ремонт 1"
        assert repairs[2].description.toPlainText() == "Ремонт 3"
        repairs[0].reject()
        assert cards[0].isVisible() and not cards[1].isVisible()
        repairs[1].save_button.click()
        assert cards[1].isVisible()
        assert cards[1].preview.toPlainText() == "Ремонт 2"

        with monkeypatch.context() as canceled:
            canceled.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Cancel)
            assert not window.close()
        assert window.isVisible() and repairs[2].isVisible()
        assert repairs[2].description.toPlainText() == "Ремонт 3"
    finally:
        window.close()
    assert not window.workspace.dialogs


def test_current_repair_filter_combines_with_search(application, records):
    from app.ui.vehicles import VehiclesPage

    current = records.save_vehicle({"make": "Ford", "plate": "ТЕСТ 001"})
    complete = records.save_vehicle({"make": "Ford", "plate": "ТЕСТ 002"})
    deleted = records.save_vehicle({"make": "Honda", "plate": "ТЕСТ 003"})
    records.save_vehicle({"make": "Honda", "plate": "ТЕСТ 004"})
    records.save_repair(current, {"visit_date": "2026-11-20"})
    records.save_repair(complete, {"visit_date": "2026-11-20", "completed": True, "km": 0})
    discarded = records.save_repair(deleted, {"visit_date": "2026-11-20"})
    records.set_repair_deleted(deleted, discarded)
    page = VehiclesPage(records)
    assert page.table.rowCount() == 4

    page.current_only.click()
    assert [row["id"] for row in page.rows] == [current]
    page.search.setText("Honda")
    assert page.table.rowCount() == 0
    assert "отключите фильтр" in page.empty.text()

    page.current_only.click()
    assert page.table.rowCount() == 2
    page.close()


def test_vehicle_header_sorting_and_selection(application, records, monkeypatch):
    from app.ui.vehicles import VehiclesPage

    audi = records.save_vehicle({"make": "Audi", "plate": "Я900"})
    ford = records.save_vehicle({"make": "Ford", "plate": "А100"})
    empty = records.save_vehicle({"make": "BMW"})
    page = VehiclesPage(records)
    page.show()
    application.processEvents()
    header = page.table.horizontalHeader()

    def click(column):
        point = header.viewport().rect().center()
        point.setX(header.sectionViewportPosition(column) + header.sectionSize(column) // 2)
        QTest.mouseClick(header.viewport(), Qt.MouseButton.LeftButton, pos=point)
        assert page.table.currentRow() == 0
        assert page.table.verticalScrollBar().value() == 0

    def ids():
        return [row["id"] for row in page.rows]

    assert ids() == [audi, empty, ford]
    page.table.selectRow(2)
    click(1)
    assert ids() == [ford, audi, empty]
    click(1)
    assert ids() == [audi, ford, empty]
    page.search.setText("Ford")
    assert ids() == [ford]
    page.search.clear()
    assert ids() == [audi, ford, empty]
    click(0)
    assert ids() == [audi, empty, ford]
    click(0)
    assert ids() == [ford, empty, audi]
    monkeypatch.setattr(
        "app.ui.vehicles.open_vehicle_card", lambda records, vehicle_id, parent: vehicle_id
    )
    assert page.open_vehicle() == ford
    page.close()
