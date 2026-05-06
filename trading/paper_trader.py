"""Live paper trading against the OpenTaoAPI instance.

Architecture (upgraded):
  - Seeding: HTTP GET /api/v1/history/{netuid}/snapshots?hours=168 for every
    active subnet. No SQLite dependency.
  - Live updates: background thread consumes /api/v1/stream (SSE) and folds
    each event into the snapshot buffer in real time — sub-second freshness.
  - Staleness gate: /health reports `poller.stale`. When stale, the cycle
    returns early without trading. No more acting on dead data.
  - Decision cycle: runs every `paper_poll_interval_seconds` as before —
    features, strategies, rate limits, execution, dashboard regen.
"""

from __future__ import annotations

import json
import os
import threading
import time
import traceback
from datetime import datetime, timezone
from typing import Optional
from urllib.request import Request, urlopen
from urllib.error import URLError

from .config import TradingConfig
from .data import DataLoader
from .features import FeatureEngine
from .models import (
    Direction,
    Features,
    PortfolioState,
    Position,
    Signal,
    Snapshot,
    StrategyName,
    get_regime,
)
from .portfolio import PortfolioTracker
from .risk import RiskManager
from .strategies import (
    ComboStrategy,
    DrainDetector,
    MeanReversionStrategy,
    MomentumStrategy,
    STMCStrategy,
    StakeVelocityStrategy,
    TimesFMStrategy,
    VSTMCStrategy,
    XSTMCStrategy,
)
from .strategies.base import Strategy


# Must mirror the registry in backtester.STRATEGY_KEYS so paper trading
# accepts the same --strategies filter.
PAPER_STRATEGY_KEYS = {
    "stake_velocity": StrategyName.STAKE_VELOCITY,
    "mean_reversion": StrategyName.MEAN_REVERSION,
    "momentum": StrategyName.MOMENTUM,
    "drain_exit": StrategyName.DRAIN_EXIT,
    "timesfm": StrategyName.TIMESFM,
    "combo": StrategyName.COMBO,
    "stmc": StrategyName.STMC,
    "vstmc": StrategyName.VSTMC,
    "xstmc": StrategyName.XSTMC,
}


class PaperTrader:
    def __init__(self, config: TradingConfig, allowed_strategies: Optional[list[str]] = None):
        self.config = config
        self.data = DataLoader(config.db_path)
        self.feature_engine = FeatureEngine()
        self.risk = RiskManager(config)
        self.strategies: list[Strategy] = []
        self.drain_detector: Optional[DrainDetector] = None
        self.timesfm = None
        self._allowed_strategies = allowed_strategies
        self._init_strategies()

        self.portfolio = self._load_or_create_portfolio()
        self._snapshot_buffer: dict[int, list[Snapshot]] = {}
        self._buffer_lock = threading.Lock()

        # SSE consumer state
        self._sse_thread: Optional[threading.Thread] = None
        self._sse_stop = threading.Event()
        self._sse_events = 0
        self._sse_last_event_ts: Optional[datetime] = None

        self._consecutive_fetch_failures = 0

        self._seed_buffer()
        self._start_sse_thread()

    def _init_strategies(self) -> None:
        # Always instantiate the full set so filtering is consistent with the
        # backtester. drain_exit is always kept as a safety rail.
        all_strats: list[Strategy] = [
            StakeVelocityStrategy(self.config),
            MeanReversionStrategy(self.config),
            MomentumStrategy(self.config),
            STMCStrategy(self.config),
            VSTMCStrategy(self.config),
            XSTMCStrategy(self.config),
        ]
        self.drain_detector = DrainDetector(self.config)
        all_strats.append(self.drain_detector)

        if self.config.timesfm_enabled:
            from .timesfm_wrapper import TimesFMWrapper, TimesFMUnavailable
            self.timesfm = TimesFMWrapper(self.config)
            try:
                self.timesfm.load_model()
                all_strats.append(TimesFMStrategy(self.config, self.timesfm))
                all_strats.append(ComboStrategy(self.config, self.timesfm))
            except TimesFMUnavailable as e:
                print(f"WARNING: TimesFM unavailable — disabling TimesFM strategies. ({e})")
                self.timesfm = None

        if self._allowed_strategies:
            allowed_enums = {
                PAPER_STRATEGY_KEYS[s] for s in self._allowed_strategies
                if s in PAPER_STRATEGY_KEYS
            }
            allowed_enums.add(StrategyName.DRAIN_EXIT)  # always keep safety
            self.strategies = [s for s in all_strats if s.name() in allowed_enums]
        else:
            self.strategies = all_strats

    def _load_or_create_portfolio(self) -> PortfolioTracker:
        path = self.config.paper_state_file
        if os.path.exists(path):
            try:
                with open(path, "r") as f:
                    data = json.load(f)
                return PortfolioTracker.from_json(data, self.config)
            except Exception as e:
                print(f"Could not load paper state from {path}: {e}. Starting fresh.")
        return PortfolioTracker(self.config)

    def _save_state(self) -> None:
        os.makedirs(os.path.dirname(self.config.paper_state_file) or ".", exist_ok=True)
        with open(self.config.paper_state_file, "w") as f:
            json.dump(self.portfolio.to_json(), f, indent=2, default=str)
        # Separate trade log
        with open(self.config.paper_trade_log, "w") as f:
            json.dump([t.to_dict() for t in self.portfolio.trades], f, indent=2, default=str)

    def _seed_buffer(self) -> None:
        """Seed buffer over HTTP from /api/v1/history/{netuid}/snapshots.

        No DB dependency — anyone running against a fresh OpenTaoAPI instance
        can start trading immediately.
        """
        base = self.config.opentao_api_url.rstrip("/")
        # Enumerate subnets
        try:
            with urlopen(f"{base}/api/v1/subnets", timeout=15) as r:
                listing = json.loads(r.read().decode("utf-8"))
        except Exception as e:
            print(f"Could not enumerate subnets from {base}: {e}")
            return
        items = listing.get("subnets", []) if isinstance(listing, dict) else (
            listing if isinstance(listing, list) else []
        )
        # Ask for 168h (7 days) of history — enough for all current feature windows
        hours = 168
        seeded = 0
        for item in items:
            try:
                n = int(item["netuid"])
            except (KeyError, TypeError, ValueError):
                continue
            if n in self.config.exclude_netuids:
                continue
            try:
                with urlopen(f"{base}/api/v1/history/{n}/snapshots?hours={hours}", timeout=20) as r:
                    rows = json.loads(r.read().decode("utf-8"))
            except Exception:
                continue
            snaps = []
            for row in rows:
                ts_str = row.get("timestamp") or ""
                snaps.append(Snapshot(
                    block=int(row.get("block", 0) or 0),
                    timestamp=self._parse_ts(ts_str),
                    netuid=n,
                    alpha_price_tao=float(row.get("alpha_price_tao", 0.0) or 0.0),
                    tao_price_usd=float(row.get("tao_price_usd", 0.0) or 0.0),
                    tao_in=float(row.get("tao_in", 0.0) or 0.0),
                    alpha_in=float(row.get("alpha_in", 0.0) or 0.0),
                    total_stake=float(row.get("total_stake", 0.0) or 0.0),
                    emission_rate=float(row.get("emission_rate", 0.0) or 0.0),
                    validator_count=int(row.get("validator_count", 0) or 0),
                    neuron_count=int(row.get("neuron_count", 0) or 0),
                    regime=get_regime(ts_str),
                ))
            if len(snaps) >= self.config.min_snapshots:
                self._snapshot_buffer[n] = snaps
                seeded += 1
        print(f"Seeded {seeded} subnets via HTTP history (from {base}/api/v1/history/*/snapshots)")

    @staticmethod
    def _parse_ts(s: str) -> datetime:
        if not s:
            return datetime.now(timezone.utc)
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            return datetime.fromisoformat(s)
        except Exception:
            return datetime.now(timezone.utc)

    # -- Health / staleness --------------------------------------------

    def _api_is_stale(self) -> tuple[bool, str]:
        """Ask OpenTaoAPI /health and report whether the upstream poller is
        currently stale. Returns (stale, detail_string)."""
        base = self.config.opentao_api_url.rstrip("/")
        try:
            with urlopen(f"{base}/health", timeout=5) as r:
                data = json.loads(r.read().decode("utf-8"))
        except Exception as e:
            return True, f"/health unreachable: {e}"
        poller = data.get("poller") or {}
        stale = bool(poller.get("stale"))
        age = poller.get("last_success_age_seconds")
        fails = poller.get("consecutive_failures", 0)
        detail = f"age={age}s, fails={fails}, stale={stale}"
        return stale, detail

    # -- SSE consumer ---------------------------------------------------

    def _start_sse_thread(self) -> None:
        """Background thread that streams /api/v1/stream and folds every event
        into the buffer as it arrives. Bar-alignment still applies — intrabar
        events overwrite the current bar."""
        if self._sse_thread and self._sse_thread.is_alive():
            return
        self._sse_stop.clear()
        t = threading.Thread(target=self._sse_loop, name="opentao-sse", daemon=True)
        t.start()
        self._sse_thread = t

    def _sse_loop(self) -> None:
        base = self.config.opentao_api_url.rstrip("/")
        url = f"{base}/api/v1/stream"
        BAR_SECONDS = 1800
        while not self._sse_stop.is_set():
            try:
                req = Request(url, headers={"Accept": "text/event-stream"})
                with urlopen(req, timeout=60) as resp:
                    for line in resp:
                        if self._sse_stop.is_set():
                            return
                        if not line:
                            continue
                        s = line.decode("utf-8", errors="ignore").strip()
                        if not s.startswith("data:"):
                            continue
                        payload = s[5:].strip()
                        if not payload:
                            continue
                        try:
                            evt = json.loads(payload)
                        except Exception:
                            continue
                        try:
                            n = int(evt["netuid"])
                        except (KeyError, TypeError, ValueError):
                            continue
                        if n in self.config.exclude_netuids:
                            continue
                        ts = self._parse_ts(evt.get("timestamp") or "")
                        snap = Snapshot(
                            block=int(evt.get("block", 0) or 0),
                            timestamp=ts,
                            netuid=n,
                            alpha_price_tao=float(evt.get("alpha_price_tao", 0.0) or 0.0),
                            tao_price_usd=float(evt.get("tao_price_usd", 0.0) or 0.0),
                            tao_in=float(evt.get("tao_in", 0.0) or 0.0),
                            alpha_in=float(evt.get("alpha_in", 0.0) or 0.0),
                            total_stake=float(evt.get("total_stake", 0.0) or 0.0),
                            emission_rate=float(evt.get("emission_rate", 0.0) or 0.0),
                            validator_count=int(evt.get("validator_count", 0) or 0),
                            neuron_count=int(evt.get("neuron_count", 0) or 0),
                            regime=get_regime(evt.get("timestamp") or ""),
                        )
                        with self._buffer_lock:
                            buf = self._snapshot_buffer.setdefault(n, [])
                            if not buf:
                                buf.append(snap)
                                continue
                            last = buf[-1]
                            last_bar = int(last.timestamp.timestamp() // BAR_SECONDS)
                            new_bar = int(snap.timestamp.timestamp() // BAR_SECONDS)
                            if new_bar > last_bar:
                                buf.append(snap)
                                if len(buf) > 3000:
                                    del buf[: len(buf) - 3000]
                            else:
                                buf[-1] = snap
                            self._sse_events += 1
                            self._sse_last_event_ts = datetime.now(timezone.utc)
            except URLError as e:
                # Connection dropped — brief backoff and retry
                if not self._sse_stop.wait(3):
                    continue
            except Exception as e:
                print(f"SSE loop error: {e}")
                if not self._sse_stop.wait(3):
                    continue

    # --------------------------------------------------------------------

    def _fetch_current_snapshots(self) -> dict[int, Snapshot]:
        """Poll OpenTaoAPI for current subnet state.

        Strategy:
        1. GET /api/v1/subnets to enumerate active netuids (fast, one call).
        2. For each netuid we care about, GET /api/v1/subnet/{n}/info to
           retrieve pool reserves (tao_in, alpha_in) — the aggregate listing
           doesn't include these.

        We limit the per-tick fan-out to subnets that either already have
        buffered history OR appear in the top 60 of the listing. This avoids
        129 sequential HTTP calls per cycle while still letting new subnets
        onboard over time.
        """
        base = self.config.opentao_api_url.rstrip("/")
        list_url = f"{base}/api/v1/subnets"
        try:
            with urlopen(list_url, timeout=30) as resp:
                listing = json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            print(f"Failed to fetch subnet listing: {e}")
            return {}

        items = listing.get("subnets", []) if isinstance(listing, dict) else (
            listing if isinstance(listing, list) else []
        )

        # Pick which netuids to fetch pool info for
        seen = set()
        ordered: list[int] = []
        # Prioritize subnets we already track
        for n in self._snapshot_buffer.keys():
            if n in self.config.exclude_netuids:
                continue
            if n not in seen:
                seen.add(n)
                ordered.append(n)
        # All remaining subnets in rank order (top by market cap first so
        # if we're rate-limited we cover the most-likely-to-trade first).
        for item in items:
            try:
                n = int(item["netuid"])
            except (KeyError, TypeError, ValueError):
                continue
            if n in self.config.exclude_netuids:
                continue
            if n not in seen:
                seen.add(n)
                ordered.append(n)

        now = datetime.now(timezone.utc)
        regime = get_regime(now.isoformat())
        out: dict[int, Snapshot] = {}

        for n in ordered:
            info_url = f"{base}/api/v1/subnet/{n}/info"
            try:
                with urlopen(info_url, timeout=10) as r:
                    data = json.loads(r.read().decode("utf-8"))
            except Exception:
                continue
            try:
                tao_in = float(data.get("tao_in", 0.0) or 0.0)
                alpha_in = float(data.get("alpha_in", 0.0) or 0.0)
                if tao_in <= 0 or alpha_in <= 0:
                    continue
                price = tao_in / alpha_in
                block = int(data.get("block", 0))
                total_stake = float(data.get("total_stake", 0.0) or 0.0)
                neuron_count = int(data.get("n", 0) or 0)
            except (TypeError, ValueError):
                continue
            out[n] = Snapshot(
                block=block,
                timestamp=now,
                netuid=n,
                alpha_price_tao=price,
                tao_price_usd=0.0,
                tao_in=tao_in,
                alpha_in=alpha_in,
                total_stake=total_stake,
                emission_rate=0.0,
                validator_count=0,
                neuron_count=neuron_count,
                regime=regime,
            )
        return out

    # --------------------------------------------------------------------

    def run_once(self) -> list[Signal]:
        # Staleness gate — if OpenTaoAPI's live poller hasn't written in a
        # while, trading on the buffer is trading on dead data. Bail out
        # noisily instead of silently replaying old ticks.
        stale, detail = self._api_is_stale()
        if stale:
            fails = self._consecutive_fetch_failures + 1
            self._consecutive_fetch_failures = fails
            print(f"!! API reports stale poller ({detail}). "
                  f"Skipping cycle {fails}. Run `docker compose restart api` "
                  f"in OpenTaoAPI if this persists.")
            return []

        self._consecutive_fetch_failures = 0

        # SSE thread keeps buffer fresh in real time — no polling needed.
        # Snapshot buffer under lock since SSE writes concurrently.

        # Build features — take a consistent snapshot of the buffer
        with self._buffer_lock:
            buffer_copy = {n: list(buf) for n, buf in self._snapshot_buffer.items()}

        features_map: dict[int, Features] = {}
        current_snaps: dict[int, Snapshot] = {}
        for netuid, buf in buffer_copy.items():
            if len(buf) < self.config.min_snapshots:
                continue
            current_snaps[netuid] = buf[-1]
        for netuid, buf in buffer_copy.items():
            if netuid not in current_snaps:
                continue
            feats = self.feature_engine.compute(buf, len(buf) - 1, current_snaps)
            if self.timesfm is not None:
                tf = self.timesfm.forecast_for_features(buf, len(buf) - 1)
                if tf:
                    feats.timesfm_forecast_24h_return = tf["timesfm_forecast_24h_return"]
                    feats.timesfm_forecast_confidence = tf["timesfm_forecast_confidence"]
                    feats.timesfm_forecast_direction = tf["timesfm_forecast_direction"]
            features_map[netuid] = feats
            if self.drain_detector is not None:
                self.drain_detector.update(netuid, feats)

        # Collect signals
        exits: list[Signal] = []
        entries: list[Signal] = []
        for netuid, feats in features_map.items():
            snap = current_snaps[netuid]
            for strat in self.strategies:
                if not strat.can_run_in_regime(snap.regime):
                    continue
                if netuid in self.portfolio.positions:
                    sig = strat.generate_exit_signal(
                        netuid, feats, snap, self.portfolio.positions[netuid]
                    )
                    if sig is not None:
                        exits.append(sig)
                else:
                    sig = strat.generate_entry_signal(netuid, feats, snap)
                    if sig is not None:
                        entries.append(sig)

        # Execute exits
        exits.sort(key=lambda s: (0 if s.strategy == StrategyName.DRAIN_EXIT else 1, -s.strength))
        exited = set()
        for sig in exits:
            if sig.netuid in exited or sig.netuid not in self.portfolio.positions:
                continue
            snap = current_snaps.get(sig.netuid)
            if snap is None:
                continue
            position = self.portfolio.positions[sig.netuid]
            cooldown_end = self.portfolio.hotkey_cooldowns.get(position.hotkey_id, 0) + self.config.blocks_per_cooldown
            if snap.block < cooldown_end:
                continue
            self.portfolio.execute_sell(sig.netuid, snap, sig.reason, sig.strategy)
            exited.add(sig.netuid)

        # Entries
        entries.sort(key=lambda s: -s.strength)
        now = datetime.now(timezone.utc)
        state = self.portfolio.get_state(now, current_snaps)
        for sig in entries:
            snap = current_snaps.get(sig.netuid)
            if snap is None:
                continue
            allowed, reason, amount = self.risk.check_entry(sig, state, snap)
            if not allowed:
                continue
            hotkey = self.portfolio.get_available_hotkey(snap.block)
            if hotkey is None:
                continue
            self.portfolio.execute_buy(sig, amount, snap, hotkey)
            state = self.portfolio.get_state(now, current_snaps)

        # Save state + regenerate dashboard
        self._save_state()
        try:
            from .dashboard import generate_paper_dashboard
            generate_paper_dashboard(
                self.portfolio,
                current_snapshots=current_snaps,
                pending_entries=entries,
                trade_log_path=self.config.paper_trade_log,
                output_path=self.config.paper_dashboard_path,
            )
        except Exception as e:
            print(f"Dashboard regeneration failed: {e}")

        # Collect all issued signals (for logging)
        return exits + entries

    def run_loop(self) -> None:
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
                self._sse_stop.set()
                self._save_state()
                break
            except Exception as e:
                print(f"Error in paper trading cycle: {e}")
                traceback.print_exc()
                time.sleep(60)

    def _print_status(self, signals: list[Signal]) -> None:
        now = datetime.now(timezone.utc)
        with self._buffer_lock:
            current_snaps = {n: buf[-1] for n, buf in self._snapshot_buffer.items() if buf}
            universe = len(self._snapshot_buffer)
        state = self.portfolio.get_state(now, current_snaps)
        sse_age = ""
        if self._sse_last_event_ts is not None:
            sse_age = f", sse_last={int((now - self._sse_last_event_ts).total_seconds())}s ago"
        print(
            f"[{now.isoformat()}] value={state.total_value_tao:.3f} TAO "
            f"(pnl {state.total_pnl_pct*100:+.2f}%), "
            f"positions={len(state.positions)}, trades={state.num_trades}, "
            f"universe={universe}, sse_events={self._sse_events}{sse_age}"
        )
        for sig in signals[:10]:
            print(f"  {sig.direction.value.upper()} SN{sig.netuid} [{sig.strategy.value}] strength={sig.strength:.2f}  {sig.reason}")
