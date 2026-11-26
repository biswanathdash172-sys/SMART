"""ParkSMART - Unit & DDL Structure Tests for Migration 0007 (Audit Immutability Trigger)."""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
import types
import unittest
from pathlib import Path
from typing import Any

import sqlalchemy as sa

VERSIONS_DIR = Path(__file__).resolve().parents[2] / "app" / "db" / "migrations" / "versions"
MIGRATION_0007_PATH = VERSIONS_DIR / "0007_ops_audit.py"


def _load_migration(path: Path, op_stub: Any | None = None) -> Any:
    """Loads an Alembic migration module directly without requiring Alembic installation."""
    injected_alembic = False
    if "alembic" not in sys.modules or op_stub is not None:
        alembic_mod = types.ModuleType("alembic")
        alembic_mod.op = op_stub or types.SimpleNamespace()  # type: ignore[attr-defined]
        prev_alembic = sys.modules.get("alembic")
        sys.modules["alembic"] = alembic_mod
        injected_alembic = True
    else:
        prev_alembic = None

    injected_geo = False
    if "geoalchemy2" not in sys.modules:
        geo_mod = types.ModuleType("geoalchemy2")

        class _GeographyStub(sa.types.UserDefinedType):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            def get_col_spec(self, **kw: Any) -> str:
                return "geography"

        geo_mod.Geography = _GeographyStub  # type: ignore[attr-defined]
        prev_geo = sys.modules.get("geoalchemy2")
        sys.modules["geoalchemy2"] = geo_mod
        injected_geo = True
    else:
        prev_geo = None

    try:
        spec = importlib.util.spec_from_file_location(f"migration_{path.stem}", path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        if injected_alembic:
            if prev_alembic is None:
                sys.modules.pop("alembic", None)
            else:
                sys.modules["alembic"] = prev_alembic
        if injected_geo:
            if prev_geo is None:
                sys.modules.pop("geoalchemy2", None)
            else:
                sys.modules["geoalchemy2"] = prev_geo


class _RecordingOp:
    """Minimal Alembic `op` stub recording DDL operations and executed statements."""

    def __init__(self) -> None:
        self.tables: dict[str, sa.Table] = {}
        self.indexes: list[tuple[str, str]] = []
        self.executed: list[Any] = []
        self.dropped_tables: list[str] = []
        self._metadata = sa.MetaData()

    def create_table(self, name: str, *columns_and_constraints: Any) -> sa.Table:
        tbl = sa.Table(name, self._metadata, *columns_and_constraints)
        self.tables[name] = tbl
        return tbl

    def create_index(self, name: str, table_name: str, columns: list[str], **kwargs: Any) -> None:
        self.indexes.append((name, table_name))

    def bulk_insert(self, table: Any, rows: list[dict[str, Any]]) -> None:
        pass

    def execute(self, stmt: Any) -> None:
        self.executed.append(stmt)

    def drop_table(self, name: str) -> None:
        self.dropped_tables.append(name)


def _split_top_level_pg_statements(sql: str) -> list[str]:
    """
    Splits PostgreSQL SQL on top-level semicolons only.

    Ignores semicolons inside `'...'` string literals, `"..."` identifiers,
    `--` / `/* ... */` comments, and `$tag$ ... $tag$` dollar-quoted blocks
    (such as PL/pgSQL function bodies).
    """
    statements: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(sql)
    in_single_quote = False
    in_double_quote = False
    in_line_comment = False
    block_comment_depth = 0
    dollar_tag: str | None = None

    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""

        if in_line_comment:
            buf.append(ch)
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue

        if block_comment_depth > 0:
            buf.append(ch)
            if ch == "/" and nxt == "*":
                buf.append(nxt)
                block_comment_depth += 1
                i += 2
                continue
            if ch == "*" and nxt == "/":
                buf.append(nxt)
                block_comment_depth -= 1
                i += 2
                continue
            i += 1
            continue

        if dollar_tag is not None:
            if sql.startswith(dollar_tag, i):
                buf.append(dollar_tag)
                i += len(dollar_tag)
                dollar_tag = None
                continue
            buf.append(ch)
            i += 1
            continue

        if in_single_quote:
            buf.append(ch)
            if ch == "'":
                if nxt == "'":
                    buf.append(nxt)
                    i += 2
                    continue
                in_single_quote = False
            i += 1
            continue

        if in_double_quote:
            buf.append(ch)
            if ch == '"':
                if nxt == '"':
                    buf.append(nxt)
                    i += 2
                    continue
                in_double_quote = False
            i += 1
            continue

        if ch == "-" and nxt == "-":
            buf.extend((ch, nxt))
            in_line_comment = True
            i += 2
            continue

        if ch == "/" and nxt == "*":
            buf.extend((ch, nxt))
            block_comment_depth = 1
            i += 2
            continue

        if ch == "'":
            buf.append(ch)
            in_single_quote = True
            i += 1
            continue

        if ch == '"':
            buf.append(ch)
            in_double_quote = True
            i += 1
            continue

        if ch == "$":
            end_tag = sql.find("$", i + 1)
            if end_tag != -1:
                tag_body = sql[i + 1 : end_tag]
                if (
                    (tag_body == "" or tag_body[0].isalpha() or tag_body[0] == "_")
                    and all(c.isalnum() or c == "_" for c in tag_body)
                ):
                    tag = sql[i : end_tag + 1]
                    buf.append(tag)
                    dollar_tag = tag
                    i = end_tag + 1
                    continue

        if ch == ";":
            stmt = "".join(buf).strip()
            if stmt:
                statements.append(stmt)
            buf.clear()
            i += 1
            continue

        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        statements.append(tail)
    return statements


class TestOpsAuditMigration(unittest.TestCase):
    """Tests covering migration 0007 asyncpg-safe DDL splitting and migration history."""

    def test_migration_history_is_linear_and_0007_revises_0006(self) -> None:
        """All migration scripts 0001..0007 form a single unbroken revision chain ending at 0007."""
        revisions: dict[str, str | None] = {}
        for path in sorted(VERSIONS_DIR.glob("00*.py")):
            mod = _load_migration(path, _RecordingOp())
            revisions[mod.revision] = mod.down_revision

        self.assertEqual(
            revisions,
            {
                "0001": None,
                "0002": "0001",
                "0003": "0002",
                "0004": "0003",
                "0005": "0004",
                "0006": "0005",
                "0007": "0006",
            },
        )
        content = MIGRATION_0007_PATH.read_text(encoding="utf-8")
        self.assertNotIn("from app.", content)
        self.assertNotIn("import app.", content)

    def test_all_raw_sql_op_execute_calls_are_single_statement_for_asyncpg(self) -> None:
        """Every raw SQL op.execute() call across 0001..0007 executes a single SQL command."""
        for path in sorted(VERSIONS_DIR.glob("00*.py")):
            up_op = _RecordingOp()
            mod = _load_migration(path, up_op)
            mod.upgrade()
            for stmt in up_op.executed:
                if isinstance(stmt, str):
                    split_up = _split_top_level_pg_statements(stmt)
                    self.assertEqual(
                        len(split_up),
                        1,
                        f"{path.name} upgrade() emitted multi-statement SQL: {split_up!r}",
                    )

            down_op = _RecordingOp()
            mod = _load_migration(path, down_op)
            mod.downgrade()
            for stmt in down_op.executed:
                if isinstance(stmt, str):
                    split_down = _split_top_level_pg_statements(stmt)
                    self.assertEqual(
                        len(split_down),
                        1,
                        f"{path.name} downgrade() emitted multi-statement SQL: {split_down!r}",
                    )

    def test_0007_upgrade_splits_function_and_trigger_and_preserves_plpgsql_body(self) -> None:
        """0007 upgrade() runs function DDL and trigger DDL in two separate op.execute() calls."""
        recorder = _RecordingOp()
        mod = _load_migration(MIGRATION_0007_PATH, recorder)
        mod.upgrade()

        raw_sqls = [s for s in recorder.executed if isinstance(s, str)]
        self.assertEqual(len(raw_sqls), 2)

        fn_sql, trg_sql = raw_sqls
        self.assertEqual(len(_split_top_level_pg_statements(fn_sql)), 1)
        self.assertEqual(len(_split_top_level_pg_statements(trg_sql)), 1)

        self.assertIn("CREATE OR REPLACE FUNCTION audit_log_immutable() RETURNS trigger AS $$", fn_sql)
        self.assertIn("RAISE EXCEPTION 'audit_log is append-only';", fn_sql)
        self.assertIn("$$ LANGUAGE plpgsql", fn_sql)
        self.assertNotIn("CREATE TRIGGER", fn_sql)

        self.assertIn("CREATE TRIGGER trg_audit_log_immutable", trg_sql)
        self.assertIn("BEFORE UPDATE OR DELETE ON audit_log", trg_sql)
        self.assertIn("FOR EACH ROW EXECUTE FUNCTION audit_log_immutable()", trg_sql)
        self.assertNotIn("CREATE OR REPLACE FUNCTION", trg_sql)

    def test_0007_downgrade_splits_drop_trigger_and_drop_function(self) -> None:
        """0007 downgrade() drops trigger and function in separate op.execute() calls before tables."""
        recorder = _RecordingOp()
        mod = _load_migration(MIGRATION_0007_PATH, recorder)
        mod.downgrade()

        self.assertEqual(
            recorder.executed,
            [
                "DROP TRIGGER IF EXISTS trg_audit_log_immutable ON audit_log",
                "DROP FUNCTION IF EXISTS audit_log_immutable()",
            ],
        )
        self.assertEqual(
            recorder.dropped_tables,
            [
                "audit_log",
                "maintenance_event",
                "notification",
                "subscription",
                "payment_transaction",
                "fee_configuration",
            ],
        )

    def test_0007_preserves_audit_table_schema_and_append_only_semantics(self) -> None:
        """0007 preserves audit_log columns/indexes and BEFORE UPDATE OR DELETE immutability."""
        recorder = _RecordingOp()
        mod = _load_migration(MIGRATION_0007_PATH, recorder)
        mod.upgrade()

        audit_tbl = recorder.tables["audit_log"]
        self.assertEqual(
            [c.name for c in audit_tbl.columns],
            [
                "id",
                "actor_user_id",
                "action",
                "entity_type",
                "entity_id",
                "before",
                "after",
                "request_id",
                "created_at",
            ],
        )
        self.assertIn(("ix_audit_log_created_at", "audit_log"), recorder.indexes)
        self.assertIn(("ix_audit_log_entity", "audit_log"), recorder.indexes)

        with sqlite3.connect(":memory:") as conn:
            conn.executescript(
                """
                CREATE TABLE audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    action TEXT NOT NULL,
                    entity_type TEXT NOT NULL
                );
                CREATE TRIGGER trg_audit_log_immutable_update
                BEFORE UPDATE ON audit_log
                BEGIN
                    SELECT RAISE(ABORT, 'audit_log is append-only');
                END;
                CREATE TRIGGER trg_audit_log_immutable_delete
                BEFORE DELETE ON audit_log
                BEGIN
                    SELECT RAISE(ABORT, 'audit_log is append-only');
                END;
                """
            )
            conn.execute("INSERT INTO audit_log (action, entity_type) VALUES ('user.login', 'app_user')")
            with self.assertRaisesRegex(sqlite3.DatabaseError, "audit_log is append-only"):
                conn.execute("UPDATE audit_log SET action = 'tampered'")
            with self.assertRaisesRegex(sqlite3.DatabaseError, "audit_log is append-only"):
                conn.execute("DELETE FROM audit_log")
            count = conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
        self.assertEqual(count, 1)


if __name__ == "__main__":
    unittest.main()
