"""Offline tests for build-candidate.sh using fake gcloud and packer executables.

No cloud API, credential or real Packer is used. The fakes keep resources as files.
"""
import os
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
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
    -var) ;;
    ghcr_config_file=*) copy=${a#ghcr_config_file=} ;;
  esac
done
[[ $(stat -c %a "$copy") == 600 ]] && cmp -s "$copy" "$FAKE_EXPECT_CONFIG" || exit 90
echo "$copy" >"$FAKE_STATE/copy-path"
touch "$FAKE_STATE/instances/$FAKE_VM" "$FAKE_STATE/disks/$FAKE_VM"
echo started >"$FAKE_STATE/build-started"
case ${FAKE_PACKER_MODE:-ok} in
  ok) rm "$FAKE_STATE/instances/$FAKE_VM"; touch "$FAKE_STATE/images/$FAKE_IMAGE"
      rm "$FAKE_STATE/disks/$FAKE_VM"; exit 0 ;;
  fail) exit 7 ;;
  hang) trap 'exit 143' TERM INT; while :; do sleep 0.2; done ;;
  hang-ignore-term) trap '' TERM INT; while :; do sleep 0.2; done ;;
esac
"""


class BuildCandidateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="labapp-bc-test."))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = self.tmp / "state"
        for kind in ("instances", "disks", "images"):
            (self.state / kind).mkdir(parents=True)
        bindir = self.tmp / "bin"
        bindir.mkdir()
        for tool, body in (("gcloud", FAKE_GCLOUD), ("packer", FAKE_PACKER)):
            (bindir / tool).write_text(body)
            (bindir / tool).chmod(0o755)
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
        self.env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}",
                        TMPDIR=str(self.tmp), FAKE_STATE=str(self.state),
                        FAKE_VM=VM, FAKE_IMAGE=IMAGE, FAKE_EXPECT_CONFIG=str(self.ghcr),
                        LABAPP_TEST_GRACE_SECONDS="5")
        self.procs = []
        self.addCleanup(self.reap)

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                              capture_output=True, text=True).stdout

    def argv(self):
        return ["bash", str(self.repo / "build/packer-gcp/build-candidate.sh"), RELEASE, BUILD,
                self.commit, str(self.var_file), str(self.ghcr), str(self.records)]

    def run_script(self, **env):
        proc = subprocess.run(self.argv(), env={**self.env, **env}, capture_output=True,
                              text=True, timeout=60)
        return proc

    def start_script(self, **env):
        # A file, not a pipe: orphaned fake packer/tee must not hold a reader open.
        out = open(self.tmp / "runner.out", "w+")
        self.addCleanup(out.close)
        proc = subprocess.Popen(self.argv(), env={**self.env, **env}, stdout=out,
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
        # a fake hanging packer, if any survived
        subprocess.run(["pkill", "-f", str(self.tmp / "bin/packer")], check=False)

    def wait_for(self, path, seconds=15):
        end = time.time() + seconds
        while time.time() < end:
            if path.exists():
                return
            time.sleep(0.05)
        self.fail(f"{path} never appeared")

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
        self.assertEqual(list(self.tmp.glob("labapp-ghcr.*")), [])
        self.assertTrue(self.ghcr.exists(), "caller's original must remain")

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
                         "registry_copy_removed=yes", "runner_exit=0"):
            self.assertIn(expected, rec)
        self.assertIn("-parallel-builds=1", self.calls())
        self.assert_copy_removed()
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
                self.assertEqual(list(self.tmp.glob("labapp-ghcr.*")), [])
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
        self.assertIn("packer_exit=7", rec)
        self.assertIn("disks=deleted", rec)
        self.assertIn("instances=deleted", rec)
        self.assert_copy_removed()
        self.assert_safe(out)

    def test_cleanup_failure_is_reported_nonzero(self):
        proc = self.run_script(FAKE_PACKER_MODE="fail", FAKE_DELETE_FAIL="1")
        self.assertEqual(proc.returncode, 7)  # exit stays the Packer failure ...
        self.assertIn("disks=FAILED", self.record_text())  # ... and the failure is recorded
        self.assertIn("cleanup_status=1", self.record_text())

    def test_interrupted_runner_cleans_exact_vm_and_disk(self):
        proc = self.start_script(FAKE_PACKER_MODE="hang")
        self.wait_for(self.state / "build-started")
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

    def test_killed_runner_is_covered_by_deadline_watchdog(self):
        proc = self.start_script(FAKE_PACKER_MODE="hang", LABAPP_TEST_DEADLINE_SECONDS="3")
        self.wait_for(self.state / "build-started")
        proc.kill()  # no trap can run
        proc.wait()
        self.assertTrue(self.exists("instances", VM))
        self.assertTrue(self.exists("disks", VM))
        end = time.time() + 20
        while time.time() < end and (self.exists("instances", VM) or self.exists("disks", VM)):
            time.sleep(0.2)
        self.assertFalse(self.exists("instances", VM))
        self.assertFalse(self.exists("disks", VM))
        self.assertTrue((self.records / f"labapp-{RELEASE}-{BUILD}.watchdog.log").exists())
        self.assert_safe()

    def test_normal_completion_disarms_watchdog(self):
        proc = self.run_script(LABAPP_TEST_DEADLINE_SECONDS="2")
        self.assertEqual(proc.returncode, 0)
        time.sleep(3.5)
        # a watchdog that survived would have listed resources after the deadline
        self.assertEqual(proc.returncode, 0)
        self.assertFalse((self.records / f"labapp-{RELEASE}-{BUILD}.watchdog.log").exists())

    def test_missing_prerequisite_fails_before_build(self):
        proc = self.run_script(FAKE_LIST_FAIL="1")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("cannot verify VM name", proc.stderr)
        self.assertNotIn("packer build", self.calls())
        self.assertNotIn(" delete ", self.calls())

    def test_source_and_input_gates(self):
        cases = []
        (self.repo / "untracked.txt").write_text("x")
        cases.append(("not clean", {}))
        (self.repo / "untracked.txt").unlink()
        self.ghcr.chmod(0o644)
        cases.append(("mode 0600", {}))
        self.ghcr.chmod(0o600)
        for expected, env in cases:
            with self.subTest(expected=expected):
                shutil.rmtree(self.records, ignore_errors=True)
                if expected == "not clean":
                    (self.repo / "untracked.txt").write_text("x")
                else:
                    self.ghcr.chmod(0o644)
                proc = self.run_script(**env)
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
