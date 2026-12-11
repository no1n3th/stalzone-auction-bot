"""Artifacts machine config: pydantic-validated, hot-reloadable (mtime polling).

Liquidity tier system (5 tiers: S, A, B, C, D + fallback):

* every artifact carries an explicit ``tier`` and the tier table defines its
  poll ``weight`` (S=5 ... D=1) and base ``profit_threshold_pct`` — the
  thresholds are NET profit percentages (already after the 5 % auction fee):
  S=5.0, A=10.0, B=18.0, C=30.0, D/E=50.0;
* unknown / newly discovered items fall back to Tier D (least liquid);
* on top of the tier base threshold the liquidity matrix «Quality × Upgrade»
  (:func:`liquidity_multiplier`) scales the threshold per concrete
  ``(quality, upgrade)`` pair — low rarities with +10..+15 sharpening are
  illiquid (x2.5), Особый/Редкий +5..+15 are the demand "golden middle"
  (x0.9/x1.35), Исключительный gets x1.1/x1.5 and Легендарный x1.4 (high
  ticket / balance freeze).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
from collections.abc import Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator

_CATEGORY_DEFAULT: Literal["liquid", "illiquid"] = "illiquid"

#: Intermediate upgrades (+1..+14) are illiquid: their notification threshold
#: is the tier base threshold multiplied by this penalty factor (x1.6), while
#: the liquid stock/maximally upgraded levels (+0 / +15) keep multiplier 1.0.
MID_UPGRADE_THRESHOLD_MULT: float = 1.6
LIQUID_UPGRADES: frozenset[int] = frozenset({0, 15})

#: Artefact icon sub-categories in EXBO-Studio/stalzone-database
#: (``global/icons/artefact/{icon_category}/{item_id}.png``).
IconCategory = Literal["biochemical", "electrophysical", "gravity", "other_arts", "thermal"]

#: Default liquidity tier for any item not classified in S/A/B/C/D.
DEFAULT_TIER: str = "D"

#: Built-in tier table (used when artifacts.yaml has no explicit ``tiers:``).
#: Thresholds are NET profit percentages — already after the 5 % auction fee.
TIER_TABLE: dict[str, dict[str, object]] = {
    "S": {"weight": 5, "profit_threshold_pct": 5.0, "category": "liquid"},
    "A": {"weight": 4, "profit_threshold_pct": 10.0, "category": "liquid"},
    "B": {"weight": 3, "profit_threshold_pct": 18.0, "category": "liquid"},
    "C": {"weight": 2, "profit_threshold_pct": 30.0, "category": "illiquid"},
    "D": {"weight": 1, "profit_threshold_pct": 50.0, "category": "illiquid"},
}

TIER_BASE_POINTS: dict[str, float] = {
    "S": 7.0,
    "A": 5.0,
    "B": 3.0,
    "C": 2.0,
    "D": 1.0,
}

DEFAULT_RARITY_POINTS: dict[int, float] = {
    0: 0.0,
    1: 0.0,
    2: 2.0,
    3: 5.0,
    4: 3.0,
    5: 1.0,
}


def upgrade_points(upgrade: int) -> float:
    u = int(upgrade)
    if u == 15:
        return 2.0
    if u == 0:
        return 0.0
    if 10 <= u <= 14:
        return -1.0
    if 1 <= u <= 9:
        return -2.0
    return 0.0


def item_points(
    tier: str,
    quality: int,
    upgrade: int = 0,
    season_bonus: float = 0.0,
    rarity_weights: Mapping[int, float] | None = None,
) -> int:
    t_key = str(tier or DEFAULT_TIER).strip().upper()
    w_tier = TIER_BASE_POINTS.get(t_key, TIER_BASE_POINTS[DEFAULT_TIER])
    rw = rarity_weights if rarity_weights is not None else DEFAULT_RARITY_POINTS
    w_rarity = float(rw.get(int(quality), DEFAULT_RARITY_POINTS.get(int(quality), 0.0)))
    w_upg = upgrade_points(upgrade)
    raw = round(w_tier + w_rarity + w_upg + float(season_bonus))
    return max(1, min(20, int(raw)))


def upgrade_threshold_mult(upgrade: int) -> float:
    """Threshold multiplier for one upgrade level.

    ``+0`` / ``+15`` (liquid stock & max) -> ``1.0``;
    ``+1..+14`` (illiquid intermediates)  -> ``1.6`` penalty.
    """
    return 1.0 if upgrade in LIQUID_UPGRADES else MID_UPGRADE_THRESHOLD_MULT


def liquidity_multiplier(quality: int, upgrade: int) -> float:
    """Liquidity matrix «Quality × Upgrade»: threshold multiplier per pair.

    * Обычный (0) / Необычный (1) with ``+10..+15``: dead stock — **x2.5**;
    * Особый (2) / Редкий (3): demand "golden middle" — **x0.9** for ``+15``
      and **x1.35** for ``+5..+14``;
    * Исключительный (4): **x1.1** for ``+0``/``+15``, **x1.5`` for ``+1..+14``;
    * Легендарный (5): high ticket / balance freeze — **x1.4** to the tier base;
    * every other combination keeps the neutral **x1.0**.
    """
    try:
        q = int(quality)
        u = int(upgrade)
    except (TypeError, ValueError):
        return 1.0
    if q in (0, 1):
        return 2.5 if 10 <= u <= 15 else 1.0
    if q in (2, 3):
        if u == 15:
            return 0.9
        if 5 <= u <= 14:
            return 1.35
        return 1.0
    if q == 4:
        return 1.1 if u in (0, 15) else 1.5
    if q == 5:
        return 1.4
    return 1.0


class TierSpec(BaseModel, frozen=True):
    """One liquidity tier: poll weight + base profit threshold."""

    weight: int = 1
    profit_threshold_pct: float = 60.0
    category: Literal["liquid", "illiquid"] = _CATEGORY_DEFAULT


#: ready-made defaults derived from TIER_TABLE (registry baseline)
TIER_SPEC_DEFAULTS: dict[str, TierSpec] = {
    name: TierSpec.model_validate(spec) for name, spec in TIER_TABLE.items()
}


class ArtifactConfig(BaseModel, frozen=True):
    item_id: str
    name: str
    #: liquidity tier S/A/B/C/D (unknown items default to D at registration)
    tier: str = DEFAULT_TIER
    #: optional explicit override; derived from the tier table when omitted
    category: Literal["liquid", "illiquid"] | None = None
    #: exact artefact icon sub-category folder in the stalzone-database repo
    #: (``global/icons/artefact/{icon_category}/{item_id}.png``); lets the
    #: card builder assemble the raw icon URL directly, without waiting for
    #: the GitHub items-db sync to complete.
    icon_category: IconCategory | None = None
    min_quality: int | None = None  # None -> любая редкость (кроме Обычного q0)
    upgrades: tuple[int, ...] = (0, 15)
    profit_threshold_pct: float | None = None
    nerfed_at: datetime | date | None = None

    @field_validator("tier", mode="before")
    @classmethod
    def _tier_upper(cls, v: object) -> str:
        text = str(v or DEFAULT_TIER).strip().upper()
        return text if text in TIER_TABLE else DEFAULT_TIER

    @field_validator("icon_category", mode="before")
    @classmethod
    def _icon_category_known(cls, v: object) -> object:
        text = str(v or "").strip().lower()
        if not text:
            return None
        if text not in ("biochemical", "electrophysical", "gravity", "other_arts", "thermal"):
            raise ValueError(
                "icon_category must be one of biochemical/electrophysical/"
                "gravity/other_arts/thermal"
            )
        return text

    @field_validator("item_id")
    @classmethod
    def _id_not_empty(cls, v: str) -> str:
        # Stalzone EXBO item ids are CASE-SENSITIVE: never normalize the case.
        v = v.strip()
        if not v or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", v):
            raise ValueError("item_id must match [A-Za-z0-9_-]{1,32}")
        return v

    @field_validator("min_quality")
    @classmethod
    def _quality_range(cls, v: int | None) -> int | None:
        if v is not None and not (0 <= v <= 6):
            raise ValueError("min_quality must be 0..6")
        return v

    @field_validator("upgrades", mode="before")
    @classmethod
    def _upgrades_tuple(cls, v: object) -> object:
        if isinstance(v, list):
            return tuple(v)
        return v

    @field_validator("upgrades")
    @classmethod
    def _upgrades_range(cls, v: tuple[int, ...]) -> tuple[int, ...]:
        for lvl in v:
            if not (0 <= lvl <= 15):
                raise ValueError("upgrade level must be 0..15")
        return v

    @field_validator("profit_threshold_pct")
    @classmethod
    def _threshold_positive(cls, v: float | None) -> float | None:
        if v is not None and v <= 0:
            raise ValueError("profit_threshold_pct must be > 0")
        return v

    @property
    def effective_min_quality(self) -> int:
        return self.min_quality if self.min_quality is not None else 0

    def effective_category(
        self, tiers: dict[str, TierSpec] | None = None
    ) -> Literal["liquid", "illiquid"]:
        """Explicit category override or the one defined by its liquidity tier."""
        if self.category is not None:
            return self.category
        table = tiers if tiers is not None else TIER_SPEC_DEFAULTS
        spec = table.get(self.tier, table.get(DEFAULT_TIER))
        return spec.category if spec is not None else _CATEGORY_DEFAULT


class ArtifactsFile(BaseModel):
    artifacts: list[ArtifactConfig]
    #: optional explicit tier table from the YAML (falls back to TIER_TABLE)
    tiers: dict[str, TierSpec] = Field(default_factory=dict)

    @field_validator("tiers", mode="before")
    @classmethod
    def _tiers_upper(cls, v: object) -> object:
        if isinstance(v, dict):
            return {str(k).strip().upper(): val for k, val in v.items()}
        return v

    @property
    def liquid(self) -> list[ArtifactConfig]:
        return [a for a in self.artifacts if a.effective_category() == "liquid"]

    @property
    def illiquid(self) -> list[ArtifactConfig]:
        return [a for a in self.artifacts if a.effective_category() == "illiquid"]


class ArtifactRegistry:
    """Loads artifacts.yaml once and hot-reloads it when mtime changes."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._mtime: float = -1.0
        self._by_id: dict[str, ArtifactConfig] = {}
        self._dynamic: dict[str, ArtifactConfig] = {}
        self._icon_overrides: dict[str, IconCategory] = {}
        self._tiers: dict[str, TierSpec] = dict(TIER_SPEC_DEFAULTS)
        if not path.exists():
            raise OSError(f"artifacts config not found: {path}")
        self.reload(force=True)

    def reload(self, force: bool = False) -> bool:
        try:
            mtime = os.path.getmtime(self.path)
        except OSError:
            return False
        if not force and mtime == self._mtime:
            return False
        data = yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}
        parsed = ArtifactsFile.model_validate(data)
        by_id: dict[str, ArtifactConfig] = {}
        for art in parsed.artifacts:
            if art.item_id in by_id:
                raise ValueError(f"duplicate artifact in config: {art.item_id}")
            by_id[art.item_id] = art
        for iid in by_id:
            self._dynamic.pop(iid, None)
        merged: dict[str, ArtifactConfig] = {**self._dynamic, **by_id}
        for iid, sub in self._icon_overrides.items():
            if iid in merged:
                merged[iid] = merged[iid].model_copy(update={"icon_category": sub})
        tiers = dict(TIER_SPEC_DEFAULTS)
        tiers.update(parsed.tiers)
        self._by_id = merged
        self._tiers = tiers
        self._mtime = mtime
        return True

    # ---------- tier system ----------
    def tier_spec(self, tier: str) -> TierSpec:
        """Tier definition (weight / base threshold); unknown tiers -> Tier D."""
        return self._tiers.get(str(tier or DEFAULT_TIER).upper(), self._tiers[DEFAULT_TIER])

    def tier_for(self, item_id: str) -> str:
        """Liquidity tier of a tracked item; untracked items fall back to D."""
        art = self._by_id.get(item_id)
        return art.tier if art is not None else DEFAULT_TIER

    def weight_for(self, item_id: str) -> int:
        """Poll weight S=5 ... D=1 — strictly defines scan frequency per tier."""
        return int(self.tier_spec(self.tier_for(item_id)).weight)

    def points_for(
        self,
        item_id: str,
        quality: int,
        upgrade: int = 0,
        season_bonus: float = 0.0,
        rarity_weights: Mapping[int, float] | None = None,
    ) -> int:
        return item_points(
            self.tier_for(item_id),
            quality=quality,
            upgrade=upgrade,
            season_bonus=season_bonus,
            rarity_weights=rarity_weights,
        )

    def base_threshold_pct(self, item_id: str) -> float:
        """Base tier profit threshold (+0/+15), before the mid-upgrade penalty."""
        art = self._by_id.get(item_id)
        spec = self.tier_spec(art.tier if art is not None else DEFAULT_TIER)
        if art is not None and art.profit_threshold_pct is not None:
            return float(art.profit_threshold_pct)
        return float(spec.profit_threshold_pct)

    def threshold_for(self, item_id: str, quality: int, upgrade: int = 0) -> float:
        """Effective NET profit threshold (%) for one (quality, upgrade) pair.

        ``tier base threshold x liquidity_multiplier(quality, upgrade)`` —
        the matrix «Quality × Upgrade» (:func:`liquidity_multiplier`) scales
        the tier threshold per concrete rarity/sharpening combination: dead
        stock (Обычный/Необычный +10..+15) gets x2.5, the demand "golden
        middle" (Особый/Редкий +5..+15) gets x0.9/x1.35, Исключительный
        x1.1/x1.5 and Легендарный x1.4.  ``price`` is accepted for
        filter-compatibility and does not alter the value.
        """
        return self.base_threshold_pct(item_id) * liquidity_multiplier(quality, upgrade)

    def maybe_reload(self) -> bool:
        return self.reload(force=False)

    def get(self, item_id: str) -> ArtifactConfig | None:
        return self._by_id.get(item_id)

    def all(self) -> list[ArtifactConfig]:
        return list(self._by_id.values())

    def ids(self) -> list[str]:
        return list(self._by_id)

    def add(self, artifact: ArtifactConfig) -> bool:
        """Dynamically register an artifact (preserved across YAML reloads).

        Item ids are case-sensitive; duplicates are ignored. Returns True
        when the artifact was added, False when it is already tracked.
        """
        if artifact.item_id in self._by_id:
            return False
        self._dynamic[artifact.item_id] = artifact
        sub = self._icon_overrides.get(artifact.item_id)
        if sub is not None:
            artifact = artifact.model_copy(update={"icon_category": sub})
        self._by_id[artifact.item_id] = artifact
        return True

    def evict(self, item_id: str, dump_path: Path | None = None) -> bool:
        """Remove a dynamically registered artifact; static YAML items are untouched."""
        if item_id not in self._dynamic:
            return False
        self._dynamic.pop(item_id, None)
        self._by_id.pop(item_id, None)
        if dump_path is not None:
            with contextlib.suppress(Exception):
                self.dump_dynamic(dump_path)
        return True

    def set_icon_category(self, item_id: str, sub: IconCategory) -> bool:
        """Persist hydrated icon_category override across YAML reloads (N1)."""
        self._icon_overrides[item_id] = sub
        if item_id in self._dynamic:
            self._dynamic[item_id] = self._dynamic[item_id].model_copy(
                update={"icon_category": sub}
            )
        cur = self._by_id.get(item_id)
        if cur is None:
            return False
        if cur.icon_category == sub:
            return False
        self._by_id[item_id] = cur.model_copy(update={"icon_category": sub})
        return True

    def dump_dynamic(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = [art.model_dump(mode="json") for art in self._dynamic.values()]
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, path)
        finally:
            if tmp_path.exists():
                with contextlib.suppress(OSError):
                    tmp_path.unlink()

    def load_dynamic(self, path: Path) -> int:
        if not path.exists():
            return 0
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return 0
        if not isinstance(raw, list):
            return 0
        loaded = 0
        for entry in raw:
            if isinstance(entry, dict):
                try:
                    if self.add(ArtifactConfig.model_validate(entry)):
                        loaded += 1
                except Exception:
                    continue
        return loaded

    @property
    def liquid(self) -> list[ArtifactConfig]:
        return [a for a in self._by_id.values() if a.effective_category(self._tiers) == "liquid"]

    @property
    def illiquid(self) -> list[ArtifactConfig]:
        return [a for a in self._by_id.values() if a.effective_category(self._tiers) == "illiquid"]

    def __len__(self) -> int:
        return len(self._by_id)
