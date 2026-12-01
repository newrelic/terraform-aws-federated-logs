#!/usr/bin/env bash
# Table health lab in an AWS sandbox account. Every AWS call goes through the cred helper.
#
#   lab.sh plan | apply [-var ...]   Terraform: buckets, databases, optimizer role, table health jobs
#   lab.sh tables <kind>       create the induced-fault tables for one setup (dup, file or infra)
#   lab.sh optimizers <kind>   enable Glue compaction on the finished tables of one setup
#   lab.sh status              optimizer runs per table
#   lab.sh down                destroy everything the lab created (asks first)
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
PKG="$(cd "$HERE/../.." && pwd)"
CRED="${CRED:-$HOME/Workspace/cred/cred}"
PROFILE="${AWS_CRED_PROFILE:-logging-sandbox}"
export AWS_REGION="${AWS_REGION:-us-west-2}"
KINDS=(dup file infra)

aws_() { "$CRED" aws "$PROFILE" -- aws "$@"; }
tf() { (cd "$HERE/terraform" && "$CRED" aws "$PROFILE" -- terraform "$@"); }

targets() {
  local t=(aws_s3_bucket.data aws_glue_catalog_database.lab aws_iam_role.optimizer aws_iam_role_policy.optimizer
           aws_iam_role.race aws_iam_role_policy.race aws_s3_object.race_script aws_glue_job.race)
  for k in "${KINDS[@]}"; do
    for r in aws_s3_bucket.newrelic_artifacts aws_s3_object.table_health_package aws_s3_object.table_health_script \
             aws_iam_role.table_health aws_iam_role_policy.table_health aws_iam_role.table_health_fix \
             aws_iam_role_policy.table_health_fix aws_glue_job.table_health aws_glue_job.table_health_fix \
             aws_glue_trigger.table_health aws_s3_bucket_lifecycle_configuration.corrupted; do
      t+=("module.setup[\"$k\"].$r")
    done
  done
  printf -- '-target=%s\n' "${t[@]}"
}

account() { aws_ sts get-caller-identity --query Account --output text | tail -1; }

lab_tables() {  # prints "database table" for every Iceberg table in the lab databases
  for k in "${KINDS[@]}"; do
    aws_ glue get-tables --database-name "th_lab_$k" --query 'TableList[].Name' --output text 2>/dev/null \
      | tail -1 | tr '\t' '\n' | sed "/^$/d; s/^/th_lab_$k /"
  done
}

case "${1:-}" in
  plan)
    tf init -input=false >/dev/null
    mapfile -t T < <(targets)
    tf plan -input=false "${T[@]}" -var "region=$AWS_REGION" "${@:2}"
    ;;
  apply)
    tf init -input=false >/dev/null
    mapfile -t T < <(targets)
    tf apply -input=false -auto-approve "${T[@]}" -var "region=$AWS_REGION" "${@:2}"
    ;;
  tables)
    kind="${2:?usage: lab.sh tables dup|file|infra}"
    acct="$(account)"
    "$CRED" aws "$PROFILE" -- "$PKG/.venv-gen/bin/python" -I "$HERE/make_lab_tables.py" \
      --kind "$kind" --region "$AWS_REGION" --bucket "th-lab-$kind-$acct-$AWS_REGION" --database "th_lab_$kind" \
      --work "$PKG/.generated/lab/$kind"
    ;;
  optimizers)
    kind="${2:?usage: lab.sh optimizers dup|file|infra}"
    acct="$(account)"
    role="arn:aws:iam::$acct:role/th-lab-glue-optimizer"
    config="{\"roleArn\":\"$role\",\"enabled\":true,\"compactionConfiguration\":{\"icebergConfiguration\":{\"strategy\":\"binpack\",\"minInputFiles\":5,\"deleteFileThreshold\":1}}}"
    lab_tables | while read -r db table; do
      [[ "$db" == "th_lab_$kind" ]] || continue
      # Only tables the generator finished: a table still being built has data files not yet uploaded.
      if [[ ! -f "$PKG/.generated/lab/$kind/expected/$table.json" ]]; then echo "skipped  $db.$table (incomplete)"; continue; fi
      if aws_ glue get-table-optimizer --catalog-id "$acct" --database-name "$db" --table-name "$table" \
           --type compaction >/dev/null 2>&1; then
        echo "exists   $db.$table"
      else
        aws_ glue create-table-optimizer --catalog-id "$acct" --database-name "$db" --table-name "$table" \
          --type compaction --table-optimizer-configuration "$config" >/dev/null && echo "created  $db.$table"
      fi
    done
    ;;
  status)
    acct="$(account)"
    lab_tables | while read -r db table; do
      runs="$(aws_ glue list-table-optimizer-runs --catalog-id "$acct" --database-name "$db" --table-name "$table" \
        --type compaction --max-results 20 \
        --query 'TableOptimizerRuns[].[eventType,startTimestamp,error]' --output json 2>/dev/null | tail -n +1)"
      python3 - "$db.$table" "$runs" <<'PY'
import json, sys
name, raw = sys.argv[1], sys.argv[2]
try:
    runs = json.loads(raw[raw.index("["):]) if "[" in raw else []
except ValueError:
    runs = []
events = "".join({"completed": "C", "failed": "F"}.get(r[0], "R") for r in runs)
error = next((r[2] for r in runs if r[2]), "")
print(f"{name:72} runs={len(runs):2} newest-first={events:20} {error[:110]}")
PY
    done
    ;;
  down)
    echo "This deletes the lab: optimizers, the th_lab_* databases and tables, the th-lab buckets (with every object),"
    echo "the artifacts buckets, the table health jobs and roles, and th-lab-glue-optimizer."
    read -r -p "Type 'delete the lab' to continue: " answer
    [[ "$answer" == "delete the lab" ]] || { echo "Nothing deleted."; exit 1; }
    acct="$(account)"
    lab_tables | while read -r db table; do
      aws_ glue delete-table-optimizer --catalog-id "$acct" --database-name "$db" --table-name "$table" \
        --type compaction >/dev/null 2>&1 || true
      aws_ glue delete-table --catalog-id "$acct" --database-name "$db" --name "$table" >/dev/null
    done
    mapfile -t T < <(targets)
    tf destroy -input=false -auto-approve "${T[@]}" -var "region=$AWS_REGION"
    ;;
  *)
    sed -n '2,9p' "$0"
    exit 3
    ;;
esac
