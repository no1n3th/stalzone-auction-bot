"""Freeze golden inputs and exact expected outputs for _robust_avg (DB-19 / G5-6)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from database.repositories.history import _robust_avg  # noqa: E402

INPUTS: list[tuple[list[float], list[int] | None]] = [
    ([], None),
    ([100.0], None),
    ([100.0], [5]),
    ([100.0, 200.0], None),
    ([100.0, 140.0], None),
    ([100.0, 900.0], None),
    ([10.0, 100.0], None),
    ([100.0, 110.0, 120.0], None),
    ([100.0, 120.0, 900.0], None),
    ([5.0, 100.0, 120.0], None),
    ([100.0, 100.0, 100.0], None),
    ([100.0, 100.0, 100.0, 100.0], None),
    ([100.0, 102.0, 98.0, 101.0], None),
    ([100.0, 105.0, 98.0, 102.0, 50_000_000.0], None),
    ([1.0, 100_000.0, 105_000.0, 98_000.0, 102_000.0], None),
    ([100.0, 200.0, 105.0, 95.0], [3, 1, 1, 1]),
    ([100.0, 100.0, 100.0, 200.0], [1, 1, 1, 1]),
    ([100.0, 110.0, 120.0, 130.0, 140.0], None),
    ([100.0, 110.0, 120.0, 130.0, 140.0], [1, 2, 3, 2, 1]),
    ([50.0, 50.0, 50.0, 50.0, 50.0, 50.0], [0, 0, 0, 0, 0, 0]),
    ([10.0, 20.0, 30.0, 40.0], None),
    ([10.0, 20.0, 30.0, 40.0, 50.0], None),
    ([1000.0, 1010.0, 1020.0, 1030.0, 5000.0], None),
    ([200.0, 1000.0, 1010.0, 1020.0, 1030.0], None),
    ([100.0, 100.0, 101.0, 101.0], None),
    ([100.0, 100.0, 100.0, 100.0, 100.0], [10, 1, 1, 1, 1]),
    ([100.0, 120.0, 140.0, 160.0], [1, 1, 1, 1]),
    ([100.0, 120.0, 140.0, 160.0], [4, 1, 1, 1]),
    ([10.0, 10.0, 10.0, 10.0, 10.0], None),
    ([100.0, 250.0, 100.0, 100.0], None),
    ([25.0, 100.0, 100.0, 100.0], None),
]


def main() -> None:
    out_path = ROOT / "tests" / "golden" / "robust_avg.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    records = [
        {"prices": prices, "amounts": amounts, "expected": _robust_avg(prices, amounts)}
        for prices, amounts in INPUTS
    ]
    out_path.write_text(
        json.dumps(records, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    print(f"Froze {len(records)} golden cases -> {out_path}")


if __name__ == "__main__":
    main()
