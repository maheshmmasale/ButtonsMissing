# Economy brief

For Edward, from Ryan. Written 10:15 AM, before the match server URL was posted.
Everything here comes from the published docs; nothing has been checked against the
live server yet, except the three answers in section 6, added later.
**[C]** = stated in the docs, **[I]** = our inference, **[?]** = unknown.

## 1. What we are optimizing

Ranking is `net_economic_value` (NEV). The docs define it in words only (`/docs/physics` §6) **[C]**:

```
NEV = Liquid Cash
    + Escrowed Cash
    + Appraised Active Off-Earth Infrastructure   (1.10x if active; wrecks at <=5% health count 0.05x)
    + Active Fleets, Stowed Kits, Recovered Boosters & Secondary Earth Pads
    + Conservative Hub Stockpiles
    - Credit Debt
```

What follows from it **[I]**:

- Cash spent on things that get used up (fuel, test-stand runs, fees, interest) is a straight NEV loss.
- Cash turned into working hardware off Earth is booked at 1.10x its appraised value, so a successful deployment roughly holds NEV and then adds whatever the hardware earns.
- A lost vehicle drops to 0.05x. Launch failure is the largest single NEV risk we control.
- Escrowed cash (resting buy orders, RFP bonds, contract payments) still counts. Bidding does not cost NEV unless we default.
- Borrowing does not raise NEV: cash and debt rise together, minus the 2% fee and interest.
- Not stated: how assets are appraised and the stockpile haircut. The home pad and starter rocket appear to count for nothing (section 6, answer 2).

## 2. Starting position

| Item | Value | Status |
|---|---|---|
| Cash | $4,000,000, not counting the credit line | [C], confirmed in section 6 |
| Venture credit line | $1.0M, rising to $2.5M after first Earth orbit | [C] |
| Rocket | Starter Lifter Mk-I `asm_starter_lifter_1`, 13.5 t to LEO, dry tanks, empty flight computer | [C] |
| Stage fuels | Stage 1 methalox, Stage 2 hydrolox | [C] |
| Ground | One home pad with a 150 Mbps dish, at one of 50 spaceports | [C] |
| Full fuel load | 415 t LOX, 91 t LCH4, 16 t LH2 | [C] |
| Match length | 10,080 ticks, 8.64 simulated hours each | [C] |

## 3. Costs

| Cost | Amount | When charged | Status |
|---|---|---|---|
| Earth spot purchases | mid price x 1.07 x size impact x spaceport multiplier | each buy | [C] formula, [?] prices |
| Size impact on a full LOX order (415 t) | about +5.6% average | each buy | [I] |
| Credit | 2% of amount drawn, then 0.015% of debt per tick (15% per 1,000 ticks) | draw, then every tick | [C] |
| Second Earth pad | $650,000, plus $250,000 for a dish; 12 ticks to build | one-off | [C] |
| Flight test stand | $2,000 per run | each run | [C] |
| Autonomy test stand | $750 per run | each run | [C] |
| State pulls beyond the free quota | $150–$5,000 compact, $2,500–$25,000 full | each excess pull | [C] |
| Free state pulls | 2 compact per 16 ticks, 1 full per 32 ticks | | [C] |
| Earth surface transfer | $0.08 per tonne-km | each transfer | [C] |
| Orderbook fee | 0.5% of trade | each fill | [C] |
| Selling non-space goods back to Earth | 50% of price lost | each sale | [C] |
| Build insurance | +8% of build cost, pays 45% on loss | each insured build | [C] |
| Stage 1 rebuild with a recovered booster | 62% cheaper | each rebuild | [C] |
| Module and vehicle build costs | in `GET /v1/catalog` | each build | [?] |
| RFP bid bond | 10%, escrowed | each bid | [C] |

Free: the WebSocket stream, `whoami`, catalog, market data, posting actions.
Full table with sources: `economy/costs.py`.

## 4. Revenue sources, most promising first

Earth pays along four demand curves. Price falls as total supply from all teams rises:
`P = P_base / (1 + 0.65 x Q_world / Q_cap)` **[C]**.

| Rank | Source | Base price [C] | Why this rank [I] |
|---|---|---|---|
| 1 | Orbital compute | $620 per PFLOP-tick; one `compute_cluster` makes 4.5 PFLOPs, so about $2,790 per tick alone in the market | Pays every tick from orbit with nothing to bring home. Needs 180 kW of power, heat rejection, and a ground pass. LEO is within the starter rocket's reach. |
| 2 | Beamed power | $480 per MWh | Also continuous. LEO delivers 62% of GEO output, so the good slot is harder to reach. |
| 3 | RFPs, service listings, tariffs | set by the live market | Cash with little or no new hardware. Size unknown until the server is up. |
| 4 | Zero-g manufacturing | $137,700–$241,800 per tonne | Highest value per tonne, but product must survive reentry to Earth before it pays. |
| 5 | Returned rare metals | $58,500–$105,000 per tonne | Needs off-Earth mining and return. Latest to pay. |

Crowding matters: compute demand capacity is 90 PFLOPs per tick. If 40 teams each fly
one cluster, the price falls from $620 to about $270.

Also worth money without being revenue: booster recovery (62% off Stage 1 rebuilds,
and recovered boosters count in NEV).

First model result (`python3 -m economy.nev_model`, placeholder costs): one compute
cluster earns far more over the match than it costs, and waiting a few hundred ticks
to raise launch success from 70% to 90% is worth more than the revenue lost by waiting.
The dollar inputs are placeholders until we read the catalog.

## 5. Data feeds

| Feed | Cost | Use |
|---|---|---|
| `WS /ws/company/stream` | $0 | Everything ongoing. Server keeps 16 ticks only, so `economy/recorder.py` saves every packet to `data/stream.jsonl`. |
| `telemetry_pulse` (each tick) | $0 | cash, credit_debt, power and compute revenue, assembly health |
| `order_fill` | $0 | our orderbook trades |
| `event` | $0 | contract settlement, RFP awards, faults |
| `GET /v1/company/whoami` | $0 | cash, NEV, home spaceport |
| `GET /v1/catalog` | $0 | spot prices, build costs, spaceport multipliers |
| `GET /v1/market/macro`, `/v1/market/orderbook`, `/v1/rfps`, `/v1/leaderboard` | $0 | demand curves, prices, open RFPs, rankings |
| `GET /v1/company/telemetry` | metered | one compact pull for the starting snapshot, then never in a loop |

Not running yet: the recorder and snapshot need `SR_SERVER_URL` and `SR_TOKEN`.

## 6. Top three open questions, with answers so far

1. **Is the $1.0M credit line inside the $4M or on top of it?** The quickstart says
   starting cash "includes" the credit line. If inside, real equity is $3M. The first
   `whoami` answers it: compare `cash_usd`, `net_economic_value`, and `credit_debt`.
   **Answer: the $1M is not included.** The $4M is all ours and the credit line sits on top of it.
2. **How are assets appraised?** Build cost, market value, or something else, and do
   the starter rocket and home pad count? NEV minus cash at tick 0 tells us.
   **Answer: NEV at tick 0 is $4M.** That equals starting cash, so the starter rocket
   and home pad add nothing **[I]**. How built assets are appraised is still unknown.
3. **How fast do ticks run in real time, and how many will there be before judging?**
   This sets how many ticks any revenue source can earn, and what debt costs.
   **Answer: I don't know the rate, but ticks run very fast.** The number of ticks
   before judging is still unknown.

## What I need from you

- Tell me before any action that spends more than a test-stand run, so I can run it through the model.
- If you run the ingestor, point me at the database and I will drop my recorder.
