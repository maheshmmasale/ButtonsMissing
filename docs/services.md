# Commercial review · #36

From ground-segment run `PYTHONPATH=../astrokit python -m ground_segment.services < review.json`.
The command reads local JSON only. It cannot send a listing or accept a contract.
A passing economic screen still requires the checks below.

Use this shape. The example has no flight proof and must produce no drafts.

```json
{
  "offer": {
    "flight": {},
    "program_id": "gnc-example",
    "license_cost": 100,
    "ride": {
      "origin": "origin-example", "destination": "destination-example",
      "commodity": "metals", "qualified_t": 10, "committed_t": 8, "cost_per_t": 10000
    }
  },
  "terms": {"kind": "software_license", "program_id": "gnc-example"},
  "payment": 15000
}
```

1. Use only current-epoch live ascent evidence from GET /query/flights/{flight_id} and the corresponding confirmed program. Join the executed program_id from the matching command if absent. If the mapping is ambiguous, stop. Exclude tests and replays. Check that the program is ours and still licensable.
2. Omit ride until qualification for the actual route and manifest exists. Include our own payload and pending reservations in committed_t. Use all-in incremental costs including lost asset revenue, failure risk, fuel and handling. Unknown costs block review. Recheck before dispatch.
3. Tick 1312 public listings showed ascent software asks of $12k, $12k, $15k, $50k and $150k. Start at the $15k median or a higher cost floor. Refresh before publication. No executed sales verified. All three rideshare ads sold pad or dish access. Quote transport from cost per tonne. Require 20% markup after a conservative 0.5% reserve from astrokit.economy. Confirm any actual bilateral fee separately.
4. Check for duplicate listings and the 24-listing cap. Send only a reviewed draft through the existing single writer with a stable idempotency key. Require a successful receipt and a matching public listing ID. Remove exhausted offers through the same gate.
5. Require the buyer to propose and fund escrow. Verify counterparty, contract ID, our seller role, escrow, expiry, duration, delivery feasibility and no penalty outside approved terms. Reject ambiguity. Use exact [P2pTerms](https://mntnview-hack.durableintel.com/docs/actions) from the proposal. Rideshare is a listing category. The transport contract must specify haulage. Never issue a payer proposal to collect revenue.
6. Reserve available capacity once per contract ID before submitting accept_p2p_contract through the gate. Hold reservations on timeout until reconciled. Record settlement receipt and cash delta before claiming revenue.
