# De'Longhi Coffee for Home Assistant

<p align="center">
  <img src="custom_components/delonghi_coffee/brand/logo.png" alt="De'Longhi Coffee" width="400">
</p>

<p align="center">
  <a href="https://github.com/hacs/integration"><img src="https://img.shields.io/badge/HACS-Custom-orange.svg" alt="HACS"></a>
  <a href="https://github.com/sk7n4k3d/delonghi-ha/releases"><img src="https://img.shields.io/github/v/release/sk7n4k3d/delonghi-ha" alt="GitHub Release"></a>
</p>

Home Assistant custom integration for Wi-Fi-enabled De'Longhi coffee machines, including the Eletta Explore and PrimaDonna Soul, via the De'Longhi Coffee Link cloud API.

> 🆕 **For Eletta Ultra and PrimaDonna Aromatic machines using My Coffee Lounge** (Daedalus stack), see the companion repo
> [`sk7n4k3d/delonghi-daedalus-ha`](https://github.com/sk7n4k3d/delonghi-daedalus-ha).
> Search for **De'Longhi My Coffee Lounge (Daedalus)** in the default catalog of Home Assistant's
> built-in Marketplace (2026.11 and later) or HACS (earlier versions).
>
> [![Open Daedalus in Marketplace][daedalus-marketplace-badge]][daedalus-marketplace]
>
> [Open Daedalus in HACS](https://my.home-assistant.io/redirect/hacs_repository/?owner=sk7n4k3d&repository=delonghi-daedalus-ha&category=integration)
>
> Daedalus uses a separate protocol based on Gigya and AWS IoT. Its source code lives in this
> monorepo under `custom_components/delonghi_daedalus/`, and the companion repo packages its releases.
>
> Daedalus ≥ 0.4.0 optional **cloud telemetry** (read-only, opt-in) maps the known AWS shadow
> fields to named entities (EN/FR/RO/PL) — alarms surface as `binary_sensor` (`problem`). Field mapping
> credits: @mimasek71 (issue #18). Example Lovelace card:
> [`docs/daedalus-cloud-card.yaml`](docs/daedalus-cloud-card.yaml).
> [See current alerts and care reminders](docs/daedalus-attention.md) on one dashboard card.
> [See status, accessories, care and brew counts together](docs/daedalus-device-dashboard.md).
> [Set up My Coffee Lounge and upgrade an existing LAN connection](docs/daedalus-setup.md).
> [Show daily and weekly preparation counts](docs/daedalus-preparation-dashboard.md)
> on a Home Assistant dashboard if your machine reports lifetime brewing statistics.
> [Show brewing counts by time of day](docs/daedalus-brewing-hours.md) if your machine reports the optional buckets.
> [Track individual drinks and hot or cold preparations](docs/daedalus-drink-statistics.md) on machines that report recipe statistics.
> [See hot milk carafe and rinse readings](docs/daedalus-hot-carafe.md) on the PrimaDonna Aromatic ECAM630.70.
>
> Import the [Daedalus maintenance notification blueprint](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fsk7n4k3d%2Fdelonghi-ha%2Fblob%2Fmaster%2Fblueprints%2Fautomation%2Fdaedalus-maintenance-notifications.yaml)
> to get Home Assistant Companion app alerts for low water, empty beans, full grounds, descaling,
> general cleaning requests, brew unit cleaning and water filter replacement. Enable cloud telemetry,
> then select your Companion app phone and the corresponding sensors that your machine exposes.
> Leave unsupported alerts empty. An alert is sent when a selected sensor changes from off to on.
> [Show coffee machine care readings and set an early warning](docs/daedalus-care-dashboard.md)
> for descaling or filter replacement on machines that report maintenance percentages.
> [Keep an observed maintenance history](docs/daedalus-observed-maintenance.md) when your machine
> reports lifetime descale or water filter registration counts through cloud telemetry.
> [Keep a manual maintenance history](docs/daedalus-maintenance-history.md) for descaling,
> water filter replacement and brew unit cleaning.
> [Keep a local coffee and grinder journal](docs/daedalus-coffee-journal.md) to record beans,
> grinder settings and tasting notes.
>
> PrimaDonna Aromatic **ECAM63070** monitoring was verified with Daedalus v0.4.7 on Home Assistant
> Core 2026.11.1 using an EU owner account. The LAN connection, standby state and firmware
> sensors worked with display/main board 1.2.0 and Wi-Fi module 2.5.3.
>
> Machines that report lifetime brewing statistics, including the PrimaDonna Aromatic ECAM63070,
> also expose the `Brew`, `Stopped`, and `InError` counters as separate sensors.
>
> The optional **Warm up** action supports the EU PrimaDonna Aromatic ECAM630.70 with UI and mainboard
> firmware 1.2.0 and Wi-Fi firmware 2.5.3. An attended test confirmed startup, initial heating and
> rinsing on that combination. The EU Eletta Ultra ECAM47070 is also supported experimentally; its
> firmware is not version-gated and startup was confirmed on one machine. Enable **Warm up** in the
> integration options and press **Warm up** on the machine's device page. Manual presses require a
> Home Assistant administrator. For an automation,
> select one machine's configuration entry in the `delonghi_daedalus.warm_up` action. For the first
> run, attend the machine and keep the spouts clear for the hot-water rinse.
> Each invocation checks ownership and firmware, then sends one power-on request only after the machine
> reports Standby. A matching reply acknowledges the request. Check the appliance to confirm warm-up.
> Home Assistant records the attempt before sending and keeps the record across restarts if delivery
> is uncertain. Check the machine before turning the option off and on for that entry to re-enable it.
> [Upstream contribution #59](https://github.com/sk7n4k3d/delonghi-ha/pull/59)
>
> An automation action saved with the machine selector looks like this.
>
> ```yaml
> - action: delonghi_daedalus.warm_up
>   data:
>     config_entry_id: YOUR_CONFIGURATION_ENTRY_ID
> ```
>
> [Get a Companion app notification when the machine returns to idle after warm-up](docs/daedalus-warmup-idle.md).
>
> [Warm-up protocol reference by FA9US](https://github.com/FA9US/mycoffeeHASS/tree/7b34164d0a3a5ec1032c410c6f35253362732328)

## Features

- **Power switch** — single on/off toggle (`switch.power`) to wake from standby or put the machine to sleep
- **All 50+ beverages** — universal recipe-to-brew conversion, every drink your machine supports works out of the box
- **Pre-brew safety checks** — verifies water tank, grounds container, coffee beans, accessory presence, and machine state before brewing
- **30+ sensors** — beverage counters, maintenance stats, descale progress %, filter usage %, grounds container fill level
- **19 binary sensors** — all machine alarms (water empty, grounds full, descale needed, beans empty, drip tray, hydraulic, heater probe, and more)
- **Accessory detection** — milk-based drinks require the Latte Crema module; the integration checks it is attached before sending the brew command
- **16 language translations** — da, de, en, es, fr, it, ja, ko, nb, nl, pl, pt, ru, sv, uk, zh-Hans
- **Multi-region support** — EU and US Ayla/Gigya endpoints (China is a [known limitation](docs/china-region-limitation.md))
- **Cloud polling** — monitor status every 60 s, automatically accelerated to 10 s while the machine is in a transient state (brewing, descaling, rinsing…), with a full counter/profile refresh every 10 min
- **Automatic token refresh** and retry logic with backoff
- **Reauth flow** — seamless re-authentication when credentials expire

## Supported Machines

This integration connects to Wi-Fi-enabled machines through the **De'Longhi Coffee Link** cloud (Ayla Networks).

- **Eletta Explore (ECAM450.xx)** — primary development and testing machine
- **PrimaDonna Soul (ECAM610.xx)** — confirmed working by community
- **Dinamica Plus (ECAM370.xx)** — known to the model table; the note below applies to the Bluetooth-only variant
- PrimaDonna Class, PrimaDonna Elite, PrimaDonna S
- Maestosa

The **Dinamica Plus ECAM370.95.S** pairs with Coffee Link over Bluetooth only. This integration requires a network connection to the machine, so this model is unsupported. [De'Longhi manual, section 6.13](https://www.delonghi.com/en/s/ECAM370.95.S) · [Compatibility report #80](https://github.com/sk7n4k3d/delonghi-ha/issues/80)

Rivelia (EXAM440.xx) and Perfetto (ECAM550.xx) are **not in the known-model table** and remain untested — they may work if they speak the same Ayla/ECAM protocol, but no report confirms it yet.

The live **Brewing** state shown in Home Assistant for the Eletta Explore is inferred from cloud
monitor actions, and that inference is scoped to the `DL-striker-cb` OEM model — the one frames
were captured on. `DL-striker-best` is the same marketed machine under a second OEM id, but no
capture exists for it, so it keeps the plain cloud state and may show `Ready` while a shot is
running. Brewing itself is unaffected on either id. Widening the scope is a matter of capturing
frames on a `DL-striker-best`, not of changing the action set by analogy.

## Comparison with Other Integrations

| | **delonghi-ha** (this) | **[cremalink-ha](https://github.com/miditkl/cremalink-ha)** |
|---|---|---|
| **Connection** | WiFi / Ayla Cloud API + local LAN mode | WiFi / Local LAN |
| **Protocol** | Cloud (Gigya + Ayla REST) + LAN socket (state + brew since 1.9.0) | LAN (AES-256-CBC direct) |
| **Latency** | ~2-5s (cloud round-trip) | ~instant (local network) |
| **Rate limiting** | Possible (Ayla per-IP limits) | None (local) |
| **WiFi models** | Coffee Link models using the Ayla cloud | PrimaDonna Soul confirmed |
| **Sensors** | 30+ counters, 19 alarms, maintenance | Status, basic counters |
| **Brew commands** | 50+ beverages, recipe conversion | Yes | Limited |
| **Multi-region** | EU, US, CN | EU | N/A |

## Installation

### HACS (Recommended)

1. Open HACS in Home Assistant
2. Click the three dots menu -> **Custom repositories**
3. Add `https://github.com/sk7n4k3d/delonghi-ha` as an **Integration**
4. Search for "De'Longhi Coffee" and install
5. Restart Home Assistant

### Manual

1. Copy `custom_components/delonghi_coffee/` to your Home Assistant `config/custom_components/` directory
2. Restart Home Assistant

## Setup

1. Go to **Settings** -> **Devices & Services** -> **Add Integration**
2. Search for **De'Longhi Coffee**
3. Enter your **De'Longhi Coffee Link** account credentials (same as the mobile app)
4. The integration will discover your machine(s) automatically

## Entities

### Sensors

| Entity | Description |
|--------|-------------|
| `sensor.coffee_machine_status` | Machine state (Off, Idle, Ready, Brewing...) |
| `sensor.coffee_total_beverages` | Total beverages brewed |
| `sensor.coffee_espressos` | Espresso counter |
| `sensor.coffee_grounds_container` | Grounds container fill percentage |
| ... | Per-drink counters, total water, descale count |

#### How old is that number? `snapshot_at` / `snapshot_age_min`

Every counter sensor carries two attributes describing the age of **its own**
cloud value:

| Attribute | Meaning |
|-----------|---------|
| `snapshot_at` | UTC timestamp Ayla stamped on the property that fed this counter (`data_updated_at`) |
| `snapshot_age_min` | Whole minutes between that stamp and now |

The machine decides when it publishes counters — Home Assistant only reads
whatever the cloud is holding. The cadence is model-specific, and on the two
models measured so far it is nowhere near real time:

| Model | Counter publish cadence | Evidence |
|-------|------------------------|----------|
| PrimaDonna Soul (DL-millcore) | one batch push per week, at a near-fixed time — and a **partial** one: only a subset of the properties is stamped each week | [#112](https://github.com/sk7n4k3d/delonghi-ha/issues/112): datapoints 7 days apart to within seconds, jumps of +48 and +57 drinks in between; the 13 Dec push stamped the per-drink counters and left `d700`–`d703` at 6 Dec |
| Eletta Explore (DL-striker-cb) | irregular, hours to days | [#112](https://github.com/sk7n4k3d/delonghi-ha/issues/112): jumps of +31 and +3, then frozen while the app showed 11 more drinks |
| Other models | not measured | treat a large age as expected, not as a fault |

So a PrimaDonna Soul counter that has not moved for a week is healthy, not
stuck. `snapshot_age_min` is what tells that apart from a dead pipeline without
log-diving.

On DL-millcore the per-drink property names also lie, proven with controlled
drinks across five weekly pushes ([#112](https://github.com/sk7n4k3d/delonghi-ha/issues/112)):
Cappuccino Mix increments `d718_id16_hotwater`, hot water increments
`d719_id22_tea`, `d717_id15_caprev` never moves, and `d703_tot_bev_w` is the
white (milk-only) total, not water. The integration remaps those on the
PrimaDonna split-totals layout only; whether an actual tea also lands in
`d719` is untested, so the Teas sensor is unavailable on that layout instead
of counting hot waters. `d551_cnt_coffee_fondi` is likewise the raw fill
level behind the grounds-container percentage — it drops when you empty the
container, so it is a measurement, not a lifetime count.

Two deliberate details:

- **The age is per counter, not per machine.** A total built by summing several
  properties reports the age of its **stalest** input — a sum is only as current
  as its oldest addend. This is not hypothetical: on the 13 Dec DL-millcore push
  the per-drink counters came back 22 h old while `d700`–`d703` stayed at 6 Dec,
  so the totals were nearly 8 days old. A machine-wide "newest timestamp" would
  have printed 22 h across the board and hidden exactly the case it is meant to
  catch.
- **No age for a value that has none.** The attributes describe the *cloud*
  datapoint, so they are omitted when the property carries no `data_updated_at`,
  and dropped while a `set_baseline_from_screen` override is what the sensor
  actually displays — a fresh age beside a hand-entered count would claim that
  screen reading was just measured. They come back on their own when the cloud
  catches up or the baseline is removed.

To gate an automation on the value actually being recent:

```yaml
condition:
  - condition: numeric_state
    entity_id: sensor.coffee_total_beverages
    attribute: snapshot_age_min
    below: 1440
```

### Binary Sensors (Alarms)

| Entity | Description |
|--------|-------------|
| `binary_sensor.coffee_water_tank_empty` | Water tank needs refilling |
| `binary_sensor.coffee_grounds_container_full` | Grounds container needs emptying |
| `binary_sensor.coffee_descale_needed` | Descaling required |
| `binary_sensor.coffee_coffee_beans_empty` | Bean hopper is empty |
| ... | 19 alarm types total |

### Switch

| Entity | Description |
|--------|-------------|
| `switch.power` | Power on/off toggle (wake from standby or put to sleep) |

### Buttons

| Entity | Description |
|--------|-------------|
| `button.brew_espresso` | Brew an espresso |
| `button.brew_cappuccino` | Brew a cappuccino |
| `button.brew_latte_macchiato` | Brew a latte macchiato |
| `button.brew_americano` | Brew an americano |
| `button.brew_flat_white` | Brew a flat white |
| `button.brew_brew_over_ice` | Brew over ice |
| ... | 50+ buttons, one per available beverage (auto-discovered from your machine) |

### Select

| Entity | Description |
|--------|-------------|
| `select.profile` | Active user profile, listed by the names configured on the machine. Brews and `sync_recipes` use the selected profile |

### Accessory Detection

Milk-based beverages (cappuccino, latte macchiato, caffe latte, flat white, espresso macchiato, hot milk, etc.) require the **Latte Crema** milk module to be physically attached to the machine. Before sending any brew command, the integration reads the current accessory state from the monitor data and will refuse to brew with a clear error message if the milk module is not detected. This prevents the machine from entering an error state.

## Services

| Service | Description |
|---------|-------------|
| `delonghi_coffee.brew_custom` | Brew a beverage with explicit parameters (quantities, strength, froth level, temperature, profile) |
| `delonghi_coffee.cancel_brew` | Cancel the brew currently in progress |
| `delonghi_coffee.sync_recipes` | Force the machine to push its recipes to the cloud (optional `profile` argument) |
| `delonghi_coffee.select_bean_profile` | Request a Bean Adapt profile selection (ECAM `0xB9`); cloud acceptance does not confirm the machine changed profiles |
| `delonghi_coffee.write_bean_profile` | Create or overwrite a Bean Adapt profile — name plus raw temperature/intensity/grinder bytes (ECAM `0xBB`) |
| `delonghi_coffee.set_baseline_from_screen` | Override counter sensors with values read off the machine's touchscreen — works around the Eletta Explore firmware bug where d5XX/d7XX stats are only pushed to the cloud on rare boot events. Sensors expose `max(cloud, baseline)` |
| `delonghi_coffee.reset_local_baseline` | Drop every local baseline override and revert sensors to cloud values |

The bean select service accepts slots 1–7, while the bean sensor identifies properties as 0–6. Their mapping has not been confirmed on every model; see [issue #109](https://github.com/sk7n4k3d/delonghi-ha/issues/109).

## LAN Mode

When the machine advertises LAN support (`lan_enabled` on the cloud), the integration sets up a direct local connection automatically — no configuration required:

1. The integration reads `lan_ip` + `lan_key` from the Ayla cloud (one-time).
2. It starts an embedded HTTP server (default port `10280`) and announces itself to the machine via `PUT /local_reg.json`.
3. The machine performs an AES-256-CBC key exchange (`/local_lan/key_exchange.json`), then polls the integration for commands and pushes datapoints to it.

While the LAN session is alive:

- **Machine state, alarms and active profile** come from the machine's own live monitor pushes (`monitor_source: "lan"` in the coordinator data) instead of the cloud monitor, which stays frozen on some firmwares while the Coffee Link app is closed.
- **Brew and power commands** are served on the LAN poll instead of the cloud `data_request`.

Everything else (counters, recipes, profiles) still comes from the cloud, and every LAN path falls back to the cloud automatically when the session is stale or the machine is unreachable.

## Screenshots

*Coming soon*

## Protocol Documentation

### Architecture

```
┌──────────┐     ┌──────────────┐     ┌──────────────┐     ┌─────────────┐
│  Home    │────▶│   Gigya SSO  │────▶│ Ayla Networks│────▶│  Coffee     │
│Assistant │     │ (De'Longhi)  │     │  IoT Cloud   │     │  Machine    │
└──────────┘     └──────────────┘     └──────────────┘     └─────────────┘
     │            accounts.eu1.        ads-eu.ayla           WiFi (Ayla
     │            gigya.com            networks.com          agent ESP32)
     │                                      │
     │  1. Login (email/password)           │
     │  2. Get JWT token                    │
     │  3. Ayla token_sign_in               │
     │  4. Read/Write device properties     │
     └─────────────────────────────────────┘
```

### Authentication Flow

1. **Gigya Login** — `POST accounts.eu1.gigya.com/accounts.login` with email, password, API key
2. **Get JWT** — `POST accounts.eu1.gigya.com/accounts.getJWT` with session token
3. **Ayla Token** — `POST user-field-eu.aylanetworks.com/api/v1/token_sign_in` with app_id, app_secret, JWT
4. Returns `access_token` (valid 24h) + `refresh_token`

### API Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/apiv1/devices.json` | List all devices (DSN, model, IP, status) |
| `GET` | `/apiv1/dsns/{DSN}/properties.json` | Get all device properties |
| `GET` | `/apiv1/dsns/{DSN}/properties/{name}.json` | Get single property |
| `POST` | `/apiv1/dsns/{DSN}/properties/{name}/datapoints.json` | Write a property value |

Base URL: `https://ads-eu.aylanetworks.com`
Auth header: `Authorization: auth_token {token}`

### Key Properties

| Property | Direction | Description |
|----------|-----------|-------------|
| `app_data_request` | input | Send ECAM commands (Base64 encoded) |
| `app_data_response` | output | Machine response to commands |
| `app_device_connected` | input | Ping to force data refresh |
| `app_device_status` | output | Cloud status (RUN, etc.) |
| `d302_monitor_machine` | output | Real-time monitor (binary, MonitorDataV2) |
| `d510_ground_cnt_percentage` | output | Grounds container fill % |
| `d5xx_*` | output | Machine settings and maintenance |
| `d7xx_*` | output | Beverage counters |
| `d1xx_rec_*` | output | Recipe data (Base64 ECAM) |

### ECAM Packet Format

```
┌─────────┬────────┬─────────────┬───────────┬────────────┬───────────┐
│Direction│ Length │ Packet Data │ Checksum  │ Timestamp  │  App ID   │
│  1 byte │ 1 byte│  N bytes    │  2 bytes  │  4 bytes   │  4 bytes  │
└─────────┴────────┴─────────────┴───────────┴────────────┴───────────┘
│◄──────── Base64 encoded ──────────────────────────────────────────►│
```

- **Direction**: `0x0D` (13) for queries, `0xD0` (208) for answers
- **Length**: N + 3 (packet data + length + checksum bytes)
- **Checksum**: CRC-16/SPI-FUJITSU over Direction + Length + Packet Data
- **Timestamp**: Unix time in seconds (4 bytes big-endian)
- **App ID**: `0x204035EF` (constant app signature)

### CRC-16 Algorithm

```python
def crc16(data: bytes) -> bytes:
    crc = 0x1D0F
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = (crc << 1) ^ 0x1021
            else:
                crc = crc << 1
    crc &= 0xFFFF
    return crc.to_bytes(2, byteorder="big")
```

### ECAM Commands

| Request ID | Hex | Name | Contents | Description |
|------------|-----|------|----------|-------------|
| 132 | 0x84 | Application Control | `0x02, 0x01` | **Power On** (wake from standby) |
| 132 | 0x84 | Application Control | `0x01, 0x01` | **Power Off** (enter standby) |
| 132 | 0x84 | Application Control | `0x03, 0x02` | Connection refresh |
| 131 | 0x83 | Brew Beverage | *recipe data* | Prepare a beverage |
| 117 | 0x75 | MonitorV2 | *(none)* | Request machine status |

### Monitor Data (MonitorDataV2)

The `d302_monitor_machine` property contains a Base64-encoded binary with this layout:

| Offset | Size | Field | Description |
|--------|------|-------|-------------|
| 0 | 1 | Accessory | Connected accessory (0=none, 1=hot water, 2=latte crema hot...) |
| 1-2 | 2 | Switches | Bit field — water tank, motor, spout, door, etc. |
| 3-4 | 2 | Alarms[0-1] | Bit field — water empty, grounds full, descale, beans... |
| 5 | 1 | Status | Machine state (0=Off, 2=Idle, 3=Brewing, 7=Ready… see Machine States below) |
| 6 | 1 | Step | Current action step |
| 7 | 1 | Progress | Brew progress 0-100% |
| 8-9 | 2 | Alarms[2-3] | More alarm bits (cleaning needed, hopper absent...) |
| 10-11 | 2 | Reserved | Always 0x00 |
| 12 | 1 | Reserved | Always 0x00 |

### Machine States

| Value | State |
|-------|-------|
| 0 | Off |
| 1 | Turning On |
| 2 | Idle |
| 3 | Brewing |
| 4 | Error |
| 5 | Descaling |
| 6 | Heating |
| 7 | Ready |
| 8 | Rinsing |
| 9 | Going to sleep |
| 10 | Preparing Milk |
| 11 | Dispensing Hot Water |
| 12 | Cleaning Milk System |
| 14 | Rinsing Water Filter |
| 16 | Preparing Chocolate |
| 17 | Preparing Milk Alt |

### Alarm Bits (32-bit word)

| Bit | Alarm |
|-----|-------|
| 0 | Water tank empty |
| 1 | Grounds container full |
| 2 | Descale needed |
| 3 | Replace water filter |
| 4 | Coffee ground too fine |
| 5 | Coffee beans empty |
| 6 | Machine service required |
| 7 | Heater probe failure |
| 13 | Water tank not in position |
| 16 | Cleaning needed |

### Recipe to Brew Conversion (0xA6 -> 0x83)

The machine stores personalized recipes as `0xA6` response packets in `d1xx_rec_*` properties. These must be converted to `0x83` brew commands before sending. The conversion algorithm was verified against 9 MITM captures (espresso, hot water, tea, iced americano, iced cappuccino, cold brew original, cold brew intense, cold brew to mix, americano froid).

**Recipe packet layout:**
```
[0]    Direction (0xD0)
[1]    Length
[2]    Command (0xA6)
[3-4]  Flags
[5]    Beverage ID
[6..-3] Parameter pairs
[-2,-1] CRC-16
```

**Parameter pair format:**
- Standard params: `[param_id][value]` (2 bytes)
- 16-bit params: `[param_id][hi_byte][lo_byte]` (3 bytes) — used for quantities:
  - `COFFEE (1)` — coffee quantity in mL
  - `MILK (9)` — milk quantity in mL
  - `HOT_WATER (15)` — hot water quantity in mL

**Conversion rules:**

1. **Normal drinks** (espresso, cappuccino, etc.): copy all param pairs except `VISIBLE(25)` (recipe-only metadata)
2. **Iced drinks** (`i_*`, `mi_*`, `over_ice*`): exclude `VISIBLE(25)` + all 16-bit quantity params (`COFFEE`, `MILK`, `HOT_WATER`), then append `ICED(31)=0`
3. **Cold brew** (`*_cb_*`): same exclusions as iced, then append `ICED(31)=3` + `INTENSITY(38)=value`
4. **All drinks**: append `RINSE(39)=1`, then `profile_save = 0x06` ((1<<2)|2)

**Brew packet layout:**
```
[0]    Direction: 0x0D
[1]    Length: total - 1
[2]    Command: 0x83
[3]    Flags: 0xF0
[4]    Beverage ID (from recipe byte 5)
[5]    0x03 (constant)
[6..N] Converted parameter pairs
[N+1]  Profile save byte: 0x06
[-2,-1] CRC-16 checksum
```

### Pre-Brew Safety Checks

Before sending any brew command, the integration performs these checks:

1. **Machine state** — must be `Ready`. Rejects if Off (suggest power on), Brewing (already busy), Descaling, Rinsing, Heating, or Turning On
2. **Blocking alarms** — checks for Water Tank Empty, Grounds Container Full, Coffee Beans Empty, Drip Tray Missing, Tank Not In Position, Hydraulic Problem, Heater/Steamer/Infuser failures, Bean Hopper Absent
3. **Accessory check** — if the recipe requires an accessory (param `ACCESSORIO(28)` > 1), verifies the Latte Crema module is detected in the monitor data

All checks raise clear error messages in Home Assistant explaining what needs to be fixed before brewing.

### Forcing Data Refresh

The machine only pushes counter/stat updates when pinged:

```
POST /apiv1/dsns/{DSN}/properties/app_device_connected/datapoints.json
Body: {"datapoint": {"value": "<base64 of timestamp + app_id>"}}
```

Wait 5-10 seconds, then read properties — the monitor/status path will be fresh.

**This does not refresh the counters on every model.** On DL-millcore a full
`get_properties` taken right after brewing returned the same counter values,
because the machine had not published a new batch yet — the weekly push is not
triggered by a ping, a drink, a power cycle or the Coffee Link app
([#112](https://github.com/sk7n4k3d/delonghi-ha/issues/112)). Check
`snapshot_age_min` on the counter sensor to see whether a value is genuinely
current rather than assuming the ping did its job.

### API Credentials

The API credentials in the code are **public app-level keys** — they are the same keys embedded in the official De'Longhi Coffee Link Android app and are shared by all users. They are not user secrets.

- **Gigya API Key**: identifies the De'Longhi app to the Gigya identity platform
- **Ayla app_id / app_secret**: identifies the Coffee Link app to the Ayla IoT cloud

## Automations Examples

```yaml
# Notify when grounds container is full
automation:
  - alias: "Coffee grounds full notification"
    trigger:
      - platform: state
        entity_id: binary_sensor.coffee_grounds_container_full
        to: "on"
    action:
      - service: notify.mobile_app
        data:
          title: "Coffee Machine"
          message: "Grounds container is full, please empty it!"

# Morning coffee — powers on the machine if needed, waits for ready, then brews
automation:
  - alias: "Morning coffee"
    trigger:
      - platform: time
        at: "07:00:00"
    action:
      - if:
          - condition: state
            entity_id: switch.power
            state: "off"
        then:
          - service: switch.turn_on
            target:
              entity_id: switch.power
          - wait_for_trigger:
              - platform: state
                entity_id: sensor.coffee_machine_status
                to: "Ready"
            timeout: "00:03:00"
            continue_on_timeout: false
      - condition: state
        entity_id: sensor.coffee_machine_status
        state: "Ready"
      - service: button.press
        target:
          entity_id: button.brew_espresso

# Simple brew when machine is already ready
automation:
  - alias: "Quick espresso"
    trigger:
      - platform: time
        at: "14:00:00"
    condition:
      - condition: state
        entity_id: sensor.coffee_machine_status
        state: "Ready"
    action:
      - service: button.press
        target:
          entity_id: button.brew_espresso
```

## Credits

- Reverse-engineered from the De'Longhi Coffee Link Android app via MITM + jadx decompilation
- Universal recipe-to-brew conversion algorithm verified against 9 MITM captures covering normal, iced, and cold brew beverages
- Protocol documentation by [MattG-K](https://framagit.org/mattgk/dlghiot) (CRC-16 algorithm, standby command, monitor data format)
- Built on the [Ayla Networks](https://www.aylanetworks.com/) IoT platform API
- [ayla-iot-unofficial](https://github.com/rewardone/ayla-iot-unofficial) Python library for reference
- [AylaLocalAPI](https://github.com/jakecrowley/AylaLocalAPI) for LAN protocol reference
- [PyDeLonghiAPI](https://github.com/FrozenGalaxy/PyDeLonghiAPI) by FrozenGalaxy — ECAM model matching table reference

## License

MIT

[daedalus-marketplace-badge]: https://my.home-assistant.io/badges/marketplace_repository.svg
[daedalus-marketplace]: https://my.home-assistant.io/redirect/marketplace_repository/?owner=sk7n4k3d&repository=delonghi-daedalus-ha&category=integration
