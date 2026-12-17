"use client";

import React, { useState } from "react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import {
  Building2,
  CheckCircle2,
  FileSearch,
  LayoutDashboard,
  LogOut,
  Menu,
  ShieldCheck,
  X,
} from "lucide-react";
import { useAuth } from "./AuthContext";
import { Badge, Button } from "./ui";

const PLATFORM_NAV = [
  { href: "/platform", label: "Overview", icon: LayoutDashboard },
  { href: "/platform/institutes", label: "Institutes", icon: Building2 },
  { href: "/platform/approvals", label: "Approvals", icon: CheckCircle2 },
  { href: "/platform/audit-logs", label: "Audit Logs", icon: FileSearch },
];

export function PlatformShell({ children }: { children: React.ReactNode }) {
  const { user, loading, signOut } = useAuth();
  const pathname = usePathname();
  const [mobileOpen, setMobileOpen] = useState(false);

  if (loading) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-[var(--bg-canvas)] text-sm text-[var(--text-secondary)]">
        Verifying platform administrator session...
      </div>
    );
  }

  if (
    !user ||
    user.scope !== "platform" ||
    user.role !== "PLATFORM_SUPER_ADMIN"
  ) {
    return null;
  }

  return (
    <div className="flex min-h-screen overflow-x-hidden bg-[var(--bg-canvas)] text-[var(--text-primary)]">
      {mobileOpen && (
        <div
          className="fixed inset-0 z-30 bg-slate-950/50 lg:hidden"
          onClick={() => setMobileOpen(false)}
        />
      )}

      {/* Indigo Platform Sidebar */}
      <aside
        aria-label="Platform administration navigation"
        className={`fixed inset-y-0 left-0 z-40 flex w-64 shrink-0 flex-col border-r border-indigo-900/70 bg-[#1e1b4b] text-indigo-100 transition-transform duration-200 lg:static lg:translate-x-0 ${
          mobileOpen ? "translate-x-0" : "-translate-x-full"
        }`}
      >
        <div className="flex h-16 items-center justify-between border-b border-indigo-900/80 px-5">
          <Link
            href="/platform"
            onClick={() => setMobileOpen(false)}
            className="flex items-center gap-2.5 focus:outline-none"
          >
            <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-[var(--super-admin)] text-white">
              <ShieldCheck className="h-4 w-4" />
            </div>
            <div>
              <p className="text-sm font-semibold leading-tight tracking-tight text-white">
                Face Attendance
              </p>
              <p className="text-[11px] text-indigo-300">Platform Control</p>
            </div>
          </Link>
          <button
            type="button"
            aria-label="Close navigation"
            className="rounded-md p-1.5 text-indigo-300 transition-colors hover:bg-indigo-900 hover:text-white lg:hidden"
            onClick={() => setMobileOpen(false)}
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <nav className="flex-1 space-y-1.5 overflow-y-auto px-3 py-5">
          <p className="px-3 text-[11px] font-semibold uppercase tracking-wider text-indigo-300/70">
            Platform Governance
          </p>
          <div className="mt-1.5 space-y-1">
            {PLATFORM_NAV.map((item) => {
              const Icon = item.icon;
              const active =
                item.href === "/platform"
                  ? pathname === "/platform"
                  : pathname === item.href ||
                    pathname.startsWith(`${item.href}/`);
              return (
                <Link
                  key={item.href}
                  href={item.href}
                  onClick={() => setMobileOpen(false)}
                  className={`flex items-center gap-3 rounded-md px-3 py-2 text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-indigo-400 ${
                    active
                      ? "bg-indigo-500/25 text-white ring-1 ring-inset ring-indigo-400/40"
                      : "text-indigo-200 hover:bg-indigo-900/70 hover:text-white"
                  }`}
                >
                  <Icon
                    className={`h-4 w-4 shrink-0 ${
                      active ? "text-indigo-300" : "text-indigo-300/80"
                    }`}
                  />
                  <span>{item.label}</span>
                </Link>
              );
            })}
          </div>
        </nav>

        <div className="border-t border-indigo-900/80 p-4">
          <div className="rounded-lg bg-indigo-950/80 px-3 py-2.5 ring-1 ring-inset ring-indigo-900">
            <p className="truncate text-xs font-medium text-white">
              Platform Super Admin
            </p>
            <p className="mt-0.5 truncate text-[11px] text-indigo-300">
              {user.email}
            </p>
          </div>
        </div>
      </aside>

      {/* Main Content Area */}
      <div className="flex min-w-0 flex-1 flex-col">
        <header className="sticky top-0 z-20 flex h-16 items-center justify-between border-b border-[var(--border-default)] bg-[var(--bg-surface)] px-4 sm:px-6 lg:px-8">
          <div className="flex items-center gap-3">
            <button
              type="button"
              aria-label="Open navigation"
              onClick={() => setMobileOpen(true)}
              className="rounded-md p-2 text-[var(--text-secondary)] transition-colors hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)] lg:hidden"
            >
              <Menu className="h-5 w-5" />
            </button>
            <Badge variant="indigo">PLATFORM SUPER ADMIN</Badge>
          </div>

          <div className="flex shrink-0 items-center gap-3">
            <span className="hidden text-sm text-[var(--text-secondary)] md:inline">
              {user.name}
            </span>
            <Button variant="secondary" size="sm" onClick={signOut}>
              <LogOut className="h-3.5 w-3.5" />
              Sign Out
            </Button>
          </div>
        </header>

        <main className="flex-1 p-4 sm:p-6 lg:p-8">
          <div className="mx-auto w-full max-w-7xl">{children}</div>
        </main>
      </div>
    </div>
  );
}
