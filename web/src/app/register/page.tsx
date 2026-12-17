"use client";

import React, { useState } from "react";
import Link from "next/link";
import {
  AlertTriangle,
  CheckCircle2,
  Eye,
  EyeOff,
  Lock,
  ScanFace,
} from "lucide-react";
import { Button, Card, CardContent, Input, Select } from "@/components/ui";
import { ApiError, apiClient } from "@/lib/api";
import type { InstituteRegisterResponse } from "@/lib/types";

const SLUG_RE = /^[a-z0-9]+(?:-[a-z0-9]+)*$/;
const EMAIL_RE = /^[^@\s]+@[^@\s]+\.[^@\s]+$/;

const TIMEZONES = [
  "Asia/Kolkata",
  "Asia/Dubai",
  "Asia/Singapore",
  "Europe/London",
  "America/New_York",
  "UTC",
];

function slugifyName(value: string): string {
  return value
    .toLowerCase()
    .trim()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "");
}

export default function RegisterInstitutePage() {
  const [name, setName] = useState("");
  const [slug, setSlug] = useState("");
  const [slugTouched, setSlugTouched] = useState(false);
  const [email, setEmail] = useState("");
  const [phone, setPhone] = useState("");
  const [address, setAddress] = useState("");
  const [timezone, setTimezone] = useState("Asia/Kolkata");
  const [adminName, setAdminName] = useState("");
  const [adminEmail, setAdminEmail] = useState("");
  const [adminPassword, setAdminPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);

  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<InstituteRegisterResponse | null>(null);

  function handleNameChange(value: string) {
    setName(value);
    if (!slugTouched) {
      setSlug(slugifyName(value));
    }
  }

  function handleSlugChange(value: string) {
    setSlugTouched(true);
    setSlug(value.toLowerCase());
  }

  function validateForm(): string | null {
    if (!name.trim()) return "Institute name is required.";
    const cleanedSlug = slug.trim().toLowerCase();
    if (!cleanedSlug || !SLUG_RE.test(cleanedSlug)) {
      return "Institute slug must contain only lowercase letters, numbers, and single hyphens.";
    }
    if (!EMAIL_RE.test(email.trim())) {
      return "Please enter a valid institute email address.";
    }
    if (!adminName.trim()) return "Administrator name is required.";
    if (!EMAIL_RE.test(adminEmail.trim())) {
      return "Please enter a valid administrator email address.";
    }
    if (adminPassword.length < 8) {
      return "Administrator password must be at least 8 characters long.";
    }
    return null;
  }

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (submitting) return;
    setError(null);

    const validationError = validateForm();
    if (validationError) {
      setError(validationError);
      return;
    }

    setSubmitting(true);
    try {
      const res = await apiClient.registerInstitute({
        name: name.trim(),
        slug: slug.trim().toLowerCase(),
        email: email.trim().toLowerCase(),
        phone: phone.trim() || null,
        address: address.trim() || null,
        timezone: timezone.trim() || "Asia/Kolkata",
        admin: {
          name: adminName.trim(),
          email: adminEmail.trim().toLowerCase(),
          password: adminPassword,
        },
      });
      setAdminPassword("");
      setResult(res);
    } catch (err) {
      setError(
        err instanceof ApiError
          ? err.message
          : "Unable to submit institute registration. Please try again."
      );
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="flex min-h-screen flex-col items-center justify-center bg-[var(--bg-canvas)] px-4 py-10">
      <div className="w-full max-w-xl space-y-6">
        <div className="flex flex-col items-center text-center">
          <div className="flex h-11 w-11 items-center justify-center rounded-xl bg-[var(--primary)] text-white shadow-sm">
            <ScanFace className="h-5 w-5" />
          </div>
          <h1 className="mt-4 text-2xl font-semibold tracking-tight text-[var(--text-primary)]">
            Register Your Institute
          </h1>
          <p className="mt-1 text-sm text-[var(--text-secondary)]">
            Create an institute workspace and administrator account for Face Attendance.
          </p>
        </div>

        <Card>
          <CardContent className="p-6 sm:p-7">
            {result ? (
              <div className="space-y-4">
                {result.email_delivery_status === "SENT" ? (
                  <div className="flex items-start gap-3 rounded-[var(--radius-md)] border border-emerald-200 bg-[var(--success-soft)] p-4 text-sm text-[#065F46]">
                    <CheckCircle2 className="mt-0.5 h-5 w-5 shrink-0 text-[var(--success)]" />
                    <div className="space-y-1">
                      <p className="font-semibold">
                        Registration submitted for {result.name}
                      </p>
                      <p>{result.message}</p>
                    </div>
                  </div>
                ) : (
                  <div className="flex items-start gap-3 rounded-[var(--radius-md)] border border-amber-200 bg-[var(--warning-soft)] p-4 text-sm text-[#92400E]">
                    <AlertTriangle className="mt-0.5 h-5 w-5 shrink-0 text-[var(--warning)]" />
                    <div className="space-y-1">
                      <p className="font-semibold">
                        Registration submitted — email delivery unavailable
                      </p>
                      <p>{result.message}</p>
                    </div>
                  </div>
                )}

                <div className="space-y-2 rounded-[var(--radius-md)] border border-[var(--border-default)] bg-[var(--bg-canvas)] p-4 text-sm text-[var(--text-secondary)]">
                  <p className="font-medium text-[var(--text-primary)]">
                    Next steps before signing in:
                  </p>
                  <ul className="list-disc space-y-1 pl-5 text-[13px]">
                    <li>
                      Verify your administrator email address using the verification link.
                    </li>
                    <li>
                      Wait for a Platform Super Admin to approve your institute (current status:{" "}
                      <span className="font-mono font-medium text-[var(--text-primary)]">
                        {result.status}
                      </span>
                      ).
                    </li>
                  </ul>
                </div>

                <div className="pt-2">
                  <Link
                    href="/login"
                    className="inline-flex h-10 w-full items-center justify-center rounded-[var(--radius-md)] bg-[var(--primary)] px-4 text-sm font-medium text-white transition-colors hover:bg-[var(--primary-hover)]"
                  >
                    Return to Sign In
                  </Link>
                </div>
              </div>
            ) : (
              <>
                {error && (
                  <div
                    role="alert"
                    className="mb-5 rounded-[var(--radius-md)] border border-red-200 bg-[var(--error-soft)] px-3.5 py-2.5 text-sm text-[var(--error)]"
                  >
                    {error}
                  </div>
                )}

                <form onSubmit={handleSubmit} className="space-y-5">
                  <div className="space-y-3.5">
                    <h2 className="text-xs font-semibold uppercase tracking-wider text-[var(--text-muted)]">
                      Institute Details
                    </h2>
                    <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                      <div className="sm:col-span-2">
                        <Input
                          label="Institute Name"
                          type="text"
                          required
                          value={name}
                          onChange={(e) => handleNameChange(e.target.value)}
                          placeholder="e.g. St. Xavier's Institute"
                        />
                      </div>
                      <Input
                        label="Institute Slug"
                        type="text"
                        required
                        value={slug}
                        onChange={(e) => handleSlugChange(e.target.value)}
                        placeholder="e.g. st-xaviers"
                        hint="Lowercase letters, numbers, and single hyphens"
                      />
                      <Input
                        label="Institute Email"
                        type="email"
                        required
                        value={email}
                        onChange={(e) => setEmail(e.target.value)}
                        placeholder="office@institute.edu"
                      />
                      <Input
                        label="Phone (optional)"
                        type="tel"
                        value={phone}
                        onChange={(e) => setPhone(e.target.value)}
                        placeholder="+91 98200 00000"
                      />
                      <Select
                        label="Timezone"
                        value={timezone}
                        onChange={(e) => setTimezone(e.target.value)}
                      >
                        {TIMEZONES.map((tz) => (
                          <option key={tz} value={tz}>
                            {tz}
                          </option>
                        ))}
                      </Select>
                      <div className="sm:col-span-2">
                        <Input
                          label="Address (optional)"
                          type="text"
                          value={address}
                          onChange={(e) => setAddress(e.target.value)}
                          placeholder="Campus address"
                        />
                      </div>
                    </div>
                  </div>

                  <div className="space-y-3.5 border-t border-[var(--border-default)] pt-4">
                    <h2 className="text-xs font-semibold uppercase tracking-wider text-[var(--text-muted)]">
                      Administrator Account
                    </h2>
                    <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                      <Input
                        label="Administrator Name"
                        type="text"
                        required
                        value={adminName}
                        onChange={(e) => setAdminName(e.target.value)}
                        placeholder="Dr. Kavita Rao"
                      />
                      <Input
                        label="Administrator Email"
                        type="email"
                        required
                        autoComplete="email"
                        value={adminEmail}
                        onChange={(e) => setAdminEmail(e.target.value)}
                        placeholder="admin@institute.edu"
                      />
                      <div className="sm:col-span-2">
                        <label
                          htmlFor="register-admin-password"
                          className="mb-1.5 block text-sm font-medium text-[var(--text-primary)]"
                        >
                          Administrator Password
                        </label>
                        <div className="relative">
                          <input
                            id="register-admin-password"
                            type={showPassword ? "text" : "password"}
                            required
                            minLength={8}
                            autoComplete="new-password"
                            value={adminPassword}
                            onChange={(e) => setAdminPassword(e.target.value)}
                            placeholder="Minimum 8 characters"
                            className="h-10 w-full rounded-[var(--radius-md)] border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 pr-10 text-sm text-[var(--text-primary)] placeholder:text-[var(--text-muted)] transition-shadow focus:border-[var(--primary)] focus:outline-none focus:ring-2 focus:ring-blue-500/20"
                          />
                          <button
                            type="button"
                            aria-label={showPassword ? "Hide password" : "Show password"}
                            onClick={() => setShowPassword((prev) => !prev)}
                            className="absolute inset-y-0 right-0 flex items-center px-3 text-[var(--text-muted)] transition-colors hover:text-[var(--text-primary)]"
                          >
                            {showPassword ? (
                              <EyeOff className="h-4 w-4" />
                            ) : (
                              <Eye className="h-4 w-4" />
                            )}
                          </button>
                        </div>
                      </div>
                    </div>
                  </div>

                  <Button
                    type="submit"
                    variant="primary"
                    size="lg"
                    loading={submitting}
                    className="w-full"
                  >
                    {submitting ? "Submitting Registration..." : "Register Institute"}
                  </Button>
                </form>
              </>
            )}
          </CardContent>
        </Card>

        <p className="text-center text-sm text-[var(--text-secondary)]">
          Already have an approved institute?{" "}
          <Link
            href="/login"
            className="font-medium text-[var(--primary)] hover:underline"
          >
            Sign in
          </Link>
        </p>

        <p className="flex items-center justify-center gap-1.5 text-xs text-[var(--text-muted)]">
          <Lock className="h-3.5 w-3.5" />
          Protected by email verification &amp; platform approval
        </p>
      </div>
    </div>
  );
}
