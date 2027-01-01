import time

import pytest

from whoshere import presence
from whoshere.db import Database
from whoshere.importer import import_v1, parse_v1
from whoshere.macutil import is_randomized, normalize_mac
from whoshere.unifi import (ClientInfo, IntegrationClient, NetDevice, SessionClient, Snapshot, UniFiError,
                            find_client_by_ip)

from mock_unifi import serve

AP1, AP2 = "b7:c5:21:08:82:32", "b6:98:4e:f7:a1:ca"
PHONE = "90:83:3e:7d:d3:6b"
GRACE = 600


@pytest.fixture
def db(tmp_path):
    return Database(tmp_path / "t.db")


def add_person(db, name, *macs):
    pid = db.run("INSERT INTO people (name, created_at) VALUES (?, ?)", (name, time.time()))
    for m in macs:
        db.run("INSERT INTO devices (mac, person_id) VALUES (?, ?)", (m, pid))
    return pid


def snap(online: dict, t: float):
    return Snapshot(
        clients=[ClientInfo(mac=m, name="phone", uplink_mac=ap) for m, ap in online.items()],
        devices=[NetDevice(AP1, "Sound Booth", "ap"), NetDevice(AP2, "Bullpen", "ap")],
        taken_at=t)


def events(db):
    return [(r["kind"], r["at"]) for r in db.all("SELECT kind, at FROM events ORDER BY id")]


# ---------------------------------------------------------------- MACs

def test_normalize_mac():
    assert normalize_mac("90-83-3E-7D-D3-6B") == PHONE
    assert normalize_mac("9083.3e7d.d36b") == PHONE
    assert normalize_mac("90833e7dd36b") == PHONE
    assert normalize_mac("nope") is None
    assert normalize_mac("") is None


def test_randomized_detection():
    assert is_randomized("da:11:22:33:44:55")  # 'a' -> locally administered
    assert is_randomized("02:00:00:00:00:00")
    assert not is_randomized(PHONE)


# ---------------------------------------------------------------- presence rules

def test_arrival_then_departure_after_grace(db):
    pid = add_person(db, "Alex", PHONE)
    t0 = 1_000_000.0
    presence.apply_snapshot(db, snap({}, t0), GRACE)
    assert db.one("SELECT state FROM presence")["state"] == "away"

    presence.apply_snapshot(db, snap({PHONE: AP1}, t0 + 60), GRACE)
    b = presence.board(db, stale_after=300, now=t0 + 61)
    assert b["verdict"] == "occupied"
    assert b["here"][0]["location"] == "Sound Booth"
    assert events(db) == [("arrive", t0 + 60)]

    # Phone sleeps for 5 minutes: still here, flagged as maybe leaving, no event
    presence.apply_snapshot(db, snap({}, t0 + 120), GRACE)
    presence.apply_snapshot(db, snap({}, t0 + 420), GRACE)
    b = presence.board(db, stale_after=300, now=t0 + 421)
    assert b["verdict"] == "occupied" and b["here"][0]["leaving"]
    presence.apply_snapshot(db, snap({PHONE: AP2}, t0 + 480), GRACE)  # back, roamed to Bullpen
    b = presence.board(db, stale_after=300, now=t0 + 481)
    assert b["here"][0]["location"] == "Bullpen" and not b["here"][0]["leaving"]
    assert len(events(db)) == 1

    # Really leaves: departure is recorded at last-seen time once grace passes
    presence.apply_snapshot(db, snap({}, t0 + 540), GRACE)
    presence.apply_snapshot(db, snap({}, t0 + 540 + GRACE - 1), GRACE)
    assert len(events(db)) == 1
    presence.apply_snapshot(db, snap({}, t0 + 540 + GRACE), GRACE)
    assert events(db)[-1] == ("depart", t0 + 480)
    assert presence.board(db, 300, now=t0 + 540 + GRACE + 1)["verdict"] == "clear"


def test_outage_does_not_count_as_absence(db):
    add_person(db, "Alex", PHONE)
    t0 = 2_000_000.0
    presence.apply_snapshot(db, snap({PHONE: AP1}, t0), GRACE)
    # UniFi unreachable for an hour; the next good poll happens to miss the dozing phone
    presence.apply_snapshot(db, snap({}, t0 + 3600), GRACE)
    assert db.one("SELECT state FROM presence")["state"] == "here"
    assert events(db) == []


def test_stale_data_never_says_all_clear(db):
    add_person(db, "Alex", PHONE)
    t0 = 3_000_000.0
    presence.apply_snapshot(db, snap({}, t0), GRACE)
    assert presence.board(db, stale_after=180, now=t0 + 60)["verdict"] == "clear"
    assert presence.board(db, stale_after=180, now=t0 + 181)["verdict"] == "stale"
    presence.record_failure(db, "boom", now=t0 + 200)
    b = presence.board(db, stale_after=180, now=t0 + 201)
    assert b["verdict"] == "stale" and b["last_error"] == "boom"


def test_unknown_ap_still_counts_as_here(db):
    add_person(db, "Alex", PHONE)
    presence.apply_snapshot(db, snap({PHONE: "11:22:33:44:55:66"}, 4_000_000.0), GRACE)
    b = presence.board(db, 300, now=4_000_001.0)
    assert b["verdict"] == "occupied" and b["here"][0]["location"] == "Unknown location"


def test_untracked_people_reported_but_not_blocking(db):
    add_person(db, "No Phone")
    presence.apply_snapshot(db, snap({}, 5_000_000.0), GRACE)
    b = presence.board(db, 300, now=5_000_001.0)
    assert b["verdict"] == "clear" and [p["name"] for p in b["untracked"]] == ["No Phone"]


def test_alias_overrides_unifi_name(db):
    add_person(db, "Alex", PHONE)
    presence.apply_snapshot(db, snap({PHONE: AP1}, 6_000_000.0), GRACE)
    db.run("UPDATE locations SET alias = 'Booth' WHERE mac = ?", (AP1,))
    assert presence.board(db, 300, now=6_000_001.0)["here"][0]["location"] == "Booth"


def test_catalog_records_all_clients(db):
    presence.apply_snapshot(db, snap({PHONE: AP1, "aa:aa:aa:aa:aa:aa": AP2}, 7_000_000.0), GRACE)
    presence.apply_snapshot(db, snap({PHONE: AP1}, 7_000_060.0), GRACE)
    rows = {r["mac"]: r["connected"] for r in db.all("SELECT mac, connected FROM devices")}
    assert rows == {PHONE: 1, "aa:aa:aa:aa:aa:aa": 0}


def test_prune_keeps_assigned_devices(db):
    add_person(db, "Alex", PHONE)
    old = time.time() - 90 * 86400
    presence.apply_snapshot(db, snap({PHONE: AP1, "aa:aa:aa:aa:aa:aa": AP2}, old), GRACE)
    presence.apply_snapshot(db, snap({}, old + 60), GRACE)
    presence.prune(db, history_days=30, device_retention_days=30)
    assert [r["mac"] for r in db.all("SELECT mac FROM devices")] == [PHONE]
    assert db.all("SELECT * FROM events") == []


# ---------------------------------------------------------------- v1 import

def test_import_v1(db):
    text = "Alex Rivera  90:83:3e:7d:d3:6b\nSam Ortiz\t28-DE-CF-88-F7-A2\n\nbad line\nPriya Shah  09:51:dc:e1:33:cf\n"
    entries, problems = parse_v1(text)
    assert len(entries) == 3 and len(problems) == 1
    added, assigned, _ = import_v1(db, text)
    assert (added, assigned) == (3, 3)
    added, assigned, _ = import_v1(db, text)  # idempotent
    assert added == 0
    assert db.one("SELECT COUNT(*) AS n FROM people")["n"] == 3


# ---------------------------------------------------------------- UniFi clients against the mock

@pytest.fixture(scope="module")
def mock():
    import urllib.request, json
    srv = serve(0)
    port = srv.server_address[1]
    def set_online(d):
        req = urllib.request.Request(f"http://127.0.0.1:{port}/_mock/online", data=json.dumps(d).encode(), method="POST")
        urllib.request.urlopen(req).read()
    yield f"http://127.0.0.1:{port}", set_online
    srv.shutdown()


def test_integration_client(mock):
    url, set_online = mock
    set_online({PHONE: AP1, "3c:22:fb:10:20:30": "0c:ea:14:00:00:01"})
    s = IntegrationClient(url, "test-key", "default", False).snapshot()
    by = {c.mac: c for c in s.clients}
    assert set(by) == {PHONE, "3c:22:fb:10:20:30"}  # VPN client without MAC skipped
    assert by[PHONE].uplink_mac == AP1 and by[PHONE].name == "Alexs-iPhone"
    assert by["3c:22:fb:10:20:30"].wired
    assert {d.name for d in s.devices} >= {"Sound Booth", "Office Switch"}


def test_integration_bad_key(mock):
    url, _ = mock
    with pytest.raises(UniFiError, match="API key"):
        IntegrationClient(url, "wrong", "default", False).snapshot()


def test_integration_unknown_site(mock):
    url, _ = mock
    with pytest.raises(UniFiError, match="Sites this key can see"):
        IntegrationClient(url, "test-key", "campus2", False).snapshot()


def test_session_client(mock):
    url, set_online = mock
    set_online({PHONE: AP2})
    c = SessionClient(url, "whoshere", "secret", "default", False)
    s = c.snapshot()
    assert [(x.mac, x.uplink_mac, x.name) for x in s.clients] == [(PHONE, AP2, "Alexs-iPhone")]
    c.csrf = "stale"  # simulate expired session -> re-login transparently
    assert len(c.snapshot().clients) == 1


def test_session_bad_password(mock):
    url, _ = mock
    with pytest.raises(UniFiError, match="login failed"):
        SessionClient(url, "whoshere", "nope", "default", False).snapshot()


def test_unreachable():
    with pytest.raises(UniFiError, match="Can't reach"):
        IntegrationClient("http://127.0.0.1:9", "k", "default", False).snapshot()


# ---------------------------------------------------------------- self-registration

def test_client_ips_and_lookup(mock):
    url, set_online = mock
    set_online({PHONE: AP1, "f0:18:98:aa:bb:cc": AP2})
    for client in (IntegrationClient(url, "test-key", "default", False),
                   SessionClient(url, "whoshere", "secret", "default", False)):
        s = client.snapshot()
        assert find_client_by_ip(s, "10.0.0.107").mac == PHONE
        assert find_client_by_ip(s, "::ffff:10.0.0.204").mac == "f0:18:98:aa:bb:cc"
        assert find_client_by_ip(s, "10.0.0.99") is None
        assert find_client_by_ip(s, None) is None


def test_register_page_flow(mock, tmp_path, monkeypatch):
    """Runs the real app and walks the self-register page as a phone at 127.0.0.1."""
    import http.cookiejar, json, re, threading, urllib.parse, urllib.request
    import uvicorn
    from whoshere.config import Settings
    from whoshere.web import create_app

    url, set_online = mock
    def set_ips(d):
        req = urllib.request.Request(url + "/_mock/ips", data=json.dumps(d).encode(), method="POST")
        urllib.request.urlopen(req).read()

    for k, v in {"DATA_DIR": str(tmp_path), "UNIFI_URL": url, "UNIFI_API_KEY": "test-key",
                 "ADMIN_PASSWORD": "admin", "SELF_REGISTER": "true", "REGISTER_CODE": "staff-code",
                 "STAFF_WIFI_NAME": "Staff WiFi"}.items():
        monkeypatch.setenv(k, v)
    settings = Settings.from_env()
    app = create_app(settings, start_poller=False)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    while not server.started:
        time.sleep(0.05)
    base = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def get():
        return opener.open(base + "/register").read().decode()

    def post(**fields):
        page = get()
        fields["csrf"] = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
        return opener.open(base + "/register", data=urllib.parse.urlencode(fields).encode()).read().decode()

    try:
        private = "da:11:22:33:44:55"
        set_online({private: AP1})
        set_ips({private: "127.0.0.1"})
        assert "private Wi-Fi address" in get() and "Staff WiFi" in get()

        set_online({PHONE: AP1})
        set_ips({})
        assert "wasn't found" in get()

        set_ips({PHONE: "127.0.0.1"})
        assert "Alexs-iPhone" in get() and "Registration code" in get()
        assert "That registration code" in post(name="Alex Rivera", code="wrong")
        assert db_people(settings) == []

        done = post(name="  Alex   Rivera ", code="staff-code")
        assert "registered to <strong>Alex Rivera</strong>" in done
        assert db_people(settings) == [("Alex Rivera", PHONE)]
        assert "already registered to <strong>Alex Rivera</strong>" in get()

        # A second phone with the same name (any case) joins the existing person
        set_online({"f0:18:98:aa:bb:cc": AP2})
        set_ips({"f0:18:98:aa:bb:cc": "127.0.0.1"})
        post(name="alex rivera", code="staff-code")
        assert sorted(db_people(settings)) == [("Alex Rivera", PHONE), ("Alex Rivera", "f0:18:98:aa:bb:cc")]
    finally:
        set_ips({})
        server.should_exit = True
        t.join(5)


def db_people(settings):
    return [(r["name"], r["mac"]) for r in Database(settings.db_path).all(
        "SELECT p.name, d.mac FROM people p JOIN devices d ON d.person_id = p.id ORDER BY d.mac")]


def test_changelog_matches_version():
    from whoshere import __version__
    from whoshere.changelog import CHANGELOG
    assert CHANGELOG[0]["version"] == __version__, "add a CHANGELOG entry for the new version"
    assert all(c["changes"] for c in CHANGELOG)


# ---------------------------------------------------------------- export / import

def _seed_site(db):
    t0 = 8_000_000.0
    a = add_person(db, "Alex Rivera", PHONE)
    add_person(db, "Sam Ortiz", "28:de:cf:88:f7:a2")
    add_person(db, "No Phone")
    presence.apply_snapshot(db, snap({PHONE: AP1, "3c:22:fb:10:20:30": AP2}, t0), GRACE)
    db.run("INSERT INTO events (person_id, kind, at, uplink, device_mac) VALUES (?, 'arrive', ?, ?, ?)",
           (a, t0 - 3600, AP1, PHONE))
    db.run("INSERT INTO events (person_id, kind, at, uplink) VALUES (?, 'depart', ?, ?)", (a, t0 - 600, AP2))
    db.run("UPDATE locations SET alias = 'Sanctuary' WHERE mac = ?", (AP1,))
    db.run("UPDATE devices SET ignored = 1 WHERE mac = '3c:22:fb:10:20:30'")
    db.run("UPDATE people SET active = 0 WHERE name = 'No Phone'")
    return a


def test_export_import_roundtrip(tmp_path):
    import json
    from whoshere.backup import export_data, import_text
    old = Database(tmp_path / "old.db")
    _seed_site(old)
    data = export_data(old, include_history=True)
    assert data["format"] == "whoshere-export" and len(data["people"]) == 3
    assert "history" in data and len(data["history"]) >= 1

    new = Database(tmp_path / "new.db")
    r = import_text(new, json.dumps(data))
    assert (r.people_added, r.devices_assigned, r.locations_named) == (3, 2, 1)
    assert r.events_added == len(data["history"])
    people = {p["name"]: p for p in new.all("SELECT * FROM people")}
    assert people["No Phone"]["active"] == 0
    owner = new.one("SELECT p.name FROM devices d JOIN people p ON p.id = d.person_id WHERE d.mac = ?", (PHONE,))
    assert owner["name"] == "Alex Rivera"
    assert new.one("SELECT alias FROM locations WHERE mac = ?", (AP1,))["alias"] == "Sanctuary"
    assert new.one("SELECT ignored FROM devices WHERE mac = '3c:22:fb:10:20:30'")["ignored"] == 1

    # Importing again changes nothing
    r2 = import_text(new, json.dumps(data))
    assert r2.people_added == 0 and r2.events_added == 0
    assert new.one("SELECT COUNT(*) AS n FROM people")["n"] == 3


def test_export_without_history(db):
    from whoshere.backup import export_data
    _seed_site(db)
    assert "history" not in export_data(db)


def test_import_merge_keeps_existing_and_reports_conflicts(db):
    import json
    from whoshere.backup import import_text
    add_person(db, "Already Here", "aa:aa:aa:aa:aa:01")
    add_person(db, "Owner", PHONE)
    data = {"format": "whoshere-export", "format_version": 1, "people": [
        {"id": 1, "name": "alex rivera", "devices": [{"mac": PHONE}]},
        {"id": 2, "name": "Owner", "devices": [{"mac": "90-83-3E-7D-D3-6B"}]},
    ]}
    r = import_text(db, json.dumps(data))
    assert r.people_added == 1 and r.people_updated == 1
    assert any("already belongs to Owner" in p for p in r.problems)
    assert db.one("SELECT COUNT(*) AS n FROM people")["n"] == 3


def test_import_replace_wipes_first(db):
    import json
    from whoshere.backup import import_text
    _seed_site(db)
    data = {"format": "whoshere-export", "format_version": 1,
            "people": [{"id": 9, "name": "Only One", "devices": [{"mac": "f4:0f:24:11:22:33"}]}]}
    import_text(db, json.dumps(data), replace=True)
    assert [r["name"] for r in db.all("SELECT name FROM people")] == ["Only One"]
    assert db.all("SELECT * FROM events") == []
    assert db.one("SELECT alias FROM locations WHERE mac = ?", (AP1,))["alias"] is None
    assert db.one("SELECT person_id FROM devices WHERE mac = ?", (PHONE,))["person_id"] is None


def test_import_detects_v1_and_rejects_junk(db):
    from whoshere.backup import ImportError_, import_text
    r = import_text(db, "﻿Alex Rivera  90:83:3e:7d:d3:6b\n")
    assert r.people_added == 1
    for bad in ["", "{not json", '{"format": "other"}',
                '{"format": "whoshere-export", "format_version": 99, "people": []}']:
        with pytest.raises(ImportError_):
            import_text(db, bad)


# ---------------------------------------------------------------- Wi-Fi networks

def _set(url, what, body):
    import json, urllib.request
    req = urllib.request.Request(f"{url}/_mock/{what}", data=json.dumps(body).encode(), method="POST")
    urllib.request.urlopen(req).read()


def test_integration_client_adds_wifi_names(mock):
    url, set_online = mock
    set_online({PHONE: AP1, "28:de:cf:88:f7:a2": AP2, "3c:22:fb:10:20:30": "0c:ea:14:00:00:01"})
    _set(url, "ssids", {"28:de:cf:88:f7:a2": "Office WiFi"})
    try:
        s = IntegrationClient(url, "test-key", "default", False).snapshot()
        by = {c.mac: c for c in s.clients}
        assert s.ssid_ok and by[PHONE].ssid == "Staff WiFi"
        assert by["28:de:cf:88:f7:a2"].ssid == "Office WiFi"
        assert by["3c:22:fb:10:20:30"].ssid is None  # wired
    finally:
        _set(url, "ssids", {})


def test_wifi_names_refused_keeps_working(mock):
    url, set_online = mock
    set_online({PHONE: AP1})
    _set(url, "legacy_key", {"ok": False})
    try:
        c = IntegrationClient(url, "test-key", "default", False)
        s = c.snapshot()
        assert [x.mac for x in s.clients] == [PHONE] and s.clients[0].ssid is None
        assert not s.ssid_ok and "Wi-Fi network names" in s.ssid_note
        # doesn't hammer the console: next poll skips the lookup until the retry time
        _set(url, "legacy_key", {"ok": True})
        assert not c.snapshot().ssid_ok
        c._ssid_retry_at = 0
        assert c.snapshot().clients[0].ssid == "Staff WiFi"
    finally:
        _set(url, "legacy_key", {"ok": True})


def test_wifi_lookup_off_when_not_wanted(mock):
    url, set_online = mock
    set_online({PHONE: AP1})
    s = IntegrationClient(url, "test-key", "default", False, want_ssid=False).snapshot()
    assert s.ssid_ok and s.clients[0].ssid is None


def test_session_client_reads_essid(mock):
    url, set_online = mock
    set_online({PHONE: AP2})
    s = SessionClient(url, "whoshere", "secret", "default", False).snapshot()
    assert s.clients[0].ssid == "Staff WiFi"


def test_presence_records_wifi(db):
    add_person(db, "Alex", PHONE)
    t0 = 9_000_000.0
    presence.apply_snapshot(db, snap({}, t0), GRACE)
    s = snap({PHONE: AP1}, t0 + 60)
    s.clients = [ClientInfo(mac=PHONE, name="p", uplink_mac=AP1, ssid="Office WiFi")]
    presence.apply_snapshot(db, s, GRACE)
    b = presence.board(db, 300, now=t0 + 61)
    assert b["here"][0]["wifi"] == "Office WiFi"
    assert db.one("SELECT ssid FROM events WHERE kind = 'arrive'")["ssid"] == "Office WiFi"
    assert db.one("SELECT last_ssid FROM devices WHERE mac = ?", (PHONE,))["last_ssid"] == "Office WiFi"
    # a poll without names (lookup refused) keeps the device's last known network
    s2 = snap({PHONE: AP1}, t0 + 120)
    s2.ssid_ok = False
    presence.apply_snapshot(db, s2, GRACE)
    assert db.one("SELECT last_ssid FROM devices WHERE mac = ?", (PHONE,))["last_ssid"] == "Office WiFi"


def test_existing_database_gets_new_columns(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE devices (mac TEXT PRIMARY KEY, person_id INTEGER, client_name TEXT, first_seen REAL,
            last_seen REAL, last_uplink TEXT, connected INTEGER NOT NULL DEFAULT 0, ignored INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE presence (person_id INTEGER PRIMARY KEY, state TEXT NOT NULL, since REAL, last_seen REAL,
            uplink TEXT, missing_since REAL);
        CREATE TABLE events (id INTEGER PRIMARY KEY, person_id INTEGER NOT NULL, kind TEXT NOT NULL, at REAL NOT NULL,
            uplink TEXT, device_mac TEXT);
        INSERT INTO devices (mac) VALUES ('90:83:3e:7d:d3:6b');
    """)
    conn.commit(); conn.close()
    db = Database(path)
    assert db.one("SELECT last_ssid FROM devices")["last_ssid"] is None
    Database(path)  # second start is a no-op


def test_watched_wifi_setting(monkeypatch, tmp_path):
    from whoshere.config import Settings
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("WIFI_NETWORKS", " Staff WiFi , Office WiFi,Staff WiFi ")
    monkeypatch.delenv("STAFF_WIFI_NAME", raising=False)
    s = Settings.from_env()
    assert s.wifi_networks == ("Staff WiFi", "Office WiFi")
    assert s.staff_wifi == "Staff WiFi or Office WiFi"
    assert s.is_watched_wifi("office wifi") and not s.is_watched_wifi("Guest WiFi")
    assert not s.is_watched_wifi(None)
    assert s.show_wifi_network
    monkeypatch.setenv("SHOW_WIFI_NETWORK", "false")
    monkeypatch.setenv("WIFI_NETWORKS", "")
    s = Settings.from_env()
    assert not s.show_wifi_network and s.is_watched_wifi("anything")


def test_two_networks_register_and_devices(mock, tmp_path, monkeypatch):
    """Runs the real app with WIFI_NETWORKS set: registration refuses the guest network,
    the Devices page shows only phones on the staff networks, the board shows the network."""
    import http.cookiejar, json, re, threading, urllib.parse, urllib.request
    import uvicorn
    from whoshere.config import Settings
    from whoshere.web import create_app

    url, set_online = mock
    staff2, guest = "28:de:cf:88:f7:a2", "f4:0f:24:11:22:33"
    for k, v in {"DATA_DIR": str(tmp_path), "UNIFI_URL": url, "UNIFI_API_KEY": "test-key",
                 "ADMIN_PASSWORD": "admin", "SELF_REGISTER": "true",
                 "WIFI_NETWORKS": "Staff WiFi, Office WiFi"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("STAFF_WIFI_NAME", raising=False)
    monkeypatch.delenv("REGISTER_CODE", raising=False)
    settings = Settings.from_env()
    app = create_app(settings, start_poller=False)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)
    base = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    get = lambda path: opener.open(base + path).read().decode()

    try:
        set_online({PHONE: AP1, staff2: AP2, guest: AP2, "3c:22:fb:10:20:30": "0c:ea:14:00:00:01"})
        _set(url, "ssids", {staff2: "Office WiFi", guest: "Guest WiFi"})

        # Registration from the guest network is refused and names both staff networks
        _set(url, "ips", {guest: "127.0.0.1"})
        page = get("/register")
        assert "connected to <strong>Guest WiFi</strong>" in page
        assert "<strong>Staff WiFi</strong> or <strong>Office WiFi</strong>" in page
        # ...but works from the second staff network
        _set(url, "ips", {staff2: "127.0.0.1"})
        assert "Add my phone</button>" in get("/register")

        # Devices page: staff networks only by default, everything with net=all
        app.state.poller.poll_once()
        login = get("/login")
        csrf = re.search(r'name="csrf" value="([^"]+)"', login).group(1)
        opener.open(base + "/login", data=urllib.parse.urlencode({"csrf": csrf, "password": "admin"}).encode())
        page = get("/admin/devices")
        assert PHONE in page and staff2 in page
        assert guest not in page and "3c:22:fb:10:20:30" not in page
        assert "Show all networks" in page and "Office WiFi" in page
        page = get("/admin/devices?show=unassigned&net=all")
        assert guest in page and "3c:22:fb:10:20:30" in page

        # Board shows the network next to the location
        pid = add_person(app.state.db, "Sam Ortiz")
        app.state.db.run("UPDATE devices SET person_id = ? WHERE mac = ?", (pid, staff2))
        app.state.poller.poll_once()
        assert '<span class="wifi">Office WiFi</span>' in get("/")
        status = json.loads(get("/api/status"))
        assert status["on_site"][0]["wifi"] == "Office WiFi"
        assert "Staff WiFi, Office WiFi" in get("/admin/status")
    finally:
        server.should_exit = True
        _set(url, "ssids", {})
        _set(url, "ips", {})


def test_export_import_keeps_wifi_in_history(db):
    from whoshere.backup import export_data, import_text
    import json
    pid = add_person(db, "Alex", PHONE)
    db.run("INSERT INTO events (person_id, kind, at, uplink, ssid) VALUES (?, 'arrive', 1, ?, 'Office WiFi')",
           (pid, AP1))
    data = export_data(db, include_history=True)
    assert data["history"][0]["wifi"] == "Office WiFi"
    other = Database(db.path + ".2")
    import_text(other, json.dumps(data))
    assert other.one("SELECT ssid FROM events")["ssid"] == "Office WiFi"


# ---------------------------------------------------------------- Docker address check

def test_default_gateway_and_masking(tmp_path):
    from whoshere.netcheck import default_gateway, masked_by_docker
    route = tmp_path / "route"
    route.write_text(
        "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
        "eth0\t00000000\t010011AC\t0003\t0\t0\t0\t00000000\t0\t0\t0\n"
        "eth0\t000011AC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0\n")
    assert default_gateway(str(route)) == "172.17.0.1"
    assert default_gateway(str(tmp_path / "missing")) is None
    assert masked_by_docker("172.17.0.1", gateway="172.17.0.1", in_container=True)
    assert masked_by_docker("::ffff:172.17.0.1", gateway="172.17.0.1", in_container=True)
    assert not masked_by_docker("192.168.1.50", gateway="172.17.0.1", in_container=True)
    assert not masked_by_docker("172.17.0.1", gateway="172.17.0.1", in_container=False)


# ---------------------------------------------------------------- Google Chat

def _chat_settings(monkeypatch, tmp_path, **extra):
    from whoshere.config import Settings
    env = {"DATA_DIR": str(tmp_path), "GOOGLE_CHAT_SUBSCRIPTION": "projects/whoshere-test/subscriptions/whoshere-chat",
           "TZ": "America/Phoenix", "STALE_AFTER_SECONDS": "300", "POLL_INTERVAL_SECONDS": "60"}
    env.update(extra)
    for k in ("GOOGLE_CHAT_ALLOWED", "BOARD_URL", "WIFI_NETWORKS", "GOOGLE_CHAT_PRIVATE_REPLIES", "GOOGLE_CHAT_PROJECT"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return Settings.from_env()


def _campus(db, now):
    """Alex here in the Sound Booth, Sam left this morning, Jordan untracked, Taylor never seen."""
    alex = add_person(db, "Alex Rivera", PHONE)
    sam = add_person(db, "Sam Ortiz", "28:de:cf:88:f7:a2")
    add_person(db, "Jordan Lee")
    add_person(db, "Taylor Brooks", "f4:0f:24:11:22:33")
    add_person(db, "Taylor Nguyen", "f4:0f:24:11:22:44")
    s = snap({PHONE: AP1}, now - 30)
    s.clients = [ClientInfo(mac=PHONE, name="p", uplink_mac=AP1, ssid="Staff WiFi")]
    presence.apply_snapshot(db, s, GRACE)
    db.run("INSERT INTO events (person_id, kind, at, uplink) VALUES (?, 'arrive', ?, ?)", (sam, now - 3600, AP2))
    db.run("INSERT INTO events (person_id, kind, at, uplink) VALUES (?, 'depart', ?, ?)", (sam, now - 1800, AP2))
    return alex, sam


def test_parse_event_formats():
    from whoshere.chatbot import parse_event
    from mock_google import addon_command_event, dm_event, slash_event
    r = parse_event(slash_event(1, "/whoshere Taylor", " Taylor", space_type="SPACE"))
    assert (r.kind, r.command_id, r.text, r.space, r.space_type) == ("message", 1, "Taylor", "spaces/AAA", "SPACE")
    assert r.user_email == "pat@example.org" and r.thread == "spaces/AAA/threads/T1"
    # annotation only (no message.slashCommand)
    e = slash_event(2, "/allclear", "")
    del e["message"]["slashCommand"]
    assert parse_event(e).command_id == 2
    # command recognised by name when IDs are missing
    e = dm_event("/history Sam")
    r = parse_event(e)
    assert (r.command_id, r.text) == (3, "Sam")
    # Workspace add-on format
    r = parse_event(addon_command_event(1, "/whoshere Alex"))
    assert (r.command_id, r.text, r.space, r.space_type) == (1, "Alex", "spaces/BBB", "SPACE")
    # added / removed
    assert parse_event({"type": "ADDED_TO_SPACE", "space": {"name": "spaces/C"}}).kind == "added"
    assert parse_event({"type": "REMOVED_FROM_SPACE", "space": {"name": "spaces/C"}}).kind == "removed"


def test_chat_replies(db, monkeypatch, tmp_path):
    from whoshere.chatbot import parse_event, reply_for
    from mock_google import dm_event, slash_event
    s = _chat_settings(monkeypatch, tmp_path, BOARD_URL="http://whoshere.local:8085/")
    from datetime import datetime
    now = datetime.now(s.timezone).replace(hour=12, minute=0, second=0).timestamp()  # midday, so "today" is stable
    _campus(db, now)
    ask = lambda ev: reply_for(parse_event(ev), db, s, now=now).text

    out = ask(slash_event(1, "/whoshere", ""))
    assert "Not clear — 1 person on campus" in out
    assert "*Alex Rivera* — Sound Booth · Staff WiFi" in out
    assert "Not tracked" in out and "Jordan Lee" in out
    assert out.endswith("\nBoard: http://whoshere.local:8085")
    assert "|" not in out

    out = ask(slash_event(1, "/whoshere taylor", " taylor"))
    assert "*Taylor Brooks*" in out and "*Taylor Nguyen*" in out and "Alex" not in out
    out = ask(slash_event(1, "/whoshere alex", " alex"))
    assert out.startswith("🟢 *Alex Rivera*")
    assert "Nobody on the board matches “Zed”" in ask(slash_event(1, "/whoshere Zed", " Zed"))

    out = ask(slash_event(2, "/allclear", ""))
    assert "Not clear" in out and "Alex Rivera" in out and "Not tracked:_ Jordan Lee" in out

    out = ask(slash_event(3, "/history", ""))
    assert "*Sam Ortiz* arrived" in out and "*Sam Ortiz* left" in out
    assert "for Sam Ortiz" in ask(slash_event(3, "/history sam", " sam"))
    assert "No arrivals or departures today for Alex Rivera" in ask(slash_event(3, "/history alex", " alex"))

    # plain DM text
    assert "Not clear" in ask(dm_event("all clear?"))
    assert "*Alex Rivera*" in ask(dm_event("who's here"))
    assert "/allclear" in ask(dm_event("help"))
    assert "Taylor Brooks" in ask(dm_event("Taylor"))


def test_chat_all_clear_and_stale(db, monkeypatch, tmp_path):
    from whoshere.chatbot import parse_event, reply_for
    from mock_google import slash_event
    s = _chat_settings(monkeypatch, tmp_path)
    now = time.time()
    add_person(db, "Alex Rivera", PHONE)
    presence.apply_snapshot(db, snap({}, now - 10), GRACE)
    out = reply_for(parse_event(slash_event(2, "/allclear", "")), db, s, now=now).text
    assert out.startswith("🟢 *All clear to arm*")
    out = reply_for(parse_event(slash_event(2, "/allclear", "")), db, s, now=now + 3600).text
    assert "Can't confirm" in out and "Walk the building" in out


def test_chat_allowlist(db, monkeypatch, tmp_path):
    from whoshere.chatbot import parse_event, reply_for
    from mock_google import slash_event
    s = _chat_settings(monkeypatch, tmp_path, GOOGLE_CHAT_ALLOWED="@example.org, guest@gmail.com")
    ok = reply_for(parse_event(slash_event(2, "/allclear", "")), db, s).text
    assert "not on the list" not in ok
    out = reply_for(parse_event(slash_event(2, "/allclear", "", email="someone@else.org")), db, s).text
    assert "not on the list" in out
    assert "not on the list" not in reply_for(parse_event(slash_event(2, "/allclear", "", email="Guest@Gmail.com")), db, s).text


def test_chat_bridge_end_to_end(db, monkeypatch, tmp_path):
    import json
    from whoshere.gchat import ChatBridge, ChatSetupError
    from mock_google import SUBSCRIPTION, FakeGoogle, dm_event, slash_event
    g = FakeGoogle()
    try:
        s = _chat_settings(monkeypatch, tmp_path)
        bridge = ChatBridge(s, db, pubsub_url=g.url, chat_url=g.url, token_url=g.url + "/token")
        # no key yet
        with pytest.raises(ChatSetupError, match="No service account key"):
            bridge.pull_once()
        s.chat_key_file.write_text(json.dumps(g.key))
        bridge.reset()
        _campus(db, time.time())

        g.queue += [slash_event(1, "/whoshere", "", space_type="SPACE", space="spaces/TEAM",
                                msg="spaces/TEAM/messages/1"),
                    dm_event("all clear?"),
                    dm_event("all clear?")]  # same message delivered twice
        assert bridge.pull_once() == 3
        assert len(g.acked) == 3
        assert len(g.sent) == 2  # the duplicate isn't answered twice
        team, dm = g.sent
        card = team["body"]["cardsV2"][0]["card"]
        assert team["space"] == "spaces/TEAM" and "Alex Rivera" in team["body"]["fallbackText"]
        rows = [w["decoratedText"] for sec in card["sections"] for w in sec["widgets"] if "decoratedText" in w]
        assert any("Alex Rivera" in r["text"] and r.get("topLabel", "").startswith("Sound Booth") for r in rows)
        assert team["body"]["privateMessageViewer"] == {"name": "users/111"}  # shared space: private
        assert team["body"]["thread"]["name"] == "spaces/TEAM/threads/T1"
        assert team["query"]["messageReplyOption"] == ["REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD"]
        assert "privateMessageViewer" not in dm["body"]  # DM: normal reply
        assert bridge.replies_sent == 2 and bridge.last_pull_ok

        # If Chat won't take a private reply, answer in the space instead
        g.reject_private = True
        g.queue.append(slash_event(2, "/allclear", "", space_type="SPACE", space="spaces/TEAM",
                                   msg="spaces/TEAM/messages/5"))
        bridge.pull_once()
        last = g.sent[-1]["body"]
        assert "privateMessageViewer" not in last and "Not clear" in json.dumps(last["cardsV2"])

        # If Chat won't take a card, plain text goes instead, each person on their own line
        g.reject_private = False
        g.reject_cards = True
        g.queue.append(slash_event(1, "/whoshere", "", msg="spaces/AAA/messages/77"))
        bridge.pull_once()
        assert "cardsV2" not in g.sent[-1]["body"] and "\n• *Alex Rivera*" in g.sent[-1]["body"]["text"]
        g.reject_cards = False

        # Permission problem on the subscription is explained
        g.pull_status = 403
        with pytest.raises(ChatSetupError, match="Pub/Sub Subscriber"):
            bridge.pull_once()
        g.pull_status = 200

        # Bad key is explained
        bad = dict(g.key, private_key=__import__("mock_google").make_key()[0]["private_key"])
        s.chat_key_file.write_text(json.dumps(bad))
        bridge.reset()
        with pytest.raises(ChatSetupError, match="rejected the service account key"):
            bridge.pull_once()
    finally:
        g.close()


def test_chat_subscription_setting(monkeypatch, tmp_path):
    from whoshere.config import Settings
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("GOOGLE_CHAT_SUBSCRIPTION", "whoshere-chat")
    monkeypatch.setenv("GOOGLE_CHAT_PROJECT", "example-whoshere")
    assert Settings.from_env().chat_subscription == "projects/example-whoshere/subscriptions/whoshere-chat"
    monkeypatch.delenv("GOOGLE_CHAT_PROJECT")
    with pytest.raises(SystemExit):
        Settings.from_env()
    monkeypatch.setenv("GOOGLE_CHAT_SUBSCRIPTION", "")
    assert Settings.from_env().chat_subscription == ""


def test_help_sheets_and_person_history(tmp_path, monkeypatch):
    """Help page, both cheat sheets, and clicking a name through to that person's history."""
    import re, threading, urllib.request
    import uvicorn
    from whoshere.config import Settings
    from whoshere.web import create_app
    for k, v in {"DATA_DIR": str(tmp_path), "UNIFI_URL": "http://127.0.0.1:9", "UNIFI_API_KEY": "k",
                 "ADMIN_PASSWORD": "admin", "SELF_REGISTER": "true",
                 "GOOGLE_CHAT_SUBSCRIPTION": "projects/p/subscriptions/s",
                 "BOARD_URL": "http://nas.example.org:8085"}.items():
        monkeypatch.setenv(k, v)
    app = create_app(Settings.from_env(), start_poller=False)
    db = app.state.db
    t0 = time.time()
    sam = add_person(db, "Sam Ortiz", PHONE)
    add_person(db, "Alex Rivera", "28:de:cf:88:f7:a2")
    presence.apply_snapshot(db, snap({PHONE: AP1}, t0 - 5), GRACE)
    db.run("INSERT INTO events (person_id, kind, at, uplink) VALUES (?, 'arrive', ?, ?)", (sam, t0 - 3600, AP1))
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)
    base = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    get = lambda p: urllib.request.urlopen(base + p).read().decode()
    try:
        page = get("/help")
        assert "Reading the board" in page and "Google Chat" in page and "/register" in page
        assert "http://nas.example.org:8085" in page
        board_sheet = get("/help/sheet/board")
        assert "Quick guide" in board_sheet and "nas.example.org:8085/register" in board_sheet
        chat_sheet = get("/help/sheet/chat")
        assert "/allclear" in chat_sheet and "Start a chat" in chat_sheet
        generic = get("/help/sheet/board?generic=1")
        assert "nas.example.org" not in generic and 'class="blank"' in generic
        # name on the board links to that person's history
        board = get("/")
        link = re.search(r'href="(/history\?person=%d&amp;days=30)"' % sam, board).group(1).replace("&amp;", "&")
        hist = get(link)
        assert "<h1>Sam Ortiz</h1>" in hist and "Sound Booth" in hist and "Arrived" in hist
        assert "Alex Rivera</a>" not in hist
        assert 'href="/history?person=%d' % sam in get("/history")
    finally:
        server.should_exit = True


def test_refresh_script_on_live_pages(tmp_path, monkeypatch):
    import threading, urllib.request
    import uvicorn
    from whoshere.config import Settings
    from whoshere.web import create_app
    for k, v in {"DATA_DIR": str(tmp_path), "UNIFI_URL": "http://127.0.0.1:9", "UNIFI_API_KEY": "k"}.items():
        monkeypatch.setenv(k, v)
    app = create_app(Settings.from_env(), start_poller=False)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)
    base = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    get = lambda p: urllib.request.urlopen(base + p).read().decode()
    try:
        board, history, help_ = get("/"), get("/history"), get("/help")
        assert "<body data-live>" in board and "<body data-live>" in history and "<body data-live>" not in help_
        assert "refresh.js" in board and "data-refresh-now" in board
        assert "enablePullToRefresh" in get("/static/refresh.js")
    finally:
        server.should_exit = True



def test_chat_cards_one_row_per_person(db, monkeypatch, tmp_path):
    from whoshere.chatbot import parse_event, reply_for
    from mock_google import slash_event
    s = _chat_settings(monkeypatch, tmp_path, BOARD_URL="http://whoshere.example.org")
    now = time.time()
    add_person(db, "Casey <Morgan>", PHONE)
    add_person(db, "Riley Chen", "28:de:cf:88:f7:a2")
    add_person(db, "Taylor Brooks", "f4:0f:24:11:22:33")
    snap1 = snap({}, now - 30)
    snap1.clients = [ClientInfo(mac=PHONE, name="p", uplink_mac=AP1, ssid="Band WiFi"),
                     ClientInfo(mac="28:de:cf:88:f7:a2", name="p", uplink_mac=AP2, ssid="Staff WiFi"),
                     ClientInfo(mac="f4:0f:24:11:22:33", name="p", uplink_mac=AP1, ssid="Staff WiFi")]
    presence.apply_snapshot(db, snap1, GRACE)
    for cid, cmd in ((1, "/whoshere"), (2, "/allclear")):
        r = reply_for(parse_event(slash_event(cid, cmd, "")), db, s, now=now)
        card = r.card["card"]
        assert card["header"]["title"] == "Who's Here" and "imageUrl" not in card["header"]
        assert "Not clear — 3 people on campus" in card["sections"][0]["widgets"][0]["textParagraph"]["text"]
        rows = [w["decoratedText"] for sec in card["sections"] for w in sec["widgets"] if "decoratedText" in w]
        assert len(rows) == 3  # one row each
        assert rows[0]["text"] == "<b>Casey &lt;Morgan&gt;</b>"  # names are escaped
        assert rows[0]["topLabel"] == "Sound Booth · Band WiFi"
        button = card["sections"][-1]["widgets"][0]["buttonList"]["buttons"][0]
        assert button["onClick"]["openLink"]["url"] == "http://whoshere.example.org"
        # plain-text version: one line per person
        assert r.text.count("\n• ") == 3
    r = reply_for(parse_event(slash_event(3, "/history", "")), db, s, now=now)
    assert r.card is None or r.card["card"]  # no events today -> plain text is fine
    r = reply_for(parse_event(slash_event(1, "/whoshere taylor", " taylor")), db, s, now=now)
    rows = [w["decoratedText"] for sec in r.card["card"]["sections"] for w in sec["widgets"] if "decoratedText" in w]
    assert len(rows) == 1 and "Taylor Brooks" in rows[0]["text"] and "Here" in rows[0]["text"]


def test_chat_card_icon_setting(db, monkeypatch, tmp_path):
    from whoshere.chatbot import parse_event, reply_for
    from mock_google import slash_event
    s = _chat_settings(monkeypatch, tmp_path, CHAT_AVATAR_URL="https://www.example.org/whoshere.png")
    add_person(db, "Alex Rivera", PHONE)
    presence.apply_snapshot(db, snap({PHONE: AP1}, time.time()), GRACE)
    header = reply_for(parse_event(slash_event(1, "/whoshere", "")), db, s).card["card"]["header"]
    assert header["imageUrl"] == "https://www.example.org/whoshere.png" and header["imageType"] == "CIRCLE"


# ---------------------------------------------------------------- teams

def test_board_teams_filter_but_verdict_stays_campus_wide(db):
    t0 = 9_000_000.0
    alex = add_person(db, "Alex Rivera", PHONE)
    sam = add_person(db, "Sam Ortiz", "28:de:cf:88:f7:a2")
    add_person(db, "No Phone")
    worship = db.run("INSERT INTO teams (name, created_at) VALUES ('Worship', 0)")
    office = db.run("INSERT INTO teams (name, created_at) VALUES ('Office', 0)")
    with db.connect() as conn:
        presence.set_person_teams(conn, alex, [worship, office])
        presence.set_person_teams(conn, sam, [office, 999])  # unknown team ignored
    presence.apply_snapshot(db, snap({PHONE: AP1}, t0), GRACE)

    b = presence.board(db, 3600, now=t0, team=office)
    assert b["verdict"] == "occupied" and len(b["here_all"]) == 1
    assert [p["name"] for p in b["people"]] == ["Alex Rivera", "Sam Ortiz"]
    assert {t["name"]: (t["here"], t["total"]) for t in b["teams"]} == {"Office": (1, 2), "Worship": (1, 1)}
    assert b["people"][0]["teams"] == ["Office", "Worship"]

    # A team with nobody here still shows the campus as not clear
    presence.apply_snapshot(db, snap({"28:de:cf:88:f7:a2": AP1}, t0 + 10), GRACE)
    b = presence.board(db, 3600, now=t0 + 10, team=worship)
    assert [p["name"] for p in b["people"]] == ["Alex Rivera"]
    assert [p["leaving"] for p in b["here"]] == [True]  # still in the grace period
    assert [p["name"] for p in b["here_all"]] == ["Alex Rivera", "Sam Ortiz"]
    presence.apply_snapshot(db, snap({"28:de:cf:88:f7:a2": AP1}, t0 + GRACE + 20), GRACE)
    b = presence.board(db, 3600, now=t0 + GRACE + 20, team=worship)
    assert b["here"] == [] and b["verdict"] == "occupied"  # Worship is gone, Sam isn't
    assert presence.board(db, 3600, now=t0, team=12345)["team"] is None

    db.run("DELETE FROM teams WHERE id = ?", (office,))
    assert db.one("SELECT COUNT(*) AS n FROM person_teams")["n"] == 1


def test_export_import_keeps_teams(db, tmp_path):
    a = add_person(db, "Alex Rivera", PHONE)
    add_person(db, "Sam Ortiz")
    tid = db.run("INSERT INTO teams (name, created_at) VALUES ('Worship', 0)")
    db.run("INSERT INTO teams (name, created_at) VALUES ('Empty', 0)")
    db.run("INSERT INTO person_teams VALUES (?, ?)", (a, tid))
    from whoshere.backup import export_data, import_text
    import json
    data = export_data(db)
    assert data["teams"] == ["Empty", "Worship"]
    assert [p["teams"] for p in data["people"]] == [["Worship"], []]

    other = Database(tmp_path / "other.db")
    result = import_text(other, json.dumps(data))
    assert result.teams_added == 2 and "2 teams added" in result.summary()
    assert [tuple(r) for r in other.all(
        "SELECT p.name, t.name FROM person_teams pt JOIN people p ON p.id = pt.person_id "
        "JOIN teams t ON t.id = pt.team_id")] == [("Alex Rivera", "Worship")]
    # importing again doesn't duplicate teams
    assert import_text(other, json.dumps(data)).teams_added == 0
    import_text(other, json.dumps(data), replace=True)
    assert other.one("SELECT COUNT(*) AS n FROM teams")["n"] == 2


def test_team_pages_and_register_teams(mock, tmp_path, monkeypatch):
    """Admin creates a team, adds a member, the board drills down, and a phone signs up with a team."""
    import http.cookiejar, json, re, threading, urllib.parse, urllib.request
    import uvicorn
    from whoshere.config import Settings
    from whoshere.web import create_app

    url, set_online = mock
    def set_ips(d):
        req = urllib.request.Request(url + "/_mock/ips", data=json.dumps(d).encode(), method="POST")
        urllib.request.urlopen(req).read()

    for k, v in {"DATA_DIR": str(tmp_path), "UNIFI_URL": url, "UNIFI_API_KEY": "test-key",
                 "ADMIN_PASSWORD": "admin", "SELF_REGISTER": "true",
                 "STAFF_WIFI_NAME": "Staff WiFi"}.items():
        monkeypatch.setenv(k, v)
    app = create_app(Settings.from_env(), start_poller=False)
    db = app.state.db
    sam = add_person(db, "Sam Ortiz", "28:de:cf:88:f7:a2")
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    while not server.started:
        time.sleep(0.05)
    base = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    get = lambda p: opener.open(base + p).read().decode()

    def post(path, fields, page=None):
        page = page or get(path)
        fields = list(fields) + [("csrf", re.search(r'name="csrf" value="([^"]+)"', page).group(1))]
        return opener.open(base + path, data=urllib.parse.urlencode(fields).encode()).read().decode()

    try:
        assert "team-chip" not in get("/")  # no teams, no buttons
        post("/login?next=/admin/teams", [("password", "admin")])
        page = post("/admin/teams", [("action", "add"), ("name", "  Worship  Team ")])
        assert "<h1>Worship Team</h1>" in page and "Sam Ortiz" in page
        tid = db.one("SELECT id FROM teams")["id"]
        assert "already a team" in post("/admin/teams", [("action", "add"), ("name", "worship team")])
        post(f"/admin/teams/{tid}", [("action", "members"), ("person", str(sam))])
        assert "Worship Team" in get("/admin/people")

        board = get(f"/?team={tid}")
        assert "Worship Team: 1 of 1 here" in board and "Sam Ortiz" in board
        assert json.loads(get(f"/api/status?team={tid}"))["team"]["name"] == "Worship Team"
        assert "Worship Team:" not in get("/?team=999")  # unknown team: back to everyone

        # Person page: clear teams, then put back
        post(f"/admin/people/{sam}", [("action", "teams")])
        assert db.one("SELECT COUNT(*) AS n FROM person_teams")["n"] == 0
        post(f"/admin/people/{sam}", [("action", "teams"), ("team", str(tid))])
        get("/logout")

        # Self-register with a team
        set_online({PHONE: AP1})
        set_ips({})
        assert "10–15 minutes" in get("/register")
        set_ips({PHONE: "127.0.0.1"})
        form = get("/register")
        assert "Your team(s)" in form and f'value="{tid}"' in form
        post("/register", [("name", "Alex Rivera"), ("team", str(tid))], page=form)
        assert [tuple(r) for r in db.all(
            "SELECT p.name FROM person_teams pt JOIN people p ON p.id = pt.person_id ORDER BY p.name")] \
            == [("Alex Rivera",), ("Sam Ortiz",)]

        # Deleting the team keeps the people
        post("/login?next=/admin/teams", [("password", "admin")])
        post(f"/admin/teams/{tid}", [("action", "delete")])
        assert db.one("SELECT COUNT(*) AS n FROM people")["n"] == 2
        assert "team-chip" not in get(f"/?team={tid}")
    finally:
        set_ips({})
        server.should_exit = True
        t.join(5)


# ---------------------------------------------------------------- sign in with Google

def test_google_login_required_to_view(tmp_path, monkeypatch):
    """GOOGLE_LOGIN=true: the board needs a Google sign-in from an allowed account, and the
    sign-in only lasts GOOGLE_LOGIN_DAYS from when it happened."""
    import http.cookiejar, threading, urllib.error, urllib.parse, urllib.request
    import jwt as pyjwt
    import uvicorn
    from whoshere import glogin
    from whoshere.config import Settings
    from whoshere.web import create_app

    for k, v in {"DATA_DIR": str(tmp_path), "ADMIN_PASSWORD": "admin", "VIEW_PASSWORD": "view",
                 "GOOGLE_LOGIN": "true", "GOOGLE_CLIENT_ID": "cid.apps.googleusercontent.com",
                 "GOOGLE_CLIENT_SECRET": "secret", "BOARD_URL": "",
                 "GOOGLE_LOGIN_ALLOWED": "@example.org, guest.helper@gmail.com"}.items():
        monkeypatch.setenv(k, v)
    settings = Settings.from_env()
    assert settings.google_login_days == 30

    claims = {}
    def fake_token(s, code, redirect_uri):
        assert code == "the-code" and redirect_uri.endswith("/auth/google/callback")
        return 200, {"id_token": pyjwt.encode(claims, "x" * 32, algorithm="HS256")}
    monkeypatch.setattr(glogin, "_post_token", fake_token)

    app = create_app(settings, start_poller=False)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    while not server.started:
        time.sleep(0.05)
    base = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **kw):
            return None

    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar), NoRedirect)

    def get(path):
        """(status, Location or body)"""
        try:
            r = opener.open(base + path)
            return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("Location") or e.read().decode()

    def sign_in(**c):
        status, google = get("/auth/google?next=/history")
        assert status == 303 and google.startswith(glogin.AUTH_URL)
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(google).query)
        assert q["client_id"] == ["cid.apps.googleusercontent.com"] and "hd" not in q
        claims.clear()
        claims.update({"iss": "https://accounts.google.com", "aud": "cid.apps.googleusercontent.com",
                       "exp": time.time() + 3600, "nonce": q["nonce"][0], "email_verified": True, **c})
        return get(f"/auth/google/callback?state={q['state'][0]}&code=the-code")

    try:
        # Not signed in: board, history, help and the API are all closed
        assert get("/") == (303, "/login?next=/")
        assert get("/api/status")[0] == 401
        assert get("/help")[0] == 303
        status, page = get("/login?next=/")
        assert "Sign in with Google" in page and 'name="password"' not in page
        assert get("/healthz") == (200, "ok")

        # The view password no longer opens the board
        status, page = get("/login?next=/admin/people")
        assert 'name="password"' in page

        # Wrong state is refused
        assert get("/auth/google/callback?state=nope&code=x") == (303, "/login")

        # A personal account that isn't on the list
        assert sign_in(email="someone@gmail.com", name="Some One") == (303, "/login?next=/history")
        # A personal Google account using a work address (no Workspace hd claim)
        assert sign_in(email="alex@example.org", name="Alex") == (303, "/login?next=/history")
        assert get("/")[0] == 303

        # A Workspace account in the allowed domain
        assert sign_in(email="Alex@example.org", hd="example.org", name="Alex Rivera") == (303, "/history")
        assert get("/")[0] == 200 and get("/api/status")[0] == 200

        # 31 days later the sign-in has run out, even though the cookie is still there
        real = time.time
        monkeypatch.setattr(time, "time", lambda: real() + 31 * 86400)
        assert get("/") == (303, "/login?next=/")
        monkeypatch.setattr(time, "time", real)
        assert get("/")[0] == 303  # and it was cleared, not just hidden

        # A single listed outside email works too
        assert sign_in(email="guest.helper@gmail.com", name="Helper") == (303, "/history")
        assert get("/")[0] == 200
        get("/logout")
        assert get("/")[0] == 303
    finally:
        server.should_exit = True
        t.join(5)


def test_google_login_settings(monkeypatch, tmp_path):
    from whoshere import glogin
    from whoshere.config import Settings
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("GOOGLE_LOGIN", "true")
    with pytest.raises(SystemExit, match="GOOGLE_CLIENT_ID"):
        Settings.from_env()
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "s")
    with pytest.raises(SystemExit, match="GOOGLE_LOGIN_ALLOWED"):
        Settings.from_env()
    monkeypatch.setenv("GOOGLE_LOGIN_ALLOWED", "@Example.org")
    monkeypatch.setenv("GOOGLE_LOGIN_DAYS", "14")
    s = Settings.from_env()
    assert s.google_login_allowed == ("@example.org",) and s.google_login_days == 14
    assert "hd=example.org" in glogin.auth_url(s, "https://x/auth/google/callback", "st", "n")
    assert glogin.allowed(s, "a@example.org", "example.org")
    assert not glogin.allowed(s, "a@example.org.evil.com", "example.org")
    assert not glogin.allowed(s, "a@example.org", None)


def test_google_redirect_uri_is_https(tmp_path, monkeypatch):
    """Behind a reverse proxy the app sees http://, but Google needs https:// for real hosts."""
    from urllib.parse import parse_qs, urlsplit
    from starlette.requests import Request
    from whoshere.config import Settings
    from whoshere.web import create_app

    for k, v in {"DATA_DIR": str(tmp_path), "GOOGLE_LOGIN": "true", "GOOGLE_CLIENT_ID": "cid",
                 "GOOGLE_CLIENT_SECRET": "s", "GOOGLE_LOGIN_ALLOWED": "@example.org"}.items():
        monkeypatch.setenv(k, v)

    async def start(board_url, host):
        monkeypatch.setenv("BOARD_URL", board_url)
        app = create_app(Settings.from_env(), start_poller=False)
        route = next(r for r in app.routes if getattr(r, "path", "") == "/auth/google")
        scope = {"type": "http", "method": "GET", "path": "/auth/google", "query_string": b"",
                 "headers": [(b"host", host.encode())], "scheme": "http", "server": (host, 80),
                 "session": {}, "app": app}
        resp = await route.endpoint(Request(scope))
        return parse_qs(urlsplit(resp.headers["location"]).query)["redirect_uri"][0]

    import asyncio
    run = lambda *a: asyncio.run(start(*a))
    assert run("", "whoshere.example.org") == "https://whoshere.example.org/auth/google/callback"
    assert run("http://whoshere.example.org", "whoshere.example.org") == \
        "https://whoshere.example.org/auth/google/callback"
    assert run("", "localhost:8080") == "http://localhost:8080/auth/google/callback"


def _serve_app(app, **config):
    import threading
    import uvicorn
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", **config))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    while not server.started:
        time.sleep(0.05)
    return server, t, f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"


def _browser(base):
    """A cookie-keeping client that doesn't follow redirects. get/post return (status, Location or body)."""
    import http.cookiejar, urllib.error, urllib.parse, urllib.request

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **kw):
            return None

    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()), NoRedirect)

    def call(path, data=None, headers=None):
        req = urllib.request.Request(base + path, data=urllib.parse.urlencode(data).encode() if data else None,
                                     headers=headers or {})
        try:
            r = opener.open(req)
            return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("Location") or e.read().decode()
    return call


def _csrf(page):
    import re
    return re.search(r'name="csrf" value="([^"]+)"', page).group(1)


def test_local_networks_setting(monkeypatch, tmp_path):
    from whoshere.config import Settings
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LOCAL_NETWORKS", "192.168.92.0/22, 192.168.4.0/23,192.168.6.0/24")
    s = Settings.from_env()
    assert [str(n) for n in s.local_networks] == ["192.168.92.0/22", "192.168.4.0/23", "192.168.6.0/24"]
    for ip in ("192.168.92.1", "192.168.95.254", "192.168.5.10", "192.168.6.200", "::ffff:192.168.4.9"):
        assert s.is_local_ip(ip), ip
    for ip in ("192.168.96.1", "192.168.7.1", "66.210.247.65", "::1", "", None, "nonsense"):
        assert not s.is_local_ip(ip), ip
    monkeypatch.setenv("LOCAL_NETWORKS", "192.168.4.0/33")
    with pytest.raises(SystemExit, match="LOCAL_NETWORKS"):
        Settings.from_env()
    monkeypatch.delenv("LOCAL_NETWORKS")
    assert not Settings.from_env().local_networks


def test_church_network_skips_sign_in(tmp_path, monkeypatch):
    from whoshere.config import Settings
    from whoshere.web import create_app
    for k, v in {"DATA_DIR": str(tmp_path), "ADMIN_PASSWORD": "admin", "GOOGLE_LOGIN": "true",
                 "GOOGLE_CLIENT_ID": "cid", "GOOGLE_CLIENT_SECRET": "s", "BOARD_URL": "",
                 "GOOGLE_LOGIN_ALLOWED": "@example.org", "LOCAL_NETWORKS": "192.168.4.0/23"}.items():
        monkeypatch.setenv(k, v)

    # A trusted proxy (127.0.0.1, uvicorn's default) passes on the visitor's address
    server, t, base = _serve_app(create_app(Settings.from_env(), start_poller=False))
    try:
        get = _browser(base)
        assert get("/")[0] == 303  # 127.0.0.1 itself isn't a church network
        on_campus = {"X-Forwarded-For": "192.168.5.10"}
        status, page = get("/", headers=on_campus)
        assert status == 200 and "Church network" in page
        assert get("/history", headers=on_campus)[0] == 200
        assert get("/api/status", headers=on_campus)[0] == 200
        assert get("/admin/people", headers=on_campus)[0] == 303  # admin still signs in
        assert get("/", headers={"X-Forwarded-For": "8.8.8.8"})[0] == 303
        assert get("/", headers={"X-Forwarded-For": "192.168.6.1"})[0] == 303
    finally:
        server.should_exit = True
        t.join(5)

    # A proxy that isn't trusted: its header is ignored, and its own address must not count either
    monkeypatch.setenv("LOCAL_NETWORKS", "127.0.0.0/8")
    server, t, base = _serve_app(create_app(Settings.from_env(), start_poller=False),
                                 forwarded_allow_ips="10.9.9.9")
    try:
        get = _browser(base)
        assert get("/")[0] == 200  # a direct visit from inside the network
        assert get("/", headers={"X-Forwarded-For": "8.8.8.8"})[0] == 303
        status, page = get("/login?next=/admin/access")
        status, page = get("/login?next=/admin/access", {"csrf": _csrf(page), "password": "admin"})
        status, page = get("/admin/access", headers={"X-Forwarded-For": "8.8.8.8"})
        assert status == 200 and "isn't in <code>FORWARDED_ALLOW_IPS</code>" in page
    finally:
        server.should_exit = True
        t.join(5)


def test_access_page_allows_outside_google_accounts(tmp_path, monkeypatch):
    import urllib.parse
    import jwt as pyjwt
    from whoshere import glogin
    from whoshere.backup import export_data, import_export
    from whoshere.config import Settings
    from whoshere.db import Database
    from whoshere.web import create_app

    for k, v in {"DATA_DIR": str(tmp_path), "ADMIN_PASSWORD": "admin", "GOOGLE_LOGIN": "true",
                 "GOOGLE_CLIENT_ID": "cid", "GOOGLE_CLIENT_SECRET": "s", "BOARD_URL": "",
                 "GOOGLE_LOGIN_ALLOWED": "@example.org"}.items():
        monkeypatch.setenv(k, v)
    claims = {}
    monkeypatch.setattr(glogin, "_post_token",
                        lambda s, code, uri: (200, {"id_token": pyjwt.encode(claims, "x" * 32, algorithm="HS256")}))
    settings = Settings.from_env()
    app = create_app(settings, start_poller=False)
    server, t, base = _serve_app(app)

    def sign_in(get, **c):
        status, google = get("/auth/google?next=/")
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(google).query)
        claims.clear()
        claims.update({"iss": "accounts.google.com", "aud": "cid", "exp": time.time() + 3600,
                       "nonce": q["nonce"][0], "email_verified": True, **c})
        return q, get(f"/auth/google/callback?state={q['state'][0]}&code=c")

    try:
        admin, guest = _browser(base), _browser(base)
        q, result = sign_in(guest, email="helper@gmail.com", name="Helper")
        assert q.get("hd") == ["example.org"] and result == (303, "/login?next=/")

        status, page = admin("/login?next=/admin/access")
        admin("/login?next=/admin/access", {"csrf": _csrf(page), "password": "admin"})
        status, page = admin("/admin/access")
        assert status == 200 and "Nobody added yet" in page
        csrf = _csrf(page)
        assert admin("/admin/access", {"csrf": csrf, "action": "add", "email": "not-an-email"})[0] == 303
        admin("/admin/access", {"csrf": csrf, "action": "add", "email": " Helper@Gmail.com ", "note": "Sound tech"})
        status, page = admin("/admin/access")
        assert "helper@gmail.com" in page and "Sound tech" in page and "not-an-email" not in page

        # Now the guest can sign in; Google's picker is no longer limited to the domain
        q, result = sign_in(guest, email="helper@gmail.com", name="Helper")
        assert "hd" not in q and result == (303, "/")
        assert guest("/")[0] == 200 and guest("/admin/people")[0] == 303

        # Made an admin: takes effect on the next page, no new sign-in
        admin("/admin/access", {"csrf": csrf, "action": "admin", "email": "helper@gmail.com"})
        assert guest("/admin/people")[0] == 200
        admin("/admin/access", {"csrf": csrf, "action": "admin", "email": "helper@gmail.com"})
        assert guest("/admin/people")[0] == 303 and guest("/")[0] == 200

        # Backups carry the list
        data = export_data(app.state.db)
        assert data["sign_in_allowed"] == [{"email": "helper@gmail.com", "note": "Sound tech", "admin": False}]
        other = Database(tmp_path / "other.db")
        assert import_export(other, data).sign_ins_added == 1

        # Removed: signed out on the next visit
        admin("/admin/access", {"csrf": csrf, "action": "remove", "email": "helper@gmail.com"})
        assert guest("/")[0] == 303
        assert guest("/")[0] == 303  # stays out
        assert admin("/admin/people")[0] == 200  # the password admin is unaffected
    finally:
        server.should_exit = True
        t.join(5)


def test_privacy_page_is_public(tmp_path, monkeypatch):
    """Google needs /privacy readable without signing in, even when GOOGLE_LOGIN is on."""
    import threading, urllib.request
    import uvicorn
    from whoshere.config import Settings
    from whoshere.web import create_app
    for k, v in {"DATA_DIR": str(tmp_path), "ADMIN_PASSWORD": "admin", "GOOGLE_LOGIN": "true",
                 "GOOGLE_CLIENT_ID": "cid", "GOOGLE_CLIENT_SECRET": "s", "GOOGLE_LOGIN_ALLOWED": "@example.org",
                 "HISTORY_DAYS": "90", "DEVICE_RETENTION_DAYS": "14", "GOOGLE_LOGIN_DAYS": "30",
                 "ORG_NAME": "Example Church", "PRIVACY_CONTACT": "privacy@example.org"}.items():
        monkeypatch.setenv(k, v)
    app = create_app(Settings.from_env(), start_poller=False)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)
    base = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    try:
        resp = urllib.request.urlopen(base + "/privacy")
        assert resp.geturl().endswith("/privacy")  # not sent to /login
        page = resp.read().decode()
        assert "<h1>Privacy policy</h1>" in page and "Example Church" in page
        assert "90 days" in page and "14 days" in page and "lasts 30 days" in page
        assert "mailto:privacy@example.org" in page and "Limited Use" in page
        assert "Google Chat" not in page  # Chat isn't set up here
        login = urllib.request.urlopen(base + "/login").read().decode()
        assert 'href="/privacy"' in login
        # the board itself still needs a sign-in
        assert urllib.request.urlopen(base + "/").geturl().split("?")[0].endswith("/login")
    finally:
        server.should_exit = True


# ---------------------------------------------------------------- settings changed in the browser

def _settings_env(monkeypatch, tmp_path, **extra):
    from whoshere.config import Settings
    for k, v in {"DATA_DIR": str(tmp_path), "ADMIN_PASSWORD": "admin", "BOARD_URL": "", "SITE_TITLE": "Env title",
                 "WIFI_NETWORKS": "Staff WiFi", "HISTORY_DAYS": "365", **extra}.items():
        monkeypatch.setenv(k, v)
    return Settings.from_env()


def _admin(base):
    call = _browser(base)
    csrf = _csrf(call("/login?admin=1")[1])
    call("/login?next=/", {"csrf": csrf, "password": "admin"})
    return call, csrf


def _section(call, csrf, section, **changes):
    """Post one section as a browser would: every field's current value, plus the changes."""
    import html, re
    from whoshere.appsettings import SECTION
    page = call("/admin/settings")[1]
    data = {"csrf": csrf, "section": section}
    for spec in SECTION[section].specs:
        if spec.kind == "switch":
            if re.search(rf'name="{spec.env}" value="true" checked', page):
                data[spec.env] = "true"
        elif spec.kind == "list":
            data[spec.env] = html.unescape(re.search(rf'name="{spec.env}"[^>]*>([^<]*)</textarea>', page).group(1))
        else:
            data[spec.env] = html.unescape(re.search(rf'name="{spec.env}" value="([^"]*)"', page).group(1))
    for k, v in changes.items():
        data.pop(k, None) if v is None else data.update({k: v})
    return call("/admin/settings", data)


def test_every_browser_setting_round_trips(monkeypatch, tmp_path):
    """The server's own values must pass the page's checks, or saving a section would fail untouched."""
    from whoshere.appsettings import SPEC
    s = _settings_env(monkeypatch, tmp_path, LOCAL_NETWORKS="192.168.92.0/22, 192.168.4.0/23",
                      GOOGLE_LOGIN_ALLOWED="@example.org, pat@gmail.com", DEPARTURE_GRACE_MINUTES="12")
    for spec in SPEC.values():
        value = getattr(s, spec.attr)
        assert spec.parse(spec.show(value)) == value, spec.env


def test_settings_validation():
    from whoshere.appsettings import SPEC, Invalid
    bad = {"LOCAL_NETWORKS": ["0.0.0.0/0", "::/0", "192.0.0.0/7", "66.0.0.0/8", "192.168.4.0/33", "church"],
           "GOOGLE_LOGIN_ALLOWED": ["example.org", "@", "a b@example.org", "@example"],
           "HISTORY_DAYS": ["0", "", "-5", "1.5", "99999"], "POLL_INTERVAL_SECONDS": ["1"],
           "CHAT_AVATAR_URL": ["http://example.org/a.png", "javascript:alert(1)"],
           "BOARD_URL": ["whoshere.example.org", "https://", "https://a:x"], "SITE_TITLE": ["  "],
           "PRIVACY_CONTACT": ["office"]}
    for env, texts in bad.items():
        for text in texts:
            with pytest.raises(Invalid):
                SPEC[env].parse(text)
    nets = SPEC["LOCAL_NETWORKS"].parse("192.168.4.9/23\n66.210.247.65, 10.0.0.0/8")
    assert SPEC["LOCAL_NETWORKS"].show(nets) == "192.168.4.0/23, 66.210.247.65/32, 10.0.0.0/8"


def test_settings_page_changes_apply_at_once_and_survive_restart(monkeypatch, tmp_path):
    from whoshere.web import create_app
    base_settings = _settings_env(monkeypatch, tmp_path)
    app = create_app(base_settings, start_poller=False)
    db, now = app.state.db, time.time()
    pid = add_person(db, "Alex Rivera", PHONE)
    db.run("INSERT INTO presence (person_id, state, since, last_seen, ssid) VALUES (?, 'here', ?, ?, 'Staff WiFi')",
           (pid, now, now))
    db.run("UPDATE poll_status SET last_attempt = ?, last_success = ?", (now, now))
    server, t, base = _serve_app(app)
    try:
        visitor = _browser(base)
        assert visitor("/admin/settings")[0] == 303
        call, csrf = _admin(base)
        assert 'href="/admin/settings"' in call("/")[1] and 'href="/admin/settings"' not in visitor("/")[1]

        # title, and hiding the Wi-Fi network everywhere
        assert '<span class="wifi">Staff WiFi</span>' in visitor("/")[1]
        assert _section(call, csrf, "board", SITE_TITLE="New <title>", SHOW_WIFI_NETWORK=None)[0] == 303
        page = visitor("/")[1]
        assert "New &lt;title&gt;" in page and "Env title" not in page and 'class="wifi"' not in page
        assert "Staff WiFi" not in visitor("/api/status")[1]
        assert visitor("/help/sheet/board")[0] == 200
        page = call("/admin/settings")[1]
        assert "Saved. It" in page and "Env title" in page  # the server's value is offered for Reset

        # a wrong csrf token changes nothing
        _section(call, "nope", "board", SITE_TITLE="Hacked")
        assert "Hacked" not in visitor("/")[1]

        # Add my phone, and the setup wording follows the networks
        assert "/register" not in visitor("/")[1]
        _section(call, csrf, "register", SELF_REGISTER="true", REGISTER_CODE="s3cret")
        assert "/register" in visitor("/")[1]
        _section(call, csrf, "wifi", WIFI_NETWORKS="Staff WiFi, Office WiFi")
        assert app.state.poller.settings.staff_wifi == "Staff WiFi or Office WiFi"
        assert app.state.poller.settings.is_watched_wifi("office wifi")

        # timing: the pair is checked together; the poller and chat read the new values
        status, page = _section(call, csrf, "timing", POLL_INTERVAL_SECONDS="120", STALE_AFTER_SECONDS="180")
        assert status == 422 and "Use at least 240 seconds" in page and 'value="120"' in page
        assert app.state.poller.settings.poll_interval == 60
        _section(call, csrf, "timing", POLL_INTERVAL_SECONDS="30", DEPARTURE_GRACE_MINUTES="5")
        assert app.state.poller.settings.poll_interval == 30
        assert app.state.chat.settings.departure_grace == 300

        # restart: still there. Reset: back to the environment
        again = create_app(base_settings, start_poller=False)
        assert again.state.poller.settings.title == "New <title>"
        call("/admin/settings", {"csrf": csrf, "reset": "SITE_TITLE"})
        assert "Env title" in visitor("/")[1]
        # typing the server's value back in is the same as Reset
        _section(call, csrf, "timing", POLL_INTERVAL_SECONDS="60")
        assert db.one("SELECT 1 FROM settings WHERE key = 'POLL_INTERVAL_SECONDS'") is None
    finally:
        server.should_exit = True
        t.join(5)


def test_shortening_history_asks_first(monkeypatch, tmp_path):
    from whoshere.web import create_app
    app = create_app(_settings_env(monkeypatch, tmp_path, HISTORY_DAYS="30"), start_poller=False)
    db, live = app.state.db, app.state.poller.settings
    pid = add_person(db, "Alex Rivera")
    for days_ago in (1, 50, 100):
        db.run("INSERT INTO events (person_id, kind, at) VALUES (?, 'arrive', ?)", (pid, time.time() - days_ago * 86400))
    server, t, base = _serve_app(app)
    try:
        call, csrf = _admin(base)
        assert _section(call, csrf, "history", HISTORY_DAYS="365")[0] == 303  # longer: no question
        assert live.history_days == 365
        status, page = _section(call, csrf, "history", HISTORY_DAYS="60", ORG_NAME="Example Church")
        assert status == 200 and "permanently deletes 1 older history entry" in page and live.history_days == 365
        _section(call, csrf, "history", HISTORY_DAYS="60", ORG_NAME="Example Church", confirm="1")
        assert live.history_days == 60 and live.org_name == "Example Church"
        # Reset can shorten it too
        status, page = call("/admin/settings", {"csrf": csrf, "reset": "HISTORY_DAYS"})
        assert status == 200 and "permanently deletes 2 older history entries" in page and live.history_days == 60
        call("/admin/settings", {"csrf": csrf, "reset": "HISTORY_DAYS", "confirm": "1"})
        assert live.history_days == 30
    finally:
        server.should_exit = True
        t.join(5)


def test_settings_need_the_admin_password_and_sign_in_rules_apply(monkeypatch, tmp_path):
    import json, urllib.parse
    import jwt as pyjwt
    from whoshere import glogin
    from whoshere.web import create_app
    env = _settings_env(monkeypatch, tmp_path, GOOGLE_LOGIN="true", GOOGLE_CLIENT_ID="cid",
                        GOOGLE_CLIENT_SECRET="s", GOOGLE_LOGIN_ALLOWED="@example.org", LOCAL_NETWORKS="")
    claims = {}
    monkeypatch.setattr(glogin, "_post_token",
                        lambda s, code, uri: (200, {"id_token": pyjwt.encode(claims, "x" * 32, algorithm="HS256")}))
    app = create_app(env, start_poller=False)
    live = app.state.poller.settings
    app.state.db.run("INSERT INTO login_allowed (email, admin, added_at) VALUES ('boss@gmail.com', 1, 0)")
    server, t, base = _serve_app(app)

    def google(email, hd=None):
        call = _browser(base)
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(call("/auth/google?next=/")[1]).query)
        claims.clear()
        claims.update({"iss": "accounts.google.com", "aud": "cid", "exp": time.time() + 3600, "nonce": q["nonce"][0],
                       "email_verified": True, "email": email, "hd": hd})
        call(f"/auth/google/callback?state={q['state'][0]}&code=c")
        return call

    try:
        # An admin by Google sign-in: other admin pages work, Settings doesn't, by any route
        boss = google("boss@gmail.com")
        status, page = boss("/admin/people")
        assert status == 200 and "/admin/settings" not in page
        csrf = _csrf(page)
        assert boss("/admin/settings")[0] == 403
        assert boss("/admin/settings", {"csrf": csrf, "section": "board", "SITE_TITLE": "Boss"})[0] == 403
        assert boss("/admin/settings", {"csrf": csrf, "reset": "SITE_TITLE"})[0] == 403
        export = json.dumps({"format": "whoshere-export", "format_version": 1, "people": [],
                             "settings": {"SITE_TITLE": "Boss", "LOCAL_NETWORKS": "127.0.0.0/8"}})
        boss("/admin/backup", {"csrf": csrf, "text": export, "mode": "replace", "confirm": "REPLACE"})
        assert "admin password can change settings" in boss("/admin/people")[1]
        assert live.title == "Env title" and not live.local_networks

        # ...until they enter the admin password
        boss("/login?next=/admin/settings", {"csrf": csrf, "password": "admin"})
        assert boss("/admin/settings")[0] == 200

        call, csrf = _admin(base)
        pat = google("pat@example.org", "example.org")
        assert pat("/")[0] == 200
        assert _section(call, csrf, "signin", GOOGLE_LOGIN_ALLOWED="")[0] == 422
        assert _section(call, csrf, "signin", LOCAL_NETWORKS="0.0.0.0/0")[0] == 422
        # taken off the list: out on the next visit
        _section(call, csrf, "signin", GOOGLE_LOGIN_ALLOWED="someone@example.org", GOOGLE_LOGIN_DAYS="90")
        assert pat("/")[0] == 303 and live.google_login_days == 90
        # church network
        assert _browser(base)("/")[0] == 303
        _section(call, csrf, "signin", LOCAL_NETWORKS="127.0.0.0/8")
        assert _browser(base)("/")[0] == 200
        assert _browser(base)("/admin/settings")[0] == 303
    finally:
        server.should_exit = True
        t.join(5)


def test_backup_carries_settings(monkeypatch, tmp_path):
    from whoshere.appsettings import LiveSettings
    from whoshere.backup import export_data, import_export
    env = _settings_env(monkeypatch, tmp_path)
    old = Database(tmp_path / "old.db")
    LiveSettings(env, old).save({"SITE_TITLE": "Moved", "REGISTER_CODE": "s3cret", "HISTORY_DAYS": "90"})
    data = export_data(old)
    assert data["settings"] == {"HISTORY_DAYS": "90", "SITE_TITLE": "Moved"}

    new = Database(tmp_path / "new.db")
    result = import_export(new, data, settings=env)
    live = LiveSettings(env, new)
    assert result.settings_set == 1 and live.title == "Moved"
    assert live.history_days == 365 and any("still kept for 365" in p for p in result.problems)

    # Adding keeps what's here; replacing takes the file's. Bad values are skipped, never stored
    live.save({"SITE_TITLE": "Mine", "ORG_NAME": "Mine too"})
    import_export(new, data, settings=env)
    live.reload()
    assert live.title == "Mine"
    data["settings"]["LOCAL_NETWORKS"] = "0.0.0.0/0"
    result = import_export(new, data, replace=True, settings=env)
    live.reload()
    assert live.title == "Moved" and live.org_name == env.org_name and not live.local_networks
    assert any("Church network subnets" in p for p in result.problems)

    # A damaged row is ignored rather than stopping the app
    new.run("INSERT OR REPLACE INTO settings VALUES ('POLL_INTERVAL_SECONDS', 'soon', 0)")
    assert LiveSettings(env, new).poll_interval == 60


def test_poller_picks_up_new_interval_without_waiting(mock, monkeypatch, tmp_path):
    import asyncio
    from whoshere.appsettings import LiveSettings
    from whoshere.poller import Poller
    url, _ = mock
    db = Database(tmp_path / "p.db")
    live = LiveSettings(_settings_env(monkeypatch, tmp_path, UNIFI_URL=url, UNIFI_API_KEY="bad",
                                      POLL_INTERVAL_SECONDS="600"), db)
    poller, polls = Poller(live, db), []
    monkeypatch.setattr(poller, "poll_once", lambda: polls.append(live.poll_interval))

    async def go():
        task = asyncio.create_task(poller.run())
        await asyncio.sleep(0.2)
        live.save({"POLL_INTERVAL_SECONDS": "30"})
        poller.settings_changed()
        await asyncio.sleep(0.2)
        task.cancel()
    asyncio.run(go())
    assert polls == [600, 30]


def test_board_today_layout(tmp_path, monkeypatch):
    """3.15 board: logo, count and badge, faces, today's timeline and the Not here list."""
    import threading, urllib.request
    import uvicorn
    from whoshere import presence
    from whoshere.config import Settings
    from whoshere.web import create_app, initials
    for k, v in {"DATA_DIR": str(tmp_path), "UNIFI_URL": "http://127.0.0.1:9", "UNIFI_API_KEY": "k"}.items():
        monkeypatch.setenv(k, v)
    settings = Settings.from_env()
    app = create_app(settings, start_poller=False)
    db = app.state.db
    now = time.time()
    db.run("INSERT INTO locations (mac, name) VALUES (?, ?)", (AP2, "Bullpen"))
    dana = add_person(db, "Dana Whitfield", PHONE)
    ruth = add_person(db, "Ruth Sandoval", "28:de:cf:88:f7:a2")
    tom = add_person(db, "Tom Reyes", "f4:0f:24:11:22:33")
    db.run("INSERT INTO presence (person_id, state, since, last_seen, uplink) VALUES (?, 'here', ?, ?, ?)",
           (dana, now - 60, now, AP2))
    db.run("INSERT INTO presence (person_id, state, since, last_seen, uplink, missing_since) "
           "VALUES (?, 'here', ?, ?, ?, ?)", (ruth, now - 120, now - 240, AP2, now - 240))
    db.run("INSERT INTO presence (person_id, state, since, last_seen) VALUES (?, 'away', ?, ?)",
           (tom, now - 3 * 86400, now - 3 * 86400))
    db.run("INSERT INTO events (person_id, kind, at, uplink) VALUES (?, 'arrive', ?, ?)", (dana, now - 60, AP2))
    db.run("INSERT INTO events (person_id, kind, at, uplink) VALUES (?, 'depart', ?, ?)", (tom, now - 3 * 86400, AP2))
    if db.one("SELECT 1 FROM poll_status WHERE id = 1"):
        db.run("UPDATE poll_status SET last_success = ?, last_attempt = ? WHERE id = 1", (now, now))
    else:
        db.run("INSERT INTO poll_status (id, last_success, last_attempt) VALUES (1, ?, ?)", (now, now))

    today = presence.today_events(db, settings.timezone, now=now)
    assert [(e["name"], e["kind"], e["location"]) for e in today] == [("Dana Whitfield", "arrive", "Bullpen")]
    assert initials("Dana Whitfield") == "DW" and initials("Casey <Morgan>") == "CM" and initials("") == "?"

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)
    base = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    get = lambda p: urllib.request.urlopen(base + p).read().decode()
    try:
        board = get("/")
        assert 'src="/static/ironwood-logo-white.png' in board
        assert '<div class="hero-count">2</div>' in board and "people on campus" in board
        assert "Not clear to arm" in board and "1 is probably leaving" in board
        assert '<span class="av" aria-hidden="true">DW</span>' in board
        assert 'class="face leaving"' in board and "Here? 4 min ago" in board
        assert "Arrived, Bullpen" in board and "Left from" not in board  # Tom left days ago
        assert "Not here" in board and "Tom Reyes" in board
        assert 'href="/history?days=1"' in board
        assert urllib.request.urlopen(base + "/static/ironwood-logo-white.png").status == 200
    finally:
        server.should_exit = True
