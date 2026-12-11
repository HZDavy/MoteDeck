"""谷歌遥控器接收自愈、原因上报、符号降级与清理容错的回归测试。"""
import unittest
from unittest import mock

from motedeck import chromecast_hid_source, chromecast_hid_tap_windows, chromecast_hid_worker
from motedeck import chromecast_device_windows, chromecast_voice_receiver, remote_selection
from motedeck.chromecast_buttons import empty_stop_details
from motedeck.chromecast_channel import Channel, DIAGNOSTIC_REASONS, SessionIdentity
from motedeck.chromecast_client import message
from motedeck.chromecast_device_windows import SelectedDevice
from motedeck.chromecast_hid_gatt_windows import decode_report
from motedeck.chromecast_hid_tap_windows import (_KNOWN_BUILD_RVAS, SYMBOL_REASONS,
                                                TapError, _TESTED_SHA256, _TESTED_RVA)
from motedeck.chromecast_observation import valid_record
from motedeck.chromecast_pipe_windows import PipeError

ENTITY = "a" * 64


class RecoveryPolicyTests(unittest.TestCase):
    def test_transient_hid_failures_are_recoverable(self):
        for reason in ("hid_host_detached", "hid_callback_failed", "hid_queue_overflow",
                       "hid_capture_failed", "hid_source_unconfirmed", "capture_lost",
                       "capture_failed", "radio_ambiguous", "device_not_found",
                       "device_open_failed", "hid_tap_process_gone",
                       "hid_tap_service_unavailable", "hid_tap_transport_failed",
                       "hid_tap_timeout"):
            with self.subTest(reason=reason):
                self.assertIn(reason, chromecast_hid_worker.RECOVERABLE_REASONS)
                self.assertIn(reason, DIAGNOSTIC_REASONS)

    def test_unrecoverable_reasons_still_stop_the_receiver(self):
        for reason in ("hid_symbol_unavailable", "hid_symbol_no_public_pdb", "hid_gatt_unavailable",
                       "source_unconfirmed", "permission_required", "unsupported_layout",
                       "peer_lost", "invalid_message", "hid_tap_access_denied",
                       "hid_tap_failed"):
            with self.subTest(reason=reason):
                self.assertNotIn(reason, chromecast_hid_worker.RECOVERABLE_REASONS)
                self.assertIn(reason, DIAGNOSTIC_REASONS)

    def test_backoff_is_bounded(self):
        delays = [chromecast_hid_worker.retry_delay(n) for n in range(1, 7)]
        self.assertEqual(delays, [1.0, 2.0, 5.0, 10.0, 10.0, 10.0])


class ReasonReportingTests(unittest.TestCase):
    def test_retry_markers_pass_channel_validation(self):
        channel = Channel(SessionIdentity.create(ENTITY), commands=False)
        for phase in ("begin", "done"):
            with self.subTest(phase=phase):
                # encode() 内部会做完整校验；原因不在白名单时会直接抛异常。
                channel.encode("diagnostic", stage="device_open", phase=phase,
                               reason="hid_host_detached", **empty_stop_details())

    def test_tap_reasons_have_user_messages(self):
        for reason in ("hid_host_detached", "hid_callback_failed", "hid_queue_overflow",
                       "hid_tap_failed", "hid_tap_access_denied", "hid_tap_process_gone",
                       "hid_tap_service_unavailable", "hid_tap_transport_failed",
                       "hid_tap_timeout"):
            with self.subTest(reason=reason):
                self.assertNotIn("未就绪", message(reason))


class SymbolBuildTableTests(unittest.TestCase):
    def test_tested_build_stays_in_the_table(self):
        self.assertEqual(_KNOWN_BUILD_RVAS.get(_TESTED_SHA256), _TESTED_RVA)
        self.assertEqual(SYMBOL_REASONS, {"hid_symbol_unavailable", "hid_symbol_no_public_pdb"})

    def test_symbol_probe_record_is_bounded(self):
        row = {"kind": "symbol_probe", "elapsed_ms": 12, "state": "no_public_pdb",
               "sha256": "a" * 64, "pdb_index": "573C2268A9AADAB3D3D62F2F5DDC43B61",
               "http_status": 404, "pdb_bytes": -1}
        self.assertTrue(valid_record(row))
        self.assertFalse(valid_record({**row, "http_status": 999}))
        self.assertFalse(valid_record({**row, "sha256": "zz"}))

    def test_symbol_reasons_have_user_messages(self):
        for reason in ("hid_symbol_unavailable", "hid_symbol_no_public_pdb", "hid_gatt_unavailable"):
            with self.subTest(reason=reason):
                self.assertTrue(message(reason).strip())
                self.assertNotEqual(message(reason), message("capture_failed"))


class SystemProxyTests(unittest.TestCase):
    """符号下载要先走系统代理：代理软件通常只开「系统代理」，curl 不认。"""

    def _proxy(self, enabled, server):
        with mock.patch("winreg.OpenKey"), \
                mock.patch("winreg.QueryValueEx", side_effect=[(enabled, 4), (server, 1)]):
            return chromecast_hid_tap_windows._system_proxy()

    def test_disabled_proxy_is_ignored(self):
        self.assertEqual(self._proxy(0, "127.0.0.1:7890"), "")

    def test_host_and_port_get_http_scheme(self):
        self.assertEqual(self._proxy(1, "127.0.0.1:7890"), "http://127.0.0.1:7890")

    def test_scheme_list_prefers_http_entry(self):
        self.assertEqual(
            self._proxy(1, "socks=127.0.0.1:1080;http=127.0.0.1:7890"),
            "http://127.0.0.1:7890",
        )

    def test_unreadable_settings_are_not_a_crash(self):
        with mock.patch("winreg.OpenKey", side_effect=OSError):
            self.assertEqual(chromecast_hid_tap_windows._system_proxy(), "")


class GoogleHardwareFamilyTests(unittest.TestCase):
    def test_g9n9n_9451_hid_service_is_recognized(self):
        name = (r"bthledevice\{00001812-0000-1000-8000-00805f9b34fb}"
                r"_dev_vid&0118d1_pid&9451_rev&0105_c00000000")
        self.assertIsNotNone(chromecast_hid_tap_windows._GOOGLE_HARDWARE.search(name))

    def test_known_9450_services_are_still_recognized(self):
        for name in (r"dev_vid&0118d1_pid&9450_rev&0110",
                     r"dev_vid&0218d1_pid&9450_rev&011b"):
            with self.subTest(name=name):
                self.assertIsNotNone(chromecast_hid_tap_windows._GOOGLE_HARDWARE.search(name))

    def test_other_google_pid_is_not_treated_as_remote(self):
        name = r"dev_vid&0118d1_pid&9452_rev&0105"
        self.assertIsNone(chromecast_hid_tap_windows._GOOGLE_HARDWARE.search(name))

    def test_g9n9n_raw_input_path_is_supported(self):
        path = r"HID\VID_18D1&PID_9451&REV_0105&MI_00"
        self.assertTrue(chromecast_device_windows.supported_path(path))

    def test_unknown_pid_raw_input_path_is_rejected(self):
        path = r"HID\VID_18D1&PID_9452&REV_0105&MI_00"
        self.assertFalse(chromecast_device_windows.supported_path(path))


class GattReportDecodeTests(unittest.TestCase):
    def test_two_byte_consumer_usage_maps_to_key_code(self):
        # volume_up = 0x00E9 -> 报告码 0x0C
        self.assertEqual(decode_report(bytes([0xE9, 0x00])), bytes([0x0C]) + bytes(7))

    def test_two_byte_neutral_report_is_kept(self):
        self.assertEqual(decode_report(bytes(2)), bytes(8))

    def test_unknown_consumer_usage_is_dropped(self):
        self.assertIsNone(decode_report(bytes([0x34, 0x12])))

    def test_eight_byte_report_passes_through(self):
        self.assertEqual(decode_report(bytes([0x07]) + bytes(7)), bytes([0x07]) + bytes(7))

    def test_invalid_reports_are_dropped(self):
        self.assertIsNone(decode_report(bytes([0x07, 0x01]) + bytes(6)))
        self.assertIsNone(decode_report(bytes([0x20]) + bytes(7)))
        self.assertIsNone(decode_report(bytes(5)))

    def test_report_id_prefix_from_downstream_copy(self):
        self.assertEqual(decode_report(bytes([0x02, 0xE9, 0x00])), bytes([0x0C]) + bytes(7))

    def test_two_byte_direct_key_code_maps_to_same_code(self):
        # 第三方固件直接报 [code, 0x00]，与消费类 usage 不重叠。
        self.assertEqual(decode_report(bytes([0x07, 0x00])), bytes([0x07]) + bytes(7))
        self.assertEqual(decode_report(bytes([0x0B, 0x00])), bytes([0x0B]) + bytes(7))
        self.assertEqual(decode_report(bytes([0x11, 0x00])), bytes([0x11]) + bytes(7))

    def test_direct_key_report_id_prefix(self):
        self.assertEqual(decode_report(bytes([0x01, 0x07, 0x00])), bytes([0x07]) + bytes(7))


class HidSourceFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_symbol_failure_switches_to_gatt(self):
        source = chromecast_hid_source.HidSource(ENTITY, device=object())
        with mock.patch.object(chromecast_hid_source.HidTap, "start",
                               side_effect=TapError("hid_symbol_no_public_pdb")):
            with mock.patch.object(chromecast_hid_source.GattHidTap, "start",
                                   new=mock.AsyncMock()) as gatt_start:
                await source.start()
        self.assertTrue(source.fallback)
        gatt_start.assert_awaited_once()

    async def test_gatt_failure_is_terminal(self):
        source = chromecast_hid_source.HidSource(ENTITY, device=object())
        with mock.patch.object(chromecast_hid_source.HidTap, "start",
                               side_effect=TapError("hid_symbol_unavailable")):
            with mock.patch.object(chromecast_hid_source.GattHidTap, "start",
                                   new=mock.AsyncMock(side_effect=RuntimeError("cccd"))):
                with self.assertRaises(PipeError) as raised:
                    await source.start()
        self.assertEqual(str(raised.exception), "hid_gatt_unavailable")

    async def test_other_tap_failures_keep_real_reason(self):
        source = chromecast_hid_source.HidSource(ENTITY, device=object())
        with mock.patch.object(chromecast_hid_source.HidTap, "start",
                               side_effect=TapError("hid_source_unconfirmed")):
            with self.assertRaises(PipeError) as raised:
                await source.start()
        self.assertEqual(str(raised.exception), "hid_source_unconfirmed")
        self.assertFalse(source.fallback)

    async def test_frida_permission_failure_is_not_collapsed(self):
        class PermissionDeniedError(RuntimeError):
            pass

        source = chromecast_hid_source.HidSource(ENTITY, device=object())
        with mock.patch.object(chromecast_hid_source.HidTap, "start",
                               side_effect=PermissionDeniedError("denied")):
            with mock.patch.object(chromecast_hid_source.GattHidTap, "start",
                                   new=mock.AsyncMock(side_effect=RuntimeError("cccd"))):
                with self.assertRaises(PipeError) as raised:
                    await source.start()
        self.assertEqual(str(raised.exception), "hid_tap_access_denied")

    async def test_permission_failure_can_still_use_gatt(self):
        class PermissionDeniedError(RuntimeError):
            pass

        source = chromecast_hid_source.HidSource(ENTITY, device=object())
        with mock.patch.object(chromecast_hid_source.HidTap, "start",
                               side_effect=PermissionDeniedError("denied")):
            with mock.patch.object(chromecast_hid_source.GattHidTap, "start",
                                   new=mock.AsyncMock()) as gatt_start:
                await source.start()
        self.assertTrue(source.fallback)
        gatt_start.assert_awaited_once()

    async def test_unknown_tap_failure_is_still_reported(self):
        source = chromecast_hid_source.HidSource(ENTITY, device=object())
        with mock.patch.object(chromecast_hid_source.HidTap, "start",
                               side_effect=RuntimeError("boom")):
            with mock.patch.object(chromecast_hid_source.GattHidTap, "start",
                                   new=mock.AsyncMock(side_effect=RuntimeError("cccd"))):
                with self.assertRaises(PipeError) as raised:
                    await source.start()
        self.assertEqual(str(raised.exception), "hid_tap_failed")


class VoiceAttemptContinuityTests(unittest.TestCase):
    """自愈重建语音对象后，attempt 必须接着上一轮递增，桌面端才会受理。"""

    CONTROL = 0x2E
    AUDIO_START = bytes((0x04, 0x03, 0x02, 0x01))

    def _press(self, **kwargs):
        sent = []
        device = mock.Mock(voice_attributes={self.CONTROL: "control"})
        with mock.patch.object(chromecast_voice_receiver.config, "config_path"), \
                mock.patch.object(chromecast_voice_receiver.config, "load_config", return_value={}):
            voice = chromecast_voice_receiver.VoiceReceiver(
                device, lambda kind, attempt, data, stamp: sent.append((kind, attempt)), **kwargs)
            voice.available = True
            voice.notification(self.CONTROL, self.AUDIO_START, 0.0)
        return [attempt for kind, attempt in sent if kind == "host_start"]

    def test_rebuilt_receiver_continues_the_attempt_sequence(self):
        self.assertEqual(self._press(first_attempt=3), [4])

    def test_fresh_receiver_still_starts_at_one(self):
        self.assertEqual(self._press(), [1])

    def test_invalid_first_attempt_is_rejected(self):
        for value in (-1, 1.0, True, None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self._press(first_attempt=value)


class DeviceCleanupToleranceTests(unittest.IsolatedAsyncioTestCase):
    async def test_disconnected_device_is_not_a_cleanup_failure(self):
        selected = SelectedDevice(ENTITY)
        selected.device = mock.Mock()  # 连接状态已不可读，等同于掉线
        selected._voice_tokens = [(mock.Mock(), 1)]
        selected._voice_subscribed = [mock.Mock()]
        await selected.close_voice()  # 不抛异常即通过

    def test_close_ignores_dead_watcher_and_device(self):
        selected = SelectedDevice(ENTITY)
        selected.watcher = mock.Mock()
        selected.watcher.stop.side_effect = RuntimeError("gone")
        selected.device = mock.Mock()
        selected.device.close.side_effect = RuntimeError("gone")
        selected.close()  # 不抛异常即通过


class DeviceRecordSelectionTests(unittest.IsolatedAsyncioTestCase):
    CONTAINER = "container-1"

    def _info(self, ident, name="Chromecast Remote", container=None):
        info = mock.Mock()
        info.id = ident
        info.name = name
        info.properties = {"System.Devices.Aep.ContainerId": container or self.CONTAINER}
        return info

    def _records(self, infos):
        key = lambda info: info.properties["System.Devices.Aep.ContainerId"]
        with mock.patch.object(remote_selection, "candidate_key", side_effect=key):
            return chromecast_device_windows._matching_records(infos, self.CONTAINER)

    def test_every_record_of_one_container_is_kept(self):
        records = self._records([
            self._info("BluetoothLE#A"),
            self._info("BluetoothLE#B"),
        ])
        self.assertEqual([ident for ident, _ in records], ["BluetoothLE#A", "BluetoothLE#B"])

    def test_duplicate_record_ids_and_other_containers_are_dropped(self):
        records = self._records([
            self._info("BluetoothLE#A"),
            self._info("BluetoothLE#A"),
            self._info("BluetoothLE#Z", container="container-2"),
        ])
        self.assertEqual([ident for ident, _ in records], ["BluetoothLE#A"])

    def test_ble_records_win_over_classic_records(self):
        candidates = chromecast_device_windows._candidate_records([
            ("BTHENUM#Classic", self._info("BTHENUM#Classic")),
            ("BluetoothLE#A", self._info("BluetoothLE#A")),
        ])
        self.assertEqual([ident for ident, _ in candidates], ["BluetoothLE#A"])

    def test_wrong_named_record_does_not_hide_unnamed_record(self):
        candidates = chromecast_device_windows._candidate_records([
            ("BluetoothLE#A", self._info("BluetoothLE#A", name="Other Device")),
            ("BluetoothLE#B", self._info("BluetoothLE#B", name="")),
        ])
        self.assertEqual([ident for ident, _ in candidates], ["BluetoothLE#B"])

    def test_all_wrong_names_are_still_rejected(self):
        candidates = chromecast_device_windows._candidate_records([
            ("BluetoothLE#A", self._info("BluetoothLE#A", name="Other Device")),
        ])
        self.assertEqual(candidates, [])

    def test_google_tv_remote_broadcast_name_is_accepted(self):
        candidates = chromecast_device_windows._candidate_records([
            ("BluetoothLE#A", self._info("BluetoothLE#A", name="Google TV Remote")),
        ])
        self.assertEqual([ident for ident, _ in candidates], ["BluetoothLE#A"])

    async def test_open_first_skips_unusable_records(self):
        def device(device_id):
            item = mock.Mock()
            item.device_id = device_id
            return item

        mismatched = device("BluetoothLE#Unexpected")
        matched = device("BluetoothLE#C")
        open_device = mock.AsyncMock(side_effect=[
            OSError("gone"),
            None,
            mismatched,
            matched,
        ])
        ident, opened = await chromecast_device_windows._open_first([
            ("BluetoothLE#A", self._info("BluetoothLE#A")),
            ("BluetoothLE#B", self._info("BluetoothLE#B")),
            ("BluetoothLE#Other", self._info("BluetoothLE#Other")),
            ("BluetoothLE#C", self._info("BluetoothLE#C")),
        ], open_device)
        self.assertEqual(ident, "BluetoothLE#C")
        self.assertIs(opened, matched)
        mismatched.close.assert_called_once()

    async def test_open_first_reports_failure_without_a_matching_device(self):
        open_device = mock.AsyncMock(side_effect=[None, OSError("gone")])
        ident, opened = await chromecast_device_windows._open_first([
            ("BluetoothLE#A", self._info("BluetoothLE#A")),
            ("BluetoothLE#B", self._info("BluetoothLE#B")),
        ], open_device)
        self.assertIsNone(ident)
        self.assertIsNone(opened)


if __name__ == "__main__":
    unittest.main()
