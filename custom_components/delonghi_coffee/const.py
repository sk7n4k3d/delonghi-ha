"""Constants for De'Longhi Coffee integration."""

from typing import Any, Final

DOMAIN: Final = "delonghi_coffee"

# ──────────────────────────────────────────────────────────────────────
# API credentials — These are PUBLIC app-level keys extracted from the
# official De'Longhi Coffee Link Android app. They are NOT user secrets.
# Every user of the official app shares the same keys. They identify the
# application to Gigya (identity provider) and Ayla Networks (IoT cloud),
# similar to how a Google Maps API key is embedded in every app using it.
# ──────────────────────────────────────────────────────────────────────

# Gigya (De'Longhi identity provider)
GIGYA_API_KEY: Final = "4_DRIMLu7jk9bkKwpRRoQOuw"

# Region configurations
CONF_REGION: Final = "region"

# Persisted explicit HA profile choice (issue #78): survives restart without
# re-sending a selection command. None/absent = no explicit choice yet.
CONF_SELECTED_PROFILE: Final = "selected_profile"

# Gigya always uses EU1 datacenter — confirmed from AndroidManifest.xml
# Only Ayla endpoints change per region
GIGYA_URL: Final = "https://accounts.eu1.gigya.com"

# Each region has different Ayla credentials AND endpoints
REGIONS: Final[dict[str, dict[str, str]]] = {
    "EU": {
        "name": "Europe",
        "ayla_app_id": "DLonghiCoffeeIdKit-sQ-id",
        "ayla_app_secret": "DLonghiCoffeeIdKit-HT6b0VNd4y6CSha9ivM5k8navLw",
        "ayla_user": "https://user-field-eu.aylanetworks.com",
        "ayla_ads": "https://ads-eu.aylanetworks.com",
    },
    "US": {
        "name": "United States",
        "ayla_app_id": "DeLonghiCoffeeIdKit-yA-id",
        "ayla_app_secret": "DeLonghiCoffeeIdKit-2oUcfCkA0pUIACH8jSCwWsf1RcU",
        "ayla_user": "https://user-field.aylanetworks.com",
        "ayla_ads": "https://ads-field.aylanetworks.com",
    },
    "CN": {
        "name": "China",
        "ayla_app_id": "DeLonghiCoffeeIdKit-yA-id",
        "ayla_app_secret": "DeLonghiCoffeeIdKit-2oUcfCkA0pUIACH8jSCwWsf1RcU",
        "ayla_user": "https://user-field.ayla.com.cn",
        "ayla_ads": "https://ads-field.ayla.com.cn",
    },
}

# App signature appended to every command
APP_SIGNATURE: Final = bytes([0x20, 0x40, 0x35, 0xEF])

# Scan interval — status polling (monitor only, lightweight)
SCAN_INTERVAL_SECONDS: Final = 60

# Active-state polling — when the machine is in a transient state (Turning On,
# Brewing, Rinsing, Descaling, Heating…), the monitor byte changes every few
# seconds. Polling at 60s misses the whole transition. The coordinator
# switches to this interval automatically while the state is transient
# (ACTIVE_MACHINE_STATES), and reverts to SCAN_INTERVAL_SECONDS once the
# machine settles (Ready/Off). Bounded per-cycle so the Ayla rate budget
# stays well under the 200/hour warning threshold: even 100% transient
# duty would stay ~90 calls/hour (active poll + keepalive amortized).
ACTIVE_SCAN_INTERVAL_SECONDS: Final = 10

# Full refresh interval — counters, profiles, beans (heavy, includes ping)
FULL_REFRESH_INTERVAL: Final = 600  # 10 minutes

# How many consecutive full refreshes the cloud may stay under a local
# baseline before the sensor says so out loud (issue #90). Three is ~30 min:
# one or two refreshes under a baseline is normal (the baseline is a manual
# entry, so it starts ahead of the cloud by design), while the firmware freeze
# this masks is permanent — so a slow-to-clear transient is worth filtering
# and 30 min of detection latency costs nothing. Same "3 in a row" threshold
# the MQTT keepalive ramp already uses in coordinator._async_update_data.
BASELINE_MASK_ALERT_REFRESHES: Final = 3

# ContentStack retry ceiling — when the CMS is unreachable (DNS filter,
# offline), the coordinator backs off exponentially from
# FULL_REFRESH_INTERVAL up to this ceiling before re-attempting the
# one-shot catalog load, instead of retrying every full refresh forever.
CONTENTSTACK_RETRY_MAX: Final = 21600  # 6 hours

# MQTT keepalive interval — ping to prevent session expiry (cloud timeout ~300s)
MQTT_KEEPALIVE_INTERVAL: Final = 240  # 4 minutes

# HTTP timeouts (connect, read) in seconds. Cloud endpoints answer in
# 300-800ms normally; 8s read covers slow full-refresh property fetches
# (~1.3s observed) with margin. The old 15s read timeout made a lagging
# cloud stall the whole refresh chain (and the fast-poll window) for
# nothing — failing fast lets the retry/backoff logic kick in sooner.
REQUEST_TIMEOUT: Final = (5, 8)

# Retry configuration
RETRY_COUNT: Final = 3
RETRY_DELAY: Final = 2  # seconds

# Monitor freshness — raw payload unchanged for this many seconds => machine
# has likely auto-slept or disconnected. Machine auto-sleep is 30 min, so we
# pick 45 min to absorb one missed poll cycle safely.
MONITOR_STALE_TIMEOUT: Final = 2700  # 45 minutes

# Power switch timings (derived from MITM capture of the official Coffee Link app)
POWER_WAKE_DELAY: Final = 15.0  # Seconds between keepalive ping and power-on command
POWER_RETRY_DELAY: Final = 180.0  # Seconds before re-sending power-on if machine didn't wake
POWER_STALE_THRESHOLD: Final = 3  # Consecutive polls before trusting assumed state over monitor

# Issue #47 — fast power-on confirmation ("did the machine actually hear us?").
#
# The old flow lied: turn_on set the switch ON immediately and only re-sent
# POWER_ON after 180 s, so an ignored command left HA claiming "on" for three
# minutes (reporter: switch flipped on at 13:20:34, machine stone cold).
# The confirmation ladder replaces that blind wait: after each POWER_ON we
# watch ``coordinator.data`` for evidence the machine answered — a monitor
# frame carrying an embedded timestamp at/after the wake ping (see
# ``DeLonghiApi.monitor_timestamp``) while the state is not off-ish.
#
# One watch window per send, in seconds — so POWER_ON leaves at t=0/20/45/75
# and the ladder ends at t=105 s. The budget is sized on the reporter's own
# *successful* latency (13:20:34 → 13:21:44 = 70 s): the previous 3-sends-in-
# 60-s ladder expired before the machine's real answer time and raised a false
# alarm on a machine that was coming up. The last send must stay at ≥70 s, and
# the failure notification is raised only after the last window burns out.
POWER_CONFIRM_WINDOWS: Final[tuple[float, ...]] = (20.0, 25.0, 30.0, 30.0)
POWER_CONFIRM_POLL: Final = 1.0  # Seconds between two reads of coordinator.data
POWER_ON_RETRIES: Final = len(POWER_CONFIRM_WINDOWS) - 1  # Re-sends after the first one
# Tolerance for the machine clock vs the HA clock: the embedded timestamp is
# produced by the coffee machine, not by Ayla, and we assume it is UTC. The
# trailer is real (CRC-verified on both real captures) but UTC vs local time
# is not settled: if a firmware stamps local time (EU offsets are ahead of
# UTC) the timestamp gate passes trivially and the state gate carries the
# discrimination alone. 120 s absorbs the guess until the debug logs attached
# to #47 settle it (compare embedded ts vs Ayla created_at).
POWER_CONFIRM_CLOCK_SKEW: Final = 120  # Seconds of tolerated clock skew
# Fast polling while the ladder runs: the whole ladder (sum of the windows,
# 105 s) plus margin, at a granularity fine enough that a cloud push is seen
# at once.
POWER_CONFIRM_FAST_POLL_DURATION: Final = 150.0  # Seconds of fast polling during the ladder
POWER_CONFIRM_FAST_POLL_INTERVAL: Final = 5.0  # Poll interval during the ladder

# Issue #84 — brew verify-and-retry. Ayla 201 only proves the cloud accepted
# the frame; after idle the machine sometimes swallows the first brew exactly
# like the #47 power case. Watch the raw monitor for this long after a send;
# if not one byte moved, the command never landed — resend it once.
BREW_ACK_TIMEOUT: Final = 15.0  # Seconds to wait for any monitor movement
BREW_ACK_POLL: Final = 3.0  # Seconds between monitor comparisons

# Grace window after an HA-side profile selection during which the cloud
# active_profile echo is ignored (the machine's own property update lags
# the command). Outside it, a differing cloud value is a touchscreen
# change and the select follows (F-COORD-01 follow-up).
PROFILE_TRACK_GRACE_SECONDS: Final = 90.0

# LAN session freshness — a handshake is only trustworthy while the device
# keeps polling /local_lan/commands.json and pushing datapoints. The
# observed push cadence on ECAM610.75 is "every 12s-minutes" (lan.py
# datapoint handler, audit 2026-10-03): the old 30s window was shorter than
# the natural gap between pushes, so the monitor overlay flickered on/off
# between polls and machine_state flip-flopped Ready↔Off every cycle
# (issue #50). 120s still proved shorter than the machine's own command
# poll cadence: on the reporter's ECAM610.75, 97.5% of poll intervals were
# 198-222s (issue #148), so every cycle crossed the stale threshold, the
# session was torn down and re-registered every ~140s (120s + one 20s
# tick), and eventually the module kept handshaking without ever polling
# or pushing again — 546 handshakes over ~35h. 300s sits above the
# observed poll cadence with margin while still bounding how long a
# silently-dropped device (WiFi reassociation, reboot, firmware falling
# back to cloud-only) can hold a trusted session (issue #23).
LAN_SESSION_STALE_SECONDS: Final = 300.0

# How long a LAN-pushed monitor frame may be served as current state
# (issue #148). The sticky overlay bridges push gaps so machine_state
# does not flicker (issue #50), but it must expire: a handshake alone
# proves the module is reachable, not that the cached frame is fresh.
# Aligned with MONITOR_STALE_TIMEOUT, after which the cloud path already
# treats an unchanged monitor as unreliable and suppresses its alarms.
LAN_MONITOR_MAX_AGE_SECONDS: Final = 2700.0

# Maximum time a queued LAN brew command may wait for the machine to
# fetch it before it must be dropped instead of delivered (issue #148).
# A brew is non-idempotent and safety-relevant: while the module stalls
# (handshakes continue, command polls stop) the queue is never drained,
# and without an age bound a beverage requested hours earlier starts the
# moment polling resumes — the reporter's regression test on v1.9.21
# shows a brew queued at the start of a stall delivered 6 h 13 later.
# Healthy pickup is fast: queueing raises the local_reg notify flag and
# the module fetches within seconds (~20 s worst case observed in the
# field), so 120 s leaves a wide margin over the normal path while
# bounding the late-delivery hazard to two minutes. The reporter
# proposed 60 s experimentally; 120 s is the conservative end of that
# range for a first bound.
LAN_BREW_QUEUE_TTL_SECONDS: Final = 120.0

# How long a queued command may keep vetoing the monitor recovery
# (issue #148). The recovery path refuses to churn the registration
# while a command waits for pickup, so a healthy fetch is never
# delayed — but a frame queued behind a module that stopped polling
# is never collected at all: on 2026-12-30 the 0x75 queued at 16:11
# sat in the queue and vetoed every recovery retry for 5 h 52. Past
# this bound the frame can no longer serve its purpose anyway — a
# brew is dropped at delivery by LAN_BREW_QUEUE_TTL_SECONDS (same
# bound) and a monitor request is superseded by the fresh one the
# recovery itself queues — so it stops vetoing and recovery proceeds.
# Healthy pickup is ~20 s worst case (see the queue TTL above), so
# 120 s never unblocks a command the module was about to fetch.
LAN_PENDING_RECOVERY_BLOCK_SECONDS: Final = 120.0

# Issue #148 follow-up: command polling can stay healthy while monitor
# pushes stop entirely (machine switched on at the panel, HA frozen on
# "Off" for hours; reloading the integration — i.e. a fresh registration —
# brought a monitor frame 743 ms after the handshake). When the LAN session
# is alive but no monitor frame has arrived past LAN_MONITOR_MAX_AGE_SECONDS
# and the cloud monitor is stale too, force one controlled re-registration
# instead of waiting for a manual reload. Backoff between attempts (15 min,
# doubling, capped at 1 h) keeps this far from the ~140 s re-registration
# churn that wedged the module in the original #148 incident, and covers
# normal standby, where no monitor push is expected until the machine wakes.
LAN_MONITOR_REREGISTER_BACKOFF_INITIAL_SECONDS: Final = 900.0
LAN_MONITOR_REREGISTER_BACKOFF_MAX_SECONDS: Final = 3600.0

# One-time deferral of a due monitor recovery when the device used the
# data plane (command poll or datapoint push) within this window
# (issue #148). Across 85 recovery attempts with a command pickup
# (2026-12-28 → 2027-01-01), every miss had a data_request echo POST
# overlapping the recovery warning — gap under 15 s before the warning,
# first GET 18–25 ms after the handshake, app_id tail in the first
# matching 0x75 echo — while attempts with a gap of 15 s or more never
# missed (68 produced a frame within 5 s, 2 a later frame, 0 misses).
# The 15 s cutoff is the reporter's exploratory bound from that table.
# Deferring once per episode moves the re-registration to the next
# keep-alive tick (20 s) without suppressing recovery: if the activity
# was an echo in flight, the new handshake no longer races it.
LAN_MONITOR_RECOVERY_DEFER_SECONDS: Final = 15.0

# How often the LAN session job nudges the module: PUT keep-alive while a
# session is alive, POST re-open while it is not. The official Coffee Link
# app re-PUTs every ~10 s; 20-25 s held a live session 15 min in field
# tests (lodzen/cremalink#4). Issue #50.
LAN_KEEPALIVE_SECONDS: Final = 20

# 401-triggered re-authentication dedup window (F-API-04). Several threads
# can hit 401 on the same stale token at nearly the same time; without a
# lock + dedup window, each one would call authenticate() concurrently —
# racing on session state — and redundantly, wasting Ayla/Gigya quota that
# is already rate-limited (see issue #18 400093 fingerprinting). A thread
# that acquires the lock shortly after another just refreshed the token
# skips its own authenticate() and simply retries with the fresh token.
REAUTH_DEDUP_WINDOW: Final = 10.0  # seconds

# Beverage profiles — complete catalog from ContentStack + Ayla recipe keys
# Keys match Ayla recipe property names; drink_id is the ContentStack/ECAM numeric ID
BEVERAGES: Final[dict[str, dict[str, str]]] = {
    # ── Hot Coffee (1-25) ───────────────────────────────────────────────
    "espresso": {"name": "Espresso", "icon": "mdi:coffee", "drink_id": "1"},
    "regular": {"name": "Coffee", "icon": "mdi:coffee", "drink_id": "2"},
    "long_coffee": {"name": "Long Coffee", "icon": "mdi:coffee-outline", "drink_id": "3"},
    "2x_espresso": {"name": "Double Espresso", "icon": "mdi:coffee", "drink_id": "4"},
    "doppio_pl": {"name": "Doppio+", "icon": "mdi:coffee", "drink_id": "5"},
    "doppio": {"name": "Doppio+", "icon": "mdi:coffee", "drink_id": "5"},
    "americano": {"name": "Americano", "icon": "mdi:coffee-outline", "drink_id": "6"},
    "cappuccino": {"name": "Cappuccino", "icon": "mdi:coffee-maker-outline", "drink_id": "7"},
    "latte_macch": {"name": "Latte Macchiato", "icon": "mdi:glass-mug-variant", "drink_id": "8"},
    "latte_macchiato": {"name": "Latte Macchiato", "icon": "mdi:glass-mug-variant", "drink_id": "8"},
    "caffelatte": {"name": "Caffe Latte", "icon": "mdi:glass-mug-variant", "drink_id": "9"},
    "flat_white": {"name": "Flat White", "icon": "mdi:coffee", "drink_id": "10"},
    "espr_macch": {"name": "Espresso Macchiato", "icon": "mdi:coffee", "drink_id": "11"},
    "espr_macchiato": {"name": "Espresso Macchiato", "icon": "mdi:coffee", "drink_id": "11"},
    "hot_milk": {"name": "Hot Milk", "icon": "mdi:cup", "drink_id": "12"},
    "capp_doppio_pl": {"name": "Cappuccino Doppio+", "icon": "mdi:coffee-maker-outline", "drink_id": "13"},
    "capp_doppio": {"name": "Cappuccino Doppio+", "icon": "mdi:coffee-maker-outline", "drink_id": "13"},
    "capp_reverse": {"name": "Cappuccino Mix", "icon": "mdi:coffee-maker-outline", "drink_id": "15"},
    "hot_water": {"name": "Hot Water", "icon": "mdi:water-boiler", "drink_id": "16"},
    "espresso_lungo": {"name": "Espresso Lungo", "icon": "mdi:coffee-outline", "drink_id": "20"},
    "tea": {"name": "Tea", "icon": "mdi:tea", "drink_id": "22"},
    "coffee_pot": {"name": "Coffee Pot", "icon": "mdi:coffee-maker", "drink_id": "23"},
    "cortado": {"name": "Cortado", "icon": "mdi:coffee", "drink_id": "24"},
    "long_black": {"name": "Long Black", "icon": "mdi:coffee-outline", "drink_id": "25"},
    # ── New Hot (ContentStack) ──────────────────────────────────────────
    "brew_over_ice": {"name": "Brew Over Ice", "icon": "mdi:snowflake", "drink_id": "27"},
    "verlangerter": {"name": "Verlängerter", "icon": "mdi:coffee-outline", "drink_id": "28"},
    "cafe_con_leche": {"name": "Café Con Leche", "icon": "mdi:glass-mug-variant", "drink_id": "29"},
    "cafe_au_lait": {"name": "Café Au Lait", "icon": "mdi:glass-mug-variant", "drink_id": "30"},
    "galao": {"name": "Galão", "icon": "mdi:glass-mug-variant", "drink_id": "31"},
    "drip_style": {"name": "Drip Style", "icon": "mdi:coffee-outline", "drink_id": "32"},
    "caffe_crema": {"name": "Caffè Crema", "icon": "mdi:coffee", "drink_id": "33"},
    "red_eye": {"name": "Red Eye", "icon": "mdi:coffee", "drink_id": "34"},
    "black_eye": {"name": "Black Eye", "icon": "mdi:coffee", "drink_id": "35"},
    "espresso_intenso": {"name": "Espresso Intenso", "icon": "mdi:coffee", "drink_id": "36"},
    "ristretto_napoletano": {"name": "Ristretto Napoletano", "icon": "mdi:coffee", "drink_id": "37"},
    "babyccino": {"name": "Babyccino", "icon": "mdi:cup", "drink_id": "38"},
    "milchkaffee": {"name": "Milchkaffee", "icon": "mdi:glass-mug-variant", "drink_id": "39"},
    "koffie_verkeerd": {"name": "Koffie Verkeerd", "icon": "mdi:glass-mug-variant", "drink_id": "40"},
    # ── Iced (50-57) ────────────────────────────────────────────────────
    "i_americano": {"name": "Iced Americano", "icon": "mdi:snowflake", "drink_id": "50"},
    "i_cappuccino": {"name": "Iced Cappuccino", "icon": "mdi:snowflake", "drink_id": "51"},
    "i_latte_macch": {"name": "Iced Latte Macchiato", "icon": "mdi:snowflake", "drink_id": "52"},
    "i_capp_mix": {"name": "Iced Cappuccino Mix", "icon": "mdi:snowflake", "drink_id": "53"},
    "i_flatwhite": {"name": "Iced Flat White", "icon": "mdi:snowflake", "drink_id": "54"},
    "i_coldmilk": {"name": "Iced Cold Milk", "icon": "mdi:snowflake", "drink_id": "55"},
    "i_caffelatte": {"name": "Iced Caffe Latte", "icon": "mdi:snowflake", "drink_id": "56"},
    "over_ice_espr": {"name": "Iced Espresso", "icon": "mdi:snowflake", "drink_id": "57"},
    # ── Mug Hot (80-87) ─────────────────────────────────────────────────
    "mug_americano": {"name": "Mug Americano", "icon": "mdi:coffee-to-go", "drink_id": "80"},
    "mug_cappuccino": {"name": "Mug Cappuccino", "icon": "mdi:coffee-to-go", "drink_id": "81"},
    "mug_latte_macch": {"name": "Mug Latte Macchiato", "icon": "mdi:coffee-to-go", "drink_id": "82"},
    "mug_caffelatte": {"name": "Mug Caffe Latte", "icon": "mdi:coffee-to-go", "drink_id": "83"},
    "mug_capp_mix": {"name": "Mug Cappuccino Mix", "icon": "mdi:coffee-to-go", "drink_id": "84"},
    "mug_flat_white": {"name": "Mug Flat White", "icon": "mdi:coffee-to-go", "drink_id": "85"},
    "mug_hot_milk": {"name": "Mug Hot Milk", "icon": "mdi:coffee-to-go", "drink_id": "86"},
    "mug_coffee": {"name": "Mug Coffee", "icon": "mdi:coffee-to-go", "drink_id": "87"},
    # ── Mug Cold (100-107) ──────────────────────────────────────────────
    "mug_i_brew_over_ice": {"name": "Mug Iced Brew Over Ice", "icon": "mdi:snowflake", "drink_id": "100"},
    "mug_i_americano": {"name": "Mug Iced Americano", "icon": "mdi:snowflake", "drink_id": "101"},
    "mug_i_cappuccino": {"name": "Mug Iced Cappuccino", "icon": "mdi:snowflake", "drink_id": "102"},
    "mug_i_latte_macch": {"name": "Mug Iced Latte Macchiato", "icon": "mdi:snowflake", "drink_id": "103"},
    "mug_i_caffelatte": {"name": "Mug Iced Caffe Latte", "icon": "mdi:snowflake", "drink_id": "104"},
    "mug_i_capp_mix": {"name": "Mug Iced Cappuccino Mix", "icon": "mdi:snowflake", "drink_id": "105"},
    "mug_i_flat_white": {"name": "Mug Iced Flat White", "icon": "mdi:snowflake", "drink_id": "106"},
    "mug_i_cold_milk": {"name": "Mug Iced Cold Milk", "icon": "mdi:snowflake", "drink_id": "107"},
    # ── Cold Brew (120-124) ─────────────────────────────────────────────
    "a_cb_coffee": {"name": "Cold Brew Coffee", "icon": "mdi:snowflake", "drink_id": "120"},
    "b_cb_coffee_ess": {"name": "Cold Brew Essence", "icon": "mdi:snowflake", "drink_id": "121"},
    "c_cb_coffee_pot": {"name": "Cold Brew Pot", "icon": "mdi:snowflake", "drink_id": "122"},
    "d_cb_latte": {"name": "Cold Brew Latte", "icon": "mdi:snowflake", "drink_id": "123"},
    "e_cb_cappuccino": {"name": "Cold Brew Cappuccino", "icon": "mdi:snowflake", "drink_id": "124"},
    # ── Cold Brew Mug (140-142) ─────────────────────────────────────────
    "f_cb_mug": {"name": "Cold Brew Mug", "icon": "mdi:snowflake", "drink_id": "140"},
    "g_cb_latte_mug": {"name": "Cold Brew Latte Mug", "icon": "mdi:snowflake", "drink_id": "141"},
    "h_cb_capp_mug": {"name": "Cold Brew Cappuccino Mug", "icon": "mdi:snowflake", "drink_id": "142"},
    # ── My (personalized) ──────────────────────────────────────────────
    "m_americano": {"name": "My Americano", "icon": "mdi:coffee-outline"},
    "m_cappuccino": {"name": "My Cappuccino", "icon": "mdi:coffee-maker-outline"},
    "m_latte_macch": {"name": "My Latte Macchiato", "icon": "mdi:glass-mug-variant"},
    "m_caffelatte": {"name": "My Caffe Latte", "icon": "mdi:glass-mug-variant"},
    "m_capp_mix": {"name": "My Cappuccino Mix", "icon": "mdi:coffee-maker-outline"},
    "m_flat_white": {"name": "My Flat White", "icon": "mdi:coffee"},
    "m_hot_milk": {"name": "My Hot Milk", "icon": "mdi:cup"},
    "mug_to_go": {"name": "Mug To Go", "icon": "mdi:coffee-to-go"},
    # ── My Iced ─────────────────────────────────────────────────────────
    "mi_over_ice": {"name": "My Iced", "icon": "mdi:snowflake"},
    "mi_americano": {"name": "My Iced Americano", "icon": "mdi:snowflake"},
    "mi_capp": {"name": "My Iced Cappuccino", "icon": "mdi:snowflake"},
    "mi_latte_macch": {"name": "My Iced Latte Macchiato", "icon": "mdi:snowflake"},
    "mi_cafflatt": {"name": "My Iced Caffe Latte", "icon": "mdi:snowflake"},
    "mi_capp_mix": {"name": "My Iced Cappuccino Mix", "icon": "mdi:snowflake"},
    "mi_flat_white": {"name": "My Iced Flat White", "icon": "mdi:snowflake"},
    "mi_cold_milk": {"name": "My Iced Cold Milk", "icon": "mdi:snowflake"},
    # ── User Custom slots (230-235) ─────────────────────────────────────
    # 6 personalisable slots that users configure through the official
    # Coffee Link app. Names can be overridden at runtime via
    # coordinator.custom_recipe_names (fetched from Ayla).
    "custom_1": {"name": "Custom Drink 1", "icon": "mdi:star-outline", "drink_id": "230"},
    "custom_2": {"name": "Custom Drink 2", "icon": "mdi:star-outline", "drink_id": "231"},
    "custom_3": {"name": "Custom Drink 3", "icon": "mdi:star-outline", "drink_id": "232"},
    "custom_4": {"name": "Custom Drink 4", "icon": "mdi:star-outline", "drink_id": "233"},
    "custom_5": {"name": "Custom Drink 5", "icon": "mdi:star-outline", "drink_id": "234"},
    "custom_6": {"name": "Custom Drink 6", "icon": "mdi:star-outline", "drink_id": "235"},
}

# Firmware-side recipe template keys exposed under the same `dXXX_rec_<key>`
# naming as real drinks. They carry parameter ranges (default*) or the Bean
# System current-grain template (bs_recipe) — pressing a brew packet against
# them triggers undefined behaviour on the machine. Filtered out at discovery
# so they never reach the button platform.
TEMPLATE_BEVERAGE_KEYS: Final[frozenset[str]] = frozenset(
    {"default", "bs_recipe", *(f"default_{n}" for n in range(1, 8))}
)

# ContentStack drink_id → recipe key reverse mapping (for beverage discovery)
DRINK_ID_TO_KEY: Final[dict[int, str]] = {
    int(meta["drink_id"]): key for key, meta in BEVERAGES.items() if "drink_id" in meta
}


def resolve_beverage_meta(
    bev_key: str,
    custom_recipe_names: dict[str, str],
) -> tuple[dict[str, str], bool]:
    """Resolve a beverage key to (meta, is_known).

    Used by the button platform to map a beverage key to a display name and
    icon. Selection priority:
        1. User-named custom recipe (custom_1..custom_6) — use the label.
        2. Beverage defined in BEVERAGES — use its name/icon.
        3. Unknown key — title-case fallback with the default coffee icon.

    Returns:
        A tuple of (meta dict with 'name' + 'icon', is_known flag).
        is_known is True when the beverage has either a custom name or a
        BEVERAGES entry, False for the title-cased fallback path.
    """
    custom_name = custom_recipe_names.get(bev_key)
    if custom_name:
        return {"name": custom_name, "icon": "mdi:coffee-to-go"}, True
    if bev_key in BEVERAGES:
        # Return a copy so callers can mutate it safely.
        return {"name": BEVERAGES[bev_key]["name"], "icon": BEVERAGES[bev_key]["icon"]}, True
    return {
        "name": bev_key.replace("_", " ").title(),
        "icon": "mdi:coffee",
    }, False


# Power on / wake up command (Request ID 132, contents 0x02 0x01)
POWER_ON_CMD: Final = bytes.fromhex("0d07840f02015512")

# Power off / standby command (Request ID 132, contents 0x01 0x01)
# CRC-16/SPI-FUJITSU checksum. Credit: MattG-K (framagit.org/mattgk/dlghiot)
POWER_OFF_CMD: Final = bytes.fromhex("0d07840f01010041")

# Bean Adapt / Bean System opcodes (ECAM command byte at position 2)
# Credit: MattG-K shared these request IDs in issue #7.
#   185 = 0xB9 = Select Bean System  (payload: slot_id)
#   186 = 0xBA = Read Bean System    (payload: slot_id)
#   187 = 0xBB = Write Bean System   (payload: slot + 40B UTF-16-BE name + 5B tail)
OPCODE_SELECT_BEAN_SYSTEM: Final = 0xB9
OPCODE_READ_BEAN_SYSTEM: Final = 0xBA
OPCODE_WRITE_BEAN_SYSTEM: Final = 0xBB

# Bean name field: UTF-16-BE, null padded to 40 bytes = max 20 code units
BEAN_NAME_MAX_BYTES: Final = 40

# Monitor V2 alarm bit definitions (32-bit word from bytes[7], [8], [12], [13])
#
# `blocking: True` marks alarms that prevent the machine from completing
# Turning On → Ready, or that prevent any brew. The switch entity logs a
# warning + raises a persistent_notification when async_turn_on is called
# with one of these active, so the user sees what's wrong instead of
# wondering why the cafetière stays "Turning On" indefinitely. Non-blocking
# alarms (Descale, Cleaning, Replace Filter…) are advisories — the machine
# still operates.
ALARMS: Final[dict[int, dict[str, Any]]] = {
    0: {"name": "Water Tank Empty", "icon": "mdi:water-off", "blocking": True},
    1: {"name": "Grounds Container Full", "icon": "mdi:delete-alert", "blocking": True},
    2: {"name": "Descale Needed", "icon": "mdi:water-alert"},
    3: {"name": "Replace Water Filter", "icon": "mdi:filter-remove"},
    4: {"name": "Coffee Ground Too Fine", "icon": "mdi:grain"},
    5: {"name": "Coffee Beans Empty", "icon": "mdi:seed-off"},
    6: {"name": "Machine Service Required", "icon": "mdi:wrench-clock", "blocking": True},
    7: {"name": "Heater Probe Failure", "icon": "mdi:thermometer-alert", "blocking": True},
    8: {"name": "Too Much Coffee", "icon": "mdi:coffee-off"},
    9: {"name": "Infuser Motor Failure", "icon": "mdi:engine-off", "blocking": True},
    10: {"name": "Steamer Probe Failure", "icon": "mdi:thermometer-alert", "blocking": True},
    11: {"name": "Drip Tray Missing", "icon": "mdi:tray-alert", "blocking": True},
    12: {"name": "Hydraulic Problem", "icon": "mdi:pipe-leak", "blocking": True},
    13: {"name": "Water Tank Missing", "icon": "mdi:water-off", "inverted": True, "blocking": True},
    14: {"name": "Clean Milk Knob", "icon": "mdi:broom"},
    15: {"name": "Coffee Beans Empty 2", "icon": "mdi:seed-off", "blocking": True},
    16: {"name": "Cleaning Needed", "icon": "mdi:spray-bottle"},
    17: {"name": "Bean Hopper Absent", "icon": "mdi:tray-remove", "blocking": True},
    18: {"name": "Grid Missing", "icon": "mdi:grid", "inverted": True, "blocking": True},
}

# Bits flagged as blocking — derived once from ALARMS to avoid repeated dict scans.
BLOCKING_ALARM_BITS: Final[frozenset[int]] = frozenset(
    bit for bit, meta in ALARMS.items() if meta.get("blocking") is True
)

# Bits whose generic ALARMS name does not hold on certain models (issue #108).
# On the Eletta Explore (DL-striker-*), bit 16 lights right after the power-on
# rinse and clears in the same second as bit 0 (Water Tank Empty) when the tank
# is reinserted — a transient rinse/priming flag, not a brew-group cleaning
# request; the machine's own screen never shows a cleaning prompt (15 periods
# over 7 days reported). The true striker label is undocumented, so rather than
# rename the bit with a guess, its entity is registered DISABLED by default on
# these models — users who want the raw bit can enable it.
ALARM_QUIET_BITS: Final[dict[str, frozenset[int]]] = {"Eletta Explore": frozenset({16})}

# Machine state values (from MonitorDataV2.f() -> byte[9])
# OEM model → friendly name mapping (from MachinesModels.json in Coffee Link APK)
MODEL_NAMES: Final[dict[str, str]] = {
    "DL-striker-cb": "Eletta Explore",
    "DL-striker-best": "Eletta Explore",
    "DL-pd-soul": "PrimaDonna Soul",
    "DL-pd-soul-better": "PrimaDonna Soul",
    "DL-pd-class-better": "PrimaDonna Class",
    "DL-pd-class-top": "PrimaDonna Class",
    "DL-pd-elite-better": "PrimaDonna Elite",
    "DL-pd-elite-mid": "PrimaDonna Elite",
    "DL-pd-elite-multi": "PrimaDonna Elite",
    "DL-pd-elite-top": "PrimaDonna Elite",
    "DL-pd-s-restyle": "PrimaDonna S",
    "DL-dinamica-plus": "Dinamica Plus",
    "DL-maestosa-best": "Maestosa",
    "DL-maestosa-good": "Maestosa",
}

# OEM model → TranscodeTable appModelId mapping
# Credit: TranscodeTable approach from FrozenGalaxy/PyDeLonghiAPI
#
# DL-millcore is PrimaDonna Soul firmware shipped on later production runs
# (observed on @dalodzik's AC000W040821014 in issue #10). It maps to the
# same PD_SOUL appModelId as DL-pd-soul; only the firmware identifier
# changed between manufacturing batches.
OEM_TO_APP_MODEL: Final[dict[str, str]] = {
    "DL-striker-cb": "STRIKER_COLD-BREW",
    "DL-striker-best": "STRIKER_BEST",
    "DL-pd-soul": "PD_SOUL",
    "DL-pd-soul-better": "PD_SOUL_BETTER",
    "DL-millcore": "PD_SOUL",
    "DL-pd-class-better": "PD_CLASS_BETTER_INT",
    "DL-pd-class-top": "PD_CLASS_TOP_INT",
    "DL-pd-elite-better": "PD_ELITE_BETTER_EX1",
    "DL-pd-elite-mid": "PD_ELITE_MID_INT",
    "DL-pd-elite-multi": "PD_ELITE_MULTI_INT",
    "DL-pd-s-restyle": "PD_S_RESTYLE_INT",
    "DL-dinamica-plus": "DINAMICA_PLUS",
    "DL-maestosa-best": "MAESTOSA_BEST",
    "DL-maestosa-good": "MAESTOSA_GOOD",
}

# SKU (first 6 digits of d270_serialnumber binary payload) → ECAM family
# pattern. Used by coordinator._detect_contentstack_pattern when neither
# the raw serial nor the TranscodeTable model_info expose an ECAM number.
#
# Sources:
#   - 217055 → ECAM610.75 (PrimaDonna Soul) — confirmed via @dalodzik
#     hardware (issue #10) and De'Longhi service-sheet layout decoded
#     from his binary serial envelope (PR #19 / #25).
SKU_TO_ECAM_PATTERN: Final[dict[str, str]] = {
    "217055": "ECAM61075",
}

# OEM model prefixes that identify a *coffee machine* (as opposed to other
# De'Longhi connected appliances that live on the same Ayla/Coffee Link
# account — e.g. the Pinguino air conditioner exposes oem_model "DL-pac").
# A single account can hold several appliance types; commands like
# app_data_request only exist on the coffee-machine devices, so anything
# else must be filtered out before we pick a DSN (issue #30).
COFFEE_OEM_PREFIXES: Final[tuple[str, ...]] = (
    "DL-striker-",
    "DL-pd-",
    "DL-dinamica-",
    "DL-maestosa-",
    "DL-millcore",
)


def is_coffee_oem_model(oem_model: str | None) -> bool:
    """Return True if the OEM model string denotes a De'Longhi coffee machine.

    Unknown/empty models default to True: we'd rather attempt control of an
    unrecognised machine than silently drop a genuine (but not-yet-mapped)
    coffee maker. Non-coffee appliances advertise distinct prefixes
    (``DL-pac`` = Pinguino A/C, etc.) and are excluded.
    """
    if not oem_model:
        return True
    return oem_model.startswith(COFFEE_OEM_PREFIXES)


# TranscodeTable API endpoint (De'Longhi backend)
TRANSCODE_TABLE_URL: Final = "https://delonghibe.reply.it/api/getTranscodeTable.sr"

MACHINE_STATES: Final[dict[int, str]] = {
    0: "Off",
    1: "Turning On",
    2: "Idle",
    3: "Brewing",
    4: "Error",
    5: "Descaling",
    6: "Heating",
    7: "Ready",
    8: "Rinsing",
    9: "Going to sleep",
    # Dispensing-phase codes reported while a beverage is being prepared.
    # 10 observed live on an Eletta Explore during operation (issue #42);
    # 11 observed on our own machine during the post-power-on hot water rinse.
    # The names come from the cremalink ECAM452 monitor profile — same
    # protocol family, status read at the same byte.
    10: "Preparing Milk",
    11: "Dispensing Hot Water",
    12: "Cleaning Milk System",
    14: "Rinsing Water Filter",
    16: "Preparing Chocolate",
    17: "Preparing Milk Alt",
}

# States during which the machine is actively transitioning — the monitor
# byte changes every few seconds, so the coordinator auto-switches to
# ACTIVE_SCAN_INTERVAL_SECONDS polling until the state settles.
ACTIVE_MACHINE_STATES: Final[frozenset[str]] = frozenset(
    {
        "Turning On",
        "Brewing",
        "Descaling",
        "Heating",
        "Rinsing",
        "Error",
        "Idle",
        "Preparing Milk",
        "Dispensing Hot Water",
        "Cleaning Milk System",
        "Rinsing Water Filter",
        "Preparing Chocolate",
        "Preparing Milk Alt",
    }
)
