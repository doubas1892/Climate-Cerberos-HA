# Climate Cerberos

Budget-aware smart wrapper around existing Daikin `climate.*` entities (HACS `daikin_onecta`).
It never talks to the Daikin cloud itself: it reads the climate entities and the gateway
rate-limit sensor, and writes through the normal `climate.*` / `select.*` services.

It's my first attempt, so it is very simple and there are lot of opportunities for improvement. I am no fragile being, please don’t hesitate to provide honest feedback... ;)

<img width="512" height="512" alt="icon@2x" src="https://github.com/user-attachments/assets/78c9205c-44e5-4669-8330-ca3ff8760d9b" />




## Prerequisites

### Required
- **Daikin Onecta integration (HACS `daikin_onecta`):** Existing `climate.*` entities for each indoor unit you want to control.
- **API rate-limit sensor (`gateway_entity`):** Daily remaining cloud requests counter from Daikin Onecta (`sensor.*_gateway_ratelimit_remaining_day`).
- **External room temperature sensors (`temp_entity`):** One real temperature `sensor.*` per configured room (measured in the occupied zone, away from the ceiling unit).
- **Sun integration (`sun.sun`):** Built-in Home Assistant `sun.sun` entity (provides solar elevation for solar gain compensation).

### Recommended & Optional
- **Hourly weather entity (`weather_entity`):** A `weather.*` entity supporting `weather.get_forecasts` with `type: hourly` (e.g., Met.no, OpenWeatherMap) for automatic season switching, pre-cooling, and warm-spell relaxation.
- **Cloudiness sensor or template helper (`cloudiness_entity`):** A `sensor.*` reporting current cloud cover in `%` (`0–100 %`), used together with `sun.sun` elevation to trim heating during sunny periods.
- **Outdoor temperature sensor (`outdoor_temp_entity`):** Local outdoor `sensor.*` to refine short-term outlook and dynamic sensor bias.
- **Window / door contact sensors (`window_entities`):** `binary_sensor.*` entities per room to pause conditioning when a window is opened.
- **Presence & tariff entities (`presence_entity`, `room_presence_entities`, `tariff_entity`):** `binary_sensor`, `person`, `group`, `input_boolean`, `schedule`, or `switch` entities for away setbacks and cheap/expensive electricity tariff shifting.
- **Unit schedule select entities (`schedule_entity`):** `select.*` entities from Daikin Onecta to hand over control to the unit's internal weekly schedule if the API budget enters `FALLBACK` mode.
- **Boiler demand / DHW entities (`boiler_trigger_entity`):** Optional `binary_sensor` / `switch` / `input_boolean` if domestic hot water shares the same outdoor heat pump.
- **Recorder integration:** Enabled by default in Home Assistant; used on startup to learn historical polling rates and quota reset times.

## Install
Copy `custom_components/climate_cerberos` into your HA `config/custom_components` folder, restart Home Assistant, add the **Climate Cerberos** integration, and open **Configure** to set up core entities and rooms.

## Target temperature & live dashboard controls
`target = base(profile, season) + room offset + manual shift + extra mode + night offset + soft throttle`
`        + tariff + forecast (pre-cool / warm spell) + solar (cloudiness & sun elevation) + presence`, clamped to min/max.

- **Live comfort temperature entities (`number.py`):**
  - `number.climate_cerberos_base_heat_comfort` and `number.climate_cerberos_base_cool_comfort` allow editing the global **Comfort** base temperatures directly from a dashboard card (10–35 °C, step 0.5 °C). Changes take effect immediately and are persisted in the integration's config entry options.
- **Manual shift & reset button (`button.py`):**
  - Adjusting the target temperature on `climate.smart_<room>` shifts `manual_shift` (−4.0 to +4.0 °C).
  - `button.smart_<room>_reset_manual_offset` resets `manual_shift` back to `0.0 °C` and clears any active manual hold.

## Sensor bias & adaptive room learning (`learning.py`)
The Daikin receives `target + bias` rounded to the unit's temperature step:
- **Heating anti-overshoot model:** Uses a negative/taming base offset combined with room temperature error feedback, outdoor cold compensation, and solar gain reduction so the unit modulates smoothly without short-cycling.
- **Cooling / general bias model:** Combines an online EMA of `(unit_sensor − external_sensor)` with outdoor temperature, target temperature, and solar irradiance factors.
- **Adaptive physics & bias learner (`AutopilotLearner`):** Collects 48h of room telemetry and fits 30-minute windows every 15 minutes to estimate sensor bias (`beta`), thermal loss (`cooling_k`), solar gain (`solar_s`), and heating gain/bandwidth (`gain_g`, `bandwidth_w`). Once validated against 1-hour-ahead predictions (`rolling_mae_1h ≤ 0.25 °C` with ≥ 24 samples), learned parameters blend into bias control according to `confidence_weight`.

## Compressor / Pump anti-short-cycling guard
When multiple indoor units share a single outdoor heat pump:
- **Minimum run time (`min_pump_on_minutes`, default 60 min):** When the heat pump starts after being idle for at least `pump_idle_before_run_minutes` (default 30 min), at least one unit is kept active for the minimum run duration.
- **Aggressive fallback modulation:** If the room approaches target temperature before the minimum run time expires, the setpoint is shifted aggressively instead of turning the unit off, keeping the compressor running smoothly without overheating/overcooling.
- **Safe shutoff & minimum off time (`min_pump_off_minutes`, default 60 min):** Turning off the last running unit is allowed only when room temperatures are safely within target margin so the pump will not need to restart immediately.

## API budget (writes only)
- `spendable = remaining − reserve − estimated_polling × hours_to_reset`
- Polling = every drop of the gateway sensor not explained by our own writes. Reset time is learned from recorder history (any increase of the counter = reset).
- Modes: `NORMAL` → `ECO` (3× longer min interval, 2× hysteresis) → `MINIMAL` (6×, 3×) → `FALLBACK` (one write: unit switches to its own Daikin schedule).
- Priorities: `SAFETY > USER > COMFORT > OPTIMIZE`, with a hard floor of 3 remaining requests.
- One shared write queue (serialised, spaced by `write_gap_s`).

## Season and HVAC exclusivity
One season for the whole system (`cool` / `heat` / `off`) – units can never mix modes.
Modes: `auto` (24h/12h forecast + indoor temperature thresholds in mild weather), `calendar` months, or forced (`cool` / `heat` / `off`). Minimum dwell time and hysteresis prevent flapping.

## Night mode (Configure → Night mode, and per room)
Every room has **Night mode of this room**: *Global* (default), *Individual* (opens a dedicated night settings step), or *None*.
- **When is it night?** Either the time window `night_start` → `night_end` (may span midnight), or a **night schedule** entity (`schedule`, `binary_sensor`, or `input_boolean`): while `on`, it is night and the time window is ignored.
- **Night offset & tariff:** Heating target lowered by `night_offset_heat`, cooling target raised by `night_offset_cool`; optional tariff ignore at night.
- **Night off (`night_off_enabled`):** Turns the unit `off` while the room holds temperature between the fallback temperature and fallback ± `night_off_margin` (with hysteresis).

## Room details
- **Presence sensors (multiple):** At least one `on` = present; falls back to global presence if none are usable.
- **Extra-mode entities (multiple, e.g. gaming PC/oven):** Action *offset* shifts target; action *off* turns the unit off (`extra_mode`).
- **Mode priority (`mode_priority`):** Configurable precedence between extra mode, night mode, and presence.
- **Soft throttling & cut-offs:** Gradually trims target within `1.0 °C` of `too_hot_off` / `too_cold_off` before switching the unit off at the hard cut-off limit.
- **Fallback schedules:** Separate schedule options for heating (`fallback_schedule_heat`) and cooling (`fallback_schedule_cool`) when the API budget is exhausted.

## Boiler on the same heat pump
Window (e.g. 11:00–13:00) and/or a demand entity blocks **cooling** for rooms flagged "shares heat pump"; the unit goes `off` or `fan_only`.

## Observe only / dry run (default ON)
Switch **`switch.climate_cerberos_observe_only_dry_run`** (device *Climate Cerberos*, config category).
ON = all decisions are computed and shown on `climate.smart_<room>` (`would_do`, `reasons`, `unit_setpoint`, `dry_run`) and logged at INFO as `[dry-run] …`, without sending commands to the units. Toggled at runtime without reload.

## Entities summary
- **Main device (`Climate Cerberos`):**
  - `switch.climate_cerberos_observe_only_dry_run`
  - `number.climate_cerberos_base_heat_comfort`, `number.climate_cerberos_base_cool_comfort`
  - `sensor.climate_cerberos_season`, `budget_mode`, `budget_remaining`, `budget_spendable`, `polling_per_hour`, `hours_to_reset`, `outlook_avg_4h`, `outlook_avg_12h`, `outlook_avg_24h`, `outlook_max_12h`, `outlook_min_12h`, `sunny_hours_4h`
- **Per-room device (`Smart <Room>`):**
  - `climate.smart_<room>`
  - `button.smart_<room>_reset_manual_offset`
  - `sensor.smart_<room>_learning_diagnostics`

<a href="https://buymeacoffee.com/doubas" target="_blank">
  <img src=".github/bmc-button.png" alt="Buy me a snack" height="45">
</a>
