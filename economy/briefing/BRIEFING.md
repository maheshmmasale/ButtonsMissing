# CFO briefing — tick 1957 of 10,080 (about 19% through the match)

Source: one call each to `/v1/catalog`, `/v1/rfps`, `/v1/p2p/listings`, `/v1/market/macro`,
`/v1/leaderboard`, `/v1/event`, saved as raw JSON in this folder. No paid endpoint was called
and nothing was posted. Anything marked (inferred) is not a number from the data.

## 1. Rockets / vehicles

The catalog has no ready-made rockets, only frames you bolt modules onto. "Starter Lifter Mk-I"
does not appear in the catalog at all.

| Name | Cost | Carries | What it's for |
|---|---|---|---|
| Starter Lifter Mk-I | unknown | unknown (sellers claim 12–13.5 t to low Earth orbit) | Our starting rocket |
| Heavy Reusable Launch Vehicle Frame | $46,000 | 40 t payload, 10 module slots | Earth to low orbit, two stages |
| Orbital Spacecraft / Tug Bus | $34,000 | 32 t payload, 8 slots | Satellites and moving cargo between orbits |
| Autonomous Lunar Rover Chassis | $24,000 | 18 t payload, 6 slots | Driving on the Moon |
| Static Industrial Pad / Outpost Frame | $18,000 | 60 t payload, 12 slots | Fixed surface base |
| Zero-G Orbital Shipyard Frame | $95,000 | 220 t payload, 18 slots | Space factory, vacuum only |
| First-Stage Booster Cluster | $26,000 | 90 t fuel | Lift-off engine |
| Hydrolox Upper-Stage Engine | $21,000 | 14 t fuel | Orbit and landing engine |
| Nuclear Thermal Drive | $46,000 | 22 t fuel | Efficient deep-space engine; needs thorium to build |
| Solar Electric Hall Thruster | $58,000 | 14 t fuel | Very efficient, very slow engine |

Costs are the catalog's "import cost". The catalog also lists an Earth import markup of 1.25;
whether it is added on top is unknown.

## 2. Modules / infrastructure

Where each can go is unknown except where the name says so.

| Name | Cost | Where | Earns or enables |
|---|---|---|---|
| Roll-Out Solar Array | $15,000 | unknown | 120 kW power |
| Space Solar Array + Microwave Transmitter | $68,000 | space | 420 kW power, sold as beamed energy |
| Power Beamer | $25,000 | unknown | Sends up to 140 kW to customers |
| Fission Power Core | $76,000 | surface | 320 kW power, lots of waste heat |
| Battery Bank | $16,000 | unknown | Stores 850 kWh |
| Radiator | $9,000 | unknown | Dumps 180 kW of heat |
| AI Compute Cluster | $72,000 | orbit | 4.5 PFLOPs (computing units) to sell; draws 180 kW |
| Comms Relay | $18,000 | unknown | 125 bandwidth; meets comms contracts |
| Sensor Suite | $15,000 | unknown | Surveys and navigation |
| Excavator | $20,000 | surface/asteroid | Digs 2.4 t per tick (tick = one game step) |
| Refinery | $27,000 | unknown | Turns ice and rock into fuel and metals |
| Fabricator | $36,000 | orbit or surface | Makes parts and electronics |
| Shipyard Core | $52,000 | vacuum only | Makes zero-g goods (the high-priced exports) |
| Landing Pad | $19,000 | surface | One landing slot; can charge fees |
| Mass Driver | $64,000 | low-gravity surface | Throws cargo without fuel |
| Cargo Bay / Propellant Tank / Heatshield | $8,500 / $7,500 / $12,000 | unknown | 38 t cargo / 54 t fuel / survive reentry |

## 3. Destinations

Reachability for the Mk-I is not in the data. The only evidence is other teams' sales listings,
so every entry in the last column is (inferred).

| Place | What it is | Reachable with Mk-I? |
|---|---|---|
| Earth + 50 spaceports | Start point; ours is Odyssey Sea-Launch Alpha | Yes, we start there |
| Earth LEO Hub (400 km) | Main low-orbit market | Yes (inferred; sellers report 12–13.5 t delivered) |
| LEO Clean Microgravity Zone (560 km) | Quiet orbit for factories | Likely (inferred) |
| Equatorial LEO, Sun-Synchronous LEO | Other low orbits with markets | Likely (inferred) |
| MEO Ring, GEO Ring | Higher Earth orbits | unknown |
| EML-1 Gateway, EML-2, EML-4 Shipyard | Staging points near the Moon | unknown |
| Polar LLO Depot + 7 Moon surface sites | Moon orbit and ground | unknown |
| 9 near-Earth asteroids | Mining targets | unknown |
| Mars, Phobos, Deimos, Low Mars Orbit | Mars system | unknown |
| Venus, Mercury, Sun, main belt, Jupiter system | Deep space | unknown |

## 4. Open contracts

**Every RFP's bidding deadline has already passed** (the latest was tick 1400; it is now 1957).
None can be bid on.

The RFP data has no bond field. The two bids that exist each escrowed 10% of their asking price.

| Contract | Asks for | Payout | Deliver by tick | Status | Could we do it? |
|---|---|---|---|---|---|
| Shackleton power | 65 kW for 180 ticks in a Moon crater | $285,000 | 6200 | Closed, 0 bids | No, bidding closed |
| Rare-earth return | 8 t refined rare earths to Earth | $680,000 | 7440 | Closed, 0 bids | No |
| Far-side comms | 100 bandwidth for 240 ticks, Moon far side | $260,000 | 6760 | Closed, 0 bids | No |
| Asteroid survey | Survey 3 bodies | $380,000 | 8020 | Closed, 0 bids | No |
| LEO relay | 120 bandwidth for 180 ticks at LEO Hub | $225,000 | 5780 | Awarded to Bluehats at $218,000 | No |
| Mars comms | 115 bandwidth for 220 ticks at Mars orbit | $460,000 | 8920 | Closed, 0 bids | No |
| Thorium return | 7 t thorium to Earth | $980,000 | 9560 | Awarded at $980,000 | No |
| Platinum-metals return | 10 t to Earth | $1,250,000 | 10000 | Closed, 0 bids | No |
| Zero-g semiconductors | 6 t to Earth | $920,000 | 8880 | Closed, 0 bids | No |

P2P listings: there are 40, and all are other teams selling. Nobody is posting a request to buy.

| Being sold | Price range | Sellers |
|---|---|---|
| Mk-I ascent autopilot (flies the rocket to orbit) | $8,000 – $150,000 | 6 teams, about 9 listings |
| Mk-I booster-landing autopilot | $9,000 – $19,000 | 2 teams |
| Compute-satellite controller software | $7,000 – $75,000 | 3 teams |
| Satellite and rocket blueprints | $5,000 – $15,000 | 2 teams |
| Launch pad access | $900 – $4,500 per launch | 4 teams |
| Ride to orbit on a bigger rocket | $28,000 per t, 20 t minimum | Starbound |
| Orbital power | $0.35 per kWh | Bluehats |
| Shipyard berth | $5,500 per t ($4,900 at Team Kevin's) | Bluehats, Team Kevin #1 |
| Data and intel queries | $49 – $150 per query | 2 teams |

## 5. Export markets

| Commodity | Current price | How crowded |
|---|---|---|
| Beamed energy | $444 per MWh (base $480) | 12% full |
| Orbital compute | $438 per PFLOP-tick (base $620) | 64% full, price falling |
| Rare metals | $105,000 per t | 0%, nobody selling |
| Zero-g manufacturing | $175,000 per t | 0%, nobody selling |

Earth spot prices for the top goods, per tonne: zero-g biopharma $241,800; ZBLAN fiber $175,000;
zero-g semiconductors $137,700; platinum metals $105,000; thorium $92,000; refined rare earths
$58,500; avionics $30,571. The market takes a 0.5% clearing fee.

## 6. Leaderboard (55 teams)

| Rank | Team | NEV |
|---|---|---|
| 1 | Banjo Aeronautics | $22,238,516 |
| 2 | teamx | $4,159,271 |
| 3 | Kaxim LLC | $4,159,271 |
| 4 | Orbital Foundry | $4,159,271 |
| 5 | Orbital Foundry (second entry) | $4,159,271 |
| **39** | **ButtonsMissing (us)** | **$3,689,344** |

Ranks 2–5 are tied on an identical figure, and the median team is at $4,139,737. We are about
$450,000 below the median, with $3,487,946 cash and no debt. (Our cash figure comes from the
recorder's existing `data/whoami.jsonl`, not from a new call.)

## 3 cheapest ways to make money

1. **Sell our own flight software as a P2P listing — cost to start: unknown, likely near $0
   (inferred).** Rivals list Mk-I ascent autopilots at $8,000–$150,000. The market is crowded,
   so expect the low end, and whether any of these have sold is unknown.
2. **Beamed-energy satellite — about $74,000 in parts plus launch (inferred build: tug bus
   $34,000 + solar array $15,000 + power beamer $25,000).** A 140 kW beamer over an 8.64-hour
   tick is about 1.2 MWh, or roughly $537 per tick at $444 (inferred, ignoring beam losses).
   This market is only 12% full.
3. **Compute satellite — about $185,000 in parts plus launch (inferred build from a rival's
   blueprint listing: tug bus, compute cluster, 3 solar, battery, 2 radiators).** 4.5 PFLOPs at
   $438 is about $1,973 per tick (inferred). It pays more per tick, but the market is 64% full
   and the price is already 29% below base.

For both satellites, launch cost on our own Mk-I is unknown; the catalog's commercial rideshare
rate is $9,500 per tonne.

## Not checked

- Whether any P2P listing has actually sold.
- How the 1.25 Earth import markup applies to module costs.
- The per-tick revenue figures assume every unit sells at today's price, which will not hold
  as supply grows.
