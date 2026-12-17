import sys
from dataclasses import dataclass

from config import BASE_URL
from PySide6.QtWidgets import QApplication, QMessageBox
from services.attendance_reconciliation_service import AttendanceReconciliationService
from services.attendance_sync_service import AttendanceSyncService
from services.camera_service import CameraService
from services.credential_store import (
    CredentialStoreError,
    OSCredentialStore,
)
from services.device_auth_service import DeviceAuthService
from services.device_coordinator import DeviceCoordinator
from services.device_enrollment_service import DeviceEnrollmentService
from services.embedding_sync_service import EmbeddingSyncService
from services.local_db import LocalDatabase, get_default_app_data_dir
from services.local_recognition_service import LocalRecognitionService
from services.student_metadata_sync_service import StudentMetadataSyncService
from ui.main_window import MainWindow

_KEY_SCOPE_INSTITUTE = "_local_db"
_KEY_SCOPE_DEVICE = "encryption_key"


@dataclass
class DesktopServices:
    credential_store: OSCredentialStore
    local_db: LocalDatabase
    auth_service: DeviceAuthService
    embedding_sync_service: EmbeddingSyncService
    attendance_sync_service: AttendanceSyncService
    recognition_service: LocalRecognitionService
    camera_service: CameraService
    student_metadata_sync_service: StudentMetadataSyncService
    reconciliation_service: AttendanceReconciliationService
    coordinator: DeviceCoordinator
    enrollment_service: DeviceEnrollmentService


def build_desktop_services(*, base_url: str = BASE_URL) -> DesktopServices:
    """Composition root for desktop services without opening the camera or blocking on HTTP."""
    credential_store = OSCredentialStore()
    data_dir = get_default_app_data_dir()
    db_path = data_dir / "face_attendance_local.db"
    db_key = credential_store.get_or_create_db_key(_KEY_SCOPE_INSTITUTE, _KEY_SCOPE_DEVICE)

    local_db = LocalDatabase(db_path=db_path, encryption_key=db_key)
    local_db.initialize()

    auth_service = DeviceAuthService(
        local_db=local_db,
        credential_store=credential_store,
        base_url=base_url,
    )
    embedding_sync_service = EmbeddingSyncService(
        local_db=local_db,
        auth_service=auth_service,
        base_url=base_url,
    )
    attendance_sync_service = AttendanceSyncService(
        local_db=local_db,
        auth_service=auth_service,
        base_url=base_url,
    )
    recognition_service = LocalRecognitionService(local_db=local_db)
    camera_service = CameraService()
    student_metadata_sync_service = StudentMetadataSyncService(
        local_db=local_db,
        auth_service=auth_service,
        base_url=base_url,
    )
    reconciliation_service = AttendanceReconciliationService(
        local_db=local_db,
        auth_service=auth_service,
        base_url=base_url,
    )

    coordinator = DeviceCoordinator(
        local_db=local_db,
        auth_service=auth_service,
        embedding_sync_service=embedding_sync_service,
        attendance_sync_service=attendance_sync_service,
        recognition_service=recognition_service,
        camera_service=camera_service,
        student_metadata_sync_service=student_metadata_sync_service,
        reconciliation_service=reconciliation_service,
    )
    enrollment_service = DeviceEnrollmentService(
        local_db=local_db,
        credential_store=credential_store,
        base_url=base_url,
        auth_service=auth_service,
        recognition_service=recognition_service,
        coordinator=coordinator,
    )

    return DesktopServices(
        credential_store=credential_store,
        local_db=local_db,
        auth_service=auth_service,
        embedding_sync_service=embedding_sync_service,
        attendance_sync_service=attendance_sync_service,
        recognition_service=recognition_service,
        camera_service=camera_service,
        student_metadata_sync_service=student_metadata_sync_service,
        reconciliation_service=reconciliation_service,
        coordinator=coordinator,
        enrollment_service=enrollment_service,
    )


def main() -> None:
    app = QApplication(sys.argv)
    try:
        services = build_desktop_services()
    except CredentialStoreError as exc:
        QMessageBox.critical(
            None,
            "Credential Store Unavailable",
            f"Unable to initialize secure OS credential storage:\n{exc}",
        )
        sys.exit(1)
    except Exception as exc:
        QMessageBox.critical(
            None,
            "Startup Error",
            f"Unable to initialize local desktop services:\n{exc}",
        )
        sys.exit(1)

    window = MainWindow(
        coordinator=services.coordinator,
        enrollment_service=services.enrollment_service,
        local_db=services.local_db,
    )
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
