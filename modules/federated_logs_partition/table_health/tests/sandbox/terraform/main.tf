# Table health lab: three setups whose tables carry induced compaction blockers.
# Apply only through ../lab.sh, which targets the table health resources of the
# partition module; a plain `terraform apply` would try to create the whole setup.

terraform {
  required_version = ">= 1.6.0"
  required_providers {
    aws      = { source = "hashicorp/aws", version = ">= 6.36.0" }
    newrelic = { source = "newrelic/newrelic", version = ">= 3.91.0" }
    archive  = { source = "hashicorp/archive", version = ">= 2.4" }
    null     = { source = "hashicorp/null", version = ">= 3.0" }
  }
}

variable "region" {
  type    = string
  default = "us-west-2"
}

# Glue checks at CreateTableOptimizer that the role can read the table, so the denial is added after the
# role_denied table's optimizer exists: apply with false, create the optimizers, then apply with true.
variable "deny_role_denied_read" {
  type    = bool
  default = true
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { purpose = "table-health-lab" }
  }
}

# Required by the partition module; none of the targeted resources uses it.
provider "newrelic" {
  account_id = 1
  api_key    = "NRAK-UNUSED-BY-TARGETED-RESOURCES"
  region     = "US"
}

data "aws_caller_identity" "current" {}

locals {
  # setup kind -> partition table keys (the module requires the Log_ prefix)
  setups = {
    dup = ["Log_dup_separate_manifests", "Log_dup_merged_manifest", "Log_dup_inconsistent", "Log_dup_over_cap"]
    file = ["Log_settled_small_files", "Log_type_mismatch_convertible", "Log_type_mismatch_unconvertible",
      "Log_case_collision_columns", "Log_rle_page_version_v2", "Log_truncated_parquet",
    "Log_duplicate_column_file", "Log_poisoned_file_in_hour"]
    infra = ["Log_wide_files", "Log_huge_values", "Log_wide_stats_manifests", "Log_role_denied"]
  }
  account = data.aws_caller_identity.current.account_id

  # The table whose location the optimizer role may not read (an infrastructure fault).
  role_denied_location = "th_lab_infra/newrelic_fed_logs_th_lab_infra_log_role_denied"
}

resource "aws_s3_bucket" "data" {
  for_each      = local.setups
  bucket        = "th-lab-${each.key}-${local.account}-${var.region}"
  force_destroy = true
}

resource "aws_glue_catalog_database" "lab" {
  for_each = local.setups
  name     = "th_lab_${each.key}"
}

resource "aws_iam_role" "optimizer" {
  name = "th-lab-glue-optimizer"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "glue.amazonaws.com" } }]
  })
}

resource "aws_iam_role_policy" "optimizer" {
  name = "th-lab-glue-optimizer"
  role = aws_iam_role.optimizer.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Sid      = "Data"
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
        Resource = [for b in aws_s3_bucket.data : "${b.arn}/*"]
      },
      {
        Sid      = "List"
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = [for b in aws_s3_bucket.data : b.arn]
      },
      {
        Sid    = "Catalog"
        Effect = "Allow"
        Action = ["glue:GetDatabase", "glue:GetTable", "glue:GetTables", "glue:UpdateTable",
        "glue:GetTableOptimizer", "glue:ListTableOptimizerRuns"]
        Resource = concat(
          ["arn:aws:glue:${var.region}:${local.account}:catalog"],
          [for d in aws_glue_catalog_database.lab : "arn:aws:glue:${var.region}:${local.account}:database/${d.name}"],
          [for d in aws_glue_catalog_database.lab : "arn:aws:glue:${var.region}:${local.account}:table/${d.name}/*"],
        )
      },
      {
        Sid      = "Logs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = ["arn:aws:logs:${var.region}:${local.account}:log-group:/aws-glue/*"]
      },
      ], var.deny_role_denied_read ? [
      {
        Sid      = "InducedFaultDenyRead"
        Effect   = "Deny"
        Action   = ["s3:GetObject"]
        Resource = ["${aws_s3_bucket.data["infra"].arn}/${local.role_denied_location}/*"]
      },
    ] : [])
  })
}

module "setup" {
  source   = "../../../.."
  for_each = local.setups

  setup_name               = "th-lab-${each.key}"
  setup_id                 = "table-health-lab"
  newrelic_account_id      = 1
  region                   = var.region
  s3_bucket_name           = aws_s3_bucket.data[each.key].bucket
  glue_catalog_db_name     = aws_glue_catalog_database.lab[each.key].name
  glue_service_role_arn    = aws_iam_role.optimizer.arn
  pcg_writer_role_name     = "unused-by-table-health"
  data_retention_enabled   = false
  snapshot_tagging_enabled = false
  partition_tables         = { for t in each.value : t => {} }
}

# Dedupe race (spec PR 7): race_dedupe.py runs in-region as a Glue job against a separate, live Fed Logs
# setup. Its role repeats the module's table_health read and fix statements (table_health_iam.tf), scoped
# to that setup, so the race also exercises the fix role's permissions. Off unless -var 'race={...}'.
variable "race" {
  type = object({
    bucket             = string
    database           = string
    table              = string
    optimizer_role_arn = string
  })
  default = null
}

locals {
  race_on        = var.race != null
  race_artifacts = "newrelic-fed-logs-th-lab-dup-artifacts" # module.setup["dup"]'s artifacts bucket
  race_scripts   = ["race_job.py", "race_dedupe.py", "race_verify.py", "readonly_check.py"]
  race_wheel     = "s3://${local.race_artifacts}/scripts/table_health-0.1.0-py3-none-any.whl"
  race_glue_arns = local.race_on ? [
    "arn:aws:glue:${var.region}:${local.account}:catalog",
    "arn:aws:glue:${var.region}:${local.account}:database/${var.race.database}",
    "arn:aws:glue:${var.region}:${local.account}:table/${var.race.database}/*",
  ] : []
}

resource "aws_iam_role" "race" {
  count = local.race_on ? 1 : 0
  name  = "th-lab-race-fix"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "glue.amazonaws.com" } }]
  })
}

resource "aws_iam_role_policy" "race" {
  count = local.race_on ? 1 : 0
  name  = "th-lab-race-fix"
  role  = aws_iam_role.race[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Sid = "GlueCatalogRead", Effect = "Allow", Action = ["glue:GetDatabase", "glue:GetTables", "glue:GetTable"], Resource = local.race_glue_arns },
      { Sid = "GlueOptimizerRead", Effect = "Allow", Action = ["glue:GetTableOptimizer", "glue:ListTableOptimizerRuns"], Resource = local.race_glue_arns },
      { Sid = "DataRead", Effect = "Allow", Action = ["s3:GetObject"], Resource = ["arn:aws:s3:::${var.race.bucket}/*"] },
      { Sid = "DataList", Effect = "Allow", Action = ["s3:ListBucket"], Resource = ["arn:aws:s3:::${var.race.bucket}"] },
      { Sid = "JobCodeRead", Effect = "Allow", Action = ["s3:GetObject"], Resource = ["arn:aws:s3:::${local.race_artifacts}/scripts/*"] },
      { Sid = "ReportWrite", Effect = "Allow", Action = ["s3:PutObject"], Resource = ["arn:aws:s3:::${local.race_artifacts}/table-health/*"] },
      { Sid = "OptimizerRoleSimulate", Effect = "Allow", Action = ["iam:SimulatePrincipalPolicy"], Resource = [var.race.optimizer_role_arn] },
      { Sid = "Logs", Effect = "Allow", Action = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"], Resource = ["arn:aws:logs:${var.region}:${local.account}:log-group:/aws-glue/*"] },
      { Sid = "TableMetadataWrite", Effect = "Allow", Action = ["s3:PutObject"], Resource = ["arn:aws:s3:::${var.race.bucket}/${var.race.database}/${var.race.table}/metadata/*"] },
      { Sid = "CorruptedWrite", Effect = "Allow", Action = ["s3:PutObject"], Resource = ["arn:aws:s3:::${var.race.bucket}/corrupted/*"] },
      { Sid = "GlueTableCommit", Effect = "Allow", Action = ["glue:UpdateTable"], Resource = local.race_glue_arns },
      { Sid = "GlueOptimizerUpdate", Effect = "Allow", Action = ["glue:UpdateTableOptimizer"], Resource = local.race_glue_arns },
      { Sid = "PassOptimizerRole", Effect = "Allow", Action = ["iam:PassRole"], Resource = [var.race.optimizer_role_arn] },
    ]
  })
}

resource "aws_s3_object" "race_script" {
  for_each = local.race_on ? toset(local.race_scripts) : toset([])
  bucket   = local.race_artifacts
  key      = "scripts/race/${each.value}"
  source   = "${path.module}/../${each.value}"
  etag     = filemd5("${path.module}/../${each.value}")
}

resource "aws_glue_job" "race" {
  count    = local.race_on ? 1 : 0
  name     = "th-lab-race"
  role_arn = aws_iam_role.race[0].arn

  command {
    name            = "pythonshell"
    script_location = "s3://${local.race_artifacts}/${aws_s3_object.race_script["race_job.py"].key}"
    python_version  = "3.9"
  }

  max_capacity = 1
  timeout      = 120
  max_retries  = 0

  default_arguments = {
    "--extra-py-files" = join(",", concat([local.race_wheel],
    [for s in ["race_dedupe.py", "race_verify.py", "readonly_check.py"] : "s3://${local.race_artifacts}/${aws_s3_object.race_script[s].key}"]))
    "--additional-python-modules" = "pyiceberg[glue]==0.10.0,pyarrow==14.0.2"
    "--OUT_BUCKET"                = local.race_artifacts
    "--job-language"              = "python"
  }
}

output "buckets" {
  value = { for k, b in aws_s3_bucket.data : k => b.bucket }
}

output "optimizer_role_arn" {
  value = aws_iam_role.optimizer.arn
}

output "jobs" {
  value = { for k, m in module.setup : k => { check = m.table_health_job_name, fix = m.table_health_fix_job_name } }
}
