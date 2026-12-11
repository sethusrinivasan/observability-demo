"""
tests/test_frugal_once_daily_aurora.py
Verifies that in FRUGAL_LAKEHOUSE_MODE=1 / MAX_DB_CONNECTIONS=0, the Canary app
makes ZERO runtime/background/auth/error/quota/fingerprint connections to Aurora
PostgreSQL, leaving ONLY the once-daily 06:15 UTC audit lakehouse sync job.
"""

import json
import uuid
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

import canary.canary as canary_mod
import canary.aws_quotas as quotas_mod
import canary.sql_ast as sql_ast_mod
from canary.audit_ingest import sync_audit_lake_to_postgres


@pytest.fixture
def frugal_env(tmp_path, monkeypatch):
    monkeypatch.setenv("FRUGAL_LAKEHOUSE_MODE", "1")
    monkeypatch.setenv("MAX_DB_CONNECTIONS", "0")
    test_db = str(tmp_path / "frugal_auth.sqlite3")
    monkeypatch.setattr(canary_mod, "CANARY_AUTH_DB", test_db)
    monkeypatch.setattr(canary_mod, "_auth_initialized", False)
    with canary_mod._sessions_lock:
        canary_mod._sessions_cache.clear()
    yield tmp_path
    with canary_mod._sessions_lock:
        canary_mod._sessions_cache.clear()


def test_pg_connect_blocked_in_frugal_mode(frugal_env):
    assert canary_mod.is_frugal_lakehouse_mode() is True
    with pytest.raises(RuntimeError, match="Frugal Lakehouse Mode"):
        canary_mod._pg_connect()


def test_runtime_paths_make_zero_aurora_calls(frugal_env):
    with patch("psycopg2.connect") as mock_connect:
        canary_mod.ensure_sql_editor_schema()
        canary_mod.snapshot_query_activity_and_prune()
        canary_mod.log_dashboard_error("ui", "TestError", "boom")

        saved = canary_mod.save_saved_query(
            "Frugal Check", "SELECT id, endpoint FROM audit_logs LIMIT 5;", "desc", "demouser"
        )
        assert saved["id"].startswith("user-")
        queries = canary_mod.list_saved_queries()
        assert any(q["id"] == saved["id"] for q in queries)

        sql_res = canary_mod.execute_sql_query("SELECT 1;")
        assert sql_res["status"] == "error"
        assert sql_res.get("frugal_skipped") is True

        # Auth lifecycle uses SQLite + memory with zero Postgres connections
        canary_mod.init_auth_store()
        assert canary_mod.save_user("frugal_user", "pw123") is True
        assert canary_mod.authenticate_user("frugal_user", "pw123") is True
        token = canary_mod.issue_session("frugal_user")
        with canary_mod._sessions_lock:
            canary_mod._sessions_cache.clear()
        assert canary_mod.session_user(token) == "frugal_user"
        canary_mod.drop_session(token)
        assert canary_mod.session_user(token) is None

        mock_connect.assert_not_called()


def test_quotas_and_fingerprints_skip_aurora_in_frugal_mode(frugal_env):
    pg_callable = MagicMock(side_effect=AssertionError("Must not call Aurora in frugal mode"))

    snap = quotas_mod.capture_service_quotas_snapshot(get_conn_or_conn=pg_callable)
    assert snap["total_quotas"] >= 25
    latest = quotas_mod.get_latest_service_quotas(get_conn_or_conn=pg_callable)
    assert len(latest) >= 25
    recent = quotas_mod.get_recent_snapshots_log(get_conn_or_conn=pg_callable, limit=5)
    assert len(recent) >= 1
    adjusted = quotas_mod.adjust_service_quotas_configuration(get_conn_or_conn=pg_callable)
    assert len(adjusted) >= 25

    fps = sql_ast_mod.trigger_fingerprint_analysis_now(get_conn_callable=pg_callable)
    assert isinstance(fps, list)
    pg_callable.assert_not_called()


def test_quotas_s3_persistence_roundtrip(frugal_env, monkeypatch):
    monkeypatch.setenv("S3_BUCKET_NAME", "test-telemetry-lake")
    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "observability-canary-dashboard")
    s3_store = {}

    class FakeBody:
        def __init__(self, data: bytes):
            self._data = data

        def read(self):
            return self._data

    class FakeS3:
        def put_object(self, Bucket, Key, Body, ContentType=None):
            s3_store[(Bucket, Key)] = Body

        def get_object(self, Bucket, Key):
            return {"Body": FakeBody(s3_store[(Bucket, Key)])}

    with patch("canary.aws_quotas.boto3.client", return_value=FakeS3()):
        snap = quotas_mod.capture_service_quotas_snapshot(get_conn_or_conn=None)
        assert ("test-telemetry-lake", "telemetry/quotas/latest.json") in s3_store
        assert ("test-telemetry-lake", "telemetry/quotas/history.json") in s3_store

        # Simulate cold container by clearing in-memory caches
        with quotas_mod._QUOTAS_LOCK:
            quotas_mod.LATEST_QUOTAS_CACHE.clear()
            quotas_mod.SNAPSHOTS_HISTORY_CACHE.clear()

        loaded_latest = quotas_mod.get_latest_service_quotas(get_conn_or_conn=None)
        loaded_hist = quotas_mod.get_recent_snapshots_log(get_conn_or_conn=None, limit=5)
        assert len(loaded_latest) == snap["total_quotas"]
        assert loaded_hist[0]["snapshot_id"] == snap["snapshot_id"]


def test_daily_sync_consolidates_into_single_connection(tmp_path):
    lake_dir = tmp_path / "lake"
    lake_dir.mkdir()
    now_iso = datetime.now(timezone.utc).isoformat()
    now_ns = int(datetime.now(timezone.utc).timestamp() * 1e9)
    schema = pa.schema([
        ("event_id", pa.string()),
        ("timestamp_ns", pa.int64()),
        ("timestamp_iso", pa.string()),
        ("telemetry_type", pa.string()),
        ("service_name", pa.string()),
        ("event_name", pa.string()),
        ("attributes", pa.string()),
        ("raw_payload", pa.string()),
    ])
    table = pa.Table.from_pydict({
        "event_id": [str(uuid.uuid4())],
        "timestamp_ns": [now_ns],
        "timestamp_iso": [now_iso],
        "telemetry_type": ["log"],
        "service_name": ["observability-python-app"],
        "event_name": ["audit_log"],
        "attributes": [json.dumps({"endpoint": "/auditlog"})],
        "raw_payload": [json.dumps({"endpoint": "/auditlog", "status_code": 200, "response_time_seconds": 0.01})],
    }, schema=schema)
    pq.write_table(table, lake_dir / "daily.parquet")

    mock_conn = MagicMock()
    mock_cursor = MagicMock()
    mock_cursor.connection.encoding = "UTF8"
    mock_cursor.mogrify.side_effect = lambda sql, args: b"(1)"
    mock_cursor.fetchone.return_value = (1,)
    mock_cursor.fetchall.return_value = []
    mock_conn.cursor.return_value.__enter__ = lambda s: mock_cursor
    mock_conn.cursor.return_value.__exit__ = lambda s, *a: None
    mock_conn.cursor.return_value = mock_cursor

    with patch("psycopg2.connect", return_value=mock_conn) as mock_pg_connect:
        res = sync_audit_lake_to_postgres(
            parquet_path=f"{lake_dir}/**/*.parquet",
            pg_conn_params={"host": "localhost", "port": 5432, "dbname": "observability"},
            lookback_hours=24,
            consolidate_extras=True,
        )

    assert res["status"] == "success"
    assert mock_pg_connect.call_count == 1
    assert "quotas_synced" in res
    assert "fingerprints_synced" in res
