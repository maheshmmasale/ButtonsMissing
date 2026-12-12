"""Regenerate: python3 plan/diagrams/make_architecture_2.py  -> architecture-2-two-speed-blackboard.png"""
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch

OUT = Path(__file__).with_name("architecture-2-two-speed-blackboard.png")
fig, ax = plt.subplots(figsize=(16, 11.5), dpi=100)
ax.set_xlim(-2, 160); ax.set_ylim(0, 115); ax.axis("off")
INK = "#141a2b"


def box(x, y, w, h, title, body, color, owner=None, title_size=13):
    ax.add_patch(FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0.4,rounding_size=1.6",
                                linewidth=1.6, edgecolor=INK, facecolor=color))
    ax.text(x + w / 2, y + h - 3.2, title, ha="center", va="center", fontsize=title_size, fontweight="bold", color=INK)
    ax.text(x + w / 2, y + (h - 5) / 2, body, ha="center", va="center", fontsize=9.6, color="#364152", linespacing=1.45)
    if owner:
        ax.text(x + w - 1.2, y + 1.0, owner, ha="right", va="bottom", fontsize=8.5, fontweight="bold", color="#5b2a86")


def arrow(x1, y1, x2, y2, label=None, lx=0, ly=0, style="-|>", ls="-", color=INK):
    ax.annotate("", xy=(x2, y2), xytext=(x1, y1),
                arrowprops=dict(arrowstyle=style, lw=1.7, color=color, linestyle=ls, shrinkA=2, shrinkB=2))
    if label:
        ax.text((x1 + x2) / 2 + lx, (y1 + y2) / 2 + ly, label, fontsize=9, fontweight="bold", color=INK, ha="center")


ax.text(80, 111, "Architecture 2: Two-Speed Blackboard Swarm", ha="center", fontsize=21, fontweight="bold", color=INK)
ax.text(80, 106.8, "evolves Architecture 1 (Supervisor + Specialists): adds a 1 s deterministic core, deterministic event routing, "
        "typed proposals, truth engines, and a qualification pipeline", ha="center", fontsize=10.5, color="#4a5568")

# Row 1: sim -> ingest -> blackboard
box(3, 84, 34, 18, "MATCH SERVER", "1 tick / 2.5 s · shared J2000 world\nWS stream (16-tick ring)\nREST actions · HITL stands\ncatalog · markets · RFPs", "#dbeafe")
box(45, 84, 34, 18, "INGESTOR", "WS ticket · (epoch, seq) cursor\nbackfill on lag · epoch reset\nall 9 packet kinds\n+ shadow ingestor (laptop)", "#dcfce7", "P2")
box(87, 84, 70, 18, "LEDGER + BLACKBOARD  (SQLite WAL)", "packets & projections: telemetry · flights · receipts · scans · fills · events\n"
    "missions · proposals · verdicts · intents · directives · lessons · qualification runs\nsource of truth: \"16-tick problem solved\"", "#ecfdf5", "P2")
arrow(37, 93, 45, 93, "packets", ly=1.4)
arrow(79, 93, 87, 93)

# Row 2: fast loop (left) and slow loop (right)
ax.add_patch(FancyBboxPatch((2, 44), 62, 35, boxstyle="round,pad=0.4,rounding_size=2", linewidth=1.3,
                            edgecolor="#94a3b8", facecolor="#f8fafc", linestyle="--"))
ax.text(4, 76.5, "FAST LOOP  ·  1 s  ·  deterministic, no LLM", fontsize=11, fontweight="bold", color="#334155")
box(5, 58, 27, 15, "MISSION ENGINE", "durable state machines\nadvance ONLY on stream\nevidence (receipt, flight)", "#e0f2fe", "P2")
box(35, 58, 26, 15, "1 s DAEMON", "weather holds · refuel\nlaunch windows · re-quotes\nwatchdogs · DSN guard", "#e0f2fe", "P2")
box(5, 45.5, 56, 10.5, "PLAYBOOKS", "first_orbit · refuel/relaunch · booster_recovery\nkit_deploy · cash_guard · rfp_autobid", "#f1f5f9", None, 11)

ax.add_patch(FancyBboxPatch((68, 44), 90, 35, boxstyle="round,pad=0.4,rounding_size=2", linewidth=1.3,
                            edgecolor="#d97706", facecolor="#fffbeb", linestyle="--"))
ax.text(70, 76.5, "SLOW LOOP  ·  15-180 s  ·  Claude Fable 5.2 specialists (event-driven + heartbeat)", fontsize=11,
        fontweight="bold", color="#92400e")
box(71, 62, 24, 11, "EVENT ROUTER", "crash · fault · RFP\nDM · milestone · beat", "#fef3c7", "P1", 11.5)
box(98, 62, 57, 11, "STRATEGIST (CEO)", "directives: ladder focus · budget envelopes\nrisk appetite (sets policy; does not route)", "#fde68a", "P1+P4", 11.5)
for i, (t, b, o) in enumerate([("FLIGHT ENG.", "step() code\nfix failures", "P3"), ("MISSION PLAN.", "Lambert · Δv\nvehicles", "P3"),
                               ("TRADER / BD", "RFPs · P2P\nlicensing", "P4"), ("FDIR ANALYST", "faults ·\nstep_site", "P3")]):
    box(71 + i * 21.5, 46, 19.5, 13, t, b, "#fef9c3", o, 10.5)
arrow(87 + 35, 84, 83, 73.5, "new rows → triggers", lx=-6, ly=0.5)
arrow(83, 62, 83, 59.5)
arrow(60, 84, 33, 73.5, "state", lx=-3)

# Row 3: truth engines
box(7, 22, 44, 17, "PHYSICS WORKBENCH  ($0)", "azimuth · J2000 Kepler · Lambert\n0.5 s RK4 twin · VM lint/runner\n100-seed sweeps → HITL → registry", "#ede9fe", "P3")
box(57, 22, 37, 17, "ECONOMICS ENGINE  ($0)", "NEV identity · spot/AMM cost\ndemand curves · business cases\nRFP bids · credit policy", "#fce7f3", "P4")
box(101, 22, 56, 17, "OPS / INFRA", "Azure VM / 1-replica Container App\nBlob DB backups · logs · /status\nkill switch · secrets", "#f3f4f6", "P5")
arrow(82, 46, 40, 39.5, "tool calls", ls=":", style="<|-|>", lx=4, ly=2.2)
arrow(110, 46, 80, 39.5, ls=":", style="<|-|>")

# Gate
box(18, 2, 102, 15, "SINGLE-WRITER GATE  →  DISPATCHER", "schema (deny unknown fields) · caps · idempotency key bm:{mission}:{step}:t{tick}\n"
    "safety (P3: corridor, weather, qualified program) · budget (P4: reserve, envelopes) · kill switch · human approval\n"
    "the ONLY component that writes to the sim", "#fee2e2", "P2", 13)
arrow(53, 45.5, 53, 17.5, "mission\nsteps", lx=-4, ly=8)
arrow(97, 46, 97, 17.5, "typed\nproposals", lx=0, ly=-3)
arrow(27, 22.5, 40, 17.5, "safety checks", ls=":", lx=-9, ly=-1)
arrow(75, 22.5, 70, 17.5, "budget checks", ls=":", lx=10)
ax.annotate("", xy=(3.5, 86), xytext=(18, 9), arrowprops=dict(arrowstyle="-|>", lw=2.2, color="#b91c1c",
            connectionstyle="angle,angleA=180,angleB=-90,rad=0"))
ax.text(0.6, 24, "POST /v1/company/actions → receipts return on stream", rotation=90, fontsize=9,
        fontweight="bold", color="#b91c1c", va="bottom")
ax.text(140, 9.5, "Code flies.\nLLMs strategize.\nTelemetry decides.\nOne writer acts.", ha="center", va="center",
        fontsize=13, fontweight="bold", color="#065f46", linespacing=1.4)
fig.savefig(OUT, bbox_inches="tight", facecolor="white")
print(OUT)
