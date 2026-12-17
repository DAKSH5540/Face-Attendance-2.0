export interface InstituteOption {
  institute_id: number;
  institute_name: string;
  institute_slug: string;
  institute_status: string;
  role: string;
}

export interface TokenResponse {
  access_token: string;
  token_type: string;
  scope: string;
  institute_id?: number | null;
  institute_name?: string | null;
  role?: string | null;
}

export interface InstituteSelectionRequiredResponse {
  selection_required: true;
  selection_token: string;
  institutes: InstituteOption[];
}

export type LoginResponse = TokenResponse | InstituteSelectionRequiredResponse;

export interface InstituteRegisterRequest {
  name: string;
  slug: string;
  email: string;
  phone?: string | null;
  address?: string | null;
  timezone?: string;
  admin: {
    name: string;
    email: string;
    password: string;
  };
}

export interface InstituteRegisterResponse {
  institute_id: number;
  name: string;
  slug: string;
  status: string;
  email_delivery_status: string;
  message: string;
}

export interface VerifyEmailResponse {
  verified: boolean;
  message: string;
}

export interface ResendVerificationResponse {
  message: string;
}

export interface MeResponse {
  id: number;
  name: string;
  email: string;
  scope: string;
  is_platform_super_admin: boolean;
  institute_id?: number | null;
  institute_name?: string | null;
  role?: string | null;
}

export interface RecentAttendance {
  student_name: string;
  check_in_time: string;
}

export interface DashboardResponse {
  students: number;
  today_attendance: number;
  registered_faces: number;
  unknown_faces: number;
  recent_attendance: RecentAttendance[];
}

export interface DailyAttendanceSummaryResponse {
  attendance_date: string;
  timezone: string;
  total_active_students: number;
  present_count: number;
  absent_count: number;
  attendance_rate: number;
}

export interface AttendanceRecordItem {
  id: number;
  student_id: number;
  roll_number: string;
  student_name: string;
  class_id: number;
  class_name: string;
  section_id: number;
  section_name: string;
  attendance_date: string;
  check_in_time?: string | null;
  status: boolean;
  marked_by_user_id?: number | null;
  device_id?: number | null;
  confidence_score?: number | null;
  client_event_id?: string | null;
}

export interface AttendanceListResponse {
  items: AttendanceRecordItem[];
  total: number;
  page: number;
  limit: number;
}

export interface StudentAttendanceHistoryResponse extends AttendanceListResponse {
  days_present: number;
  days_recorded: number;
  attendance_rate: number;
}

export interface AttendanceOverallAnalytics {
  enrolled_students: number;
  students_with_records: number;
  present_records: number;
  absent_records: number;
  total_records: number;
  attendance_rate: number;
}

export interface ClassAttendanceAnalyticsItem {
  class_id: number;
  class_name: string;
  enrolled_students: number;
  students_with_records: number;
  present_records: number;
  absent_records: number;
  total_records: number;
  attendance_rate: number;
  low_attendance: boolean;
}

export interface SectionAttendanceAnalyticsItem {
  class_id: number;
  class_name: string;
  section_id: number;
  section_name: string;
  enrolled_students: number;
  students_with_records: number;
  present_records: number;
  absent_records: number;
  total_records: number;
  attendance_rate: number;
}

export interface DailyAttendanceTrendItem {
  attendance_date: string;
  present_records: number;
  absent_records: number;
  total_records: number;
  attendance_rate: number;
}

export interface AttendanceAnalyticsResponse {
  date_from: string;
  date_to: string;
  class_id?: number | null;
  section_id?: number | null;
  low_attendance_threshold: number;
  overall: AttendanceOverallAnalytics;
  classes: ClassAttendanceAnalyticsItem[];
  sections: SectionAttendanceAnalyticsItem[];
  daily_trends: DailyAttendanceTrendItem[];
}

export type FaceRegistrationStatus =
  | "REGISTERED"
  | "NOT_REGISTERED"
  | "RE_REGISTRATION_REQUIRED";

export interface StudentItem {
  id: number;
  name: string;
  roll_number: string;
  class_id: number;
  section_id: number;
  institute_id: number;
  status: string;
  face_registered?: boolean;
  face_registration_status?: FaceRegistrationStatus;
  face_model_version?: string | null;
  face_image_count?: number | null;
  face_registered_at?: string | null;
  has_face_photo?: boolean;
}

export interface FaceStatusSummaryResponse {
  total_students: number;
  registered_count: number;
  not_registered_count: number;
  re_registration_required_count: number;
}

export type StudentImportRowStatus = "VALID" | "CREATED" | "SKIPPED" | "INVALID";

export interface StudentImportRowResult {
  row_number: number;
  name: string;
  roll_number: string;
  class_name: string;
  section_name: string;
  parent_name?: string | null;
  parent_phone?: string | null;
  status: StudentImportRowStatus;
  errors: string[];
}

export interface StudentImportPreviewResponse {
  total_rows: number;
  valid_count: number;
  skipped_count: number;
  failed_count: number;
  rows: StudentImportRowResult[];
}

export interface StudentImportCommitResponse {
  total_rows: number;
  created_count: number;
  skipped_count: number;
  failed_count: number;
  rows: StudentImportRowResult[];
}

export interface ClassroomItem {
  id: number;
  name: string;
  institute_id: number;
}

export interface SectionItem {
  id: number;
  name: string;
  class_id: number;
  institute_id: number;
}

export type DeviceStatus = "PENDING" | "ACTIVE" | "SUSPENDED" | "REVOKED";

export interface DeviceSummary {
  id: number;
  institute_id: number;
  device_name: string;
  device_identifier: string;
  status: DeviceStatus;
  credential_version: number;
  last_seen_at?: string | null;
  created_by?: number | null;
  created_at: string;
  revoked_at?: string | null;
}

export interface DeviceCredentialResponse {
  device: DeviceSummary;
  device_secret: string;
}

export interface DeviceEnrollmentCreateResponse {
  id: number;
  institute_id: number;
  enrollment_code: string;
  device_name_hint?: string | null;
  expires_at: string;
}

export type InstituteStatus = "PENDING" | "APPROVED" | "REJECTED" | "SUSPENDED";

export interface InstituteListItem {
  id: number;
  name: string;
  slug: string;
  email: string;
  status: InstituteStatus;
  created_at: string;
  approved_at?: string | null;
}

export interface InstituteDetailResponse {
  id: number;
  name: string;
  slug: string;
  email: string;
  phone?: string | null;
  address?: string | null;
  timezone: string;
  status: InstituteStatus;
  approved_by?: number | null;
  approved_at?: string | null;
  rejection_reason?: string | null;
  created_at: string;
  updated_at: string;
  total_memberships: number;
  active_memberships: number;
}

export interface InstituteStatusChangeResponse {
  id: number;
  name: string;
  slug: string;
  status: InstituteStatus;
  approved_by?: number | null;
  approved_at?: string | null;
  rejection_reason?: string | null;
  message: string;
}

export interface InstituteProfileResponse {
  id: number;
  name: string;
  slug: string;
  email: string;
  phone?: string | null;
  address?: string | null;
  timezone: string;
  status: InstituteStatus;
  approved_at?: string | null;
  created_at: string;
  updated_at: string;
}

export interface InstituteProfileUpdateRequest {
  name: string;
  email: string;
  phone?: string | null;
  address?: string | null;
  timezone: string;
}

export interface PlatformAuditLogItem {
  id: number;
  institute_id?: number | null;
  institute_name?: string | null;
  actor_user_id?: number | null;
  actor_user_email?: string | null;
  actor_device_id?: number | null;
  actor_device_identifier?: string | null;
  action: string;
  entity_type: string;
  entity_id?: string | null;
  details?: Record<string, unknown> | null;
  created_at: string;
}

export interface PlatformAuditLogListResponse {
  items: PlatformAuditLogItem[];
  total: number;
  page: number;
  limit: number;
}
