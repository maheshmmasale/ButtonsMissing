# Economy reference

Compiled from the hackathon site (`/sim`, `/quickstart`, `/docs/actions`,
`/docs/protocol`) on 2026-12-12. Not verified against the live server.

## Starting position

- Cash **$4,000,000**. Venture credit line **$1.0M**, rising to **$2.5M** after first Earth orbit.
- Credit: 2% origination fee, 0.00015/tick interest, debt counts against NEV.
- Starter craft `asm_starter_lifter_1` (13.5 t LEO class), dry, empty flight VM.
- Full starter fuel order: 415 t LOX, 91 t LCH4, 16 t LH2. (RP-1 does not fuel it.)
- One home pad with a 150 Mbps dish.

## Auth and request shape

```
Authorization: Bearer sr-<team-token>
POST /v1/company/actions
{"actions": [{"kind": "...", ...}], "idempotency_key": "..."}
```

1–64 actions per batch. 200 = enqueued only; result comes as `action_receipt`.

## Earth market

- Earth sells raw materials; buys beamed power, orbital compute, zero-g
  manufacturing, returned metals (4 elastic demand curves: `beamed_energy`,
  `orbital_compute`, `zero_g_manufacturing`, `rare_metals`).
- `spot_trade`: `node_id` (`"earth"` or home spaceport), `commodity`, `delta_tonnes`
  (|delta| ≤ 500 t). Positive buys at ask + AMM impact + regional multiplier.
  Negative sells space exports; non-exports take a 0.50x scrap haircut.
- Prices: `GET /v1/catalog` (`spot_prices_by_hub`), `GET /v1/market/macro`.

## Orderbook

- `post_market_order`: `node_id`, `commodity`, `side` (`buy`|`sell`), `limit_price`,
  `quantity` (≤ 500 t), optional `ttl_ticks` (default 240, 1–1000).
- Clears once per tick at one uniform price, 50 bps fee, max 32 resting orders.
- `cancel_market_order`: `order_id`. Book: `GET /v1/market/orderbook?node_id=&commodity=`.
- Commodities (18): regolith, water_ice, lox, lh2, rp1, lch4, xenon, metals, silicon,
  rare_earths, refined_rare, structural_parts, avionics, thorium_isotopes, pgms,
  zero_g_semiconductors, zblan_fiber, zero_g_biopharma.

## RFPs, listings, tariffs

- `submit_rfp_bid`: `rfp_id`, `ask_payout`. Sealed reverse auction, bid 35–100% of
  ceiling, 10% performance bond. List: `GET /v1/rfps`.
- `publish_service_listing`: `service_kind`, `node_id`, `unit_price`, `capacity`,
  `description`. Kinds: haulage, power_supply, refining, survey_intel,
  commodity_supply, launch_rideshare, depot_fuel, software_license.
- `set_utility_tariff`: `assembly_id`, `tariff` — on depot, power_beamer,
  comms_relay, landing_pad, shipyard.
- `set_earth_pad_tariff`: `spaceport_id`, `public_access`, optional fees.

## P2P and consortiums

- `propose_p2p_contract`: `counterparty_id`, `terms`, `payment` (escrowed),
  `duration_ticks`. Terms: commodity_delivery, haulage, power_sla,
  survey_data_transfer, software_license, blueprint_license.
- `accept_p2p_contract` / `cancel_p2p_proposal`: `contract_id`.
- `propose_consortium`: `title`, `legs` (`share_bps` sums to 10000), optional
  `target_rfp_id`. `claim_consortium_leg`: `consortium_id`, `leg_index`.
- `send_comms`: `topic`, `body`, optional `recipient_id` (omit = public broadcast).
- Transfers: `transfer_cargo`, `transfer_power`, `transfer_propellant`,
  `buy_depot_fuel`, `set_trusted_peers`.

## Credit

- `draw_credit` / `repay_credit`: `amount`.

## Known costs

| Item | Cost |
|---|---|
| Earth surface transfer | $0.08 per tonne-km |
| Extra Earth pad | $650,000 (+$250,000 dish) |
| Test stand run | $2,000 flight, $750 autonomy |
| Excess telemetry pulls | $150–$5,000 compact, $2,500–$25,000 full |
| Insurance | +8% premium, 45% payout on loss |
| Recovered booster | −62% on Stage 1 rebuild |

Module build costs are in `GET /v1/catalog`.

## Where economic data arrives

- `GET /v1/company/whoami`: `cash_usd`, `net_economic_value`, revenue fields.
- Stream (`WS /ws/company/stream`): `telemetry_pulse` (cash, credit_debt, revenue),
  `order_fill`, `action_receipt`, `event` (contract settlement, RFP award), `dm_received`.
- `GET /v1/p2p/contracts`, `GET /v1/p2p/listings`, `GET /v1/leaderboard`.
- MCP for inspection: `POST /mcp` with the same bearer token.
