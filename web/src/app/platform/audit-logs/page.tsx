"use client";

import React, { useCallback, useEffect, useState } from "react";
import { PlatformShell } from "@/components/PlatformShell";
import { ApiError, apiClient } from "@/lib/api";
import type { InstituteListItem, PlatformAuditLogItem } from "@/lib/types";

export default function PlatformAuditLogsPage() {
  const [items, setItems] = useState<PlatformAuditLogItem[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [institutes, setInstitutes] = useState<InstituteListItem[]>([]);

  const [actionFilter, setActionFilter] = useState("");
  const [instituteId, setInstituteId] = useState("");
  const [actorType, setActorType] = useState<"" | "user" | "device">("");
  const [dateFrom, setDateFrom] = useState("");
  const [dateTo, setDateTo] = useState("");

  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const loadInstitutes = useCallback(async () => {
    try {
      const list = await apiClient.platformListInstitutes({ page: 1, limit: 100 });
      setInstitutes(list);
    } catch {
      // non-fatal for filter dropdown
    }
  }, []);

  const loadAuditLogs = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await apiClient.platformListAuditLogs({
        action: actionFilter.trim() || undefined,
        institute_id: instituteId ? Number(instituteId) : undefined,
        actor_type: actorType || undefined,
        date_from: dateFrom || undefined,
        date_to: dateTo || undefined,
        page,
        limit: 20,
      });
      setItems(res.items);
      setTotal(res.total);
    } catch (err) {
      setError(
        err instanceof ApiError ? err.message : "Failed to load audit logs."
      );
    } finally {
      setLoading(false);
    }
  }, [actionFilter, instituteId, actorType, dateFrom, dateTo, page]);

  useEffect(() => {
    void loadInstitutes();
  }, [loadInstitutes]);

  useEffect(() => {
    void loadAuditLogs();
  }, [loadAuditLogs]);

  function handleReset() {
    setActionFilter("");
    setInstituteId("");
    setActorType("");
    setDateFrom("");
    setDateTo("");
    setPage(1);
  }

  const totalPages = Math.max(1, Math.ceil(total / 20));

  function formatActor(log: PlatformAuditLogItem): string {
    if (log.actor_user_id !== null && log.actor_user_id !== undefined) {
      return log.actor_user_email
        ? `User: ${log.actor_user_email}`
        : `User #${log.actor_user_id}`;
    }
    if (log.actor_device_id !== null && log.actor_device_id !== undefined) {
      return log.actor_device_identifier
        ? `Device: ${log.actor_device_identifier}`
        : `Device #${log.actor_device_id}`;
    }
    return "-";
  }

  return (
    <PlatformShell>
      <div className="space-y-6">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h1 className="text-2xl font-semibold text-slate-900">
              Platform Audit Logs
            </h1>
            <p className="text-sm text-slate-600">
              Immutable security, lifecycle, and synchronization audit trail.
            </p>
          </div>
          <button
            type="button"
            onClick={() => void loadAuditLogs()}
            disabled={loading}
            className="rounded-md border border-slate-300 bg-white px-4 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
          >
            {loading ? "Refreshing..." : "Refresh"}
          </button>
        </div>

        {/* Filters */}
        <div className="flex flex-wrap items-end gap-3 rounded-lg border border-slate-200 bg-white p-4">
          <div>
            <label className="block text-xs font-medium uppercase text-slate-500">
              Action
            </label>
            <input
              type="text"
              value={actionFilter}
              onChange={(e) => {
                setActionFilter(e.target.value);
                setPage(1);
              }}
              placeholder="e.g. INSTITUTE_APPROVED"
              className="mt-1 w-52 rounded-md border border-slate-300 px-3 py-1.5 text-sm"
            />
          </div>

          <div>
            <label className="block text-xs font-medium uppercase text-slate-500">
              Institute
            </label>
            <select
              value={instituteId}
              onChange={(e) => {
                setInstituteId(e.target.value);
                setPage(1);
              }}
              className="mt-1 rounded-md border border-slate-300 px-3 py-1.5 text-sm"
            >
              <option value="">All Institutes</option>
              {institutes.map((inst) => (
                <option key={inst.id} value={inst.id}>
                  {inst.name}
                </option>
              ))}
            </select>
          </div>

          <div>
            <label className="block text-xs font-medium uppercase text-slate-500">
              Actor Type
            </label>
            <select
              value={actorType}
              onChange={(e) => {
                setActorType(e.target.value as "" | "user" | "device");
                setPage(1);
              }}
              className="mt-1 rounded-md border border-slate-300 px-3 py-1.5 text-sm"
            >
              <option value="">All Actors</option>
              <option value="user">User</option>
              <option value="device">Device</option>
            </select>
          </div>

          <div>
            <label className="block text-xs font-medium uppercase text-slate-500">
              From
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
            <label className="block text-xs font-medium uppercase text-slate-500">
              To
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

          <button
            type="button"
            onClick={handleReset}
            className="rounded-md border border-slate-300 bg-white px-3 py-1.5 text-sm font-medium text-slate-700 hover:bg-slate-50"
          >
            Reset
          </button>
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
                <th className="px-4 py-3">Timestamp</th>
                <th className="px-4 py-3">Action</th>
                <th className="px-4 py-3">Actor</th>
                <th className="px-4 py-3">Institute</th>
                <th className="px-4 py-3">Target</th>
                <th className="px-4 py-3">Details</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {loading ? (
                <tr>
                  <td colSpan={6} className="px-4 py-6 text-center text-slate-500">
                    Loading audit logs...
                  </td>
                </tr>
              ) : items.length === 0 ? (
                <tr>
                  <td colSpan={6} className="px-4 py-6 text-center text-slate-500">
                    No audit records match the current filters.
                  </td>
                </tr>
              ) : (
                items.map((log) => (
                  <tr key={log.id} className="hover:bg-slate-50/70">
                    <td className="whitespace-nowrap px-4 py-3 text-xs text-slate-600">
                      {new Date(log.created_at).toLocaleString()}
                    </td>
                    <td className="px-4 py-3 font-mono text-xs font-medium text-slate-900">
                      {log.action}
                    </td>
                    <td className="px-4 py-3 text-slate-700">
                      {formatActor(log)}
                    </td>
                    <td className="px-4 py-3 text-slate-600">
                      {log.institute_name ||
                        (log.institute_id ? `Institute #${log.institute_id}` : "Platform")}
                    </td>
                    <td className="px-4 py-3 text-xs text-slate-600">
                      {log.entity_type}
                      {log.entity_id ? ` #${log.entity_id}` : ""}
                    </td>
                    <td className="max-w-xs truncate px-4 py-3 font-mono text-xs text-slate-500">
                      {log.details ? JSON.stringify(log.details) : "-"}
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
      </div>
    </PlatformShell>
  );
}
