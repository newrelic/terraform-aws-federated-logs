variable "s3_bucket_name" {
  description = "Name of the S3 bucket for table data"
  type        = string
}

variable "glue_catalog_db_name" {
  description = "Name of the Glue catalog database"
  type        = string
}

variable "region" {
  description = "AWS region where resources will be created. If not set, uses the provider's configured region."
  type        = string
  default     = null
}

variable "glue_service_role_arn" {
  description = "ARN of the Glue service role for table maintenance"
  type        = string
}

variable "pcg_writer_role_name" {
  description = "Name of the PCG writer IAM role. The module attaches an inline policy to it granting access to the schema registry's objects in the artifacts bucket."
  type        = string
}

#──────────────────────────────────────────────────────────────
# Optimizer configuration defaults (for both variables below):
#   orphan_file_deletion:
#     orphan_file_retention_period_in_days = 3
#     run_rate_in_hours                    = 24
#   snapshot_retention:
#     number_of_snapshots_to_retain        = 12
#     clean_expired_files                  = true
#     run_rate_in_hours                    = 3
#     (The expiry age is the table property history.expire.max-snapshot-age-ms:
#     3600000 (1 h) by default, at least 3600000, set per table in
#     table_parameters. With 3 h runs a table holds 1–4 h of snapshots.)
#   compaction:
#     strategy                             = "binpack"
#     min_input_files                      = 5
#     delete_file_threshold                = 1
#   snapshot_tagging (only used when snapshot_tagging_enabled = true):
#     retain_days                          = 7   # one daily tag per table, each kept
#                                                # retain_days, so ~retain_days pinned
#                                                # snapshots per table
#──────────────────────────────────────────────────────────────

variable "data_retention_enabled" {
  description = "Enable data retention feature. When true, creates Glue job to delete old data based on per-table retention_in_days."
  type        = bool
  default     = false
}

variable "snapshot_tagging_enabled" {
  description = "Enable snapshot tagging feature. When true, creates a Glue job that tags each table's current Iceberg snapshot daily at 01:00 UTC, keeping each tag for the table's snapshot_tagging.retain_days."
  type        = bool
  default     = true
}

variable "default_table_setting" {
  description = "Settings for the primary 'Log' table"
  type = object({
    retention_in_days = optional(number, 30)
    table_parameters  = optional(map(string), {})
    optimizer_configuration = optional(object({
      orphan_file_deletion = optional(object({
        orphan_file_retention_period_in_days = optional(number, 3)
        run_rate_in_hours                    = optional(number, 24)
      }), {})
      snapshot_retention = optional(object({
        number_of_snapshots_to_retain = optional(number, 12)
        clean_expired_files           = optional(bool, true)
        run_rate_in_hours             = optional(number, 3)
      }), {})

      compaction = optional(object({
        strategy              = optional(string, "binpack")
        min_input_files       = optional(number, 5)
        delete_file_threshold = optional(number, 1)
      }), {})
      snapshot_tagging = optional(object({
        retain_days = optional(number, 7)
      }), {})

    }), {})
  })
  default = {}

  validation {
    condition     = var.default_table_setting.optimizer_configuration.snapshot_tagging.retain_days >= 1
    error_message = "default_table_setting.optimizer_configuration.snapshot_tagging.retain_days must be at least 1."
  }

  # The minimum also catches seconds typed as milliseconds: Athena's
  # equivalent, vacuum_max_snapshot_age_seconds, takes seconds.
  validation {
    condition     = try(tonumber(regex("^[0-9]+$", lookup(var.default_table_setting.table_parameters, "history.expire.max-snapshot-age-ms", "3600000"))) >= 3600000, false)
    error_message = "default_table_setting.table_parameters[\"history.expire.max-snapshot-age-ms\"] must be a whole number of milliseconds, at least 3600000 (1 h)."
  }
}

variable "partition_tables" {
  description = "Map of custom tables."
  type = map(object({
    retention_in_days  = optional(number, 30)
    routing_expression = optional(string)
    description        = optional(string)
    table_parameters   = optional(map(string), {})
    optimizer_configuration = optional(object({
      orphan_file_deletion = optional(object({
        orphan_file_retention_period_in_days = optional(number, 3)
        run_rate_in_hours                    = optional(number, 24)
      }), {})
      snapshot_retention = optional(object({
        number_of_snapshots_to_retain = optional(number, 12)
        clean_expired_files           = optional(bool, true)
        run_rate_in_hours             = optional(number, 3)
      }), {})
      compaction = optional(object({
        strategy              = optional(string, "binpack")
        min_input_files       = optional(number, 5)
        delete_file_threshold = optional(number, 1)
      }), {})
      snapshot_tagging = optional(object({
        retain_days = optional(number, 7)
      }), {})
    }), {})
  }))
  default = {}

  validation {
    condition     = !contains([for k in keys(var.partition_tables) : lower(k)], "log_federated")
    error_message = "The table name 'Log_Federated' (case-insensitive) is reserved for the default table. Use default_table_setting to configure it."
  }

  validation {
    condition     = alltrue([for k in keys(var.partition_tables) : startswith(k, "Log_")])
    error_message = "All partition table names must start with 'Log_' (e.g., 'Log_my_partition')."
  }

  validation {
    condition = alltrue([
      for k, v in var.partition_tables : v.optimizer_configuration.snapshot_tagging.retain_days >= 1
    ])
    error_message = "optimizer_configuration.snapshot_tagging.retain_days must be at least 1 for every partition table."
  }

  validation {
    condition = alltrue([
      for k, v in var.partition_tables :
      try(tonumber(regex("^[0-9]+$", lookup(v.table_parameters, "history.expire.max-snapshot-age-ms", "3600000"))) >= 3600000, false)
    ])
    error_message = "table_parameters[\"history.expire.max-snapshot-age-ms\"] must be a whole number of milliseconds, at least 3600000 (1 h), for every partition table."
  }
}

variable "setup_name" {
  description = "A name for this federated logs setup, also used in resource naming."
  type        = string
  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9-]{1,24}[a-z0-9]$", var.setup_name))
    error_message = "The setup_name must be all lowercase and alphanumeric, can contain hyphens but not as the first or last character, and must be between 3 and 26 characters long."
  }
}

variable "setup_id" {
  description = "Entity GUID of the parent newrelic_federated_logs_setup."
  type        = string
}

variable "newrelic_account_id" {
  description = "New Relic account ID."
  type        = number
}

variable "table_health_schedule" {
  description = "Glue cron schedule for the read-only table health check of every table in the setup's database. null turns the schedule off; the fix job never has one."
  type        = string
  default     = "cron(17 * * * ? *)"
}

variable "table_health_auto_fix_schedule" {
  description = <<-EOT
    Glue cron schedule for the automatic table health job, which checks every table and then applies the fixes in
    table_health_auto_fix_actions. null (the default) creates no automatic job: fixes stay manual. The job holds the
    write role, so turning it on is an explicit choice per setup. Runs must not overlap (one concurrent run, 2 hour
    timeout), so schedule it no more often than hourly.
  EOT
  type        = string
  default     = null
}

variable "table_health_auto_fix_actions" {
  description = "Fixes the automatic job may apply: dedupe, quarantine (at most 1000 files and 1% of rows per 24 hours), rearm. Rewriting type-mismatched files stays manual."
  type        = list(string)
  default     = ["dedupe", "quarantine", "rearm"]

  validation {
    condition     = length(var.table_health_auto_fix_actions) > 0 && alltrue([for a in var.table_health_auto_fix_actions : contains(["dedupe", "quarantine", "rearm"], a)])
    error_message = "table_health_auto_fix_actions must be a non-empty list of dedupe, quarantine, rearm."
  }
}

variable "table_health_newrelic_key_secret_arn" {
  description = "ARN of a Secrets Manager secret holding a New Relic license or insert key as plain text. When set, the table health jobs post FedLogsTableHealth, FedLogsTableHealthAction and FedLogsTableHealthRun events to newrelic_account_id. null: reports go to S3 only."
  type        = string
  default     = null
}

variable "table_health_newrelic_region" {
  description = "New Relic data center for the table health events: US or EU."
  type        = string
  default     = "US"

  validation {
    condition     = contains(["US", "EU"], var.table_health_newrelic_region)
    error_message = "table_health_newrelic_region must be US or EU."
  }
}
