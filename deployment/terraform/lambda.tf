# ---------------------------------------------------------------------------
# 1. Polyglot Microservices on 128 MB Graviton MicroVMs (Firecracker)
# ---------------------------------------------------------------------------
locals {
  microservices_config = {
    "c" = {
      image_name  = "observability-c-app"
      port        = 8080
      memory_size = 128
    }
    "rust" = {
      image_name  = "observability-rust-app"
      port        = 8081
      memory_size = 128
    }
    "go" = {
      image_name  = "observability-go-app"
      port        = 8080
      memory_size = 128
    }
    "node" = {
      image_name  = "observability-node-app"
      port        = 8080
      memory_size = 128
    }
    "python" = {
      image_name  = "observability-python-app"
      port        = 5000
      memory_size = 256
    }
    "dotnet" = {
      image_name  = "observability-dotnet-app"
      port        = 8080
      memory_size = 128
    }
    "php" = {
      image_name  = "observability-php-app"
      port        = 8080
      memory_size = 128
    }
    "swift" = {
      image_name   = "observability-swift-app"
      port         = 8080
      memory_size  = 128
      architecture = "x86_64"
    }
    "java" = {
      image_name  = "observability-java-app"
      port        = 8080
      memory_size = var.java_memory_size
    }
  }
}

resource "aws_lambda_function" "apps" {
  for_each      = local.microservices_config
  function_name = "observability-${each.key}-app"
  role          = aws_iam_role.microservice_role.arn
  package_type  = "Image"
  image_uri     = "${local.service_image_urls[each.value.image_name]}:latest"
  architectures = [lookup(each.value, "architecture", "arm64")]
  memory_size   = each.value.memory_size
  timeout       = each.key == "java" ? 30 : 15

  environment {
    variables = {
      PORT                              = tostring(each.value.port)
      AWS_LWA_READINESS_CHECK_PATH      = "/version"
      AWS_LWA_INVOKE_MODE               = "buffered"
      AWS_LWA_POOL_IDLE_TIMEOUT_SECONDS = "0"
      # Frugal Lakehouse Audit Architecture:
      # MicroVMs emit telemetry and raw audit events through the OTel Collector & Parquet Lake.
      # Synchronous direct database writes are disabled to allow Aurora Serverless v2 to auto-pause to 0.0 ACU.
      POSTGRES_HOST               = ""
      POSTGRES_PORT               = tostring(var.aurora_db_port)
      POSTGRES_DB                 = var.aurora_db_name
      POSTGRES_USER               = ""
      POSTGRES_PASSWORD           = ""
      APPLICATION_NAME            = "observability-${each.key}-app"
      DATABASE_URL                = each.key == "rust" ? "postgres://observability:observability@127.0.0.1:5432/observability?application_name=observability-${each.key}-app" : ""
      SPRING_DATASOURCE_URL       = ""
      SPRING_DATASOURCE_USERNAME  = ""
      SPRING_DATASOURCE_PASSWORD  = ""
      MAX_DB_CONNECTIONS          = "0" # Frugal pool cap per MicroVM
      OTEL_EXPORTER_OTLP_ENDPOINT = trimsuffix(aws_lambda_function_url.collector_url.function_url, "/")
      OTEL_EXPORTER_OTLP_PROTOCOL = "http/protobuf"
    }
  }

  lifecycle {
    ignore_changes = [image_uri]
  }
}

resource "aws_lambda_function_url" "apps_url" {
  for_each           = aws_lambda_function.apps
  function_name      = each.value.function_name
  authorization_type = "NONE"

  cors {
    allow_credentials = false
    allow_origins     = ["*"]
    allow_methods     = ["*"]
    allow_headers     = ["*"]
    max_age           = 86400
  }
}

# ---------------------------------------------------------------------------
# 2. Custom High-Throughput Telemetry Receiver (Lambda MicroVM)
# ---------------------------------------------------------------------------
resource "aws_lambda_function" "collector" {
  function_name                  = "observability-telemetry-collector"
  role                           = aws_iam_role.collector_role.arn
  package_type                   = "Image"
  image_uri                      = "${local.service_image_urls["custom-telemetry-receiver"]}:latest"
  architectures                  = ["arm64"]
  memory_size                    = 256
  timeout                        = 30
  reserved_concurrent_executions = var.collector_reserved_concurrency

  environment {
    variables = {
      PORT                              = "4318"
      AWS_LWA_READINESS_CHECK_PATH      = "/health"
      AWS_LWA_INVOKE_MODE               = "buffered"
      AWS_LWA_POOL_IDLE_TIMEOUT_SECONDS = "0"
      S3_BUCKET_NAME                    = local.bucket_name
      S3_ENDPOINT_URL                   = "https://s3.${var.aws_region}.amazonaws.com"
      BUFFER_DIR                        = "/tmp/telemetry_buffer"
      MAX_PARQUET_FILE_SIZE_BYTES       = "10485760" # 10 MB Compaction limit
      DRAIN_BATCH_SIZE                  = "1000"
    }
  }

  lifecycle {
    ignore_changes = [image_uri]
  }
}

resource "aws_lambda_function_url" "collector_url" {
  function_name      = aws_lambda_function.collector.function_name
  authorization_type = "NONE"

  cors {
    allow_credentials = false
    allow_origins     = ["*"]
    allow_methods     = ["*"]
    allow_headers     = ["*"]
    max_age           = 86400
  }
}

# ---------------------------------------------------------------------------
# 3. Canary Dashboard & DuckDB OLAP Engine (Lambda Web Function)
# ---------------------------------------------------------------------------
resource "aws_lambda_function" "canary" {
  function_name = "observability-canary-dashboard"
  role          = aws_iam_role.canary_role.arn
  package_type  = "Image"
  image_uri     = "${local.service_image_urls["observability-canary"]}:latest"
  architectures = ["arm64"]
  memory_size   = 512 # 512 MB accommodates DuckDB in-process OLAP execution
  timeout       = 60

  environment {
    variables = {
      PORT                              = "8085"
      AWS_LWA_READINESS_CHECK_PATH      = "/health"
      AWS_LWA_INVOKE_MODE               = "buffered"
      AWS_LWA_POOL_IDLE_TIMEOUT_SECONDS = "0"
      CANARY_TPM                        = "6"
      CANARY_RATE_UNIT                  = "TPM"
      S3_BUCKET_NAME                    = local.bucket_name
      S3_ENDPOINT_URL                   = "https://s3.${var.aws_region}.amazonaws.com"
      TELEMETRY_RECEIVER_URL            = trimsuffix(aws_lambda_function_url.collector_url.function_url, "/")
      OTEL_EXPORTER_OTLP_ENDPOINT       = trimsuffix(aws_lambda_function_url.collector_url.function_url, "/")
      OTEL_EXPORTER_OTLP_PROTOCOL       = "http/protobuf"
      POSTGRES_HOST                     = var.aurora_db_host
      POSTGRES_PORT                     = tostring(var.aurora_db_port)
      POSTGRES_DB                       = var.aurora_db_name
      POSTGRES_USER                     = var.aurora_db_user
      POSTGRES_PASSWORD                 = var.aurora_db_password
      FRUGAL_LAKEHOUSE_MODE             = "1"
      MAX_DB_CONNECTIONS                = "0"
      APPLICATION_NAME                  = "observability-canary-dashboard"
      C_APP_BASE_URL                    = aws_lambda_function_url.apps_url["c"].function_url
      RUST_APP_BASE_URL                 = aws_lambda_function_url.apps_url["rust"].function_url
      GO_APP_BASE_URL                   = aws_lambda_function_url.apps_url["go"].function_url
      NODE_APP_BASE_URL                 = aws_lambda_function_url.apps_url["node"].function_url
      PYTHON_APP_BASE_URL               = aws_lambda_function_url.apps_url["python"].function_url
      APP_BASE_URL                      = aws_lambda_function_url.apps_url["python"].function_url
      DOTNET_APP_BASE_URL               = aws_lambda_function_url.apps_url["dotnet"].function_url
      PHP_APP_BASE_URL                  = aws_lambda_function_url.apps_url["php"].function_url
      SWIFT_APP_BASE_URL                = aws_lambda_function_url.apps_url["swift"].function_url
      JAVA_APP_BASE_URL                 = aws_lambda_function_url.apps_url["java"].function_url
    }
  }

  lifecycle {
    ignore_changes = [image_uri]
  }
}

resource "aws_lambda_function_url" "canary_url" {
  function_name      = aws_lambda_function.canary.function_name
  authorization_type = "NONE"

  cors {
    allow_credentials = false
    allow_origins     = ["*"]
    allow_methods     = ["*"]
    allow_headers     = ["*"]
    max_age           = 86400
  }
}

resource "aws_lambda_permission" "canary_url_allow" {
  statement_id           = "FunctionURLAllowPublicAccess"
  action                 = "lambda:InvokeFunctionUrl"
  function_name          = aws_lambda_function.canary.function_name
  principal              = "*"
  function_url_auth_type = "NONE"
}

resource "aws_lambda_permission" "canary_url_invoke" {
  statement_id  = "FunctionURLInvokeFunction"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.canary.function_name
  principal     = "*"
}

resource "aws_lambda_permission" "collector_url_allow" {
  statement_id           = "FunctionURLAllowPublicAccess"
  action                 = "lambda:InvokeFunctionUrl"
  function_name          = aws_lambda_function.collector.function_name
  principal              = "*"
  function_url_auth_type = "NONE"
}

resource "aws_lambda_permission" "collector_url_invoke" {
  statement_id  = "FunctionURLInvokeFunction"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.collector.function_name
  principal     = "*"
}

resource "aws_lambda_permission" "apps_url_invoke" {
  for_each      = aws_lambda_function.apps
  statement_id  = "FunctionURLInvokeFunction"
  action        = "lambda:InvokeFunction"
  function_name = each.value.function_name
  principal     = "*"
}

# ---------------------------------------------------------------------------
# 4. CloudWatch Operational Alarms for Microservice & Collector Invocations
# ---------------------------------------------------------------------------
resource "aws_cloudwatch_metric_alarm" "microservice_errors" {
  for_each            = aws_lambda_function.apps
  alarm_name          = "${each.value.function_name}-invocation-errors"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "Errors"
  namespace           = "AWS/Lambda"
  period              = 60
  statistic           = "Sum"
  threshold           = 0
  alarm_description   = "Triggered when ${each.value.function_name} encounters runtime init or invocation errors"
  treat_missing_data  = "notBreaching"

  dimensions = {
    FunctionName = each.value.function_name
  }
}

# ---------------------------------------------------------------------------
# 5. Daily S3 Parquet Lakehouse Compactor Lambda & SRE Golden-Signal Alarms
# ---------------------------------------------------------------------------
resource "aws_cloudwatch_log_group" "s3_compactor" {
  name              = "/aws/lambda/observability-s3-compactor"
  retention_in_days = 3
}

resource "aws_lambda_function" "s3_compactor" {
  function_name = "observability-s3-compactor"
  role          = aws_iam_role.canary_role.arn
  package_type  = "Image"
  image_uri     = "${local.service_image_urls["observability-canary"]}:latest"
  architectures = ["arm64"]
  memory_size   = 512
  timeout       = 300

  image_config {
    command = ["python", "s3_compactor.py"]
  }

  environment {
    variables = {
      PORT                              = "8086"
      AWS_LWA_READINESS_CHECK_PATH      = "/health"
      AWS_LWA_INVOKE_MODE               = "buffered"
      AWS_LWA_POOL_IDLE_TIMEOUT_SECONDS = "0"
      ENVIRONMENT                       = var.environment
      S3_BUCKET_NAME                    = local.bucket_name
      S3_ENDPOINT_URL                   = "https://s3.${var.aws_region}.amazonaws.com"
      MAX_PARQUET_FILE_SIZE_BYTES       = "10485760" # 10 MB compaction target
      COMPACT_THRESHOLD_BYTES           = "8388608"  # Compact objects < 8 MB
      COMPACT_MIN_AGE_SECONDS           = "600"      # Skip objects written in last 10 min
      COMPACT_PREFIX                    = "telemetry/"
      SRE_EMF_NAMESPACE                 = "Observability/S3Compactor"
      OTEL_EXPORTER_OTLP_ENDPOINT       = trimsuffix(aws_lambda_function_url.collector_url.function_url, "/")
      OTEL_EXPORTER_OTLP_PROTOCOL       = "http/protobuf"
    }
  }

  depends_on = [aws_cloudwatch_log_group.s3_compactor]

  lifecycle {
    ignore_changes = [image_uri]
  }
}

resource "aws_cloudwatch_metric_alarm" "s3_compactor_invocation_errors" {
  alarm_name          = "observability-s3-compactor-invocation-errors"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "Errors"
  namespace           = "AWS/Lambda"
  period              = 300
  statistic           = "Sum"
  threshold           = 0
  alarm_description   = "Google SRE Error Golden Signal: S3 compactor Lambda invocation failure"
  treat_missing_data  = "notBreaching"

  dimensions = {
    FunctionName = aws_lambda_function.s3_compactor.function_name
  }
}

resource "aws_cloudwatch_metric_alarm" "s3_compactor_slo_errors" {
  alarm_name          = "observability-s3-compactor-slo-errors"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "CompactionErrors"
  namespace           = "Observability/S3Compactor"
  period              = 300
  statistic           = "Sum"
  threshold           = 0
  alarm_description   = "Google SRE Error Golden Signal: S3 Parquet compaction object/row-count error"
  treat_missing_data  = "notBreaching"

  dimensions = {
    Service     = "observability-s3-compactor"
    Environment = var.environment
  }
}
