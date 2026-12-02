"""Artifacts machine config: pydantic-validated, hot-reloadable (mtime polling).

Liquidity tier system (5 tiers: S, A, B, C, D + fallback):

* every artifact carries an explicit ``tier`` and the tier table defines its
  poll ``weight`` (S=5 ... D=1) and base ``profit_threshold_pct``;
* unknown / newly discovered items fall back to Tier D (least liquid);
* liquid upgrade levels are **+0** (stock) and **+15** (max) — they use the
  base tier threshold (multiplier ``1.0``); intermediate upgrades **+1..+14**
  are illiquid and get the penalty multiplier ``MID_UPGRADE_THRESHOLD_MULT``
  (x1.6) applied on top of the tier threshold via ``threshold_for``.
"""

from __future__ import annotations

import os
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

#: Default liquidity tier for any item not classified in S/A/B/C/D.
DEFAULT_TIER: str = "D"

#: Built-in tier table (used when artifacts.yaml has no explicit ``tiers:``).
TIER_TABLE: dict[str, dict[str, object]] = {
    "S": {"weight": 5, "profit_threshold_pct": 8.0, "category": "liquid"},
    "A": {"weight": 4, "profit_threshold_pct": 12.0, "category": "liquid"},
    "B": {"weight": 3, "profit_threshold_pct": 20.0, "category": "liquid"},
    "C": {"weight": 2, "profit_threshold_pct": 35.0, "category": "illiquid"},
    "D": {"weight": 1, "profit_threshold_pct": 60.0, "category": "illiquid"},
}


def upgrade_threshold_mult(upgrade: int) -> float:
    """Threshold multiplier for one upgrade level.

    ``+0`` / ``+15`` (liquid stock & max) -> ``1.0``;
    ``+1..+14`` (illiquid intermediates)  -> ``1.6`` penalty.
    """
    return 1.0 if upgrade in LIQUID_UPGRADES else MID_UPGRADE_THRESHOLD_MULT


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
    min_quality: int | None = None  # None -> любая редкость (напр. Регалий)
    upgrades: tuple[int, ...] = (0, 15)
    profit_threshold_pct: float | None = None

    @field_validator("tier", mode="before")
    @classmethod
    def _tier_upper(cls, v: object) -> str:
        text = str(v or DEFAULT_TIER).strip().upper()
        return text if text in TIER_TABLE else DEFAULT_TIER

    @field_validator("item_id")
    @classmethod
    def _id_not_empty(cls, v: str) -> str:
        # Stalzone EXBO item ids are CASE-SENSITIVE: never normalize the case.
        v = v.strip()
        if not v:
            raise ValueError("item_id must not be empty")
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
        tiers = dict(TIER_SPEC_DEFAULTS)
        tiers.update(parsed.tiers)
        self._by_id = by_id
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

    def base_threshold_pct(self, item_id: str) -> float:
        """Base tier profit threshold (+0/+15), before the mid-upgrade penalty."""
        art = self._by_id.get(item_id)
        spec = self.tier_spec(art.tier if art is not None else DEFAULT_TIER)
        if art is not None and art.profit_threshold_pct is not None:
            return float(art.profit_threshold_pct)
        return float(spec.profit_threshold_pct)

    def threshold_for(self, item_id: str, quality: int, price: float, upgrade: int = 0) -> float:
        """Effective profit threshold (%) for one (item, upgrade) combination.

        * ``+0`` / ``+15`` (liquid stock & max): tier base threshold x1.0;
        * ``+1..+14`` (illiquid intermediates): tier base threshold x1.6, so
          upgraded lots only notify on genuinely large discounts.
        ``quality`` / ``price`` are accepted for filter-compatibility and do
        not alter the tier-based value.
        """
        return self.base_threshold_pct(item_id) * upgrade_threshold_mult(upgrade)

    def maybe_reload(self) -> bool:
        return self.reload(force=False)

    def get(self, item_id: str) -> ArtifactConfig | None:
        return self._by_id.get(item_id)

    def all(self) -> list[ArtifactConfig]:
        return list(self._by_id.values())

    def ids(self) -> list[str]:
        return list(self._by_id)

    def add(self, artifact: ArtifactConfig) -> bool:
        """Dynamically register an artifact (hot-reload of new items).

        Item ids are case-sensitive; duplicates are ignored. Returns True
        when the artifact was added, False when it is already tracked.
        """
        if artifact.item_id in self._by_id:
            return False
        self._by_id[artifact.item_id] = artifact
        return True

    @property
    def liquid(self) -> list[ArtifactConfig]:
        return [a for a in self._by_id.values() if a.effective_category(self._tiers) == "liquid"]

    @property
    def illiquid(self) -> list[ArtifactConfig]:
        return [a for a in self._by_id.values() if a.effective_category(self._tiers) == "illiquid"]

    def __len__(self) -> int:
        return len(self._by_id)
