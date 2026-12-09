output "all_tables" {
  description = "Map of all tables with their details"
  value = {
    for k, v in aws_glue_catalog_table.iceberg_table : k => {
      name = v.name
      arn  = v.arn
    }
  }
}

output "all_table_ids" {
  description = "Map of tableId (database.table) to partition display name (e.g. Log_Federated) for seeding the dashboard variable dropdown."
  value = merge(
    {
      for k in [substr(replace(lower("${local.setup_naming_prefix}_${local.default_partition_name}"), "/[^a-z0-9_]/", "_"), 0, local.max_table_name_length)] :
      "${var.glue_catalog_db_name}.${k}" => local.default_partition_name
    },
    {
      for sanitized_name, raw_name in local.nr_partition_names :
      "${var.glue_catalog_db_name}.${sanitized_name}" => raw_name
    }
  )
}

output "retention_job_name" {
  description = "Name of the Glue retention job (if enabled)"
  value       = local.is_data_retention_enabled ? aws_glue_job.retention[0].name : null
}

output "artifacts_bucket_name" {
  description = "Name of the S3 bucket holding non-table-data artifacts: Glue job scripts and the PCG schema registry's objects. Always available -- not gated on retention or snapshot tagging."
  value       = aws_s3_bucket.newrelic_artifacts.bucket
}

output "tagging_job_name" {
  description = "Name of the Glue snapshot tagging job (if enabled on any table)"
  value       = local.is_snapshot_tagging_enabled ? aws_glue_job.tagging[0].name : null
}

output "glue_optimizer_failures_alarm_arns" {
  description = "Map of optimizer type (compaction, retention, orphan_deletion) → ARN of the CloudWatch alarm that fires on that optimizer's failures in this setup. Wire these to an SNS topic or downstream system for notification."
  value       = { for k, v in aws_cloudwatch_metric_alarm.glue_optimizer_failures : k => v.arn }
}

output "glue_optimizer_failures_alarm_names" {
  description = "Map of optimizer type (compaction, retention, orphan_deletion) → name of the CloudWatch alarm that fires on that optimizer's failures in this setup."
  value       = { for k, v in aws_cloudwatch_metric_alarm.glue_optimizer_failures : k => v.alarm_name }
}

output "partition_ids" {
  description = "Map of non-default partition table name → entity GUID of the corresponding newrelic_federated_logs_partition."
  value = {
    for k, v in newrelic_federated_logs_partition.this : k => v.id
  }
}
output "table_health_job_name" {
  description = "Name of the Glue job that checks every table's compaction health (read-only)."
  value       = aws_glue_job.table_health.name
}

output "table_health_fix_job_name" {
  description = "Name of the Glue job that runs table health fixes. Start it with --CLI set to the fix command."
  value       = aws_glue_job.table_health_fix.name
}

output "table_health_auto_job_name" {
  description = "Name of the automatic table health Glue job, or null when table_health_auto_fix_schedule is null."
  value       = try(aws_glue_job.table_health_auto[0].name, null)
}
