#!/usr/bin/env bash
# Play-Recoder — macOS(.app + .dmg) 로컬 빌드 스크립트 (Apple Silicon 맥에서 실행)
#
#   ./scripts/build_macos.sh              # 빌드 + ad-hoc 서명 + dmg + zip
#   DOWNLOAD_FFMPEG=1 ./scripts/build_macos.sh   # 일반 ffmpeg(arm64 정적)도 앱 안에 넣기
#
# 결과: dist/Play-Recoder.app
#       dist/Play-Recoder-<버전>-macOS-arm64.dmg
#       dist/Play-Recoder-macos-arm64.zip            (앱 내 자동 업데이트용)
#
# 주의: 덱링크 입출력(--enable-decklink --enable-nonfree)은 재배포할 수 없어
#       앱에 넣지 않는다. 사용자는 별도로 Homebrew ffmpeg-dl(/opt/homebrew/bin 등)
#       또는 직접 빌드한 덱링크 ffmpeg 를 두고, 앱 설정의 'ffmpeg 경로'로 지정한다.
set -euo pipefail
cd "$(dirname "$0")/.."

APP_NAME="Play-Recoder"
FFMPEG_STATIC_TAG="${FFMPEG_STATIC_TAG:-b6.1.1}"

if [ "$(uname -s)" != "Darwin" ]; then
  echo "이 스크립트는 macOS(Apple Silicon)에서만 실행됩니다." >&2
  exit 1
fi

VERSION="${PLAYRECODER_VERSION:-$(python3 - <<'PY'
import re, pathlib
s = pathlib.Path("server.py").read_text(encoding="utf-8")
m = re.search(r'APP_VERSION = os\.environ\.get\("PLAYRECODER_VERSION", "([^"]+)"\)', s)
print((m.group(1) if m else "0.0.0").lstrip("v"))
PY
)}"
export PLAYRECODER_VERSION="$VERSION"
echo "== Play-Recoder v$VERSION macOS 빌드 =="

python3 -m pip install --quiet --upgrade pyinstaller

if [ "${DOWNLOAD_FFMPEG:-0}" = "1" ]; then
  mkdir -p tools/ffmpeg
  for t in ffmpeg ffprobe; do
    if [ ! -x "tools/ffmpeg/$t" ]; then
      url="https://github.com/eugeneware/ffmpeg-static/releases/download/${FFMPEG_STATIC_TAG}/${t}-darwin-arm64.gz"
      echo "내려받기: $url"
      curl -L --fail --retry 3 --retry-delay 3 -o "tools/ffmpeg/${t}.gz" "$url"
      gunzip -f "tools/ffmpeg/${t}.gz"
      chmod +x "tools/ffmpeg/${t}"
    fi
  done
fi

# --- 아이콘(.icns) ---
if [ -f icon.png ]; then
  rm -rf .icon.iconset && mkdir .icon.iconset
  for s in 16 32 64 128 256 512 1024; do
    sips -z "$s" "$s" icon.png --out ".icon.iconset/icon_${s}x${s}.png" >/dev/null
  done
  cp .icon.iconset/icon_32x32.png   .icon.iconset/icon_16x16@2x.png
  cp .icon.iconset/icon_64x64.png   .icon.iconset/icon_32x32@2x.png
  cp .icon.iconset/icon_256x256.png .icon.iconset/icon_128x128@2x.png
  cp .icon.iconset/icon_512x512.png .icon.iconset/icon_256x256@2x.png
  cp .icon.iconset/icon_1024x1024.png .icon.iconset/icon_512x512@2x.png
  iconutil -c icns .icon.iconset -o Play-Recoder.icns
  rm -rf .icon.iconset
fi

# --- .app 빌드 ---
rm -rf build dist
python3 -m PyInstaller --noconfirm --clean Play-Recoder-mac.spec

APP="dist/${APP_NAME}.app"
[ -d "$APP" ] || { echo "앱 꾸러미가 없습니다"; ls -la dist; exit 1; }
codesign --force --deep --sign - "$APP"
codesign --verify --deep --strict --verbose=2 "$APP"

# --- 실행 확인 (창 없이) ---
"$APP/Contents/MacOS/${APP_NAME}" --version
"$APP/Contents/MacOS/${APP_NAME}" --self-check

# --- .dmg / 업데이트용 zip ---
STAGE="$(mktemp -d)"
cp -R "$APP" "$STAGE/"
ln -s /Applications "$STAGE/Applications"
DMG="dist/${APP_NAME}-${VERSION}-macOS-arm64.dmg"
rm -f "$DMG"
hdiutil create -volname "$APP_NAME" -srcfolder "$STAGE" -ov -format UDZO "$DMG"
hdiutil verify "$DMG"
rm -rf "$STAGE"

ZIP="dist/${APP_NAME}-macos-arm64.zip"
rm -f "$ZIP"
ditto -c -k --sequesterRsrc --keepParent "$APP" "$ZIP"
shasum -a 256 "$DMG" "$ZIP" | tee dist/SHA256SUMS.txt

echo "완료:"
echo "  $APP"
echo "  $DMG"
echo "  $ZIP"
