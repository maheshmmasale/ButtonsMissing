# Launching a Starter Lifter to orbit

One command: `scripts/launch.py` (code: `ground-segment/ground_segment/launch.py`).
**Dry run is the default.** Nothing is sent unless you add `--go`.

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

The target, azimuth and qualified ascents depend on the token's home spaceport (`SITES` in `launch.py`):

| Home spaceport | Target | Azimuth | Qualified from that pad | Writer lease |
|---|---|---|---|---|
| `earth_pacific_sea_alpha` (team) | `leo_equatorial` | 87.5° | 0 t `b62521931af0`, 10 t `6b0e39ecdbef` | team PostgreSQL lease required |
| `earth_sardinia` | `leo_return` | 53.72° | 0 t `7ce7f324245b` only | none (another company) |

An ascent qualified from one pad is not qualified from another: the rotational assist differs with latitude.

It only calls free endpoints (`whoami`, `stream`) plus the actions it sends. It never calls the metered `/state` or `/telemetry`.

## On your laptop

```bash
git pull
pip install "httpx>=0.27,<1"              # once
export SPACERACE_API_TOKEN=sr-...           # the team token (never commit it)
python3 scripts/launch.py --assembly asm-38246 --payload 0         # dry run: checklist + plan
python3 scripts/launch.py --assembly asm-38246 --payload 0 --go    # live: type LAUNCH when asked
```

## Stop messages

| Message | Meaning / what to do |
|---|---|
| `FDIR program not found` / `not in QUALIFIED_FDIR` / `not autonomy-stand qualified` | The FDIR file is missing or changed. The qualified one is `site_fdir_orbital.py` `ad14d67d30fd` (#45, 4/4 on the autonomy stand). Pull main. Flying any other FDIR needs both `--fdir-sha` and `--allow-unqualified-fdir` (loud warning). |
| `refused: ascent sha12 ... not HITL-qualified` | The ascent file changed since qualification. Don't fly it. |
| `is not in recent telemetry` | Wrong assembly id, or it isn't on the pad. Check the dashboard Fleet panel. |
| `partly fueled` | Per-propellant levels aren't visible for free. Top it up by hand or ask the team. |
| `HOLD: ...` (while waiting) | Weather isn't good enough yet. It keeps polling for `--wait-weather` minutes (default 30). |
| `weather never cleared` | Re-run later. Finished steps are kept. |
| `... was refused by the server: ...` | That action failed (cash, capacity...) and the refusal names this step. Nothing executed. Fix the cause and re-run; that step gets a new key automatically. |
| `a refusal appeared right after X that doesn't name this step` | Possibly another writer's refusal. Check `/events`. If it was yours, re-run with `--retry-step X`; otherwise re-run as is. |
| `weather data is stale` | The server tick hasn't advanced for 30 s. Wait, or check the server status. |
| `is not ready: node=... in_transit=... health=...` | The vehicle isn't idle and healthy on `earth_pacific_sea_alpha`. |
| `home spaceport is ...; no launch profile` | Wrong token, or a pad with no entry in `SITES` yet. |
| `no receipt ... within` | The action may have run. Check `/events`, then re-run: same keys, so the server won't double-execute. |
| `already ran in an earlier attempt ... can't be proven` | Re-run without the resume file and the old receipt has left the 16-tick window. Check `/events`; if it really failed, `--retry-step NAME`. |
| `flight ... ended 'X'` | The launch happened and failed. Read the diagnostic and don't re-run blindly. |

## Resume and flags

- `--skip-buy`: the propellant is already in node inventory (e.g. bought in an earlier run on another machine). Refuels without buying.
- `--retry-step NAME`: deliberately retry one step under a new key, only after you've confirmed it did not execute.


Progress is saved in `~/.buttonsmissing/launch-<assembly>.json`. Re-running the same
command skips finished steps. Steps are keyed by their exact contents, so a changed FDIR or ascent file is uploaded again. Idempotency keys are deterministic, so a retried POST never executes twice.

## Mission-engine path (#6 gate)

The same spec runs through the ground segment's durable mission engine:
`python -m ground_segment.orbit_mission --assembly asm-38246 --ascent astrokit/flight_sw/ascent_starter_0t.py --fdir ... --fdir-sha ...`
(dry run; add `--post http://<ground-segment>` to hand it to `POST /missions`).
