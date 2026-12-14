###############################################################################
# Federated Logs - New Relic alerts
#
# Paste this file's content into your own Terraform configuration (it expects
# the `newrelic` provider to already be configured in your root module).
#
# Creates 2 alert policies and 11 NRQL alert conditions (13 resources):
#   federated-logs-critical : alerts 1-4 and 7-11
#   federated-logs-warning  : alerts 5-6
#
# See README.md in this directory for what each alert means and how to apply.
###############################################################################

locals {
  nr_account_id = 0 # Replace with your New Relic account ID.

  # Optional. "" covers every PCG cluster / every fleet in the account.
  # cluster_filter limits alerts 1-6, e.g. "AND clusterName IN ('cluster-a', 'cluster-b')"
  # queue_filter limits alerts 7-8, e.g. "AND aws.sqs.QueueName LIKE 'newrelic-fed-logs-fleet-<name>-flink-%'"
  cluster_filter = ""
  queue_filter   = ""
}

###############################################################################
# Policies
###############################################################################

resource "newrelic_alert_policy" "federated_logs_critical" {
  account_id          = local.nr_account_id
  name                = "federated-logs-critical"
  incident_preference = "PER_CONDITION"
}

resource "newrelic_alert_policy" "federated_logs_warning" {
  account_id          = local.nr_account_id
  name                = "federated-logs-warning"
  incident_preference = "PER_CONDITION"
}

###############################################################################
# PCG alerts (1-6)
###############################################################################

# 1. PCG down. Only running pods send this metric, so the condition fires on loss of signal.
resource "newrelic_nrql_alert_condition" "pcg_down" {
  account_id         = local.nr_account_id
  policy_id          = newrelic_alert_policy.federated_logs_critical.id
  name               = "federated-logs-pcg-down"
  type               = "static"
  enabled            = true
  description        = "No PCG pod in this cluster has reported for 5 minutes: PCG is down or can't send metrics to New Relic. Check the PCG deployment, pods and license key. Expected if the cluster was removed on purpose."
  aggregation_window = 60
  aggregation_method = "event_flow"
  aggregation_delay  = 120

  expiration_duration            = 300
  open_violation_on_expiration   = true
  close_violations_on_expiration = false

  nrql {
    query = "SELECT uniqueCount(podName) FROM Metric WHERE metricName = 'otelcol_nrreceiver_health_status' AND service.name = 'pipeline-control-gateway' ${local.cluster_filter} FACET clusterName"
  }

  critical {
    operator              = "below"
    threshold             = 1
    threshold_duration    = 300
    threshold_occurrences = "all"
  }
}

# 2. Write failures. Looks at 5-minute periods, so failures that come and go still open an incident.
resource "newrelic_nrql_alert_condition" "write_failures" {
  account_id         = local.nr_account_id
  policy_id          = newrelic_alert_policy.federated_logs_critical.id
  name               = "federated-logs-pcg-write-failures"
  type               = "static"
  enabled            = true
  description        = "PCG failed to write log batches in this cluster in every 5-minute period for 10 minutes. Check error_type; for s3_write_error see the S3/IAM alert."
  aggregation_window = 300
  aggregation_method = "event_timer"
  aggregation_timer  = 120

  expiration_duration            = 600
  open_violation_on_expiration   = false
  close_violations_on_expiration = true

  nrql {
    query = "SELECT sum(otelcol_icebergexporter_append_errors) FROM Metric WHERE metricName = 'otelcol_icebergexporter_append_errors' AND service.name = 'pipeline-control-gateway' ${local.cluster_filter} FACET clusterName, error_type"
  }

  critical {
    operator              = "above"
    threshold             = 0
    threshold_duration    = 600
    threshold_occurrences = "all"
  }
}

# 3. S3 / IAM access errors
resource "newrelic_nrql_alert_condition" "s3_iam_errors" {
  account_id         = local.nr_account_id
  policy_id          = newrelic_alert_policy.federated_logs_critical.id
  name               = "federated-logs-pcg-s3-iam-access-errors"
  type               = "static"
  enabled            = true
  description        = "PCG is denied access to S3 or can't assume the writer role. Fix the IAM role, trust policy, bucket policy or KMS key policy."
  aggregation_window = 300
  aggregation_method = "event_timer"
  aggregation_timer  = 120

  expiration_duration            = 600
  open_violation_on_expiration   = false
  close_violations_on_expiration = true

  nrql {
    query = "SELECT sum(otelcol_icebergexporter_s3_errors) FROM Metric WHERE metricName = 'otelcol_icebergexporter_s3_errors' AND service.name = 'pipeline-control-gateway' AND error_type IN ('s3_permission', 'iam_assume_role_failure') ${local.cluster_filter} FACET clusterName, error_type"
  }

  critical {
    operator              = "above"
    threshold             = 0
    threshold_duration    = 300
    threshold_occurrences = "all"
  }
}

# 4. Sustained backpressure. PCG sends this metric every minute, with a value of 0
#    when it rejects nothing, so the incident closes when the value returns to 0.
resource "newrelic_nrql_alert_condition" "backpressure" {
  account_id         = local.nr_account_id
  policy_id          = newrelic_alert_policy.federated_logs_critical.id
  name               = "federated-logs-pcg-sustained-backpressure"
  type               = "static"
  enabled            = true
  description        = "PCG has been rejecting incoming data for 10 minutes; senders may start dropping logs. reason=cpu/memory: raise limits or HPA maxReplicas. reason=queue_depth: scale out and check S3 latency."
  aggregation_window = 60
  aggregation_method = "event_timer"
  aggregation_timer  = 60

  expiration_duration            = 600
  open_violation_on_expiration   = false
  close_violations_on_expiration = true

  nrql {
    query = "SELECT max(pcg_backpressure_active) FROM Metric WHERE metricName = 'pcg_backpressure_active' AND service.name = 'pipeline-control-gateway' ${local.cluster_filter} FACET clusterName, reason"
  }

  critical {
    operator              = "above"
    threshold             = 0
    threshold_duration    = 600
    threshold_occurrences = "all"
  }
}

# 5. High PCG latency (warning policy)
resource "newrelic_nrql_alert_condition" "high_latency" {
  account_id         = local.nr_account_id
  policy_id          = newrelic_alert_policy.federated_logs_warning.id
  name               = "federated-logs-pcg-high-latency"
  type               = "static"
  enabled            = true
  description        = "P99 time logs spend in PCG before reaching S3 is above 30 s for 15 minutes. Scale out PCG, then check S3 throttling. Keep the threshold above your configured flush timeout."
  aggregation_window = 60
  aggregation_method = "event_flow"
  aggregation_delay  = 120

  expiration_duration            = 600
  open_violation_on_expiration   = false
  close_violations_on_expiration = true

  nrql {
    query = "SELECT percentile(otelcol_icebergexporter_pcg_total_latency_ms, 99) FROM Metric WHERE metricName = 'otelcol_icebergexporter_pcg_total_latency_ms' AND service.name = 'pipeline-control-gateway' ${local.cluster_filter} FACET clusterName"
  }

  critical {
    operator              = "above"
    threshold             = 30000 # milliseconds
    threshold_duration    = 900
    threshold_occurrences = "all"
  }
}

# 6. Flow stopped (warning policy). PCG reports 0 for partitions that receive no logs, so this fires on real zeros.
resource "newrelic_nrql_alert_condition" "flow_stopped" {
  account_id         = local.nr_account_id
  policy_id          = newrelic_alert_policy.federated_logs_warning.id
  name               = "federated-logs-pcg-flow-stopped"
  type               = "static"
  enabled            = true
  description        = "PCG wrote no files for this partition for 15 minutes. Check log sources and routing rules. Expected for partitions that are idle on purpose."
  aggregation_window = 60
  aggregation_method = "event_flow"
  aggregation_delay  = 120

  expiration_duration            = 600
  open_violation_on_expiration   = false
  close_violations_on_expiration = true

  nrql {
    query = "SELECT sum(otelcol_icebergexporter_files_written) FROM Metric WHERE metricName = 'otelcol_icebergexporter_files_written' AND service.name = 'pipeline-control-gateway' ${local.cluster_filter} FACET clusterName, exporter"
  }

  critical {
    operator              = "below_or_equals"
    threshold             = 0
    threshold_duration    = 900
    threshold_occurrences = "all"
  }
}

###############################################################################
# Flink queue alerts (7-8)
###############################################################################

# 7. Late messages. The metric stream delivers SQS metrics in delayed batches,
#    and an idle queue or a stream gap is not a Flink outage.
resource "newrelic_nrql_alert_condition" "late_messages" {
  account_id         = local.nr_account_id
  policy_id          = newrelic_alert_policy.federated_logs_critical.id
  name               = "federated-logs-late-messages"
  type               = "static"
  enabled            = true
  description        = "The oldest message in this fleet's Flink SQS queue is older than 5 minutes: new logs are in S3 but not yet queryable. Check the dead-letter queue and Flink logs for commit errors, then the Flink application status and restarts, then whether messages are piling up in the queue."
  aggregation_window = 60
  aggregation_method = "event_timer"
  aggregation_timer  = 180

  expiration_duration            = 1800
  open_violation_on_expiration   = false
  close_violations_on_expiration = true

  nrql {
    query = "SELECT max(aws.sqs.ApproximateAgeOfOldestMessage) FROM Metric WHERE aws.sqs.QueueName LIKE 'newrelic-fed-logs-fleet-%-flink-sqs-queue' ${local.queue_filter} FACET aws.sqs.QueueName"
  }

  critical {
    operator              = "above"
    threshold             = 300 # seconds: the default SQS visibility timeout. If you changed sqs_visibility_timeout, use that value.
    threshold_duration    = 300
    threshold_occurrences = "all"
  }
}

# 8. Flink dead-letter queue. Each message is a log file that Flink didn't commit after three receives.
resource "newrelic_nrql_alert_condition" "dlq_messages" {
  account_id         = local.nr_account_id
  policy_id          = newrelic_alert_policy.federated_logs_critical.id
  name               = "federated-logs-flink-dlq-messages"
  type               = "static"
  enabled            = true
  description        = "This fleet's Flink dead-letter queue has messages: these log files failed to commit and won't become queryable. Check the Flink application logs for the error, fix it, then move the messages back to the main queue."
  aggregation_window = 300
  aggregation_method = "event_timer"
  aggregation_timer  = 180

  expiration_duration            = 1800
  open_violation_on_expiration   = false
  close_violations_on_expiration = true

  nrql {
    query = "SELECT max(aws.sqs.ApproximateNumberOfMessagesVisible) FROM Metric WHERE aws.sqs.QueueName LIKE 'newrelic-fed-logs-fleet-%-flink-sqs-dlq' ${local.queue_filter} FACET aws.sqs.QueueName"
  }

  critical {
    operator              = "above"
    threshold             = 0
    threshold_duration    = 300
    threshold_occurrences = "all"
  }
}

###############################################################################
# Glue optimizer alerts (9-11): one condition per job type
#   If no new data arrives, the incident closes 24 hours after the last data point.
###############################################################################

resource "newrelic_nrql_alert_condition" "federated_logs_glue_failures" {
  for_each = {
    compaction         = "aws.glue.Iceberg table compaction failure"
    snapshot_retention = "aws.glue.Iceberg table retention failure"
    orphan_deletion    = "aws.glue.Iceberg table orphan_file_deletion failure"
  }

  account_id         = local.nr_account_id
  policy_id          = newrelic_alert_policy.federated_logs_critical.id
  name               = "federated-logs-glue-${each.key}-failures"
  type               = "static"
  enabled            = true
  aggregation_window = 900           # 15 minutes in seconds
  aggregation_method = "event_timer" # suited to infrequent data like job failures
  aggregation_timer  = 120           # evaluate 2 minutes after the last data point arrives

  expiration_duration            = 86400 # 24 hours
  open_violation_on_expiration   = false
  close_violations_on_expiration = true

  nrql {
    query = "SELECT sum(`${each.value}`) FROM Metric WHERE `aws.glue.DATABASE_NAME` LIKE 'newrelic_fed_logs_%' FACET `aws.glue.DATABASE_NAME`"
  }

  critical {
    operator              = "above"
    threshold             = 0
    threshold_duration    = 900
    threshold_occurrences = "at_least_once"
  }
}
