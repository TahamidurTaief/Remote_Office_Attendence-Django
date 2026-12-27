#!/bin/bash
# Runs the tests on the emulator that GitHub started (.github/workflows/android-apk.yml).
set -e
cd "$(dirname "$0")/../../../.."
api=$(adb shell getprop ro.build.version.sdk | tr -d '\r')
booted() { adb wait-for-device; until [ "$(adb shell getprop sys.boot_completed 2>/dev/null | tr -d '\r')" = 1 ]; do sleep 2; done; adb shell pm path android > /dev/null; }

if [ "$api" = 29 ]; then
  # The picture of Android 10 has WebView 74 from 2019 and no Play Store. Phones got newer ones since; this one is 129, still without safe areas.
  curl -fsSL -o /tmp/webview.zip https://commondatastorage.googleapis.com/chromium-browser-snapshots/AndroidDesktop_x64/1333730/chrome-android-desktop.zip
  unzip -oqj /tmp/webview.zip '*/SystemWebView.apk' -d /tmp
  adb root; sleep 3; adb wait-for-device
  adb shell avbctl disable-verification || true
  adb disable-verity || true
  adb reboot; sleep 5; booted
  adb root; sleep 3; adb wait-for-device; adb remount
  old=$(adb shell pm path com.android.webview | head -1 | tr -d '\r' | sed 's/^package://')
  adb shell rm -rf "$(dirname "$old")"
  adb reboot; sleep 5; booted
  adb install -r -d /tmp/SystemWebView.apk
  adb shell cmd webviewupdate set-webview-implementation com.android.webview
fi
adb shell dumpsys webviewupdate | grep -i "current webview package" || true

app/src/androidTest/server/serve.sh > /tmp/server.log 2>&1 &
for _ in $(seq 90); do curl -fso /dev/null http://localhost:8000/login/ && break; sleep 1; done
curl -fso /dev/null http://localhost:8000/login/ || { tail -20 /tmp/server.log; echo "::error::The test server did not start: $(tail -1 /tmp/server.log)"; exit 1; }
adb reverse tcp:8000 tcp:8000
adb shell settings put secure location_mode 3
(while true; do adb emu geo fix 90.4125 23.8103 > /dev/null 2>&1; sleep 1; done) &
place=$!

result=0
./gradlew connectedDebugAndroidTest || result=$?
kill $place || true
mkdir -p emulator-report
adb pull /data/local/tmp emulator-report/ > /dev/null 2>&1 || true
adb logcat -d -t 4000 > emulator-report/logcat.txt || true
cp /tmp/server.log emulator-report/ || true
python3 app/src/androidTest/server/report.py "$api"
exit $result
