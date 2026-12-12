# #32 · First revenue asset decision

The starter was lost at tick 1766. The original estimates below exclude replacement. Obtain a new launch quote and confirm the orbit survival checks in the launch decision before using a draft.

**Prefer two solar transmitters in low Earth orbit if the confirmed insured kit costs at most $250,000. Otherwise review the single transmitter.** The smaller option fits both interpretations of the catalog price. Both still require flight qualification at that mass and team approval. No simulator writes or reserved funds.

At tick 1338 the catalog showed $411.96/MWh and $227.62/PFLOP-tick. Estimates include our own supply in the price curve. This comparison uses 4,000 earning ticks as a scenario and $133,000 launch cost as a separate allowance. Recalculate with the time remaining before judging, less setup and recovery time.

| Asset | Tonnes | Insured kit | Gross/tick | Payback ticks | Net cash in 4,000 ticks | At 20% lower prices | Loss if flight fails, no payout |
|---|---:|---:|---:|---:|---:|---:|---:|
| Compute LEO | 11.95 | $249,750 | $1,013 | 378 | $3,668,640 | $2,858,362 | $382,750 |
| Dual power LEO | 11.60 | $241,650 | $1,207 | 311 | $4,453,099 | $3,487,549 | $374,650 |
| Single power LEO | 7.80 | $149,850 | $608 | 466 | $2,147,423 | $1,661,369 | $282,850 |
| Dual power GEO | 11.60 | $241,650 | $2,809 | 134 | $10,861,608 | $8,614,357 | $374,650 |

GEO is a theoretical ceiling. The starter has no verified GEO route and the launch allowance excludes transfer costs. These are conditional cash scenarios with no downtime, repair, replacement lifter, operating fees, salvage or appreciation. A 20% drop in power prices alone cuts dual LEO to $966/tick, below full-rate compute. Refresh near dispatch.

- [Actions](https://mntnview-hack.durableintel.com/docs/actions) specifies the home manufacturing multiplier (1.25) and 8% insurance. Under the existing payback model's unconfirmed extra 1.25 import markup the three kit costs become $312,187.50, $302,062.50 and $187,312.50. Use the higher estimate until resolved. The documented 45% destruction payout is excluded from the downside until verified.
- [Physics](https://mntnview-hack.durableintel.com/docs/physics) gives transmitter coupling and compute limits. Power output assumes 420 kW per transmitter × 8.64 hours × coupling × sunlight. Validate actual credited output. Compute assumes a nominal thermal state and sustained 5,400 kbps high-gain access. Zero downlink gives zero compute income. Compute includes three arrays, two radiators and a battery. Its average power and heat margins are +50.6 kW and +197 kW. Positive averages cannot prove survival through each eclipse.

## Review process

Set LAUNCH_USD to total launch costs including fuel and a replacement lifter. From the economy directory with fresh recorder data run `python -m economy.first_asset --earning-ticks 4000 --pass-kbps 5400 --launch-usd "$LAUNCH_USD"`. The command reads local files only. Check snapshot time, current site, payload, margin, insurance, opportunity cost and spare cash before choosing any draft.

1. Pass only the selected register_draft through the existing single-writer review process with its own idempotency key. Require an unambiguous successful registration receipt and blueprint ID.
2. Use `economy.first_asset.build_draft(blueprint_id, quote_usd)` with the confirmed insured quote. Require separate approval and a fresh cash check at dispatch. Reconcile the resulting receipt and kit ID before scheduling flight. Hold ambiguous receipts for manual reconciliation.
3. Compare realized credited income against the model after deployment. No registration receipt, kit ID or flight outcome exists from this analysis.
