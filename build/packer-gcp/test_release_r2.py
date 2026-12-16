"""Offline source checks for the private R2 (Hedgehog 26.05) release inputs.

Stdlib plus PyYAML only; no network, cloud, Packer or hhfab execution. These
prove R2's manifest pins, ESLAG wiring shape and R0/R1 immutability. They do not
prove that the pinned hhfab accepts the wiring, that an image builds, or course
compatibility.
"""
import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
RELEASES = ROOT / "build" / "releases"
PROVISION = ROOT / "build" / "provision"
R1_WIRING_SHA = "3294005892759029ef1a22f6fecc64a01ce5db07c44338a91ce89acdb4af1060"


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def release(name):
    return yaml.safe_load((RELEASES / f"{name}.yaml").read_text())["release"]


def objects(path):
    return [doc for doc in yaml.safe_load_all(Path(path).read_text()) if doc]


class ReleaseR2(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.r2 = release("r2")
        cls.wiring = PROVISION / "course-wiring-eslag.yaml"
        cls.objs = objects(cls.wiring)

    def kinds(self, kind):
        return [o for o in self.objs if o["kind"] == kind]

    def test_manifest_pins_26_05_release(self):
        self.assertEqual(self.r2["name"], "r2")
        self.assertIn("PENDING", self.r2["course"]["acceptance"])
        self.assertEqual(self.r2["hedgehog"]["fabric_version"], "0.144.1")
        self.assertEqual(self.r2["hedgehog"]["version_overrides"], {})
        hhfab, = [a for a in self.r2["vendor_archives"] if a["name"] == "hhfab"]
        self.assertEqual(hhfab["version"], "0.51.4")
        self.assertEqual(
            hhfab["url"],
            "https://github.com/githedgehog/fabricator/releases/download/v0.51.4/hhfab-linux-amd64-v0.51.4.tar.gz")
        self.assertRegex(hhfab["archive_sha256"], r"^[0-9a-f]{64}$")
        self.assertRegex(hhfab["binary_sha256"], r"^[0-9a-f]{64}$")
        self.assertGreater(hhfab["binary_size"], 0)
        self.assertEqual(hhfab["member"], "hhfab-linux-amd64/hhfab")

    def test_manifest_binds_the_eslag_wiring_bytes(self):
        hedgehog = self.r2["hedgehog"]
        self.assertTrue(hedgehog["wiring_file"].endswith("/provision/course-wiring-eslag.yaml"))
        self.assertEqual(hedgehog["wiring_sha256"], sha(self.wiring))
        self.assertEqual(hedgehog["ipv4_ranges"], release("r1")["hedgehog"]["ipv4_ranges"])

    def test_r0_and_r1_inputs_are_unchanged(self):
        for name in ("r0", "r1"):
            hedgehog = release(name)["hedgehog"]
            self.assertTrue(hedgehog["wiring_file"].endswith("/provision/course-wiring.yaml"), name)
            self.assertEqual(hedgehog["wiring_sha256"], R1_WIRING_SHA, name)
        self.assertEqual(sha(PROVISION / "course-wiring.yaml"), R1_WIRING_SHA)
        self.assertEqual(release("r1")["hedgehog"]["fabric_version"], "0.96.4")

    def test_wiring_has_no_mclag_and_declares_default_fabric(self):
        self.assertNotIn("mclag", self.wiring.read_text().lower())
        fabric, = self.kinds("Fabric")
        self.assertEqual(fabric["metadata"]["name"], "default")
        self.assertEqual((fabric["spec"]["leafASNStart"], fabric["spec"]["leafASNEnd"]), (65101, 65533))
        self.assertEqual(fabric["spec"]["domains"]["default"]["spineASN"], 65100)

    def test_seven_switch_topology_and_eslag_groups(self):
        switches = {o["metadata"]["name"]: o["spec"] for o in self.kinds("Switch")}
        self.assertEqual(sorted(switches), [f"leaf-0{i}" for i in range(1, 6)] + ["spine-01", "spine-02"])
        groups = {o["metadata"]["name"] for o in self.kinds("SwitchGroup")}
        self.assertEqual(groups, {"empty", "eslag-1", "eslag-2"})
        expected = {"leaf-01": "eslag-2", "leaf-02": "eslag-2", "leaf-03": "eslag-1", "leaf-04": "eslag-1"}
        for name, group in expected.items():
            self.assertEqual(switches[name]["redundancy"], {"group": group, "type": "eslag"}, name)
            self.assertEqual(switches[name]["groups"], [group], name)
        self.assertEqual(switches["leaf-05"]["redundancy"], {})

    def test_connections_keep_course_ports_and_convert_only_the_mclag_pair(self):
        old = {o["metadata"]["name"]: o["spec"] for o in objects(PROVISION / "course-wiring.yaml")
               if o["kind"] == "Connection"}
        new = {o["metadata"]["name"]: o["spec"] for o in self.kinds("Connection")}
        renamed = {f"server-0{i}--mclag--leaf-01--leaf-02": f"server-0{i}--eslag--leaf-01--leaf-02"
                   for i in (1, 2)}
        gone = {"leaf-01--mclag-domain--leaf-02"}
        self.assertEqual(set(new), (set(old) - gone - set(renamed)) | set(renamed.values()))
        for name, spec in old.items():
            if name in gone:
                continue
            if name in renamed:
                self.assertEqual({"eslag": spec["mclag"]}, new[renamed[name]], name)
            else:
                self.assertEqual(spec, new[name], name)
        for spec in new.values():
            self.assertFalse({"mclag", "mclagDomain"} & set(spec))

    def test_ipv4_and_vlan_namespaces_match_the_course(self):
        old = {(o["kind"], o["metadata"]["name"]): o["spec"]
               for o in objects(PROVISION / "course-wiring.yaml")}
        for obj in self.objs:
            if obj["kind"] in ("VLANNamespace", "IPv4Namespace"):
                self.assertEqual(obj["spec"], old[(obj["kind"], obj["metadata"]["name"])])

    def test_pinned_hhfab_accepts_rendered_input_and_wiring(self):
        binary = os.environ.get("LABAPP_HHFAB_R2_BIN")
        if not binary:
            self.skipTest("Set LABAPP_HHFAB_R2_BIN to run pinned CLI validation")
        self.assertEqual(subprocess.check_output([binary, "--version"], text=True).strip(),
                         "hhfab version v0.51.4")
        template = (ROOT / "build/ansible/roles/vlab/templates/fab-input.yaml.j2").read_text()
        replacements = {
            "{{ vlab_credentials.join_token | to_json }}": json.dumps("test-join-token"),
            "{{ vlab_credentials.password_hash | to_json }}": json.dumps("$5$testsalt$test-only-hash"),
            "{{ vlab_public_key | to_json }}": json.dumps(
                "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGZha2V0ZXN0a2V5b25seW5vdHZhbGlk test@example"),
        }
        for marker, value in replacements.items():
            self.assertIn(marker, template)
            template = template.replace(marker, value)
        self.assertNotIn("{{", template)
        rendered = objects(self.wiring)
        for obj in rendered:
            if obj["kind"] == "IPv4Namespace" and obj["metadata"]["name"] == "default":
                obj["spec"]["subnets"] = self.r2["hedgehog"]["ipv4_ranges"]
        with tempfile.TemporaryDirectory(prefix="labapp-r2-cli-") as root:
            root = Path(root)
            work = root / "work"
            cache = root / "cache"
            work.mkdir()
            cache.mkdir()
            config = root / "fab-input.yaml"
            wiring = root / "wiring.yaml"
            config.write_text(template)
            wiring.write_text(yaml.safe_dump_all(rendered, sort_keys=False))
            for args in (
                ["init", "--workdir", str(work), "--cache-dir", str(cache),
                 "--config", str(config), "--wiring", str(wiring)],
                ["validate", "--workdir", str(work), "--cache-dir", str(cache),
                 "--hydrate-mode", "if-not-present"],
            ):
                result = subprocess.run([binary, *args], text=True, capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stdout[-1000:] + result.stderr[-1000:])


if __name__ == "__main__":
    unittest.main()
