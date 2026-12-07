#!/bin/bash
set -eu
cd "$(dirname "$0")/.."
APP="${PM_BUILD_APP:-$PWD/dist/PowerMaster II Display.app}"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources" /tmp/powermaster-swift-cache
swiftc -target arm64-apple-macos12.0 -module-cache-path /tmp/powermaster-swift-cache -O Sources/App.swift Sources/WindowPlacement.swift -framework Cocoa -framework WebKit -o "$APP/Contents/MacOS/PowerMasterIIDisplay"
BUILD_PYTHON="${PM_BUILD_PYTHON:-/tmp/om3501a-release-env/bin/python}"
"$BUILD_PYTHON" -c 'import truststore' || {
  printf '%s\n' 'Install truststore (tested with 0.10.5) into PM_BUILD_PYTHON before building.' >&2
  exit 1
}
PYINSTALLER_CONFIG_DIR=/tmp/powermaster-pyinstaller "$BUILD_PYTHON" -m PyInstaller --noconfirm --onedir --name meter-reader --distpath /tmp/powermaster-frozen --workpath /tmp/powermaster-freeze-work --specpath /tmp/powermaster-freeze-spec --add-data "$PWD/Sources/powermaster_ui.html:." --add-data "$PWD/Sources/display.js:." Sources/powermaster_web.py
# Remove stale source-only resources from older builds.
find "$APP/Contents/Resources" -maxdepth 1 -type f \( -name '*.py' -o -name '*.html' \) -delete
ditto /tmp/powermaster-frozen/meter-reader "$APP/Contents/Resources/meter-reader"
cp Assets/AppIcon.icns "$APP/Contents/Resources/AppIcon.icns"
/usr/bin/python3 - "$APP" <<'PY'
import plistlib,sys
from pathlib import Path
p=Path(sys.argv[1])/'Contents'/'Info.plist'
p.write_bytes(plistlib.dumps(dict(CFBundleIdentifier='com.grmi64.PowerMasterIIDisplay',CFBundleName='PowerMaster II Display',CFBundleDisplayName='PowerMaster II Display',CFBundleExecutable='PowerMasterIIDisplay',CFBundlePackageType='APPL',CFBundleShortVersionString='0.5.7',CFBundleVersion='20',CFBundleIconFile='AppIcon.icns',LSMinimumSystemVersion='12.0',NSHighResolutionCapable=True,NSPrincipalClass='NSApplication',NSLocalNetworkUsageDescription='Find and connect to Station Bridge on your local network.',NSBonjourServices=['_dxcsb._tcp'])))
PY
mkdir -p "$APP/Contents/Resources/ThirdParty"
cp ThirdParty/* "$APP/Contents/Resources/ThirdParty/"
codesign --force --deep --sign - "$APP"
echo "$APP"
