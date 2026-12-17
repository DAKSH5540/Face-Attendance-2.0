"use client";

import React from "react";

export type BadgeVariant =
  | "neutral"
  | "info"
  | "success"
  | "warning"
  | "danger"
  | "indigo";

const BADGE_CLASSES: Record<BadgeVariant, string> = {
  neutral:
    "bg-[var(--bg-subtle)] text-[var(--text-secondary)] border-[var(--border-default)]",
  info: "bg-[var(--primary-soft)] text-[var(--primary)] border-blue-200",
  success: "bg-[var(--success-soft)] text-[var(--success)] border-emerald-200",
  warning: "bg-[var(--warning-soft)] text-[var(--warning)] border-amber-200",
  danger: "bg-[var(--error-soft)] text-[var(--error)] border-red-200",
  indigo:
    "bg-[var(--super-admin-soft)] text-[var(--super-admin)] border-indigo-200",
};

export interface BadgeProps extends React.HTMLAttributes<HTMLSpanElement> {
  variant?: BadgeVariant;
}

export function Badge({
  variant = "neutral",
  className = "",
  children,
  ...props
}: BadgeProps) {
  return (
    <span
      className={`inline-flex items-center rounded-full border px-2.5 py-0.5 text-xs font-medium ${BADGE_CLASSES[variant]} ${className}`}
      {...props}
    >
      {children}
    </span>
  );
}
