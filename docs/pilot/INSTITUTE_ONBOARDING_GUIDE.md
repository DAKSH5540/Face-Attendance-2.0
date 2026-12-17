# Institute Onboarding & Student Enrollment Guide

## Part A — Institute Onboarding Workflow

1. **Create / Approve Institute**:
   - Institute registers via `POST /api/v1/auth/register-institute` (or is seeded/approved) and verifies email if `requires_email_verification` is enabled.
   - Platform Super Admin signs into `/platform/approvals`, inspects application details, and clicks **Approve** (`POST /api/v1/platform/institutes/{id}/approve`).
2. **Institute Admin Access**:
   - Institute Admin signs in at `/login` (selecting the institute if multiple memberships exist) and lands on `/dashboard`.
3. **Institute Details**:
   - Institute name, slug, email, phone, address, and `timezone` are configured at registration. *(Note: no self-service institute-profile edit UI exists yet.)*
4. **Create Classes & Sections**:
   - Admin opens `/classes` in the Web Dashboard and creates all classes (`POST /api/v1/classes`) and sections (`POST /api/v1/sections`). *(Note: editing/renaming classes or sections after creation is not supported by the current backend API.)*
5. **Enter Student Records (3,000–5,000 Students)**:
   - **Unsupported gap**: There is currently **no bulk CSV import** endpoint or UI. For 3,000–5,000 students, either enter students via `/students` (Web) / `StudentsPage` (Desktop) or run an authorized one-time API import script calling `POST /api/v1/students` with the admin's tenant token.
   - **Required fields**: `name`, `roll_number` (unique per institute; duplicates return `409 Conflict`), `class_id`, `section_id`.
6. **Enroll & Approve Attendance Device**:
   - Admin opens `/devices` in the Web Dashboard and generates a 15-minute **One-Time Enrollment Code**.
   - Operator installs the signed desktop app on the kiosk, opens **Device Setup**, enters `institute_slug`, `enrollment_code`, `device_identifier`, and `device_name`, and submits.
   - Admin clicks **Approve** on `/devices` and provisions the one-time `device_secret` on the kiosk (`DeviceSetupPage` stores it in OS Keychain / Windows Credential Manager).
7. **Configure Camera & Kiosk**:
   - Set `FACE_ATTENDANCE_API_URL` if pointing to a remote server, grant OS camera permission, and run **Connect & Sync** on **Device Sync & Status** to download encrypted `dlib-128d` embeddings and student metadata.
8. **Begin Face Registration**:
   - Admin signs in on the desktop **Face Registration** page and registers students.

---

## Part B — Student Face Enrollment Procedure (3,000–5,000 Students)

- **Workflow**: Select student on `StudentsPage` → click **Register Face** → `FaceRegistrationPage` captures **5 valid single-face frames** (`FaceRegistrationCaptureWorker`), computes the element-wise mean 128-d embedding, and uploads via `POST /api/v1/students/{id}/register-face`.
- **Quality & Failure Handling**:
  - `NO_FACE` or `MULTIPLE_FACES` frames are rejected automatically with live feedback; only 1-face frames advance the `0/5 → 5/5` counter.
  - Poor lighting, blur, or extreme angles should be corrected on the spot before continuing.
  - **Re-registration**: Use the same **Face Registration** flow on an already-registered student (`POST /api/v1/students/{id}/register-face` replaces the active embedding and emits an `UPSERT` sync change for kiosks).
- **Duplicate Validation**: `roll_number` uniqueness is enforced server-side per institute (`409 Conflict`).
- **Privacy & Consent**: Capture only after the institute's written consent/notice process is completed; raw 5-frame images are kept in memory during capture and only the 128-d vector is transmitted/stored.
