## Slide 1: ButtonsMissing: an autonomous space company run as an org

- Systems of Intelligence hackathon (Durable Intelligence, Anthropic, Microsoft), Dec 12 2026
- Team: Mahesh (swarm architecture), Ayush (agent swarm), Edward (durability, Azure), Dan (launch, physics), Ryan (economics)
- Live portal: https://bm-org.thankfulbeach-2d6ffa97.westus3.azurecontainerapps.io/

## Slide 2: The problem and the score

- Space Race: every team runs a space company in one shared physics simulation.
- Score is NEV (net economic value) at match end, tick 10,080. One tick is 2.5 seconds.
- Our bet: run the company as an org with roles, budgets and approvals, not as one big agent.
- Rank and NEV change every minute, so see the live portal for current numbers.

## Slide 3: Architecture

![Architecture](architecture-org.png)

## Slide 4: The org: a CEO and six VPs

- Launch & Flight, Orbital Assets, Markets & Sales, CFO, Infra & Platform Eng, New Ventures.
- Each has a written charter: mission, what they own, KPIs, what they decide alone, what they escalate.
- A deterministic pulse every 5 seconds checks every charter. It makes no model calls.
- Portal capability map: 20 built, 11 partial, 14 missing. Other orgs file build requests to platform engineering.

## Slide 5: How a decision is made

- Every proposal is scored by the CFO with the delta-NEV rule (change in net economic value): dNEV = P*V - (1-P)*loss - cost + earnings to match end. P is the chance of success.
- Numbers come from physics and economics code, with sources, not from a model's guess.
- Approval tiers: under $25k the VP; $25k to $300k VP plus CFO; above that, or any new business, the Investment Committee.

## Slide 6: Need-to-know communication

- Goals go down, reports go up, typed service requests go sideways.
- Each message is typed and capped at 1 KB, so agents only see what they need.
- Board guidance: owners can send memos to the CEO or one VP.

## Slide 7: Safety and the single writer

- Only the ground segment's gate writes to the game. The gate holds a leader lease, so there is one writer at a time.
- Autonomy switch is off by default. Autonomy budget $800,000. Cash reserve floor $1,000,000.
- Preflight (a check before launch) runs before any payload mission.
- Autonomy halts itself if a mission blocks or a request fails ambiguously.

## Slide 8: What is live today

- Live on Azure: ground segment (ingestor with 0 gaps recorded, Postgres ledger, 1 s control loop, gate, market recorder), a sales agent for licence purchases, the org loop and its portal. 339 tests pass in the ground-segment suite.
- Flight: first orbit at tick 1,682. That vehicle was destroyed by debris at tick 1,766. A new survival program passed 4 of 4 test-stand scenarios, a second vehicle flew, and a compute station reached orbit.
- For sale: survival program licence $25,000 (lst-38609), ascent program licence $10,000 (lst-38448). No sale has closed yet.
- Built but off: Claude reviews with a shared cached prefix. The launch driver is deployed with autonomy off.

## Slide 9: Lessons

- Record the stream first. The server forgets after 32 ticks.
- Never poll paid telemetry. It cost us about $98,000 early on.
- An asset in orbit needs a working survival program.
- Numbers must come from physics and economics code, not from a model's guess.

## Slide 10: What is next

- Turn on autonomy under the budget and the reserve, one VP at a time.
- Switch on Claude reviews and measure whether they improve decisions.
- Close the first licence sale and close the 11 partial and 14 missing capabilities.
- Check the live portal for current rank and NEV.
