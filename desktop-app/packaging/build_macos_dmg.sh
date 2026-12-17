#!/usr/bin/env bash
set -euo pipefail

# Build an unsigned macOS Apple Silicon (arm64) DMG from dist/FaceAttendance.app.
# Code signing and Apple notarization require a Developer ID Application certificate
# and notarytool credentials configured in CI or an authorized release machine.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DESKTOP_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
APP_PATH="${DESKTOP_DIR}/dist/FaceAttendance.app"
DMG_OUT="${DESKTOP_DIR}/dist/FaceAttendance-macOS-arm64.dmg"

if [[ ! -d "${APP_PATH}" ]]; then
  echo "ERROR: ${APP_PATH} not found. Run PyInstaller first." >&2
  exit 1
fi

STAGING_DIR="$(mktemp -d)"
cleanup() {
  rm -rf "${STAGING_DIR}"
}
trap cleanup EXIT

cp -R "${APP_PATH}" "${STAGING_DIR}/FaceAttendance.app"
ln -s /Applications "${STAGING_DIR}/Applications"

rm -f "${DMG_OUT}"
hdiutil create \
  -volname "Face Attendance" \
  -srcfolder "${STAGING_DIR}" \
  -ov \
  -format UDZO \
  "${DMG_OUT}"

echo "Created DMG: ${DMG_OUT}"
