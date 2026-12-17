"use client";

import React, { useCallback, useEffect, useState } from "react";
import { DashboardShell } from "@/components/DashboardShell";
import { StatusBadge } from "@/components/StatusBadge";
import { ApiError, apiClient } from "@/lib/api";
import type {
  AttendanceRecordItem,
  DailyAttendanceSummaryResponse,
  DashboardResponse,
  DeviceSummary,
} from "@/lib/types";

export default function DashboardPage() {
  const [dashboard, setDashboard] = useState<DashboardResponse | null>(null);
  const [summary, setSummary] = useState<DailyAttendanceSummaryResponse | null>(null);
  const [todayItems, setTodayItems] = useState<AttendanceRecordItem[]>([]);
  const [devices, setDevices] = useState<DeviceSummary[] | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const loadData = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [dashRes, sumRes] = await Promise.all([
        apiClient.getDashboard(),
        apiClient.getDailyAttendanceSummary(),
      ]);
      setDashboard(dashRes);
      setSummary(sumRes);

      try {
        const attRes = await apiClient.listAttendance({
          attendance_date: sumRes.attendance_date,
          page: 1,
          limit: 100,
        });
        setTodayItems(attRes.items);
      } catch {
        setTodayItems([]);
      }

      try {
        const devRes = await apiClient.listDevices();
        setDevices(devRes);
      } catch {
        // Non-admin roles may not have access to /devices
        setDevices(null);
      }
    } catch (err) {
      setError(
        err instanceof ApiError ? err.message : "Failed to load dashboard data."
      );
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadData();
  }, [loadData]);

  const classCounts = todayItems.reduce<Record<string, number>>((acc, item) => {
    const key = item.class_name || "Unassigned";
    acc[key] = (acc[key] || 0) + 1;
    return acc;
  }, {});

  const activeDevices = devices
    ? devices.filter((d) => d.status === "ACTIVE").length
    : null;
  const latestSeen = devices
    ? devices
        .map((d) => d.last_seen_at)
        .filter((v): v is string => Boolean(v))
        .sort()
        .at(-1) || null
    : null;

  return (
    <DashboardShell>
      <div className="space-y-6">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h1 className="text-2xl font-semibold text-slate-900">
              Institute Dashboard
            </h1>
            <p className="text-sm text-slate-600">
              {summary
                ? `Overview for ${summary.attendance_date} (${summary.timezone})`
                : "Daily attendance and device overview"}
            </p>
          </div>
          <button
            type="button"
            onClick={() => void loadData()}
            disabled={loading}
            className="rounded-md border border-slate-300 bg-white px-4 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
          >
            {loading ? "Refreshing..." : "Refresh"}
          </button>
        </div>

        {error && (
          <div className="rounded-md border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">
            {error}
          </div>
        )}

        {/* KPI Cards */}
        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
          <div className="rounded-lg border border-slate-200 bg-white p-5">
            <p className="text-xs font-medium uppercase tracking-wide text-slate-500">
              Total Students
            </p>
            <p className="mt-2 text-2xl font-semibold text-slate-900">
              {summary ? summary.total_active_students : dashboard ? dashboard.students : "Unavailable"}
            </p>
          </div>

          <div className="rounded-lg border border-slate-200 bg-white p-5">
            <p className="text-xs font-medium uppercase tracking-wide text-slate-500">
              Marked Today
            </p>
            <p className="mt-2 text-2xl font-semibold text-slate-900">
              {summary
                ? `${summary.present_count} (${summary.attendance_rate.toFixed(1)}%)`
                : dashboard
                ? dashboard.today_attendance
                : "Unavailable"}
            </p>
          </div>

          <div className="rounded-lg border border-slate-200 bg-white p-5">
            <p className="text-xs font-medium uppercase tracking-wide text-slate-500">
              Present / Absent
            </p>
            <p className="mt-2 text-2xl font-semibold text-slate-900">
              {summary
                ? `${summary.present_count} / ${summary.absent_count}`
                : "Unavailable"}
            </p>
          </div>

          <div className="rounded-lg border border-slate-200 bg-white p-5">
            <p className="text-xs font-medium uppercase tracking-wide text-slate-500">
              Devices (Active / Total)
            </p>
            <p className="mt-2 text-2xl font-semibold text-slate-900">
              {devices !== null ? `${activeDevices} / ${devices.length}` : "Unavailable"}
            </p>
            <p className="mt-1 text-xs text-slate-500">
              {latestSeen
                ? `Last seen: ${new Date(latestSeen).toLocaleString()}`
                : "Last seen: Unavailable"}
            </p>
          </div>
        </div>

        <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
          {/* Class-wise Attendance Overview */}
          <div className="rounded-lg border border-slate-200 bg-white p-5">
            <h2 className="text-base font-semibold text-slate-900">
              Class-wise Marked Attendance Today
            </h2>
            {loading ? (
              <p className="mt-4 text-sm text-slate-500">Loading...</p>
            ) : Object.keys(classCounts).length === 0 ? (
              <p className="mt-4 text-sm text-slate-500">
                No attendance marked yet today.
              </p>
            ) : (
              <div className="mt-4 overflow-x-auto">
                <table className="w-full text-left text-sm">
                  <thead>
                    <tr className="border-b border-slate-200 text-xs uppercase text-slate-500">
                      <th className="py-2 pr-4">Class</th>
                      <th className="py-2">Marked Present</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-100">
                    {Object.entries(classCounts)
                      .sort(([a], [b]) => a.localeCompare(b))
                      .map(([clsName, count]) => (
                        <tr key={clsName}>
                          <td className="py-2.5 pr-4 font-medium text-slate-900">
                            {clsName}
                          </td>
                          <td className="py-2.5 text-slate-700">{count}</td>
                        </tr>
                      ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>

          {/* Recent Attendance Activity */}
          <div className="rounded-lg border border-slate-200 bg-white p-5">
            <h2 className="text-base font-semibold text-slate-900">
              Recent Attendance Activity
            </h2>
            {loading ? (
              <p className="mt-4 text-sm text-slate-500">Loading...</p>
            ) : !dashboard || dashboard.recent_attendance.length === 0 ? (
              <p className="mt-4 text-sm text-slate-500">
                No recent attendance activity.
              </p>
            ) : (
              <ul className="mt-4 divide-y divide-slate-100">
                {dashboard.recent_attendance.map((item, idx) => (
                  <li
                    key={`${item.student_name}-${item.check_in_time}-${idx}`}
                    className="flex items-center justify-between py-2.5 text-sm"
                  >
                    <span className="font-medium text-slate-900">
                      {item.student_name}
                    </span>
                    <div className="flex items-center gap-2">
                      <span className="text-xs text-slate-500">
                        {item.check_in_time}
                      </span>
                      <StatusBadge label="Present" />
                    </div>
                  </li>
                ))}
              </ul>
            )}
          </div>
        </div>
      </div>
    </DashboardShell>
  );
}
