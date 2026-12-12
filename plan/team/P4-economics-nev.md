# P4 — Economics: Maximize NEV While Going Far

**Name:** ____________ · **Owns:** `src/groundseg/economics.py`, gate budget rules (`CASH_RESERVE_FLOOR_USD`, `HUMAN_APPROVAL_USD` in `gate.py`), market playbooks, Trader agent policy.

## Facts (from live catalog + whoami at tick ~530)
- Scoring: **NEV at match end** (event info). Match = 10,080 ticks, **tick = 2.5 s** → ends ≈ 7 h after start. ~42 companies.
- Cash ≈ $3.94M and **draining ~$170/tick while idle** (find out why: pad/storage fees?).
- Starter fuel order costs **≈ $133k** (spot × 1.07 × AMM × propellant mult 1.22). Manufacturing mult at home pad **1.25**.
- Credit is **expensive**: $1M for 9,000 ticks costs $1.37M in fees+interest → only for payback < ~1,000 ticks.
- Insurance: 8% premium / 45% payout → buy when p(RUD) > 18%.

## Business cases (`gs cases`, catalog prices)
| Asset (LEO unless noted) | Mass | Build (×1.25) | Revenue/tick | Payback | Gross to match end |
|---|---|---|---|---|---|
| **Compute station**: frame_orbital + compute_cluster + 3 solar + radiator + battery | 10.95 t | $220k | ~$2.4k | ~160 ticks | ~$23M |
| Power beaming ×2 transmitters, LEO (coupling 0.62) | 11.6 t | $224k | ~$1.4k | ~270 ticks | ~$14M |
| Power beaming ×2, **GEO** (coupling 1.0, 98% sun) | 11.6 t | $224k | ~$3.4k | ~110 ticks | ~$33M |

Caveats to verify: compute thermal margin is thin (+17 kW) → **add a 2nd radiator (11.95 t, still < 13.5 t)**; orbital_compute is already 10% saturated (price $583 vs $620) — first movers win; validate revenue counters in `telemetry_pulse` after deployment.

## Recommendation (for the 11:45 decision)
1. **First launch carries the compute station kit** (`build_assembly … packed: true`, `insured: true` for the first flight) — revenue starts the moment it deploys; NEV appraises active infra at 1.10×.
2. Second launch: power-beaming kit (LEO now, GEO once P3 has the transfer vehicle).
3. List our qualified ascent program as a `software_license` service (zero risk, other teams lack auto-SECO).
4. Keep reserve ≥ $250k; no credit unless payback < 500 ticks.

## Your next steps
| By | Task |
|----|------|
| 11:45 | Register blueprint for the compute station (`register_blueprint` frame_orbital + modules) and propose `build_assembly packed:true insured:true` via `gs propose` |
| 12:15 | NEV tracker: compare `economics.nev()` against `whoami.net_economic_value` every 60 ticks; leaderboard rank |
| 12:30 | RFP scanner + bid rule (bid only if deliverable with qualified capability; 10% bond) |
| 13:00 | Software-licence + rideshare listings; tariff on our pad |
| 13:30 | Budget envelopes per business line → Strategist directives |

## What you show judges
NEV time series and breakdown, the business-case table, why compute-first.
