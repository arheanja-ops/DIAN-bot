# --- Función Lambda (imagen de contenedor) ---
resource "aws_lambda_function" "scraper" {
  function_name = "${var.project}-scraper"
  role          = aws_iam_role.lambda.arn
  package_type  = "Image"
  image_uri     = local.image_uri
  architectures = ["arm64"]
  memory_size   = var.lambda_memory_mb
  timeout       = var.lambda_timeout_s

  # Chromium + artefactos de Playwright llenan /tmp (512MB por defecto) y causan
  # ENOSPC en el launch. 2GB da margen holgado; el costo extra sobre 512MB es ínfimo.
  ephemeral_storage {
    size = var.lambda_ephemeral_mb
  }

  environment {
    variables = {
      DIAN_TIPO_ATENCION = var.dian_tipo_atencion
      DIAN_CATEGORIA     = var.dian_categoria
      NOTIFY_MODE        = var.notify_mode
      TZ                 = "America/Bogota"
      STATE_PATH         = "/tmp/last.json"
      HISTORY_PATH       = "/tmp/history.jsonl"
      # Nombres de los parámetros SSM con los secretos (el handler los lee).
      SSM_TOKEN_PARAM          = aws_ssm_parameter.telegram_token.name
      SSM_CHAT_ID_PARAM        = aws_ssm_parameter.telegram_chat_id.name
      SSM_WEBHOOK_SECRET_PARAM = aws_ssm_parameter.webhook_secret.name
      SSM_HEALTH_PARAM         = aws_ssm_parameter.health.name
    }
  }

  # La imagen la publica el pipeline de la app; Terraform no debe forzar
  # rollback al tag anterior en cada plan.
  lifecycle {
    ignore_changes = [image_uri]
  }
}

resource "aws_cloudwatch_log_group" "lambda" {
  name              = "/aws/lambda/${aws_lambda_function.scraper.function_name}"
  retention_in_days = 14
}

# --- EventBridge Scheduler: L-V 07:00–17:00 Bogotá cada N minutos ---
resource "aws_scheduler_schedule" "poll" {
  name = "${var.project}-poll"

  flexible_time_window {
    mode = "OFF"
  }

  schedule_expression          = var.schedule_expression
  schedule_expression_timezone = "America/Bogota"

  target {
    arn      = aws_lambda_function.scraper.arn
    role_arn = aws_iam_role.scheduler.arn
  }
}

# --- Heartbeat: aviso de inicio de jornada (L-V 07:00 Bogotá) ---
resource "aws_scheduler_schedule" "heartbeat_start" {
  name = "${var.project}-heartbeat-start"

  flexible_time_window {
    mode = "OFF"
  }

  schedule_expression          = "cron(0 7 ? * MON-FRI *)"
  schedule_expression_timezone = "America/Bogota"

  target {
    arn      = aws_lambda_function.scraper.arn
    role_arn = aws_iam_role.scheduler.arn
    input    = jsonencode({ action = "heartbeat", phase = "start" })
  }
}

# --- Heartbeat: aviso de fin de jornada (L-V 17:00 Bogotá) ---
resource "aws_scheduler_schedule" "heartbeat_end" {
  name = "${var.project}-heartbeat-end"

  flexible_time_window {
    mode = "OFF"
  }

  schedule_expression          = "cron(0 17 ? * MON-FRI *)"
  schedule_expression_timezone = "America/Bogota"

  target {
    arn      = aws_lambda_function.scraper.arn
    role_arn = aws_iam_role.scheduler.arn
    input    = jsonencode({ action = "heartbeat", phase = "end" })
  }
}
resource "aws_iam_role" "scheduler" {
  name = "${var.project}-scheduler-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "scheduler.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy" "scheduler_invoke" {
  name = "${var.project}-scheduler-invoke"
  role = aws_iam_role.scheduler.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "lambda:InvokeFunction"
      Resource = aws_lambda_function.scraper.arn
    }]
  })
}
