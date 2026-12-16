"""Offline tests for build-candidate.sh using fake gcloud, packer, sudo and systemd tools.

No cloud API, credential, real Packer or real systemd is used. The fakes keep
resources as files; the fake transient system unit is a detached setsid process.
"""
import glob
import os
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "build-candidate.sh"
SECRET = "SECRET-REGISTRY-AUTH-DO-NOT-PRINT"
RELEASE, BUILD = "r9", "t1"
VM = f"labapp-build-{RELEASE}-{BUILD}"
IMAGE = f"labapp-candidate-{RELEASE}-{BUILD}"

FAKE_GCLOUD = r"""#!/usr/bin/env bash
echo "gcloud $*" >>"$FAKE_STATE/calls.log"
kind=$2 op=$3
if [[ $op == list ]]; then
  [[ -z ${FAKE_LIST_FAIL:-} ]] || { echo "ERROR: permission denied" >&2; exit 1; }
  for a in "$@"; do [[ $a == --filter=name=* ]] && n=${a#--filter=name=}; done
  [[ -e $FAKE_STATE/$kind/$n ]] && echo "$n"
  exit 0
fi
if [[ $op == describe ]]; then
  f=$FAKE_STATE/$kind/$4
  [[ -e $f ]] || exit 1
  IFS='|' read -r id ts z sd <"$f"
  prev=''
  for a in "$@"; do [[ $prev == --zone && $a != "$z" ]] && exit 1; prev=$a; done
  if [[ $kind == images ]]; then printf '%s\t%s\t%s\n' "$id" "$sd" "$ts"
  else printf '%s\t%s\t%s\n' "$id" "$ts" "$z"; fi
  exit 0
fi
if [[ $op == delete ]]; then
  [[ -z ${FAKE_DELETE_FAIL:-} ]] || exit 1
  rm -f -- "$FAKE_STATE/$kind/$4"
  exit 0
fi
exit 1
"""

FAKE_PACKER = r"""#!/usr/bin/env bash
echo "packer $*" >>"$FAKE_STATE/calls.log"
case $1 in
  version) echo "Packer v1.16.2"; exit 0 ;;
  init|validate) exit 0 ;;
esac
for a in "$@"; do
  case $a in
    ghcr_config_file=*) copy=${a#ghcr_config_file=} ;;
  esac
done
[[ $(stat -c %a "$copy") == 600 ]] && cmp -s "$copy" "$FAKE_EXPECT_CONFIG" || exit 90
echo "$copy" >"$FAKE_STATE/copy-path"
if [[ ${FAKE_PACKER_MODE:-} == fail-before-create ]]; then
  echo started >"$FAKE_STATE/build-started"
  exit 7
fi
ts=$(date -d "@$(($(date +%s) + ${FAKE_TS_OFFSET:-0}))" -Iseconds)
disk=${FAKE_DISK_ID:-d-111}
echo "i-222|$ts|${FAKE_ZONE:-us-central1-a}" >"$FAKE_STATE/instances/$FAKE_VM"
echo "$disk|$ts|${FAKE_ZONE:-us-central1-a}" >"$FAKE_STATE/disks/$FAKE_VM"
echo started >"$FAKE_STATE/build-started"
image() { echo "img-1|$(date -Iseconds)||${1:-$disk}" >"$FAKE_STATE/images/$FAKE_IMAGE"; }
finish() { rm -f "$FAKE_STATE/instances/$FAKE_VM" "$FAKE_STATE/disks/$FAKE_VM"; }
case ${FAKE_PACKER_MODE:-ok} in
  ok) sleep 3; image; finish; exit 0 ;;
  ok-fast) image; finish; exit 0 ;;
  ok-wrong-source) sleep 3; image d-other; finish; exit 0 ;;
  fail) exit 7 ;;
  hang) trap 'exit 143' TERM INT; while :; do sleep 0.2; done ;;
esac
"""

FAKE_SYSTEMD_RUN = r"""#!/usr/bin/env bash
[[ $1 == --version ]] && { echo "systemd 255"; exit 0; }
echo "$*" >"$FAKE_STATE/systemd-run-args"
[[ -z ${FAKE_SYSTEMD_FAIL:-} ]] || exit 1
user=0 group=0 maxsec=0 exectype=0
for a in "$@"; do
  case $a in
    --user) echo "user manager used instead of a system unit" >&2; exit 1 ;;
    --setenv=*)  # real systemd-run needs NAME=VALUE; bare NAME is an invalid block
      [[ $a == --setenv=?*=* ]] || { echo "Failed to start transient service unit: Invalid environment block." >&2; exit 1; } ;;
    --unit=*) unit=${a#--unit=} ;;
    --service-type=exec) exectype=1 ;;
    --property=User=?*) user=1 ;;
    --property=Group=?*) group=1 ;;
    --property=RuntimeMaxSec=[1-9]*) maxsec=1 ;;
  esac
  [[ $a == -- ]] && { shift; break; }
  shift
done
((user && group && maxsec && exectype)) || { echo "missing R1 unit properties" >&2; exit 1; }
echo "$unit" >"$FAKE_STATE/unit-name"
[[ -z ${FAKE_UNIT_NOSTART:-} ]] || exit 0
# a transient unit is not a child of the caller's session or process group
setsid nohup "$@" >>"$FAKE_STATE/unit.log" 2>&1 </dev/null &
echo $! >"$FAKE_STATE/unit-pid"
"""

FAKE_SUDO = r"""#!/usr/bin/env bash
[[ $1 == -n ]] || { echo "sudo: a terminal is required" >&2; exit 1; }
[[ -z ${FAKE_SUDO_FAIL:-} ]] || { echo "sudo: a password is required" >&2; exit 1; }
shift
echo "sudo $*" >>"$FAKE_STATE/calls.log"
exec "$@"
"""

FAKE_SYSTEMCTL = r"""#!/usr/bin/env bash
[[ $* == "is-active --quiet "* ]] || exit 2  # system manager only; no --user
kill -0 "$(cat "$FAKE_STATE/unit-pid" 2>/dev/null)" 2>/dev/null
"""


@unittest.skipUnless(
    subprocess.run(["stat", "-f", "-c", "%T", "/dev/shm"], capture_output=True,
                   text=True).stdout.strip() == "tmpfs", "needs a tmpfs /dev/shm")
class BuildCandidateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="labapp-bc-test."))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.xdg = Path(tempfile.mkdtemp(prefix="labapp-bc-xdg.", dir="/dev/shm"))
        self.addCleanup(shutil.rmtree, self.xdg, True)
        self.state = self.tmp / "state"
        for kind in ("instances", "disks", "images"):
            (self.state / kind).mkdir(parents=True)
        self.bindir = self.tmp / "bin"
        self.bindir.mkdir()
        for tool, body in (("gcloud", FAKE_GCLOUD), ("packer", FAKE_PACKER),
                           ("systemd-run", FAKE_SYSTEMD_RUN), ("systemctl", FAKE_SYSTEMCTL),
                           ("sudo", FAKE_SUDO)):
            (self.bindir / tool).write_text(body)
            (self.bindir / tool).chmod(0o755)
        self.repo = self.tmp / "repo"
        (self.repo / "build/packer-gcp").mkdir(parents=True)
        (self.repo / "build/releases").mkdir(parents=True)
        shutil.copy(SCRIPT, self.repo / "build/packer-gcp/build-candidate.sh")
        (self.repo / f"build/releases/{RELEASE}.yaml").write_text("release: {}\n")
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
                 "commit", "-q", "-m", "x")
        self.commit = self.git("rev-parse", "HEAD").strip()
        self.private = self.tmp / "private"
        self.private.mkdir()
        self.var_file = self.private / "b.pkrvars.hcl"
        self.var_file.write_text('project_id = "test-project-1"\nzone = "us-central1-a"\n')
        self.ghcr = self.private / "config.json"
        self.ghcr.write_text('{"auths": {"ghcr.io": {"auth": "%s"}}}' % SECRET)
        self.ghcr.chmod(0o600)
        self.records = self.private / "records"
        self.env = dict(os.environ, PATH=f"{self.bindir}:{os.environ['PATH']}",
                        LABAPP_TEST_RUN_ROOT=str(self.xdg), FAKE_STATE=str(self.state),
                        FAKE_VM=VM, FAKE_IMAGE=IMAGE, FAKE_EXPECT_CONFIG=str(self.ghcr),
                        LABAPP_OFFLINE_FIXTURE=str(self.bindir),
                        LABAPP_TEST_GRACE_SECONDS="5", LABAPP_TEST_POLL_SECONDS="1",
                        LABAPP_TEST_RETRY_SECONDS="1")
        self.procs = []
        self.addCleanup(self.reap)

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                              capture_output=True, text=True).stdout

    def argv(self):
        return ["bash", str(self.repo / "build/packer-gcp/build-candidate.sh"), RELEASE, BUILD,
                self.commit, str(self.var_file), str(self.ghcr), str(self.records)]

    def merged_env(self, env):
        merged = {**self.env, **env}
        return {k: v for k, v in merged.items() if v is not None}

    def run_script(self, **env):
        return subprocess.run(self.argv(), env=self.merged_env(env), capture_output=True,
                              text=True, timeout=60)

    def start_script(self, **env):
        # A file, not a pipe: orphaned fake packer/tee must not hold a reader open.
        out = open(self.tmp / "runner.out", "w+")
        self.addCleanup(out.close)
        proc = subprocess.Popen(self.argv(), env=self.merged_env(env), stdout=out,
                                stderr=subprocess.STDOUT, text=True)
        self.procs.append(proc)
        return proc

    def output(self):
        return (self.tmp / "runner.out").read_text()

    def reap(self):
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        for pattern in (str(self.bindir / "packer"), str(self.repo)):
            subprocess.run(["pkill", "-9", "-f", pattern], check=False)

    def wait_until(self, predicate, what, seconds=20):
        end = time.time() + seconds
        while time.time() < end:
            if predicate():
                return
            time.sleep(0.1)
        self.fail(f"timed out waiting for {what}")

    def run_dirs(self):
        return glob.glob(str(self.xdg / "labapp-run.*"))

    def unit_alive(self):
        pid = self.state / "unit-pid"
        if not pid.exists():
            return False
        try:
            os.kill(int(pid.read_text()), 0)
        except OSError:
            return False
        stat = Path(f"/proc/{pid.read_text().strip()}/stat")
        return stat.exists() and stat.read_text().rsplit(") ", 1)[1][0] != "Z"

    def exists(self, kind, name):
        return (self.state / kind / name).exists()

    def calls(self):
        path = self.state / "calls.log"
        return path.read_text() if path.exists() else ""

    def record_text(self):
        return (self.records / f"labapp-{RELEASE}-{BUILD}.record").read_text()

    def assert_safe(self, output=""):
        calls = self.calls()
        self.assertNotIn("images delete", calls)
        self.assertNotIn("-force", calls)
        self.assertNotIn("image-family", calls)
        self.assertNotIn(SECRET, output)
        for path in self.records.glob("*") if self.records.exists() else []:
            self.assertNotIn(SECRET, path.read_text())

    def assert_copy_removed(self):
        copy = self.state / "copy-path"
        self.assertTrue(copy.exists(), "fake packer never saw the registry copy")
        self.assertFalse(Path(copy.read_text().strip()).exists())
        self.assertEqual(glob.glob(str(self.xdg / "labapp-run.*/config.json")), [])
        self.assertTrue(self.ghcr.exists(), "caller's original must remain")

    def assert_owner_finished(self):
        self.wait_until(lambda: not self.run_dirs() and not self.unit_alive(),
                        "cleanup unit to exit and remove its run directory")

    def test_success_records_identities_and_removes_copy(self):
        proc = self.run_script()
        out = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, out)
        self.assertTrue(self.exists("images", IMAGE))
        self.assertFalse(self.exists("instances", VM))
        self.assertFalse(self.exists("disks", VM))
        rec = self.record_text()
        for expected in (f"vm={VM}", f"disk={VM}", f"image={IMAGE}", f"source_commit={self.commit}",
                         "project=test-project-1", "packer_exit=0", "cleanup_status=0",
                         "bound_vm_id=i-222", "bound_disk_id=d-111", "bound_disk_zone=us-central1-a",
                         "image_id=img-1", "image_source_disk_id=d-111", "image_identity=OK",
                         f"cleanup_owner=systemd-system-unit:labapp-cleanup-{RELEASE}-{BUILD}",
                         "cleanup_armed_before_packer=yes",
                         "registry_copy_removed=yes", "runner_exit=0"):
            self.assertIn(expected, rec)
        self.assertIn("-parallel-builds=1", self.calls())
        self.assert_copy_removed()
        self.assert_owner_finished()  # normal completion disarms and retires the unit
        self.assertNotIn("owner_trigger", self.record_text())
        self.assert_safe(out)

    def test_name_collision_blocks_before_build_and_deletes_nothing(self):
        for kind, name in (("instances", VM), ("disks", VM), ("images", IMAGE)):
            with self.subTest(kind=kind):
                (self.state / "calls.log").unlink(missing_ok=True)
                shutil.rmtree(self.records, ignore_errors=True)
                (self.state / kind / name).touch()
                proc = self.run_script()
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn("already exists", proc.stderr)
                self.assertNotIn("packer build", self.calls())
                self.assertNotIn(" delete ", self.calls())
                self.assertTrue(self.exists(kind, name), "preexisting resource must survive")
                self.assertEqual(self.run_dirs(), [])
                self.assertFalse((self.state / "unit-name").exists(), "no unit before the checks")
                (self.state / kind / name).unlink()

    def test_failed_packer_exit_deletes_vm_and_disk_but_not_image(self):
        (self.state / "images" / "protected-production-image").touch()
        proc = self.run_script(FAKE_PACKER_MODE="fail")
        out = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 7, out)
        self.assertFalse(self.exists("instances", VM))
        self.assertFalse(self.exists("disks", VM))
        self.assertTrue(self.exists("images", "protected-production-image"))
        rec = self.record_text()
        for expected in ("packer_exit=7", "disks=deleted", "instances=deleted",
                         "bound_vm_id=i-222", "bound_disk_id=d-111"):
            self.assertIn(expected, rec)
        self.assert_copy_removed()
        self.assert_safe(out)

    def test_late_insertion_after_packer_exit_still_gets_cleaned(self):
        proc = self.run_script(FAKE_PACKER_MODE="fail-before-create")
        self.assertEqual(proc.returncode, 7, proc.stderr)
        self.assertTrue(self.unit_alive(), "unbound absence must leave owner armed")
        stamp = datetime.now(timezone.utc).isoformat()
        (self.state / "instances" / VM).write_text(f"i-late|{stamp}|us-central1-a")
        (self.state / "disks" / VM).write_text(f"d-late|{stamp}|us-central1-a")
        self.wait_until(lambda: not self.exists("instances", VM) and
                        not self.exists("disks", VM), "late resources to be removed")
        self.assert_owner_finished()
        rec = self.record_text()
        self.assertIn("bound_vm_id=i-late", rec)
        self.assertIn("bound_disk_id=d-late", rec)
        self.assert_safe(proc.stdout + proc.stderr)

    def test_cleanup_failure_is_reported_nonzero(self):
        proc = self.run_script(FAKE_PACKER_MODE="fail", FAKE_DELETE_FAIL="1")
        self.assertEqual(proc.returncode, 7)  # exit stays the Packer failure ...
        self.assertIn("disks=FAILED", self.record_text())  # ... and the failure is recorded
        self.assertIn("cleanup_status=1", self.record_text())

    def test_interrupted_runner_cleans_exact_vm_and_disk(self):
        proc = self.start_script(FAKE_PACKER_MODE="hang")
        self.wait_until(lambda: (self.state / "build-started").exists(), "fake build")
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=30)
        out = self.output()
        self.assertEqual(proc.returncode, 130, out)
        self.assertFalse(self.exists("instances", VM))
        self.assertFalse(self.exists("disks", VM))
        self.assertIn("packer_exit=130", self.record_text())
        self.assert_copy_removed()
        self.assert_safe(out)

    def test_packer_deadline_expiry_cleans_up(self):
        proc = self.run_script(FAKE_PACKER_MODE="hang", LABAPP_TEST_PACKER_TIMEOUT="2s")
        out = proc.stdout + proc.stderr
        self.assertNotEqual(proc.returncode, 0, out)
        self.assertFalse(self.exists("instances", VM))
        self.assertFalse(self.exists("disks", VM))
        self.assert_copy_removed()
        self.assert_safe(out)

    def test_killed_runner_is_cleaned_by_independent_owner_including_secret_copy(self):
        proc = self.start_script(FAKE_PACKER_MODE="hang")
        self.wait_until(lambda: (self.state / "build-started").exists(), "fake build")
        self.wait_until(lambda: glob.glob(str(self.xdg / "labapp-run.*/bound.disks")), "ID binding")
        self.assertEqual(len(glob.glob(str(self.xdg / "labapp-run.*/config.json"))), 1)
        proc.kill()  # no trap can run
        proc.wait()
        self.wait_until(lambda: not self.exists("instances", VM) and not self.exists("disks", VM),
                        "owner to delete the VM and disk")
        self.assertEqual(glob.glob(str(self.xdg / "labapp-run.*/config.json")), [])
        self.assert_owner_finished()
        rec = self.record_text()
        for expected in ("owner_trigger=runner_gone", "owner_registry_copy_removed=yes",
                         "owner_cleanup_status=0", "bound_disk_id=d-111"):
            self.assertIn(expected, rec)
        self.assertNotIn("runner_exit", rec)  # the runner really did not run its trap
        self.assert_safe()

    def test_owner_deadline_cleans_a_hung_runner(self):
        proc = self.start_script(FAKE_PACKER_MODE="hang", LABAPP_TEST_DEADLINE_SECONDS="4")
        self.wait_until(lambda: (self.state / "build-started").exists(), "fake build")
        proc.send_signal(signal.SIGSTOP)  # alive but unable to clean up
        self.wait_until(lambda: not self.exists("disks", VM) and not self.exists("instances", VM),
                        "deadline cleanup")
        self.assertIn("owner_trigger=deadline", self.record_text())
        self.assertEqual(glob.glob(str(self.xdg / "labapp-run.*/config.json")), [])
        proc.send_signal(signal.SIGCONT)
        self.assert_safe()

    def test_replaced_same_name_disk_is_not_deleted(self):
        proc = self.start_script(FAKE_PACKER_MODE="hang")
        self.wait_until(lambda: glob.glob(str(self.xdg / "labapp-run.*/bound.disks")), "ID binding")
        ts = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
        (self.state / "disks" / VM).write_text(f"d-REPLACED|{ts}|us-central1-a\n")
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=30)
        self.assertTrue(self.exists("disks", VM), "replaced disk must survive")
        self.assertNotIn("disks delete", self.calls())
        rec = self.record_text()
        self.assertIn("disks=REFUSED:id_differs_from_bound_id", rec)
        self.assertIn("cleanup_status=1", rec)
        self.assertIn("bound_disk_id=d-111", rec)

    def test_resource_outside_run_window_is_not_deleted(self):
        proc = self.run_script(FAKE_PACKER_MODE="fail", FAKE_TS_OFFSET="-7200")
        self.assertEqual(proc.returncode, 7, proc.stderr)
        self.assertTrue(self.exists("disks", VM))
        self.assertTrue(self.exists("instances", VM))
        self.assertNotIn(" delete ", self.calls())
        self.assertIn("instances=REFUSED:created_outside_run_window", self.record_text())

    def test_same_name_in_another_zone_is_not_deleted(self):
        proc = self.run_script(FAKE_PACKER_MODE="fail", FAKE_ZONE="us-east1-b")
        self.assertEqual(proc.returncode, 7, proc.stderr)
        self.assertTrue(self.exists("disks", VM))
        self.assertNotIn(" delete ", self.calls())
        self.assertIn("disks=REFUSED:describe_failed_or_other_zone", self.record_text())

    def test_image_with_wrong_source_disk_is_a_failed_result(self):
        proc = self.run_script(FAKE_PACKER_MODE="ok-wrong-source")
        self.assertEqual(proc.returncode, 4, proc.stderr)
        rec = self.record_text()
        self.assertIn("image_identity=FAILED:source_disk_id_mismatch", rec)
        self.assertIn("image_id=img-1", rec)

    def test_unobserved_disk_identity_is_a_failed_result(self):
        proc = self.run_script(FAKE_PACKER_MODE="ok-fast")
        self.assertEqual(proc.returncode, 4, proc.stderr)
        self.assertIn("image_identity=FAILED:disk_id_never_observed", self.record_text())

    def test_arming_failures_stop_before_packer(self):
        cases = (("start the cleanup unit", {"FAKE_SYSTEMD_FAIL": "1"}),
                 ("is not active", {"FAKE_UNIT_NOSTART": "1"}),
                 ("noninteractive 'sudo -n", {"FAKE_SUDO_FAIL": "1"}))
        for expected, env in cases:
            with self.subTest(expected=expected):
                (self.state / "calls.log").unlink(missing_ok=True)
                shutil.rmtree(self.records, ignore_errors=True)
                proc = self.run_script(**env)
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn(expected, proc.stderr)
                self.assertNotIn("packer build", self.calls())
                self.assertNotIn(" delete ", self.calls())
                self.assertEqual(glob.glob(str(self.xdg / "labapp-run.*/config.json")), [])

    def test_registry_copy_requires_tmpfs(self):
        disk_dir = self.tmp / "run-root-disk"
        disk_dir.mkdir()
        if subprocess.run(["stat", "-f", "-c", "%T", str(disk_dir)], capture_output=True,
                          text=True).stdout.strip() in ("tmpfs", "ramfs"):
            self.skipTest("temp directory is tmpfs here")
        proc = self.run_script(LABAPP_TEST_RUN_ROOT=str(disk_dir))
        self.assertEqual(proc.returncode, 2)
        self.assertIn("not tmpfs", proc.stderr)
        self.assertNotIn("packer build", self.calls())

    def test_default_run_root_is_dev_shm(self):
        proc = self.run_script(LABAPP_TEST_RUN_ROOT=None)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue((self.state / "copy-path").read_text().startswith("/dev/shm/labapp-run."))
        self.assert_copy_removed()
        self.assert_owner_finished()

    def test_unit_uses_r1_system_unit_shape_and_name_value_env(self):
        proc = self.run_script(CLOUDSDK_CONFIG="/home/u/.config/gcloud")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        args = (self.state / "systemd-run-args").read_text().split()
        self.assertIn("--service-type=exec", args)
        self.assertIn("--setenv=CLOUDSDK_CONFIG=/home/u/.config/gcloud", args)
        self.assertTrue(any(a.startswith("--setenv=PATH=") for a in args))
        self.assertTrue(all("=" in a[len("--setenv="):] for a in args if a.startswith("--setenv=")))
        self.assertTrue(any(a.startswith("--property=RuntimeMaxSec=") for a in args))
        self.assertNotIn("--user", args)
        self.assertIn("sudo ", self.calls())  # fake sudo already insisted on -n
        self.assert_owner_finished()

    def test_fake_systemd_run_rejects_bare_setenv(self):
        proc = subprocess.run([str(self.bindir / "systemd-run"), "--unit=x", "--setenv=PATH", "--", "true"],
                              env=self.merged_env({}), capture_output=True, text=True)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Invalid environment block", proc.stderr)

    def test_test_overrides_are_rejected_outside_fixture_mode(self):
        proc = self.run_script(LABAPP_OFFLINE_FIXTURE=None, LABAPP_TEST_DEADLINE_SECONDS="3")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("outside offline fixture mode", proc.stderr)
        self.assertIn("LABAPP_TEST_DEADLINE_SECONDS", proc.stderr)
        self.assertEqual(self.calls(), "")

    def test_fixture_mode_rejects_tools_outside_the_fixture(self):
        other = self.tmp / "elsewhere"
        other.mkdir()
        proc = self.run_script(LABAPP_OFFLINE_FIXTURE=str(other), LABAPP_TEST_DEADLINE_SECONDS="3")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("fixture mode refuses real", proc.stderr)
        self.assertEqual(self.calls(), "")

    def test_missing_prerequisite_fails_before_build(self):
        proc = self.run_script(FAKE_LIST_FAIL="1")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("cannot verify VM name", proc.stderr)
        self.assertNotIn("packer build", self.calls())
        self.assertNotIn(" delete ", self.calls())

    def test_source_and_input_gates(self):
        for expected in ("not clean", "mode 0600"):
            with self.subTest(expected=expected):
                shutil.rmtree(self.records, ignore_errors=True)
                if expected == "not clean":
                    (self.repo / "untracked.txt").write_text("x")
                else:
                    self.ghcr.chmod(0o644)
                proc = self.run_script()
                (self.repo / "untracked.txt").unlink(missing_ok=True)
                self.ghcr.chmod(0o600)
                self.assertEqual(proc.returncode, 2)
                self.assertIn(expected, proc.stderr)
                self.assertEqual(self.calls(), "")
        self.commit = "0" * 40
        proc = self.run_script()
        self.assertIn("not the pinned commit", proc.stderr)
        self.assertEqual(self.calls(), "")

    def test_reused_build_id_is_rejected(self):
        self.assertEqual(self.run_script().returncode, 0)
        proc = self.run_script()
        self.assertEqual(proc.returncode, 2)
        self.assertIn("fresh BUILD_ID", proc.stderr)


if __name__ == "__main__":
    unittest.main()
