#!/bin/sh
# Start the built image next to TeslaMate (ci/teslamate.yml) like a user would
# (docker-compose.yml + .env) and check the web interface and a full import:
# a Supercharger charge is inserted into TeslaMate, a saved Tesla API response
# is imported with --input (no Tesla account needed) and the cost must land
# in TeslaMate. Expects the image tagged teslamate-supercharger-costs:ci.
set -e
cd "$(dirname "$0")/.."
cat > .env <<ENV
WEB_PASSWORD=ci-password
TESLAMATE_NETWORK=teslamate_default
TESLAMATE_DB_PASS=secret
TESLA_CLIENT_ID=ci-client-id
TESLA_CLIENT_SECRET=ci-client-secret
ENV
mkdir -p data logs
compose="docker compose -f docker-compose.yml -f ci/smoke-test.override.yml"
psql="docker compose -f ci/teslamate.yml exec -T database psql -U teslamate -qtA"
$compose up -d
trap '$compose logs --tail 50; $compose down' EXIT

for i in $(seq 1 30); do
    [ "$(docker inspect --format '{{.State.Health.Status}}' teslamate-suc-importer)" = healthy ] && break
    sleep 2
done
docker inspect --format 'health: {{.State.Health.Status}}' teslamate-suc-importer

url=http://localhost:4002/supercharger
check() { code=$(curl -s -o /dev/null -w '%{http_code}' "$@"); echo "$code $*"; [ "$code" = "$expected" ]; }
expected=401 check "$url/"
for page in / /charges /tesla /settings; do
    expected=200 check -u admin:ci-password "$url$page"
done

cleanup_db() {
    $psql <<SQL
DELETE FROM charging_processes WHERE car_id IN (SELECT id FROM cars WHERE vin = 'CISMOKE000000001');
DELETE FROM positions WHERE car_id IN (SELECT id FROM cars WHERE vin = 'CISMOKE000000001');
DELETE FROM cars WHERE vin = 'CISMOKE000000001';
SQL
}
cleanup_db   # leftovers of an earlier run

# A Supercharger charge in TeslaMate, yesterday 10:00 UTC …
start=$(date -u -d yesterday +%Y-%m-%dT10:00:00Z)
cp_id=$($psql <<SQL | tail -1
INSERT INTO car_settings DEFAULT VALUES;
INSERT INTO cars (eid, vid, vin, name, settings_id, inserted_at, updated_at)
  VALUES (939393, 939393, 'CISMOKE000000001', 'CI', (SELECT max(id) FROM car_settings), now(), now());
INSERT INTO positions (car_id, date, latitude, longitude)
  VALUES ((SELECT id FROM cars WHERE vin = 'CISMOKE000000001'), '$start', 49.54, 15.36);
INSERT INTO charging_processes (car_id, position_id, start_date, end_date, charge_energy_added)
  VALUES ((SELECT id FROM cars WHERE vin = 'CISMOKE000000001'), (SELECT max(id) FROM positions),
          '$start', '$start'::timestamp + interval '40 minutes', 30.5)
  RETURNING id;
SQL
)
echo "TeslaMate charge #$cp_id at $start"

# … and the same session as Tesla's API reports it, 30 s later.
cat > data/history.json <<JSON
{"data": [{"vin": "CISMOKE000000001", "sessionId": 1, "siteLocationName": "Humpolec",
  "chargeStartDateTime": "$(date -u -d "$start + 30 seconds" +%Y-%m-%dT%H:%M:%SZ)",
  "fees": [{"feeType": "CHARGING", "currencyCode": "CZK", "pricingType": "PAYMENT",
            "totalDue": 345.5, "usageBase": 30.5, "uom": "kwh", "rateBase": 11.3}]}]}
JSON

$compose run --rm importer python importer.py --input /data/history.json --dry-run | tee run.log
grep -q "DRY-RUN *#$cp_id" run.log
[ -z "$($psql -c "SELECT cost FROM charging_processes WHERE id = $cp_id")" ]

$compose run --rm importer python importer.py --input /data/history.json
cost=$($psql -c "SELECT cost FROM charging_processes WHERE id = $cp_id")
echo "cost in TeslaMate: $cost"
[ "$cost" = "345.50" ]

expected=200 check -u admin:ci-password "$url/charges"
cleanup_db
echo "smoke test passed"
