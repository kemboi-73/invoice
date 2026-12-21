#!/usr/bin/env bash
# Daily backup: a consistent SQLite snapshot (safe while the app is running), uploaded media, and a 30-day retention.
# Run from cron as the billing user (see deploy/cron.billing). Backups are private: chmod 600.
set -euo pipefail

APP_DIR="${APP_DIR:-/home/billing/app}"
DB_PATH="${DB_PATH:-$APP_DIR/data/db.sqlite3}"
MEDIA_DIR="${MEDIA_DIR:-$APP_DIR/media}"
DEST="${DEST:-/home/billing/backups}"
KEEP_DAYS="${KEEP_DAYS:-30}"

stamp="$(date +%Y-%m-%d_%H%M)"
umask 077
mkdir -p "$DEST"

# .backup uses SQLite's online backup API, so it is consistent even during writes.
sqlite3 "$DB_PATH" ".backup '$DEST/db-$stamp.sqlite3'"
gzip -f "$DEST/db-$stamp.sqlite3"

if [ -d "$MEDIA_DIR" ]; then
  tar -czf "$DEST/media-$stamp.tar.gz" -C "$MEDIA_DIR" .
fi

# Keep the last KEEP_DAYS days only.
find "$DEST" -maxdepth 1 -type f \( -name 'db-*.sqlite3.gz' -o -name 'media-*.tar.gz' \) -mtime +"$KEEP_DAYS" -delete

echo "[$(date -Is)] backup ok: $DEST/db-$stamp.sqlite3.gz"

# Optional off-site copy: uncomment after configuring rclone (see README, "Backups").
# rclone copy "$DEST" remote:billing-backups --include 'db-*.gz' --include 'media-*.tar.gz'
