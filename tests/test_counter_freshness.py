"""Issue #135 — make a stale counter snapshot visible instead of silent.

Issue #112 settled the diagnosis: on DL-millcore the machine pushes its counter
batch to the cloud once a week, and on DL-striker-cb the cadence is irregular.
Neither is an integration bug — we poll a server-side value that is simply old.
What was missing was any way for a user to *see* that, short of log-diving.

These tests pin the two halves: the provenance ``parse_counters`` records (which
Ayla property fed which counter key), and the age the counter sensor exposes from
that property's ``data_updated_at``.

The rule that drives the design: a counter is only as fresh as its *stalest*
input. ``total_beverages`` on PrimaDonna Soul is a sum of three properties, so
one of them lagging makes the sum lag — taking the newest would advertise a
number as current when it is not.
"""

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

from custom_components.delonghi_coffee.api import DeLonghiApi
from custom_components.delonghi_coffee.sensor import COUNTER_SENSORS, DeLonghiCounterSensor


def _prop(name: str, value, stamp=None, base_type: str = "integer") -> dict:
    """One Ayla property object, as ``get_properties`` hands it over."""
    prop: dict = {"name": name, "value": value, "base_type": base_type}
    if stamp is not None:
        prop["data_updated_at"] = stamp
    return prop


def _props(*props: dict) -> dict:
    return {p["name"]: p for p in props}


def _api() -> DeLonghiApi:
    # Same bypass the counter tests use: parsing needs no network state.
    return DeLonghiApi.__new__(DeLonghiApi)


def _freshness(api: DeLonghiApi, props: dict) -> dict[str, str]:
    api.parse_counters(props)
    return api.parse_counter_freshness(props)


class TestProvenance:
    """Which property fed which counter key."""

    def test_sources_recorded_during_parse(self):
        api = _api()
        props = _props(_prop("d705_tot_id1_espr", 300, "2026-12-06T22:02:46Z"))
        api.parse_counters(props)
        assert api.get_counter_sources()["espresso"] == ["d705_tot_id1_espr"]

    def test_sources_empty_before_first_parse(self):
        # ``DeLonghiApi.__new__`` skips ``__init__``, and the coordinator could
        # in principle ask for freshness before any parse ran. Must not explode.
        api = _api()
        assert api.get_counter_sources() == {}
        assert api.parse_counter_freshness({}) == {}


class TestFreshness:
    """``data_updated_at`` of the contributing properties, oldest wins."""

    def test_single_source_counter(self):
        props = _props(_prop("d705_tot_id1_espr", 300, "2026-12-06T22:02:46Z"))
        stamp = _freshness(_api(), props)["espresso"]
        assert datetime.fromisoformat(stamp) == datetime(2026, 12, 6, 22, 2, 46, tzinfo=UTC)

    def test_computed_total_uses_the_oldest_part(self):
        """PrimaDonna: d700 + d701_bw + d703 make the total; d701_bw is a week behind."""
        props = _props(
            _prop("d700_tot_bev_b", 1621, "2026-12-13T22:02:46Z"),
            _prop("d701_tot_bev_bw", 1139, "2026-12-06T22:02:46Z"),
            _prop("d703_tot_bev_w", 329, "2026-12-13T22:02:46Z"),
        )
        freshness = _freshness(_api(), props)
        assert datetime.fromisoformat(freshness["total_beverages"]) == datetime(2026, 12, 6, 22, 2, 46, tzinfo=UTC)
        # The individual counters keep their own, newer age.
        assert datetime.fromisoformat(freshness["total_black_beverages"]) == datetime(
            2026, 12, 13, 22, 2, 46, tzinfo=UTC
        )

    def test_eletta_total_is_single_source(self):
        """Eletta exposes d701_tot_bev_b as the total — no sum, no cross-part rule."""
        props = _props(
            _prop("d701_tot_bev_b", 1234, "2026-12-13T22:02:46Z"),
            _prop("d718_id16_hotwater", 150, "2026-12-06T22:02:46Z"),
        )
        freshness = _freshness(_api(), props)
        assert datetime.fromisoformat(freshness["total_beverages"]) == datetime(2026, 12, 13, 22, 2, 46, tzinfo=UTC)

    def test_json_aggregate_subkeys_inherit_the_property_stamp(self):
        props = _props(
            _prop(
                "d702_tot_bev_other",
                '{"tot_custom_b_bw": 12}',
                "2026-12-10T08:00:00Z",
                base_type="string",
            )
        )
        freshness = _freshness(_api(), props)
        assert datetime.fromisoformat(freshness["other_tot_custom_b_bw"]) == datetime(2026, 12, 10, 8, tzinfo=UTC)

    def test_maintenance_and_bean_counters_tracked(self):
        props = _props(
            _prop("d551_cnt_coffee_fondi", 498, "2026-12-11T01:00:00Z"),
            _prop("d721_id200_bs_1", 999, "2026-12-11T01:00:00Z"),
        )
        freshness = _freshness(_api(), props)
        assert "grounds_count" in freshness
        assert "bean_system_1_uses" in freshness

    def test_property_without_a_timestamp_has_no_age(self):
        # The fixtures in tests/fixtures carry only name/value/base_type, and a
        # live Ayla response can omit the field. Absent age, not a wrong age.
        props = _props(_prop("d705_tot_id1_espr", 300))
        assert "espresso" not in _freshness(_api(), props)

    def test_unparsable_timestamp_is_dropped(self):
        props = _props(_prop("d705_tot_id1_espr", 300, "not a date"))
        assert "espresso" not in _freshness(_api(), props)

    def test_sum_part_without_a_timestamp_makes_the_sum_unknowable(self):
        props = _props(
            _prop("d700_tot_bev_b", 1621, "2026-12-13T22:02:46Z"),
            _prop("d701_tot_bev_bw", 1139),
            _prop("d703_tot_bev_w", 329, "2026-12-13T22:02:46Z"),
        )
        assert "total_beverages" not in _freshness(_api(), props)

    def test_offset_timestamps_are_normalised_to_utc(self):
        props = _props(_prop("d705_tot_id1_espr", 300, "2026-12-06T23:02:46+01:00"))
        stamp = _freshness(_api(), props)["espresso"]
        assert datetime.fromisoformat(stamp) == datetime(2026, 12, 6, 22, 2, 46, tzinfo=UTC)


def _make_sensor(coord, key: str) -> DeLonghiCounterSensor:
    return DeLonghiCounterSensor(coord, "DSN123", "Eletta", "Machine", None, key, COUNTER_SENSORS[key])


def _coord(counters: dict, freshness: dict) -> MagicMock:
    coord = MagicMock()
    coord.data = {"counters": counters, "counters_updated_at": freshness}
    coord.local_baseline = None
    return coord


class TestCounterSensorAttributes:
    """The user-facing half: an age on the entity card."""

    def test_snapshot_attributes_exposed(self):
        # Ayla stamps at whole-second precision; match that.
        stamp = (datetime.now(UTC) - timedelta(minutes=90)).replace(microsecond=0)
        sensor = _make_sensor(_coord({"espresso": 5}, {"espresso": stamp.isoformat()}), "espresso")
        attrs = sensor.extra_state_attributes
        assert attrs["snapshot_age_min"] == 90
        assert attrs["snapshot_at"] == stamp.isoformat()

    def test_no_freshness_data_emits_no_snapshot_attributes(self):
        sensor = _make_sensor(_coord({"espresso": 5}, {}), "espresso")
        attrs = sensor.extra_state_attributes
        assert "snapshot_age_min" not in attrs
        assert "snapshot_at" not in attrs

    def test_missing_counters_updated_at_key_is_tolerated(self):
        # An older coordinator payload must not break the entity.
        coord = MagicMock()
        coord.data = {"counters": {"espresso": 5}}
        coord.local_baseline = None
        assert "snapshot_age_min" not in _make_sensor(coord, "espresso").extra_state_attributes

    def test_future_timestamp_reports_zero_age(self):
        stamp = datetime.now(UTC) + timedelta(minutes=30)
        sensor = _make_sensor(_coord({"espresso": 5}, {"espresso": stamp.isoformat()}), "espresso")
        assert sensor.extra_state_attributes["snapshot_age_min"] == 0

    def test_garbage_timestamp_is_ignored(self):
        sensor = _make_sensor(_coord({"espresso": 5}, {"espresso": "jamais vu"}), "espresso")
        assert "snapshot_age_min" not in sensor.extra_state_attributes

    def test_non_string_freshness_map_is_ignored(self):
        coord = MagicMock()
        coord.data = {"counters": {"espresso": 5}, "counters_updated_at": None}
        coord.local_baseline = None
        assert "snapshot_age_min" not in _make_sensor(coord, "espresso").extra_state_attributes
