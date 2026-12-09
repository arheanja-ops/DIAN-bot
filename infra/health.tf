# Estado de salud del monitoreo (racha de rondas fallidas). La Lambda lo lee y lo
# escribe en cada ronda del cron para avisar solo cuando lleva horas sin consultar.
# Parámetro estándar de SSM: sin costo (el tier avanzado sí cobra; no se usa).
resource "aws_ssm_parameter" "health" {
  name  = "/${var.project}/health"
  type  = "String"
  tier  = "Standard"
  value = "{}"

  lifecycle {
    ignore_changes = [value]
  }
}

resource "aws_iam_role_policy" "health_rw" {
  name = "${var.project}-health-rw"
  role = aws_iam_role.lambda.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["ssm:GetParameter", "ssm:PutParameter"]
      Resource = aws_ssm_parameter.health.arn
    }]
  })
}
