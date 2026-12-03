#!/usr/bin/env bash
# Ubuntu 24.04 guest bootstrap, run as root by Packer. No registry content is read.
# Input: ANSIBLE_CORE_PACKAGE_VERSION, an exact Ubuntu apt package version.
set -euo pipefail

[[ $(id -u) == 0 ]]
[[ ${ANSIBLE_CORE_PACKAGE_VERSION:?exact ansible-core package version required} =~ ^[0-9][A-Za-z0-9.+:~-]+$ ]]
[[ $(findmnt -n -o FSTYPE --target /run) == tmpfs ]]
install -o root -g root -m 0700 /tmp/labapp-apt-build-report.sh /usr/local/sbin/labapp-apt-build-report
rm -- /tmp/labapp-apt-build-report.sh

export DEBIAN_FRONTEND=noninteractive
cloud-init status --wait
# Keep Ubuntu's catch-up upgrade from changing systemd or containerd while the
# VLAB is being assembled. Runtime masks disappear on reboot; seal removes them
# explicitly and verifies that both stock timers remain enabled for clones.
systemctl stop apt-daily.timer apt-daily-upgrade.timer
systemctl mask --runtime apt-daily.timer apt-daily-upgrade.timer
for attempt in {1..60}; do
  apt_daily_state=$(systemctl show --value -p ActiveState apt-daily.service)
  apt_upgrade_state=$(systemctl show --value -p ActiveState apt-daily-upgrade.service)
  if [[ $apt_daily_state =~ ^(inactive|failed)$ && \
        $apt_upgrade_state =~ ^(inactive|failed)$ ]]; then
    break
  fi
  if (( attempt == 60 )); then
    echo 'apt maintenance did not quiesce within five minutes' >&2
    exit 1
  fi
  sleep 5
done
printf 'LABAPP_APT_BUILD_HOLD=active\n'
apt-get update
apt-get install -y --no-install-recommends \
  "ansible-core=${ANSIBLE_CORE_PACKAGE_VERSION}" python3-apt ca-certificates

install -d -o ubuntu -g ubuntu -m 0700 /run/labapp-build-registry
install -o ubuntu -g ubuntu -m 0600 /dev/null /run/labapp-build-registry/config.json
install -d -o ubuntu -g ubuntu -m 0700 /opt/labapp/build-source

# Ansible-local needs an executable path rather than an embedded sudo command.
cat > /usr/local/sbin/labapp-build-ansible <<'WRAPPER'
#!/bin/sh
exec sudo -n /usr/bin/ansible-playbook "$@"
WRAPPER
chmod 0755 /usr/local/sbin/labapp-build-ansible
