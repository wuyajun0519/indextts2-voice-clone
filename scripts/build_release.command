#!/bin/zsh
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
BUILD_DIR="$ROOT_DIR/build/release"
DIST_DIR="$ROOT_DIR/dist"
APP_NAME="IndexTTS2 人声克隆"
VERSION="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$ROOT_DIR/macos/Info.plist")"
APP_DIR="$BUILD_DIR/$APP_NAME.app"
CONTENTS="$APP_DIR/Contents"
RUNTIME="$CONTENTS/Resources/runtime"

echo "[1/6] 清理旧构建"
/bin/rm -rf "$BUILD_DIR"
/bin/mkdir -p "$CONTENTS/MacOS" "$RUNTIME" "$DIST_DIR"

echo "[2/6] 复制公开运行文件"
/bin/cp "$ROOT_DIR/macos/Info.plist" "$CONTENTS/Info.plist"
/bin/cp "$ROOT_DIR/assets/AppIcon.icns" "$CONTENTS/Resources/AppIcon.icns"
/bin/cp "$ROOT_DIR/mac_web_app.py" "$RUNTIME/mac_web_app.py"
/bin/cp "$ROOT_DIR/indextts2_batch.py" "$RUNTIME/indextts2_batch.py"
/bin/cp "$ROOT_DIR/creator_paths.py" "$RUNTIME/creator_paths.py"
/bin/cp "$ROOT_DIR/multipart_form.py" "$RUNTIME/multipart_form.py"

echo "[3/6] 编译原生启动器"
SDK_PATH="$(xcrun --sdk macosx --show-sdk-path)"
HOST_ARCH="$(uname -m)"
RELEASE_BASENAME="IndexTTS2-Voice-Clone-v${VERSION}-macOS-${HOST_ARCH}"
xcrun swiftc -O \
  -parse-as-library \
  -sdk "$SDK_PATH" \
  -target "${HOST_ARCH}-apple-macosx10.15" \
  "$ROOT_DIR/macos/VoiceCloneLauncher.swift" \
  -o "$CONTENTS/MacOS/launcher"

echo "[4/6] 签名与校验"
/usr/bin/codesign --force --deep --sign - "$APP_DIR"
/usr/bin/codesign --verify --deep --strict "$APP_DIR"
/usr/bin/plutil -lint "$CONTENTS/Info.plist"

echo "[5/6] 生成 GitHub Release ZIP"
/bin/rm -f "$DIST_DIR/$RELEASE_BASENAME.zip"
/usr/bin/ditto -c -k --norsrc --keepParent \
  "$APP_DIR" "$DIST_DIR/$RELEASE_BASENAME.zip"

echo "[6/6] 生成 DMG"
DMG_STAGE="$BUILD_DIR/dmg"
/bin/mkdir -p "$DMG_STAGE"
/bin/cp -R "$APP_DIR" "$DMG_STAGE/$APP_NAME.app"
/bin/ln -s /Applications "$DMG_STAGE/Applications"
/bin/rm -f "$DIST_DIR/$RELEASE_BASENAME.dmg"
/usr/bin/hdiutil create \
  -volname "IndexTTS2 Voice Clone" \
  -srcfolder "$DMG_STAGE" \
  -ov -format UDZO \
  "$DIST_DIR/$RELEASE_BASENAME.dmg"

echo "完成："
echo "  $DIST_DIR/$RELEASE_BASENAME.zip"
echo "  $DIST_DIR/$RELEASE_BASENAME.dmg"
