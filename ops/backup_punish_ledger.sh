#!/bin/sh
set -eu

DATA_DIR="${GROUP_ADMIN_DATA_DIR:-/opt/qq-bot/data/MaiMBot-plugin-data/alice.chat-patrol}"
BACKUP_DIR="${GROUP_ADMIN_BACKUP_DIR:-/opt/qq-bot/backups/punish-ledger}"
RETENTION_DAYS="${GROUP_ADMIN_BACKUP_RETENTION_DAYS:-14}"
SOURCE="$DATA_DIR/punish_records.db"
STAMP="$(date +%Y%m%d_%H%M%S)"
TARGET="$BACKUP_DIR/punish_records_$STAMP.db"
TEMP="$TARGET.tmp"

[ -f "$SOURCE" ] || { printf 'ledger not found: %s\n' "$SOURCE" >&2; exit 1; }
command -v python3 >/dev/null 2>&1 || { printf 'python3 is required\n' >&2; exit 1; }
mkdir -p "$BACKUP_DIR"

python3 - "$SOURCE" "$TEMP" <<'PY'
import sqlite3
import sys

source, target = sys.argv[1:3]
src = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=30)
dst = sqlite3.connect(target)
try:
    src.backup(dst)
finally:
    dst.close()
    src.close()
PY
chmod 600 "$TEMP"
mv "$TEMP" "$TARGET"
find "$BACKUP_DIR" -type f -name 'punish_records_*.db' -mtime "+$RETENTION_DAYS" -delete
printf 'backup complete: %s\n' "$TARGET"
