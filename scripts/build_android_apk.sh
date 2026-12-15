#!/usr/bin/env bash
set -euo pipefail

ROOT="/home/xp/ai-corp/hq"
APP_DIR="$ROOT/android-app"
REL_DIR="$ROOT/data/releases"
SDK_DIR="/home/xp/ai-corp/tools/android-sdk"
GRADLE_DIR="/home/xp/ai-corp/tools/gradle-8.7"
VERSION="1.0.4"

mkdir -p "$APP_DIR/app/src/main/res/raw" "$REL_DIR"

# Embed the Agora IPv6 Root CA right into APK raw resources
cp "$ROOT/data/agora-root-ca.crt" "$APP_DIR/app/src/main/res/raw/agora_root_ca.crt"

# Generate persistent release keystore once (so future versions upgrade in-place!)
KS_PATH="$REL_DIR/agora-release.jks"
KS_PASS_FILE="$REL_DIR/keystore.pass"
if [[ ! -f "$KS_PATH" ]]; then
  python3 -c "import secrets; open('$KS_PASS_FILE', 'w').write(secrets.token_urlsafe(24))"
  chmod 600 "$KS_PASS_FILE"
  KS_PASS="$(cat "$KS_PASS_FILE")"
  keytool -genkeypair -v \
    -keystore "$KS_PATH" \
    -storepass "$KS_PASS" \
    -keypass "$KS_PASS" \
    -alias agora \
    -keyalg RSA -keysize 2048 -validity 9125 \
    -dname "CN=Agora AI Corp, O=AI Corp, L=Beijing, C=CN" >/dev/null 2>&1
  chmod 600 "$KS_PATH"
fi

# Download Gradle 8.7 once if missing
if [[ ! -x "$GRADLE_DIR/bin/gradle" ]]; then
  HTTPS_PROXY=http://127.0.0.1:7890 HTTP_PROXY=http://127.0.0.1:7890 python3 -c "
import urllib.request, zipfile, io, os
url = 'https://services.gradle.org/distributions/gradle-8.7-bin.zip'
print('Downloading Gradle 8.7...')
data = urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'}), timeout=180).read()
with zipfile.ZipFile(io.BytesIO(data)) as zf:
    zf.extractall('/home/xp/ai-corp/tools')
os.chmod('/home/xp/ai-corp/tools/gradle-8.7/bin/gradle', 0o755)
print('Gradle 8.7 ready.')
"
fi

export ANDROID_HOME="$SDK_DIR"
export ANDROID_SDK_ROOT="$SDK_DIR"
export AGORA_KEYSTORE_PATH="$KS_PATH"
export AGORA_KEYSTORE_PASS="$(cat "$KS_PASS_FILE")"

cd "$APP_DIR"
"$GRADLE_DIR/bin/gradle" assembleRelease --no-daemon

APK_SRC="$APP_DIR/app/build/outputs/apk/release/app-release.apk"
APK_DST="$REL_DIR/Agora-latest.apk"
cp "$APK_SRC" "$APK_DST"

# Verify APK signature with Android build-tools apksigner
"$SDK_DIR/build-tools/34.0.0/apksigner" verify --verbose "$APK_DST" | head -n 6

SHA="$(sha256sum "$APK_DST" | awk '{print $1}')"
SIZE="$(stat -c%s "$APK_DST")"
python3 - <<PY
import json, time
meta = {
    "version": "v$VERSION",
    "filename": "Agora-v$VERSION.apk",
    "sha256": "$SHA",
    "size": $SIZE,
    "updated_at": time.time(),
    "notes": "返回键修复（子页面返回主页面，主页面点返回退回桌面不杀进程）、对话底部秒进与分段懒加载历史、长对话自动上下文管理、内置 IPv6 根证书与端内 OTA。"
}
open("$REL_DIR/release.json", "w", encoding="utf-8").write(json.dumps(meta, ensure_ascii=False, indent=2))
print("PUBLISHED:", meta["filename"], f"{meta['size']/1024/1024:.2f} MB", "sha256=" + meta["sha256"][:16])
PY
