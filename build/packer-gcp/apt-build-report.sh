#!/usr/bin/env bash
# Bounded, read-only apt/systemd evidence for private Packer logs.
set +e
echo 'LABAPP_APT_REPORT_BEGIN'
for unit in apt-daily.timer apt-daily-upgrade.timer apt-daily.service apt-daily-upgrade.service unattended-upgrades.service; do
  echo "LABAPP_APT_UNIT=$unit"
  /usr/bin/timeout 5s /usr/bin/systemctl show "$unit" --no-pager \
    --property=ActiveState,SubState,Result,UnitFileState,LastTriggerUSec,NextElapseUSecRealtime,ExecMainStartTimestamp,ExecMainExitTimestamp \
    2>/dev/null
done
echo 'LABAPP_APT_JOURNAL'
/usr/bin/timeout 10s /usr/bin/journalctl -b --no-pager --output=short-iso \
  -u apt-daily.service -u apt-daily-upgrade.service -u unattended-upgrades.service \
  2>/dev/null | /usr/bin/tail -n 120 | /usr/bin/sed -E 's/[A-Za-z0-9_+\/=-]{80,}/[redacted]/g'
echo 'LABAPP_SYSTEMD_REEXEC'
/usr/bin/timeout 10s /usr/bin/journalctl -b _PID=1 --no-pager --output=short-iso 2>/dev/null \
  | /usr/bin/grep -Ei 'reexec|re-exec|reexecut|re-execut|reloading|daemon-reload' \
  | /usr/bin/tail -n 40
for logfile in /var/log/apt/history.log /var/log/apt/term.log \
  /var/log/unattended-upgrades/unattended-upgrades.log \
  /var/log/unattended-upgrades/unattended-upgrades-dpkg.log; do
  echo "LABAPP_APT_LOG=$logfile"
  if [[ -f $logfile ]]; then
    /usr/bin/timeout 5s /usr/bin/tail -n 120 -- "$logfile" \
      | /usr/bin/sed -E 's/[A-Za-z0-9_+\/=-]{80,}/[redacted]/g'
  else
    echo 'absent'
  fi
done
echo 'LABAPP_APT_REPORT_END'
