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

1. Use live ascent evidence from GET /query/flights/{flight_id} and the corresponding confirmed program. Join the executed program_id from the matching command if absent. If the mapping is ambiguous, stop. Exclude tests and replays. For historical claims require successful upload, binding and flight receipts in one epoch, matching company and vehicle, and continuity into the current stream via an asset ID. Advertise historical results only. Verify current ownership and licensability before accepting any proposal.
2. Omit ride until qualification for the actual route and manifest exists. Include our own payload and pending reservations in committed_t. Use all-in incremental costs including lost asset revenue, failure risk, fuel and handling. Unknown costs block review. Recheck before dispatch.
3. At tick 2220 comparable Mk-I asks included $9,700 and $12,000. Start at $10,000 or a higher cost floor. Refresh before publication. No executed sales verified. All three rideshare ads sold pad or dish access. Quote transport from cost per tonne. Require 20% markup after a conservative 0.5% reserve from astrokit.economy. Confirm any actual bilateral fee separately.
4. Check for duplicate listings and the 24-listing cap. Send only a reviewed draft through the existing single writer with a stable idempotency key. Require a successful receipt and a matching public listing ID. Remove exhausted offers through the same gate.
5. Require the buyer to propose and fund escrow. Verify counterparty, contract ID, our seller role, escrow, expiry, duration, delivery feasibility and no penalty outside approved terms. Reject ambiguity. Use exact [P2pTerms](https://mntnview-hack.durableintel.com/docs/actions) from the proposal. Rideshare is a listing category. The transport contract must specify haulage. Never issue a payer proposal to collect revenue.
6. Reserve available capacity once per contract ID before submitting accept_p2p_contract through the gate. Hold reservations on timeout until reconciled. Record settlement receipt and cash delta before claiming revenue.

## First software listing

At tick 2243 the gate returned a successful publication receipt for `lst-38448`.
The public order book showed one $10,000 software license for `co-36923`.
The upload, binding and ascent receipts at ticks 1680–1682 tie `gnc-38071` to
`flt-38077` (266.8 × 282.5 km). The vehicle was later lost. This offer covers
ascent only. The replacement assembly `asm-38246` from tick 1904 was still
present in epoch 8. Verify transfer eligibility before any acceptance.
Pricing assumes zero incremental copying cost. No settlement recorded at publication.

## Sales worker

Run `python -m ground_segment.sales` with the existing ground segment URL,
internal key, simulator URL and team token, plus SALES_LISTING and SALES_PROGRAM.
By default this previews one cycle. Only SALES_LIVE=1 enables delivery.
Azure runs this command in the separate sales-agent Container App, one replica,
no public ingress. To pause, deactivate the active sales-agent revision in Azure Container Apps.

Set SURVIVAL_LISTING and SURVIVAL_PROGRAM for the qualified base controller.
The survival claim is restricted to the program tested in #45 and listed in #108.
Every 30 seconds the worker checks ownership, availability, price and contracts.
It logs rank, economic value, gaps to 40th and 10th and company-wide completed
contracts. These counts do not measure license revenue. Verify settlement separately.

It queues one public offer per configured listing and replies once per company
across both products to matching public or private requests from the last 32
ticks in /v1/company/events. It never copies buyer text into the ad. The shared
gate deduplicates keys across restarts. A queued directive alone does not prove
delivery. Check receipts and public comms. Any contract pauses outreach,
including unrelated or historical contracts. Review proposals manually via
GET /v1/p2p/contracts. Never send an acceptance without Ayush's approval.

Azure revision sales-agent--b1kvh76 sent public message msg-38535 at tick
2369. Both the successful receipt and /v1/comms showed the $10,000 listing
campaign (the message body is in the feed). No contracts at tick 2371.

Revision sales-agent--0000001 sent the focused survival offer at tick 2685.
Both receipt and public feed confirmed msg-38849 for lst-38609 ($25,000).

### Reviewed direct outreach

For a single selected company, set SALES_PROSPECT to its company ID in a
one-off run. Preview first with SALES_LIVE=0. This mode exits after one cycle
and never falls back to public posting. Keep SALES_PROSPECT unset on the
continuous worker. An orbit milestone plus positive off-Earth asset value
selects survival software. Teams without an orbit milestone see the ascent
offer. These signals are heuristics. Check fit, existing messages and capacity
before sending. A sales inquiry does not reserve inventory or accept a deal.

The first six sends had successful receipts and matching recipient IDs in
company events at ticks 2782–2792. Survival messages were msg-38993,
msg-39001, msg-39009 and msg-39012. Ascent messages were msg-38997 and
msg-39002. The ascent listing had capacity one. No sale was recorded.
