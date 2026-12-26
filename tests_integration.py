"""
Integration tests against a real TeslaMate database.

They need a PostgreSQL database migrated by the official TeslaMate image and
are skipped unless TESLAMATE_INTEGRATION=1.  CI starts TeslaMate with
ci/teslamate.yml; locally:

    docker compose -f ci/teslamate.yml up -d
    ci/wait-for-teslamate.sh
    TESLAMATE_INTEGRATION=1 TESLAMATE_DB_HOST=localhost TESLAMATE_DB_PASS=secret pytest tests_integration.py

No Tesla account is needed: sessions are given in the Tesla API format.
The tests insert their own cars and charges and remove them again.
"""

import os
import re
from datetime import datetime, timedelta, timezone

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("TESLAMATE_INTEGRATION") != "1",
                                reason="needs a TeslaMate database (TESLAMATE_INTEGRATION=1)")

VIN_A = "CITESTSUC0000001"
VIN_B = "CITESTSUC0000002"
PREFIX = "/sc"

# Columns this tool reads or writes — fails clearly if TeslaMate renames one.
USED_COLUMNS = {
    "charging_processes": {"id", "car_id", "start_date", "end_date", "charge_energy_added", "cost",
                           "geofence_id", "address_id"},
    "cars": {"id", "vin", "name"},
    "charges": {"charging_process_id", "fast_charger_present", "fast_charger_brand", "fast_charger_type"},
    "geofences": {"id", "name"},
    "addresses": {"id", "name", "display_name"},
}


def connect():
    import psycopg2
    return psycopg2.connect(host=os.environ.get("TESLAMATE_DB_HOST", "localhost"),
                            port=int(os.environ.get("TESLAMATE_DB_PORT", "5432")),
                            dbname=os.environ.get("TESLAMATE_DB_NAME", "teslamate"),
                            user=os.environ.get("TESLAMATE_DB_USER", "teslamate"),
                            password=os.environ.get("TESLAMATE_DB_PASS", "secret"),
                            connect_timeout=10)


def tesla_session(vin, start: datetime, total, currency="CZK"):
    """One session as returned by Tesla's charging history API."""
    return {"vin": vin, "sessionId": int(start.timestamp()), "siteLocationName": "Humpolec",
            "chargeStartDateTime": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "fees": [{"feeType": "CHARGING", "currencyCode": currency, "pricingType": "PAYMENT",
                      "totalDue": total, "usageBase": 25.0, "uom": "kwh", "rateBase": 10.0}]}


@pytest.fixture(scope="module")
def conn():
    connection = connect()
    yield connection
    connection.close()


@pytest.fixture
def data(conn):
    """
    Two cars charging at the same Supercharger at the same time (a1, b1),
    an earlier Supercharger charge that already has a cost (a3) and a home
    AC charge (home) that is not a Supercharger charge.
    """
    base = (datetime.now(timezone.utc) - timedelta(days=2)).replace(
        hour=10, minute=0, second=0, microsecond=0)
    naive = lambda dt: dt.astimezone(timezone.utc).replace(tzinfo=None)  # noqa: E731 (TeslaMate stores UTC)
    created = {"cars": [], "settings": []}
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO addresses (name, display_name, inserted_at, updated_at)
                       VALUES ('Supercharger Humpolec', 'Tesla Supercharger, Humpolec', now(), now())
                       RETURNING id""")
        address_id = cur.fetchone()[0]

        def car(vin, eid):
            cur.execute("INSERT INTO car_settings DEFAULT VALUES RETURNING id")
            settings_id = cur.fetchone()[0]
            cur.execute("""INSERT INTO cars (eid, vid, vin, name, settings_id, inserted_at, updated_at)
                           VALUES (%s, %s, %s, %s, %s, now(), now()) RETURNING id""",
                        (eid, eid, vin, f"CI {vin[-1]}", settings_id))
            created["cars"].append(cur.fetchone()[0])
            created["settings"].append(settings_id)
            return created["cars"][-1]

        def charge(car_id, start, minutes, cost=None, supercharger=True):
            cur.execute("""INSERT INTO positions (car_id, date, latitude, longitude)
                           VALUES (%s, %s, 49.5413, 15.3592) RETURNING id""", (car_id, naive(start)))
            position_id = cur.fetchone()[0]
            cur.execute("""INSERT INTO charging_processes (car_id, position_id, address_id, start_date,
                                   end_date, charge_energy_added, cost)
                           VALUES (%s, %s, %s, %s, %s, 30.5, %s) RETURNING id""",
                        (car_id, position_id, address_id if supercharger else None, naive(start),
                         naive(start + timedelta(minutes=minutes)), cost))
            cp_id = cur.fetchone()[0]
            cur.execute("""INSERT INTO charges (charging_process_id, date, charge_energy_added, charger_power,
                                   ideal_battery_range_km, fast_charger_present, fast_charger_brand,
                                   fast_charger_type)
                           VALUES (%s, %s, 10, 120, 300, %s, %s, %s)""",
                        (cp_id, naive(start + timedelta(minutes=5)), supercharger,
                         "Tesla" if supercharger else None, "Supercharger" if supercharger else None))
            return cp_id

        car_a, car_b = car(VIN_A, 919191), car(VIN_B, 929292)
        ids = {
            "a1": charge(car_a, base, 40),
            "b1": charge(car_b, base, 35),
            "a3": charge(car_a, base - timedelta(hours=26), 30, cost=99),
            "home": charge(car_a, base + timedelta(hours=8), 300, supercharger=False),
        }
    conn.commit()

    yield {"ids": ids, "base": base}

    with conn.cursor() as cur:
        cur.execute("DELETE FROM charges WHERE charging_process_id = ANY(%s)", (list(ids.values()),))
        cur.execute("DELETE FROM charging_processes WHERE car_id = ANY(%s)", (created["cars"],))
        cur.execute("DELETE FROM positions WHERE car_id = ANY(%s)", (created["cars"],))
        cur.execute("DELETE FROM cars WHERE id = ANY(%s)", (created["cars"],))
        cur.execute("DELETE FROM car_settings WHERE id = ANY(%s)", (created["settings"],))
        cur.execute("DELETE FROM addresses WHERE id = %s", (address_id,))
    conn.commit()


def costs(conn, ids):
    with conn.cursor() as cur:
        cur.execute("SELECT id, cost FROM charging_processes WHERE id = ANY(%s)", (list(ids.values()),))
        by_id = {i: (None if c is None else float(c)) for i, c in cur.fetchall()}
    return {name: by_id[i] for name, i in ids.items()}


def test_teslamate_schema_has_the_columns_we_use(conn):
    with conn.cursor() as cur:
        for table, columns in USED_COLUMNS.items():
            cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name = %s",
                        (table,))
            present = {row[0] for row in cur.fetchall()}
            assert columns <= present, f"{table}: missing {sorted(columns - present)}"


def tesla_sessions(base):
    return [
        tesla_session(VIN_A, base + timedelta(seconds=30), 250.0),    # → a1
        tesla_session(VIN_B, base + timedelta(seconds=40), 300.0),    # → b1 (same time, other car)
        tesla_session(VIN_A, base - timedelta(hours=26) + timedelta(seconds=10), 111.0),  # → a3 has a cost
        tesla_session(VIN_A, base - timedelta(hours=50), 77.0),       # nothing in TeslaMate
    ]


def test_import_matches_sessions_by_time_and_car(conn, data):
    import importer
    stats = importer.import_to_teslamate(tesla_sessions(data["base"]), dry_run=False,
                                         lookback_days=7, conn=conn)
    assert (stats["updated"], stats["already_set"], stats["not_found"], stats["errors"]) == (2, 1, 1, 0)
    assert costs(conn, data["ids"]) == {"a1": 250.0, "b1": 300.0, "a3": 99.0, "home": None}


@pytest.mark.parametrize("dry_run", [True, False])
def test_excludes_home_and_unfinished_charges(conn, data, dry_run):
    import importer
    with conn.cursor() as cur:
        cur.execute("UPDATE charging_processes SET end_date = NULL WHERE id = %s",
                    (data["ids"]["a1"],))
    sessions = [
        tesla_session(VIN_A, data["base"], 250.0),
        tesla_session(VIN_A, data["base"] + timedelta(hours=8), 100.0),
    ]
    stats = importer.import_to_teslamate(sessions, dry_run=dry_run, lookback_days=7, conn=conn)
    assert stats["not_found"] == 2
    stored = costs(conn, data["ids"])
    assert stored["a1"] is None and stored["home"] is None


def test_dry_run_writes_nothing(conn, data):
    import importer
    stats = importer.import_to_teslamate(tesla_sessions(data["base"]), dry_run=True,
                                         lookback_days=7, conn=conn)
    assert stats["would_update"] == 2
    assert costs(conn, data["ids"])["a1"] is None


def test_outside_the_tolerance_is_not_matched(conn, data, monkeypatch):
    import importer
    monkeypatch.setattr(importer, "TIME_TOLERANCE_S", 120)
    late = tesla_session(VIN_A, data["base"] + timedelta(minutes=5), 250.0)
    stats = importer.import_to_teslamate([late], dry_run=False, lookback_days=7, conn=conn)
    assert stats["not_found"] == 1
    assert costs(conn, data["ids"])["a1"] is None


class FakeFleet:
    """No Tesla account in these tests."""

    base_url = "https://fleet-api.prd.eu.vn.cloud.tesla.com"

    def status(self):
        return {"logged_in": False, "expires_at": None, "updated_at": None}


def test_web_interface_on_teslamate_tables(conn, data, tmp_path, monkeypatch):
    import importer
    import web
    monkeypatch.setattr(importer, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(importer, "SETTINGS_FILE", str(tmp_path / "settings.json"))
    monkeypatch.setattr(importer, "LAST_RUN_FILE", str(tmp_path / "last_run.json"))
    app = web.create_app(root_path=PREFIX, password="", db_connector=connect, fleet_factory=FakeFleet)
    client = app.test_client()
    ids = data["ids"]

    html = client.get(PREFIX + "/charges").get_data(as_text=True)
    assert "Supercharger Humpolec" in html                     # location from addresses
    assert f"/charges/{ids['a1']}/cost" in html and f"/charges/{ids['home']}/cost" not in html

    missing = client.get(PREFIX + "/charges?missing=1").get_data(as_text=True)
    assert f"/charges/{ids['a1']}/cost" in missing and f"/charges/{ids['a3']}/cost" not in missing

    assert client.get(PREFIX + "/").status_code == 200        # overview counts charges without a cost

    token = re.search(r'name="csrf_token" value="([0-9a-f]+)"', html).group(1)
    resp = client.post(f"{PREFIX}/charges/{ids['a1']}/cost", data={"csrf_token": token, "cost": "123,45"})
    assert resp.status_code == 302
    assert costs(conn, ids)["a1"] == 123.45
