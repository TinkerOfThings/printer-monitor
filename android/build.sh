#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Build the kiosk app without Gradle: aapt2 + javac + d8 + apksigner.
#   BUILD_TOOLS   folder with aapt2, d8, zipalign and apksigner
#   ANDROID_JAR   android.jar of the platform to build against
#   KEYSTORE, KEY_ALIAS, KS_PASS   your own signing key (the password is read from the environment)
set -euo pipefail
: "${BUILD_TOOLS:?}" "${ANDROID_JAR:?}" "${KEYSTORE:?}" "${KEY_ALIAS:?}" "${KS_PASS:?}"
export KS_PASS
cd "$(cd "$(dirname "$0")" && pwd)"
rm -rf ./build
mkdir -p build/gen build/classes

"$BUILD_TOOLS/aapt2" compile --dir res -o build/res.zip
"$BUILD_TOOLS/aapt2" link -o build/app.apk -I "$ANDROID_JAR" --manifest AndroidManifest.xml \
  --java build/gen --min-sdk-version 26 --target-sdk-version 37 build/res.zip
find src build/gen -name '*.java' -print0 \
  | xargs -0 javac -source 8 -target 8 -classpath "$ANDROID_JAR" -d build/classes
find build/classes -name '*.class' -print0 \
  | xargs -0 "$BUILD_TOOLS/d8" --release --min-api 26 --lib "$ANDROID_JAR" --output build
python3 -c "import zipfile; zipfile.ZipFile('build/app.apk', 'a', zipfile.ZIP_DEFLATED).write('build/classes.dex', 'classes.dex')"
"$BUILD_TOOLS/zipalign" -p -f 4 build/app.apk build/aligned.apk
"$BUILD_TOOLS/apksigner" sign --ks "$KEYSTORE" --ks-key-alias "$KEY_ALIAS" \
  --ks-pass env:KS_PASS --out build/printer-monitor.apk build/aligned.apk
"$BUILD_TOOLS/apksigner" verify build/printer-monitor.apk
echo "built android/build/printer-monitor.apk"
