# =============================================================================
# Plan-only tests for the table health jobs in federated_logs_partition
# =============================================================================
mock_provider "external" {
  mock_data "external" {
    defaults = {
      result = {
        role_arn                = "arn:aws:iam::123456789012:role/mock-role"
        base_role_connection_id = "mock-connection-guid"
        sqs_queue_arn           = "arn:aws:sqs:us-east-1:123456789012:mock-queue"
        flink_base_role_arn     = "arn:aws:iam::123456789012:role/mock-flink-base-role"
      }
    }
  }
}

mock_provider "newrelic" {}

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
  mock_data "aws_region" {
    defaults = { region = "us-west-2" }
  }
}

mock_provider "archive" {}

variables {
  setup_name            = "inttest-health"
  s3_bucket_name        = "test-bucket"
  glue_catalog_db_name  = "test_db"
  glue_service_role_arn = "arn:aws:iam::123456789012:role/test-optimizer-role"
  setup_id              = "mock-setup-id"
  newrelic_account_id   = 12345678
  pcg_writer_role_name  = "newrelic-fed-logs-inttest-health-pcg-writer"
  partition_tables = {
    "Log_backup" = { retention_in_days = 90 }
  }
}

# Actions that change something. The hourly role may hold only s3:PutObject, and only on the report prefix.
run "test_table_health_role_is_read_only" {
  command = plan

  module {
    source = "./modules/federated_logs_partition"
  }

  assert {
    condition = alltrue(flatten([
      for s in jsondecode(aws_iam_role_policy.table_health.policy).Statement : [
        for a in flatten([s.Action]) :
        !can(regex("^(s3:(Put|Delete|Restore|Replicate|Abort)|glue:(Update|Create|Delete|Batch|Put|Start|Stop|Import)|iam:(Pass|Create|Put|Attach|Delete|Update|Tag))", a))
        || (a == "s3:PutObject" && alltrue([for r in flatten([s.Resource]) : startswith(r, "arn:aws:s3:::newrelic-fed-logs-inttest-health-artifacts/table-health/")]))
      ]
    ]))
    error_message = "The table_health role must not write anything except the report prefix: ${aws_iam_role_policy.table_health.policy}"
  }

  assert {
    condition     = !strcontains(aws_iam_role_policy.table_health.policy, "iam:PassRole")
    error_message = "The table_health role must not pass any role."
  }
}

run "test_table_health_fix_role_writes_only_metadata_corrupted_and_the_optimizer" {
  command = plan

  module {
    source = "./modules/federated_logs_partition"
  }

  assert {
    condition = toset(flatten([
      for s in jsondecode(aws_iam_role_policy.table_health_fix.policy).Statement : flatten([s.Resource])
      if contains(flatten([s.Action]), "s3:PutObject")
      ])) == toset([
      "arn:aws:s3:::newrelic-fed-logs-inttest-health-artifacts/table-health/*",
      "arn:aws:s3:::test-bucket/test_db/newrelic_fed_logs_inttest_health_log_federated/metadata/*",
      "arn:aws:s3:::test-bucket/test_db/newrelic_fed_logs_inttest_health_log_backup/metadata/*",
      "arn:aws:s3:::test-bucket/corrupted/*",
    ])
    error_message = "The fix role may write only the report prefix, each table's metadata/ prefix and corrupted/."
  }

  assert {
    condition = flatten([
      for s in jsondecode(aws_iam_role_policy.table_health_fix.policy).Statement : flatten([s.Resource])
      if contains(flatten([s.Action]), "iam:PassRole")
    ]) == ["arn:aws:iam::123456789012:role/test-optimizer-role"]
    error_message = "iam:PassRole must be limited to the optimizer role."
  }
}

run "test_table_health_jobs_and_schedule" {
  command = plan

  module {
    source = "./modules/federated_logs_partition"
  }

  assert {
    condition     = aws_glue_job.table_health.name == "newrelic_fed_logs_inttest-health-table-health"
    error_message = "Unexpected job name ${aws_glue_job.table_health.name}"
  }

  assert {
    condition     = aws_glue_job.table_health.default_arguments["--CLI"] == "check test_db"
    error_message = "The scheduled job must check the setup's database."
  }

  assert {
    condition     = !contains(keys(aws_glue_job.table_health_fix.default_arguments), "--CLI")
    error_message = "The fix job must have no default --CLI: an operator supplies the command."
  }

  assert {
    condition = alltrue([for j in [aws_glue_job.table_health, aws_glue_job.table_health_fix] :
      j.command[0].name == "pythonshell" && j.command[0].python_version == "3.9" && j.max_capacity == 1
      && j.execution_property[0].max_concurrent_runs == 1
      && j.default_arguments["--additional-python-modules"] == "pyiceberg[glue]==0.10.0,pyarrow==14.0.2"
      && j.default_arguments["--REPORT_BUCKET"] == "newrelic-fed-logs-inttest-health-artifacts"
      && j.default_arguments["--SETUP"] == "inttest-health"
    ])
    error_message = "Both jobs run Python Shell 3.9 with 1 DPU, one run at a time, and the module's pins."
  }

  assert {
    # Glue Python Shell imports --extra-py-files only as .py, .egg or .whl; a plain .zip is downloaded and ignored.
    condition = alltrue([for j in [aws_glue_job.table_health, aws_glue_job.table_health_fix] :
      can(regex("^s3://newrelic-fed-logs-inttest-health-artifacts/scripts/table_health-[0-9][0-9.]*-py3-none-any\\.whl$", j.default_arguments["--extra-py-files"]))
    ])
    error_message = "--extra-py-files must be the package wheel, got ${aws_glue_job.table_health.default_arguments["--extra-py-files"]}"
  }

  assert {
    condition     = length(aws_glue_trigger.table_health) == 1 && aws_glue_trigger.table_health[0].schedule == "cron(17 * * * ? *)"
    error_message = "The default schedule is hourly at minute 17."
  }

  assert {
    condition     = output.table_health_job_name == aws_glue_job.table_health.name && output.table_health_fix_job_name == aws_glue_job.table_health_fix.name
    error_message = "The outputs are the two job names."
  }
}

run "test_null_schedule_turns_the_trigger_off" {
  command = plan

  variables {
    table_health_schedule = null
  }

  module {
    source = "./modules/federated_logs_partition"
  }

  assert {
    condition     = length(aws_glue_trigger.table_health) == 0
    error_message = "A null table_health_schedule must create no trigger."
  }
}

run "test_corrupted_copies_expire_after_retention_plus_seven_days" {
  command = plan

  module {
    source = "./modules/federated_logs_partition"
  }

  assert {
    condition = {
      for r in aws_s3_bucket_lifecycle_configuration.corrupted.rule : r.filter[0].prefix => r.expiration[0].days
      } == {
      "corrupted/newrelic_fed_logs_inttest_health_log_federated/" = 37
      "corrupted/newrelic_fed_logs_inttest_health_log_backup/"    = 97
    }
    error_message = "Each table's corrupted/ copies expire after its retention plus 7 days."
  }
}

run "test_auto_fix_is_off_by_default" {
  command = plan

  module {
    source = "./modules/federated_logs_partition"
  }

  assert {
    condition     = length(aws_glue_job.table_health_auto) == 0 && length(aws_glue_trigger.table_health_auto) == 0 && output.table_health_auto_job_name == null
    error_message = "Without table_health_auto_fix_schedule there must be no automatic job and no trigger."
  }

  assert {
    condition     = !contains(keys(aws_glue_job.table_health.default_arguments), "--NR_KEY_SECRET_ARN") && !strcontains(aws_iam_role_policy.table_health.policy, "secretsmanager")
    error_message = "Without a key secret the jobs get no New Relic arguments and the roles no secret access."
  }
}

run "test_auto_fix_job_runs_the_write_role_on_its_schedule" {
  command = plan

  variables {
    table_health_auto_fix_schedule = "cron(37 * * * ? *)"
    table_health_auto_fix_actions  = ["dedupe", "rearm"]
  }

  module {
    source = "./modules/federated_logs_partition"
  }

  assert {
    condition     = aws_glue_job.table_health_auto[0].default_arguments["--CLI"] == "auto test_db --actions dedupe,rearm"
    error_message = "The automatic job runs `auto <db> --actions <list>`: ${aws_glue_job.table_health_auto[0].default_arguments["--CLI"]}"
  }

  assert {
    condition     = aws_glue_trigger.table_health_auto[0].schedule == "cron(37 * * * ? *)" && aws_glue_job.table_health_auto[0].execution_property[0].max_concurrent_runs == 1
    error_message = "The automatic job follows its own schedule and never overlaps itself."
  }
}

run "test_unknown_auto_fix_action_is_rejected" {
  command = plan

  variables {
    table_health_auto_fix_actions = ["rewrite"]
  }

  module {
    source = "./modules/federated_logs_partition"
  }

  expect_failures = [var.table_health_auto_fix_actions]
}

run "test_newrelic_key_is_read_from_secrets_manager_never_inlined" {
  command = plan

  variables {
    table_health_newrelic_key_secret_arn = "arn:aws:secretsmanager:us-west-2:123456789012:secret:th-nr-key-AbCdEf"
    table_health_auto_fix_schedule       = "cron(37 * * * ? *)"
  }

  module {
    source = "./modules/federated_logs_partition"
  }

  assert {
    condition = alltrue([for j in [aws_glue_job.table_health, aws_glue_job.table_health_fix, aws_glue_job.table_health_auto[0]] :
      j.default_arguments["--NR_KEY_SECRET_ARN"] == "arn:aws:secretsmanager:us-west-2:123456789012:secret:th-nr-key-AbCdEf"
      && j.default_arguments["--NR_ACCOUNT_ID"] == "12345678" && j.default_arguments["--NR_REGION"] == "US"
    ])
    error_message = "All three jobs get the account, region and the secret's ARN (not its value)."
  }

  assert {
    condition = flatten([
      for p in [aws_iam_role_policy.table_health.policy, aws_iam_role_policy.table_health_fix.policy] : [
        for s in jsondecode(p).Statement : flatten([s.Resource]) if contains(flatten([s.Action]), "secretsmanager:GetSecretValue")
      ]
    ]) == ["arn:aws:secretsmanager:us-west-2:123456789012:secret:th-nr-key-AbCdEf", "arn:aws:secretsmanager:us-west-2:123456789012:secret:th-nr-key-AbCdEf"]
    error_message = "Both roles may read exactly that one secret and nothing else in Secrets Manager."
  }

  # The hourly role's existing read-only guarantee must still hold with the secret statement added.
  assert {
    condition = alltrue(flatten([
      for s in jsondecode(aws_iam_role_policy.table_health.policy).Statement : [
        for a in flatten([s.Action]) :
        !can(regex("^(s3:(Put|Delete|Restore|Replicate|Abort)|glue:(Update|Create|Delete|Batch|Put|Start|Stop|Import)|iam:(Pass|Create|Put|Attach|Delete|Update|Tag))", a))
        || (a == "s3:PutObject" && alltrue([for r in flatten([s.Resource]) : startswith(r, "arn:aws:s3:::newrelic-fed-logs-inttest-health-artifacts/table-health/")]))
      ]
    ]))
    error_message = "The hourly role stays read-only."
  }
}
