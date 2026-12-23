"""Chromecast hold-to-talk voice owner.

The receiver worker decodes the remote's private voice stream and forwards
control/audio events here. This owner keeps the shared audio endpoint and the
recorded-shortcut ownership: the shortcut goes down when the remote's mic opens
and up again when the remote releases it. Nothing here is input-method
specific - no provider detection, no text submission.
"""
from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass
from typing import Callable

from .atvv_session import ATVVSession
from .chromecast_voice import TAP_MAX_SECONDS
from .voice_audio_session import VoiceAudioSession
from .voice_shortcut_session import VoiceShortcutSession
from . import bridge_runtime_status as status

# ATVV decodes mono 16 kHz PCM; 100 ms blocks keep the writer queue shallow.
_OUTPUT_BLOCK_SAMPLES = 1600

# 插件会话要等按满长按阈值才开，这段时间的 PCM 先攒着一起补发，
# 上限约一秒，避免一直按着不放时无限增长。
_PLUGIN_BUFFER_SAMPLES = 16000


@dataclass(frozen=True)
class VoiceHostServices:
    """Shared capabilities used by the Chromecast recording policy."""

    audio: VoiceAudioSession
    shortcut: VoiceShortcutSession
    settings: Callable
    logger: object
    reload_settings: Callable
    apply_pending_settings: Callable
    begin_diagnostic: Callable
    finish_diagnostic: Callable
    set_active: Callable
    set_result: Callable
    disable_forwarding: Callable
    prepare_shortcut: Callable[[], None] | None = None
    claim_detection: Callable[[], bool] | None = None
    press_delay_seconds: Callable[[], float] | None = None
    on_short_tap: Callable[[], None] | None = None
    inject_mode: Callable[[], str | None] | None = None
    tap_edges: Callable[[], bool] | None = None
    needs_shortcut: Callable[[], bool] | None = None
    begin_asr_capture: Callable[[], bool] | None = None
    forward_asr_pcm: Callable | None = None
    end_asr_capture: Callable[[], bool] | None = None
    # 插件语音键（Vokie）：长按把遥控器 PCM 直接过户给插件，不开虚拟声卡。
    # 这些回调由宿主在持有语音快捷键锁时调用，内部不再加锁。
    plugin_voice_ready: Callable[[], bool] | None = None
    begin_plugin_voice_audio: Callable[[], bool] | None = None
    forward_plugin_voice_pcm: Callable | None = None
    end_plugin_voice_audio: Callable | None = None
    mic_passthrough: Callable[[], bool] | None = None
    mic_button_event: Callable[[str, bool], None] | None = None
    set_mic_blocked: Callable[[str], None] | None = None


class VoiceHost:
    def __init__(self, services: VoiceHostServices):
        self.services = services
        self.client = None
        self.events = queue.Queue(maxsize=256)
        self.stopping = threading.Event()
        self.thread = None
        self._cleanup_lock = threading.Lock()
        self.attempt = 0
        self.state = "idle"
        self.closed = True
        self.decoder = None
        self.engaged = False
        self.diagnostic_started = False
        self.failure_result = None
        self._output_pcm = []
        self._playback_cleanup_pending = False
        self._last_stop_snapshot = None
        self._press_timer = None
        self._press_token = None
        self._press_delivered = False
        self._press_started = 0.0
        self._detection_press = False
        self._asr_capture = False
        self._passthrough = False
        self._passthrough_down_pending = False
        self._plugin_press = False
        self._plugin_started = False
        self._plugin_pcm = []
        self._plugin_pcm_samples = 0
        self._plugin_timer = None
        self._plugin_token = None

    # -- receiver-facing API -------------------------------------------------

    def start(self, client):
        self.client = client
        self.thread = threading.Thread(
            target=self._run, name="chromecast-voice-host", daemon=True
        )
        self.thread.start()

    def enqueue(self, event):
        if self.stopping.is_set():
            return
        try:
            self.events.put_nowait(dict(event))
        except queue.Full:
            self.request_stop()
            if self.client is not None:
                self.client.cancel.set()

    def request_stop(self):
        self.stopping.set()

    def stop(self):
        self.request_stop()
        if self.thread:
            self.thread.join(6)
        if self.thread and not self.thread.is_alive() and not self.closed:
            self._close_resources()
        if (self.thread and self.thread.is_alive()) or not self.closed:
            snapshot = (
                bool(self.thread and self.thread.is_alive()),
                self.closed,
                self.services.audio.writer is not None,
                self.services.audio.sink is not None,
            )
            if snapshot != self._last_stop_snapshot:
                self._last_stop_snapshot = snapshot
                self.services.logger.warning(
                    "Chromecast voice stop pending: thread_alive=%s closed=%s "
                    "writer_present=%s playback_present=%s",
                    *snapshot,
                )
            raise RuntimeError("语音清理尚未确认，暂时不能切换设备。")

    def reply(self, result):
        if self.client is not None and self.attempt:
            self.client.voice_host(self.attempt, result)

    # -- startup -------------------------------------------------------------

    def _start_host(self, attempt):
        services = self.services
        if self.state != "idle" or not self.closed or attempt <= self.attempt:
            return
        # 按下时刻：松手时用它判短按，这样"延迟发送"关闭、快捷键已经发出去
        # 的轻点也能像小米实体键一样切模式。
        self._press_started = time.monotonic()
        # Refresh before claiming the shortcut so one attempt never mixes two
        # hotkey configurations.
        services.reload_settings()
        with services.shortcut.lock:
            if self.state != "idle" or not self.closed or attempt <= self.attempt:
                return
            self.attempt, self.state = attempt, "starting"
            self.closed = False
            self.engaged = False
            self.failure_result = None
            self._output_pcm = []
            self._playback_cleanup_pending = False
            self._plugin_press = False
            self._plugin_started = False
            self._plugin_pcm = []
            self._plugin_pcm_samples = 0
            self._cancel_plugin_hold()
            if services.claim_detection is not None and services.claim_detection():
                # 按键检测进行中：这次麦克风按下只当作检测结果，既不录音，
                # 也不发送语音快捷键、不切换语音模式。
                self._detection_press = True
                self.state = "detecting"
                self.reply("ready")
                return
            if self._mic_passthrough_active():
                # 话筒键绑成了普通按键：这次按下交给按键映射执行，不开录音、
                # 不发语音快捷键。回复 ready 让遥控器保持开麦，松手时才有
                # host_stop 来抬起注入的按键；音频事件因 decoder 为空被丢弃。
                # 谷歌遥控器没有按键边沿的 AudioStarted，走不到小米链路的
                # 仲裁点，所以在这里发布"话筒键绑了普通动作"的警告。
                self._publish_mic_blocked("mic_ordinary_mapping")
                self._passthrough = True
                self._press_delivered = False
                self.engaged = False
                self._passthrough_down_pending = True
                self.state = "detecting"
                self.reply("ready")
                return
            # 走到这里说明话筒键解析成了语音动作：之前发布的"绑了普通按键"
            # 警告已过期，与小米链路 AudioStarted 仲裁点一样清掉。
            self._publish_mic_blocked("")
            if self._plugin_voice_ready():
                # 插件语音键（Vokie）：遥控器按下就已经在推 PCM，这里先收着；
                # 按满长按阈值才开插件会话并把缓冲补发过去。短按只切模式，
                # 不发任何快捷键、不开虚拟声卡。
                self._plugin_press = True
                self._plugin_started = False
                self._plugin_pcm = []
                self._plugin_pcm_samples = 0
                self._press_delivered = False
                self.engaged = False
                self.decoder = ATVVSession(
                    gain_db=float(services.settings().get("gain_db", 10.0))
                )
                self.state = "recording"
                self._arm_plugin_hold()
                self.reply("ready")
                return
            if services.prepare_shortcut is not None:
                services.prepare_shortcut()
            if self._begin_asr_capture():
                # OpenMexia 槽：遥控器按下时会自己开麦，这里只把解出来的
                # PCM 交给本机识别，不打开音频输出，也一个键都不发。
                self.decoder = ATVVSession(
                    gain_db=float(services.settings().get("gain_db", 10.0))
                )
                self._asr_capture = True
                self._press_delivered = False
                self.engaged = False
                self.state = "recording"
                self.reply("ready")
                return
            tokens = services.shortcut.recorded_tokens()
            if not tokens:
                if self._shortcut_required():
                    self._fail_voice("尚未设置语音快捷键，无法开始语音输入")
                    return
                # 插件槽和本机麦克风槽没有可重放的快捷键：这次按下只用来
                # 判定短按，松手后由 _stop_host 切模式，一个键都不发。
                self._press_delivered = False
                self.engaged = False
                self.reply("ready")
                return
            if services.shortcut.pending_tokens and not services.shortcut.release_pending():
                self._fail_voice("上一次语音快捷键的清理尚未确认")
                return
            if not services.audio.open():
                self._fail_voice(
                    "无法打开音频输出设备",
                    status.VOICE_RUNTIME_OUTPUT_OPEN_FAILED,
                )
                return
            services.audio.stats.reset()
            self.decoder = ATVVSession(
                gain_db=float(services.settings().get("gain_db", 10.0))
            )
            services.begin_diagnostic(effective_hotkey_tokens=tokens)
            self.diagnostic_started = True
            action = services.shortcut.controller.on_mic_button_pressed()
            inject_mode = self._inject_mode()
            self._press_delivered = False
            delay = self._press_delay_seconds()
            if delay > 0:
                # Same tap window as the Xiaomi mic button: releasing before it
                # injects nothing and only switches the voice mode.
                self._arm_press_delay(action, delay, inject_mode)
            elif not services.shortcut.apply(
                action,
                inject_mode=inject_mode,
                require_tracked_hold=False,
                tap_edges=self._tap_edges(),
            ):
                # This remote never brings Raw Input or the voice-key
                # physicalizer, so a tracked hold can never be established; the
                # Chromecast voice key injects the recorded shortcut untracked.
                services.shortcut.controller.cancel_pending()
                self._fail_voice("语音快捷键未能送达")
                return
            else:
                self._press_delivered = True
            self.engaged = True
            self.state = "recording"
            services.set_active(True)
            services.set_result(status.VOICE_RUNTIME_ACTIVE)
            self.reply("ready")

    def _shortcut_required(self) -> bool:
        """Whether the active voice slot has to replay a recorded shortcut."""

        callback = self.services.needs_shortcut
        if callback is None:
            return True
        try:
            return bool(callback())
        except Exception:  # noqa: BLE001 - fall back to the strict behaviour
            self.services.logger.exception(
                "Chromecast voice shortcut requirement unavailable"
            )
            return True

    def _press_delay_seconds(self) -> float:
        callback = self.services.press_delay_seconds
        if callback is None:
            return 0.0
        try:
            return max(0.0, float(callback()))
        except Exception:  # noqa: BLE001 - a bad config must not kill the press
            self.services.logger.exception(
                "Chromecast voice press delay unavailable"
            )
            return 0.0

    def _inject_mode(self) -> str | None:
        callback = self.services.inject_mode
        if callback is None:
            return None
        try:
            return callback()
        except Exception:  # noqa: BLE001 - a bad config must not kill the press
            self.services.logger.exception(
                "Chromecast voice inject mode unavailable"
            )
            return None

    def _tap_edges(self) -> bool:
        callback = self.services.tap_edges
        if callback is None:
            return False
        try:
            return bool(callback())
        except Exception:  # noqa: BLE001 - a bad config must not kill the press
            self.services.logger.exception(
                "Chromecast voice tap edges unavailable"
            )
            return False

    def _mic_passthrough_active(self) -> bool:
        """话筒键是否绑成了普通按键（非语音动作）。"""

        callback = self.services.mic_passthrough
        if callback is None:
            return False
        try:
            return bool(callback())
        except Exception:  # noqa: BLE001 - 映射查询失败不能卡住语音键
            self.services.logger.exception(
                "Chromecast mic mapping check failed"
            )
            return False

    def _passthrough_button_event(self, pressed) -> None:
        callback = self.services.mic_button_event
        if callback is None:
            return
        try:
            callback("mic", pressed)
        except Exception:  # noqa: BLE001 - 映射执行失败不能卡住语音会话
            self.services.logger.exception(
                "Chromecast mic mapping delivery failed"
            )

    def _publish_mic_blocked(self, reason: str) -> None:
        callback = self.services.set_mic_blocked
        if callback is None:
            return
        try:
            callback(reason)
        except Exception:  # noqa: BLE001 - 警告发布失败不能卡住语音会话
            self.services.logger.exception(
                "Chromecast mic blocked publish failed"
            )

    def _plugin_voice_ready(self) -> bool:
        """本机是否有一条已连上插件的语音键在等这次长按。"""

        callback = self.services.plugin_voice_ready
        if callback is None:
            return False
        try:
            return bool(callback())
        except Exception:  # noqa: BLE001 - 插件状态查询失败不能卡住语音键
            self.services.logger.exception(
                "Chromecast plugin voice availability check failed"
            )
            return False

    def _begin_plugin_voice_audio(self) -> bool:
        callback = self.services.begin_plugin_voice_audio
        if callback is None:
            return False
        try:
            return bool(callback())
        except Exception:  # noqa: BLE001 - 插件会话启动失败按失败处理
            self.services.logger.exception(
                "Chromecast plugin voice session start failed"
            )
            return False

    def _forward_plugin_pcm(self, samples) -> bool:
        callback = self.services.forward_plugin_voice_pcm
        if callback is None:
            return False
        try:
            return bool(callback(samples))
        except Exception:  # noqa: BLE001 - 插件通道中断按失败处理
            self.services.logger.exception(
                "Chromecast plugin voice PCM forward failed"
            )
            return False

    def _end_plugin_voice_audio(self, reason: str) -> None:
        callback = self.services.end_plugin_voice_audio
        if callback is None:
            return
        try:
            callback(reason)
        except Exception:  # noqa: BLE001 - 收尾失败不能卡住语音会话
            self.services.logger.exception(
                "Chromecast plugin voice session end failed"
            )

    def _begin_asr_capture(self) -> bool:
        """本机识别是否接管这次按下（OpenMexia 语音槽）。"""

        callback = self.services.begin_asr_capture
        if callback is None:
            return False
        try:
            return bool(callback())
        except Exception:  # noqa: BLE001 - 识别失败不能卡住语音键
            self.services.logger.exception(
                "Chromecast OpenMexia capture start failed"
            )
            return False

    def _forward_asr_pcm(self, samples) -> None:
        callback = self.services.forward_asr_pcm
        if callback is None:
            return
        try:
            callback(samples)
        except Exception:  # noqa: BLE001 - 识别失败不能卡住语音键
            self.services.logger.exception(
                "Chromecast OpenMexia capture failed"
            )

    def _end_asr_capture(self) -> bool:
        """松手：返回这次按下是否按满阈值、已经当作识别处理。"""

        callback = self.services.end_asr_capture
        if callback is None:
            return False
        try:
            return bool(callback())
        except Exception:  # noqa: BLE001 - 识别失败不能卡住语音键
            self.services.logger.exception(
                "Chromecast OpenMexia capture end failed"
            )
            return False

    def _arm_plugin_hold(self):
        """按满长按阈值才通知 Vokie，之前的声音先攒着。"""

        token = object()
        self._cancel_plugin_hold()
        timer = threading.Timer(TAP_MAX_SECONDS, self._deliver_plugin_hold, args=(token,))
        timer.daemon = True
        self._plugin_token = token
        self._plugin_timer = timer
        timer.start()

    def _cancel_plugin_hold(self):
        timer, self._plugin_timer = self._plugin_timer, None
        self._plugin_token = None
        if timer is not None:
            try:
                timer.cancel()
            except Exception:  # noqa: BLE001 - cancellation is best effort
                pass

    def _deliver_plugin_hold(self, token):
        """长按确认后开插件会话，并把之前攒下的 PCM 一起补发。"""

        services = self.services
        with services.shortcut.lock:
            if token is not self._plugin_token:
                return
            self._plugin_token = None
            self._plugin_timer = None
            if (
                not self._plugin_press
                or self.state != "recording"
                or self.stopping.is_set()
            ):
                return
            if not self._begin_plugin_voice_audio():
                self._plugin_pcm = []
                self._plugin_pcm_samples = 0
                self._fail_voice("插件语音会话未能启动")
                return
            self._plugin_started = True
            self.engaged = True
            buffered, self._plugin_pcm = self._plugin_pcm, []
            self._plugin_pcm_samples = 0
            for block in buffered:
                if not self._forward_plugin_pcm(block):
                    self._fail_voice("插件音频通道中断")
                    return
            services.set_active(True)
            services.set_result(status.VOICE_RUNTIME_ACTIVE)
            services.logger.info(
                "Chromecast plugin voice audio held: attempt=%s", self.attempt
            )

    def _arm_press_delay(self, action, delay, inject_mode):
        token = object()
        self._cancel_press_delay()
        timer = threading.Timer(
            delay, self._deliver_delayed_press, args=(token, action, inject_mode)
        )
        timer.daemon = True
        self._press_token = token
        self._press_timer = timer
        timer.start()

    def _cancel_press_delay(self):
        timer, self._press_timer = self._press_timer, None
        self._press_token = None
        if timer is not None:
            try:
                timer.cancel()
            except Exception:  # noqa: BLE001 - cancellation is best effort
                pass

    def _deliver_delayed_press(self, token, action, inject_mode):
        """Send the held shortcut once the tap window has passed."""

        services = self.services
        with services.shortcut.lock:
            if token is not self._press_token:
                return
            self._press_token = None
            self._press_timer = None
            if self.state != "recording" or self.stopping.is_set():
                return
            if not services.shortcut.apply(
                action,
                inject_mode=inject_mode,
                require_tracked_hold=False,
                tap_edges=self._tap_edges(),
            ):
                services.shortcut.controller.cancel_pending()
                self._fail_voice("语音快捷键未能送达")
                return
            self._press_delivered = True
            services.logger.info(
                "Chromecast voice shortcut held: attempt=%s", self.attempt
            )

    def _fail_voice(self, reason, result=status.VOICE_RUNTIME_HOST_START_FAILED):
        # Callers may hold the shortcut lock, so only record the failure here;
        # the run loop performs the actual release outside the lock.
        self.services.logger.warning("Chromecast voice failed: %s", reason)
        self.failure_result = result
        self.services.set_result(result)
        self.state = "stopping"
        self.reply("failed")

    # -- events --------------------------------------------------------------

    def _handle(self, event):
        kind, attempt = event["event"], event["attempt"]
        if kind == "available":
            self.services.logger.info(
                "Chromecast voice control availability=%s", event["data"]
            )
            return
        if kind == "host_start":
            self._start_host(attempt)
            if self._passthrough_down_pending:
                # 在 shortcut 锁外注入：普通按键映射与语音会话的锁互不嵌套。
                self._passthrough_down_pending = False
                self._passthrough_button_event(True)
            return
        if kind == "tap":
            # 上一轮会话还在收尾时遥控器的快速短按：worker 已在本地判完时长，
            # 这里直接切模式，不必等 attempt 落到 idle。
            if self._asr_capture:
                self._asr_capture = False
                if self._end_asr_capture():
                    return
            if self._plugin_press:
                # 插件语音键的快速短按：没到长按阈值就撤掉待定会话，
                # 只切模式，Vokie 完全不被惊动。
                with self.services.shortcut.lock:
                    started = self._plugin_started
                    self._plugin_press = False
                    self._plugin_started = False
                    self._plugin_pcm = []
                    self._plugin_pcm_samples = 0
                    self._cancel_plugin_hold()
                    if started:
                        self._end_plugin_voice_audio("Chromecast tap")
                if not started:
                    self._notify_short_tap()
                return
            if self._mic_passthrough_active():
                # 话筒键绑成了普通按键：短按只走按键映射，不切语音模式。
                return
            self._notify_short_tap()
            return
        if attempt != self.attempt:
            return
        if kind == "host_stop":
            self._stop_host(event.get("data", ""), from_remote_release=True)
        elif kind == "state":
            if event["data"] == "idle" and self.closed:
                self.state = "idle"
                self.decoder = None
        elif (
            kind == "control"
            and self.decoder is not None
            and self.state in ("starting", "recording")
        ):
            self.decoder.handle_control(bytes.fromhex(event["data"]))
        elif (
            kind == "audio"
            and self.decoder is not None
            and self.decoder.mic_open
            and self.state in ("starting", "recording")
        ):
            samples = self.decoder.handle_audio(bytes.fromhex(event["data"]))
            if samples:
                self._output(samples)

    def _output(self, samples):
        if self.stopping.is_set() or self.failure_result is not None:
            return
        if self._asr_capture:
            self._forward_asr_pcm(samples)
            return
        if self._plugin_press:
            if self._plugin_started:
                if not self._forward_plugin_pcm(samples):
                    self._fail_voice("插件音频通道中断")
                return
            self._plugin_pcm.append(samples)
            self._plugin_pcm_samples += len(samples)
            while (
                self._plugin_pcm_samples > _PLUGIN_BUFFER_SAMPLES
                and self._plugin_pcm
            ):
                dropped = self._plugin_pcm.pop(0)
                self._plugin_pcm_samples -= len(dropped)
            return
        if not self.engaged or self.state != "recording":
            return
        self._output_pcm.extend(samples)
        while len(self._output_pcm) >= _OUTPUT_BLOCK_SAMPLES:
            block = self._output_pcm[:_OUTPUT_BLOCK_SAMPLES]
            del self._output_pcm[:_OUTPUT_BLOCK_SAMPLES]
            if not self._submit_output(block):
                return

    def _submit_output(self, samples):
        writer = self.services.audio.writer
        if writer is not None and writer.submit(samples):
            return True
        self.failure_result = (
            self.failure_result or status.VOICE_RUNTIME_HOST_STOP_FAILED
        )
        self._playback_cleanup_pending = True
        self.reply("stop")
        self.state = "stopping"
        return False

    # -- release -------------------------------------------------------------

    def _release_shortcut(self):
        services = self.services
        action = services.shortcut.controller.reset()
        if action is not None and not services.shortcut.apply(
            action,
            inject_mode=self._inject_mode(),
            tap_edges=self._tap_edges(),
        ):
            services.shortcut.controller.restore_pending(action)
            return False
        return services.shortcut.release_pending() and not services.shortcut.controller.active

    def _finish_playback(self, reason):
        if not self._playback_cleanup_pending:
            flush = self.services.audio.flush(reason)
            if flush.error is None:
                return flush.completed
            self.failure_result = (
                self.failure_result or status.VOICE_RUNTIME_HOST_STOP_FAILED
            )
            self._playback_cleanup_pending = True
            self.services.logger.error(
                "Chromecast audio failed during %s: %s", reason, flush.error
            )
        return self._retire_playback()

    def _retire_playback(self):
        services = self.services
        if services.audio.writer is not None and not services.audio.stop_writer():
            return False
        if services.audio.sink is not None:
            try:
                services.audio.close_sink()
            except Exception:
                services.logger.exception("Chromecast audio endpoint cleanup pending")
                return False
        return True

    def _notify_short_tap(self):
        callback = self.services.on_short_tap
        if callback is None:
            return
        try:
            callback()
        except Exception:  # noqa: BLE001 - a UI toast must not break cleanup
            self.services.logger.exception("Chromecast voice mode switch failed")

    def _stop_host(self, reason="", *, from_remote_release=False):
        services = self.services
        if self.closed:
            self.reply("released")
            return True
        self.state = "stopping"
        released = False
        tapped = False
        asr_committed = False
        if self._asr_capture:
            # 识别路径自己攒了 PCM：先松手交给识别，再按是否按满阈值决定
            # 这次算长按（不切模式）还是短按（照旧切模式）。
            asr_committed = self._end_asr_capture()
            self._asr_capture = False
        with services.shortcut.lock:
            services.disable_forwarding()
            delivered = self._press_delivered
            tap_edges = self._tap_edges()
            quick_release = (
                self._press_started > 0.0
                and time.monotonic() - self._press_started <= TAP_MAX_SECONDS
            )
            detection = self._detection_press
            self._detection_press = False
            passthrough = self._passthrough
            self._passthrough = False
            plugin_press = self._plugin_press
            plugin_started = self._plugin_started
            self._cancel_press_delay()
            self._cancel_plugin_hold()
            if (
                from_remote_release
                and not detection
                and not passthrough
                and not asr_committed
                and self.failure_result is None
                and (
                    (plugin_press and not plugin_started)
                    or (not plugin_press and (not delivered or quick_release))
                )
            ):
                # Released inside the tap window: this press only switches the
                # voice mode, like the Xiaomi mic. 延迟发送关闭时快捷键已经
                # 下发过，这里照样补一次切模式（与小米实体键一致）。
                # 点按模式的按下不欠抬键，松手本身就是第二次重放：
                # 这里不能 cancel_pending()，否则松手那记点按会被吞掉。
                if plugin_press or not delivered or not tap_edges:
                    services.shortcut.controller.cancel_pending()
                tapped = True
            if plugin_press:
                self._plugin_press = False
                self._plugin_started = False
                self._plugin_pcm = []
                self._plugin_pcm_samples = 0
                if plugin_started:
                    # 插件会话是这次按下自己开的，松手要主动通知 Vokie 收尾。
                    self._end_plugin_voice_audio("Chromecast voice end")
            tail, self._output_pcm = self._output_pcm, []
            if tail and self.failure_result is None and not self.stopping.is_set():
                # A normal remote release drains the last partial block before
                # releasing its shortcut.
                self._submit_output(tail)
            audio_released = self._finish_playback("Chromecast voice end")
            released = audio_released and (
                detection or passthrough or self._release_shortcut()
            )
            services.set_active(False)
            if released:
                services.apply_pending_settings()
            else:
                services.set_result(status.VOICE_RUNTIME_HOST_STOP_FAILED)
            if released and self.diagnostic_started:
                services.finish_diagnostic(
                    "chromecast_session_closed",
                    pcm_frames=services.audio.stats.frames,
                )
                self.diagnostic_started = False
        self.closed = released
        if released:
            self.engaged = False
            self.decoder = None
        self._press_delivered = False
        self._press_started = 0.0
        if tapped:
            self._notify_short_tap()
        if passthrough:
            # 松手抬起注入的普通按键；同样在 shortcut 锁外执行。
            self._passthrough_button_event(False)
        services.logger.info(
            "Chromecast voice attempt=%s reason=%s released=%s",
            self.attempt, reason or "cleanup", released,
        )
        self.reply("released" if released else "release_failed")
        return released

    # -- loop ----------------------------------------------------------------

    def _run(self):
        try:
            while not self.stopping.is_set():
                try:
                    event = self.events.get(timeout=.02)
                except queue.Empty:
                    event = None
                if event is not None:
                    self._handle(event)
                if self.state == "stopping" and not self.closed:
                    self._stop_host()
        except Exception:
            self.services.logger.exception("Chromecast voice processing failed")
            self.reply("stop")
        finally:
            self.reply("stop")
            self._close_resources()

    def _close_resources(self):
        with self._cleanup_lock:
            session_closed = self._stop_host()
            audio_closed = self._retire_playback()
            self.closed = session_closed and audio_closed
