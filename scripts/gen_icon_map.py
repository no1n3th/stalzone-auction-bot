"""Generate config/icon_categories.json from config/artifacts.yaml."""

from __future__ import annotations

import json
from pathlib import Path

import yaml


def build_icon_map(yaml_path: Path) -> dict[str, str]:
    doc = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
    out: dict[str, str] = {}
    for entry in doc.get("artifacts", []) or []:
        iid = str(entry.get("item_id") or "").strip().lower()
        cat = str(entry.get("icon_category") or "").strip()
        if iid and cat:
            out[iid] = cat
    return dict(sorted(out.items()))


def main() -> None:
    root = Path(__file__).resolve().parent.parent
    mapping = build_icon_map(root / "config" / "artifacts.yaml")
    dest = root / "config" / "icon_categories.json"
    dest.write_text(
        json.dumps(mapping, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    print(f"Wrote {len(mapping)} entries to {dest}")


if __name__ == "__main__":
    main()
