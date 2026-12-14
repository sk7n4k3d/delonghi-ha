"""Constants for the De'Longhi Daedalus integration.

All values here are extracted verbatim from the public APK manifest / code
of `com.delonghigroup.daedalus` — API keys are public-by-design (Gigya /
AWS IoT custom authorizer names), equivalent to OAuth client IDs.
"""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "delonghi_daedalus"
MANUFACTURER: Final = "De'Longhi"

# --- Gigya (SAP CDC) ---------------------------------------------------------
GIGYA_BASE_URL: Final = "https://accounts.eu1.gigya.com"

# The app ships three production apiKeys (one per Gigya "pool") and switches
# between them at runtime based on a Flutter-side region flag we can't read
# from a static manifest dump. All three values are public (meta-data in the
# APK manifest of `com.delonghigroup.daedalus`), equivalent to OAuth client IDs.
GIGYA_POOL_EU: Final = "EU"
GIGYA_POOL_EU_US: Final = "EU_US"
GIGYA_POOL_CH: Final = "CH"

GIGYA_API_KEYS: Final[dict[str, str]] = {
    GIGYA_POOL_EU: "4_mXSplGaqrFT0H88TAjqJuA",
    GIGYA_POOL_EU_US: "3_e5qn7USZK-QtsIso1wCelqUKAK_IVEsYshRIssQ-X-k55haiZXmKWDHDRul2e5Y2",
    GIGYA_POOL_CH: "3_WP_c8OVu_yOoqYXN3Dq-Oi7nNkbS2bwqS3rQXJ6SPkodgE4FOpyuE_UVlrCuSGEm",
}

# Keep legacy name for existing callers / tests; points at the default Pool EU.
GIGYA_API_KEY_PROD: Final = GIGYA_API_KEYS[GIGYA_POOL_EU]

# --- AWS API Gateway (REST — devices list, pairing, OTA jobs) ----------------
# ``8q8c9xktb0`` is the stage the current My Coffee Lounge app talks to; it is
# the one that answers for mimasek71's account (issue #18) and it insists on
# the static ``source: mycoffeelounge`` header. ``bm5vp76k69`` came out of the
# older APK dump and now answers HTTP 403 for everything — kept only as a
# fallback in case the two stage hosts ever swap back.
AWS_REST_BASE_URL_PROD: Final = "https://8q8c9xktb0.execute-api.eu-central-1.amazonaws.com/dlg-prod/"
AWS_REST_BASE_URL_LEGACY_PROD: Final = "https://bm5vp76k69.execute-api.eu-central-1.amazonaws.com/dlg-prod/"
# Static header the gateway expects next to the bearer token (issue #18).
AWS_REST_SOURCE_HEADER: Final = "mycoffeelounge"

# --- AWS IoT Core (MQTT 5 over WSS:443) --------------------------------------
# Custom Lambda token authorizer; password = JWT Gigya.
AWS_IOT_BROKER_PROD: Final = "a2612mo23mfrw1-ats.iot.eu-central-1.amazonaws.com"
AWS_IOT_AUTHORIZER_PROD: Final = "dlg-prod-token-authorizer"

# --- LAN fallback WebSocket --------------------------------------------------
LAN_WS_PATH: Final = "/ws/lan2lan"
LAN_WS_PORT: Final = 443  # TLS self-signed, trust-all on the app side

# --- Coordinator ------------------------------------------------------------
CONF_EMAIL: Final = "email"
CONF_PASSWORD: Final = "password"  # noqa: S105 — config_entry key, not a secret
CONF_HOST: Final = "host"
CONF_SERIAL_NUMBER: Final = "serial_number"
CONF_MACHINE_NAME: Final = "machine_name"
CONF_MODEL: Final = "model"
CONF_LAN_TLS_FINGERPRINT: Final = "lan_tls_fingerprint"
CONF_POOL: Final = "pool"
CONF_JWT: Final = "jwt"  # noqa: S105
CONF_SESSION_TOKEN: Final = "session_token"  # noqa: S105
CONF_SESSION_SECRET: Final = "session_secret"  # noqa: S105
# Which AUTH frame verb this machine accepted ("AUTH" | "auth", issue #18).
CONF_LAN_AUTH_MESSAGE: Final = "lan_auth_message"
# Opt-in read-only cloud telemetry (AWS IoT shadow over MQTT/WSS).
CONF_CLOUD_TELEMETRY: Final = "cloud_telemetry"
CONF_DRINK_VISIBILITY: Final = "drink_visibility"
CONF_DRINK_FAVORITES: Final = "drink_favorites"
CONF_FAVORITE_DRINK: Final = "favorite_drink"
CONF_AROMATIC_WARMUP: Final = "aromatic_warmup"
CONF_BREW_PILOT: Final = "brew_pilot"
CONF_AROMATIC_WARMUP_PENDING: Final = "aromatic_warmup_pending"

HOT_CARAFE_RINSE_EVIDENCE_FIELDS: Final = ("Status", "CurrMode", "accessories.CleanHot")

DEFAULT_UPDATE_INTERVAL_SECONDS: Final = 30
# Cloud shadows change slowly and every fetch is a full MQTT session;
# 120 s matches the cadence mimasek71 validated on the Eletta Ultra.
CLOUD_POLL_SECONDS: Final = 120
# Hard budget for one full cloud hop (REST lookup + MQTT connect + shadows);
# bounds the background fetch task so a black-holed broker cannot pile up
# hops (audit #18, D1). It no longer needs to stay under
# DEFAULT_UPDATE_INTERVAL_SECONDS: the hop runs detached from the refresh
# (finding 9), so the LAN snapshot never waits on it.
CLOUD_FETCH_TIMEOUT_SECONDS: Final = 75


# Machine settings change infrequently and use their own MQTT session.
MACHINE_SETTINGS_POLL_SECONDS: Final = 15 * 60
MACHINE_SETTINGS_RETRY_SECONDS: Final = 60 * 60
MACHINE_SETTINGS_FETCH_TIMEOUT_SECONDS: Final = 10
MAINTENANCE_COUNTER_KEYS: Final = {
    "CalcTotCnt": "descale_count",
    "FilterTotCnt": "water_filter_registration_count",
}
MAINTENANCE_PERCENTAGE_KEYS: Final = {
    "DecalPerc": "descale_progress",
    "FilterUsagePerc": "water_filter_usage",
    "GroundCntPerc": "grounds_container_fill",
}
AUTO_OFF_DELAY: Final = "auto_off_delay"
WATER_FILTER_INSTALLED: Final = "water_filter_installed"

# Reported settings and raw machine statistics use the same read-only shadow.
MACHINE_SETTING_CODES: Final = {"CoffeeTemp": "coffee_temperature_code"}
MACHINE_USER_FLAGS: Final = {"SoundEnable": "beep_enabled", "EnergySavingMode": "energy_saving_enabled"}
RAW_MACHINE_COUNTS: Final = {"CoffeeGroundsCnt": "grounds_count_raw", "WaterTotQty": "water_total_raw"}


# Statistics use a separate MQTT session so shadow authorization or timeouts
# cannot interfere with MachineStatus and MachineCapabilities.
BREWING_STATISTICS_POLL_SECONDS: Final = 15 * 60
BREWING_STATISTICS_RETRY_SECONDS: Final = 60 * 60
BREWING_STATISTICS_FETCH_TIMEOUT_SECONDS: Final = 10
BREWING_STATISTICS_KEYS: Final = {
    "Brew": "brew_count",
    "Stopped": "stopped_brew_count",
    "InError": "brewing_error_count",
}
BREWING_TIME_OF_DAY_KEYS: Final = (
    "Time0_2",
    "Time3_5",
    "Time6_8",
    "Time9_11",
    "Time12_14",
    "Time15_17",
    "Time18_20",
    "Time21_23",
)
BREWING_CLUSTER_KEYS: Final = {
    "HOT": "hot_brew_count",
    "COLD": "cold_brew_count",
}

# Visibility changes independently of operating status.
DRINK_VISIBILITY_POLL_SECONDS: Final = 15 * 60
DRINK_VISIBILITY_RETRY_SECONDS: Final = 60 * 60
DRINK_VISIBILITY_FETCH_TIMEOUT_SECONDS: Final = 10
