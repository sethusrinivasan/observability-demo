"""
canary/s3_compactor.py — Daily S3 Parquet Lakehouse Compactor & SRE Telemetry Emitter

Consolidates fragmented small Parquet files in S3 (e.g., 5-minute flush artifacts)
into larger Snappy-compressed columnar Parquet objects (up to 10 MB) partitioned by
day (`telemetry/year=YYYY/month=MM/day=DD/`).

Observability follows Google SRE Four Golden Signals:
- Latency: CompactionDurationMs, S3ReadDurationMs, S3WriteDurationMs
- Traffic: FilesScanned, FilesCompacted, FilesDeleted, OutputFilesCreated, RowsCompacted, BytesRead, BytesWritten
- Errors: CompactionErrors, ErrorRatePct
- Saturation: SmallFileRatioBeforePct, SmallFileRatioAfterPct, MemoryUsedMB, MemoryUtilizationPct, ObjectReductionPct

Metrics are emitted via low-cardinality AWS CloudWatch Embedded Metric Format (EMF)
and optionally via OTLP HTTP/Protobuf to the telemetry collector.
"""

from collections import defaultdict
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import logging
import os
import re
import resource
import sys
import time
import urllib.parse
import uuid

import boto3
from botocore.client import Config as BotoConfig
import pyarrow as pa
import pyarrow.parquet as pq

try:
    from opentelemetry import metrics as otel_metrics
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.resources import DEPLOYMENT_ENVIRONMENT, SERVICE_NAME, Resource
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter as HttpMetricExporter
    HAS_OTEL = True
except ImportError:
    HAS_OTEL = False

logger = logging.getLogger("s3-compactor")
if not logger.handlers:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

DEFAULT_TARGET_BYTES = int(os.getenv("MAX_PARQUET_FILE_SIZE_BYTES", str(10 * 1024 * 1024)))
DEFAULT_SMALL_THRESHOLD_BYTES = int(os.getenv("COMPACT_THRESHOLD_BYTES", str(8 * 1024 * 1024)))
DEFAULT_MIN_AGE_SECONDS = int(os.getenv("COMPACT_MIN_AGE_SECONDS", "600"))
DEFAULT_PREFIX = os.getenv("COMPACT_PREFIX", "telemetry/")
EMF_NAMESPACE = os.getenv("SRE_EMF_NAMESPACE", "Observability/S3Compactor")

_DAY_PARTITION_RE = re.compile(r"^(.*?year=\d{4}/month=\d{2}/day=\d{2})/")

_OTEL_INSTRUMENTS = None


def _get_otel_instruments():
    """Initialize low-cardinality OTLP metric instruments once if OTLP endpoint is configured."""
    global _OTEL_INSTRUMENTS
    if _OTEL_INSTRUMENTS is not None:
        return _OTEL_INSTRUMENTS

    endpoint = (os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT") or "").strip().rstrip("/")
    if not HAS_OTEL or not endpoint or os.getenv("PYTEST_CURRENT_TEST"):
        _OTEL_INSTRUMENTS = {}
        return _OTEL_INSTRUMENTS

    metric_target = f"{endpoint}/v1/metrics" if not endpoint.endswith("/v1/metrics") else endpoint
    env_name = os.getenv("ENVIRONMENT", "production" if os.getenv("AWS_LAMBDA_FUNCTION_NAME") else "local-dev")
    res = Resource(attributes={
        SERVICE_NAME: "observability-s3-compactor",
        DEPLOYMENT_ENVIRONMENT: env_name,
    })
    reader = PeriodicExportingMetricReader(
        HttpMetricExporter(endpoint=metric_target),
        export_interval_millis=60000,
    )
    provider = MeterProvider(resource=res, metric_readers=[reader])
    meter = provider.get_meter("s3-compactor")
    _OTEL_INSTRUMENTS = {
        "provider": provider,
        "duration_ms": meter.create_histogram("s3.compactor.duration_ms", unit="ms", description="S3 compaction latency"),
        "files_compacted": meter.create_counter("s3.compactor.files_compacted", description="Source Parquet files compacted"),
        "files_deleted": meter.create_counter("s3.compactor.files_deleted", description="Obsolete small files deleted"),
        "rows_compacted": meter.create_counter("s3.compactor.rows_compacted", description="Rows written into compacted Parquet"),
        "bytes_saved": meter.create_counter("s3.compactor.bytes_saved", unit="By", description="Net storage bytes saved"),
        "errors": meter.create_counter("s3.compactor.errors", description="Compaction failures"),
    }
    return _OTEL_INSTRUMENTS


def _get_s3_client():
    region = os.getenv("AWS_REGION", "us-east-2")
    endpoint = os.getenv("S3_ENDPOINT_URL", "")
    is_aws = bool(
        os.getenv("AWS_LAMBDA_FUNCTION_NAME")
        or os.getenv("AWS_SESSION_TOKEN")
        or (endpoint and "amazonaws.com" in endpoint)
        or not endpoint
    )
    kwargs = {"region_name": region}
    if not is_aws and endpoint:
        kwargs["endpoint_url"] = endpoint
        kwargs["aws_access_key_id"] = os.getenv("AWS_ACCESS_KEY_ID", "test")
        kwargs["aws_secret_access_key"] = os.getenv("AWS_SECRET_ACCESS_KEY", "test")
        kwargs["config"] = BotoConfig(signature_version="s3v4", s3={"addressing_style": "path"})
    return boto3.client("s3", **kwargs)


def _get_process_memory_mb() -> float:
    """Return current process peak RSS in megabytes."""
    rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "darwin":
        return round(rss_kb / (1024.0 * 1024.0), 2)
    return round(rss_kb / 1024.0, 2)


def emit_sre_emf_metrics(metrics_payload: dict) -> dict:
    """
    Emit AWS CloudWatch Embedded Metric Format (EMF) JSON to stdout using
    low-cardinality dimensions (Service, Environment) per Google SRE best practices.
    """
    env_name = os.getenv("ENVIRONMENT", "production" if os.getenv("AWS_LAMBDA_FUNCTION_NAME") else "local-dev")
    mem_limit_mb = float(os.getenv("AWS_LAMBDA_FUNCTION_MEMORY_SIZE", "512") or 512)
    mem_used_mb = float(metrics_payload.get("MemoryUsedMB", _get_process_memory_mb()))
    mem_util_pct = round(min(100.0, (mem_used_mb / max(1.0, mem_limit_mb)) * 100.0), 2)

    metric_defs = [
        {"Name": "CompactionDurationMs", "Unit": "Milliseconds"},
        {"Name": "S3ReadDurationMs", "Unit": "Milliseconds"},
        {"Name": "S3WriteDurationMs", "Unit": "Milliseconds"},
        {"Name": "FilesScanned", "Unit": "Count"},
        {"Name": "FilesCompacted", "Unit": "Count"},
        {"Name": "FilesDeleted", "Unit": "Count"},
        {"Name": "OutputFilesCreated", "Unit": "Count"},
        {"Name": "RowsCompacted", "Unit": "Count"},
        {"Name": "BytesRead", "Unit": "Bytes"},
        {"Name": "BytesWritten", "Unit": "Bytes"},
        {"Name": "CompactionErrors", "Unit": "Count"},
        {"Name": "ErrorRatePct", "Unit": "Percent"},
        {"Name": "SmallFileRatioBeforePct", "Unit": "Percent"},
        {"Name": "SmallFileRatioAfterPct", "Unit": "Percent"},
        {"Name": "ObjectReductionPct", "Unit": "Percent"},
        {"Name": "MemoryUsedMB", "Unit": "Megabytes"},
        {"Name": "MemoryUtilizationPct", "Unit": "Percent"},
    ]

    emf_doc = {
        "_aws": {
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [
                {
                    "Namespace": EMF_NAMESPACE,
                    "Dimensions": [["Service", "Environment"]],
                    "Metrics": metric_defs,
                }
            ],
        },
        "Service": "observability-s3-compactor",
        "Environment": env_name,
        "Bucket": metrics_payload.get("bucket", ""),
        "Status": metrics_payload.get("status", "success"),
        "CompactionDurationMs": round(float(metrics_payload.get("elapsed_ms", 0.0)), 2),
        "S3ReadDurationMs": round(float(metrics_payload.get("s3_read_ms", 0.0)), 2),
        "S3WriteDurationMs": round(float(metrics_payload.get("s3_write_ms", 0.0)), 2),
        "FilesScanned": int(metrics_payload.get("files_scanned", 0)),
        "FilesCompacted": int(metrics_payload.get("files_compacted", 0)),
        "FilesDeleted": int(metrics_payload.get("files_deleted", 0)),
        "OutputFilesCreated": int(metrics_payload.get("output_files_created", 0)),
        "RowsCompacted": int(metrics_payload.get("rows_compacted", 0)),
        "BytesRead": int(metrics_payload.get("bytes_read", 0)),
        "BytesWritten": int(metrics_payload.get("bytes_written", 0)),
        "CompactionErrors": int(metrics_payload.get("errors_count", 0)),
        "ErrorRatePct": round(float(metrics_payload.get("error_rate_pct", 0.0)), 2),
        "SmallFileRatioBeforePct": round(float(metrics_payload.get("small_file_ratio_before_pct", 0.0)), 2),
        "SmallFileRatioAfterPct": round(float(metrics_payload.get("small_file_ratio_after_pct", 0.0)), 2),
        "ObjectReductionPct": round(float(metrics_payload.get("object_reduction_pct", 0.0)), 2),
        "MemoryUsedMB": mem_used_mb,
        "MemoryUtilizationPct": mem_util_pct,
    }
    print(json.dumps(emf_doc), flush=True)

    # Also export via OTLP if configured
    otel = _get_otel_instruments()
    if otel:
        attrs = {"service": "observability-s3-compactor", "environment": env_name}
        try:
            otel["duration_ms"].record(emf_doc["CompactionDurationMs"], attrs)
            otel["files_compacted"].add(emf_doc["FilesCompacted"], attrs)
            otel["files_deleted"].add(emf_doc["FilesDeleted"], attrs)
            otel["rows_compacted"].add(emf_doc["RowsCompacted"], attrs)
            saved = max(0, emf_doc["BytesRead"] - emf_doc["BytesWritten"])
            if saved:
                otel["bytes_saved"].add(saved, attrs)
            if emf_doc["CompactionErrors"]:
                otel["errors"].add(emf_doc["CompactionErrors"], attrs)
            otel["provider"].force_flush(timeout_millis=3000)
        except Exception as otel_err:
            logger.debug("OTLP compaction export skipped: %s", otel_err)

    return emf_doc


def _day_partition_prefix(key: str) -> str:
    """Extract day-level partition prefix (e.g. telemetry/year=2026/month=12/day=12)."""
    m = _DAY_PARTITION_RE.match(key)
    if m:
        return m.group(1)
    parts = key.rsplit("/", 1)
    return parts[0] if len(parts) > 1 else ""


def _write_compacted_chunks(
    tables: list[pa.Table],
    target_bytes: int,
) -> list[tuple[bytes, int]]:
    """
    Merge Arrow tables, sort by timestamp_ns when present, and emit Snappy Parquet
    buffers bounded by target_bytes. Returns list of (parquet_bytes, row_count).
    """
    if not tables:
        return []

    merged = pa.concat_tables(tables, promote_options="permissive")
    if "timestamp_ns" in merged.column_names and merged.num_rows > 1:
        try:
            merged = merged.sort_by("timestamp_ns")
        except Exception:
            pass

    total_rows = merged.num_rows
    if total_rows == 0:
        return []

    def _serialize(tbl: pa.Table) -> bytes:
        buf = io.BytesIO()
        pq.write_table(tbl, buf, compression="snappy", use_dictionary=True)
        return buf.getvalue()

    whole_bytes = _serialize(merged)
    if len(whole_bytes) <= target_bytes or total_rows == 1:
        return [(whole_bytes, total_rows)]

    # Split proportionally into <= target_bytes chunks
    est_chunks = max(2, (len(whole_bytes) + target_bytes - 1) // target_bytes)
    rows_per_chunk = max(1, (total_rows + est_chunks - 1) // est_chunks)
    outputs: list[tuple[bytes, int]] = []
    offset = 0
    while offset < total_rows:
        slice_tbl = merged.slice(offset, rows_per_chunk)
        chunk_bytes = _serialize(slice_tbl)
        # Safety shrink if a slice exceeds target_bytes
        cur_len = slice_tbl.num_rows
        while len(chunk_bytes) > target_bytes and cur_len > 1:
            cur_len = max(1, cur_len // 2)
            slice_tbl = merged.slice(offset, cur_len)
            chunk_bytes = _serialize(slice_tbl)
        outputs.append((chunk_bytes, slice_tbl.num_rows))
        offset += slice_tbl.num_rows
    return outputs


def compact_s3_parquet_lake(
    bucket: str | None = None,
    prefix: str = DEFAULT_PREFIX,
    target_bytes: int = DEFAULT_TARGET_BYTES,
    small_threshold_bytes: int = DEFAULT_SMALL_THRESHOLD_BYTES,
    min_age_seconds: int = DEFAULT_MIN_AGE_SECONDS,
    dry_run: bool = False,
    s3_client=None,
) -> dict:
    """
    Scan an S3 Parquet prefix, group small Parquet files (< small_threshold_bytes)
    by day partition, merge them into <= target_bytes Snappy Parquet files, verify
    row counts, upload compacted objects, and delete superseded small objects.
    """
    t_start = time.time()
    bucket_name = bucket or os.getenv("S3_BUCKET_NAME", "observability-demo-telemetry-lake-596090776030")
    s3 = s3_client or _get_s3_client()
    now_ts = time.time()

    s3_read_ms = 0.0
    s3_write_ms = 0.0
    files_scanned = 0
    small_files_before = 0
    files_compacted = 0
    files_deleted = 0
    output_files_created = 0
    rows_compacted = 0
    bytes_read = 0
    bytes_written = 0
    partitions_compacted = 0
    errors: list[str] = []

    # 1. List candidate Parquet objects
    t_list = time.time()
    partition_groups: dict[str, list[dict]] = defaultdict(list)
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket_name, Prefix=prefix):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            size = int(obj["Size"])
            if not key.endswith(".parquet"):
                continue
            files_scanned += 1
            if size < small_threshold_bytes:
                small_files_before += 1
            last_mod = obj.get("LastModified")
            if last_mod is not None:
                lm_ts = last_mod.timestamp() if hasattr(last_mod, "timestamp") else float(last_mod)
                if (now_ts - lm_ts) < min_age_seconds:
                    continue
            if size >= small_threshold_bytes:
                continue
            day_pfx = _day_partition_prefix(key)
            partition_groups[day_pfx].append({"key": key, "size": size})
    s3_read_ms += (time.time() - t_list) * 1000.0

    # 2. Compact each day partition that has >= 2 small Parquet files
    for day_pfx, objs in sorted(partition_groups.items()):
        if len(objs) < 2:
            continue

        # Process in batches up to ~40 MB raw compressed input per batch to stay well within Lambda RAM
        batch: list[dict] = []
        batch_bytes = 0
        batches: list[list[dict]] = []
        for obj in objs:
            if batch and (batch_bytes + obj["size"] > 40 * 1024 * 1024):
                batches.append(batch)
                batch = []
                batch_bytes = 0
            batch.append(obj)
            batch_bytes += obj["size"]
        if batch:
            batches.append(batch)

        for part_batch in batches:
            if len(part_batch) < 2:
                continue
            tables: list[pa.Table] = []
            source_keys: list[str] = []
            batch_in_bytes = 0
            batch_in_rows = 0

            t_r = time.time()
            for obj in part_batch:
                try:
                    resp = s3.get_object(Bucket=bucket_name, Key=obj["key"])
                    raw = resp["Body"].read()
                    tbl = pq.read_table(io.BytesIO(raw))
                    tables.append(tbl)
                    source_keys.append(obj["key"])
                    batch_in_bytes += len(raw)
                    batch_in_rows += tbl.num_rows
                except Exception as read_err:
                    errors.append(f"read {obj['key']}: {read_err}")
            s3_read_ms += (time.time() - t_r) * 1000.0

            if len(tables) < 2:
                continue

            try:
                chunks = _write_compacted_chunks(tables, target_bytes=target_bytes)
            except Exception as merge_err:
                errors.append(f"merge {day_pfx}: {merge_err}")
                continue

            written_rows = sum(rc for _, rc in chunks)
            if written_rows != batch_in_rows:
                errors.append(f"row count mismatch in {day_pfx}: expected {batch_in_rows}, got {written_rows}")
                continue

            if dry_run:
                partitions_compacted += 1
                files_compacted += len(source_keys)
                output_files_created += len(chunks)
                rows_compacted += written_rows
                bytes_read += batch_in_bytes
                bytes_written += sum(len(b) for b, _ in chunks)
                continue

            # Upload new compacted files BEFORE deleting source files
            t_w = time.time()
            run_id = uuid.uuid4().hex[:8]
            uploaded_keys: list[str] = []
            upload_failed = False
            batch_out_bytes = 0
            for idx, (chunk_bytes, _rc) in enumerate(chunks):
                out_key = f"{day_pfx}/compacted_{int(time.time())}_{run_id}_{idx:03d}.parquet" if day_pfx else f"compacted_{int(time.time())}_{run_id}_{idx:03d}.parquet"
                try:
                    s3.put_object(Bucket=bucket_name, Key=out_key, Body=chunk_bytes, ContentType="application/octet-stream")
                    uploaded_keys.append(out_key)
                    batch_out_bytes += len(chunk_bytes)
                except Exception as put_err:
                    upload_failed = True
                    errors.append(f"put {out_key}: {put_err}")
                    break

            if upload_failed:
                # Roll back partial uploads; keep source keys intact
                for uk in uploaded_keys:
                    try:
                        s3.delete_object(Bucket=bucket_name, Key=uk)
                    except Exception:
                        pass
                s3_write_ms += (time.time() - t_w) * 1000.0
                continue

            # Delete superseded source keys in batches of 1000
            deleted_in_batch = 0
            for i in range(0, len(source_keys), 1000):
                del_chunk = [{"Key": k} for k in source_keys[i:i + 1000] if k not in uploaded_keys]
                if not del_chunk:
                    continue
                try:
                    del_resp = s3.delete_objects(Bucket=bucket_name, Delete={"Objects": del_chunk})
                    deleted_in_batch += len(del_chunk) - len(del_resp.get("Errors", []))
                    for d_err in del_resp.get("Errors", []):
                        errors.append(f"delete {d_err.get('Key')}: {d_err.get('Message')}")
                except Exception as del_err:
                    errors.append(f"delete_objects {day_pfx}: {del_err}")
            s3_write_ms += (time.time() - t_w) * 1000.0

            partitions_compacted += 1
            files_compacted += len(source_keys)
            files_deleted += deleted_in_batch
            output_files_created += len(uploaded_keys)
            rows_compacted += written_rows
            bytes_read += batch_in_bytes
            bytes_written += batch_out_bytes

    elapsed_ms = (time.time() - t_start) * 1000.0
    remaining_files = max(0, files_scanned - files_deleted + output_files_created)
    small_after = max(0, small_files_before - files_compacted)
    small_ratio_before = round((small_files_before / files_scanned) * 100.0, 2) if files_scanned else 0.0
    small_ratio_after = round((small_after / remaining_files) * 100.0, 2) if remaining_files else 0.0
    obj_reduction_pct = round(((files_scanned - remaining_files) / files_scanned) * 100.0, 2) if files_scanned else 0.0
    error_rate_pct = round((len(errors) / max(1, files_scanned)) * 100.0, 2) if errors else 0.0
    status = "error" if (errors and files_compacted == 0) else ("partial_success" if errors else "success")

    summary = {
        "status": status,
        "dry_run": dry_run,
        "bucket": bucket_name,
        "prefix": prefix,
        "files_scanned": files_scanned,
        "small_files_before": small_files_before,
        "files_compacted": files_compacted,
        "files_deleted": files_deleted,
        "output_files_created": output_files_created,
        "remaining_files_est": remaining_files,
        "partitions_compacted": partitions_compacted,
        "rows_compacted": rows_compacted,
        "bytes_read": bytes_read,
        "bytes_written": bytes_written,
        "s3_read_ms": round(s3_read_ms, 2),
        "s3_write_ms": round(s3_write_ms, 2),
        "elapsed_ms": round(elapsed_ms, 2),
        "small_file_ratio_before_pct": small_ratio_before,
        "small_file_ratio_after_pct": small_ratio_after,
        "object_reduction_pct": obj_reduction_pct,
        "errors_count": len(errors),
        "error_rate_pct": error_rate_pct,
        "errors": errors[:20],
        "MemoryUsedMB": _get_process_memory_mb(),
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
    }
    emit_sre_emf_metrics(summary)
    return summary


def start_compactor_server(port: int | None = None) -> None:
    """Minimal LWA-compatible HTTP server for the dedicated observability-s3-compactor Lambda."""
    listen_port = int(port or os.getenv("PORT", "8086"))

    class CompactorHandler(BaseHTTPRequestHandler):
        def _send_json(self, code: int, payload: dict) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            path = urllib.parse.urlparse(self.path).path
            if path in ("/", "/health"):
                self._send_json(200, {"status": "healthy", "service": "observability-s3-compactor"})
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self):
            path = urllib.parse.urlparse(self.path).path
            if path in ("/compact", "/api/s3/compact"):
                length = int(self.headers.get("Content-Length", 0))
                raw_body = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    body = json.loads(raw_body.decode("utf-8") or "{}")
                except Exception:
                    body = {}
                res = compact_s3_parquet_lake(
                    bucket=body.get("bucket"),
                    prefix=body.get("prefix", DEFAULT_PREFIX),
                    dry_run=bool(body.get("dry_run", False)),
                    min_age_seconds=int(body.get("min_age_seconds", DEFAULT_MIN_AGE_SECONDS)),
                )
                code = 200 if res["status"] in ("success", "partial_success") else 500
                self._send_json(code, res)
                return
            self._send_json(404, {"error": "not found"})

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("0.0.0.0", listen_port), CompactorHandler)
    logger.info("S3 Compactor server listening on 0.0.0.0:%d", listen_port)
    server.serve_forever()


if __name__ == "__main__":
    start_compactor_server()
