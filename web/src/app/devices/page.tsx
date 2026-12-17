"use client";

import React, { useCallback, useEffect, useState } from "react";
import { useAuth } from "@/components/AuthContext";
import { ConfirmDialog } from "@/components/ConfirmDialog";
import { DashboardShell } from "@/components/DashboardShell";
import { StatusBadge } from "@/components/StatusBadge";
import { ApiError, apiClient } from "@/lib/api";
import type { DeviceSummary } from "@/lib/types";

type DeviceAction =
  | { type: "approve"; device: DeviceSummary }
  | { type: "suspend"; device: DeviceSummary }
  | { type: "reactivate"; device: DeviceSummary }
  | { type: "revoke"; device: DeviceSummary }
  | { type: "rotate"; device: DeviceSummary };

export default function DevicesPage() {
  const { user } = useAuth();
  const isAdmin = user?.role === "INSTITUTE_ADMIN";

  const [devices, setDevices] = useState<DeviceSummary[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [pendingAction, setPendingAction] = useState<DeviceAction | null>(null);
  const [actionBusy, setActionBusy] = useState(false);

  // One-time credential / enrollment code modal
  const [issuedTitle, setIssuedTitle] = useState<string | null>(null);
  const [issuedValue, setIssuedValue] = useState<string | null>(null);
  const [creatingToken, setCreatingToken] = useState(false);

  const loadDevices = useCallback(async () => {
    if (!isAdmin) {
      setLoading(false);
      return;
    }
    setLoading(true);
    setError(null);
    try {
      const list = await apiClient.listDevices();
      setDevices(list);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Failed to load devices.");
    } finally {
      setLoading(false);
    }
  }, [isAdmin]);

  useEffect(() => {
    void loadDevices();
  }, [loadDevices]);

  async function handleCreateEnrollmentToken() {
    setCreatingToken(true);
    setError(null);
    try {
      const res = await apiClient.createEnrollmentToken({ expires_in_minutes: 15 });
      setIssuedTitle("One-Time Enrollment Code (expires in 15 minutes)");
      setIssuedValue(res.enrollment_code);
    } catch (err) {
      setError(
        err instanceof ApiError ? err.message : "Failed to create enrollment code."
      );
    } finally {
      setCreatingToken(false);
    }
  }

  async function handleConfirmAction() {
    if (!pendingAction) {
      return;
    }
    setActionBusy(true);
    setError(null);
    try {
      const { type, device } = pendingAction;
      if (type === "approve") {
        const res = await apiClient.approveDevice(device.id);
        setIssuedTitle(`One-Time Device Secret for ${res.device.device_name}`);
        setIssuedValue(res.device_secret);
      } else if (type === "suspend") {
        await apiClient.suspendDevice(device.id, "Suspended by institute admin");
      } else if (type === "reactivate") {
        await apiClient.reactivateDevice(device.id);
      } else if (type === "revoke") {
        await apiClient.revokeDevice(device.id, "Revoked by institute admin");
      } else if (type === "rotate") {
        const res = await apiClient.rotateDeviceSecret(device.id);
        setIssuedTitle(`Rotated One-Time Secret for ${res.device.device_name}`);
        setIssuedValue(res.device_secret);
      }
      setPendingAction(null);
      await loadDevices();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Device action failed.");
      setPendingAction(null);
    } finally {
      setActionBusy(false);
    }
  }

  function actionCopy(action: DeviceAction | null): {
    title: string;
    message: string;
    confirmLabel: string;
    destructive: boolean;
  } {
    if (!action) {
      return { title: "", message: "", confirmLabel: "Confirm", destructive: false };
    }
    const name = `${action.device.device_name} (${action.device.device_identifier})`;
    switch (action.type) {
      case "approve":
        return {
          title: "Approve Device",
          message: `Approve ${name}? A one-time device secret will be generated and shown once.`,
          confirmLabel: "Approve",
          destructive: false,
        };
      case "suspend":
        return {
          title: "Suspend Device",
          message: `Suspend ${name}? Active sessions will be blocked immediately until reactivated.`,
          confirmLabel: "Suspend",
          destructive: true,
        };
      case "reactivate":
        return {
          title: "Reactivate Device",
          message: `Reactivate ${name}?`,
          confirmLabel: "Reactivate",
          destructive: false,
        };
      case "revoke":
        return {
          title: "Revoke Device Permanently",
          message: `Permanently revoke ${name}? This cannot be undone and the device will need re-enrollment.`,
          confirmLabel: "Revoke",
          destructive: true,
        };
      case "rotate":
        return {
          title: "Rotate Device Secret",
          message: `Rotate credentials for ${name}? Existing device tokens will be invalidated immediately.`,
          confirmLabel: "Rotate Secret",
          destructive: true,
        };
    }
  }

  const copy = actionCopy(pendingAction);

  return (
    <DashboardShell>
      <div className="space-y-6">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h1 className="text-2xl font-semibold text-slate-900">
              Attendance Devices
            </h1>
            <p className="text-sm text-slate-600">
              Manage enrolled desktop kiosks and lifecycle permissions.
            </p>
          </div>
          {isAdmin && (
            <button
              type="button"
              disabled={creatingToken}
              onClick={() => void handleCreateEnrollmentToken()}
              className="rounded-md bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-800 disabled:opacity-50"
            >
              {creatingToken ? "Generating..." : "Generate Enrollment Code"}
            </button>
          )}
        </div>

        {!isAdmin ? (
          <div className="rounded-md border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-800">
            Device management requires the <code>INSTITUTE_ADMIN</code> role.
          </div>
        ) : (
          <>
            {error && (
              <div className="rounded-md border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">
                {error}
              </div>
            )}

            <div className="overflow-x-auto rounded-lg border border-slate-200 bg-white">
              <table className="w-full text-left text-sm">
                <thead>
                  <tr className="border-b border-slate-200 bg-slate-50 text-xs uppercase text-slate-500">
                    <th className="px-4 py-3">Device Name</th>
                    <th className="px-4 py-3">Identifier</th>
                    <th className="px-4 py-3">Status</th>
                    <th className="px-4 py-3">Credential Version</th>
                    <th className="px-4 py-3">Last Seen</th>
                    <th className="px-4 py-3 text-right">Actions</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100">
                  {loading ? (
                    <tr>
                      <td colSpan={6} className="px-4 py-6 text-center text-slate-500">
                        Loading devices...
                      </td>
                    </tr>
                  ) : devices.length === 0 ? (
                    <tr>
                      <td colSpan={6} className="px-4 py-6 text-center text-slate-500">
                        No devices enrolled for this institute.
                      </td>
                    </tr>
                  ) : (
                    devices.map((dev) => (
                      <tr key={dev.id} className="hover:bg-slate-50/70">
                        <td className="px-4 py-3 font-medium text-slate-900">
                          {dev.device_name}
                        </td>
                        <td className="px-4 py-3 font-mono text-xs text-slate-600">
                          {dev.device_identifier}
                        </td>
                        <td className="px-4 py-3">
                          <StatusBadge label={dev.status} />
                        </td>
                        <td className="px-4 py-3 text-slate-600">
                          v{dev.credential_version}
                        </td>
                        <td className="px-4 py-3 text-slate-600">
                          {dev.last_seen_at
                            ? new Date(dev.last_seen_at).toLocaleString()
                            : "Never"}
                        </td>
                        <td className="px-4 py-3 text-right">
                          <div className="inline-flex flex-wrap justify-end gap-1.5">
                            {dev.status === "PENDING" && (
                              <button
                                type="button"
                                onClick={() =>
                                  setPendingAction({ type: "approve", device: dev })
                                }
                                className="rounded border border-emerald-200 bg-emerald-50 px-2.5 py-1 text-xs font-medium text-emerald-700 hover:bg-emerald-100"
                              >
                                Approve
                              </button>
                            )}
                            {dev.status === "ACTIVE" && (
                              <>
                                <button
                                  type="button"
                                  onClick={() =>
                                    setPendingAction({ type: "rotate", device: dev })
                                  }
                                  className="rounded border border-slate-300 px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50"
                                >
                                  Rotate Secret
                                </button>
                                <button
                                  type="button"
                                  onClick={() =>
                                    setPendingAction({ type: "suspend", device: dev })
                                  }
                                  className="rounded border border-amber-200 bg-amber-50 px-2.5 py-1 text-xs font-medium text-amber-700 hover:bg-amber-100"
                                >
                                  Suspend
                                </button>
                              </>
                            )}
                            {dev.status === "SUSPENDED" && (
                              <button
                                type="button"
                                onClick={() =>
                                  setPendingAction({ type: "reactivate", device: dev })
                                }
                                className="rounded border border-emerald-200 bg-emerald-50 px-2.5 py-1 text-xs font-medium text-emerald-700 hover:bg-emerald-100"
                              >
                                Reactivate
                              </button>
                            )}
                            {dev.status !== "REVOKED" && (
                              <button
                                type="button"
                                onClick={() =>
                                  setPendingAction({ type: "revoke", device: dev })
                                }
                                className="rounded border border-red-200 bg-red-50 px-2.5 py-1 text-xs font-medium text-red-700 hover:bg-red-100"
                              >
                                Revoke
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
          </>
        )}
      </div>

      <ConfirmDialog
        open={pendingAction !== null}
        title={copy.title}
        message={copy.message}
        confirmLabel={copy.confirmLabel}
        destructive={copy.destructive}
        busy={actionBusy}
        onConfirm={() => void handleConfirmAction()}
        onCancel={() => setPendingAction(null)}
      />

      {issuedValue && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4">
          <div className="w-full max-w-md rounded-lg border border-slate-200 bg-white p-6 shadow-lg">
            <h3 className="text-lg font-semibold text-slate-900">{issuedTitle}</h3>
            <p className="mt-2 text-xs text-slate-600">
              Copy this value now. It will not be displayed again.
            </p>
            <div className="mt-3 rounded border border-slate-200 bg-slate-50 p-3 font-mono text-xs break-all text-slate-900">
              {issuedValue}
            </div>
            <div className="mt-5 flex justify-end">
              <button
                type="button"
                onClick={() => {
                  setIssuedTitle(null);
                  setIssuedValue(null);
                }}
                className="rounded-md bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-800"
              >
                Done
              </button>
            </div>
          </div>
        </div>
      )}
    </DashboardShell>
  );
}
