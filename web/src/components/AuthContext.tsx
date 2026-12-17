"use client";

import React, { createContext, useCallback, useContext, useEffect, useState } from "react";
import { usePathname, useRouter } from "next/navigation";
import { apiClient, SessionExpiredError } from "@/lib/api";
import type { MeResponse } from "@/lib/types";

interface AuthContextValue {
  user: MeResponse | null;
  loading: boolean;
  error: string | null;
  refreshUser: () => Promise<void>;
  signOut: () => Promise<void>;
}

const AuthContext = createContext<AuthContextValue>({
  user: null,
  loading: true,
  error: null,
  refreshUser: async () => {},
  signOut: async () => {},
});

function isPlatformPath(pathname: string): boolean {
  return pathname === "/platform" || pathname.startsWith("/platform/");
}

function isPublicPath(pathname: string): boolean {
  return (
    pathname === "/login" ||
    pathname === "/register" ||
    pathname === "/verify-email"
  );
}

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [user, setUser] = useState<MeResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const router = useRouter();
  const pathname = usePathname();

  const signOut = useCallback(async () => {
    try {
      await apiClient.logout();
    } catch {
      // ignore network/session errors during logout
    }
    setUser(null);
    setError(null);
    router.replace("/login");
  }, [router]);

  const refreshUser = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const me = await apiClient.getMe();
      const isPlatformAdmin =
        me.scope === "platform" &&
        me.is_platform_super_admin &&
        me.role === "PLATFORM_SUPER_ADMIN";
      const isTenantUser = me.scope === "tenant" && Boolean(me.institute_id);

      if (!isPlatformAdmin && !isTenantUser) {
        setUser(null);
        setError("Unsupported account scope.");
        if (!isPublicPath(pathname)) {
          router.replace("/login");
        }
        return;
      }

      setUser(me);

      if (isPlatformAdmin && !isPlatformPath(pathname)) {
        router.replace("/platform");
      } else if (!isPlatformAdmin && (isPlatformPath(pathname) || pathname === "/login")) {
        router.replace("/dashboard");
      }
    } catch (err) {
      if (err instanceof SessionExpiredError) {
        setUser(null);
        if (!isPublicPath(pathname)) {
          router.replace("/login");
        }
      } else {
        setError(err instanceof Error ? err.message : "Failed to verify session.");
      }
    } finally {
      setLoading(false);
    }
  }, [pathname, router]);

  useEffect(() => {
    void refreshUser();
  }, [refreshUser]);

  return (
    <AuthContext.Provider value={{ user, loading, error, refreshUser, signOut }}>
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth(): AuthContextValue {
  return useContext(AuthContext);
}
