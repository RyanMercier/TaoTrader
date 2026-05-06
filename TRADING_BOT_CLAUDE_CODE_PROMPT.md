# Bittensor Subnet Alpha Token Trading System

## READ THIS ENTIRE PROMPT BEFORE WRITING ANY CODE

You are building a trading system for Bittensor subnet alpha tokens. The system sits on top of an existing project called **OpenTaoAPI** which already handles data collection and chain queries. Read the existing codebase first, then build the trading module as a separate package within the same repo.

---

## STEP 0: Read the Existing Codebase

Before writing ANY code, read and understand these files. They define the data layer you're building on:

```
api/services/database.py        # SQLite schema, query methods — THIS IS YOUR DATA SOURCE
api/services/calculations.py    # BLOCKS_PER_DAY=7200, emission math, alpha_to_tao()
api/services/chain_client.py    # AsyncSubtensor wrapper — understand how chain queries work
api/config.py                   # Settings pattern (pydantic-settings, .env)
api/models/schemas.py           # All response models — understand the data shapes
scripts/backfill.py             # How historical data gets into the DB
api/main.py                     # Live poller (_snapshot_all_subnets) — understand what's collected
```

### The Database You're Reading From

The SQLite database at `data/opentao.db` has this table:

```sql
CREATE TABLE subnet_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    block INTEGER NOT NULL,
    timestamp TEXT NOT NULL,           -- ISO 8601 UTC
    netuid INTEGER NOT NULL,
    alpha_price_tao REAL,              -- spot price: tao_in / alpha_in
    tao_price_usd REAL,               -- TAO/USDT from MEXC (0.0 for backfilled data)
    tao_in REAL,                       -- TAO reserves in AMM pool
    alpha_in REAL,                     -- Alpha token reserves in AMM pool
    total_stake REAL,                  -- Total alpha staked (only if backfilled with --full)
    emission_rate REAL,                -- Total emission rate (only if backfilled with --full)
    validator_count INTEGER,
    neuron_count INTEGER,
    UNIQUE(block, netuid)
);
```

Snapshots are at ~30-minute resolution (every 360 blocks = 1 epoch). The database currently contains ~110 days of data for the top 25 subnets by market cap.

---

## BITTENSOR dTAO MECHANICS — YOU MUST GET THIS RIGHT

Every calculation in the system depends on understanding these mechanics. Errors here make the entire backtester useless.

### Constant Product AMM (x × y = k)

Each subnet has a liquidity pool. `tao_in` = TAO reserves, `alpha_in` = alpha token reserves. The invariant is `k = tao_in × alpha_in`.

**Spot price (before any trade):**
```
alpha_price_tao = tao_in / alpha_in
```

**Buying alpha (staking TAO into a subnet):**
When you send `dx` TAO into the pool, you receive alpha tokens. The pool absorbs your TAO and releases alpha:
```python
def buy_alpha(dx_tao: float, tao_in: float, alpha_in: float) -> dict:
    """Stake dx_tao TAO, receive alpha tokens."""
    k = tao_in * alpha_in                                    # invariant
    new_tao_in = tao_in + dx_tao                             # pool absorbs your TAO
    new_alpha_in = k / new_tao_in                            # invariant preserved
    alpha_received = alpha_in - new_alpha_in                 # what comes out of the pool
    
    spot_price = tao_in / alpha_in                           # price before trade
    effective_price = dx_tao / alpha_received                # what you actually paid per alpha
    slippage_pct = (effective_price / spot_price) - 1.0      # always positive for buys
    
    return {
        "alpha_received": alpha_received,
        "spot_price": spot_price,
        "effective_price": effective_price,
        "slippage_pct": slippage_pct,
        "new_tao_in": new_tao_in,
        "new_alpha_in": new_alpha_in,
    }
```

**Selling alpha (unstaking from a subnet):**
When you send `da` alpha back to the pool, you receive TAO:
```python
def sell_alpha(da_alpha: float, tao_in: float, alpha_in: float) -> dict:
    """Unstake da_alpha alpha tokens, receive TAO."""
    k = tao_in * alpha_in
    new_alpha_in = alpha_in + da_alpha                       # pool absorbs your alpha
    new_tao_in = k / new_alpha_in                            # invariant preserved
    tao_received = tao_in - new_tao_in                       # what comes out
    
    spot_price = tao_in / alpha_in
    effective_price = tao_received / da_alpha                # what you got per alpha
    slippage_pct = 1.0 - (effective_price / spot_price)      # always positive for sells
    
    return {
        "tao_received": tao_received,
        "spot_price": spot_price,
        "effective_price": effective_price,
        "slippage_pct": slippage_pct,
        "new_tao_in": new_tao_in,
        "new_alpha_in": new_alpha_in,
    }
```

**Slippage scales with trade size relative to pool depth:**
- 1% of pool → ~1% slippage
- 5% of pool → ~5.3% slippage  
- 10% of pool → ~11% slippage
- 20% of pool → ~25% slippage

Position sizing relative to `tao_in` is critical. Always cap trades.

### Zero Trading Fees

Unlike Uniswap, there are NO swap fees on Bittensor AMM trades. Do NOT subtract any fee. Every basis point of alpha is real.

### Rate Limits — The 72-Minute Constraint

- **1 stake/unstake transaction per 360 blocks per hotkey** (~72 minutes at 12s/block)
- Multiple hotkeys can trade in parallel
- Transaction ordering within a block is RANDOM (no front-running possible)
- The backtester and paper trader MUST enforce this constraint
- If a hotkey traded at block N, it cannot trade again until block N + 360

### Taoflow Emission Model (November 2025 onward)

- Subnet emissions are determined by **net TAO inflow from staking**, not by token price
- Uses an **EMA with 30-day half-life** — sustained staking for 30 days moves the EMA halfway
- Rising `tao_in` → rising emissions → attracts more stake → positive feedback
- Falling `tao_in` → falling emissions → death spiral risk
- **Stake velocity** (rate of change of `tao_in`) is the single most important signal

### Regime Periods

```python
def get_regime(timestamp_str: str) -> str:
    """Classify timestamp into emission regime."""
    if timestamp_str < "2025-11-01T00:00:00":
        return "price_based"              # Pre-Taoflow
    elif timestamp_str < "2025-12-12T00:00:00":
        return "taoflow_prehalving"       # Taoflow, 7200 TAO/day
    else:
        return "taoflow_posthalving"      # Taoflow, 3600 TAO/day (current)
```

The backtester must tag snapshots with regime and allow filtering. Strategies that depend on Taoflow mechanics (like stake velocity) should only run on post-November data.

### December 2025 Halving

Daily TAO emissions dropped from 7200 to 3600. If using emission_rate as a feature, normalize to percentage of total network emissions rather than absolute TAO.

---

## WHAT TO BUILD

### Directory Structure

```
trading/
├── __init__.py
├── config.py                  # TradingConfig dataclass
├── models.py                  # Core data structures (Snapshot, Signal, Trade, Position, etc.)
├── data.py                    # DataLoader — reads from OpenTaoAPI's SQLite
├── amm.py                     # AMM math — slippage, position sizing, pool simulation
├── features.py                # FeatureEngine — rolling features from snapshots
├── strategies/
│   ├── __init__.py
│   ├── base.py                # Strategy base class / protocol
│   ├── stake_velocity.py      # Stake velocity front-running strategy
│   ├── mean_reversion.py      # Price mean reversion strategy
│   ├── momentum.py            # Price + liquidity momentum strategy
│   ├── drain_detector.py      # Liquidity drain exit signal
│   ├── timesfm_strategy.py    # TimesFM forecast-based strategy
│   └── combo.py               # Combined strategy (rules + TimesFM)
├── risk.py                    # RiskManager — position limits, guardrails
├── portfolio.py               # PortfolioTracker — positions, P&L, trade log
├── backtester.py              # Historical replay engine
├── paper_trader.py            # Live paper trading against real chain data
├── report.py                  # Backtest performance reports
├── dashboard.py               # HTML dashboard generation (equity curve, trades, positions)
├── timesfm_wrapper.py         # TimesFM model wrapper
└── cli.py                     # CLI entry point
```

Do NOT modify any existing files in `api/`, `scripts/`, or `frontend/`.

---

## MODULE SPECIFICATIONS

### `trading/config.py`

```python
from dataclasses import dataclass, field

@dataclass
class TradingConfig:
    """All configurable parameters for the trading system."""
    
    # === Data Source ===
    db_path: str = "data/opentao.db"
    opentao_api_url: str = "http://localhost:8009"    # For paper trader live data
    
    # === Universe Filter ===
    min_pool_depth_tao: float = 50.0          # Ignore subnets with tao_in below this
    min_subnet_age_days: int = 14             # Ignore subnets younger than this
    min_snapshots: int = 48                   # Need 24h of history minimum (at 30min intervals)
    exclude_netuids: list[int] = field(default_factory=lambda: [0])
    
    # === Position Sizing ===
    max_position_pct_of_pool: float = 0.02    # Never stake more than 2% of tao_in
    max_slippage_pct: float = 0.03            # Reject any trade with >3% slippage
    
    # === Portfolio Risk ===
    initial_capital_tao: float = 100.0
    max_positions: int = 10
    max_single_position_pct: float = 0.20     # Max 20% of portfolio in one subnet
    reserve_pct: float = 0.20                 # Keep 20% as dry powder
    daily_loss_limit_pct: float = 0.10        # Stop opening new positions if down 10% today
    
    # === Rate Limit ===
    blocks_per_cooldown: int = 360            # 1 trade per 360 blocks per hotkey
    num_hotkeys: int = 1                      # Simulated hotkey count
    
    # === Hold Period ===
    default_hold_hours: int = 168             # 7 day default hold
    max_hold_hours: int = 720                 # 30 day max hold — force close after this
    
    # === Stake Velocity Strategy ===
    sv_velocity_window_hours: int = 24
    sv_velocity_threshold: float = 0.03       # 3% tao_in growth
    sv_price_lag_threshold: float = 0.01      # Price moved less than 1%
    sv_extended_window_hours: int = 72        # Confirm with 72h trend
    sv_min_pool_depth: float = 100.0
    
    # === Mean Reversion Strategy ===
    mr_zscore_window_hours: int = 168         # 7-day window for z-score
    mr_entry_zscore: float = -1.5             # Buy when 1.5 std below mean
    mr_exit_zscore: float = 0.0               # Sell when back to mean
    mr_require_positive_velocity: bool = True # Don't buy into a draining pool
    
    # === Momentum Strategy ===
    mo_price_window_hours: int = 72           # 3-day price momentum
    mo_min_price_gain: float = 0.05           # 5% minimum gain
    mo_min_velocity: float = 0.02             # Pool must be growing
    mo_max_volatility: float = 0.10           # Not just noise
    
    # === Drain Detection (Exit Signal) ===
    dd_velocity_threshold: float = -0.03      # 3% tao_in drop triggers exit
    dd_consecutive_epochs: int = 3            # Must sustain for 3 consecutive snapshots
    
    # === TimesFM ===
    timesfm_enabled: bool = False             # Must explicitly enable
    timesfm_model_name: str = "google/timesfm-2.0-500m-pytorch"
    timesfm_context_length: int = 512         # Number of historical points to feed
    timesfm_horizon: int = 48                 # 48 half-hours = 24 hour forecast
    timesfm_confidence_threshold: float = 0.6 # Min confidence to act on forecast
    timesfm_device: str = "cuda"              # "cuda" or "cpu"
    
    # === Combo Strategy ===
    combo_require_rule_agreement: bool = True  # Rules must agree with TimesFM
    combo_timesfm_weight: float = 0.3          # Weight for TimesFM in combined score
    combo_rules_weight: float = 0.7            # Weight for rule-based signals
    combo_min_combined_score: float = 0.5      # Minimum combined score to trade
    
    # === Paper Trading ===
    paper_poll_interval_seconds: int = 1800    # Check every 30 min
    paper_state_file: str = "data/paper_state.json"
    paper_trade_log: str = "data/paper_trades.json"
```

### `trading/models.py`

Use dataclasses throughout. Keep it lightweight.

```python
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum

class Direction(Enum):
    BUY = "buy"
    SELL = "sell"

class StrategyName(Enum):
    STAKE_VELOCITY = "stake_velocity"
    MEAN_REVERSION = "mean_reversion"
    MOMENTUM = "momentum"
    DRAIN_EXIT = "drain_exit"
    TIMESFM = "timesfm"
    COMBO = "combo"
    HOLD_TIMEOUT = "hold_timeout"       # Forced exit after max hold
    MANUAL = "manual"

@dataclass
class Snapshot:
    """Single point-in-time state of a subnet."""
    block: int
    timestamp: datetime
    netuid: int
    alpha_price_tao: float
    tao_price_usd: float
    tao_in: float
    alpha_in: float
    total_stake: float
    emission_rate: float
    validator_count: int
    neuron_count: int
    regime: str                        # "price_based" | "taoflow_prehalving" | "taoflow_posthalving"

@dataclass
class Features:
    """Computed features for a subnet at a point in time."""
    netuid: int
    timestamp: datetime
    
    # Stake velocity
    stake_velocity_24h: float | None = None     # pct change in tao_in over 24h
    stake_velocity_72h: float | None = None
    stake_velocity_7d: float | None = None
    
    # Price momentum
    price_momentum_24h: float | None = None     # pct change in alpha_price_tao
    price_momentum_72h: float | None = None
    price_momentum_7d: float | None = None
    
    # Divergence
    velocity_price_divergence: float | None = None   # stake_velocity_24h - price_momentum_24h
    
    # Mean reversion
    price_zscore_7d: float | None = None        # (price - mean_7d) / std_7d
    price_zscore_30d: float | None = None
    
    # Pool health
    pool_depth_tao: float | None = None
    pool_depth_change_24h: float | None = None
    alpha_in_change_24h: float | None = None
    
    # Volatility
    price_volatility_7d: float | None = None    # std of 30-min returns over 7 days
    price_volatility_30d: float | None = None
    
    # Cross-subnet context
    relative_pool_rank: float | None = None     # percentile among all subnets
    
    # Regime
    regime: str | None = None
    
    # TimesFM (populated only when enabled)
    timesfm_forecast_24h_return: float | None = None   # predicted 24h price change
    timesfm_forecast_confidence: float | None = None   # model confidence (from quantiles)
    timesfm_forecast_direction: float | None = None    # +1 bullish, -1 bearish, 0 neutral
    
    def to_dict(self) -> dict:
        """Convert to dict, useful for logging."""
        return {k: v for k, v in self.__dict__.items() if v is not None}

@dataclass
class Signal:
    """A trading signal from a strategy."""
    timestamp: datetime
    netuid: int
    direction: Direction
    strategy: StrategyName
    strength: float                    # 0.0 to 1.0
    reason: str                        # Human-readable explanation
    features: dict                     # Feature snapshot that triggered this

@dataclass
class Trade:
    """An executed (or simulated) trade."""
    id: str                            # UUID
    timestamp: datetime
    block: int
    netuid: int
    direction: Direction
    strategy: StrategyName
    tao_amount: float                  # TAO staked (buy) or received (sell)
    alpha_amount: float                # Alpha received (buy) or sold (sell)
    spot_price: float                  # Price before trade
    effective_price: float             # Price after slippage
    slippage_pct: float
    signal_strength: float
    hotkey_id: int                     # Which hotkey executed this
    
    # For sell trades — P&L relative to entry
    entry_price: float | None = None
    pnl_tao: float | None = None
    pnl_pct: float | None = None
    hold_duration_hours: float | None = None

@dataclass
class Position:
    """An open position in a subnet."""
    netuid: int
    entry_time: datetime
    entry_block: int
    entry_price: float                 # Effective entry price after slippage
    alpha_amount: float
    tao_invested: float
    strategy: StrategyName
    hotkey_id: int
    
    def current_value_tao(self, tao_in: float, alpha_in: float) -> float:
        """What we'd get if we sold now, accounting for exit slippage."""
        if alpha_in <= 0 or tao_in <= 0:
            return 0.0
        k = tao_in * alpha_in
        new_alpha_in = alpha_in + self.alpha_amount
        new_tao_in = k / new_alpha_in
        return tao_in - new_tao_in
    
    def unrealized_pnl_tao(self, tao_in: float, alpha_in: float) -> float:
        return self.current_value_tao(tao_in, alpha_in) - self.tao_invested
    
    def unrealized_pnl_pct(self, tao_in: float, alpha_in: float) -> float:
        if self.tao_invested <= 0:
            return 0.0
        return self.unrealized_pnl_tao(tao_in, alpha_in) / self.tao_invested
    
    def hold_duration_hours(self, current_time: datetime) -> float:
        return (current_time - self.entry_time).total_seconds() / 3600

@dataclass
class PortfolioState:
    """Complete portfolio state at a point in time."""
    timestamp: datetime
    free_tao: float
    positions: dict[int, Position]     # netuid -> Position
    total_value_tao: float
    total_pnl_tao: float               # vs initial capital
    total_pnl_pct: float
    num_trades: int
    peak_value_tao: float              # For drawdown calculation
    drawdown_pct: float                # Current drawdown from peak
```

### `trading/data.py` — DataLoader

Reads directly from the OpenTaoAPI SQLite database. Synchronous (uses `sqlite3`, not `aiosqlite`). Read-only — never write to this database.

```python
class DataLoader:
    def __init__(self, db_path: str): ...
    
    def load_snapshots(self, netuid: int, start: str = None, end: str = None) -> list[Snapshot]:
        """Load snapshots for one subnet, sorted by block ascending.
        Adds regime field based on timestamp.
        start/end are ISO 8601 strings."""
    
    def load_all_snapshots(self, start: str = None, end: str = None,
                           netuids: list[int] = None) -> dict[int, list[Snapshot]]:
        """Load snapshots for multiple subnets. Returns {netuid: [snapshots]}.
        If netuids is None, load all available."""
    
    def get_available_netuids(self) -> list[int]:
        """Which subnets have data."""
    
    def get_data_range(self, netuid: int = None) -> tuple[str, str]:
        """Earliest and latest timestamp. If netuid is None, across all data."""
    
    def get_snapshot_counts(self) -> dict[int, int]:
        """Returns {netuid: count} for all subnets."""
    
    def get_closest_snapshot(self, netuid: int, timestamp: datetime) -> Snapshot | None:
        """Find snapshot closest to timestamp (for cross-subnet lookups)."""
    
    def get_all_netuids_at_time(self, timestamp: datetime) -> dict[int, Snapshot]:
        """Get the latest snapshot for every subnet at or before timestamp.
        Used for cross-subnet features like relative_pool_rank."""
```

### `trading/amm.py` — AMM Math Module

Implement exactly as described in the mechanics section. Also include:

```python
def max_tao_for_slippage(max_slippage: float, tao_in: float, alpha_in: float) -> float:
    """Maximum TAO that can be staked while keeping slippage under max_slippage.
    
    For a constant product AMM:
        slippage = effective_price / spot_price - 1
        effective_price = dx / (alpha_in - k/(tao_in + dx))
        spot_price = tao_in / alpha_in
    
    Solve for dx given max_slippage. Use binary search if closed form is complex.
    """

def simulate_roundtrip(tao_in_entry: float, alpha_in_entry: float,
                       tao_in_exit: float, alpha_in_exit: float,
                       tao_amount: float) -> dict:
    """Simulate a full buy-then-sell roundtrip.
    
    IMPORTANT: Entry uses entry-time pool state. Exit uses exit-time pool state.
    The pool changes between entry and exit due to other participants.
    
    Returns:
        alpha_bought, entry_slippage_pct,
        tao_received, exit_slippage_pct,
        net_pnl_tao, net_return_pct, total_slippage_cost_tao
    """
```

### `trading/features.py` — Feature Engine

```python
class FeatureEngine:
    """Computes trading features from subnet snapshot history.
    
    ALL COMPUTATIONS MUST BE STRICTLY CAUSAL.
    At index i, you may only use snapshots[0] through snapshots[i].
    Using snapshots[i+1] or later is lookahead bias and will make
    backtests look great and live trading fail.
    """
    
    def compute(self, snapshots: list[Snapshot], current_idx: int,
                all_subnets_at_time: dict[int, Snapshot] = None) -> Features:
        """Compute all features for snapshots[current_idx].
        
        Args:
            snapshots: Full history for this subnet, sorted by block ascending
            current_idx: Index of the current snapshot
            all_subnets_at_time: Optional cross-subnet data for relative features
        
        Returns Features with None for any feature that can't be computed
        (not enough history).
        """
```

**Feature computation details:**

For rolling windows, count snapshots backward from current_idx. At 30-minute resolution:
- 24 hours = 48 snapshots
- 72 hours = 144 snapshots
- 7 days = 336 snapshots
- 30 days = 1440 snapshots

If there aren't enough prior snapshots to fill a window, set that feature to None.

**Percentage change features** (stake_velocity, price_momentum):
```python
pct_change = (current_value - past_value) / past_value
```
where past_value is the value N snapshots ago.

**Z-score features:**
```python
values = [s.alpha_price_tao for s in snapshots[start:current_idx+1]]
mean = sum(values) / len(values)
std = (sum((v - mean)**2 for v in values) / len(values)) ** 0.5
zscore = (current_price - mean) / std if std > 0 else 0.0
```

**Volatility:**
```python
returns = [(snapshots[i].alpha_price_tao / snapshots[i-1].alpha_price_tao) - 1
           for i in range(start+1, current_idx+1)]
volatility = std(returns)
```

**Relative pool rank:**
```python
if all_subnets_at_time:
    all_depths = sorted(s.tao_in for s in all_subnets_at_time.values())
    rank = bisect_left(all_depths, current_snapshot.tao_in) / len(all_depths)
```

Use numpy for std/mean if available, but pure Python is fine too. Do NOT use pandas.

### `trading/strategies/base.py`

```python
from abc import ABC, abstractmethod

class Strategy(ABC):
    """Base class for all trading strategies."""
    
    @abstractmethod
    def name(self) -> StrategyName: ...
    
    @abstractmethod
    def generate_entry_signal(self, netuid: int, features: Features,
                              snapshot: Snapshot) -> Signal | None:
        """Return a BUY signal or None."""
    
    @abstractmethod
    def generate_exit_signal(self, netuid: int, features: Features,
                             snapshot: Snapshot, position: Position) -> Signal | None:
        """Return a SELL signal for an existing position, or None."""
    
    def can_run_in_regime(self, regime: str) -> bool:
        """Override to restrict strategy to specific regimes."""
        return True
```

### `trading/strategies/stake_velocity.py`

**Entry logic:**
- `stake_velocity_24h > sv_velocity_threshold` (tao_in growing at least 3%)
- `price_momentum_24h < sv_price_lag_threshold` (price hasn't caught up, <1%)
- `velocity_price_divergence > 0` (stake leading price)
- `stake_velocity_72h > 0` (not a one-snapshot fluke — sustained over 3 days)
- `pool_depth_tao > sv_min_pool_depth`
- Regime is `taoflow_prehalving` or `taoflow_posthalving`

**Strength:** `min(velocity_price_divergence / 0.05, 1.0)` — divergences above 5% get max strength.

**Exit logic:**
- Hold period exceeded (`default_hold_hours`)
- OR `stake_velocity_24h < -0.02` (pool starting to drain)
- OR `price_momentum_24h > 0.10` (price caught up, take profit on 10%+ move)

**Reason strings:** Include the actual feature values. Example: "Stake velocity 4.2% outpacing price 0.3% on SN64 (divergence: 3.9%, 72h velocity: 2.1%)"

### `trading/strategies/mean_reversion.py`

**Entry logic:**
- `price_zscore_7d < mr_entry_zscore` (e.g., -1.5 — price well below 7d mean)
- `stake_velocity_24h >= 0` if `mr_require_positive_velocity` (don't buy into a drain)
- `pool_depth_tao > min_pool_depth_tao`
- `price_volatility_7d > 0.01` (there IS volatility to revert — flat prices don't mean-revert)

**Strength:** `min(abs(price_zscore_7d) / 3.0, 1.0)`

**Exit logic:**
- `price_zscore_7d > mr_exit_zscore` (price reverted back to mean)
- OR hold period exceeded
- OR drain detected

### `trading/strategies/momentum.py`

**Entry logic:**
- `price_momentum_72h > mo_min_price_gain` (5%+ gain over 3 days)
- `stake_velocity_72h > mo_min_velocity` (pool depth growing too — not just a pump)
- `price_volatility_7d < mo_max_volatility` (steady climb, not noise)
- `pool_depth_tao > min_pool_depth_tao`

**Strength:** `min(price_momentum_72h / 0.15, 1.0)` — 15%+ 3-day momentum gets max strength.

**Exit logic:**
- `price_momentum_24h < -0.03` (momentum reversed)
- OR hold period exceeded

### `trading/strategies/drain_detector.py`

This is an EXIT-ONLY strategy. It generates sell signals for positions you already hold.

**Exit logic:**
- `stake_velocity_24h < dd_velocity_threshold` for `dd_consecutive_epochs` consecutive snapshots
- This means tracking state: the drain detector needs to count how many consecutive snapshots show draining for each netuid

**Strength:** `min(abs(stake_velocity_24h) / 0.10, 1.0)` — faster drains get higher urgency.

**Reason:** "Liquidity drain detected on SN{netuid}: tao_in dropping {velocity}%/24h for {n} consecutive epochs"

### `trading/strategies/timesfm_strategy.py`

Uses Google's TimesFM foundation model for time series forecasting as a signal source.

**Entry logic:**
- `timesfm_forecast_24h_return > 0.02` (model predicts >2% gain in 24h)
- `timesfm_forecast_confidence > timesfm_confidence_threshold`
- `timesfm_forecast_direction > 0` (bullish)
- `pool_depth_tao > min_pool_depth_tao`

**Exit logic:**
- `timesfm_forecast_24h_return < -0.01` (model predicts decline)
- OR hold period exceeded

**Strength:** `timesfm_forecast_confidence * min(timesfm_forecast_24h_return / 0.05, 1.0)`

This strategy requires `timesfm_enabled = True` in config.

### `trading/strategies/combo.py`

The combo strategy combines rule-based signals with TimesFM forecasts. This is the primary strategy for live use.

**Entry logic:**

1. Run all rule-based strategies (stake_velocity, mean_reversion, momentum). Collect any BUY signals.
2. Run TimesFM forecast.
3. **If `combo_require_rule_agreement` is True:**
   - At least one rule-based strategy must generate a BUY signal AND TimesFM must be bullish
   - Combined score = `(best_rule_strength * combo_rules_weight) + (timesfm_strength * combo_timesfm_weight)`
   - Only trade if combined score > `combo_min_combined_score`
4. **If `combo_require_rule_agreement` is False:**
   - Either rules OR TimesFM can trigger independently
   - But the combined score is still weighted and must exceed threshold

**Exit logic:**
- Any exit signal from drain_detector triggers immediate exit (safety first)
- TimesFM bearish forecast triggers exit if confidence is high
- Rule-based exit conditions apply normally
- Hold timeout always applies

**Strength:** The weighted combined score.

**Reason:** Include which sub-strategies agreed and what TimesFM predicted. Example: "Combo entry on SN64: stake_velocity (0.72) + timesfm_24h_forecast +3.1% (confidence 0.81) = combined 0.75"

### `trading/timesfm_wrapper.py`

```python
class TimesFMWrapper:
    """Wrapper around Google's TimesFM model for price forecasting.
    
    TimesFM is a foundation model pretrained on 100B+ time points.
    It does zero-shot forecasting — no fine-tuning needed.
    We feed it alpha price history and get back a forecast.
    """
    
    def __init__(self, config: TradingConfig):
        self.config = config
        self.model = None
        self._loaded = False
    
    def load_model(self):
        """Lazy-load the model. Only call when timesfm_enabled is True.
        
        Install: pip install timesfm-nightly torch
        
        Load the model:
            import timesfm
            self.model = timesfm.TimesFm(
                hparams=timesfm.TimesFmHparams(
                    per_core_batch_size=32,
                    horizon_len=self.config.timesfm_horizon,
                    input_patch_len=32,
                    output_patch_len=128,
                ),
                checkpoint=timesfm.TimesFmCheckpoint(
                    huggingface_repo_id=self.config.timesfm_model_name
                ),
            )
        
        Handle ImportError gracefully — if timesfm isn't installed, 
        raise a clear error message.
        """
    
    def forecast(self, price_history: list[float]) -> dict:
        """Generate a forecast from price history.
        
        Args:
            price_history: List of alpha_price_tao values, chronological order.
                          Length should be config.timesfm_context_length.
                          If shorter, pad or use what's available.
        
        Process:
        1. Normalize the input (the model works better with normalized data):
           - Divide all values by the last value to get relative prices
        2. Call model.forecast():
           - point_forecast = model output (median prediction)
           - quantile_forecasts at [0.1, 0.5, 0.9] for confidence bands
        3. Denormalize the output (multiply back by last price)
        4. Compute metrics:
           - forecast_return = (forecast_price_24h / current_price) - 1
           - confidence = 1 - (q90 - q10) / current_price  (tighter bands = higher confidence, capped 0-1)
           - direction = sign of forecast_return
        
        Returns:
            {
                "forecast_prices": list[float],     # Full horizon forecast
                "forecast_24h_return": float,        # Predicted return over 24h
                "confidence": float,                 # 0-1
                "direction": float,                  # +1, -1, or 0
                "upper_bound_24h": float,            # 90th percentile at 24h
                "lower_bound_24h": float,            # 10th percentile at 24h
            }
        """
    
    def forecast_for_features(self, snapshots: list[Snapshot], current_idx: int) -> dict:
        """Extract price history from snapshots and run forecast.
        
        Uses snapshots[max(0, current_idx - context_length):current_idx+1]
        to build the price history. Strictly causal.
        
        Returns dict with keys matching Features timesfm fields.
        """
```

**IMPORTANT:** TimesFM is an optional dependency. The system must work perfectly without it. When `timesfm_enabled` is False, the TimesFM strategy and combo strategy (in TimesFM mode) simply don't run. Guard all TimesFM imports behind try/except.

### `trading/risk.py`

```python
class RiskManager:
    def __init__(self, config: TradingConfig): ...
    
    def check_entry(self, signal: Signal, portfolio: PortfolioState,
                    snapshot: Snapshot) -> tuple[bool, str, float]:
        """Can we open this position?
        
        Checks in order:
        1. Already holding this subnet? → reject
        2. At max positions? → reject
        3. Daily loss limit hit? → reject
        4. Compute max TAO amount from:
           a. Available capital: (free_tao - reserve) / remaining_slots
           b. Pool depth limit: max_position_pct_of_pool * tao_in
           c. Portfolio concentration: max_single_position_pct * total_value_tao
           d. Slippage limit: max_tao_for_slippage(max_slippage_pct, tao_in, alpha_in)
           e. Take minimum of all
        5. Scale by signal strength: amount *= signal.strength
        6. If amount < 0.1 TAO → reject (too small to bother)
        
        Returns (allowed, reason_if_rejected, tao_amount)
        """
    
    def check_exit(self, position: Position, features: Features,
                   snapshot: Snapshot) -> tuple[bool, str]:
        """Should we force-close this position?
        
        Checks:
        1. Exceeded max_hold_hours → force close
        2. Daily loss limit checks
        
        Returns (should_exit, reason)
        """
    
    def compute_daily_pnl(self, portfolio: PortfolioState,
                          start_of_day_value: float) -> float:
        """Current day's P&L as percentage."""
```

### `trading/portfolio.py`

```python
import uuid

class PortfolioTracker:
    def __init__(self, config: TradingConfig):
        self.config = config
        self.free_tao = config.initial_capital_tao
        self.positions: dict[int, Position] = {}
        self.trades: list[Trade] = []
        self.value_history: list[PortfolioState] = []
        self.peak_value = config.initial_capital_tao
        
        # Hotkey cooldown tracking: {hotkey_id: last_trade_block}
        self.hotkey_cooldowns: dict[int, int] = {
            i: 0 for i in range(config.num_hotkeys)
        }
    
    def get_available_hotkey(self, current_block: int) -> int | None:
        """Find a hotkey that's past its cooldown.
        Returns hotkey_id or None if all are on cooldown."""
        for hk_id, last_block in self.hotkey_cooldowns.items():
            if current_block >= last_block + self.config.blocks_per_cooldown:
                return hk_id
        return None
    
    def execute_buy(self, signal: Signal, tao_amount: float,
                    snapshot: Snapshot, hotkey_id: int) -> Trade:
        """Execute a buy trade. MUST compute slippage via AMM math.
        Updates free_tao, creates Position, logs Trade, updates hotkey cooldown."""
    
    def execute_sell(self, netuid: int, snapshot: Snapshot,
                     reason: str, strategy: StrategyName) -> Trade:
        """Close a position. MUST compute exit slippage.
        Updates free_tao, removes Position, logs Trade with P&L."""
    
    def get_state(self, timestamp: datetime,
                  current_snapshots: dict[int, Snapshot]) -> PortfolioState:
        """Compute full portfolio state. Position values use AMM math (not spot price)."""
    
    def to_json(self) -> dict:
        """Serialize full state for paper trading persistence."""
    
    @classmethod
    def from_json(cls, data: dict, config: TradingConfig) -> 'PortfolioTracker':
        """Restore from saved state."""
```

### `trading/backtester.py`

```python
class Backtester:
    """Replays historical data through the full trading pipeline.
    
    The main loop processes one timestamp at a time across all subnets.
    At each timestamp:
    1. Compute features for every subnet with data
    2. Check existing positions for exit signals
    3. Generate new entry signals
    4. Execute exits first (frees capital + hotkeys)
    5. Execute entries in priority order (strongest first)
    6. Record portfolio state
    """
    
    def __init__(self, config: TradingConfig):
        self.config = config
        self.data = DataLoader(config.db_path)
        self.feature_engine = FeatureEngine()
        self.risk = RiskManager(config)
        self.portfolio = PortfolioTracker(config)
        self.strategies: list[Strategy] = []
        self.timesfm: TimesFMWrapper | None = None
        
        # Initialize strategies based on config
        self._init_strategies()
    
    def _init_strategies(self):
        """Set up active strategies. Always include drain_detector.
        Only include TimesFM/combo if enabled in config."""
        # Always active:
        self.strategies.append(StakeVelocityStrategy(self.config))
        self.strategies.append(MeanReversionStrategy(self.config))
        self.strategies.append(MomentumStrategy(self.config))
        self.strategies.append(DrainDetector(self.config))
        
        if self.config.timesfm_enabled:
            self.timesfm = TimesFMWrapper(self.config)
            self.timesfm.load_model()
            self.strategies.append(TimesFMStrategy(self.config, self.timesfm))
            self.strategies.append(ComboStrategy(self.config, self.timesfm))
    
    def run(self, start: str = None, end: str = None,
            netuids: list[int] = None, 
            regime: str = None,
            strategies: list[str] = None) -> 'BacktestResult':
        """Run the backtest.
        
        Args:
            start: ISO timestamp to start from (default: earliest data)
            end: ISO timestamp to end at (default: latest data)
            netuids: Specific subnets to trade (default: all with sufficient data)
            regime: Only trade during this regime (default: all)
            strategies: Only use these strategies (default: all active)
        
        IMPLEMENTATION RULES — VIOLATING ANY OF THESE MAKES THE BACKTEST INVALID:
        
        1. FEATURES ARE STRICTLY CAUSAL. At timestamp T, features can only use
           data from T and earlier. Never peek at T+1 or later.
        
        2. SLIPPAGE IS MANDATORY ON EVERY TRADE. Use AMM math with the pool state
           at the time of the trade. No trade at spot price.
        
        3. EXIT SLIPPAGE USES EXIT-TIME POOL STATE. The pool changes between entry
           and exit because other people are trading. Use the snapshot at exit time,
           not entry time.
        
        4. RATE LIMITS ARE ENFORCED. Track per-hotkey cooldowns. If no hotkey is
           available, the trade doesn't happen — skip it and log that it was blocked.
        
        5. SELLS BEFORE BUYS at each timestamp. This frees capital and hotkeys.
        
        6. POSITION SIZING uses the MINIMUM of all constraints (pool depth, portfolio
           concentration, slippage limit, available capital, signal strength scaling).
        
        7. At the end of the backtest, FORCE-CLOSE all remaining positions at the
           last available snapshot. Compute slippage on these forced exits too.
        """
        
        # High-level algorithm:
        #
        # 1. Load data
        # 2. Filter subnets by min_snapshots, min_pool_depth, exclude list
        # 3. Build unified timeline (sorted unique timestamps across all subnets)
        # 4. Warmup period: skip first min_snapshots timestamps (need history for features)
        # 5. Main loop over timestamps:
        #    a. Get current snapshot for each subnet
        #    b. Compute features for each subnet
        #    c. If timesfm_enabled, compute TimesFM forecasts
        #    d. For each held position: run exit strategies
        #    e. For each subnet without a position: run entry strategies
        #    f. Collect all signals, separate into exits and entries
        #    g. Sort exits by urgency (drain signals first)
        #    h. Sort entries by strength (strongest signal first)
        #    i. Execute exits
        #    j. Execute entries (checking risk + hotkey availability for each)
        #    k. Record portfolio state
        # 6. Force-close remaining positions
        # 7. Compute metrics
        # 8. Return BacktestResult
    
    def _compute_features_batch(self, all_snapshots: dict[int, list[Snapshot]],
                                 current_indices: dict[int, int],
                                 timestamp: datetime) -> dict[int, Features]:
        """Compute features for all subnets at a timestamp.
        Handles cross-subnet features (relative_pool_rank)."""
    
    def _collect_signals(self, features: dict[int, Features],
                         snapshots: dict[int, Snapshot]) -> tuple[list[Signal], list[Signal]]:
        """Run all strategies, return (exit_signals, entry_signals)."""


@dataclass
class BacktestResult:
    """Complete backtest output."""
    config: TradingConfig
    start_time: str
    end_time: str
    regime_filter: str | None
    strategies_used: list[str]
    
    # Performance
    initial_capital: float
    final_value: float
    total_return_pct: float
    total_return_tao: float
    annualized_return_pct: float         # Annualize based on actual time span
    max_drawdown_pct: float
    max_drawdown_tao: float
    sharpe_ratio: float                  # Annualized, rf=0
    sortino_ratio: float                 # Only downside deviation
    calmar_ratio: float                  # Annual return / max drawdown
    
    # Trade stats
    total_trades: int
    buy_trades: int
    sell_trades: int
    winning_trades: int
    losing_trades: int
    win_rate: float
    avg_win_pct: float
    avg_loss_pct: float
    best_trade_pct: float
    worst_trade_pct: float
    profit_factor: float                 # gross wins / gross losses
    avg_hold_hours: float
    median_hold_hours: float
    
    # Per-strategy breakdown
    strategy_stats: dict[str, dict]      # For each strategy: trades, wins, avg_return, etc.
    
    # Slippage analysis
    avg_entry_slippage_pct: float
    avg_exit_slippage_pct: float
    total_slippage_cost_tao: float       # How much slippage ate in total
    max_slippage_trade_pct: float
    
    # Blocked trades (couldn't execute due to cooldown)
    blocked_trades: int
    blocked_reasons: dict[str, int]      # reason -> count
    
    # Time series (for plotting and analysis)
    portfolio_values: list[tuple[str, float]]    # (ISO timestamp, value_tao)
    drawdown_series: list[tuple[str, float]]     # (ISO timestamp, drawdown_pct)
    trades: list[Trade]
    
    # Monthly breakdown
    monthly_returns: dict[str, float]    # "2026-01" -> return_pct
```

### `trading/paper_trader.py`

The paper trader runs live against real chain data but doesn't execute real transactions.

```python
class PaperTrader:
    """Live paper trading — runs the same pipeline as the backtester but against
    real-time data from the OpenTaoAPI instance.
    
    Polls the API every paper_poll_interval_seconds, computes features,
    generates signals, and simulates trades. Persists state to disk so it
    survives restarts.
    """
    
    def __init__(self, config: TradingConfig):
        self.config = config
        self.portfolio = self._load_or_create_portfolio()
        self.feature_engine = FeatureEngine()
        self.risk = RiskManager(config)
        self.strategies: list[Strategy] = []
        self.timesfm: TimesFMWrapper | None = None
        self._init_strategies()
        
        # We need historical snapshots for feature computation
        # Load from the local DB for history, then poll API for new data
        self.data = DataLoader(config.db_path)
        self._snapshot_buffer: dict[int, list[Snapshot]] = {}
    
    def _load_or_create_portfolio(self) -> PortfolioTracker:
        """Load from paper_state_file if exists, else create fresh."""
    
    def _save_state(self):
        """Persist portfolio state + snapshot buffer to disk."""
    
    def _fetch_current_snapshots(self) -> dict[int, Snapshot]:
        """Poll OpenTaoAPI for current subnet state.
        
        GET {opentao_api_url}/api/v1/subnets
        Parse into Snapshot objects.
        Append to snapshot buffer for feature computation.
        """
    
    def run_once(self) -> list[Signal]:
        """Execute one cycle of the paper trading loop.
        
        1. Fetch current snapshots from API
        2. Append to buffer
        3. Compute features
        4. Run strategies
        5. Execute simulated trades
        6. Save state
        7. Regenerate paper dashboard HTML (so you can refresh the browser to see updates)
        8. Print status
        
        Returns signals generated (for logging/alerting).
        """
    
    def run_loop(self):
        """Main loop — run_once every poll interval. Ctrl+C to stop."""
        print(f"Paper trader started. Capital: {self.config.initial_capital_tao} TAO")
        print(f"Polling every {self.config.paper_poll_interval_seconds}s")
        print(f"Strategies: {[s.name().value for s in self.strategies]}")
        print(f"State file: {self.config.paper_state_file}")
        print("Press Ctrl+C to stop.\n")
        
        while True:
            try:
                signals = self.run_once()
                self._print_status(signals)
                time.sleep(self.config.paper_poll_interval_seconds)
            except KeyboardInterrupt:
                print("\nStopping paper trader. Final state saved.")
                self._save_state()
                break
            except Exception as e:
                print(f"Error in paper trading cycle: {e}")
                traceback.print_exc()
                time.sleep(60)  # Back off on errors
    
    def _print_status(self, signals: list[Signal]):
        """Print current portfolio status and any new signals."""
```

### `trading/report.py`

```python
def print_backtest_report(result: BacktestResult) -> None:
    """Print formatted report to stdout.
    
    Sections:
    1. Header: time range, capital, strategies
    2. Performance summary: return, drawdown, Sharpe, win rate
    3. Strategy breakdown table
    4. Slippage analysis
    5. Top 5 best and worst trades
    6. Monthly returns table
    7. Blocked trades summary
    """

def save_backtest_json(result: BacktestResult, path: str) -> None:
    """Save complete result as JSON for later analysis."""

def print_paper_status(portfolio: PortfolioTracker, 
                       current_snapshots: dict[int, Snapshot]) -> None:
    """Print current paper trading status — positions, P&L, etc."""
```

### `trading/dashboard.py` — Visual Dashboard

Generates a self-contained HTML file with interactive charts. Uses inline JavaScript (Chart.js from CDN) so the output is a single file you can open in any browser.

```python
def generate_backtest_dashboard(result: BacktestResult, output_path: str = "data/backtest_dashboard.html") -> str:
    """Generate an interactive HTML dashboard for backtest results.
    
    The dashboard should include:
    
    1. EQUITY CURVE — Line chart of portfolio value (TAO) over time.
       - X axis: dates
       - Y axis: portfolio value in TAO
       - Horizontal line at initial capital for reference
       - Color-coded: green when above initial, red when below
    
    2. DRAWDOWN CHART — Area chart below the equity curve
       - Shows drawdown percentage over time
       - Filled red area from 0 down to drawdown level
    
    3. TRADE MARKERS — Overlay on the equity curve
       - Green up-arrows for buys, red down-arrows for sells
       - Hover tooltip shows: subnet, strategy, amount, slippage, P&L
    
    4. SUMMARY STATS PANEL — Key metrics displayed prominently:
       - Total return (TAO and %), annualized return
       - Max drawdown, Sharpe ratio, win rate
       - Total trades, avg hold duration
       - Total slippage cost
    
    5. STRATEGY BREAKDOWN — Bar chart or table
       - Per-strategy: trade count, win rate, avg return, total P&L
    
    6. MONTHLY RETURNS HEATMAP — Table with months as rows
       - Green for positive months, red for negative
       - Shows return percentage per month
    
    7. POSITION TIMELINE — Gantt-style chart showing when positions were held
       - Each subnet is a row
       - Colored bars show hold periods
       - Color intensity = P&L (green=profit, red=loss)
    
    8. SLIPPAGE ANALYSIS — Scatter plot
       - X axis: trade size as % of pool
       - Y axis: actual slippage %
       - Should show the expected ~linear relationship for small trades
    
    Uses Chart.js loaded from CDN: https://cdn.jsdelivr.net/npm/chart.js
    All data is embedded inline in the HTML as JSON.
    The file must be fully self-contained — no external dependencies except the CDN.
    
    Returns the output file path.
    """

def generate_paper_dashboard(portfolio: PortfolioTracker,
                              trade_log_path: str = "data/paper_trades.json",
                              output_path: str = "data/paper_dashboard.html") -> str:
    """Generate a live paper trading dashboard.
    
    Similar to backtest dashboard but:
    - Shows LIVE positions with current unrealized P&L
    - Updates every time it's regenerated (call after each paper trading cycle)
    - Includes a "Current Positions" table:
        Subnet | Entry Price | Current Price | Alpha Held | Unrealized P&L | Hold Duration | Strategy
    - Shows cumulative P&L curve from paper trading start to now
    - Shows pending signals (what the system would trade next if a hotkey is available)
    
    Returns the output file path.
    """

def open_dashboard(path: str):
    """Open the dashboard HTML file in the default browser."""
    import webbrowser
    webbrowser.open(f"file://{os.path.abspath(path)}")
```

### `trading/cli.py`

```python
"""
Bittensor Subnet Trading System CLI

Usage:
    # === BACKTESTING ===
    
    # Basic backtest with all rule-based strategies
    python -m trading.cli backtest
    
    # Specific time range
    python -m trading.cli backtest --start 2025-12-12 --end 2026-04-01
    
    # Specific subnets
    python -m trading.cli backtest --netuids 64,4,51,3,120
    
    # Only post-halving regime
    python -m trading.cli backtest --regime taoflow_posthalving
    
    # Custom capital and risk params
    python -m trading.cli backtest --capital 50 --max-positions 5
    
    # With TimesFM enabled
    python -m trading.cli backtest --timesfm
    
    # Only specific strategies
    python -m trading.cli backtest --strategies stake_velocity,mean_reversion
    
    # Combo strategy (requires --timesfm)
    python -m trading.cli backtest --timesfm --strategies combo
    
    # Save results to JSON
    python -m trading.cli backtest --output results/backtest_001.json
    
    # === PAPER TRADING ===
    
    # Start paper trading with default config
    python -m trading.cli paper
    
    # With TimesFM
    python -m trading.cli paper --timesfm --capital 100
    
    # Resume from saved state
    python -m trading.cli paper --resume
    
    # Show current paper trading status
    python -m trading.cli paper-status
    
    # === DATA INFO ===
    
    # Show what data is available
    python -m trading.cli info
    
    # === SIGNAL SCAN ===
    
    # Scan for current signals without trading
    python -m trading.cli scan
    
    # Scan with TimesFM
    python -m trading.cli scan --timesfm
    
    # === DASHBOARD ===
    
    # Generate backtest dashboard (after running a backtest with --output)
    python -m trading.cli dashboard --input results/backtest_001.json
    
    # Generate and auto-open in browser
    python -m trading.cli dashboard --input results/backtest_001.json --open
    
    # Generate paper trading dashboard (reads from paper state files)
    python -m trading.cli dashboard --paper --open
"""

import argparse

def main():
    parser = argparse.ArgumentParser(description="Bittensor Subnet Trading System")
    subparsers = parser.add_subparsers(dest="command", required=True)
    
    # --- backtest ---
    bt = subparsers.add_parser("backtest", help="Run historical backtest")
    bt.add_argument("--start", type=str, help="Start date (ISO or YYYY-MM-DD)")
    bt.add_argument("--end", type=str, help="End date")
    bt.add_argument("--netuids", type=str, help="Comma-separated netuids")
    bt.add_argument("--regime", type=str, choices=["price_based","taoflow_prehalving","taoflow_posthalving"])
    bt.add_argument("--capital", type=float, default=100.0)
    bt.add_argument("--max-positions", type=int, default=10)
    bt.add_argument("--hotkeys", type=int, default=1, help="Number of simulated hotkeys")
    bt.add_argument("--timesfm", action="store_true", help="Enable TimesFM forecasting")
    bt.add_argument("--strategies", type=str, help="Comma-separated strategy names")
    bt.add_argument("--output", type=str, help="Save results JSON to this path")
    bt.add_argument("--dashboard", action="store_true", default=True, help="Auto-generate HTML dashboard (default: on)")
    bt.add_argument("--open", action="store_true", help="Auto-open dashboard in browser")
    bt.add_argument("--db", type=str, default="data/opentao.db")
    
    # --- paper ---
    pp = subparsers.add_parser("paper", help="Start paper trading")
    pp.add_argument("--capital", type=float, default=100.0)
    pp.add_argument("--timesfm", action="store_true")
    pp.add_argument("--resume", action="store_true", help="Resume from saved state")
    pp.add_argument("--dashboard", action="store_true", default=True, help="Regenerate dashboard each cycle")
    pp.add_argument("--api-url", type=str, default="http://localhost:8009")
    pp.add_argument("--db", type=str, default="data/opentao.db")
    
    # --- paper-status ---
    subparsers.add_parser("paper-status", help="Show paper trading status")
    
    # --- info ---
    subparsers.add_parser("info", help="Show available data summary")
    
    # --- scan ---
    sc = subparsers.add_parser("scan", help="Scan for current signals")
    sc.add_argument("--timesfm", action="store_true")
    sc.add_argument("--db", type=str, default="data/opentao.db")
    sc.add_argument("--api-url", type=str, default="http://localhost:8009")
    
    # --- dashboard ---
    db_parser = subparsers.add_parser("dashboard", help="Generate visual dashboard")
    db_parser.add_argument("--input", type=str, help="Backtest result JSON file")
    db_parser.add_argument("--paper", action="store_true", help="Generate paper trading dashboard")
    db_parser.add_argument("--output", type=str, help="Output HTML path")
    db_parser.add_argument("--open", action="store_true", help="Auto-open in browser")
    
    args = parser.parse_args()
    
    # Route to appropriate handler
    if args.command == "backtest":
        result = run_backtest(args)
        # Auto-generate dashboard after backtest
        output_html = (args.output or "data/backtest").replace(".json", "") + "_dashboard.html"
        generate_backtest_dashboard(result, output_html)
        print(f"\nDashboard: {output_html}")
        print(f"Open with: python -m trading.cli dashboard --input {args.output or 'data/backtest_result.json'} --open")
    elif args.command == "paper":
        run_paper(args)
    elif args.command == "paper-status":
        show_paper_status(args)
    elif args.command == "info":
        show_info(args)
    elif args.command == "scan":
        run_scan(args)
    elif args.command == "dashboard":
        run_dashboard(args)
```

---

## IMPLEMENTATION RULES — NON-NEGOTIABLE

1. **No lookahead bias.** Features at time T use only data at or before T. If you need a 7-day rolling window, you need 336 prior snapshots. If they don't exist yet, return None for that feature and don't generate signals that depend on it.

2. **Slippage on every trade.** Both entry and exit. Use the constant product AMM math with the pool state at trade time. A backtest without slippage is fiction. Entry slippage uses entry-time pool. Exit slippage uses exit-time pool.

3. **Rate limit enforcement.** Track per-hotkey cooldowns. Block trades when no hotkey is available. Log blocked trades in the result.

4. **Sells before buys** in each timestep. Frees capital and hotkeys for new entries.

5. **Position sizing is the minimum of all constraints.** Pool depth limit, portfolio concentration, slippage limit, available capital, signal strength scaling — the binding constraint wins.

6. **All values in TAO.** USD conversion only in reports for display. The backtester and paper trader think in TAO.

7. **TimesFM is optional.** The system must work perfectly with `timesfm_enabled = False`. Guard all TimesFM imports behind try/except. The rule-based strategies must function independently.

8. **Read-only on the OpenTaoAPI database.** Never write to `data/opentao.db`. The trading system's own state goes to separate files (`paper_state.json`, `paper_trades.json`, backtest result JSONs).

9. **No external dependencies beyond:** `numpy` (for stats), `timesfm` + `torch` (optional, only when enabled). Do NOT add pandas, scikit-learn, or other heavy libraries. Use standard library `sqlite3`, `json`, `argparse`, `dataclasses`, `datetime`, `uuid`.

10. **Handle missing data gracefully.** Gaps in snapshot history, subnets with few data points, missing fields (tao_price_usd=0.0 in backfilled data). Skip what you can't compute, don't crash.

---

## TESTING AND VALIDATION

After building, run these checks:

```bash
# 1. Check data availability
python -m trading.cli info

# 2. Basic backtest — should complete without errors
python -m trading.cli backtest --capital 100

# 3. Single subnet backtest — easier to verify manually
python -m trading.cli backtest --netuids 64 --capital 50

# 4. Verify slippage is working (should see non-zero slippage stats)
# If avg_entry_slippage is 0.0, something is wrong

# 5. Verify rate limits (should see blocked_trades > 0 with 1 hotkey)
python -m trading.cli backtest --hotkeys 1

# 6. Compare 1 vs 5 hotkeys (more hotkeys = more trades = different result)
python -m trading.cli backtest --hotkeys 1 --output results/1hk.json
python -m trading.cli backtest --hotkeys 5 --output results/5hk.json

# 7. Scan for live signals
python -m trading.cli scan

# 8. Start paper trading
python -m trading.cli paper --capital 100
```

**Sanity checks on backtest results:**
- If annualized return > 100%, probably a bug (lookahead, missing slippage, etc.)
- If total_slippage_cost_tao is 0, slippage isn't being computed
- If blocked_trades is 0 with 1 hotkey, rate limits aren't enforced
- If win_rate > 80%, probably too few trades or overfitting to the data
- Sharpe > 3 in a thin market like this is suspicious
- If all trades are winners, something is definitely wrong

---

## WHAT NOT TO BUILD

- No ML training pipeline (TimesFM is used zero-shot only, no fine-tuning)
- No live execution with real money (paper trading only for now)
- No web UI for the trading system
- No modifications to existing OpenTaoAPI code
- No database writes to the OpenTaoAPI database
- No pandas or heavy ML dependencies
