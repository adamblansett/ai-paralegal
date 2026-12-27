#!/usr/bin/env python3
"""Root-level CLI wrapper for seeding the AI Paralegal deterministic demo dataset.

Usage:
    python scripts/seed_demo.py --init-db --json
"""

from __future__ import annotations

import sys
from pathlib import Path

_BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from app.scripts.seed_demo import main, seed_demo_data  # noqa: E402

__all__ = ["main", "seed_demo_data"]


if __name__ == "__main__":
    raise SystemExit(main())
