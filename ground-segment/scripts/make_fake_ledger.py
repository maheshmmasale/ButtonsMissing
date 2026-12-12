"""Create a fake ledger for offline /status development: python scripts/make_fake_ledger.py ./data/fake.db"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ground_segment.db import GroundStore  # noqa: E402
from ground_segment.fake_ledger import fill_fake_ledger  # noqa: E402

if __name__ == "__main__":
    path = sys.argv[1] if len(sys.argv) > 1 else "./data/fake.db"
    store = GroundStore(db_path=path)
    fill_fake_ledger(store)
    store.close()
    print(f"fake ledger written to {path}")
