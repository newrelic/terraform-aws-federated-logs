resource "newrelic_one_dashboard" "this" {
  name        = local.dashboard_name
  permissions = "public_read_only"
  account_id  = var.newrelic_account_id

  variable {
    name                 = "table_id"
    title                = "Partition"
    type                 = "enum"
    is_multi_selection   = false
    replacement_strategy = "default"

    dynamic "item" {
      for_each = var.partition_table_ids
      content {
        title = item.value # "Log_Federated", "Log_Application" etc.
        value = item.key   # full tableId "database.table"
      }
    }

    default_values = ["${var.glue_catalog_db_name}.${var.glue_catalog_db_name}_log_federated"]
  }


  variable {
    name                 = "cluster_name"
    title                = "Cluster"
    type                 = "nrql"
    replacement_strategy = "default"
    is_multi_selection   = false

    nrql_query {
      account_ids = [var.newrelic_account_id]
      query       = "SELECT uniques(clusterName) FROM Metric WHERE service.name = 'pipeline-control-gateway' AND fleetId = '${var.fleet_entity_guid}' SINCE 30 days ago"
    }
  }

  # ══════════════════════════════════════════════════════════════════════════
  # Page 1 — Overview
  # ══════════════════════════════════════════════════════════════════════════
  page {
    name = "Overview"

    widget_billboard {
      title  = "PCG Logs Accepted vs Federated vs Dropped"
      row    = 1
      column = 1
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "FROM Metric SELECT sum(otelcol_receiver_accepted_log_records) AS 'PCG Received Records', sum(otelcol_icebergexporter_batch_sent_records) AS 'PCG Federated Records', sum(otelcol_icebergexporter_records_dropped) AS 'PCG Dropped Records' WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} SINCE 1 hour AGO"
      }
    }

    widget_billboard {
      title  = "PCG Federated Batches"
      row    = 1
      column = 7
      width  = 3
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "FROM Metric SELECT sum(otelcol_icebergexporter_batches_flushed_by_reason) AS 'PCG Federated Batches Flushed' WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} SINCE 1 hour AGO"
      }
    }

    widget_billboard {
      title  = "PCG S3 Output"
      row    = 1
      column = 10
      width  = 3
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "FROM Metric SELECT sum(otelcol_icebergexporter_files_written) AS 'PCG Files Written to S3' WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} SINCE 1 hour AGO"
      }
    }

    widget_line {
      title  = "PCG Logs Accepted vs Federated vs Dropped Rate"
      row    = 4
      column = 1
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "FROM Metric SELECT sum(otelcol_receiver_accepted_log_records) AS 'PCG Received Records', sum(otelcol_icebergexporter_batch_sent_records) AS 'PCG Federated Records', sum(otelcol_icebergexporter_records_dropped) AS 'PCG Dropped Records' WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} SINCE 1 hour AGO TIMESERIES AUTO"
      }
    }

    widget_line {
      title  = "PCG Federated Batches Rate"
      row    = 4
      column = 7
      width  = 3
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "FROM Metric SELECT sum(otelcol_icebergexporter_batches_flushed_by_reason) AS 'PCG Federated Batches Flushed' WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} SINCE 1 hour AGO TIMESERIES AUTO"
      }
    }

    widget_line {
      title  = "PCG S3 Output Rate"
      row    = 4
      column = 10
      width  = 3
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "FROM Metric SELECT sum(otelcol_icebergexporter_files_written) AS 'PCG Files Written to S3' WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} SINCE 1 hour AGO TIMESERIES AUTO"
      }
    }

    widget_billboard {
      title  = "Glue Optimizer Failures"
      row    = 7
      column = 1
      width  = 3
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT sum(`aws.glue.Iceberg table compaction failure`) + sum(`aws.glue.Iceberg table retention failure`) + sum(`aws.glue.Iceberg table orphan_file_deletion failure`) AS 'Failures' FROM Metric WHERE `aws.glue.DATABASE_NAME` = '${var.glue_catalog_db_name}' AND concat(`aws.glue.DATABASE_NAME`, '.', `aws.glue.TABLE_NAME`) = {{table_id}} SINCE 24 hours ago"
      }
    }

    widget_line {
      title  = "SQS Oldest Message Age"
      row    = 7
      column = 4
      width  = 9
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT max(`aws.sqs.ApproximateAgeOfOldestMessage`) AS 'Age (s)' FROM Metric WHERE `aws.sqs.QueueName` = '${local.sqs_queue_name}' SINCE 1 hour ago TIMESERIES AUTO"
      }
    }

    widget_line {
      title  = "Bytes: PCG Raw In vs S3/Iceberg Parquet Out"
      row    = 13
      column = 1
      width  = 12
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "FROM Metric SELECT sum(otelcol_icebergexporter_batch_sent_bytes) AS 'Raw In', sum(otelcol_icebergexporter_s3_bytes_sent) AS 'Parquet Out (S3/Iceberg)' WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} SINCE 1 hour ago TIMESERIES AUTO"
      }

      units {
        unit = "bytes"
      }
    }

    widget_line {
      title  = "Latency Per Pipeline Stage — P99 (ms)"
      row    = 16
      column = 1
      width  = 12
      height = 4

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "FROM Metric SELECT percentile(otelcol_icebergexporter_pcg_total_latency_ms, 99) AS 'PCG Total (P99)' WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} SINCE 1 hour ago TIMESERIES AUTO"
      }

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "FROM Metric SELECT average(`aws.events.IngestionToInvocationSuccessLatency`) AS 'EventBridge Delivery' WHERE `aws.events.RuleName` = '${local.eventbridge_rule_name}' SINCE 1 hour ago TIMESERIES AUTO"
      }

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "FROM Metric SELECT max(`aws.sqs.ApproximateAgeOfOldestMessage`) * 1000 AS 'SQS Wait (ms)' WHERE `aws.sqs.QueueName` = '${local.sqs_queue_name}' SINCE 1 hour ago TIMESERIES AUTO"
      }

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "FROM Metric SELECT percentile(iceberg.commit.e2e_latency_ms, 99) AS 'Iceberg E2E (P99)' WHERE service.name = 'flink-iceberg-commit-worker' AND tableId = {{table_id}} SINCE 1 hour ago TIMESERIES AUTO"
      }

      units {
        unit = "ms"
      }
    }

    widget_line {
      title  = "PCG Backpressure Rejections"
      row    = 10
      column = 1
      width  = 3
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "FROM Metric SELECT rate(sum(pcg_backpressure_rejections_total), 1 MINUTE) AS 'Rejections/min' WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} SINCE 1 hour ago TIMESERIES AUTO"
      }
    }

    widget_line {
      title  = "PCG Refused Log Records"
      row    = 10
      column = 4
      width  = 3
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "FROM Metric SELECT rate(sum(otelcol_receiver_refused_log_records), 1 MINUTE) AS 'Dropped/min' WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} SINCE 1 hour ago TIMESERIES AUTO"
      }
    }

    widget_line {
      title  = "DLQ — Lost Messages (Flink)"
      row    = 10
      column = 7
      width  = 3
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "FROM Metric SELECT sum(`aws.sqs.ApproximateNumberOfMessagesVisible`) AS 'DLQ Depth' WHERE `aws.sqs.QueueName` = '${local.sqs_dlq_name}' SINCE 1 hour ago TIMESERIES AUTO"
      }
    }

    widget_line {
      title  = "Iceberg Commit Failures (Flink)"
      row    = 10
      column = 10
      width  = 3
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "FROM Metric SELECT filter(count(iceberg.commit.success), WHERE iceberg.commit.success = 0) AS 'Failures' WHERE service.name = 'flink-iceberg-commit-worker' AND tableId = {{table_id}} SINCE 1 hour ago TIMESERIES AUTO"
      }
    }

    widget_table {
      title  = "Per-Partition Health"
      row    = 20
      column = 1
      width  = 12
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "FROM Metric SELECT filter(count(iceberg.commit.success), WHERE iceberg.commit.success = 1) AS 'Commits', filter(count(iceberg.commit.success), WHERE iceberg.commit.success = 0) AS 'Failures', filter(count(iceberg.commit.success), WHERE iceberg.commit.success = 1) / count(iceberg.commit.success) * 100 AS 'Success Rate %' WHERE service.name = 'flink-iceberg-commit-worker' AND ${local.partition_table_id_filter} FACET tableId SINCE 1 hour AGO"
      }
    }
  }

  # ══════════════════════════════════════════════════════════════════════════
  # Page 2 — PCG Metrics (includes the Write-Ahead Log section)
  # ══════════════════════════════════════════════════════════════════════════
  page {
    name = "PCG Metrics"

    # ── Section 1: Health Snapshot ────────────────────────────────────────

    widget_stacked_bar {
      title  = "PCG Active Pod Status"
      row    = 1
      column = 7
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT latest(otelcol_nrreceiver_health_status) FROM Metric WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} FACET podName SINCE 1 hour ago TIMESERIES AUTO"
      }
    }

    widget_billboard {
      title  = "PCG Version per Pod"
      row    = 1
      column = 1
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT latest(service.version) FROM Metric WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} FACET podName SINCE 5 minutes ago"
      }
    }

    widget_stacked_bar {
      title  = "Backpressure Active"
      row    = 4
      column = 1
      width  = 4
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "FROM Metric SELECT latest(pcg_backpressure_active) AS 'Backpressure' WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} FACET podName SINCE 1 hour ago TIMESERIES AUTO"
      }
    }

    widget_table {
      title  = "Backpressure Reason"
      row    = 4
      column = 5
      width  = 4
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT sum(pcg_backpressure_active) FROM Metric WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} FACET podName, reason SINCE 1 hour ago"
      }
    }

    widget_line {
      title  = "Ingest Channel Depth"
      row    = 4
      column = 9
      width  = 4
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT latest(otelcol_icebergexporter_ingest_channel_depth) AS 'Ingest Depth' FROM Metric WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} FACET podName SINCE 5 minutes ago TIMESERIES AUTO"
      }
    }

    widget_table {
      title  = "Write Failures"
      row    = 7
      column = 1
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT sum(otelcol_icebergexporter_append_errors) FROM Metric WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} FACET error_type SINCE 1 hour ago"
      }
    }

    widget_table {
      title  = "Write Failure Cause"
      row    = 7
      column = 7
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT sum(otelcol_icebergexporter_s3_errors) FROM Metric WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} FACET error_type SINCE 1 hour ago"
      }
    }

    widget_stacked_bar {
      title  = "Schema Conflicts"
      row    = 10
      column = 1
      width  = 12
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT sum(otelcol_icebergexporter_schema_conflicts) FROM Metric WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} FACET conflict_type SINCE 1 hour ago TIMESERIES AUTO"
      }
    }

    widget_line {
      title  = "CPU Utilization (% of Limit)"
      row    = 13
      column = 1
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT latest(pcg_instance_cpu_utilization) * 100 AS 'CPU % of Limit' FROM Metric WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} FACET podName SINCE 5 minutes ago TIMESERIES AUTO"
      }
    }

    widget_line {
      title  = "Memory Utilization (% of Limit)"
      row    = 13
      column = 7
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT latest(pcg_instance_memory_utilization) * 100 AS 'Memory % of Limit' FROM Metric WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} FACET podName SINCE 5 minutes ago TIMESERIES AUTO"
      }
    }

    # ── Section 2: Throughput ─────────────────────────────────────────────

    widget_line {
      title  = "Records/sec & Files/min"
      row    = 16
      column = 1
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT rate(sum(otelcol_icebergexporter_batch_sent_records), 1 SECOND) AS 'Records/sec', rate(sum(otelcol_icebergexporter_files_written), 1 MINUTE) AS 'Files/min' FROM Metric WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} SINCE 1 hour ago TIMESERIES AUTO"
      }
    }

    widget_line {
      title  = "Throughput — Uncompressed In vs Parquet Out (MB/s)"
      row    = 16
      column = 7
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT rate(sum(otelcol_icebergexporter_batch_sent_bytes), 1 SECOND) / 1000000 AS 'Uncompressed In (MB/s)', rate(sum(otelcol_icebergexporter_s3_bytes_sent), 1 SECOND) / 1000000 AS 'Parquet Out (MB/s)' FROM Metric WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} SINCE 1 hour ago TIMESERIES AUTO"
      }
    }

    # ── Section 3: Latency ────────────────────────────────────────────────

    widget_line {
      title  = "PCG Total Latency Percentiles (ms)"
      row    = 19
      column = 1
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT percentile(otelcol_icebergexporter_pcg_total_latency_ms, 50) AS 'P50', percentile(otelcol_icebergexporter_pcg_total_latency_ms, 95) AS 'P95', percentile(otelcol_icebergexporter_pcg_total_latency_ms, 99) AS 'P99' FROM Metric WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} SINCE 1 hour ago TIMESERIES AUTO"
      }
    }

    widget_line {
      title  = "S3 Write Latency Percentiles (ms)"
      row    = 19
      column = 7
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT percentile(otelcol_icebergexporter_write_latency_ms, 50) AS 'P50', percentile(otelcol_icebergexporter_write_latency_ms, 95) AS 'P95', percentile(otelcol_icebergexporter_write_latency_ms, 99) AS 'P99' FROM Metric WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} SINCE 1 hour ago TIMESERIES AUTO"
      }
    }

    widget_line {
      title  = "Latency Breakdown by Stage (avg ms)"
      row    = 22
      column = 1
      width  = 12
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT average(otelcol_icebergexporter_buffering_latency_ms) AS 'Buffering', average(otelcol_icebergexporter_conversion_latency_ms) AS 'Arrow Conversion', average(otelcol_icebergexporter_write_latency_ms) AS 'S3 Write' FROM Metric WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} SINCE 1 hour ago TIMESERIES AUTO"
      }
    }

    # ── Section 4: Errors & Backpressure ─────────────────────────────────

    widget_line {
      title  = "Backpressure Rejection Rate"
      row    = 25
      column = 1
      width  = 4
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT rate(sum(pcg_backpressure_rejections_total), 1 SECOND) AS 'Rejections/sec' FROM Metric WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} SINCE 1 hour ago TIMESERIES AUTO"
      }
    }

    widget_line {
      title  = "PCG Refused Log Records"
      row    = 25
      column = 5
      width  = 4
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT rate(sum(otelcol_receiver_refused_log_records), 1 SECOND) AS 'Refused/sec' FROM Metric WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} SINCE 1 hour ago TIMESERIES AUTO"
      }
    }

    widget_pie {
      title  = "Batch Flush Reasons"
      row    = 25
      column = 9
      width  = 4
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT sum(otelcol_icebergexporter_batches_flushed_by_reason) FROM Metric WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} FACET flush_reason SINCE 6 hours ago"
      }
    }

    # ══ Write-Ahead Log (WAL) ═════════════════════════════════════════════
    # Empty on fleets without fedLogsWal.enabled.

    widget_markdown {
      title  = ""
      row    = 28
      column = 1
      width  = 12
      height = 1
      text   = "## Write-Ahead Log (WAL)"
    }

    # ── WAL Section 1: Health Snapshot ──

    widget_stacked_bar {
      title  = "WAL Degraded (1 = on in-memory buffer)"
      row    = 29
      column = 1
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT max(otelcol_icebergexporter_wal_degraded) AS 'Degraded' FROM Metric WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} FACET podName SINCE 1 hour ago TIMESERIES AUTO"
      }
    }

    widget_billboard {
      title  = "Quarantined Segments"
      row    = 32
      column = 1
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT max(otelcol_icebergexporter_wal_quarantined_segments) AS 'Quarantined' FROM Metric WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} FACET podName SINCE 1 hour ago"
      }
    }

    widget_billboard {
      title  = "Undrained Segments at Shutdown (data lost)"
      row    = 32
      column = 7
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT max(otelcol_icebergexporter_wal_shutdown_undrained_segments) AS 'Undrained' FROM Metric WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} FACET podName SINCE 24 hours ago"
      }
    }

    # ── WAL Section 2: Disk and Backlog ──

    widget_line {
      title  = "WAL Disk Usage (%)"
      row    = 35
      column = 1
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT max(otelcol_icebergexporter_wal_disk_usage_ratio) * 100 AS 'Disk %' FROM Metric WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} FACET podName SINCE 1 hour ago TIMESERIES AUTO"
      }

      threshold {
        name     = "Filling"
        from     = 75
        to       = 85
        severity = "warning"
      }

      threshold {
        name     = "Watermark reached"
        from     = 85
        to       = 100
        severity = "critical"
      }
    }

    widget_line {
      title  = "Pending Segments"
      row    = 35
      column = 7
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT max(otelcol_icebergexporter_wal_pending_segments) AS 'Pending' FROM Metric WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} FACET podName SINCE 1 hour ago TIMESERIES AUTO"
      }
    }

    widget_line {
      title  = "Oldest Pending Segment Age (s)"
      row    = 38
      column = 1
      width  = 4
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT max(otelcol_icebergexporter_wal_oldest_pending_segment_age_seconds) AS 'Oldest (s)' FROM Metric WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} FACET podName SINCE 1 hour ago TIMESERIES AUTO"
      }
    }

    widget_stacked_bar {
      title  = "Ingest Refused at Disk Watermark (retryable 503)"
      row    = 38
      column = 5
      width  = 4
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT sum(otelcol_icebergexporter_append_errors) AS 'Refused (disk watermark)' FROM Metric WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} AND error_type = 'wal_disk_watermark' FACET podName SINCE 1 hour ago TIMESERIES AUTO"
      }
    }

    widget_stacked_bar {
      title  = "WAL Append Errors by Type"
      row    = 38
      column = 9
      width  = 4
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT sum(otelcol_icebergexporter_append_errors) FROM Metric WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} AND error_type LIKE 'wal_%' FACET error_type SINCE 1 hour ago TIMESERIES AUTO"
      }
    }

    # ── WAL Section 3: Upload Throughput and Latency ──

    widget_line {
      title  = "WAL Upload Throughput (bytes/s)"
      row    = 41
      column = 1
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT rate(sum(otelcol_icebergexporter_wal_upload_bytes), 1 second) AS 'Upload bytes/s' FROM Metric WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} FACET podName SINCE 1 hour ago TIMESERIES AUTO"
      }
    }

    widget_line {
      title  = "WAL Segments Uploaded (per min)"
      row    = 41
      column = 7
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT rate(sum(otelcol_icebergexporter_wal_segments_uploaded), 1 minute) AS 'Segments/min' FROM Metric WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} FACET podName SINCE 1 hour ago TIMESERIES AUTO"
      }
    }

    widget_line {
      title  = "WAL Upload Duration — P50 / P95 / P99 (ms)"
      row    = 44
      column = 1
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT percentile(otelcol_icebergexporter_wal_upload_duration_ms, 50) AS 'P50', percentile(otelcol_icebergexporter_wal_upload_duration_ms, 95) AS 'P95', percentile(otelcol_icebergexporter_wal_upload_duration_ms, 99) AS 'P99' FROM Metric WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} SINCE 1 hour ago TIMESERIES AUTO"
      }
    }

    widget_line {
      title  = "WAL Append Duration — P95 (ms)"
      row    = 44
      column = 7
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT percentile(otelcol_icebergexporter_wal_append_duration_ms, 95) AS 'P95 append (ms)' FROM Metric WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} FACET podName SINCE 1 hour ago TIMESERIES AUTO"
      }
    }

    # ── WAL Section 4: Storage Integrity and Shutdown ──

    widget_stacked_bar {
      title  = "WAL Storage-Integrity Errors"
      row    = 47
      column = 1
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT sum(otelcol_icebergexporter_wal_fsync_errors) AS 'fsync', sum(otelcol_icebergexporter_wal_dir_sync_errors) AS 'dir sync', sum(otelcol_icebergexporter_wal_state_write_errors) AS 'state write', sum(otelcol_icebergexporter_wal_seal_errors) AS 'seal' FROM Metric WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} SINCE 6 hours ago TIMESERIES AUTO"
      }
    }

    widget_line {
      title  = "Shutdown Drain Duration (ms)"
      row    = 47
      column = 7
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT max(otelcol_icebergexporter_wal_shutdown_drain_duration_ms) AS 'Drain (ms)' FROM Metric WHERE service.name = 'pipeline-control-gateway' AND clusterName = {{cluster_name}} FACET podName SINCE 24 hours ago TIMESERIES AUTO"
      }
    }
  }

  # ══════════════════════════════════════════════════════════════════════════
  # Page 3 — Data Storage - S3 & EventBridge
  # ══════════════════════════════════════════════════════════════════════════
  page {
    name = "Data Storage - S3 & EventBridge"

    widget_line {
      title  = "S3 Bucket Size — daily metric"
      row    = 1
      column = 1
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT max(`aws.s3.BucketSizeBytes`) AS 'Bucket Size' FROM Metric WHERE `aws.s3.BucketName` = '${var.s3_bucket_name}' SINCE 7 days ago TIMESERIES 1 day"
      }

      units {
        unit = "bytes"
      }
    }

    widget_line {
      title  = "S3 Object Count — daily metric"
      row    = 1
      column = 7
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT max(`aws.s3.NumberOfObjects`) AS 'Objects' FROM Metric WHERE `aws.s3.BucketName` = '${var.s3_bucket_name}' SINCE 7 days ago TIMESERIES 1 day"
      }

      units {
        unit = "count"
      }
    }

    widget_line {
      title  = "EventBridge — Parquet Events Routed"
      row    = 4
      column = 1
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT sum(`aws.events.TriggeredRules`) AS 'Triggered', sum(`aws.events.MatchedEvents`) AS 'Matched' FROM Metric WHERE `aws.events.RuleName` = '${local.eventbridge_rule_name}' SINCE 6 hours ago TIMESERIES AUTO"
      }
    }

    widget_line {
      title  = "EventBridge — Success vs Failed Invocations"
      row    = 4
      column = 7
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT sum(`aws.events.SuccessfulInvocationAttempts`) AS 'Succeeded', sum(`aws.events.FailedInvocations`) AS 'Failed' FROM Metric WHERE `aws.events.RuleName` = '${local.eventbridge_rule_name}' SINCE 6 hours ago TIMESERIES AUTO"
      }
    }

    widget_line {
      title  = "EventBridge — S3 to SQS Delivery Latency (ms)"
      row    = 7
      column = 1
      width  = 12
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT average(`aws.events.IngestionToInvocationSuccessLatency`) AS 'S3→SQS Latency (ms)' FROM Metric WHERE `aws.events.RuleName` = '${local.eventbridge_rule_name}' SINCE 6 hours ago TIMESERIES AUTO"
      }
    }
  }

  # ══════════════════════════════════════════════════════════════════════════
  # Page 4 — Data Processing - SQS & Flink
  # ══════════════════════════════════════════════════════════════════════════
  page {
    name = "Data Processing - SQS & Flink"

    widget_line {
      title  = "Messages Sent to Queue"
      row    = 1
      column = 1
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT sum(`aws.sqs.NumberOfMessagesSent`) AS 'Sent' FROM Metric WHERE `aws.sqs.QueueName` = '${local.sqs_queue_name}' SINCE 1 hour ago TIMESERIES AUTO"
      }
    }

    widget_line {
      title  = "Queue Depth — Visible Messages"
      row    = 1
      column = 7
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT max(`aws.sqs.ApproximateNumberOfMessagesVisible`) AS 'Visible', max(`aws.sqs.ApproximateNumberOfMessagesNotVisible`) AS 'In-Flight' FROM Metric WHERE `aws.sqs.QueueName` = '${local.sqs_queue_name}' SINCE 1 hour ago TIMESERIES AUTO"
      }
    }

    widget_line {
      title  = "SQS Oldest Message Age"
      row    = 4
      column = 1
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT max(`aws.sqs.ApproximateAgeOfOldestMessage`) AS 'Age (s)' FROM Metric WHERE `aws.sqs.QueueName` = '${local.sqs_queue_name}' SINCE 1 hour ago TIMESERIES AUTO"
      }
    }

    widget_line {
      title  = "Messages Deleted (Processed)"
      row    = 4
      column = 7
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT sum(`aws.sqs.NumberOfMessagesDeleted`) AS 'Deleted messages' FROM Metric WHERE `aws.sqs.QueueName` = '${local.sqs_queue_name}' SINCE 1 hour ago TIMESERIES AUTO"
      }
    }

    widget_markdown {
      title  = ""
      row    = 7
      column = 1
      width  = 12
      height = 1
      text   = "## Flink System Metrics"
    }

    widget_line {
      title  = "Flink Uptime vs Downtime"
      row    = 8
      column = 1
      width  = 4
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT average(`aws.kinesisanalytics.uptime`) / 60000 AS 'Uptime (min)', average(`aws.kinesisanalytics.downtime`) / 60000 AS 'Downtime (min)' FROM Metric WHERE `aws.kinesisanalytics.Application` = '${local.flink_app_name}' SINCE 6 hours ago TIMESERIES AUTO"
      }
    }

    widget_line {
      title  = "Flink Checkpoint Duration"
      row    = 8
      column = 5
      width  = 4
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT max(`aws.kinesisanalytics.lastCheckpointDuration`) AS 'Last Checkpoint (ms)', sum(`aws.kinesisanalytics.numberOfFailedCheckpoints`) AS 'Failed Checkpoints' FROM Metric WHERE `aws.kinesisanalytics.Application` = '${local.flink_app_name}' SINCE 6 hours ago TIMESERIES AUTO"
      }
    }

    widget_billboard {
      title  = "Flink Full Restarts"
      row    = 8
      column = 9
      width  = 4
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT sum(`aws.kinesisanalytics.fullRestarts`) AS 'Full Restarts' FROM Metric WHERE `aws.kinesisanalytics.Application` = '${local.flink_app_name}' SINCE 24 hours ago"
      }
    }

    widget_line {
      title  = "Flink CPU Utilization"
      row    = 11
      column = 1
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT average(`aws.kinesisanalytics.cpuUtilization`) AS 'CPU %' FROM Metric WHERE `aws.kinesisanalytics.Application` = '${local.flink_app_name}' SINCE 6 hours ago TIMESERIES AUTO"
      }
    }

    widget_line {
      title  = "Flink Heap Memory Utilization"
      row    = 11
      column = 7
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT average(`aws.kinesisanalytics.heapMemoryUtilization`) AS 'Heap %' FROM Metric WHERE `aws.kinesisanalytics.Application` = '${local.flink_app_name}' SINCE 6 hours ago TIMESERIES AUTO"
      }
    }

    # ── Iceberg Commit Metrics ────────────────────────────────────────────────

    widget_markdown {
      title  = ""
      row    = 14
      column = 1
      width  = 12
      height = 1
      text   = "## Flink Application Metrics"
    }

    widget_line {
      title  = "Iceberg Commit Success"
      row    = 15
      column = 1
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT count(*) AS 'Commits' FROM Metric WHERE tableId = {{table_id}} AND metricName = 'iceberg.commit.success' SINCE 1 hour ago TIMESERIES AUTO"
      }
    }

    widget_line {
      title  = "Iceberg Commit E2E Latency (ms)"
      row    = 15
      column = 7
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT average(`iceberg.commit.e2e_latency_ms`) AS 'E2E Latency (ms)' FROM Metric WHERE tableId = {{table_id}} SINCE 1 hour ago TIMESERIES AUTO"
      }

      units {
        unit = "ms"
      }
    }

    widget_line {
      title  = "Iceberg Commit Duration (ms)"
      row    = 18
      column = 1
      width  = 4
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT average(`iceberg.commit.duration_ms`) AS 'Commit Duration (ms)' FROM Metric WHERE tableId = {{table_id}} SINCE 1 hour ago TIMESERIES AUTO"
      }

      units {
        unit = "ms"
      }
    }

    widget_line {
      title  = "Iceberg Batch Processing Latency (ms)"
      row    = 18
      column = 5
      width  = 4
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT average(`iceberg.commit.batch_processing_latency_ms`) AS 'Batch Latency (ms)' FROM Metric WHERE tableId = {{table_id}} SINCE 1 hour ago TIMESERIES AUTO"
      }

      units {
        unit = "ms"
      }
    }

    widget_line {
      title  = "Iceberg Commit File Count"
      row    = 18
      column = 9
      width  = 4
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT average(`iceberg.commit.file_count`) AS 'Files per Commit' FROM Metric WHERE tableId = {{table_id}} SINCE 1 hour ago TIMESERIES AUTO"
      }
    }
  }

  # ══════════════════════════════════════════════════════════════════════════
  # Page 5 — Glue & Optimizer Health
  # ══════════════════════════════════════════════════════════════════════════
  page {
    name = "Glue & Optimizer Health"

    widget_billboard {
      title  = "Compaction"
      row    = 1
      column = 1
      width  = 4
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT sum(`aws.glue.Iceberg table compaction success`) AS 'Success', sum(`aws.glue.Iceberg table compaction failure`) AS 'Failures' FROM Metric WHERE `aws.glue.DATABASE_NAME` = '${var.glue_catalog_db_name}' AND concat(`aws.glue.DATABASE_NAME`, '.', `aws.glue.TABLE_NAME`) = {{table_id}} SINCE 24 hours ago"
      }
    }

    widget_billboard {
      title  = "Snapshot Retention"
      row    = 1
      column = 5
      width  = 4
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT sum(`aws.glue.Iceberg table retention success`) AS 'Success', sum(`aws.glue.Iceberg table retention failure`) AS 'Failures' FROM Metric WHERE `aws.glue.DATABASE_NAME` = '${var.glue_catalog_db_name}' AND concat(`aws.glue.DATABASE_NAME`, '.', `aws.glue.TABLE_NAME`) = {{table_id}} SINCE 24 hours ago"
      }
    }

    widget_billboard {
      title  = "Orphan Deletion"
      row    = 1
      column = 9
      width  = 4
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT sum(`aws.glue.Iceberg table orphan_file_deletion success`) AS 'Success', sum(`aws.glue.Iceberg table orphan_file_deletion failure`) AS 'Failures' FROM Metric WHERE `aws.glue.DATABASE_NAME` = '${var.glue_catalog_db_name}' AND concat(`aws.glue.DATABASE_NAME`, '.', `aws.glue.TABLE_NAME`) = {{table_id}} SINCE 24 hours ago"
      }
    }

    widget_line {
      title  = "Optimizer Failure Trend"
      row    = 4
      column = 1
      width  = 8
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT sum(`aws.glue.Iceberg table compaction failure`) AS 'Compaction', sum(`aws.glue.Iceberg table retention failure`) AS 'Snapshot Retention', sum(`aws.glue.Iceberg table orphan_file_deletion failure`) AS 'Orphan Deletion' FROM Metric WHERE `aws.glue.DATABASE_NAME` = '${var.glue_catalog_db_name}' AND concat(`aws.glue.DATABASE_NAME`, '.', `aws.glue.TABLE_NAME`) = {{table_id}} SINCE 7 days ago TIMESERIES AUTO"
      }
    }

    widget_billboard {
      title  = "Data Retention Job — Overview"
      row    = 4
      column = 9
      width  = 4
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT uniqueCount(`aws.glue.JobRunId`) AS 'Total Runs', sum(`aws.glue.glue.driver.aggregate.numFailedTasks`) AS 'Failed Tasks', sum(`aws.glue.glue.driver.aggregate.numKilledTasks`) AS 'Killed Tasks' FROM Metric WHERE `aws.Namespace` = 'Glue' AND `aws.glue.JobName` = '${local.glue_retention_job}' AND `aws.glue.JobRunId` != 'ALL' SINCE 7 days ago"
      }
    }

    widget_line {
      title  = "Glue Optimizer - Average Run Duration"
      row    = 7
      column = 1
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT average(`aws.glue.Duration of job (hours)`) * 3600 AS 'Duration (s)' FROM Metric WHERE `aws.glue.DATABASE_NAME` = '${var.glue_catalog_db_name}' AND metricName = 'aws.glue.Duration of job (hours)' AND concat(`aws.glue.DATABASE_NAME`, '.', `aws.glue.TABLE_NAME`) = {{table_id}} SINCE 7 days ago TIMESERIES AUTO"
      }
    }

    widget_line {
      title  = "Optimizer Impact — Files Processed"
      row    = 7
      column = 7
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT sum(`aws.glue.Number of files compacted`) AS 'Files Compacted', sum(`aws.glue.Number of data files deleted`) AS 'Files Deleted (Snapshot Retention)', sum(`aws.glue.Number of orphan files deleted`) AS 'Orphan Files Deleted' FROM Metric WHERE `aws.glue.DATABASE_NAME` = '${var.glue_catalog_db_name}' AND concat(`aws.glue.DATABASE_NAME`, '.', `aws.glue.TABLE_NAME`) = {{table_id}} SINCE 7 days ago TIMESERIES AUTO"
      }
    }

    widget_line {
      title  = "Compaction Metrics Over Time"
      row    = 10
      column = 1
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT sum(`aws.glue.Number of bytes compacted`) AS 'Bytes Compacted', sum(`aws.glue.Number of DPUs allocated to compaction job`) AS 'DPUs Allocated' FROM Metric WHERE `aws.glue.DATABASE_NAME` = '${var.glue_catalog_db_name}' AND concat(`aws.glue.DATABASE_NAME`, '.', `aws.glue.TABLE_NAME`) = {{table_id}} SINCE 7 days ago TIMESERIES AUTO"
      }
    }

    widget_line {
      title  = "Snapshot Retention Metrics Over Time"
      row    = 10
      column = 7
      width  = 6
      height = 3

      nrql_query {
        account_id = var.newrelic_account_id
        query      = "SELECT sum(`aws.glue.Number of manifest files deleted`) AS 'Manifest Files Deleted', sum(`aws.glue.Number of manifest lists deleted`) AS 'Manifest Lists Deleted' FROM Metric WHERE `aws.glue.DATABASE_NAME` = '${var.glue_catalog_db_name}' AND concat(`aws.glue.DATABASE_NAME`, '.', `aws.glue.TABLE_NAME`) = {{table_id}} SINCE 7 days ago TIMESERIES AUTO"
      }
    }
  }
}


