"""Net Economic Value (NEV): what the sim scores us on.

/docs/physics section 6 gives the formula:

    NEV = Liquid Cash + Escrowed Cash
        + Appraised Active Off-Earth Infrastructure (1.10x active; <= 5% health -> 0.05x)
        + Active Fleets, Stowed Kits, Recovered Boosters & Secondary Earth Pads
        + Conservative Hub Stockpiles
        - Credit Debt

The live `score` object of GET /v1/company/state (and the NEV in /v1/company/whoami)
breaks it into fields; the mapping, VERIFIED on the live match (issue #4,
tests/data/nev_live.json), is:

    NEV = cash + escrowed_cash + infrastructure_value + fleet_value
          + earth_pads_and_boosters_value + inventory_value
          - credit_debt          [- penalties ?]

Across 60 leaderboard samples (ticks 2778–3604), adding depot_inventory_value
overstated NEV by exactly that amount. Keep it as a separate diagnostic.

Verified with the starting state: whoami net_economic_value 4,159,271.12 =
cash 4,000,000 + fleet_value 159,271.12, where fleet_value is the single
starter lifter appraised at

    cost_basis * economy.company.salvage_value_factor
    = 199,088.90 * 0.8 = 159,271.12            (health 1.0, idle on the pad)

Everything else in the starting state is 0 (home pad and its dish are NOT
counted: earth_pads_and_boosters_value = 0), so the other terms are the docs'
formula, not independently verified. The fleet appraisal did not change over
207 ticks of idling (NEV - cash stayed 159,271.12). `score.asset_salvage_value`
equals fleet_value here, so it is NOT an extra term (it would double count).
`penalties` is 0 in every sample; whether it is subtracted is unverified.
"""

NEV_ADD_FIELDS = ("cash", "escrowed_cash", "infrastructure_value",
                  "fleet_value", "earth_pads_and_boosters_value",
                  "inventory_value")
NEV_SUB_FIELDS = ("credit_debt",)
DEFAULT_SALVAGE_VALUE_FACTOR = 0.8


def fleet_value(assemblies, salvage_value_factor=DEFAULT_SALVAGE_VALUE_FACTOR):
    """Appraised value of idle, healthy assemblies on Earth pads: sum of
    cost_basis * salvage_value_factor. `assemblies` is the state's
    assemblies dict (id -> assembly) or a list. Verified for health 1.0 only;
    wrecked/in-transit/off-Earth assemblies are appraised differently
    (infrastructure 1.10x active, 0.05x if health <= 5%)."""
    items = assemblies.values() if isinstance(assemblies, dict) else assemblies
    return sum(float(a["cost_basis"]) for a in items) * salvage_value_factor


def nev_from_score(score):
    """NEV recomputed from a state `score` dict: (nev, residual) where
    residual = reported net_economic_value - recomputed. A non-zero residual
    means a term is missing from NEV_ADD/SUB_FIELDS (e.g. penalties)."""
    total = sum(float(score.get(k) or 0.0) for k in NEV_ADD_FIELDS)
    total -= sum(float(score.get(k) or 0.0) for k in NEV_SUB_FIELDS)
    reported = score.get("net_economic_value")
    return total, (None if reported is None else float(reported) - total)
