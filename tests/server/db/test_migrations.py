import hashlib
import shutil
import sqlite3
from collections.abc import Generator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import MetaData, create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

from supernote.server.config import ServerConfig
from supernote.server.db.base import Base
from supernote.server.db.migrations import run_migrations
from supernote.server.utils.paths import get_ai_summaries_group_id, get_summary_id
from tests.server.db.models.test_init import (
    INTERNAL_TABLES_ALLOWLIST,
    assert_metadata_user_id_conformance,
)

pytestmark = pytest.mark.filterwarnings("error::sqlalchemy.exc.SAWarning")


def _build_alembic_config() -> Config:
    """Create a fresh Alembic Config pointing at ``supernote/alembic.ini``."""
    base_dir = Path(__file__).parent.parent.parent.parent
    ini_path = base_dir / "supernote" / "alembic.ini"
    if not ini_path.exists():
        pytest.fail(f"Could not find alembic.ini at {ini_path}")

    cfg = Config(str(ini_path))
    # Skip logging.config.fileConfig() in alembic/env.py on every test migration run.
    cfg.set_main_option("skip_logging_config", "true")
    return cfg


@pytest.fixture(scope="module", autouse=True)
def _fast_sqlite_pragmas() -> Generator[None]:
    """Disable fsyncs and keep temp tables in RAM for ephemeral migration test DBs."""

    def _on_connect(dbapi_conn: object, _connection_record: object) -> None:
        if isinstance(dbapi_conn, sqlite3.Connection):
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA synchronous=OFF")
            cursor.execute("PRAGMA temp_store=MEMORY")
            cursor.close()

    event.listen(Engine, "connect", _on_connect)
    try:
        yield
    finally:
        event.remove(Engine, "connect", _on_connect)


@pytest.fixture
def alembic_config() -> Config:
    """Return the alembic config object."""
    return _build_alembic_config()


@pytest.fixture(scope="module")
def _migrated_db_template(
    tmp_path_factory: pytest.TempPathFactory,
    _fast_sqlite_pragmas: None,
) -> Path:
    """Migrate the v1 golden fixture to head once per module for fast per-test copies."""
    fixture_path = Path("tests/fixtures/db_v1.sqlite").absolute()
    if not fixture_path.exists():
        pytest.fail(f"Fixture not found: {fixture_path}")

    db_dir = tmp_path_factory.mktemp("migrated_db_template").resolve()
    db_path = db_dir / "supernote.db"
    shutil.copy(fixture_path, db_path)

    cfg = _build_alembic_config()
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    command.upgrade(cfg, "head")
    return db_path


@pytest.fixture
def migrated_db(tmp_path: Path, _migrated_db_template: Path) -> str:
    """Copy the module-migrated golden DB to ``tmp_path`` and return its sync URL."""
    db_path = tmp_path.resolve() / "supernote.db"
    shutil.copy(_migrated_db_template, db_path)
    return f"sqlite:///{db_path}"


def test_migration_upgrades_successfully(migrated_db: str) -> None:
    """Verify that we can upgrade the v1 database to head."""
    # If the fixture setup passed, the upgrade command succeeded.
    # Now let's verify we can connect and query the DB.

    engine = create_engine(migrated_db)
    with engine.connect() as conn:
        # Check if the 'alembic_version' table exists and has the head revision
        result = conn.execute(text("SELECT version_num FROM alembic_version"))
        version = result.scalar()
        assert version == "f5e6f7a8b9c0"

        # Check if a known table exists (e.g. users)
        result = conn.execute(text("SELECT count(*) FROM users"))
        count = result.scalar()
        assert count is not None
        assert count >= 0

    engine.dispose()


def test_migrated_db_schema_user_id_conformance(migrated_db: str) -> None:
    """Verify that the v1 database upgraded through all migrations conforms to user_id scoping rules."""
    engine = create_engine(migrated_db)
    reflected = MetaData()
    reflected.reflect(bind=engine)
    engine.dispose()

    reflected_app_tables = set(reflected.tables) - INTERNAL_TABLES_ALLOWLIST
    assert reflected_app_tables == set(Base.metadata.tables)
    assert_metadata_user_id_conformance(reflected)


def test_summary_backfill_migration(migrated_db: str) -> None:
    """Verify that summary md5_hash, creation_time, and last_modified_time are backfilled by Alembic."""
    engine = create_engine(migrated_db)
    with engine.connect() as conn:
        # Verify items from db_v1_populated.sqlite were backfilled by Alembic upgrade head
        result = conn.execute(
            text(
                "SELECT id, content, creation_time, last_modified_time, md5_hash FROM f_summary"
            )
        )
        rows = result.fetchall()
        for row in rows:
            content, creation_time, last_modified_time, md5_hash = (
                row[1],
                row[2],
                row[3],
                row[4],
            )
            assert creation_time is not None
            assert last_modified_time is not None
            if content and md5_hash:
                assert md5_hash == hashlib.md5(content.encode("utf-8")).hexdigest()

    engine.dispose()


def test_summary_api_fixture_migration_backfill(
    tmp_path: Path, alembic_config: Config
) -> None:
    """Verify that Alembic upgrade head backfills the API-generated legacy fixture."""
    fixture_path = Path("tests/fixtures/db_v1_summary_api.sqlite").absolute()
    db_path = tmp_path / "summary_api_migrated.db"
    shutil.copy(fixture_path, db_path)

    migration_db_url = f"sqlite:///{db_path}"
    alembic_config.set_main_option("sqlalchemy.url", migration_db_url)
    command.upgrade(alembic_config, "head")

    engine = create_engine(migration_db_url)
    with engine.connect() as conn:
        result = conn.execute(
            text(
                "SELECT id, content, creation_time, last_modified_time, md5_hash FROM f_summary"
            )
        )
        rows = result.fetchall()
        assert len(rows) >= 1
        for row in rows:
            content, creation_time, last_modified_time, md5_hash = (
                row[1],
                row[2],
                row[3],
                row[4],
            )
            assert creation_time is not None
            assert last_modified_time is not None
            assert md5_hash == hashlib.md5(content.encode("utf-8")).hexdigest()

    engine.dispose()


def test_orphaned_v0_20_0_migration_self_healing(tmp_path: Path) -> None:
    """Verify that a v0.20.0 database stamped with orphaned revision c9a8b7c6d5e4 heals and upgrades to head."""
    fixture_path = Path("tests/fixtures/db_v0_20_0_schedule.sqlite").absolute()
    db_path = tmp_path / "v0_20_0_healed.db"
    shutil.copy(fixture_path, db_path)

    migration_db_url = f"sqlite:///{db_path}"
    run_migrations(migration_db_url, "head")

    engine = create_engine(migration_db_url)
    with engine.connect() as conn:
        version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
        assert version == "f5e6f7a8b9c0"

        # Verify task columns and types
        tasks = conn.execute(
            text(
                "SELECT task_id, task_list_id, title, status FROM t_schedule_task ORDER BY task_id"
            )
        ).fetchall()
        assert len(tasks) == 3
        for row in tasks:
            assert isinstance(row[0], str)
            assert isinstance(row[1], str)

        titles = [row[2] for row in tasks]
        assert "Buy Milk Before Upgrade" in titles
        assert "Schedule Dentist Appointment" in titles
        assert "Task Created in v0.20.0" in titles

        # Verify group columns and types
        groups = conn.execute(
            text("SELECT task_list_id, title FROM t_schedule_task_group")
        ).fetchall()
        assert len(groups) >= 1
        assert isinstance(groups[0][0], str)

    engine.dispose()


def test_unify_schedule_ids_as_string_migration(
    tmp_path: Path, alembic_config: Config
) -> None:
    """Verify migration d4e5f6a7b8c9 backfills client string IDs into task_id and task_list_id and drops client_* columns."""
    db_path = tmp_path / "schedule_string_ids.db"
    shutil.copy(Path("tests/fixtures/db_v1.sqlite").absolute(), db_path)
    url = f"sqlite:///{db_path}"
    alembic_config.set_main_option("sqlalchemy.url", url)
    command.upgrade(alembic_config, "c1d2e3f4a5b6")

    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO t_schedule_task_group (task_list_id, client_task_list_id, user_id, title, create_time) "
                "VALUES (100, 'uuid-group-1', 1, 'Client Group', 1000), "
                "       (200, NULL, 1, 'Server Group', 2000)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO t_schedule_task "
                "(task_id, client_task_id, task_list_id, client_task_list_id, user_id, title, status, is_reminder_on, create_time, update_time) "
                "VALUES "
                "(1001, 'uuid-task-1', 100, NULL, 1, 'Task linked by int id to client group', 'needsAction', 0, 1000, 1000), "
                "(1002, NULL, 0, 'uuid-group-1', 1, 'Task linked by client group id', 'needsAction', 0, 1000, 1000), "
                "(1003, NULL, 200, NULL, 1, 'Task linked to server group', 'needsAction', 0, 1000, 1000)"
            )
        )

    command.upgrade(alembic_config, "d4e5f6a7b8c9")

    with engine.connect() as conn:
        groups = conn.execute(
            text(
                "SELECT task_list_id, title FROM t_schedule_task_group ORDER BY create_time"
            )
        ).fetchall()
        assert [tuple(r) for r in groups] == [
            ("uuid-group-1", "Client Group"),
            ("200", "Server Group"),
        ]

        tasks = conn.execute(
            text(
                "SELECT task_id, task_list_id, title FROM t_schedule_task ORDER BY title"
            )
        ).fetchall()
        assert [tuple(r) for r in tasks] == [
            ("1002", "uuid-group-1", "Task linked by client group id"),
            ("uuid-task-1", "uuid-group-1", "Task linked by int id to client group"),
            ("1003", "200", "Task linked to server group"),
        ]

    command.downgrade(alembic_config, "c1d2e3f4a5b6")
    engine.dispose()


def test_mixed_case_system_roots_are_merged(
    tmp_path: Path, alembic_config: Config
) -> None:
    """Export/Inbox/Screenshot become the firmware's EXPORT/INBOX/SCREENSHOT."""
    db_path = tmp_path / "mixed_case_roots.db"
    shutil.copy(Path("tests/fixtures/db_v1_summary_api.sqlite").absolute(), db_path)
    url = f"sqlite:///{db_path}"
    alembic_config.set_main_option("sqlalchemy.url", url)
    command.upgrade(alembic_config, "68964804740d")

    engine = create_engine(url)

    def add(
        id: int, parent: int, name: str, folder: bool = False, md5: str = ""
    ) -> None:
        conn.execute(
            text(
                "INSERT INTO f_user_file (id, user_id, directory_id, file_name, "
                "is_folder, size, md5, is_active, create_time, update_time) "
                "VALUES (:id, 1, :parent, :name, :folder, 0, :md5, 'Y', 0, 0)"
            ),
            {
                "id": id,
                "parent": parent,
                "name": name,
                "folder": "Y" if folder else "N",
                "md5": md5 or None,
            },
        )

    with engine.begin() as conn:
        rows = conn.execute(
            text(
                "SELECT file_name, id FROM f_user_file "
                "WHERE user_id = 1 AND directory_id = 0"
            )
        ).fetchall()
        roots = {name: id for name, id in rows}
        export = roots["Export"]
        add(9000, 0, "EXPORT", folder=True)
        add(9001, export, "only-old.pdf", md5="a")
        add(9002, export, "same.pdf", md5="b")
        add(9003, 9000, "same.pdf", md5="b")
        add(9004, export, "clash.pdf", md5="c")
        add(9005, 9000, "clash.pdf", md5="d")
        add(9006, export, "Sub", folder=True)
        add(9007, 9006, "x.txt", md5="e")
        add(9008, 9000, "Sub", folder=True)
        add(9009, 9008, "y.txt", md5="f")
        add(9010, 9000, "clash (1).pdf", md5="g")
        add(9011, export, "Sub", md5="h")

    command.upgrade(alembic_config, "head")

    with engine.connect() as conn:

        def active(parent: int) -> dict[str, tuple[int, str | None]]:
            rows = conn.execute(
                text(
                    "SELECT file_name, id, md5 FROM f_user_file WHERE user_id = 1 "
                    "AND directory_id = :parent AND is_active = 'Y'"
                ),
                {"parent": parent},
            ).fetchall()
            return {name: (id, md5) for name, id, md5 in rows}

        root = active(0)
        assert set(root) == {"DOCUMENT", "EXPORT", "INBOX", "NOTE", "SCREENSHOT"}
        # A root folder with no uppercase twin is renamed in place.
        assert root["INBOX"][0] == roots["Inbox"]
        assert root["EXPORT"][0] == 9000

        files = {k: v for k, v in active(9000).items() if k != "Sub"}
        assert files == {
            "only-old.pdf": (9001, "a"),
            "same.pdf": (9003, "b"),
            "same (1).pdf": (9002, "b"),
            "clash.pdf": (9005, "d"),
            "clash (1).pdf": (9010, "g"),
            "clash (2).pdf": (9004, "c"),
        }
        # A file and a folder may share a name, so neither is renamed.
        subs = conn.execute(
            text(
                "SELECT id, is_folder FROM f_user_file WHERE directory_id = 9000 "
                "AND file_name = 'Sub' AND is_active = 'Y' ORDER BY id"
            )
        ).fetchall()
        assert [tuple(r) for r in subs] == [(9008, "Y"), (9011, "N")]
        assert set(active(9008)) == {"x.txt", "y.txt"}

    # Merged folders cannot be split again, so a downgrade leaves them as they are.
    command.downgrade(alembic_config, "68964804740d")
    with engine.connect() as conn:
        assert set(active(0)) == {"DOCUMENT", "EXPORT", "INBOX", "NOTE", "SCREENSHOT"}

    engine.dispose()


def test_mixed_case_system_roots_autorename_when_src_has_numbered_sibling(
    tmp_path: Path, alembic_config: Config
) -> None:
    """Renaming clash.pdf -> clash (1).pdf must not collide with an existing clash (1).pdf in Export."""
    db_path = tmp_path / "mixed_case_src_numbered.db"
    shutil.copy(Path("tests/fixtures/db_v1_summary_api.sqlite").absolute(), db_path)
    url = f"sqlite:///{db_path}"
    alembic_config.set_main_option("sqlalchemy.url", url)
    command.upgrade(alembic_config, "68964804740d")

    engine = create_engine(url)

    def add(
        id: int, parent: int, name: str, folder: bool = False, md5: str = ""
    ) -> None:
        conn.execute(
            text(
                "INSERT INTO f_user_file (id, user_id, directory_id, file_name, "
                "is_folder, size, md5, is_active, create_time, update_time) "
                "VALUES (:id, 1, :parent, :name, :folder, 0, :md5, 'Y', 0, 0)"
            ),
            {
                "id": id,
                "parent": parent,
                "name": name,
                "folder": "Y" if folder else "N",
                "md5": md5 or None,
            },
        )

    with engine.begin() as conn:
        rows = conn.execute(
            text(
                "SELECT file_name, id FROM f_user_file "
                "WHERE user_id = 1 AND directory_id = 0"
            )
        ).fetchall()
        roots = {name: id for name, id in rows}
        export = roots["Export"]

        add(9000, 0, "EXPORT", folder=True)
        # Export has clash.pdf (created first) and clash (1).pdf (created second),
        # while EXPORT only has clash.pdf.
        add(9001, export, "clash.pdf", md5="a")
        add(9002, export, "clash (1).pdf", md5="b")
        add(9003, 9000, "clash.pdf", md5="c")

    command.upgrade(alembic_config, "head")

    with engine.connect() as conn:
        active_rows = conn.execute(
            text(
                "SELECT file_name, id, md5 FROM f_user_file WHERE user_id = 1 "
                "AND directory_id = 9000 AND is_active = 'Y' ORDER BY id"
            )
        ).fetchall()
        names = [r.file_name for r in active_rows]
        assert len(names) == len(set(names)), (
            f"Duplicate active filenames in EXPORT: {names}"
        )
        assert {r.file_name: (r.id, r.md5) for r in active_rows} == {
            "clash.pdf": (9003, "c"),
            "clash (1).pdf": (9002, "b"),
            "clash (2).pdf": (9001, "a"),
        }

    engine.dispose()


def test_mixed_case_system_roots_deletes_retired_folders_and_reparents_recycled(
    tmp_path: Path, alembic_config: Config
) -> None:
    """Merging roots deletes emptied folders, preserves all files, and reparents recycled items."""
    db_path = tmp_path / "mixed_case_dependents.db"
    shutil.copy(Path("tests/fixtures/db_v1_summary_api.sqlite").absolute(), db_path)
    url = f"sqlite:///{db_path}"
    alembic_config.set_main_option("sqlalchemy.url", url)
    command.upgrade(alembic_config, "68964804740d")

    engine = create_engine(url)

    with engine.begin() as conn:
        rows = conn.execute(
            text(
                "SELECT file_name, id FROM f_user_file "
                "WHERE user_id = 1 AND directory_id = 0"
            )
        ).fetchall()
        roots = {name: id for name, id in rows}
        export = roots["Export"]

        conn.execute(
            text(
                "INSERT INTO f_user_file (id, user_id, directory_id, file_name, "
                "is_folder, size, md5, storage_key, is_active, create_time, update_time) "
                "VALUES "
                "(9000, 1, 0, 'EXPORT', 'Y', 0, NULL, NULL, 'Y', 0, 0), "
                "(9002, 1, :export, 'same.note', 'N', 100, 'b', 'blobs/b', 'Y', 0, 0), "
                "(9003, 1, 9000, 'same.note', 'N', 100, 'b', 'blobs/b', 'Y', 0, 0), "
                "(9015, 1, :export, 'recycled.pdf', 'N', 50, 'r', 'blobs/r', 'N', 0, 0)"
            ),
            {"export": export},
        )
        conn.execute(
            text(
                "INSERT INTO f_recycle_file (id, user_id, file_id, file_name, size, is_folder, delete_time) "
                "VALUES (5001, 1, 9015, 'recycled.pdf', 50, 'N', 0)"
            )
        )

    command.upgrade(alembic_config, "head")

    with engine.connect() as conn:
        # 1. Emptied mixed-case folder (export) is hard-deleted, leaving no zombie inactive folder.
        retired_export = conn.execute(
            text("SELECT id FROM f_user_file WHERE id = :export"),
            {"export": export},
        ).scalar()
        assert retired_export is None

        # 2. Both files are kept active in EXPORT (9000) via autorename; no file is deleted.
        active_files = conn.execute(
            text(
                "SELECT file_name, id FROM f_user_file WHERE user_id = 1 "
                "AND directory_id = 9000 AND is_active = 'Y'"
            )
        ).fetchall()
        assert {r.file_name: r.id for r in active_files} == {
            "same.note": 9003,
            "same (1).note": 9002,
        }

        # 3. Recycled item from Export is reparented to active EXPORT (9000) so restore works.
        recycled_parent_id = conn.execute(
            text("SELECT directory_id FROM f_user_file WHERE id = 9015")
        ).scalar()
        assert recycled_parent_id == 9000

    engine.dispose()


def test_embedding_model_migration_backfill(
    tmp_path: Path, alembic_config: Config
) -> None:
    """Verify migration c1d2e3f4a5b6 adds embedding_model and backfills from startup ServerConfig."""
    db_path = tmp_path / "embedding_model_backfill.db"
    shutil.copy(Path("tests/fixtures/db_v1.sqlite").absolute(), db_path)
    url = f"sqlite:///{db_path}"
    alembic_config.set_main_option("sqlalchemy.url", url)
    command.upgrade(alembic_config, "b7397248a96b")

    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO f_note_page_content "
                "(id, file_id, page_index, page_id, content_hash, text_content, embedding, create_time, update_time) "
                "VALUES "
                "(9001, 1001, 0, 'p0', 'h0', 'text with embedding', '[0.1, 0.2]', 0, 0), "
                "(9002, 1001, 1, 'p1', 'h1', 'text without embedding', NULL, 0, 0)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO f_system_task "
                "(id, file_id, task_type, key, status, data, retry_count, create_time, update_time) "
                "VALUES "
                "(9101, 1001, 'EMBEDDING_GENERATION', 'page_p0', 'COMPLETED', NULL, 0, 0, 0), "
                "(9102, 1001, 'OCR_EXTRACTION', 'page_p0', 'COMPLETED', NULL, 0, 0, 0)"
            )
        )

    run_migrations(
        url,
        "c1d2e3f4a5b6",
        config=ServerConfig(gemini_embedding_model="fake-embedding-v1"),
    )

    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT page_index, embedding_model FROM f_note_page_content "
                "WHERE file_id = 1001 ORDER BY page_index"
            )
        ).fetchall()
        assert [tuple(r) for r in rows] == [
            (0, "fake-embedding-v1"),
            (1, None),
        ]
        task_rows = conn.execute(
            text(
                "SELECT task_type, data FROM f_system_task "
                "WHERE file_id = 1001 ORDER BY id"
            )
        ).fetchall()
        assert [tuple(r) for r in task_rows] == [
            ("EMBEDDING_GENERATION", "fake-embedding-v1"),
            ("OCR_EXTRACTION", None),
        ]

    command.downgrade(alembic_config, "b7397248a96b")
    engine.dispose()


def test_add_update_time_to_schedule_task_group_migration(
    tmp_path: Path, alembic_config: Config
) -> None:
    """Verify migration e7f8a9b0c1d2 adds update_time and backfills it from create_time."""
    db_path = tmp_path / "group_update_time.db"
    shutil.copy(Path("tests/fixtures/db_v1.sqlite").absolute(), db_path)
    url = f"sqlite:///{db_path}"
    alembic_config.set_main_option("sqlalchemy.url", url)
    command.upgrade(alembic_config, "d4e5f6a7b8c9")

    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO t_schedule_task_group (task_list_id, user_id, title, create_time) "
                "VALUES ('grp-1', 1, 'Work', 1700000012345)"
            )
        )

    command.upgrade(alembic_config, "e7f8a9b0c1d2")

    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT create_time, update_time FROM t_schedule_task_group "
                "WHERE task_list_id = 'grp-1' AND user_id = 1"
            )
        ).fetchone()
        assert row is not None
        assert tuple(row) == (1700000012345, 1700000012345)

    command.downgrade(alembic_config, "d4e5f6a7b8c9")
    engine.dispose()


def test_make_schedule_task_list_id_nullable_migration(
    tmp_path: Path, alembic_config: Config
) -> None:
    """Verify migration f1a2b3c4d5e6 converts '' and '0' task_list_id values to NULL."""
    db_path = tmp_path / "task_list_id_nullable.db"
    shutil.copy(Path("tests/fixtures/db_v1.sqlite").absolute(), db_path)
    url = f"sqlite:///{db_path}"
    alembic_config.set_main_option("sqlalchemy.url", url)
    command.upgrade(alembic_config, "e7f8a9b0c1d2")

    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO t_schedule_task "
                "(task_id, task_list_id, user_id, title, status, is_reminder_on, create_time, update_time) "
                "VALUES "
                "('t1', '0', 1, 'Legacy Inbox', 'needsAction', 0, 1000, 1000), "
                "('t2', '', 1, 'Empty Inbox', 'needsAction', 0, 1000, 1000), "
                "('t3', 'grp-1', 1, 'Grouped', 'needsAction', 0, 1000, 1000)"
            )
        )

    command.upgrade(alembic_config, "f1a2b3c4d5e6")

    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT task_id, task_list_id FROM t_schedule_task "
                "WHERE user_id = 1 ORDER BY task_id"
            )
        ).fetchall()
        assert [tuple(r) for r in rows] == [
            ("t1", None),
            ("t2", None),
            ("t3", "grp-1"),
        ]

    command.downgrade(alembic_config, "e7f8a9b0c1d2")
    with engine.connect() as conn:
        rows_down = conn.execute(
            text(
                "SELECT task_id, task_list_id FROM t_schedule_task "
                "WHERE user_id = 1 ORDER BY task_id"
            )
        ).fetchall()
        assert [tuple(r) for r in rows_down] == [
            ("t1", "0"),
            ("t2", "0"),
            ("t3", "grp-1"),
        ]

    engine.dispose()


def test_scope_summary_unique_identifier_by_user_migration(
    tmp_path: Path, alembic_config: Config
) -> None:
    """Verify migration a2b3c4d5e6f7 scopes f_summary and f_summary_tag unique_identifier and primary key by user_id."""
    db_path = tmp_path / "summary_user_scope.db"
    shutil.copy(Path("tests/fixtures/db_v1.sqlite").absolute(), db_path)
    url = f"sqlite:///{db_path}"
    alembic_config.set_main_option("sqlalchemy.url", url)
    command.upgrade(alembic_config, "a2b3c4d5e6f7")

    engine = create_engine(url)
    with engine.begin() as conn:
        # Two different users can insert rows with the same id and unique_identifier
        conn.execute(
            text(
                "INSERT INTO f_summary "
                "(id, user_id, unique_identifier, is_summary_group, is_deleted, create_time, update_time) "
                "VALUES "
                "(500, 1, 'shared-uuid', 0, 0, 1000, 1000), "
                "(500, 2, 'shared-uuid', 0, 0, 1000, 1000)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO f_summary_tag "
                "(id, user_id, name, unique_identifier, create_time) "
                "VALUES "
                "(600, 1, 'Work', 'shared-tag-uuid', 1000), "
                "(600, 2, 'Work', 'shared-tag-uuid', 1000)"
            )
        )

    with engine.connect() as conn:
        summary_count = conn.execute(
            text(
                "SELECT count(*) FROM f_summary WHERE unique_identifier = 'shared-uuid'"
            )
        ).scalar()
        assert summary_count == 2

        tag_count = conn.execute(
            text(
                "SELECT count(*) FROM f_summary_tag WHERE unique_identifier = 'shared-tag-uuid'"
            )
        ).scalar()
        assert tag_count == 2

    # Clean up user 2's colliding rows before testing downgrade to global uniqueness
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM f_summary WHERE user_id = 2"))
        conn.execute(text("DELETE FROM f_summary_tag WHERE user_id = 2"))

    command.downgrade(alembic_config, "f1a2b3c4d5e6")
    engine.dispose()


def test_seed_sync_initialized_for_existing_users_migration(
    tmp_path: Path, alembic_config: Config
) -> None:
    """Verify migration c3d4e5f6a7b8 seeds sync:initialized:{user_id} only for users with active files."""
    db_path = tmp_path / "seed_sync_initialized.db"
    shutil.copy(Path("tests/fixtures/db_v1.sqlite").absolute(), db_path)
    url = f"sqlite:///{db_path}"
    alembic_config.set_main_option("sqlalchemy.url", url)
    command.upgrade(alembic_config, "a2b3c4d5e6f7")

    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM f_user_file"))
        conn.execute(text("DELETE FROM key_values WHERE key LIKE 'sync:initialized:%'"))
        # User 10 has active files
        # User 20 has only folders
        # User 30 has only inactive files
        conn.execute(
            text(
                "INSERT INTO f_user_file "
                "(id, user_id, directory_id, file_name, is_folder, size, md5, storage_key, is_active, create_time, update_time) "
                "VALUES "
                "(9101, 10, 0, 'NOTE', 'Y', 0, NULL, NULL, 'Y', 0, 0), "
                "(9102, 10, 9101, 'a.note', 'N', 100, 'm1', 'k1', 'Y', 0, 0), "
                "(9103, 10, 9101, 'b.note', 'N', 200, 'm2', 'k2', 'Y', 0, 0), "
                "(9201, 20, 0, 'NOTE', 'Y', 0, NULL, NULL, 'Y', 0, 0), "
                "(9301, 30, 0, 'deleted.note', 'N', 100, 'm3', 'k3', 'N', 0, 0)"
            )
        )

    command.upgrade(alembic_config, "c3d4e5f6a7b8")

    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT key, value, expiry FROM key_values "
                "WHERE key LIKE 'sync:initialized:%' ORDER BY key"
            )
        ).fetchall()
        assert len(rows) == 1
        assert rows[0][0] == "sync:initialized:10"
        assert rows[0][1] == "1"
        assert rows[0][2] > 0

    command.downgrade(alembic_config, "a2b3c4d5e6f7")
    engine.dispose()


def test_reset_legacy_default_user_quota_migration(
    tmp_path: Path, alembic_config: Config
) -> None:
    """Verify migration d5e6f7a8b9c0 resets untouched 10 GiB placeholders to '0' while preserving custom quotas."""
    db_path = tmp_path / "reset_legacy_quota.db"
    shutil.copy(Path("tests/fixtures/db_v1.sqlite").absolute(), db_path)
    url = f"sqlite:///{db_path}"
    alembic_config.set_main_option("sqlalchemy.url", url)
    command.upgrade(alembic_config, "c3d4e5f6a7b8")

    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM users"))
        conn.execute(
            text(
                "INSERT INTO users (id, email, password_md5, is_active, total_capacity, is_admin) "
                "VALUES "
                "(101, 'default@example.com', '098f6bcd4621d373cade4e832627b4f6', 1, '10737418240', 1), "
                "(102, 'custom@example.com', '098f6bcd4621d373cade4e832627b4f6', 1, '53687091200', 0)"
            )
        )

    command.upgrade(alembic_config, "d5e6f7a8b9c0")

    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT email, total_capacity FROM users ORDER BY id")
        ).fetchall()
        assert [tuple(r) for r in rows] == [
            ("default@example.com", "0"),
            ("custom@example.com", "53687091200"),
        ]

    command.downgrade(alembic_config, "c3d4e5f6a7b8")
    with engine.connect() as conn:
        rows_down = conn.execute(
            text("SELECT email, total_capacity FROM users ORDER BY id")
        ).fetchall()
        assert [tuple(r) for r in rows_down] == [
            ("default@example.com", "10737418240"),
            ("custom@example.com", "53687091200"),
        ]

    engine.dispose()


def test_add_note_and_page_metadata_tables_migration(
    tmp_path: Path, alembic_config: Config
) -> None:
    """Verify migration e6f7a8b9c0d1 creates and downgrades f_note_metadata and f_note_page_metadata cleanly."""
    db_path = tmp_path / "note_metadata_tables.db"
    shutil.copy(Path("tests/fixtures/db_v1.sqlite").absolute(), db_path)
    url = f"sqlite:///{db_path}"
    alembic_config.set_main_option("sqlalchemy.url", url)

    command.upgrade(alembic_config, "e6f7a8b9c0d1")

    engine = create_engine(url)
    reflected = MetaData()
    reflected.reflect(bind=engine)
    assert "f_note_metadata" in reflected.tables
    assert "f_note_page_metadata" in reflected.tables
    assert "content_hash" in reflected.tables["f_note_page_metadata"].columns

    command.downgrade(alembic_config, "d5e6f7a8b9c0")
    reflected_down = MetaData()
    reflected_down.reflect(bind=engine)
    assert "f_note_metadata" not in reflected_down.tables
    assert "f_note_page_metadata" not in reflected_down.tables
    engine.dispose()


def test_add_user_event_log_table_migration(
    tmp_path: Path, alembic_config: Config
) -> None:
    """Verify migration f2a3b4c5d6e7 creates f_user_event keyed by (user_id, seq) and downgrades cleanly."""
    db_path = tmp_path / "user_event_log.db"
    shutil.copy(Path("tests/fixtures/db_v1.sqlite").absolute(), db_path)
    url = f"sqlite:///{db_path}"
    alembic_config.set_main_option("sqlalchemy.url", url)

    command.upgrade(alembic_config, "f2a3b4c5d6e7")

    engine = create_engine(url)
    reflected = MetaData()
    reflected.reflect(bind=engine)
    assert "f_user_event" in reflected.tables
    pk_cols = [col.name for col in reflected.tables["f_user_event"].primary_key.columns]
    assert pk_cols == ["user_id", "seq"]

    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO f_user_event "
                "(user_id, seq, timestamp_ms, event_type, actor, entity_type, entity_id, payload) "
                "VALUES (1, 100, 1000, 'file.created', 'user:web', 'file', '10', '{}'), "
                "       (2, 100, 1000, 'file.created', 'user:web', 'file', '20', '{}')"
            )
        )
        count = conn.execute(text("SELECT count(*) FROM f_user_event")).scalar_one()
        assert count == 2

    command.downgrade(alembic_config, "e6f7a8b9c0d1")
    reflected_down = MetaData()
    reflected_down.reflect(bind=engine)
    assert "f_user_event" not in reflected_down.tables

    engine.dispose()


def test_api_keys_table_migration(tmp_path: Path, alembic_config: Config) -> None:
    """Verify migration e8f9a0b1c2d3 creates and drops the api_keys table cleanly."""
    db_path = tmp_path / "api_keys_migration.db"
    shutil.copy(Path("tests/fixtures/db_v1.sqlite").absolute(), db_path)
    url = f"sqlite:///{db_path}"
    alembic_config.set_main_option("sqlalchemy.url", url)
    command.upgrade(alembic_config, "e8f9a0b1c2d3")

    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO users (id, email, password_md5, is_active, total_capacity, is_admin) "
                "VALUES (201, 'keyowner@example.com', '098f6bcd4621d373cade4e832627b4f6', 1, '0', 0)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO api_keys (user_id, id, name, key_prefix, sha256_hash, created_at, last_used_at, expires_at) "
                "VALUES (201, 'key001', 'CLI', 'sn_00001111...', :digest, 1700000000, NULL, 1702592000)"
            ),
            {"digest": "a" * 64},
        )

    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT user_id, id, name, key_prefix, expires_at FROM api_keys WHERE id = 'key001'"
            )
        ).fetchone()
        assert row is not None
        assert tuple(row) == (201, "key001", "CLI", "sn_00001111...", 1702592000)

    command.downgrade(alembic_config, "f2a3b4c5d6e7")
    reflected = MetaData()
    reflected.reflect(bind=engine)
    assert "api_keys" not in reflected.tables
    engine.dispose()


def test_migrate_generated_summaries_preserves_annotations_and_categories(
    tmp_path: Path, alembic_config: Config
) -> None:
    """Verify migration f3b4c5d6e7f8 preserves annotations, custom/Uncategorized placements, and detaches deleted files."""
    db_path = tmp_path / "legacy_summary_edges.db"
    shutil.copy(
        Path("tests/fixtures/db_legacy_generated_summaries.sqlite").absolute(), db_path
    )
    url = f"sqlite:///{db_path}"
    alembic_config.set_main_option("sqlalchemy.url", url)

    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO f_user_file (id, user_id, directory_id, file_name, is_folder, size, is_active, create_time, update_time) VALUES "
                "(8002, 1, 0, 'Custom.note', 'N', 100, 'Y', 100, 100), "
                "(8003, 1, 0, 'Uncat.note', 'N', 100, 'Y', 100, 100), "
                "(8004, 1, 0, 'Recycled.note', 'N', 100, 'N', 100, 100)"
            )
        )
        # Annotate first-sync summary so it survives alongside second-sync winner
        conn.execute(
            text(
                "UPDATE f_summary SET comment_str = 'Keep v1 note' "
                "WHERE unique_identifier = '11111111-aaaa-4bbb-8ccc-000000000001-095.note-summary'"
            )
        )
        conn.execute(
            text(
                "INSERT INTO f_summary (id, user_id, file_id, unique_identifier, parent_unique_identifier, "
                "content, data_source, comment_str, is_summary_group, is_deleted, create_time, update_time) VALUES "
                "(901, 1, 8002, 'cust-summary', '2799b74528407f6aeeeff095f7685e9e', 'c', 'GEMINI', NULL, 0, 0, 100, 100), "
                "(902, 1, 8003, 'uncat-summary', '', 'u', 'GEMINI', NULL, 0, 0, 100, 100), "
                "(903, 1, 8004, 'rec-stale-summary', NULL, 'r1', 'GEMINI', NULL, 0, 0, 100, 100), "
                "(904, 1, 8004, 'rec-kept-summary', NULL, 'r2', 'GEMINI', 'Saved note', 0, 0, 100, 100)"
            )
        )

    command.upgrade(alembic_config, "f3b4c5d6e7f8")
    command.downgrade(alembic_config, "e8f9a0b1c2d3")
    command.upgrade(alembic_config, "f3b4c5d6e7f8")

    with engine.connect() as conn:
        leaves = {
            r.unique_identifier: (r.file_id, r.parent_unique_identifier, r.comment_str)
            for r in conn.execute(
                text(
                    "SELECT unique_identifier, file_id, parent_unique_identifier, comment_str "
                    "FROM f_summary WHERE user_id = 1 AND is_deleted = 0 AND is_summary_group = 0"
                )
            )
        }
    engine.dispose()

    ai_group = get_ai_summaries_group_id(1)
    assert leaves[get_summary_id(1, 750000000000000001)] == (
        750000000000000001,
        ai_group,
        None,
    )
    assert leaves["11111111-aaaa-4bbb-8ccc-000000000001-095.note-summary"] == (
        750000000000000001,
        "11111111-aaaa-4bbb-8ccc-000000000001-095.note-group",
        "Keep v1 note",
    )
    assert leaves[get_summary_id(1, 8002)] == (
        8002,
        "2799b74528407f6aeeeff095f7685e9e",
        None,
    )
    assert leaves[get_summary_id(1, 8003)] == (8003, "", None)
    assert leaves["rec-kept-summary"] == (None, None, "Saved note")
    assert "rec-stale-summary" not in leaves


def test_reparent_uncategorized_ai_summaries_migration(
    tmp_path: Path, alembic_config: Config
) -> None:
    """Verify migration a4b5c6d7e8f9 reparents uncategorized AI summaries with monotonic mtimes and leaves user Digests untouched."""
    db_path = tmp_path / "reparent_uncat_ai.db"
    shutil.copy(
        Path("tests/fixtures/db_legacy_generated_summaries.sqlite").absolute(), db_path
    )
    url = f"sqlite:///{db_path}"
    alembic_config.set_main_option("sqlalchemy.url", url)
    command.upgrade(alembic_config, "f3b4c5d6e7f8")

    ai_group_u1 = get_ai_summaries_group_id(1)
    ai_group_u2 = get_ai_summaries_group_id(2)
    canon_u1 = get_summary_id(1, 8003)
    canon_u2 = get_summary_id(2, 9001)
    skewed_mtime = 9_999_999_999_999

    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE f_summary SET name = 'My AI Notes' WHERE user_id = 1 AND unique_identifier = :g"
            ),
            {"g": ai_group_u1},
        )
        conn.execute(
            text(
                "INSERT INTO f_summary (id, user_id, name, unique_identifier, is_summary_group, is_deleted, create_time, update_time) "
                "VALUES (900, 2, 'Deleted AI', :g, 1, 1, 100, 100)"
            ),
            {"g": ai_group_u2},
        )
        conn.execute(
            text(
                "INSERT INTO f_summary (id, user_id, file_id, unique_identifier, parent_unique_identifier, "
                "content, data_source, comment_str, last_modified_time, is_summary_group, is_deleted, create_time, update_time) VALUES "
                "(901, 1, 8003, :c1, '', 'ai text', 'GEMINI', NULL, :skew, 0, 0, 100, 100), "
                "(902, 1, 8003, 'v0-note-summary', NULL, 'v0 text', 'GEMINI', 'Old v0 note', 100, 0, 0, 100, 100), "
                "(903, 1, NULL, '15027213-9df5-4ede-a4c5-e1c881c1ef0c', '', 'pdf highlight', NULL, NULL, 100, 0, 0, 100, 100), "
                "(904, 1, 8003, 'chapter-1-summary', '', 'user digest', 'USER', NULL, 100, 0, 0, 100, 100), "
                "(905, 1, 8003, 'blank-src-summary', '', 'unknown digest', NULL, NULL, 100, 0, 0, 100, 100), "
                "(906, 2, 9001, :c2, '', 'u2 ai text', 'GEMINI', NULL, 100, 0, 0, 100, 100)"
            ),
            {"c1": canon_u1, "c2": canon_u2, "skew": skewed_mtime},
        )

    command.upgrade(alembic_config, "a4b5c6d7e8f9")
    # Second pass exercises the no-op early return when zero uncategorized AI summaries remain
    command.downgrade(alembic_config, "f3b4c5d6e7f8")
    command.upgrade(alembic_config, "a4b5c6d7e8f9")

    with engine.connect() as conn:
        groups = {
            (r.user_id, r.unique_identifier): r.name
            for r in conn.execute(
                text(
                    "SELECT user_id, unique_identifier, name "
                    "FROM f_summary WHERE is_deleted = 0 AND is_summary_group = 1"
                )
            )
        }
        seeded_leaves = {
            (r.user_id, r.unique_identifier): (
                r.file_id,
                r.parent_unique_identifier,
                r.comment_str,
            )
            for r in conn.execute(
                text(
                    "SELECT user_id, unique_identifier, file_id, parent_unique_identifier, comment_str "
                    "FROM f_summary WHERE is_deleted = 0 AND is_summary_group = 0 AND id BETWEEN 901 AND 906"
                )
            )
        }
        canon_u1_mtime = conn.execute(
            text(
                "SELECT last_modified_time FROM f_summary WHERE user_id = 1 AND id = 901"
            )
        ).scalar_one()
    engine.dispose()

    assert groups == {
        (1, "2799b74528407f6aeeeff095f7685e9e"): "Reading Notes",
        (1, ai_group_u1): "My AI Notes",
        (2, ai_group_u2): "AI Summaries",
    }
    assert seeded_leaves == {
        (1, canon_u1): (8003, ai_group_u1, None),
        (1, "v0-note-summary"): (8003, ai_group_u1, "Old v0 note"),
        (1, "15027213-9df5-4ede-a4c5-e1c881c1ef0c"): (None, "", None),
        (1, "chapter-1-summary"): (8003, "", None),
        (1, "blank-src-summary"): (8003, "", None),
        (2, canon_u2): (9001, ai_group_u2, None),
    }
    assert canon_u1_mtime == skewed_mtime + 1


def test_add_previous_text_migration_upgrade_and_downgrade(
    tmp_path: Path, alembic_config: Config
) -> None:
    """Verify migration b5c6d7e8f9a0 adds and drops f_note_page_content.previous_text cleanly."""
    db_path = tmp_path / "previous_text_migration.db"
    shutil.copy(Path("tests/fixtures/db_v1_populated.sqlite").absolute(), db_path)
    url = f"sqlite:///{db_path}"
    alembic_config.set_main_option("sqlalchemy.url", url)

    command.upgrade(alembic_config, "a4b5c6d7e8f9")
    command.upgrade(alembic_config, "b5c6d7e8f9a0")

    engine = create_engine(url)
    with engine.connect() as conn:
        cols_up = {
            row[1]
            for row in conn.execute(
                text("PRAGMA table_info(f_note_page_content)")
            ).fetchall()
        }
        assert "previous_text" in cols_up

    command.downgrade(alembic_config, "a4b5c6d7e8f9")
    with engine.connect() as conn:
        cols_down = {
            row[1]
            for row in conn.execute(
                text("PRAGMA table_info(f_note_page_content)")
            ).fetchall()
        }
        assert "previous_text" not in cols_down
    engine.dispose()


def test_oauth_grants_migration_moves_refresh_tokens_out_of_key_values(
    tmp_path: Path, alembic_config: Config
) -> None:
    """Verify c7d8e9f0a1b2 turns live refresh tokens into grants and drops plaintext tokens."""
    db_path = tmp_path / "oauth_grants_migration.db"
    shutil.copy(Path("tests/fixtures/db_v1.sqlite").absolute(), db_path)
    url = f"sqlite:///{db_path}"
    alembic_config.set_main_option("sqlalchemy.url", url)
    command.upgrade(alembic_config, "b5c6d7e8f9a0")

    future = 4102444800  # 2100-01-01
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO users (id, email, password_md5, is_active, total_capacity, is_admin) "
                "VALUES (202, 'grantowner@example.com', '098f6bcd4621d373cade4e832627b4f6', 1, '0', 0)"
            )
        )
        tokens = {
            "mcp:refresh_token:rt_by_id": '{"user_id": 202, "client_id": "https://a.example.com/", "scopes": ["supernote:all"], "expires_at": %d}'
            % future,
            "mcp:refresh_token:rt_by_email": '{"user_id": "grantowner@example.com", "client_id": "https://b.example.com/", "scopes": ["supernote:all"], "expires_at": %d}'
            % future,
            "mcp:refresh_token:rt_expired": '{"user_id": 202, "client_id": "https://c.example.com/", "scopes": [], "expires_at": 1}',
            "mcp:refresh_token:rt_unknown_user": '{"user_id": 999, "client_id": "https://d.example.com/", "scopes": [], "expires_at": %d}'
            % future,
            "mcp:refresh_token:rt_bad": "{not-json",
            "mcp:refresh_token:rt_list": "[]",
            "mcp:refresh_token:rt_bad_expiry": '{"user_id": 202, "client_id": "https://e.example.com/", "expires_at": "soon"}',
            "mcp:refresh_token:rt_bad_scopes": '{"user_id": 202, "client_id": "https://f.example.com/", "scopes": "supernote:all", "expires_at": %d}'
            % future,
            "mcp:access_token:at_live": '{"user_id": 202, "client_id": "https://a.example.com/"}',
            "mcp:auth_code:code_kept": "{}",
        }
        for key, value in tokens.items():
            conn.execute(
                text("INSERT INTO key_values (key, value, expiry) VALUES (:k, :v, :e)"),
                {"k": key, "v": value, "e": future},
            )

    command.upgrade(alembic_config, "c7d8e9f0a1b2")

    with engine.connect() as conn:
        grants = conn.execute(
            text(
                "SELECT user_id, client_id, scopes, refresh_token_hash, access_token_hash, expires_at "
                "FROM oauth_grants ORDER BY client_id"
            )
        ).fetchall()
        keys = [r[0] for r in conn.execute(text("SELECT key FROM key_values"))]
    assert [tuple(g) for g in grants] == [
        (
            202,
            "https://a.example.com/",
            "supernote:all",
            hashlib.sha256(b"rt_by_id").hexdigest(),
            None,
            future,
        ),
        (
            202,
            "https://b.example.com/",
            "supernote:all",
            hashlib.sha256(b"rt_by_email").hexdigest(),
            None,
            future,
        ),
    ]
    assert keys == ["mcp:auth_code:code_kept"]

    command.downgrade(alembic_config, "b5c6d7e8f9a0")
    reflected = MetaData()
    reflected.reflect(bind=engine)
    assert "oauth_grants" not in reflected.tables
    engine.dispose()


def test_add_wiki_tables_migration_upgrade_and_downgrade(tmp_path: Path) -> None:
    """Verify d8e9f0a1b2c3 creates all seven `f_wiki_*` tables and cleanly drops them on downgrade."""
    db_path = tmp_path / "test_wiki_migration.db"
    db_url = f"sqlite:///{db_path}"

    alembic_config = Config()
    alembic_config.set_main_option("script_location", "supernote/alembic")
    alembic_config.set_main_option("sqlalchemy.url", db_url)

    wiki_tables = {
        "f_wiki_page",
        "f_wiki_revision",
        "f_wiki_alias",
        "f_wiki_link",
        "f_wiki_source_ref",
        "f_wiki_checkpoint",
        "f_wiki_lint_issue",
    }

    command.upgrade(alembic_config, "c7d8e9f0a1b2")
    engine = create_engine(db_url)
    before = MetaData()
    before.reflect(bind=engine)
    assert wiki_tables.isdisjoint(before.tables)

    command.upgrade(alembic_config, "d8e9f0a1b2c3")
    upgraded = MetaData()
    upgraded.reflect(bind=engine)
    assert wiki_tables.issubset(upgraded.tables)

    command.downgrade(alembic_config, "c7d8e9f0a1b2")
    downgraded = MetaData()
    downgraded.reflect(bind=engine)
    assert wiki_tables.isdisjoint(downgraded.tables)
    engine.dispose()


def test_add_user_id_to_system_task_migration(
    tmp_path: Path, alembic_config: Config
) -> None:
    """Verify e9f0a1b2c3d4 backfills user_id from f_user_file, drops orphans, and downgrades."""
    db_file = tmp_path / "system_task_user_id.db"
    db_url = f"sqlite:///{db_file}"
    alembic_config.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(alembic_config, "d8e9f0a1b2c3")

    engine = create_engine(db_url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO users (id, email, password_md5, is_active, total_capacity, is_admin) "
                "VALUES (10, 'u10@example.com', 'hash', 1, '0', 0), "
                "(20, 'u20@example.com', 'hash', 1, '0', 0)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO f_user_file (id, user_id, directory_id, file_name, is_folder, size, is_active, create_time, update_time) "
                "VALUES (1001, 10, 0, 'a.note', 'N', 10, 'Y', 1000, 1000), "
                "(2002, 20, 0, 'b.note', 'N', 10, 'Y', 1000, 1000)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO f_system_task (id, file_id, task_type, key, status, retry_count, create_time, update_time) "
                "VALUES (1, 1001, 'HASHING', 'global', 'COMPLETED', 0, 1000, 1000), "
                "(2, 2002, 'OCR', 'page_p1', 'FAILED', 1, 1000, 1000), "
                "(3, 9999, 'HASHING', 'global', 'PENDING', 0, 1000, 1000)"
            )
        )

    command.upgrade(alembic_config, "e9f0a1b2c3d4")

    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT id, user_id, file_id, task_type, key, status "
                "FROM f_system_task ORDER BY id"
            )
        ).fetchall()
    assert [tuple(r) for r in rows] == [
        (1, 10, 1001, "HASHING", "global", "COMPLETED"),
        (2, 20, 2002, "OCR", "page_p1", "FAILED"),
    ]

    reflected = MetaData()
    reflected.reflect(bind=engine)
    table = reflected.tables["f_system_task"]
    assert {col.name for col in table.primary_key.columns} == {"user_id", "id"}
    assert not table.c["user_id"].nullable
    uq_cols = {
        tuple(c.name for c in con.columns)
        for con in table.constraints
        if con.name == "uq_system_task"
    }
    assert uq_cols == {("user_id", "file_id", "task_type", "key")}

    command.downgrade(alembic_config, "d8e9f0a1b2c3")
    reflected_down = MetaData()
    reflected_down.reflect(bind=engine)
    table_down = reflected_down.tables["f_system_task"]
    assert "user_id" not in table_down.c
    assert {col.name for col in table_down.primary_key.columns} == {"id"}
    uq_cols_down = {
        tuple(c.name for c in con.columns)
        for con in table_down.constraints
        if con.name == "uq_system_task"
    }
    assert uq_cols_down == {("file_id", "task_type", "key")}
    engine.dispose()


def test_note_title_transcript_migration_upgrade_and_downgrade(
    tmp_path: Path, alembic_config: Config
) -> None:
    """Verify migration d0e1f2a3b4c5 creates f_note_title_transcript and drops/restores f_note_title.text_content."""
    db_path = tmp_path / "title_transcript_migration.db"
    shutil.copy(Path("tests/fixtures/db_v1.sqlite").absolute(), db_path)
    url = f"sqlite:///{db_path}"
    alembic_config.set_main_option("sqlalchemy.url", url)

    command.upgrade(alembic_config, "c9d0e1f2a3b4")
    engine = create_engine(url)
    reflected_before = MetaData()
    reflected_before.reflect(bind=engine)
    assert "f_note_title_transcript" not in reflected_before.tables
    assert "text_content" in reflected_before.tables["f_note_title"].c

    command.upgrade(alembic_config, "d0e1f2a3b4c5")
    reflected_up = MetaData()
    reflected_up.reflect(bind=engine)
    assert "text_content" not in reflected_up.tables["f_note_title"].c
    tbl = reflected_up.tables["f_note_title_transcript"]
    assert {c.name for c in tbl.primary_key.columns} == {
        "user_id",
        "file_id",
        "bitmap_md5",
    }
    assert any(idx.name == "ix_f_note_title_transcript_file_id" for idx in tbl.indexes)

    command.downgrade(alembic_config, "c9d0e1f2a3b4")
    reflected_down = MetaData()
    reflected_down.reflect(bind=engine)
    assert "f_note_title_transcript" not in reflected_down.tables
    assert "text_content" in reflected_down.tables["f_note_title"].c
    engine.dispose()


def test_summary_transcript_migration_upgrade_and_downgrade(
    tmp_path: Path, alembic_config: Config
) -> None:
    """Verify migration e1f2a3b4c5d6 creates and drops f_summary_transcript with composite PK."""
    db_path = tmp_path / "summary_transcript_migration.db"
    shutil.copy(Path("tests/fixtures/db_v1.sqlite").absolute(), db_path)
    url = f"sqlite:///{db_path}"
    alembic_config.set_main_option("sqlalchemy.url", url)

    command.upgrade(alembic_config, "d0e1f2a3b4c5")
    engine = create_engine(url)
    reflected_before = MetaData()
    reflected_before.reflect(bind=engine)
    assert "f_summary_transcript" not in reflected_before.tables

    command.upgrade(alembic_config, "e1f2a3b4c5d6")
    reflected_up = MetaData()
    reflected_up.reflect(bind=engine)
    tbl = reflected_up.tables["f_summary_transcript"]
    assert {c.name for c in tbl.primary_key.columns} == {"user_id", "summary_id"}
    assert {c.name for c in tbl.columns} == {
        "user_id",
        "summary_id",
        "handwrite_md5",
        "text_content",
        "model_id",
        "create_time",
        "update_time",
    }
    assert tbl.c["model_id"].nullable
    assert not tbl.c["handwrite_md5"].nullable
    assert not tbl.c["text_content"].nullable

    command.downgrade(alembic_config, "d0e1f2a3b4c5")
    reflected_down = MetaData()
    reflected_down.reflect(bind=engine)
    assert "f_summary_transcript" not in reflected_down.tables
    engine.dispose()


def test_system_task_entity_type_migration_upgrade_and_downgrade(
    tmp_path: Path, alembic_config: Config
) -> None:
    """Verify migration f3c4d5e6f7a8 adds entity_type, renames file_id to entity_id, and downgrades."""
    db_path = tmp_path / "system_task_entity_type.db"
    shutil.copy(Path("tests/fixtures/db_v1.sqlite").absolute(), db_path)
    url = f"sqlite:///{db_path}"
    alembic_config.set_main_option("sqlalchemy.url", url)

    command.upgrade(alembic_config, "e1f2a3b4c5d6")
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO f_system_task "
                "(user_id, id, file_id, task_type, key, status, retry_count, create_time, update_time) "
                "VALUES (1, 1001, 55, 'OCR_EXTRACTION', 'page_p1', 'COMPLETED', 0, 100, 100)"
            )
        )

    command.upgrade(alembic_config, "f3c4d5e6f7a8")
    reflected_up = MetaData()
    reflected_up.reflect(bind=engine)
    tbl = reflected_up.tables["f_system_task"]
    assert "file_id" not in tbl.c
    assert "entity_id" in tbl.c
    assert "entity_type" in tbl.c
    assert not tbl.c["entity_type"].nullable
    index_names = {idx.name for idx in tbl.indexes}
    assert "ix_f_system_task_entity_type" in index_names
    assert "ix_f_system_task_entity_id" in index_names

    with engine.begin() as conn:
        row = conn.execute(
            text("SELECT entity_type, entity_id FROM f_system_task WHERE id = 1001")
        ).one()
        assert row == ("file", 55)

        conn.execute(
            text(
                "INSERT INTO f_system_task "
                "(user_id, id, entity_type, entity_id, task_type, key, status, retry_count, create_time, update_time) "
                "VALUES (1, 1002, 'summary', 55, 'OCR_EXTRACTION', 'page_p1', 'PENDING', 0, 200, 200)"
            )
        )

    with pytest.raises(IntegrityError):
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO f_system_task "
                    "(user_id, id, entity_type, entity_id, task_type, key, status, retry_count, create_time, update_time) "
                    "VALUES (1, 1003, 'summary', 55, 'OCR_EXTRACTION', 'page_p1', 'PENDING', 0, 300, 300)"
                )
            )

    command.downgrade(alembic_config, "e1f2a3b4c5d6")
    reflected_down = MetaData()
    reflected_down.reflect(bind=engine)
    tbl_down = reflected_down.tables["f_system_task"]
    assert "file_id" in tbl_down.c
    assert "entity_type" not in tbl_down.c
    assert "entity_id" not in tbl_down.c

    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT id, file_id FROM f_system_task ORDER BY id")
        ).all()
        assert rows == [(1001, 55)]
    engine.dispose()


def test_add_ocr_edit_tracking_migration_upgrade_and_downgrade(
    tmp_path: Path, alembic_config: Config
) -> None:
    """Verify migration f5e6f7a8b9c0 adds and drops edit-tracking columns cleanly."""
    db_path = tmp_path / "ocr_edit_tracking_migration.db"
    shutil.copy(Path("tests/fixtures/db_v1_populated.sqlite").absolute(), db_path)
    url = f"sqlite:///{db_path}"
    alembic_config.set_main_option("sqlalchemy.url", url)

    command.upgrade(alembic_config, "f4d5e6f7a8b9")
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO f_note_page_content "
                "(id, file_id, page_index, page_id, content_hash, text_content, create_time, update_time) "
                "VALUES (9001, 77, 0, 'P20260101000000abc', 'h1', 'Original OCR', 100, 100)"
            )
        )

    command.upgrade(alembic_config, "f5e6f7a8b9c0")
    with engine.connect() as conn:
        cols_up = {
            row[1]
            for row in conn.execute(
                text("PRAGMA table_info(f_note_page_content)")
            ).fetchall()
        }
        assert {"ocr_text", "is_user_edited", "text_revision", "ocr_newer"} <= cols_up
        row = conn.execute(
            text(
                "SELECT text_content, ocr_text, is_user_edited, text_revision, ocr_newer "
                "FROM f_note_page_content WHERE id = 9001"
            )
        ).one()
        assert row == ("Original OCR", None, 0, 0, 0)

    command.downgrade(alembic_config, "f4d5e6f7a8b9")
    with engine.connect() as conn:
        cols_down = {
            row[1]
            for row in conn.execute(
                text("PRAGMA table_info(f_note_page_content)")
            ).fetchall()
        }
        assert not (
            {"ocr_text", "is_user_edited", "text_revision", "ocr_newer"} & cols_down
        )
    engine.dispose()
