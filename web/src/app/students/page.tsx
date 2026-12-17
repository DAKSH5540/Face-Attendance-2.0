"use client";

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Download,
  FileSpreadsheet,
  Plus,
  Search,
  Upload,
  Users,
  X,
} from "lucide-react";
import { ConfirmDialog } from "@/components/ConfirmDialog";
import { DashboardShell } from "@/components/DashboardShell";
import { StatusBadge } from "@/components/StatusBadge";
import { ApiError, apiClient } from "@/lib/api";
import type {
  ClassroomItem,
  FaceStatusSummaryResponse,
  SectionItem,
  StudentAttendanceHistoryResponse,
  StudentImportCommitResponse,
  StudentImportPreviewResponse,
  StudentItem,
} from "@/lib/types";

const PAGE_SIZE = 10;

function getInitials(name: string): string {
  return (
    name
      .split(/\s+/)
      .filter(Boolean)
      .slice(0, 2)
      .map((p) => p[0]?.toUpperCase() || "")
      .join("") || "—"
  );
}

function StudentFaceAvatar({
  student,
  sizeClass = "h-8 w-8",
  shapeClass = "rounded-full",
}: {
  student: StudentItem;
  sizeClass?: string;
  shapeClass?: string;
}) {
  const [imgFailed, setImgFailed] = useState(false);

  if (student.has_face_photo && !imgFailed) {
    return (
      <img
        src={apiClient.getStudentFacePhotoUrl(student.id)}
        alt={`${student.name} enrollment photo`}
        onError={() => setImgFailed(true)}
        className={`${sizeClass} ${shapeClass} shrink-0 border border-[#E2E8F0] bg-[#F1F5F9] object-cover`}
      />
    );
  }

  return (
    <div
      aria-label="No enrollment photograph"
      className={`${sizeClass} ${shapeClass} flex shrink-0 items-center justify-center border border-[#E2E8F0] bg-[#EFF6FF] text-xs font-medium text-[#1D4ED8]`}
    >
      {getInitials(student.name)}
    </div>
  );
}

function FaceRegistrationPill({ status }: { status: string }) {
  const normalized = status.toUpperCase();
  if (normalized === "REGISTERED") {
    return (
      <span className="inline-flex items-center gap-1.5 rounded-full bg-[#ECFDF5] px-2.5 py-0.5 text-xs font-medium text-[#065F46]">
        <span className="h-1.5 w-1.5 rounded-full bg-[#059669]" aria-hidden="true" />
        <span>Registered</span>
      </span>
    );
  }
  if (normalized === "RE_REGISTRATION_REQUIRED") {
    return (
      <span className="inline-flex items-center gap-1.5 rounded-full bg-[#FFFBEB] px-2.5 py-0.5 text-xs font-medium text-[#92400E]">
        <span className="h-1.5 w-1.5 rounded-full bg-[#D97706]" aria-hidden="true" />
        <span>Re-registration Required</span>
      </span>
    );
  }
  return (
    <span className="inline-flex items-center gap-1.5 rounded-full bg-[#F1F5F9] px-2.5 py-0.5 text-xs font-medium text-[#475569]">
      <span className="h-1.5 w-1.5 rounded-full bg-[#64748B]" aria-hidden="true" />
      <span>Not Registered</span>
    </span>
  );
}

function StudentStatusPill({ status }: { status: string }) {
  const active = status.toUpperCase() === "ACTIVE";
  return (
    <span
      className={`inline-flex items-center rounded-full px-2.5 py-0.5 text-xs font-medium ${
        active
          ? "bg-[#EFF6FF] text-[#1E40AF]"
          : "bg-[#F1F5F9] text-[#475569]"
      }`}
    >
      {active ? "Active" : "Inactive"}
    </span>
  );
}

export default function StudentsPage() {
  const [students, setStudents] = useState<StudentItem[]>([]);
  const [classes, setClasses] = useState<ClassroomItem[]>([]);
  const [sections, setSections] = useState<SectionItem[]>([]);
  const [filterClassId, setFilterClassId] = useState<string>("");
  const [filterSectionId, setFilterSectionId] = useState<string>("");
  const [filterStudentStatus, setFilterStudentStatus] = useState<string>("");
  const [filterFaceStatus, setFilterFaceStatus] = useState<string>("");
  const [search, setSearch] = useState("");
  const [page, setPage] = useState(1);
  const [faceSummary, setFaceSummary] =
    useState<FaceStatusSummaryResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [selectedStudent, setSelectedStudent] = useState<StudentItem | null>(null);
  const [historyDateFrom, setHistoryDateFrom] = useState("");
  const [historyDateTo, setHistoryDateTo] = useState("");
  const [historyPage, setHistoryPage] = useState(1);
  const [historyData, setHistoryData] =
    useState<StudentAttendanceHistoryResponse | null>(null);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [historyError, setHistoryError] = useState<string | null>(null);
  const [historyExporting, setHistoryExporting] = useState(false);

  // Add/Edit modal
  const [formOpen, setFormOpen] = useState(false);
  const [editingStudent, setEditingStudent] = useState<StudentItem | null>(null);
  const [formName, setFormName] = useState("");
  const [formRoll, setFormRoll] = useState("");
  const [formClassId, setFormClassId] = useState<string>("");
  const [formSectionId, setFormSectionId] = useState<string>("");
  const [formSections, setFormSections] = useState<SectionItem[]>([]);
  const [formError, setFormError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  // Deactivate confirmation
  const [deactivateTarget, setDeactivateTarget] = useState<StudentItem | null>(null);
  const [deactivating, setDeactivating] = useState(false);

  // Bulk CSV import modal
  const [importOpen, setImportOpen] = useState(false);
  const [importFile, setImportFile] = useState<File | null>(null);
  const [importPreview, setImportPreview] =
    useState<StudentImportPreviewResponse | null>(null);
  const [importResult, setImportResult] =
    useState<StudentImportCommitResponse | null>(null);
  const [importLoading, setImportLoading] = useState(false);
  const [importSubmitting, setImportSubmitting] = useState(false);
  const [importError, setImportError] = useState<string | null>(null);

  const studentsReqIdRef = useRef(0);
  const historyReqIdRef = useRef(0);

  const classMap = useMemo(
    () => Object.fromEntries(classes.map((c) => [c.id, c.name])),
    [classes]
  );
  const sectionMap = useMemo(
    () => Object.fromEntries(sections.map((s) => [s.id, s.name])),
    [sections]
  );

  const loadFilters = useCallback(async () => {
    try {
      const [cls, secs] = await Promise.all([
        apiClient.listClasses(),
        apiClient.listSections(),
      ]);
      setClasses(cls);
      setSections(secs);
    } catch {
      // handled on main load if auth fails
    }
  }, []);

  const loadStudents = useCallback(async () => {
    const reqId = ++studentsReqIdRef.current;
    setLoading(true);
    setError(null);
    try {
      const [data, summary] = await Promise.all([
        apiClient.listStudents({
          class_id: filterClassId ? Number(filterClassId) : undefined,
          section_id: filterSectionId ? Number(filterSectionId) : undefined,
          face_status: filterFaceStatus || undefined,
          search: search.trim() || undefined,
        }),
        apiClient.getStudentFaceStatusSummary(),
      ]);
      if (reqId !== studentsReqIdRef.current) return;
      setStudents(data);
      setFaceSummary(summary);
    } catch (err) {
      if (reqId !== studentsReqIdRef.current) return;
      setError(err instanceof ApiError ? err.message : "Failed to load students.");
    } finally {
      if (reqId === studentsReqIdRef.current) {
        setLoading(false);
      }
    }
  }, [filterClassId, filterSectionId, filterFaceStatus, search]);

  useEffect(() => {
    void loadFilters();
  }, [loadFilters]);

  useEffect(() => {
    void loadStudents();
  }, [loadStudents]);

  const filteredStudents = useMemo(() => {
    if (!filterStudentStatus) return students;
    return students.filter(
      (s) => s.status.toUpperCase() === filterStudentStatus.toUpperCase()
    );
  }, [students, filterStudentStatus]);

  const totalPages = Math.max(1, Math.ceil(filteredStudents.length / PAGE_SIZE));
  const safePage = Math.min(page, totalPages);
  const paginatedStudents = useMemo(() => {
    const start = (safePage - 1) * PAGE_SIZE;
    return filteredStudents.slice(start, start + PAGE_SIZE);
  }, [filteredStudents, safePage]);

  const rangeStart = filteredStudents.length === 0 ? 0 : (safePage - 1) * PAGE_SIZE + 1;
  const rangeEnd = Math.min(safePage * PAGE_SIZE, filteredStudents.length);

  const historyDateRangeInvalid = Boolean(
    historyDateFrom && historyDateTo && historyDateFrom > historyDateTo
  );

  const loadStudentHistory = useCallback(async () => {
    if (!selectedStudent) return;
    if (historyDateFrom && historyDateTo && historyDateFrom > historyDateTo) {
      setHistoryError("From Date cannot be later than To Date.");
      setHistoryData(null);
      setHistoryLoading(false);
      return;
    }
    const reqId = ++historyReqIdRef.current;
    setHistoryLoading(true);
    setHistoryError(null);
    try {
      const res = await apiClient.getStudentAttendanceHistory(
        selectedStudent.id,
        {
          date_from: historyDateFrom || undefined,
          date_to: historyDateTo || undefined,
          page: historyPage,
          limit: 10,
        }
      );
      if (reqId !== historyReqIdRef.current) return;
      setHistoryData(res);
    } catch (err) {
      if (reqId !== historyReqIdRef.current) return;
      setHistoryError(
        err instanceof ApiError
          ? err.message
          : "Failed to load student attendance history."
      );
    } finally {
      if (reqId === historyReqIdRef.current) {
        setHistoryLoading(false);
      }
    }
  }, [selectedStudent, historyDateFrom, historyDateTo, historyPage]);

  useEffect(() => {
    if (!selectedStudent) return;
    void loadStudentHistory();
  }, [selectedStudent, loadStudentHistory]);

  function openStudentDetails(stu: StudentItem) {
    setSelectedStudent(stu);
    setHistoryDateFrom("");
    setHistoryDateTo("");
    setHistoryPage(1);
    setHistoryData(null);
    setHistoryError(null);
  }

  async function handleExportStudentHistoryCsv() {
    if (!selectedStudent) return;
    if (historyDateRangeInvalid) {
      setHistoryError("From Date cannot be later than To Date.");
      return;
    }
    setHistoryExporting(true);
    setHistoryError(null);
    try {
      const blob = await apiClient.exportAttendanceCsv({
        student_id: selectedStudent.id,
        date_from: historyDateFrom || undefined,
        date_to: historyDateTo || undefined,
      });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `attendance_${selectedStudent.roll_number}.csv`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
    } catch (err) {
      setHistoryError(
        err instanceof ApiError
          ? err.message
          : "Failed to export student attendance CSV."
      );
    } finally {
      setHistoryExporting(false);
    }
  }

  const filterSections = filterClassId
    ? sections.filter((s) => s.class_id === Number(filterClassId))
    : sections;

  function openAddModal() {
    setEditingStudent(null);
    setFormName("");
    setFormRoll("");
    const firstClass = classes[0]?.id ? String(classes[0].id) : "";
    setFormClassId(firstClass);
    const matchingSecs = firstClass
      ? sections.filter((s) => s.class_id === Number(firstClass))
      : [];
    setFormSections(matchingSecs);
    setFormSectionId(matchingSecs[0]?.id ? String(matchingSecs[0].id) : "");
    setFormError(null);
    setFormOpen(true);
  }

  function openEditModal(student: StudentItem) {
    setEditingStudent(student);
    setFormName(student.name);
    setFormRoll(student.roll_number);
    setFormClassId(String(student.class_id));
    const matchingSecs = sections.filter((s) => s.class_id === student.class_id);
    setFormSections(matchingSecs);
    setFormSectionId(String(student.section_id));
    setFormError(null);
    setFormOpen(true);
  }

  function handleFormClassChange(nextClassId: string) {
    setFormClassId(nextClassId);
    const matchingSecs = nextClassId
      ? sections.filter((s) => s.class_id === Number(nextClassId))
      : [];
    setFormSections(matchingSecs);
    setFormSectionId(matchingSecs[0]?.id ? String(matchingSecs[0].id) : "");
  }

  async function handleSaveStudent(e: React.FormEvent) {
    e.preventDefault();
    setFormError(null);
    if (!formName.trim() || !formRoll.trim() || !formClassId || !formSectionId) {
      setFormError("Name, roll number, class, and section are required.");
      return;
    }
    setSaving(true);
    try {
      const payload = {
        name: formName.trim(),
        roll_number: formRoll.trim(),
        class_id: Number(formClassId),
        section_id: Number(formSectionId),
      };
      if (editingStudent) {
        await apiClient.updateStudent(editingStudent.id, payload);
      } else {
        await apiClient.createStudent(payload);
      }
      setFormOpen(false);
      await loadStudents();
    } catch (err) {
      setFormError(err instanceof ApiError ? err.message : "Failed to save student.");
    } finally {
      setSaving(false);
    }
  }

  async function handleConfirmDeactivate() {
    if (!deactivateTarget) return;
    setDeactivating(true);
    try {
      await apiClient.deactivateStudent(deactivateTarget.id);
      setDeactivateTarget(null);
      await loadStudents();
    } catch (err) {
      setError(
        err instanceof ApiError ? err.message : "Failed to deactivate student."
      );
      setDeactivateTarget(null);
    } finally {
      setDeactivating(false);
    }
  }

  function openImportModal() {
    setImportFile(null);
    setImportPreview(null);
    setImportResult(null);
    setImportError(null);
    setImportOpen(true);
  }

  async function handleDownloadTemplate() {
    setImportError(null);
    try {
      const blob = await apiClient.downloadStudentImportTemplate();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "students_import_template.csv";
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
    } catch (err) {
      setImportError(
        err instanceof ApiError ? err.message : "Failed to download CSV template."
      );
    }
  }

  async function handleCsvFileSelected(e: React.ChangeEvent<HTMLInputElement>) {
    const file = e.target.files?.[0] || null;
    setImportFile(file);
    setImportPreview(null);
    setImportResult(null);
    setImportError(null);
    if (!file) return;
    setImportLoading(true);
    try {
      const preview = await apiClient.previewStudentImport(file);
      setImportPreview(preview);
    } catch (err) {
      setImportError(
        err instanceof ApiError ? err.message : "Failed to preview CSV file."
      );
    } finally {
      setImportLoading(false);
    }
  }

  async function handleCommitImport() {
    if (!importFile) return;
    setImportSubmitting(true);
    setImportError(null);
    try {
      const result = await apiClient.importStudentsCsv(importFile);
      setImportResult(result);
      setImportPreview(null);
      await loadStudents();
    } catch (err) {
      setImportError(
        err instanceof ApiError ? err.message : "Failed to import students."
      );
    } finally {
      setImportSubmitting(false);
    }
  }

  const totalCountBadge = faceSummary
    ? faceSummary.total_students
    : filteredStudents.length;

  return (
    <DashboardShell fullBleed pageTitle="Students">
      {/* Dot-grid Header */}
      <div className="header-mesh border-b border-[#E2E8F0] bg-white/60">
        <div className="mx-auto flex max-w-7xl flex-col gap-4 px-6 py-6 md:flex-row md:items-center md:justify-between lg:px-8">
          <div className="flex items-center gap-3.5">
            <div
              className="hidden h-11 w-11 shrink-0 items-center justify-center rounded-lg border border-[#E2E8F0] bg-[#EFF6FF] text-[#2563EB] sm:flex"
              aria-hidden="true"
            >
              <Users className="h-5 w-5" />
            </div>
            <div className="flex flex-col gap-1">
              <div className="flex items-center gap-3">
                <h1 className="text-2xl font-semibold tracking-tight text-[#0F172A]">
                  Students
                </h1>
                <span className="rounded-full border border-[#E2E8F0] bg-[#F1F5F9] px-2.5 py-0.5 text-xs font-medium text-[#334155] tabular-nums">
                  {totalCountBadge.toLocaleString()} total
                </span>
              </div>
              <p className="text-[13px] text-[#475569]">
                Manage student profiles, CSV imports, and kiosk face registration status.
              </p>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2.5">
            <button
              type="button"
              onClick={openImportModal}
              className="inline-flex min-h-[44px] items-center gap-2 rounded-md border border-[#E2E8F0] bg-white px-3.5 py-2 text-sm font-medium text-[#0F172A] transition-colors hover:bg-[#F1F5F9] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#2563EB]"
            >
              <Upload className="h-4 w-4 text-[#475569]" aria-hidden="true" />
              <span>Import CSV</span>
            </button>
            <button
              type="button"
              onClick={openAddModal}
              className="inline-flex min-h-[44px] items-center gap-2 rounded-md bg-[#2563EB] px-4 py-2 text-sm font-medium text-white transition-all hover:bg-[#1D4ED8] hover:shadow-md active:scale-[0.98] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#2563EB]"
            >
              <Plus className="h-4 w-4" aria-hidden="true" />
              <span>Add Student</span>
            </button>
          </div>
        </div>
      </div>

      {/* Main Content */}
      <div className="mx-auto flex max-w-7xl flex-col gap-6 p-6 lg:p-8">
        {/* Face Registration Summary */}
        {faceSummary && (
          <section
            aria-label="Face registration summary"
            className="grid grid-cols-2 gap-4 lg:grid-cols-4"
          >
            <div className="panel-card border border-[#E2E8F0] bg-white p-4">
              <p className="text-xs font-medium text-[#475569]">Total Students</p>
              <p className="mt-1 text-2xl font-semibold text-[#0F172A] tabular-nums">
                {faceSummary.total_students}
              </p>
            </div>
            <div className="panel-card border border-[#E2E8F0] bg-white p-4">
              <div className="flex items-center gap-1.5">
                <span className="h-1.5 w-1.5 rounded-full bg-[#059669]" aria-hidden="true" />
                <p className="text-xs font-medium text-[#065F46]">Face Registered</p>
              </div>
              <p className="mt-1 text-2xl font-semibold text-[#0F172A] tabular-nums">
                {faceSummary.registered_count}
              </p>
            </div>
            <div className="panel-card border border-[#E2E8F0] bg-white p-4">
              <div className="flex items-center gap-1.5">
                <span className="h-1.5 w-1.5 rounded-full bg-[#64748B]" aria-hidden="true" />
                <p className="text-xs font-medium text-[#475569]">Not Registered</p>
              </div>
              <p className="mt-1 text-2xl font-semibold text-[#0F172A] tabular-nums">
                {faceSummary.not_registered_count}
              </p>
            </div>
            <div
              className={`panel-card border p-4 ${
                faceSummary.re_registration_required_count > 0
                  ? "border-amber-200 bg-[#FFFBEB]/60"
                  : "border-[#E2E8F0] bg-white"
              }`}
            >
              <div className="flex items-center gap-1.5">
                <span className="h-1.5 w-1.5 rounded-full bg-[#D97706]" aria-hidden="true" />
                <p className="text-xs font-medium text-[#92400E]">
                  Re-registration Required
                </p>
              </div>
              <p className="mt-1 text-2xl font-semibold text-[#0F172A] tabular-nums">
                {faceSummary.re_registration_required_count}
              </p>
            </div>
          </section>
        )}

        {/* Search & Filters Bar */}
        <section
          aria-label="Search and filter students"
          className="panel-card flex flex-col gap-3 border border-[#E2E8F0] bg-white p-4 lg:flex-row lg:items-center"
        >
          <div className="relative min-w-[220px] flex-1">
            <span
              aria-hidden="true"
              className="pointer-events-none absolute top-1/2 left-3 flex -translate-y-1/2 items-center text-[#64748B]"
            >
              <Search className="h-4 w-4" />
            </span>
            <input
              type="search"
              value={search}
              onChange={(e) => {
                setSearch(e.target.value);
                setPage(1);
              }}
              placeholder="Search by student name or roll number..."
              className="min-h-[44px] w-full rounded-md border border-[#E2E8F0] bg-white py-2 pr-3 pl-9 text-sm text-[#0F172A] placeholder:text-[#64748B] focus:border-[#2563EB] focus:outline-none focus-visible:ring-2 focus-visible:ring-[#2563EB]/30"
            />
          </div>

          <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
            <select
              aria-label="Filter by class"
              value={filterClassId}
              onChange={(e) => {
                setFilterClassId(e.target.value);
                setFilterSectionId("");
                setPage(1);
              }}
              className="min-h-[44px] rounded-md border border-[#E2E8F0] bg-white px-3 py-2 text-[13px] text-[#0F172A] focus:border-[#2563EB] focus:outline-none focus-visible:ring-2 focus-visible:ring-[#2563EB]/30"
            >
              <option value="">All Classes</option>
              {classes.map((c) => (
                <option key={c.id} value={c.id}>
                  {c.name}
                </option>
              ))}
            </select>

            <select
              aria-label="Filter by section"
              value={filterSectionId}
              onChange={(e) => {
                setFilterSectionId(e.target.value);
                setPage(1);
              }}
              className="min-h-[44px] rounded-md border border-[#E2E8F0] bg-white px-3 py-2 text-[13px] text-[#0F172A] focus:border-[#2563EB] focus:outline-none focus-visible:ring-2 focus-visible:ring-[#2563EB]/30"
            >
              <option value="">All Sections</option>
              {filterSections.map((s) => (
                <option key={s.id} value={s.id}>
                  {s.name}
                </option>
              ))}
            </select>

            <select
              aria-label="Filter by student status"
              value={filterStudentStatus}
              onChange={(e) => {
                setFilterStudentStatus(e.target.value);
                setPage(1);
              }}
              className="min-h-[44px] rounded-md border border-[#E2E8F0] bg-white px-3 py-2 text-[13px] text-[#0F172A] focus:border-[#2563EB] focus:outline-none focus-visible:ring-2 focus-visible:ring-[#2563EB]/30"
            >
              <option value="">All Statuses</option>
              <option value="ACTIVE">Active</option>
              <option value="INACTIVE">Inactive</option>
            </select>

            <select
              aria-label="Filter by face registration"
              value={filterFaceStatus}
              onChange={(e) => {
                setFilterFaceStatus(e.target.value);
                setPage(1);
              }}
              className="min-h-[44px] rounded-md border border-[#E2E8F0] bg-white px-3 py-2 text-[13px] text-[#0F172A] focus:border-[#2563EB] focus:outline-none focus-visible:ring-2 focus-visible:ring-[#2563EB]/30"
            >
              <option value="">Face: All</option>
              <option value="REGISTERED">Registered</option>
              <option value="NOT_REGISTERED">Not Registered</option>
              <option value="RE_REGISTRATION_REQUIRED">Re-registration Required</option>
            </select>
          </div>
        </section>

        {error && (
          <div className="rounded-xl border border-red-200 bg-[#FEF2F2] px-4 py-3 text-sm text-[#991B1B]">
            {error}
          </div>
        )}

        {/* Student Directory Table */}
        <section className="panel-card overflow-hidden border border-[#E2E8F0] bg-white">
          <div className="overflow-x-auto">
            <table className="w-full min-w-[820px] border-collapse text-left">
              <thead>
                <tr className="border-b border-[#E2E8F0] bg-[#F8FAFC] text-xs font-medium text-[#475569]">
                  <th scope="col" className="px-4 py-3">
                    Student
                  </th>
                  <th scope="col" className="px-4 py-3">
                    Roll Number
                  </th>
                  <th scope="col" className="px-4 py-3">
                    Class
                  </th>
                  <th scope="col" className="px-4 py-3">
                    Section
                  </th>
                  <th scope="col" className="px-4 py-3">
                    Face Registration
                  </th>
                  <th scope="col" className="px-4 py-3">
                    Status
                  </th>
                  <th scope="col" className="px-4 py-3 text-right">
                    Actions
                  </th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[#E2E8F0]">
                {loading ? (
                  <tr>
                    <td
                      colSpan={7}
                      className="px-4 py-8 text-center text-sm text-[#475569]"
                    >
                      Loading students...
                    </td>
                  </tr>
                ) : paginatedStudents.length === 0 ? (
                  <tr>
                    <td
                      colSpan={7}
                      className="px-4 py-8 text-center text-sm text-[#475569]"
                    >
                      No students match the current filters.
                    </td>
                  </tr>
                ) : (
                  paginatedStudents.map((stu) => (
                    <tr
                      key={stu.id}
                      className="transition-colors hover:bg-[#F8FAFC]"
                    >
                      <td className="px-4 py-3.5">
                        <div className="flex items-center gap-3">
                          <StudentFaceAvatar student={stu} sizeClass="h-8 w-8" />
                          <span className="text-sm font-medium text-[#0F172A]">
                            {stu.name}
                          </span>
                        </div>
                      </td>
                      <td className="px-4 py-3.5 font-mono text-xs text-[#475569] tabular-nums">
                        {stu.roll_number}
                      </td>
                      <td className="px-4 py-3.5 text-[13px] text-[#0F172A]">
                        {classMap[stu.class_id] || `Class #${stu.class_id}`}
                      </td>
                      <td className="px-4 py-3.5 text-[13px] text-[#475569]">
                        {sectionMap[stu.section_id] || `Section #${stu.section_id}`}
                      </td>
                      <td className="px-4 py-3.5">
                        <FaceRegistrationPill
                          status={
                            stu.face_registration_status ||
                            (stu.face_registered ? "REGISTERED" : "NOT_REGISTERED")
                          }
                        />
                      </td>
                      <td className="px-4 py-3.5">
                        <StudentStatusPill status={stu.status} />
                      </td>
                      <td className="px-4 py-3.5 text-right">
                        <div className="inline-flex items-center gap-1.5">
                          <button
                            type="button"
                            onClick={() => openStudentDetails(stu)}
                            className="min-h-[36px] rounded px-2.5 py-1 text-xs font-medium text-[#2563EB] transition-colors hover:bg-[#EFF6FF]"
                          >
                            View
                          </button>
                          <button
                            type="button"
                            onClick={() => openEditModal(stu)}
                            className="min-h-[36px] rounded px-2.5 py-1 text-xs font-medium text-[#475569] transition-colors hover:bg-[#F1F5F9] hover:text-[#0F172A]"
                          >
                            Edit
                          </button>
                          {stu.status === "ACTIVE" && (
                            <button
                              type="button"
                              onClick={() => setDeactivateTarget(stu)}
                              className="min-h-[36px] rounded px-2.5 py-1 text-xs font-medium text-[#DC2626] transition-colors hover:bg-[#FEF2F2]"
                            >
                              Deactivate
                            </button>
                          )}
                        </div>
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>

          {/* Pagination Footer */}
          <div className="flex flex-col gap-3 border-t border-[#E2E8F0] bg-white px-4 py-3 sm:flex-row sm:items-center sm:justify-between">
            <span className="text-[13px] text-[#475569] tabular-nums">
              {filteredStudents.length === 0
                ? "Showing 0 of 0 students"
                : `Showing ${rangeStart}–${rangeEnd} of ${filteredStudents.length.toLocaleString()} students`}
            </span>
            <div className="flex items-center gap-2">
              <button
                type="button"
                disabled={safePage <= 1}
                onClick={() => setPage((p) => Math.max(1, p - 1))}
                className="min-h-[36px] rounded border border-[#E2E8F0] px-3 py-1.5 text-xs font-medium text-[#0F172A] transition-colors hover:bg-[#F1F5F9] disabled:cursor-not-allowed disabled:text-[#64748B] disabled:opacity-50"
              >
                Previous
              </button>
              <span className="inline-flex min-h-[36px] items-center rounded bg-[#EFF6FF] px-3 py-1.5 text-xs font-medium text-[#1D4ED8] tabular-nums">
                {safePage} / {totalPages}
              </span>
              <button
                type="button"
                disabled={safePage >= totalPages}
                onClick={() => setPage((p) => Math.min(totalPages, p + 1))}
                className="min-h-[36px] rounded border border-[#E2E8F0] px-3 py-1.5 text-xs font-medium text-[#0F172A] transition-colors hover:bg-[#F1F5F9] disabled:cursor-not-allowed disabled:text-[#64748B] disabled:opacity-50"
              >
                Next
              </button>
            </div>
          </div>
        </section>
      </div>

      {/* Student Details Drawer */}
      {selectedStudent && (
        <aside
          role="dialog"
          aria-modal="true"
          aria-labelledby="drawer-student-name"
          className="fixed inset-0 z-50 flex justify-end bg-[#0F172A]/50"
        >
          <div className="flex h-full w-full max-w-lg flex-col justify-between overflow-y-auto border-l border-[#E2E8F0] bg-white">
            <div className="flex flex-col gap-6 p-6">
              <header className="flex items-start justify-between gap-4 border-b border-[#E2E8F0] pb-4">
                <div className="flex items-center gap-4">
                  <StudentFaceAvatar
                    student={selectedStudent}
                    sizeClass="h-16 w-16"
                    shapeClass="rounded-xl"
                  />
                  <div className="flex flex-col gap-1">
                    <h2
                      id="drawer-student-name"
                      className="text-lg font-semibold text-[#0F172A]"
                    >
                      {selectedStudent.name}
                    </h2>
                    <div className="flex flex-wrap items-center gap-2 text-[13px] text-[#475569]">
                      <span className="font-mono text-xs">
                        {selectedStudent.roll_number}
                      </span>
                      <span aria-hidden="true" className="text-[#64748B]">
                        •
                      </span>
                      <span>
                        {classMap[selectedStudent.class_id] ||
                          `Class #${selectedStudent.class_id}`}{" "}
                        —{" "}
                        {sectionMap[selectedStudent.section_id] ||
                          `Section #${selectedStudent.section_id}`}
                      </span>
                    </div>
                    <div className="mt-1 flex flex-wrap items-center gap-2">
                      <FaceRegistrationPill
                        status={
                          selectedStudent.face_registration_status ||
                          (selectedStudent.face_registered
                            ? "REGISTERED"
                            : "NOT_REGISTERED")
                        }
                      />
                      <StudentStatusPill status={selectedStudent.status} />
                    </div>
                  </div>
                </div>
                <button
                  type="button"
                  aria-label="Close student details"
                  onClick={() => setSelectedStudent(null)}
                  className="flex min-h-[36px] min-w-[36px] items-center justify-center rounded text-[#64748B] hover:text-[#0F172A]"
                >
                  <X className="h-4 w-4" aria-hidden="true" />
                </button>
              </header>

              {/* Attendance Summary Metrics */}
              {historyData && (
                <div className="grid grid-cols-3 gap-3">
                  <div className="flex flex-col gap-1 rounded-xl border border-[#E2E8F0] bg-[#F8FAFC] p-3.5">
                    <span className="text-xs font-medium text-[#475569]">
                      Days Present
                    </span>
                    <span className="text-lg font-semibold text-[#0F172A] tabular-nums">
                      {historyData.days_present}
                    </span>
                  </div>
                  <div className="flex flex-col gap-1 rounded-xl border border-[#E2E8F0] bg-[#F8FAFC] p-3.5">
                    <span className="text-xs font-medium text-[#475569]">
                      Days Recorded
                    </span>
                    <span className="text-lg font-semibold text-[#0F172A] tabular-nums">
                      {historyData.days_recorded}
                    </span>
                  </div>
                  <div className="flex flex-col gap-1 rounded-xl border border-[#E2E8F0] bg-[#F8FAFC] p-3.5">
                    <span className="text-xs font-medium text-[#475569]">
                      Attendance
                    </span>
                    <span className="text-lg font-semibold text-[#2563EB] tabular-nums">
                      {historyData.attendance_rate.toFixed(1)}%
                    </span>
                  </div>
                </div>
              )}

              {/* Biometric Metadata (non-sensitive) */}
              {(selectedStudent.face_model_version ||
                typeof selectedStudent.face_image_count === "number" ||
                selectedStudent.face_registered_at) && (
                <dl className="grid grid-cols-2 gap-3 rounded-xl border border-[#E2E8F0] bg-[#F8FAFC] p-3.5 text-xs">
                  {selectedStudent.face_model_version && (
                    <div>
                      <dt className="text-[#64748B]">Model Version</dt>
                      <dd className="mt-0.5 font-mono font-medium text-[#0F172A]">
                        {selectedStudent.face_model_version}
                      </dd>
                    </div>
                  )}
                  {typeof selectedStudent.face_image_count === "number" && (
                    <div>
                      <dt className="text-[#64748B]">Captured Samples</dt>
                      <dd className="mt-0.5 font-medium text-[#0F172A] tabular-nums">
                        {selectedStudent.face_image_count}
                      </dd>
                    </div>
                  )}
                  {selectedStudent.face_registered_at && (
                    <div className="col-span-2">
                      <dt className="text-[#64748B]">Face Last Updated</dt>
                      <dd className="mt-0.5 font-medium text-[#0F172A]">
                        {new Date(
                          selectedStudent.face_registered_at
                        ).toLocaleString()}
                      </dd>
                    </div>
                  )}
                </dl>
              )}

              <p className="rounded-lg border border-[#E2E8F0] bg-[#F8FAFC] p-3 text-xs text-[#475569]">
                Face capture and re-registration are performed on an enrolled
                Face Attendance Desktop Kiosk.
              </p>

              {/* Attendance History */}
              <div className="flex flex-col gap-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <h3 className="text-[15px] font-semibold text-[#0F172A]">
                    Attendance History
                  </h3>
                  <button
                    type="button"
                    onClick={() => void handleExportStudentHistoryCsv()}
                    disabled={historyExporting || historyDateRangeInvalid}
                    className="inline-flex items-center gap-1.5 rounded border border-[#E2E8F0] bg-white px-2.5 py-1.5 text-xs font-medium text-[#0F172A] hover:bg-[#F1F5F9] disabled:opacity-50"
                  >
                    <Download className="h-3.5 w-3.5" aria-hidden="true" />
                    <span>
                      {historyExporting ? "Exporting..." : "Export CSV"}
                    </span>
                  </button>
                </div>

                <div className="grid grid-cols-2 gap-3">
                  <label className="flex flex-col gap-1">
                    <span className="text-xs font-medium text-[#475569]">
                      From Date
                    </span>
                    <input
                      type="date"
                      value={historyDateFrom}
                      onChange={(e) => {
                        setHistoryDateFrom(e.target.value);
                        setHistoryPage(1);
                      }}
                      className="rounded-md border border-[#E2E8F0] bg-white px-2.5 py-1.5 text-xs text-[#0F172A] focus:border-[#2563EB] focus:outline-none"
                    />
                  </label>
                  <label className="flex flex-col gap-1">
                    <span className="text-xs font-medium text-[#475569]">
                      To Date
                    </span>
                    <input
                      type="date"
                      value={historyDateTo}
                      onChange={(e) => {
                        setHistoryDateTo(e.target.value);
                        setHistoryPage(1);
                      }}
                      className="rounded-md border border-[#E2E8F0] bg-white px-2.5 py-1.5 text-xs text-[#0F172A] focus:border-[#2563EB] focus:outline-none"
                    />
                  </label>
                </div>

                {historyError && (
                  <div className="rounded-lg border border-red-200 bg-[#FEF2F2] px-3 py-2 text-xs text-[#991B1B]">
                    {historyError}
                  </div>
                )}

                <div className="overflow-hidden rounded-xl border border-[#E2E8F0]">
                  <table className="w-full border-collapse text-left">
                    <thead>
                      <tr className="border-b border-[#E2E8F0] bg-[#F8FAFC] text-xs font-medium text-[#475569]">
                        <th className="px-3 py-2">Date</th>
                        <th className="px-3 py-2">Check-in Time</th>
                        <th className="px-3 py-2">Status</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-[#E2E8F0]">
                      {historyLoading ? (
                        <tr>
                          <td
                            colSpan={3}
                            className="px-3 py-4 text-center text-xs text-[#475569]"
                          >
                            Loading attendance history...
                          </td>
                        </tr>
                      ) : !historyData || historyData.items.length === 0 ? (
                        <tr>
                          <td
                            colSpan={3}
                            className="px-3 py-4 text-center text-xs text-[#475569]"
                          >
                            No attendance records found for this range.
                          </td>
                        </tr>
                      ) : (
                        historyData.items.map((rec) => (
                          <tr key={rec.id}>
                            <td className="px-3 py-2.5 text-[13px] text-[#0F172A] tabular-nums">
                              {rec.attendance_date}
                            </td>
                            <td className="px-3 py-2.5 text-[13px] text-[#475569] tabular-nums">
                              {rec.check_in_time
                                ? new Date(rec.check_in_time).toLocaleString()
                                : "—"}
                            </td>
                            <td className="px-3 py-2.5">
                              <StatusBadge
                                label={rec.status ? "Present" : "Absent"}
                              />
                            </td>
                          </tr>
                        ))
                      )}
                    </tbody>
                  </table>
                </div>

                {historyData && (
                  <div className="flex items-center justify-between text-xs text-[#475569]">
                    <span className="tabular-nums">
                      Page {historyPage} of{" "}
                      {Math.max(1, Math.ceil(historyData.total / 10))} (
                      {historyData.total} total)
                    </span>
                    <div className="flex gap-2">
                      <button
                        type="button"
                        disabled={historyPage <= 1 || historyLoading}
                        onClick={() =>
                          setHistoryPage((p) => Math.max(1, p - 1))
                        }
                        className="rounded border border-[#E2E8F0] bg-white px-2.5 py-1 font-medium text-[#0F172A] disabled:opacity-50"
                      >
                        Previous
                      </button>
                      <button
                        type="button"
                        disabled={
                          historyPage >=
                            Math.max(1, Math.ceil(historyData.total / 10)) ||
                          historyLoading
                        }
                        onClick={() => setHistoryPage((p) => p + 1)}
                        className="rounded border border-[#E2E8F0] bg-white px-2.5 py-1 font-medium text-[#0F172A] disabled:opacity-50"
                      >
                        Next
                      </button>
                    </div>
                  </div>
                )}
              </div>
            </div>

            <footer className="flex items-center justify-end border-t border-[#E2E8F0] bg-[#F8FAFC] p-4">
              <button
                type="button"
                onClick={() => setSelectedStudent(null)}
                className="min-h-[44px] rounded-md border border-[#E2E8F0] bg-white px-4 py-2 text-sm font-medium text-[#0F172A] hover:bg-[#F1F5F9]"
              >
                Close
              </button>
            </footer>
          </div>
        </aside>
      )}

      {/* Add / Edit Student Modal */}
      {formOpen && (
        <div
          role="dialog"
          aria-modal="true"
          aria-labelledby="add-student-title"
          className="fixed inset-0 z-50 flex items-center justify-center bg-[#0F172A]/50 p-4"
        >
          <div className="w-full max-w-lg overflow-hidden rounded-2xl border border-[#E2E8F0] bg-white shadow-xl">
            <header className="flex items-center justify-between border-b border-[#E2E8F0] px-6 py-4">
              <h2
                id="add-student-title"
                className="text-lg font-semibold text-[#0F172A]"
              >
                {editingStudent ? "Edit Student" : "Add New Student"}
              </h2>
              <button
                type="button"
                aria-label="Close modal"
                onClick={() => setFormOpen(false)}
                className="flex min-h-[36px] min-w-[36px] items-center justify-center rounded text-[#64748B] hover:text-[#0F172A]"
              >
                <X className="h-4 w-4" aria-hidden="true" />
              </button>
            </header>

            <form onSubmit={handleSaveStudent} className="flex flex-col gap-4 p-6">
              {formError && (
                <div className="rounded-md border border-red-200 bg-[#FEF2F2] px-3 py-2 text-sm text-[#991B1B]">
                  {formError}
                </div>
              )}

              <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                <label className="flex flex-col gap-1.5 sm:col-span-2">
                  <span className="text-xs font-medium text-[#0F172A]">
                    Student Full Name
                  </span>
                  <input
                    type="text"
                    required
                    value={formName}
                    onChange={(e) => setFormName(e.target.value)}
                    placeholder="e.g. Kabir Deshmukh"
                    className="min-h-[44px] rounded-md border border-[#E2E8F0] bg-white px-3 py-2 text-sm text-[#0F172A] focus:border-[#2563EB] focus:outline-none"
                  />
                </label>

                <label className="flex flex-col gap-1.5 sm:col-span-2">
                  <span className="text-xs font-medium text-[#0F172A]">
                    Roll Number
                  </span>
                  <input
                    type="text"
                    required
                    value={formRoll}
                    onChange={(e) => setFormRoll(e.target.value)}
                    placeholder="e.g. STX-26-305"
                    className="min-h-[44px] rounded-md border border-[#E2E8F0] bg-white px-3 py-2 font-mono text-sm text-[#0F172A] focus:border-[#2563EB] focus:outline-none"
                  />
                </label>

                <label className="flex flex-col gap-1.5">
                  <span className="text-xs font-medium text-[#0F172A]">
                    Class
                  </span>
                  <select
                    required
                    value={formClassId}
                    onChange={(e) => handleFormClassChange(e.target.value)}
                    className="min-h-[44px] rounded-md border border-[#E2E8F0] bg-white px-3 py-2 text-sm text-[#0F172A] focus:border-[#2563EB] focus:outline-none"
                  >
                    <option value="">Select Class</option>
                    {classes.map((c) => (
                      <option key={c.id} value={c.id}>
                        {c.name}
                      </option>
                    ))}
                  </select>
                </label>

                <label className="flex flex-col gap-1.5">
                  <span className="text-xs font-medium text-[#0F172A]">
                    Section
                  </span>
                  <select
                    required
                    value={formSectionId}
                    onChange={(e) => setFormSectionId(e.target.value)}
                    className="min-h-[44px] rounded-md border border-[#E2E8F0] bg-white px-3 py-2 text-sm text-[#0F172A] focus:border-[#2563EB] focus:outline-none"
                  >
                    <option value="">Select Section</option>
                    {formSections.map((s) => (
                      <option key={s.id} value={s.id}>
                        {s.name}
                      </option>
                    ))}
                  </select>
                </label>
              </div>

              <footer className="flex items-center justify-end gap-3 border-t border-[#E2E8F0] pt-4">
                <button
                  type="button"
                  onClick={() => setFormOpen(false)}
                  className="min-h-[44px] rounded-md border border-[#E2E8F0] px-4 py-2 text-sm font-medium text-[#0F172A] hover:bg-[#F1F5F9]"
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  disabled={saving}
                  className="min-h-[44px] rounded-md bg-[#2563EB] px-4 py-2 text-sm font-medium text-white hover:bg-[#1D4ED8] disabled:opacity-50"
                >
                  {saving ? "Saving..." : "Save Student"}
                </button>
              </footer>
            </form>
          </div>
        </div>
      )}

      {/* Deactivate Confirmation */}
      <ConfirmDialog
        open={deactivateTarget !== null}
        title="Deactivate Student"
        message={`Deactivate ${deactivateTarget?.name} (${deactivateTarget?.roll_number})? Their face embeddings will be deactivated for kiosk recognition.`}
        confirmLabel="Deactivate"
        busy={deactivating}
        onConfirm={() => void handleConfirmDeactivate()}
        onCancel={() => setDeactivateTarget(null)}
      />

      {/* Bulk CSV Import Modal */}
      {importOpen && (
        <div
          role="dialog"
          aria-modal="true"
          aria-labelledby="csv-import-title"
          className="fixed inset-0 z-50 flex items-center justify-center bg-[#0F172A]/50 p-4"
        >
          <div className="flex max-h-[90vh] w-full max-w-3xl flex-col overflow-hidden rounded-2xl border border-[#E2E8F0] bg-white shadow-xl">
            <header className="flex items-center justify-between border-b border-[#E2E8F0] px-6 py-4">
              <div>
                <h2
                  id="csv-import-title"
                  className="text-lg font-semibold text-[#0F172A]"
                >
                  Import Students via CSV
                </h2>
                <p className="text-[13px] text-[#475569]">
                  Required: <code className="font-mono">name</code>,{" "}
                  <code className="font-mono">roll_number</code>,{" "}
                  <code className="font-mono">class</code>,{" "}
                  <code className="font-mono">section</code>.
                </p>
              </div>
              <button
                type="button"
                aria-label="Close modal"
                onClick={() => setImportOpen(false)}
                className="flex min-h-[36px] min-w-[36px] items-center justify-center rounded text-[#64748B] hover:text-[#0F172A]"
              >
                <X className="h-4 w-4" aria-hidden="true" />
              </button>
            </header>

            <div className="flex min-h-0 flex-1 flex-col gap-5 overflow-y-auto p-6">
              <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-[#E2E8F0] bg-[#F8FAFC] p-3.5">
                <div className="flex items-center gap-2.5">
                  <FileSpreadsheet
                    className="h-5 w-5 text-[#2563EB]"
                    aria-hidden="true"
                  />
                  <div>
                    <p className="text-xs font-medium text-[#0F172A]">
                      Need the standard column format?
                    </p>
                    <p className="text-[13px] text-[#475569]">
                      name, roll_number, class, section, parent_name, parent_phone
                    </p>
                  </div>
                </div>
                <button
                  type="button"
                  onClick={() => void handleDownloadTemplate()}
                  className="min-h-[36px] rounded border border-[#E2E8F0] bg-white px-3 py-1.5 text-xs font-medium text-[#0F172A] hover:bg-[#F1F5F9]"
                >
                  Download template
                </button>
              </div>

              <div>
                <label className="block text-xs font-medium text-[#0F172A]">
                  Select CSV File
                </label>
                <input
                  type="file"
                  accept=".csv,text/csv"
                  onChange={(e) => void handleCsvFileSelected(e)}
                  className="mt-1.5 block w-full text-sm text-[#475569] file:mr-3 file:rounded-md file:border file:border-[#E2E8F0] file:bg-[#F8FAFC] file:px-3 py-1.5 file:text-xs file:font-medium file:text-[#0F172A] hover:file:bg-[#F1F5F9]"
                />
              </div>

              {importError && (
                <div className="rounded-lg border border-red-200 bg-[#FEF2F2] px-3 py-2 text-xs text-[#991B1B]">
                  {importError}
                </div>
              )}

              {importLoading && (
                <div className="text-sm text-[#475569]">
                  Validating CSV rows...
                </div>
              )}

              {importPreview && (
                <div className="flex flex-wrap items-center gap-2.5">
                  <span className="rounded-full bg-[#F1F5F9] px-2.5 py-1 text-xs font-medium text-[#334155] tabular-nums">
                    Total: {importPreview.total_rows}
                  </span>
                  <span className="rounded-full bg-[#ECFDF5] px-2.5 py-1 text-xs font-medium text-[#065F46] tabular-nums">
                    {importPreview.valid_count} valid rows
                  </span>
                  <span className="rounded-full bg-[#FFFBEB] px-2.5 py-1 text-xs font-medium text-[#92400E] tabular-nums">
                    {importPreview.skipped_count} skipped
                  </span>
                  <span className="rounded-full bg-[#FEF2F2] px-2.5 py-1 text-xs font-medium text-[#991B1B] tabular-nums">
                    {importPreview.failed_count} invalid
                  </span>
                </div>
              )}

              {importResult && (
                <div className="rounded-lg border border-[#E2E8F0] bg-[#F8FAFC] p-3.5">
                  <div className="text-xs font-semibold text-[#0F172A]">
                    Import Summary
                  </div>
                  <div className="mt-2 flex flex-wrap gap-2.5 text-xs">
                    <span className="rounded-full bg-[#ECFDF5] px-2.5 py-1 font-medium text-[#065F46] tabular-nums">
                      Created: {importResult.created_count}
                    </span>
                    <span className="rounded-full bg-[#FFFBEB] px-2.5 py-1 font-medium text-[#92400E] tabular-nums">
                      Skipped: {importResult.skipped_count}
                    </span>
                    <span className="rounded-full bg-[#FEF2F2] px-2.5 py-1 font-medium text-[#991B1B] tabular-nums">
                      Failed: {importResult.failed_count}
                    </span>
                  </div>
                </div>
              )}

              {(importPreview || importResult) && (
                <div className="overflow-x-auto rounded-lg border border-[#E2E8F0]">
                  <table className="w-full border-collapse text-left">
                    <thead>
                      <tr className="border-b border-[#E2E8F0] bg-[#F8FAFC] text-xs font-medium text-[#475569]">
                        <th className="px-3 py-2">Row</th>
                        <th className="px-3 py-2">Student</th>
                        <th className="px-3 py-2">Roll Number</th>
                        <th className="px-3 py-2">Class</th>
                        <th className="px-3 py-2">Section</th>
                        <th className="px-3 py-2">Validation</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-[#E2E8F0]">
                      {(importResult?.rows || importPreview?.rows || []).map(
                        (r) => (
                          <tr
                            key={r.row_number}
                            className={
                              r.status === "INVALID" ? "bg-[#FEF2F2]/40" : ""
                            }
                          >
                            <td className="px-3 py-2 text-[13px] text-[#475569] tabular-nums">
                              {r.row_number}
                            </td>
                            <td className="px-3 py-2 text-[13px] text-[#0F172A]">
                              {r.name || "—"}
                            </td>
                            <td className="px-3 py-2 font-mono text-xs text-[#475569]">
                              {r.roll_number || "—"}
                            </td>
                            <td className="px-3 py-2 text-[13px] text-[#475569]">
                              {r.class_name || "—"}
                            </td>
                            <td className="px-3 py-2 text-[13px] text-[#475569]">
                              {r.section_name || "—"}
                            </td>
                            <td className="px-3 py-2 text-xs">
                              <div className="flex flex-wrap items-center gap-2">
                                <StatusBadge label={r.status} />
                                <span className="text-[#475569]">
                                  {r.errors.length > 0
                                    ? r.errors.join("; ")
                                    : "Ready"}
                                </span>
                              </div>
                            </td>
                          </tr>
                        )
                      )}
                    </tbody>
                  </table>
                </div>
              )}
            </div>

            <footer className="flex items-center justify-end gap-3 border-t border-[#E2E8F0] px-6 py-4">
              <button
                type="button"
                onClick={() => setImportOpen(false)}
                className="min-h-[44px] rounded-md border border-[#E2E8F0] px-4 py-2 text-sm font-medium text-[#0F172A] hover:bg-[#F1F5F9]"
              >
                Close
              </button>
              {importPreview && (
                <button
                  type="button"
                  disabled={importSubmitting || importPreview.valid_count === 0}
                  onClick={() => void handleCommitImport()}
                  className="min-h-[44px] rounded-md bg-[#2563EB] px-4 py-2 text-sm font-medium text-white hover:bg-[#1D4ED8] disabled:opacity-50"
                >
                  {importSubmitting
                    ? "Importing..."
                    : `Import ${importPreview.valid_count} Valid Student${
                        importPreview.valid_count === 1 ? "" : "s"
                      }`}
                </button>
              )}
            </footer>
          </div>
        </div>
      )}
    </DashboardShell>
  );
}
