"""Deterministic fast-loop control daemon (hybrid-swarm cookbook, SKILL.md).

Every `tick_period_s` (1 s) the daemon reads the ingestor's SQLite store
(never the server) and, once per new sim tick, asks each registered
mission plugin for Intents. Each Intent is one POST /v1/company/actions
batch whose idempotency_key is derived deterministically from
(mission_id, step_name, target_tick), so a crash/retry/restart can never
double-launch or double-buy. HTTP 200 only means "queued": the dispatch is
confirmed (or failed) when a matching action_receipt packet lands in the DB.

Plugin hook:

    class MyMission:
        mission_id = "lunar-ice-1"
        def step(self, ctx):            # ctx: MissionContext
            if ...:
                yield Intent(self.mission_id, "refuel", ctx.tick + 1,
                             [{"kind": "refuel_assembly", ...}])

    Daemon(config, store, api, missions=[MyMission()]).run()

CLI (repo root):  python3 -m ground_segment.daemon [--dry-run] [--example]
"""
import argparse
import dataclasses
import hashlib
import json
import logging
import re
import sys
import time

from .config import Config
from .http_api import ApiError, PreflightError, SpaceRaceAPI, find_spaceport
from .store import Store

log = logging.getLogger("ground_segment.daemon")

ACTIVE = ("queued", "confirmed")
_KEY_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def idempotency_key(mission_id, step_name, target_tick, max_len=64):
    """Deterministic idempotency_key from (mission_id, step_name,
    target_tick) (hybrid-swarm cookbook). Readable when short; long keys
    keep a readable prefix plus a sha256 suffix so they stay unique."""
    raw = "%s.%s.t%d" % (mission_id, step_name, int(target_tick))
    key = _KEY_SAFE.sub("-", raw)
    if len(key) > max_len or key != raw:
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
        key = key[:max(1, max_len - 17)] + "-" + digest
    return key


@dataclasses.dataclass
class Intent:
    mission_id: str
    step_name: str
    target_tick: int
    actions: list
    # optional fn(receipt_data: dict) -> bool to recognise this intent's
    # action_receipt; default: see default_receipt_match()
    receipt_match: object = None

    def launches(self):
        return sum(1 for a in self.actions if a.get("kind") == "launch_transit")


def default_receipt_match(dispatch, receipt):
    """ASSUMED correlation (the ICD's action_receipt has no idempotency_key
    or action index): exact key match if the server ever includes
    idempotency_key; otherwise any *_id / *_node / spaceport value of the
    dispatched actions appearing in the receipt summary or created_id."""
    key = receipt.get("idempotency_key")
    if key is not None:
        return key == dispatch["idempotency_key"]
    actions = json.loads(dispatch["actions_json"])
    text = "%s %s" % (receipt.get("summary") or "",
                      receipt.get("created_id") or "")
    for a in actions:
        for k, v in a.items():
            if isinstance(v, str) and v and (k.endswith("_id") or
                                             k.endswith("_node") or
                                             k.endswith("spaceport")):
                if v in text:
                    return True
    return False


@dataclasses.dataclass
class MissionContext:
    tick: int
    epoch: int
    telemetry: dict
    catalog: dict
    store: Store
    config: Config

    def assembly(self, assembly_id):
        for a in (self.telemetry or {}).get("assemblies") or []:
            if assembly_id in (a.get("assembly_id"), a.get("label")):
                return a
        return None

    def step_active(self, mission_id, step_name):
        """True while a dispatch for this step is in flight (planned, being
        retried, queued) or confirmed ok. False after a failed receipt,
        local/4xx rejection, exhausted retries or receipt timeout, so the
        mission may re-plan (with a new target_tick -> new key)."""
        rows = self.store.conn.execute(
            "SELECT status, receipt_ok FROM action_dispatches WHERE "
            "mission_id = ? AND step_name = ?", (mission_id, step_name))
        for status, ok in rows:
            if status in ("planned", "error", "queued") or \
                    (status == "confirmed" and ok):
                return True
        return False


class Daemon:
    def __init__(self, config=None, store=None, api=None, missions=(),
                 catalog=None, dry_run=False, clock=None, sleep=None,
                 receipt_timeout_ticks=16):
        self.config = config or Config.from_env(source="daemon")
        self.store = store or Store(self.config.db_path)
        self.api = api or SpaceRaceAPI(self.config)
        self.missions = list(missions)
        self.catalog = catalog
        self.dry_run = dry_run
        self.clock = clock or time.monotonic
        self.sleep = sleep or time.sleep
        self.receipt_timeout_ticks = receipt_timeout_ticks
        self.last_tick = None
        self.matchers = {}            # idempotency_key -> fn
        self.stop_requested = False

    # ------------------------------------------------------------ loop
    def tick_once(self):
        """One control-loop pass. Returns the list of dispatched keys."""
        epoch, _ = self.store.cursor()
        if epoch is None:
            return []
        tick = self.store.latest_tick(epoch)
        if tick is None:
            return []
        sent = []
        if not self.dry_run:
            sent.extend(self.retry_unsent(tick))
        if tick != self.last_tick:
            self.last_tick = tick
            if self.catalog is None:
                self.catalog = self.api.catalog(offline=True)
            ctx = MissionContext(tick, epoch, self.store.latest_telemetry(epoch),
                                 self.catalog, self.store, self.config)
            launches = 0
            for m in self.missions:
                try:
                    intents = list(m.step(ctx) or [])
                except Exception:          # one bad plugin must not stop us
                    log.exception("mission %s step failed",
                                  getattr(m, "mission_id", m))
                    continue
                for it in intents:
                    if launches + it.launches() > \
                            self.config.max_launch_transit_per_tick:
                        log.warning("launch cap reached; deferring %s/%s",
                                    it.mission_id, it.step_name)
                        continue
                    key = self.dispatch(it, tick)
                    if key:
                        launches += it.launches()
                        sent.append(key)
        self.confirm_receipts(epoch, tick)
        return sent

    def dispatch(self, intent, tick):
        key = idempotency_key(intent.mission_id, intent.step_name,
                              intent.target_tick,
                              self.config.idempotency_key_max_len)
        if intent.receipt_match is not None:
            self.matchers[key] = intent.receipt_match
        prev = self.store.get_dispatch(key)
        if prev is not None and prev["status"] != "dry_run" and \
                not self.dry_run:
            return None          # already known: retry_unsent() owns it
        self.store.upsert_dispatch(
            key, mission_id=intent.mission_id, step_name=intent.step_name,
            target_tick=int(intent.target_tick),
            actions_json=json.dumps(intent.actions, sort_keys=True),
            status="dry_run" if self.dry_run else "planned",
            dispatch_tick=tick, attempts=0)
        if self.dry_run:
            log.info("[dry-run] %s %s", key, intent.actions)
            return key
        return self._post(key, intent.actions, 0)

    def retry_unsent(self, tick, max_attempts=3):
        """Re-POST planned/error dispatches with their SAME key (safe: the
        server deduplicates by idempotency_key)."""
        out = []
        rows = self.store.conn.execute(
            "SELECT idempotency_key, actions_json, attempts FROM "
            "action_dispatches WHERE status IN ('planned', 'error') AND "
            "dispatch_tick < ? ORDER BY dispatch_tick, idempotency_key",
            (tick,)).fetchall()
        for key, actions_json, attempts in rows:
            if attempts >= max_attempts:
                self.store.upsert_dispatch(key, status="failed")
                continue
            if self._post(key, json.loads(actions_json), attempts):
                out.append(key)
        return out

    def _post(self, key, actions, attempts):
        try:
            resp = self.api.post_actions(actions, key)
        except PreflightError as exc:
            self.store.upsert_dispatch(key, status="rejected",
                                       response_json=json.dumps(str(exc)))
            log.error("intent %s rejected locally: %s", key, exc)
            return None
        except ApiError as exc:
            # 4xx (bad payload) is terminal; 5xx/429 after retries -> retry
            # next tick with the SAME key (safe: server dedups)
            terminal = 400 <= exc.status < 500 and exc.status != 429
            self.store.upsert_dispatch(
                key, status="rejected" if terminal else "error",
                http_status=exc.status, attempts=attempts + 1,
                response_json=json.dumps(exc.body, sort_keys=True))
            log.error("POST actions %s failed: %s", key, exc)
            return None
        except OSError as exc:
            self.store.upsert_dispatch(key, status="error",
                                       attempts=attempts + 1,
                                       response_json=json.dumps(str(exc)))
            log.error("POST actions %s transport error: %s", key, exc)
            return None
        self.store.upsert_dispatch(
            key, status="queued", http_status=200, attempts=attempts + 1,
            response_json=json.dumps(resp, sort_keys=True))
        log.info("queued %s (queued=%s deduplicated=%s)", key,
                 (resp or {}).get("queued"), (resp or {}).get("deduplicated"))
        return key

    def confirm_receipts(self, epoch, tick):
        for d in self.store.pending_dispatches():
            match = self.matchers.get(d["idempotency_key"],
                                      None)
            for seq, rtick, data in self.store.unclaimed_receipts(
                    epoch, d["dispatch_tick"] or 0):
                ok = (match(data) if match is not None
                      else default_receipt_match(d, data))
                if ok:
                    self.store.upsert_dispatch(
                        d["idempotency_key"], status="confirmed",
                        receipt_epoch=epoch, receipt_seq=seq,
                        receipt_ok=1 if data.get("ok") else 0,
                        receipt_summary=data.get("summary"))
                    log.info("receipt for %s: ok=%s %s", d["idempotency_key"],
                             data.get("ok"), data.get("summary"))
                    break
            else:
                if d["dispatch_tick"] is not None and \
                        tick - d["dispatch_tick"] > self.receipt_timeout_ticks:
                    self.store.upsert_dispatch(d["idempotency_key"],
                                               status="unconfirmed")
                    log.warning("no receipt for %s within %d ticks",
                                d["idempotency_key"],
                                self.receipt_timeout_ticks)

    def run(self, max_iterations=None):
        """Fixed-cadence loop (deadline-based, no drift)."""
        period = self.config.tick_period_s
        nxt = self.clock()
        i = 0
        while not self.stop_requested:
            if max_iterations is not None and i >= max_iterations:
                break
            i += 1
            try:
                self.tick_once()
            except Exception:
                log.exception("daemon iteration failed")
            nxt += period
            now = self.clock()
            if nxt < now - period:      # fell behind: resync, don't burst
                nxt = now
            self.sleep(max(0.0, nxt - now))


# ===================================================== example mission

def _node(catalog, node_id):
    for n in (catalog or {}).get("nodes") or []:
        if node_id in (n.get("id"), n.get("node_id")):
            return n
    return None


def plan_ascent_azimuth(catalog, spaceport_id, dest_node_id=None,
                        inc_deg=None, alt_km=None):
    """launch_azimuth_deg for an Earth ascent via astrokit.corridor_azimuth,
    using the spaceport's lat and [min, max] corridor from the catalog and
    (by default) the destination node's inclination / altitude."""
    import astrokit as ak
    sp = find_spaceport(catalog, spaceport_id)
    if sp is None:
        raise ValueError("spaceport %r not in catalog" % spaceport_id)
    if dest_node_id is not None and (inc_deg is None or alt_km is None):
        el = (_node(catalog, dest_node_id) or {}).get("orbital_elements") or {}
        if inc_deg is None and el.get("inclination_deg") is not None:
            inc_deg = el["inclination_deg"]
        if alt_km is None and el.get("semi_major_axis_km") is not None:
            alt_km = el["semi_major_axis_km"] - ak.R_EARTH
    if inc_deg is None:
        raise ValueError("no target inclination for %r" % dest_node_id)
    res = ak.corridor_azimuth(sp["lat_deg"], sp["min_azimuth_deg"],
                              sp["max_azimuth_deg"], inc_deg,
                              alt_km=alt_km if alt_km is not None else 400.0)
    res["spaceport_id"] = spaceport_id
    res["inc_target_deg"] = inc_deg
    return res


def plan_transfer(catalog, from_id, to_id, now_tick, horizon_ticks=24,
                  tof_hours_list=None):
    """Cheapest (depart_tick, tof_hours) within the next horizon via
    astrokit.porkchop on the catalog's J2000 elements."""
    import astrokit as ak
    if tof_hours_list is None:
        tof_hours_list = ak.frange(2.0, 12.0, 0.25)
    ticks = range(int(now_tick) + 1, int(now_tick) + 1 + int(horizon_ticks))
    best, _table = ak.porkchop(catalog["nodes"], from_id, to_id, ticks,
                               list(tof_hours_list))
    return {"depart_tick": int(best["depart_tick"]),
            "tof_hours": round(float(best["tof_hours"]), 4),
            "dv_total_km_s": best["dv_total"]}


class ExampleOrbitMission:
    """Example plugin: ascent from the home pad when weather is clear, then
    an orbital transfer at the porkchop-optimal tick.

    Step "ascent":   launch_transit {assembly_id, destination_node,
                     launch_azimuth_deg} (azimuth from corridor_azimuth).
    Step "transfer": launch_transit {assembly_id, destination_node,
                     tof_hours, transfer_mode} dispatched one tick before
                     the planned departure (actions run at the next tick
                     boundary). The plan is persisted in mission_state so
                     target_tick (hence the idempotency key) survives
                     restarts.
    It does not fuel the vehicle or bind flight software: a skeleton."""

    def __init__(self, mission_id="demo-orbit",
                 assembly_id="asm_starter_lifter_1", orbit_node="leo_return",
                 transfer_to=None, horizon_ticks=12, tof_hours_list=None,
                 transfer_mode="lambert", weather_ok=("clear",)):
        self.mission_id = mission_id
        self.assembly_id = assembly_id
        self.orbit_node = orbit_node
        self.transfer_to = transfer_to
        self.horizon_ticks = horizon_ticks
        self.tof_hours_list = tof_hours_list
        self.transfer_mode = transfer_mode
        self.weather_ok = weather_ok

    def _match(self, receipt):
        return self.assembly_id in (receipt.get("summary") or "")

    def step(self, ctx):
        a = ctx.assembly(self.assembly_id)
        if a is None or a.get("in_transit"):
            return
        node = a.get("node_id") or ""
        st = ctx.store
        if node.startswith("earth_") and \
                not ctx.step_active(self.mission_id, "ascent"):
            wx = (ctx.telemetry or {}).get("home_weather") or {}
            if wx.get("spaceport_id", node) == node and \
                    wx.get("clearance") not in self.weather_ok:
                return
            plan = plan_ascent_azimuth(ctx.catalog, node, self.orbit_node)
            st.set_state(self.mission_id, "ascent_plan", plan)
            yield Intent(self.mission_id, "ascent", ctx.tick + 1, [{
                "kind": "launch_transit", "assembly_id": self.assembly_id,
                "destination_node": self.orbit_node,
                "launch_azimuth_deg": round(plan["az_deg"], 3)}],
                self._match)
            return
        if self.transfer_to and node == self.orbit_node and \
                not ctx.step_active(self.mission_id, "transfer"):
            plan = st.get_state(self.mission_id, "transfer_plan")
            if plan is None or plan["depart_tick"] < ctx.tick + 1:
                plan = plan_transfer(ctx.catalog, self.orbit_node,
                                     self.transfer_to, ctx.tick,
                                     self.horizon_ticks, self.tof_hours_list)
                st.set_state(self.mission_id, "transfer_plan", plan)
            if ctx.tick + 1 >= plan["depart_tick"]:
                yield Intent(self.mission_id, "transfer", plan["depart_tick"],
                             [{"kind": "launch_transit",
                               "assembly_id": self.assembly_id,
                               "destination_node": self.transfer_to,
                               "tof_hours": plan["tof_hours"],
                               "transfer_mode": self.transfer_mode}],
                             self._match)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python3 -m ground_segment.daemon")
    ap.add_argument("--db")
    ap.add_argument("--dry-run", action="store_true",
                    help="plan and log intents, never POST")
    ap.add_argument("--example", action="store_true",
                    help="enable ExampleOrbitMission (spends real money!)")
    ap.add_argument("--transfer-to", default=None)
    ap.add_argument("--iterations", type=int, default=None)
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    over = {"source": "daemon"}
    if args.db:
        over["db_path"] = args.db
    cfg = Config.from_env(**over)
    if not cfg.token and not args.dry_run:
        print("SPACERACE_API_TOKEN is not set (use --dry-run)",
              file=sys.stderr)
        return 2
    missions = [ExampleOrbitMission(transfer_to=args.transfer_to)] \
        if args.example else []
    d = Daemon(cfg, missions=missions, dry_run=args.dry_run)
    try:
        d.run(max_iterations=args.iterations)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
