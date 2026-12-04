"""Live API smoke check: fetches lots for one item id and prints HTTP status + top 2 lots."""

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
        lots = await client.get_lots(item_id, limit=5)
        print(f"OK item={item_id} region={s.region} total_lots={len(lots)} top2={lots[:2]}")
    return 0


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "y5vw"
    raise SystemExit(asyncio.run(_run(target)))
