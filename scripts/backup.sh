#!/bin/bash
set -euo pipefail
umask 077

DB_HOST="${DB_HOST:-lab6-mysql.c9sd0pyr25wm.us-east-1.rds.amazonaws.com}"
DB_USER="${DB_USER:-admin}"
BACKUP_DIR="$HOME/lab6-backups"
TIMESTAMP=$(date +%Y-%m-%d_%H-%M-%S)

mkdir -p "$BACKUP_DIR"

BACKUP_FILE="$BACKUP_DIR/cloudshop_$TIMESTAMP.sql"

echo "Starting database backup..."

mysqldump \
    -h "$DB_HOST" \
    -u "$DB_USER" \
    -p \
    --single-transaction \
    --quick \
    --no-tablespaces \
    --databases shop warehouse bank \
    > "$BACKUP_FILE.tmp"

mv "$BACKUP_FILE.tmp" "$BACKUP_FILE"

echo "Backup completed successfully"
ls -lh "$BACKUP_FILE"
