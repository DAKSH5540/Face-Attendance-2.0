# Face Attendance Desktop — Distribution & Update Guide

## 1. Packaging Technology
- **PyInstaller (`6.11.1`)** via [`packaging/face_attendance.spec`](./packaging/face_attendance.spec) with `console=False` (launches without a terminal window).
- **Bundled runtime & assets**: Python runtime, `PySide6`, `opencv-python`, `dlib`, `face_recognition`, all 4 `face_recognition_models/models/*.dat` weights, `cryptography`, `keyring` (`macOS` / `Windows` backends), and `sqlite3`.

---

## 2. macOS Distribution (Apple Silicon `arm64`)
- **Build**: `pyinstaller --noconfirm --clean packaging/face_attendance.spec` followed by `bash packaging/build_macos_dmg.sh` → `dist/FaceAttendance-macOS-arm64.dmg`.
- **Permissions & Storage**:
  - `NSCameraUsageDescription` configured in `Info.plist` for macOS camera consent.
  - Device secrets and SQLite AES-256-GCM key remain in **macOS Keychain** (`keyring`).
  - Local encrypted SQLite database lives in `~/Library/Application Support/FaceAttendance/face_attendance_local.db`.
- **Code Signing & Notarization (Required before Gatekeeper distribution)**:
  - Current local builds are **unsigned** unless Developer ID certificates are supplied:
    ```bash
    codesign --deep --force --options runtime --sign "Developer ID Application: <Org>" dist/FaceAttendance.app
    xcrun notarytool submit dist/FaceAttendance-macOS-arm64.dmg --apple-id <id> --team-id <team> --password <app-pw> --wait
    xcrun stapler staple dist/FaceAttendance-macOS-arm64.dmg
    ```

---

## 3. Windows Distribution (Windows 11 `x64`)
- **Build**: Run `.github/workflows/desktop-windows.yml` on `windows-latest` (`x64`) with CMake + MSVC + Inno Setup 6 (`iscc packaging\windows_installer.iss`) → `dist/FaceAttendance-Setup-win64.exe`.
- **Runtime prerequisites**:
  - `dlib` and Qt6 require the **Microsoft Visual C++ 2015–2022 Redistributable (x64)** on target machines.
  - Device secrets and SQLite AES-256-GCM key use **Windows Credential Manager** via `keyring`.
  - Local encrypted SQLite database lives in `%LOCALAPPDATA%\FaceAttendance\face_attendance_local.db`.
- **Installer features**: Start Menu shortcut, optional Desktop shortcut, standard Windows uninstaller, and Authenticode signing (`signtool.exe`) recommended before distribution.

---

## 4. First-Run Experience
1. Staff launch **Face Attendance** from `/Applications` (macOS) or Start Menu (Windows) with no terminal window.
2. **Server URL**: Configurable via `FACE_ATTENDANCE_API_URL` environment variable (defaults to `http://127.0.0.1:8000/api/v1`). No secrets or credentials are embedded in the installer.
3. **Device Enrollment**: Operator opens **Device Setup**, enters the institute slug, one-time enrollment code (from the Institute Web Dashboard), and device identifier, then waits for `INSTITUTE_ADMIN` approval before provisioning the secret.
4. **Camera Access**: If OS camera permission is denied, `CameraService` surfaces a clear error message in the UI without crashing.

---

## 5. Safe Application Update Strategy
- **Data & Credential Preservation**:
  - Installers only replace application binaries (`FaceAttendance.app` or `{app}\FaceAttendance\`).
  - User data directories (`~/Library/Application Support/FaceAttendance` and `%LOCALAPPDATA%\FaceAttendance`) and OS Keychain / Credential Manager entries are **never** touched or deleted during upgrades or uninstallation.
- **Interrupted Upgrades & Schema Compatibility**:
  - `LocalDatabase.initialize()` runs idempotent, `BEGIN IMMEDIATE` transactional migrations on startup (such as `attendance_queue` `local_seq` migration), so pending offline attendance records survive upgrades and interrupted runs roll back cleanly.
  - Major API changes are gated via additive backend schema evolution and `/device/me` compatibility checks.
