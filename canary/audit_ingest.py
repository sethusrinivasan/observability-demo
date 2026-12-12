"""
canary/audit_ingest.py — Lakehouse Audit Ingestion & Vectorized Summarizer

Architecture:
1. Tier 1 (High-Speed / Low-Cost Ingestion):
   All canary and microservice raw audit events are buffered in-memory and written
   to columnar Snappy-compressed Parquet files in object storage (S3 in AWS, local
   S3Mock or filesystem in Docker). Zero compute charge at rest, $0.023/GB/month.

2. Tier 2 (Postgres Relational Serving):
   A periodic / on-demand batch job runs DuckDB over the S3 / local Parquet files,
   computes vectorized rollups (hourly traffic, status distributions, p95 latencies,
   dimension dictionaries, and error anomalies), and bulk upserts into Postgres in
   a single short-lived transaction (< 2 seconds).

3. Frugal Aurora Serverless v2 Alignment:
   Because high-frequency 1-minute writes bypass Postgres, Aurora Serverless v2
   gracefully pauses to 0.000 ACU during idle periods, slashing daily cloud spend
   from ~$1.50/day down to ~$0.05/day while retaining full analytical fidelity.
"""

import os
import sys
import json
import time
import hashlib
import logging
from urllib.parse import urlparse
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Dict, Any, List

logger = logging.getLogger("audit_ingest")
if not logger.handlers:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")


def is_aws_endpoint(endpoint_or_host: str) -> bool:
    """Safely verify that a target endpoint or host strictly belongs to amazonaws.com."""
    if not endpoint_or_host:
        return False
    h = urlparse(endpoint_or_host).hostname if "://" in endpoint_or_host else endpoint_or_host.split(":")[0]
    return bool(h and (h == "amazonaws.com" or h.endswith(".amazonaws.com")))

try:
    import duckdb
except ImportError:
    duckdb = None

try:
    import psycopg2
    import psycopg2.extras
except ImportError:
    psycopg2 = None


# Schema DDL for Summarized Insights
SUMMARIZED_TABLES_DDL = """
CREATE TABLE IF NOT EXISTS audit_log_hourly_summary (
    hour_bucket TIMESTAMPTZ NOT NULL,
    service_name TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    language TEXT NOT NULL DEFAULT 'unknown',
    total_calls BIGINT NOT NULL DEFAULT 0,
    success_calls BIGINT NOT NULL DEFAULT 0,
    error_calls BIGINT NOT NULL DEFAULT 0,
    avg_duration_sec DOUBLE PRECISION,
    p95_duration_sec DOUBLE PRECISION,
    max_duration_sec DOUBLE PRECISION,
    last_synced_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (hour_bucket, service_name, endpoint)
);

CREATE INDEX IF NOT EXISTS idx_audit_hourly_svc_time
    ON audit_log_hourly_summary (service_name, hour_bucket DESC);

CREATE TABLE IF NOT EXISTS audit_anomalies (
    id SERIAL PRIMARY KEY,
    occurred_at TIMESTAMPTZ NOT NULL,
    service_name TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    duration_sec DOUBLE PRECISION,
    error_details JSONB,
    raw_payload JSONB
);

CREATE INDEX IF NOT EXISTS idx_audit_anomalies_time
    ON audit_anomalies (occurred_at DESC);
"""


def _configure_duckdb_s3(con: "duckdb.DuckDBPyConnection", s3_endpoint: str, s3_bucket: str) -> None:
    """Configure DuckDB httpfs extension and S3 credentials."""
    import shutil

    con.execute("SET home_directory = '/tmp';")
    os.makedirs("/tmp/.duckdb/extensions", exist_ok=True)
    if os.path.exists("/app/duckdb_extensions"):
        for item in os.listdir("/app/duckdb_extensions"):
            s_item = os.path.join("/app/duckdb_extensions", item)
            d_item = os.path.join("/tmp/.duckdb/extensions", item)
            if not os.path.exists(d_item):
                try:
                    if os.path.isdir(s_item):
                        shutil.copytree(s_item, d_item)
                    else:
                        shutil.copy2(s_item, d_item)
                except Exception:
                    pass

    con.execute("SET extension_directory = '/tmp/.duckdb/extensions';")
    con.execute("SET max_memory = '384MB';")
    con.execute("SET threads = 2;")
    con.execute("SET preserve_insertion_order = false;")

    try:
        con.execute("LOAD httpfs;")
    except Exception:
        try:
            con.execute("INSTALL httpfs; LOAD httpfs;")
        except Exception as e:
            logger.warning("Could not load DuckDB httpfs extension: %s", e)

    clean_endpoint = s3_endpoint.replace("http://", "").replace("https://", "")
    session_token = os.getenv("AWS_SESSION_TOKEN")
    access_key = os.getenv("AWS_ACCESS_KEY_ID", "test")
    secret_key = os.getenv("AWS_SECRET_ACCESS_KEY", "test")
    region = os.getenv("AWS_REGION", "us-east-2")
    is_aws = bool(os.getenv("AWS_LAMBDA_FUNCTION_NAME") or session_token or is_aws_endpoint(s3_endpoint))

    s3_use_ssl_str = "true" if is_aws else "false"
    s3_url_style_str = "vhost" if is_aws else "path"
    s3_endpoint_cmd = f"SET s3_endpoint = '{clean_endpoint}';" if not is_aws else ""
    s3_token_cmd = f"SET s3_session_token = '{session_token}';" if session_token else ""

    con.execute(f"""
        {s3_endpoint_cmd}
        SET s3_url_style = '{s3_url_style_str}';
        SET s3_use_ssl = {s3_use_ssl_str};
        SET s3_access_key_id = '{access_key}';
        SET s3_secret_access_key = '{secret_key}';
        {s3_token_cmd}
        SET s3_region = '{region}';
    """)


def _resolve_s3_parquet_sources(s3_bucket: str, lookback_hours: int) -> List[str] | str:
    """Resolve S3 Parquet globs scoped to the lookback window when possible."""
    from datetime import timedelta
    try:
        import boto3
        s3 = boto3.client("s3", region_name=os.getenv("AWS_REGION", "us-east-2"))
        days_back = max(1, (lookback_hours + 23) // 24) + 1
        now_dt = datetime.now(timezone.utc)
        globs: List[str] = []
        for d in range(days_back):
            dt = now_dt - timedelta(days=d)
            pfx = f"telemetry/year={dt:%Y}/month={dt:%m}/day={dt:%d}/"
            resp = s3.list_objects_v2(Bucket=s3_bucket, Prefix=pfx, MaxKeys=1)
            if resp.get("KeyCount", 0) > 0:
                globs.append(f"s3://{s3_bucket}/{pfx}**/*.parquet")
        if globs:
            return globs
    except Exception as e:
        logger.debug("Scoped S3 partition discovery fallback: %s", e)
    return f"s3://{s3_bucket}/**/*.parquet"


def sync_audit_lake_to_postgres(
    parquet_path: Optional[str] = None,
    pg_conn_params: Optional[Dict[str, Any]] = None,
    lookback_hours: int = 48,
    consolidate_extras: Optional[bool] = None,
) -> Dict[str, Any]:
    """
    Vectorized extraction of audit telemetry from S3/local Parquet files,
    followed by batch ingestion of summarized insights into Postgres.
    """
    t_start = time.time()
    result = {
        "status": "pending",
        "hourly_summaries": 0,
        "dimensions_upserted": 0,
        "anomalies_recorded": 0,
        "sample_rows_upserted": 0,
        "elapsed_ms": 0.0,
    }

    if not duckdb:
        result["status"] = "error"
        result["error"] = "DuckDB is not installed"
        return result

    if not psycopg2:
        result["status"] = "error"
        result["error"] = "psycopg2 is not installed"
        return result

    # Resolve Parquet Source Path(s)
    s3_bucket = os.getenv("S3_BUCKET_NAME", "observability-demo-telemetry-lake-596090776030")
    s3_endpoint = os.getenv("S3_ENDPOINT_URL", "https://s3.us-east-2.amazonaws.com")
    if not parquet_path:
        if os.getenv("AWS_LAMBDA_FUNCTION_NAME") or is_aws_endpoint(s3_endpoint):
            parquet_source = _resolve_s3_parquet_sources(s3_bucket, lookback_hours)
        else:
            # Check local docker buffer first, then local S3
            local_buf = Path(os.getenv("BUFFER_DIR", "/tmp/telemetry_buffer"))
            local_files = list(local_buf.glob("**/*.parquet"))
            if local_files:
                parquet_source = f"{local_buf}/**/*.parquet"
            else:
                parquet_source = f"s3://{s3_bucket}/**/*.parquet"
    else:
        parquet_source = parquet_path

    is_s3_source = (
        isinstance(parquet_source, list)
        or (isinstance(parquet_source, str) and parquet_source.startswith("s3://"))
    )
    if isinstance(parquet_source, list):
        read_parquet_expr = "read_parquet([" + ", ".join(f"'{p}'" for p in parquet_source) + "])"
    else:
        read_parquet_expr = f"read_parquet('{parquet_source}')"

    # 1. Connect DuckDB & Load Extensions
    con = duckdb.connect(":memory:")
    try:
        if is_s3_source:
            _configure_duckdb_s3(con, s3_endpoint, s3_bucket)

        # Materialize recent lookback rows ONCE in memory so S3 is scanned only 1x instead of 4x
        try:
            con.execute(f"""
                CREATE TEMP TABLE _audit_src AS
                SELECT
                    TRY_CAST(timestamp_iso AS TIMESTAMP) AS ts,
                    timestamp_ns,
                    telemetry_type,
                    service_name,
                    event_name,
                    attributes,
                    raw_payload
                FROM {read_parquet_expr}
                WHERE TRY_CAST(timestamp_iso AS TIMESTAMP) >= current_timestamp - INTERVAL {lookback_hours} HOUR;
            """)
            cnt_check = con.execute("SELECT count(*) FROM _audit_src;").fetchone()[0]
            if cnt_check == 0:
                result["status"] = "skipped"
                result["message"] = "No parquet records found in lookback window to summarize."
                result["elapsed_ms"] = round((time.time() - t_start) * 1000, 2)
                return result
        except Exception as scan_err:
            logger.info("No Parquet lake files available yet: %s", scan_err)
            result["status"] = "skipped"
            result["message"] = f"No Parquet lake files available: {scan_err}"
            result["elapsed_ms"] = round((time.time() - t_start) * 1000, 2)
            return result

        # 2. Extract Hourly Summaries via DuckDB Vectorized Aggregation
        hourly_sql = """
        WITH parsed AS (
            SELECT
                ts,
                service_name,
                COALESCE(
                    NULLIF(regexp_extract(raw_payload, '"endpoint":\\s*"([^"]+)"', 1), ''),
                    NULLIF(regexp_extract(attributes, '"endpoint":\\s*"([^"]+)"', 1), ''),
                    '/'
                ) AS endpoint,
                COALESCE(
                    NULLIF(regexp_extract(service_name, 'observability-([a-z]+)-app', 1), ''),
                    'python'
                ) AS language,
                COALESCE(TRY_CAST(regexp_extract(raw_payload, '"status_code":\\s*([0-9]+)', 1) AS INT), 200) AS status_code,
                COALESCE(TRY_CAST(regexp_extract(raw_payload, '"response_time_seconds":\\s*([0-9.]+)', 1) AS DOUBLE), 0.005) AS duration_sec
            FROM _audit_src
            WHERE (telemetry_type = 'log' OR event_name ILIKE '%audit%')
        )
        SELECT
            date_trunc('hour', ts) AS hour_bucket,
            service_name,
            endpoint,
            language,
            count(*) AS total_calls,
            sum(CASE WHEN status_code < 400 THEN 1 ELSE 0 END) AS success_calls,
            sum(CASE WHEN status_code >= 400 THEN 1 ELSE 0 END) AS error_calls,
            round(avg(duration_sec), 4) AS avg_duration_sec,
            round(quantile_cont(duration_sec, 0.95), 4) AS p95_duration_sec,
            round(max(duration_sec), 4) AS max_duration_sec
        FROM parsed
        WHERE ts IS NOT NULL
        GROUP BY 1, 2, 3, 4
        ORDER BY 1 DESC;
        """
        hourly_rows = con.execute(hourly_sql).fetchall()

        # 3. Extract Deduplicated Dimensions
        dims_sql = """
        WITH parsed AS (
            SELECT
                ts,
                service_name,
                COALESCE(
                    NULLIF(regexp_extract(raw_payload, '"endpoint":\\s*"([^"]+)"', 1), ''),
                    '/'
                ) AS endpoint,
                COALESCE(
                    NULLIF(regexp_extract(service_name, 'observability-([a-z]+)-app', 1), ''),
                    'python'
                ) AS language,
                COALESCE(
                    NULLIF(regexp_extract(raw_payload, '"user_agent":\\s*"([^"]+)"', 1), ''),
                    'canary/synthetic-pulse'
                ) AS user_agent
            FROM _audit_src
        )
        SELECT
            endpoint,
            service_name,
            language,
            user_agent,
            count(*) AS hit_count,
            min(ts) AS first_seen,
            max(ts) AS last_seen
        FROM parsed
        WHERE ts IS NOT NULL
        GROUP BY 1, 2, 3, 4;
        """
        dim_rows = con.execute(dims_sql).fetchall()

        # 4. Extract Anomalies & Error Events
        anomaly_sql = """
        SELECT
            ts AS occurred_at,
            service_name,
            COALESCE(NULLIF(regexp_extract(raw_payload, '"endpoint":\\s*"([^"]+)"', 1), ''), '/') AS endpoint,
            COALESCE(TRY_CAST(regexp_extract(raw_payload, '"status_code":\\s*([0-9]+)', 1) AS INT), 500) AS status_code,
            COALESCE(TRY_CAST(regexp_extract(raw_payload, '"response_time_seconds":\\s*([0-9.]+)', 1) AS DOUBLE), 0.5) AS duration_sec,
            attributes,
            raw_payload
        FROM _audit_src
        WHERE (
            COALESCE(TRY_CAST(regexp_extract(raw_payload, '"status_code":\\s*([0-9]+)', 1) AS INT), 200) >= 400
            OR event_name ILIKE '%error%'
            OR event_name ILIKE '%fault%'
        )
        ORDER BY timestamp_ns DESC
        LIMIT 50;
        """
        anomaly_rows = con.execute(anomaly_sql).fetchall()

    finally:
        con.close()

    # 5. Connect to Postgres & Batch Ingest in a Single Transaction
    host = (pg_conn_params or {}).get("host") or os.getenv("POSTGRES_HOST", "localhost")
    port = int((pg_conn_params or {}).get("port") or os.getenv("POSTGRES_PORT", 5432))
    dbname = (pg_conn_params or {}).get("dbname") or os.getenv("POSTGRES_DB", "observability")
    user = (pg_conn_params or {}).get("user") or os.getenv("POSTGRES_USER", "postgres")
    password = (pg_conn_params or {}).get("password") or os.getenv("POSTGRES_PASSWORD", "")
    sslmode = "require" if is_aws_endpoint(host) else "prefer"

    # If RDS IAM auth is required and no password provided
    if not password and is_aws_endpoint(host):
        try:
            import boto3
            rds = boto3.client("rds", region_name=os.getenv("AWS_REGION", "us-east-2"))
            password = rds.generate_db_auth_token(DBHostname=host, Port=port, DBUsername=user)
        except Exception as e:
            logger.debug("RDS IAM auth token generation skipped: %s", e)

    conn = None
    last_conn_err = None
    for attempt in range(2):
        try:
            conn = psycopg2.connect(
                host=host,
                port=port,
                dbname=dbname,
                user=user,
                password=password,
                sslmode=sslmode,
                connect_timeout=30,
                application_name="audit-lake-summarizer"
            )
            break
        except Exception as c_err:
            last_conn_err = c_err
            if attempt == 0 and is_aws_endpoint(host):
                logger.info("Waiting for Aurora Serverless v2 cold-resume before retry: %s", c_err)
                time.sleep(3)
            else:
                raise last_conn_err
    conn.autocommit = False

    try:
        cur = conn.cursor()
        # Ensure target schema exists
        cur.execute(SUMMARIZED_TABLES_DDL)

        # A. Upsert Hourly Summaries
        if hourly_rows:
            upsert_hourly_query = """
            INSERT INTO audit_log_hourly_summary (
                hour_bucket, service_name, endpoint, language,
                total_calls, success_calls, error_calls,
                avg_duration_sec, p95_duration_sec, max_duration_sec,
                last_synced_at
            ) VALUES %s
            ON CONFLICT (hour_bucket, service_name, endpoint) DO UPDATE SET
                language = EXCLUDED.language,
                total_calls = EXCLUDED.total_calls,
                success_calls = EXCLUDED.success_calls,
                error_calls = EXCLUDED.error_calls,
                avg_duration_sec = EXCLUDED.avg_duration_sec,
                p95_duration_sec = EXCLUDED.p95_duration_sec,
                max_duration_sec = EXCLUDED.max_duration_sec,
                last_synced_at = now();
            """
            rows_with_now = [r + (datetime.now(timezone.utc),) for r in hourly_rows]
            psycopg2.extras.execute_values(cur, upsert_hourly_query, rows_with_now)
            result["hourly_summaries"] = len(hourly_rows)

        # B. Upsert Deduplicated Dimensions
        if dim_rows:
            # Check if audit_dimensions table exists
            cur.execute("SELECT 1 FROM information_schema.tables WHERE table_name = 'audit_dimensions';")
            if cur.fetchone():
                dim_payloads = []
                for d in dim_rows:
                    ep, svc, lang, ua, hits, first_s, last_s = d
                    raw_hash = f"{ep}|{svc}|{lang}|{ua}".encode("utf-8")
                    dim_hash = hashlib.md5(raw_hash).hexdigest()
                    dim_payloads.append((dim_hash, ep, svc, lang, ua, hits, first_s, last_s))

                upsert_dims_query = """
                INSERT INTO audit_dimensions (
                    dimension_hash, endpoint, service_name, language, user_agent,
                    hit_count, first_seen, last_seen
                ) VALUES %s
                ON CONFLICT (dimension_hash) DO UPDATE SET
                    hit_count = audit_dimensions.hit_count + EXCLUDED.hit_count,
                    last_seen = GREATEST(audit_dimensions.last_seen, EXCLUDED.last_seen);
                """
                psycopg2.extras.execute_values(cur, upsert_dims_query, dim_payloads)
                result["dimensions_upserted"] = len(dim_payloads)

        # C. Insert Anomalies
        if anomaly_rows:
            anom_payloads = []
            for an in anomaly_rows:
                ts, svc, ep, sc, dur, attrs, raw = an
                attrs_json = json.dumps(json.loads(attrs)) if attrs else None
                raw_json = json.dumps(json.loads(raw)) if raw else None
                anom_payloads.append((ts, svc, ep, sc, dur, attrs_json, raw_json))

            insert_anom_query = """
            INSERT INTO audit_anomalies (
                occurred_at, service_name, endpoint, status_code,
                duration_sec, error_details, raw_payload
            ) VALUES %s;
            """
            psycopg2.extras.execute_values(cur, insert_anom_query, anom_payloads)
            result["anomalies_recorded"] = len(anomaly_rows)

        conn.commit()
        result["status"] = "success"

        # D. Consolidate daily AWS Quotas & AST Query Fingerprints into this single daily connection
        should_consolidate = (
            consolidate_extras
            if consolidate_extras is not None
            else (not os.getenv("PYTEST_CURRENT_TEST"))
        )
        if should_consolidate:
            try:
                try:
                    from canary.aws_quotas import capture_service_quotas_snapshot
                except ImportError:
                    from aws_quotas import capture_service_quotas_snapshot
                snap = capture_service_quotas_snapshot(get_conn_or_conn=conn)
                result["quotas_synced"] = snap.get("total_quotas", 0)
            except Exception as q_err:
                logger.debug("Daily consolidated quotas sync skipped: %s", q_err)
            try:
                try:
                    from canary.sql_ast import correlate_pg_stat_statements
                except ImportError:
                    from sql_ast import correlate_pg_stat_statements
                fps = correlate_pg_stat_statements(conn)
                result["fingerprints_synced"] = len(fps)
            except Exception as fp_err:
                logger.debug("Daily consolidated fingerprint sync skipped: %s", fp_err)
    except Exception as pg_err:
        conn.rollback()
        logger.error("Postgres batch ingestion failed: %s", pg_err)
        result["status"] = "error"
        result["error"] = str(pg_err)
    finally:
        conn.close()

    result["elapsed_ms"] = round((time.time() - t_start) * 1000, 2)
    logger.info("Audit Lakehouse Summarization complete: %s", result)
    return result


if __name__ == "__main__":
    res = sync_audit_lake_to_postgres()
    print(json.dumps(res, indent=2, default=str))
