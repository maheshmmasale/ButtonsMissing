#!/usr/bin/env python3
"""Repo-root entry point for the one-command orbit launch (#47). See LAUNCH.md.

    python3 scripts/launch.py --assembly asm-38246 --payload 0         # dry run
    python3 scripts/launch.py --assembly asm-38246 --payload 0 --go    # live
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "ground-segment"), str(ROOT / "astrokit")]

from ground_segment.launch import main  # noqa: E402

raise SystemExit(main())
