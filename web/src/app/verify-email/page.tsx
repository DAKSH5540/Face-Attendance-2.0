"use client";

import React, { Suspense, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { CheckCircle2, Loader2, Mail, ScanFace, XCircle } from "lucide-react";
import { Button, Card, CardContent, Input } from "@/components/ui";
import { ApiError, apiClient } from "@/lib/api";

type VerifyState = "verifying" | "success" | "invalid" | "missing" | "error";

const EMAIL_RE = /^[^@\s]+@[^@\s]+\.[^@\s]+$/;

function VerifyEmailContent() {
  const searchParams = useSearchParams();
  const attemptedRef = useRef(false);

  const [state, setState] = useState<VerifyState>("verifying");
  const [message, setMessage] = useState(
    "Verifying your email address..."
  );

  const [resendEmail, setResendEmail] = useState("");
  const [resending, setResending] = useState(false);
  const [resendMessage, setResendMessage] = useState<string | null>(null);
  const [resendError, setResendError] = useState<string | null>(null);

  useEffect(() => {
    if (attemptedRef.current) return;
    attemptedRef.current = true;

    const rawToken = searchParams.get("token")?.trim() || "";
    if (typeof window !== "undefined" && window.location.search) {
      window.history.replaceState(null, "", "/verify-email");
    }

    if (!rawToken) {
      setState("missing");
      setMessage(
        "Verification token is missing from the link. Please use the full link from your email or request a new one below."
      );
      return;
    }

    apiClient
      .verifyEmail(rawToken)
      .then((res) => {
        setState("success");
        setMessage(res.message || "Email address verified successfully.");
      })
      .catch((err) => {
        if (err instanceof ApiError && err.status === 400) {
          setState("invalid");
          setMessage(
            err.message || "This verification link is invalid or has expired."
          );
        } else {
          setState("error");
          setMessage(
            err instanceof ApiError
              ? err.message
              : "Unable to verify email right now. Please try again later."
          );
        }
      });
  }, [searchParams]);

  async function handleResend(e: React.FormEvent) {
    e.preventDefault();
    if (resending) return;
    setResendError(null);
    setResendMessage(null);

    const cleaned = resendEmail.trim().toLowerCase();
    if (!EMAIL_RE.test(cleaned)) {
      setResendError("Please enter a valid administrator email address.");
      return;
    }

    setResending(true);
    try {
      const res = await apiClient.resendVerification(cleaned);
      setResendMessage(res.message);
    } catch (err) {
      if (err instanceof ApiError && err.status === 503) {
        setResendError(
          err.message || "Email delivery provider is currently unavailable."
        );
      } else if (err instanceof ApiError && err.status === 429) {
        setResendError(
          err.message || "Too many requests. Please wait before trying again."
        );
      } else {
        setResendError(
          err instanceof ApiError
            ? err.message
            : "Unable to resend verification email right now."
        );
      }
    } finally {
      setResending(false);
    }
  }

  return (
    <Card>
      <CardContent className="p-6 sm:p-7">
        {state === "verifying" && (
          <div className="flex flex-col items-center gap-3 py-4 text-center">
            <Loader2 className="h-8 w-8 animate-spin text-[var(--primary)]" />
            <p className="text-sm font-medium text-[var(--text-primary)]">
              {message}
            </p>
          </div>
        )}

        {state === "success" && (
          <div className="flex flex-col items-center gap-3 py-2 text-center">
            <CheckCircle2 className="h-10 w-10 text-[var(--success)]" />
            <h2 className="text-lg font-semibold text-[var(--text-primary)]">
              Email Verified
            </h2>
            <p className="text-sm text-[var(--text-secondary)]">{message}</p>
            <p className="text-xs text-[var(--text-muted)]">
              You can sign in once a Platform Super Admin approves your institute.
            </p>
            <Link
              href="/login"
              className="mt-2 inline-flex h-10 w-full items-center justify-center rounded-[var(--radius-md)] bg-[var(--primary)] px-4 text-sm font-medium text-white transition-colors hover:bg-[var(--primary-hover)]"
            >
              Go to Sign In
            </Link>
          </div>
        )}

        {(state === "invalid" || state === "missing" || state === "error") && (
          <div className="space-y-5">
            <div className="flex flex-col items-center gap-2.5 text-center">
              <XCircle className="h-10 w-10 text-[var(--error)]" />
              <h2 className="text-lg font-semibold text-[var(--text-primary)]">
                {state === "missing"
                  ? "Missing Verification Token"
                  : state === "invalid"
                    ? "Invalid or Expired Link"
                    : "Verification Failed"}
              </h2>
              <p className="text-sm text-[var(--text-secondary)]">{message}</p>
            </div>

            <div className="border-t border-[var(--border-default)] pt-4">
              <div className="mb-3 flex items-center gap-2 text-sm font-medium text-[var(--text-primary)]">
                <Mail className="h-4 w-4 text-[var(--primary)]" />
                <span>Resend Verification Email</span>
              </div>

              {resendMessage && (
                <div
                  role="status"
                  className="mb-3 rounded-[var(--radius-md)] border border-emerald-200 bg-[var(--success-soft)] px-3.5 py-2.5 text-xs text-[#065F46]"
                >
                  {resendMessage}
                </div>
              )}

              {resendError && (
                <div
                  role="alert"
                  className="mb-3 rounded-[var(--radius-md)] border border-red-200 bg-[var(--error-soft)] px-3.5 py-2.5 text-xs text-[var(--error)]"
                >
                  {resendError}
                </div>
              )}

              <form onSubmit={handleResend} className="space-y-3">
                <Input
                  label="Administrator Email"
                  type="email"
                  required
                  autoComplete="email"
                  value={resendEmail}
                  onChange={(e) => setResendEmail(e.target.value)}
                  placeholder="admin@institute.edu"
                />
                <Button
                  type="submit"
                  variant="primary"
                  size="md"
                  loading={resending}
                  className="w-full"
                >
                  {resending ? "Sending..." : "Resend Verification Email"}
                </Button>
              </form>
            </div>

            <div className="flex flex-col gap-2 border-t border-[var(--border-default)] pt-4 sm:flex-row">
              <Link
                href="/login"
                className="inline-flex h-10 flex-1 items-center justify-center rounded-[var(--radius-md)] border border-[var(--border-strong)] bg-[var(--bg-surface)] px-4 text-sm font-medium text-[var(--text-primary)] transition-colors hover:bg-[var(--bg-subtle)]"
              >
                Back to Sign In
              </Link>
              <Link
                href="/register"
                className="inline-flex h-10 flex-1 items-center justify-center rounded-[var(--radius-md)] border border-[var(--border-strong)] bg-[var(--bg-surface)] px-4 text-sm font-medium text-[var(--text-primary)] transition-colors hover:bg-[var(--bg-subtle)]"
              >
                Register Institute
              </Link>
            </div>
          </div>
        )}
      </CardContent>
    </Card>
  );
}

export default function VerifyEmailPage() {
  return (
    <div className="flex min-h-screen flex-col items-center justify-center bg-[var(--bg-canvas)] px-4 py-10">
      <div className="w-full max-w-md space-y-6">
        <div className="flex flex-col items-center text-center">
          <div className="flex h-11 w-11 items-center justify-center rounded-xl bg-[var(--primary)] text-white shadow-sm">
            <ScanFace className="h-5 w-5" />
          </div>
          <h1 className="mt-4 text-2xl font-semibold tracking-tight text-[var(--text-primary)]">
            Email Verification
          </h1>
        </div>

        <Suspense
          fallback={
            <Card>
              <CardContent className="p-6 text-center text-sm text-[var(--text-secondary)]">
                Loading verification status...
              </CardContent>
            </Card>
          }
        >
          <VerifyEmailContent />
        </Suspense>
      </div>
    </div>
  );
}
