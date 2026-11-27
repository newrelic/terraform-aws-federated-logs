# Table health: an hourly read-only check of every table's compaction, and an
# operator-started job for the fixes. Both run the same script and package.

locals {
  table_health_job_name     = "${local.setup_naming_prefix}-table-health"
  table_health_fix_job_name = "${local.setup_naming_prefix}-table-health-fix"

  # Glue pip-installs these on every run, so both are exact: the same pair the
  # tagging job runs (see tagging.tf for why pyarrow stays at 14.0.2).
  table_health_python_modules = "pyiceberg[glue]==0.10.0,pyarrow==14.0.2"

  table_health_default_arguments = {
    "--SETUP"                     = var.setup_name
    "--REPORT_BUCKET"             = aws_s3_bucket.newrelic_artifacts.bucket
    "--extra-py-files"            = "s3://${aws_s3_bucket.newrelic_artifacts.bucket}/${aws_s3_object.table_health_package.key}"
    "--additional-python-modules" = local.table_health_python_modules
    "--job-language"              = "python"
  }
}

# Only the package's .py files go into the zip, so the archive is the same on
# every machine: no __pycache__, no egg-info from a local editable install.
data "archive_file" "table_health_package" {
  type        = "zip"
  output_path = "${path.module}/.build/table_health.zip"

  dynamic "source" {
    for_each = fileset("${path.module}/table_health/src", "table_health/**/*.py")
    content {
      content  = file("${path.module}/table_health/src/${source.value}")
      filename = source.value
    }
  }
}

resource "aws_s3_object" "table_health_package" {
  bucket = aws_s3_bucket.newrelic_artifacts.id
  key    = "scripts/table_health.zip"
  source = data.archive_file.table_health_package.output_path
  etag   = data.archive_file.table_health_package.output_md5
}

resource "aws_s3_object" "table_health_script" {
  bucket = aws_s3_bucket.newrelic_artifacts.id
  key    = "scripts/table_health_job.py"
  source = "${path.module}/scripts/table_health_job.py"
  etag   = filemd5("${path.module}/scripts/table_health_job.py")
}

resource "aws_glue_job" "table_health" {
  name     = local.table_health_job_name
  role_arn = aws_iam_role.table_health.arn

  command {
    name            = "pythonshell"
    script_location = "s3://${aws_s3_bucket.newrelic_artifacts.bucket}/${aws_s3_object.table_health_script.key}"
    python_version  = "3.9"
  }

  max_capacity = 1
  timeout      = 60
  max_retries  = 0

  execution_property {
    max_concurrent_runs = 1
  }

  default_arguments = merge(local.table_health_default_arguments, {
    "--CLI" = "check ${var.glue_catalog_db_name}"
  })

  depends_on = [aws_s3_object.table_health_script, aws_s3_object.table_health_package]
}

# No trigger and no default --CLI: an operator starts it with the command, e.g.
#   aws glue start-job-run --job-name <name> --arguments '{"--CLI":"fix dedupe <db>.<table>"}'
resource "aws_glue_job" "table_health_fix" {
  name     = local.table_health_fix_job_name
  role_arn = aws_iam_role.table_health_fix.arn

  command {
    name            = "pythonshell"
    script_location = "s3://${aws_s3_bucket.newrelic_artifacts.bucket}/${aws_s3_object.table_health_script.key}"
    python_version  = "3.9"
  }

  max_capacity = 1
  timeout      = 120
  max_retries  = 0

  execution_property {
    max_concurrent_runs = 1
  }

  default_arguments = local.table_health_default_arguments

  depends_on = [aws_s3_object.table_health_script, aws_s3_object.table_health_package]
}

resource "aws_glue_trigger" "table_health" {
  count = var.table_health_schedule == null ? 0 : 1

  name     = "${local.setup_naming_prefix}-table-health-schedule"
  type     = "SCHEDULED"
  schedule = var.table_health_schedule

  actions {
    job_name = aws_glue_job.table_health.name
  }
}

# Quarantine copies files to corrupted/<table>/<run-id>/ in the data bucket.
# They are kept for the table's retention plus 7 days, so a restore stays
# possible for as long as the rows could still have been queried.
#
# This resource owns the data bucket's whole lifecycle configuration: a second
# aws_s3_bucket_lifecycle_configuration on the same bucket would replace it.
resource "aws_s3_bucket_lifecycle_configuration" "corrupted" {
  bucket = var.s3_bucket_name
  region = data.aws_region.current.region

  dynamic "rule" {
    for_each = local.all_tables
    content {
      id     = "expire-corrupted-${rule.key}"
      status = "Enabled"

      filter {
        prefix = "corrupted/${rule.key}/"
      }

      expiration {
        days = rule.value.retention_in_days + 7
      }
    }
  }
}
