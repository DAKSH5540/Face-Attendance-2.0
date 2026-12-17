# Desktop Application Icons (Placeholder Guide)

Place final brand icons in `desktop-app/packaging/assets/`:
- `icon.icns` — macOS app bundle icon (1024x1024 PNG converted via `iconutil`)
- `icon.ico` — Windows executable & Inno Setup installer icon (multi-size 16–256px)

`face_attendance.spec` and `windows_installer.iss` automatically use these files when present and fall back cleanly to OS default icons if omitted.
