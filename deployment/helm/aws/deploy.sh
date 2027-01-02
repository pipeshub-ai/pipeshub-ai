#!/usr/bin/env bash
# One-command PipesHub deployment on AWS EKS: cluster, storage, load balancer,
# TLS, S3, backups, and the Helm release. Safe to re-run; every step skips
# what already exists. See docs/deployment/aws-eks.md.
#
#   ./deployment/helm/aws/deploy.sh --domain pipeshub.example.com --region us-east-1 --inbound-cidrs 203.0.113.0/24
#   ./deployment/helm/aws/deploy.sh --domain pipeshub.example.com --region us-east-1 --destroy
#   ./deployment/helm/aws/deploy.sh --domain pipeshub.example.com --region us-east-1 \
#     --existing-cluster --cluster my-cluster --zone us-east-1a
set -Eeuo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
AWS_DIR="${ROOT}/deployment/helm/aws"

CLUSTER="${CLUSTER:-pipeshub}"
NAMESPACE="${NAMESPACE:-pipeshub}"
RELEASE="${RELEASE:-pipeshub-ai}"
DOMAIN="${DOMAIN:-}"
REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-}}"
HOSTED_ZONE_ID="${HOSTED_ZONE_ID:-}"
CERT_ARN="${ALB_CERT_ARN:-}"
KMS_KEY_ARN="${KMS_KEY_ARN:-}"
K8S_VERSION="${K8S_VERSION:-}"
ZONES="${ZONES:-}"
BUCKET="${BUCKET:-}"
IMAGE_REF="${PIPESHUB_IMAGE:-}"
DOCKER_TOKEN="${PIPESHUB_DOCKER_TOKEN:-}"
DOCKER_USERNAME_ARG="${PIPESHUB_DOCKER_USERNAME:-}"
TOKEN_FROM_FLAG=false
USE_CUSTOM_IMAGE=false
USE_PRIVATE_IMAGE=false
BACKUPS=true
ASSUME_YES=false
PURGE=false
EXISTING_CLUSTER=false
ZONE="${PIPESHUB_ZONE:-}"
STORAGE_CLASS="${STORAGE_CLASS:-gp3}"
SECRET_NAME="${SECRET_NAME:-pipeshub-ai-secrets}"
CONFIGURE_BUCKET=false
DISCARD_KEY=false
PIPESHUB_INBOUND_CIDRS="${PIPESHUB_INBOUND_CIDRS:-}"
PIPESHUB_ALLOW_PUBLIC_ACCESS="${PIPESHUB_ALLOW_PUBLIC_ACCESS:-}"
ACTION=deploy
# The AWS Load Balancer Controller chart and the SHA-256 of the IAM policy published at the tag of the controller in
# that chart (its appVersion). Move both together: a policy that does not match is refused.
LBC_CHART_VERSION="${LBC_CHART_VERSION:-3.6.3}"
LBC_POLICY_SHA256="${LBC_POLICY_SHA256:-16f232c9d9f79366fe949c4550ad517a202380058a9e48d45a4e215044a20a6a}"

usage() {
  cat <<'EOF'
Usage: deploy.sh --domain HOST [options]

Creates the EKS cluster, gp3 storage, load balancer, TLS certificate, S3 bucket,
Helm release, DNS record and daily backups. A new cluster takes about an hour,
mostly waiting for EKS. Re-running the same command skips what already exists
and upgrades the Helm release.

Required for a deploy (--destroy and --render-cluster-config do not need it):
  --domain HOST            Public hostname for PipesHub, e.g. pipeshub.example.com

Required for a new install with an internet-facing load balancer (the default;
--existing-cluster makes an internal one):
  --inbound-cidrs A,B      Address ranges that may reach the load balancer, e.g.
                           203.0.113.0/24,198.51.100.7/32. Until the first
                           administrator exists, anyone who reaches it can create
                           it. A re-run without this keeps the ranges in use
  --allow-public-access    Accept a load balancer open to the whole internet

Options:
  --region REGION          AWS region (default: AWS_REGION or aws configure)
  --cluster NAME           EKS cluster name (default: pipeshub, or CLUSTER)
  --namespace NAME         Kubernetes namespace (default: pipeshub, or NAMESPACE)
  --release NAME           Helm release name (default: pipeshub-ai, or RELEASE)
  --hosted-zone-id ID      Route 53 public zone for DNS and certificate validation
                           (default: found automatically from --domain)
  --cert-arn ARN           Use this ACM certificate instead of requesting one
  --kms-key-arn ARN        Use this KMS key for Kubernetes Secrets
  --k8s-version X.Y        Kubernetes version (default: EKS default version)
  --zones a,b,c            Three availability zones (default: first three that offer m7i)
  --bucket NAME            S3 bucket for files (default: pipeshub-<cluster>-<account>-<region>)
  --image ACCOUNT/IMAGE[:TAG]
                           pipeshub-ai image. With no tag, uses the slim image
                           of the release in the chart (appVersion in Chart.yaml).
                           A private image also needs a Docker token. Omit this
                           to use the public image pipeshubai/pipeshub-ai
  --docker-username USER   Owner of the Docker token (default: the account in --image)
  --docker-token TOKEN     Registry token. Prefer PIPESHUB_DOCKER_TOKEN so the
                           token is not saved in shell history. With no token,
                           the public image is used
  --existing-cluster       Install into a cluster you already run, every pod in
                           one zone. Creates the S3 bucket, Pod Identity access,
                           certificate, DNS record and saved secret-key. Does not
                           create or change the cluster, its nodes, storage
                           classes, add-ons, or the load balancer controller.
                           Needs --cluster and --zone
  --zone ZONE              Availability zone for --existing-cluster, e.g. us-east-1a
  --storage-class NAME     StorageClass for --existing-cluster (default: gp3). It
                           must use volumeBindingMode WaitForFirstConsumer
  --configure-bucket       Change the settings of an existing --bucket: block
                           public access, SSE-KMS and versioning, where they
                           differ. Without it such a bucket is only read, and
                           the differences are listed. Not needed for a bucket
                           this script created: a re-run adds what it lacks
  --no-backups             Skip the AWS Backup plan
  --render-cluster-config  Print the eksctl config and exit. Needs --region,
                           --zones, --kms-key-arn and --k8s-version; makes no AWS calls
  --destroy                Remove the release and the cluster. Keeps S3, EBS volumes,
                           backups, KMS key and the saved secret-key. With
                           --existing-cluster, removes only the release and
                           keeps the cluster and the database volume claims
  --discard-unsaved-key    With --destroy, go on even when a secret-key that will
                           be deleted is not shown to be the one saved in Secrets
                           Manager. That key cannot be recovered
  --purge                  With --destroy, also delete this cluster's database disks,
                           snapshots, backup vault, saved secret-key, and the
                           default bucket pipeshub-<cluster>-<account>-<region>.
                           The saved key can be restored for 30 days when --purge
                           schedules its deletion, and a deletion that was
                           already scheduled keeps its date.
                           A different --bucket is refused. Implies --destroy.
                           The KMS key is kept. Not allowed with --existing-cluster
  -y, --yes                Do not ask for confirmation
  -h, --help               Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --domain) DOMAIN="$2"; shift 2 ;;
    --region) REGION="$2"; shift 2 ;;
    --cluster) CLUSTER="$2"; shift 2 ;;
    --namespace) NAMESPACE="$2"; shift 2 ;;
    --release) RELEASE="$2"; shift 2 ;;
    --hosted-zone-id) HOSTED_ZONE_ID="${2#/hostedzone/}"; shift 2 ;;
    --cert-arn) CERT_ARN="$2"; shift 2 ;;
    --inbound-cidrs) PIPESHUB_INBOUND_CIDRS="$2"; shift 2 ;;
    --allow-public-access) PIPESHUB_ALLOW_PUBLIC_ACCESS=true; shift ;;
    --kms-key-arn) KMS_KEY_ARN="$2"; shift 2 ;;
    --k8s-version) K8S_VERSION="$2"; shift 2 ;;
    --zones) ZONES="$2"; shift 2 ;;
    --bucket) BUCKET="$2"; shift 2 ;;
    --image) IMAGE_REF="$2"; shift 2 ;;
    --docker-username) DOCKER_USERNAME_ARG="$2"; shift 2 ;;
    --docker-token) DOCKER_TOKEN="$2"; TOKEN_FROM_FLAG=true; shift 2 ;;
    --existing-cluster) EXISTING_CLUSTER=true; shift ;;
    --zone) ZONE="$2"; shift 2 ;;
    --storage-class) STORAGE_CLASS="$2"; shift 2 ;;
    --configure-bucket) CONFIGURE_BUCKET=true; shift ;;
    --discard-unsaved-key) DISCARD_KEY=true; shift ;;
    --no-backups) BACKUPS=false; shift ;;
    --render-cluster-config) ACTION=render; shift ;;
    --destroy) ACTION=destroy; shift ;;
    --purge) PURGE=true; shift ;;
    -y|--yes) ASSUME_YES=true; shift ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; echo "deploy-eks: unknown option $1" >&2; exit 2 ;;
  esac
done

if $PURGE; then
  [[ "$ACTION" == render ]] && { usage >&2; echo "deploy-eks: --purge cannot be combined with --render-cluster-config" >&2; exit 2; }
  # Purge deletes disks by cluster tag and fails while any is attached. On a
  # shared cluster that would match, or wait on, other teams' volumes.
  $EXISTING_CLUSTER && { usage >&2; echo "deploy-eks: --purge cannot be combined with --existing-cluster" >&2; exit 2; }
  ACTION=destroy
fi

if [ -t 1 ]; then C_CYAN=$'\033[36m'; C_RED=$'\033[31m'; C_GREEN=$'\033[32m'; C_RESET=$'\033[0m'
else C_CYAN=""; C_RED=""; C_GREEN=""; C_RESET=""; fi
step() { printf '\n%s==>%s %s\n' "$C_CYAN" "$C_RESET" "$*"; }
note() { printf '    %s\n' "$*"; }
die() { printf '%sdeploy-eks:%s %s\n' "$C_RED" "$C_RESET" "$*" >&2; exit 1; }
# shellcheck source=registry-auth.sh
source "${AWS_DIR}/registry-auth.sh"
# shellcheck source=ingress-access.sh
source "${AWS_DIR}/ingress-access.sh"
on_error() { # exit code, line, command
  printf '%sdeploy-eks:%s failed (exit %s) at line %s: %s\n' "$C_RED" "$C_RESET" "$1" "$2" "$3" >&2
  printf '    Fix the cause and re-run the same command; finished steps are skipped.\n' >&2
}
trap 'on_error $? $LINENO "$BASH_COMMAND"' ERR

[[ "$CLUSTER" =~ ^[a-zA-Z][a-zA-Z0-9-]{0,99}$ ]] || die "invalid cluster name: $CLUSTER"

render_cluster_config() {
  local zones_json
  zones_json="[\"${ZONES//,/\", \"}\"]"
  sed \
    -e "s|\[\"us-east-1a\", \"us-east-1b\", \"us-east-1c\"\]|${zones_json}|" \
    -e "s|region: us-east-1\$|region: ${REGION}|" \
    -e "s|value: us-east-1\$|value: ${REGION}|" \
    -e "s|^  name: pipeshub\$|  name: ${CLUSTER}|" \
    -e "s|^  version: \".*\"\$|  version: \"${K8S_VERSION}\"|" \
    -e "s|keyARN: .*|keyARN: ${KMS_KEY_ARN}|" \
    "${AWS_DIR}/cluster.yaml"
}

if [[ "$ACTION" == render ]]; then
  [[ -n "$REGION" && -n "$ZONES" && -n "$KMS_KEY_ARN" && -n "$K8S_VERSION" ]] \
    || die "--render-cluster-config needs --region, --zones, --kms-key-arn and --k8s-version"
  render_cluster_config
  exit 0
fi

if $DISCARD_KEY && { [[ "$ACTION" != destroy ]] || $PURGE; }; then
  usage >&2
  echo "deploy-eks: --discard-unsaved-key is only used with --destroy; --purge already deletes the key" >&2
  exit 2
fi

# Reject a deploy before installing tools or calling AWS.
if [[ "$ACTION" == deploy ]]; then
  [[ -n "$DOMAIN" ]] || { usage >&2; die "--domain is required"; }
  [[ "$DOMAIN" =~ ^[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$ ]] || die "invalid domain: $DOMAIN"
  if [[ -n "$IMAGE_REF" ]]; then
    parse_image_ref "$IMAGE_REF" "$DOCKER_USERNAME_ARG"
    USE_CUSTOM_IMAGE=true
    [[ -n "$DOCKER_TOKEN" ]] && USE_PRIVATE_IMAGE=true
  elif [[ -n "$DOCKER_TOKEN" ]]; then
    die "a Docker token was set but no image. Pass --image account/image[:tag]"
  fi
  if $EXISTING_CLUSTER; then
    [[ -n "$ZONE" ]] || die "--existing-cluster needs --zone, for example --zone us-east-1a"
  elif [[ -n "$ZONE" ]]; then
    die "--zone is only used with --existing-cluster"
  fi
  [[ "${PIPESHUB_INGRESS:-true}" == true ]] \
    || die "PIPESHUB_INGRESS=false is for install.sh. deploy.sh creates the certificate and DNS record for the Ingress"
  # Malformed ranges, and ones that open the internet, need no tool to be found. The plan settles the rest: a values file
  # can make the load balancer internal, and reading it needs Helm.
  if [[ -n "$PIPESHUB_INBOUND_CIDRS" ]]; then
    likely_scheme=internet-facing
    if $EXISTING_CLUSTER || [[ "${PIPESHUB_TOPOLOGY:-}" == single-az || -n "${PIPESHUB_EXTRA_VALUES:-}" ]]; then
      likely_scheme=internal
    fi
    check_inbound_cidrs "$(printf '%s' "$PIPESHUB_INBOUND_CIDRS" | tr -d '[:space:]')" "$likely_scheme"
  fi
fi

export PATH="${PIPESHUB_BIN_DIR:-${PIPESHUB_HOME:-${HOME}/.pipeshub}/bin}:${PATH}"
if ! K8S_VERSION="$K8S_VERSION" "${AWS_DIR}/install-deps.sh" --check >/dev/null 2>&1; then
  step "Command-line tools"
  install_args=()
  $ASSUME_YES && install_args+=(--yes)
  K8S_VERSION="$K8S_VERSION" "${AWS_DIR}/install-deps.sh" ${install_args[@]+"${install_args[@]}"}
fi

export AWS_PAGER=""
[[ -n "$REGION" ]] || REGION="$(aws configure get region 2>/dev/null || true)"
[[ -n "$REGION" ]] || die "set --region or AWS_REGION"
export AWS_REGION="$REGION" AWS_DEFAULT_REGION="$REGION"

ACCOUNT_ID="$(aws sts get-caller-identity --query Account --output text)" \
  || die "AWS credentials are not configured (aws sts get-caller-identity failed)"

STATE_DIR="${PIPESHUB_STATE_DIR:-${HOME}/.pipeshub/eks/${ACCOUNT_ID}-${REGION}-${CLUSTER}}"
mkdir -p "$STATE_DIR"
CLUSTER_CONFIG="${STATE_DIR}/cluster.yaml"

confirm() {
  $ASSUME_YES && return 0
  local reply=""
  read -r -p "$1 [y/N] " reply || true
  [[ "$reply" =~ ^[Yy]$ ]] || die "aborted (pass --yes to skip this prompt)"
}

# Only "not found" means there is no cluster: a throttled or denied call must not let a destroy go on without it.
cluster_exists() {
  local err
  err="$(trap - ERR; aws eks describe-cluster --name "$CLUSTER" --query cluster.status --output text 2>&1 >/dev/null)" && return 0
  [[ "$err" == *ResourceNotFoundException* ]] && return 1
  die "cannot tell whether cluster ${CLUSTER} exists: ${err}"
}

find_hosted_zone() {
  local name="$1" id
  while [[ "$name" == *.* ]]; do
    id="$(aws route53 list-hosted-zones-by-name --dns-name "${name}." --max-items 1 \
      --query "HostedZones[?Name=='${name}.' && Config.PrivateZone==\`false\`].Id | [0]" --output text 2>/dev/null || true)"
    if [[ -n "$id" && "$id" != None ]]; then
      echo "${id#/hostedzone/}"
      return 0
    fi
    name="${name#*.}"
  done
  return 1
}

route53_upsert() { # zone, json change batch
  local change_id
  change_id="$(aws route53 change-resource-record-sets --hosted-zone-id "$1" \
    --change-batch "$2" --query ChangeInfo.Id --output text)"
  aws route53 wait resource-record-sets-changed --id "$change_id"
}

# Finishes add-ons after a partial create. CREATE_FAILED ones are deleted first.
# If eksctl already made the EBS CSI Pod Identity role, create that add-on through
# the AWS API so CloudFormation is not asked to create the same stack twice.
ensure_addons() { # cluster config
  local name status stack role
  for name in $(awk '/^addons:/ {m = 1; next} m && /^  - name:/ {print $3}' "$1"); do
    status="$(aws eks describe-addon --cluster-name "$CLUSTER" --addon-name "$name" \
      --query addon.status --output text 2>/dev/null || true)"
    if [[ "$status" == CREATE_FAILED || "$status" == DEGRADED ]]; then
      note "add-on ${name} is ${status}; deleting it so it can be created again"
      aws eks delete-addon --cluster-name "$CLUSTER" --addon-name "$name" >/dev/null
      aws eks wait addon-deleted --cluster-name "$CLUSTER" --addon-name "$name"
      status=""
    fi
    [[ -z "$status" || "$status" == None ]] || continue
    if [[ "$name" == aws-ebs-csi-driver ]]; then
      stack="eksctl-${CLUSTER}-addon-aws-ebs-csi-driver-podidentityrole-ebs-csi-controller-sa"
      role="$(aws cloudformation describe-stacks --stack-name "$stack" \
        --query 'Stacks[0].Outputs[0].OutputValue' --output text 2>/dev/null || true)"
      if [[ -n "$role" && "$role" != None ]]; then
        note "creating aws-ebs-csi-driver with the existing Pod Identity role"
        aws eks create-addon --cluster-name "$CLUSTER" --addon-name aws-ebs-csi-driver \
          --pod-identity-associations "serviceAccount=ebs-csi-controller-sa,roleArn=${role}" \
          --resolve-conflicts OVERWRITE >/dev/null
        aws eks wait addon-active --cluster-name "$CLUSTER" --addon-name aws-ebs-csi-driver
        continue
      fi
    fi
  done
  eksctl create addon --config-file "$1"
}

sha256_of() { { sha256sum "$1" 2>/dev/null || shasum -a 256 "$1"; } | cut -d' ' -f1; }

ensure_iam_policy() { # name, document file -> prints ARN
  local arn="arn:aws:iam::${ACCOUNT_ID}:policy/$1" old
  if aws iam get-policy --policy-arn "$arn" >/dev/null 2>&1; then
    # A policy keeps at most five versions; drop the oldest non-default one first.
    old="$(aws iam list-policy-versions --policy-arn "$arn" \
      --query 'sort_by(Versions[?IsDefaultVersion==`false`], &CreateDate)[0].VersionId' --output text)"
    if [[ "$(aws iam list-policy-versions --policy-arn "$arn" --query 'length(Versions)' --output text)" -ge 5 ]]; then
      aws iam delete-policy-version --policy-arn "$arn" --version-id "$old"
    fi
    aws iam create-policy-version --policy-arn "$arn" --policy-document "file://$2" --set-as-default >/dev/null
  else
    aws iam create-policy --policy-name "$1" --policy-document "file://$2" >/dev/null
  fi
  echo "$arn"
}

# On-demand EC2 limit for A, C, D, H, I, M, R, T and Z instances, counted in vCPUs.
STANDARD_VCPU_QUOTA=L-1216C47A

# Over the limit, EKS creates the node group but its instances never launch and
# eksctl waits until it times out, so check before creating anything.
check_vcpu_quota() { # cluster config
  local need=0 used quota type count vcpus want pending
  while read -r type count; do
    vcpus="$(aws ec2 describe-instance-types --instance-types "$type" \
      --query 'InstanceTypes[0].VCpuInfo.DefaultVCpus' --output text)"
    need=$(( need + vcpus * count ))
  done < <(awk '/instanceType:/ {t = $2} /desiredCapacity:/ {print t, $2}' "$1")
  quota="$(aws service-quotas get-service-quota --service-code ec2 --quota-code "$STANDARD_VCPU_QUOTA" \
    --query Quota.Value --output text)"
  quota="${quota%.*}"
  used="$(aws ec2 describe-instances --filters Name=instance-state-name,Values=pending,running \
    --query 'Reservations[].Instances[].[InstanceType,CpuOptions.CoreCount,CpuOptions.ThreadsPerCore]' --output text \
    | awk 'tolower(substr($1, 1, 1)) ~ /[acdhimrtz]/ {v += $2 * $3} END {print v + 0}')"
  note "vCPUs: this cluster needs ${need}, the account already runs ${used}, the limit is ${quota}"
  (( used + need <= quota )) && return 0

  note "That is over the EC2 limit, so some nodes would never start."
  pending="$(aws service-quotas list-requested-service-quota-change-history-by-quota \
    --service-code ec2 --quota-code "$STANDARD_VCPU_QUOTA" \
    --query "RequestedQuotas[?Status=='PENDING' || Status=='CASE_OPENED'] | [0].[Id,DesiredValue]" --output text)"
  if [[ -n "$pending" && "$pending" != None* ]]; then
    read -r pending want <<<"$pending"
    die "an increase to ${want%.*} vCPUs is already requested (id ${pending}). Re-run when this shows APPROVED: aws service-quotas get-requested-service-quota-change --request-id ${pending} --query RequestedQuota.Status"
  fi
  want=$(( (used + need + 31) / 32 * 32 ))
  confirm "Request an increase of the limit to ${want} vCPUs now?"
  pending="$(aws service-quotas request-service-quota-increase --service-code ec2 --quota-code "$STANDARD_VCPU_QUOTA" \
    --desired-value "$want" --query RequestedQuota.Id --output text)"
  die "requested ${want} vCPUs (id ${pending}). AWS usually answers within minutes to a few hours. Re-run when this shows APPROVED: aws service-quotas get-requested-service-quota-change --request-id ${pending} --query RequestedQuota.Status"
}

# pipeshub-<cluster>-<account>-<region>, lowercased, at most 63 characters.
# Create and purge must use this same string.
default_bucket_name() {
  echo "pipeshub-${CLUSTER}-${ACCOUNT_ID}-${REGION}" | tr '[:upper:]' '[:lower:]' | cut -c1-63
}

# --purge deletes only that default name. Every bucket this script creates
# starts with "pipeshub-", so a substring check would match the other clusters.
resolve_purge_bucket() {
  local expected
  expected="$(default_bucket_name)"
  if [[ -n "$BUCKET" && "$BUCKET" != "$expected" ]]; then
    die "refusing to delete s3://${BUCKET}: this cluster's bucket is s3://${expected}"
  fi
  BUCKET="$expected"
}

# Only resources this deploy created for this cluster. A volume must be detached
# and carry both the cluster tag and pipeshub-backup=true.
purge_cluster_data() {
  cluster_exists && die "cluster ${CLUSTER} still exists, so its disks may still be attached. Re-run --purge after it is gone."
  resolve_purge_bucket

  step "Database disks for ${CLUSTER}"
  local rows id state skipped=false
  rows="$(aws ec2 describe-volumes \
    --filters "Name=tag:kubernetes.io/cluster/${CLUSTER},Values=owned" "Name=tag:pipeshub-backup,Values=true" \
    --query 'Volumes[].[VolumeId,State]' --output text)"
  if [[ -z "$rows" || "$rows" == None ]]; then
    note "none"
  else
    while read -r id state; do
      [[ -n "$id" && "$id" != None ]] || continue
      if [[ "$state" != available ]]; then
        note "left ${id} attached (state ${state})"
        skipped=true
        continue
      fi
      aws ec2 delete-volume --volume-id "$id"
      note "deleted volume ${id}"
    done <<<"$rows"
  fi
  # Snapshots and the bucket are the copies of these disks. Do not delete them
  # while a disk is still attached; the next run removes them once the disk is free.
  $skipped && die "some database disks are still attached. Re-run the same command when they are available."

  step "Snapshots for ${CLUSTER}"
  local snaps snap
  snaps="$(aws ec2 describe-snapshots --owner-ids self \
    --filters "Name=tag:kubernetes.io/cluster/${CLUSTER},Values=owned" "Name=tag:pipeshub-backup,Values=true" \
    --query 'Snapshots[].SnapshotId' --output text)"
  if [[ -z "$snaps" || "$snaps" == None ]]; then
    note "none"
  else
    for snap in $snaps; do
      # AWS Backup owns its snapshots. Those are removed with the recovery points below.
      # trap - ERR: set -E would otherwise print a failure for this expected refusal.
      if ! err="$(trap - ERR; aws ec2 delete-snapshot --snapshot-id "$snap" 2>&1)"; then
        if grep -q "managed by the AWS Backup" <<<"$err"; then
          note "left ${snap} for the backup vault"
          continue
        fi
        printf '%s\n' "$err" >&2
        return 1
      fi
      note "deleted snapshot ${snap}"
    done
  fi

  step "Backups for ${CLUSTER}"
  local plan selections selection arns arn attempt
  plan="$(aws backup list-backup-plans --query "BackupPlansList[?BackupPlanName=='${CLUSTER}-daily'].BackupPlanId | [0]" --output text 2>/dev/null || true)"
  if [[ -n "$plan" && "$plan" != None ]]; then
    selections="$(aws backup list-backup-selections --backup-plan-id "$plan" --query 'BackupSelectionsList[].SelectionId' --output text)"
    for selection in $selections; do
      [[ "$selection" == None ]] && continue
      aws backup delete-backup-selection --backup-plan-id "$plan" --selection-id "$selection"
    done
    aws backup delete-backup-plan --backup-plan-id "$plan"
    note "deleted backup plan ${CLUSTER}-daily"
  else
    note "no backup plan"
  fi
  if aws backup describe-backup-vault --backup-vault-name "$CLUSTER" >/dev/null 2>&1; then
    for attempt in $(seq 1 10); do
      arns="$(aws backup list-recovery-points-by-backup-vault --backup-vault-name "$CLUSTER" \
        --query 'RecoveryPoints[].RecoveryPointArn' --output text)"
      [[ -z "$arns" || "$arns" == None ]] && break
      for arn in $arns; do
        aws backup delete-recovery-point --backup-vault-name "$CLUSTER" --recovery-point-arn "$arn" || true
      done
      sleep 5
    done
    aws backup delete-backup-vault --backup-vault-name "$CLUSTER"
    note "deleted backup vault ${CLUSTER}"
  else
    note "no backup vault"
  fi

  step "S3 bucket ${BUCKET}"
  if aws s3api head-bucket --bucket "$BUCKET" >/dev/null 2>&1; then
    empty_versioned_bucket "$BUCKET"
    aws s3api delete-bucket --bucket "$BUCKET"
    note "deleted s3://${BUCKET}"
  else
    note "no bucket"
  fi

  step "Saved secret-key"
  # Backups kept elsewhere may still need this key, so it keeps its recovery window.
  local deleted_on
  if deleted_on="$(trap - ERR; aws secretsmanager describe-secret --secret-id "${CLUSTER}/secret-key" \
      --query DeletedDate --output text 2>&1)"; then
    if [[ -n "$deleted_on" && "$deleted_on" != None ]]; then
      note "${CLUSTER}/secret-key is already scheduled for deletion. This purge does not extend the time left to restore it"
    else
      aws secretsmanager delete-secret --secret-id "${CLUSTER}/secret-key" --recovery-window-in-days 30 >/dev/null
      note "scheduled ${CLUSTER}/secret-key for deletion in 30 days"
    fi
    note "To keep it, for a backup you still have or to deploy ${CLUSTER} again:"
    note "  aws secretsmanager restore-secret --region ${REGION} --secret-id ${CLUSTER}/secret-key"
  elif [[ "$deleted_on" == *ResourceNotFoundException* ]]; then
    note "none"
  else
    note "could not look up ${CLUSTER}/secret-key, so it was left as it is: ${deleted_on}"
  fi

  note "KMS key alias/${CLUSTER}-eks was kept. The next deploy reuses it."
  list_key_copies
}

# Copies the printed commands made (-replaced-<time>, -<namespace>-<name>). Purge does not delete them: one may be the only key for a backup kept elsewhere.
list_key_copies() {
  local prefix="${CLUSTER}/secret-key-" names name
  if ! names="$(trap - ERR; aws secretsmanager list-secrets --filters "Key=name,Values=${prefix}" \
      --query 'SecretList[].Name' --output text 2>/dev/null)"; then
    note "Could not list secrets. Check Secrets Manager for ${prefix}* copies of the key."
    return 0
  fi
  [[ -n "$names" && "$names" != None ]] || return 0
  note "Kept these copies of the key. To delete them:"
  for name in $names; do
    note "  aws secretsmanager delete-secret --region ${REGION} --secret-id ${name}"
  done
}

# Versioned buckets keep old copies after a plain recursive delete.
# delete-objects accepts at most 1000 keys. The CLI otherwise follows every
# page and returns one JSON document with no NextToken, so walk one page with
# --no-paginate. An incomplete multipart upload also makes delete-bucket fail.
empty_versioned_bucket() {
  local bucket="$1" key_marker="" version_marker="" list_file delete_file upload_file
  local batch meta count truncated next_key next_version result row key id
  local -a list_args
  command -v python3 >/dev/null 2>&1 || die "python3 is required to empty the versioned bucket ${bucket}"
  list_file="$(mktemp)"
  delete_file="$(mktemp)"
  upload_file="$(mktemp)"
  trap 'rm -f "$list_file" "$delete_file" "$upload_file"; trap - RETURN' RETURN
  while :; do
    list_args=(aws --no-paginate s3api list-object-versions --bucket "$bucket" --max-keys 1000 --output json)
    if [[ -n "$key_marker" ]]; then
      list_args+=(--key-marker "$key_marker")
      [[ -n "$version_marker" ]] && list_args+=(--version-id-marker "$version_marker")
    fi
    batch="$("${list_args[@]}")"
    printf '%s' "$batch" >"$list_file"
    meta="$(python3 - "$list_file" "$delete_file" <<'PY'
import json, sys
src, dest = sys.argv[1], sys.argv[2]
with open(src, encoding="utf-8") as handle:
    data = json.load(handle)
objs = []
for item in (data.get("Versions") or []) + (data.get("DeleteMarkers") or []):
    obj = {"Key": item["Key"]}
    version = item.get("VersionId")
    if version:
        obj["VersionId"] = version
    objs.append(obj)
with open(dest, "w", encoding="utf-8") as handle:
    if objs:
        json.dump({"Objects": objs, "Quiet": True}, handle)
    else:
        handle.write("")
print(json.dumps({
    "nextKey": data.get("NextKeyMarker") or "",
    "nextVersion": data.get("NextVersionIdMarker") or "",
    "truncated": bool(data.get("IsTruncated")),
    "count": len(objs),
}))
PY
)"
    count="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["count"])' "$meta")"
    truncated="$(python3 -c 'import json,sys; print("1" if json.loads(sys.argv[1])["truncated"] else "0")' "$meta")"
    next_key="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["nextKey"])' "$meta")"
    next_version="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["nextVersion"])' "$meta")"
    if [[ "$count" -gt 1000 ]]; then
      die "s3://${bucket} returned ${count} versions in one page; delete-objects accepts 1000"
    fi
    if [[ "$count" -gt 0 ]]; then
      result="$(aws s3api delete-objects --bucket "$bucket" --delete "file://${delete_file}" --output json)"
      if ! python3 -c 'import json,sys
raw=(sys.stdin.read() or "").strip()
data=json.loads(raw) if raw else {}
errs=data.get("Errors") or []
if errs:
    first=errs[0]
    sys.stderr.write("%s %s (%s)\n" % (len(errs), first.get("Code") or "Error", first.get("Message") or ""))
    raise SystemExit(1)
' <<<"$result"; then
        die "failed to delete objects in s3://${bucket}"
      fi
    fi
    [[ "$truncated" == 1 ]] || break
    if [[ -z "$next_key" || ( "$next_key" == "$key_marker" && "$next_version" == "$version_marker" ) ]]; then
      die "listing s3://${bucket} was truncated but did not advance"
    fi
    key_marker="$next_key"
    version_marker="$next_version"
  done

  key_marker=""
  version_marker=""
  while :; do
    list_args=(aws --no-paginate s3api list-multipart-uploads --bucket "$bucket" --max-uploads 1000 --output json)
    if [[ -n "$key_marker" ]]; then
      list_args+=(--key-marker "$key_marker")
      [[ -n "$version_marker" ]] && list_args+=(--upload-id-marker "$version_marker")
    fi
    batch="$("${list_args[@]}")"
    printf '%s' "$batch" >"$list_file"
    meta="$(python3 - "$list_file" "$upload_file" <<'PY'
import json, sys
src, dest = sys.argv[1], sys.argv[2]
with open(src, encoding="utf-8") as handle:
    data = json.load(handle)
uploads = data.get("Uploads") or []
with open(dest, "w", encoding="utf-8") as handle:
    for item in uploads:
        handle.write(json.dumps({"Key": item["Key"], "UploadId": item["UploadId"]}) + "\n")
print(json.dumps({
    "nextKey": data.get("NextKeyMarker") or "",
    "nextUpload": data.get("NextUploadIdMarker") or "",
    "truncated": bool(data.get("IsTruncated")),
    "count": len(uploads),
}))
PY
)"
    count="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["count"])' "$meta")"
    truncated="$(python3 -c 'import json,sys; print("1" if json.loads(sys.argv[1])["truncated"] else "0")' "$meta")"
    next_key="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["nextKey"])' "$meta")"
    next_version="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["nextUpload"])' "$meta")"
    while IFS= read -r row; do
      [[ -n "$row" ]] || continue
      key="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["Key"])' "$row")"
      id="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["UploadId"])' "$row")"
      aws s3api abort-multipart-upload --bucket "$bucket" --key "$key" --upload-id "$id"
    done <"$upload_file"
    [[ "$truncated" == 1 ]] || break
    if [[ -z "$next_key" || ( "$next_key" == "$key_marker" && "$next_version" == "$version_marker" ) ]]; then
      die "listing uploads in s3://${bucket} was truncated but did not advance"
    fi
    key_marker="$next_key"
    version_marker="$next_version"
    [[ "$count" -gt 0 ]] || die "listing uploads in s3://${bucket} was truncated but returned none"
  done
}

# Chart fullname is the release name when it contains "pipeshub-ai", otherwise <release>-pipeshub-ai.
# The service account and the ingress carry it.
app_name() {
  if [[ "$RELEASE" == *pipeshub-ai* ]]; then echo "$RELEASE"; else echo "${RELEASE}-pipeshub-ai"; fi
}

# --- the saved secret-key -----------------------------------------------------
# <cluster>/secret-key is the only copy of the encryption key outside the cluster.
# The values are compared in this shell and reach other programs on stdin or in
# the environment, never as arguments, and they are never printed.
SAVED_KEY="" LIVE_KEY=""

SAVED_ERROR=""
read_saved_key() { # SAVED_KEY stays empty when there is no saved copy; returns 1 and sets SAVED_ERROR if unknown
  local id="${CLUSTER}/secret-key" err
  SAVED_KEY="" SAVED_ERROR=""
  if ! err="$(trap - ERR; aws secretsmanager describe-secret --secret-id "$id" 2>&1 >/dev/null)"; then
    [[ "$err" == *ResourceNotFoundException* ]] && return 0
    SAVED_ERROR="cannot tell whether ${id} exists in Secrets Manager (needs secretsmanager:DescribeSecret): ${err}"
    return 1
  fi
  if ! SAVED_KEY="$(trap - ERR; aws secretsmanager get-secret-value --secret-id "$id" \
      --query SecretString --output text 2>"${STATE_DIR}/secret-error")"; then
    err="$(cat "${STATE_DIR}/secret-error")"
    if [[ "$err" == *"marked for deletion"* ]]; then
      SAVED_ERROR="${id} is scheduled for deletion, as --purge leaves it. Restore it, then re-run (a new install can use the same key): aws secretsmanager restore-secret --region ${REGION} --secret-id ${id}"
    else
      SAVED_ERROR="cannot read ${id}. The script needs secretsmanager:GetSecretValue on it: ${err}"
    fi
    return 1
  fi
  if [[ -z "$SAVED_KEY" || "$SAVED_KEY" == None ]]; then
    SAVED_KEY="" SAVED_ERROR="${id} in Secrets Manager holds no text value"
    return 1
  fi
}

# Reads through a kubeconfig of our own, so that declining at a prompt leaves the user's current context as it was.
PRIVATE_KUBECONFIG_DIR="" USER_KUBECONFIG="" USER_KUBECONFIG_SET=false

use_private_kubeconfig() {
  USER_KUBECONFIG_SET=false
  [[ -z "${KUBECONFIG+set}" ]] || { USER_KUBECONFIG_SET=true; USER_KUBECONFIG="$KUBECONFIG"; }
  PRIVATE_KUBECONFIG_DIR="$(mktemp -d "${STATE_DIR}/kubeconfig.XXXXXX")"
  (umask 077; aws eks update-kubeconfig --name "$CLUSTER" --region "$REGION" \
    --kubeconfig "${PRIVATE_KUBECONFIG_DIR}/config" >/dev/null)
  export KUBECONFIG="${PRIVATE_KUBECONFIG_DIR}/config"
}

drop_private_kubeconfig() {
  [[ -n "$PRIVATE_KUBECONFIG_DIR" ]] || return 0
  rm -rf "$PRIVATE_KUBECONFIG_DIR"
  PRIVATE_KUBECONFIG_DIR=""
  if $USER_KUBECONFIG_SET; then export KUBECONFIG="$USER_KUBECONFIG"; else unset KUBECONFIG; fi
}
trap 'drop_private_kubeconfig; drop_values_copies' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# The rest of the run stays on this cluster, whatever the user's current context becomes meanwhile.
pin_cluster() { use_private_kubeconfig; }

read_live_key() { # LIVE_KEY stays empty when the cluster has no Secret
  local found
  LIVE_KEY=""
  found="$(kubectl get secret -n "$NAMESPACE" "$SECRET_NAME" --ignore-not-found -o name)"
  [[ -n "$found" ]] || return 0
  LIVE_KEY="$(kubectl get secret -n "$NAMESPACE" "$SECRET_NAME" -o jsonpath='{.data.secret-key}' | base64 -d)"
  [[ -n "$LIVE_KEY" ]] || die "Secret ${NAMESPACE}/${SECRET_NAME} has no secret-key"
}

# For printed commands: they must reach this cluster even if the reader has since switched context.
kubectl_here() { echo "kubectl --context $(kubectl config current-context)"; }
kubeconfig_hint() { echo "Point kubectl at the cluster first: aws eks update-kubeconfig --name ${CLUSTER} --region ${REGION}"; }

stop_on_key_mismatch() {
  local id="${CLUSTER}/secret-key" k
  k="$(kubectl_here)"
  printf '%s\n' \
    "The secret-key in Secret ${NAMESPACE}/${SECRET_NAME} differs from the copy saved in Secrets Manager as ${id}." \
    "Neither was changed. Stored credentials can only be read with the key that encrypted them." \
    "$(kubeconfig_hint)" \
    "" \
    "If the running key is right (for example you rotated it), save it. Secrets Manager keeps the old value as the previous version:" \
    "  ${k} get secret -n ${NAMESPACE} ${SECRET_NAME} -o jsonpath='{.data.secret-key}' | base64 -d \\" \
    "    | aws secretsmanager put-secret-value --region ${REGION} --secret-id ${id} --secret-string file:///dev/stdin" \
    "" \
    "If the saved key is right (stored credentials stopped working after a reinstall), put it back. This first saves" \
    "the running key as ${id}-replaced-<time>. Anything stored since the reinstall can then no longer be read:" \
    "  saved=\"\$(aws secretsmanager get-secret-value --region ${REGION} --secret-id ${id} --query SecretString --output text)\" \\" \
    "    && [ -n \"\$saved\" ] && [ \"\$saved\" != None ] \\" \
    "    && ${k} get secret -n ${NAMESPACE} ${SECRET_NAME} -o jsonpath='{.data.secret-key}' | base64 -d \\" \
    "    | aws secretsmanager create-secret --region ${REGION} --name ${id}-replaced-\$(date +%Y%m%d%H%M%S) --secret-string file:///dev/stdin >/dev/null \\" \
    "    && printf '{\"data\":{\"secret-key\":\"%s\"}}' \"\$(printf '%s' \"\$saved\" | base64 | tr -d '\\n')\" \\" \
    "    | ${k} patch secret -n ${NAMESPACE} ${SECRET_NAME} --type merge --patch-file /dev/stdin \\" \
    "    && ${k} rollout restart deployment -n ${NAMESPACE} -l app.kubernetes.io/instance=${RELEASE}" \
    "  unset saved" \
    "" \
    "Then re-run this command." >&2
  [[ "$ACTION" != destroy ]] || note "To delete the cluster and lose the running key, add --discard-unsaved-key." >&2
  die "secret-key mismatch"
}

stop_on_unsaved_key() {
  local id="${CLUSTER}/secret-key"
  printf '%s\n' \
    "The secret-key of this cluster is not saved: there is no ${id} in Secrets Manager. Destroying the cluster would" \
    "delete the only copy, and the disks and backups it encrypts could never be read. Save it, then re-run." \
    "$(kubeconfig_hint)" \
    "  $(kubectl_here) get secret -n ${NAMESPACE} ${SECRET_NAME} -o jsonpath='{.data.secret-key}' | base64 -d \\" \
    "    | aws secretsmanager create-secret --region ${REGION} --name ${id} --secret-string file:///dev/stdin" \
    "" \
    "To delete the cluster and lose the key, add --discard-unsaved-key." >&2
  die "secret-key not saved"
}

# A release installed with the chart's own Secret owns it. The values used here no longer render that Secret, so the
# upgrade would delete it, with the secret-key and the database passwords, unless it is annotated to be kept.
stop_if_upgrade_would_delete_secret() {
  local notes
  notes="$(kubectl get secret -n "$NAMESPACE" "$SECRET_NAME" \
    -o go-template='{{if .metadata.annotations}}{{or (index .metadata.annotations "meta.helm.sh/release-name") "-"}} {{or (index .metadata.annotations "helm.sh/resource-policy") "-"}}{{end}}')"
  [[ "${notes%% *}" == "$RELEASE" && "${notes##* }" != keep ]] || return 0
  printf '%s\n' \
    "Release ${RELEASE} created Secret ${NAMESPACE}/${SECRET_NAME} itself. This upgrade would delete it, and with it the" \
    "secret-key and the database passwords. Nothing was changed. Tell Helm to keep it, then re-run this command:" \
    "$(kubeconfig_hint)" \
    "  $(kubectl_here) annotate secret -n ${NAMESPACE} ${SECRET_NAME} helm.sh/resource-policy=keep" >&2
  die "the upgrade would delete Secret ${SECRET_NAME}"
}

# Runs in the plan, before anything is changed, and again just before the install, which makes a new random key
# when the cluster has no Secret.
KEY_REUSE_AGREED=false
check_secret_key() {
  local id="${CLUSTER}/secret-key" err cluster_up=false pinned=false
  [[ -z "$PRIVATE_KUBECONFIG_DIR" ]] || pinned=true
  unset PIPESHUB_SECRET_KEY # only the reuse below may hand install.sh a key
  read_saved_key || die "$SAVED_ERROR"
  if cluster_exists; then
    cluster_up=true
    $pinned || use_private_kubeconfig
    read_live_key
  fi
  if [[ -n "$LIVE_KEY" ]]; then
    if [[ -z "$SAVED_KEY" ]]; then
      note "no saved copy yet; ${id} is written after the install"
    elif [[ "$SAVED_KEY" == "$LIVE_KEY" ]]; then
      note "the saved copy ${id} matches the running secret-key"
    else
      stop_on_key_mismatch
    fi
    stop_if_upgrade_would_delete_secret
  elif $cluster_up && err="$(trap - ERR; helm status "$RELEASE" -n "$NAMESPACE" 2>&1 >/dev/null)"; then
    die "release ${RELEASE} exists but Secret ${NAMESPACE}/${SECRET_NAME} does not. Restore the whole Secret: secret-key (saved as ${id}, if you have it) and the database passwords. A new Secret would hold passwords the databases refuse"
  elif $cluster_up && [[ "$err" != *"release: not found"* ]]; then
    die "cannot tell whether release ${RELEASE} exists: ${err}"
  fi
  $pinned || drop_private_kubeconfig
  if [[ -n "$LIVE_KEY" ]]; then
    :
  elif [[ -n "$SAVED_KEY" ]]; then
    if ! $KEY_REUSE_AGREED; then
      note "Secrets Manager already holds ${id} and the cluster has no Secret ${SECRET_NAME}."
      note "A new random key could not read anything encrypted with the saved one. To start over with a new key instead,"
      note "stop here and delete it. This cannot be undone, and backups made with it become unreadable:"
      note "  aws secretsmanager delete-secret --region ${REGION} --secret-id ${id} --force-delete-without-recovery"
      confirm "Reuse the saved secret-key?"
      KEY_REUSE_AGREED=true
    fi
    export PIPESHUB_SECRET_KEY="$SAVED_KEY"
  fi
  SAVED_KEY="" LIVE_KEY=""
}

# Runs in the plan: a new cluster takes an hour, so a missing --inbound-cidrs must not be found by install.sh at its end.
check_ingress_access() {
  local topology="${PIPESHUB_TOPOLOGY:-dedicated}"
  if $EXISTING_CLUSTER; then topology=single-az; fi
  copy_extra_values
  if cluster_exists; then
    use_private_kubeconfig
    resolve_inbound_cidrs "$topology" live
    drop_private_kubeconfig
  else
    resolve_inbound_cidrs "$topology" new
  fi
  note "access       ${INGRESS_ACCESS}"
}

# One line per Secret holding a secret-key: namespace, name, rotation entry, owning release.
# The template prints no values.
KEY_SECRETS_TEMPLATE='{{range .items}}{{if .data}}{{if index .data "secret-key"}}{{.metadata.namespace}} {{.metadata.name}} {{if index .data "secret-key-previous"}}previous{{else if index .data "secret-key-next"}}next{{else}}-{{end}} {{if .metadata.annotations}}{{or (index .metadata.annotations "meta.helm.sh/release-name") "-"}}{{else}}-{{end}}{{"\n"}}{{end}}{{end}}{{end}}'
NOTHING_DELETED="Nothing was deleted. Fix this and re-run, or add --discard-unsaved-key to delete without the check"

stop_on_several_keys() { # "namespace name" of each Secret whose key would be lost
  local id="${CLUSTER}/secret-key" k ns name
  k="$(kubectl_here)"
  printf '%s\n' \
    "This cluster holds different secret-keys, and ${id} cannot hold them all. Destroying would lose these." \
    "Save each one under its own name. $(kubeconfig_hint)" >&2
  for ns in "$@"; do
    name="${ns#* }" ns="${ns%% *}"
    printf '%s\n' "  # Secret ${ns}/${name}" \
      "  ${k} get secret -n ${ns} ${name} -o jsonpath='{.data.secret-key}' | base64 -d \\" \
      "    | aws secretsmanager create-secret --region ${REGION} --name ${id}-${ns}-${name} --secret-string file:///dev/stdin" >&2
  done
  printf '%s\n' "Then re-run with --discard-unsaved-key." >&2
  die "secret-keys not saved"
}

# Deleting a cluster, or a Secret that helm uninstall owns, can delete the only live copy of a key. Stops unless every
# such key is shown to be the saved one. Sets KEY_STATUS, the one thing the listing and the summary may say about it.
KEY_STATUS="" UNINSTALL_DELETES=""
check_destroy_key() {
  local id="${CLUSTER}/secret-key" rows releases err ns name rotating owner key saved_ok=true
  local first="" several=false held="" kept_unsaved="" all="" lost_ns="" lost_name=""
  local -a lost=() scope=(--all-namespaces)
  if ! cluster_exists; then
    KEY_STATUS="secret-key ${id}: not checked, the cluster is already gone"
    return 0
  fi
  if $DISCARD_KEY; then
    KEY_STATUS="WARNING secret-key NOT checked (--discard-unsaved-key): a key that only the cluster holds is lost for good"
    return 0
  fi
  $EXISTING_CLUSTER && scope=(-n "$NAMESPACE")
  $EXISTING_CLUSTER || note "checking that every secret-key in the cluster is saved (--discard-unsaved-key skips this, for a cluster that cannot be reached)"
  use_private_kubeconfig
  read_saved_key || saved_ok=false
  rows="$(kubectl get secret "${scope[@]}" -o go-template="$KEY_SECRETS_TEMPLATE")" \
    || die "cannot list the Secrets, so it cannot be shown that every secret-key is saved. ${NOTHING_DELETED}"
  UNINSTALL_DELETES=""
  while read -r ns name rotating owner; do
    [[ -n "$ns" ]] || continue
    key="$(kubectl get secret -n "$ns" "$name" -o jsonpath='{.data.secret-key}' | base64 -d)" \
      || die "cannot read Secret ${ns}/${name}. ${NOTHING_DELETED}"
    held="${held} ${ns}/"
    all="${all:+${all}, }${ns}/${name}"
    # A keep annotation changes nothing here: helm uninstall reads the policy from the stored manifest, not from the
    # live Secret.
    if $EXISTING_CLUSTER && [[ "$owner" != "$RELEASE" ]]; then
      [[ -n "$SAVED_KEY" && "$key" == "$SAVED_KEY" ]] || kept_unsaved="${ns}/${name}"
      continue
    fi
    [[ "$rotating" == - ]] \
      || die "Secret ${ns}/${name} is in a key rotation: it holds secret-key-${rotating}, which is not saved and may be needed to read some values. Finish the rotation first, or save that key by hand and add --discard-unsaved-key. ${NOTHING_DELETED}"
    ! $EXISTING_CLUSTER || UNINSTALL_DELETES="${UNINSTALL_DELETES:+${UNINSTALL_DELETES}, }${ns}/${name}"
    $saved_ok || die "${SAVED_ERROR}. Secret ${ns}/${name} would be deleted. ${NOTHING_DELETED}"
    [[ -n "$first" ]] || first="$key"
    [[ "$key" == "$first" ]] || several=true
    if [[ -z "$SAVED_KEY" || "$key" != "$SAVED_KEY" ]]; then
      lost+=("${ns} ${name}")
      lost_ns="$ns" lost_name="$name"
    fi
  done <<<"$rows"

  # Every install must have shown its key above.
  if ! $EXISTING_CLUSTER; then
    releases="$(helm list --all-namespaces --max 0)" || die "cannot list the Helm releases. ${NOTHING_DELETED}"
    [[ "$releases" == NAME*CHART* ]] || die "helm list printed something unexpected, so the releases are unknown. ${NOTHING_DELETED}"
    releases="$(awk -F '\t' 'NR > 1 && $6 ~ /^pipeshub-ai-[0-9]/ {gsub(/ /, "", $2); print $2}' <<<"$releases")"
    if err="$(trap - ERR; helm status "$RELEASE" -n "$NAMESPACE" 2>&1 >/dev/null)"; then
      releases="${releases} ${NAMESPACE}"
    elif [[ "$err" != *"release: not found"* ]]; then
      die "cannot tell whether release ${RELEASE} exists: ${err}. ${NOTHING_DELETED}"
    fi
    for ns in $releases; do
      [[ "$held " == *" ${ns}/"* ]] \
        || die "there is a release in namespace ${ns} but no Secret with a secret-key there. ${NOTHING_DELETED}"
    done
  fi

  if [[ ${#lost[@]} -gt 0 ]]; then
    $several && stop_on_several_keys "${lost[@]}"
    # Every key is the same one: the single-Secret instructions fit any Secret that holds it.
    local NAMESPACE="$lost_ns" SECRET_NAME="$lost_name"
    [[ -z "$SAVED_KEY" ]] || stop_on_key_mismatch
    stop_on_unsaved_key
  fi

  if ! $saved_ok; then
    KEY_STATUS="WARNING secret-key: ${SAVED_ERROR}. Keep the cluster's Secret"
  elif [[ -n "$kept_unsaved" ]]; then
    KEY_STATUS="WARNING secret-key is only in Secret ${kept_unsaved}: ${id} in Secrets Manager is missing or different. Keep that Secret"
  elif [[ -n "$all" ]]; then
    KEY_STATUS="secret-key ${id} in Secrets Manager (checked: it matches the cluster's, in Secret ${all})"
  elif [[ -n "$SAVED_KEY" ]]; then
    KEY_STATUS="secret-key ${id} in Secrets Manager (not compared: no Secret here holds a secret-key)"
  else
    KEY_STATUS="no secret-key: no Secret here holds one, and none is saved as ${id}"
  fi
  drop_private_kubeconfig
  SAVED_KEY="" LIVE_KEY=""
}

save_secret_key() {
  local id="${CLUSTER}/secret-key"
  read_saved_key || die "$SAVED_ERROR"
  read_live_key
  [[ -n "$LIVE_KEY" ]] || die "Secret ${NAMESPACE}/${SECRET_NAME} is missing after the install"
  if [[ -z "$SAVED_KEY" ]]; then
    printf '%s' "$LIVE_KEY" \
      | aws secretsmanager create-secret --name "$id" \
          --description "PipesHub ${CLUSTER} key-value store encryption key" \
          --secret-string file:///dev/stdin >/dev/null
    note "saved as ${id}"
  elif [[ "$SAVED_KEY" == "$LIVE_KEY" ]]; then
    note "${id} matches the running secret-key"
  else
    stop_on_key_mismatch
  fi
  SAVED_KEY="" LIVE_KEY=""
}

# --- DNS -----------------------------------------------------------------------
# A record is this install's when it is an alias to its load balancer: the one the
# ingress reports now, or one this script pointed the record at (kept in STATE_DIR).
DNS_ROWS=""

norm_dns_name() { # alias target as Route 53 reports it -> lowercase, no trailing dot, no dualstack prefix
  local n
  n="$(tr '[:upper:]' '[:lower:]' <<<"$1")"
  n="${n%.}"
  echo "${n#dualstack.}"
}

record_name() { echo "$(tr '[:upper:]' '[:lower:]' <<<"$DOMAIN")."; }

read_dns_record() { # A and CNAME records at the domain, one per line, into DNS_ROWS
  DNS_ROWS="$(aws route53 list-resource-record-sets --hosted-zone-id "$HOSTED_ZONE_ID" \
    --query "ResourceRecordSets[?Name=='$(record_name)' && (Type=='A' || Type=='CNAME')].[Type, SetIdentifier, AliasTarget.DNSName, ResourceRecords[0].Value]" \
    --output text)"
}

dns_record_target() { # what DNS_ROWS points at, for messages
  awk -F '\t' '{printf "%s%s %s", (NR > 1 ? ", " : ""), $1, ($3 != "None" ? $3 : $4)}' <<<"$DNS_ROWS"
}

remember_dns_target() { # load balancer hostname
  local line
  line="${HOSTED_ZONE_ID} $(record_name) $(norm_dns_name "$1")"
  grep -qxF "$line" "${STATE_DIR}/dns-targets" 2>/dev/null || echo "$line" >>"${STATE_DIR}/dns-targets"
}

dns_record_state() { # current load balancer hostname, may be empty -> absent | ours | foreign
  local type set_id alias target
  [[ -n "$DNS_ROWS" && "$DNS_ROWS" != None ]] || { echo absent; return; }
  [[ "$DNS_ROWS" != *$'\n'* ]] || { echo foreign; return; }
  IFS=$'\t' read -r type set_id alias _ <<<"$DNS_ROWS"
  [[ "$type" == A && "$set_id" == None && "$alias" != None ]] || { echo foreign; return; }
  target="$(norm_dns_name "$alias")"
  if [[ -n "$1" && "$target" == "$(norm_dns_name "$1")" ]] \
    || grep -qxF "${HOSTED_ZONE_ID} $(record_name) ${target}" "${STATE_DIR}/dns-targets" 2>/dev/null; then
    echo ours
  else
    echo foreign
  fi
}

ingress_hostname() {
  kubectl get ingress -n "$NAMESPACE" "$(app_name)" -o jsonpath='{.status.loadBalancer.ingress[0].hostname}' 2>/dev/null || true
}

# --- the S3 bucket ------------------------------------------------------------
# create: absent. ours: the default name, unless an existing bucket was passed with --bucket and this install has no
# record of creating it. brought: any other existing bucket, which is read and, without --configure-bucket, never
# written.
BUCKET_STATE=""
BUCKET_CHANGES=()

classify_bucket() {
  local err
  if err="$(trap - ERR; aws s3api head-bucket --bucket "$BUCKET" 2>&1 >/dev/null)"; then
    BUCKET_STATE=brought
    if [[ "$BUCKET" == "$(default_bucket_name)" ]] \
      && { ! $BUCKET_GIVEN || grep -qxF "$BUCKET" "${STATE_DIR}/created-bucket" 2>/dev/null; }; then
      BUCKET_STATE=ours
    fi
  elif [[ "$err" == *"(404)"* ]]; then
    BUCKET_STATE=create
  else
    die "cannot use s3://${BUCKET}: ${err}"
  fi
}

bucket_setting() { # error code meaning "not set", s3api command and arguments
  local absent="$1" out
  shift
  if out="$(trap - ERR; aws s3api "$@" --bucket "$BUCKET" 2>"${STATE_DIR}/s3-error")"; then
    printf '%s' "$out"
  elif ! grep -q "$absent" "${STATE_DIR}/s3-error"; then
    die "cannot read the settings of s3://${BUCKET}: $(cat "${STATE_DIR}/s3-error")"
  fi
}

read_brought_bucket() {
  local pab versioning algorithm
  pab="$(bucket_setting NoSuchPublicAccessBlockConfiguration get-public-access-block \
    --query 'PublicAccessBlockConfiguration.[BlockPublicAcls,IgnorePublicAcls,BlockPublicPolicy,RestrictPublicBuckets]' --output text)"
  algorithm="$(bucket_setting ServerSideEncryptionConfigurationNotFoundError get-bucket-encryption \
    --query 'ServerSideEncryptionConfiguration.Rules[0].ApplyServerSideEncryptionByDefault.SSEAlgorithm' --output text)"
  # Versioning has no "not set" error, so every error here stops the run.
  versioning="$(bucket_setting NeverAbsent get-bucket-versioning --query Status --output text)"
  BUCKET_CHANGES=()
  [[ "$pab" == $'True\tTrue\tTrue\tTrue' ]] || BUCKET_CHANGES+=(public-access)
  [[ "$algorithm" == aws:kms || "$algorithm" == aws:kms:dsse ]] || BUCKET_CHANGES+=(encryption)
  [[ "$versioning" == Enabled ]] || BUCKET_CHANGES+=(versioning)
}

describe_bucket_change() {
  case "$1" in
    public-access) echo "block all public access" ;;
    encryption) echo "set default encryption to SSE-KMS with the AWS managed key" ;;
    versioning) echo "turn on versioning" ;;
  esac
}

note_bucket_plan() {
  local change verb="would"
  $CONFIGURE_BUCKET && verb="will"
  if [[ ${#BUCKET_CHANGES[@]} -eq 0 ]]; then
    note "s3://${BUCKET} already has the recommended settings; it is not changed"
    return 0
  fi
  for change in "${BUCKET_CHANGES[@]}"; do
    note "s3://${BUCKET}: ${verb} $(describe_bucket_change "$change")"
  done
  $CONFIGURE_BUCKET || note "s3://${BUCKET} is yours, so it is not changed. Pass --configure-bucket to apply this."
}

apply_bucket_setting() {
  case "$1" in
    public-access)
      aws s3api put-public-access-block --bucket "$BUCKET" \
        --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true ;;
    encryption)
      aws s3api put-bucket-encryption --bucket "$BUCKET" \
        --server-side-encryption-configuration '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"aws:kms"},"BucketKeyEnabled":true}]}' ;;
    versioning)
      aws s3api put-bucket-versioning --bucket "$BUCKET" --versioning-configuration Status=Enabled ;;
  esac
}

# What a purge leaves of the secret-key. A deletion that is already scheduled keeps its own date, which is not
# printed: AWS documents DeletedDate both as that date and as the day of the request.
purge_key_outlook() {
  local id="${CLUSTER}/secret-key" deleted_on
  local lost="Once it is gone, unless a copy below holds it, nothing encrypted with it can be read again"
  if deleted_on="$(trap - ERR; aws secretsmanager describe-secret --secret-id "$id" \
      --query DeletedDate --output text 2>&1)"; then
    if [[ -z "$deleted_on" || "$deleted_on" == None ]]; then
      echo "the cluster's, and the saved copy ${id}, which Secrets Manager can restore for 30 days. The copy was not compared with the cluster's. ${lost}"
    else
      echo "the cluster's. The saved copy ${id} is already scheduled for deletion, and this purge does not extend that. It was not compared with the cluster's. To keep it, restore it now: aws secretsmanager restore-secret --region ${REGION} --secret-id ${id}. ${lost}"
    fi
  elif [[ "$deleted_on" == *ResourceNotFoundException* ]]; then
    echo "the cluster's. NO copy is saved in Secrets Manager. ${lost}. To save it first, answer no and run --destroy without --purge, which says how"
  else
    echo "the cluster's, and the saved copy ${id} if there is one: it could not be looked up. Secrets Manager can restore it for 30 days, if its deletion was not scheduled before. ${lost}"
  fi
}

list_destroy_targets() {
  local bucket
  bucket="${BUCKET:-$(default_bucket_name)}"
  note "Will delete:"
  if $EXISTING_CLUSTER; then
    note "  - Helm release ${RELEASE} in namespace ${NAMESPACE}, and its load balancer"
    if [[ -n "${UNINSTALL_DELETES:-}" ]]; then
      note "  - Secret ${UNINSTALL_DELETES}, if the release still owns it (its secret-key is saved)"
    fi
  else
    note "  - Helm release ${RELEASE}, its load balancer, and the volume claims in ${NAMESPACE}"
    note "  - EKS cluster ${CLUSTER} with its nodes and network"
  fi
  if $PURGE; then
    note "  - database volumes and snapshots of ${CLUSTER}, backup plan ${CLUSTER}-daily and vault ${CLUSTER}"
    note "  - s3://${bucket} with every file and version in it"
    note "  - secret-key: $(purge_key_outlook)"
  fi
  if [[ -z "$DOMAIN" ]]; then
    note "  - no DNS record (pass --domain to remove the one that points at this load balancer)"
  else
    note "  - DNS record ${DOMAIN}, only if it points at this install's load balancer"
  fi
  note "Will leave:"
  if $PURGE; then
    note "  - any ${CLUSTER}/secret-key-<...> copies saved while repairing or separating keys"
  fi
  if $EXISTING_CLUSTER; then
    note "  - the cluster, namespace ${NAMESPACE} and its database volume claims"
    if [[ -z "${UNINSTALL_DELETES:-}" ]]; then
      note "  - Secret ${SECRET_NAME}$($DISCARD_KEY && echo ', unless the release created it itself')"
    fi
  fi
  if ! $PURGE; then
    note "  - database volumes (EBS), still billed"
    note "  - S3 bucket s3://${bucket}"
    note "  - backup plan ${CLUSTER}-daily and vault ${CLUSTER}, if backups were on"
    note "  - ${KEY_STATUS}"
  fi
  $EXISTING_CLUSTER || note "  - KMS key alias/${CLUSTER}-eks"
  note "  - IAM roles and policies, the ACM certificate and its validation record"
}

destroy() {
  if $EXISTING_CLUSTER; then
    step "Remove ${RELEASE} from ${CLUSTER} in ${REGION} (account ${ACCOUNT_ID})"
  else
    step "Destroy ${CLUSTER} in ${REGION} (account ${ACCOUNT_ID})"
  fi
  if $PURGE; then
    resolve_purge_bucket
  else
    check_destroy_key
  fi
  list_destroy_targets
  if ! $PURGE && ! $EXISTING_CLUSTER; then
    note "Add --purge to delete the database disks and the bucket as well."
  fi
  confirm "Continue?"

  local alb_host=""
  if [[ -n "$DOMAIN" ]]; then
    [[ -n "$HOSTED_ZONE_ID" ]] || HOSTED_ZONE_ID="$(find_hosted_zone "$DOMAIN" || true)"
  fi

  if cluster_exists; then
    aws eks update-kubeconfig --name "$CLUSTER" --region "$REGION" >/dev/null
    pin_cluster
    if ! $EXISTING_CLUSTER; then
      local groups
      groups=" $(aws eks list-nodegroups --cluster-name "$CLUSTER" --query nodegroups --output text | tr '\t' ' ') "
      if [[ "$groups" != *" data "* || "$groups" != *" app "* ]]; then
        die "${CLUSTER} has no data and app node groups, so this script did not create it. Pass --existing-cluster to remove only ${RELEASE}."
      fi
    fi
    # Read before the uninstall removes the ingress, and kept for a re-run.
    if [[ -n "$HOSTED_ZONE_ID" ]]; then
      alb_host="$(ingress_hostname)"
      [[ -z "$alb_host" ]] || remember_dns_target "$alb_host"
    fi
    if helm status "$RELEASE" -n "$NAMESPACE" >/dev/null 2>&1; then
      step "Uninstall ${RELEASE}"
      helm uninstall "$RELEASE" -n "$NAMESPACE" --wait --timeout 15m
    fi
    # The ALB is deleted by its controller; wait so it does not block VPC deletion.
    for _ in $(seq 1 30); do
      kubectl get ingress -n "$NAMESPACE" --no-headers 2>/dev/null | grep . >/dev/null || break
      sleep 10
    done
  fi

  if $EXISTING_CLUSTER; then
    # The customer's storage class may use reclaimPolicy Delete, so deleting a
    # claim could delete its disk.
    note "volume claims left in ${NAMESPACE}: kubectl get pvc -n ${NAMESPACE}"
  elif cluster_exists; then
    kubectl delete pvc -n "$NAMESPACE" --all --wait=false >/dev/null 2>&1 || true

    drop_private_kubeconfig # so that eksctl removes the cluster from the user's own kubeconfig
    step "Delete cluster ${CLUSTER} (about 15 minutes)"
    if [[ -f "$CLUSTER_CONFIG" ]]; then
      eksctl delete cluster -f "$CLUSTER_CONFIG" --disable-nodegroup-eviction --wait
    else
      eksctl delete cluster --name "$CLUSTER" --region "$REGION" --disable-nodegroup-eviction --wait
    fi
  else
    note "cluster ${CLUSTER} not found"
  fi

  if [[ -n "$DOMAIN" && -n "$HOSTED_ZONE_ID" ]]; then
    read_dns_record
    case "$(dns_record_state "$alb_host")" in
      ours)
        local record
        record="$(aws route53 list-resource-record-sets --hosted-zone-id "$HOSTED_ZONE_ID" \
          --query "ResourceRecordSets[?Name=='$(record_name)' && Type=='A'] | [0]" --output json)"
        step "Delete DNS record ${DOMAIN}"
        route53_upsert "$HOSTED_ZONE_ID" "{\"Changes\":[{\"Action\":\"DELETE\",\"ResourceRecordSet\":${record}}]}" ;;
      foreign)
        note "kept DNS record ${DOMAIN} ($(dns_record_target)): it does not point at this install's load balancer, or this machine has no record that it did."
        note "  It is left over if that is a load balancer which no longer exists. To check, in the account and region it was in:"
        note "    aws elbv2 describe-load-balancers --region ${REGION} --query 'LoadBalancers[].DNSName' --output text"
        note "  Then delete it in the Route 53 console: zone ${HOSTED_ZONE_ID}, record ${DOMAIN}." ;;
    esac
  elif [[ -n "$DOMAIN" ]]; then
    note "no Route 53 zone found for ${DOMAIN}; remove its DNS record at your DNS provider"
  fi

  if $PURGE; then
    purge_cluster_data
    return 0
  fi

  if $EXISTING_CLUSTER; then
    note "Also kept: S3 bucket ${BUCKET:-$(default_bucket_name)}"
    note "$KEY_STATUS"
    return 0
  fi

  step "Left in the account"
  aws ec2 describe-volumes --filters Name=tag:pipeshub-backup,Values=true \
    --query 'Volumes[].[VolumeId,State,Size,Tags[?Key==`kubernetes.io/created-for/pvc/name`]|[0].Value]' --output table || true
  note "Delete this cluster's disks and bucket with the same command plus --purge."
  note "Also kept: S3 bucket, backup vault ${CLUSTER}, KMS key alias/${CLUSTER}-eks"
  note "$KEY_STATUS"
}

if [[ "$ACTION" == destroy ]]; then
  destroy
  exit 0
fi

FRONTEND_PUBLIC_URL="https://${DOMAIN}"
BUCKET_GIVEN=true
[[ -n "$BUCKET" ]] || BUCKET_GIVEN=false BUCKET="$(default_bucket_name)"
[[ -n "$HOSTED_ZONE_ID" ]] || HOSTED_ZONE_ID="$(find_hosted_zone "$DOMAIN" || true)"

step "Plan"
note "account      ${ACCOUNT_ID}"
note "region       ${REGION}"
note "cluster      ${CLUSTER}"
note "namespace    ${NAMESPACE}"
note "release      ${RELEASE}"
note "url          ${FRONTEND_PUBLIC_URL}"
note "dns          ${HOSTED_ZONE_ID:-manual (no Route 53 zone found for ${DOMAIN})}"
note "s3 bucket    ${BUCKET}"
classify_bucket
if [[ "$BUCKET_STATE" == brought ]]; then
  read_brought_bucket
  note_bucket_plan
fi
if [[ -n "$HOSTED_ZONE_ID" ]]; then
  read_dns_record
  if [[ -n "$DNS_ROWS" && "$DNS_ROWS" != None ]]; then
    note "dns record   ${DOMAIN} exists ($(dns_record_target)). It is changed only if it points at this install's load balancer"
  fi
fi
check_ingress_access
check_secret_key
if $USE_CUSTOM_IMAGE; then
  if $USE_PRIVATE_IMAGE; then
    note "image        ${IMAGE_REPOSITORY}:${IMAGE_TAG} (private)"
    note "pull secret  ${PULL_SECRET_NAME} for ${DOCKER_USERNAME}"
    $TOKEN_FROM_FLAG && note "Docker token was passed as a flag. Next time set PIPESHUB_DOCKER_TOKEN so it is not saved in shell history."
  else
    note "image        ${IMAGE_REPOSITORY}:${IMAGE_TAG}"
  fi
else
  note "image        ${DEFAULT_APP_REPOSITORY}:${DEFAULT_APP_TAG}"
fi
note "backups      ${BACKUPS}"
if $EXISTING_CLUSTER; then
  note "topology     existing cluster, zone ${ZONE}, storage class ${STORAGE_CLASS}"
  note "Leaves the cluster, nodes, add-ons, storage classes and load balancer controller as they are."
  note "Adds an S3 bucket, an IAM role and policy, a Pod Identity association, an internal load balancer and EBS volumes."
elif cluster_exists; then
  note "Cluster ${CLUSTER} already exists. Finished steps are skipped, and the Helm release is upgraded."
else
  note "Creates 9 EC2 instances, EBS volumes, a load balancer and a NAT gateway. These cost money until you run --destroy."
  note "A new cluster takes about an hour, mostly waiting for EKS."
fi
confirm "Continue?"

if $EXISTING_CLUSTER; then
  step "Existing cluster ${CLUSTER}"
  cluster_exists || die "cluster ${CLUSTER} not found in ${REGION}. Check --cluster and --region"
  aws eks update-kubeconfig --name "$CLUSTER" --region "$REGION" >/dev/null
  pin_cluster
  # Without the agent, the S3 association below never reaches the pods.
  agent_status="$(aws eks describe-addon --cluster-name "$CLUSTER" --addon-name eks-pod-identity-agent \
    --query addon.status --output text 2>/dev/null || true)"
  if [[ "$agent_status" != ACTIVE ]] && ! kubectl get daemonset -n kube-system eks-pod-identity-agent >/dev/null 2>&1; then
    die "the EKS Pod Identity Agent is not installed on ${CLUSTER}. Install it: aws eks create-addon --cluster-name ${CLUSTER} --addon-name eks-pod-identity-agent"
  fi
  note "Pod Identity Agent found"
else
  step "KMS key for Kubernetes Secrets"
  if [[ -z "$KMS_KEY_ARN" ]]; then
    KMS_KEY_ARN="$(aws kms describe-key --key-id "alias/${CLUSTER}-eks" --query KeyMetadata.Arn --output text 2>/dev/null || true)"
    if [[ -z "$KMS_KEY_ARN" || "$KMS_KEY_ARN" == None ]]; then
      KMS_KEY_ARN="$(aws kms create-key --description "PipesHub EKS ${CLUSTER}" --query KeyMetadata.Arn --output text)"
      aws kms create-alias --alias-name "alias/${CLUSTER}-eks" --target-key-id "$KMS_KEY_ARN"
      aws kms enable-key-rotation --key-id "$KMS_KEY_ARN"
      note "created ${KMS_KEY_ARN}"
    else
      note "reusing ${KMS_KEY_ARN}"
    fi
  fi

  step "EKS cluster ${CLUSTER}"
  if cluster_exists; then
    note "exists; skipping create"
    aws eks update-kubeconfig --name "$CLUSTER" --region "$REGION" >/dev/null
    [[ -n "$K8S_VERSION" ]] \
      || K8S_VERSION="$(aws eks describe-cluster --name "$CLUSTER" --query cluster.version --output text)"
    if [[ -z "$ZONES" ]]; then
      ZONES="$(aws ec2 describe-instances \
        --filters Name=tag:eks:cluster-name,Values="$CLUSTER" Name=instance-state-name,Values=running \
        --query 'Reservations[].Instances[].Placement.AvailabilityZone' --output text \
        | tr '\t' '\n' | sort -u | paste -sd, -)"
    fi
    [[ -n "$ZONES" ]] || die "could not detect availability zones for ${CLUSTER}; pass --zones"
    render_cluster_config >"$CLUSTER_CONFIG"
    note "refreshed ${CLUSTER_CONFIG}"
    for ng in $(awk '/^managedNodeGroups:/ {m = 1; next} m && /^  - name:/ {print $3}' "$CLUSTER_CONFIG"); do
      ng_status="$(aws eks describe-nodegroup --cluster-name "$CLUSTER" --nodegroup-name "$ng" \
        --query nodegroup.status --output text 2>/dev/null || true)"
      if [[ "$ng_status" == CREATE_FAILED ]]; then
        note "node group ${ng} failed to create earlier; deleting it so it can be created again"
        eksctl delete nodegroup --cluster "$CLUSTER" --region "$REGION" --name "$ng" --wait
      fi
    done
    eksctl create nodegroup --config-file "$CLUSTER_CONFIG"
    ensure_addons "$CLUSTER_CONFIG"
  else
    if [[ -z "$K8S_VERSION" ]]; then
      K8S_VERSION="$(aws eks describe-cluster-versions --default-only --query 'clusterVersions[0].clusterVersion' --output text 2>/dev/null || true)"
      [[ -n "$K8S_VERSION" && "$K8S_VERSION" != None ]] \
        || K8S_VERSION="$(sed -n 's/^  version: "\(.*\)"$/\1/p' "${AWS_DIR}/cluster.yaml")"
    fi
    if [[ -z "$ZONES" ]]; then
      ZONES="$(aws ec2 describe-instance-type-offerings --location-type availability-zone \
        --filters Name=instance-type,Values=m7i.2xlarge --query 'InstanceTypeOfferings[].Location' --output text \
        | tr '\t' '\n' | sort | sed -n 1,3p | paste -sd, -)"
    fi
    [[ "$(tr ',' '\n' <<<"$ZONES" | grep -c .)" -eq 3 ]] || die "need three availability zones with m7i.2xlarge in ${REGION}, found: ${ZONES}"
    render_cluster_config >"$CLUSTER_CONFIG"
    note "kubernetes ${K8S_VERSION}, zones ${ZONES}"
    note "config saved to ${CLUSTER_CONFIG}"
    check_vcpu_quota "$CLUSTER_CONFIG"
    note "this takes 20 to 30 minutes"
    eksctl create cluster -f "$CLUSTER_CONFIG"
  fi
  pin_cluster
  kubectl get nodes -L pipeshub/role --no-headers | awk '{print "    " $1 "  " $2 "  " $NF}'

  step "Storage class gp3"
  if kubectl get storageclass gp3 >/dev/null 2>&1; then
    note "exists"
  else
    kubectl apply -f "${AWS_DIR}/storageclass-gp3.yaml"
  fi

  step "AWS Load Balancer Controller"
  helm repo add eks https://aws.github.io/eks-charts >/dev/null 2>&1 || true
  helm repo update eks >/dev/null
  # Charts before 3.0.0 number the controller differently: chart 1.14.0 installs v2.14.0.
  LBC_VERSION="$(helm show chart eks/aws-load-balancer-controller --version "$LBC_CHART_VERSION" \
    | sed -n 's/^appVersion: *//p' | tr -d "\"'")"
  [[ "$LBC_VERSION" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] \
    || die "could not read the controller version of the aws-load-balancer-controller chart ${LBC_CHART_VERSION}"
  curl -fsSL -o "${STATE_DIR}/lbc-iam-policy.json" \
    "https://raw.githubusercontent.com/kubernetes-sigs/aws-load-balancer-controller/${LBC_VERSION}/docs/install/iam_policy.json"
  [[ "$(sha256_of "${STATE_DIR}/lbc-iam-policy.json")" == "$LBC_POLICY_SHA256" ]] \
    || die "the IAM policy of AWS Load Balancer Controller ${LBC_VERSION} does not match its pinned SHA-256 (LBC_POLICY_SHA256). The policy and the controller were not changed"
  LBC_POLICY_ARN="$(ensure_iam_policy "PipesHub-${CLUSTER}-LBController" "${STATE_DIR}/lbc-iam-policy.json")"
  eksctl create iamserviceaccount \
    --cluster "$CLUSTER" --region "$REGION" \
    --namespace kube-system --name aws-load-balancer-controller \
    --role-name "PipesHub-${CLUSTER}-LBController" \
    --attach-policy-arn "$LBC_POLICY_ARN" \
    --override-existing-serviceaccounts --approve
  VPC_ID="$(aws eks describe-cluster --name "$CLUSTER" --query cluster.resourcesVpcConfig.vpcId --output text)"
  helm upgrade --install aws-load-balancer-controller eks/aws-load-balancer-controller \
    --version "$LBC_CHART_VERSION" \
    -n kube-system \
    --set clusterName="$CLUSTER" \
    --set region="$REGION" \
    --set vpcId="$VPC_ID" \
    --set serviceAccount.create=false \
    --set serviceAccount.name=aws-load-balancer-controller \
    --wait --timeout 10m >/dev/null
  # Helm rewrites the webhook CA in the TLS secret. Running pods keep the old
  # certificate, and the API server then rejects every Ingress update.
  kubectl rollout restart deployment/aws-load-balancer-controller -n kube-system >/dev/null
  kubectl rollout status deployment/aws-load-balancer-controller -n kube-system --timeout 5m >/dev/null
  note "controller ${LBC_VERSION} ready"
fi

step "TLS certificate for ${DOMAIN}"
if [[ -z "$CERT_ARN" ]]; then
  CERT_ARN="$(aws acm list-certificates --certificate-statuses ISSUED PENDING_VALIDATION \
    --query "CertificateSummaryList[?DomainName=='${DOMAIN}'].CertificateArn | [0]" --output text)"
  if [[ -z "$CERT_ARN" || "$CERT_ARN" == None ]]; then
    CERT_ARN="$(aws acm request-certificate --domain-name "$DOMAIN" --validation-method DNS \
      --idempotency-token "$(echo "$CLUSTER" | tr -cd '[:alnum:]' | cut -c1-32)" \
      --query CertificateArn --output text)"
    note "requested ${CERT_ARN}"
  else
    note "reusing ${CERT_ARN}"
  fi
fi
if [[ "$(aws acm describe-certificate --certificate-arn "$CERT_ARN" --query Certificate.Status --output text)" != ISSUED ]]; then
  VALIDATION=""
  for _ in $(seq 1 30); do
    VALIDATION="$(aws acm describe-certificate --certificate-arn "$CERT_ARN" \
      --query 'Certificate.DomainValidationOptions[0].ResourceRecord.[Name,Value]' --output text 2>/dev/null || true)"
    [[ -n "$VALIDATION" && "$VALIDATION" != None* ]] && break
    sleep 5
  done
  read -r V_NAME V_VALUE <<<"$VALIDATION"
  [[ -n "${V_NAME:-}" ]] || die "ACM did not return a validation record for ${CERT_ARN}"
  if [[ -n "$HOSTED_ZONE_ID" ]]; then
    route53_upsert "$HOSTED_ZONE_ID" "{\"Changes\":[{\"Action\":\"UPSERT\",\"ResourceRecordSet\":{\"Name\":\"${V_NAME}\",\"Type\":\"CNAME\",\"TTL\":300,\"ResourceRecords\":[{\"Value\":\"${V_VALUE}\"}]}}]}"
    note "validation record added to Route 53"
  else
    note "No Route 53 zone for ${DOMAIN}. Add this DNS-only CNAME now (on Cloudflare, turn the proxy off):"
    note "  CNAME  ${V_NAME}  ->  ${V_VALUE}"
  fi
  note "waiting for ACM to issue the certificate (up to 40 minutes)"
  issued=false
  for attempt in $(seq 1 40); do
    if [[ "$(aws acm describe-certificate --certificate-arn "$CERT_ARN" --query Certificate.Status --output text)" == ISSUED ]]; then
      issued=true
      break
    fi
    if [[ -z "$HOSTED_ZONE_ID" && $(( attempt % 2 )) -eq 0 ]]; then
      note "still pending. DNS-only CNAME  ${V_NAME}  ->  ${V_VALUE}"
    fi
    sleep 60
  done
  $issued || die "certificate ${CERT_ARN} is still pending. Add a DNS-only CNAME ${V_NAME} -> ${V_VALUE}, then re-run this command"
fi
note "certificate issued"

step "S3 bucket ${BUCKET} and Pod Identity access"
if [[ "$BUCKET_STATE" == create ]]; then
  if [[ "$REGION" == us-east-1 ]]; then
    aws s3api create-bucket --bucket "$BUCKET" >/dev/null
  else
    aws s3api create-bucket --bucket "$BUCKET" --create-bucket-configuration LocationConstraint="$REGION" >/dev/null
  fi
  echo "$BUCKET" >>"${STATE_DIR}/created-bucket"
  note "bucket created"
else
  note "bucket exists"
fi
KMS_CONDITION="\"StringEquals\": {\"kms:ViaService\": \"s3.${REGION}.amazonaws.com\", \"kms:EncryptionContext:aws:s3:arn\": \"arn:aws:s3:::${BUCKET}\"}"
if [[ "$BUCKET_STATE" == brought ]]; then
  # Without an S3 Bucket Key the encryption context is the object, not the bucket.
  KMS_CONDITION="\"StringEquals\": {\"kms:ViaService\": \"s3.${REGION}.amazonaws.com\"}, \"StringLike\": {\"kms:EncryptionContext:aws:s3:arn\": [\"arn:aws:s3:::${BUCKET}\", \"arn:aws:s3:::${BUCKET}/*\"]}"
  if $CONFIGURE_BUCKET; then
    # The plan read these settings before the confirmation, and a cluster build may have followed it.
    APPROVED=" ${BUCKET_CHANGES[*]-} "
    read_brought_bucket
    for change in ${BUCKET_CHANGES[@]+"${BUCKET_CHANGES[@]}"}; do
      [[ "$APPROVED" == *" ${change} "* ]] \
        || die "s3://${BUCKET} changed since the plan, which did not list this: $(describe_bucket_change "$change"). Its settings were not changed. Re-run to see what would change now"
    done
    for change in ${BUCKET_CHANGES[@]+"${BUCKET_CHANGES[@]}"}; do
      apply_bucket_setting "$change"
      note "$(describe_bucket_change "$change"): done"
    done
  else
    note_bucket_plan
  fi
else
  # A re-run adds what is missing. It does not replace a KMS key that the owner has set since.
  if [[ "$BUCKET_STATE" == create ]]; then BUCKET_CHANGES=(public-access encryption versioning); else read_brought_bucket; fi
  for change in ${BUCKET_CHANGES[@]+"${BUCKET_CHANGES[@]}"}; do
    apply_bucket_setting "$change"
  done
fi
cat >"${STATE_DIR}/s3-policy.json" <<EOF
{
  "Version": "2012-10-17",
  "Statement": [
    {"Effect": "Allow", "Action": ["s3:ListBucket", "s3:GetBucketLocation"], "Resource": "arn:aws:s3:::${BUCKET}"},
    {"Effect": "Allow", "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"], "Resource": "arn:aws:s3:::${BUCKET}/*"},
    {"Effect": "Allow", "Action": ["kms:Decrypt", "kms:GenerateDataKey"], "Resource": "*", "Condition": {${KMS_CONDITION}}}
  ]
}
EOF
S3_POLICY_ARN="$(ensure_iam_policy "PipesHub-${CLUSTER}-S3" "${STATE_DIR}/s3-policy.json")"
# The association can exist before the service account; pods get credentials when they start.
SA_NAME="$(app_name)"
EXISTING_ASSOC=$(aws eks list-pod-identity-associations --cluster-name "$CLUSTER" --namespace "$NAMESPACE" --service-account "$SA_NAME" --query 'associations[0].associationId' --output text)
if [[ -z "$EXISTING_ASSOC" || "$EXISTING_ASSOC" == None ]]; then
  eksctl create podidentityassociation \
    --cluster "$CLUSTER" --region "$REGION" \
    --namespace "$NAMESPACE" --service-account-name "$SA_NAME" \
    --role-name "PipesHub-${CLUSTER}-S3" \
    --permission-policy-arns "$S3_POLICY_ARN"
else
  note "Pod Identity association exists"
fi

step "PipesHub (Helm release ${RELEASE})"
export FRONTEND_PUBLIC_URL NAMESPACE RELEASE SECRET_NAME
check_secret_key
if $EXISTING_CLUSTER; then
  export PIPESHUB_TOPOLOGY=single-az PIPESHUB_ZONE="$ZONE" STORAGE_CLASS
fi
if $USE_CUSTOM_IMAGE; then
  export PIPESHUB_IMAGE_REPOSITORY="$IMAGE_REPOSITORY"
  export PIPESHUB_IMAGE_TAG="$IMAGE_TAG"
  if $USE_PRIVATE_IMAGE; then
    export PIPESHUB_DOCKER_TOKEN="$DOCKER_TOKEN"
    export PIPESHUB_DOCKER_SERVER="$DOCKER_SERVER"
    export PIPESHUB_DOCKER_USERNAME="$DOCKER_USERNAME"
  fi
fi
# The upgrade may replace the load balancer, after which the record's old target could not be told from a stranger's.
if [[ -n "$HOSTED_ZONE_ID" ]]; then
  ALB_HOST="$(ingress_hostname)"
  [[ -z "$ALB_HOST" ]] || remember_dns_target "$ALB_HOST"
fi
ALLOWED_ORIGINS="$FRONTEND_PUBLIC_URL" PIPESHUB_HOST="$DOMAIN" ALB_CERT_ARN="$CERT_ARN" \
  PIPESHUB_INBOUND_CIDRS="$PIPESHUB_INBOUND_CIDRS" PIPESHUB_ALLOW_PUBLIC_ACCESS="$PIPESHUB_ALLOW_PUBLIC_ACCESS" \
  "${AWS_DIR}/install.sh"
unset PIPESHUB_DOCKER_TOKEN DOCKER_TOKEN PIPESHUB_SECRET_KEY

step "Save secret-key to Secrets Manager"
save_secret_key

step "Load balancer and DNS"
note "waiting for the load balancer hostname (up to 10 minutes)"
ALB_HOST=""
DNS_ELSEWHERE=""
for attempt in $(seq 1 60); do
  ALB_HOST="$(kubectl get ingress -n "$NAMESPACE" "$SA_NAME" -o jsonpath='{.status.loadBalancer.ingress[0].hostname}' 2>/dev/null || true)"
  [[ -n "$ALB_HOST" ]] && break
  if [[ $(( attempt % 6 )) -eq 0 ]]; then
    note "still waiting for the load balancer"
  fi
  sleep 10
done
[[ -n "$ALB_HOST" ]] || die "the ingress has no load balancer after 10 minutes. kubectl logs -n kube-system deploy/aws-load-balancer-controller"
note "load balancer ${ALB_HOST}"
if [[ -n "$HOSTED_ZONE_ID" ]]; then
  ALB_ZONE_ID="$(aws elbv2 describe-load-balancers \
    --query "LoadBalancers[?DNSName=='${ALB_HOST}'].CanonicalHostedZoneId | [0]" --output text)"
  [[ -n "$ALB_ZONE_ID" && "$ALB_ZONE_ID" != None ]] || die "could not find load balancer ${ALB_HOST}. Create an alias record for ${DOMAIN} by hand"
  read_dns_record
  case "$(dns_record_state "$ALB_HOST")" in
    absent) DNS_ACTION=CREATE ;;
    ours) DNS_ACTION=UPSERT ;;
    *) DNS_ACTION="" ;;
  esac
  if [[ -n "$DNS_ACTION" ]]; then
    route53_upsert "$HOSTED_ZONE_ID" "{\"Changes\":[{\"Action\":\"${DNS_ACTION}\",\"ResourceRecordSet\":{\"Name\":\"${DOMAIN}\",\"Type\":\"A\",\"AliasTarget\":{\"HostedZoneId\":\"${ALB_ZONE_ID}\",\"DNSName\":\"${ALB_HOST}\",\"EvaluateTargetHealth\":false}}}]}"
    remember_dns_target "$ALB_HOST"
    note "Route 53: ${DOMAIN} -> load balancer"
  else
    DNS_ELSEWHERE="$(dns_record_target)"
    note "Route 53: ${DOMAIN} already points somewhere else (${DNS_ELSEWHERE}). It is not changed."
    note "To send it here, delete that record and re-run this command."
  fi
else
  note "Create this DNS record at your DNS provider now:"
  note "  CNAME  ${DOMAIN}  ->  ${ALB_HOST}"
fi

if $BACKUPS && $EXISTING_CLUSTER; then
  # Assigned outside the test: set -e and the ERR trap do not see a command
  # that fails inside an if condition.
  cluster_volumes="$(aws ec2 describe-volumes \
    --filters "Name=tag:kubernetes.io/cluster/${CLUSTER},Values=owned" "Name=tag:pipeshub-backup,Values=true" \
    --query 'length(Volumes)' --output text)"
  if ! kubectl get storageclass "$STORAGE_CLASS" \
    -o go-template='{{range $k, $v := .parameters}}{{$k}}={{$v}}{{"\n"}}{{end}}' \
    | grep -E '^tagSpecification_[0-9]+=pipeshub-backup=true$' >/dev/null; then
    step "Daily EBS backups"
    note "skipped: the backup plan selects volumes tagged pipeshub-backup=true, and ${STORAGE_CLASS} does not add that tag."
    note "Add tagSpecification_1: \"pipeshub-backup=true\" to a storage class only PipesHub uses (see storageclass-gp3.yaml), or back up the volumes your own way."
    BACKUPS=false
  elif [[ "$cluster_volumes" == 0 ]]; then
    step "Daily EBS backups"
    note "skipped: no volume carries both pipeshub-backup=true and kubernetes.io/cluster/${CLUSTER}=owned, and the backup plan needs both."
    note "The EBS CSI driver adds the cluster tag when it runs with --k8s-tag-cluster-id=${CLUSTER}."
    BACKUPS=false
  fi
fi

if $BACKUPS; then
  step "Daily EBS backups"
  aws backup describe-backup-vault --backup-vault-name "$CLUSTER" >/dev/null 2>&1 \
    || aws backup create-backup-vault --backup-vault-name "$CLUSTER" >/dev/null
  BACKUP_ROLE="PipesHub-${CLUSTER}-Backup"
  if ! aws iam get-role --role-name "$BACKUP_ROLE" >/dev/null 2>&1; then
    aws iam create-role --role-name "$BACKUP_ROLE" --assume-role-policy-document \
      '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"backup.amazonaws.com"},"Action":"sts:AssumeRole"}]}' >/dev/null
    aws iam attach-role-policy --role-name "$BACKUP_ROLE" \
      --policy-arn arn:aws:iam::aws:policy/service-role/AWSBackupServiceRolePolicyForBackup
    aws iam attach-role-policy --role-name "$BACKUP_ROLE" \
      --policy-arn arn:aws:iam::aws:policy/service-role/AWSBackupServiceRolePolicyForRestores
  fi
  PLAN_ID="$(aws backup list-backup-plans --query "BackupPlansList[?BackupPlanName=='${CLUSTER}-daily'].BackupPlanId | [0]" --output text)"
  if [[ -z "$PLAN_ID" || "$PLAN_ID" == None ]]; then
    PLAN_ID="$(aws backup create-backup-plan --query BackupPlanId --output text --backup-plan \
      "{\"BackupPlanName\":\"${CLUSTER}-daily\",\"Rules\":[{\"RuleName\":\"daily\",\"TargetBackupVaultName\":\"${CLUSTER}\",\"ScheduleExpression\":\"cron(0 3 * * ? *)\",\"StartWindowMinutes\":60,\"CompletionWindowMinutes\":240,\"Lifecycle\":{\"DeleteAfterDays\":30}}]}")"
  fi
  # Earlier runs created this selection on pipeshub-backup=true alone, which
  # matches every cluster's volumes in the account.
  SELECTION_ID="$(aws backup list-backup-selections --backup-plan-id "$PLAN_ID" \
    --query "BackupSelectionsList[?SelectionName=='${CLUSTER}-ebs'].SelectionId | [0]" --output text)"
  [[ "$SELECTION_ID" != None ]] || SELECTION_ID=""
  scoped=1
  if [[ -n "$SELECTION_ID" ]]; then
    scoped="$(aws backup get-backup-selection --backup-plan-id "$PLAN_ID" --selection-id "$SELECTION_ID" \
      --query "length(BackupSelection.Conditions.StringEquals[?ConditionKey=='aws:ResourceTag/kubernetes.io/cluster/${CLUSTER}' && ConditionValue=='owned'] || \`[]\`)" \
      --output text)"
  fi
  if [[ "$scoped" == 0 ]]; then
    aws backup delete-backup-selection --backup-plan-id "$PLAN_ID" --selection-id "$SELECTION_ID"
    note "replaced backup selection ${CLUSTER}-ebs, which was not limited to this cluster's volumes"
    SELECTION_ID=""
  fi
  if [[ -z "$SELECTION_ID" ]]; then
    # A new IAM role takes a few seconds to become usable by AWS Backup.
    # ListOfTags entries are ORed; Conditions are ANDed, which keeps other
    # clusters' pipeshub-backup volumes out of this vault.
    for attempt in $(seq 1 12); do
      if aws backup create-backup-selection --backup-plan-id "$PLAN_ID" --backup-selection \
        "{\"SelectionName\":\"${CLUSTER}-ebs\",\"IamRoleArn\":\"arn:aws:iam::${ACCOUNT_ID}:role/${BACKUP_ROLE}\",\"Resources\":[\"arn:aws:ec2:*:*:volume/*\"],\"Conditions\":{\"StringEquals\":[{\"ConditionKey\":\"aws:ResourceTag/pipeshub-backup\",\"ConditionValue\":\"true\"},{\"ConditionKey\":\"aws:ResourceTag/kubernetes.io/cluster/${CLUSTER}\",\"ConditionValue\":\"owned\"}]}}" \
        >/dev/null 2>&1; then
        break
      fi
      [[ "$attempt" -lt 12 ]] || die "could not create the backup selection"
      sleep 10
    done
  fi
  note "daily at 03:00 UTC, kept 30 days, vault ${CLUSTER}"
fi

step "Health check"
healthy=false
if [[ -n "$DNS_ELSEWHERE" ]]; then
  note "skipped: ${DOMAIN} does not point at this install"
else
note "waiting for ${FRONTEND_PUBLIC_URL}/api/v1/health (up to 5 minutes)"
for attempt in $(seq 1 30); do
  if [[ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "${FRONTEND_PUBLIC_URL}/api/v1/health")" == 200 ]]; then
    healthy=true
    break
  fi
  if [[ $(( attempt % 6 )) -eq 0 ]]; then
    note "still waiting for the health check"
  fi
  sleep 10
done
if $healthy; then
  note "${FRONTEND_PUBLIC_URL}/api/v1/health returned 200"
else
  note "not reachable yet. DNS can take a few minutes. Retry: curl ${FRONTEND_PUBLIC_URL}/api/v1/health"
  note "It answers only addresses the load balancer admits: ${INGRESS_ACCESS}"
fi
fi

# Read from the cluster: a values file (PIPESHUB_EXTRA_VALUES) can choose another image than this script's default.
DEPLOYED_IMAGE="$(kubectl get deployment "$(app_name)" -n "$NAMESPACE" \
  -o 'jsonpath={.spec.template.spec.containers[0].image}' 2>/dev/null || true)"
REMOVE_FLAGS=""
if $EXISTING_CLUSTER; then REMOVE_FLAGS=" --existing-cluster"; fi
printf '\n%sPipesHub is deployed.%s\n' "$C_GREEN" "$C_RESET"
cat <<EOF

  S3 bucket  ${BUCKET}
  Region     ${REGION}
  Image      ${DEPLOYED_IMAGE:-could not be read from the cluster}$(if $USE_PRIVATE_IMAGE; then printf ' (private)'; fi)

  During onboarding, on the Storage step, choose S3 and enter this bucket and region.
  Leave the access key and secret key empty. The app uses its Pod Identity role.
  Do this before anyone uploads a file. App pods do not share a local disk.

  1. $(if [[ -n "$DNS_ELSEWHERE" ]]; then printf '%s still points at %s, not here.\n     Point it at %s, then' "$DOMAIN" "$DNS_ELSEWHERE" "$ALB_HOST"; else printf 'Now'; fi) open ${FRONTEND_PUBLIC_URL} and create the admin account.
     Releases up to 1.3.0, the default image included, do not ask for a setup token: until an admin exists,
     anyone who reaches the load balancer can create it. Later releases ask for the token. Read it with:
     kubectl get secret ${SECRET_NAME} -n ${NAMESPACE} -o jsonpath='{.data.setup-token}' | base64 -d
  2. secret-key is saved in Secrets Manager as ${CLUSTER}/secret-key.

  Re-run this command to update. Remove with:
    $0 --domain ${DOMAIN} --region ${REGION} --cluster ${CLUSTER}${REMOVE_FLAGS} --destroy
EOF

if [[ -n "$DNS_ELSEWHERE" ]]; then
  printf '\n%sWARNING: %s does not reach this install.%s\n' "$C_RED" "$FRONTEND_PUBLIC_URL" "$C_RESET" >&2
  printf '  Route 53 zone %s points it at %s, which this script cannot tell is its own, so it was left as it is.\n' \
    "$HOSTED_ZONE_ID" "$DNS_ELSEWHERE" >&2
  IFS=$'\t' read -r dns_type dns_set _ <<<"$DNS_ROWS"
  if [[ "$DNS_ROWS" != *$'\n'* && "$dns_type" == A && "$dns_set" == None ]]; then
    printf '  If it should point here, run:\n' >&2
    printf "  aws route53 change-resource-record-sets --hosted-zone-id %s --change-batch '%s'\n" "$HOSTED_ZONE_ID" \
      "{\"Changes\":[{\"Action\":\"UPSERT\",\"ResourceRecordSet\":{\"Name\":\"${DOMAIN}\",\"Type\":\"A\",\"AliasTarget\":{\"HostedZoneId\":\"${ALB_ZONE_ID}\",\"DNSName\":\"${ALB_HOST}\",\"EvaluateTargetHealth\":false}}}]}" >&2
    printf '  then re-run this command.\n' >&2
  else
    printf '  If it should point here, delete the record(s) for %s in Route 53, then re-run this command.\n' "$DOMAIN" >&2
  fi
  exit 3
fi
