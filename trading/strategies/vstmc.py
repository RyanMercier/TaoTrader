"""Vol-Normalized Short-Term Momentum Continuation (VSTMC).

Improvement over STMC (which uses a fixed +0.30% 90m threshold):

  1. Vol normalization: the entry gate is expressed as a sigma-multiple of
     the subnet's own 7-day per-bar return volatility. A 0.3% move on SN64
     (σ=0.33%/bar) is a ~1.6σ 90-min event — real signal. The same 0.3%
     on SN3 (σ=1.29%/bar) is ~0.13σ — noise. STMC fires too often on SN3
     and too rarely on SN64. VSTMC equalizes that.

  2. Minimum-edge filter: skip subnets whose 7-day vol is too small to
     support a reliable signal at our 30-min resolution. Vol below
     `vstmc_min_vol_bar` gets no entries — not enough risk premium to be
     worth the hotkey.

  3. Strength is set by σ-excess rather than a raw pct excess — a 3σ
     signal gets full-sized position, a 1.5σ signal gets half size. The
     backtester's strength-weighted sizer then biases capital toward the
     strongest available setups across subnets.

  4. Exit logic is identical to STMC (time-based + intraday stops).

Cross-subnet correlations on this dataset are essentially zero, so we
don't add a broad-regime filter — there is no broad regime. Each subnet
is its own series.
"""

from __future__ import annotations

import math
from typing import Optional

from ..models import (
    Direction,
    Features,
    Position,
    Signal,
    Snapshot,
    StrategyName,
)
from .base import Strategy


# Number of 30-min bars in the 90m signal window. Used to scale 30-min vol
# up to the horizon.
SIGNAL_BARS = 3


class VSTMCStrategy(Strategy):
    def name(self) -> StrategyName:
        return StrategyName.VSTMC

    def can_run_in_regime(self, regime: str) -> bool:
        return True

    def generate_entry_signal(
        self, netuid: int, features: Features, snapshot: Snapshot
    ) -> Optional[Signal]:
        c = self.config
        pm_90 = features.price_momentum_90m
        pm_24 = features.price_momentum_24h
        vol_7d = features.price_volatility_7d  # 30-min return std over 7d
        depth = features.pool_depth_tao

        if pm_90 is None or vol_7d is None or depth is None:
            return None

        # Minimum depth — at 3 TAO size this gates at a floor, not a real
        # slippage concern.
        if depth <= c.stmc_min_pool_depth:
            return None

        # Vol floor — skip subnets too quiet for the autocorrelation edge.
        if vol_7d < getattr(c, "vstmc_min_vol_bar", 0.0015):
            return None

        # Scale 30-min vol up to the 90-min horizon (assumes i.i.d. bars —
        # a conservative overestimate for autocorrelated series, which
        # makes the σ threshold stricter).
        vol_90m = vol_7d * math.sqrt(SIGNAL_BARS)
        if vol_90m <= 0:
            return None
        sigma = pm_90 / vol_90m

        entry_sigma = getattr(c, "vstmc_entry_sigma", 1.5)
        strong_sigma = getattr(c, "vstmc_strong_sigma", 3.0)
        if sigma <= entry_sigma:
            return None

        # Stale-pump filter (unchanged from STMC).
        if pm_24 is not None and pm_24 > c.stmc_max_entry_pm_24h:
            return None

        # Strength: linear from entry_sigma to strong_sigma, capped at 1.
        rng = max(strong_sigma - entry_sigma, 1e-9)
        strength = min(max((sigma - entry_sigma) / rng, 0.0), 1.0)
        # Floor: don't let the strength-scaler shrink positions to zero on
        # borderline entries.
        strength = max(strength, 0.5)

        pm24_str = f"{pm_24 * 100:+.2f}%" if pm_24 is not None else "n/a"
        reason = (
            f"VSTMC entry SN{netuid}: 90m {pm_90 * 100:+.2f}% = {sigma:.2f}σ "
            f"(vol_7d {vol_7d * 100:.2f}%/bar, 24h {pm24_str}), strength {strength:.2f}"
        )

        return Signal(
            timestamp=snapshot.timestamp,
            netuid=netuid,
            direction=Direction.BUY,
            strategy=self.name(),
            strength=strength,
            reason=reason,
            features=features.to_dict(),
        )

    def generate_exit_signal(
        self,
        netuid: int,
        features: Features,
        snapshot: Snapshot,
        position: Position,
    ) -> Optional[Signal]:
        c = self.config
        if position.strategy != self.name():
            return None

        # Time-based exit.
        hours_held = position.hold_duration_hours(snapshot.timestamp)
        target_hours = (c.stmc_hold_bars * 30.0) / 60.0
        if hours_held >= target_hours:
            return Signal(
                timestamp=snapshot.timestamp,
                netuid=netuid,
                direction=Direction.SELL,
                strategy=self.name(),
                strength=1.0,
                reason=f"VSTMC time-exit SN{netuid}: held {hours_held:.1f}h (target {target_hours:.1f}h)",
                features=features.to_dict(),
            )

        # Intraday PnL exits — use current pool state so the exit price
        # matches what execute_sell will realize.
        if snapshot.tao_in > 0 and snapshot.alpha_in > 0 and position.tao_invested > 0:
            unrealized_pct = position.unrealized_pnl_pct(snapshot.tao_in, snapshot.alpha_in)
            if unrealized_pct <= c.stmc_stop_loss_pct:
                return Signal(
                    timestamp=snapshot.timestamp,
                    netuid=netuid,
                    direction=Direction.SELL,
                    strategy=self.name(),
                    strength=1.0,
                    reason=f"VSTMC stop-loss SN{netuid}: {unrealized_pct*100:+.2f}%",
                    features=features.to_dict(),
                )
            if unrealized_pct >= c.stmc_take_profit_pct:
                return Signal(
                    timestamp=snapshot.timestamp,
                    netuid=netuid,
                    direction=Direction.SELL,
                    strategy=self.name(),
                    strength=1.0,
                    reason=f"VSTMC take-profit SN{netuid}: {unrealized_pct*100:+.2f}%",
                    features=features.to_dict(),
                )

        return None
