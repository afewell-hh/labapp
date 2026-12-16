#!/usr/bin/env bash
# Local candidate-image build entrypoint for the native GCP recipe.
# Usage: build-candidate.sh RELEASE BUILD_ID SOURCE_COMMIT VAR_FILE GHCR_CONFIG RECORD_DIR
# Limits and prerequisites: build/packer-gcp/README.md ("One-command candidate build").
# It never deletes an image, never passes -force and never changes an image family.
set -euo pipefail
umask 077

self=$(readlink -f -- "${BASH_SOURCE[0]}")
project='' zone='' name='' state='' CLEAN_RESULT=''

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

# Deletes only the exact-named VM and then disk; never an image. Fails unless both
# are verified absent afterwards.
cleanup_resources() {
  local kind res rc=0
  CLEAN_RESULT=''
  for kind in instances disks; do
    gc_state "$kind" "$name"
    res=$state
    if [[ $state == present ]]; then
      gcloud compute "$kind" delete "$name" --project "$project" --zone "$zone" --quiet >&2 || true
      gc_state "$kind" "$name"
      if [[ $state == absent ]]; then res=deleted; else res=FAILED; fi
    elif [[ $state == error ]]; then
      res=UNVERIFIED
    fi
    [[ $res == absent || $res == deleted ]] || rc=1
    CLEAN_RESULT+="$kind=$res "
  done
  printf 'cleanup %s\n' "$CLEAN_RESULT"
  return "$rc"
}

if [[ ${1:-} == --cleanup ]]; then # internal: deadline watchdog
  project=$2 zone=$3 name=$4
  cleanup_resources
  exit
fi

die() { printf 'build-candidate: %s\n' "$*" >&2; exit 2; }

(($# == 6)) || die "usage: $0 RELEASE BUILD_ID SOURCE_COMMIT VAR_FILE GHCR_CONFIG RECORD_DIR"
release=$1 build_id=$2 commit=$3 var_file=$4 ghcr_src=$5 record_dir=$6
[[ $release =~ ^[a-z][a-z0-9-]{0,19}$ ]] || die "invalid release '$release'"
[[ $build_id =~ ^[a-z0-9][a-z0-9-]{0,19}[a-z0-9]$ ]] || die "invalid build ID '$build_id'"
[[ $commit =~ ^[0-9a-f]{40}$ ]] || die "SOURCE_COMMIT must be a full 40-character commit"

repo=$(cd "$(dirname "$self")/../.." && pwd -P)
[[ -f $repo/build/releases/$release.yaml ]] || die "no build/releases/$release.yaml"

# Clean pinned source: Packer uploads the working tree, so it must equal the commit.
[[ $(git -C "$repo" rev-parse HEAD) == "$commit" ]] || die "HEAD is not the pinned commit $commit"
[[ -z $(git -C "$repo" status --porcelain --untracked-files=all) ]] || die "source tree is not clean"
[[ -z $(git -C "$repo" ls-files -o -i --exclude-standard -- build) ]] || die "ignored files exist under build/"

for p in "$var_file" "$ghcr_src" "$record_dir"; do
  case $(realpath -m -- "$p")/ in "$repo"/*) die "'$p' must be outside the source tree" ;; esac
done
[[ -f $var_file && -r $var_file ]] || die "var file is not a readable file"
[[ -f $ghcr_src && -O $ghcr_src && -s $ghcr_src ]] || die "GHCR config must be a non-empty file you own"
[[ $(stat -c %a -- "$ghcr_src") == 600 ]] || die "GHCR config must be mode 0600"

getvar() { sed -n -E "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*\"([^\"]*)\"[[:space:]]*(#.*)?$/\1/p" "$var_file" | tail -n 1; }
project=$(getvar project_id) zone=$(getvar zone)
[[ $project =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ ]] || die "var file needs a valid project_id"
[[ $zone =~ ^[a-z]+-[a-z]+[0-9]+-[a-z]$ ]] || die "var file needs a valid zone"

for tool in packer gcloud timeout git; do
  command -v "$tool" >/dev/null || die "required tool '$tool' is not on PATH"
done
[[ $(packer version | head -n 1) == *v1.16.2* ]] || die "Packer 1.16.2 is required"

name="labapp-build-$release-$build_id"
image="labapp-candidate-$release-$build_id"
mkdir -p -- "$record_dir"
record=$record_dir/labapp-$release-$build_id.record
log=$record_dir/labapp-$release-$build_id.packer.log
wd_log=$record_dir/labapp-$release-$build_id.watchdog.log
(set -o noclobber; : >"$record") 2>/dev/null || die "record exists; use a fresh BUILD_ID"
record() { printf '%s\n' "$*" >>"$record"; }

# Test-only hooks; the documented limits are the defaults.
packer_timeout=${LABAPP_TEST_PACKER_TIMEOUT:-115m}
deadline=${LABAPP_TEST_DEADLINE_SECONDS:-7500}
grace=${LABAPP_TEST_GRACE_SECONDS:-330}

copy_dir=$(mktemp -d "${TMPDIR:-/tmp}/labapp-ghcr.XXXXXX")
install -m 0600 -- "$ghcr_src" "$copy_dir/config.json"
armed=0 interrupted=0 packer_pid='' wd_pidfile=$copy_dir/watchdog.pid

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
    # Keep the deadline watchdog armed when cleanup could not be verified.
    if ((cr == 0)) && [[ -s $wd_pidfile ]]; then kill "$(cat "$wd_pidfile")" 2>/dev/null; fi
    ((cr == 0 || rc != 0)) || rc=3
  fi
  rm -rf -- "$copy_dir"
  record "registry_copy_removed=$([[ -e $copy_dir ]] && echo no || echo yes)"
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
  -var "ghcr_config_file=$copy_dir/config.json")
cd "$repo/build/packer-gcp"
packer init . || die "packer init failed"
packer validate "${common[@]}" . || die "packer validate failed"

for pair in "VM:instances:$name" "disk:disks:$name" "image:images:$image"; do
  IFS=: read -r label kind target <<<"$pair"
  gc_state "$kind" "$target"
  [[ $state != error ]] || die "cannot verify $label name '$target' is unused; check gcloud auth and Compute list permission in $project"
  [[ $state == absent ]] || die "$label '$target' already exists in $project; choose a fresh BUILD_ID"
done

# Arm independent cleanup before Packer can insert anything: the EXIT trap covers
# failure and interruption; this detached watchdog also covers a killed runner.
# shellcheck disable=SC2016 # the child shell expands these
setsid bash -c 'echo $$ >"$1"; end=$(($(date +%s) + $2))
  while (($(date +%s) < end)); do sleep 1; done
  exec "$3" --cleanup "$4" "$5" "$6" >>"$7" 2>&1' _ "$wd_pidfile" "$deadline" "$self" \
  "$project" "$zone" "$name" "$wd_log" </dev/null >/dev/null 2>&1 &
for _ in $(seq 50); do [[ -s $wd_pidfile ]] && break; sleep 0.1; done
[[ -s $wd_pidfile ]] || die "cleanup watchdog did not start"
armed=1
record "watchdog_deadline_seconds=$deadline"

set -m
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
exit "$packer_status"
