# Table health: an hourly read-only check of every table's compaction, and an
# operator-started job for the fixes. Both run the same script and package.

locals {
  table_health_job_name      = "${local.setup_naming_prefix}-table-health"
  table_health_fix_job_name  = "${local.setup_naming_prefix}-table-health-fix"
  table_health_auto_job_name = "${local.setup_naming_prefix}-table-health-auto"
  table_health_auto_enabled  = var.table_health_auto_fix_schedule != null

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

  # The key itself never appears here: the job reads it from Secrets Manager at run time.
  table_health_newrelic_arguments = var.table_health_newrelic_key_secret_arn == null ? {} : {
    "--NR_ACCOUNT_ID"     = tostring(var.newrelic_account_id)
    "--NR_REGION"         = var.table_health_newrelic_region
    "--NR_KEY_SECRET_ARN" = var.table_health_newrelic_key_secret_arn
  }
}

# The package ships as a wheel: Glue Python Shell installs .whl files given in
# --extra-py-files and ignores a .zip. Only the package's .py files go in, so
# the archive is the same on every machine (no __pycache__, no egg-info from a
# local editable install). pip doesn't check RECORD hashes, so RECORD lists the
# files without them.
locals {
  table_health_src     = "${path.module}/table_health/src"
  table_health_files   = fileset(local.table_health_src, "table_health/**/*.py")
  table_health_version = regex("(?m)^version = \"([^\"]+)\"", file("${path.module}/table_health/pyproject.toml"))[0]
  table_health_wheel   = "table_health-${local.table_health_version}-py3-none-any.whl"
  table_health_dist    = "table_health-${local.table_health_version}.dist-info"
  table_health_dist_files = {
    "METADATA" = "Metadata-Version: 2.1\nName: table-health\nVersion: ${local.table_health_version}\n"
    "WHEEL"    = "Wheel-Version: 1.0\nGenerator: terraform-archive\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    "RECORD" = join("", concat(
      [for f in sort(tolist(local.table_health_files)) : "${f},,\n"],
      [for n in ["METADATA", "WHEEL", "RECORD"] : "${local.table_health_dist}/${n},,\n"],
    ))
  }
}

data "archive_file" "table_health_package" {
  type        = "zip"
  output_path = "${path.module}/.build/${local.table_health_wheel}"

  dynamic "source" {
    for_each = local.table_health_files
    content {
      content  = file("${local.table_health_src}/${source.value}")
      filename = source.value
    }
  }

  dynamic "source" {
    for_each = local.table_health_dist_files
    content {
      content  = source.value
      filename = "${local.table_health_dist}/${source.key}"
    }
  }
}

resource "aws_s3_object" "table_health_package" {
  bucket = aws_s3_bucket.newrelic_artifacts.id
  key    = "scripts/${local.table_health_wheel}"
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

  default_arguments = merge(local.table_health_default_arguments, local.table_health_newrelic_arguments, {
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

  default_arguments = merge(local.table_health_default_arguments, local.table_health_newrelic_arguments)

  depends_on = [aws_s3_object.table_health_script, aws_s3_object.table_health_package]
}

# Opt-in: exists only when table_health_auto_fix_schedule is set. Runs the write role on a schedule, so every fix
# keeps its own gates (certain evidence, limits, optimizer restored on every path); see `table-health auto --help`.
resource "aws_glue_job" "table_health_auto" {
  count = local.table_health_auto_enabled ? 1 : 0

  name     = local.table_health_auto_job_name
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

  default_arguments = merge(local.table_health_default_arguments, local.table_health_newrelic_arguments, {
    "--CLI" = "auto ${var.glue_catalog_db_name} --actions ${join(",", var.table_health_auto_fix_actions)}"
  })

  depends_on = [aws_s3_object.table_health_script, aws_s3_object.table_health_package]
}

resource "aws_glue_trigger" "table_health_auto" {
  count = local.table_health_auto_enabled ? 1 : 0

  name     = "${local.setup_naming_prefix}-table-health-auto-schedule"
  type     = "SCHEDULED"
  schedule = var.table_health_auto_fix_schedule

  actions {
    job_name = aws_glue_job.table_health_auto[0].name
  }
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
