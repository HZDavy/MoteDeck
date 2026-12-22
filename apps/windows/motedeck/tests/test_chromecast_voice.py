"""谷歌遥控器 ATVV v1.0 CAPS 回包与流编号的判定。"""
import asyncio
import sys
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

from motedeck.chromecast_device_windows import SelectedDevice
from motedeck.chromecast_voice import Recording, supported_capabilities
from motedeck.chromecast_voice_receiver import VoiceReceiver


class SupportedCapabilitiesTests(unittest.TestCase):
    def test_nine_byte_reply_is_supported(self):
        self.assertTrue(supported_capabilities(bytes.fromhex("0b0100020300a00100")))

    def test_rev_0110_reply_with_trailing_byte_is_supported(self):
        # 18D1:9450 REV 0110 实测回 10 字节：前 9 字节字段合规，末尾多一个字节。
        self.assertTrue(supported_capabilities(bytes.fromhex("0b0100020300f001001a")))

    def test_trailing_byte_does_not_hide_invalid_leading_fields(self):
        for payload in (
            bytes.fromhex("0b0100020000f001001a"),  # interaction 不是 3
            bytes.fromhex("0b0100010300f001001a"),  # 不支持 16 kHz ADPCM
            bytes.fromhex("0b0001020300f001001a"),  # 版本不是 v1.0
            bytes.fromhex("0b01000203020101001a"),  # 帧长超过 512
            bytes.fromhex("0b0100020300f001"),  # 不足 9 字节
        ):
            with self.subTest(payload=payload.hex()):
                self.assertFalse(supported_capabilities(payload))


class StreamNumberTests(unittest.TestCase):
    def test_physical_stream_numbers_above_128_are_accepted(self):
        # 部分固件的流号是 8 位计数器，越过 128 后仍然合法。
        for stream in (1, 128, 129, 180, 255):
            with self.subTest(stream=stream):
                gate = Recording("hold", 120)
                gate.control(bytes((0x04, 3, 2, stream)), 1.0)
                self.assertEqual(gate.control_result, "accepted_start")
                self.assertEqual(gate.stream, (stream, 3))

    def test_high_stream_is_closed_with_the_same_byte(self):
        gate = Recording("hold", 120)
        gate.control(bytes((0x04, 3, 2, 200)), 1.0)
        effects = gate.finish(1.2, "released")
        self.assertIn(bytes((0x0d, 200)),
                      [effect.value for effect in effects if effect.kind == "device"])

    def test_tap_is_tracked_for_a_stream_above_128(self):
        receiver = SimpleNamespace(tap_started=None, gate=SimpleNamespace(state="idle"))
        VoiceReceiver._track_tap(receiver, bytes((0x04, 3, 2, 200)), 1.0)
        self.assertIsNotNone(receiver.tap_started)


class StreamCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_close_and_extend_are_written_for_a_stream_above_128(self):
        connected = object()
        written = []

        class Writer:
            def write_bytes(self, data):
                self.data = data

            def detach_buffer(self):
                return self.data

            def close(self):
                pass

        async def write(buffer, option):
            written.append(buffer)
            return SimpleNamespace(status=0)

        bluetooth = ModuleType("winrt.windows.devices.bluetooth")
        bluetooth.BluetoothConnectionStatus = SimpleNamespace(CONNECTED=connected)
        streams = ModuleType("winrt.windows.storage.streams")
        streams.DataWriter = Writer
        device = SimpleNamespace(
            changed=asyncio.Event(),
            voice_device=SimpleNamespace(connection_status=connected),
            voice_tx=SimpleNamespace(write_value_with_result_and_option_async=write),
            voice_write_option=None,
        )
        with patch.dict(sys.modules, {bluetooth.__name__: bluetooth, streams.__name__: streams}):
            await SelectedDevice.write_voice(device, bytes((0x0d, 200)))
            await SelectedDevice.write_voice(device, bytes((0x0e, 255)))
        self.assertEqual([bytes((0x0d, 200)), bytes((0x0e, 255))], written)


if __name__ == "__main__":
    unittest.main()
