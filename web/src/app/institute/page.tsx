"use client";

import React, { useCallback, useEffect, useState } from "react";
import { DashboardShell } from "@/components/DashboardShell";
import { StatusBadge } from "@/components/StatusBadge";
import { ApiError, apiClient } from "@/lib/api";
import type { InstituteProfileResponse } from "@/lib/types";

const COMMON_TIMEZONES = [
  "Asia/Kolkata",
  "UTC",
  "Asia/Dubai",
  "Asia/Singapore",
  "Europe/London",
  "America/New_York",
  "America/Chicago",
  "America/Los_Angeles",
];

export default function InstituteProfilePage() {
  const [profile, setProfile] = useState<InstituteProfileResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [success, setSuccess] = useState<string | null>(null);

  const [name, setName] = useState("");
  const [email, setEmail] = useState("");
  const [phone, setPhone] = useState("");
  const [address, setAddress] = useState("");
  const [timezone, setTimezone] = useState("Asia/Kolkata");

  const loadProfile = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const data = await apiClient.getInstituteProfile();
      setProfile(data);
      setName(data.name);
      setEmail(data.email);
      setPhone(data.phone || "");
      setAddress(data.address || "");
      setTimezone(data.timezone || "Asia/Kolkata");
    } catch (err) {
      setError(
        err instanceof ApiError
          ? err.message
          : "Failed to load institute profile."
      );
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadProfile();
  }, [loadProfile]);

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    setError(null);
    setSuccess(null);

    if (!name.trim() || !email.trim() || !timezone.trim()) {
      setError("Institute name, contact email, and timezone are required.");
      return;
    }

    setSaving(true);
    try {
      const updated = await apiClient.updateInstituteProfile({
        name: name.trim(),
        email: email.trim(),
        phone: phone.trim() || null,
        address: address.trim() || null,
        timezone: timezone.trim(),
      });
      setProfile(updated);
      setName(updated.name);
      setEmail(updated.email);
      setPhone(updated.phone || "");
      setAddress(updated.address || "");
      setTimezone(updated.timezone);
      setSuccess("Institute profile updated successfully.");
    } catch (err) {
      setError(
        err instanceof ApiError
          ? err.message
          : "Failed to update institute profile."
      );
    } finally {
      setSaving(false);
    }
  }

  return (
    <DashboardShell>
      <div className="space-y-6">
        <div>
          <h1 className="text-2xl font-semibold text-slate-900">
            Institute Profile
          </h1>
          <p className="text-sm text-slate-600">
            View institute registration details and update organization contact
            information.
          </p>
        </div>

        {error && (
          <div className="rounded-md border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">
            {error}
          </div>
        )}

        {success && (
          <div className="rounded-md border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm text-emerald-700">
            {success}
          </div>
        )}

        {loading ? (
          <div className="rounded-lg border border-slate-200 bg-white p-6 text-sm text-slate-500">
            Loading institute profile...
          </div>
        ) : profile ? (
          <div className="grid grid-cols-1 gap-6 lg:grid-cols-3">
            {/* Read-only Institute Status & Identity */}
            <div className="rounded-lg border border-slate-200 bg-white p-5">
              <h2 className="text-base font-semibold text-slate-900">
                Registration & Status
              </h2>
              <p className="mt-1 text-xs text-slate-500">
                These identifiers and approval fields are managed by the
                platform.
              </p>
              <dl className="mt-4 space-y-3 text-sm">
                <div className="flex items-center justify-between border-b border-slate-100 pb-2">
                  <dt className="text-slate-500">Institute ID</dt>
                  <dd className="font-mono font-medium text-slate-900">
                    #{profile.id}
                  </dd>
                </div>
                <div className="flex items-center justify-between border-b border-slate-100 pb-2">
                  <dt className="text-slate-500">Slug</dt>
                  <dd className="font-mono text-slate-900">{profile.slug}</dd>
                </div>
                <div className="flex items-center justify-between border-b border-slate-100 pb-2">
                  <dt className="text-slate-500">Approval Status</dt>
                  <dd>
                    <StatusBadge label={profile.status} />
                  </dd>
                </div>
                <div className="flex items-center justify-between border-b border-slate-100 pb-2">
                  <dt className="text-slate-500">Approved At</dt>
                  <dd className="text-xs text-slate-700">
                    {profile.approved_at
                      ? new Date(profile.approved_at).toLocaleString()
                      : "—"}
                  </dd>
                </div>
                <div className="flex items-center justify-between">
                  <dt className="text-slate-500">Created At</dt>
                  <dd className="text-xs text-slate-700">
                    {new Date(profile.created_at).toLocaleString()}
                  </dd>
                </div>
              </dl>
            </div>

            {/* Editable Profile Form */}
            <form
              onSubmit={handleSubmit}
              className="rounded-lg border border-slate-200 bg-white p-6 lg:col-span-2"
            >
              <h2 className="text-base font-semibold text-slate-900">
                Organization Details
              </h2>
              <div className="mt-4 grid grid-cols-1 gap-4 sm:grid-cols-2">
                <div className="sm:col-span-2">
                  <label className="block text-xs font-medium text-slate-700">
                    Institute Name
                  </label>
                  <input
                    type="text"
                    required
                    maxLength={255}
                    value={name}
                    onChange={(e) => setName(e.target.value)}
                    className="mt-1 w-full rounded-md border border-slate-300 px-3 py-2 text-sm"
                  />
                </div>

                <div>
                  <label className="block text-xs font-medium text-slate-700">
                    Contact Email
                  </label>
                  <input
                    type="email"
                    required
                    maxLength={255}
                    value={email}
                    onChange={(e) => setEmail(e.target.value)}
                    className="mt-1 w-full rounded-md border border-slate-300 px-3 py-2 text-sm"
                  />
                </div>

                <div>
                  <label className="block text-xs font-medium text-slate-700">
                    Phone
                  </label>
                  <input
                    type="text"
                    maxLength={32}
                    value={phone}
                    onChange={(e) => setPhone(e.target.value)}
                    placeholder="+91 9876543210"
                    className="mt-1 w-full rounded-md border border-slate-300 px-3 py-2 text-sm"
                  />
                </div>

                <div className="sm:col-span-2">
                  <label className="block text-xs font-medium text-slate-700">
                    Address
                  </label>
                  <textarea
                    rows={3}
                    maxLength={1000}
                    value={address}
                    onChange={(e) => setAddress(e.target.value)}
                    placeholder="Street address, city, state, postal code"
                    className="mt-1 w-full rounded-md border border-slate-300 px-3 py-2 text-sm"
                  />
                </div>

                <div className="sm:col-span-2">
                  <label className="block text-xs font-medium text-slate-700">
                    Timezone (IANA)
                  </label>
                  <input
                    type="text"
                    required
                    list="institute-timezone-options"
                    value={timezone}
                    onChange={(e) => setTimezone(e.target.value)}
                    className="mt-1 w-full rounded-md border border-slate-300 px-3 py-2 text-sm"
                  />
                  <datalist id="institute-timezone-options">
                    {COMMON_TIMEZONES.map((tz) => (
                      <option key={tz} value={tz} />
                    ))}
                  </datalist>
                </div>
              </div>

              <div className="mt-6 flex justify-end">
                <button
                  type="submit"
                  disabled={saving}
                  className="rounded-md bg-slate-900 px-4 py-2 text-sm font-medium text-white hover:bg-slate-800 disabled:opacity-50"
                >
                  {saving ? "Saving..." : "Save Profile"}
                </button>
              </div>
            </form>
          </div>
        ) : null}
      </div>
    </DashboardShell>
  );
}
