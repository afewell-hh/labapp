# Native GCP image build

This template selects `build/releases/<release>.yaml`, provisions the guest
through `build/ansible/image.yml`, and captures a private candidate image.
Packer is the VM/image owner; guest Ansible owns software and configuration.
No image family is assigned and no production image is used as the base.

Use Packer **1.16.2**, googlecompute **1.2.9** and ansible **1.1.6**. The Packer
engine pin already exists in `build/packer-qemu/stage_tools.py`; this builder
does not execute that path. `packer init` resolves the exact declared plugins.
The runner also needs the Google Cloud CLI for IAP and an explicitly selected,
reviewed build identity. Guest provisioning executes locally on the VM; it
does not run Ansible with the controller's cloud credentials.

Keep provider values in a private caller-owned `.pkrvars.hcl` file outside the
source tree. Supply `project_id`, `zone`, `subnetwork`,
`vm_service_account_email`, `builder_service_account_email`, `iap_network_tag`, `source_image`, `build_id`
and `ghcr_config_file`. The source image is an
exact Ubuntu 24.04 amd64 image name from `ubuntu-os-cloud`, not a mutable family.
Guest Ansible defaults to Ubuntu's verified `ansible-core=2.16.3-0ubuntu2`;
override `ansible_core_package_version` only with a reviewed exact package pin.
These operational inputs must be retained with the release record.

## R2 (Hedgehog 26.05) source candidate

`build/releases/r2.yaml` is a private, unpromoted, source-only exploration: hhfab
v0.51.4 and Fabric v0.144.1 with `build/provision/course-wiring-eslag.yaml`. R0/R1
inputs and `course-wiring.yaml` are unchanged. It inherits R1's course revision and
artifacts, which are **not** compatible with 26.05 (the course teaches MCLAG on
leaf-01/02; 26.03 removed it). The wiring converts only that pair to ESLAG group
`eslag-2` and adds the `Fabric/default` object the 26.05 schema requires. No image
was built, and no course acceptance is claimed. Select it with `RELEASE=r2`; the
recipe needs no other change. Offline checks: `python3 -B -m unittest test_release_r2`
from this directory.

## One-command candidate build

`build-candidate.sh` wraps the commands below for a release change. It does not
alter the HCL or guest provisioning.

```sh
build/packer-gcp/build-candidate.sh RELEASE BUILD_ID SOURCE_COMMIT \
  /private/build.pkrvars.hcl /private/ghcr-config.json /private/records
```

What it does, in order, failing before any VM insertion when a step fails:

1. Requires `HEAD` to equal the full `SOURCE_COMMIT`, a clean tree with no
   untracked or ignored files under `build/`, and `build/releases/RELEASE.yaml`.
2. Requires absolute paths for the var file, GHCR config and record directory outside the source
   tree, the GHCR config to be a non-empty mode-0600 file you own, Packer 1.16.2,
   `gcloud`, `sudo`, `systemctl`, and `project_id`/`zone` as quoted strings in
   the var file. It also requires **noninteractive sudo** for
   `/usr/bin/systemd-run` (checked with `sudo -n /usr/bin/systemd-run --version`;
   a caller prerequisite, no linger needed) and `/dev/shm` to be tmpfs. The GHCR
   file's contents are never read by the script except to copy it, nor printed.
3. Copies the GHCR config into a private owned directory under `/dev/shm`
   (tmpfs, never `/tmp`, survives logout) and passes that copy as `ghcr_config_file` (overriding
   the var file). Only this copy is removed, by the runner on exit or by the
   cleanup unit if the runner vanishes; your original is untouched.
4. Runs `packer init` and `packer validate`.
5. Uses `gcloud compute ... list` to check that the VM and disk
   `labapp-build-RELEASE-BUILD_ID` and the image `labapp-candidate-RELEASE-BUILD_ID`
   do not exist anywhere in the project. A listing error (auth, permission,
   missing `gcloud`) is a failure, not a pass.
6. Arms cleanup: starts a transient **system** unit, the R1 launcher shape,
   `sudo -n /usr/bin/systemd-run --service-type=exec --property=User=<you>
   --property=Group=<you> --property=RuntimeMaxSec=9300`, named
   `labapp-cleanup-RELEASE-BUILD_ID` (not a child of your login session), with
   `--setenv=NAME=VALUE` for `PATH` and any set `CLOUDSDK_CONFIG`,
   `CLOUDSDK_ACTIVE_CONFIG_NAME`, `GOOGLE_APPLICATION_CREDENTIALS` (paths only), and
   verifies (`systemctl is-active`, ready marker) it is active and ready **before** Packer starts; failure to
   arm stops the run. Then runs `packer build -on-error=cleanup -parallel-builds=1`
   under `timeout --signal=INT --kill-after=5m 115m`. Cleanup owners:
   the runner's exit trap (any exit, INT, TERM, HUP; Packer gets a bounded grace),
   and the unit, which acts if the runner process disappears without disarming or
   7500 s after arming. Each removes the registry copy, then deletes only the
   exact-named VM then disk with `gcloud compute instances|disks delete` and
   verifies absence. The runner disarms the unit only after verified cleanup;
   otherwise the unit retries (5 attempts) after the runner is gone. If Packer
   exits before both resource IDs were observed, the unit stays armed through
   the original deadline plus 10 minutes so a delayed insertion can be removed.
   `RuntimeMaxSec` (deadline + 1800 s) bounds the unit's own life.
7. Binds identities. While the build runs the unit records each VM/disk's ID,
   creation time and zone on first sight. Deletion is **refused** (result
   `REFUSED:<reason>`, exit 3 or Packer's code) if the same-named resource is in a
   different zone, was created outside the run window (from just before the
   preflight until deadline + 10 min), or has an ID different from the bound one.
   On Packer success the candidate image's `sourceDiskId` must equal the bound disk
   ID and its creation time fall in the window; a missing or mismatched identity
   (including a disk never observed) is exit 4, never success.
8. Writes `RECORD_DIR/labapp-RELEASE-BUILD_ID.record` (commit, project, zone, VM,
   disk and image names, bound VM/disk IDs and creation times, image ID and source
   disk ID, Packer exit, cleanup results, runner exit; no credential content), plus
   the `.packer.log`. An existing record means the build ID was used; pick a new one.

Exit status is Packer's (130 if interrupted); 4 if Packer succeeded but the image
identity was not verified; 3 if only cleanup failed; 2 for a failed precondition.
It never deletes or modifies an image, never passes `-force` and never sets an
image family. It never creates firewall rules, NAT, service accounts or IAM. The
caller keeps responsibility for scoped builder/cleanup IAM (Compute list, describe
and delete on the exact VM and disk, used through the caller's active `gcloud`
auth; the unit runs as your user and receives the variables above with the
values from your environment), the IAP firewall rules and ADC.

Known limits: a same-name resource created inside the run window by someone else
between the preflight and Packer's insertion cannot be told from Packer's; the
fresh build ID makes that unlikely. GCE delete cannot be conditioned on an ID, so
a replacement between the identity check and the delete call remains a narrow
race. A host reboot, `systemctl stop` of the unit, or reaching
`RuntimeMaxSec` removes the independent owner; `/dev/shm` is lost at reboot too. IDs are bound by polling every 20 s, so a VM or disk that
lives under that long is not bound (a failed identity result, not a deletion).

`LABAPP_TEST_*` overrides (including the run root) are honored only when
`LABAPP_OFFLINE_FIXTURE` names a directory containing the fake `gcloud`, `packer`,
`sudo`, `systemd-run` and `systemctl` that resolve first on `PATH`; with any real tool, or with `LABAPP_TEST_*`
set and no fixture, the script exits 2 before doing anything.

Offline tests (fake `gcloud`/`packer`/`sudo`/systemd tools; the fake `systemd-run`
rejects `--user`, bare `--setenv=NAME` and missing R1 properties; no cloud, credentials or
real systemd; need a tmpfs `/dev/shm`): `python3 -B -m unittest test_build_candidate`
run from `build/packer-gcp`. They cover name collision, failed Packer exit, SIGTERM
and Packer-deadline cleanup, a SIGKILLed runner cleaned (resources and registry
copy) by the independent owner, the owner's deadline path, replaced, other-zone
and out-of-window resources being refused, image identity success/mismatch/missing,
arming failures, the test-override guard and the protected-image guarantees. They
do not prove real IAM, IAP, system-unit survival across logout, real sudoers, real Packer
behavior or an actual build; the first live proof is the next real release change.

Manual commands the script wraps:

After preparing and validating the build environment, from this directory:

```sh
packer init .
packer validate -var-file=/private/build.pkrvars.hcl -var release=r0 .
timeout --signal=INT --kill-after=5m 115m packer build \
  -on-error=cleanup -parallel-builds=1 \
  -var-file=/private/build.pkrvars.hcl -var release=r0 .
```

Never use `-force` to replace an existing candidate. Choose a fresh `build_id`;
VM and disk are named `labapp-build-<release>-<build_id>`, and the image is
`labapp-candidate-<release>-<build_id>`. Match IAM resource conditions and owned
cleanup to these prefixes, rather than broadening Compute permissions.

The guest uses the manifest's N2/Cascade Lake/nested-virtualization/300GB build
profile, a balanced persistent disk, IAP SSH and an ephemeral external IP for
package/registry egress. SSH still uses IAP. The builder's sole network tag must
have an IAP-range TCP22 allow rule and a higher-priority deny than all other
applicable ingress allows; an IAP allow alone does not override public default
SSH/RDP rules. In the checked default VPC, the proposed rules use priorities
900 (allow35.235.240.0/20 TCP22) and901 (deny all other IPv4 ingress), targeting
only `labapp-r0-builder`. Verify effective rules again before launch. This
template creates no NAT, firewall rules, service accounts or IAM grants. The caller
and Cloud CLI must have coherent authentication for both Packer's Compute
requests and the IAP tunnel. The VM identity needs no cloud administration;
the explicit OAuth scopes avoid the plugin's broad defaults. Googlecompute
v1.2.9 shares `scopes` with its impersonated API token, so `compute` is required
alongside `userinfo.email`; the guest's separate identity still has no project roles.
Packer uses standard Application Default Credentials to impersonate the
dedicated builder identity; CLI login alone does not establish ADC. The plugin
also passes that impersonation target to its local gcloud IAP subprocess.
The builder's permissions must allow candidate creation and deletion of only
its owned VMs/disks, with no permission to delete or modify existing images.

Prefer a dedicated short-lived classic PAT with only `read:packages`, supplied
through a caller-owned mode-0600 file or stdin. An explicitly owner-authorized
existing GitHub credential can also supply the initial build. Verify its identity,
package scope and access to every artifact selected by the pinned recipe before
creating a VM. Remove temporary credential copies after the run; revoke a
dedicated PAT, but preserve the owner's existing login when that was selected.
Supply the GHCR Docker config as a mode-0600 file outside all uploaded source.
Do not pass its contents in a Packer variable, command argument, metadata or
log. The file provisioner transfers it directly into the guest's verified
`/run` tmpfs, in an ubuntu-owned mode-0700 directory. hhfab can use
`DOCKER_CONFIG=/run/labapp-build-registry` during the fresh build. Resume must
not depend on that directory. The image playbook must scrub it in its failure
and success paths; the final Packer step also removes it before capture. An
error-cleanup provisioner attempts removal after failure while SSH is available.
Lost SSH is not evidence of scrubbing; failed provisioning never captures an image.
The source stage and temporary Ansible wrapper are removed after success.
Bootstrap runtime-masks Ubuntu's daily apt timers after cloud-init, waits for
any already-running apt maintenance to finish, and then installs the pinned
Ansible package. Seal removes the masks and verifies the timers remain enabled
for the student's next boot. Both failure and success logs include bounded apt
timer status, apt and unattended-upgrades history, and PID 1 re-execution lines.
The report helper is removed before capture.

The final SSH step stops installed Google guest agents without disabling them,
cleans cloud-init identity/logs, and removes builder authorized keys and host SSH
keys. The new VM regenerates host identity and access on boot. Nested VLAB SSH
keys and the student's merged kubeconfig are preserved. This is source intent;
native clone acceptance must verify the resulting image and resumed services.

The instance insertion sets a **7200-second maximum runtime and DELETE action**.
Bootstrap is capped at 10 minutes, Ansible at 100 minutes and final cleanup at
2 minutes. The command-level timeout allows graceful Packer cleanup before its
hard stop. Use one builder at a time within quota. The plugin deliberately sets
the boot disk's AutoDelete to false: it deletes the builder VM before creating
the image from that disk, then deletes the disk during normal cleanup. Do not
turn on boot-disk auto-delete. A deadline or runner failure can leave the disk,
so independent expiry cleanup must explicitly delete the exact owned disk as
well as any remaining VM. Verified terminal VM/disk absence is required before
starting the N1 clone within quota. Do not silently extend a failed build's clock or restart old
attempt budgets. A successful capture still needs clone boot, stop/start and
the release's approved course acceptance before promotion. The acceptance record
binds the baseline course revision and the finite errata copy's patch/hash; it
does not turn original-course failures into unchanged-course passes.

Source references: [googlecompute v1.2.9 configuration](https://github.com/hashicorp/packer-plugin-googlecompute/blob/v1.2.9/builder/googlecompute/config.go)
(including native runtime/DELETE fields), [Ansible Local](https://developer.hashicorp.com/packer/integrations/hashicorp/ansible/latest/components/provisioner/ansible-local),
and [its v1.1.6 upload/execution code](https://github.com/hashicorp/packer-plugin-ansible/blob/v1.1.6/provisioner/ansible-local/provisioner.go).
Template validation checks schema; it does not establish cloud IAM, IAP
stability, image sealing or course acceptance.

The `native-r0-source` CI job runs selected Ansible syntax checks and
`packer fmt`/`packer validate` with dummy local inputs and
no cloud identity. It never invokes `packer build`; candidate boot and course
evidence remain separate release checks.
