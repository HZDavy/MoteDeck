"""Resolve the selected entity/radio and its narrowly scoped voice commands."""
from __future__ import annotations
import asyncio
import hashlib
import logging
import queue
import re
import threading
import time
import uuid

from . import raw_input_windows, remote_selection
from .chromecast_pipe_windows import PipeError
from .chromecast_voice import GET_CAPABILITIES

_LOGGER = logging.getLogger("motedeck")
_EXPECTED_NAMES = frozenset({"chromecast remote", "google tv remote"})

# Observed model/revision contract, NOT a default for arbitrary Chromecast
# firmware. Both PnP identity and the live nonce proof must succeed each run.
_VERIFIED_INPUT_HANDLES = {(0x18D1, 0x9450, 0x0110): 0x29}
# G9N9N 等第三方固件会以 18D1:9451 枚举，按键仍走同一套 HID 接收链路。
_GOOGLE_PNP_IDS = {(0x18D1, 0x9450), (0x18D1, 0x9451)}
# The same verified firmware exposes declaration handles through WinRT, while
# ATT notifications carry VALUE handles. These are not interchangeable. Never
# guess "+1" for an unknown layout; open() has already enforced the PnP revision.
_VERIFIED_VOICE_DECLARATIONS = (0x39, 0x3B, 0x3E)  # TX, audio, control
_VERIFIED_VOICE_VALUES = {0x3C: "audio", 0x3F: "control"}
_PNP = re.compile(r"(?:dev_vid&[0-9a-f]{2}|vid_)([0-9a-f]{4})(?:_pid&|&pid_)([0-9a-f]{4})(?:_rev&|&rev_)([0-9a-f]{4})", re.I)


def supported_path(path):
    match = _PNP.search(path)
    return bool(match and tuple(int(part, 16) for part in match.groups()[:2]) in _GOOGLE_PNP_IDS)


def input_handle(entity, *, enumerate_paths=None, resolve=None):
    enumerate_paths = enumerate_paths or raw_input_windows.enumerate_matching_device_paths
    resolve = resolve or remote_selection.raw_path_key
    matches = set()
    paths = enumerate_paths(matches=supported_path)
    if not paths:
        raise PipeError("input_interface_unavailable")
    for path in paths:
        try:
            selected = resolve(path) == entity
        except (remote_selection.SelectionError, OSError):
            continue
        if selected:
            match = _PNP.search(path)
            if match:
                matches.add(tuple(int(part, 16) for part in match.groups()))
    if not matches:
        raise PipeError("input_identity_unconfirmed")
    if len(matches) != 1 or not matches <= _VERIFIED_INPUT_HANDLES.keys():
        raise PipeError("unsupported_layout")
    return _VERIFIED_INPUT_HANDLES[matches.pop()]


def _matching_records(infos, entity):
    """Collect every AEP of the selected ContainerId.

    Some drivers expose one physical remote as several AEP records; they all
    hash to the same entity, so the record count must not be read as the
    device count.
    """
    records = []
    seen = set()
    for info in infos:
        try:
            if remote_selection.candidate_key(info) != entity:
                continue
        except remote_selection.SelectionError:
            continue
        ident = str(info.id)
        if ident not in seen:
            seen.add(ident)
            records.append((ident, info))
    return records


def _candidate_records(records):
    """Prefer BLE records (voice GATT lives there) and drop other-named ones.

    A derived record can carry an unrelated driver name; skip it instead of
    rejecting the whole physical device, but still fail when every record has
    a wrong non-empty name.
    """
    ble = [item for item in records if item[0].lower().startswith("bluetoothle#")]
    return [(ident, info) for ident, info in (ble or records)
            if (info.name or "").strip().casefold() in ("", *_EXPECTED_NAMES)]


async def _open_first(records, open_device):
    """Open candidates in order and keep the first device that really matches."""
    for ident, info in records:
        try:
            device = await open_device(info.id)
        except OSError:
            device = None
        if device is not None and device.device_id.strip().casefold() == ident.strip().casefold():
            return ident, device
        if device is not None:
            device.close()
    return None, None


class SelectedDevice:
    def __init__(self, entity):
        self.entity = entity
        self.changed = threading.Event()
        self.enumerated = threading.Event()
        self.ids = set()
        self.watcher = self.device = None
        self.device_id = ""
        # 语音单独持有一个 BluetoothLEDevice：开机时主设备对象可能是半连接状态，
        # 语音失败后换掉它重试，不能因此打断 HID 抓包用的主对象。
        self.voice_device = None
        self.tokens = []
        self.voice_service = self.voice_tx = None
        self.voice_attributes = {}
        self.input_pending = False
        self.probe_status = -1
        self._voice_events = queue.Queue(maxsize=512)
        self._voice_overflow = threading.Event()
        self._voice_tokens = []
        self._voice_subscribed = []
        self._voice_open = False

    async def _resolve_input(self):
        # The worker owns the existing 20-second startup deadline and continues
        # consuming stop/heartbeat/selection changes while this task waits.
        try:
            while True:
                if self.changed.is_set():
                    raise PipeError("radio_ambiguous")
                try:
                    return input_handle(self.entity)
                except PipeError as error:
                    if str(error) != "input_interface_unavailable":
                        raise
                    self.input_pending = True
                    await asyncio.sleep(.25)
        finally:
            self.input_pending = False

    async def open(self, *, require_input=True):
        from winrt.windows.devices.bluetooth import BluetoothAdapter, BluetoothLEDevice
        from winrt.windows.devices.enumeration import DeviceInformation
        self.watcher = DeviceInformation.create_watcher_aqs_filter(BluetoothAdapter.get_device_selector())
        def added(sender, info):
            if self.enumerated.is_set():
                self.changed.set()
            self.ids.add(info.id)
        self.tokens = [
            ("added", self.watcher.add_added(added)),
            ("removed", self.watcher.add_removed(lambda *_: self.changed.set())),
            ("stopped", self.watcher.add_stopped(lambda *_: self.changed.set())),
            ("enumeration_completed", self.watcher.add_enumeration_completed(lambda *_: self.enumerated.set())),
        ]
        self.watcher.start()
        for _ in range(160):
            if self.enumerated.is_set():
                break
            await asyncio.sleep(.05)
        if not self.enumerated.is_set() or len(self.ids) != 1 or self.changed.is_set():
            raise PipeError("radio_ambiguous")
        self.radio = hashlib.sha256(b"RemoteMic radio v1\0" + next(iter(self.ids)).encode("utf-8")).hexdigest()
        selector = BluetoothLEDevice.get_device_selector_from_pairing_state(True)
        infos = await DeviceInformation.find_all_async_aqs_filter_and_additional_properties(selector, ["System.Devices.Aep.ContainerId"])
        records = _matching_records(infos, self.entity)
        if not records:
            raise PipeError("device_not_found")
        ble_count = sum(1 for ident, _ in records if ident.lower().startswith("bluetoothle#"))
        # 日志只记条数，不记设备 id（里面含蓝牙地址）。
        _LOGGER.info("Chromecast device records: matched=%d ble=%d", len(records), ble_count)
        # 双模遥控器会被 Windows 同时枚举成经典蓝牙和 BLE 记录，部分驱动还会
        # 把同一台设备的 BLE 拆成多条；身份已由 ContainerId 唯一确认，逐条尝试打开即可。
        candidates = _candidate_records(records)
        if not candidates:
            raise PipeError("source_unconfirmed")
        if require_input:
            self.attribute = await self._resolve_input()
        ident, device = await _open_first(candidates, BluetoothLEDevice.from_id_async)
        if device is None:
            raise PipeError("device_open_failed")
        self.device = device
        self.device_id = ident
        if self.changed.is_set():
            raise PipeError("radio_ambiguous")

    async def probe(self, marker):
        from winrt.windows.devices.bluetooth import BluetoothCacheMode
        result = await self.device.get_gatt_services_for_uuid_with_cache_mode_async(marker, BluetoothCacheMode.UNCACHED)
        self.probe_status = int(result.status)
        services = list(result.services)
        for service in services:
            service.close()
        return int(result.status) == 0, len(services)

    async def _voice_ble_device(self):
        """语音专用的设备对象；每次重置语音时一起丢弃，下一次重新取。"""
        if self.voice_device is None:
            from winrt.windows.devices.bluetooth import BluetoothLEDevice
            if not self.device_id:
                raise PipeError("source_unconfirmed")
            self.voice_device = await BluetoothLEDevice.from_id_async(self.device_id)
            if self.voice_device is None:
                raise PipeError("source_unconfirmed")
        return self.voice_device

    async def open_voice(self, *, direct=False, discovery_timeout=5):
        self.voice_evidence = dict(step="service", status=-1, tx=-1, audio=-1, control=-1,
            tx_handle=-1, audio_handle=-1, control_handle=-1, service_count=-1, characteristic_count=-1, mtu=-1)
        from winrt.windows.devices.bluetooth import BluetoothCacheMode
        from winrt.windows.devices.bluetooth.genericattributeprofile import GattCharacteristicProperties, GattWriteOption
        service_id = uuid.UUID("ab5e0001-5a21-4f05-bc7d-af01f617b664")
        voice_device = await asyncio.wait_for(self._voice_ble_device(), discovery_timeout)
        result = await asyncio.wait_for(voice_device.get_gatt_services_for_uuid_with_cache_mode_async(
            service_id, BluetoothCacheMode.UNCACHED), discovery_timeout)
        services = list(result.services)
        self.voice_evidence["status"] = int(result.status)
        self.voice_evidence["service_count"] = len(services)
        if int(result.status) != 0 or len(services) != 1:
            for service in services:
                service.close()
            raise PipeError("unsupported_layout")
        self.voice_service = services[0]
        try:
            self.voice_evidence["mtu"] = int(self.voice_service.session.max_pdu_size)
        except Exception:
            pass  # Read-only diagnostic; never create or configure a session.
        self.voice_evidence.update(step="characteristics", status=-1)
        result = await asyncio.wait_for(self.voice_service.get_characteristics_with_cache_mode_async(BluetoothCacheMode.UNCACHED), discovery_timeout)
        characteristics = {str(c.uuid).lower(): c for c in result.characteristics}
        self.voice_evidence["status"] = int(result.status)
        self.voice_evidence["characteristic_count"] = len(characteristics)
        keys = [f"ab5e000{part}-5a21-4f05-bc7d-af01f617b664" for part in (2, 3, 4)]
        if int(result.status) != 0 or not all(key in characteristics for key in keys):
            raise PipeError("unsupported_layout")
        tx, audio, control = (characteristics[key] for key in keys)
        self.voice_evidence.update(tx=int(tx.characteristic_properties),
                                   audio=int(audio.characteristic_properties), control=int(control.characteristic_properties),
                                   tx_handle=int(tx.attribute_handle), audio_handle=int(audio.attribute_handle),
                                   control_handle=int(control.attribute_handle))
        handles = tuple(int(c.attribute_handle) for c in (tx, audio, control))
        if len(set(handles)) != 3 or not all(0 < handle <= 65535 for handle in handles):
            raise PipeError("unsupported_layout")
        if direct and not all(handle > int(self.voice_service.attribute_handle) for handle in handles):
            raise PipeError("unsupported_layout")
        if not direct and handles != _VERIFIED_VOICE_DECLARATIONS:
            raise PipeError("unsupported_layout")
        if direct and any(not (c.characteristic_properties & (GattCharacteristicProperties.NOTIFY
                                                              | GattCharacteristicProperties.INDICATE))
                          for c in (audio, control)):
            raise PipeError("unsupported_layout")
        self.voice_tx = tx
        properties = tx.characteristic_properties
        if properties & GattCharacteristicProperties.WRITE:
            self.voice_write_option = GattWriteOption.WRITE_WITH_RESPONSE
        elif properties & GattCharacteristicProperties.WRITE_WITHOUT_RESPONSE:
            self.voice_write_option = GattWriteOption.WRITE_WITHOUT_RESPONSE
        else:
            raise PipeError("unsupported_layout")
        self.voice_attributes = ({handles[1]: "audio", handles[2]: "control"} if direct
                                 else dict(_VERIFIED_VOICE_VALUES))
        if direct:
            from winrt.windows.devices.bluetooth.genericattributeprofile import (
                GattClientCharacteristicConfigurationDescriptorValue as CccdValue,
            )
            self._voice_open = True
            for characteristic, attribute, kind in ((audio, handles[1], "audio"),
                                                    (control, handles[2], "control")):
                self.voice_evidence["step"] = kind + "_subscription"
                self.voice_evidence["status"] = -1
                def notify(_sender, args, attribute=attribute):
                    if not self._voice_open:
                        return
                    try:
                        value = bytes(args.characteristic_value)
                        if len(value) > 512:
                            raise ValueError("oversized voice notification")
                        self._voice_events.put_nowait((attribute, value, time.monotonic()))
                    except Exception:
                        self._voice_overflow.set()

                token = characteristic.add_value_changed(notify)
                self._voice_tokens.append((characteristic, token))
                properties = characteristic.characteristic_properties
                if properties & GattCharacteristicProperties.NOTIFY:
                    mode = CccdValue.NOTIFY
                elif properties & GattCharacteristicProperties.INDICATE:
                    mode = CccdValue.INDICATE
                else:
                    raise PipeError("unsupported_layout")
                status = await asyncio.wait_for(
                    characteristic.write_client_characteristic_configuration_descriptor_async(mode), 5)
                self.voice_evidence["status"] = int(status)
                if int(status) != 0:
                    raise PipeError("voice_subscribe_failed")
                self._voice_subscribed.append(characteristic)
        self.voice_evidence["step"] = "ready"

    def poll_voice(self):
        if self._voice_overflow.is_set():
            raise PipeError("capture_lost")
        events = []
        for _ in range(128):
            try:
                events.append(self._voice_events.get_nowait())
            except queue.Empty:
                break
        return events

    async def close_voice(self):
        self._voice_open = False
        tokens, self._voice_tokens = self._voice_tokens, []
        subscribed, self._voice_subscribed = self._voice_subscribed, []
        failed = False
        # 设备已经掉线时写 CCCD 必然失败，这属于链路断开的预期结果，
        # 不能把一次正常的自动重连判成清理失败。
        connected = False
        try:
            from winrt.windows.devices.bluetooth import BluetoothConnectionStatus
            connected = (self.voice_device is not None
                         and self.voice_device.connection_status == BluetoothConnectionStatus.CONNECTED)
        except Exception:
            connected = False
        for characteristic, token in tokens:
            try:
                characteristic.remove_value_changed(token)
            except Exception:
                failed = failed or connected
        if subscribed and connected:
            from winrt.windows.devices.bluetooth.genericattributeprofile import (
                GattClientCharacteristicConfigurationDescriptorValue as CccdValue,
            )
            for characteristic in subscribed:
                try:
                    status = await asyncio.wait_for(
                        characteristic.write_client_characteristic_configuration_descriptor_async(CccdValue.NONE), 3)
                    if int(status) != 0:
                        failed = True
                except Exception:
                    failed = True
        if failed:
            raise PipeError("cleanup_failed")

    async def reset_voice(self):
        """清掉一次失败的语音发现留下的服务、订阅和设备对象，供退避重试用。

        只重置语音这一路，不动主设备对象/watcher：HID 采集（驱动钩子或 GATT
        直连）共用主对象，整体关闭它会把按键链路一起打断。开机时拿到的蓝牙
        设备对象可能是半连接状态，所以这里连语音专用对象一起换掉再试。
        """

        try:
            await self.close_voice()
        except Exception:
            pass
        service, self.voice_service = self.voice_service, None
        self.voice_tx = None
        self.voice_attributes = {}
        if service is not None:
            try:
                service.close()
            except Exception:
                pass
        device, self.voice_device = self.voice_device, None
        if device is not None:
            try:
                device.close()
            except Exception:
                pass

    async def write_voice(self, command):
        from winrt.windows.devices.bluetooth import BluetoothConnectionStatus
        from winrt.windows.storage.streams import DataWriter
        if (self.changed.is_set() or self.voice_tx is None
                or self.voice_device is None
                or self.voice_device.connection_status != BluetoothConnectionStatus.CONNECTED
                or not isinstance(command, bytes)
                or not (command == GET_CAPABILITIES or (len(command) == 2
                    and command[0] in (12, 13, 14)
                    and (command[0] != 12 or command[1] == 0)))):
            raise PipeError("invalid_voice_command")
        writer = DataWriter()
        try:
            writer.write_bytes(command)
            result = await asyncio.wait_for(self.voice_tx.write_value_with_result_and_option_async(
                writer.detach_buffer(), self.voice_write_option), 3)
            if int(result.status) != 0:
                raise PipeError("voice_write_failed")
        finally:
            writer.close()

    def close(self):
        # 设备对象可能在掉线后已经失效，逐项尽力释放，不让关闭动作反过来
        # 把一次已确认的断线升级成 cleanup_failed。
        if self.voice_service:
            self.voice_tx = None
            try:
                self.voice_service.close()
            except Exception:
                pass
            self.voice_service = None
        if self.voice_device:
            voice_device, self.voice_device = self.voice_device, None
            try:
                voice_device.close()
            except Exception:
                pass
        if self.watcher:
            watcher, self.watcher = self.watcher, None
            for name, token in self.tokens:
                try:
                    getattr(watcher, "remove_" + name)(token)
                except Exception:
                    pass
            self.tokens.clear()
            try:
                watcher.stop()
            except Exception:
                pass
        if self.device:
            device, self.device = self.device, None
            try:
                device.close()
            except Exception:
                pass
