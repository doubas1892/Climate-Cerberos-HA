# Climate Cerberos for Home Assistant

**Climate Cerberos** is an advanced smart control layer built on top of the *Daikin Onecta* integration (and compatible heat pumps / air conditioners). It creates a virtual thermostat (`climate.smart_<room>`) for each room, driven by an external room temperature sensor in the living zone, hourly weather forecasts, electricity tariffs, solar gains (cloudiness and sun elevation), occupancy presence, adaptive room physics learning, strict Daikin Cloud API rate-limit budget management, and compressor anti-short-cycling protection.

---

## Table of Contents
1. [How Target Temperature Calculation Works](#1-how-target-temperature-calculation-works)
2. [Sensor Bias Model & Adaptive Learning (`learning.py`)](#2-sensor-bias-model--adaptive-learning-learningpy)
3. [Heat Pump Anti-Short-Cycling Guard](#3-heat-pump-anti-short-cycling-guard)
4. [API Rate-Limit Budget Management](#4-api-rate-limit-budget-management)
5. [Automatic Season Determination](#5-automatic-season-determination)
6. [Detailed Configuration Reference](#6-detailed-configuration-reference)
   - [Core Entities](#core-entities)
   - [Base Temperatures & Live Dashboard Controls](#base-temperatures--live-dashboard-controls)
   - [Adjustments](#adjustments)
   - [Season](#season)
   - [Night Mode](#night-mode)
   - [Boiler](#boiler)
   - [API Budget](#api-budget)
   - [Behaviour & Pump Guard](#behaviour--pump-guard)
   - [Room Settings](#room-settings)
7. [Summary of Created Home Assistant Entities](#7-summary-of-created-home-assistant-entities)
8. [Observe Only (Dry Run) Switch](#8-observe-only-dry-run-switch)

---

## 1. How Target Temperature Calculation Works

The calculation of the final temperature sent to the physical Daikin indoor unit (`unit_setpoint`) runs in three stages:

### Stage A: Core Room Target (`Core Target`)
Based on the active season (`heat` / `cool`) and the selected room profile (`comfort`, `eco`, `boost`):

$$\text{Core} = T_{\text{base}}(\text{season}, \text{profile}) + \text{Offset}_{\text{room}} + \text{Shift}_{\text{manual}} + \text{Offset}_{\text{extra}} + \text{Offset}_{\text{night}} + \text{Throttle}_{\text{soft}}$$

* **Base temperature ($T_{\text{base}}$):** Global baseline temperature for the active profile. For the **Comfort** profile, this can be adjusted both in the integration configuration and directly from a dashboard using `number.climate_cerberos_base_heat_comfort` and `number.climate_cerberos_base_cool_comfort`.
* **Room offset:** Permanent temperature offset for a specific room (e.g., `+1.0 °C` in a bathroom).
* **Manual shift (`manual_shift`):** Immediate adjustment made by the user on the `climate.smart_<room>` thermostat card (range `-4.0 °C` to `+4.0 °C`). Resets when changing presets or pressing the **`Reset manual offset`** button (`button.smart_<room>_reset_manual_offset`).
* **Extra mode (Modifier):** Applied when at least one auxiliary entity (e.g., gaming PC, oven) is `on`; either shifts the target or turns the unit off depending on the configured action.
* **Room mode priority (`mode_priority`):** Defines precedence between extra mode, night mode, and presence (e.g., whether absence suppresses extra mode or night ignores presence). Hard safety protections (open window, boiler lock, and kill-switch limits `too_hot_off` / `too_cold_off`) always take top priority.
* **Night mode:** Lowers the heating target or raises the cooling target during sleeping hours.
* **Soft throttling:** When the room temperature approaches within `1.0 °C` of the shut-off threshold (`too_hot_off` / `too_cold_off`), the target is smoothly trimmed by `0.5 °C` to `1.5 °C` so the inverter compressor modulates down instead of short-cycling.

### Stage B: Dynamic Optimizations (`Soft Shifts`)
Smart optimizations are added/subtracted on top of the core target (writes triggered solely by soft shifts are queued with the lowest priority `OPTIMIZE`):
* **Electricity tariff:** Moves the target toward comfort during cheap tariff hours (thermal storage/pre-conditioning) and toward savings during expensive hours *(can be ignored at night)*.
* **Weather forecast:**
  * *Pre-cool:* Lowers the cooling target if the 12-hour forecast maximum reaches the heat-wave threshold.
  * *Warm spell:* Relaxes the heating target if the 12-hour forecast maximum exceeds the warm-spell threshold.
* **Solar gains (Cloudiness + Sun Elevation):** Lowers the heating target when the sun elevation is above the threshold (default `> 10°`) and cloud cover is low (`≤ 40 %`).
* **Occupancy presence:** Shifts the target toward energy savings when nobody is home.

The result of Stages A and B is clamped to the room's `min_temp` and `max_temp`. This value is exposed in Home Assistant as the **target temperature of `climate.smart_<room>`**.

### Stage C: Physical Unit Conversion (`Unit Setpoint`)
Because an indoor AC/heat-pump unit measures temperature using its internal intake sensor near the ceiling, a **dynamic bias** (tailored separately for anti-overshoot heating and for cooling) is added to the calculated target:

$$\text{Unit Setpoint} = \text{Round}\Big(\text{Target Temperature} + \text{Bias},\ \text{unit step}\Big)$$

The value is clamped to the physical unit's hardware min/max limits and sent only if it differs from the unit's current setpoint by at least the **write hysteresis** (`write_hysteresis`).

---

## 2. Sensor Bias Model & Adaptive Learning (`learning.py`)

An indoor unit's internal sensor sits near the ceiling inside the unit housing and does not reflect the true temperature in the occupied zone. Moreover, the discrepancy varies with heating/cooling load and building heat loss.

### A) Physics & Weather-Compensated Bias
1. **Heating mode (anti-overshoot model):** Uses the configured default bias as a taming offset (`-3.0 °C` to `+0.5 °C`), combined with dynamic feedback on room temperature error (`target_room - room_temp`), cold-weather compensation below `10 °C` (up to `+0.5 °C`), and solar gain reduction (`-0.5 °C`).
2. **Cooling / general model:** Blends an online exponential moving average (EMA) of `internal_sensor - external_sensor` (sampled in steady state at least 10 minutes after a write) with outdoor temperature compensation below `15 °C`, target temperature scaling above `20 °C`, and solar correction (up to `-0.4 °C`).

### B) Adaptive Room Physics Learner (`AutopilotLearner`)
Each room maintains a rolling 48-hour telemetry buffer and fits 30-minute windows every 15 minutes:
* **Sensor bias (`beta`) & variance (`beta_std`):** Estimated from idle periods (no open window, no boost, no recent command) using exponential forgetting (14-day half-life).
* **Thermal loss (`cooling_k`) & solar gain (`solar_s`):** Estimated from passive 30-minute windows based on indoor-outdoor temperature difference and solar irradiance.
* **Unit heating gain & bandwidth (`gain_g`, `bandwidth_w`):** Estimated from active heating windows based on room temperature response to setpoint differential.
* **1-hour forecast & accuracy (`rolling_mae_1h`):** Predicts room temperature 60 minutes ahead and evaluates mean absolute error (MAE) once actual readings arrive. Once validated with at least 24 samples and `MAE ≤ 0.25 °C` (`ready_for_control = True`), learned parameters smoothly blend into bias control weighted by `confidence_weight`.
* All learned metrics are exposed on **`sensor.smart_<room>_learning_diagnostics`** as well as in the climate entity's attributes and persisted in Home Assistant storage.

---

## 3. Heat Pump Anti-Short-Cycling Guard

When multiple indoor units share a single outdoor heat pump, the coordinator monitors group activity (`any_unit_active`) to prevent inefficient compressor short-cycling:

* **Minimum pump run time (`min_pump_on_minutes`, default `60 min`):** When the heat pump starts after being idle for at least `pump_idle_before_run_minutes` (default `30 min`), at least one unit is kept active for the configured minimum run window.
* **Aggressive fallback during minimum run:** If a room approaches its target temperature before `min_pump_on_minutes` expires, the unit is **not** turned off; instead, its setpoint is shifted aggressively (`pump_fallback_step_c`) so the compressor modulates down smoothly without overheating or overcooling.
* **Safe shutoff & minimum off cooldown (`min_pump_off_minutes`, default `60 min`):** Once the minimum run time has elapsed, turning off the last running unit is permitted only if room temperatures sit safely within `pump_safe_off_band_c` so the pump can remain off for at least `min_pump_off_minutes`. If room temperature drifts back toward the restart threshold during fallback, the heating/cooling cycle repeats smoothly.

---

## 4. API Rate-Limit Budget Management

The Daikin Cloud API (Onecta) enforces a daily limit of **200 requests per 24 hours** (and max 20 per minute), shared between Daikin Onecta polling and outgoing control writes.

**Climate Cerberos** monitors the remaining daily request counter (`gateway_entity`), automatically detects daily resets, and learns the hourly polling consumption from Recorder history.

### Spendable Budget (`Spendable requests`)
$$\text{Spendable} = \text{Remaining} - \text{Reserve (\%)} - (\text{Polling/h} \times \text{Hours to reset})$$

Based on the affordable write rate (`writes_per_hour`), the system transitions across 4 modes:

| Mode | Trigger Condition | Min Write Interval | Write Hysteresis | Allowed Priorities |
| :--- | :--- | :--- | :--- | :--- |
| **Normal** | Sufficient budget | `1×` (default 10 min) | `1×` (default 0.5 °C) | All (`SAFETY`, `USER`, `COMFORT`, `OPTIMIZE`) |
| **Eco** | Below `eco_below` (4/h) | `3×` longer (30 min) | `2×` larger (1.0 °C) | `SAFETY`, `USER`, `COMFORT` (skips minor optimizations) |
| **Minimal** | Below `minimal_below` (1.5/h) | `6×` longer (60 min) | `3×` larger (1.5 °C) | `SAFETY` and `USER` only |
| **Fallback** | Spendable budget `≤ 0` | – | – | Uses one write to hand control over to the Daikin unit's internal schedule |

* **Hard safety floor (`HARD_FLOOR = 3`):** Once only 3 requests remain in the daily quota, all writes are halted to prevent cloud lockout.
* **Shared write queue:** All outgoing service calls pass through a serialized queue with a minimum spacing (`write_gap_s`, default `3 s`) to respect per-minute rate limits.

---

## 5. Automatic Season Determination

All rooms share a single global season (`heat`, `cool`, or `off`) because a shared heat pump cannot simultaneously heat one room and cool another. In **Automatic (`auto`)** mode, season selection follows these rules:

1. **Heating (`heat`):** 24-hour forecast average drops to or below `auto_heat_below_avg24` (default `12 °C`).
2. **Cooling (`cool`):** 12-hour forecast average reaches `auto_cool_above_avg12` (`22 °C`) **or** 12-hour forecast maximum reaches `auto_cool_above_max12` (`27 °C`).
3. **Mild weather (shoulder seasons):** When the forecast requires neither heating nor cooling, indoor room temperatures are checked—heating starts if the coldest room drops to `auto_indoor_heat_below` (`19.5 °C`); cooling starts if the warmest room rises to `auto_indoor_cool_above` (`25.5 °C`).
4. **Anti-flapping protection:** Season transitions require exceeding a hysteresis margin (`auto_margin`, default `1.0 °C`) and respecting a minimum dwell time (`mode_dwell_hours`, default `6 hours`).

---

## 6. Detailed Configuration Reference

### Core Entities
* **Gateway rate-limit sensor (`gateway_entity`):** *Required.* Sensor from the Daikin Onecta integration ending in `_gateway_ratelimit_remaining_day`.
* **Weather entity (`weather_entity`):** `weather.*` entity supporting hourly forecasts (e.g., Met.no, OpenWeatherMap).
* **Outdoor temperature sensor (`outdoor_temp_entity`):** Physical outdoor sensor for more accurate short-term outlook and bias calculation.
* **Cloudiness sensor (`cloudiness_entity`):** Sensor reporting cloud cover percentage (`0–100 %`), smoothed via EMA.
* **Presence entity (`presence_entity`):** `binary_sensor`, `person`, `group`, or `input_boolean` (`on` / `home` = someone is home).
* **Cheap-tariff entity (`tariff_entity`):** Binary sensor or schedule indicating low-tariff / cheap spot electricity hours (`on` = cheap).
* **Invert tariff entity (`tariff_invert`):** Enable if your entity is `on` during **expensive** tariff periods.

### Base Temperatures & Live Dashboard Controls
Default target temperatures for the 3 profiles (**Comfort**, **Eco**, **Boost**) separated by **Cooling** and **Heating** seasons, selectable via the *Preset* selector on `climate.smart_<room>`.
* For the **Comfort** profile, two live `number` entities are created under *Configuration* on the main *Climate Cerberos* device for direct dashboard control:
  * **`number.climate_cerberos_base_heat_comfort`** – base heating comfort temperature (`10–35 °C`, step `0.5 °C`).
  * **`number.climate_cerberos_base_cool_comfort`** – base cooling comfort temperature (`10–35 °C`, step `0.5 °C`).
  * Changes take effect immediately across all rooms and persist in the integration's config entry options across restarts.

### Adjustments
All shifts are entered as **positive numbers in °C**—the system automatically applies the proper sign based on heating or cooling season:
* **Cheap / Expensive tariff shift:** Shifts target toward comfort during cheap electricity and toward savings during expensive electricity (`0` = disabled).
* **Heat wave: forecast max / pre-cool shift:** Lowers cooling target when 12-hour forecast maximum reaches the heat-wave threshold.
* **Heating: warm spell / relax shift:** Lowers heating target when 12-hour forecast maximum exceeds the warm-spell threshold.
* **Heating: sunny if cloudiness at or below (%):** Maximum cloud cover percentage (default `40 %`) considered sunny.
* **Heating: lower target when sunny by (°C):** Heating target reduction during sunny conditions (default `1.0 °C`).
* **Heating: minimum sun elevation (°):** Minimum elevation from `sun.sun` (default `10°`) required for solar gain adjustment.
* **Nobody home: shift towards saving (°C):** Target shift when away (default `2.0 °C`).

### Season
* **Season mode:** `Automatic`, `By calendar months`, `Always cooling`, `Always heating`, or `Off`.
* **Cooling / Heating months:** Used only in calendar mode.
* **Auto thresholds, hysteresis margin, and minimum dwell hours:** Parameters governing automatic season switching as described in [Section 5](#5-automatic-season-determination).

### Night Mode
* **Enable night mode:** Master switch for global night mode.
* **Night schedule (`night_schedule_entity`):** Optional `schedule` or `binary_sensor`. When configured, overrides the fixed time window below (`on` = night).
* **Night starts at / ends at:** Time window (may span midnight, e.g., `22:00` → `06:00`).
* **Heating / Cooling night offset:** Amount by which heating is lowered or cooling is raised at night.
* **Ignore tariff at night:** Prevents cheap night tariffs from overheating bedrooms.
* **Night: switch off instead of only lowering the target (`night_off_enabled`):** Turns the unit completely `off` while the room holds temperature above/below the **night fallback temperature** (with hysteresis defined by **switch-off margin**).

### Boiler
For systems where domestic hot water (DHW) shares the same outdoor heat pump with air conditioning:
* **Boiler shares the heat pump:** Enables cooling lockout during DHW heating.
* **Cooling blocked from / until:** Daily scheduled boiler window.
* **Boiler demand entity:** Entity that blocks cooling whenever `on`, regardless of time window.
* **Unit action during block:** `Turn off` or `Fan only`.

### API Budget
* **Daily request limit:** Default `200`.
* **Reserve for safety actions (%):** Percentage of quota (default `15 %`) reserved so safety actions (open windows, boiler conflicts) always succeed.
* **Assumed requests per write:** Default `1.0` (combined mode + temperature changes automatically count as `2.0`).
* **ECO / MINIMAL mode below (writes/h):** Rate thresholds triggering reduced write frequency and wider hysteresis.
* **Minimum minutes between writes per unit:** Per-unit rate limiter (default `10 min`).
* **Seconds between any two writes:** Global queue spacing (default `3 s`).

### Behaviour & Pump Guard
* **Window open / close delay:** How long a window must stay open before shutting down the unit (default `2 min`) and how long after closing before resuming normal operation.
* **Setpoint write hysteresis:** Minimum temperature difference required before sending a new setpoint command (default `0.5 °C`).
* **Hold after manual change:** Duration (`60 min`) that **Climate Cerberos** pauses control (`hold`) for a room after someone adjusts the unit via remote control or the Daikin app.
* **Settle time after a write:** Grace window (`10 min`) after a command is sent from HA during which cloud state updates are not misinterpreted as manual user overrides.
* **Pump guard:** Minimum pump run duration after idle (`min_pump_on_minutes` / `pump_idle_before_run_minutes`), minimum off cooldown (`min_pump_off_minutes`), safe-off band (`pump_safe_off_band_c`), and fallback step (`pump_fallback_step_c`).

### Room Settings
* **Daikin climate entity:** Target `climate.*` entity from Daikin Onecta.
* **External temperature sensor:** True room temperature sensor.
* **Daikin schedule select (`schedule_entity`):** Optional `select.*` entity used to switch to the unit's internal weekly schedule if the API budget is exhausted (configurable separately for heating and cooling).
* **Window / door sensors:** List of binary sensors; opening any sensor pauses the unit.
* **Room presence sensors:** Local room occupancy sensors (override global presence).
* **Offset when cooling / heating:** Room-specific temperature offset.
* **Default sensor bias (`default_bias`):** Initial sensor offset estimate before enough runtime samples are gathered (default `0.5 °C`).
* **Minimum / Maximum target:** Safety setpoint bounds for the room.
* **Cooling / Heating cut-off (`too_cold_off` / `too_hot_off`):** Hard room temperature shut-off threshold (with `0.5 °C` hysteresis). Takes precedence even over extra-mode offsets.
* **Extra-mode entities & action:** Auxiliary triggers (e.g., gaming PC, oven) that either shift the setpoint or turn the unit off immediately.
* **Mode priority (`mode_priority`):** Precedence order among extra mode, night mode, and presence.
* **Night mode of this room:** `Global`, `Individual` (opens a dedicated night configuration step for the room), or `None` (e.g., for a living room).

---

## 7. Summary of Created Home Assistant Entities

### Main Device (`Climate Cerberos`)
* **`switch.climate_cerberos_observe_only_dry_run`** *(Configuration)*: Toggles *Observe only (Dry Run)* mode.
* **`number.climate_cerberos_base_heat_comfort`** *(Configuration)*: Live adjustable base heating comfort temperature.
* **`number.climate_cerberos_base_cool_comfort`** *(Configuration)*: Live adjustable base cooling comfort temperature.
* **`sensor.climate_cerberos_season`**: Current active season (`heat`, `cool`, `off`).
* **`sensor.climate_cerberos_budget_mode`** *(Diagnostic)*: Current API budget mode (`normal`, `eco`, `minimal`, `fallback`).
* **`sensor.climate_cerberos_budget_remaining`** *(Diagnostic)*: Remaining daily API requests.
* **`sensor.climate_cerberos_budget_spendable`** *(Diagnostic)*: Spendable requests after subtracting safety reserve and expected polling.
* **`sensor.climate_cerberos_polling_per_hour`** *(Diagnostic)*: Estimated hourly polling consumption.
* **`sensor.climate_cerberos_hours_to_reset`** *(Diagnostic)*: Hours remaining until the next daily quota reset.
* **`sensor.climate_cerberos_outlook_avg_4h` / `12h` / `24h` / `max_12h` / `min_12h` / `sunny_hours_4h`**: Derived hourly weather forecast metrics.

### Per-Room Device (`Smart <Room>`)
* **`climate.smart_<room>`**: Virtual room thermostat (`AUTO` / `OFF` modes, `comfort` / `eco` / `boost` presets; adjusting target temperature updates `manual_shift` in `0.5 °C` steps).
* **`button.smart_<room>_reset_manual_offset`** *(Configuration)*: Immediately resets `manual_shift` to `0.0 °C` and clears any active manual hold.
* **`sensor.smart_<room>_learning_diagnostics`** *(Diagnostic)*: Rolling 1-hour prediction error (`rolling_mae_1h` in °C) with attributes `beta_heat`, `beta_cool`, `gain_heat`, `bandwidth_heat`, `cooling_k`, `solar_s`, `confidence_heat`, `ready_for_control`, `last_prediction_1h`, and `room_temp_deviation`.

---

## 8. Observe Only (Dry Run) Switch

On the **Climate Cerberos** device in Home Assistant, you will find the **`Observe only (dry run)`** switch, which is **ON by default** after initial installation:
* **ON:** The integration evaluates all rules, tracks the API budget and weather outlook, and exposes decisions in the attributes of `climate.smart_<room>` (`would_do`, `unit_setpoint`, `bias`, `reasons`) and in the logs, **without sending any commands to the physical units**. Ideal for safely verifying behaviour after setup.
* **OFF:** **Climate Cerberos** actively controls the Daikin units and sends setpoint and mode commands.
