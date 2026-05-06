"""Weighted combination of rule-based signals with TimesFM forecasts.

Can be configured to either require rule/TimesFM agreement or allow either
side to fire independently — either way, the combined weighted score must
exceed combo_min_combined_score.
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
from .stake_velocity import StakeVelocityStrategy
from .mean_reversion import MeanReversionStrategy
from .momentum import MomentumStrategy
from .timesfm_strategy import TimesFMStrategy


class ComboStrategy(Strategy):
    def __init__(self, config, timesfm_wrapper=None):
        super().__init__(config)
        self.rule_strategies = [
            StakeVelocityStrategy(config),
            MeanReversionStrategy(config),
            MomentumStrategy(config),
        ]
        self.timesfm_strat = TimesFMStrategy(config, timesfm_wrapper)

    def name(self) -> StrategyName:
        return StrategyName.COMBO

    def generate_entry_signal(
        self, netuid: int, features: Features, snapshot: Snapshot
    ) -> Optional[Signal]:
        c = self.config

        rule_signals: list[Signal] = []
        for s in self.rule_strategies:
            sig = s.generate_entry_signal(netuid, features, snapshot)
            if sig is not None:
                rule_signals.append(sig)
        best_rule = max(rule_signals, key=lambda s: s.strength) if rule_signals else None
        rule_strength = best_rule.strength if best_rule else 0.0

        tf_sig = self.timesfm_strat.generate_entry_signal(netuid, features, snapshot)
        tf_strength = tf_sig.strength if tf_sig else 0.0

        if c.combo_require_rule_agreement:
            if best_rule is None or tf_sig is None:
                return None

        combined = rule_strength * c.combo_rules_weight + tf_strength * c.combo_timesfm_weight
        if combined < c.combo_min_combined_score:
            return None
        if combined <= 0:
            return None

        parts = []
        if best_rule:
            parts.append(f"{best_rule.strategy.value} ({best_rule.strength:.2f})")
        if tf_sig:
            r = features.timesfm_forecast_24h_return
            conf = features.timesfm_forecast_confidence
            if r is not None and conf is not None:
                parts.append(f"timesfm +{r*100:.2f}% (conf {conf:.2f})")
        reason = f"Combo entry on SN{netuid}: " + " + ".join(parts) + f" = combined {combined:.2f}"

        return Signal(
            timestamp=snapshot.timestamp,
            netuid=netuid,
            direction=Direction.BUY,
            strategy=self.name(),
            strength=min(combined, 1.0),
            reason=reason,
            features=features.to_dict(),
        )

    def generate_exit_signal(
        self, netuid: int, features: Features, snapshot: Snapshot, position: Position
    ) -> Optional[Signal]:
        c = self.config
        hours_held = position.hold_duration_hours(snapshot.timestamp)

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

        tf_exit = self.timesfm_strat.generate_exit_signal(netuid, features, snapshot, position)
        if tf_exit is not None:
            return tf_exit

        for s in self.rule_strategies:
            sig = s.generate_exit_signal(netuid, features, snapshot, position)
            if sig is not None:
                return sig
        return None
