"""Portfolio & book-level money management (compounding, drawdown brake, profit skim).

Completely decoupled from E0 / B4 entry and exit signals: this module only computes
the per-trade `slot_usdc` margin budget and effective isolated leverage tier for new
orders, using strictly causal realized wallet / mark-to-market equity state.

Presets (assuming 10x base leverage & 5% stop => risk per trade = 0.5 * slot_usdc):
  - fixed        : constant `fixed_slot_usdc` (default 1000 USDC), no compounding.
  - conservative : compound 10% book slot (2.5% total risk/trade) + DD brake + profit skim.
  - balanced     : compound 16% book slot (4.0% total risk/trade) + DD brake.
  - aggressive   : compound 20% book slot (5.0% total risk/trade) + 15%/25% DD brake (Scheme 7 Base).
  - aggressive_v2: Scheme 7 Upgraded (A4 per-book tuning):
                 E0 = compound 20% book slot + 10%/20% DD brake (0.50x/0.25x) + 50%->30% profit skim;
                 B4 = compound 10% book slot + 15%/25% DD brake (0.75x/0.50x) + 50%->30% profit skim.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from bot import rules as R

DEFAULT_LEVERAGE_TIERS: tuple[tuple[float, int], ...] = (
    (500_000.0, 10),
    (2_000_000.0, 5),
    (float("inf"), 3),
)


@dataclass(frozen=True)
class SizingConfig:
    mode: str = "fixed"  # "fixed" | "compound"
    fixed_slot_usdc: float = R.SLOT_USDC
    slot_frac: float = 0.20  # fraction of single-book usable equity allocated as 1 slot margin
    min_slot_usdc: float = 100.0
    max_slot_usdc: float = 50_000.0
    use_brake: bool = True
    brake_t1_dd: float = 0.15  # >= 15% drawdown from peak -> brake_t1_mult
    brake_t1_mult: float = 0.50
    brake_t2_dd: float = 0.25  # >= 25% drawdown from peak -> brake_t2_mult
    brake_t2_mult: float = 0.25
    skim_step: float = 0.0  # e.g. 0.50 => every +50% realized gain skim skim_frac to vault
    skim_frac: float = 0.30
    leverage_tiers: tuple[tuple[float, int], ...] = DEFAULT_LEVERAGE_TIERS

    def __post_init__(self) -> None:
        if self.mode not in ("fixed", "compound"):
            raise ValueError(f"unsupported sizing mode: {self.mode}")
        if self.fixed_slot_usdc <= 0:
            raise ValueError("fixed_slot_usdc must be > 0")
        if not 0.0 < self.slot_frac <= 1.0:
            raise ValueError("slot_frac must be in (0, 1]")
        if self.min_slot_usdc < 0 or self.max_slot_usdc <= 0 or self.min_slot_usdc > self.max_slot_usdc:
            raise ValueError("invalid min_slot_usdc / max_slot_usdc bounds")
        if not (0.0 < self.brake_t1_dd < self.brake_t2_dd < 1.0):
            raise ValueError("require 0 < brake_t1_dd < brake_t2_dd < 1")
        if not (0.0 < self.brake_t2_mult <= self.brake_t1_mult <= 1.0):
            raise ValueError("require 0 < brake_t2_mult <= brake_t1_mult <= 1")
        if self.skim_step < 0.0:
            raise ValueError("skim_step must be >= 0")
        if not 0.0 <= self.skim_frac < 1.0:
            raise ValueError("skim_frac must be in [0, 1)")

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["leverage_tiers"] = [
            [None if limit == float("inf") else limit, lev]
            for limit, lev in self.leverage_tiers
        ]
        return d


def preset_config(name: str, **overrides: Any) -> SizingConfig:
    """Return a named SizingConfig preset with optional keyword overrides."""
    key = str(name or "fixed").strip().lower()
    presets: dict[str, dict[str, Any]] = {
        "fixed": {
            "mode": "fixed",
            "fixed_slot_usdc": R.SLOT_USDC,
            "slot_frac": 0.10,
            "use_brake": False,
            "skim_step": 0.0,
        },
        "conservative": {
            "mode": "compound",
            "slot_frac": 0.10,
            "use_brake": True,
            "brake_t1_dd": 0.15,
            "brake_t1_mult": 0.50,
            "brake_t2_dd": 0.25,
            "brake_t2_mult": 0.25,
            "skim_step": 0.50,
            "skim_frac": 0.30,
        },
        "balanced": {
            "mode": "compound",
            "slot_frac": 0.16,
            "use_brake": True,
            "brake_t1_dd": 0.15,
            "brake_t1_mult": 0.50,
            "brake_t2_dd": 0.25,
            "brake_t2_mult": 0.25,
            "skim_step": 0.0,
        },
        "aggressive": {
            "mode": "compound",
            "slot_frac": 0.20,
            "use_brake": True,
            "brake_t1_dd": 0.15,
            "brake_t1_mult": 0.50,
            "brake_t2_dd": 0.25,
            "brake_t2_mult": 0.25,
            "skim_step": 0.0,
        },
        "aggressive_v2": {
            "mode": "compound",
            "slot_frac": 0.20,
            "use_brake": True,
            "brake_t1_dd": 0.10,
            "brake_t1_mult": 0.50,
            "brake_t2_dd": 0.20,
            "brake_t2_mult": 0.25,
            "skim_step": 0.50,
            "skim_frac": 0.30,
        },
    }
    if key not in presets:
        raise ValueError(f"unknown sizing preset: {name!r} (expected one of {sorted(presets)})")
    params = dict(presets[key])
    for k, v in overrides.items():
        if v is not None:
            params[k] = v
    return SizingConfig(**params)


def preset_book_configs(name: str = "aggressive_v2", **overrides: Any) -> dict[str, SizingConfig]:
    """Return per-book (E0, B4) SizingConfigs for a preset.

    For `aggressive_v2` (Scheme 7 Upgraded + A4), B4 uses a tailored lower base slot
    (10% vs E0's 20%) and gentler drawdown brake floor (15%/25% -> 0.75x/0.50x)
    matching B4's slower 1D-Chandelier trend profile while preserving 50%->30% skimming.
    All other presets share identical E0 and B4 configs.
    """
    key = (name or "fixed").strip().lower()
    e0_cfg = preset_config(key, **overrides)
    if key != "aggressive_v2":
        return {"e0": e0_cfg, "b4": preset_config(key, **overrides)}
    b4_params: dict[str, Any] = {
        "mode": "compound",
        "slot_frac": 0.10,
        "use_brake": True,
        "brake_t1_dd": 0.15,
        "brake_t1_mult": 0.75,
        "brake_t2_dd": 0.25,
        "brake_t2_mult": 0.50,
        "skim_step": 0.50,
        "skim_frac": 0.30,
    }
    for k, v in overrides.items():
        if v is not None:
            b4_params[k] = v
    return {"e0": e0_cfg, "b4": SizingConfig(**b4_params)}


@dataclass
class SizingState:
    peak_equity: float
    vault_reserved: float = 0.0
    next_skim_equity: float | None = None
    skim_count: int = 0
    last_drawdown_pct: float = 0.0
    last_brake_mult: float = 1.0
    last_slot_usdc: float = R.SLOT_USDC
    brake_t1_steps: int = 0
    brake_t2_steps: int = 0
    min_slot_seen: float | None = None
    max_slot_seen: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any], default_equity: float) -> "SizingState":
        if not isinstance(data, dict):
            return cls(peak_equity=float(default_equity))
        return cls(
            peak_equity=float(data.get("peak_equity", default_equity)),
            vault_reserved=float(data.get("vault_reserved", 0.0)),
            next_skim_equity=(
                float(data["next_skim_equity"])
                if data.get("next_skim_equity") is not None
                else None
            ),
            skim_count=int(data.get("skim_count", 0)),
            last_drawdown_pct=float(data.get("last_drawdown_pct", 0.0)),
            last_brake_mult=float(data.get("last_brake_mult", 1.0)),
            last_slot_usdc=float(data.get("last_slot_usdc", R.SLOT_USDC)),
            brake_t1_steps=int(data.get("brake_t1_steps", 0)),
            brake_t2_steps=int(data.get("brake_t2_steps", 0)),
            min_slot_seen=(
                float(data["min_slot_seen"]) if data.get("min_slot_seen") is not None else None
            ),
            max_slot_seen=(
                float(data["max_slot_seen"]) if data.get("max_slot_seen") is not None else None
            ),
        )


@dataclass(frozen=True)
class SlotDecision:
    slot_usdc: float
    brake_mult: float
    drawdown_pct: float
    usable_equity: float
    skimmed: float = 0.0


class BookSizer:
    """Stateful per-book sizer suitable for both offline backtests and live daemons."""

    def __init__(
        self,
        config: SizingConfig,
        initial_equity: float,
        state: SizingState | None = None,
    ) -> None:
        self.cfg = config
        if state is None:
            next_skim = (
                float(initial_equity) * (1.0 + config.skim_step)
                if config.skim_step > 0.0
                else None
            )
            self.state = SizingState(
                peak_equity=float(initial_equity),
                vault_reserved=0.0,
                next_skim_equity=next_skim,
                last_slot_usdc=config.fixed_slot_usdc
                if config.mode == "fixed"
                else min(max(float(initial_equity) * config.slot_frac, config.min_slot_usdc), config.max_slot_usdc),
            )
        else:
            self.state = state
            if config.skim_step > 0.0 and self.state.next_skim_equity is None:
                self.state.next_skim_equity = float(initial_equity) * (1.0 + config.skim_step)

    def brake_multiplier(self, drawdown_pct: float) -> float:
        if not self.cfg.use_brake:
            return 1.0
        if drawdown_pct >= self.cfg.brake_t2_dd:
            return self.cfg.brake_t2_mult
        if drawdown_pct >= self.cfg.brake_t1_dd:
            return self.cfg.brake_t1_mult
        return 1.0

    def update(
        self,
        wallet: float,
        equity: float,
        *,
        has_open_positions: bool = False,
    ) -> SlotDecision:
        """Update peak/vault state and return the causal slot_usdc for new entries.

        Parameters
        ----------
        wallet : float
            Current trading wallet balance (already excluding `vault_reserved`).
        equity : float
            Current trading mark-to-market equity (`wallet + unrealized_pnl`, excluding `vault_reserved`).
        has_open_positions : bool
            Profit skimming only executes when flat so open positions are never margin-starved.
        """
        st = self.state
        cfg = self.cfg
        w = float(wallet)
        eq = float(equity)
        if eq > st.peak_equity:
            st.peak_equity = eq

        skimmed = 0.0
        if (
            cfg.skim_step > 0.0
            and st.next_skim_equity is not None
            and not has_open_positions
            and w >= st.next_skim_equity
        ):
            base_wm = st.next_skim_equity / (1.0 + cfg.skim_step)
            gain = max(0.0, w - base_wm)
            skimmed = gain * cfg.skim_frac
            if skimmed > 0.0:
                w -= skimmed
                eq -= skimmed
                st.vault_reserved += skimmed
                st.skim_count += 1
                st.peak_equity = max(w, st.peak_equity - skimmed)
                st.next_skim_equity = w * (1.0 + cfg.skim_step)

        dd = (st.peak_equity - eq) / st.peak_equity if st.peak_equity > 0.0 else 0.0
        dd = max(0.0, dd)
        st.last_drawdown_pct = dd

        if cfg.mode == "fixed":
            slot = float(cfg.fixed_slot_usdc)
            mult = 1.0
            usable = max(0.0, min(w, eq))
        else:
            mult = self.brake_multiplier(dd)
            if cfg.use_brake:
                if dd >= cfg.brake_t2_dd:
                    st.brake_t2_steps += 1
                elif dd >= cfg.brake_t1_dd:
                    st.brake_t1_steps += 1
            # Conservative base: never size up on unrealized gains or above realized wallet.
            usable = max(0.0, min(w, eq))
            raw = usable * cfg.slot_frac * mult
            if usable < cfg.min_slot_usdc:
                slot = 0.0
            elif raw < cfg.min_slot_usdc:
                slot = float(cfg.min_slot_usdc)
            else:
                slot = min(raw, float(cfg.max_slot_usdc))

        st.last_brake_mult = mult
        st.last_slot_usdc = slot
        if slot > 0.0:
            st.min_slot_seen = slot if st.min_slot_seen is None else min(st.min_slot_seen, slot)
            st.max_slot_seen = slot if st.max_slot_seen is None else max(st.max_slot_seen, slot)
        return SlotDecision(
            slot_usdc=slot,
            brake_mult=mult,
            drawdown_pct=dd,
            usable_equity=usable,
            skimmed=skimmed,
        )

    def effective_leverage(
        self,
        notional: float,
        *,
        base_leverage: int = R.FIXED_LEVERAGE,
        usable_equity: float | None = None,
        max_margin_frac: float = 0.45,
    ) -> int:
        """Step down isolated leverage as notional scales up (never exceeding base_leverage).

        If `usable_equity` is provided, also ensures `notional / leverage` does not exceed
        `usable_equity * max_margin_frac` (so 2 concurrent symbols stay safely inside equity).
        """
        n = abs(float(notional))
        lev = int(base_leverage)
        for limit, tier_lev in self.cfg.leverage_tiers:
            if n <= limit:
                lev = min(lev, int(tier_lev))
                break
        if usable_equity is not None and usable_equity > 0.0 and n > 0.0:
            max_margin = float(usable_equity) * float(max_margin_frac)
            if max_margin > 0.0:
                min_lev_for_margin = int(-(-n // max_margin))  # ceil(n / max_margin)
                lev = max(lev, min(int(base_leverage), min_lev_for_margin))
        return max(1, min(int(base_leverage), lev))

    def record_external_withdrawal(self, amount: float) -> float:
        """After an actual exchange withdrawal from vault_reserved, deduct it from reserve."""
        amt = max(0.0, float(amount))
        taken = min(self.state.vault_reserved, amt)
        self.state.vault_reserved -= taken
        return taken

    def summary(self) -> dict[str, Any]:
        st = self.state
        return {
            "mode": self.cfg.mode,
            "slot_frac": self.cfg.slot_frac,
            "use_brake": self.cfg.use_brake,
            "peak_equity": round(st.peak_equity, 4),
            "vault_reserved": round(st.vault_reserved, 4),
            "skim_count": st.skim_count,
            "last_drawdown_pct": round(st.last_drawdown_pct, 6),
            "last_brake_mult": st.last_brake_mult,
            "last_slot_usdc": round(st.last_slot_usdc, 4),
            "min_slot_seen": round(st.min_slot_seen, 4) if st.min_slot_seen is not None else None,
            "max_slot_seen": round(st.max_slot_seen, 4) if st.max_slot_seen is not None else None,
            "brake_t1_steps": st.brake_t1_steps,
            "brake_t2_steps": st.brake_t2_steps,
        }
