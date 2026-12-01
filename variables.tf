variable "region" {
  description = "AWS region where resources will be created. If not set, uses the provider's configured region."
  type        = string
  default     = null
}

variable "setup_name" {
  description = "A name for this federated logs setup, also used in resource naming."
  type        = string
  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9-]{1,24}[a-z0-9]$", var.setup_name))
    error_message = "The setup_name must be all lowercase and alphanumeric, can contain hyphens but not as the first or last character, and must be between 3 and 26 characters long."
  }
}

variable "fleet_entity_guid" {
  description = "NGEP entity GUID of the PCG fleet (output of the data_processing module)."
  type        = string
}

variable "newrelic_org_id" {
  description = "New Relic organization ID."
  type        = string
}

variable "newrelic_account_id" {
  description = "New Relic account ID."
  type        = number
}

variable "setup_description" {
  description = "Optional description for the newrelic_federated_logs_setup resource."
  type        = string
  default     = null
}

variable "query_connection_description" {
  description = "Optional description for the per-setup newrelic_aws_connection wrapping the reader role."
  type        = string
  default     = null
}

variable "newrelic_region" {
  description = "New Relic region: 'US', 'EU', or 'STAGING'."
  type        = string
  default     = "US"
  validation {
    condition     = contains(["US", "EU", "STAGING"], var.newrelic_region)
    error_message = "newrelic_region must be 'US', 'EU', or 'STAGING'."
  }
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
  description = "Settings for the primary federated log table, including Iceberg table parameters and optimizer configuration"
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
  description = "Map of additional partition tables. Each entry can override table_parameters, optimizer_configuration, routing_expression, and/or description — or use {} for all defaults."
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

variable "enable_dashboard" {
  description = "When true, creates a New Relic dashboard with metrics for all federated-logs AWS resources."
  type        = bool
  default     = false
}


variable "e2e_validation_config" {
  description = "Configuration for the optional end-to-end validation. When enabled=true, deploys an AWS Lambda inside the customer's VPC that POSTs a synthetic log to PCG, polls NRDB for the log, and reports HEALTHY/UNHEALTHY back to New Relic via the federatedLogsUpdateSetup mutation. Credentials are sourced from NEW_RELIC_LICENSE_KEY and NEW_RELIC_API_KEY env vars on the runner — the module reads them and writes them into Secrets Manager automatically (the values transit Terraform state during apply; use an encrypted backend like S3+KMS or Terraform Cloud to mitigate)."
  type = object({
    enabled      = optional(bool, false)
    pcg_endpoint = optional(string, "")
    test_payload = optional(string, "")

    vpc_config = optional(object({
      subnet_ids         = list(string)
      security_group_ids = list(string)
    }))

    lambda_timeout     = optional(number, 180)
    lambda_memory_size = optional(number, 256)

    # Script retry/poll knobs (script defaults apply when omitted).
    max_retries       = optional(number, 3)
    retry_delay       = optional(number, 5)
    initial_read_wait = optional(number, 30)
    read_max_retries  = optional(number, 5)
    read_retry_delay  = optional(number, 15)
  })
  default = {}

  validation {
    condition = !var.e2e_validation_config.enabled || (
      var.e2e_validation_config.pcg_endpoint != "" &&
      var.e2e_validation_config.test_payload != "" &&
      var.e2e_validation_config.vpc_config != null
    )
    error_message = "When e2e_validation_config.enabled is true, pcg_endpoint, test_payload, and vpc_config must all be provided."
  }
}

variable "permissions_boundary" {
  description = "ARN of an IAM permissions boundary to attach to every IAM role this module creates. Leave null (default) for no boundary. Required in AWS accounts whose provisioning principal is denied iam:CreateRole unless the new role carries an approved boundary."
  type        = string
  default     = null
}

variable "cross_account_delivery" {
  description = "Passed to the notifications submodule. Override the automatic same-account vs cross-account detection for EventBridge to SQS delivery. Leave null (default) to infer it."
  type        = bool
  default     = null
}

variable "force_destroy_data_bucket" {
  description = "When true, allows the S3 bucket to be deleted even when it contains objects. Default false keeps the bucket protected by prevent_destroy. Enabling this will permanently delete the data present in the setup. Set to true only for an intentional teardown."
  type        = bool
  default     = false
}

