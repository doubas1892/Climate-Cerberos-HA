"""Adaptive physics & unit bias learning model (pure python, no HA dependency)."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import math
from typing import Any


@dataclass
class TelemetryPoint:
    """Single telemetry observation for learning and prediction."""

    timestamp: datetime
    ext_temp: float | None
    unit_temp: float | None
    setpoint: float | None
    hvac_mode: str
    outdoor_temp: float | None = None
    solar_wm2: float = 0.0
    fan_speed: str | None = None
    is_window_open: bool = False
    is_boost: bool = False
    is_error: bool = False
    command_sent_recently: bool = False


@dataclass
class Window30m:
    """Aggregated 30-minute window for room physics and unit gain estimation."""

    start: datetime
    end: datetime
    mode: str
    t_start: float
    t_end: float
    dt_hours: float
    outdoor_mean: float
    solar_mean: float
    setpoint_mean: float | None
    unit_temp_mean: float | None
    fan_speed: str | None = None
    valid_for_physics: bool = True
    valid_for_gain: bool = False


@dataclass
class ModeParameters:
    """Per-mode ('heat' or 'cool') parameters."""

    beta: float = 1.6
    beta_std: float = 0.8
    bandwidth_w: float = 1.0
    gain_g: float = 0.25
    samples_count: int = 0


@dataclass
class RoomPhysicsParameters:
    """Shared room physics across operating modes."""

    cooling_k: float = 0.018
    tau_hours: float = 0.5
    solar_s: float = 0.0
    samples_count: int = 0


@dataclass
class LearnerState:
    """Serializable state persisted in Home Assistant storage."""

    physics: RoomPhysicsParameters = field(default_factory=RoomPhysicsParameters)
    modes: dict[str, ModeParameters] = field(
        default_factory=lambda: {
            "heat": ModeParameters(),
            "cool": ModeParameters(),
        }
    )
    last_updated: str | None = None
    last_probe_date: str | None = None
    rolling_mae_1h: float | None = None
    _mae_samples: list[float] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "physics": {
                "cooling_k": self.physics.cooling_k,
                "tau_hours": self.physics.tau_hours,
                "solar_s": self.physics.solar_s,
                "samples_count": self.physics.samples_count,
            },
            "modes": {
                mode: {
                    "beta": m.beta,
                    "beta_std": m.beta_std,
                    "bandwidth_w": m.bandwidth_w,
                    "gain_g": m.gain_g,
                    "samples_count": m.samples_count,
                }
                for mode, m in self.modes.items()
            },
            "last_updated": self.last_updated,
            "last_probe_date": self.last_probe_date,
            "rolling_mae_1h": self.rolling_mae_1h,
            "_mae_samples": self._mae_samples[-200:],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LearnerState:
        state = cls()
        phys = data.get("physics", {})
        state.physics = RoomPhysicsParameters(
            cooling_k=float(phys.get("cooling_k", 0.018)),
            tau_hours=float(phys.get("tau_hours", 0.5)),
            solar_s=float(phys.get("solar_s", 0.0)),
            samples_count=int(phys.get("samples_count", 0)),
        )
        for mode, m_data in data.get("modes", {}).items():
            state.modes[mode] = ModeParameters(
                beta=float(m_data.get("beta", 1.6)),
                beta_std=float(m_data.get("beta_std", 0.8)),
                bandwidth_w=float(m_data.get("bandwidth_w", 1.0)),
                gain_g=float(m_data.get("gain_g", 0.25)),
                samples_count=int(m_data.get("samples_count", 0)),
            )
        state.last_updated = data.get("last_updated")
        state.last_probe_date = data.get("last_probe_date")
        state.rolling_mae_1h = data.get("rolling_mae_1h")
        state._mae_samples = [float(x) for x in data.get("_mae_samples", [])][-200:]
        return state


def _clamp(val: float, low: float, high: float) -> float:
    return max(low, min(high, val))


def _huber_weight(residual: float, delta: float = 0.25) -> float:
    err = abs(residual)
    return 1.0 if err <= delta else delta / max(err, 1e-9)


def _step_limit(
    current: float,
    target: float,
    samples_count: int,
    *,
    max_rel_mature: float = 0.05,
    min_abs_step: float = 0.1,
) -> float:
    rel_cap = max_rel_mature if samples_count >= 24 else max(max_rel_mature, 0.20)
    max_delta = max(min_abs_step, abs(current) * rel_cap)
    return current + _clamp(target - current, -max_delta, max_delta)


class AutopilotLearner:
    """Adaptive room & unit model."""

    def __init__(
        self,
        state: LearnerState | None = None,
        *,
        half_life_days: float = 14.0,
        max_daily_rel_change: float = 0.05,
        allow_probe_pulses: bool = False,
        shadow_mae_threshold: float = 0.25,
        target_temp_band: tuple[float, float] = (-0.5, 0.7),
        max_allowed_temp: float = 24.5,
    ) -> None:
        self.state = state or LearnerState()
        self.half_life_days = half_life_days
        self.max_daily_rel_change = max_daily_rel_change
        self.allow_probe_pulses = allow_probe_pulses
        self.shadow_mae_threshold = shadow_mae_threshold
        self.target_temp_band = target_temp_band
        self.max_allowed_temp = max_allowed_temp

    def _recency_weight(self, age_days: float) -> float:
        if age_days <= 0:
            return 1.0
        return 0.5 ** (max(0.0, age_days) / self.half_life_days)

    def is_ready_for_control(self, mode: str | None = None) -> bool:
        target_mode = mode if mode in ("heat", "cool") else "heat"
        mode_samples = self.state.modes.get(target_mode, ModeParameters()).samples_count
        if mode_samples < 24 or self.state.rolling_mae_1h is None:
            return False
        return self.state.rolling_mae_1h <= self.shadow_mae_threshold

    def confidence_weight(self, mode: str) -> float:
        mp = self.state.modes.get(mode, ModeParameters())
        sample_factor = _clamp(mp.samples_count / 72.0, 0.0, 1.0)
        std_factor = _clamp(1.0 - max(0.0, mp.beta_std - 0.3) / 1.0, 0.2, 1.0)
        mae_factor = 1.0
        if self.state.rolling_mae_1h is not None:
            mae_factor = _clamp(1.0 - max(0.0, self.state.rolling_mae_1h - 0.15) / 0.35, 0.0, 1.0)
        return round(sample_factor * std_factor * mae_factor, 3)

    def get_effective_bias(self, mode: str) -> float:
        return self.state.modes.get(mode, ModeParameters()).beta

    def predict_unit_power(self, ext_temp: float, setpoint: float | None, mode: str) -> float:
        if setpoint is None or mode not in ("heat", "cool"):
            return 0.0
        mp = self.state.modes.get(mode, ModeParameters())
        eff = ext_temp + mp.beta
        w = max(0.1, mp.bandwidth_w)
        if mode == "heat":
            return 0.0 if setpoint <= eff else _clamp((setpoint - eff) / w, 0.0, 1.0)
        return 0.0 if setpoint >= eff else _clamp((eff - setpoint) / w, 0.0, 1.0)

    def predict_temp_change_per_hour(
        self,
        ext_temp: float,
        outdoor_temp: float,
        solar_wm2: float,
        setpoint: float | None,
        mode: str,
    ) -> float:
        phys = self.state.physics
        power = self.predict_unit_power(ext_temp, setpoint, mode)
        mp = self.state.modes.get(mode, ModeParameters())
        sign = 1.0 if mode == "heat" else (-1.0 if mode == "cool" else 0.0)
        return sign * mp.gain_g * power - phys.cooling_k * (ext_temp - outdoor_temp) + phys.solar_s * solar_wm2

    def predict_future_temp(
        self,
        points: list[TelemetryPoint],
        horizon_minutes: int = 60,
        step_minutes: int = 10,
    ) -> float | None:
        valid = [
            p for p in points
            if p.ext_temp is not None and p.outdoor_temp is not None and p.hvac_mode != "unavailable"
        ]
        if not valid:
            return None
        last = valid[-1]
        temp = float(last.ext_temp)
        out = float(last.outdoor_temp)
        solar = float(last.solar_wm2)
        sp = last.setpoint
        mode = last.hvac_mode
        dt_h = step_minutes / 60.0
        for _ in range(max(1, horizon_minutes // step_minutes)):
            temp += self.predict_temp_change_per_hour(temp, out, solar, sp, mode) * dt_h
        return temp

    def evaluate_past_prediction(self, predicted_temp: float, actual_temp: float) -> float:
        err = abs(predicted_temp - actual_temp)
        self.state._mae_samples.append(err)
        self.state._mae_samples = self.state._mae_samples[-200:]
        self.state.rolling_mae_1h = sum(self.state._mae_samples) / len(self.state._mae_samples)
        return err

    def update_beta_from_points(
        self,
        points: list[TelemetryPoint],
        reference_now: datetime | None = None,
        *,
        warm_start: bool = False,
    ) -> None:
        now = reference_now or datetime.now(timezone.utc)
        sorted_pts = sorted(points, key=lambda x: x.timestamp)
        obs_by_mode: dict[str, list[tuple[float, float]]] = {"heat": [], "cool": []}
        prev_unit: float | None = None

        for idx, pt in enumerate(sorted_pts):
            if (
                pt.ext_temp is None
                or pt.unit_temp is None
                or pt.hvac_mode not in ("heat", "cool")
                or pt.is_window_open
                or pt.is_boost
                or pt.is_error
                or pt.command_sent_recently
            ):
                prev_unit = pt.unit_temp
                continue

            if idx > 0 and sorted_pts[idx - 1].hvac_mode != pt.hvac_mode:
                prev_unit = pt.unit_temp
                continue

            unit_val = float(pt.unit_temp)
            if prev_unit is not None and abs(unit_val - prev_unit) == 1.0 and unit_val.is_integer():
                est_unit = (prev_unit + unit_val) / 2.0
            else:
                est_unit = unit_val
            prev_unit = unit_val

            is_idle = (
                (pt.hvac_mode == "heat" and (pt.setpoint is None or pt.setpoint < est_unit))
                or (pt.hvac_mode == "cool" and (pt.setpoint is None or pt.setpoint > est_unit))
            )
            if not is_idle:
                continue

            age_days = max(0.0, (now - pt.timestamp).total_seconds() / 86400.0)
            w = self._recency_weight(age_days)
            obs_by_mode[pt.hvac_mode].append((est_unit - float(pt.ext_temp), w))

        for mode, obs in obs_by_mode.items():
            if not obs:
                continue
            mp = self.state.modes.setdefault(mode, ModeParameters())
            w_sum = sum(w for _, w in obs)
            w_mean = sum(val * w for val, w in obs) / w_sum
            var = sum(w * ((val - w_mean) ** 2) for val, w in obs) / w_sum
            std = math.sqrt(max(0.04, var))

            if warm_start:
                mp.beta = _clamp(w_mean, -5.0, 8.0)
            else:
                mp.beta = _clamp(
                    _step_limit(
                        mp.beta,
                        w_mean,
                        mp.samples_count,
                        max_rel_mature=self.max_daily_rel_change,
                        min_abs_step=0.10,
                    ),
                    -5.0,
                    8.0,
                )
            mp.beta_std = _clamp(0.7 * mp.beta_std + 0.3 * std, 0.15, 2.0)
            mp.samples_count += len(obs)

    def build_30m_windows(self, points: list[TelemetryPoint]) -> list[Window30m]:
        valid = [
            p for p in sorted(points, key=lambda x: x.timestamp)
            if p.ext_temp is not None and p.outdoor_temp is not None and p.hvac_mode != "unavailable"
        ]
        if len(valid) < 2:
            return []

        start_ts = valid[0].timestamp.replace(
            minute=(valid[0].timestamp.minute // 30) * 30, second=0, microsecond=0
        )
        end_ts = valid[-1].timestamp
        windows: list[Window30m] = []
        cur = start_ts
        step = timedelta(minutes=30)

        while cur + step <= end_ts:
            nxt = cur + step
            chunk = [p for p in valid if cur <= p.timestamp < nxt]
            if len(chunk) >= 2:
                invalid_flag = any(
                    p.is_window_open or p.is_boost or p.is_error or p.command_sent_recently
                    for p in chunk
                )
                modes = [p.hvac_mode for p in chunk]
                dom_mode = max(set(modes), key=modes.count)
                t_start = float(chunk[0].ext_temp)
                t_end = float(chunk[-1].ext_temp)
                dt_h = max(0.1, (chunk[-1].timestamp - chunk[0].timestamp).total_seconds() / 3600.0)
                out_mean = sum(float(p.outdoor_temp) for p in chunk) / len(chunk)
                solar_mean = sum(float(p.solar_wm2) for p in chunk) / len(chunk)
                sps = [float(p.setpoint) for p in chunk if p.setpoint is not None]
                sp_mean = (sum(sps) / len(sps)) if sps else None
                uts = [float(p.unit_temp) for p in chunk if p.unit_temp is not None]
                ut_mean = (sum(uts) / len(uts)) if uts else None
                fans = [p.fan_speed for p in chunk if p.fan_speed is not None]
                fan_dom = max(set(fans), key=fans.count) if fans else None

                mp = self.state.modes.get(dom_mode, ModeParameters())
                active_heat = (
                    dom_mode == "heat"
                    and sp_mean is not None
                    and sp_mean > (t_start + mp.beta + 0.2)
                )

                windows.append(
                    Window30m(
                        start=cur,
                        end=nxt,
                        mode=dom_mode,
                        t_start=t_start,
                        t_end=t_end,
                        dt_hours=dt_h,
                        outdoor_mean=out_mean,
                        solar_mean=solar_mean,
                        setpoint_mean=sp_mean,
                        unit_temp_mean=ut_mean,
                        fan_speed=fan_dom,
                        valid_for_physics=not invalid_flag,
                        valid_for_gain=(not invalid_flag) and active_heat,
                    )
                )
            cur = nxt

        return windows

    def fit_physics_and_gain(
        self,
        windows: list[Window30m],
        reference_now: datetime | None = None,
        *,
        warm_start: bool = False,
    ) -> None:
        now = reference_now or datetime.now(timezone.utc)
        phys_windows = [w for w in windows if w.valid_for_physics]
        if len(phys_windows) < 6:
            return

        passive_obs: list[tuple[float, float, float, float]] = []
        for w in phys_windows:
            if w.valid_for_gain:
                continue
            age_days = max(0.0, (now - w.end).total_seconds() / 86400.0)
            rec_w = self._recency_weight(age_days)
            rate = (w.t_end - w.t_start) / w.dt_hours
            diff = w.t_start - w.outdoor_mean
            passive_obs.append((-rate, diff, w.solar_mean, rec_w))

        if passive_obs:
            s_xx = sum(wt * d * d for _, d, _, wt in passive_obs)
            s_xy = sum(wt * d * y for y, d, _, wt in passive_obs)
            if s_xx > 1e-6:
                k_est = _clamp(s_xy / s_xx, 0.002, 0.25)
                if warm_start:
                    self.state.physics.cooling_k = k_est
                else:
                    self.state.physics.cooling_k = _step_limit(
                        self.state.physics.cooling_k,
                        k_est,
                        self.state.physics.samples_count,
                        max_rel_mature=self.max_daily_rel_change,
                        min_abs_step=0.003,
                    )

            s_ss = sum(wt * sl * sl for _, _, sl, wt in passive_obs)
            if s_ss > 1.0:
                s_sy = sum(
                    wt * sl * (y - self.state.physics.cooling_k * d)
                    for y, d, sl, wt in passive_obs
                )
                s_est = _clamp(s_sy / s_ss, 0.0, 0.05)
                if warm_start:
                    self.state.physics.solar_s = s_est
                else:
                    self.state.physics.solar_s = _step_limit(
                        self.state.physics.solar_s,
                        s_est,
                        self.state.physics.samples_count,
                        max_rel_mature=self.max_daily_rel_change,
                        min_abs_step=0.0005,
                    )

            self.state.physics.samples_count += len(passive_obs)

        heat_gain_windows = [w for w in windows if w.valid_for_gain and w.setpoint_mean is not None]
        if len(heat_gain_windows) < 3:
            return

        mp_heat = self.state.modes.setdefault("heat", ModeParameters())
        best_w = mp_heat.bandwidth_w
        best_g = mp_heat.gain_g
        best_err = float("inf")

        for w_cand in [0.5, 1.0, 1.5, 2.0, 3.0]:
            num = 0.0
            den = 0.0
            for win in heat_gain_windows:
                age_days = max(0.0, (now - win.end).total_seconds() / 86400.0)
                rec_w = self._recency_weight(age_days)
                p_val = _clamp((win.setpoint_mean - (win.t_start + mp_heat.beta)) / w_cand, 0.0, 1.0)
                if p_val <= 0.05:
                    continue
                obs_rate = (win.t_end - win.t_start) / win.dt_hours
                exp_no_heat = (
                    -self.state.physics.cooling_k * (win.t_start - win.outdoor_mean)
                    + self.state.physics.solar_s * win.solar_mean
                )
                num += rec_w * p_val * (obs_rate - exp_no_heat)
                den += rec_w * p_val * p_val

            if den <= 1e-6:
                continue

            g_cand = _clamp(num / den, 0.02, 4.0)
            mse = 0.0
            for win in heat_gain_windows:
                p_val = _clamp((win.setpoint_mean - (win.t_start + mp_heat.beta)) / w_cand, 0.0, 1.0)
                pred_rate = (
                    g_cand * p_val
                    - self.state.physics.cooling_k * (win.t_start - win.outdoor_mean)
                    + self.state.physics.solar_s * win.solar_mean
                )
                res = pred_rate - ((win.t_end - win.t_start) / win.dt_hours)
                mse += _huber_weight(res) * (res ** 2)

            if mse < best_err:
                best_err = mse
                best_w = w_cand
                best_g = g_cand

        if warm_start:
            mp_heat.bandwidth_w = best_w
            mp_heat.gain_g = best_g
        else:
            mp_heat.bandwidth_w = _step_limit(
                mp_heat.bandwidth_w,
                best_w,
                mp_heat.samples_count,
                max_rel_mature=self.max_daily_rel_change,
                min_abs_step=0.15,
            )
            mp_heat.gain_g = _step_limit(
                mp_heat.gain_g,
                best_g,
                mp_heat.samples_count,
                max_rel_mature=self.max_daily_rel_change,
                min_abs_step=0.25,
            )

        mp_heat.samples_count += len(heat_gain_windows)
        self.state.last_updated = now.isoformat()
