"use client";

import React, { useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { Eye, EyeOff, Lock, ScanFace } from "lucide-react";
import { useAuth } from "@/components/AuthContext";
import { Button, Card, CardContent, Input, Select } from "@/components/ui";
import { ApiError, apiClient } from "@/lib/api";
import type { InstituteOption } from "@/lib/types";

export default function LoginPage() {
  const router = useRouter();
  const { refreshUser } = useAuth();

  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [selectionToken, setSelectionToken] = useState<string | null>(null);
  const [institutes, setInstitutes] = useState<InstituteOption[]>([]);
  const [selectedInstituteId, setSelectedInstituteId] = useState<number | null>(
    null
  );

  async function handleLogin(e: React.FormEvent) {
    e.preventDefault();
    setError(null);

    if (!email.trim() || !password) {
      setError("Email and password are required.");
      return;
    }

    setSubmitting(true);
    try {
      const res = await apiClient.login(email.trim(), password);
      if ("selection_required" in res && res.selection_required) {
        setSelectionToken(res.selection_token);
        setInstitutes(res.institutes);
        if (res.institutes.length > 0) {
          setSelectedInstituteId(res.institutes[0].institute_id);
        }
        return;
      }
      if ("access_token" in res) {
        await refreshUser();
        router.replace(res.scope === "platform" ? "/platform" : "/dashboard");
      }
    } catch (err) {
      setError(
        err instanceof ApiError
          ? err.message
          : "Unable to sign in. Please try again."
      );
    } finally {
      setSubmitting(false);
    }
  }

  async function handleSelectInstitute(e: React.FormEvent) {
    e.preventDefault();
    if (!selectionToken || selectedInstituteId === null) {
      return;
    }
    setError(null);
    setSubmitting(true);
    try {
      const res = await apiClient.selectInstitute(
        selectionToken,
        selectedInstituteId
      );
      await refreshUser();
      router.replace(res.scope === "platform" ? "/platform" : "/dashboard");
    } catch (err) {
      setError(
        err instanceof ApiError ? err.message : "Unable to select institute."
      );
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="flex min-h-screen flex-col items-center justify-center bg-[var(--bg-canvas)] px-4 py-10">
      <div className="w-full max-w-md space-y-6">
        <div className="flex flex-col items-center text-center">
          <div className="flex h-11 w-11 items-center justify-center rounded-xl bg-[var(--primary)] text-white shadow-sm">
            <ScanFace className="h-5 w-5" />
          </div>
          <h1 className="mt-4 text-2xl font-semibold tracking-tight text-[var(--text-primary)]">
            Face Attendance
          </h1>
          <p className="mt-1 text-sm text-[var(--text-secondary)]">
            {selectionToken
              ? "Choose the institute workspace you want to access."
              : "Sign in to your Institute or Platform Admin workspace."}
          </p>
        </div>

        <Card>
          <CardContent className="p-6 sm:p-7">
            {error && (
              <div
                role="alert"
                className="mb-5 rounded-[var(--radius-md)] border border-red-200 bg-[var(--error-soft)] px-3.5 py-2.5 text-sm text-[var(--error)]"
              >
                {error}
              </div>
            )}

            {!selectionToken ? (
              <form onSubmit={handleLogin} className="space-y-4">
                <Input
                  label="Email address"
                  type="email"
                  required
                  autoComplete="email"
                  value={email}
                  onChange={(e) => setEmail(e.target.value)}
                  placeholder="admin@institute.edu"
                  disabled={submitting}
                />

                <div>
                  <label
                    htmlFor="login-password"
                    className="mb-1 block text-xs font-medium text-[var(--text-secondary)]"
                  >
                    Password
                  </label>
                  <div className="relative">
                    <input
                      id="login-password"
                      type={showPassword ? "text" : "password"}
                      required
                      autoComplete="current-password"
                      value={password}
                      onChange={(e) => setPassword(e.target.value)}
                      disabled={submitting}
                      className="h-9 w-full rounded-[var(--radius-md)] border border-[var(--border-strong)] bg-[var(--bg-surface)] pl-3 pr-10 text-sm text-[var(--text-primary)] placeholder:text-[var(--text-muted)] transition-colors focus:border-[var(--primary)] focus:outline-none focus:ring-2 focus:ring-blue-500/20 disabled:cursor-not-allowed disabled:bg-[var(--bg-subtle)]"
                    />
                    <button
                      type="button"
                      onClick={() => setShowPassword((prev) => !prev)}
                      aria-label={showPassword ? "Hide password" : "Show password"}
                      className="absolute inset-y-0 right-0 flex items-center px-3 text-[var(--text-muted)] hover:text-[var(--text-primary)] focus:outline-none"
                    >
                      {showPassword ? (
                        <EyeOff className="h-4 w-4" />
                      ) : (
                        <Eye className="h-4 w-4" />
                      )}
                    </button>
                  </div>
                </div>

                <Button
                  type="submit"
                  variant="primary"
                  size="lg"
                  loading={submitting}
                  className="mt-2 w-full"
                >
                  {submitting ? "Signing in..." : "Sign In"}
                </Button>
              </form>
            ) : (
              <form onSubmit={handleSelectInstitute} className="space-y-4">
                <Select
                  label="Select Institute"
                  value={selectedInstituteId ?? ""}
                  onChange={(e) =>
                    setSelectedInstituteId(Number(e.target.value))
                  }
                  disabled={submitting}
                >
                  {institutes.map((inst) => (
                    <option key={inst.institute_id} value={inst.institute_id}>
                      {inst.institute_name} ({inst.role})
                    </option>
                  ))}
                </Select>

                <div className="flex gap-3 pt-1">
                  <Button
                    type="button"
                    variant="secondary"
                    size="md"
                    disabled={submitting}
                    className="w-1/3"
                    onClick={() => {
                      setSelectionToken(null);
                      setInstitutes([]);
                      setError(null);
                    }}
                  >
                    Back
                  </Button>
                  <Button
                    type="submit"
                    variant="primary"
                    size="md"
                    loading={submitting}
                    className="w-2/3"
                  >
                    {submitting ? "Entering..." : "Continue"}
                  </Button>
                </div>
              </form>
            )}
          </CardContent>
        </Card>

        <p className="text-center text-sm text-[var(--text-secondary)]">
          New institution?{" "}
          <Link
            href="/register"
            className="font-medium text-[var(--primary)] hover:underline"
          >
            Register your institute
          </Link>
        </p>

        <p className="flex items-center justify-center gap-1.5 text-xs text-[var(--text-muted)]">
          <Lock className="h-3.5 w-3.5" />
          Protected by HttpOnly session cookies &amp; tenant isolation
        </p>
      </div>
    </div>
  );
}
