"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import { DashboardShell } from "@/components/DashboardShell";
import { StatusBadge } from "@/components/StatusBadge";
import { ApiError, apiClient } from "@/lib/api";
import type {
  AttendanceAnalyticsResponse,
  AttendanceRecordItem,
  ClassroomItem,
  SectionItem,
} from "@/lib/types";

export default function AttendancePage() {
  const [items, setItems] = useState<AttendanceRecordItem[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [classes, setClasses] = useState<ClassroomItem[]>([]);
  const [sections, setSections] = useState<SectionItem[]>([]);

  const [dateFrom, setDateFrom] = useState(
    () => new Date().toISOString().slice(0, 10)
  );
  const [dateTo, setDateTo] = useState(
    () => new Date().toISOString().slice(0, 10)
  );
  const [classId, setClassId] = useState("");
  const [sectionId, setSectionId] = useState("");
  const [search, setSearch] = useState("");
  const [loading, setLoading] = useState(true);
  const [exporting, setExporting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [analytics, setAnalytics] = useState<AttendanceAnalyticsResponse | null>(
    null
  );
  const [analyticsLoading, setAnalyticsLoading] = useState(true);
  const [analyticsError, setAnalyticsError] = useState<string | null>(null);
  const analyticsSeqRef = useRef(0);

  const loadFilters = useCallback(async () => {
    try {
      const [cls, secs] = await Promise.all([
        apiClient.listClasses(),
        apiClient.listSections(),
      ]);
      setClasses(cls);
      setSections(secs);
    } catch {
      // ignore
    }
  }, []);

  const dateRangeInvalid = Boolean(dateFrom && dateTo && dateFrom > dateTo);

  const loadAttendance = useCallback(async () => {
    if (dateFrom && dateTo && dateFrom > dateTo) {
      setError("From Date cannot be later than To Date.");
      setItems([]);
      setTotal(0);
      setLoading(false);
      return;
    }
    setLoading(true);
    setError(null);
    try {
      const res = await apiClient.listAttendance({
        date_from: dateFrom || undefined,
        date_to: dateTo || undefined,
        class_id: classId ? Number(classId) : undefined,
        section_id: sectionId ? Number(sectionId) : undefined,
        page,
        limit: 50,
      });
      setItems(res.items);
      setTotal(res.total);
    } catch (err) {
      setError(
        err instanceof ApiError ? err.message : "Failed to load attendance records."
      );
    } finally {
      setLoading(false);
    }
  }, [dateFrom, dateTo, classId, sectionId, page]);

  async function handleExportCsv() {
    if (dateRangeInvalid) {
      setError("From Date cannot be later than To Date.");
      return;
    }
    setExporting(true);
    setError(null);
    try {
      const blob = await apiClient.exportAttendanceCsv({
        date_from: dateFrom || undefined,
        date_to: dateTo || undefined,
        class_id: classId ? Number(classId) : undefined,
        section_id: sectionId ? Number(sectionId) : undefined,
      });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "attendance_report.csv";
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
    } catch (err) {
      setError(
        err instanceof ApiError ? err.message : "Failed to export attendance CSV."
      );
    } finally {
      setExporting(false);
    }
  }

  useEffect(() => {
    void loadFilters();
    void loadAttendance();
  }, [loadFilters, loadAttendance]);

  const loadAnalytics = useCallback(
    async (signal?: AbortSignal) => {
      if (!dateFrom || !dateTo || dateFrom > dateTo) {
        setAnalytics(null);
        setAnalyticsError(
          dateFrom && dateTo && dateFrom > dateTo
            ? "From Date cannot be later than To Date."
            : "Select both From Date and To Date to load analytics."
        );
        setAnalyticsLoading(false);
        return;
      }

      const seq = ++analyticsSeqRef.current;
      setAnalyticsLoading(true);
      setAnalyticsError(null);
      try {
        const res = await apiClient.getAttendanceAnalytics(
          {
            date_from: dateFrom,
            date_to: dateTo,
            class_id: classId ? Number(classId) : undefined,
            section_id: sectionId ? Number(sectionId) : undefined,
          },
          { signal }
        );
        if (seq === analyticsSeqRef.current) {
          setAnalytics(res);
        }
      } catch (err) {
        if (
          signal?.aborted ||
          (err instanceof DOMException && err.name === "AbortError")
        ) {
          return;
        }
        if (seq === analyticsSeqRef.current) {
          setAnalyticsError(
            err instanceof ApiError
              ? err.message
              : "Failed to load attendance analytics."
          );
        }
      } finally {
        if (seq === analyticsSeqRef.current && !signal?.aborted) {
          setAnalyticsLoading(false);
        }
      }
    },
    [dateFrom, dateTo, classId, sectionId]
  );

  useEffect(() => {
    const controller = new AbortController();
    void loadAnalytics(controller.signal);
    return () => controller.abort();
  }, [loadAnalytics]);

  const filterSections = classId
    ? sections.filter((s) => s.class_id === Number(classId))
    : sections;

  const q = search.trim().toLowerCase();
  const visibleItems = q
    ? items.filter(
        (r) =>
          r.student_name.toLowerCase().includes(q) ||
          r.roll_number.toLowerCase().includes(q)
      )
    : items;

  const totalPages = Math.max(1, Math.ceil(total / 50));

  return (
    <DashboardShell>
      <div className="space-y-6">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h1 className="text-2xl font-semibold text-slate-900">
              Attendance Records
            </h1>
            <p className="text-sm text-slate-600">
              View server-confirmed attendance records by date, class, and section.
            </p>
          </div>
          <div className="flex flex-wrap gap-2">
            <button
              type="button"
              onClick={() => void handleExportCsv()}
              disabled={exporting || dateRangeInvalid}
              className="rounded-md bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-800 disabled:opacity-50"
            >
              {exporting ? "Exporting..." : "Export CSV"}
            </button>
            <button
              type="button"
              onClick={() => {
                void loadAttendance();
                void loadAnalytics();
              }}
              disabled={loading || analyticsLoading}
              className="rounded-md border border-slate-300 bg-white px-4 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
            >
              {loading || analyticsLoading ? "Refreshing..." : "Refresh"}
            </button>
          </div>
        </div>

        <div className="flex flex-wrap items-end gap-3 rounded-lg border border-slate-200 bg-white p-4">
          <div>
            <label className="block text-xs font-medium text-slate-600">
              From Date
            </label>
            <input
              type="date"
              value={dateFrom}
              onChange={(e) => {
                setDateFrom(e.target.value);
                setPage(1);
              }}
              className="mt-1 rounded-md border border-slate-300 px-3 py-1.5 text-sm"
            />
          </div>
          <div>
            <label className="block text-xs font-medium text-slate-600">
              To Date
            </label>
            <input
              type="date"
              value={dateTo}
              onChange={(e) => {
                setDateTo(e.target.value);
                setPage(1);
              }}
              className="mt-1 rounded-md border border-slate-300 px-3 py-1.5 text-sm"
            />
          </div>
          <select
            value={classId}
            onChange={(e) => {
              setClassId(e.target.value);
              setSectionId("");
              setPage(1);
            }}
            className="rounded-md border border-slate-300 px-3 py-1.5 text-sm"
          >
            <option value="">All Classes</option>
            {classes.map((c) => (
              <option key={c.id} value={c.id}>
                {c.name}
              </option>
            ))}
          </select>
          <select
            value={sectionId}
            onChange={(e) => {
              setSectionId(e.target.value);
              setPage(1);
            }}
            className="rounded-md border border-slate-300 px-3 py-1.5 text-sm"
          >
            <option value="">All Sections</option>
            {filterSections.map((s) => (
              <option key={s.id} value={s.id}>
                {s.name}
              </option>
            ))}
          </select>
          <input
            type="text"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Filter loaded page by student or roll..."
            className="w-full rounded-md border border-slate-300 px-3 py-1.5 text-sm sm:w-64"
          />
        </div>

        {error && (
          <div className="rounded-md border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">
            {error}
          </div>
        )}

        <div className="overflow-x-auto rounded-lg border border-slate-200 bg-white">
          <table className="w-full text-left text-sm">
            <thead>
              <tr className="border-b border-slate-200 bg-slate-50 text-xs uppercase text-slate-500">
                <th className="px-4 py-3">Roll Number</th>
                <th className="px-4 py-3">Student</th>
                <th className="px-4 py-3">Class / Section</th>
                <th className="px-4 py-3">Date</th>
                <th className="px-4 py-3">Check-in Time</th>
                <th className="px-4 py-3">Status</th>
                <th className="px-4 py-3">Verification</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {loading ? (
                <tr>
                  <td colSpan={7} className="px-4 py-6 text-center text-slate-500">
                    Loading attendance records...
                  </td>
                </tr>
              ) : visibleItems.length === 0 ? (
                <tr>
                  <td colSpan={7} className="px-4 py-6 text-center text-slate-500">
                    No attendance records found.
                  </td>
                </tr>
              ) : (
                visibleItems.map((rec) => (
                  <tr key={rec.id} className="hover:bg-slate-50/70">
                    <td className="px-4 py-3 font-medium text-slate-900">
                      {rec.roll_number}
                    </td>
                    <td className="px-4 py-3 text-slate-900">{rec.student_name}</td>
                    <td className="px-4 py-3 text-slate-600">
                      {rec.class_name} / {rec.section_name}
                    </td>
                    <td className="px-4 py-3 text-slate-600">
                      {rec.attendance_date}
                    </td>
                    <td className="px-4 py-3 text-slate-600">
                      {rec.check_in_time
                        ? new Date(rec.check_in_time).toLocaleString()
                        : "-"}
                    </td>
                    <td className="px-4 py-3">
                      <StatusBadge label={rec.status ? "Present" : "Absent"} />
                    </td>
                    <td className="px-4 py-3">
                      <span className="inline-flex rounded bg-emerald-50 px-2 py-0.5 text-xs font-medium text-emerald-700">
                        Server Confirmed
                      </span>
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>

        <div className="flex items-center justify-between text-sm text-slate-600">
          <span>
            Page {page} of {totalPages} ({total} total)
          </span>
          <div className="flex gap-2">
            <button
              type="button"
              disabled={page <= 1}
              onClick={() => setPage((p) => Math.max(1, p - 1))}
              className="rounded border border-slate-300 bg-white px-3 py-1 disabled:opacity-50"
            >
              Previous
            </button>
            <button
              type="button"
              disabled={page >= totalPages}
              onClick={() => setPage((p) => p + 1)}
              className="rounded border border-slate-300 bg-white px-3 py-1 disabled:opacity-50"
            >
              Next
            </button>
          </div>
        </div>

        {/* Class & Section Attendance Analytics */}
        <section className="space-y-4 rounded-lg border border-slate-200 bg-white p-5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h2 className="text-lg font-semibold text-slate-900">
                Class & Section Attendance Analytics
              </h2>
              <p className="text-xs text-slate-500">
                Calculated from recorded attendance entries in the selected range.
                Classes below{" "}
                {analytics?.low_attendance_threshold ?? 75}% are flagged as low
                attendance.
              </p>
            </div>
          </div>

          {analyticsError && (
            <div className="rounded-md border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-700">
              {analyticsError}
            </div>
          )}

          {analyticsLoading ? (
            <p className="text-sm text-slate-500">Loading analytics...</p>
          ) : !analytics ? (
            <p className="text-sm text-slate-500">
              No analytics available for the selected filters.
            </p>
          ) : (
            <div className="space-y-6">
              {/* Overall Summary Cards */}
              <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
                <div className="rounded-md border border-slate-200 bg-slate-50 p-4">
                  <p className="text-xs font-medium uppercase text-slate-500">
                    Enrolled Students
                  </p>
                  <p className="mt-1 text-2xl font-semibold text-slate-900">
                    {analytics.overall.enrolled_students}
                  </p>
                </div>
                <div className="rounded-md border border-slate-200 bg-slate-50 p-4">
                  <p className="text-xs font-medium uppercase text-slate-500">
                    Students with Records
                  </p>
                  <p className="mt-1 text-2xl font-semibold text-slate-900">
                    {analytics.overall.students_with_records}
                  </p>
                </div>
                <div className="rounded-md border border-slate-200 bg-slate-50 p-4">
                  <p className="text-xs font-medium uppercase text-slate-500">
                    Present / Absent Records
                  </p>
                  <p className="mt-1 text-2xl font-semibold text-slate-900">
                    {analytics.overall.present_records} /{" "}
                    {analytics.overall.absent_records}
                  </p>
                </div>
                <div className="rounded-md border border-slate-200 bg-slate-50 p-4">
                  <p className="text-xs font-medium uppercase text-slate-500">
                    Overall Attendance %
                  </p>
                  <p className="mt-1 text-2xl font-semibold text-slate-900">
                    {analytics.overall.total_records > 0
                      ? `${analytics.overall.attendance_rate.toFixed(1)}%`
                      : "No Data"}
                  </p>
                </div>
              </div>

              <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
                {/* Class-wise Table */}
                <div className="overflow-x-auto rounded-md border border-slate-200">
                  <div className="border-b border-slate-200 bg-slate-50 px-3 py-2 text-xs font-semibold uppercase text-slate-600">
                    Class-wise Attendance
                  </div>
                  <table className="w-full text-left text-xs">
                    <thead>
                      <tr className="border-b border-slate-200 bg-slate-50/50 text-slate-500">
                        <th className="px-3 py-2">Class</th>
                        <th className="px-3 py-2">Enrolled / Recorded</th>
                        <th className="px-3 py-2">Present / Total</th>
                        <th className="px-3 py-2">Rate</th>
                        <th className="px-3 py-2">Flag</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-100">
                      {analytics.classes.length === 0 ? (
                        <tr>
                          <td
                            colSpan={5}
                            className="px-3 py-4 text-center text-slate-500"
                          >
                            No classes found.
                          </td>
                        </tr>
                      ) : (
                        analytics.classes.map((cls) => (
                          <tr key={cls.class_id}>
                            <td className="px-3 py-2 font-medium text-slate-900">
                              {cls.class_name}
                            </td>
                            <td className="px-3 py-2 text-slate-600">
                              {cls.enrolled_students} / {cls.students_with_records}
                            </td>
                            <td className="px-3 py-2 text-slate-600">
                              {cls.present_records} / {cls.total_records}
                            </td>
                            <td className="px-3 py-2 font-medium text-slate-900">
                              {cls.total_records > 0
                                ? `${cls.attendance_rate.toFixed(1)}%`
                                : "—"}
                            </td>
                            <td className="px-3 py-2">
                              {cls.total_records === 0 ? (
                                <span className="rounded-full border border-slate-200 bg-slate-100 px-2 py-0.5 text-[11px] font-medium text-slate-600">
                                  No Recorded Data
                                </span>
                              ) : cls.low_attendance ? (
                                <span className="rounded-full border border-amber-200 bg-amber-50 px-2 py-0.5 text-[11px] font-medium text-amber-700">
                                  Low (&lt;{analytics.low_attendance_threshold}%)
                                </span>
                              ) : (
                                <span className="rounded-full border border-emerald-200 bg-emerald-50 px-2 py-0.5 text-[11px] font-medium text-emerald-700">
                                  Healthy
                                </span>
                              )}
                            </td>
                          </tr>
                        ))
                      )}
                    </tbody>
                  </table>
                </div>

                {/* Section-wise Table */}
                <div className="overflow-x-auto rounded-md border border-slate-200">
                  <div className="border-b border-slate-200 bg-slate-50 px-3 py-2 text-xs font-semibold uppercase text-slate-600">
                    Section-wise Attendance
                  </div>
                  <table className="w-full text-left text-xs">
                    <thead>
                      <tr className="border-b border-slate-200 bg-slate-50/50 text-slate-500">
                        <th className="px-3 py-2">Class / Section</th>
                        <th className="px-3 py-2">Enrolled / Recorded</th>
                        <th className="px-3 py-2">Present / Total</th>
                        <th className="px-3 py-2">Rate</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-100">
                      {analytics.sections.length === 0 ? (
                        <tr>
                          <td
                            colSpan={4}
                            className="px-3 py-4 text-center text-slate-500"
                          >
                            No sections found.
                          </td>
                        </tr>
                      ) : (
                        analytics.sections.map((sec) => (
                          <tr key={sec.section_id}>
                            <td className="px-3 py-2 font-medium text-slate-900">
                              {sec.class_name} / {sec.section_name}
                            </td>
                            <td className="px-3 py-2 text-slate-600">
                              {sec.enrolled_students} / {sec.students_with_records}
                            </td>
                            <td className="px-3 py-2 text-slate-600">
                              {sec.present_records} / {sec.total_records}
                            </td>
                            <td className="px-3 py-2 font-medium text-slate-900">
                              {sec.total_records > 0
                                ? `${sec.attendance_rate.toFixed(1)}%`
                                : "No Data"}
                            </td>
                          </tr>
                        ))
                      )}
                    </tbody>
                  </table>
                </div>
              </div>

              {/* Daily Attendance Trend Chart */}
              <div className="rounded-md border border-slate-200 p-4">
                <div className="text-xs font-semibold uppercase text-slate-600">
                  Daily Attendance Trend
                </div>
                {analytics.daily_trends.length === 0 ? (
                  <p className="mt-3 text-xs text-slate-500">
                    No recorded attendance dates in the selected range.
                  </p>
                ) : (
                  <div className="mt-3 space-y-2">
                    {analytics.daily_trends.map((d) => (
                      <div
                        key={d.attendance_date}
                        className="flex items-center gap-3 text-xs"
                      >
                        <span className="w-24 shrink-0 font-mono text-slate-600">
                          {d.attendance_date}
                        </span>
                        <div className="h-4 flex-1 overflow-hidden rounded bg-slate-100">
                          <div
                            className={`h-full ${
                              d.attendance_rate <
                              analytics.low_attendance_threshold
                                ? "bg-amber-500"
                                : "bg-emerald-600"
                            }`}
                            style={{
                              width: `${Math.min(100, Math.max(0, d.attendance_rate))}%`,
                            }}
                          />
                        </div>
                        <span className="w-28 shrink-0 text-right font-medium text-slate-700">
                          {d.attendance_rate.toFixed(1)}% ({d.present_records}/
                          {d.total_records})
                        </span>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </div>
          )}
        </section>
      </div>
    </DashboardShell>
  );
}
