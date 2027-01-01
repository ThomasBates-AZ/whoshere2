"""Turns UniFi snapshots into who's here, arrivals and departures.

Rules:
* Someone is HERE as soon as any of their devices is connected.
* They only LEAVE after none of their devices has been seen for the grace period
  (DEPARTURE_GRACE_MINUTES). Phones drop Wi-Fi when they sleep, and roam between
  access points; without a grace period the history fills with fake comings and goings.
  The departure is recorded at the time they were last seen, not when the grace ran out.
* The grace period only counts time we were actually watching: if UniFi was
  unreachable for an hour, nobody is marked as gone just because of the outage.
* While someone is in their grace period they still count as here for "All Clear".
"""
from __future__ import annotations

import time

from .db import Database
from .unifi import ClientInfo, Snapshot


def apply_snapshot(db: Database, snap: Snapshot, grace: int, now: float | None = None) -> None:
    now = snap.taken_at if now is None else now
    with db.connect() as conn:
        for d in snap.devices:
            conn.execute(
                """INSERT INTO locations (mac, name, kind, last_seen) VALUES (?, ?, ?, ?)
                   ON CONFLICT(mac) DO UPDATE SET name = excluded.name, kind = excluded.kind,
                                                  last_seen = excluded.last_seen""",
                (d.mac, d.name, d.kind, now))

        conn.execute("UPDATE devices SET connected = 0 WHERE connected = 1")
        connected: dict[str, ClientInfo] = {}
        for c in snap.clients:
            connected[c.mac] = c
            conn.execute(
                """INSERT INTO devices (mac, client_name, first_seen, last_seen, last_uplink, connected, last_ssid)
                   VALUES (?, ?, ?, ?, ?, 1, NULLIF(?, ''))
                   ON CONFLICT(mac) DO UPDATE SET
                       client_name = COALESCE(NULLIF(excluded.client_name, ''), devices.client_name),
                       last_seen = excluded.last_seen,
                       last_uplink = COALESCE(excluded.last_uplink, devices.last_uplink),
                       connected = 1,
                       last_ssid = CASE WHEN ? THEN NULLIF(?, '') ELSE devices.last_ssid END""",
                # Wired clients clear the network name; if UniFi didn't give names this poll, keep the last one.
                (c.mac, c.name, now, now, c.uplink_mac, c.ssid or "",
                 1 if (c.wired or snap.ssid_ok) else 0, c.ssid or ""))

        people = conn.execute("SELECT id FROM people WHERE active = 1").fetchall()
        for (person_id,) in people:
            devices = conn.execute(
                "SELECT mac, last_seen FROM devices WHERE person_id = ?", (person_id,)).fetchall()
            if not devices:
                continue
            online = [connected[d["mac"]] for d in devices if d["mac"] in connected]
            pres = conn.execute("SELECT * FROM presence WHERE person_id = ?", (person_id,)).fetchone()

            if online:
                # Prefer a wireless device for location: a phone moves with the person, a desk PC doesn't.
                best = sorted(online, key=lambda c: (c.wired, c.uplink_mac is None))[0]
                if pres is None:
                    # First time we've looked at this person; we don't know when they arrived.
                    conn.execute(
                        "INSERT INTO presence (person_id, state, since, last_seen, uplink, ssid) "
                        "VALUES (?, 'here', NULL, ?, ?, ?)", (person_id, now, best.uplink_mac, best.ssid))
                elif pres["state"] == "away":
                    conn.execute(
                        "UPDATE presence SET state = 'here', since = ?, last_seen = ?, uplink = ?, ssid = ?, "
                        "missing_since = NULL WHERE person_id = ?",
                        (now, now, best.uplink_mac, best.ssid, person_id))
                    conn.execute(
                        "INSERT INTO events (person_id, kind, at, uplink, device_mac, ssid) "
                        "VALUES (?, 'arrive', ?, ?, ?, ?)", (person_id, now, best.uplink_mac, best.mac, best.ssid))
                else:
                    conn.execute(
                        "UPDATE presence SET last_seen = ?, uplink = ?, ssid = ?, missing_since = NULL "
                        "WHERE person_id = ?", (now, best.uplink_mac, best.ssid, person_id))
                continue

            last_seen = max((d["last_seen"] for d in devices if d["last_seen"]), default=None)
            if pres is None:
                conn.execute(
                    "INSERT INTO presence (person_id, state, since, last_seen) VALUES (?, 'away', ?, ?)",
                    (person_id, last_seen, last_seen))
            elif pres["state"] == "here":
                missing_since = pres["missing_since"] or now
                if now - missing_since >= grace:
                    left_at = pres["last_seen"] or missing_since
                    conn.execute(
                        "UPDATE presence SET state = 'away', since = ?, missing_since = NULL "
                        "WHERE person_id = ?", (left_at, person_id))
                    conn.execute(
                        "INSERT INTO events (person_id, kind, at, uplink, ssid) VALUES (?, 'depart', ?, ?, ?)",
                        (person_id, left_at, pres["uplink"], pres["ssid"]))
                elif pres["missing_since"] is None:
                    conn.execute("UPDATE presence SET missing_since = ? WHERE person_id = ?",
                                 (now, person_id))

        conn.execute(
            "UPDATE poll_status SET last_attempt = ?, last_success = ?, last_error = NULL, "
            "client_count = ? WHERE id = 1", (now, now, len(snap.clients)))


def record_failure(db: Database, error: str, now: float | None = None) -> None:
    db.run("UPDATE poll_status SET last_attempt = ?, last_error = ? WHERE id = 1",
           (now or time.time(), error))


def prune(db: Database, history_days: int, device_retention_days: int, now: float | None = None) -> None:
    now = now or time.time()
    with db.connect() as conn:
        conn.execute("DELETE FROM events WHERE at < ?", (now - history_days * 86400,))
        conn.execute("DELETE FROM devices WHERE person_id IS NULL AND connected = 0 AND last_seen < ?",
                     (now - device_retention_days * 86400,))


def location_names(db: Database) -> dict[str, str]:
    return {r["mac"]: (r["alias"] or r["name"] or r["mac"])
            for r in db.all("SELECT mac, name, alias FROM locations")}


def teams(db: Database) -> list:
    return db.all("SELECT id, name FROM teams ORDER BY name COLLATE NOCASE")


def team_ids_by_person(db: Database) -> dict[int, list[int]]:
    out: dict[int, list[int]] = {}
    for r in db.all("SELECT person_id, team_id FROM person_teams"):
        out.setdefault(r["person_id"], []).append(r["team_id"])
    return out


def set_person_teams(conn, person_id: int, team_ids) -> None:
    """Replace a person's teams. Unknown team ids are ignored. Takes an open connection."""
    conn.execute("DELETE FROM person_teams WHERE person_id = ?", (person_id,))
    for tid in {int(t) for t in team_ids}:
        conn.execute("INSERT OR IGNORE INTO person_teams (person_id, team_id) "
                     "SELECT ?, id FROM teams WHERE id = ?", (person_id, tid))


def today_events(db: Database, tz, team: int | None = None, limit: int = 8, now: float | None = None) -> list:
    """Today's arrivals and departures (local time), newest first, for the board's timeline."""
    from datetime import datetime
    now = now or time.time()
    midnight = datetime.fromtimestamp(now, tz).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    sql = ("SELECT e.person_id, e.kind, e.at, e.uplink, p.name FROM events e JOIN people p ON p.id = e.person_id "
           "WHERE p.active = 1 AND e.at >= ?")
    params: list = [midnight]
    if team is not None:
        sql += " AND e.person_id IN (SELECT person_id FROM person_teams WHERE team_id = ?)"
        params.append(team)
    sql += " ORDER BY e.at DESC LIMIT ?"
    params.append(limit)
    names = location_names(db)
    return [{**dict(e), "location": names.get(e["uplink"]) if e["uplink"] else None}
            for e in db.all(sql, tuple(params))]


def board(db: Database, stale_after: int, now: float | None = None, team: int | None = None) -> dict:
    """Everything the board (and /api/status) shows.

    The verdict ("All clear") always covers the whole campus. With a team, "people", "here"
    and "untracked" are narrowed to that team's members; "team" describes it, and "teams"
    lists every team with how many of its members are here.
    """
    now = now or time.time()
    status = db.one("SELECT * FROM poll_status WHERE id = 1")
    names = location_names(db)

    rows = db.all(
        """SELECT p.id, p.name, pr.state, pr.since, pr.last_seen, pr.uplink, pr.missing_since, pr.ssid,
                  (SELECT COUNT(*) FROM devices d WHERE d.person_id = p.id) AS device_count
           FROM people p LEFT JOIN presence pr ON pr.person_id = p.id
           WHERE p.active = 1""")

    memberships = team_ids_by_person(db)
    people = []
    for r in rows:
        if r["device_count"] == 0:
            state = "untracked"
        elif r["state"] is None:
            state = "unknown"
        else:
            state = r["state"]
        people.append({
            "id": r["id"],
            "name": r["name"],
            "state": state,
            "location": names.get(r["uplink"], "Unknown location") if state == "here" and r["uplink"] else None,
            "since": r["since"],
            "last_seen": r["last_seen"],
            "leaving": state == "here" and r["missing_since"] is not None,
            "wifi": r["ssid"] if state == "here" else None,
            "team_ids": memberships.get(r["id"], []),
        })
    order = {"here": 0, "unknown": 1, "away": 2, "untracked": 3}
    people.sort(key=lambda p: (order[p["state"]], p["name"].lower()))

    last_success = status["last_success"] if status else None
    fresh = bool(last_success) and now - last_success <= stale_after
    here = [p for p in people if p["state"] in ("here", "unknown")]
    if not fresh:
        verdict = "stale"
    elif here:
        verdict = "occupied"
    else:
        verdict = "clear"

    team_list = []
    for t in teams(db):
        members = [p for p in people if t["id"] in p["team_ids"]]
        team_list.append({"id": t["id"], "name": t["name"], "total": len(members),
                          "here": sum(1 for p in members if p["state"] in ("here", "unknown"))})
    names_by_id = {t["id"]: t["name"] for t in team_list}
    for p in people:
        p["teams"] = sorted((names_by_id[i] for i in p["team_ids"] if i in names_by_id), key=str.lower)
    selected = next((t for t in team_list if t["id"] == team), None) if team is not None else None
    shown = [p for p in people if selected["id"] in p["team_ids"]] if selected else people

    return {
        "verdict": verdict,
        "here_all": here,  # whole campus, for the banner
        "everyone_total": len(people),
        "here": [p for p in here if p in shown],
        "people": shown,
        "untracked": [p for p in shown if p["state"] == "untracked"],
        "teams": team_list,
        "team": selected,
        "last_success": last_success,
        "last_attempt": status["last_attempt"] if status else None,
        "last_error": status["last_error"] if status else None,
        "generated_at": now,
    }
