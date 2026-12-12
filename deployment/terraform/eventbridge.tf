locals {
  lwa_eventbridge_routes = {
    collector_flush = { path = "/flush", request_id = "eventbridge-collector-flush" }
    canary_pulse    = { path = "/api/trigger-cycle", request_id = "eventbridge-canary-pulse" }
    audit_lake_sync = { path = "/api/audit/sync-postgres", request_id = "eventbridge-audit-lake-daily-sync" }
    s3_compaction   = { path = "/compact", request_id = "eventbridge-s3-daily-compaction" }
  }

  # AWS Lambda Web Adapter (LWA) requires API Gateway v2 HTTP event fields
  # (`version`, `rawPath`, `requestContext.http.method`) to dispatch EventBridge payloads.
  lwa_eventbridge_events = {
    for k, cfg in local.lwa_eventbridge_routes : k => {
      version         = "2.0"
      routeKey        = "POST ${cfg.path}"
      rawPath         = cfg.path
      rawQueryString  = ""
      headers         = { "content-type" = "application/json" }
      body            = "{}"
      isBase64Encoded = false
      requestContext = {
        http = {
          method    = "POST"
          path      = cfg.path
          protocol  = "HTTP/1.1"
          sourceIp  = "127.0.0.1"
          userAgent = "EventBridge-Scheduled"
        }
        requestId = cfg.request_id
      }
    }
  }
}

# 1. EventBridge 5-Minute Flush Safeguard for Collector Lambda
resource "aws_cloudwatch_event_rule" "collector_flush" {
  count               = var.enable_eventbridge_cron ? 1 : 0
  name                = "observability-collector-5min-flush"
  description         = "Triggers /flush on collector Lambda every 5 minutes to prevent stale telemetry in /tmp"
  schedule_expression = "rate(5 minutes)"
}

resource "aws_cloudwatch_event_target" "collector_flush_target" {
  count     = var.enable_eventbridge_cron ? 1 : 0
  rule      = aws_cloudwatch_event_rule.collector_flush[0].name
  target_id = "CollectorFlushTarget"
  arn       = aws_lambda_function.collector.arn
  input     = jsonencode(local.lwa_eventbridge_events.collector_flush)
}

resource "aws_lambda_permission" "eventbridge_flush" {
  count         = var.enable_eventbridge_cron ? 1 : 0
  statement_id  = "AllowExecutionFromEventBridgeFlush"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.collector.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.collector_flush[0].arn
}

# 2. EventBridge 1-Minute Synthetic Canary Trigger
resource "aws_cloudwatch_event_rule" "canary_pulse" {
  count               = var.enable_eventbridge_cron ? 1 : 0
  name                = "observability-canary-1min-pulse"
  description         = "Triggers canary synthetic load pulse every 1 minute"
  schedule_expression = "rate(1 minute)"
}

resource "aws_cloudwatch_event_target" "canary_pulse_target" {
  count     = var.enable_eventbridge_cron ? 1 : 0
  rule      = aws_cloudwatch_event_rule.canary_pulse[0].name
  target_id = "CanaryPulseTarget"
  arn       = aws_lambda_function.canary.arn
  input     = jsonencode(local.lwa_eventbridge_events.canary_pulse)
}

resource "aws_lambda_permission" "eventbridge_canary" {
  count         = var.enable_eventbridge_cron ? 1 : 0
  statement_id  = "AllowExecutionFromEventBridgeCanary"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.canary.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.canary_pulse[0].arn
}

# 3. EventBridge Daily Audit Lakehouse Summarizer (06:15 UTC)
# Scheduled between daily cost collection (06:00 UTC) and CDC replication (06:30 UTC)
# to keep Aurora warm for all maintenance tasks within a single ~30-minute window.
resource "aws_cloudwatch_event_rule" "audit_lake_sync" {
  count               = var.enable_eventbridge_cron ? 1 : 0
  name                = "observability-audit-lake-daily-sync"
  description         = "Triggers daily vectorized summarization of S3 Parquet audit lake into Postgres"
  schedule_expression = "cron(15 6 * * ? *)"
}

resource "aws_cloudwatch_event_target" "audit_lake_sync_target" {
  count     = var.enable_eventbridge_cron ? 1 : 0
  rule      = aws_cloudwatch_event_rule.audit_lake_sync[0].name
  target_id = "AuditLakeSyncTarget"
  arn       = aws_lambda_function.canary.arn
  input     = jsonencode(local.lwa_eventbridge_events.audit_lake_sync)
}

resource "aws_lambda_permission" "eventbridge_audit_sync" {
  count         = var.enable_eventbridge_cron ? 1 : 0
  statement_id  = "AllowExecutionFromEventBridgeAuditSync"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.canary.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.audit_lake_sync[0].arn
}

# 4. EventBridge Daily S3 Parquet Lakehouse Compaction (05:00 UTC)
# Compacts fragmented 5-minute flush Parquet files into <= 10 MB Snappy chunks
# before the 06:15 UTC DuckDB-to-Aurora summarization window.
resource "aws_cloudwatch_event_rule" "s3_daily_compaction" {
  count               = var.enable_eventbridge_cron ? 1 : 0
  name                = "observability-s3-daily-compaction"
  description         = "Triggers daily S3 Parquet compaction into <= 10 MB Snappy files with SRE metrics"
  schedule_expression = "cron(0 5 * * ? *)"
}

resource "aws_cloudwatch_event_target" "s3_daily_compaction_target" {
  count     = var.enable_eventbridge_cron ? 1 : 0
  rule      = aws_cloudwatch_event_rule.s3_daily_compaction[0].name
  target_id = "S3DailyCompactionTarget"
  arn       = aws_lambda_function.s3_compactor.arn
  input     = jsonencode(local.lwa_eventbridge_events.s3_compaction)
}

resource "aws_lambda_permission" "eventbridge_s3_compaction" {
  count         = var.enable_eventbridge_cron ? 1 : 0
  statement_id  = "AllowExecutionFromEventBridgeS3Compaction"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.s3_compactor.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.s3_daily_compaction[0].arn
}
