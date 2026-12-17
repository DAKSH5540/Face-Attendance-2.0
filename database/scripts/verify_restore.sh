#!/usr/bin/env bash
set -euo pipefail
umask 077

# Safe PostgreSQL backup verification and isolated restore utility.
# Never targets or overwrites production databases; cleans up plaintext dumps.

AGE_BIN="${AGE_BIN:-age}"
PG_RESTORE_BIN="${PG_RESTORE_BIN:-pg_restore}"
PSQL_BIN="${PSQL_BIN:-psql}"
PYTHON_BIN="${PYTHON_BIN:-python3}"

BACKUP_FILE=""
META_FILE=""
SHA_FILE=""
IDENTITY_FILE="${AGE_IDENTITY_FILE:-}"
TARGET_DB=""
CONFIRM_ISOLATED_RESTORE="false"
VERIFY_ONLY="false"

usage() {
  cat <<'EOF'
Usage:
  verify_restore.sh --backup-file <path.dump.age> --identity-file <path.key> --verify-only
  verify_restore.sh --backup-file <path.dump.age> --identity-file <path.key> --target-db <isolated_empty_db> --confirm-isolated-restore

Options:
  --backup-file <path>          Encrypted .dump.age backup artifact (required)
  --identity-file <path>        age private identity key file (or AGE_IDENTITY_FILE)
  --meta-file <path>            Optional path to .meta.json (auto-derived if omitted)
  --sha-file <path>             Optional path to .sha256 (auto-derived if omitted)
  --verify-only                 Verify checksums, decryption, and pg_restore --list only
  --target-db <db_name>         Explicitly authorized empty isolated PostgreSQL DB
  --confirm-isolated-restore    Required confirmation flag when --target-db is set
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --backup-file)
      BACKUP_FILE="${2:-}"
      shift 2
      ;;
    --identity-file)
      IDENTITY_FILE="${2:-}"
      shift 2
      ;;
    --meta-file)
      META_FILE="${2:-}"
      shift 2
      ;;
    --sha-file)
      SHA_FILE="${2:-}"
      shift 2
      ;;
    --verify-only)
      VERIFY_ONLY="true"
      shift
      ;;
    --target-db)
      TARGET_DB="${2:-}"
      shift 2
      ;;
    --confirm-isolated-restore)
      CONFIRM_ISOLATED_RESTORE="true"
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

if [[ -n "${DATABASE_URL:-}" ]]; then
  log_err "DATABASE_URL must not be used; configure PGHOST, PGPORT, PGUSER, and PGPASSFILE."
  exit 2
fi

if [[ -z "$BACKUP_FILE" ]]; then
  log_err "--backup-file is required."
  exit 2
fi
if [[ ! -f "$BACKUP_FILE" || ! -s "$BACKUP_FILE" ]]; then
  log_err "Backup file does not exist or is empty: $BACKUP_FILE"
  exit 2
fi

if [[ -z "$IDENTITY_FILE" || ! -f "$IDENTITY_FILE" ]]; then
  log_err "Valid age identity file (--identity-file or AGE_IDENTITY_FILE) is required."
  exit 2
fi

if [[ -z "$SHA_FILE" ]]; then
  SHA_FILE="${BACKUP_FILE}.sha256"
fi
if [[ -z "$META_FILE" ]]; then
  if [[ "$BACKUP_FILE" == *.dump.age ]]; then
    META_FILE="${BACKUP_FILE%.dump.age}.meta.json"
  else
    META_FILE="${BACKUP_FILE}.meta.json"
  fi
fi

if [[ ! -f "$SHA_FILE" ]]; then
  log_err "Checksum file missing: $SHA_FILE"
  exit 2
fi
if [[ ! -f "$META_FILE" ]]; then
  log_err "Metadata manifest missing: $META_FILE"
  exit 2
fi

if [[ "$VERIFY_ONLY" != "true" && -z "$TARGET_DB" ]]; then
  log_err "Specify --verify-only or provide --target-db with --confirm-isolated-restore."
  exit 2
fi

if [[ -n "$TARGET_DB" ]]; then
  if [[ "$CONFIRM_ISOLATED_RESTORE" != "true" ]]; then
    log_err "Refusing restore without explicit --confirm-isolated-restore flag."
    exit 2
  fi
  case "$TARGET_DB" in
    face_attendance|face_attendance_migration_test|postgres|template0|template1)
      log_err "Refusing to restore into protected/production database: ${TARGET_DB}"
      exit 2
      ;;
  esac
  if ! [[ "$TARGET_DB" =~ ^[A-Za-z0-9_]+$ ]]; then
    log_err "Invalid target database identifier: ${TARGET_DB}"
    exit 2
  fi
fi

for bin in "$AGE_BIN" "$PG_RESTORE_BIN"; do
  if ! command -v "$bin" >/dev/null 2>&1; then
    log_err "Required executable not found: $bin"
    exit 2
  fi
done
if [[ -n "$TARGET_DB" ]] && ! command -v "$PSQL_BIN" >/dev/null 2>&1; then
  log_err "Required executable not found: $PSQL_BIN"
  exit 2
fi

# Validate manifest structure and extract expected hashes
MANIFEST_INFO="$("$PYTHON_BIN" - "$META_FILE" <<'PYEOF'
import json
import sys
from pathlib import Path

try:
    meta = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
except Exception as exc:
    print(f"INVALID:{exc}", file=sys.stderr)
    sys.exit(1)

if not isinstance(meta, dict) or meta.get("tool") != "backup_postgres.sh":
    print("INVALID:unsupported or missing tool field in manifest", file=sys.stderr)
    sys.exit(1)
if not meta.get("encrypted") or not meta.get("sha256") or not meta.get("database"):
    print("INVALID:missing required manifest fields", file=sys.stderr)
    sys.exit(1)

print(meta["sha256"])
print(meta.get("raw_sha256", ""))
PYEOF
)" || {
  log_err "Invalid metadata manifest: $META_FILE"
  exit 1
}

MANIFEST_SHA="$(printf '%s\n' "$MANIFEST_INFO" | sed -n '1p')"
MANIFEST_RAW_SHA="$(printf '%s\n' "$MANIFEST_INFO" | sed -n '2p')"
RECORDED_SHA="$(awk '{print $1}' "$SHA_FILE" | head -n 1)"
ACTUAL_SHA="$(sha256_file "$BACKUP_FILE")"

if [[ -z "$RECORDED_SHA" || "$ACTUAL_SHA" != "$RECORDED_SHA" || "$ACTUAL_SHA" != "$MANIFEST_SHA" ]]; then
  log_err "Encrypted backup SHA-256 verification failed."
  exit 1
fi
log_info "Encrypted artifact SHA-256 verified (${ACTUAL_SHA})."

STAGING_DIR="$(mktemp -d)"
chmod 700 "$STAGING_DIR"

cleanup() {
  local exit_code=$?
  if [[ -d "${STAGING_DIR:-}" ]]; then
    rm -rf "$STAGING_DIR"
  fi
  if [[ $exit_code -ne 0 ]]; then
    log_err "Restore verification failed (exit=${exit_code}); temporary staging cleaned up."
  fi
  exit "$exit_code"
}
trap 'exit 130' INT
trap 'exit 143' TERM
trap cleanup EXIT

STAGING_DUMP="${STAGING_DIR}/verified_restore.dump"

log_info "Decrypting backup into isolated temporary directory..."
"$AGE_BIN" -d -i "$IDENTITY_FILE" -o "$STAGING_DUMP" "$BACKUP_FILE"

if [[ ! -s "$STAGING_DUMP" ]]; then
  log_err "Decrypted dump file is empty or missing."
  exit 1
fi

if [[ -n "$MANIFEST_RAW_SHA" ]]; then
  ACTUAL_RAW_SHA="$(sha256_file "$STAGING_DUMP")"
  if [[ "$ACTUAL_RAW_SHA" != "$MANIFEST_RAW_SHA" ]]; then
    log_err "Decrypted dump raw_sha256 mismatch."
    exit 1
  fi
  log_info "Decrypted dump raw_sha256 verified."
fi

log_info "Validating custom-format archive TOC via pg_restore --list..."
"$PG_RESTORE_BIN" --list "$STAGING_DUMP" >/dev/null

if [[ "$VERIFY_ONLY" == "true" && -z "$TARGET_DB" ]]; then
  rm -f "$STAGING_DUMP"
  log_info "Backup artifact verification succeeded (verify-only mode)."
  exit 0
fi

# Verify target DB identity & emptiness before restoring
ACTUAL_TARGET_DB="$("$PSQL_BIN" --dbname="$TARGET_DB" -t -A -c "SELECT current_database();" | head -n 1)"
if [[ "$ACTUAL_TARGET_DB" != "$TARGET_DB" ]]; then
  log_err "Target database identity mismatch (expected=${TARGET_DB}, got=${ACTUAL_TARGET_DB})."
  exit 1
fi

EXISTING_TABLES="$("$PSQL_BIN" --dbname="$TARGET_DB" -t -A -c "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public';" | head -n 1)"
if ! [[ "$EXISTING_TABLES" =~ ^[0-9]+$ ]]; then
  log_err "Unable to verify target database emptiness."
  exit 1
fi
if [[ "$EXISTING_TABLES" -ne 0 ]]; then
  log_err "Target database '${TARGET_DB}' is not empty (${EXISTING_TABLES} public tables exist). Refusing overwrite."
  exit 1
fi

log_info "Restoring archive into isolated empty database '${TARGET_DB}'..."
"$PG_RESTORE_BIN" \
  --dbname="$TARGET_DB" \
  --no-owner \
  --no-acl \
  --exit-on-error \
  "$STAGING_DUMP"

rm -f "$STAGING_DUMP"

ALEMBIC_REV="$("$PSQL_BIN" --dbname="$TARGET_DB" -t -A -c "SELECT version_num FROM alembic_version LIMIT 1;" | head -n 1)"
CONSTRAINT_CNT="$("$PSQL_BIN" --dbname="$TARGET_DB" -t -A -c "SELECT count(*) FROM pg_constraint WHERE contype IN ('p','u','f','c');" | head -n 1)"
INDEX_CNT="$("$PSQL_BIN" --dbname="$TARGET_DB" -t -A -c "SELECT count(*) FROM pg_indexes WHERE schemaname = 'public';" | head -n 1)"

if [[ -z "$ALEMBIC_REV" ]]; then
  log_err "Restored database is missing alembic_version."
  exit 1
fi

for tbl in institutes users students face_embeddings attendance devices; do
  TBL_EXISTS="$("$PSQL_BIN" --dbname="$TARGET_DB" -t -A -c "SELECT to_regclass('public.${tbl}') IS NOT NULL;" | head -n 1)"
  if [[ "$TBL_EXISTS" != "t" ]]; then
    log_err "Expected table missing after restore: ${tbl}"
    exit 1
  fi
  ROW_CNT="$("$PSQL_BIN" --dbname="$TARGET_DB" -t -A -c "SELECT count(*) FROM ${tbl};" | head -n 1)"
  log_info "Restored table '${tbl}': ${ROW_CNT} row(s)"
done

ACTIVE_USERS="$("$PSQL_BIN" --dbname="$TARGET_DB" -t -A -c "SELECT count(*) FROM users WHERE is_active = true;" | head -n 1)"
log_info "Restore verification passed: target_db=${TARGET_DB} alembic=${ALEMBIC_REV} constraints=${CONSTRAINT_CNT} indexes=${INDEX_CNT} active_users=${ACTIVE_USERS}"
