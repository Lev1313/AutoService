import pytest
from PySide6.QtCore import QDate, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QDialog, QMessageBox, QPushButton

from app.bootstrap import create_window
from app.database.connection import initialize_database
from app.services.maintenance import Maintenance
from app.services.records import Records
from app.ui.appointments import AppointmentDialog
from app.ui.customers import CustomerDialog
from app.ui.maintenance import CallResultDialog, PlanDialog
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


def test_long_imported_fields_survive_unrelated_edits(application, records, monkeypatch):
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[2]))
    long_text = "Тест" * 60 + " конец"
    car = records.save_vehicle({"model": long_text, "contact_name": long_text})
    contact = records.vehicle(car)["contact_id"]
    vehicle = VehicleDialog(records, car)
    vehicle.notes.setPlainText("Правка только описания")
    vehicle.save_button.click()
    persisted = Records(records.path).vehicle(car)
    assert persisted["model"] == persisted["contact_name"] == long_text
    assert persisted["contact_id"] == contact
    assert persisted["notes"] == "Правка только описания"
    client = CustomerDialog(records, contact)
    client.phone.setText("000")
    client.save_button.click()
    assert records.vehicle(car)["contact_name"] == long_text
    assert records.vehicle(car)["phone"] == "000"
    assert len(records.contacts()) == 1 and not warnings


def test_overlong_year_is_not_cut_to_valid_value(application, records, monkeypatch):
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[2]))
    vehicle = VehicleDialog(records)
    vehicle.fields["make"].setText("Марка")
    vehicle.fields["year"].setText("20259")
    vehicle.save_button.click()
    assert warnings and records.vehicles() == []
    close_clean(vehicle)


def test_invalid_repair_then_repeated_save_preserves_long_text(application, records, monkeypatch):
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[2]))
    car = records.save_vehicle({"plate": "Тест", "notes": "Текст\n" * 200})
    card = VehicleCard(records, car)
    card.show()
    application.processEvents()
    assert card.summary_area.verticalScrollBar().maximum() > 0
    assert card.add_repair_button.isVisible()
    card.close()
    editor = RepairDialog(records, car)
    editor.show()
    text = "Осмотр №1 <узел> & проверка.\n" * 1500 + "Конец"
    editor.description.setPlainText(text)
    for km, amount in (("-1", ""), ("100000001", ""), ("123", "1000000000"), ("1", "-0,01")):
        editor.mileage.setText(km)
        editor.amount.setText(amount)
        editor.save_button.click()
        assert records.repairs(car) == [] and editor.isVisible()
    assert len(warnings) == 4
    editor.mileage.setText("100000000")
    editor.amount.setText("999999999,99")
    for _ in range(4):
        editor.save_button.click()
    (repair,) = Records(records.path).repairs(car)
    assert repair["description"] == text
    assert repair["km"] == 100_000_000 and repair["amount_kopecks"] == 99_999_999_999


@pytest.mark.parametrize("kind", ["appointment", "plan", "call"])
def test_repeated_save_signals_produce_one_row(application, records, monkeypatch, kind):
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
    car = records.save_vehicle({"model": "Демо"})
    service = Maintenance(records.path)
    day = QDate.currentDate()
    if kind == "appointment":
        dialog = AppointmentDialog(records, day, None, vehicle_id=car)
        button = next(b for b in dialog.findChildren(QPushButton) if b.text() == "Сохранить")
    elif kind == "plan":
        dialog = PlanDialog(service, car)
        dialog.fields["months"].setText("1")
        dialog.fields["title"].setText("Учебный план")
        button = dialog.save_button
    else:
        service.save_plan(car, {"title": "Проверка", "months": 1})
        task = service.tasks()[0]
        dialog = CallResultDialog(service, task)
        button = dialog.save_button
    dialog.show()
    for _ in range(4):
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    assert dialog.result() == QDialog.DialogCode.Accepted
    if kind == "appointment":
        assert len(dialog.service.for_day(day.toPython())) == 1
    elif kind == "plan":
        assert len(service.plans()) == 1
    else:
        assert len(service.attempts(task["id"])) == 1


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
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.No)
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
