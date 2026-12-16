#!/usr/bin/env bash
# shellcheck disable=SC2317 # EXIT and signal handlers are invoked through traps.
# Local candidate-image build entrypoint for the native GCP recipe.
# Usage: build-candidate.sh RELEASE BUILD_ID SOURCE_COMMIT VAR_FILE GHCR_CONFIG RECORD_DIR
# Limits and prerequisites: build/packer-gcp/README.md ("One-command candidate build").
# It never deletes an image, never passes -force and never changes an image family.
set -euo pipefail
umask 077

self=$(readlink -f -- "${BASH_SOURCE[0]}")
project='' zone='' name='' image='' state='' why='' CLEAN_RESULT=''
run_dir='' record='' win_start=0 win_end=0

# Sets $state to present, absent or error for an exact-name resource in $project.
gc_state() { # KIND(instances|disks|images) NAME
  local err out extra=()
  [[ $1 == images ]] && extra=(--no-standard-images)
  err=$(mktemp)
  if out=$(gcloud compute "$1" list "${extra[@]}" --project "$project" \
    --filter="name=$2" --format='value(name)' 2>"$err"); then
    if [[ -z $out ]]; then state=absent; else state=present; fi
  else
    state=error
    head -c 400 "$err" >&2
  fi
  rm -f -- "$err"
}

# Succeeds only if the exact-named VM/disk is the one this run created: same zone,
# created inside the run window, and (once bound) the same resource ID. The first
# sighting binds ID, creation time and zone to the run in $run_dir/bound.KIND.
check_identity() { # KIND(instances|disks)
  local out id ts z epoch
  out=$(gcloud compute "$1" describe "$name" --zone "$zone" --project "$project" \
    --format='value(id,creationTimestamp,zone.basename())' 2>/dev/null) || { why=describe_failed_or_other_zone; return 1; }
  IFS=$'\t' read -r id ts z <<<"$out"
  [[ -n $id && -n $ts && $z == "$zone" ]] || { why=zone_or_identity_missing; return 1; }
  epoch=$(date -d "$ts" +%s 2>/dev/null) || { why=bad_timestamp; return 1; }
  ((epoch >= win_start && epoch <= win_end)) || { why=created_outside_run_window; return 1; }
  if [[ -s $run_dir/bound.$1 ]]; then
    [[ $(cut -f1 "$run_dir/bound.$1") == "$id" ]] || { why=id_differs_from_bound_id; return 1; }
  else
    printf '%s\t%s\t%s\n' "$id" "$ts" "$z" >"$run_dir/bound.$1"
  fi
}

observe() { # bind IDs of whatever the build has created so far
  local kind
  for kind in instances disks; do
    gc_state "$kind" "$name"
    if [[ $state == present ]]; then check_identity "$kind" || true; fi
  done
}

# Deletes only the exact-named VM and then disk whose identity matches this run
# (never an image); a replaced or out-of-window same-name resource is REFUSED.
# Fails unless both are verified absent afterwards.
cleanup_resources() {
  local kind res rc=0
  CLEAN_RESULT=''
  for kind in instances disks; do
    gc_state "$kind" "$name"
    res=$state
    if [[ $state == present ]]; then
      if check_identity "$kind"; then
        gcloud compute "$kind" delete "$name" --project "$project" --zone "$zone" --quiet >&2 || true
        gc_state "$kind" "$name"
        if [[ $state == absent ]]; then res=deleted; else res=FAILED; fi
      else
        res=REFUSED:$why
      fi
    elif [[ $state == error ]]; then
      res=UNVERIFIED
    fi
    [[ $res == absent || $res == deleted ]] || rc=1
    CLEAN_RESULT+="$kind=$res "
  done
  printf 'cleanup %s\n' "$CLEAN_RESULT"
  return "$rc"
}

record() { printf '%s\n' "$*" >>"$record"; }
record_bound() {
  local kind label id ts z
  for kind in instances disks; do
    [[ -s $run_dir/bound.$kind ]] || { record "bound_${kind}=none"; continue; }
    IFS=$'\t' read -r id ts z <"$run_dir/bound.$kind"
    label=vm; [[ $kind == disks ]] && label=disk
    record "bound_${label}_id=$id"
    record "bound_${label}_created=$ts"
    record "bound_${label}_zone=$z"
  done
}

proc_start() { # start time of a live, non-zombie process, else nothing
  local rest
  rest=$(sed 's/^.*) //' "/proc/$1/stat" 2>/dev/null) || return 0
  [[ ${rest%% *} != Z ]] || return 0
  cut -d' ' -f20 <<<"$rest"
}

# Internal: the independent cleanup owner, started as a transient systemd system unit
# (run as the caller's user, like the R1 launcher). It binds
# resource IDs while the build runs and, when the runner vanishes without disarming
# or the deadline passes, removes only this run's registry copy and the exact-named
# VM and disk.
if [[ ${1:-} == --own ]]; then
  shift
  run_dir=$1 project=$2 zone=$3 name=$4 record=$5
  runner_pid=$6 runner_start=$7 win_start=$8 win_end=$9 deadline_epoch=${10}
  poll=${11} retry=${12}
  set +e
  : >"$run_dir/ready"
  attempts=0 trigger=''
  while :; do
    if [[ -e $run_dir/disarm ]]; then rm -rf -- "$run_dir"; exit 0; fi
    if [[ $(proc_start "$runner_pid") != "$runner_start" ]]; then
      trigger=runner_gone
    elif (($(date +%s) >= deadline_epoch)); then
      trigger=deadline
    else
      observe
      sleep "$poll"
      continue
    fi
    rm -f -- "$run_dir/config.json"
    record "owner_trigger=$trigger"
    record "owner_registry_copy_removed=yes"
    rc=0
    out=$(cleanup_resources 2>&1) || rc=$?
    record "owner_cleanup_status=$rc"
    record "owner_cleanup_detail=$(printf '%s' "$out" | tr '\n' ';')"
    if ((rc == 0)); then
      # An insertion can become visible after Packer has exited. Absence is a
      # terminal cleanup result only after both resource identities were seen,
      # or after the original deadline's observation window has closed.
      if [[ -s $run_dir/bound.instances && -s $run_dir/bound.disks ]] ||
         (($(date +%s) >= win_end)); then
        record_bound
        rm -rf -- "$run_dir"
        exit 0
      fi
      sleep "$retry"
      continue
    fi
    attempts=$((attempts + 1))
    ((attempts < 5)) || { record "owner_gave_up=yes"; exit 1; }
    sleep "$retry"
  done
fi

die() { printf 'build-candidate: %s\n' "$*" >&2; exit 2; }

(($# == 6)) || die "usage: $0 RELEASE BUILD_ID SOURCE_COMMIT VAR_FILE GHCR_CONFIG RECORD_DIR"
release=$1 build_id=$2 commit=$3 var_file=$4 ghcr_src=$5 record_dir=$6
[[ $release =~ ^[a-z][a-z0-9-]{0,19}$ ]] || die "invalid release '$release'"
[[ $build_id =~ ^[a-z0-9][a-z0-9-]{0,19}[a-z0-9]$ ]] || die "invalid build ID '$build_id'"
[[ $commit =~ ^[0-9a-f]{40}$ ]] || die "SOURCE_COMMIT must be a full 40-character commit"

# Documented limits. The LABAPP_TEST_* overrides exist only under an explicit offline
# fixture mode, where gcloud, packer and the systemd tools must resolve inside the
# fixture directory; anywhere else their presence in the environment is an error.
poll=20 retry=60 packer_timeout=115m deadline=7500 grace=330
run_root=/dev/shm sysrun=/usr/bin/systemd-run
if [[ -n ${LABAPP_OFFLINE_FIXTURE:-} ]]; then
  fixture=$(realpath -- "$LABAPP_OFFLINE_FIXTURE") || die "bad LABAPP_OFFLINE_FIXTURE"
  for tool in gcloud packer sudo systemd-run systemctl; do
    tool_path=$(command -v "$tool") || die "fixture mode needs a fake '$tool'"
    case $(realpath -- "$tool_path")/ in "$fixture"/*) ;; *) die "fixture mode refuses real $tool at $tool_path" ;; esac
  done
  packer_timeout=${LABAPP_TEST_PACKER_TIMEOUT:-$packer_timeout}
  deadline=${LABAPP_TEST_DEADLINE_SECONDS:-$deadline}
  grace=${LABAPP_TEST_GRACE_SECONDS:-$grace}
  poll=${LABAPP_TEST_POLL_SECONDS:-$poll}
  retry=${LABAPP_TEST_RETRY_SECONDS:-$retry}
  run_root=${LABAPP_TEST_RUN_ROOT:-$run_root}
  sysrun=$(command -v systemd-run)
else
  bad=$(compgen -e | grep '^LABAPP_TEST_' | tr '\n' ' ' || true)
  [[ -z $bad ]] || die "test-only variables set outside offline fixture mode: $bad"
fi

repo=$(cd "$(dirname "$self")/../.." && pwd -P)
[[ -f $repo/build/releases/$release.yaml ]] || die "no build/releases/$release.yaml"

# Clean pinned source: Packer uploads the working tree, so it must equal the commit.
[[ $(git -C "$repo" rev-parse HEAD) == "$commit" ]] || die "HEAD is not the pinned commit $commit"
[[ -z $(git -C "$repo" status --porcelain --untracked-files=all) ]] || die "source tree is not clean"
[[ -z $(git -C "$repo" ls-files -o -i --exclude-standard -- build) ]] || die "ignored files exist under build/"

for p in "$var_file" "$ghcr_src" "$record_dir"; do
  [[ $p == /* ]] || die "'$p' must be an absolute path"
  case $(realpath -m -- "$p")/ in "$repo"/*) die "'$p' must be outside the source tree" ;; esac
done
[[ -f $var_file && -r $var_file ]] || die "var file is not a readable file"
[[ -f $ghcr_src && -O $ghcr_src && -s $ghcr_src ]] || die "GHCR config must be a non-empty file you own"
[[ $(stat -c %a -- "$ghcr_src") == 600 ]] || die "GHCR config must be mode 0600"

getvar() { sed -n -E "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*\"([^\"]*)\"[[:space:]]*(#.*)?$/\1/p" "$var_file" | tail -n 1; }
project=$(getvar project_id) zone=$(getvar zone)
[[ $project =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ ]] || die "var file needs a valid project_id"
[[ $zone =~ ^[a-z]+-[a-z]+[0-9]+-[a-z]$ ]] || die "var file needs a valid zone"

for tool in packer gcloud timeout git sudo systemctl; do
  command -v "$tool" >/dev/null || die "required tool '$tool' is not on PATH"
done
[[ $(packer version | head -n 1) == *v1.16.2* ]] || die "Packer 1.16.2 is required"

# The independent cleanup owner is a transient system unit, so it needs noninteractive
# sudo for exactly systemd-run. Checked here, before anything can be inserted.
[[ -x $sysrun ]] || die "$sysrun not found"
sudo -n "$sysrun" --version >/dev/null 2>&1 ||
  die "noninteractive 'sudo -n $sysrun' is required for the cleanup unit"
# The registry copy and identity files live in owned tmpfs (/dev/shm), never on disk.
[[ -d $run_root && -w $run_root ]] || die "$run_root is not a writable directory"
case $(stat -f -c %T -- "$run_root") in tmpfs | ramfs) ;; *) die "$run_root is not tmpfs" ;; esac

name="labapp-build-$release-$build_id"
image="labapp-candidate-$release-$build_id"
mkdir -p -- "$record_dir"
record=$record_dir/labapp-$release-$build_id.record
log=$record_dir/labapp-$release-$build_id.packer.log
(set -o noclobber; : >"$record") 2>/dev/null || die "record exists; use a fresh BUILD_ID"

run_dir=$(mktemp -d "$run_root/labapp-run.XXXXXX")
[[ -O $run_dir ]] || die "run directory $run_dir is not owned by you"
install -m 0600 -- "$ghcr_src" "$run_dir/config.json"
armed=0 submitted=0 interrupted=0 packer_pid='' unit=''

# shellcheck disable=SC2329 # invoked through trap
on_exit() {
  local rc=$? out cr=0
  trap - EXIT
  set +e
  if ((armed)); then
    out=$(cleanup_resources 2>&1) || cr=$?
    printf '%s\n' "$out" | tee -a "$log"
    record "cleanup_status=$cr"
    record "cleanup_detail=$(printf '%s' "$out" | tr '\n' ';')"
    record_bound
    rm -f -- "$run_dir/config.json"
    # Disarm the owner only when cleanup was verified; otherwise it retries once
    # this runner is gone, using the bound IDs left in $run_dir.
    if ((cr == 0)) && { ((submitted == 0)) ||
      [[ -s $run_dir/bound.instances && -s $run_dir/bound.disks ]]; }; then
      : >"$run_dir/disarm"
    fi
    ((cr == 0 || rc != 0)) || rc=3
  else
    rm -rf -- "$run_dir"
  fi
  record "registry_copy_removed=$([[ -e $run_dir/config.json ]] && echo no || echo yes)"
  record "runner_exit=$rc"
  record "ended=$(date -u +%FT%TZ)"
  exit "$rc"
}
# shellcheck disable=SC2329 # invoked through trap
on_signal() {
  interrupted=1
  if [[ -n $packer_pid ]]; then kill -TERM "$packer_pid" 2>/dev/null || true; else exit 130; fi
}
trap on_exit EXIT
trap on_signal INT TERM HUP

{
  echo "started=$(date -u +%FT%TZ)"
  echo "release=$release"
  echo "build_id=$build_id"
  echo "source_commit=$commit"
  echo "project=$project"
  echo "zone=$zone"
  echo "vm=$name"
  echo "disk=$name"
  echo "image=$image"
} >>"$record"

common=(-var-file="$var_file" -var "release=$release" -var "build_id=$build_id"
  -var "ghcr_config_file=$run_dir/config.json")
cd "$repo/build/packer-gcp"
packer init . || die "packer init failed"
packer validate "${common[@]}" . || die "packer validate failed"

win_start=$(($(date +%s) - 60)) # allows clock skew; nothing may predate the preflight
for pair in "VM:instances:$name" "disk:disks:$name" "image:images:$image"; do
  IFS=: read -r label kind target <<<"$pair"
  gc_state "$kind" "$target"
  [[ $state != error ]] || die "cannot verify $label name '$target' is unused; check gcloud auth and Compute list permission in $project"
  [[ $state == absent ]] || die "$label '$target' already exists in $project; choose a fresh BUILD_ID"
done

# Arm independent cleanup before Packer can insert anything. The EXIT trap covers
# failure and interruption; the transient systemd system unit (R1 launcher shape, run
# as this user, bounded by RuntimeMaxSec) also covers a killed runner and a logout,
# and removes only this run's registry copy. Environment is passed as NAME=VALUE.
now=$(date +%s)
win_end=$((now + deadline + 600))
senv=()
for v in PATH CLOUDSDK_CONFIG CLOUDSDK_ACTIVE_CONFIG_NAME GOOGLE_APPLICATION_CREDENTIALS; do
  [[ -n ${!v:-} ]] || continue
  [[ ${!v} != *[[:cntrl:]]* ]] || die "$v contains control characters"
  senv+=("--setenv=$v=${!v}")
done
unit="labapp-cleanup-$release-$build_id"
sudo -n "$sysrun" --quiet --collect --unit="$unit" --service-type=exec \
  --property=User="$(id -un)" --property=Group="$(id -gn)" \
  --property=RuntimeMaxSec=$((deadline + 1800)) "${senv[@]}" -- \
  "$self" --own "$run_dir" "$project" "$zone" "$name" "$record" "$$" "$(proc_start $$)" \
  "$win_start" "$win_end" "$((now + deadline))" "$poll" "$retry" >/dev/null ||
  die "could not start the cleanup unit (needs noninteractive sudo and system systemd)"
armed=1
for _ in $(seq 100); do [[ -e $run_dir/ready ]] && break; sleep 0.1; done
if ! { [[ -e $run_dir/ready ]] && systemctl is-active --quiet "$unit"; }; then
  die "cleanup unit $unit is not active; refusing to start Packer"
fi
record "cleanup_owner=systemd-system-unit:$unit"
record "cleanup_armed_before_packer=yes"
record "watchdog_deadline_seconds=$deadline"

set -m
submitted=1
timeout --signal=INT --kill-after=5m "$packer_timeout" packer build \
  -on-error=cleanup -parallel-builds=1 "${common[@]}" . \
  </dev/null > >(tee -a "$log") 2>&1 &
packer_pid=$!
set +m
packer_status=0
wait "$packer_pid" || packer_status=$?
if ((interrupted)); then
  for _ in $(seq "$grace"); do kill -0 "$packer_pid" 2>/dev/null || break; sleep 1; done
  kill -KILL -- "-$packer_pid" 2>/dev/null || true
  packer_status=130
fi
record "packer_exit=$packer_status"
final=$packer_status

# A successful build counts only if the candidate image came from the disk bound to
# this run; a missing or mismatched identity is a failed result.
if ((packer_status == 0)); then
  id_result=FAILED:disk_id_never_observed
  bound_disk=$(cut -f1 "$run_dir/bound.disks" 2>/dev/null || true)
  if [[ -n $bound_disk ]]; then
    img=$(gcloud compute images describe "$image" --project "$project" \
      --format='value(id,sourceDiskId,creationTimestamp)' 2>/dev/null) || img=''
    IFS=$'\t' read -r img_id img_disk img_ts <<<"$img"
    img_epoch=$(date -d "${img_ts:-}" +%s 2>/dev/null || echo 0)
    record "image_id=${img_id:-none}"
    if [[ -z ${img_id:-} ]]; then id_result=FAILED:image_not_found
    elif [[ $img_disk != "$bound_disk" ]]; then id_result=FAILED:source_disk_id_mismatch
    elif ((img_epoch < win_start || img_epoch > win_end)); then id_result=FAILED:image_outside_run_window
    else id_result=OK; fi
  fi
  record "image_source_disk_id=${img_disk:-none}"
  record "image_identity=$id_result"
  [[ $id_result == OK ]] || final=4
fi
exit "$final"
