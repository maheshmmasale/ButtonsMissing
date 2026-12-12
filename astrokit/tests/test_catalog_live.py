"""astrokit against the REAL /v1/catalog (tests/data/catalog_live.json,
recorded from the live match, field names only + public game data) and the
live NEV breakdown (tests/data/nev_live.json). Issue #4.

    python3 tests/test_catalog_live.py        (pytest also works)
"""
import json
import math
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

from astrokit import azimuth, catalog, constants, ephemeris, nev, transfer  # noqa: E402
from ground_segment.http_api import azimuth_in_corridor, find_spaceport  # noqa: E402

with open(os.path.join(HERE, "data", "catalog_live.json")) as fh:
    CAT = json.load(fh)
with open(os.path.join(HERE, "data", "nev_live.json")) as fh:
    NEV = json.load(fh)
NODES = {n["id"]: n for n in CAT["nodes"]}
PREP = catalog.prepare_catalog(CAT)


def test_real_field_names():
    assert len(CAT["nodes"]) == 96 and CAT["tick"] == 34
    for n in CAT["nodes"]:
        assert n["id"] and n["kind"] in ("surface", "orbital", "asteroid")
        oe = n["orbital_elements"]
        for k in ("a", "e", "inc_deg", "lon_asc_node_deg", "arg_periapsis_deg",
                  "mean_anomaly_0_deg", "period_hours", "parent"):
            assert k in oe, (n["id"], k)
        # raw catalog elements are accepted by ephemeris with no renaming
        ephemeris.elements_state(oe, 100.0,
                                 heliocentric=oe["parent"] == "sun") \
            if oe["period_hours"] else None


def test_semi_major_axis_units():
    """`a` is AU for parent == sun, km for every other frame."""
    for n in CAT["nodes"]:
        oe = n["orbital_elements"]
        if oe["parent"] == "sun" and n["id"] != "sun":
            assert 0.3 < oe["a"] < 6.0, n["id"]            # AU
        elif oe["parent"] != "sun":
            assert oe["a"] > 1000.0, n["id"]               # km
    assert NODES["leo_return"]["orbital_elements"]["a"] == 6778.0
    assert NODES["mars"]["orbital_elements"]["parent"] == "sun"


def test_sun_frame_nodes_match_catalog_state_vector_raw():
    """No preparation needed for Sun-frame nodes: elements -> position equals
    the catalog's heliocentric state_vector (frame (x,z,-y)) to < 1 km."""
    for nid in ("mercury", "mars", "venus_orbit", "nea_apophis", "belt_ceres",
                "trojan_patroclus", "sun"):
        r, _ = ephemeris.node_state(CAT["nodes"], nid, tick=CAT["tick"])
        sv = catalog.from_catalog_frame(NODES[nid]["state_vector"]["pos_km"])
        assert math.dist(r, sv) < 1.0, (nid, math.dist(r, sv))


def test_raw_catalog_same_frame_and_clear_cross_frame_error():
    # both in the Earth frame: works on the raw catalog (self-parent = root)
    rel, _ = ephemeris.relative_state(CAT["nodes"], "leo_return", "geo_ring",
                                      tick=34)
    assert 20000 < math.dist(rel, (0, 0, 0)) < 49000
    # Earth's centre is missing from the raw catalog: say so, not "cycle"
    try:
        ephemeris.relative_state(CAT["nodes"], "leo_return", "mars", tick=34)
    except ValueError as exc:
        assert "common frame" in str(exc) and "cycle" not in str(exc)
    else:
        raise AssertionError("expected a no-common-frame error")


def test_prepared_catalog_matches_state_vectors():
    """After prepare_catalog every non-surface node reproduces its catalog
    heliocentric position at the catalog tick (< 1 km). Surface nodes
    (spaceports) are excluded: their elements model spin, not lat/lon.
    Lagrange-frame nodes are approximate by construction."""
    checked = 0
    for n in PREP["nodes"]:
        nid = n["id"]
        if nid not in NODES or NODES[nid]["kind"] == "surface" \
                or n.get("approximate_frame"):
            continue
        r, _ = catalog.catalog_position(PREP, nid)
        sv = catalog.from_catalog_frame(NODES[nid]["state_vector"]["pos_km"])
        assert math.dist(r, sv) < 1.0, (nid, math.dist(r, sv))
        checked += 1
    assert checked >= 30
    for k in ("earth", "moon"):                      # centres, not surface
        assert PREP["nodes"][[n["id"] for n in PREP["nodes"]].index(k)][
            "is_frame_centre"]


def test_fitted_frame_centres_are_the_j2000_orbits():
    e = PREP["anchors"]["earth"]["elements"]
    assert abs(e["semi_major_axis_km"] / constants.AU_KM - 1.0) < 1e-4
    assert abs(e["eccentricity"] - 0.01671) < 2e-4
    assert e["orbital_period_hours"] == 8766.0     # catalog period (sel1)
    m = PREP["anchors"]["moon"]["elements"]
    assert abs(m["semi_major_axis_km"] - 384400.0) < 5.0
    assert abs(m["eccentricity"] - 0.0549) < 1e-3
    assert abs(m["inclination_deg"] - 5.145) < 0.01
    assert m["orbital_period_hours"] == 655.728          # catalog period
    for a in PREP["anchors"].values():               # children all agree
        assert a["child_disagreement_km"] < 1e-3


def test_catalog_epoch_is_j2000_ephemeris():
    r, _ = catalog.catalog_position(PREP, "earth")
    lon = math.degrees(math.atan2(r[1], r[0])) % 360.0
    assert abs(lon - 112.86) < 0.1                    # real Earth, 2000-01-13
    assert abs(math.dist(r, (0, 0, 0)) / constants.AU_KM - 0.98355) < 2e-4


def test_porkchop_on_real_catalog_gives_textbook_numbers():
    nodes = PREP["nodes"]
    # LEO -> GEO: Hohmann is 3.9 km/s (+ a little plane change); phasing
    # needs a sub-tick departure grid
    best, _ = transfer.porkchop(
        nodes, "leo_equatorial", "geo_ring",
        [34 + k * 0.004 for k in range(200)], [4.5, 5.0, 5.25, 5.5, 6.0],
        patched=False)
    assert 3.8 < best["dv_total"] < 4.6, best
    # Earth -> Moon orbit: TLI ~3.2-3.4, capture ~0.7-0.9
    best, _ = transfer.porkchop(nodes, "leo_return", "llo_depot",
                                range(34, 60, 2), [72, 84, 96, 108, 120])
    assert 3.2 < best["dv_eject"] < 3.7 and 0.5 < best["dv_capture"] < 1.1
    # Earth -> Mars: window ~ April 2001 (tick ~1280), eject ~3.7, capture ~2.5
    best, _ = transfer.porkchop(nodes, "earth", "mars", range(1200, 1360, 10),
                                [4500, 5000, 5500, 6000])
    assert 1200 <= best["depart_tick"] <= 1360
    assert 3.4 < best["dv_eject"] < 4.2 and 2.0 < best["dv_capture"] < 3.2
    assert 5.5 < best["dv_total"] < 7.5


def test_spaceport_fields_and_home_pad():
    sp = find_spaceport(CAT["earth_spaceports"], "earth_pacific_sea_alpha")
    for k in ("id", "lat_deg", "lon_deg", "elevation_m", "min_azimuth_deg",
              "max_azimuth_deg", "manufacturing_cost_mult",
              "propellant_cost_mult", "base_clear_weather_prob", "region",
              "archetype", "name"):
        assert k in sp, k
    assert (sp["lat_deg"], sp["min_azimuth_deg"], sp["max_azimuth_deg"]) == \
        (0.05, 0.0, 180.0)
    assert len(CAT["earth_spaceports"]) == 50
    rows = azimuth.best_site(CAT["earth_spaceports"], 28.5)
    assert len(rows) == 50 and rows[0]["cost_ms"] <= rows[-1]["cost_ms"]
    assert azimuth._site_fields(sp)[:2] == ("earth_pacific_sea_alpha", 0.05)


def test_corridors_with_negative_and_wide_bounds():
    neg = [s for s in CAT["earth_spaceports"] if s["min_azimuth_deg"] < 0]
    wide = [s for s in CAT["earth_spaceports"] if s["max_azimuth_deg"] > 180]
    assert neg and wide
    s = neg[0]
    lo, hi = s["min_azimuth_deg"], s["max_azimuth_deg"]
    assert azimuth_in_corridor(0.0, lo, hi)
    assert azimuth_in_corridor(360.0 + lo / 2.0, lo, hi)   # 350 ~ -10
    assert not azimuth_in_corridor(hi + 30.0, lo, hi)
    for s in CAT["earth_spaceports"]:
        r = azimuth.corridor_azimuth(s["lat_deg"], s["min_azimuth_deg"],
                                     s["max_azimuth_deg"], 51.64)
        assert s["min_azimuth_deg"] - 1e-6 <= r["az_in_corridor_deg"] \
            <= s["max_azimuth_deg"] + 1e-6, s["id"]
        assert azimuth_in_corridor(r["az_deg"], s["min_azimuth_deg"],
                                   s["max_azimuth_deg"])


def test_constants_match_catalog():
    for body in ("earth", "moon", "mars", "venus", "mercury"):
        assert NODES[body]["radius_km"] == constants.BODIES[body]["radius_km"]
    # catalog gravity_ms2 is a rounded display value (moon 1.622 vs docs 1.625)
    assert abs(NODES["earth"]["gravity_ms2"] - constants.G0) < 0.01
    for shell, a in (("leo_equatorial", 6778.0), ("leo_return", 6778.0),
                     ("leo_freeflyer", 6938.0), ("sso_polar", 6998.0),
                     ("meo_ring", 26578.0), ("geo_ring", 42164.0)):
        assert NODES[shell]["orbital_elements"]["a"] == a
    assert CAT["meta"]["sim_hours_per_tick"] == constants.SIM_HOURS_PER_TICK
    assert CAT["meta"]["default_match_ticks"] == constants.MATCH_TICKS


def test_earth_rotation_is_sidereal():
    t = CAT["tick"]
    rot = (t * constants.EARTH_DEG_PER_TICK) % 360.0
    for sid in ("earth_kourou", "earth_pacific_sea_alpha", "earth_vandenberg"):
        n = NODES[sid]
        want = (rot + n["orbital_elements"]["lon_deg"]) % 360.0
        assert abs(n["state_vector"]["true_anomaly_deg"] - want) < 0.01, sid
    assert abs(constants.EARTH_DEG_PER_TICK - 129.9548) < 1e-3


def test_nev_formula_matches_live_state():
    sc, eco = NEV["score"], NEV["economy_company"]
    total, residual = nev.nev_from_score(sc)
    assert abs(residual) < 1e-6 and abs(total - sc["net_economic_value"]) < 1e-6
    asm = NEV["assembly"]
    fv = nev.fleet_value([asm], eco["salvage_value_factor"])
    assert abs(fv - sc["fleet_value"]) < 1e-6 and asm["health"] == 1.0
    assert abs(sc["asset_salvage_value"] - sc["fleet_value"]) < 1e-9
    assert sc["earth_pads_and_boosters_value"] == 0.0     # home pad not counted
    w = NEV["whoami"]                       # tick 207, after ~200 idle ticks
    assert abs((w["net_economic_value"] - w["cash_usd"]) - fv) < 1e-4


def test_real_telemetry_pulse_fits_store_views_and_gates():
    """The recorded live telemetry_pulse populates astrokit's SQL views and
    the field names the ground segments read (cash, home_weather.clearance,
    assemblies[].assembly_id/link_tier) all exist."""
    import tempfile
    from ground_segment.store import Store
    with open(os.path.join(HERE, "data", "telemetry_pulse_live.json")) as fh:
        pkt = json.load(fh)
    d = pkt["data"]
    for k in ("tick", "cash", "credit_debt", "home_weather", "assemblies",
              "home_spaceport_id", "in_transit_count", "command_queue_len"):
        assert k in d, k
    for k in ("assembly_id", "link_tier", "node_id", "label", "health",
              "fuel_t", "battery_kwh", "in_transit"):
        assert k in d["assemblies"][0], k
    for k in ("clearance", "wind_shear_ms", "next_clear_eta_ticks"):
        assert k in d["home_weather"], k
    with tempfile.TemporaryDirectory() as tmp:
        st = Store(os.path.join(tmp, "t.db"))
        st.persist_packet(1, pkt)
        row = st.conn.execute(
            "SELECT cash, weather_clearance, home_spaceport_id FROM "
            "telemetry").fetchone()
        assert tuple(row) == (d["cash"], d["home_weather"]["clearance"],
                       d["home_spaceport_id"]), row
        arow = st.conn.execute(
            "SELECT assembly_id, link_tier, node_id FROM assembly_telemetry"
        ).fetchone()
        assert tuple(arow) == (d["assemblies"][0]["assembly_id"],
                        d["assemblies"][0]["link_tier"],
                        d["assemblies"][0]["node_id"]), arow
        st.close()


if __name__ == "__main__":
    n = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn(); n += 1; print("PASS", name)
    print("all %d passed" % n)
