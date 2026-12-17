import { getCsrfToken } from "./auth";
import type {
  AttendanceAnalyticsResponse,
  AttendanceListResponse,
  ClassroomItem,
  DailyAttendanceSummaryResponse,
  DashboardResponse,
  DeviceCredentialResponse,
  DeviceEnrollmentCreateResponse,
  DeviceSummary,
  FaceStatusSummaryResponse,
  InstituteDetailResponse,
  InstituteListItem,
  InstituteProfileResponse,
  InstituteProfileUpdateRequest,
  InstituteRegisterRequest,
  InstituteRegisterResponse,
  InstituteStatus,
  InstituteStatusChangeResponse,
  LoginResponse,
  MeResponse,
  PlatformAuditLogListResponse,
  ResendVerificationResponse,
  SectionItem,
  StudentAttendanceHistoryResponse,
  StudentImportCommitResponse,
  StudentImportPreviewResponse,
  StudentItem,
  TokenResponse,
  VerifyEmailResponse,
} from "./types";

const API_BASE_URL = (
  process.env.NEXT_PUBLIC_API_BASE_URL || "/api/v1"
).replace(/\/+$/, "");

export class ApiError extends Error {
  status: number;

  constructor(message: string, status: number) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

export class SessionExpiredError extends ApiError {
  constructor(message = "Session expired. Please sign in again.") {
    super(message, 401);
    this.name = "SessionExpiredError";
  }
}

async function parseErrorMessage(response: Response): Promise<string> {
  try {
    const data = await response.json();
    if (typeof data?.detail === "string") {
      return data.detail;
    }
    if (Array.isArray(data?.detail) && data.detail.length > 0) {
      const first = data.detail[0];
      if (typeof first?.msg === "string") {
        return first.msg;
      }
    }
  } catch {
    // ignore non-JSON body
  }
  return `Request failed with status ${response.status}`;
}

async function requestJson<T>(
  path: string,
  options: RequestInit = {},
  { requireAuth = true }: { requireAuth?: boolean } = {}
): Promise<T> {
  const headers = new Headers(options.headers);
  if (
    options.body &&
    !(options.body instanceof FormData) &&
    !headers.has("Content-Type")
  ) {
    headers.set("Content-Type", "application/json");
  }

  if (requireAuth) {
    const method = (options.method || "GET").toUpperCase();
    if (method !== "GET" && method !== "HEAD" && method !== "OPTIONS") {
      const csrf = getCsrfToken();
      if (csrf && !headers.has("X-CSRF-Token")) {
        headers.set("X-CSRF-Token", csrf);
      }
    }
  }

  let response: Response;
  try {
    response = await fetch(`${API_BASE_URL}${path}`, {
      ...options,
      headers,
      credentials: "include",
    });
  } catch {
    throw new ApiError("Unable to reach the backend API server.", 0);
  }

  if (response.status === 401) {
    if (requireAuth) {
      throw new SessionExpiredError(await parseErrorMessage(response));
    }
    throw new ApiError(await parseErrorMessage(response), 401);
  }

  if (!response.ok) {
    throw new ApiError(await parseErrorMessage(response), response.status);
  }

  if (response.status === 204) {
    return undefined as T;
  }

  return (await response.json()) as T;
}

export const apiClient = {
  login(email: string, password: string): Promise<LoginResponse> {
    return requestJson<LoginResponse>(
      "/auth/login",
      {
        method: "POST",
        body: JSON.stringify({ email, password }),
      },
      { requireAuth: false }
    );
  },

  selectInstitute(
    selectionToken: string,
    instituteId: number
  ): Promise<TokenResponse> {
    return requestJson<TokenResponse>(
      "/auth/select-institute",
      {
        method: "POST",
        headers: {
          Authorization: `Bearer ${selectionToken}`,
        },
        body: JSON.stringify({
          institute_id: instituteId,
        }),
      },
      { requireAuth: false }
    );
  },

  logout(): Promise<void> {
    return requestJson<void>("/auth/logout", {
      method: "POST",
    });
  },

  registerInstitute(
    payload: InstituteRegisterRequest
  ): Promise<InstituteRegisterResponse> {
    return requestJson<InstituteRegisterResponse>("/auth/register-institute", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },

  verifyEmail(token: string): Promise<VerifyEmailResponse> {
    return requestJson<VerifyEmailResponse>("/auth/verify-email", {
      method: "POST",
      body: JSON.stringify({ token }),
    });
  },

  resendVerification(email: string): Promise<ResendVerificationResponse> {
    return requestJson<ResendVerificationResponse>(
      "/auth/resend-verification",
      {
        method: "POST",
        body: JSON.stringify({ email }),
      }
    );
  },

  getMe(): Promise<MeResponse> {
    return requestJson<MeResponse>("/me");
  },

  getDashboard(): Promise<DashboardResponse> {
    return requestJson<DashboardResponse>("/dashboard");
  },

  getInstituteProfile(): Promise<InstituteProfileResponse> {
    return requestJson<InstituteProfileResponse>("/institute/profile");
  },

  updateInstituteProfile(
    payload: InstituteProfileUpdateRequest
  ): Promise<InstituteProfileResponse> {
    return requestJson<InstituteProfileResponse>("/institute/profile", {
      method: "PUT",
      body: JSON.stringify(payload),
    });
  },

  getDailyAttendanceSummary(
    targetDate?: string
  ): Promise<DailyAttendanceSummaryResponse> {
    const q = targetDate
      ? `?target_date=${encodeURIComponent(targetDate)}`
      : "";
    return requestJson<DailyAttendanceSummaryResponse>(
      `/attendance/summary/daily${q}`
    );
  },

  listAttendance(params: {
    attendance_date?: string;
    date_from?: string;
    date_to?: string;
    class_id?: number;
    section_id?: number;
    student_id?: number;
    page?: number;
    limit?: number;
  }): Promise<AttendanceListResponse> {
    const search = new URLSearchParams();
    if (params.attendance_date) {
      search.set("attendance_date", params.attendance_date);
    }
    if (params.date_from) {
      search.set("date_from", params.date_from);
    }
    if (params.date_to) {
      search.set("date_to", params.date_to);
    }
    if (params.class_id !== undefined) {
      search.set("class_id", String(params.class_id));
    }
    if (params.section_id !== undefined) {
      search.set("section_id", String(params.section_id));
    }
    if (params.student_id !== undefined) {
      search.set("student_id", String(params.student_id));
    }
    if (params.page !== undefined) {
      search.set("page", String(params.page));
    }
    if (params.limit !== undefined) {
      search.set("limit", String(params.limit));
    }
    const qs = search.toString();
    return requestJson<AttendanceListResponse>(
      `/attendance${qs ? `?${qs}` : ""}`
    );
  },

  async exportAttendanceCsv(params: {
    attendance_date?: string;
    date_from?: string;
    date_to?: string;
    class_id?: number;
    section_id?: number;
    student_id?: number;
  }): Promise<Blob> {
    const search = new URLSearchParams();
    if (params.attendance_date) {
      search.set("attendance_date", params.attendance_date);
    }
    if (params.date_from) {
      search.set("date_from", params.date_from);
    }
    if (params.date_to) {
      search.set("date_to", params.date_to);
    }
    if (params.class_id !== undefined) {
      search.set("class_id", String(params.class_id));
    }
    if (params.section_id !== undefined) {
      search.set("section_id", String(params.section_id));
    }
    if (params.student_id !== undefined) {
      search.set("student_id", String(params.student_id));
    }
    const qs = search.toString();

    let response: Response;
    try {
      response = await fetch(
        `${API_BASE_URL}/attendance/export${qs ? `?${qs}` : ""}`,
        {
          method: "GET",
          credentials: "include",
        }
      );
    } catch {
      throw new ApiError("Unable to reach the backend API server.", 0);
    }
    if (response.status === 401) {
      throw new SessionExpiredError(await parseErrorMessage(response));
    }
    if (!response.ok) {
      throw new ApiError(await parseErrorMessage(response), response.status);
    }
    return await response.blob();
  },

  getAttendanceAnalytics(
    params: {
      date_from: string;
      date_to: string;
      class_id?: number;
      section_id?: number;
    },
    options?: { signal?: AbortSignal }
  ): Promise<AttendanceAnalyticsResponse> {
    const search = new URLSearchParams();
    search.set("date_from", params.date_from);
    search.set("date_to", params.date_to);
    if (params.class_id !== undefined) {
      search.set("class_id", String(params.class_id));
    }
    if (params.section_id !== undefined) {
      search.set("section_id", String(params.section_id));
    }
    return requestJson<AttendanceAnalyticsResponse>(
      `/attendance/analytics?${search.toString()}`,
      { signal: options?.signal }
    );
  },

  listStudents(params?: {
    class_id?: number;
    section_id?: number;
    search?: string;
    face_status?: string;
  }): Promise<StudentItem[]> {
    const search = new URLSearchParams();
    if (params?.class_id !== undefined) {
      search.set("class_id", String(params.class_id));
    }
    if (params?.section_id !== undefined) {
      search.set("section_id", String(params.section_id));
    }
    if (params?.search) {
      search.set("search", params.search);
    }
    if (params?.face_status) {
      search.set("face_status", params.face_status);
    }
    const qs = search.toString();
    return requestJson<StudentItem[]>(`/students${qs ? `?${qs}` : ""}`);
  },

  getStudentFaceStatusSummary(): Promise<FaceStatusSummaryResponse> {
    return requestJson<FaceStatusSummaryResponse>(
      "/students/face-status/summary"
    );
  },

  getStudentFacePhotoUrl(studentId: number): string {
    return `${API_BASE_URL}/students/${studentId}/face-photo`;
  },

  getStudent(studentId: number): Promise<StudentItem> {
    return requestJson<StudentItem>(`/students/${studentId}`);
  },

  getStudentAttendanceHistory(
    studentId: number,
    params?: {
      date_from?: string;
      date_to?: string;
      page?: number;
      limit?: number;
    }
  ): Promise<StudentAttendanceHistoryResponse> {
    const search = new URLSearchParams();
    if (params?.date_from) {
      search.set("date_from", params.date_from);
    }
    if (params?.date_to) {
      search.set("date_to", params.date_to);
    }
    if (params?.page !== undefined) {
      search.set("page", String(params.page));
    }
    if (params?.limit !== undefined) {
      search.set("limit", String(params.limit));
    }
    const qs = search.toString();
    return requestJson<StudentAttendanceHistoryResponse>(
      `/attendance/students/${studentId}${qs ? `?${qs}` : ""}`
    );
  },

  createStudent(payload: {
    name: string;
    roll_number: string;
    class_id: number;
    section_id: number;
  }): Promise<StudentItem> {
    return requestJson<StudentItem>("/students", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },

  updateStudent(
    studentId: number,
    payload: {
      name: string;
      roll_number: string;
      class_id: number;
      section_id: number;
    }
  ): Promise<StudentItem> {
    return requestJson<StudentItem>(`/students/${studentId}`, {
      method: "PUT",
      body: JSON.stringify(payload),
    });
  },

  deactivateStudent(studentId: number): Promise<void> {
    return requestJson<void>(`/students/${studentId}`, {
      method: "DELETE",
    });
  },

  async downloadStudentImportTemplate(): Promise<Blob> {
    let response: Response;
    try {
      response = await fetch(`${API_BASE_URL}/students/import/template`, {
        method: "GET",
        credentials: "include",
      });
    } catch {
      throw new ApiError("Unable to reach the backend API server.", 0);
    }
    if (response.status === 401) {
      throw new SessionExpiredError(await parseErrorMessage(response));
    }
    if (!response.ok) {
      throw new ApiError(await parseErrorMessage(response), response.status);
    }
    return await response.blob();
  },

  previewStudentImport(file: File): Promise<StudentImportPreviewResponse> {
    const formData = new FormData();
    formData.append("file", file);
    return requestJson<StudentImportPreviewResponse>("/students/import/preview", {
      method: "POST",
      body: formData,
    });
  },

  importStudentsCsv(file: File): Promise<StudentImportCommitResponse> {
    const formData = new FormData();
    formData.append("file", file);
    return requestJson<StudentImportCommitResponse>("/students/import", {
      method: "POST",
      body: formData,
    });
  },

  listClasses(): Promise<ClassroomItem[]> {
    return requestJson<ClassroomItem[]>("/classes");
  },

  createClass(name: string): Promise<ClassroomItem> {
    return requestJson<ClassroomItem>("/classes", {
      method: "POST",
      body: JSON.stringify({ name }),
    });
  },

  updateClass(classId: number, name: string): Promise<ClassroomItem> {
    return requestJson<ClassroomItem>(`/classes/${classId}`, {
      method: "PUT",
      body: JSON.stringify({ name }),
    });
  },

  listSections(classId?: number): Promise<SectionItem[]> {
    const qs =
      classId !== undefined ? `?class_id=${encodeURIComponent(classId)}` : "";
    return requestJson<SectionItem[]>(`/sections${qs}`);
  },

  createSection(name: string, classId: number): Promise<SectionItem> {
    return requestJson<SectionItem>("/sections", {
      method: "POST",
      body: JSON.stringify({ name, class_id: classId }),
    });
  },

  updateSection(
    sectionId: number,
    name: string,
    classId: number
  ): Promise<SectionItem> {
    return requestJson<SectionItem>(`/sections/${sectionId}`, {
      method: "PUT",
      body: JSON.stringify({ name, class_id: classId }),
    });
  },

  listDevices(): Promise<DeviceSummary[]> {
    return requestJson<DeviceSummary[]>("/devices");
  },

  createEnrollmentToken(payload: {
    device_name_hint?: string;
    expires_in_minutes?: number;
  }): Promise<DeviceEnrollmentCreateResponse> {
    return requestJson<DeviceEnrollmentCreateResponse>(
      "/devices/enrollment-tokens",
      {
        method: "POST",
        body: JSON.stringify(payload),
      }
    );
  },

  approveDevice(deviceId: number): Promise<DeviceCredentialResponse> {
    return requestJson<DeviceCredentialResponse>(
      `/devices/${deviceId}/approve`,
      { method: "POST" }
    );
  },

  suspendDevice(deviceId: number, reason?: string): Promise<DeviceSummary> {
    return requestJson<DeviceSummary>(`/devices/${deviceId}/suspend`, {
      method: "POST",
      body: JSON.stringify({ reason: reason || null }),
    });
  },

  reactivateDevice(deviceId: number): Promise<DeviceSummary> {
    return requestJson<DeviceSummary>(`/devices/${deviceId}/reactivate`, {
      method: "POST",
    });
  },

  revokeDevice(deviceId: number, reason?: string): Promise<DeviceSummary> {
    return requestJson<DeviceSummary>(`/devices/${deviceId}/revoke`, {
      method: "POST",
      body: JSON.stringify({ reason: reason || null }),
    });
  },

  rotateDeviceSecret(deviceId: number): Promise<DeviceCredentialResponse> {
    return requestJson<DeviceCredentialResponse>(
      `/devices/${deviceId}/rotate-secret`,
      { method: "POST" }
    );
  },

  platformListInstitutes(params?: {
    status?: InstituteStatus;
    page?: number;
    limit?: number;
  }): Promise<InstituteListItem[]> {
    const search = new URLSearchParams();
    if (params?.status) {
      search.set("status", params.status);
    }
    if (params?.page !== undefined) {
      search.set("page", String(params.page));
    }
    if (params?.limit !== undefined) {
      search.set("limit", String(params.limit));
    }
    const qs = search.toString();
    return requestJson<InstituteListItem[]>(
      `/platform/institutes${qs ? `?${qs}` : ""}`
    );
  },

  platformGetInstitute(instituteId: number): Promise<InstituteDetailResponse> {
    return requestJson<InstituteDetailResponse>(
      `/platform/institutes/${instituteId}`
    );
  },

  platformApproveInstitute(
    instituteId: number
  ): Promise<InstituteStatusChangeResponse> {
    return requestJson<InstituteStatusChangeResponse>(
      `/platform/institutes/${instituteId}/approve`,
      { method: "POST" }
    );
  },

  platformRejectInstitute(
    instituteId: number,
    reason?: string
  ): Promise<InstituteStatusChangeResponse> {
    return requestJson<InstituteStatusChangeResponse>(
      `/platform/institutes/${instituteId}/reject`,
      {
        method: "POST",
        body: JSON.stringify({ reason: reason?.trim() || null }),
      }
    );
  },

  platformSuspendInstitute(
    instituteId: number,
    reason?: string
  ): Promise<InstituteStatusChangeResponse> {
    return requestJson<InstituteStatusChangeResponse>(
      `/platform/institutes/${instituteId}/suspend`,
      {
        method: "POST",
        body: JSON.stringify({ reason: reason?.trim() || null }),
      }
    );
  },

  platformReactivateInstitute(
    instituteId: number
  ): Promise<InstituteStatusChangeResponse> {
    return requestJson<InstituteStatusChangeResponse>(
      `/platform/institutes/${instituteId}/reactivate`,
      { method: "POST" }
    );
  },

  platformListAuditLogs(params?: {
    action?: string;
    institute_id?: number;
    actor_type?: "user" | "device";
    actor_id?: number;
    date_from?: string;
    date_to?: string;
    page?: number;
    limit?: number;
  }): Promise<PlatformAuditLogListResponse> {
    const search = new URLSearchParams();
    if (params?.action) {
      search.set("action", params.action);
    }
    if (params?.institute_id !== undefined) {
      search.set("institute_id", String(params.institute_id));
    }
    if (params?.actor_type) {
      search.set("actor_type", params.actor_type);
    }
    if (params?.actor_id !== undefined) {
      search.set("actor_id", String(params.actor_id));
    }
    if (params?.date_from) {
      search.set("date_from", params.date_from);
    }
    if (params?.date_to) {
      search.set("date_to", params.date_to);
    }
    if (params?.page !== undefined) {
      search.set("page", String(params.page));
    }
    if (params?.limit !== undefined) {
      search.set("limit", String(params.limit));
    }
    const qs = search.toString();
    return requestJson<PlatformAuditLogListResponse>(
      `/platform/audit-logs${qs ? `?${qs}` : ""}`
    );
  },
};
