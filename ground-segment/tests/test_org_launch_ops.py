import re
from pathlib import Path

from ground_segment import orbit_mission as om
from ground_segment.org import launch_ops as lo

ORIG = Path(__file__).resolve().parents[2] / "astrokit" / "flight_sw"


def asm(aid="asm-1", **kw):
    d = {"assembly_id": aid, "label": "L", "node_id": om.HOME_SPACEPORT, "in_transit": False,
         "health": 1, "fuel_t": 0.0, "has_fault": False}
    d.update(kw)
    return d


def test_copies_identical():
    for n in (lo.ASCENT_PAYLOAD, lo.ASCENT_EMPTY, lo.VEHICLE_FDIR, lo.PAYLOAD_FDIR):
        assert (ORIG / n).read_bytes() == (Path(lo.__file__).parent / "flight_sw" / n).read_bytes()


def test_hashes():
    assert om.sha12(lo.source(lo.VEHICLE_FDIR)) == om.VEHICLE_FDIR_FOR_PAYLOAD
    assert om.QUALIFIED_ASCENT[om.sha12(lo.source(lo.ASCENT_PAYLOAD))] == 11.6
    assert om.sha12(lo.source(lo.PAYLOAD_FDIR)) in om.QUALIFIED_PAYLOAD_FDIR


def test_pick_vehicle():
    assert lo.pick_vehicle([]) is None
    assert lo.pick_vehicle([asm(health=None)]) is None
    assert lo.pick_vehicle([asm(node_id="x")]) is None
    assert lo.pick_vehicle([asm(in_transit=True)]) is None
    assert lo.pick_vehicle([asm(has_fault=True)]) is None
    assert lo.pick_vehicle([asm(health=0.5)]) is None
    a, b = asm("a"), asm("b", fuel_t=519.9)
    assert lo.pick_vehicle([a, b]) is b
    assert lo.pick_vehicle([a]) is a
    assert lo.fuelled(b) and not lo.fuelled(asm(fuel_t=None)) and not lo.fuelled(asm(fuel_t=520.5))


def test_plan_payload():
    p = lo.plan([asm("ASM_7", fuel_t=519.9)])
    assert p["ok"] and p["stage"] == "payload"
    assert p["spec"]["name"] == "orbit-payload"
    kinds = [a for s in p["spec"]["steps"] for a in s["actions"] if a["kind"] == "launch_transit"]
    assert kinds and kinds[0]["kits"]
    assert om.check_payload_spec(p["spec"]) == []
    assert p["mission_id"] == "org-payload-asm-7"
    assert p["cost_usd"] > 0


def test_plan_prep():
    p = lo.plan([asm()])
    assert p["ok"] and p["stage"] == "prep" and p["spec"]["name"] == "orbit-prep"
    acts = [a["kind"] for s in p["spec"]["steps"] for a in s["actions"]]
    assert acts.count("spot_trade") == 3
    for kind in ("refuel_assembly", "bind_site_autonomy"):
        assert kind in acts
    # the survival program was uploaded once already; prep binds it by name and uploads nothing
    assert "launch_transit" not in acts and "upload_flight_software" not in acts and "upload_site_autonomy" not in acts


def test_plan_refusals():
    p = lo.plan([asm(fuel_t=100.0)])
    assert not p["ok"] and "needs a human" in p["reason"] and p["spec"] is None
    p = lo.plan([asm(health=0.4)])
    assert not p["ok"] and "needs a human" in p["reason"] and p["spec"] is None
    p = lo.plan([], launchers_bought=1)
    assert not p["ok"] and "launcher limit" in p["reason"] and p["spec"] is None


def test_mission_ids():
    pat = re.compile(r"^org-(prep|payload)-[a-z0-9-]+$")
    assert lo.plan([])["mission_id"] == "org-launcher-1"
    for a in (asm("asm-1"), asm("ASM_2", fuel_t=519.5)):
        p1, p2 = lo.plan([a]), lo.plan([a])
        assert p1["mission_id"] == p2["mission_id"] and pat.match(p1["mission_id"])


def test_plan_buys_a_launcher_only_when_the_pad_is_empty():
    from ground_segment.missions import MissionEngine, validate_spec
    from ground_segment.org import constants as k

    p = lo.plan([])
    assert p["ok"] and p["stage"] == "vehicle" and p["cost_usd"] == k.LAUNCHER_COST_USD and p["assembly_id"] == ""
    step = p["spec"]["steps"][0]
    assert validate_spec(p["spec"]) == [] and len(p["spec"]["steps"]) == 1 and not step.get("approval")
    a = step["actions"][0]
    assert a == {"kind": "build_assembly", "blueprint_id": "bp_starter_lifter_mk1", "node_id": om.HOME_SPACEPORT,
                 "use_local_fabrication": False, "label": "bm-org-lifter-1"}
    # the step is verified by the receipt text the server really sends (our seq 5091), with our label in it
    real = {"ok": True, "summary": "built 'bm-org-lifter-1' (asm-50001) at earth_pacific_sea_alpha for $248861", "created_id": "asm-50001"}
    assert MissionEngine._receipt_matches(step, "key", real)
    other = {"ok": True, "summary": "built 'bm-freeflyer-3' (asm-42378) at earth_pacific_sea_alpha for $248861", "created_id": "asm-42378"}
    assert not MissionEngine._receipt_matches(step, "key", other)
    refused = {"ok": False, "summary": "insufficient funds to build bp_starter_lifter_mk1"}
    assert MissionEngine._receipt_matches(step, "key", refused)     # a refusal that names it blocks at once
    # a vehicle in transit or in orbit does not stop a purchase, a second purchase needs a higher limit
    assert lo.plan([asm(node_id="leo_equatorial")])["stage"] == "vehicle"
    assert lo.plan([], launchers_bought=1, max_launchers=2)["mission_id"] == "org-launcher-2"


def test_payload_template_matches_the_real_deploy_receipt():
    from ground_segment.missions import MissionEngine

    p = lo.plan([asm("asm-7", fuel_t=519.9)])
    by = {s["name"]: s for s in p["spec"]["steps"]}
    kit = om.PowerKit()
    real = {"ok": True, "summary": f"deployed kit kit-50010 as '{kit.deploy_label}' (asm-50011) at leo_equatorial", "created_id": "asm-50011"}
    assert MissionEngine._receipt_matches(by["kit_deploy"], "key", real)
    assert by["upload_ascent"]["actions"][0]["name"].endswith(om.PROGRAM_REV)
    assert by["kit_build"]["actions"][0]["label"] == kit.label != "bm-power-kit-2"    # never reuse the flown kit's names
