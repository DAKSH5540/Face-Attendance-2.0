"use client";

import React, { useCallback, useEffect, useState } from "react";
import { ConfirmDialog } from "@/components/ConfirmDialog";
import { PlatformShell } from "@/components/PlatformShell";
import { StatusBadge } from "@/components/StatusBadge";
import { ApiError, apiClient } from "@/lib/api";
import type { InstituteDetailResponse, InstituteListItem } from "@/lib/types";

export default function PlatformApprovalsPage() {
  const [pending, setPending] = useState<InstituteListItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const [detail, setDetail] = useState<InstituteDetailResponse | null>(null);
  const [approveTarget, setApproveTarget] = useState<InstituteListItem | null>(null);
  const [rejectTarget, setRejectTarget] = useState<InstituteListItem | null>(null);
  const [rejectReason, setRejectReason] = useState("");
  const [busy, setBusy] = useState(false);

  const loadPending = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const list = await apiClient.platformListInstitutes({
        status: "PENDING",
        page: 1,
        limit: 100,
      });
      setPending(list);
    } catch (err) {
      setError(
        err instanceof ApiError
          ? err.message
          : "Failed to load pending institute applications."
      );
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadPending();
  }, [loadPending]);

  async function inspectApplication(id: number) {
    setError(null);
    try {
      setDetail(await apiClient.platformGetInstitute(id));
    } catch (err) {
      setError(
        err instanceof ApiError ? err.message : "Failed to load application details."
      );
    }
  }

  async function handleApprove() {
    if (!approveTarget) {
      return;
    }
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const res = await apiClient.platformApproveInstitute(approveTarget.id);
      setNotice(res.message);
      setApproveTarget(null);
      await loadPending();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Approval failed.");
      setApproveTarget(null);
    } finally {
      setBusy(false);
    }
  }

  async function handleReject() {
    if (!rejectTarget) {
      return;
    }
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const res = await apiClient.platformRejectInstitute(
        rejectTarget.id,
        rejectReason
      );
      setNotice(res.message);
      setRejectTarget(null);
      setRejectReason("");
      await loadPending();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Rejection failed.");
      setRejectTarget(null);
    } finally {
      setBusy(false);
    }
  }

  return (
    <PlatformShell>
      <div className="space-y-6">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h1 className="text-2xl font-semibold text-slate-900">
              Pending Institute Approvals
            </h1>
            <p className="text-sm text-slate-600">
              Review and approve or reject newly registered institutes.
            </p>
          </div>
          <button
            type="button"
            onClick={() => void loadPending()}
            disabled={loading}
            className="rounded-md border border-slate-300 bg-white px-4 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
          >
            Refresh
          </button>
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
                <th className="px-4 py-3">Institute</th>
                <th className="px-4 py-3">Slug</th>
                <th className="px-4 py-3">Contact Email</th>
                <th className="px-4 py-3">Status</th>
                <th className="px-4 py-3">Submitted</th>
                <th className="px-4 py-3 text-right">Actions</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {loading ? (
                <tr>
                  <td colSpan={6} className="px-4 py-6 text-center text-slate-500">
                    Loading pending applications...
                  </td>
                </tr>
              ) : pending.length === 0 ? (
                <tr>
                  <td colSpan={6} className="px-4 py-6 text-center text-slate-500">
                    No pending institute applications.
                  </td>
                </tr>
              ) : (
                pending.map((inst) => (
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
                      {new Date(inst.created_at).toLocaleString()}
                    </td>
                    <td className="px-4 py-3 text-right">
                      <div className="inline-flex gap-2">
                        <button
                          type="button"
                          onClick={() => void inspectApplication(inst.id)}
                          className="rounded border border-slate-300 px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50"
                        >
                          Inspect
                        </button>
                        <button
                          type="button"
                          onClick={() => setApproveTarget(inst)}
                          className="rounded border border-emerald-200 bg-emerald-50 px-2.5 py-1 text-xs font-medium text-emerald-700 hover:bg-emerald-100"
                        >
                          Approve
                        </button>
                        <button
                          type="button"
                          onClick={() => {
                            setRejectReason("");
                            setRejectTarget(inst);
                          }}
                          className="rounded border border-red-200 bg-red-50 px-2.5 py-1 text-xs font-medium text-red-700 hover:bg-red-100"
                        >
                          Reject
                        </button>
                      </div>
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      </div>

      {detail && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4">
          <div className="w-full max-w-lg rounded-lg border border-slate-200 bg-white p-6 shadow-lg">
            <h3 className="text-lg font-semibold text-slate-900">
              Application Details
            </h3>
            <dl className="mt-4 space-y-2 text-sm">
              <div className="flex justify-between">
                <dt className="text-slate-500">Name</dt>
                <dd className="font-medium text-slate-900">{detail.name}</dd>
              </div>
              <div className="flex justify-between">
                <dt className="text-slate-500">Slug</dt>
                <dd className="font-mono text-xs text-slate-900">{detail.slug}</dd>
              </div>
              <div className="flex justify-between">
                <dt className="text-slate-500">Email</dt>
                <dd className="text-slate-900">{detail.email}</dd>
              </div>
              <div className="flex justify-between">
                <dt className="text-slate-500">Phone</dt>
                <dd className="text-slate-900">{detail.phone || "-"}</dd>
              </div>
              <div className="flex justify-between">
                <dt className="text-slate-500">Address</dt>
                <dd className="text-slate-900">{detail.address || "-"}</dd>
              </div>
              <div className="flex justify-between">
                <dt className="text-slate-500">Timezone</dt>
                <dd className="text-slate-900">{detail.timezone}</dd>
              </div>
              <div className="flex justify-between">
                <dt className="text-slate-500">Memberships</dt>
                <dd className="text-slate-900">
                  {detail.active_memberships} active / {detail.total_memberships} total
                </dd>
              </div>
            </dl>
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

      <ConfirmDialog
        open={approveTarget !== null}
        title="Approve Institute"
        message={`Approve ${approveTarget?.name} (${approveTarget?.slug})?`}
        confirmLabel="Approve"
        destructive={false}
        busy={busy}
        onConfirm={() => void handleApprove()}
        onCancel={() => setApproveTarget(null)}
      />

      {rejectTarget && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4">
          <div className="w-full max-w-md rounded-lg border border-slate-200 bg-white p-6 shadow-lg">
            <h3 className="text-lg font-semibold text-slate-900">
              Reject Institute Application
            </h3>
            <p className="mt-2 text-sm text-slate-600">
              Reject {rejectTarget.name}?
            </p>
            <div className="mt-4">
              <label className="block text-xs font-medium uppercase text-slate-500">
                Rejection Reason (Optional)
              </label>
              <input
                type="text"
                value={rejectReason}
                onChange={(e) => setRejectReason(e.target.value)}
                placeholder="Enter reason..."
                className="mt-1 w-full rounded-md border border-slate-300 px-3 py-2 text-sm"
              />
            </div>
            <div className="mt-6 flex justify-end gap-3">
              <button
                type="button"
                disabled={busy}
                onClick={() => setRejectTarget(null)}
                className="rounded-md border border-slate-300 bg-white px-4 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50"
              >
                Cancel
              </button>
              <button
                type="button"
                disabled={busy}
                onClick={() => void handleReject()}
                className="rounded-md bg-red-600 px-4 py-2 text-sm font-medium text-white hover:bg-red-700 disabled:opacity-50"
              >
                {busy ? "Rejecting..." : "Reject"}
              </button>
            </div>
          </div>
        </div>
      )}
    </PlatformShell>
  );
}
