"use client";

import React, { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { PlatformShell } from "@/components/PlatformShell";
import { StatusBadge } from "@/components/StatusBadge";
import { ApiError, apiClient } from "@/lib/api";
import type { InstituteListItem } from "@/lib/types";

export default function PlatformOverviewPage() {
  const [institutes, setInstitutes] = useState<InstituteListItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const loadData = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const list = await apiClient.platformListInstitutes({ page: 1, limit: 100 });
      setInstitutes(list);
    } catch (err) {
      setError(
        err instanceof ApiError ? err.message : "Failed to load platform overview."
      );
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadData();
  }, [loadData]);

  const approvedCount = institutes.filter((i) => i.status === "APPROVED").length;
  const pendingCount = institutes.filter((i) => i.status === "PENDING").length;
  const rejectedCount = institutes.filter((i) => i.status === "REJECTED").length;
  const suspendedCount = institutes.filter((i) => i.status === "SUSPENDED").length;

  return (
    <PlatformShell>
      <div className="space-y-6">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h1 className="text-2xl font-semibold text-slate-900">
              Platform Overview
            </h1>
            <p className="text-sm text-slate-600">
              Cross-tenant institute registrations and platform status.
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

        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
          <div className="rounded-lg border border-slate-200 bg-white p-5">
            <p className="text-xs font-medium uppercase tracking-wide text-slate-500">
              Total Institutes
            </p>
            <p className="mt-2 text-2xl font-semibold text-slate-900">
              {loading ? "..." : institutes.length}
            </p>
          </div>
          <div className="rounded-lg border border-slate-200 bg-white p-5">
            <p className="text-xs font-medium uppercase tracking-wide text-slate-500">
              Approved Institutes
            </p>
            <p className="mt-2 text-2xl font-semibold text-emerald-700">
              {loading ? "..." : approvedCount}
            </p>
          </div>
          <div className="rounded-lg border border-slate-200 bg-white p-5">
            <p className="text-xs font-medium uppercase tracking-wide text-slate-500">
              Pending Approvals
            </p>
            <p className="mt-2 text-2xl font-semibold text-amber-700">
              {loading ? "..." : pendingCount}
            </p>
          </div>
          <div className="rounded-lg border border-slate-200 bg-white p-5">
            <p className="text-xs font-medium uppercase tracking-wide text-slate-500">
              Rejected / Suspended
            </p>
            <p className="mt-2 text-2xl font-semibold text-slate-900">
              {loading ? "..." : `${rejectedCount} / ${suspendedCount}`}
            </p>
          </div>
        </div>

        {/* Platform-wide metrics not exposed by backend */}
        <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
          <div className="rounded-lg border border-dashed border-slate-300 bg-white p-4">
            <p className="text-xs font-medium uppercase text-slate-500">
              Total Registered Users
            </p>
            <p className="mt-1 text-sm font-medium text-slate-600">
              Unavailable (no platform user-count endpoint)
            </p>
          </div>
          <div className="rounded-lg border border-dashed border-slate-300 bg-white p-4">
            <p className="text-xs font-medium uppercase text-slate-500">
              Total Registered Students
            </p>
            <p className="mt-1 text-sm font-medium text-slate-600">
              Unavailable (no platform student-count endpoint)
            </p>
          </div>
          <div className="rounded-lg border border-dashed border-slate-300 bg-white p-4">
            <p className="text-xs font-medium uppercase text-slate-500">
              Active Attendance Devices
            </p>
            <p className="mt-1 text-sm font-medium text-slate-600">
              Unavailable (no platform device-count endpoint)
            </p>
          </div>
        </div>

        <div className="rounded-lg border border-slate-200 bg-white p-5">
          <div className="flex items-center justify-between">
            <h2 className="text-base font-semibold text-slate-900">
              Recent Institute Registrations
            </h2>
            <Link
              href="/platform/institutes"
              className="text-sm font-medium text-indigo-700 hover:underline"
            >
              View all
            </Link>
          </div>
          {loading ? (
            <p className="mt-4 text-sm text-slate-500">Loading...</p>
          ) : institutes.length === 0 ? (
            <p className="mt-4 text-sm text-slate-500">
              No institutes registered yet.
            </p>
          ) : (
            <div className="mt-4 overflow-x-auto">
              <table className="w-full text-left text-sm">
                <thead>
                  <tr className="border-b border-slate-200 text-xs uppercase text-slate-500">
                    <th className="py-2 pr-4">Name</th>
                    <th className="py-2 pr-4">Slug</th>
                    <th className="py-2 pr-4">Email</th>
                    <th className="py-2 pr-4">Status</th>
                    <th className="py-2">Registered</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100">
                  {institutes.slice(0, 8).map((inst) => (
                    <tr key={inst.id}>
                      <td className="py-2.5 pr-4 font-medium text-slate-900">
                        {inst.name}
                      </td>
                      <td className="py-2.5 pr-4 font-mono text-xs text-slate-600">
                        {inst.slug}
                      </td>
                      <td className="py-2.5 pr-4 text-slate-600">{inst.email}</td>
                      <td className="py-2.5 pr-4">
                        <StatusBadge label={inst.status} />
                      </td>
                      <td className="py-2.5 text-slate-600">
                        {new Date(inst.created_at).toLocaleDateString()}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      </div>
    </PlatformShell>
  );
}
