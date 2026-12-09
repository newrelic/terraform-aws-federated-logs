# Two roles so that the scheduled job can never write: table_health reads,
# table_health_fix reads and writes. tests/table_health.tftest.hcl pins both.

locals {
  table_health_assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "glue.amazonaws.com" } }]
  })

  table_health_glue_arns = [
    "arn:aws:glue:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:catalog",
    "arn:aws:glue:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:database/${var.glue_catalog_db_name}",
    "arn:aws:glue:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:table/${var.glue_catalog_db_name}/*",
  ]

  table_health_read_statements = [
    {
      Sid      = "GlueCatalogRead"
      Effect   = "Allow"
      Action   = ["glue:GetDatabase", "glue:GetTables", "glue:GetTable"]
      Resource = local.table_health_glue_arns
    },
    {
      Sid      = "GlueOptimizerRead"
      Effect   = "Allow"
      Action   = ["glue:GetTableOptimizer", "glue:ListTableOptimizerRuns"]
      Resource = local.table_health_glue_arns
    },
    {
      Sid      = "DataRead"
      Effect   = "Allow"
      Action   = ["s3:GetObject"]
      Resource = ["arn:aws:s3:::${var.s3_bucket_name}/*"]
    },
    {
      # ListBucket turns a missing object into 404 instead of 403, which the
      # footer checks report as F3.
      Sid      = "DataList"
      Effect   = "Allow"
      Action   = ["s3:ListBucket"]
      Resource = ["arn:aws:s3:::${var.s3_bucket_name}"]
    },
    {
      Sid      = "JobCodeRead"
      Effect   = "Allow"
      Action   = ["s3:GetObject"]
      Resource = ["arn:aws:s3:::${aws_s3_bucket.newrelic_artifacts.bucket}/scripts/*"]
    },
    {
      Sid      = "ReportWrite"
      Effect   = "Allow"
      Action   = ["s3:PutObject"]
      Resource = ["arn:aws:s3:::${aws_s3_bucket.newrelic_artifacts.bucket}/table-health/*"]
    },
    {
      # Attribution asks whether the optimizer role can read the table location.
      Sid      = "OptimizerRoleSimulate"
      Effect   = "Allow"
      Action   = ["iam:SimulatePrincipalPolicy"]
      Resource = [var.glue_service_role_arn]
    },
    {
      Sid      = "Logs"
      Effect   = "Allow"
      Action   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
      Resource = ["arn:aws:logs:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:log-group:/aws-glue/*"]
    },
  ]

  table_health_secret_statements = var.table_health_newrelic_key_secret_arn == null ? [] : [
    {
      Sid      = "NewRelicKeyRead"
      Effect   = "Allow"
      Action   = ["secretsmanager:GetSecretValue"]
      Resource = [var.table_health_newrelic_key_secret_arn]
    },
  ]

  table_health_fix_statements = [
    {
      Sid      = "TableMetadataWrite"
      Effect   = "Allow"
      Action   = ["s3:PutObject"]
      Resource = [for t in keys(local.all_tables) : "arn:aws:s3:::${var.s3_bucket_name}/${var.glue_catalog_db_name}/${t}/metadata/*"]
    },
    {
      Sid      = "CorruptedWrite"
      Effect   = "Allow"
      Action   = ["s3:PutObject"]
      Resource = ["arn:aws:s3:::${var.s3_bucket_name}/corrupted/*"]
    },
    {
      Sid      = "GlueTableCommit"
      Effect   = "Allow"
      Action   = ["glue:UpdateTable"]
      Resource = local.table_health_glue_arns
    },
    {
      Sid      = "GlueOptimizerUpdate"
      Effect   = "Allow"
      Action   = ["glue:UpdateTableOptimizer"]
      Resource = local.table_health_glue_arns
    },
    {
      # UpdateTableOptimizer sends the optimizer's roleArn, so Glue checks that
      # the caller may pass that role, and only that role.
      Sid      = "PassOptimizerRole"
      Effect   = "Allow"
      Action   = ["iam:PassRole"]
      Resource = [var.glue_service_role_arn]
    },
  ]
}

resource "aws_iam_role" "table_health" {
  name               = local.table_health_job_name
  assume_role_policy = local.table_health_assume_role_policy
}

resource "aws_iam_role_policy" "table_health" {
  name   = "table-health-read"
  role   = aws_iam_role.table_health.id
  policy = jsonencode({ Version = "2012-10-17", Statement = concat(local.table_health_read_statements, local.table_health_secret_statements) })
}

resource "aws_iam_role" "table_health_fix" {
  name               = local.table_health_fix_job_name
  assume_role_policy = local.table_health_assume_role_policy
}

resource "aws_iam_role_policy" "table_health_fix" {
  name = "table-health-fix"
  role = aws_iam_role.table_health_fix.id
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = concat(local.table_health_read_statements, local.table_health_fix_statements, local.table_health_secret_statements)
  })
}
