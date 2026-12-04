#!/bin/sh
# Wait until TeslaMate has migrated its database and serves its web app.
set -e
compose="docker compose -f $(dirname "$0")/teslamate.yml"
for i in $(seq 1 90); do
    if $compose exec -T database psql -U teslamate -tAc "SELECT count(*) FROM settings" 2>/dev/null | grep -q '^[1-9]' \
       && curl -s -o /dev/null http://localhost:4000; then
        echo "TeslaMate is ready ($($compose exec -T database psql -U teslamate -tAc 'SELECT count(*) FROM schema_migrations') migrations)."
        exit 0
    fi
    sleep 2
done
echo "TeslaMate did not become ready:" >&2
$compose logs --tail 50 >&2
exit 1
