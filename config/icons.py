"""Single source of truth for EXBO artefact icon categories, paths, and URL normalization (F-15)."""

from __future__ import annotations

import contextlib
import functools
import json
import re
from pathlib import Path

EXBO_REPO = "EXBO-Studio/stalzone-database"
EXBO_REF = "main"
ICONS_DIR = "global/icons"
EXBO_ICONS_BASE = f"https://raw.githubusercontent.com/{EXBO_REPO}/{EXBO_REF}/{ICONS_DIR}"
_LEGACY_ICON_PREFIX = "ru/icons/"

ARTEFACT_SUBCATEGORIES: tuple[str, ...] = (
    "biochemical",
    "electrophysical",
    "gravity",
    "other_arts",
    "thermal",
)
ARTEFACT_ICON_PREFIX = "artefact"
ARTEFACT_ICON_DIR = f"{ICONS_DIR}/{ARTEFACT_ICON_PREFIX}"
ARTEFACT_ICONS_RAW_BASE = (
    f"https://raw.githubusercontent.com/{EXBO_REPO}/{EXBO_REF}/{ARTEFACT_ICON_DIR}"
)
DEFAULT_ICON_CATEGORY = "other_arts"


@functools.lru_cache(maxsize=1)
def _icon_category_map() -> dict[str, str]:
    path = Path(__file__).resolve().parent / "icon_categories.json"
    with contextlib.suppress(OSError, ValueError):
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k).lower(): str(v) for k, v in data.items()}
    return {}


def icon_category_for_id(item_id: str) -> str:
    lowered = str(item_id or "").strip().lower()
    return _icon_category_map().get(lowered, DEFAULT_ICON_CATEGORY)


def _normalize_icon_prefix(path: str) -> str:
    text = str(path or "").strip().lstrip("/")
    if text.startswith(_LEGACY_ICON_PREFIX):
        text = f"{ICONS_DIR}/{text[len(_LEGACY_ICON_PREFIX):]}"
    elif text == "ru/icons":
        text = ICONS_DIR
    return text


def icon_path_for(item_id: str, category_path: str = "") -> str:
    cat = _normalize_icon_prefix(category_path)
    if cat.startswith(f"{ICONS_DIR}/"):
        cat = cat[len(ICONS_DIR) + 1 :]
    return f"{ICONS_DIR}/{cat}/{item_id}.png" if cat else f"{ICONS_DIR}/{item_id}.png"


def icon_url_for(item_id: str, category_path: str = "") -> str:
    return f"https://raw.githubusercontent.com/{EXBO_REPO}/{EXBO_REF}/{icon_path_for(item_id, category_path)}"


def artifact_icon_path(item_id: str, sub_category: str) -> str:
    return f"{ARTEFACT_ICON_DIR}/{sub_category}/{item_id}.png"


def artifact_icon_url(item_id: str, sub_category: str) -> str:
    sub = str(sub_category or "").strip().lower()
    if sub not in ARTEFACT_SUBCATEGORIES:
        sub = DEFAULT_ICON_CATEGORY
    return f"{ARTEFACT_ICONS_RAW_BASE}/{sub}/{item_id}.png"


def resolve_artifact_icon_path(item_id: str, tree_paths: list[str] | set[str] | None = None) -> str:
    suffix = f"/{item_id}.png"
    prefix = f"{ARTEFACT_ICON_DIR}/"
    tree_set = set(map(str, tree_paths)) if tree_paths else set()
    for path in tree_paths or []:
        text = str(path)
        if text.startswith(prefix) and text.endswith(suffix):
            middle = text[len(prefix) : -len(suffix)]
            if middle and "/" not in middle:
                return text
    for sub in ARTEFACT_SUBCATEGORIES:
        candidate = f"{prefix}{sub}{suffix}"
        if not tree_paths or candidate in tree_set:
            return candidate
    return artifact_icon_path(item_id, ARTEFACT_SUBCATEGORIES[0])


def normalize_icon_url(url: str | None, item_id: str = "") -> str:
    if not url:
        return ""
    text = str(url)
    match = re.search(r"/icons/(?P<cat>.+?)/(?P<fid>[^/]+)\.png", text)
    if match:
        cat = match.group("cat")
        if cat.strip("/").lower() == "amulet":
            fid_low = match.group("fid").lower()
            return artifact_icon_url(fid_low, icon_category_for_id(fid_low))
    if match and item_id:
        url = icon_url_for(item_id, cat)
        fid = match.group("fid")
        if fid.lower() == str(item_id).lower() and fid != item_id:
            url = url.replace(f"/{item_id}.png", f"/{fid}.png")
        return url
    rel = _normalize_icon_prefix(text) if not text.startswith("http") else text
    if not text.startswith("http"):
        return f"https://raw.githubusercontent.com/{EXBO_REPO}/{EXBO_REF}/{rel.lstrip('/')}"
    return text.replace("/ru/icons/", "/global/icons/")
