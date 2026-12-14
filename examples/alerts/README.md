# Federated Logs Alerts Example

This example provides eleven recommended New Relic alert conditions for common federated logs failures. [`alerts.tf`](./alerts.tf) defines everything: two alert policies and the eleven NRQL alert conditions.

Unlike the other examples, this is not a root module to run from this directory. Copy the content of `alerts.tf` into your own Terraform configuration and apply it there.

These alerts are a starting point. The thresholds are sample values, so adjust them, and add or change conditions to fit your setup.

## Alerts

| # | Alert | Policy | Fires when | Incident shows | What to do |
|---|-------|--------|------------|----------------|------------|
| 1 | PCG down | critical | No PCG pod in a cluster has sent metrics for 5 minutes | Cluster | Check the PCG deployment and pods: status, events, and restarts. If the pods are running, check the license key and the network path to New Relic. |
| 2 | Write failures | critical | PCG fails to write log batches in a cluster in every 5-minute period for 10 minutes | Cluster, error type | Check the error type. For `s3_write_error`, see alert 3 for the cause. |
| 3 | S3 / IAM access errors | critical | S3 denies access, or PCG can't assume its writer role, at least once in a 5-minute period | Cluster, error type | Fix the writer role's permissions or trust policy, the bucket policy, or the KMS key policy. |
| 4 | Sustained backpressure | critical | PCG rejects incoming data every minute for 10 minutes | Cluster, reason | For `cpu` or `memory`, raise the pod limits or the HPA maximum replicas. For `queue_depth`, add replicas and check S3 latency. |
| 5 | High PCG latency | warning | The P99 time from receiving a log to writing it to S3 is above 30 seconds for 15 minutes | Cluster | Add replicas, then check for S3 throttling. |
| 6 | Flow stopped | warning | PCG writes no files for a partition for 15 minutes | Cluster, partition | Check your log sources and the routing rules for the partition. |
| 7 | Late messages | critical | Flink is behind, or a file is stuck. The oldest message in a fleet's Flink SQS queue is older than 5 minutes, for 5 minutes | Fleet queue | Check, in order: the dead-letter queue and the Flink logs for commit errors; the Flink application status and restarts; whether messages are piling up in the queue (backlog) because Flink is slow. |
| 8 | Flink SQS dead-letter queue | critical | A fleet's Flink dead-letter queue has at least one message | Fleet dead-letter queue | Check the Flink application logs for the commit error, then act on the error type, as described under Flink queue alerts. |
| 9 | Glue compaction failure | critical | A compaction job fails for a setup's table | Glue database (setup) | In the AWS Glue console, open the table in this database and check its optimizer run history for the error. |
| 10 | Glue snapshot retention failure | critical | A snapshot retention job fails for a setup's table | Glue database (setup) | Same as alert 9. |
| 11 | Glue orphan file deletion failure | critical | An orphan file deletion job fails for a setup's table | Glue database (setup) | Same as alert 9. |

Each condition checks every cluster, partition, fleet queue, or setup on its own, so new ones are covered without changes. The conditions are split across two policies:

- `federated-logs-critical` — alerts 1–4 and 7–11. These problems stop logs from reaching your table, or affect your table's health.
- `federated-logs-warning` — alerts 5 and 6. These problems need a look soon, but they may be expected or don't stop logs right away.

### PCG alerts (1–6)

These alerts watch PCG, the first stage. They use the metrics that PCG sends to New Relic.

Alerts 1 and 4 use metrics that every PCG sends, including PCGs that don't send logs to federated logs. To leave those PCGs out, use `cluster_filter`.

### Flink queue alerts (7–8)

Each fleet has two Amazon SQS queues, created by the data processing module:

- `newrelic-fed-logs-fleet-<name>-flink-sqs-queue`, the main queue that Flink reads from
- `newrelic-fed-logs-fleet-<name>-flink-sqs-dlq`, its dead-letter queue

These alerts watch the second stage. When PCG writes a file to S3, a message about that file goes into the fleet's main queue, and Flink reads it from there. If Flink stops reading, messages wait in the queue. Your new logs are in S3, but you can't query them yet. Alert 7 fires when the oldest message in a fleet's queue is older than 5 minutes, for 5 minutes.

The metric stream sends SQS metrics in delayed batches. An idle queue or a short gap in the stream doesn't mean Flink is down, so when the data stops, alert 7 closes any open incident instead of opening a new one.

If Flink doesn't commit a file after three receives of its message, 300 seconds apart (the defaults of `sqs_max_receive_count` and `sqs_visibility_timeout`), SQS moves the message to the dead-letter queue. Those logs won't become queryable unless you fix the problem and move the messages back. Alert 7 can't see these files, because they're no longer in the main queue, so alert 8 watches the dead-letter queue.

When alert 8 fires, check the Flink application logs for the commit error, then act on the error type:

- For a permission or throttling error in your AWS account, fix it, then move the messages back to the main queue.
- For any other error, contact New Relic support and include the error and one message from the dead-letter queue. Leave the messages in the dead-letter queue until the cause is fixed.

If you move messages back before the cause is fixed, they return to the dead-letter queue after about 15 minutes. If you delete a message, or it expires after the 14-day retention period, its log file stays in S3 but never becomes queryable.

### Glue optimizer alerts (9–11)

These alerts watch the three Glue jobs that keep each setup's Iceberg table healthy: compaction, snapshot retention, and orphan file deletion. When one of these jobs fails, AWS sends a failure metric to CloudWatch under the `AWS/Glue` namespace. The metric stream brings it into New Relic as a `Metric` event.

The conditions look only at Glue databases whose names start with `newrelic_fed_logs_`, the prefix every federated logs setup uses. Each setup has its own database, so each incident names the database and, through it, the setup where the job failed. If no new data arrives, an incident closes 24 hours after the last data point.

These alerts are in the critical policy. A failed Glue job doesn't stop logs from being written or change query results. But if it keeps failing, the table gets slower to query (compaction), its metadata grows (snapshot retention), or unused files keep adding to your S3 storage cost (orphan file deletion).

## Prerequisites

- PCG is installed in each cluster and sends its metrics to the New Relic account where you create the alerts. Alerts 1–6 use these metrics.
- The New Relic AWS integration with CloudWatch Metric Streams is set up. Alerts 7–11 use it. See [Integrate via CloudFormation and CloudWatch metric stream](https://docs.newrelic.com/docs/infrastructure/amazon-integrations/aws-integration-for-metrics/via-cloudformation-cwms).
- Your metric stream includes the `AWS/SQS` namespace (alerts 7–8) and the `AWS/Glue` namespace (alerts 9–11). If your stream uses namespace filters, add both namespaces to the included list.
- The [New Relic Terraform provider](https://docs.newrelic.com/docs/infrastructure-as-code/terraform/terraform-intro) is configured in your root module, for example with a user API key in the `NEW_RELIC_API_KEY` environment variable.

### Verify the metrics

Before you create the alerts, check that the metrics are arriving in your account. Run these queries in the [query builder](https://docs.newrelic.com/docs/query-your-data/explore-query-data/get-started/introduction-querying-new-relic-data). If a query returns no results, review the prerequisites.

```sql
-- PCG (alerts 1-6): expect all three metrics for each PCG cluster that sends logs to federated logs
SELECT count(*) FROM Metric
WHERE metricName IN ('otelcol_nrreceiver_health_status', 'otelcol_icebergexporter_files_written', 'otelcol_icebergexporter_pcg_total_latency_ms')
AND service.name = 'pipeline-control-gateway'
FACET metricName, clusterName SINCE 1 hour ago

-- Flink queue (alert 7): expect one queue per fleet, usually with values under one minute
SELECT max(aws.sqs.ApproximateAgeOfOldestMessage) FROM Metric
WHERE aws.sqs.QueueName LIKE 'newrelic-fed-logs-fleet-%-flink-sqs-queue'
FACET aws.sqs.QueueName SINCE 1 day ago

-- Flink dead-letter queue (alert 8): expect one queue per fleet, usually 0
SELECT max(aws.sqs.ApproximateNumberOfMessagesVisible) FROM Metric
WHERE aws.sqs.QueueName LIKE 'newrelic-fed-logs-fleet-%-flink-sqs-dlq'
FACET aws.sqs.QueueName SINCE 1 day ago

-- Glue (alerts 9-11): also counts success metrics, so you see results even if no job has failed
SELECT count(*) FROM Metric
WHERE metricName LIKE 'aws.glue.Iceberg table %'
FACET metricName, `aws.glue.DATABASE_NAME` SINCE 7 days ago
```

PCG sends `otelcol_icebergexporter_append_errors` and `otelcol_icebergexporter_s3_errors` only when there is a problem, so it's normal not to see them yet.

## Usage

Create these alerts once for each New Relic account.

1. Copy the content of [`alerts.tf`](./alerts.tf) into your Terraform configuration.

2. Update the `locals` block at the top:
   - `nr_account_id` — replace the placeholder `0` with your New Relic account ID
   - `cluster_filter` — optional, limits alerts 1–6 to some PCG clusters, for example `"AND clusterName IN ('cluster-a', 'cluster-b')"`
   - `queue_filter` — optional, limits alerts 7–8 to some fleets, for example `"AND aws.sqs.QueueName LIKE 'newrelic-fed-logs-fleet-<name>-flink-%'"`. Replace `<name>` with the part of your queue name between `newrelic-fed-logs-fleet-` and `-flink`. The Flink queue query above lists your queue names.

3. Optionally change the threshold, duration, or NRQL query in any condition.

4. On any machine or CI/CD pipeline where Terraform is installed, run:

```sh
terraform init
terraform plan
terraform apply
```

The alerts add 13 resources: two alert policies and eleven alert conditions. In a configuration with nothing else pending, the plan reads `13 to add, 0 to change, 0 to destroy`. If it shows other changes, they don't come from the alerts, so review them before you apply. To see the alerts, go to **Alerts > Alert Conditions** and search for `federated-logs`. Each incident names the cluster, partition, fleet queue, or Glue database where the problem is.

## Notifications

The alert policies don't send notifications on their own. To get notified in Slack, PagerDuty, email, or another destination, [create a workflow](https://docs.newrelic.com/docs/alerts/get-notified/incident-workflows/) for each policy:

- A workflow that filters on the policy name `federated-logs-critical`, sent to your paging destination.
- A workflow that filters on the policy name `federated-logs-warning`, sent to Slack or email.

## Notes

- One problem can open several incidents. If PCG loses S3 permissions, alert 3 opens first, then alert 2, and then alert 6 if the problem continues. Start with alert 3, because it names the fix. Alert 2 also catches write failures that aren't permission problems, such as network errors or throttling.
- Alerts 2 and 3 look at 5-minute periods, so failures that come and go still open an incident.
- Alert 1 fires only when every PCG pod in a cluster stops reporting. It also fires when PCG runs but can't send metrics to New Relic, and when you remove a cluster on purpose. Close that last kind of incident manually.
- PCG writes most files when its flush timeout ends, so normal latency is close to that timeout. Set the alert 5 threshold at least 20 seconds above it.
- Alert 6 also fires for partitions that are quiet on purpose, such as test partitions or sources that only send logs during working hours. To leave them out, add `AND exporter NOT IN ('iceberg/<partition ID>')` to its query, or disable the condition.
- Alert 6 can't fire until a partition writes its first file after a PCG restart. PCG reports `otelcol_icebergexporter_files_written` for a partition only after a pod writes a file to it. If every PCG pod in a cluster restarts, for example during a deploy or a config change, and a partition receives no logs afterwards, there is no data for the alert to check. After a deploy or a routing change, confirm that each partition is writing files:

  ```sql
  SELECT sum(otelcol_icebergexporter_files_written) FROM Metric
  WHERE service.name = 'pipeline-control-gateway'
  FACET clusterName, exporter SINCE 30 minutes ago
  ```

  A partition that's missing from the results, or shows 0, isn't receiving logs.
- Alert 7's threshold of 300 seconds is the default SQS visibility timeout of the data processing module. If you changed `sqs_visibility_timeout`, use that value.
- An alert 8 incident stays open while the dead-letter queue has messages and the metric stream keeps reporting. If the stream sends no data for 30 minutes, the incident closes even though messages remain.
- Alerts 7–11 need the metric stream. While the stream sends no data, these alerts can't fire.
- Alerts 9–11 tell you when a Glue job fails, not when it stops running. You can create your own alert for that, matched to how often you expect the job to run.
