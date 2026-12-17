"use client";

import React from "react";
import { Badge, type BadgeVariant } from "./ui/Badge";

const VARIANT_MAP: Record<string, BadgeVariant> = {
  ACTIVE: "success",
  APPROVED: "success",
  PRESENT: "success",
  REGISTERED: "success",
  CREATED: "success",
  VALID: "success",
  PENDING: "warning",
  SUSPENDED: "warning",
  SKIPPED: "warning",
  RE_REGISTRATION_REQUIRED: "warning",
  INACTIVE: "neutral",
  UNREGISTERED: "neutral",
  NOT_REGISTERED: "neutral",
  REVOKED: "danger",
  REJECTED: "danger",
  ABSENT: "danger",
  INVALID: "danger",
};

export function StatusBadge({ label }: { label: string }) {
  const variant = VARIANT_MAP[label.toUpperCase()] ?? "neutral";
  return <Badge variant={variant}>{label}</Badge>;
}
