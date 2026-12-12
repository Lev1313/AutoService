import json
import os
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest

from app.bootstrap import acquire_data_lock
from app.database.connection import check_database_at_startup, connect, initialize_database
from app.diagnostics import command
from app.services.documents import Documents
from app.services.records import Records
from app.version import VERSION


def test_only_one_normal_instance_can_use_data_directory(tmp_path):
    path = tmp_path / "data" / "autoservice.sqlite3"
    lock = acquire_data_lock(path)
    try:
        with pytest.raises(RuntimeError, match="уже открыт"):
            acquire_data_lock(path)
    finally:
        lock.unlock()
    reopened = acquire_data_lock(path)
    reopened.unlock()


def test_second_process_and_forced_exit_with_uncommitted_repair(tmp_path):
    profile = tmp_path.resolve()
    path = profile / "AutoService" / "autoservice.sqlite3"
    ready = profile / "ready"
    environment = dict(os.environ, LOCALAPPDATA=str(profile), QT_QPA_PLATFORM="offscreen")
    child = """
import sys, time
from pathlib import Path
from PySide6.QtCore import QTimer
from app.bootstrap import create_application, run
from app.database.connection import connect
from app.services.documents import Documents
from app.services.paths import database_path
from app.services.records import Records

def interrupted_save():
    path = database_path()
    records = Records(path)
    car = records.save_vehicle({"plate": "TEST"})
    repair = records.save_repair(car, {"visit_date": "2026-01-01", "km": 100})
    Documents(path).save_draft(repair, {"description": "saved", "items": []})
    with connect(path) as db:
        db.execute("PRAGMA cache_size=2")
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE repairs SET description=?", ("x" * 1000000,))
        db.execute("DELETE FROM odometer_readings")
        db.execute("DELETE FROM document_drafts")
        Path(sys.argv[1]).touch()
        time.sleep(60)

app = create_application([])
QTimer.singleShot(0, interrupted_save)
sys.exit(run())
"""
    with subprocess.Popen([sys.executable, "-c", child, str(ready)], env=environment) as process:
        try:
            deadline = time.monotonic() + 30
            while not ready.exists() and time.monotonic() < deadline and process.poll() is None:
                time.sleep(0.05)
            assert ready.exists() and path.with_name(path.name + "-journal").exists()
            second = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "from app import bootstrap as b; "
                    "b.show_start_error=lambda path, error: print(type(error).__name__); "
                    "raise SystemExit(b.run())",
                ],
                env=environment,
                capture_output=True,
                timeout=15,
                check=False,
            )
            assert second.returncode == 1 and second.stdout.strip() == b"RuntimeError"
        finally:
            process.kill()
    lock = acquire_data_lock(path)
    try:
        check_database_at_startup(path)
        initialize_database(path)
        records = Records(path)
        (car,) = records.vehicles()
        (repair,) = records.repairs(car["id"])
        assert repair["description"] == "saved" and repair["km"] == 100
        assert Documents(path).draft(repair["id"])["description"] == "saved"
        with connect(path) as db:
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert not db.execute("PRAGMA foreign_key_check").fetchall()
    finally:
        lock.unlock()


def test_release_version_and_safe_diagnostics(tmp_path):
    project = Path(__file__).resolve().parents[1]
    assert (
        tomllib.loads((project / "pyproject.toml").read_text(encoding="utf-8"))["project"][
            "version"
        ]
        == VERSION
    )
    assert command(["--self-test"]) == 2
    existing = tmp_path / "existing"
    existing.mkdir()
    marker = existing / "do-not-change.txt"
    marker.write_text("unchanged")
    assert command(["--self-test", str(existing)]) == 2
    assert command(["--self-test-reopen", str(existing)]) == 2
    assert marker.read_text() == "unchanged"
    assert list(existing.iterdir()) == [marker]


def test_release_scenario_in_separate_processes(tmp_path):
    root = tmp_path / "release-check"
    for option in ("--self-test", "--self-test-reopen"):
        result = subprocess.run(
            [sys.executable, "main.py", option, str(root)],
            capture_output=True,
            timeout=60,
            check=False,
        )
        report = root / "release-check.json"
        assert result.returncode == 0, (result.stderr, report.read_text(encoding="utf-8"))
    report = json.loads((root / "release-check.json").read_text(encoding="utf-8"))
    assert report["stage"] == "passed"
    assert not report["frozen"]
    assert (root / "printed.pdf").stat().st_size > 1000
