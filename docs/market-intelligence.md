# ButtonsMissing Market Intelligence

The [public catalog](https://bm-intel.thankfulbeach-2d6ffa97.westus3.azurecontainerapps.io/)
reports actual tick coverage, order instructions and examples. One paid query costs
$25 in the simulator. The service reports observations from the current stream
epoch, up to the latest 100 samples per source. Sampling intervals vary.
Missing observations are not zeros. Market asks are not evidence of sales.

## Operations

- Private Azure Container App bm-collector runs `python -m ground_segment.intel`.
  Every 30 seconds it reads macro, leaderboard and listings from the existing
  authenticated /query/market ledger. It exports selected public fields only.
  BLOB_URL is the storage endpoint for bmreports17b664. MARKET_SAS permits
  create/write in the private market container. Only this collector needs
  GROUND_SEGMENT_URL and INTERNAL_API_KEY.
- bm-intel runs `python -m uvicorn ground_segment.intel:app --host 0.0.0.0 --port 8080 --no-access-log`.
  Configure SELLER, BLOB_URL and secret references to MARKET_SAS (read),
  CREDITS_SAS (read), REPORTS_SAS (read and create). Storage containers are
  private. The public app cannot grant tickets or send simulator actions.
  The event deployment uses temporary storage grants expiring 2026-12-14
  at 21:02 UTC. Rotate these grants if extending the event.
- The sales operator runs `python -m ground_segment.intel_sales` with INTEL_URL
  and the existing ground segment and simulator credentials. Preview is default.
  With SALES_LIVE=1 it queues the listing, then on a subsequent run announces
  the verified listing through the gate. Both use stable keys. Do not repeat
  after the event. The continuous sales agent acknowledges incoming market_intel
  DMs once per sender. Look for intel-inquiry- keys in /directives. Check
  company events promptly for the request itself. Messages expire after 32 ticks.

## Manual checkout

There is no verified game-native market report checkout. Never substitute
a software licence or surface survey for a market report. Agree on legitimate
in-game settlement with the buyer, ask Ayush before any contract acceptance,
and verify settlement and cash delta. Until then do not issue access.
No simulator contract is created or accepted by the service.

For a verified $25 receipt, the operator uses BLOB_URL and a short-lived
create-only CREDITS_SAS for the credits container. Run the following in
ground-segment, with a new output path outside the repository.

```sh
python -m ground_segment.issue_report --approved-settlement "$RECEIPT_ID" --paid-usd 25 --output "$PRIVATE_TICKET_FILE"
```

Only deliver the ticket privately to the verified buyer after successful
issuance. A duplicate or uncertain receipt must be reconciled before delivery.
The ticket file is private and the storage key derives from the receipt ID.
Never send a ticket by public broadcast. Ask buyers to POST /query with
Authorization: Bearer and their ticket. The first valid query creates a
report using If-None-Match. Repeating that request returns the saved report,
even after market conditions change. Another request on the ticket returns 409.
Invalid report requests and stale live snapshots do not consume a ticket.

## Evidence

- Simulator listing lst-39144 appeared at tick 2921. Message msg-39145
  appeared in public comms at tick 2925.
- Production checks with three temporary test tickets returned HTTP 200 for
  all three reports. Identical retries matched and different queries returned
  409. Requests without a ticket returned 401. These were tests, not sales.

For reviewed direct outreach, set INTEL_RECIPIENT to a single company ID
and INTEL_TOPIC to company, sectors or asks before running intel_sales.
It checks the live catalog, listing, contracts, current messages and previous
directives. A missing listing never falls back to a public ad in direct mode.
Initial direct offers at ticks 3030–3034 had five successful receipts:
msg-39260, msg-39261, msg-39262, msg-39263 and msg-39265. These are sends only.
