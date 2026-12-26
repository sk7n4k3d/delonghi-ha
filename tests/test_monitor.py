"""Test MonitorDataV2 parsing."""

import base64

import pytest

from custom_components.delonghi_coffee.api import DeLonghiApi


class TestMonitorV2:
    """Parse binary monitor data from known machine states."""

    def _parse(self, hex_str: str) -> dict:
        raw = bytes.fromhex(hex_str)
        return DeLonghiApi._parse_monitor_v2(raw)

    def test_ready_no_alarms(self):
        """Machine ready (state=7), profile 1, no alarms."""
        # 14 bytes: header(4) + profile(1) + acc(2) + alarm0(1) + alarm1(1)
        #           + state(1) + sub(1) + extra(1) + alarm2(1) + alarm3(1)
        raw = "d0 0c a4 f0 01 02 00 00 00 07 00 00 00 00".replace(" ", "")
        result = self._parse(raw)
        assert result["machine_state"] == "Ready"
        assert result["profile"] == 1
        assert result["alarms"] == []
        assert result["alarm_word"] == 0

    def test_off_state(self):
        """Machine off (state=0)."""
        raw = "d0 0c a4 f0 02 00 00 00 00 00 00 00 00 00".replace(" ", "")
        result = self._parse(raw)
        assert result["machine_state"] == "Off"
        assert result["profile"] == 2

    def test_brewing_state(self):
        """Machine brewing (state=3)."""
        raw = "d0 0c a4 f0 01 02 00 00 00 03 00 00 00 00".replace(" ", "")
        result = self._parse(raw)
        assert result["machine_state"] == "Brewing"

    def test_water_tank_empty_alarm(self):
        """Alarm bit 0 = Water Tank Empty."""
        # alarm byte 0 = 0x01 (bit 0 set)
        raw = "d0 0c a4 f0 01 02 00 01 00 07 00 00 00 00".replace(" ", "")
        result = self._parse(raw)
        assert len(result["alarms"]) == 1
        assert result["alarms"][0]["bit"] == 0
        assert result["alarms"][0]["name"] == "Water Tank Empty"

    def test_multiple_alarms(self):
        """Multiple alarm bits set."""
        # alarm byte 0 = 0x03 (bits 0+1), byte 1 = 0x00
        raw = "d0 0c a4 f0 01 00 00 03 00 07 00 00 00 00".replace(" ", "")
        result = self._parse(raw)
        assert len(result["alarms"]) == 2
        bits = {a["bit"] for a in result["alarms"]}
        assert bits == {0, 1}

    def test_high_alarm_bytes(self):
        """Alarms in bytes [12] and [13] (bits 16+)."""
        # alarm byte 2 = 0x01 (bit 16 = Cleaning Needed)
        raw = "d0 0c a4 f0 01 00 00 00 00 07 00 00 01 00".replace(" ", "")
        result = self._parse(raw)
        assert len(result["alarms"]) == 1
        assert result["alarms"][0]["bit"] == 16

    def test_too_short_data(self):
        """Data shorter than 14 bytes returns defaults."""
        result = self._parse("d00ca4f001")
        assert result["machine_state"] == "Unknown"
        assert result["alarms"] == []

    def test_alarm_word_construction(self):
        """Verify 32-bit alarm word from 4 scattered bytes."""
        # byte[7]=0xFF, byte[8]=0x00, byte[12]=0x00, byte[13]=0x01
        raw = "d0 0c a4 f0 01 00 00 ff 00 07 00 00 00 01".replace(" ", "")
        result = self._parse(raw)
        expected = 0xFF | (0x00 << 8) | (0x00 << 16) | (0x01 << 24)
        assert result["alarm_word"] == expected

    def test_extended_operation_states(self):
        """Dispensing-phase codes >= 10 map to names instead of Unknown (issue #42)."""
        for code, name in [
            (10, "Preparing Milk"),
            (11, "Dispensing Hot Water"),
            (12, "Cleaning Milk System"),
            (14, "Rinsing Water Filter"),
            (16, "Preparing Chocolate"),
            (17, "Preparing Milk Alt"),
        ]:
            raw = f"d00ca4f00102000000{code:02x}00000000"
            result = self._parse(raw)
            assert result["machine_state"] == name, f"state {code}"

    def test_unknown_code_still_flagged(self):
        """Codes without a mapping keep the Unknown (N) rendering."""
        raw = "d00ca4f001020000001d00000000"  # 0x1d = 29
        result = self._parse(raw)
        assert result["machine_state"] == "Unknown (29)"

    def test_action_and_progress(self):
        """Bytes [10]/[11] are exposed as action/progress (cremalink naming)."""
        raw = "d0 0c a4 f0 01 02 00 00 00 0a 03 2a 00 00".replace(" ", "")
        result = self._parse(raw)
        assert result["machine_state"] == "Preparing Milk"
        assert result["action"] == 3
        assert result["progress"] == 0x2A

    def test_real_striker_frame(self):
        """Live frame captured from an Eletta Explore (state=7, Cleaning Needed)."""
        raw = "d012750f010100000007000001000000003ae46ad0aae1"
        result = self._parse(raw)
        assert result["machine_state"] == "Ready"
        assert result["action"] == 0
        assert result["progress"] == 0
        assert [a["name"] for a in result["alarms"]] == ["Cleaning Needed"]


class TestMonitor0x75Issue146:
    """Issue #146 — on 0x75 (Striker/Eletta Explore) frames byte [4] is the
    attached accessory and byte [5] is switch bits, not profile/accessory.

    Frames are the reporter's real ECAM450.65.S captures, one change at a
    time.
    """

    FRAMES = {
        "nothing": ("d012750f00000004000700000100000000d1c76aa2bf06", 0),
        "hot_water_spout": ("d012750f0101000400070000010000000097d16aa2dee2", 1),
        "hot_milk_carafe": ("d012750f0200010400070000010000000083486aa2dcae", 2),
        "cold_milk_carafe": ("d012750f06000804000700000100000000fc226aa2de4d", 6),
        "drip_tray_removed": ("d012750f00080004000700000100000000ca6f6aa2c1dd", 0),
        "water_tank_removed": ("d012750f00100004200700000100000000416b6aa2c186", 0),
    }

    def _parse(self, hex_str: str) -> dict:
        return DeLonghiApi._parse_monitor_v2(bytes.fromhex(hex_str))

    def test_accessory_at_byte4_and_no_profile(self):
        for label, (frame, accessory) in self.FRAMES.items():
            result = self._parse(frame)
            assert result["accessory"] == accessory, label
            # The accessory must never masquerade as a profile (the old
            # "profile 1" while the hot water spout was attached).
            assert result["profile"] == 0, label
            assert result["machine_state"] == "Ready", label

    def test_drip_tray_removed_raises_alarm(self):
        """Switch bit raw[5]&0x08 synthesises Drip Tray Missing (bit 11);
        the alarm word itself does not carry it on 0x75 frames."""
        result = self._parse(self.FRAMES["drip_tray_removed"][0])
        assert result["alarm_word"] & (1 << 11)
        assert "Drip Tray Missing" in [a["name"] for a in result["alarms"]]

    def test_no_drip_tray_alarm_when_tray_present(self):
        for label in ("nothing", "hot_water_spout", "hot_milk_carafe", "cold_milk_carafe"):
            result = self._parse(self.FRAMES[label][0])
            assert not result["alarm_word"] & (1 << 11), label
            assert "Drip Tray Missing" not in [a["name"] for a in result["alarms"]], label

    def test_real_striker_frame_accessory_is_hot_water_spout(self):
        """The live frame already in this suite: byte [4]=1 was read as
        "profile 1"; it is the hot water spout."""
        result = self._parse("d012750f010100000007000001000000003ae46ad0aae1")
        assert result["accessory"] == 1
        assert result["profile"] == 0
        assert [a["name"] for a in result["alarms"]] == ["Cleaning Needed"]

    def test_0xa4_frame_unchanged(self):
        """0xA4 family keeps the historical layout: profile at byte [4],
        no accessory key, no synthesised tray alarm from byte [5]."""
        result = self._parse("d00ca4f001020000000700000000")
        assert result["profile"] == 1
        assert "accessory" not in result
        assert result["alarms"] == []
        # Even with switch-looking bits at [5], 0xA4 is untouched.
        result = self._parse("d00ca4f001080000000700000000")
        assert result["profile"] == 1
        assert not result["alarm_word"] & (1 << 11)


class TestDescaleState145:
    """Issue #145 — DL-millcore (PrimaDonna Soul) reports state 4 ("Error")
    for the whole descale program; state 5 never appears. The action byte
    counts the descale steps instead. Frames are the reporter's real
    ECAM610.75.MB capture (110 frames, 05:42–06:43 AEST, all state 4).
    """

    def _parse(self, hex_str: str) -> dict:
        return DeLonghiApi._parse_monitor_v2(bytes.fromhex(hex_str))

    def test_descale_frames_read_descaling_not_error(self):
        for label, frame in [
            # Step 2, Descale Needed alarm set.
            ("early", "d012750f0105000400040200000000000098c26b2ad2ae"),
            # Step 47.
            ("mid", "d012750f0101000400042f00000000000011ea6b2ad8d6"),
            # Step 57, tank empty mid-descale (Water Tank Empty + Hydraulic).
            ("tank_empty", "d012750f01410005100439000000000000664f6b2adaaf"),
            # Step 66, last frame before Ready.
            ("late", "d012750f0040000100044200000000000011dc6b2ae0f3"),
        ]:
            result = self._parse(frame)
            assert result["machine_state"] == "Descaling", label

    def test_ready_frames_around_the_descale_unchanged(self):
        assert self._parse("d012750f010100040007000000000000003d806b2ad2a3")["machine_state"] == "Ready"
        assert self._parse("d012750f0040000100070000000000000064a66b2ae10a")["machine_state"] == "Ready"

    def test_plain_fault_still_reads_error(self):
        """State 4 with no running program (action 0) is a fault, even while
        the Descale Needed alarm happens to be active."""
        # Early-descale frame with the step counter zeroed.
        result = self._parse("d012750f0105000400040000000000000098c26b2ad2ae")
        assert result["machine_state"] == "Error"

    def test_state4_with_beverage_action_and_no_descale_alarm_is_error(self):
        """A small action value alone is not descale evidence."""
        raw = bytearray(bytes.fromhex("d012750f0101000000040600000000000011dc6b2ae0f3"))
        result = DeLonghiApi._parse_monitor_v2(bytes(raw))
        assert result["machine_state"] == "Error"

    def test_late_descale_step_without_alarm_still_descaling(self):
        """The Descale Needed alarm may clear before the program ends; a
        step counter past any beverage action carries the tail."""
        raw = bytearray(bytes.fromhex("d012750f0040000100044200000000000011dc6b2ae0f3"))
        raw[7] = 0  # alarm byte 0 cleared
        result = DeLonghiApi._parse_monitor_v2(bytes(raw))
        assert result["machine_state"] == "Descaling"


class TestMonitorPayloadDecoding:
    """decode_monitor_payload / parse_monitor_hex / parse_monitor_value.

    The same MonitorDataV2 frame reaches us base64-encoded from the Ayla
    cloud and (per the issue #10 LAN logs) hex-encoded on the LAN socket, so
    the decoder has to tell the two apart — issue #50.
    """

    HEX_FRAME = "d012750f010100000007000001000000003ae46ad0aae1"
    B64_FRAME = "0BJ1DwEBAAAABwAAAQAAAAA65GrQquE="

    def test_hex_frame(self):
        result = DeLonghiApi.parse_monitor_hex(self.HEX_FRAME)
        assert result["machine_state"] == "Ready"
        assert result["monitor_raw"] == self.HEX_FRAME
        assert [a["name"] for a in result["alarms"]] == ["Cleaning Needed"]

    def test_base64_frame(self):
        result = DeLonghiApi.parse_monitor_hex(self.B64_FRAME)
        assert result["machine_state"] == "Ready"
        assert result["monitor_raw"] == self.HEX_FRAME

    def test_raw_bytes_pass_through(self):
        result = DeLonghiApi.parse_monitor_hex(bytes.fromhex(self.HEX_FRAME))
        assert result["machine_state"] == "Ready"

    def test_decode_prefers_the_monitor_looking_candidate(self):
        """A string that decodes both ways must yield the real frame."""
        assert DeLonghiApi.decode_monitor_payload(self.B64_FRAME) == bytes.fromhex(self.HEX_FRAME)
        assert DeLonghiApi.decode_monitor_payload(self.HEX_FRAME) == bytes.fromhex(self.HEX_FRAME)

    def test_decode_rejects_undersized_and_garbage(self):
        assert DeLonghiApi.decode_monitor_payload("AAA=") is None  # 1 byte
        assert DeLonghiApi.decode_monitor_payload("0d1784cafebabe") is None  # 7 bytes as hex
        assert DeLonghiApi.decode_monitor_payload("not a monitor") is None
        assert DeLonghiApi.decode_monitor_payload("") is None
        assert DeLonghiApi.decode_monitor_payload(None) is None
        assert DeLonghiApi.decode_monitor_payload(1234) is None

    def test_parse_monitor_hex_raises_on_garbage(self):
        with pytest.raises(ValueError):
            DeLonghiApi.parse_monitor_hex("zzzz")

    def test_parse_monitor_value_never_raises(self):
        assert DeLonghiApi.parse_monitor_value("zzzz") is None
        assert DeLonghiApi.parse_monitor_value(None) is None
        assert DeLonghiApi.parse_monitor_value(self.B64_FRAME)["machine_state"] == "Ready"


class TestMonitorTimestamp:
    """Issue #47 — the unix clock sitting in the MonitorDataV2 trailer.

    The power-on confirmation can only tell a fresh frame from a frozen cloud
    cache if the frame carries its own clock: ``[payload…][CRC-16 2][unix ts BE 4]``.

    Both *real* frames this suite carries prove the layout, and the CRC is the
    proof that it is a layout and not a coincidence — on each one,
    ``_crc16(raw[:-6])`` reproduces the two bytes at ``[-6:-4]`` exactly, and
    the four bytes after them are the day the frame was captured:

    * millcore ``d302_monitor`` (issues #3/#10 dump) → 2026-04-02;
    * live Eletta Explore frame → 2026-10-15.

    The second one is the answer to the open question of issue #47: the striker
    family really does stamp its monitor, so the confirmation can rely on the
    clock and not only on raw-change comparison.
    """

    MILLREAL_FRAME = "d012750f00000000000700000000000000d6a369ceb82b"
    STRIKER_FRAME = "d012750f010100000007000001000000003ae46ad0aae1"
    MILLREAL_TS = 1775155243  # 2026-04-02T18:40:43Z
    STRIKER_TS = 1792060129  # 2026-10-15T10:28:49Z

    def test_millcore_dump_is_stamped_with_its_capture_date(self):
        raw = bytes.fromhex(self.MILLREAL_FRAME)
        assert DeLonghiApi._crc16(raw[:-6]) == raw[-6:-4]
        assert DeLonghiApi.monitor_timestamp(raw) == self.MILLREAL_TS

    def test_striker_frame_is_stamped_too(self):
        """The Eletta Explore (the #47 machine) embeds the same trailer."""
        raw = bytes.fromhex(self.STRIKER_FRAME)
        assert DeLonghiApi._crc16(raw[:-6]) == raw[-6:-4]
        assert DeLonghiApi.monitor_timestamp(raw) == self.STRIKER_TS

    def test_short_or_absent_frame_has_no_timestamp(self):
        assert DeLonghiApi.monitor_timestamp(None) is None
        assert DeLonghiApi.monitor_timestamp(b"") is None
        # 14 bytes: parseable monitor, no room for CRC + clock.
        assert DeLonghiApi.monitor_timestamp(bytes.fromhex("d00ca4f001020000000700000000")) is None
        # The synthetic Eletta fixture of properties_eletta.json (15 bytes,
        # zero tail) proves nothing about the real machine — it is not a capture.
        assert DeLonghiApi.monitor_timestamp(base64.b64decode("0AwkpPABAgAAAQcAAAAA")) is None

    def test_filler_tails_are_not_dates(self):
        payload = bytes.fromhex("d012750f010100000007000001000000")  # 17 B, no trailer
        assert DeLonghiApi.monitor_timestamp(payload + b"\x00\x00\x00\x00\x00\x00") is None
        assert DeLonghiApi.monitor_timestamp(payload + b"\x00\x00\xff\xff\xff\xff") is None

    def test_counter_below_the_wallclock_floor_is_rejected(self):
        """An uptime counter (or any pre-2020 value) is not a date."""
        payload = bytes.fromhex("d012750f010100000007000001000000")
        assert DeLonghiApi.monitor_timestamp(payload + b"\x00\x00" + (12345).to_bytes(4, "big")) is None

    def test_app_signature_tail_shifts_the_clock(self):
        """Command-echo frames append the app id *after* the clock → read [-8:-4]."""
        payload = bytes.fromhex("d012750f0101000000070000010000")
        frame = payload + b"\x00\x00" + self.STRIKER_TS.to_bytes(4, "big") + bytes([0x20, 0x40, 0x35, 0xEF])
        assert DeLonghiApi.monitor_timestamp(frame) == self.STRIKER_TS

    def test_parse_monitor_v2_exposes_monitor_ts(self):
        assert DeLonghiApi._parse_monitor_v2(bytes.fromhex(self.STRIKER_FRAME))["monitor_ts"] == self.STRIKER_TS
        # The key always exists, even when there is nothing to parse.
        assert DeLonghiApi._parse_monitor_v2(bytes.fromhex("d00ca4f001"))["monitor_ts"] is None
        assert DeLonghiApi._parse_monitor_v2(bytes.fromhex("d00ca4f001020000000700000000"))["monitor_ts"] is None

    def test_parse_monitor_hex_carries_monitor_ts(self):
        """The LAN path (``parse_monitor_value``) gets the clock for free."""
        assert DeLonghiApi.parse_monitor_hex(self.STRIKER_FRAME)["monitor_ts"] == self.STRIKER_TS
        assert DeLonghiApi.parse_monitor_value(self.STRIKER_FRAME)["monitor_ts"] == self.STRIKER_TS
