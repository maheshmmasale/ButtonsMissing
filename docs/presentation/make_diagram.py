"""Regenerate: python3 make_diagram.py -> architecture-org.png"""
from pathlib import Path
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch

OUT = Path(__file__).with_name("architecture-org.png")
fig, ax = plt.subplots(figsize=(16, 10), dpi=100)
fig.patch.set_facecolor("white")
ax.set_xlim(0, 160); ax.set_ylim(0, 100); ax.axis("off")
INK = "#141a2b"; BODY = "#364152"


def box(x, y, w, h, title, body, color, ts=11, bs=9, edge=INK, ls="-"):
    ax.add_patch(FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0.3,rounding_size=1.4",
                                linewidth=1.5, edgecolor=edge, facecolor=color, linestyle=ls))
    if title and body:
        ax.text(x + w / 2, y + h - 2.4, title, ha="center", va="center", fontsize=ts, fontweight="bold", color=INK)
        ax.text(x + w / 2, y + (h - 4) / 2, body, ha="center", va="center", fontsize=bs, color=BODY, linespacing=1.4)
    elif title:
        ax.text(x + w / 2, y + h / 2, title, ha="center", va="center", fontsize=ts, fontweight="bold", color=INK, linespacing=1.35)
    else:
        ax.text(x + w / 2, y + h / 2, body, ha="center", va="center", fontsize=bs, color=BODY, linespacing=1.4)


def arrow(x1, y1, x2, y2, style="-|>", ls="-", color=INK):
    ax.annotate("", xy=(x2, y2), xytext=(x1, y1),
                arrowprops=dict(arrowstyle=style, lw=1.7, color=color, linestyle=ls, shrinkA=1, shrinkB=1))


def label(x, y, s, ha="center", size=9):
    ax.text(x, y, s, fontsize=size, fontweight="bold", color=INK, ha=ha, va="center", linespacing=1.3)


ax.text(80, 96.5, "ButtonsMissing: an autonomous space company run as an org", ha="center", fontsize=21, fontweight="bold", color=INK)

# Left column
box(2, 68, 40, 20, "Space Race game server", "shared simulation\n1 tick = 2.5 s", "#dbeafe", 12, 10)
box(2, 22, 40, 32, "Ground segment (Azure)",
    "stream ingestor\nPostgres ledger\n1 s control loop\nsingle-writer gate\nkill switch", "#dcfce7", 12, 10)
arrow(8, 67.5, 8, 54.5)
label(9.5, 64, "stream packets", ha="left")
arrow(36, 54.5, 36, 67.5)
label(34.5, 58, "actions\n(only the gate writes)", ha="right")

# Centre: org loop
ax.add_patch(FancyBboxPatch((48, 18), 68, 72, boxstyle="round,pad=0.3,rounding_size=2",
                            linewidth=1.8, edgecolor="#d97706", facecolor="#fffbeb"))
ax.text(82, 87, "Org loop (Azure app bm-org)", ha="center", va="center", fontsize=13, fontweight="bold", color="#92400e")
box(50, 74, 64, 9, "5 s pulse (deterministic, no model calls)", "KPIs, deadlines, alarms", "#fef3c7", 10.5, 9.5)
box(70, 62, 24, 7, "CEO: goals, budgets", None, "#fde68a", 10)
arrow(82, 73.8, 82, 69.5)
vps = ["Launch &\nFlight", "Orbital\nAssets", "Markets &\nSales", "CFO", "Infra &\nPlatform Eng", "New\nVentures"]
for i, v in enumerate(vps):
    box(50 + i * 10.7, 47, 10.2, 8, v, None, "#fef9c3", 7.8)
arrow(82, 61.8, 82, 57)
ax.plot([55, 109], [57, 57], color=INK, lw=1.4)
for i in range(6):
    arrow(55 + i * 10.7, 57, 55 + i * 10.7, 55.2)
box(50, 38, 64, 7, None, "Need-to-know messaging: goals down, reports up,\ntyped service requests sideways", "#ffffff", bs=9.2)
box(50, 28.5, 64, 7.5, None, "CFO scores every proposal:\nΔNEV = P·V − (1−P)·loss − cost + earnings to match end", "#ffffff", bs=9.2)
box(50, 20, 64, 6.5, None, "Approvals: VP / VP + CFO / Investment Committee", "#ffffff", bs=9.2)

# Right column
box(124, 68, 34, 20, "Portal (read-only)", "org chart, decisions,\nfeed, capabilities", "#ede9fe", 11.5, 9.8)
box(124, 44, 34, 18, "Board guidance", "owner memos to CEO\nor a VP", "#fce7f3", 11.5, 9.8)
box(124, 20, 34, 20, "Autonomy switch", "spend budget\n+ $1.0M reserve", "#fee2e2", 11.5, 9.8)
arrow(116.5, 78, 123.5, 78)
arrow(123.5, 53, 116.5, 53)
arrow(123.5, 30, 116.5, 30)

# Bottom
box(48, 3.5, 68, 10, "Launch driver", "approved decision → preflight → team's tested mission (prep, then payload)\n→ step approvals", "#e0f2fe", 11, 9.2)
arrow(82, 17.8, 82, 13.8)
ax.plot([47.5, 22], [8.5, 8.5], color=INK, lw=1.7)
arrow(22, 8.5, 22, 21.6)
label(20.5, 14.5, "POST /missions\n(through the gate)", ha="right")
box(124, 3.5, 34, 10, "Claude reviews (optional)", "one shared cached prefix\nfor every agent", "#f1f5f9", 10, 9, ls="--")
arrow(124, 8.5, 116.5, 20.5, ls="--", color="#64748b")

ax.text(80, 0.7, "Code flies. Agents decide. One writer acts. The reserve is never spent.", ha="center", va="center",
        fontsize=12.5, fontweight="bold", color="#5b2a86")
fig.savefig(OUT, dpi=100, facecolor="white", bbox_inches=None)
print(OUT)
