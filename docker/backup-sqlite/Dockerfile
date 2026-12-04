# syntax=docker/dockerfile:1
FROM alpine:3.20

RUN apk add --no-cache sqlite

CMD ["sh", "-c", "while true; do if [ -f /data/stalzone.db ]; then TS=$(date +%Y%m%d_%H%M%S); DEST=/backups/stalzone_${TS}.db; sqlite3 /data/stalzone.db \"VACUUM INTO '${DEST}'\" && sqlite3 \"${DEST}\" \"PRAGMA integrity_check;\" | grep -qx ok && ls -1t /backups/stalzone_*.db 2>/dev/null | tail -n +16 | xargs -r rm -f; fi; sleep 21600; done"]
