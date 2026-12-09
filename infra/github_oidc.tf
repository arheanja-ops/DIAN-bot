# --- OIDC para GitHub Actions (deploy sin llaves estáticas) ---
# Permite que los workflows del repo asuman un rol en AWS vía token OIDC.

variable "github_repo" {
  description = "owner/repo autorizado a asumir el rol de deploy."
  type        = string
  default     = "arheanja-ops/DIAN-bot"
}

variable "github_org" {
  description = "Organización de GitHub (para el patrón de sub con IDs)."
  type        = string
  default     = "arheanja-ops"
}

resource "aws_iam_openid_connect_provider" "github" {
  url             = "https://token.actions.githubusercontent.com"
  client_id_list  = ["sts.amazonaws.com"]
  # Los dos thumbprints que ya tiene el provider en AWS. Si falta alguno, Terraform
  # intenta quitarlo y el rol de CI no tiene permiso para hacerlo (403).
  thumbprint_list = [
    "6938fd4d98bab03faadb97b34396831e3780aea1",
    "1c58a3a8518e8759bf075b76b750d4f2df264fcd",
  ]
}

data "aws_iam_policy_document" "github_assume" {
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    effect  = "Allow"

    principals {
      type        = "Federated"
      identifiers = [aws_iam_openid_connect_provider.github.arn]
    }

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }

    # El `sub` de este repo incluye IDs numéricos de org y repo
    # (repo:arheanja-ops@<id>/DIAN-bot@<id>:...), así que usamos comodines que
    # restringen al org y repo concretos sin ser "scoped to all".
    condition {
      test     = "StringLike"
      variable = "token.actions.githubusercontent.com:sub"
      values   = ["repo:${var.github_org}*/DIAN-bot*:*"]
    }
  }
}

resource "aws_iam_role" "github_deploy" {
  name               = "${var.project}-github-deploy"
  assume_role_policy = data.aws_iam_policy_document.github_assume.json
}

# Permisos de deploy. Este rol lo usan ambos pipelines (app.yml e infra.yml):
# push a ECR + update Lambda (app) y gestión de la infra vía Terraform (infra).
resource "aws_iam_role_policy" "github_deploy" {
  name = "${var.project}-github-deploy"
  role = aws_iam_role.github_deploy.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "EcrAuth"
        Effect   = "Allow"
        Action   = ["ecr:GetAuthorizationToken"]
        Resource = "*"
      },
      {
        Sid    = "EcrPush"
        Effect = "Allow"
        Action = [
          "ecr:BatchCheckLayerAvailability",
          "ecr:CompleteLayerUpload",
          "ecr:InitiateLayerUpload",
          "ecr:PutImage",
          "ecr:UploadLayerPart",
          "ecr:BatchGetImage",
          "ecr:GetDownloadUrlForLayer",
        ]
        Resource = aws_ecr_repository.scraper.arn
      },
      {
        Sid      = "LambdaDeploy"
        Effect   = "Allow"
        Action   = ["lambda:UpdateFunctionCode", "lambda:GetFunction"]
        Resource = aws_lambda_function.scraper.arn
      },
      {
        # Gestión de la infra vía Terraform (infra.yml). Amplio por necesidad
        # del plan/apply; acotado a los servicios que usa este proyecto.
        Sid    = "InfraManage"
        Effect = "Allow"
        Action = [
          "ecr:*",
          "lambda:*",
          "apigateway:*",
          "scheduler:*",
          "ssm:*",
          "logs:*",
          "budgets:*",
          "iam:GetRole",
          "iam:PassRole",
          "iam:CreateRole",
          "iam:DeleteRole",
          "iam:PutRolePolicy",
          "iam:DeleteRolePolicy",
          "iam:GetRolePolicy",
          "iam:ListRolePolicies",
          "iam:ListAttachedRolePolicies",
          "iam:AttachRolePolicy",
          "iam:DetachRolePolicy",
          "iam:TagRole",
          "iam:GetOpenIDConnectProvider",
        ]
        Resource = "*"
      },
      {
        Sid    = "TerraformState"
        Effect = "Allow"
        Action = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:ListBucket"]
        Resource = [
          "arn:aws:s3:::dianbot-tfstate-${local.account_id}",
          "arn:aws:s3:::dianbot-tfstate-${local.account_id}/*",
        ]
      },
    ]
  })
}

output "github_deploy_role_arn" {
  description = "ARN del rol que asumen los GitHub Actions vía OIDC."
  value       = aws_iam_role.github_deploy.arn
}
