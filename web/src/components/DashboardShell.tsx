"use client";

import React, { useState } from "react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import {
  Building2,
  CalendarCheck2,
  Layers,
  LayoutDashboard,
  LogOut,
  Menu,
  MonitorSmartphone,
  ScanFace,
  Users,
  X,
} from "lucide-react";
import { useAuth } from "./AuthContext";

const NAV_ITEMS = [
  { href: "/dashboard", label: "Overview", icon: LayoutDashboard },
  { href: "/students", label: "Students", icon: Users },
  { href: "/classes", label: "Classes & Sections", icon: Layers },
  { href: "/attendance", label: "Attendance", icon: CalendarCheck2 },
  { href: "/devices", label: "Devices", icon: MonitorSmartphone },
  { href: "/institute", label: "Institute Profile", icon: Building2 },
];

function getInitials(name?: string | null): string {
  if (!name) return "AD";
  const parts = name.trim().split(/\s+/).filter(Boolean);
  if (parts.length === 0) return "AD";
  return parts
    .slice(0, 2)
    .map((p) => p[0]?.toUpperCase() || "")
    .join("");
}

export function DashboardShell({
  children,
  fullBleed = false,
  pageTitle,
}: {
  children: React.ReactNode;
  fullBleed?: boolean;
  pageTitle?: string;
}) {
  const { user, loading, signOut } = useAuth();
  const pathname = usePathname();
  const [mobileOpen, setMobileOpen] = useState(false);

  if (loading) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-[#F8FAFC] text-sm text-[#475569]">
        Verifying institute session...
      </div>
    );
  }

  if (!user || user.scope !== "tenant") {
    return null;
  }

  const instituteTitle =
    user.institute_name || `Institute #${user.institute_id}`;
  const activeItem = NAV_ITEMS.find(
    (item) => pathname === item.href || pathname.startsWith(`${item.href}/`)
  );
  const currentTitle = pageTitle || activeItem?.label || "Overview";
  const roleLabel =
    user.role === "INSTITUTE_ADMIN"
      ? "Institute Admin"
      : user.role || "Administrator";

  return (
    <div className="flex min-h-screen flex-col bg-[#F8FAFC] text-[#0F172A] lg:flex-row">
      {/* Mobile Top Bar */}
      <header className="sticky top-0 z-30 flex items-center justify-between border-b border-[#334155] bg-[#0F172A] px-4 py-2.5 text-[#F8FAFC] lg:hidden">
        <div className="flex items-center gap-2">
          <button
            type="button"
            aria-label="Open navigation menu"
            onClick={() => setMobileOpen(true)}
            className="flex min-h-[44px] min-w-[44px] items-center justify-center rounded-md text-[#F8FAFC] transition-colors hover:bg-[#1E293B]"
          >
            <Menu className="h-5 w-5" aria-hidden="true" />
          </button>
          <span className="text-[15px] font-semibold tracking-tight text-[#F8FAFC]">
            Face Attendance
          </span>
        </div>
        <span className="text-xs font-medium text-[#94A3B8]">
          {currentTitle}
        </span>
      </header>

      {/* Mobile Backdrop */}
      {mobileOpen && (
        <div
          className="fixed inset-0 z-40 bg-[#0F172A]/50 lg:hidden"
          onClick={() => setMobileOpen(false)}
        />
      )}

      {/* Dark Navy Sidebar */}
      <aside
        aria-label="Institute navigation"
        className={`fixed top-0 left-0 z-50 flex h-screen w-64 shrink-0 flex-col justify-between border-r border-[#334155] bg-[#0F172A] text-[#F8FAFC] transition-transform duration-200 lg:sticky lg:z-auto lg:translate-x-0 ${
          mobileOpen ? "translate-x-0" : "-translate-x-full"
        }`}
      >
        <div className="flex flex-col gap-6 overflow-y-auto p-4">
          {/* Brand */}
          <div className="flex items-center justify-between px-2 pt-1">
            <Link
              href="/dashboard"
              onClick={() => setMobileOpen(false)}
              className="flex items-center gap-2.5 focus:outline-none"
            >
              <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-md bg-[#2563EB] text-white">
                <ScanFace className="h-[18px] w-[18px]" aria-hidden="true" />
              </div>
              <span className="text-[15px] font-semibold tracking-tight text-[#F8FAFC]">
                Face Attendance
              </span>
            </Link>
            <button
              type="button"
              aria-label="Close navigation menu"
              onClick={() => setMobileOpen(false)}
              className="flex min-h-[44px] min-w-[44px] items-center justify-center rounded-md text-[#94A3B8] transition-colors hover:text-[#F8FAFC] lg:hidden"
            >
              <X className="h-4 w-4" aria-hidden="true" />
            </button>
          </div>

          {/* Institute Info Panel */}
          <div className="flex flex-col gap-1 rounded-md border border-[#334155] bg-[#1E293B] p-3">
            <span className="truncate text-sm font-medium text-[#F8FAFC]">
              {instituteTitle}
            </span>
            <div className="flex items-center gap-1.5">
              <span
                className="h-1.5 w-1.5 shrink-0 rounded-full bg-[#059669]"
                aria-hidden="true"
              />
              <span className="truncate text-xs font-medium text-[#94A3B8]">
                Active • {roleLabel}
              </span>
            </div>
          </div>

          {/* Navigation */}
          <nav aria-label="Main navigation" className="flex flex-col gap-1">
            {NAV_ITEMS.map((item) => {
              const Icon = item.icon;
              const active =
                pathname === item.href ||
                pathname.startsWith(`${item.href}/`);
              return (
                <Link
                  key={item.href}
                  href={item.href}
                  aria-current={active ? "page" : undefined}
                  onClick={() => setMobileOpen(false)}
                  className={`flex min-h-[44px] items-center gap-3 rounded-md px-3 py-2 text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#2563EB] ${
                    active
                      ? "bg-[#2563EB] text-white"
                      : "text-[#E2E8F0] hover:bg-[#1E293B] hover:text-[#F8FAFC]"
                  }`}
                >
                  <Icon className="h-4 w-4 shrink-0" aria-hidden="true" />
                  <span>{item.label}</span>
                </Link>
              );
            })}
          </nav>
        </div>

        {/* Administrator Account & Logout */}
        <div className="flex flex-col gap-2 border-t border-[#334155] p-4">
          <div className="flex items-center gap-3 px-2 py-2">
            <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full border border-[#334155] bg-[#1E293B] text-xs font-semibold text-[#F8FAFC]">
              {getInitials(user.name)}
            </div>
            <div className="flex min-w-0 flex-col">
              <span className="truncate text-xs font-medium text-[#F8FAFC]">
                {user.name || user.email}
              </span>
              <span className="truncate text-[11px] font-semibold text-[#94A3B8]">
                {roleLabel}
              </span>
            </div>
          </div>
          <button
            type="button"
            onClick={signOut}
            className="flex min-h-[40px] w-full items-center gap-3 rounded-md px-3 py-2 text-left text-[13px] text-[#94A3B8] transition-colors hover:bg-[#1E293B] hover:text-[#F8FAFC] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#2563EB]"
          >
            <LogOut className="h-4 w-4 shrink-0" aria-hidden="true" />
            <span>Logout</span>
          </button>
        </div>
      </aside>

      {/* Main Workspace */}
      <main className="min-w-0 flex-1 bg-[#F8FAFC]">
        {fullBleed ? (
          children
        ) : (
          <div className="mx-auto w-full max-w-7xl p-6 lg:p-8">{children}</div>
        )}
      </main>
    </div>
  );
}
