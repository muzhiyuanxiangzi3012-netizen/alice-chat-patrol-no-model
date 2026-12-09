#!/bin/sh
set -eu

BOT_HASH="${MAIBOT_HASH:-55837440382a4ea8839544779172744b}"
LOG_DIR="${MAIBOT_LOG_DIR:-/opt/qq-bot/data/MaiMBot-bots/$BOT_HASH/logs}"
JSONL_DAYS="${MAIBOT_JSONL_RETENTION_DAYS:-7}"
PROMPT_DAYS="${MAISAKA_PROMPT_RETENTION_DAYS:-3}"
MEMORY_DAYS="${MEMORY_DIAGNOSTICS_RETENTION_DAYS:-7}"
DRY_RUN="${DRY_RUN:-0}"

[ -d "$LOG_DIR" ] || { printf 'log directory not found: %s\n' "$LOG_DIR" >&2; exit 1; }

if [ "$DRY_RUN" = "1" ]; then
    find "$LOG_DIR" -type f -name '*.jsonl' -mtime "+$JSONL_DAYS" -print
    [ ! -d "$LOG_DIR/maisaka_prompt" ] || find "$LOG_DIR/maisaka_prompt" -type f -mtime "+$PROMPT_DAYS" -print
    [ ! -d "$LOG_DIR/memory_diagnostics" ] || find "$LOG_DIR/memory_diagnostics" -type f -mtime "+$MEMORY_DAYS" -print
else
    find "$LOG_DIR" -type f -name '*.jsonl' -mtime "+$JSONL_DAYS" -delete
    [ ! -d "$LOG_DIR/maisaka_prompt" ] || find "$LOG_DIR/maisaka_prompt" -type f -mtime "+$PROMPT_DAYS" -delete
    [ ! -d "$LOG_DIR/memory_diagnostics" ] || find "$LOG_DIR/memory_diagnostics" -type f -mtime "+$MEMORY_DAYS" -delete
fi
printf 'log cleanup complete: jsonl=%sd prompt=%sd memory=%sd dry_run=%s\n' "$JSONL_DAYS" "$PROMPT_DAYS" "$MEMORY_DAYS" "$DRY_RUN"
