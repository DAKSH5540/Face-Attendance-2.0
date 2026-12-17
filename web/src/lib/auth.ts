const CSRF_COOKIE_NAME = "fa_csrf_token";

export function getCsrfToken(): string | null {
  if (typeof document === "undefined") {
    return null;
  }
  const cookies = document.cookie ? document.cookie.split(";") : [];
  for (const raw of cookies) {
    const idx = raw.indexOf("=");
    if (idx === -1) {
      continue;
    }
    const name = raw.slice(0, idx).trim();
    if (name === CSRF_COOKIE_NAME) {
      return decodeURIComponent(raw.slice(idx + 1).trim());
    }
  }
  return null;
}
