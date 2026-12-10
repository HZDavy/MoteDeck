"""Select the HID report source for a Google receiver.

Primary path hooks the Windows driver callback (needs a known build hash or a
public PDB). When Microsoft never published symbols for that driver build, the
receiver falls back to subscribing to the HID-over-GATT Report characteristic,
which delivers the same report bytes without any private symbol.
"""
from __future__ import annotations

import asyncio

from .chromecast_hid_gatt_windows import GattHidTap
from .chromecast_hid_tap_windows import SYMBOL_REASONS, HidTap
from .chromecast_pipe_windows import PipeError

# Frida 的异常类名 -> 日志里可读的稳定原因码。0.4.2 把所有非符号失败都折叠成
# hid_capture_failed，用户只能看到一个笼统原因（Issue #95）。
_TAP_FAILURES = {
    "PermissionDeniedError": "hid_tap_access_denied",
    "ProcessNotFoundError": "hid_tap_process_gone",
    "ProcessNotRespondingError": "hid_tap_process_gone",
    "ServerNotRunningError": "hid_tap_service_unavailable",
    "FailedToStartServiceError": "hid_tap_service_unavailable",
    "TransportError": "hid_tap_transport_failed",
    "TimeoutError": "hid_tap_timeout",
}
_TAP_CODES = frozenset({"hid_source_unconfirmed"})
# 这些都值得再试 HID over GATT：主路失败可能只是注入/权限/宿主问题，
# HID Report 特征有时仍可读。
_TAP_FALLBACK = frozenset({"hid_tap_failed", "hid_tap_access_denied",
    "hid_tap_process_gone", "hid_tap_service_unavailable",
    "hid_tap_transport_failed", "hid_tap_timeout"})


def tap_failure_reason(error):
    code = str(error)
    if code in SYMBOL_REASONS or code in _TAP_CODES:
        return code
    return _TAP_FAILURES.get(type(error).__name__, "hid_tap_failed")


class HidSource:
    def __init__(self, entity, device, observation=None):
        self.entity = entity
        self.device = device
        self.observation = observation
        self.source = None
        self.fallback = False

    def _record_symbol(self, tap):
        if self.observation is not None and tap.symbol is not None:
            self.observation.symbol_probe(**tap.symbol)

    async def start(self):
        tap = HidTap(self.entity)
        try:
            await asyncio.to_thread(tap.start)
        except Exception as error:
            self._record_symbol(tap)
            reason = tap_failure_reason(error)
            if reason not in SYMBOL_REASONS and reason not in _TAP_FALLBACK:
                # 来源无法确认等安全性失败不降级，直接保留真实原因。
                raise PipeError(reason) from None
        else:
            self._record_symbol(tap)
            self.source = tap
            return
        # 主路失败：改用 HID over GATT 直连，报文与驱动内部同源。
        if self.observation is not None:
            self.observation.stage("hid_fallback_start")
        gatt = GattHidTap(self.device)
        try:
            await gatt.start()
        except Exception:
            if self.observation is not None:
                self.observation.stage("hid_fallback_failed")
            if reason in SYMBOL_REASONS:
                raise PipeError("hid_gatt_unavailable") from None
            # 主路本身就是权限/宿主/超时问题时，优先把那个可操作的原因
            # 留给日志和界面。
            raise PipeError(reason) from None
        self.fallback = True
        self.source = gatt
        if self.observation is not None:
            self.observation.stage("hid_fallback_ready")

    def poll(self):
        return [] if self.source is None else self.source.poll()

    def source_alive(self):
        return self.source is not None and self.source.source_alive()

    def close(self):
        source, self.source = self.source, None
        if source is not None:
            source.close()
