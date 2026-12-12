# Launching a Starter Lifter to orbit

One command, or one GitHub button. Both run `scripts/launch.py` (code: `ground-segment/ground_segment/launch.py`).
**Dry run is the default.** Nothing is sent unless you add `--go` (or tick the live options in GitHub).

## What it does

1. Picks the HITL-qualified ascent by payload and checks its hash:
   `0` t → `ascent_starter_0t.py` (`b62521931af0`), `10` t → `ascent_starter_10t.py` (`6b0e39ecdbef`).
2. Checks the site-autonomy (FDIR) program `astrokit/flight_sw/site_fdir_orbital.py` against its qualified hash `ad14d67d30fd` (4/4 on the autonomy stand, #45). **It refuses to launch
   without it.** The first live orbit was lost 4 minutes in because nothing kept the vehicle alive (#24, #45).
3. Computes fuel from the tanks (S1 methalox 410 t + S2 hydrolox 110 t, 520 t cap), buys it, and refuels. It skips both if
   the vehicle is already full.
4. Uploads and binds the FDIR, then uploads and binds the ascent.
5. Waits for weather: **clear only, lightning < 15 %, shear < 30 m/s, never `weather_override`** (Dan's rule).
6. Launches to `leo_equatorial` at azimuth 87.5° and waits for the flight result.

It only calls free endpoints (`whoami`, `stream`) plus the actions it sends. It never calls the metered `/state` or `/telemetry`.

## On your laptop

```bash
git pull
pip install "httpx>=0.27,<1"              # once
export SPACERACE_API_TOKEN=sr-...           # the team token (never commit it)
python3 scripts/launch.py --assembly asm-38246 --payload 0         # dry run: checklist + plan
python3 scripts/launch.py --assembly asm-38246 --payload 0 --go    # live: type LAUNCH when asked
```

## From GitHub (no laptop setup)

Actions → **Launch** → *Run workflow*. Fill in the assembly and payload. For a live run, untick *dry run* and type `LAUNCH` in
*confirm*. The live job runs in the `launch` environment, so a reviewer approves it before anything is sent.
One-time setup: add the repo secret `SPACERACE_API_TOKEN`, and add a required reviewer under Settings → Environments → `launch`.

## Stop messages

| Message | Meaning / what to do |
|---|---|
| `FDIR program not found` / `not in QUALIFIED_FDIR` | The FDIR file is missing or changed. The qualified one is `site_fdir_orbital.py` `ad14d67d30fd` (#45, 4/4 on the autonomy stand). Pull main; only pass `--fdir-sha` for a deliberate hand assertion. |
| `refused: ascent sha12 ... not HITL-qualified` | The ascent file changed since qualification. Don't fly it. |
| `is not in recent telemetry` | Wrong assembly id, or it isn't on the pad. Check the dashboard Fleet panel. |
| `partly fueled` | Per-propellant levels aren't visible for free. Top it up by hand or ask the team. |
| `HOLD: ...` (while waiting) | Weather isn't good enough yet. It keeps polling for `--wait-weather` minutes (default 30). |
| `weather never cleared` | Re-run later. Finished steps are kept. |
| `... was refused by the server: ...` | That action failed (cash, capacity...). Fix the cause and re-run; that step gets a new key automatically. |
| `no receipt ... within` | The action may have run. Check `/events`, then re-run: same keys, so the server won't double-execute. |
| `already ran in an earlier attempt ... can't be proven` | Re-run without the resume file and the old receipt has left the 16-tick window. Check `/events` and continue by hand. |
| `flight ... ended 'X'` | The launch happened and failed. Read the diagnostic and don't re-run blindly. |

## Resume

Progress is saved in `~/.buttonsmissing/launch-<assembly>.json` (the GitHub job caches it between runs). Re-running the same
command skips finished steps. Idempotency keys are deterministic, so a retried POST never executes twice.

## Mission-engine path (#6 gate)

The same spec runs through the ground segment's durable mission engine:
`python -m ground_segment.orbit_mission --assembly asm-38246 --ascent astrokit/flight_sw/ascent_starter_0t.py --fdir ... --fdir-sha ...`
(dry run; add `--post http://<ground-segment>` to hand it to `POST /missions`).
