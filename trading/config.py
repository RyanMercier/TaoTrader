"""Configuration for the trading system.

All tunable parameters live in TradingConfig. Defaults are reasonable starting
points — tune per regime and per strategy.
"""

from dataclasses import dataclass, field


@dataclass
class TradingConfig:
    """All configurable parameters for the trading system."""

    # === Data Source ===
    db_path: str = "data/opentao.db"
    opentao_api_url: str = "http://localhost:8009"

    # === Universe Filter ===
    min_pool_depth_tao: float = 50.0
    min_subnet_age_days: int = 14
    min_snapshots: int = 48
    exclude_netuids: list[int] = field(default_factory=lambda: [0])

    # === Position Sizing ===
    max_position_pct_of_pool: float = 0.02
    max_slippage_pct: float = 0.03

    # === Portfolio Risk ===
    initial_capital_tao: float = 100.0
    max_positions: int = 10
    max_single_position_pct: float = 0.20
    reserve_pct: float = 0.20
    daily_loss_limit_pct: float = 0.10

    # === Rate Limit ===
    blocks_per_cooldown: int = 360
    num_hotkeys: int = 1

    # === Hold Period ===
    default_hold_hours: int = 168
    max_hold_hours: int = 720

    # === Stake Velocity Strategy ===
    sv_velocity_window_hours: int = 24
    sv_velocity_threshold: float = 0.03
    sv_price_lag_threshold: float = 0.01
    sv_extended_window_hours: int = 72
    sv_min_pool_depth: float = 100.0

    # === Mean Reversion Strategy ===
    mr_zscore_window_hours: int = 168
    mr_entry_zscore: float = -1.5
    mr_exit_zscore: float = 0.0
    mr_require_positive_velocity: bool = True

    # === Momentum Strategy ===
    mo_price_window_hours: int = 72
    mo_min_price_gain: float = 0.05
    mo_min_velocity: float = 0.02
    mo_max_volatility: float = 0.10

    # === Drain Detection ===
    dd_velocity_threshold: float = -0.03
    dd_consecutive_epochs: int = 3
    dd_min_hold_hours: float = 6.0  # Don't fire on positions younger than this —
                                     # short-duration strategies (STMC) have their
                                     # own stops and get hurt by premature drain exits.

    # === Short-Term Momentum Continuation (STMC) ===
    # Thesis: 30-min log-returns are positively autocorrelated (lag-1 ~0.12-0.22
    # across SN3/4/64/120). A short (90-min) positive price move predicts a
    # continuation over the next ~4-8h. Enter on the move, exit after a fixed
    # hold or on an intraday drawdown. With zero swap fees, the edge survives.
    stmc_signal_window_bars: int = 3          # 90 minutes of 30-min snapshots
    stmc_entry_threshold: float = 0.003       # Require 90m return > +0.30%
    stmc_strong_threshold: float = 0.01       # 1% fills the strength bar
    stmc_hold_bars: int = 8                   # Target hold ~4h (8 bars)
    stmc_stop_loss_pct: float = -0.03         # Hard exit if position down >3% intraday
    stmc_take_profit_pct: float = 0.05        # Lock in a 5% bagger immediately
    stmc_max_entry_pm_24h: float = 0.15       # Don't chase — skip if +15% already
    stmc_min_pool_depth: float = 500.0        # Use a higher floor; deep pools only

    # === Vol-Normalized STMC (VSTMC) ===
    # Threshold is a sigma-multiple of 90m vol (scaled from 7d per-bar vol).
    # A 1.5σ move is meaningfully above random walk noise; 3σ fills the
    # strength bar.
    vstmc_entry_sigma: float = 1.5
    vstmc_strong_sigma: float = 3.0
    vstmc_min_vol_bar: float = 0.0015  # 0.15%/bar — skip dead series

    # === Cross-Sectional STMC (XSTMC) ===
    # Only take the top K subnets (by 90m return) at each tick. Concentrates
    # capital on the current single-best opportunity across the universe.
    xstmc_top_k: int = 2

    # === TimesFM ===
    timesfm_enabled: bool = False
    timesfm_model_name: str = "google/timesfm-2.0-500m-pytorch"
    timesfm_context_length: int = 512
    timesfm_horizon: int = 48
    timesfm_confidence_threshold: float = 0.6
    timesfm_device: str = "cuda"

    # === Combo Strategy ===
    combo_require_rule_agreement: bool = True
    combo_timesfm_weight: float = 0.3
    combo_rules_weight: float = 0.7
    combo_min_combined_score: float = 0.5

    # === Paper Trading ===
    paper_poll_interval_seconds: int = 1800
    paper_state_file: str = "data/paper_state.json"
    paper_trade_log: str = "data/paper_trades.json"
    paper_dashboard_path: str = "data/paper_dashboard.html"
