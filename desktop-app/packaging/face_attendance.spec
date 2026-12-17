# -*- mode: python ; coding: utf-8 -*-
"""Cross-platform PyInstaller spec for Face Attendance Desktop (macOS arm64 & Windows x64)."""

import sys
from pathlib import Path
from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules

ROOT_DIR = Path(SPECPATH).resolve().parent
ASSETS_DIR = Path(SPECPATH).resolve() / "assets"

datas = []
binaries = []
hiddenimports = [
    "keyring.backends.macOS",
    "keyring.backends.Windows",
    "sqlite3",
    "pkg_resources",
]

# Bundle dlib / face_recognition_models .dat weights
datas += collect_data_files("face_recognition_models")

for pkg in ("cv2", "face_recognition", "dlib", "cryptography", "keyring"):
    pkg_datas, pkg_bins, pkg_hidden = collect_all(pkg)
    datas += pkg_datas
    binaries += pkg_bins
    hiddenimports += pkg_hidden

hiddenimports += collect_submodules("services")
hiddenimports += collect_submodules("ui")
hiddenimports += collect_submodules("api")
hiddenimports += collect_submodules("controllers")
hiddenimports += collect_submodules("core")

icon_path = None
if sys.platform == "darwin" and (ASSETS_DIR / "icon.icns").exists():
    icon_path = str(ASSETS_DIR / "icon.icns")
elif sys.platform == "win32" and (ASSETS_DIR / "icon.ico").exists():
    icon_path = str(ASSETS_DIR / "icon.ico")

a = Analysis(
    [str(ROOT_DIR / "main.py")],
    pathex=[str(ROOT_DIR)],
    binaries=binaries,
    datas=datas,
    hiddenimports=list(set(hiddenimports)),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "unittest", "tkinter"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="FaceAttendance",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,  # Launch without terminal window
    target_arch="arm64" if sys.platform == "darwin" else None,
    icon=icon_path,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="FaceAttendance",
)

if sys.platform == "darwin":
    app = BUNDLE(
        coll,
        name="FaceAttendance.app",
        icon=icon_path,
        bundle_identifier="com.faceattendance.desktop",
        info_plist={
            "CFBundleDisplayName": "Face Attendance",
            "CFBundleShortVersionString": "1.0.0",
            "CFBundleVersion": "1.0.0",
            "LSMinimumSystemVersion": "12.0",
            "NSHighResolutionCapable": True,
            "NSCameraUsageDescription": (
                "Face Attendance requires camera access to capture student faces "
                "for attendance recognition and face registration."
            ),
        },
    )
