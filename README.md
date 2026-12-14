# terraform-aws-federated-logs

Terraform module to provision AWS resources for New Relic Federated Logs. Creates an S3 bucket, Glue catalog database, Iceberg tables with optimizers, and IAM roles for Glue service, New Relic query access, and PCG writer access.

## Architecture

This module is deployed in two stages:

1. **Data Processing** (once per PCG fleet) — Creates a fleet-level IAM base role authenticated via IRSA or Pod Identity, an ABAC policy for assuming per-setup writer roles, and an AWS Connection Entity in New Relic. See the [data_processing module](./modules/data_processing).

2. **Federated Logs Setup** (once per log setup) — Creates an S3 bucket, Glue catalog database, a `pcg-writer` IAM role that trusts the fleet base role via ABAC tag matching, a New Relic reader role for cross-account query access, and Iceberg tables with configurable optimizer and retention settings.

The `fleet_entity_guid` from your PCG installation links the two stages together.

## Usage

Replace `<RELEASE_TAG>` with a tag from the [releases page](https://github.com/newrelic/terraform-aws-federated-logs/releases), for example the [latest release](https://github.com/newrelic/terraform-aws-federated-logs/releases/latest). Use the same tag for both stages.

```hcl
# Stage 1: Deploy once per PCG fleet
module "data_processing" {
  source = "git::https://github.com/newrelic/terraform-aws-federated-logs.git//modules/data_processing?ref=<RELEASE_TAG>"

  data_processing_module_name = "my-app-logs"
  newrelic_org_id             = "YOUR_NR_ORG_ID"
  fleet_entity_guid           = "YOUR_FLEET_ENTITY_GUID"
  fleet_name                  = "YOUR_FLEET_NAME" # optional — shown in the fleet dropdown on our dashboard

  clusters = {
    "prod-cluster" = {
      k8s_namespace            = "federated-logs"
      auth_mode                = "irsa" # "irsa" or "pod_identity"
      k8s_service_account_name = "pcg-writer-sa"
      oidc_provider_arn        = "arn:aws:iam::123456789012:oidc-provider/oidc.eks.us-east-1.amazonaws.com/id/EXAMPLE"
    }
  }
}

# Stage 2: Deploy once per log setup
module "federated_logs" {
  source = "git::https://github.com/newrelic/terraform-aws-federated-logs.git?ref=<RELEASE_TAG>"

  setup_name          = "my-app-logs"
  fleet_entity_guid   = "YOUR_FLEET_ENTITY_GUID"
  newrelic_org_id     = "YOUR_NR_ORG_ID"
  newrelic_account_id = 123456789
  newrelic_region     = "US" # "US" (default), "EU", or "STAGING"

  # AWS region where resources will be created. If not set, uses the provider's configured region.
  #region = "us-east-2"

  # Enable data retention feature (creates Glue job to delete old data)
  data_retention_enabled = true

  # Enable snapshot tagging (creates Glue job that tags each table's current
  # snapshot daily, kept for the table's snapshot_tagging.retain_days)
  snapshot_tagging_enabled = true

  # Override default Iceberg table parameters and optimizer settings
  default_table_setting = {
    retention_in_days = 30
    table_parameters = {
      "write.parquet.compression-codec"            = "zstd"
      "write.target-file-size-bytes"               = "33554432" # 32 MB
      "write.metadata.delete-after-commit.enabled" = "true"
      "write.metadata.previous-versions-max"       = "10"
      # Each snapshot_retention run (at most every 3 h) expires snapshots
      # older than this, so a table holds 1–4 h of snapshots. At least 1 h.
      "history.expire.max-snapshot-age-ms" = "3600000" # 1 h
    }
    optimizer_configuration = {
      orphan_file_deletion = {
        orphan_file_retention_period_in_days = 3
        run_rate_in_hours                    = 24
      }
      snapshot_retention = {
        clean_expired_files           = true
        run_rate_in_hours             = 3
      }
      compaction = {
        strategy              = "binpack"
        min_input_files       = 5
        delete_file_threshold = 1
      }
      # Used only when snapshot_tagging_enabled = true: a daily (01:00 UTC)
      # protected recovery point that survives the aggressive
      # snapshot_retention policy above. Each tag pins a snapshot for
      # retain_days, so expect ~retain_days pinned snapshots per table.
      snapshot_tagging = {
        retain_days = 7
      }
    }
  }

  # Define additional partition tables
  # Each entry can override table_parameters, optimizer_configuration,
  # routing_expression, and/or description — or use {} for all defaults
  partition_tables = {
    "application_log" = {
      retention_in_days = 5
    },
    "security_log" = {
      retention_in_days = 10
      optimizer_configuration = {
        compaction = {
          strategy              = "binpack"
          min_input_files       = 10
          delete_file_threshold = 2
        }
      }
    },
    "network_log" = {
      table_parameters = {
        "write.parquet.compression-codec" = "snappy"
        "write.distribution-mode"         = "hash"
      }
    }
  }
}
```

## Changing tables after creation

These table settings apply only when the module creates a table:

- `table_parameters` and the module's default Iceberg properties
- the seed schema and the partition spec

After that, Terraform ignores them: changing them in your configuration shows no plan diff and does not change the table. This keeps Terraform from overwriting changes made outside it, such as columns added since creation. A module upgrade that changes a default property doesn't change existing tables either. `optimizer_configuration` is separate and still updates existing tables.

To change or remove a property on an existing table, make an Iceberg commit:

- **Athena** `ALTER TABLE … SET TBLPROPERTIES`, for the [properties Athena supports](https://docs.aws.amazon.com/athena/latest/ug/querying-iceberg-creating-tables.html).
- **PyIceberg or Spark**, for any other property:

  ```python
  from pyiceberg.catalog.glue import GlueCatalog

  # Uses your default AWS credentials and region.
  table = GlueCatalog("glue").load_table("<database>.<table>")
  with table.transaction() as tx:
      tx.set_properties({"write.target-file-size-bytes": "33554432"})
  ```

Removing a key from `table_parameters` never removes it from the table. Use `tx.remove_properties("<key>")`.

## Prerequisites

Export your New Relic credentials as environment variables before running Terraform:

```sh
export NEW_RELIC_API_KEY="your-new-relic-api-key"
export NEW_RELIC_LICENSE_KEY="your-new-relic-license-key"  # required for data_processing module only
```

- `NEW_RELIC_API_KEY`: Used for NerdGraph API calls (fetching base role ARN, creating entities). Required by both stages.
- `NEW_RELIC_LICENSE_KEY`: Your New Relic license key (used by Flink to send metrics). Required by the data_processing module only.

These are read directly from the environment and are never stored in Terraform state.

## Upgrades and the Flink commit worker

Each release of this module pins the `flink-iceberg-commit-worker` JAR version it was tested with (the default of `flink_iceberg_commit_worker_version`) and verifies the JAR's sha256 (`modules/data_processing/flink-jar-versions.json`) before deploying it. To upgrade the commit worker, upgrade the module (`?ref=`). The first apply after a version change restarts the Flink application once (snapshot, then restore). To be notified of new releases, point Renovate or Dependabot at this module's tags.

Leave `flink_iceberg_commit_worker_version` unset. To roll back, use the previous module release. Set the variable only to run a fix New Relic gives you before it is in a module release: any version other than the default is deployed without sha256 verification, and the plan warns. `"latest"` still works but is deprecated, and it no longer receives new builds.

**Maintainers: moving the module to a new commit worker JAR.** In a PR to `development`, set the default of `flink_iceberg_commit_worker_version` in `modules/data_processing/variables.tf` to the new version, and replace the entry in `modules/data_processing/flink-jar-versions.json` with the new version and its sha256. `terraform test` fails if the two disagree. Compute the sha256 yourself: run `sha256sum` on the JAR downloaded from `https://nr-downloads-main.s3.amazonaws.com/pipeline-control-gateway/fed-logs/flink-iceberg-commit-worker-<version>.jar`. The published `<jar>.sha256` sidecar sits in the same bucket as the JAR, so use it only as a cross-check. Use `fix:` for a patch JAR and `feat:` for a minor or major one, and note the version change in the PR, since it ships in the next module release.

## Requirements

| Name | Version |
|------|---------|
| terraform | >= 1.6.0 |
| aws | >= 6.36.0 |
| newrelic | >= 3.102.2 |

## Inputs

| Name | Description                                                                                                                                                                                    | Type | Required |
|------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|------|----------|
| `setup_name` | A name for this federated logs setup (3–26 lowercase alphanumeric chars, hyphens allowed)                                                                                                      | `string` | yes |
| `fleet_entity_guid` | NGEP entity GUID of the PCG fleet (output of the data_processing module)                                                                                                                       | `string` | yes |
| `newrelic_org_id` | New Relic organization ID                                                                                                                                                                      | `string` | yes |
| `newrelic_account_id` | New Relic account ID                                                                                                                                                                           | `number` | yes |
| `newrelic_region` | New Relic region: 'US', 'EU', or 'STAGING'                                                                                                                                                     | `string` | no (default: `"US"`) |
| `region` | AWS region where resources will be created. If not set, uses the provider's configured region                                                                                                  | `string` | no |
| `data_retention_enabled` | Enable data retention feature (creates Glue job to delete old data based on per-table retention_in_days)                                                                                       | `bool` | no (default: `true`) |
| `snapshot_tagging_enabled` | Enable snapshot tagging (creates Glue job that tags each table's current Iceberg snapshot daily at 01:00 UTC, kept for per-table snapshot_tagging.retain_days)                                 | `bool` | no (default: `true`) |
| `enable_dashboard` | Create a New Relic dashboard with metrics for all federated-logs AWS resources                                                                                                                 | `bool` | no (default: `true`) |
| `default_table_setting` | Settings for the primary federated log table (retention, table parameters, optimizer config)                                                                                                   | `object` | no |
| `partition_tables` | Map of additional partition tables, each can override retention, table parameters, optimizer config, routing expression, and description                                                       | `map(object)` | no |
| `setup_description` | Optional description for the newrelic_federated_logs_setup resource                                                                                                                            | `string` | no |
| `query_connection_description` | Optional description for the per-setup newrelic_aws_connection wrapping the reader role                                                                                                        | `string` | no |
| `force_destroy_data_bucket` | When true, allows the S3 data bucket to be deleted even when it contains objects. **This will permanently delete the data present in the setup.** Set to true only for an intentional teardown | `bool` | no (default: `false`) |

## Outputs

| Name | Description |
|------|-------------|
| `s3_bucket_name` | Name of the S3 bucket storing federated logs |
| `s3_bucket_arn` | ARN of the S3 bucket |
| `glue_database_name` | Name of the Glue catalog database |
| `glue_service_role_arn` | ARN of the IAM role used by Glue for table maintenance |
| `pcg_writer_role_arn` | ARN of the IAM role for PCG to write federated logs |
| `nr_reader_role_arn` | ARN of the IAM role for New Relic to query federated logs |
| `iceberg_tables` | Map of created Iceberg table names and their configurations |
| `newrelic_federated_logs_setup_id` | ID of the newrelic_federated_logs_setup created for this AWS module |
| `newrelic_default_partition_id` | ID of the default partition created alongside the federated logs setup |
| `newrelic_query_connection_id` | ID of the per-setup newrelic_aws_connection wrapping the reader role |

## Examples

- [Data Processing](./examples/data_processing) — Fleet-level setup (once per PCG fleet): base IAM role, ABAC policy, and AWS Connection Entity
- [Federated Logs Setup](./examples/federated_logs_setup) — Per-setup deployment: S3 bucket, Glue database, Iceberg tables, PCG writer role, and reader role
