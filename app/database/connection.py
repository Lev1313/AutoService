"""Версионированная SQLite с резервной копией перед обновлением."""

import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from secrets import token_hex
from shutil import copy2
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import uuid4

SCHEMA_VERSION = 11
BACKUP_LOCK_TIMEOUT = 5
SCHEMA_V2 = (
    """CREATE TABLE contacts (id INTEGER PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '', phone TEXT NOT NULL DEFAULT '')""",
    """CREATE TABLE vehicles (id INTEGER PRIMARY KEY, make TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '', plate TEXT NOT NULL DEFAULT '', vin TEXT NOT NULL DEFAULT '',
    year INTEGER, notes TEXT NOT NULL DEFAULT '', contact_id INTEGER REFERENCES contacts(id),
    archived INTEGER NOT NULL DEFAULT 0 CHECK(archived IN (0, 1)))""",
    """CREATE TABLE vehicle_contacts (id INTEGER PRIMARY KEY,
    vehicle_id INTEGER NOT NULL REFERENCES vehicles(id), contact_id INTEGER REFERENCES contacts(id),
    changed_at TEXT NOT NULL)""",
    """CREATE TABLE repairs (id INTEGER PRIMARY KEY,
    vehicle_id INTEGER NOT NULL REFERENCES vehicles(id), visit_date TEXT,
    description TEXT NOT NULL DEFAULT '',
    amount_kopecks INTEGER CHECK(amount_kopecks IS NULL OR amount_kopecks >= 0),
    completed INTEGER NOT NULL DEFAULT 0 CHECK(completed IN (0, 1)))""",
    """CREATE TABLE odometer_readings (id INTEGER PRIMARY KEY,
    vehicle_id INTEGER NOT NULL REFERENCES vehicles(id),
    repair_id INTEGER UNIQUE REFERENCES repairs(id),
    recorded_on TEXT NOT NULL, km INTEGER NOT NULL CHECK(km >= 0),
    source TEXT NOT NULL DEFAULT 'repair',
    verified INTEGER NOT NULL DEFAULT 1 CHECK(verified IN (0, 1)))""",
    "CREATE INDEX repairs_vehicle_date ON repairs(vehicle_id, visit_date DESC, id DESC)",
    "CREATE INDEX odometer_vehicle_date ON odometer_readings(vehicle_id, recorded_on DESC)",
)

SCHEMA_V3 = (
    """CREATE TABLE maintenance_plans (
    id INTEGER PRIMARY KEY, vehicle_id INTEGER NOT NULL REFERENCES vehicles(id),
    title TEXT NOT NULL, months INTEGER CHECK(months > 0),
    distance_km INTEGER CHECK(distance_km > 0),
    lead_days INTEGER NOT NULL DEFAULT 0 CHECK(lead_days >= 0),
    annual_km INTEGER CHECK(annual_km > 0), baseline_date TEXT, baseline_km INTEGER,
    cycle_no INTEGER NOT NULL DEFAULT 1, enabled INTEGER NOT NULL DEFAULT 1,
    CHECK(months IS NOT NULL OR distance_km IS NOT NULL))""",
    """CREATE TABLE maintenance_events (
    id INTEGER PRIMARY KEY, plan_id INTEGER NOT NULL REFERENCES maintenance_plans(id),
    performed_on TEXT NOT NULL, km INTEGER CHECK(km >= 0),
    repair_id INTEGER REFERENCES repairs(id), note TEXT NOT NULL DEFAULT '')""",
    """CREATE UNIQUE INDEX maintenance_event_repair ON maintenance_events(plan_id, repair_id)
    WHERE repair_id IS NOT NULL""",
    "ALTER TABLE odometer_readings ADD COLUMN maintenance_event_id INTEGER "
    "REFERENCES maintenance_events(id)",
    "CREATE UNIQUE INDEX odometer_event ON odometer_readings(maintenance_event_id) "
    "WHERE maintenance_event_id IS NOT NULL",
    """CREATE TABLE call_tasks (
    id INTEGER PRIMARY KEY, plan_id INTEGER NOT NULL REFERENCES maintenance_plans(id),
    cycle_no INTEGER NOT NULL, calculated_date TEXT, manual_date TEXT,
    details TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'open'
    CHECK(status IN ('open','contacted','completed','declined')),
    UNIQUE(plan_id, cycle_no))""",
    """CREATE TABLE call_attempts (
    id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES call_tasks(id),
    attempted_at TEXT NOT NULL, outcome TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '', next_date TEXT)""",
    """CREATE TABLE vehicle_call_preferences (
    vehicle_id INTEGER PRIMARY KEY REFERENCES vehicles(id),
    allow_calls INTEGER NOT NULL DEFAULT 1 CHECK(allow_calls IN (0,1)))""",
)

SCHEMA_V4 = (
    """CREATE TABLE document_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)""",
    """CREATE TABLE document_drafts (
    repair_id INTEGER PRIMARY KEY REFERENCES repairs(id), payload TEXT NOT NULL)""",
    """CREATE TABLE documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT, number TEXT NOT NULL UNIQUE,
    repair_id INTEGER NOT NULL REFERENCES repairs(id), created_at TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('simple','detailed')), payload TEXT NOT NULL)""",
    "CREATE INDEX documents_repair ON documents(repair_id, id DESC)",
    """CREATE TABLE document_files (
    document_id INTEGER PRIMARY KEY REFERENCES documents(id),
    content BLOB NOT NULL, sha256 TEXT NOT NULL)""",
)

SCHEMA_V5 = (
    "ALTER TABLE repairs ADD COLUMN origin TEXT NOT NULL DEFAULT 'manual'",
    "ALTER TABLE repairs ADD COLUMN state_known INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE repairs ADD COLUMN undated_km INTEGER CHECK(undated_km >= 0)",
    """CREATE TABLE import_sources (
    id INTEGER PRIMARY KEY, sha256 TEXT NOT NULL UNIQUE, original_bytes BLOB NOT NULL,
    decoded_text TEXT NOT NULL, encoding TEXT NOT NULL, original_name TEXT NOT NULL,
    imported_at TEXT NOT NULL)""",
    """CREATE TABLE import_paths (
    id INTEGER PRIMARY KEY, source_id INTEGER NOT NULL REFERENCES import_sources(id),
    source_path TEXT NOT NULL, UNIQUE(source_id, source_path))""",
    """CREATE TABLE import_fragments (
    id INTEGER PRIMARY KEY, source_id INTEGER NOT NULL REFERENCES import_sources(id),
    start_offset INTEGER NOT NULL, end_offset INTEGER NOT NULL, original_text TEXT NOT NULL,
    reviewed_json TEXT NOT NULL, repair_id INTEGER NOT NULL UNIQUE REFERENCES repairs(id),
    vehicle_id INTEGER NOT NULL REFERENCES vehicles(id), semantic_hash TEXT NOT NULL,
    UNIQUE(source_id, start_offset, end_offset))""",
    "CREATE INDEX import_semantic ON import_fragments(vehicle_id, semantic_hash)",
    """CREATE TABLE import_batches (
    id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, report_json TEXT NOT NULL)""",
)


SCHEMA_V6 = (
    "ALTER TABLE repairs ADD COLUMN carried_km INTEGER CHECK(carried_km >= 0)",
    "ALTER TABLE repairs ADD COLUMN carried_on TEXT",
    "ALTER TABLE repairs ADD COLUMN deleted_at TEXT",
)

SCHEMA_V7 = (
    """CREATE TABLE appointments (
    id INTEGER PRIMARY KEY,
    starts_at TEXT NOT NULL,
    duration_minutes INTEGER CHECK(duration_minutes BETWEEN 1 AND 1440),
    vehicle_id INTEGER REFERENCES vehicles(id),
    contact_text TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'scheduled'
        CHECK(status IN ('scheduled', 'arrived', 'cancelled', 'no_show')),
    repair_id INTEGER UNIQUE REFERENCES repairs(id),
    CHECK(vehicle_id IS NOT NULL OR trim(contact_text) <> ''),
    CHECK(repair_id IS NULL OR (vehicle_id IS NOT NULL AND status = 'arrived')))""",
    "CREATE INDEX appointments_starts_at ON appointments(starts_at)",
)


@contextmanager
def connect(path: Path, *, initialize=False):
    # Только инициализация при запуске может создавать новый файл.
    mode = "rwc" if initialize else "rw"
    connection = sqlite3.connect(
        Path(path).resolve().as_uri() + f"?mode={mode}", uri=True, timeout=5
    )
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        if not initialize:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            identity = connection.execute(
                "SELECT value FROM app_metadata WHERE key='application'"
            ).fetchone()
            if not 1 <= version <= SCHEMA_VERSION or not identity or identity[0] != "AutoService":
                raise sqlite3.DatabaseError("Формат базы изменился. Откройте программу заново.")
            if version < SCHEMA_VERSION:
                # До штатной миграции можно прочитать оригинал PDF, но нельзя писать.
                connection.execute("PRAGMA query_only = ON")
        with connection:
            yield connection
    finally:
        connection.close()


def copy_snapshot(source, target):
    """SQLite backup повторяет BUSY и LOCKED даже после истечения timeout подключения."""
    blocked_since = None

    def check_lock(status, remaining, total):
        nonlocal blocked_since
        if status & 0xFF not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            blocked_since = None
            return
        if blocked_since is None:
            blocked_since = monotonic()
        if monotonic() - blocked_since >= BACKUP_LOCK_TIMEOUT:
            raise sqlite3.OperationalError("База занята. Повторите операцию позже.")

    source.backup(target, progress=check_lock, sleep=0.1)


def backup_database(
    path: Path, destination: Path | None = None, *, safety_only: bool = False
) -> Path:
    """Снимок SQLite; существующие файлы не перезаписываются."""
    path = path.resolve()
    if not path.is_file():
        raise FileNotFoundError("База для резервного копирования не найдена.")
    if destination is None:
        directory = path.parent / "backups"
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        destination = directory / f"autoservice-{stamp}-{uuid4().hex[:8]}.sqlite3"
    if path == destination.resolve():
        raise ValueError("Резервная копия должна находиться в отдельном файле.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("xb"):
        pass
    try:
        with (
            closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0)) as source,
            closing(sqlite3.connect(destination)) as target,
        ):
            copy_snapshot(source, target)
            if target.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise RuntimeError("Проверка резервной копии не пройдена.")
            version = target.execute("PRAGMA user_version").fetchone()[0]
            identity = target.execute(
                "SELECT value FROM app_metadata WHERE key='application'"
            ).fetchone()
            if (
                identity != ("AutoService",)
                or not 1 <= version <= SCHEMA_VERSION
                or (safety_only and version != SCHEMA_VERSION)
            ):
                raise ValueError("Неизвестная или более новая база. Данные не изменены.")
            if version == SCHEMA_VERSION:
                if safety_only:
                    # До замены сохраняем и повреждённые вложения исходной базы.
                    validate_tables(target)
                else:
                    validate_backup_content(target)
    except Exception:
        destination.unlink(missing_ok=True)
        raise
    return destination


def initialize_database(path: Path) -> None:
    path = Path(path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with connect(path, initialize=True) as connection:
        connection.execute("BEGIN IMMEDIATE")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"Схема базы — {version}, эта сборка поддерживает схемы до {SCHEMA_VERSION}. "
                "Откройте базу в более новой версии AutoService."
            )
        if version == 0:
            tables = connection.execute(
                "SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
            ).fetchall()
            if tables:
                raise RuntimeError("Обнаружена база неизвестного формата. Данные не изменены.")
            connection.execute(
                "CREATE TABLE app_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            connection.execute("INSERT INTO app_metadata VALUES ('application', 'AutoService')")
        else:
            identity = connection.execute(
                "SELECT value FROM app_metadata WHERE key = 'application'"
            ).fetchone()
            if identity is None or identity[0] != "AutoService":
                raise RuntimeError("База не распознана как AutoService. Данные не изменены.")
        if 0 < version < SCHEMA_VERSION:
            # BEGIN IMMEDIATE защищает исходный снимок от других писателей.
            backup_database(path)
        if version < 2:
            for statement in SCHEMA_V2:
                connection.execute(statement)
        if version < 3:
            for statement in SCHEMA_V3:
                connection.execute(statement)
        if version < 4:
            for statement in SCHEMA_V4:
                connection.execute(statement)
        if version < 5:
            for statement in SCHEMA_V5:
                connection.execute(statement)
        if version < 6:
            for statement in SCHEMA_V6:
                connection.execute(statement)
        if version < 7:
            for statement in SCHEMA_V7:
                connection.execute(statement)
        if 0 < version < 8:
            connection.create_function("plate_lowercase", 1, str.lower, deterministic=True)
            connection.execute(
                "UPDATE vehicles SET plate = plate_lowercase(plate) "
                "WHERE plate <> plate_lowercase(plate)"
            )
        if 0 < version < 9:
            connection.create_function("vin_uppercase", 1, str.upper, deterministic=True)
            connection.execute(
                "UPDATE vehicles SET vin = vin_uppercase(vin) WHERE vin <> vin_uppercase(vin)"
            )
        if version < 10:
            connection.execute(
                "ALTER TABLE repairs ADD COLUMN recommendations TEXT NOT NULL DEFAULT ''"
            )
            connection.execute(
                "ALTER TABLE repairs ADD COLUMN document_items TEXT NOT NULL DEFAULT '[]'"
            )
            # Совместимость с первой сборкой, которая записывала схему 10.
            connection.execute("""UPDATE repairs SET recommendations=COALESCE(
                (SELECT json_extract(payload,'$.recommendations') FROM document_drafts
                 WHERE repair_id=repairs.id AND json_valid(payload)),
                (SELECT json_extract(payload,'$.recommendations') FROM documents
                 WHERE repair_id=repairs.id AND json_valid(payload) ORDER BY id DESC LIMIT 1),''),
                document_items=COALESCE((SELECT json_extract(payload,'$.items') FROM document_drafts
                WHERE repair_id=repairs.id AND json_valid(payload)),'[]')""")
        # В 0.5.20 редактор документов сохранял новые рекомендации отдельно от ремонта.
        if not connection.execute(
            "SELECT 1 FROM app_metadata WHERE key='repair_notes_synced'"
        ).fetchone():
            if version >= 10:
                connection.execute("""CREATE TEMP TABLE recovered_notes AS
                    SELECT id, COALESCE(
                        (SELECT json_extract(payload,'$.recommendations') FROM document_drafts
                         WHERE repair_id=r.id AND json_valid(payload)),
                        (SELECT CASE WHEN r.recommendations=COALESCE(
                            json_extract(payload,'$.repair.recommendations'),'')
                            THEN json_extract(payload,'$.recommendations') END FROM documents
                         WHERE repair_id=r.id AND json_valid(payload)
                         AND json_extract(payload,'$.layout')='service_sheet'
                         ORDER BY id DESC LIMIT 1)
                    ) AS notes FROM repairs r""")
                changed = """SELECT n.id FROM recovered_notes n JOIN repairs r ON r.id=n.id
                             WHERE n.notes IS NOT NULL AND n.notes<>r.recommendations"""
                if connection.execute(f"SELECT EXISTS({changed})").fetchone()[0]:
                    if version == SCHEMA_VERSION:
                        backup_database(path, safety_only=True)
                    connection.execute("""UPDATE repairs SET recommendations=n.notes
                        FROM recovered_notes n WHERE n.id=repairs.id AND n.notes IS NOT NULL
                        AND n.notes<>repairs.recommendations""")
            connection.execute("INSERT INTO app_metadata VALUES ('repair_notes_synced','1')")
        if version < 11:
            connection.execute("""CREATE TABLE document_copies (
                id INTEGER PRIMARY KEY, document_id INTEGER NOT NULL REFERENCES documents(id),
                revision INTEGER NOT NULL CHECK(revision > 0), created_at TEXT NOT NULL,
                manual_sheet TEXT NOT NULL, content BLOB NOT NULL, sha256 TEXT NOT NULL,
                UNIQUE(document_id, revision))""")
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        validate_tables(connection)


def validate_tables(connection):
    for statement in (
        "SELECT id, make, model, plate, vin, year, notes, contact_id, archived FROM vehicles",
        "SELECT id, name, phone FROM contacts",
        "SELECT id, vehicle_id, contact_id, changed_at FROM vehicle_contacts",
        "SELECT id, vehicle_id, visit_date, description, recommendations, document_items, "
        "amount_kopecks, completed FROM repairs",
        "SELECT id, vehicle_id, repair_id, maintenance_event_id, recorded_on, km, source, verified "
        "FROM odometer_readings",
        "SELECT id, vehicle_id, title, months, distance_km, lead_days, annual_km, "
        "baseline_date, baseline_km, cycle_no, enabled FROM maintenance_plans",
        "SELECT id, plan_id, performed_on, km, repair_id, note FROM maintenance_events",
        "SELECT id, plan_id, cycle_no, calculated_date, manual_date, details, status "
        "FROM call_tasks",
        "SELECT id, task_id, attempted_at, outcome, note, next_date FROM call_attempts",
        "SELECT vehicle_id, allow_calls FROM vehicle_call_preferences",
        "SELECT key, value FROM document_settings",
        "SELECT repair_id, payload FROM document_drafts",
        "SELECT id, number, repair_id, created_at, kind, payload FROM documents",
        "SELECT document_id, content, sha256 FROM document_files",
        "SELECT id, document_id, revision, created_at, manual_sheet, content, sha256 "
        "FROM document_copies",
        "SELECT origin, state_known, undated_km, carried_km, carried_on, deleted_at FROM repairs",
        "SELECT id, sha256, original_bytes, decoded_text, encoding, original_name, imported_at "
        "FROM import_sources",
        "SELECT id, source_id, source_path FROM import_paths",
        "SELECT id, source_id, start_offset, end_offset, original_text, reviewed_json, "
        "repair_id, vehicle_id, semantic_hash FROM import_fragments",
        "SELECT id, created_at, report_json FROM import_batches",
        "SELECT id, starts_at, duration_minutes, vehicle_id, contact_text, reason, status, "
        "repair_id FROM appointments",
    ):
        connection.execute(statement)


class DatabaseRecoveryRequired(RuntimeError):
    """Рабочий файл есть, но открыть базу безопасно нельзя."""


def check_database_at_startup(path: Path) -> None:
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return
    if size == 0:
        raise DatabaseRecoveryRequired("Файл рабочей базы имеет размер 0 байт.")
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
            if connection.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
                raise DatabaseRecoveryRequired("Рабочая база повреждена.")
    except sqlite3.DatabaseError as error:
        code = error.sqlite_errorcode
        if code in (sqlite3.SQLITE_READONLY_ROLLBACK, sqlite3.SQLITE_READONLY_RECOVERY):
            # Штатный откат журнала выполнит SQLite при обычном открытии базы.
            return
        if (code & 0xFF) in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            raise DatabaseRecoveryRequired("Рабочая база повреждена.") from error
        raise


def validate_backup_content(connection):
    validate_tables(connection)
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError("В копии обнаружены повреждённые связи записей.")
    # Внешние ключи проверяют существование записей, но не совпадение их машин.
    mismatch = connection.execute(
        """SELECT 1 FROM (
            SELECT vehicle_id, repair_id FROM odometer_readings
            UNION ALL SELECT vehicle_id, repair_id FROM appointments
            UNION ALL SELECT vehicle_id, repair_id FROM import_fragments
            UNION ALL SELECT p.vehicle_id, e.repair_id FROM maintenance_events e
                      JOIN maintenance_plans p ON p.id=e.plan_id
        ) link JOIN repairs r ON r.id=link.repair_id WHERE link.vehicle_id IS NOT r.vehicle_id
        UNION ALL
        SELECT 1 FROM odometer_readings o JOIN maintenance_events e ON e.id=o.maintenance_event_id
        JOIN maintenance_plans p ON p.id=e.plan_id WHERE o.vehicle_id IS NOT p.vehicle_id
        LIMIT 1"""
    ).fetchone()
    if mismatch:
        raise ValueError("В копии связаны записи разных автомобилей. Проверьте источник.")
    for number, content, digest in connection.execute(
        """SELECT d.number, f.content, f.sha256 FROM documents d
        LEFT JOIN document_files f ON f.document_id = d.id ORDER BY d.id"""
    ):
        if content is None:
            raise ValueError(f"В копии отсутствует PDF документа {number}.")
        if not isinstance(content, bytes) or sha256(content).hexdigest() != digest:
            raise ValueError(f"В копии повреждён PDF документа {number}.")
    for number, revision, content, digest in connection.execute(
        """SELECT d.number, c.revision, c.content, c.sha256 FROM document_copies c
           JOIN documents d ON d.id=c.document_id"""
    ):
        if not isinstance(content, bytes) or sha256(content).hexdigest() != digest:
            raise ValueError(f"В копии повреждён PDF документа {number} · копия {revision}.")
    for source_id, name, content, digest in connection.execute(
        "SELECT id, original_name, original_bytes, sha256 FROM import_sources ORDER BY id"
    ):
        if not isinstance(content, bytes) or sha256(content).hexdigest() != digest:
            raise ValueError(f"В копии повреждён исходный TXT №{source_id} ({name}).")


def prepare_restore(path: Path, source_path: Path, prepared: Path) -> None:
    if path == source_path or (
        path.exists() and source_path.exists() and path.samefile(source_path)
    ):
        raise ValueError("Выберите отдельный файл резервной копии.")
    try:
        with closing(sqlite3.connect(source_path.as_uri() + "?mode=ro", uri=True)) as source:
            source.execute("BEGIN")
            if source.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise ValueError("Повреждённая резервная копия.")
            identity = source.execute(
                "SELECT value FROM app_metadata WHERE key='application'"
            ).fetchone()
            version = source.execute("PRAGMA user_version").fetchone()[0]
            if identity != ("AutoService",) or not 1 <= version <= SCHEMA_VERSION:
                raise ValueError("Нужна совместимая резервная копия AutoService.")
            with closing(sqlite3.connect(prepared)) as staged:
                copy_snapshot(source, staged)
        if version < SCHEMA_VERSION:
            initialize_database(prepared)
        with closing(sqlite3.connect(prepared)) as staged:
            validate_backup_content(staged)
            # Серия меняется в подготовленной базе до её установки обоими способами.
            with staged:
                staged.execute(
                    "INSERT OR REPLACE INTO app_metadata(key,value) VALUES ('document_series',?)",
                    (token_hex(6).upper(),),
                )
    except sqlite3.Error as error:
        raise ValueError(f"Не удалось проверить резервную копию: {error}") from error


def restore_database(path: Path, source_path: Path) -> Path:
    """Проверить копию, сохранить текущую базу и восстановить снимок."""
    path, source_path = path.resolve(), source_path.resolve()
    with TemporaryDirectory(prefix="restore-preview-", dir=path.parent) as directory:
        prepared = Path(directory) / "prepared.sqlite3"
        prepare_restore(path, source_path, prepared)
        safety_copy = backup_database(path, safety_only=True)
        with (
            closing(sqlite3.connect(prepared)) as source,
            closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=0)) as target,
        ):
            copy_snapshot(source, target)
    return safety_copy


def recover_database(path: Path, source_path: Path) -> Path:
    """Восстановить нечитаемую базу с побайтным сохранением исходных файлов."""
    path, source_path = path.resolve(), source_path.resolve()
    try:
        check_database_at_startup(path)
    except DatabaseRecoveryRequired:
        pass
    else:
        raise ValueError("Для аварийного восстановления нужен повреждённый или пустой файл базы.")
    with TemporaryDirectory(prefix="recovery-stage-", dir=path.parent) as directory:
        stage = Path(directory)
        prepared = stage / "prepared.sqlite3"
        prepare_restore(path, source_path, prepared)
        archive = path.parent / "backups" / f"damaged-{uuid4().hex}"
        archive.mkdir(parents=True)
        sidecars = [
            file
            for suffix in ("-journal", "-wal", "-shm")
            if (file := path.with_name(path.name + suffix)).exists()
        ]
        for file in (path, *sidecars):
            copy2(file, archive / file.name)
        moved = []
        try:
            for file in sidecars:
                saved = file.replace(stage / file.name)
                moved.append((saved, file))
            prepared.replace(path)
        except OSError:
            for saved, original in reversed(moved):
                saved.replace(original)
            raise
    return archive / path.name
