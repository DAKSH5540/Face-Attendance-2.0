#!/usr/bin/env bash
set -euo pipefail
umask 077

# Secure custom-format PostgreSQL backup utility with mandatory age encryption,
# SHA-256 integrity verification, metadata manifest, and opt-in GFS retention.

PG_DUMP_BIN="${PG_DUMP_BIN:-pg_dump}"
PSQL_BIN="${PSQL_BIN:-psql}"
AGE_BIN="${AGE_BIN:-age}"
PYTHON_BIN="${PYTHON_BIN:-python3}"

BACKUP_DIR="${BACKUP_DIR:-}"
BACKUP_PREFIX="${BACKUP_PREFIX:-face_attendance}"
BACKUP_COMPRESS_LEVEL="${BACKUP_COMPRESS_LEVEL:-6}"
AGE_RECIPIENT="${AGE_RECIPIENT:-}"
AGE_RECIPIENTS_FILE="${AGE_RECIPIENTS_FILE:-}"
AGE_IDENTITY_FILE="${AGE_IDENTITY_FILE:-}"

ENABLE_RETENTION_PRUNE="${ENABLE_RETENTION_PRUNE:-false}"
RETENTION_DAILY="${RETENTION_DAILY:-7}"
RETENTION_WEEKLY="${RETENTION_WEEKLY:-4}"
RETENTION_MONTHLY="${RETENTION_MONTHLY:-6}"
DRY_RUN_PRUNE="false"

usage() {
  cat <<'EOF'
Usage: backup_postgres.sh [--prune] [--dry-run-prune]

Required environment variables:
  PGDATABASE              Target PostgreSQL database name
  BACKUP_DIR              Destination directory for encrypted backups
  AGE_RECIPIENT           age public recipient key (or AGE_RECIPIENTS_FILE)

Optional environment variables:
  PGHOST, PGPORT, PGUSER, PGPASSFILE (standard PostgreSQL libpq env vars)
  BACKUP_COMPRESS_LEVEL   pg_dump compression 0-9 (default: 6)
  AGE_IDENTITY_FILE       Optional age identity for isolated decryption verification
  ENABLE_RETENTION_PRUNE  true|false (default: false)
  RETENTION_DAILY         Daily backups to keep (default: 7)
  RETENTION_WEEKLY        Weekly backups to keep (default: 4)
  RETENTION_MONTHLY       Monthly backups to keep (default: 6)
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --prune)
      ENABLE_RETENTION_PRUNE="true"
      shift
      ;;
    --dry-run-prune)
      ENABLE_RETENTION_PRUNE="true"
      DRY_RUN_PRUNE="true"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "ERROR: Unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

log_info() {
  printf '[%s] INFO: %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$1"
}

log_err() {
  printf '[%s] ERROR: %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$1" >&2
}

sha256_file() {
  local target="$1"
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$target" | awk '{print $1}'
  elif command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$target" | awk '{print $1}'
  else
    log_err "Neither shasum nor sha256sum is available."
    return 1
  fi
}

# Validate required configuration without leaking secrets
if [[ -z "${PGDATABASE:-}" ]]; then
  log_err "PGDATABASE must be set."
  exit 2
fi
if [[ -z "$BACKUP_DIR" ]]; then
  log_err "BACKUP_DIR must be set."
  exit 2
fi
if [[ -n "${DATABASE_URL:-}" ]]; then
  log_err "Do not rely on DATABASE_URL; use PGHOST, PGPORT, PGUSER, PGDATABASE, and PGPASSFILE."
  exit 2
fi
if ! [[ "$BACKUP_COMPRESS_LEVEL" =~ ^[0-9]$ ]]; then
  log_err "BACKUP_COMPRESS_LEVEL must be an integer between 0 and 9."
  exit 2
fi
if ! command -v "$PG_DUMP_BIN" >/dev/null 2>&1; then
  log_err "Required pg_dump executable not found: $PG_DUMP_BIN"
  exit 2
fi
if ! command -v "$AGE_BIN" >/dev/null 2>&1; then
  log_err "Required age encryption executable not found ($AGE_BIN). Refusing unencrypted fallback."
  exit 2
fi
if [[ -z "$AGE_RECIPIENT" && -z "$AGE_RECIPIENTS_FILE" ]]; then
  log_err "AGE_RECIPIENT or AGE_RECIPIENTS_FILE must be configured."
  exit 2
fi
if [[ -n "$AGE_RECIPIENTS_FILE" && ! -f "$AGE_RECIPIENTS_FILE" ]]; then
  log_err "AGE_RECIPIENTS_FILE does not exist."
  exit 2
fi

mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"

TIMESTAMP_UTC="$(date -u '+%Y%m%d_%H%M%SZ')"
ARTIFACT_BASE="${BACKUP_PREFIX}_${PGDATABASE}_${TIMESTAMP_UTC}"
FINAL_ENC="${BACKUP_DIR}/${ARTIFACT_BASE}.dump.age"
FINAL_SHA="${BACKUP_DIR}/${ARTIFACT_BASE}.dump.age.sha256"
FINAL_META="${BACKUP_DIR}/${ARTIFACT_BASE}.meta.json"

if [[ -e "$FINAL_ENC" || -e "$FINAL_SHA" || -e "$FINAL_META" ]]; then
  log_err "Refusing to overwrite existing backup artifact: ${ARTIFACT_BASE}"
  exit 1
fi

STAGING_DIR="$(mktemp -d "${BACKUP_DIR}/.staging_${ARTIFACT_BASE}_XXXXXX")"
chmod 700 "$STAGING_DIR"

CHILD_PID=""

cleanup() {
  local exit_code=$?
  if [[ -n "${CHILD_PID:-}" ]]; then
    kill "$CHILD_PID" 2>/dev/null || true
    wait "$CHILD_PID" 2>/dev/null || true
  fi
  if [[ -d "${STAGING_DIR:-}" ]]; then
    rm -rf "$STAGING_DIR"
  fi
  if [[ $exit_code -ne 0 ]]; then
    log_err "Backup failed (exit=${exit_code}); staging directory cleaned up."
  fi
  exit "$exit_code"
}
trap 'exit 130' INT
trap 'exit 143' TERM
trap cleanup EXIT

STAGING_DUMP="${STAGING_DIR}/${ARTIFACT_BASE}.dump"
STAGING_ENC="${STAGING_DIR}/${ARTIFACT_BASE}.dump.age"
STAGING_SHA="${STAGING_DIR}/${ARTIFACT_BASE}.dump.age.sha256"
STAGING_META="${STAGING_DIR}/${ARTIFACT_BASE}.meta.json"

log_info "Starting custom-format pg_dump for database '${PGDATABASE}'..."
"$PG_DUMP_BIN" \
  --format=custom \
  --compress="$BACKUP_COMPRESS_LEVEL" \
  --no-owner \
  --no-acl \
  --file="$STAGING_DUMP" &
CHILD_PID=$!
wait "$CHILD_PID"
CHILD_PID=""

if [[ ! -s "$STAGING_DUMP" ]]; then
  log_err "pg_dump produced an empty or missing dump file."
  exit 1
fi

RAW_SHA256="$(sha256_file "$STAGING_DUMP")"

log_info "Encrypting backup artifact with age..."
if [[ -n "$AGE_RECIPIENT" ]]; then
  "$AGE_BIN" -r "$AGE_RECIPIENT" -o "$STAGING_ENC" "$STAGING_DUMP"
else
  "$AGE_BIN" -R "$AGE_RECIPIENTS_FILE" -o "$STAGING_ENC" "$STAGING_DUMP"
fi

if [[ ! -s "$STAGING_ENC" ]]; then
  log_err "age encryption produced an empty or missing file."
  exit 1
fi

if [[ -n "$AGE_IDENTITY_FILE" ]]; then
  if [[ ! -f "$AGE_IDENTITY_FILE" ]]; then
    log_err "AGE_IDENTITY_FILE does not exist."
    exit 1
  fi
  VERIFY_DEC="${STAGING_DIR}/verify_decrypt.dump"
  "$AGE_BIN" -d -i "$AGE_IDENTITY_FILE" -o "$VERIFY_DEC" "$STAGING_ENC"
  DEC_SHA256="$(sha256_file "$VERIFY_DEC")"
  rm -f "$VERIFY_DEC"
  if [[ "$DEC_SHA256" != "$RAW_SHA256" ]]; then
    log_err "Decryption verification checksum mismatch."
    exit 1
  fi
  log_info "Isolated age decryption round-trip verified."
fi

# Remove unencrypted dump immediately after encryption & verification
rm -f "$STAGING_DUMP"

ENC_SHA256="$(sha256_file "$STAGING_ENC")"
printf '%s  %s\n' "$ENC_SHA256" "${ARTIFACT_BASE}.dump.age" > "$STAGING_SHA"
ENC_SIZE_BYTES="$(wc -c < "$STAGING_ENC" | tr -d '[:space:]')"

PG_VERSION="unknown"
ALEMBIC_REV="unknown"
if command -v "$PSQL_BIN" >/dev/null 2>&1; then
  PG_VERSION="$("$PSQL_BIN" -t -A -c "SELECT version();" 2>/dev/null | head -n 1 || echo "unknown")"
  ALEMBIC_REV="$("$PSQL_BIN" -t -A -c "SELECT version_num FROM alembic_version LIMIT 1;" 2>/dev/null | head -n 1 || echo "unknown")"
  [[ -z "$PG_VERSION" ]] && PG_VERSION="unknown"
  [[ -z "$ALEMBIC_REV" ]] && ALEMBIC_REV="unknown"
fi

"$PYTHON_BIN" - "$STAGING_META" "$TIMESTAMP_UTC" "$PGDATABASE" "$ENC_SIZE_BYTES" "$ENC_SHA256" "$PG_VERSION" "$ALEMBIC_REV" "$BACKUP_COMPRESS_LEVEL" <<'PYEOF'
import json
import sys
from pathlib import Path

meta_path, ts, db_name, size_bytes, sha256_hex, pg_ver, alembic_rev, comp = sys.argv[1:9]
payload = {
    "tool": "backup_postgres.sh",
    "schema_version": 1,
    "backup_timestamp_utc": ts,
    "database": db_name,
    "backup_size_bytes": int(size_bytes),
    "sha256": sha256_hex,
    "postgres_version": pg_ver,
    "alembic_revision": alembic_rev,
    "compression_level": int(comp),
    "encrypted": True,
    "encryption_tool": "age",
}
Path(meta_path).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
PYEOF

chmod 600 "$STAGING_ENC" "$STAGING_SHA" "$STAGING_META"

# Atomic placement into final backup directory (never overwrite)
mv -n "$STAGING_ENC" "$FINAL_ENC"
mv -n "$STAGING_SHA" "$FINAL_SHA"
mv -n "$STAGING_META" "$FINAL_META"

# Verify final SHA-256
VERIFY_FINAL_SHA="$(sha256_file "$FINAL_ENC")"
if [[ "$VERIFY_FINAL_SHA" != "$ENC_SHA256" ]]; then
  log_err "Final encrypted artifact checksum verification failed."
  exit 1
fi

log_info "Backup completed successfully: ${ARTIFACT_BASE}.dump.age (size=${ENC_SIZE_BYTES} bytes, sha256=${ENC_SHA256})"

if [[ "$ENABLE_RETENTION_PRUNE" == "true" ]]; then
  "$PYTHON_BIN" - "$BACKUP_DIR" "$BACKUP_PREFIX" "$PGDATABASE" "$RETENTION_DAILY" "$RETENTION_WEEKLY" "$RETENTION_MONTHLY" "$DRY_RUN_PRUNE" <<'PYEOF'
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

backup_dir = Path(sys.argv[1])
prefix = sys.argv[2]
db_name = sys.argv[3]
keep_daily = max(1, int(sys.argv[4]))
keep_weekly = max(0, int(sys.argv[5]))
keep_monthly = max(0, int(sys.argv[6]))
dry_run = sys.argv[7].lower() == "true"

candidates = []
for meta_file in sorted(backup_dir.glob(f"{prefix}_{db_name}_*.meta.json")):
    try:
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
    except Exception:
        continue
    if meta.get("tool") != "backup_postgres.sh" or meta.get("database") != db_name:
        continue
    ts_raw = meta.get("backup_timestamp_utc", "")
    try:
        dt = datetime.strptime(ts_raw, "%Y%m%d_%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        continue
    base = meta_file.name[:-len(".meta.json")]
    enc_file = backup_dir / f"{base}.dump.age"
    sha_file = backup_dir / f"{base}.dump.age.sha256"
    if not enc_file.is_file() or not sha_file.is_file():
        continue
    candidates.append((dt, base, [enc_file, sha_file, meta_file]))

# Sort newest first; always keep the newest known-good backup
candidates.sort(key=lambda item: item[0], reverse=True)
if len(candidates) <= 1:
    sys.exit(0)

keep_bases = {candidates[0][1]}
seen_days, seen_weeks, seen_months = set(), set(), set()

for dt, base, _files in candidates:
    day_key = dt.strftime("%Y-%m-%d")
    if len(seen_days) < keep_daily and day_key not in seen_days:
        seen_days.add(day_key)
        keep_bases.add(base)
        continue
    iso_year, iso_week, _ = dt.isocalendar()
    week_key = f"{iso_year}-W{iso_week:02d}"
    if len(seen_weeks) < keep_weekly and week_key not in seen_weeks:
        seen_weeks.add(week_key)
        keep_bases.add(base)
        continue
    month_key = dt.strftime("%Y-%m")
    if len(seen_months) < keep_monthly and month_key not in seen_months:
        seen_months.add(month_key)
        keep_bases.add(base)

for _dt, base, files in candidates:
    if base in keep_bases:
        continue
    for f in files:
        if dry_run:
            print(f"DRY_RUN_PRUNE: {f.name}")
        else:
            f.unlink()
            print(f"PRUNED: {f.name}")
PYEOF
fi
