"""Shared shortcut ownership and deferred releases.

Device gestures stay in their device policy. Application callbacks supply status,
configuration and the existing recovery policy; this owner retains one set of
keys and release timers under the original locks.

The RC003 voice shortcut is no longer tied to any input method: a hold gesture
simply replays the shortcut the user recorded, so the only delivery path here is
the recorded key replay.  The target application may still reject injected keys,
which is what the Interception injection mode (``injection_backend``) is for.
"""
from __future__ import annotations
import threading
from dataclasses import dataclass
from typing import Callable, Optional, Tuple
from . import hotkey, injection_backend, voice_controller, win32_input, win32_keys

_VOICE_HOTKEY_RELEASE_RETRY_INITIAL_SECONDS = 0.1
_VOICE_HOTKEY_RELEASE_RETRY_MAX_SECONDS = 2.0
_VOICE_HOTKEY_BACKEND_MARKED = "marked_keybd_event"
# Injected keys never auto-repeat, so the recorded shortcut of a held voice key
# is re-sent here at the typematic rate.  The first repeat starts at the same
# 0.55 s boundary the tap/hold gesture uses, so a tap never looks like a hold.
_VOICE_HOTKEY_REPEAT_INITIAL_DELAY_SECONDS = 0.550
# Input methods such as WeType mute every other playback session while their
# voice UI is up, which silently drops our audio into the virtual cable.  The
# mute guard polls our own playback session at this rate during a hold and
# unmutes it again when something external muted it.
_VOICE_MUTE_GUARD_POLL_SECONDS = 0.05

@dataclass(frozen=True)
class ShortcutServices:
    configured_backend: Callable
    resume_tracking: Callable
    set_result: Callable
    current_state: Callable
    request_cleanup: Callable
    prepare_mute_guard: Callable


class VoiceShortcutSession:
    def __init__(self, *, hotkey_text, logger, trace, services):
        self.services = services
        self.logger = logger
        self.trace = trace
        self.lock = threading.Lock()
        self.controller = voice_controller.VoiceController()
        self.hotkey: Optional[hotkey.HotkeySpec] = (
            hotkey.HotkeySpec.parse(hotkey_text) if str(hotkey_text).strip() else None
        )
        self.pending_tokens: Optional[Tuple[str, ...]] = None
        self.active_backend: Optional[str] = None
        self.pending_backend: Optional[str] = None
        # Injection backend the pending hold was started with.  The release has
        # to use the same one, otherwise an Interception key-down would be
        # released through SendInput and stay stuck.
        self.pending_inject_mode: Optional[str] = None
        self.retry_timer: Optional[object] = None
        self.retry_token: Optional[object] = None
        self.retry_delay = (
            _VOICE_HOTKEY_RELEASE_RETRY_INITIAL_SECONDS
        )
        self.retry_stopping = False
        self.repeat_timer: Optional[object] = None
        self.repeat_token: Optional[object] = None
        self.repeat_stopping = True
        self.mute_guard = None
        self.mute_guard_timer: Optional[object] = None
        self.mute_guard_token: Optional[object] = None
        self.mute_guard_stopping = True
        # One long-lived thread per hold owns the typematic re-sends and one
        # owns the mute polling.  The old chained timers created a brand-new
        # OS thread every 30-50 ms for the whole duration of the hold.
        self.repeat_thread: Optional[threading.Thread] = None
        self.repeat_wakeup = threading.Event()
        self.mute_guard_thread: Optional[threading.Thread] = None
        self.mute_guard_wakeup = threading.Event()
        self._repeat_initial_delay = _VOICE_HOTKEY_REPEAT_INITIAL_DELAY_SECONDS
        self._mute_poll_seconds = _VOICE_MUTE_GUARD_POLL_SECONDS
        self.timer_factory = threading.Timer
        self._hold_generation = 0
        self._released_generation = -1

    def recorded_tokens(self) -> Tuple[str, ...]:
        """Tokens for the recorded shortcut, or () when the user has not set one."""

        spec = self.hotkey
        if spec is None:
            return ()
        return tuple(spec.modifiers) + (spec.key,)

    def apply(
        self,
        action: voice_controller.VoiceHostAction,
        *,
        backend_override: Optional[str] = None,
        tokens_override: Optional[Tuple[str, ...]] = None,
        cancelled=None,
        voice_slot: Optional[int] = None,
        inject_mode: Optional[str] = None,
        require_tracked_hold: bool = True,
        tap_edges: bool = False,
    ) -> bool:
        backend = backend_override or self.services.configured_backend()
        tokens = tokens_override or self.recorded_tokens()
        if action == voice_controller.VoiceHostAction.KEY_UP:
            # Stop the typematic re-sends before the release edge goes out.
            self._stop_hold_repeat_locked()
            self._stop_mute_guard_locked()
            # The release must go out on the same injection mode the press used.
            if inject_mode is None:
                inject_mode = self.pending_inject_mode
        trace_context = {
            **self.trace.current_context(),
            "action": str(action.value),
        }
        self.trace.emit(
            "voice_hotkey_requested",
            **trace_context,
            backend=str(backend),
            inject_mode=str(inject_mode),
            tokens=list(tokens),
            source="voice_controller",
        )
        try:
            if action == voice_controller.VoiceHostAction.KEY_DOWN:
                # Arm before the injection: input methods that mute other
                # playback (WeType) do so as soon as the hotkey arrives, and
                # the guard only tracks sessions that are still unmuted.
                self._prepare_mute_guard_locked()
                self._hold_generation += 1
                self.pending_tokens = tokens
                self.pending_backend = backend
                self.pending_inject_mode = inject_mode
            self.send_action(
                action,
                tokens,
                inject_mode,
                require_tracked_hold=require_tracked_hold,
                tap_edges=tap_edges,
            )
            if tap_edges:
                # A complete tap leaves nothing physically down, so no key-up
                # is owed. Keep the backend until KEY_UP so the release tap
                # uses the same injection backend (e.g. WinUHid) as the press.
                self.pending_tokens = None
                self.active_backend = None
                if action == voice_controller.VoiceHostAction.KEY_UP:
                    self.pending_backend = None
                    self.pending_inject_mode = None
            elif action == voice_controller.VoiceHostAction.KEY_DOWN:
                self.active_backend = backend
                self._start_hold_repeat_locked()
            if action == voice_controller.VoiceHostAction.KEY_DOWN:
                # The voice session lasts until the remote key is released:
                # keep watching our playback session so an input method muting
                # it mid-hold is undone again.
                self._start_mute_guard_polling_locked()
            if action == voice_controller.VoiceHostAction.KEY_UP:
                if not tap_edges:
                    self.pending_tokens = None
                    self.pending_backend = None
                    self.pending_inject_mode = None
                    self.active_backend = None
                self.services.resume_tracking()
            return True
        except win32_input.Win32InputUnavailableError:
            self._stop_hold_repeat_locked()
            self._stop_mute_guard_locked()
            if action == voice_controller.VoiceHostAction.KEY_DOWN:
                self.pending_tokens = None
                self.pending_backend = None
                self.pending_inject_mode = None
                self.active_backend = None
            self.logger.info("voice hotkey action skipped: no usable voice input backend")
            return False
        except win32_input.InputCleanupIncompleteError:
            self._stop_hold_repeat_locked()
            self._stop_mute_guard_locked()
            # The tap's own key-up could not be confirmed: the shortcut may
            # still be physically down, so keep the safety release owed.
            self.pending_tokens = tokens
            self.pending_backend = backend
            self.pending_inject_mode = inject_mode
            self.schedule_release_retry()
            self.logger.exception(
                "voice hotkey action failed and safety key-up remains pending"
            )
            return False
        except OSError as error:
            self._stop_hold_repeat_locked()
            self._stop_mute_guard_locked()
            if action == voice_controller.VoiceHostAction.KEY_DOWN:
                self.pending_tokens = None
                self.pending_backend = None
                self.pending_inject_mode = None
                self.active_backend = None
            self.logger.exception(
                "voice hotkey action failed to fully deliver: error_type=%s inject_mode=%s",
                error,
                inject_mode or "default",
            )
            return False

    @staticmethod
    def send_action(
        action: voice_controller.VoiceHostAction,
        tokens: Tuple[str, ...],
        inject_mode: Optional[str] = None,
        *,
        require_tracked_hold: bool = True,
        tap_edges: bool = False,
    ) -> None:
        backend = injection_backend.backend_for(inject_mode)
        if tap_edges:
            # 点按模式：按下和松开各重放一整次快捷键（按下+抬起成对发出），
            # 目标输入法每次看到的都是完整的一次按键，而不是跨手势按住的组合键。
            backend.key_tap(tokens)
        elif action == voice_controller.VoiceHostAction.KEY_DOWN:
            backend.key_down(tokens)
        else:
            backend.key_up(tokens)

    def _start_hold_repeat_locked(self) -> None:
        """Begin typematic re-sends for the shortcut that is currently held."""

        self._stop_hold_repeat_locked()
        if not self.pending_tokens:
            return
        # WinUHid 的键盘报告表达的是"状态"而不是"事件"：要让宿主再看到一次
        # 按键，只能先松开再按下。这一记松开会被"按住说话"当成松手，语音刚
        # 激活就结束（表现为长按后闪一下又退出）。按住说话只认按下/松开两个
        # 状态，所以这个后端不做连发。
        if (
            injection_backend.backend_for(self.pending_inject_mode).name
            == injection_backend.INJECT_MODE_WINUHID
        ):
            return
        # 右 Alt 的连发每一下都要等物理钩子确认（最长 1 秒），而这段时间
        # 一直握着会话锁，会把蓝牙 PCM 投递堵住、撑爆播放队列。修饰键按住
        # 本身不需要自动连发，直接跳过。
        if self._repeat_needs_confirmation(self.pending_tokens):
            return
        self.repeat_stopping = False
        token = object()
        self.repeat_token = token
        wakeup = threading.Event()
        self.repeat_wakeup = wakeup
        thread = threading.Thread(
            target=self._repeat_loop,
            args=(token, wakeup),
            name="voice-hotkey-repeat",
            daemon=True,
        )
        self.repeat_thread = thread
        thread.start()

    @staticmethod
    def _repeat_needs_confirmation(tokens: Tuple[str, ...]) -> bool:
        if not tokens:
            return False
        try:
            vk_codes = win32_keys.resolve_vk_codes(tokens)
        except Exception:
            return False
        return bool(vk_codes) and vk_codes[-1] == win32_keys.VK_CODES["ralt"]

    def pending_release_generation(self) -> Optional[int]:
        if self.pending_tokens is None:
            return None
        return self._hold_generation

    def release_confirmed(self, generation: int) -> bool:
        return (
            self.pending_tokens is None
            and self._released_generation == generation
        )

    def _repeat_loop(self, token: object, wakeup: threading.Event) -> None:
        if wakeup.wait(self._repeat_initial_delay):
            return
        while True:
            # Holding the session lock keeps a release edge from interleaving
            # with a repeated key-down, which would leave the key stuck down.
            with self.lock:
                if self.repeat_token is not token or self.repeat_stopping:
                    return
                tokens = self.pending_tokens
                inject_mode = self.pending_inject_mode
                if tokens is None:
                    self.repeat_stopping = True
                    return
                try:
                    injection_backend.backend_for(inject_mode).key_repeat(tokens)
                except Exception:
                    self.repeat_stopping = True
                    self.logger.exception(
                        "voice hotkey repeat failed; holding stopped"
                    )
                    return
                interval = win32_input.keyboard_repeat_interval()
            if wakeup.wait(interval):
                return

    def _stop_hold_repeat_locked(self) -> None:
        self.repeat_stopping = True
        self.repeat_token = None
        self.repeat_timer = None
        wakeup = self.repeat_wakeup
        self.repeat_wakeup = threading.Event()
        self.repeat_thread = None
        if wakeup is not None:
            wakeup.set()

    def _prepare_mute_guard_locked(self) -> None:
        """Arm the playback mute guard before the hotkey is injected.

        Input methods such as WeType mute every other playback session while
        their voice UI is up, which silently drops our audio into the virtual
        cable.  Arming has to happen before the injection because the guard
        only tracks sessions that are still unmuted at prepare time.  Any
        failure here is silent: a missing guard must never break the hotkey.
        """

        self._stop_mute_guard_locked()
        try:
            guard = self.services.prepare_mute_guard()
        except Exception:
            guard = None
            self.logger.exception("voice playback mute guard prepare failed")
        self.mute_guard = guard

    def _start_mute_guard_polling_locked(self) -> None:
        if self.mute_guard is None:
            return
        self.mute_guard_stopping = False
        token = object()
        self.mute_guard_token = token
        wakeup = threading.Event()
        self.mute_guard_wakeup = wakeup
        thread = threading.Thread(
            target=self._mute_guard_loop,
            args=(token, wakeup),
            name="voice-mute-guard",
            daemon=True,
        )
        self.mute_guard_thread = thread
        thread.start()

    def _mute_guard_loop(self, token: object, wakeup: threading.Event) -> None:
        while not wakeup.wait(self._mute_poll_seconds):
            # The COM round-trip runs without the session lock so a release
            # edge is never blocked behind an audio enumeration.
            with self.lock:
                if self.mute_guard_token is not token or self.mute_guard_stopping:
                    return
                guard = self.mute_guard
                if guard is None:
                    self.mute_guard_stopping = True
                    return
            try:
                result = guard.restore_if_muted()
            except Exception:
                with self.lock:
                    if self.mute_guard_token is token:
                        self.mute_guard_stopping = True
                self.logger.exception(
                    "voice playback mute guard polling failed"
                )
                return
            if result == "restored":
                self.logger.warning(
                    "voice playback was muted externally during the hold; restored"
                )
            with self.lock:
                if self.mute_guard_token is not token or self.mute_guard_stopping:
                    return
                if result == "session_changed":
                    # The endpoint session was rebuilt (device change): re-arm
                    # from scratch and keep polling while the hold lasts.
                    try:
                        guard = self.services.prepare_mute_guard()
                    except Exception:
                        guard = None
                        self.logger.exception(
                            "voice playback mute guard re-prepare failed"
                        )
                    self.mute_guard = guard
                    if guard is None:
                        self.mute_guard_stopping = True
                        return

    def _stop_mute_guard_locked(self) -> None:
        self.mute_guard_stopping = True
        self.mute_guard_token = None
        self.mute_guard_timer = None
        self.mute_guard = None
        wakeup = self.mute_guard_wakeup
        self.mute_guard_wakeup = threading.Event()
        self.mute_guard_thread = None
        if wakeup is not None:
            wakeup.set()

    def cancel_release_retry(
        self,
        *,
        reset_delay: bool = True,
    ) -> None:
        timer = self.retry_timer
        self.retry_timer = None
        self.retry_token = None
        if reset_delay:
            self.retry_delay = (
                _VOICE_HOTKEY_RELEASE_RETRY_INITIAL_SECONDS
            )
        if timer is not None:
            cancel = getattr(timer, "cancel", None)
            if callable(cancel):
                cancel()

    def schedule_release_retry(self) -> None:
        if (
            self.retry_stopping
            or self.pending_tokens is None
            or self.retry_timer is not None
        ):
            return
        token = object()
        try:
            timer = self.timer_factory(
                self.retry_delay,
                lambda: self._retry_release(token),
            )
            timer.daemon = True
            self.retry_token = token
            self.retry_timer = timer
            timer.start()
        except Exception:
            if self.retry_token is token:
                self.retry_token = None
                self.retry_timer = None
            self.logger.exception("voice hotkey safety-release timer failed")

    def _retry_release(self, token: object) -> None:
        with self.lock:
            if self.retry_token is not token:
                return
            self.retry_token = None
            self.retry_timer = None
            if (
                self.retry_stopping
                or self.pending_tokens is None
            ):
                return
            self.retry_delay = min(
                _VOICE_HOTKEY_RELEASE_RETRY_MAX_SECONDS,
                max(
                    _VOICE_HOTKEY_RELEASE_RETRY_INITIAL_SECONDS,
                    self.retry_delay * 2.0,
                ),
            )
            self.release_pending()

    def release_pending(self) -> bool:
        tokens = self.pending_tokens
        if tokens is None:
            return True
        self._stop_hold_repeat_locked()
        self._stop_mute_guard_locked()
        try:
            # The safety release only owes the shortcut's key-up; in tap mode
            # the press edge already sent a complete pair, so replaying the
            # pair once more is what the backend can deliver.
            self.send_action(
                voice_controller.VoiceHostAction.KEY_UP,
                tokens,
                self.pending_inject_mode,
            )
        except (win32_input.Win32InputUnavailableError, OSError):
            self.logger.exception("voice hotkey safety release failed")
            self.schedule_release_retry()
            return False
        self._released_generation = self._hold_generation
        self.pending_tokens = None
        self.pending_backend = None
        self.pending_inject_mode = None
        self.active_backend = None
        self.cancel_release_retry()
        self.logger.info("voice hotkey safety release completed")
        self.services.resume_tracking()
        return True
