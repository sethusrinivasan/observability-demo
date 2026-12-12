"""
tests/test_s3_compactor.py
Unit tests for canary/s3_compactor.py covering:
1. Day-partition compaction of small Parquet files into <= 10 MB Snappy objects.
2. Row-count integrity verification and timestamp_ns sorting.
3. Safety guards: min_age_seconds skips recent files; upload failure preserves source files.
4. Google SRE Four Golden Signals CloudWatch EMF payload structure and low-cardinality dimensions.
"""

import io
import json
from datetime import datetime, timezone, timedelta

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from canary.s3_compactor import compact_s3_parquet_lake, emit_sre_emf_metrics


def _make_parquet_bytes(rows: list[dict]) -> bytes:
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
    tbl = pa.Table.from_pylist(rows, schema=schema)
    buf = io.BytesIO()
    pq.write_table(tbl, buf, compression="snappy")
    return buf.getvalue()


class FakeS3Client:
    def __init__(self, objects: dict[str, tuple[bytes, datetime]], fail_put: bool = False):
        # key -> (bytes, last_modified)
        self.objects = dict(objects)
        self.fail_put = fail_put

    def get_paginator(self, name: str):
        assert name == "list_objects_v2"
        parent = self

        class Paginator:
            def paginate(self, Bucket, Prefix=""):
                contents = [
                    {"Key": k, "Size": len(v[0]), "LastModified": v[1]}
                    for k, v in sorted(parent.objects.items())
                    if k.startswith(Prefix)
                ]
                yield {"Contents": contents}

        return Paginator()

    def get_object(self, Bucket, Key):
        data, _ = self.objects[Key]
        return {"Body": io.BytesIO(data)}

    def put_object(self, Bucket, Key, Body, ContentType=None):
        if self.fail_put:
            raise RuntimeError("simulated put failure")
        self.objects[Key] = (Body, datetime.now(timezone.utc))

    def delete_object(self, Bucket, Key):
        self.objects.pop(Key, None)

    def delete_objects(self, Bucket, Delete):
        for obj in Delete.get("Objects", []):
            self.objects.pop(obj["Key"], None)
        return {"Deleted": Delete.get("Objects", []), "Errors": []}


def test_compacts_day_partition_and_preserves_rows(capsys):
    old_ts = datetime.now(timezone.utc) - timedelta(hours=2)
    recent_ts = datetime.now(timezone.utc) - timedelta(seconds=30)

    b1 = _make_parquet_bytes([
        {
            "event_id": "e2",
            "timestamp_ns": 200,
            "timestamp_iso": "2026-12-11T01:00:00Z",
            "telemetry_type": "log",
            "service_name": "observability-python-app",
            "event_name": "audit",
            "attributes": "{}",
            "raw_payload": "{}",
        }
    ])
    b2 = _make_parquet_bytes([
        {
            "event_id": "e1",
            "timestamp_ns": 100,
            "timestamp_iso": "2026-12-11T00:00:00Z",
            "telemetry_type": "log",
            "service_name": "observability-go-app",
            "event_name": "audit",
            "attributes": "{}",
            "raw_payload": "{}",
        }
    ])
    b_recent = _make_parquet_bytes([
        {
            "event_id": "e3",
            "timestamp_ns": 300,
            "timestamp_iso": "2026-12-11T02:00:00Z",
            "telemetry_type": "metric",
            "service_name": "observability-rust-app",
            "event_name": "m",
            "attributes": "{}",
            "raw_payload": "{}",
        }
    ])

    fake_s3 = FakeS3Client({
        "telemetry/year=2026/month=12/day=11/hour=00/a.parquet": (b1, old_ts),
        "telemetry/year=2026/month=12/day=11/hour=01/b.parquet": (b2, old_ts),
        "telemetry/year=2026/month=12/day=11/hour=02/recent.parquet": (b_recent, recent_ts),
        "telemetry/quotas/latest.json": (b"{}", old_ts),
    })

    res = compact_s3_parquet_lake(
        bucket="test-bucket",
        prefix="telemetry/",
        min_age_seconds=600,
        s3_client=fake_s3,
    )

    assert res["status"] == "success"
    assert res["files_scanned"] == 3
    assert res["files_compacted"] == 2
    assert res["files_deleted"] == 2
    assert res["output_files_created"] == 1
    assert res["rows_compacted"] == 2
    assert res["errors_count"] == 0

    # Recent file and JSON metadata must remain untouched
    assert "telemetry/year=2026/month=12/day=11/hour=02/recent.parquet" in fake_s3.objects
    assert "telemetry/quotas/latest.json" in fake_s3.objects

    compacted_keys = [k for k in fake_s3.objects if "compacted_" in k]
    assert len(compacted_keys) == 1
    tbl = pq.read_table(io.BytesIO(fake_s3.objects[compacted_keys[0]][0]))
    assert tbl.num_rows == 2
    # Sorted by timestamp_ns
    assert tbl.column("timestamp_ns").to_pylist() == [100, 200]

    # Verify Google SRE Golden Signals EMF stdout log
    out_lines = [line for line in capsys.readouterr().out.strip().splitlines() if '"_aws"' in line]
    assert len(out_lines) == 1
    emf = json.loads(out_lines[0])
    cw = emf["_aws"]["CloudWatchMetrics"][0]
    assert cw["Namespace"] == "Observability/S3Compactor"
    assert cw["Dimensions"] == [["Service", "Environment"]]  # Low cardinality only
    metric_names = {m["Name"] for m in cw["Metrics"]}
    for required in (
        "CompactionDurationMs",
        "FilesScanned",
        "FilesCompacted",
        "CompactionErrors",
        "ErrorRatePct",
        "SmallFileRatioBeforePct",
        "SmallFileRatioAfterPct",
        "MemoryUtilizationPct",
    ):
        assert required in metric_names


def test_compaction_preserves_sources_on_upload_error():
    old_ts = datetime.now(timezone.utc) - timedelta(hours=2)
    b1 = _make_parquet_bytes([
        {
            "event_id": "e1",
            "timestamp_ns": 100,
            "timestamp_iso": "2026-12-11T00:00:00Z",
            "telemetry_type": "log",
            "service_name": "svc",
            "event_name": "audit",
            "attributes": "{}",
            "raw_payload": "{}",
        }
    ])
    fake_s3 = FakeS3Client(
        {
            "telemetry/year=2026/month=12/day=11/hour=00/a.parquet": (b1, old_ts),
            "telemetry/year=2026/month=12/day=11/hour=01/b.parquet": (b1, old_ts),
        },
        fail_put=True,
    )

    res = compact_s3_parquet_lake(bucket="test-bucket", min_age_seconds=600, s3_client=fake_s3)
    assert res["status"] == "error"
    assert res["files_deleted"] == 0
    assert len(fake_s3.objects) == 2


def test_emit_sre_emf_metrics_caps_dimensions(capsys):
    doc = emit_sre_emf_metrics({"bucket": "b", "elapsed_ms": 12.5, "files_scanned": 5})
    assert doc["_aws"]["CloudWatchMetrics"][0]["Dimensions"] == [["Service", "Environment"]]
    assert doc["CompactionDurationMs"] == 12.5
    assert doc["FilesScanned"] == 5
