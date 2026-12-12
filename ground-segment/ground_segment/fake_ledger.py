"""Fills a local SQLite ledger with fake packets so /status can be built and screenshotted offline.

Never talks to the game server. Usage: python scripts/make_fake_ledger.py ./data/fake.db
"""

from __future__ import annotations

from .db import GroundStore


def fill_fake_ledger(store: GroundStore, ticks: int = 240) -> None:
    """Simulates: idle -> launch at t40 -> orbit + booster recovery -> deploy off-Earth -> revenue."""
    epoch, seq = 1, 0
    store.set_cache("whoami", {"company_id": "co_fake", "home_spaceport_id": "earth_kourou", "net_economic_value": 4_000_000.0})
    store.set_cache("llm_budget", {"budget_usd": 500.0, "spent_usd": 62.35})
    store.update_hello_metadata("co_fake", "earth_kourou", 0)

    def emit(tick: int, kind: str, data: dict) -> None:
        nonlocal seq
        seq += 1
        store.persist_packet(epoch, {"seq": seq, "tick": tick, "kind": kind, "data": data})

    for tick in range(1, ticks + 1):
        deployed = tick >= 150
        revenue = 120.0 * (tick - 150) if tick > 150 else 0.0
        emit(
            tick,
            "telemetry_pulse",
            {
                "tick": tick,
                "cash": 3_900_000.0 + revenue,
                "credit_debt": 250_000.0,
                "beamed_power_revenue_usd": revenue,
                "orbital_compute_revenue_usd": 0.0,
                "home_spaceport_id": "earth_kourou",
                "home_weather": {"clearance": "clear" if tick % 40 < 30 else "caution"},
                "in_transit_count": 1 if 40 <= tick < 80 else 0,
                "command_queue_len": 0,
                "assemblies": [
                    {
                        "assembly_id": "asm_starter_lifter_1",
                        "label": "Starter Lifter Mk-I",
                        "node_id": "leo_hub" if deployed else ("earth_kourou" if tick < 40 else "leo"),
                        "in_transit": 40 <= tick < 80,
                        "link_tier": "high_gain_pass",
                        "health": 1.0 if tick < 120 else 0.92,
                        "fuel_t": max(0.0, 500.0 - 2.0 * tick),
                    }
                ],
            },
        )
        if tick == 40:
            emit(
                tick,
                "flight_playback",
                {
                    "id": "flt_0001", "tick": 40, "assembly_id": "asm_starter_lifter_1", "phase": "ascent",
                    "outcome": "orbit", "diagnostic": "nominal",
                    "achieved_apoapsis_m": 410_000.0, "achieved_periapsis_m": 300_000.0, "booster_recovered": True,
                },
            )
        if tick % 20 == 0:
            emit(tick, "action_receipt", {"tick": tick, "ok": tick != 100, "summary": f"queued refuel at t{tick}" if tick != 100 else "rejected: weather scrub"})
        if tick % 30 == 0:
            store.enqueue_directive(
                f"mission01-step-t{tick}", [{"kind": "refuel_assembly"}], mission_id="mission01", step_name=f"step-t{tick}"
            )
    for d in store.list_directives(limit=50):
        if d["step_name"].endswith("t120"):
            store.mark_directive_failed(d["idempotency_key"], "weather scrub; retrying (Bearer sr-abcdef123456)")
        else:
            store.mark_directive_submitted(d["idempotency_key"], 1, False)
    store.record_eviction_gap()
