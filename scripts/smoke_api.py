"""Live API smoke check: fetches lots for one item id and verifies additional.qlt/ptn."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import aiohttp  # noqa: E402

from api.client import StalzoneClient  # noqa: E402
from config.settings import get_settings  # noqa: E402


async def _run(item_id: str) -> int:
    s = get_settings()
    s.validate_api_credentials()
    async with aiohttp.ClientSession(trust_env=False) as session:
        client = StalzoneClient(s, session)
        page = await client.get_lots(item_id, limit=5)
        lots = page.lots if hasattr(page, "lots") else list(page)
        has_additional = all(
            isinstance(lot.get("additional"), dict)
            and ("qlt" in lot["additional"] or "ptn" in lot["additional"])
            for lot in lots
        )
        if lots and not has_additional:
            print(
                f"WARN item={item_id}: missing additional.qlt/ptn in {lots[:1]}",
                file=sys.stderr,
            )
            return 2
        print(
            f"OK item={item_id} region={s.region} total_lots={len(lots)} "
            f"additional_ok={has_additional} top2={lots[:2]}"
        )
    return 0


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "y5vw"
    raise SystemExit(asyncio.run(_run(target)))
