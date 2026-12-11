"""Tests the pure display<->action/save-model helper functions in
settings_ui.py without constructing any real Tk widget or window - see
XRBM-014 review RETRY P1 #7/#8 boundary ("不启动 Tk 或任何可见窗口"). Every
function under test here takes and returns plain data (strings, dicts,
dataclasses); none of it touches ``tkinter.Tk``/``Toplevel``/mainloop.
"""

import unittest
import tempfile
from pathlib import Path

from motedeck import audio_output, bridge_launcher, config, device_catalog, hotkey, key_mapping, logging_setup, settings_ui, single_instance
from motedeck.settings_ui import (
    LAUNCH_ALREADY_RUNNING_TEXT,
    LAUNCH_NOT_STARTED_TEXT,
    LAUNCH_STATUS_UNKNOWN_TEXT,
    SettingsValidationError,
    _REMOVED_VOICE_DISPLAY,
    _VOICE_DISPLAY,
    _VOICE_HOLD_DISPLAY,
    _action_to_display,
    _display_to_action,
    _endpoint_display,
    _parse_endpoint_display,
    build_save_model,
    default_display_state,
    describe_launch_result,
    describe_log_open_result,
    normalize_mapping_hotkey_text,
)


class DisplayRoundTripTests(unittest.TestCase):
    def test_disabled_action_round_trips(self):
        action = key_mapping.ButtonAction(key_mapping.ActionKind.DISABLED)
        self.assertEqual(_action_to_display(action), "禁用")
        self.assertEqual(_display_to_action("禁用").kind, key_mapping.ActionKind.DISABLED)

    def test_key_combo_round_trips(self):
        action = key_mapping.ButtonAction(
            key_mapping.ActionKind.KEY_COMBO, ("ctrl", "shift", "p")
        )
        display = _action_to_display(action)
        restored = _display_to_action(display)
        self.assertEqual(restored.kind, key_mapping.ActionKind.KEY_COMBO)
        self.assertEqual(restored.keys, ("ctrl", "shift", "p"))

    def test_reference_action_labels_round_trip_to_windows_chords(self):
        expected = {
            "Escape": key_mapping.ActionKind.ESCAPE,
            "回车": key_mapping.ActionKind.RETURN,
            "退格": key_mapping.ActionKind.DELETE_BACKWARD,
            "方向上": key_mapping.ActionKind.ARROW_UP,
            "方向下": key_mapping.ActionKind.ARROW_DOWN,
            "方向左": key_mapping.ActionKind.ARROW_LEFT,
            "方向右": key_mapping.ActionKind.ARROW_RIGHT,
            "显示桌面": key_mapping.ActionKind.SHOW_DESKTOP,
            "右键菜单": key_mapping.ActionKind.CONTEXT_MENU,
            "应用切换": key_mapping.ActionKind.APP_SWITCHER,
            "鼠标左键单击": key_mapping.ActionKind.MOUSE_LEFT_CLICK,
            "鼠标右键单击": key_mapping.ActionKind.MOUSE_RIGHT_CLICK,
            "鼠标中键单击": key_mapping.ActionKind.MOUSE_MIDDLE_CLICK,
            "鼠标 X1 单击": key_mapping.ActionKind.MOUSE_X1_CLICK,
            "鼠标 X2 单击": key_mapping.ActionKind.MOUSE_X2_CLICK,
            "语音模式切换": key_mapping.ActionKind.VOICE_MODE_CYCLE,
            "元素导航开关": key_mapping.ActionKind.ELEMENT_NAVIGATION_TOGGLE,
        }
        for label, action_kind in expected.items():
            restored = _display_to_action(label)
            self.assertEqual(restored.kind, action_kind, label)
            self.assertEqual(restored.keys, (), label)
            self.assertEqual(_action_to_display(restored), label)

    def test_legacy_reference_labels_remain_accepted_but_render_current_names(self):
        expected = {
            "Return": (key_mapping.ActionKind.RETURN, "回车"),
            "Delete（退格）": (key_mapping.ActionKind.DELETE_BACKWARD, "退格"),
            "上下文菜单": (key_mapping.ActionKind.CONTEXT_MENU, "右键菜单"),
        }
        for legacy_label, (action_kind, current_label) in expected.items():
            restored = _display_to_action(legacy_label)
            self.assertEqual(restored.kind, action_kind, legacy_label)
            self.assertEqual(_action_to_display(restored), current_label)

    def test_action_groups_flatten_to_real_options_without_separator_items(self):
        flattened = tuple(
            option
            for _group_title, group_options in settings_ui.ACTION_OPTION_GROUPS
            for option in group_options
        )
        self.assertEqual(flattened, settings_ui._PRESET_KEY_COMBOS)
        self.assertEqual(
            settings_ui.ACTION_OPTION_GROUP_STARTS,
            frozenset(group_options[0] for _, group_options in settings_ui.ACTION_OPTION_GROUPS)
            | {next(iter(settings_ui.LONG_PRESS_ACTION_LABELS.values()))},
        )
        for label in settings_ui.LONG_PRESS_ACTION_LABELS.values():
            self.assertNotIn(label, flattened)
            self.assertEqual(settings_ui.ACTION_OPTION_GROUP_BY_LABEL[label], "鼠标长按")
        self.assertNotIn("lctrl+win", flattened)
        self.assertNotIn("ralt", flattened)
        self.assertNotIn("ralt+space", flattened)
        self.assertNotIn("打开 Codex", flattened)
        self.assertNotIn("打开 Claude", flattened)
        self.assertIn("启动应用", flattened)
        self.assertIn("关闭应用", flattened)
        mouse_group = dict(settings_ui.ACTION_OPTION_GROUPS)["鼠标操作"]
        self.assertEqual(
            mouse_group[:6],
            (
                "元素导航开关",
                "鼠标左键单击",
                "鼠标右键单击",
                "鼠标中键单击",
                "鼠标 X1 单击",
                "鼠标 X2 单击",
            ),
        )

    def test_old_wheel_actions_display_as_page_keys(self):
        for old_kind, label in (
            (key_mapping.ActionKind.MOUSE_WHEEL_UP, "PageUp"),
            (key_mapping.ActionKind.MOUSE_WHEEL_DOWN, "PageDown"),
        ):
            self.assertEqual(_action_to_display(key_mapping.ButtonAction(old_kind)), label)
            self.assertEqual(
                _display_to_action(label),
                key_mapping.ButtonAction(key_mapping.ActionKind.KEY_COMBO, (label.lower(),)),
            )

    def test_legacy_alt_escape_app_switch_is_displayed_as_reference_action(self):
        action = key_mapping.ButtonAction(
            key_mapping.ActionKind.KEY_COMBO, ("alt", "esc")
        )
        self.assertEqual(_action_to_display(action), "应用切换")

    def test_reference_open_app_labels_round_trip_to_semantic_actions(self):
        expected = {
            "打开MoteDeck": key_mapping.ActionKind.OPEN_REMOTE_MIC,
            "打开 Codex": key_mapping.ActionKind.OPEN_CODEX,
            "打开 Claude": key_mapping.ActionKind.OPEN_CLAUDE,
            "打开 cmux 终端": key_mapping.ActionKind.OPEN_CMUX,
            "打开 Chrome": key_mapping.ActionKind.OPEN_CHROME,
        }
        for label, action_kind in expected.items():
            restored = _display_to_action(label)
            self.assertEqual(restored.kind, action_kind, label)
            self.assertEqual(_action_to_display(restored), label)

    def test_modifier_only_combo_round_trips_through_button_mapping(self):
        restored = _display_to_action("ctrl+shift")
        self.assertEqual(restored.kind, key_mapping.ActionKind.KEY_COMBO)
        self.assertEqual(restored.keys, ("ctrl", "shift"))

    def test_volume_up_round_trips(self):
        action = key_mapping.ButtonAction(key_mapping.ActionKind.SYSTEM_VOLUME_UP)
        restored = _display_to_action(_action_to_display(action))
        self.assertEqual(restored.kind, key_mapping.ActionKind.SYSTEM_VOLUME_UP)

    def test_volume_down_round_trips(self):
        action = key_mapping.ButtonAction(key_mapping.ActionKind.SYSTEM_VOLUME_DOWN)
        restored = _display_to_action(_action_to_display(action))
        self.assertEqual(restored.kind, key_mapping.ActionKind.SYSTEM_VOLUME_DOWN)

    def test_legacy_voice_action_displays_an_explicit_disabled_notice(self):
        action = key_mapping.ButtonAction(key_mapping.ActionKind.VOICE)
        display = _action_to_display(action)
        self.assertEqual(display, _REMOVED_VOICE_DISPLAY)

    def test_legacy_voice_display_is_not_a_selectable_action(self):
        action = key_mapping.ButtonAction(key_mapping.ActionKind.VOICE)
        display = _action_to_display(action)
        self.assertEqual(display, _REMOVED_VOICE_DISPLAY)
        with self.assertRaises(hotkey.HotkeyParseError):
            _display_to_action(display)

    def test_hold_voice_round_trips_and_toggle_displays_as_removed(self):
        action = _display_to_action(_VOICE_HOLD_DISPLAY)
        self.assertEqual(action.kind, key_mapping.ActionKind.VOICE_HOLD)
        self.assertEqual(_action_to_display(action), _VOICE_HOLD_DISPLAY)
        legacy_toggle = key_mapping.ButtonAction(key_mapping.ActionKind.VOICE_TOGGLE)
        self.assertEqual(_action_to_display(legacy_toggle), _REMOVED_VOICE_DISPLAY)

    def test_removed_toggle_label_is_not_accepted_as_a_new_action(self):
        with self.assertRaises(hotkey.HotkeyParseError):
            _display_to_action("开关型语音")

    def test_unknown_key_is_rejected_before_it_can_break_runtime_input(self):
        with self.assertRaises(hotkey.HotkeyParseError):
            _display_to_action("ctrl+not_a_real_key")

    def test_editor_action_validation_accepts_every_supported_input_kind(self):
        valid_values = (
            ("power", "single_click", "Escape"),
            ("power", "single_click", "ctrl+shift+p"),
            ("power", "single_click", "quicker:runaction:pin-window"),
            ("power", "single_click", ""),
            ("power", "double_click", "未设置"),
            ("mic", "single_click", _VOICE_HOLD_DISPLAY),
        )
        for button_id, trigger, text in valid_values:
            with self.subTest(button_id=button_id, trigger=trigger, text=text):
                self.assertEqual(
                    settings_ui.button_action_validation_message(
                        button_id,
                        trigger,
                        text,
                    ),
                    "",
                )

    def test_editor_action_validation_uses_direct_chinese_errors(self):
        self.assertEqual(
            settings_ui.button_action_validation_message(
                "back",
                "single_click",
                "not_a_key",
            ),
            "单击：不认识按键“not_a_key”，请检查键名或使用按键录入。",
        )
        self.assertEqual(
            settings_ui.button_action_validation_message(
                "up",
                "single_click",
                _VOICE_HOLD_DISPLAY,
            ),
            "",
        )
        self.assertEqual(
            settings_ui.button_action_validation_message(
                "mic",
                "double_click",
                _VOICE_HOLD_DISPLAY,
            ),
            "双击：语音动作只能用于主映射，请选择普通动作或快捷键",
        )

    def test_mapping_hotkey_manual_text_accepts_win_and_chinese_arrow_aliases(self):
        expected = {
            "Win+L": "win+l",
            "win": "lwin",
            "Windows键": "lwin",
            "Lctrl+Win+左箭头": "win+lctrl+left",
            "Rctrl＋右Win＋右方向键": "rctrl+rwin+right",
        }
        for source, normalized in expected.items():
            with self.subTest(source=source):
                self.assertEqual(
                    normalize_mapping_hotkey_text(source),
                    normalized,
                )
                action = _display_to_action(source)
                self.assertEqual(action.kind, key_mapping.ActionKind.KEY_COMBO)
                self.assertEqual(action.keys, tuple(normalized.split("+")))

    def test_mapping_hotkey_manual_text_rejects_windows_secure_attention(self):
        for source in ("Ctrl+Alt+Delete", "左控制键+右Alt+删除键"):
            with self.subTest(source=source):
                with self.assertRaisesRegex(
                    hotkey.HotkeyParseError,
                    "Windows 安全按键",
                ):
                    normalize_mapping_hotkey_text(source)

    def test_voice_hotkey_parser_keeps_rejecting_a_lone_generic_win_key(self):
        with self.assertRaises(hotkey.HotkeyParseError):
            hotkey.HotkeySpec.parse("win")


class EndpointDisplayTests(unittest.TestCase):
    def test_endpoint_with_host_api_round_trips(self):
        endpoint = audio_output.AudioEndpoint(name="Speakers", host_api="Windows WASAPI")
        display = _endpoint_display(endpoint)
        name, host_api = _parse_endpoint_display(display)
        self.assertEqual(name, "Speakers")
        self.assertEqual(host_api, "Windows WASAPI")

    def test_endpoint_without_host_api_round_trips_to_empty_host_api(self):
        endpoint = audio_output.AudioEndpoint(name="Speakers", host_api="")
        display = _endpoint_display(endpoint)
        name, host_api = _parse_endpoint_display(display)
        self.assertEqual(name, "Speakers")
        self.assertEqual(host_api, "")

    def test_bare_name_with_no_separator_parses_to_empty_host_api(self):
        name, host_api = _parse_endpoint_display("Just A Name")
        self.assertEqual(name, "Just A Name")
        self.assertEqual(host_api, "")

    def test_empty_string_parses_to_empty_name_and_host_api(self):
        name, host_api = _parse_endpoint_display("")
        self.assertEqual(name, "")
        self.assertEqual(host_api, "")


class BuildSaveModelTests(unittest.TestCase):
    def setUp(self):
        self.base_config = {"voice_hotkey": "ralt"}
        self.base_bindings = {"schema_version": 1, "bindings": {}}

    def test_unset_secondary_is_disabled_only_for_app_profiles(self):
        base = {"schema_version": 1, "bindings": {}, "secondary_bindings": {}}
        primary = {"up": "Ctrl+F9"}
        secondary = {"up": {"long_press": settings_ui.SECONDARY_UNCONFIGURED_DISPLAY}}
        _, app_saved = build_save_model(
            button_display_map=primary,
            secondary_display_map=secondary,
            hotkey_text="ralt",
            endpoint_display_text="",
            base_config=self.base_config,
            base_bindings=base,
            selected_device_profile=device_catalog.RC003_ID,
            secondary_unset_is_disabled=True,
        )
        self.assertEqual(
            app_saved["secondary_bindings"]["up"]["long_press"],
            {"kind": "disabled", "keys": []},
        )
        _, global_saved = build_save_model(
            button_display_map=primary,
            secondary_display_map=secondary,
            hotkey_text="ralt",
            endpoint_display_text="",
            base_config=self.base_config,
            base_bindings=base,
            selected_device_profile=device_catalog.RC003_ID,
        )
        self.assertNotIn("up", global_saved["secondary_bindings"])


    def test_untouched_legacy_keys_keep_order_for_all_gestures(self):
        modifier_vks = (0x10, 0x11, 0x12, 0x5B, 0x5C, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5)
        rejected_vks = (0x00, 0xFF, 0x01, 0x02, 0x04, 0x05, 0x06, 0xE5, 0xE7)
        key_lists = [[f"vk_{vk:02x}"] for vk in (*modifier_vks, *rejected_vks)]
        for vk in modifier_vks:
            key_lists.extend(([f"vk_{vk:02x}", "shift"], ["shift", f"vk_{vk:02x}"]))
        key_lists.append(["shift", "ctrl", "f8"])
        for profile in (device_catalog.RC003_ID,):
            for gesture in ("single_click", "double_click", "long_press"):
                for keys in key_lists:
                    original = {"kind": "key_combo", "keys": keys}
                    base = {"schema_version": 1, "bindings": {}, "secondary_bindings": {}}
                    primary = {"up": "Ctrl+F9"}
                    secondary = {}
                    if gesture == "single_click":
                        base["bindings"]["power"] = original
                    else:
                        base["secondary_bindings"]["power"] = {gesture: original}
                    raw = "+".join(keys)
                    for text in (raw, settings_ui.format_action_text(raw)):
                        with self.subTest(profile=profile, gesture=gesture, text=text):
                            if gesture == "single_click":
                                primary["power"] = text
                            else:
                                secondary["power"] = {gesture: text}
                            _, saved = build_save_model(
                                button_display_map=primary,
                                secondary_display_map=secondary,
                                hotkey_text="ralt", 
                                endpoint_display_text="", base_config=self.base_config,
                                base_bindings=base, selected_device_profile=profile,
                            )
                            actual = key_mapping.button_action_for(saved, "power", key_mapping.ButtonTrigger(gesture))
                            self.assertEqual(actual.keys, tuple(keys))
                            self.assertEqual(saved["bindings"]["up"]["keys"], ["ctrl", "f9"])
                            self.assertEqual(settings_ui.button_action_validation_message(
                                "power", gesture, text, base_bindings=base), "")

    def test_legacy_exception_is_bound_to_the_same_button_and_gesture(self):
        base = {"bindings": {"power": {"kind": "key_combo", "keys": ["vk_00"]}}}
        for button, gesture, text in (
            ("up", "single_click", "vk_00"), ("power", "double_click", "vk_00"),
            ("power", "single_click", "vk_ff"), ("power", "single_click", "ctrl+vk_00"),
        ):
            with self.subTest(button=button, gesture=gesture, text=text):
                self.assertTrue(settings_ui.button_action_validation_message(
                    button, gesture, text, base_bindings=base))

    def test_default_mic_mapping_saves_without_raising(self):
        # Direct regression test for the P1 #7 bug via the actual save path
        # a user hits when they change nothing (or click "restore defaults").
        new_config, new_bindings = build_save_model(
            button_display_map={"mic": _VOICE_HOLD_DISPLAY, "power": "escape"},
            hotkey_text="ralt",
            endpoint_display_text="",
            base_config=self.base_config,
            base_bindings=self.base_bindings,
        )
        self.assertEqual(new_bindings["bindings"]["mic"]["kind"], "voice_hold")
        self.assertEqual(new_bindings["bindings"]["power"]["kind"], "key_combo")

    def test_save_model_removes_the_retired_release_finish_setting(self):
        self.base_config["voice_release_finish_tap_enabled"] = True

        new_config, _ = build_save_model(
            button_display_map={"mic": _VOICE_HOLD_DISPLAY},
            hotkey_text="ralt",
            endpoint_display_text="",
            base_config=self.base_config,
            base_bindings=self.base_bindings,
        )

        self.assertNotIn("voice_release_finish_tap_enabled", new_config)

    def test_mic_can_be_saved_as_an_ordinary_action(self):
        new_config, new_bindings = build_save_model(
            button_display_map={"mic": "escape", "power": "escape"},
            hotkey_text="win+h",
            endpoint_display_text="",
            base_config=self.base_config,
            base_bindings=self.base_bindings,
        )
        self.assertEqual(
            new_bindings["bindings"]["mic"],
            {"kind": "key_combo", "keys": ["escape"]},
        )

    def test_other_button_can_save_voice_mode_cycle_on_every_gesture(self):
        # “语音模式切换”是普通动作，所以除了单击，双击和长按也必须能保存。
        _config, saved = build_save_model(
            button_display_map={"power": "语音模式切换"},
            secondary_display_map={
                "power": {
                    "double_click": "语音模式切换",
                    "long_press": "语音模式切换",
                }
            },
            hotkey_text="ralt",
            endpoint_display_text="",
            base_config=self.base_config,
            base_bindings=self.base_bindings,
        )
        self.assertEqual(
            saved["bindings"]["power"]["kind"], "voice_mode_cycle"
        )
        for gesture in ("double_click", "long_press"):
            self.assertEqual(
                saved["secondary_bindings"]["power"][gesture]["kind"],
                "voice_mode_cycle",
                gesture,
            )

    def test_voice_mode_cycle_accepts_winuhid_backend(self):
        # 该动作由应用自己分发，不经过注入后端，因此不能因为选了
        # WinUHid 就拒绝保存。
        settings_ui._ensure_winuhid_supports(
            "power",
            "长按",
            key_mapping.ButtonAction(key_mapping.ActionKind.VOICE_MODE_CYCLE),
            key_mapping.INJECT_MODE_WINUHID,
        )

    def test_absent_mic_mapping_is_not_synthesized(self):
        new_config, new_bindings = build_save_model(
            button_display_map={"power": "escape"},
            hotkey_text="win+h",
            endpoint_display_text="",
            base_config=self.base_config,
            base_bindings=self.base_bindings,
        )
        self.assertNotIn("mic", new_bindings["bindings"])

    def test_per_button_inject_mode_is_stamped_onto_every_saved_action(self):
        base = {
            "schema_version": 1,
            "bindings": {"power": {"kind": "key_combo", "keys": ["escape"]}},
        }
        _config, saved = build_save_model(
            button_display_map={"power": "escape"},
            secondary_display_map={"power": {"long_press": "f5"}},
            hotkey_text="ralt",
            endpoint_display_text="",
            base_config=self.base_config,
            base_bindings=base,
            button_inject_modes={"power": "winuhid"},
        )
        self.assertEqual(saved["bindings"]["power"]["inject_mode"], "winuhid")
        self.assertEqual(
            saved["secondary_bindings"]["power"]["long_press"]["inject_mode"],
            "winuhid",
        )

    def test_voice_button_keeps_its_inject_mode_choice(self):
        # A voice slot is stored as a freshly built action; the per-button
        # backend must survive that rebuild or the editor reverts to SendInput
        # the next time the settings window is opened.
        _config, saved = build_save_model(
            button_display_map={"power": "语音二"},
            hotkey_text="ralt",
            endpoint_display_text="",
            base_config=self.base_config,
            base_bindings=self.base_bindings,
            button_inject_modes={"power": "winuhid"},
        )
        self.assertTrue(saved["bindings"]["power"]["kind"].startswith("voice"))
        self.assertEqual(saved["bindings"]["power"]["inject_mode"], "winuhid")

    def test_default_inject_mode_keeps_the_legacy_payload_unchanged(self):
        _config, saved = build_save_model(
            button_display_map={"power": "escape"},
            hotkey_text="ralt",
            endpoint_display_text="",
            base_config=self.base_config,
            base_bindings=self.base_bindings,
            button_inject_modes={"power": "sendinput"},
        )
        self.assertEqual(
            saved["bindings"]["power"],
            {"kind": "key_combo", "keys": ["escape"]},
        )
        self.assertNotIn("inject_mode", saved["bindings"]["power"])

    def test_restore_defaults_state_saves_without_raising(self):
        defaults = default_display_state()
        # A fresh install records nothing; the untouched voice slots are a valid
        # saved state and only become injectable once the user records a chord.
        new_config, new_bindings = build_save_model(
            button_display_map=defaults.button_display_map,
            hotkey_text=defaults.hotkey_text,
            endpoint_display_text="",
            base_config=self.base_config,
            base_bindings=self.base_bindings,
        )
        self.assertEqual(new_bindings["bindings"]["mic"]["kind"], "voice_hold")
        self.assertEqual(new_config["voice_hotkey"], "")

    def test_invalid_hotkey_raises_with_no_button_id(self):
        with self.assertRaises(SettingsValidationError) as ctx:
            build_save_model(
                button_display_map={},
                hotkey_text="ctrl",  # a single generic modifier is invalid
                endpoint_display_text="",
                base_config=self.base_config,
                base_bindings=self.base_bindings,
            )
        self.assertIsNone(ctx.exception.button_id)

    def test_invalid_button_mapping_raises_with_the_button_id(self):
        with self.assertRaises(SettingsValidationError) as ctx:
            build_save_model(
                button_display_map={"menu": "a+b"},  # two non-modifier keys
                hotkey_text="win+h",
                endpoint_display_text="",
                base_config=self.base_config,
                base_bindings=self.base_bindings,
            )
        self.assertEqual(ctx.exception.button_id, "menu")

    def test_invalid_key_chords_are_rejected_for_the_remote_and_all_gestures(self):
        for profile in (device_catalog.RC003_ID,):
            for gesture in ("single_click", "double_click", "long_press"):
                for text in ("Ctrl+A+A", "Ctrl+[+left_bracket", "Ctrl+vk_00", "Ctrl+numpad_left"):
                    with self.subTest(profile=profile, gesture=gesture, text=text):
                        with self.assertRaises(SettingsValidationError) as ctx:
                            build_save_model(
                                button_display_map={"power": text if gesture == "single_click" else "escape"},
                                secondary_display_map={"power": {gesture: text}} if gesture != "single_click" else {},
                                hotkey_text="ralt", 
                                endpoint_display_text="", base_config=self.base_config,
                                base_bindings=self.base_bindings, selected_device_profile=profile,
                                validate_voice_hotkeys=False,
                            )
                        self.assertEqual(ctx.exception.button_id, "power")

    def test_save_model_reuses_the_editor_action_error(self):
        expected = settings_ui.button_action_validation_message(
            "back",
            "single_click",
            "not_a_key",
        )
        with self.assertRaises(SettingsValidationError) as ctx:
            build_save_model(
                button_display_map={"back": "not_a_key"},
                hotkey_text="win+h",
                endpoint_display_text="",
                base_config=self.base_config,
                base_bindings=self.base_bindings,
            )
        self.assertEqual(ctx.exception.button_id, "back")
        self.assertEqual(ctx.exception.message, expected)

    def test_blank_button_mapping_is_left_unbound(self):
        new_config, new_bindings = build_save_model(
            button_display_map={"volume_mute": ""},
            hotkey_text="win+h",
            endpoint_display_text="",
            base_config=self.base_config,
            base_bindings=self.base_bindings,
        )
        self.assertNotIn("volume_mute", new_bindings["bindings"])

    def test_endpoint_display_text_splits_into_name_and_host_api(self):
        new_config, _ = build_save_model(
            button_display_map={},
            hotkey_text="win+h",
            endpoint_display_text="Speakers — Windows WASAPI",
            base_config=self.base_config,
            base_bindings=self.base_bindings,
        )
        self.assertEqual(new_config["output_endpoint_name"], "Speakers")
        self.assertEqual(new_config["output_endpoint_host_api"], "Windows WASAPI")
        self.assertNotIn("voice_trigger_mode", new_config)

    def test_only_the_hold_shortcut_is_saved(self):
        new_config, _ = build_save_model(
            button_display_map={"mic": _VOICE_HOLD_DISPLAY},
            hotkey_text="ignored-active-alias",
            endpoint_display_text="",
            base_config=self.base_config,
            base_bindings=self.base_bindings,
            voice_hotkeys={"toggle": "lalt+space", "hold": "ctrl+l"},
        )
        self.assertEqual(new_config["voice_hotkeys"], {"hold": "ctrl+l"})
        self.assertEqual(new_config["voice_hotkey"], "ctrl+l")

    def test_blank_inactive_voice_shortcut_is_allowed(self):
        new_config, _ = build_save_model(
            button_display_map={},
            hotkey_text="lalt+space",
            endpoint_display_text="",
            base_config=self.base_config,
            base_bindings=self.base_bindings,
            voice_hotkeys={"toggle": "lalt+space", "hold": ""},
        )
        self.assertEqual(new_config["voice_hotkeys"]["hold"], "")

    def test_blank_voice_slot_is_saved_but_stays_inert(self):
        # An unrecorded slot must not block saving; it simply persists as empty
        # and the runtime refuses to inject that chord until the user records one.
        new_config, new_bindings = build_save_model(
            button_display_map={"mic": _VOICE_HOLD_DISPLAY},
            hotkey_text="",
            endpoint_display_text="",
            base_config=self.base_config,
            base_bindings=self.base_bindings,
            voice_hotkeys={"toggle": "lalt+space", "hold": ""},
        )
        self.assertEqual(new_bindings["bindings"]["mic"]["kind"], "voice_hold")
        self.assertEqual(new_config["voice_hotkey"], "")
        self.assertEqual(new_config["voice_slot_hotkeys"]["1"], "")

    def test_blank_recorded_voice_shortcut_is_rejected(self):
        with self.assertRaises(SettingsValidationError) as ctx:
            build_save_model(
                button_display_map={"mic": _VOICE_HOLD_DISPLAY},
                hotkey_text="",
                endpoint_display_text="",
                base_config=self.base_config,
                base_bindings=self.base_bindings,
                voice_slot_hotkeys={"1": "ctrl+not_a_key"},
            )
        self.assertIsNone(ctx.exception.button_id)
        self.assertIn(_VOICE_HOLD_DISPLAY, ctx.exception.message)

    def test_mic_hold_mapping_selects_the_hold_shortcut(self):
        new_config, _ = build_save_model(
            button_display_map={"mic": _VOICE_HOLD_DISPLAY, "up": "Escape"},
            hotkey_text="ignored-active-alias",
            endpoint_display_text="",
            base_config=self.base_config,
            base_bindings=self.base_bindings,
            voice_hotkeys={"toggle": "lalt+space", "hold": "ctrl+l"},
        )
        self.assertNotIn("voice_trigger_mode", new_config)
        self.assertEqual(new_config["voice_hotkey"], "ctrl+l")

    def test_two_buttons_cannot_share_one_voice_slot(self):
        with self.assertRaises(SettingsValidationError) as ctx:
            build_save_model(
                button_display_map={
                    "mic": _VOICE_HOLD_DISPLAY,
                    "up": _VOICE_HOLD_DISPLAY,
                },
                hotkey_text="ralt+space",
                endpoint_display_text="",
                base_config=self.base_config,
                base_bindings=self.base_bindings,
            )
        self.assertEqual(ctx.exception.button_id, "up")
        self.assertIn(_VOICE_HOLD_DISPLAY, ctx.exception.message)

    def test_secondary_voice_action_is_rejected(self):
        with self.assertRaises(SettingsValidationError) as ctx:
            build_save_model(
                button_display_map={"mic": "Escape"},
                secondary_display_map={
                    "up": {"double_click": _VOICE_HOLD_DISPLAY}
                },
                hotkey_text="ralt+space",
                endpoint_display_text="",
                base_config=self.base_config,
                base_bindings=self.base_bindings,
            )
        self.assertEqual(ctx.exception.button_id, "up")
        self.assertIn("只能用于主映射", ctx.exception.message)

    def test_mic_voice_primary_preserves_inactive_explicit_secondary_action(self):
        _, new_bindings = build_save_model(
            button_display_map={"mic": _VOICE_HOLD_DISPLAY},
            secondary_display_map={
                "mic": {"double_click": "Escape", "long_press": ""}
            },
            hotkey_text="ralt+space",
            endpoint_display_text="",
            base_config=self.base_config,
            base_bindings=self.base_bindings,
        )
        self.assertEqual(
            new_bindings["secondary_bindings"]["mic"]["double_click"],
            {"kind": "escape", "keys": []},
        )

    def test_mic_voice_primary_preserves_inactive_raw_secondary_action(self):
        base_bindings = {
            "schema_version": 1,
            "bindings": {},
            "secondary_bindings": {
                "mic": {
                    "long_press": {"kind": "escape", "keys": []},
                }
            },
        }
        _, new_bindings = build_save_model(
            button_display_map={"mic": _VOICE_HOLD_DISPLAY},
            hotkey_text="ralt",
            endpoint_display_text="",
            base_config=self.base_config,
            base_bindings=base_bindings,
        )
        self.assertEqual(
            new_bindings["secondary_bindings"]["mic"]["long_press"],
            {"kind": "escape", "keys": []},
        )

    def test_mic_voice_primary_can_preserve_a_disabled_raw_secondary_action(self):
        base_bindings = {
            "schema_version": 1,
            "bindings": {},
            "secondary_bindings": {
                "mic": {
                    "long_press": {"kind": "disabled", "keys": []},
                }
            },
        }
        _, new_bindings = build_save_model(
            button_display_map={"mic": _VOICE_HOLD_DISPLAY},
            hotkey_text="ralt",
            endpoint_display_text="",
            base_config=self.base_config,
            base_bindings=base_bindings,
        )
        self.assertEqual(
            new_bindings["secondary_bindings"]["mic"]["long_press"],
            {"kind": "disabled", "keys": []},
        )

    def test_ordinary_mic_primary_can_keep_ordinary_secondary_actions(self):
        _, new_bindings = build_save_model(
            button_display_map={"mic": "Escape"},
            secondary_display_map={
                "mic": {"double_click": "Return", "long_press": ""}
            },
            hotkey_text="ralt+space",
            endpoint_display_text="",
            base_config=self.base_config,
            base_bindings=self.base_bindings,
        )
        self.assertEqual(
            new_bindings["secondary_bindings"]["mic"]["double_click"],
            {"kind": "return", "keys": []},
        )

    def test_zero_voice_buttons_are_allowed(self):
        new_config, new_bindings = build_save_model(
            button_display_map={"mic": "Escape", "up": "方向上"},
            hotkey_text="",
            endpoint_display_text="",
            base_config=self.base_config,
            base_bindings=self.base_bindings,
            voice_hotkeys={"toggle": "", "hold": ""},
        )
        self.assertEqual(new_bindings["bindings"]["mic"]["kind"], "escape")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            config.save_config(path, new_config)
            reloaded = config.load_config(path)
        self.assertEqual(reloaded["voice_hotkey"], "")
        self.assertEqual(reloaded["voice_hotkeys"], {"hold": ""})

    def test_does_not_mutate_base_dicts(self):
        base_config_copy = dict(self.base_config)
        base_bindings_copy = {"schema_version": 1, "bindings": dict(self.base_bindings["bindings"])}
        build_save_model(
            button_display_map={"power": "escape"},
            hotkey_text="win+h",
            endpoint_display_text="",
            base_config=self.base_config,
            base_bindings=self.base_bindings,
        )
        self.assertEqual(self.base_config, base_config_copy)
        self.assertEqual(self.base_bindings, base_bindings_copy)

    def test_selected_dji_profile_is_persisted_without_overwriting_rc003_bindings(self):
        new_config, new_bindings = build_save_model(
            button_display_map={"power": "escape"},
            hotkey_text="win+h",
            endpoint_display_text="",
            base_config=self.base_config,
            base_bindings=self.base_bindings,
            selected_device_profile="dji-mic-2",
        )
        self.assertEqual(new_config["selected_device_profile"], "dji-mic-2")
        self.assertEqual(new_bindings["bindings"]["power"]["keys"], ["escape"])

    def test_unknown_device_profile_falls_back_to_rc003(self):
        new_config, _ = build_save_model(
            button_display_map={},
            hotkey_text="win+h",
            endpoint_display_text="",
            base_config=self.base_config,
            base_bindings=self.base_bindings,
            selected_device_profile="invented-device",
        )
        self.assertEqual(new_config["selected_device_profile"], "xiaomi-rc003")

    def test_secondary_display_map_round_trips_double_and_long_actions(self):
        _, new_bindings = build_save_model(
            button_display_map={"power": "escape"},
            secondary_display_map={
                "power": {
                    "double_click": "f5",
                    "long_press": "系统音量 +",
                }
            },
            hotkey_text="win+h",
            endpoint_display_text="",
            base_config=self.base_config,
            base_bindings=self.base_bindings,
        )
        self.assertEqual(
            new_bindings["secondary_bindings"]["power"]["double_click"],
            {"kind": "key_combo", "keys": ["f5"]},
        )
        self.assertEqual(
            new_bindings["secondary_bindings"]["power"]["long_press"]["kind"],
            "system_volume_up",
        )

    def test_blank_secondary_action_is_not_persisted(self):
        _, new_bindings = build_save_model(
            button_display_map={"power": "escape"},
            secondary_display_map={
                "power": {"double_click": "", "long_press": "禁用"}
            },
            hotkey_text="win+h",
            endpoint_display_text="",
            base_config=self.base_config,
            base_bindings=self.base_bindings,
        )
        self.assertEqual(new_bindings["secondary_bindings"], {})

    def test_retired_combo_data_is_preserved_as_opaque_legacy_state(self):
        legacy_combo = {
            "modifier": "menu",
            "bindings": {
                "up": {
                    "kind": "quicker_uri",
                    "keys": [],
                    "uri": "quicker:runaction:pin-window?mode=toggle",
                }
            },
            "display_notes": {"up": "置顶窗口"},
        }
        self.base_bindings["combo_bindings"] = legacy_combo

        _, new_bindings = build_save_model(
            button_display_map={"power": "escape"},
            secondary_display_map={},
            hotkey_text="ralt",
            endpoint_display_text="",
            base_config=self.base_config,
            base_bindings=self.base_bindings,
        )

        self.assertEqual(new_bindings["combo_bindings"], legacy_combo)

    def test_win_shortcuts_persist_for_every_button_mapping_trigger(self):
        _, new_bindings = build_save_model(
            button_display_map={"power": "Win+L"},
            secondary_display_map={
                "power": {
                    "double_click": "Lctrl+Win+左箭头",
                    "long_press": "Lctrl+Win+右箭头",
                }
            },
            hotkey_text="ralt",
            endpoint_display_text="",
            base_config=self.base_config,
            base_bindings=self.base_bindings,
        )

        self.assertEqual(
            new_bindings["bindings"]["power"]["keys"],
            ["win", "l"],
        )
        self.assertEqual(
            new_bindings["secondary_bindings"]["power"]["double_click"]["keys"],
            ["win", "lctrl", "left"],
        )
        self.assertEqual(
            new_bindings["secondary_bindings"]["power"]["long_press"]["keys"],
            ["win", "lctrl", "right"],
        )

    def test_retired_combo_never_blocks_visible_secondary_actions(self):
        legacy_combo = {
            "modifier": "tv",
            "bindings": {
                "up": {"kind": "key_combo", "keys": ["numpad1"]}
            },
            "display_notes": {},
        }
        self.base_bindings["combo_bindings"] = legacy_combo

        _, new_bindings = build_save_model(
            button_display_map={"tv": "应用切换"},
            secondary_display_map={
                "tv": {
                    "double_click": "元素导航开关",
                    "long_press": "Return",
                }
            },
            hotkey_text="ralt",
            endpoint_display_text="",
            base_config=self.base_config,
            base_bindings=self.base_bindings,
        )

        self.assertEqual(
            new_bindings["secondary_bindings"]["tv"]["double_click"]["kind"],
            "element_navigation_toggle",
        )
        self.assertEqual(
            new_bindings["secondary_bindings"]["tv"]["long_press"]["kind"],
            "return",
        )
        self.assertEqual(new_bindings["combo_bindings"], legacy_combo)

    def test_display_notes_are_trimmed_and_kept_separate_from_actions(self):
        _, new_bindings = build_save_model(
            button_display_map={"power": "ctrl+c"},
            display_note_map={
                "power": {
                    "single_click": "  复制  ",
                    "double_click": "   ",
                    "long_press": "未命名",
                    "unknown": "忽略",
                },
                "up": {"single_click": True},
                "unknown_button": {"single_click": "忽略"},
            },
            hotkey_text="ralt",
            endpoint_display_text="",
            base_config=self.base_config,
            base_bindings=self.base_bindings,
        )

        self.assertEqual(
            new_bindings["display_notes"],
            {"power": {"single_click": "复制"}},
        )
        self.assertEqual(
            new_bindings["bindings"]["power"],
            {"kind": "key_combo", "keys": ["ctrl", "c"]},
        )

    def test_omitted_display_note_map_preserves_existing_notes(self):
        base_bindings = {
            "schema_version": 4,
            "bindings": {},
            "display_notes": {"power": {"single_click": "关机"}},
        }

        _, new_bindings = build_save_model(
            button_display_map={},
            hotkey_text="ralt",
            endpoint_display_text="",
            base_config=self.base_config,
            base_bindings=base_bindings,
        )

        self.assertEqual(new_bindings["display_notes"], base_bindings["display_notes"])


class DefaultDisplayStateTests(unittest.TestCase):
    def test_covers_every_user_facing_button(self):
        from motedeck import device_profile
        from motedeck.settings_ui import _USER_FACING_BUTTON_IDS

        state = default_display_state()
        self.assertEqual(set(state.button_display_map.keys()), _USER_FACING_BUTTON_IDS)
        # volume_mute stays a valid protocol-level id (device_profile keeps
        # it), but the RC003 has no physical mute key, so it must not appear
        # in the settings window's own button set at all (XRBM-019 review
        # round 1 P2).
        self.assertIn("volume_mute", device_profile.ALL_BUTTON_IDS)
        self.assertNotIn("volume_mute", _USER_FACING_BUTTON_IDS)

    def test_volume_mute_is_absent_from_the_default_display_map(self):
        state = default_display_state()
        self.assertNotIn("volume_mute", state.button_display_map)

    def test_hotkey_defaults_to_no_recorded_shortcut(self):
        state = default_display_state()
        # No fabricated wake shortcut: 语音一 starts empty until the user
        # records one.
        self.assertEqual(state.hotkey_text, "")

    def test_defaults_keep_only_the_hold_shortcut(self):
        state = default_display_state()
        self.assertEqual(state.voice_hotkeys, {"hold": ""})


class DescribeLaunchResultTests(unittest.TestCase):
    """XRBM-029: settings_ui's status text for each required
    stable bridge-launch states, built directly on the same
    bridge_launcher.LaunchResult values tests/test_bridge_launcher.py
    proves get produced - no Tk, no subprocess.
    """

    def test_not_started_text_is_a_fixed_constant_shown_before_any_launch(self):
        self.assertIn("未运行", LAUNCH_NOT_STARTED_TEXT)
        self.assertIn("按键和语音", LAUNCH_NOT_STARTED_TEXT)

    def test_existing_and_unknown_bridge_states_are_described_honestly(self):
        self.assertIn("已在运行", LAUNCH_ALREADY_RUNNING_TEXT)
        self.assertNotIn("已连接", LAUNCH_ALREADY_RUNNING_TEXT)
        self.assertIn("无法确认", LAUNCH_STATUS_UNKNOWN_TEXT)
        self.assertIn("勿重复启动", LAUNCH_STATUS_UNKNOWN_TEXT)

    def test_started_never_claims_rc003_is_connected(self):
        result = bridge_launcher.LaunchResult(
            outcome=bridge_launcher.LaunchOutcome.STARTED,
            command=("exe",),
            pid=123,
        )
        text = describe_launch_result(result)
        self.assertIn("123", text)
        self.assertIn("约 1 分钟", text)
        self.assertNotIn("小米蓝牙遥控器 2 Pro 已连接", text)
        self.assertNotIn("已连接", text)

    def test_already_running_mentions_the_exit_code_and_is_distinct_from_quick_exit(self):
        result = bridge_launcher.LaunchResult(
            outcome=bridge_launcher.LaunchOutcome.ALREADY_RUNNING,
            command=("exe",),
            exit_code=single_instance.DUPLICATE_INSTANCE_EXIT_CODE,
        )
        already_running_text = describe_launch_result(result)
        self.assertIn(str(single_instance.DUPLICATE_INSTANCE_EXIT_CODE), already_running_text)

        quick_exit_result = bridge_launcher.LaunchResult(
            outcome=bridge_launcher.LaunchOutcome.QUICK_EXIT,
            command=("exe",),
            exit_code=1,
        )
        quick_exit_text = describe_launch_result(quick_exit_result)
        self.assertNotEqual(already_running_text, quick_exit_text)

    def test_quick_exit_preserves_the_real_exit_code_and_points_at_the_log(self):
        result = bridge_launcher.LaunchResult(
            outcome=bridge_launcher.LaunchOutcome.QUICK_EXIT,
            command=("exe",),
            exit_code=9,
        )
        text = describe_launch_result(result)
        self.assertIn("9", text)
        self.assertIn("app.log", text)

    def test_status_unknown_warns_against_restarting_the_created_process(self):
        result = bridge_launcher.LaunchResult(
            outcome=bridge_launcher.LaunchOutcome.STATUS_UNKNOWN,
            command=("exe",),
            pid=456,
            error="OSError",
        )
        text = describe_launch_result(result)
        self.assertIn("456", text)
        self.assertIn("勿重复启动", text)
        self.assertIn("app.log", text)

    def test_launch_failed_surfaces_the_error_and_points_at_the_log(self):
        result = bridge_launcher.LaunchResult(
            outcome=bridge_launcher.LaunchOutcome.LAUNCH_FAILED,
            command=("exe",),
            error="[WinError 2] The system cannot find the file specified",
        )
        text = describe_launch_result(result)
        self.assertIn("WinError 2", text)
        self.assertIn("app.log", text)


class DescribeLogOpenResultTests(unittest.TestCase):
    def test_opened_ready_mentions_the_directory(self):
        directory = Path("/tmp/example/logs")
        location = logging_setup.LogLocation(
            status=logging_setup.LogLocationStatus.READY,
            directory=directory,
            file_path=directory / "app.log",
        )
        result = logging_setup.LogOpenResult(
            outcome=logging_setup.LogOpenOutcome.OPENED, location=location
        )
        text = describe_log_open_result(result)
        self.assertIn(str(directory), text)

    def test_opened_but_file_missing_gives_an_honest_note_not_an_error(self):
        directory = Path("/tmp/example/logs")
        location = logging_setup.LogLocation(
            status=logging_setup.LogLocationStatus.FILE_MISSING,
            directory=directory,
            file_path=directory / "app.log",
        )
        result = logging_setup.LogOpenResult(
            outcome=logging_setup.LogOpenOutcome.OPENED, location=location
        )
        text = describe_log_open_result(result)
        self.assertIn("app.log", text)
        self.assertIn("还没有运行", text)

    def test_directory_missing_does_not_claim_a_log_exists(self):
        directory = Path("/tmp/example/logs")
        location = logging_setup.LogLocation(
            status=logging_setup.LogLocationStatus.DIRECTORY_MISSING,
            directory=directory,
            file_path=directory / "app.log",
        )
        result = logging_setup.LogOpenResult(
            outcome=logging_setup.LogOpenOutcome.DIRECTORY_MISSING, location=location
        )
        text = describe_log_open_result(result)
        self.assertIn(str(directory), text)
        self.assertIn("没有运行", text)

    def test_open_failed_surfaces_the_underlying_error(self):
        directory = Path("/tmp/example/logs")
        location = logging_setup.LogLocation(
            status=logging_setup.LogLocationStatus.READY,
            directory=directory,
            file_path=directory / "app.log",
        )
        result = logging_setup.LogOpenResult(
            outcome=logging_setup.LogOpenOutcome.OPEN_FAILED,
            location=location,
            error="no shell association available",
        )
        text = describe_log_open_result(result)
        self.assertIn("no shell association available", text)


class CompositeActionDisplayTests(unittest.TestCase):
    def test_focus_input_display_round_trip(self):
        action = key_mapping.ButtonAction(key_mapping.ActionKind.FOCUS_INPUT)
        text = _action_to_display(action)
        self.assertEqual(text, "聚焦输入框")
        self.assertTrue(settings_ui.is_focus_input_action_text(text))
        self.assertEqual(_display_to_action(text).kind, key_mapping.ActionKind.FOCUS_INPUT)

    def test_focus_point_display_round_trip(self):
        action = key_mapping.ButtonAction(
            key_mapping.ActionKind.FOCUS_INPUT,
            focus_mode=key_mapping.FOCUS_MODE_POINT,
            focus_point=(0.32, 0.78),
        )
        text = _action_to_display(action)
        self.assertIn("记录位置", text)
        restored = _display_to_action(text)
        self.assertEqual(restored.kind, key_mapping.ActionKind.FOCUS_INPUT)
        self.assertEqual(restored.focus_mode, key_mapping.FOCUS_MODE_POINT)
        self.assertAlmostEqual(restored.focus_point[0], 0.32)
        self.assertAlmostEqual(restored.focus_point[1], 0.78)

    def test_composite_with_focus_step_round_trip(self):
        focus = key_mapping.ButtonAction(
            key_mapping.ActionKind.FOCUS_INPUT,
            focus_mode=key_mapping.FOCUS_MODE_POINT,
            focus_point=(0.3, 0.8),
        )
        action = key_mapping.ButtonAction(
            key_mapping.ActionKind.COMPOSITE, steps=(focus,)
        )
        text = _action_to_display(action)
        self.assertEqual(_display_to_action(text), action)

    def test_close_application_round_trips_both_modes(self):
        specified = key_mapping.ButtonAction(
            key_mapping.ActionKind.CLOSE_APPLICATION,
            target="chrome.exe",
            close_mode=key_mapping.CLOSE_MODE_SPECIFIED,
        )
        text = _action_to_display(specified)
        self.assertEqual(text, "关闭指定应用：chrome.exe")
        self.assertEqual(_display_to_action(text), specified)

        current = key_mapping.ButtonAction(
            key_mapping.ActionKind.CLOSE_APPLICATION,
            close_mode=key_mapping.CLOSE_MODE_CURRENT,
        )
        text = _action_to_display(current)
        self.assertEqual(text, "关闭当前应用")
        self.assertEqual(_display_to_action(text), current)

    def test_close_application_choice_requires_a_mode(self):
        self.assertTrue(settings_ui.is_close_application_choice_text("关闭应用"))
        self.assertFalse(
            settings_ui.is_close_application_choice_text("关闭当前应用")
        )
        self.assertIn(
            "请先选择要关闭的应用程序",
            settings_ui.button_action_validation_message(
                "up", "single_click", "关闭应用"
            ),
        )

    def test_composite_with_close_step_round_trip(self):
        # 组合动作里可以嵌套「关闭应用」（当前 / 指定两种方式）。
        current = key_mapping.ButtonAction(
            key_mapping.ActionKind.CLOSE_APPLICATION,
            close_mode=key_mapping.CLOSE_MODE_CURRENT,
        )
        specified = key_mapping.ButtonAction(
            key_mapping.ActionKind.CLOSE_APPLICATION,
            target="notepad.exe",
            close_mode=key_mapping.CLOSE_MODE_SPECIFIED,
        )
        action = key_mapping.ButtonAction(
            key_mapping.ActionKind.COMPOSITE,
            steps=(
                key_mapping.ButtonAction(
                    key_mapping.ActionKind.OPEN_APPLICATION, target="chrome.exe"
                ),
                current,
                specified,
            ),
        )
        text = _action_to_display(action)
        self.assertIn("关闭当前应用", text)
        self.assertEqual(_display_to_action(text), action)
        self.assertIn(
            "close_application",
            [kind for kind, _, _ in settings_ui.composite_step_catalog()],
        )

    def test_composite_display_round_trip(self):
        action = key_mapping.ButtonAction(
            key_mapping.ActionKind.COMPOSITE,
            steps=(
                key_mapping.ButtonAction(
                    key_mapping.ActionKind.OPEN_APPLICATION, target="chrome.exe"
                ),
                key_mapping.ButtonAction(key_mapping.ActionKind.FOCUS_INPUT),
            ),
        )
        text = _action_to_display(action)
        self.assertTrue(settings_ui.is_composite_action_text(text))
        restored = _display_to_action(text)
        self.assertEqual(restored.kind, key_mapping.ActionKind.COMPOSITE)
        self.assertEqual(restored.steps, action.steps)

    def test_new_actions_live_in_the_other_group(self):
        self.assertEqual(
            settings_ui.ACTION_OPTION_GROUP_BY_LABEL["聚焦输入框"], "其他"
        )
        self.assertEqual(
            settings_ui.ACTION_OPTION_GROUP_BY_LABEL["组合动作"], "其他"
        )


if __name__ == "__main__":
    unittest.main()
