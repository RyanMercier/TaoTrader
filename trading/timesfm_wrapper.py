"""Optional TimesFM foundation-model wrapper.

The trading system works without timesfm installed — all imports here are
lazy. Callers must check `_loaded` or catch TimesFMUnavailable before using
forecast methods.
"""

from __future__ import annotations

from typing import Optional

from .config import TradingConfig
from .models import Snapshot


class TimesFMUnavailable(RuntimeError):
    pass


class TimesFMWrapper:
    def __init__(self, config: TradingConfig):
        self.config = config
        self.model = None
        self._loaded = False

    def load_model(self) -> None:
        try:
            import timesfm  # type: ignore
        except ImportError as e:
            raise TimesFMUnavailable(
                "timesfm is not installed. Install with `pip install timesfm-nightly torch` "
                "before using TimesFM-based strategies."
            ) from e
        # 2.0-500m checkpoint has 50 transformer layers and uses 1280-dim
        # embeddings. The default hparams are sized for the 1.0-200m variant
        # (20 layers), so the state_dict doesn't load.
        is_2_500m = "2.0-500m" in self.config.timesfm_model_name
        num_layers = 50 if is_2_500m else 20
        try:
            self.model = timesfm.TimesFm(
                hparams=timesfm.TimesFmHparams(
                    per_core_batch_size=32,
                    horizon_len=self.config.timesfm_horizon,
                    input_patch_len=32,
                    output_patch_len=128,
                    num_layers=num_layers,
                    num_heads=16,
                    model_dims=1280,
                    backend=self.config.timesfm_device,
                ),
                checkpoint=timesfm.TimesFmCheckpoint(
                    huggingface_repo_id=self.config.timesfm_model_name
                ),
            )
            self._loaded = True
        except Exception as e:
            raise TimesFMUnavailable(f"Failed to load TimesFM model: {e}") from e

    def forecast(self, price_history: list[float]) -> dict:
        if not self._loaded or self.model is None:
            raise TimesFMUnavailable("TimesFM model not loaded")
        if not price_history:
            raise ValueError("price_history is empty")

        anchor = price_history[-1]
        if anchor <= 0:
            raise ValueError("invalid anchor price")

        normalized = [p / anchor for p in price_history]
        forecast_inputs = [normalized]
        frequency_inputs = [0]  # high-frequency

        point_forecast, experimental_quantile_forecast = self.model.forecast(
            forecast_inputs, freq=frequency_inputs
        )

        horizon = self.config.timesfm_horizon
        point = list(point_forecast[0])[:horizon]
        # experimental_quantile_forecast shape: [batch, horizon, quantiles]
        q_forecast = experimental_quantile_forecast[0]
        # TimesFM by convention outputs quantiles [0.1, 0.2, .. 0.9]. We want
        # 0.1 (index 0) and 0.9 (index 8) if available.
        q_len = len(q_forecast[0]) if q_forecast and len(q_forecast) > 0 else 0
        q10_idx = 0
        q90_idx = q_len - 1 if q_len > 1 else 0

        forecast_prices = [float(v) * anchor for v in point]
        q10_prices = [float(q_forecast[i][q10_idx]) * anchor for i in range(min(horizon, len(q_forecast)))]
        q90_prices = [float(q_forecast[i][q90_idx]) * anchor for i in range(min(horizon, len(q_forecast)))]

        # 24h = 48 half-hours. Clamp to horizon.
        h24 = min(48, len(forecast_prices)) - 1
        if h24 < 0:
            return {
                "forecast_prices": forecast_prices,
                "forecast_24h_return": 0.0,
                "confidence": 0.0,
                "direction": 0.0,
                "upper_bound_24h": anchor,
                "lower_bound_24h": anchor,
            }

        forecast_24h = forecast_prices[h24]
        q10_24h = q10_prices[h24] if h24 < len(q10_prices) else forecast_24h
        q90_24h = q90_prices[h24] if h24 < len(q90_prices) else forecast_24h

        ret = (forecast_24h / anchor) - 1.0
        band_width = max(q90_24h - q10_24h, 0.0)
        confidence = max(0.0, min(1.0, 1.0 - band_width / anchor)) if anchor > 0 else 0.0
        if ret > 0.001:
            direction = 1.0
        elif ret < -0.001:
            direction = -1.0
        else:
            direction = 0.0

        return {
            "forecast_prices": forecast_prices,
            "forecast_24h_return": ret,
            "confidence": confidence,
            "direction": direction,
            "upper_bound_24h": q90_24h,
            "lower_bound_24h": q10_24h,
        }

    def forecast_for_features(
        self, snapshots: list[Snapshot], current_idx: int
    ) -> Optional[dict]:
        if not self._loaded:
            return None
        start = max(0, current_idx - self.config.timesfm_context_length + 1)
        history = [s.alpha_price_tao for s in snapshots[start : current_idx + 1] if s.alpha_price_tao and s.alpha_price_tao > 0]
        if len(history) < 32:
            return None
        try:
            out = self.forecast(history)
        except Exception:
            return None
        return {
            "timesfm_forecast_24h_return": out["forecast_24h_return"],
            "timesfm_forecast_confidence": out["confidence"],
            "timesfm_forecast_direction": out["direction"],
        }
