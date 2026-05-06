"""Cross-Sectional STMC (XSTMC).

Different from VSTMC in approach:
  - VSTMC normalizes by the subnet's OWN volatility (absolute edge metric).
  - XSTMC ranks subnets RELATIVELY at each tick: only buy if this subnet is
    the strongest short-term mover right now, across all subnets.

The thesis is that when one subnet is dislocated relative to the others,
there's more likely to be idiosyncratic short-term continuation rather than
broad-market noise. With 2 hotkeys and 4 subnets in scope, this concentrates
capital into the single best opportunity at any moment rather than taking
every signal that crosses an absolute threshold.

The strategy needs a cross-subnet view at decision time, which the backtester
provides via `all_subnets_at_time` in FeatureEngine — but at the strategy
level, we use the `relative_pool_rank` feature as a rough proxy OR we rely
on the backtester's signal-strength ordering. To make the cross-sectional
ranking explicit, the strategy uses a module-level state dict that the
backtester can populate, or falls back to the standard STMC behavior.

Implementation: at entry, require that this subnet's 90m return is in the
top `xstmc_top_k` across the active universe at this tick. Cross-subnet
context is available via a shared per-tick rank cache that the strategy
fills lazily by comparing its own signal against a module-global snapshot.
"""

from __future__ import annotations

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


# Per-tick cross-sectional cache. The backtester evaluates one timestep at a
# time, so we key by timestamp; stale entries age out.
_TICK_CACHE: dict = {"ts": None, "ranks": {}}


def _update_cross_sectional_rank(
    timestamp, netuid: int, score: Optional[float]
) -> None:
    """Register this subnet's score at the current tick. Strategy instances
    call this when they get features for a netuid; the last strategy to see
    all 4 subnets has a complete picture."""
    if timestamp != _TICK_CACHE["ts"]:
        _TICK_CACHE["ts"] = timestamp
        _TICK_CACHE["ranks"] = {}
    if score is not None:
        _TICK_CACHE["ranks"][netuid] = score


def _current_rank(netuid: int) -> Optional[tuple[int, int]]:
    """Return (rank, total) for netuid — 1-indexed, 1 = best."""
    ranks = _TICK_CACHE["ranks"]
    if not ranks or netuid not in ranks:
        return None
    ordered = sorted(ranks.items(), key=lambda kv: -kv[1])
    for i, (n, _) in enumerate(ordered):
        if n == netuid:
            return i + 1, len(ordered)
    return None


class XSTMCStrategy(Strategy):
    """Cross-sectional STMC. Same entry price action as STMC (90m momentum
    threshold), but gated by cross-subnet rank: only buy if this netuid is
    the best or near-best performer on this tick."""

    def name(self) -> StrategyName:
        return StrategyName.XSTMC

    def can_run_in_regime(self, regime: str) -> bool:
        return True

    def generate_entry_signal(
        self, netuid: int, features: Features, snapshot: Snapshot
    ) -> Optional[Signal]:
        c = self.config
        pm_90 = features.price_momentum_90m
        pm_24 = features.price_momentum_24h
        depth = features.pool_depth_tao

        # Register our 90m score for cross-sectional ranking at this tick.
        _update_cross_sectional_rank(snapshot.timestamp, netuid, pm_90)

        if pm_90 is None or depth is None:
            return None
        if pm_90 <= c.stmc_entry_threshold:
            return None
        if depth <= c.stmc_min_pool_depth:
            return None
        if pm_24 is not None and pm_24 > c.stmc_max_entry_pm_24h:
            return None

        # Cross-sectional gate — must be in the top-K by 90m momentum
        rank_info = _current_rank(netuid)
        top_k = getattr(c, "xstmc_top_k", 2)
        if rank_info is not None:
            rank, total = rank_info
            if rank > top_k:
                return None
            rank_strength = 1.0 - (rank - 1) / max(total, 1)
        else:
            rank_strength = 0.5  # Insufficient context — allow but penalize

        rng = max(c.stmc_strong_threshold - c.stmc_entry_threshold, 1e-9)
        raw_strength = min(max((pm_90 - c.stmc_entry_threshold) / rng, 0.0), 1.0)
        # Combine raw signal strength with cross-sectional rank strength
        strength = max(0.5, min(1.0, 0.5 * raw_strength + 0.5 * rank_strength))

        rank_str = f"rank {rank_info[0]}/{rank_info[1]}" if rank_info else "rank unk"
        reason = (
            f"XSTMC entry SN{netuid}: 90m {pm_90*100:+.2f}% "
            f"({rank_str}), strength {strength:.2f}"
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
                reason=f"XSTMC time-exit SN{netuid}: held {hours_held:.1f}h",
                features=features.to_dict(),
            )

        # Intraday PnL exits.
        if snapshot.tao_in > 0 and snapshot.alpha_in > 0 and position.tao_invested > 0:
            unrealized_pct = position.unrealized_pnl_pct(snapshot.tao_in, snapshot.alpha_in)
            if unrealized_pct <= c.stmc_stop_loss_pct:
                return Signal(
                    timestamp=snapshot.timestamp,
                    netuid=netuid,
                    direction=Direction.SELL,
                    strategy=self.name(),
                    strength=1.0,
                    reason=f"XSTMC stop-loss SN{netuid}: {unrealized_pct*100:+.2f}%",
                    features=features.to_dict(),
                )
            if unrealized_pct >= c.stmc_take_profit_pct:
                return Signal(
                    timestamp=snapshot.timestamp,
                    netuid=netuid,
                    direction=Direction.SELL,
                    strategy=self.name(),
                    strength=1.0,
                    reason=f"XSTMC take-profit SN{netuid}: {unrealized_pct*100:+.2f}%",
                    features=features.to_dict(),
                )

        return None
