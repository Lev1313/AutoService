import os
import subprocess
import sys

from PySide6.QtCore import Qt
from PySide6.QtGui import QPalette
from PySide6.QtTest import QTest

from app.bootstrap import create_window
from app.services.paths import data_directory, database_path
from app.ui.main_window import SECTIONS


def test_imports_have_no_filesystem_side_effects(tmp_path):
    environment = os.environ.copy()
    environment["LOCALAPPDATA"] = str(tmp_path)
    result = subprocess.run(
        [sys.executable, "-c", "import main; import app.bootstrap; import app.ui.main_window"],
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert list(tmp_path.iterdir()) == []


def test_user_data_path(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert data_directory() == tmp_path / "AutoService"
    assert database_path() == tmp_path / "AutoService" / "autoservice.sqlite3"
    assert not data_directory().exists()


def test_refresh_calls_keeps_selected_task_or_clears_actions(application, tmp_path):
    window = create_window(tmp_path / "calls.sqlite3")
    page = window.calls_page
    for name in ("Первый", "Второй", "Третий"):
        car = window.records.save_vehicle({"make": name})
        page.service.save_plan(car, {"months": 6, "title": name, "baseline_date": "2026-01-31"})
    page.filter.setCurrentIndex(page.filter.findData("all"))
    page.table.selectRow(1)
    selected_id = page.selected_task()["id"]
    page.service.record_call(page.rows[0]["id"], "contacted")
    page.refresh()
    assert page.selected_task()["id"] == selected_id
    page.service.record_call(selected_id, "contacted")
    page.refresh()
    assert len(page.rows) == 1 and page.selected_task() is None
    assert not page.appointment_button.isEnabled()
    page.refresh()
    assert not page.open_button.isEnabled()
    page.table.selectRow(0)
    assert page.appointment_button.isEnabled()
    window.close()


def test_appearance_switch_persists_for_the_same_database(application, tmp_path):
    path = tmp_path / "test.sqlite3"
    window = create_window(path)
    light = application.palette().color(QPalette.ColorRole.Window)
    window.theme_select.setCurrentIndex(window.theme_select.findData("dark"))
    dark = application.palette().color(QPalette.ColorRole.Window)
    assert dark.lightness() < light.lightness()
    assert application.property("appearanceTheme") == "dark"
    window.close()

    reopened = create_window(path)
    try:
        assert reopened.theme_select.currentData() == "dark"
        assert application.palette().color(QPalette.ColorRole.Window) == dark
        reopened.theme_select.setCurrentIndex(reopened.theme_select.findData("light"))
        assert application.palette().color(QPalette.ColorRole.Window) == light
    finally:
        reopened.close()


def test_window_and_navigation(application, tmp_path):
    window = create_window(tmp_path / "test.sqlite3")
    try:
        window.show()
        application.processEvents()
        assert window.isVisible()
        assert window.pages.currentWidget() is window.vehicles_page
        assert window.navigation.count() == len(SECTIONS)
        for index in range(len(SECTIONS)):
            window.navigation.setCurrentRow(index)
            application.processEvents()
            assert window.pages.currentIndex() == index
        window.navigation.setFocus()
        QTest.keyClick(window.navigation, Qt.Key.Key_Home)
        assert window.pages.currentWidget() is window.vehicles_page
        QTest.keyClick(window.navigation, Qt.Key.Key_Down)
        assert window.pages.currentIndex() == 1
        assert window.pages.currentWidget() is window.unfinished_repairs_page
        assert window.navigation.currentItem().text() == "Незавершённые ремонты"
        QTest.keyClick(window.navigation, Qt.Key.Key_Down)
        assert window.pages.currentWidget() is window.customers_page
        assert window.navigation.currentItem().text() == "Клиенты"
        window.focus_search()
        assert window.pages.currentWidget() is window.customers_page
        assert window.customers_page.search.hasFocus()
        window.navigation.setCurrentRow(0)
        window.focus_search()
        assert window.pages.currentWidget() is window.vehicles_page
        table = window.vehicles_page.table
        assert table.rowCount() == 0
        window.records.save_vehicle({"make": "Лада", "plate": "ТЕСТ 123"})
        window.vehicles_page.refresh()
        assert table.rowCount() == 1
        assert table.item(0, 0).text() == "Лада"
        window.vehicles_page.search.setText("тест123")
        assert table.rowCount() == 1
        window.vehicles_page.search.setText("Несуществующий")
        assert table.rowCount() == 0
    finally:
        window.close()


def test_unfinished_repairs_open_and_refresh_on_completion(application, tmp_path):
    window = create_window(tmp_path / "test.sqlite3")
    try:
        window.show()
        records = window.records
        car = records.save_vehicle({"make": "Тест Авто", "plate": "ТЕСТ 123"})
        first = records.save_repair(car, {"visit_date": "2026-11-20", "description": "Подвеска"})
        second = records.save_repair(car, {"visit_date": "2026-11-22", "description": "Тормоза"})
        page = window.unfinished_repairs_page
        window.navigation.setCurrentRow(window.pages.indexOf(page))
        assert [row["id"] for row in page.rows] == [second, first]
        page.search.setText("тест123 подвеска")
        assert [row["id"] for row in page.rows] == [first]
        editor = page.open_repair()
        assert not editor.save(completed=True)
        assert editor.isVisible()
        assert "Укажите пробег" in editor.mileage_note.text()
        editor.mileage.setText("0")
        assert editor.save(completed=True)
        assert page.rows == []
        page.search.clear()
        assert [row["id"] for row in page.rows] == [second]
        assert next(row for row in records.repairs(car) if row["id"] == first)["km"] == 0
    finally:
        window.close()
