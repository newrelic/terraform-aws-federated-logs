# =============================================================================
# Integration Tests: federated_logs_monitoring module
# =============================================================================
#
# What we test here:
#   1. The dashboard is tagged with the setup GUID it monitors, so the
#      Federated Logs UI can find a setup's dashboard by entity tag.
#
# =============================================================================

# Mock New Relic provider: no API calls, no credentials. Computed attributes
# (like the dashboard guid) get generated fake values.
mock_provider "newrelic" {}

# -----------------------------------------------------------------------------
# TEST: dashboard carries the federated_logs_setup_id tag
# -----------------------------------------------------------------------------
# command = apply (against the mock) rather than plan: the dashboard guid is
# only known after creation, so a plan-time assert on the tag's guid would be
# comparing unknown values.
run "test_dashboard_tagged_with_setup_id" {
  command = apply

  variables {
    newrelic_account_id  = 1234567
    setup_name           = "inttest-monitoring-01"
    setup_id             = "MTIzNDU2N3xOR0VQfEZFREVSQVRFRF9MT0dTX1NFVFVQfDAxYWJjZGVm"
    s3_bucket_name       = "newrelic-fed-logs-inttest-monitoring-01"
    glue_catalog_db_name = "newrelic_fed_logs_inttest_monitoring_01"
    sqs_queue_arn        = "arn:aws:sqs:us-east-1:123456789012:test-fleet-flink-sqs-queue"
    fleet_entity_guid    = "MTIzNDU2N3xOR0VQfEZMRUVUfDAxYWJjZGVm"
  }

  module {
    source = "./modules/federated_logs_monitoring"
  }

  assert {
    condition     = one(newrelic_entity_tags.dashboard_setup_link.tag).key == "federated_logs_setup_id"
    error_message = "Dashboard tag key must be 'federated_logs_setup_id': the Federated Logs UI searches for exactly this key."
  }

  assert {
    condition     = one(newrelic_entity_tags.dashboard_setup_link.tag).values == toset([var.setup_id])
    error_message = "Dashboard tag value must be the setup entity GUID (var.setup_id): the UI looks up a setup's dashboard by that GUID."
  }

  assert {
    condition     = newrelic_entity_tags.dashboard_setup_link.guid == newrelic_one_dashboard.this.guid
    error_message = "The setup tag must be applied to this module's dashboard, not another entity."
  }
}
