"""Deterministic 1 s fast loop + durable mission state machines (state persisted in SQLite `missions`).

States advance ONLY on ledger evidence (action_receipt / flight_playback rows written by the ingestor).
Every action goes through the Gate with a deterministic idempotency key {prefix}:{mission}:{step}:t{tick}.

  python -m groundseg.missions first_orbit --program flight_sw/ascent_v1.py --az 87.5 --dest leo_equatorial
"""
from __future__ import annotations

import argparse
import json
import logging
import time
from pathlib import Path

from . import store
from .client import SpaceRaceClient
from .config import settings
from .gate import Gate, world_from_whoami

log = logging.getLogger("missions")

FIRST_ORBIT_STEPS = ["PLANNED", "FUEL_BOUGHT", "FUELED", "PROGRAM_UPLOADED", "PROGRAM_BOUND", "AWAITING_WEATHER",
                     "LAUNCHED", "IN_ORBIT"]


class Mission:
    def __init__(self, conn, mission_id: str, kind: str, spec: dict):
        self.conn, self.id, self.kind = conn, mission_id, kind
        row = conn.execute("SELECT state, spec_json FROM missions WHERE mission_id=?", (mission_id,)).fetchone()
        if row:
            self.state, self.spec = row[0], json.loads(row[1])
        else:
            self.state, self.spec = "PLANNED", spec
            conn.execute("INSERT INTO missions (mission_id, kind, state, spec_json) VALUES (?,?,?,?)",
                         (mission_id, kind, self.state, json.dumps(spec)))

    def transition(self, to: str, evidence: dict, tick: int) -> None:
        log.info("mission %s: %s -> %s (%s)", self.id, self.state, to, evidence)
        self.conn.execute("INSERT INTO mission_transitions (mission_id, from_state, to_state, evidence_json, tick) VALUES (?,?,?,?,?)",
                          (self.id, self.state, to, json.dumps(evidence), tick))
        self.conn.execute("UPDATE missions SET state=?, spec_json=?, updated_tick=?, updated_at=CURRENT_TIMESTAMP WHERE mission_id=?",
                          (to, json.dumps(self.spec), tick, self.id))
        self.state = to

    def save(self) -> None:
        self.conn.execute("UPDATE missions SET spec_json=? WHERE mission_id=?", (json.dumps(self.spec), self.id))


def latest_tick(conn) -> int:
    r = conn.execute("SELECT MAX(tick) FROM stream_packets").fetchone()
    return int(r[0] or 0)


def receipts_after(conn, tick: int) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT tick, ok, summary, created_id FROM receipts WHERE tick >= ? ORDER BY seq", (tick,))]


def weather_now(conn) -> dict:
    r = conn.execute("SELECT weather_json FROM telemetry_ticks ORDER BY tick DESC LIMIT 1").fetchone()
    return json.loads(r[0]) if r and r[0] else {}


def step_first_orbit(m: Mission, gate: Gate, client: SpaceRaceClient) -> None:
    """One fast-loop evaluation. Idempotent: safe to call every second."""
    conn, s, tick = m.conn, m.spec, latest_tick(m.conn)
    asm = s["assembly_id"]

    def send(step: str, actions: list[dict], cost: float = 0.0) -> dict | None:
        key_tick = s.setdefault("sent_ticks", {}).setdefault(step, tick)
        m.save()
        prop = {"proposal_id": f"{m.id}-{step}", "agent": "playbook:first_orbit", "mission_id": m.id, "step": step,
                "target_tick": key_tick, "actions": actions, "cost_estimate_usd": cost}
        gate.world = world_from_whoami(client.whoami(), conn)
        res = gate.submit(prop, approved_by_human=s.get("human_approved", False))
        log.info("gate %s -> %s %s", step, res["status"], res["verdict"]["reasons"])
        return res

    def confirmed(step: str, needle: str) -> bool | None:
        t0 = s.get("sent_ticks", {}).get(step)
        if t0 is None:
            return None
        for r in receipts_after(conn, t0):
            if needle.lower() in (r["summary"] or "").lower() or needle == "*":
                return bool(r["ok"])
        return None

    if m.state == "PLANNED":
        res = send("buy_fuel", [
            {"kind": "spot_trade", "node_id": "earth", "commodity": "lox", "delta_tonnes": 415.0},
            {"kind": "spot_trade", "node_id": "earth", "commodity": "lch4", "delta_tonnes": 91.0},
            {"kind": "spot_trade", "node_id": "earth", "commodity": "lh2", "delta_tonnes": 16.0}], cost=150_000)
        if res and res["status"] in ("queued", "deduped"):
            m.transition("FUEL_BOUGHT", {"intent": res["verdict"]["idempotency_key"]}, tick)
    elif m.state == "FUEL_BOUGHT":
        ok = confirmed("buy_fuel", "*")
        if ok:
            res = send("refuel", [{"kind": "refuel_assembly", "assembly_id": asm, "lox_tonnes": 414.1,
                                   "lch4_tonnes": 90.2, "lh2_tonnes": 15.8}])
            if res and res["status"] in ("queued", "deduped"):
                m.transition("FUELED", {}, tick)
        elif ok is False:
            m.transition("HOLD", {"why": "fuel purchase receipt not ok"}, tick)
    elif m.state == "FUELED":
        if confirmed("refuel", "*"):
            src = Path(s["program_path"]).read_text()
            res = send("upload", [{"kind": "upload_flight_software", "name": s["program_name"], "phase": "ascent", "source": src}])
            if res and res["status"] in ("queued", "deduped"):
                m.transition("PROGRAM_UPLOADED", {}, tick)
    elif m.state == "PROGRAM_UPLOADED":
        if confirmed("upload", "*"):
            res = send("bind", [{"kind": "bind_flight_software", "assembly_id": asm, "phase": "ascent",
                                 "program_id": s["program_name"]}])
            if res and res["status"] in ("queued", "deduped"):
                m.transition("PROGRAM_BOUND", {}, tick)
    elif m.state == "PROGRAM_BOUND":
        if confirmed("bind", "*"):
            m.transition("AWAITING_WEATHER", {}, tick)
    elif m.state == "AWAITING_WEATHER":
        wx = weather_now(conn)
        if wx.get("clearance") == "clear":
            launch = {"kind": "launch_transit", "assembly_id": asm, "destination_node": s["destination"],
                      "launch_azimuth_deg": s["azimuth_deg"]}
            if s.get("kits"):
                launch["kits"] = s["kits"]
            res = send(f"launch{s.get('attempt', 1)}", [launch])
            if res and res["status"] in ("queued", "deduped"):
                s["launch_tick"] = tick
                m.transition("LAUNCHED", {"weather": wx}, tick)
    elif m.state == "LAUNCHED":
        r = conn.execute("SELECT flight_id, outcome, diagnostic FROM flight_logs WHERE assembly_id=? AND tick>=? "
                         "AND phase='ascent' ORDER BY tick DESC LIMIT 1", (asm, s.get("launch_tick", 0))).fetchone()
        if r:
            if r["outcome"] in ("success", "orbit_achieved"):
                m.transition("IN_ORBIT", {"flight": r["flight_id"], "diag": r["diagnostic"]}, tick)
            else:
                m.transition("FAILED", {"flight": r["flight_id"], "outcome": r["outcome"], "diag": r["diagnostic"]}, tick)
        else:
            lr = confirmed(f"launch{s.get('attempt', 1)}", "*")
            if lr is False:   # scrub/hold/rejection -> back to weather wait with a new attempt key
                s["attempt"] = s.get("attempt", 1) + 1
                m.transition("AWAITING_WEATHER", {"why": "launch receipt not ok"}, tick)


def run(args) -> None:
    cfg = settings(); cfg.require_token()
    conn = store.connect(cfg.db_path)
    client = SpaceRaceClient(cfg, source="daemon")
    gate = Gate(conn, client, cfg)
    spec = {"assembly_id": args.assembly, "program_path": args.program, "program_name": Path(args.program).stem,
            "destination": args.dest, "azimuth_deg": args.az, "human_approved": args.human_approved,
            "kits": args.kits or []}
    m = Mission(conn, args.mission_id, "first_orbit", spec)
    log.info("gate_mode=%s mission=%s state=%s", cfg.gate_mode, m.id, m.state)
    while m.state not in ("IN_ORBIT", "FAILED", "HOLD"):
        try:
            step_first_orbit(m, gate, client)
        except Exception as exc:  # noqa: BLE001
            log.warning("fast loop error: %s", exc)
        time.sleep(1.0)
    log.info("mission %s finished in %s", m.id, m.state)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    fo = sub.add_parser("first_orbit")
    fo.add_argument("--mission-id", default="msn-first-orbit")
    fo.add_argument("--assembly", default="asm_starter_lifter_1")
    fo.add_argument("--program", default="flight_sw/ascent_v1.py")
    fo.add_argument("--dest", default="leo_equatorial")
    fo.add_argument("--az", type=float, default=87.5)
    fo.add_argument("--kits", nargs="*")
    fo.add_argument("--human-approved", action="store_true", help="human go for launch (required by safety gate)")
    run(ap.parse_args())


if __name__ == "__main__":
    main()
