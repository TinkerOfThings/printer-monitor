#!/system/bin/sh
# Printer Monitor kiosk launcher + watchdog (Magisk service.d)
until [ "$(getprop sys.boot_completed)" = "1" ]; do sleep 2; done
sleep 6
while true; do
  if ! dumpsys activity activities 2>/dev/null | grep -q "mResumedActivity.*io.github.tinkerofthings.printermonitor"; then
    am start --user 0 -n io.github.tinkerofthings.printermonitor/.MainActivity >/dev/null 2>&1
  fi
  sleep 8
done
