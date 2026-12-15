variable "newrelic_account_id" {
  description = "New Relic account ID where the dashboard will be created."
  type        = number
}

variable "setup_name" {
  description = "Federated logs setup name."
  type        = string
}

variable "s3_bucket_name" {
  description = "Name of the S3 bucket used for federated logs data."
  type        = string
}

variable "glue_catalog_db_name" {
  description = "Name of the Glue catalog database."
  type        = string
}

variable "sqs_queue_arn" {
  description = "SQS queue ARN from the fleet entity."
  type        = string
  validation {
    condition     = can(regex("^arn:aws:sqs:[^:]+:[0-9]{12}:.+$", var.sqs_queue_arn))
    error_message = "sqs_queue_arn must be a valid SQS ARN (arn:aws:sqs:<region>:<account-id>:<queue-name>)."
  }
}

variable "dashboard_name" {
  description = "Name of the dashboard. Defaults to 'Federated Logs - <setup_name>'."
  type        = string
  default     = null
}

variable "partition_table_ids" {
  description = "Map of tableId (database.table) to partition display name (e.g. Log_Federated). Sourced from the partition module's all_table_ids output. Used to seed the dashboard partition dropdown so it is always populated regardless of metric history."
  type        = map(string)
  default     = {}
}

variable "fleet_entity_guid" {
  description = "Entity GUID of the PCG fleet."
  type        = string
}

variable "setup_id" {
  description = "Entity GUID of the Federated Logs setup this dashboard monitors. Tagged onto the dashboard so the Federated Logs UI can find it from the setup list."
  type        = string
}
