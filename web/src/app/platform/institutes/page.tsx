"use client";

import React, { useCallback, useEffect, useState } from "react";
import { ConfirmDialog } from "@/components/ConfirmDialog";
import { PlatformShell } from "@/components/PlatformShell";
import { StatusBadge } from "@/components/StatusBadge";
import { ApiError, apiClient } from "@/lib/api";
import type {
  InstituteDetailResponse,
  InstituteListItem,
  InstituteStatus,
} from "@/lib/types";

type PlatformAction =
  | { type: "approve"; inst: InstituteListItem }
  | { type: "reactivate"; inst: InstituteListItem }
  | { type: "reject"; inst: InstituteListItem }
  | { type: "suspend"; inst: InstituteListItem };

export default function PlatformInstitutesPage() {
  const [institutes, setInstitutes] = useState<InstituteListItem[]>([]);
  const [statusFilter, setStatusFilter] = useState<"" | InstituteStatus>("");
  const [search, setSearch] = useState("");
  const [page, setPage] = useState(1);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const [detail, setDetail] = useState<InstituteDetailResponse | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);

  const [pendingAction, setPendingAction] = useState<PlatformAction | null>(null);
  const [reasonInput, setReasonInput] = useState("");
  const [actionBusy, setActionBusy] = useState(false);

  const loadInstitutes = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const list = await apiClient.platformListInstitutes({
        status: statusFilter || undefined,
        page,
        limit: 20,
      });
      setInstitutes(list);
    } catch (err) {
      setError(
        err instanceof ApiError ? err.message : "Failed to load institutes."
      );
    } finally {
      setLoading(false);
    }
  }, [statusFilter, page]);

  useEffect(() => {
    void loadInstitutes();
  }, [loadInstitutes]);

  async function openDetail(id: number) {
    setDetailLoading(true);
    setError(null);
    try {
      const res = await apiClient.platformGetInstitute(id);
      setDetail(res);
    } catch (err) {
      setError(
        err instanceof ApiError ? err.message : "Failed to load institute details."
      );
    } finally {
      setDetailLoading(false);
    }
  }

  async function executeAction() {
    if (!pendingAction) {
      return;
    }
    setActionBusy(true);
    setError(null);
    setNotice(null);
    try {
      const { type, inst } = pendingAction;
      let res;
      if (type === "approve") {
        res = await apiClient.platformApproveInstitute(inst.id);
      } else if (type === "reactivate") {
        res = await apiClient.platformReactivateInstitute(inst.id);
      } else if (type === "reject") {
        res = await apiClient.platformRejectInstitute(inst.id, reasonInput);
      } else {
        res = await apiClient.platformSuspendInstitute(inst.id, reasonInput);
      }
      setNotice(res.message);
      setPendingAction(null);
      setReasonInput("");
      await loadInstitutes();
    } catch (err) {
      setError(
        err instanceof ApiError ? err.message : "Institute status change failed."
      );
      setPendingAction(null);
    } finally {
      setActionBusy(false);
    }
  }

  const q = search.trim().toLowerCase();
  const visible = q
    ? institutes.filter(
        (i) =>
          i.name.toLowerCase().includes(q) ||
          i.email.toLowerCase().includes(q) ||
          i.slug.toLowerCase().includes(q)
      )
    : institutes;

  const isReasonAction =
    pendingAction?.type === "reject" || pendingAction?.type === "suspend";

  return (
    <PlatformShell>
      <div className="space-y-6">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h1 className="text-2xl font-semibold text-slate-900">
              Institute Management
            </h1>
            <p className="text-sm text-slate-600">
              Inspect registered institutes and manage lifecycle states.
            </p>
          </div>
          <button
            type="button"
            onClick={() => void loadInstitutes()}
            disabled={loading}
            className="rounded-md border border-slate-300 bg-white px-4 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
          >
            Refresh
          </button>
        </div>

        <div className="flex flex-wrap items-center gap-3 rounded-lg border border-slate-200 bg-white p-4">
          <input
            type="text"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Search loaded page by name, email, or slug..."
            className="w-full rounded-md border border-slate-300 px-3 py-1.5 text-sm sm:w-72"
          />
          <select
            value={statusFilter}
            onChange={(e) => {
              setStatusFilter(e.target.value as "" | InstituteStatus);
              setPage(1);
            }}
            className="rounded-md border border-slate-300 px-3 py-1.5 text-sm"
          >
            <option value="">All Statuses</option>
            <option value="PENDING">PENDING</option>
            <option value="APPROVED">APPROVED</option>
            <option value="SUSPENDED">SUSPENDED</option>
            <option value="REJECTED">REJECTED</option>
          </select>
        </div>

        {notice && (
          <div className="rounded-md border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-800">
            {notice}
          </div>
        )}
        {error && (
          <div className="rounded-md border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">
            {error}
          </div>
        )}

        <div className="overflow-x-auto rounded-lg border border-slate-200 bg-white">
          <table className="w-full text-left text-sm">
            <thead>
              <tr className="border-b border-slate-200 bg-slate-50 text-xs uppercase text-slate-500">
                <th className="px-4 py-3">Name</th>
                <th className="px-4 py-3">Slug</th>
                <th className="px-4 py-3">Email</th>
                <th className="px-4 py-3">Status</th>
                <th className="px-4 py-3">Registered</th>
                <th className="px-4 py-3 text-right">Actions</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {loading ? (
                <tr>
                  <td colSpan={6} className="px-4 py-6 text-center text-slate-500">
                    Loading institutes...
                  </td>
                </tr>
              ) : visible.length === 0 ? (
                <tr>
                  <td colSpan={6} className="px-4 py-6 text-center text-slate-500">
                    No institutes match the current filters.
                  </td>
                </tr>
              ) : (
                visible.map((inst) => (
                  <tr key={inst.id} className="hover:bg-slate-50/70">
                    <td className="px-4 py-3 font-medium text-slate-900">
                      {inst.name}
                    </td>
                    <td className="px-4 py-3 font-mono text-xs text-slate-600">
                      {inst.slug}
                    </td>
                    <td className="px-4 py-3 text-slate-600">{inst.email}</td>
                    <td className="px-4 py-3">
                      <StatusBadge label={inst.status} />
                    </td>
                    <td className="px-4 py-3 text-slate-600">
                      {new Date(inst.created_at).toLocaleDateString()}
                    </td>
                    <td className="px-4 py-3 text-right">
                      <div className="inline-flex flex-wrap justify-end gap-1.5">
                        <button
                          type="button"
                          onClick={() => void openDetail(inst.id)}
                          className="rounded border border-slate-300 px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50"
                        >
                          Details
                        </button>
                        {inst.status === "PENDING" && (
                          <>
                            <button
                              type="button"
                              onClick={() =>
                                setPendingAction({ type: "approve", inst })
                              }
                              className="rounded border border-emerald-200 bg-emerald-50 px-2.5 py-1 text-xs font-medium text-emerald-700 hover:bg-emerald-100"
                            >
                              Approve
                            </button>
                            <button
                              type="button"
                              onClick={() => {
                                setReasonInput("");
                                setPendingAction({ type: "reject", inst });
                              }}
                              className="rounded border border-red-200 bg-red-50 px-2.5 py-1 text-xs font-medium text-red-700 hover:bg-red-100"
                            >
                              Reject
                            </button>
                          </>
                        )}
                        {inst.status === "APPROVED" && (
                          <button
                            type="button"
                            onClick={() => {
                              setReasonInput("");
                              setPendingAction({ type: "suspend", inst });
                            }}
                            className="rounded border border-amber-200 bg-amber-50 px-2.5 py-1 text-xs font-medium text-amber-700 hover:bg-amber-100"
                          >
                            Suspend
                          </button>
                        )}
                        {inst.status === "SUSPENDED" && (
                          <button
                            type="button"
                            onClick={() =>
                              setPendingAction({ type: "reactivate", inst })
                            }
                            className="rounded border border-emerald-200 bg-emerald-50 px-2.5 py-1 text-xs font-medium text-emerald-700 hover:bg-emerald-100"
                          >
                            Reactivate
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

        <div className="flex items-center justify-between text-sm text-slate-600">
          <span>Page {page}</span>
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
              disabled={institutes.length < 20}
              onClick={() => setPage((p) => p + 1)}
              className="rounded border border-slate-300 bg-white px-3 py-1 disabled:opacity-50"
            >
              Next
            </button>
          </div>
        </div>
      </div>

      {/* Details Modal */}
      {(detail || detailLoading) && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4">
          <div className="w-full max-w-lg rounded-lg border border-slate-200 bg-white p-6 shadow-lg">
            <h3 className="text-lg font-semibold text-slate-900">
              Institute Details
            </h3>
            {detailLoading || !detail ? (
              <p className="mt-4 text-sm text-slate-500">Loading details...</p>
            ) : (
              <dl className="mt-4 space-y-2 text-sm">
                <div className="flex justify-between gap-4">
                  <dt className="text-slate-500">Name</dt>
                  <dd className="font-medium text-slate-900">{detail.name}</dd>
                </div>
                <div className="flex justify-between gap-4">
                  <dt className="text-slate-500">Slug</dt>
                  <dd className="font-mono text-xs text-slate-900">{detail.slug}</dd>
                </div>
                <div className="flex justify-between gap-4">
                  <dt className="text-slate-500">Email</dt>
                  <dd className="text-slate-900">{detail.email}</dd>
                </div>
                <div className="flex justify-between gap-4">
                  <dt className="text-slate-500">Phone</dt>
                  <dd className="text-slate-900">{detail.phone || "-"}</dd>
                </div>
                <div className="flex justify-between gap-4">
                  <dt className="text-slate-500">Address</dt>
                  <dd className="text-right text-slate-900">{detail.address || "-"}</dd>
                </div>
                <div className="flex justify-between gap-4">
                  <dt className="text-slate-500">Timezone</dt>
                  <dd className="text-slate-900">{detail.timezone}</dd>
                </div>
                <div className="flex justify-between gap-4">
                  <dt className="text-slate-500">Status</dt>
                  <dd>
                    <StatusBadge label={detail.status} />
                  </dd>
                </div>
                <div className="flex justify-between gap-4">
                  <dt className="text-slate-500">Memberships (Active / Total)</dt>
                  <dd className="font-medium text-slate-900">
                    {detail.active_memberships} / {detail.total_memberships}
                  </dd>
                </div>
                {detail.rejection_reason && (
                  <div className="flex justify-between gap-4">
                    <dt className="text-slate-500">Reason</dt>
                    <dd className="text-right text-red-700">
                      {detail.rejection_reason}
                    </dd>
                  </div>
                )}
              </dl>
            )}
            <div className="mt-6 flex justify-end">
              <button
                type="button"
                onClick={() => setDetail(null)}
                className="rounded-md bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-800"
              >
                Close
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Simple confirmation for Approve / Reactivate */}
      <ConfirmDialog
        open={pendingAction !== null && !isReasonAction}
        title={
          pendingAction?.type === "approve"
            ? "Approve Institute"
            : "Reactivate Institute"
        }
        message={
          pendingAction?.type === "approve"
            ? `Approve ${pendingAction.inst.name} (${pendingAction.inst.slug})? Its administrators will gain access to the Institute Dashboard.`
            : `Reactivate ${pendingAction?.inst.name}?`
        }
        confirmLabel={
          pendingAction?.type === "approve" ? "Approve" : "Reactivate"
        }
        destructive={false}
        busy={actionBusy}
        onConfirm={() => void executeAction()}
        onCancel={() => setPendingAction(null)}
      />

      {/* Reason modal for Reject / Suspend */}
      {pendingAction !== null && isReasonAction && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4">
          <div className="w-full max-w-md rounded-lg border border-slate-200 bg-white p-6 shadow-lg">
            <h3 className="text-lg font-semibold text-slate-900">
              {pendingAction.type === "reject"
                ? "Reject Institute Application"
                : "Suspend Institute"}
            </h3>
            <p className="mt-2 text-sm text-slate-600">
              {pendingAction.type === "reject"
                ? `Reject ${pendingAction.inst.name}?`
                : `Suspend ${pendingAction.inst.name}? Active users and devices for this institute will be blocked.`}
            </p>
            <div className="mt-4">
              <label className="block text-xs font-medium uppercase text-slate-500">
                Reason (Optional)
              </label>
              <input
                type="text"
                value={reasonInput}
                onChange={(e) => setReasonInput(e.target.value)}
                placeholder="Enter reason..."
                className="mt-1 w-full rounded-md border border-slate-300 px-3 py-2 text-sm"
              />
            </div>
            <div className="mt-6 flex justify-end gap-3">
              <button
                type="button"
                disabled={actionBusy}
                onClick={() => setPendingAction(null)}
                className="rounded-md border border-slate-300 bg-white px-4 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50"
              >
                Cancel
              </button>
              <button
                type="button"
                disabled={actionBusy}
                onClick={() => void executeAction()}
                className="rounded-md bg-red-600 px-4 py-2 text-sm font-medium text-white hover:bg-red-700 disabled:opacity-50"
              >
                {actionBusy
                  ? "Working..."
                  : pendingAction.type === "reject"
                  ? "Reject"
                  : "Suspend"}
              </button>
            </div>
          </div>
        </div>
      )}
    </PlatformShell>
  );
}
