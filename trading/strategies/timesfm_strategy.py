"""TimesFM-driven signal. Reads forecast fields already attached to Features
by the backtester/paper trader. No model code here — the wrapper does inference.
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


class TimesFMStrategy(Strategy):
    def __init__(self, config, timesfm_wrapper=None):
        super().__init__(config)
        self.timesfm = timesfm_wrapper

    def name(self) -> StrategyName:
        return StrategyName.TIMESFM

    def generate_entry_signal(
        self, netuid: int, features: Features, snapshot: Snapshot
    ) -> Optional[Signal]:
        c = self.config
        r = features.timesfm_forecast_24h_return
        conf = features.timesfm_forecast_confidence
        direction = features.timesfm_forecast_direction
        depth = features.pool_depth_tao

        if r is None or conf is None or direction is None or depth is None:
            return None
        if r <= 0.02:
            return None
        if conf <= c.timesfm_confidence_threshold:
            return None
        if direction <= 0:
            return None
        if depth <= c.min_pool_depth_tao:
            return None

        strength = conf * min(r / 0.05, 1.0)
        reason = (
            f"TimesFM bullish on SN{netuid}: +{r*100:.2f}% 24h forecast "
            f"(confidence {conf:.2f})"
        )
        return Signal(
            timestamp=snapshot.timestamp,
            netuid=netuid,
            direction=Direction.BUY,
            strategy=self.name(),
            strength=min(strength, 1.0),
            reason=reason,
            features=features.to_dict(),
        )

    def generate_exit_signal(
        self, netuid: int, features: Features, snapshot: Snapshot, position: Position
    ) -> Optional[Signal]:
        c = self.config
        hours_held = position.hold_duration_hours(snapshot.timestamp)
        r = features.timesfm_forecast_24h_return
        conf = features.timesfm_forecast_confidence

        if hours_held >= c.default_hold_hours:
            return Signal(
                timestamp=snapshot.timestamp,
                netuid=netuid,
                direction=Direction.SELL,
                strategy=StrategyName.HOLD_TIMEOUT,
                strength=1.0,
                reason=f"Default hold period ({c.default_hold_hours}h) exceeded on SN{netuid}",
                features=features.to_dict(),
            )
        if r is not None and conf is not None and r < -0.01 and conf > c.timesfm_confidence_threshold:
            return Signal(
                timestamp=snapshot.timestamp,
                netuid=netuid,
                direction=Direction.SELL,
                strategy=self.name(),
                strength=conf * min(abs(r) / 0.05, 1.0),
                reason=f"TimesFM bearish on SN{netuid}: {r*100:.2f}% 24h forecast (conf {conf:.2f})",
                features=features.to_dict(),
            )
        return None
