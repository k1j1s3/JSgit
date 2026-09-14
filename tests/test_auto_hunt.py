import importlib.util
import json
import sys
import unittest
from collections import deque
from datetime import datetime
from pathlib import Path
from unittest.mock import ANY, Mock, patch

from PIL import Image, ImageDraw


MODULE_PATH = Path(__file__).parents[1] / "tools" / "ldplayer_auto_hunt.py"
SPEC = importlib.util.spec_from_file_location("ldplayer_auto_hunt", MODULE_PATH)
BOT = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = BOT
SPEC.loader.exec_module(BOT)


class AutoHuntDetectionTest(unittest.TestCase):
    def test_red_pk_screen_does_not_block_threat_monitoring(self):
        image = Image.new("RGB", (1280, 720), (80, 15, 15))
        self.assertFalse(BOT.threat_monitoring_blocked(image))

    def test_store_screen_blocks_pvp_artwork_detection(self):
        image = Image.open(
            BOT.ROOT / "data/bot-evidence/20260911-191524-190482-emulator-5554-threat.png"
        ).convert("RGB")
        self.assertTrue(BOT.threat_monitoring_blocked(image))

    def test_zero_hp_collapse_requires_genuinely_low_prior_hp(self):
        config = json.loads(
            (BOT.ROOT / "config/auto_hunt.json").read_text(encoding="utf-8")
        )
        self.assertLessEqual(config["detection"]["zero_hp_collapse_ceiling"], 0.30)

    def test_world_boss_auto_detector_rejects_off_text_and_accepts_active_ring(self):
        off = Image.open(
            BOT.ROOT / "data/bot-evidence/20260910-210107-853577-emulator-5554-world-boss-radar-acquire.png"
        ).convert("RGB")
        active = Image.open(
            BOT.ROOT / "data/bot-evidence/20260910-210143-052483-emulator-5554-world-boss-loot-detected.png"
        ).convert("RGB")
        region = [970, 515, 1025, 580]
        self.assertFalse(BOT.is_auto_active(off, region, 10))
        self.assertTrue(BOT.is_auto_active(active, region, 10))

    def test_quest_move_confirmation_dialog_is_detected(self):
        image = Image.open(
            BOT.ROOT / "data/bot-evidence/20260910-003905-752601-emulator-5554-threat.png"
        ).convert("RGB")
        self.assertTrue(BOT.is_confirmation_dialog_open(image))

    def test_world_boss_auto_retries_only_after_multiple_inactive_samples(self):
        cfg = {
            "auto_point": [1, 2],
            "auto_region": [0, 0, 1, 1],
            "auto_enable_attempts": 2,
            "auto_verify_samples": 3,
            "auto_settle_seconds": 0,
            "auto_verify_interval_seconds": 0,
        }
        frames = [Image.new("RGB", (1, 1)) for _ in range(5)]
        with (
            patch.object(BOT, "tap", return_value=True) as tapped,
            patch.object(BOT, "screenshot", side_effect=frames),
            patch.object(BOT, "is_auto_active", side_effect=[False, False, False, False, True]),
            patch.object(BOT.time, "sleep"),
        ):
            self.assertTrue(BOT.ensure_auto_active("adb", "device", cfg, Mock()))
        self.assertEqual(2, tapped.call_count)

    def test_world_boss_auto_does_not_toggle_when_user_already_enabled_it(self):
        cfg = {"auto_point": [1, 2], "auto_region": [0, 0, 1, 1]}
        with patch.object(BOT, "tap") as tapped, patch.object(BOT, "screenshot", return_value=Image.new("RGB", (1, 1))), patch.object(BOT, "is_auto_active", return_value=True):
            self.assertTrue(BOT.ensure_auto_active("adb", "device", cfg, Mock()))
        tapped.assert_not_called()

    def test_world_boss_entry_accepts_menu_disappearance_without_zone_text(self):
        cfg = {"entry_menu_disappear_grace_seconds": 3.0}
        self.assertFalse(BOT.world_boss_entry_accepted(False, 0, 150, 2.9, cfg))
        self.assertTrue(BOT.world_boss_entry_accepted(False, 0, 150, 3.0, cfg))
        self.assertFalse(BOT.world_boss_entry_accepted(True, 999, 150, 30.0, cfg))

    def test_generic_overlay_close_is_for_verified_town_only(self):
        image = Image.new("RGB", (1, 1))
        with patch.object(BOT, "town_location_visible", return_value=False):
            self.assertFalse(BOT.generic_overlay_close_allowed(image, {}))
        with patch.object(BOT, "town_location_visible", return_value=True):
            self.assertTrue(BOT.generic_overlay_close_allowed(image, {}))

    def test_manual_control_pause_blocks_adb_taps_and_swipes(self):
        with (
            patch.object(BOT, "manual_control_active", return_value=True),
            patch.object(BOT, "SHUTDOWN_REQUEST", Mock(exists=Mock(return_value=False))),
            patch.object(BOT, "run_adb") as adb,
        ):
            BOT.tap("adb", "device", 10, 20)
            BOT.swipe("adb", "device", [1, 2], [3, 4], 120)
        adb.assert_not_called()

    def test_emergency_return_tap_bypasses_manual_pause_but_not_shutdown(self):
        with (
            patch.object(BOT, "manual_control_active", return_value=True),
            patch.object(BOT, "SHUTDOWN_REQUEST", Mock(exists=Mock(return_value=False))),
            patch.object(BOT, "run_adb") as adb,
        ):
            self.assertTrue(
                BOT.tap(
                    "adb", "device", 1232, 635, bypass_manual_control=True
                )
            )
        adb.assert_called_once()

        with (
            patch.object(BOT, "SHUTDOWN_REQUEST", Mock(exists=Mock(return_value=True))),
            patch.object(BOT, "run_adb") as adb,
        ):
            self.assertFalse(
                BOT.tap(
                    "adb", "device", 1232, 635, bypass_manual_control=True
                )
            )
        adb.assert_not_called()

    def test_shutdown_marker_blocks_adb_actions_immediately(self):
        with (
            patch.object(BOT, "SHUTDOWN_REQUEST", Mock(exists=Mock(return_value=True))),
            patch.object(BOT, "run_adb") as adb,
        ):
            BOT.tap("adb", "device", 10, 20)
            BOT.swipe("adb", "device", [1, 2], [3, 4], 120)
        adb.assert_not_called()

    def test_warehouse_watchdog_detects_verified_warehouse_ui(self):
        root = Path(__file__).parents[1]
        config = json.loads((root / "config" / "auto_hunt.json").read_text(encoding="utf-8"))
        device = BOT.resolve_device_config(config, config["devices"][0])
        image = Image.open(root / "data" / "auto-hunt" / "warehouse-interaction.png").convert("RGB")
        self.assertTrue(BOT.warehouse_overlay_visible(image, device))
        self.assertLessEqual(device["warehouse_watchdog"]["stale_timeout_seconds"], 20)

    def test_giran_shop_door_combat_zone_is_still_treated_as_town(self):
        config_path = Path(__file__).parents[1] / "config" / "auto_hunt.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        device = config["devices"][0]
        image = Image.open(
            BOT.ROOT / "data/bot-evidence/20260910-140808-100683-emulator-5554-town-idle-watchdog.png"
        ).convert("RGB")
        self.assertEqual(0, BOT.count_safe_zone_color(image, device["regions"]["zone_label"]))
        self.assertTrue(BOT.town_location_visible(image, device))

    def test_auto_watchdog_ignores_blinking_ring_frames(self):
        missing = 0
        for active in (False, False, True, False, False, True):
            missing = BOT.update_auto_inactive_frames(missing, active, True)
            self.assertLess(missing, 4)

    def test_auto_watchdog_requires_four_consecutive_missing_frames(self):
        missing = 0
        for _ in range(4):
            missing = BOT.update_auto_inactive_frames(missing, False, True)
        self.assertEqual(4, missing)

    def test_auto_banner_detects_active_combat_when_ring_animation_is_dim(self):
        config_path = Path(__file__).parents[1] / "config" / "auto_hunt.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        device = config["devices"][0]
        active = Image.open(BOT.ROOT / "data/bot-evidence/recent/emulator-5554/frame-18.jpg").convert("RGB")
        off = Image.open(BOT.ROOT / "data/bot-evidence/20260901-165245-191484-emulator-5554-threat.png").convert("RGB")
        self.assertTrue(BOT.is_auto_combat_active(active, device))
        self.assertFalse(BOT.is_auto_combat_active(off, device))

    def test_town_watchdog_requires_continuous_safe_zone_stay(self):
        started, due = BOT.update_town_watchdog(None, 100.0, True, 15.0)
        self.assertEqual(100.0, started)
        self.assertFalse(due)
        started, due = BOT.update_town_watchdog(started, 114.9, True, 15.0)
        self.assertFalse(due)
        started, due = BOT.update_town_watchdog(started, 115.0, True, 15.0)
        self.assertTrue(due)
        started, due = BOT.update_town_watchdog(started, 116.0, False, 15.0)
        self.assertIsNone(started)
        self.assertFalse(due)

    def test_town_idle_watchdog_is_enabled_for_both_players(self):
        config_path = Path(__file__).parents[1] / "config" / "auto_hunt.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        for raw_device in config["devices"]:
            device = BOT.resolve_device_config(config, raw_device)
            self.assertEqual(15.0, device["town_idle_watchdog_seconds"])
            self.assertEqual(5.0, device["town_safe_detection_grace_seconds"])

    def test_test_emulator_inherits_calibrated_actions_but_keeps_own_flags(self):
        config_path = Path(__file__).parents[1] / "config" / "auto_hunt.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertTrue(config["devices"][0]["actions_enabled"])
        test_device = BOT.resolve_device_config(config, config["devices"][1])
        self.assertEqual("emulator-5556", test_device["device"])
        self.assertTrue(test_device["actions_enabled"])
        self.assertTrue(test_device["world_boss"]["enabled"])
        self.assertFalse(config["world_boss"]["observe_only"])
        self.assertEqual([640, 651], test_device["world_boss"]["entry_point"])
        self.assertEqual(config["devices"][0]["town_actions"], test_device["town_actions"])
        self.assertEqual(config["devices"][0]["fixed_town_actions"], test_device["fixed_town_actions"])
        self.assertEqual(config["devices"][0]["hunting_routes"], test_device["hunting_routes"])
        self.assertEqual("round_robin", test_device["hunting_route_mode"])
        self.assertEqual(2, len(test_device["hunting_routes"]))
        self.assertEqual("blessed-teleport-saved-place-1-sanjeok3", test_device["hunting_routes"][0]["name"])
        self.assertEqual("blessed-teleport-saved-place-2-gaemi6", test_device["hunting_routes"][1]["name"])

    def test_hunting_routes_use_blessed_scroll_and_first_two_saved_places(self):
        config_path = Path(__file__).parents[1] / "config" / "auto_hunt.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        routes = config["devices"][0]["hunting_routes"]
        self.assertEqual([[935, 635], [935, 635]], [route["actions"][0]["point"] for route in routes])
        self.assertEqual([[190, 255], [190, 328]], [route["actions"][2]["point"] for route in routes])
        self.assertEqual([[335, 255], [335, 328]], [route["actions"][4]["point"] for route in routes])

    def test_normal_recovery_disables_auto_in_town_and_restores_it_on_field(self):
        config_path = Path(__file__).parents[1] / "config" / "auto_hunt.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        town_actions = config["devices"][0]["town_actions"]
        fixed_town_actions = config["devices"][0]["fixed_town_actions"]
        actions = config["devices"][0]["hunting_routes"][0]["actions"]
        self.assertEqual("ensure_auto_off", fixed_town_actions[0]["type"])
        self.assertEqual("wait_for_gameplay", actions[-1]["type"])
        self.assertEqual([998, 548], fixed_town_actions[0]["point"])
        self.assertEqual([998, 548], actions[-1]["enable_auto_point"])

    def test_return_command_is_immediately_followed_by_auto_disable(self):
        config_path = Path(__file__).parents[1] / "config" / "auto_hunt.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        actions = config["devices"][0]["return_actions"]
        self.assertEqual("close_potion_quick_settings_if_open", actions[0]["type"])
        self.assertEqual("close_main_menu_if_open", actions[1]["type"])
        self.assertEqual("tap", actions[2]["type"])
        self.assertEqual([1232, 635], actions[2]["point"])
        self.assertEqual("ensure_auto_off", actions[3]["type"])
        self.assertEqual([998, 548], actions[3]["point"])

    def test_return_waits_for_menu_animation_and_retries_quickly(self):
        config_path = Path(__file__).parents[1] / "config" / "auto_hunt.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        device = config["devices"][0]
        self.assertGreaterEqual(device["return_actions"][0]["wait_after_seconds"], 0.5)
        self.assertLessEqual(device["return_actions"][-1]["seconds"], 1.0)
        self.assertGreaterEqual(device["return_retry_attempts"], 3)

    def test_survival_profile_returns_before_hp_becomes_critical(self):
        config_path = Path(__file__).parents[1] / "config" / "auto_hunt.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        detection = config["detection"]
        self.assertEqual(detection["critical_hp_ratio"], 0.22)
        self.assertEqual(detection["emergency_hp_ratio"], 0.20)
        self.assertLessEqual(config["poll_interval_seconds"], 0.4)
        self.assertEqual(2, detection["strong_pvp_confirm_frames"])

    def test_rapid_hp_drop_triggers_return_without_pvp_colors(self):
        config_path = Path(__file__).parents[1] / "config" / "auto_hunt.json"
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
        history = deque([
            BOT.FrameState(1.0, 0.95, 0, 0, 0, 0),
            BOT.FrameState(1.4, 0.40, 0, 0, 0, 0),
        ])
        threat, reason = BOT.detect_threat(history, cfg)
        self.assertTrue(threat)
        self.assertIn("rapid-hp-drop", reason)

    def test_single_frame_false_full_hp_does_not_create_rapid_drop(self):
        config_path = Path(__file__).parents[1] / "config" / "auto_hunt.json"
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
        history = deque([
            BOT.FrameState(1.0, 0.42, 0, 0, 0, 0),
            BOT.FrameState(2.0, 0.978, 0, 0, 0, 0),
            BOT.FrameState(3.0, 0.39, 0, 0, 0, 0),
        ])
        triggered, reason = BOT.detect_threat(history, cfg)
        self.assertFalse(triggered)
        self.assertIn("drop=0.030", reason)

    def test_confirmed_recovery_can_be_used_as_a_later_drop_baseline(self):
        config_path = Path(__file__).parents[1] / "config" / "auto_hunt.json"
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
        history = deque([
            BOT.FrameState(1.0, 0.42, 0, 0, 0, 0),
            BOT.FrameState(1.3, 0.95, 0, 0, 0, 0),
            BOT.FrameState(1.6, 0.96, 0, 0, 0, 0),
            BOT.FrameState(1.9, 0.95, 0, 0, 0, 0),
            BOT.FrameState(2.2, 0.39, 0, 0, 0, 0),
        ])
        triggered, reason = BOT.detect_threat(history, cfg)
        self.assertTrue(triggered)
        self.assertIn("rapid-hp-drop", reason)

    def test_rapid_hp_drop_above_forty_percent_does_not_trigger_without_pvp(self):
        config_path = Path(__file__).parents[1] / "config" / "auto_hunt.json"
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
        history = deque([
            BOT.FrameState(1.0, 0.99, 0, 0, 0, 0),
            BOT.FrameState(1.4, 0.69, 0, 0, 0, 0),
        ])
        self.assertFalse(BOT.detect_threat(history, cfg)[0])

    def test_return_to_town_retries_after_failed_verification(self):
        device = {
            "return_actions": [{"type": "tap", "point": [1, 2]}],
            "regions": {"zone_label": [0, 0, 1, 1]},
            "safe_zone_cyan_pixels": 100,
            "return_retry_attempts": 3,
            "return_verify_timeout_seconds": 0.0,
        }
        with (
            patch.object(BOT, "close_blocking_ui_for_return", return_value=True),
            patch.object(BOT, "execute_actions", return_value=True) as execute,
            patch.object(BOT, "screenshot"),
            patch.object(BOT, "count_safe_zone_color", return_value=0),
        ):
            self.assertFalse(BOT.return_to_town("adb", "device", device, Mock()))
        self.assertEqual(3, execute.call_count)

    def test_emergency_return_closes_main_menu_before_hotbar_tap(self):
        frame = Image.new("RGB", (1280, 720), (30, 30, 30))
        with (
            patch.object(BOT, "screenshot", return_value=frame),
            patch.object(BOT, "is_potion_quick_settings_open", return_value=False),
            patch.object(BOT, "is_main_menu_open", side_effect=[True, False]),
            patch.object(BOT, "tap", return_value=True) as tap,
            patch.object(BOT.time, "sleep"),
        ):
            self.assertTrue(
                BOT.close_blocking_ui_for_return("adb", "device", {}, Mock())
            )
        tap.assert_called_once_with(
            "adb", "device", 1235, 43, bypass_manual_control=True
        )

    def test_fixed_town_route_selects_giran_before_npc_actions(self):
        config_path = Path(__file__).parents[1] / "config" / "auto_hunt.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        actions = config["devices"][0]["fixed_town_actions"]
        aden_index = next(index for index, action in enumerate(actions) if action.get("point") == [435, 105])
        favorites_index = next(index for index, action in enumerate(actions) if action.get("point") == [130, 655])
        self.assertLess(aden_index, favorites_index)
        self.assertIn([130, 655], [action.get("point") for action in actions])
        self.assertIn([130, 535], [action.get("point") for action in actions])
        self.assertNotIn("swipe", [action["type"] for action in actions])
        self.assertTrue(any("Giran village" in action.get("label", "") for action in actions))
        verification = next(action for action in actions if action["type"] == "verify_reference")
        self.assertLessEqual(verification["minimum_similarity"], 0.857)

    def test_warehouse_loads_auto_storage_before_deposit_all(self):
        config_path = Path(__file__).parents[1] / "config" / "auto_hunt.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        actions = config["devices"][0]["town_actions"]
        load_index = next(
            index for index, action in enumerate(actions)
            if action.get("point") == [990, 648]
            and "automatic-storage" in action.get("label", "")
        )
        deposit_index = next(
            index for index, action in enumerate(actions)
            if action.get("point") == [1150, 648]
            and "deposit all" in action.get("label", "")
        )
        self.assertLess(load_index, deposit_index)

    def test_warehouse_verification_retries_while_ui_finishes_loading(self):
        config_path = Path(__file__).parents[1] / "config" / "auto_hunt.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        action = next(
            action for action in config["devices"][0]["town_actions"]
            if action.get("reference", "").endswith("warehouse-interaction.png")
        )
        reference = Image.open(BOT.ROOT / action["reference"]).convert("RGB")
        loading = Image.new("RGB", reference.size)
        with (
            patch.object(BOT, "screenshot", side_effect=[loading, reference]),
            patch.object(BOT.time, "sleep"),
        ):
            self.assertTrue(BOT.execute_actions("adb", "device", [action], Mock()))

    def test_shop_buys_orange_potions_at_max_weight_without_auto_order(self):
        config_path = Path(__file__).parents[1] / "config" / "auto_hunt.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        actions = config["devices"][0]["town_actions"]
        points = [action.get("point") for action in actions]
        self.assertNotIn([990, 648], [
            action.get("point") for action in actions
            if "order" in action.get("label", "").lower()
        ])
        potion_index = points.index([190, 310])
        max_index = points.index([735, 648])
        buy_index = next(
            index for index, action in enumerate(actions)
            if action.get("point") == [1150, 648]
            and "orange potions" in action.get("label", "")
        )
        self.assertLess(potion_index, max_index)
        self.assertLess(max_index, buy_index)
        self.assertNotIn("close_overlay_if_open", [action["type"] for action in actions])
        verification = next(
            action for action in actions
            if action.get("reference", "").endswith("town-general-merchant.png")
        )
        self.assertGreaterEqual(verification["timeout_seconds"], 8.0)
        self.assertLessEqual(config["devices"][0]["overlay_watchdog_seconds"], 20.0)

    def test_recovery_runs_town_actions_before_hunting_route(self):
        cfg = {
            "return_actions": [{"type": "tap", "point": [1, 1]}],
            "fixed_town_actions": [{"type": "tap", "point": [9, 9]}],
            "town_actions": [{"type": "tap", "point": [2, 2]}],
            "hunting_routes": [
                {"name": "route", "actions": [{"type": "tap", "point": [3, 3]}]}
            ],
        }
        logger = Mock()
        with patch.object(BOT, "execute_actions") as execute:
            route = BOT.recover_and_resume("adb", "device", cfg, logger)

        self.assertEqual(route["name"], "route")
        self.assertEqual(
            [call.args[2] for call in execute.call_args_list],
            [cfg["return_actions"], cfg["fixed_town_actions"], cfg["town_actions"], cfg["hunting_routes"][0]["actions"]],
        )

    def test_round_robin_recovery_advances_persisted_route(self):
        routes = [
            {"name": "first", "actions": [{"type": "tap", "point": [3, 3]}]},
            {"name": "second", "actions": [{"type": "tap", "point": [4, 4]}]},
        ]
        cfg = {
            "return_actions": [],
            "town_actions": [],
            "hunting_routes": routes,
            "hunting_route_mode": "round_robin",
        }
        with (
            patch.object(BOT, "execute_actions", return_value=True),
            patch.object(BOT, "load_hunting_route_index", return_value=1),
            patch.object(BOT, "save_hunting_route_index") as save,
        ):
            selected = BOT.recover_and_resume("adb", "device", cfg, Mock())
        self.assertEqual("second", selected["name"])
        save.assert_called_once_with("device", 0)

    def test_quest_recovery_never_runs_normal_hunting_route(self):
        cfg = {
            "return_actions": [{"type": "tap", "point": [1, 1]}],
            "town_actions": [{"type": "tap", "point": [2, 2]}],
            "hunting_routes": [{"name": "wrong", "actions": [{"type": "tap", "point": [3, 3]}]}],
        }
        with patch.object(BOT, "execute_actions") as execute:
            BOT.recover_quest_to_town("adb", "device", cfg, Mock())
        self.assertEqual([cfg["return_actions"], cfg["town_actions"]], [call.args[2] for call in execute.call_args_list])

    def test_quest_mode_requires_explicit_enabled_marker(self):
        marker = BOT.ROOT / "data" / "auto-hunt" / "test-quest-mode.json"
        marker.parent.mkdir(parents=True, exist_ok=True)
        try:
            marker.write_text('{"mode":"daily-quests"}', encoding="utf-8")
            self.assertFalse(BOT.quest_mode_enabled({"quest_mode_marker": str(marker.relative_to(BOT.ROOT))}))
            marker.write_text('{"enabled":true,"mode":"daily-quests"}', encoding="utf-8")
            self.assertTrue(BOT.quest_mode_enabled({"quest_mode_marker": str(marker.relative_to(BOT.ROOT))}))
        finally:
            marker.unlink(missing_ok=True)

    def test_auto_active_requires_orange_ring(self):
        inactive = Image.new("RGB", (80, 90), (40, 40, 40))
        active = inactive.copy()
        ImageDraw.Draw(active).rectangle((0, 0, 29, 29), fill=(220, 110, 20))

        self.assertFalse(BOT.is_auto_active(inactive, [0, 0, 80, 90], 500))
        self.assertTrue(BOT.is_auto_active(active, [0, 0, 80, 90], 500))

    def test_ensure_auto_does_not_tap_when_later_sample_is_active(self):
        inactive = Image.new("RGB", (1280, 720), (40, 40, 40))
        active = inactive.copy()
        ImageDraw.Draw(active).rectangle((960, 500, 989, 529), fill=(220, 110, 20))
        action = {
            "type": "ensure_auto",
            "point": [998, 548],
            "sample_count": 3,
            "sample_interval_seconds": 0,
        }
        logger = Mock()
        with patch.object(BOT, "screenshot", side_effect=[inactive, active]), patch.object(BOT, "tap") as tap:
            BOT.execute_actions("adb", "device", [action], logger)
        tap.assert_not_called()

    def test_ensure_auto_off_only_taps_an_active_auto_button(self):
        inactive = Image.new("RGB", (1280, 720), (40, 40, 40))
        active = inactive.copy()
        ImageDraw.Draw(active).rectangle((960, 500, 989, 529), fill=(220, 110, 20))
        action = {"type": "ensure_auto_off", "point": [998, 548]}
        with patch.object(BOT, "screenshot", return_value=active), patch.object(BOT, "tap") as tap:
            BOT.execute_actions("adb", "device", [action], Mock())
        tap.assert_called_once_with("adb", "device", 998, 548)

        with patch.object(BOT, "screenshot", return_value=inactive), patch.object(BOT, "tap") as tap:
            BOT.execute_actions("adb", "device", [action], Mock())
        tap.assert_not_called()

    def test_close_overlay_detection_requires_red_close_button(self):
        field = Image.new("RGB", (70, 70), (40, 40, 40))
        menu = field.copy()
        ImageDraw.Draw(menu).rectangle((10, 10, 30, 30), fill=(180, 35, 35))
        self.assertFalse(BOT.is_close_overlay_open(field, [0, 0, 70, 70]))
        self.assertTrue(BOT.is_close_overlay_open(menu, [0, 0, 70, 70]))

    def test_main_menu_detection_uses_panel_not_red_notification_dot(self):
        closed = Image.new("RGB", (400, 600), (80, 70, 55))
        ImageDraw.Draw(closed).ellipse((360, 0, 380, 20), fill=(220, 20, 20))
        opened = Image.new("RGB", (400, 600), (10, 28, 40))
        self.assertFalse(BOT.is_main_menu_open(closed, [0, 0, 400, 600]))
        self.assertTrue(BOT.is_main_menu_open(opened, [0, 0, 400, 600]))

    def test_death_panel_is_detected(self):
        image = Image.new("RGB", (1280, 720), "black")
        draw = ImageDraw.Draw(image)
        draw.rectangle((390, 65, 890, 605), fill=(70, 45, 30))
        draw.rectangle((555, 547, 725, 591), fill=(35, 65, 110))
        self.assertTrue(BOT.is_death_panel_visible(image, {}))

    def test_normal_field_is_not_death_panel(self):
        image = Image.new("RGB", (1280, 720), (45, 70, 35))
        self.assertFalse(BOT.is_death_panel_visible(image, {}))

    def test_death_colors_do_not_override_a_live_hp_bar(self):
        image = Image.new("RGB", (1280, 720), "black")
        draw = ImageDraw.Draw(image)
        draw.rectangle((390, 65, 890, 605), fill=(70, 45, 30))
        draw.rectangle((555, 547, 725, 591), fill=(35, 65, 110))
        draw.rectangle((88, 41, 300, 58), fill=(210, 25, 20))
        self.assertFalse(BOT.is_death_panel_visible(image, {}))

    def test_recorded_live_combat_frames_are_not_death_panels(self):
        evidence = MODULE_PATH.parents[1] / "data" / "bot-evidence"
        names = (
            "20260823-122834-156245-emulator-5556-death.png",
            "20260823-123051-023334-emulator-5556-death.png",
        )
        for name in names:
            with self.subTest(name=name):
                image = Image.open(evidence / name).convert("RGB")
                self.assertGreater(BOT.measure_hp(image, [88, 41, 319, 58]), 0.9)
                self.assertFalse(BOT.is_death_panel_visible(image, {}))

    def test_august_24_field_frame_is_not_death_panel_with_strong_override(self):
        evidence = MODULE_PATH.parents[1] / "data" / "bot-evidence"
        image = Image.open(
            evidence / "20260824-204301-254591-emulator-5556-death.png"
        ).convert("RGB")
        cfg = {
            "death_restart_button_region": [640, 547, 815, 591],
            "strong_death_button_blue_pixels": 6000,
            "minimum_death_title_dark_pixels": 3000,
        }
        self.assertFalse(BOT.is_death_panel_visible(image, cfg))

    def test_recover_after_death_restarts_then_resumes_hunting(self):
        cfg = {
            "death_restart_point": [640, 570],
            "death_restart_load_seconds": 0,
            "death_recovery_hp_ratio": 0.9,
            "death_recovery_timeout_seconds": 1,
            "safe_zone_cyan_pixels": 100,
            "regions": {"zone_label": [0, 0, 1, 1], "hp_bar": [0, 0, 1, 1]},
            "fixed_town_actions": [{"type": "tap", "point": [1, 1]}],
            "town_actions": [{"type": "tap", "point": [2, 2]}],
            "hunting_routes": [{"name": "route", "actions": [{"type": "tap", "point": [3, 3]}]}],
        }
        with (
            patch.object(BOT, "tap") as tapped,
            patch.object(BOT, "screenshot", return_value=Image.new("RGB", (1, 1))),
            patch.object(BOT, "count_safe_zone_color", return_value=200),
            patch.object(BOT, "measure_hp", return_value=1.0),
            patch.object(BOT.time, "sleep"),
            patch.object(BOT, "execute_actions", return_value=True) as execute,
            patch.object(BOT, "load_hunting_route_index", return_value=0),
            patch.object(BOT, "save_hunting_route_index") as save,
        ):
            route = BOT.recover_after_death("adb", "device", cfg, Mock())
        tapped.assert_called_once_with("adb", "device", 640, 570)
        self.assertEqual("route", route["name"])
        self.assertEqual(3, execute.call_count)
        save.assert_called_once_with("device", 0)

    def test_quest_mode_death_recovery_stays_in_safe_town(self):
        cfg = {
            "death_restart_point": [640, 570], "death_restart_load_seconds": 0,
            "death_recovery_hp_ratio": .9, "death_recovery_timeout_seconds": 1,
            "safe_zone_cyan_pixels": 100,
            "regions": {"zone_label": [0, 0, 1, 1], "hp_bar": [0, 0, 1, 1]},
            "hunting_routes": [{"name": "unsafe", "actions": []}],
        }
        with patch.object(BOT, "tap"), patch.object(BOT, "screenshot", return_value=Image.new("RGB", (1, 1))), patch.object(BOT, "count_safe_zone_color", return_value=200), patch.object(BOT, "measure_hp", return_value=1.0), patch.object(BOT.time, "sleep"), patch.object(BOT, "execute_actions") as execute:
            result = BOT.recover_after_death("adb", "device", cfg, Mock(), resume_hunting=False)
        self.assertEqual("quest-safe-town", result["name"])
        execute.assert_not_called()

    def test_reference_verification_distinguishes_shop_from_warehouse(self):
        shop = Image.open(BOT.ROOT / "data/auto-hunt/town-general-merchant.png").convert("RGB")
        shop_after = Image.open(BOT.ROOT / "data/auto-hunt/town-auto-purchase-confirmed.png").convert("RGB")
        warehouse = Image.open(BOT.ROOT / "data/auto-hunt/warehouse-interaction.png").convert("RGB")
        regions = [[1000, 10, 1200, 75], [0, 80, 390, 550], [900, 610, 1245, 690]]
        self.assertGreater(BOT.reference_similarity(shop_after, shop, regions), 0.99)
        self.assertLess(BOT.reference_similarity(warehouse, shop, regions), 0.97)

    def test_shop_watchdog_recognizes_stuck_shop_screen(self):
        config = json.loads((BOT.ROOT / "config" / "auto_hunt.json").read_text(encoding="utf-8"))
        device = BOT.resolve_device_config(config, config["devices"][0])
        image = Image.open(BOT.ROOT / "data/auto-hunt/town-auto-purchase-confirmed.png").convert("RGB")
        self.assertTrue(BOT.shop_overlay_visible(image, device))

    def test_shop_close_action_retries_until_reference_is_absent(self):
        config = json.loads((BOT.ROOT / "config" / "auto_hunt.json").read_text(encoding="utf-8"))
        action = config["devices"][0]["town_actions"][-1]
        shop = Image.open(BOT.ROOT / "data/auto-hunt/town-auto-purchase-confirmed.png").convert("RGB")
        closed = Image.new("RGB", shop.size)
        with patch.object(BOT, "screenshot", side_effect=[shop, closed]), patch.object(BOT, "tap") as tapped, patch.object(BOT.time, "sleep"):
            self.assertTrue(BOT.execute_actions("adb", "device", [action], Mock()))
        tapped.assert_called_once_with("adb", "device", 1235, 43)

    def test_hp_measurement(self):
        image = Image.new("RGB", (100, 10), "black")
        ImageDraw.Draw(image).rectangle((0, 0, 59, 9), fill=(220, 20, 20))
        self.assertAlmostEqual(BOT.measure_hp(image, [0, 0, 100, 10]), 0.60, places=2)

    def test_green_status_effect_hp_bar_measurement(self):
        image = Image.new("RGB", (100, 10), "black")
        ImageDraw.Draw(image).rectangle((0, 0, 88, 9), fill=(55, 190, 45))
        self.assertAlmostEqual(BOT.measure_hp(image, [0, 0, 100, 10]), 0.89, places=2)

    def test_hp_measurement_ignores_isolated_red_ui_noise(self):
        image = Image.new("RGB", (100, 10), "black")
        draw = ImageDraw.Draw(image)
        draw.rectangle((10, 0, 79, 9), fill=(220, 20, 20))
        draw.rectangle((0, 0, 0, 9), fill=(220, 20, 20))
        draw.rectangle((95, 0, 96, 9), fill=(220, 20, 20))
        self.assertAlmostEqual(BOT.measure_hp(image, [0, 0, 100, 10]), 0.80, places=2)

    def test_hp_measurement_ignores_sparse_combat_effect_row_damage(self):
        image = Image.new("RGB", (100, 12), (20, 20, 20))
        draw = ImageDraw.Draw(image)
        draw.rectangle((0, 1, 59, 10), fill=(210, 35, 35))
        draw.rectangle((35, 1, 99, 3), fill=(20, 20, 20))
        self.assertGreaterEqual(BOT.measure_hp(image, [0, 0, 100, 12]), 0.59)

    def test_real_empty_textured_bar_is_not_reported_full(self):
        low = Image.open(BOT.ROOT / "data/auto-hunt/alt-second-safe-recovered.png").convert("RGB")
        full = Image.open(BOT.ROOT / "data/auto-hunt/alt-second-ready.png").convert("RGB")
        region = [88, 41, 319, 58]
        self.assertLess(BOT.measure_hp(low, region), .20)
        self.assertGreater(BOT.measure_hp(full, region), .80)

    def test_real_death_bars_ignore_right_edge_red_ornament(self):
        evidence = BOT.ROOT / "data/bot-evidence"
        region = [88, 41, 319, 58]
        for name in (
            "20260901-054824-093616-emulator-5554-death.png",
            "20260901-055735-155887-emulator-5554-death.png",
        ):
            image = Image.open(evidence / name).convert("RGB")
            self.assertLess(BOT.measure_hp(image, region), .10)

    def test_requires_hp_drop_and_player_color(self):
        cfg = {
            "detection": {
                "hp_drop_window_seconds": 2.5,
                "minimum_hp_drop_ratio": 0.08,
                "minimum_cyan_pixels": 35,
                "minimum_hostile_magenta_pixels": 500,
                "minimum_pvp_red_pixels": 500,
                "safe_zone_cyan_pixels": 150,
                "legacy_pvp_detection_enabled": True,
            }
        }
        history = deque(
            [
                BOT.FrameState(1.0, 1.0, 60, 600, 600, 0),
                BOT.FrameState(2.0, 0.90, 60, 600, 600, 0),
            ]
        )
        self.assertTrue(BOT.detect_threat(history, cfg)[0])
        history[-1] = BOT.FrameState(2.0, 0.90, 5, 600, 600, 0)
        self.assertFalse(BOT.detect_threat(history, cfg)[0])

    def test_safe_zone_suppresses_trigger(self):
        cfg = {
            "detection": {
                "hp_drop_window_seconds": 2.5,
                "minimum_hp_drop_ratio": 0.08,
                "minimum_cyan_pixels": 35,
                "minimum_hostile_magenta_pixels": 500,
                "minimum_pvp_red_pixels": 500,
                "safe_zone_cyan_pixels": 150,
                "legacy_pvp_detection_enabled": True,
            }
        }
        history = deque(
            [
                BOT.FrameState(1.0, 1.0, 60, 600, 0, 0),
                BOT.FrameState(2.0, 0.80, 60, 600, 0, 200),
            ]
        )
        self.assertFalse(BOT.detect_threat(history, cfg)[0])

    def test_pvp_indicator_triggers_despite_small_hp_drop(self):
        cfg = {
            "detection": {
                "hp_drop_window_seconds": 2.5,
                "minimum_hp_drop_ratio": 0.025,
                "minimum_cyan_pixels": 900,
                "minimum_hostile_magenta_pixels": 500,
                "minimum_pvp_red_pixels": 500,
                "safe_zone_cyan_pixels": 150,
                "legacy_pvp_detection_enabled": True,
            }
        }
        history = deque(
            [
                BOT.FrameState(1.0, 1.0, 1000, 600, 0, 0),
                BOT.FrameState(2.0, 0.995, 1000, 600, 800, 0),
            ]
        )
        self.assertTrue(BOT.detect_threat(history, cfg)[0])

    def test_loading_frame_with_zero_hp_does_not_trigger(self):
        cfg = {
            "detection": {
                "hp_drop_window_seconds": 2.5,
                "minimum_hp_drop_ratio": 0.025,
                "minimum_cyan_pixels": 900,
                "minimum_hostile_magenta_pixels": 2500,
                "minimum_pvp_red_pixels": 500,
                "safe_zone_cyan_pixels": 150,
            }
        }
        history = deque(
            [
                BOT.FrameState(1.0, 1.0, 0, 0, 0, 0),
                BOT.FrameState(2.0, 0.0, 0, 0, 0, 0),
            ]
        )
        self.assertFalse(BOT.detect_threat(history, cfg)[0])

    def test_low_hp_from_monsters_triggers_without_player_colors(self):
        cfg = {
            "detection": {
                "hp_drop_window_seconds": 2.5,
                "minimum_hp_drop_ratio": 0.025,
                "minimum_cyan_pixels": 900,
                "minimum_hostile_magenta_pixels": 2500,
                "minimum_pvp_red_pixels": 500,
                "safe_zone_cyan_pixels": 150,
                "emergency_hp_ratio": 0.20,
            }
        }
        history = deque([BOT.FrameState(1.0, 0.20, 0, 0, 0, 0), BOT.FrameState(2.0, 0.20, 0, 0, 0, 0)])
        self.assertTrue(BOT.detect_threat(history, cfg)[0])

    def test_low_hp_does_not_trigger_in_safe_zone(self):
        cfg = {
            "detection": {
                "hp_drop_window_seconds": 2.5,
                "minimum_hp_drop_ratio": 0.025,
                "minimum_cyan_pixels": 900,
                "minimum_hostile_magenta_pixels": 2500,
                "minimum_pvp_red_pixels": 500,
                "safe_zone_cyan_pixels": 150,
                "emergency_hp_ratio": 0.20,
            }
        }
        history = deque([BOT.FrameState(1.0, 0.20, 0, 0, 0, 200), BOT.FrameState(2.0, 0.20, 0, 0, 0, 200)])
        self.assertFalse(BOT.detect_threat(history, cfg)[0])

    def test_monster_damage_above_twenty_percent_does_not_trigger(self):
        cfg = {
            "detection": {
                "hp_drop_window_seconds": 2.5,
                "minimum_hp_drop_ratio": 0.025,
                "minimum_cyan_pixels": 900,
                "minimum_hostile_magenta_pixels": 2500,
                "minimum_pvp_red_pixels": 500,
                "safe_zone_cyan_pixels": 150,
                "emergency_hp_ratio": 0.20,
            }
        }
        history = deque([BOT.FrameState(1.0, 0.21, 0, 0, 0, 0)])
        self.assertFalse(BOT.detect_threat(history, cfg)[0])

    def test_already_below_five_percent_still_triggers_emergency_return(self):
        cfg = {"detection": {"hp_drop_window_seconds": 2.5, "minimum_hp_drop_ratio": 0.025, "minimum_cyan_pixels": 900, "minimum_hostile_magenta_pixels": 2500, "minimum_pvp_red_pixels": 500, "safe_zone_cyan_pixels": 150, "emergency_hp_ratio": 0.20}}
        history = deque([BOT.FrameState(1.0, 0.04, 0, 0, 0, 0), BOT.FrameState(2.0, 0.04, 0, 0, 0, 0)])
        self.assertTrue(BOT.detect_threat(history, cfg)[0])

    def test_monster_pack_colors_and_hp_drop_do_not_trigger_without_pvp_ui(self):
        cfg = {"detection": {"hp_drop_window_seconds": 2.5, "minimum_hp_drop_ratio": 0.025, "minimum_cyan_pixels": 900, "minimum_hostile_magenta_pixels": 2500, "minimum_pvp_red_pixels": 500, "safe_zone_cyan_pixels": 150, "emergency_hp_ratio": 0.20}}
        history = deque([
            BOT.FrameState(1.0, 0.991, 7079, 2698, 3, 0),
            BOT.FrameState(2.0, 0.961, 7079, 2698, 3, 0),
        ])
        self.assertFalse(BOT.detect_threat(history, cfg)[0])

    def test_pvp_detection_can_be_disabled_during_stabilization(self):
        cfg = {"detection": {"hp_drop_window_seconds": 2.5, "minimum_hp_drop_ratio": 0.025, "minimum_cyan_pixels": 900, "minimum_hostile_magenta_pixels": 2500, "minimum_pvp_red_pixels": 500, "safe_zone_cyan_pixels": 150, "emergency_hp_ratio": 0.20, "pvp_detection_enabled": False}}
        history = deque([
            BOT.FrameState(1.0, 0.80, 9000, 12000, 2000, 0),
            BOT.FrameState(2.0, 0.70, 9000, 12000, 2000, 0),
        ])
        self.assertFalse(BOT.detect_threat(history, cfg)[0])

    def test_full_hp_red_combat_effects_do_not_trigger_after_two_frames(self):
        cfg = {"detection": {"hp_drop_window_seconds": 2.5, "minimum_hp_drop_ratio": 0.025, "minimum_cyan_pixels": 900, "minimum_hostile_magenta_pixels": 2500, "minimum_pvp_red_pixels": 500, "safe_zone_cyan_pixels": 150, "critical_hp_ratio": 0.15, "emergency_hp_ratio": 0.25, "emergency_confirm_frames": 2, "pvp_detection_enabled": True, "strong_pvp_red_pixels": 2000, "strong_pvp_confirm_frames": 2}}
        history = deque([
            BOT.FrameState(1.0, 1.0, 4120, 3857, 2693, 0),
            BOT.FrameState(2.0, 1.0, 3454, 3519, 3186, 0),
        ])
        triggered, reason = BOT.detect_threat(history, cfg)
        self.assertFalse(triggered)

    def test_real_pk_signature_with_hp_loss_triggers_after_two_frames(self):
        cfg = {"detection": {"hp_drop_window_seconds": 2.5, "minimum_hp_drop_ratio": 0.025, "minimum_cyan_pixels": 900, "minimum_hostile_magenta_pixels": 2500, "minimum_pvp_red_pixels": 500, "safe_zone_cyan_pixels": 150, "critical_hp_ratio": 0.15, "emergency_hp_ratio": 0.25, "emergency_confirm_frames": 2, "pvp_detection_enabled": True, "strong_pvp_red_pixels": 2000, "strong_pvp_confirm_frames": 2}}
        history = deque([
            BOT.FrameState(1.0, 1.0, 4120, 3857, 2693, 0),
            BOT.FrameState(2.0, 0.90, 3454, 3519, 3186, 0),
        ])
        triggered, reason = BOT.detect_threat(history, cfg)
        self.assertTrue(triggered)
        self.assertIn("strong-pvp-confirmed", reason)

    def test_swords_and_bottom_monster_outline_do_not_trigger_on_first_frame(self):
        cfg = {"detection": {"safe_zone_cyan_pixels": 150, "critical_hp_ratio": 0.15, "emergency_hp_ratio": 0.25, "emergency_confirm_frames": 2, "pvp_detection_enabled": True, "unmistakable_pvp_swords_red_pixels": 1000, "unmistakable_pvp_skull_red_pixels": 200}}
        frame = BOT.FrameState(1.0, 0.805, 3224, 3303, 2273, 0, 1872, 289)
        triggered, reason = BOT.detect_threat(deque([frame]), cfg)
        self.assertFalse(triggered)
        self.assertEqual("warming-up", reason)

    def test_swords_and_tight_skull_center_trigger_before_top_target_renders(self):
        cfg = {"detection": {"safe_zone_cyan_pixels": 150, "critical_hp_ratio": 0.15, "emergency_hp_ratio": 0.25, "emergency_confirm_frames": 2, "pvp_detection_enabled": True, "unmistakable_pvp_swords_red_pixels": 1000, "unmistakable_pvp_skull_center_red_pixels": 330, "unmistakable_pvp_target_red_pixels": 40}}
        frame = BOT.FrameState(1.0, 0.970, 3205, 807, 2200, 0, 1797, 403, 0)
        triggered, reason = BOT.detect_threat(deque([frame]), cfg)
        self.assertTrue(triggered)
        self.assertIn("unmistakable-pvp-ui", reason)

    def test_tight_skull_center_alone_triggers_immediate_escape(self):
        cfg = {"detection": {"safe_zone_cyan_pixels": 150, "critical_hp_ratio": 0.15, "emergency_hp_ratio": 0.25, "emergency_confirm_frames": 2, "pvp_detection_enabled": True, "unmistakable_pvp_swords_red_pixels": 1000, "unmistakable_pvp_skull_center_red_pixels": 330, "unmistakable_pvp_target_red_pixels": 40}}
        frame = BOT.FrameState(1.0, 0.99, 0, 0, 0, 0, 0, 688, 0)
        triggered, reason = BOT.detect_threat(deque([frame]), cfg)
        self.assertTrue(triggered)
        self.assertIn("unmistakable-pvp-ui", reason)

    def test_recent_spider_outline_false_positive_does_not_trigger(self):
        cfg = {"detection": {"safe_zone_cyan_pixels": 150, "critical_hp_ratio": 0.15, "emergency_hp_ratio": 0.25, "emergency_confirm_frames": 2, "pvp_detection_enabled": True, "unmistakable_pvp_swords_red_pixels": 1000, "unmistakable_pvp_skull_red_pixels": 200, "unmistakable_pvp_target_red_pixels": 40}}
        frame = BOT.FrameState(1.0, 0.987, 0, 0, 0, 0, 1165, 246, 0)
        self.assertFalse(BOT.detect_threat(deque([frame]), cfg)[0])

    def test_normal_red_effect_without_skull_does_not_use_immediate_pk_path(self):
        cfg = {"detection": {"safe_zone_cyan_pixels": 150, "critical_hp_ratio": 0.15, "emergency_hp_ratio": 0.25, "emergency_confirm_frames": 2, "pvp_detection_enabled": True, "unmistakable_pvp_swords_red_pixels": 1000, "unmistakable_pvp_skull_red_pixels": 200}}
        frame = BOT.FrameState(1.0, 1.0, 4000, 4000, 2500, 0, 1800, 0)
        self.assertFalse(BOT.detect_threat(deque([frame]), cfg)[0])

    def test_red_swords_and_top_target_skull_trigger_without_bottom_skull(self):
        cfg = {"detection": {"safe_zone_cyan_pixels": 150, "critical_hp_ratio": 0.15, "emergency_hp_ratio": 0.25, "emergency_confirm_frames": 2, "pvp_detection_enabled": True, "unmistakable_pvp_swords_red_pixels": 1000, "unmistakable_pvp_skull_red_pixels": 200, "unmistakable_pvp_target_red_pixels": 40}}
        frame = BOT.FrameState(1.0, 0.991, 12057, 444, 1534, 6, 1534, 0, 53)
        triggered, reason = BOT.detect_threat(deque([frame]), cfg)
        self.assertTrue(triggered)
        self.assertIn("unmistakable-pvp-ui", reason)

    def test_previous_1076_red_pixel_false_positive_does_not_trigger(self):
        cfg = {"detection": {"hp_drop_window_seconds": 2.5, "minimum_hp_drop_ratio": 0.025, "minimum_cyan_pixels": 900, "minimum_hostile_magenta_pixels": 2500, "minimum_pvp_red_pixels": 500, "safe_zone_cyan_pixels": 150, "critical_hp_ratio": 0.15, "emergency_hp_ratio": 0.25, "emergency_confirm_frames": 2, "pvp_detection_enabled": True, "strong_pvp_red_pixels": 2000, "strong_pvp_confirm_frames": 2}}
        history = deque([
            BOT.FrameState(1.0, 0.589, 3348, 1930, 493, 0),
            BOT.FrameState(2.0, 0.584, 2991, 2866, 1076, 0),
        ])
        self.assertFalse(BOT.detect_threat(history, cfg)[0])

    def test_critical_hp_triggers_on_first_valid_frame(self):
        cfg = {"detection": {"hp_drop_window_seconds": 2.5, "minimum_hp_drop_ratio": 0.025, "minimum_cyan_pixels": 900, "minimum_hostile_magenta_pixels": 2500, "minimum_pvp_red_pixels": 500, "safe_zone_cyan_pixels": 150, "critical_hp_ratio": 0.15, "emergency_hp_ratio": 0.25, "emergency_confirm_frames": 2}}
        self.assertTrue(BOT.detect_threat(deque([BOT.FrameState(1.0, 0.10, 0, 0, 0, 0)]), cfg)[0])

    def test_zero_reading_after_already_low_hp_triggers_immediate_return(self):
        cfg = {"detection": {"safe_zone_cyan_pixels": 150, "critical_hp_ratio": 0.22,
                            "emergency_hp_ratio": 0.20, "emergency_confirm_frames": 1,
                            "zero_hp_collapse_ceiling": 0.65}}
        history = deque([
            BOT.FrameState(1.0, 0.58, 0, 0, 0, 0),
            BOT.FrameState(2.0, 0.0, 0, 0, 0, 0),
        ])
        triggered, reason = BOT.detect_threat(history, cfg)
        self.assertTrue(triggered)
        self.assertIn("collapsed-low-hp", reason)

    def test_zero_reading_after_healthy_hp_can_be_a_menu_transition(self):
        cfg = {"detection": {"safe_zone_cyan_pixels": 150, "critical_hp_ratio": 0.22,
                            "emergency_hp_ratio": 0.20, "emergency_confirm_frames": 1,
                            "zero_hp_collapse_ceiling": 0.65,
                            "hp_drop_window_seconds": 2.5, "minimum_hp_drop_ratio": 0.025,
                            "minimum_cyan_pixels": 900, "minimum_hostile_magenta_pixels": 2500,
                            "minimum_pvp_red_pixels": 500, "pvp_detection_enabled": False}}
        history = deque([
            BOT.FrameState(1.0, 0.90, 0, 0, 0, 0),
            BOT.FrameState(2.0, 0.0, 0, 0, 0, 0),
        ])
        self.assertFalse(BOT.detect_threat(history, cfg)[0])

    def test_quest_mode_ignores_combat_color_false_positive_above_twenty_percent(self):
        cfg = {"detection": {"hp_drop_window_seconds": 2.5, "minimum_hp_drop_ratio": 0.025, "minimum_cyan_pixels": 900, "minimum_hostile_magenta_pixels": 2500, "minimum_pvp_red_pixels": 500, "safe_zone_cyan_pixels": 150, "emergency_hp_ratio": 0.20}}
        history = deque([BOT.FrameState(1.0, 0.80, 9000, 12000, 900, 0), BOT.FrameState(2.0, 0.70, 9000, 12000, 900, 0)])
        self.assertFalse(BOT.detect_threat(history, cfg, emergency_only=True)[0])

    def test_quest_mode_still_returns_at_twenty_percent_hp(self):
        cfg = {"detection": {"hp_drop_window_seconds": 2.5, "minimum_hp_drop_ratio": 0.025, "minimum_cyan_pixels": 900, "minimum_hostile_magenta_pixels": 2500, "minimum_pvp_red_pixels": 500, "safe_zone_cyan_pixels": 150, "emergency_hp_ratio": 0.20}}
        history = deque([BOT.FrameState(1.0, 0.20, 0, 0, 0, 0), BOT.FrameState(2.0, 0.20, 0, 0, 0, 0)])
        self.assertTrue(BOT.detect_threat(history, cfg, emergency_only=True)[0])

    def test_world_boss_low_hp_escapes_even_when_arena_says_safe_zone(self):
        cfg = {
            "detection": {
                "hp_drop_window_seconds": 2.5,
                "minimum_hp_drop_ratio": 0.025,
                "minimum_cyan_pixels": 900,
                "minimum_hostile_magenta_pixels": 2500,
                "minimum_pvp_red_pixels": 500,
                "safe_zone_cyan_pixels": 150,
                "emergency_hp_ratio": 0.20,
            }
        }
        history = deque([BOT.FrameState(1.0, 0.20, 0, 0, 0, 200), BOT.FrameState(2.0, 0.20, 0, 0, 0, 200)])
        self.assertTrue(BOT.detect_threat(history, cfg, emergency_in_safe_zone=True)[0])

    def test_world_boss_schedule_window(self):
        cfg = {
            "schedule": ["14:00", "23:00"],
            "schedule_before_seconds": 90,
            "schedule_after_seconds": 180,
        }
        self.assertTrue(BOT.world_boss_schedule_active(datetime(2026, 8, 15, 22, 59), cfg))
        self.assertTrue(BOT.world_boss_schedule_active(datetime(2026, 8, 15, 23, 2), cfg))
        self.assertFalse(BOT.world_boss_schedule_active(datetime(2026, 8, 15, 23, 10), cfg))
        self.assertFalse(BOT.world_boss_schedule_active(datetime(2026, 8, 15, 18, 0), cfg))

    def test_only_unexpired_world_boss_arena_session_is_restored(self):
        cfg = {"hard_stop_after_schedule_seconds": 180}
        session = {"slot": "2026-09-06T14:01", "phase": "arena"}
        self.assertTrue(
            BOT.world_boss_session_is_restorable(
                session, datetime(2026, 9, 6, 14, 3, 59), cfg
            )
        )
        self.assertFalse(
            BOT.world_boss_session_is_restorable(
                session, datetime(2026, 9, 6, 14, 4, 0), cfg
            )
        )
        self.assertFalse(
            BOT.world_boss_session_is_restorable(
                {"slot": "invalid", "phase": "arena"},
                datetime(2026, 9, 6, 14, 2),
                cfg,
            )
        )

    def test_next_hour_world_boss_bypasses_previous_completion_cooldown(self):
        config = json.loads((BOT.ROOT / "config" / "auto_hunt.json").read_text(encoding="utf-8"))
        runtime = BOT.WorldBossRuntime(
            state="idle",
            suppress_until=5000,
            completed_slot="2026-09-02T21:01",
        )
        with (
            patch.object(BOT, "world_boss_icon_visible", return_value=False),
            patch.object(BOT, "tap") as tapped,
        ):
            BOT.world_boss_tick(
                Image.new("RGB", (1280, 720)), 2000,
                datetime(2026, 9, 2, 21, 59, 56), "adb", "device",
                config, BOT.resolve_device_config(config, config["devices"][0]),
                runtime, Mock(),
            )
        self.assertEqual(1, runtime.icon_fallback_attempts)
        tapped.assert_called_once()

    def test_real_world_boss_entry_starts_seventy_seconds_before_minute_01_spawn(self):
        config_path = Path(__file__).parents[1] / "config" / "auto_hunt.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        cfg = config["world_boss"]
        self.assertEqual(60, cfg["schedule_offset_seconds"])
        self.assertEqual(70, cfg["schedule_before_seconds"])
        self.assertFalse(BOT.world_boss_schedule_active(datetime(2026, 8, 22, 19, 59, 49), cfg))
        self.assertTrue(BOT.world_boss_schedule_active(datetime(2026, 8, 22, 19, 59, 50), cfg))

    def test_fixed_world_boss_schedule_has_no_completion_cooldown(self):
        config_path = Path(__file__).parents[1] / "config" / "auto_hunt.json"
        cfg = json.loads(config_path.read_text(encoding="utf-8"))["world_boss"]
        self.assertEqual(["14:00", "20:00", "21:00", "22:00", "23:00"], cfg["schedule"])
        self.assertEqual(60, cfg["schedule_offset_seconds"])
        self.assertEqual(0, cfg["completion_cooldown_seconds"])

    def test_world_boss_buffs_use_exact_minute_01_spawn_not_icon_disappearance(self):
        config = json.loads((BOT.ROOT / "config" / "auto_hunt.json").read_text(encoding="utf-8"))
        config["dry_run"] = True
        device_cfg = BOT.resolve_device_config(config, config["devices"][0])
        runtime = BOT.WorldBossRuntime(
            state="arena_wait",
            state_since=900.0,
            completed_slot="2026-09-13T22:01",
            spawn_icon_seen=True,
        )
        image = Image.new("RGB", (1280, 720))

        with patch.object(BOT, "world_boss_icon_visible", return_value=False):
            BOT.world_boss_tick(
                image, 999.0, datetime(2026, 9, 13, 22, 0, 59),
                "adb", "device", config, device_cfg, runtime, Mock(),
            )
            self.assertEqual(0.0, runtime.spawn_disappeared_at)
            self.assertFalse(runtime.spawn_buffs_used)

            BOT.world_boss_tick(
                image, 1000.0, datetime(2026, 9, 13, 22, 1, 0),
                "adb", "device", config, device_cfg, runtime, Mock(),
            )

        self.assertEqual(1000.0, runtime.spawn_disappeared_at)
        self.assertTrue(runtime.spawn_buffs_used)
        self.assertEqual("combat", runtime.state)

    def test_world_boss_icon_requires_diamond_and_gold_caption(self):
        image = Image.new("RGB", (100, 100), "black")
        draw = ImageDraw.Draw(image)
        quadrants = [[0, 0, 20, 20], [20, 0, 40, 20], [0, 20, 20, 40], [20, 20, 40, 40]]
        for rect in quadrants:
            draw.rectangle(tuple(rect), fill=(220, 20, 20))
        draw.rectangle((0, 60, 60, 80), fill=(220, 150, 30))
        cfg = {
            "icon_quadrants": quadrants,
            "minimum_icon_quadrant_red_pixels": 25,
            "icon_caption_region": [0, 60, 60, 80],
            "minimum_icon_caption_gold_pixels": 120,
        }
        self.assertTrue(BOT.world_boss_icon_visible(image, cfg))
        ImageDraw.Draw(image).rectangle((0, 60, 60, 80), fill="black")
        self.assertFalse(BOT.world_boss_icon_visible(image, cfg))

    def test_world_boss_menu_signature_is_verified(self):
        config_path = Path(__file__).parents[1] / "config" / "auto_hunt.json"
        cfg = json.loads(config_path.read_text(encoding="utf-8"))["world_boss"]
        image = Image.new("RGB", (1280, 720), "black")
        draw = ImageDraw.Draw(image)
        draw.rectangle(tuple(cfg["menu_title_region"]), fill=(220, 150, 30))
        draw.rectangle(tuple(cfg["menu_first_card_region"]), fill=(220, 20, 20))
        self.assertTrue(BOT.world_boss_menu_visible(image, cfg))

    def test_normal_field_does_not_match_world_boss_menu(self):
        config_path = Path(__file__).parents[1] / "config" / "auto_hunt.json"
        cfg = json.loads(config_path.read_text(encoding="utf-8"))["world_boss"]
        image = Image.new("RGB", (1280, 720), (45, 70, 35))
        self.assertFalse(BOT.world_boss_menu_visible(image, cfg))

    def test_priority_loot_prefers_purple_then_red_then_blue(self):
        image = Image.new("RGB", (128, 64), "black")
        draw = ImageDraw.Draw(image)
        draw.rectangle((5, 5, 30, 25), fill=(60, 110, 220))
        draw.rectangle((45, 5, 70, 25), fill=(230, 60, 40))
        draw.rectangle((85, 5, 110, 25), fill=(180, 70, 210))

        target = BOT.find_priority_loot_target(image, [0, 0, 128, 64])

        self.assertEqual("legendary-purple", target[0])
        self.assertGreaterEqual(target[1][0], 85)

    def test_priority_loot_arrival_uses_player_radius(self):
        self.assertTrue(BOT.loot_target_arrived((700, 400), [640, 360], 190))
        self.assertFalse(BOT.loot_target_arrived((900, 600), [640, 360], 190))

    def test_world_boss_icon_starts_entry_state(self):
        image = Image.new("RGB", (100, 100), "black")
        ImageDraw.Draw(image).rectangle((0, 0, 30, 30), fill=(220, 20, 20))
        global_cfg = {
            "dry_run": False,
            "world_boss": {
                "enabled": True,
                "schedule": ["23:00"],
                "schedule_before_seconds": 90,
                "schedule_after_seconds": 1200,
                "icon_region": [0, 0, 40, 40],
                "minimum_icon_red_pixels": 150,
            },
        }
        device_cfg = {
            "actions_enabled": True,
            "world_boss": {"enabled": True, "icon_point": [10, 10]},
        }
        runtime = BOT.WorldBossRuntime()
        runtime.icon_frames = 2

        with (
            patch.object(BOT, "tap") as tapped,
            patch.object(BOT, "world_boss_icon_visible", return_value=True),
            patch.object(BOT, "save_world_boss_marker") as marker,
        ):
            state = BOT.world_boss_tick(
                image,
                100.0,
                datetime(2026, 8, 15, 23, 0),
                "adb",
                "device",
                global_cfg,
                device_cfg,
                runtime,
                Mock(),
            )

        self.assertEqual("menu", state)
        tapped.assert_called_once_with("adb", "device", 10, 10)
        marker.assert_not_called()

    def test_verified_world_boss_menu_selects_first_card_and_marks_slot(self):
        config_path = Path(__file__).parents[1] / "config" / "auto_hunt.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        global_cfg = {"dry_run": False, "world_boss": config["world_boss"]}
        device_cfg = {
            "actions_enabled": True,
            "safe_zone_cyan_pixels": 100,
            "regions": {"zone_label": [0, 0, 20, 20]},
            "world_boss": {"enabled": True, "entry_point": [170, 330]},
        }
        runtime = BOT.WorldBossRuntime(
            state="menu",
            state_since=0.0,
            pending_slot="2026-08-22T20:00",
            completed_slot="2026-08-22T14:00",
        )
        with (
            patch.object(BOT, "screenshot", return_value=Image.new("RGB", (1280, 720))),
            patch.object(BOT, "world_boss_menu_visible", return_value=True),
            patch.object(BOT, "tap") as tapped,
            patch.object(BOT, "save_world_boss_marker") as marker,
        ):
            state = BOT.world_boss_tick(
                Image.new("RGB", (1280, 720)), 2.0, datetime(2026, 8, 22, 20, 0),
                "adb", "device", global_cfg, device_cfg, runtime, Mock(),
            )
        self.assertEqual("entry_verify", state)
        tapped.assert_called_once_with("adb", "device", 170, 330)
        marker.assert_not_called()

        arena = Image.new("RGB", (1280, 720), "black")
        ImageDraw.Draw(arena).rectangle((0, 0, 19, 19), fill=(20, 180, 220))
        with (
            patch.object(BOT, "world_boss_menu_visible", return_value=False),
            patch.object(BOT, "save_world_boss_marker") as marker,
        ):
            state = BOT.world_boss_tick(
                arena, 3.0, datetime(2026, 8, 22, 20, 0),
                "adb", "device", global_cfg, device_cfg, runtime, Mock(),
            )
        self.assertEqual("arena_wait", state)
        marker.assert_called_once_with("device", "2026-08-22T20:00", "arena", ANY)

    def test_world_boss_observe_only_saves_candidate_without_clicking(self):
        image = Image.new("RGB", (100, 100), "black")
        global_cfg = {
            "dry_run": False,
            "evidence_directory": "data/bot-evidence",
            "world_boss": {
                "enabled": True,
                "observe_only": True,
                "schedule": ["23:00"],
                "schedule_before_seconds": 90,
                "schedule_after_seconds": 180,
                "icon_confirm_frames": 3,
            },
        }
        device_cfg = {"actions_enabled": True, "world_boss": {"enabled": True}}
        runtime = BOT.WorldBossRuntime(icon_frames=2)
        with (
            patch.object(BOT, "world_boss_icon_visible", return_value=True),
            patch.object(BOT, "save_evidence") as evidence,
            patch.object(BOT, "tap") as tapped,
        ):
            state = BOT.world_boss_tick(
                image, 100.0, datetime(2026, 8, 15, 23, 0),
                "adb", "device", global_cfg, device_cfg, runtime, Mock(),
            )
        self.assertEqual("idle", state)
        evidence.assert_called_once()
        tapped.assert_not_called()

    def test_radar_selects_first_target(self):
        cfg = {
            "radar_point": [28, 538],
            "radar_first_target_point": [105, 230],
            "radar_wait_seconds": 0,
        }
        with patch.object(BOT, "tap") as tapped:
            BOT.radar_select_first_target("adb", "device", cfg, Mock())
        self.assertEqual(
            [("adb", "device", 28, 538), ("adb", "device", 105, 230)],
            [call.args for call in tapped.call_args_list],
        )

    def test_world_boss_waits_for_exact_spawn_time_before_attack(self):
        cfg = {
            "dry_run": True,
            "world_boss": {
                "enabled": True,
                "buff_delay_seconds": 2,
                "entry_reposition_delay_seconds": 4,
                "spawn_icon_missing_confirm_frames": 3,
                "post_spawn_lag_seconds": 5,
                "loot_region": [0, 0, 10, 10],
            },
        }
        device = {"world_boss": {"enabled": True}}
        runtime = BOT.WorldBossRuntime(
            state="arena_wait", state_since=100, last_action=101,
            completed_slot="2026-08-25T23:01",
        )
        frame = Image.new("RGB", (1280, 720))

        with patch.object(BOT, "world_boss_icon_visible", return_value=True):
            BOT.world_boss_tick(frame, 102, datetime(2026, 8, 25, 23, 0, 57), "adb", "device", cfg, device, runtime, Mock())
        self.assertTrue(runtime.spawn_icon_seen)

        with patch.object(BOT, "world_boss_icon_visible", return_value=False):
            for now in (103, 104, 105):
                BOT.world_boss_tick(frame, now, datetime(2026, 8, 25, 23, 0, 59), "adb", "device", cfg, device, runtime, Mock())
            self.assertEqual("arena_wait", runtime.state)
            BOT.world_boss_tick(frame, 106, datetime(2026, 8, 25, 23, 1, 0), "adb", "device", cfg, device, runtime, Mock())
            BOT.world_boss_tick(frame, 110.9, datetime(2026, 8, 25, 23, 1, 4, 900000), "adb", "device", cfg, device, runtime, Mock())
            self.assertEqual("arena_wait", runtime.state)
            BOT.world_boss_tick(frame, 111, datetime(2026, 8, 25, 23, 1, 5), "adb", "device", cfg, device, runtime, Mock())
        self.assertEqual("combat", runtime.state)

    def test_world_boss_scheduled_spawn_fallback_attacks_when_countdown_was_hidden(self):
        cfg = {
            "dry_run": True,
            "evidence_directory": "data/bot-evidence",
            "world_boss": {
                "enabled": True,
                "entry_reposition_delay_seconds": 999,
                "spawn_icon_missing_confirm_frames": 1,
                "spawn_schedule_fallback_seconds": 5,
                "post_spawn_lag_seconds": 2,
                "loot_region": [0, 0, 10, 10],
            },
        }
        device = {"world_boss": {"enabled": True}}
        runtime = BOT.WorldBossRuntime(
            state="arena_wait",
            state_since=100,
            completed_slot="2026-08-25T23:01",
        )
        frame = Image.new("RGB", (1280, 720))
        with (
            patch.object(BOT, "world_boss_icon_visible", return_value=False),
            patch.object(BOT, "save_evidence"),
        ):
            BOT.world_boss_tick(
                frame, 106, datetime(2026, 8, 25, 23, 1, 6),
                "adb", "device", cfg, device, runtime, Mock(),
            )
            self.assertEqual("arena_wait", runtime.state)
            BOT.world_boss_tick(
                frame, 108, datetime(2026, 8, 25, 23, 1, 8),
                "adb", "device", cfg, device, runtime, Mock(),
            )
        self.assertEqual("combat", runtime.state)

    def test_world_boss_uses_verified_menu_fallback_when_icon_is_missed(self):
        cfg = {
            "dry_run": False,
            "world_boss": {
                "enabled": True,
                "schedule": ["21:00"],
                "schedule_offset_seconds": 60,
                "schedule_before_seconds": 70,
                "schedule_after_seconds": 180,
                "icon_confirm_frames": 3,
                "icon_fallback_before_seconds": 65,
                "icon_fallback_retry_seconds": 8,
                "icon_fallback_max_attempts": 4,
            },
        }
        device = {
            "actions_enabled": True,
            "world_boss": {"enabled": True, "icon_point": [857, 50]},
        }
        runtime = BOT.WorldBossRuntime()
        frame = Image.new("RGB", (1280, 720))
        with (
            patch.object(BOT, "world_boss_icon_visible", return_value=False),
            patch.object(BOT, "tap") as tapped,
        ):
            state = BOT.world_boss_tick(
                frame,
                100,
                datetime(2026, 8, 25, 20, 59, 56),
                "adb",
                "device",
                cfg,
                device,
                runtime,
                Mock(),
            )
        self.assertEqual("menu", state)
        self.assertTrue(runtime.entry_via_icon_fallback)
        tapped.assert_called_once_with("adb", "device", 857, 50)

    def test_world_boss_icon_detects_left_slot_when_recovery_uses_normal_slot(self):
        quadrants = [[100, 8, 132, 35], [132, 8, 165, 35], [100, 35, 132, 62], [132, 35, 165, 62]]
        cfg = {
            "icon_quadrants": quadrants,
            "icon_caption_region": [95, 55, 175, 98],
            "icon_horizontal_offsets": [0, -75],
            "minimum_icon_quadrant_red_pixels": 25,
            "minimum_icon_caption_gold_pixels": 10,
        }
        image = Image.new("RGB", (200, 100))
        for rect in quadrants:
            shifted = [rect[0] - 75, rect[1], rect[2] - 75, rect[3]]
            for x in range(shifted[0], shifted[2]):
                for y in range(shifted[1], shifted[3]):
                    image.putpixel((x, y), (220, 20, 20))
        for x in range(20, 100):
            image.putpixel((x, 70), (220, 180, 30))
        self.assertEqual(-75, BOT.world_boss_icon_offset(image, cfg))

    def test_world_boss_entry_reposition_moves_once_toward_ten_oclock(self):
        cfg = {
            "entry_move_start": [117, 546],
            "entry_move_end": [82, 511],
            "entry_move_duration_ms": 700,
            "entry_move_settle_seconds": 0,
        }
        with patch.object(BOT, "swipe") as moved:
            BOT.move_toward_world_boss("adb", "device", cfg, Mock())
        moved.assert_called_once_with("adb", "device", [117, 546], [82, 511], 700)

    def test_test_device_world_boss_uses_real_attack_button_center(self):
        config = json.loads((BOT.ROOT / "config" / "auto_hunt.json").read_text(encoding="utf-8"))
        device = BOT.resolve_device_config(config, config["devices"][1])
        self.assertEqual([1097, 548], device["world_boss"]["attack_point"])

    def test_blocked_world_boss_exit_restarts_same_character_then_resumes(self):
        cfg = {
            "game_package": "com.example.game",
            "game_restart_delay_seconds": 0,
            "game_title_wait_seconds": 0,
            "character_select_wait_seconds": 0,
            "character_enter_wait_seconds": 0,
            "game_title_start_point": [640, 500],
            "current_character_enter_point": [1085, 660],
        }
        with (
            patch.object(BOT, "run_adb") as adb,
            patch.object(BOT, "tap") as tapped,
            patch.object(BOT, "recover_and_resume", return_value={"name": "route"}),
        ):
            self.assertTrue(BOT.restart_game_and_resume("adb", "device", cfg, Mock()))
        self.assertEqual("force-stop", adb.call_args_list[0].args[-2])
        self.assertEqual(
            [("adb", "device", 640, 500), ("adb", "device", 1085, 660)],
            [call.args for call in tapped.call_args_list],
        )

    def test_loot_motion_interleaves_pickup_and_short_move(self):
        device = {
            "pickup_point": [1175, 466],
            "joystick_center": [117, 546],
            "loot_micro_move_points": [[117, 510], [153, 546]],
        }
        cfg = {"pickup_burst_count": 12, "pickup_burst_delay_seconds": 0, "loot_micro_move_duration_ms": 180}
        runtime = BOT.WorldBossRuntime()
        with patch.object(BOT, "tap") as tapped, patch.object(BOT, "swipe") as moved:
            BOT.loot_motion_cycle("adb", "device", device, cfg, runtime)
        self.assertEqual(12, tapped.call_count)
        moved.assert_called_once_with("adb", "device", [117, 546], [117, 510], 180)

    def test_pickup_approach_runs_to_exact_deadline_without_frame_tick(self):
        clock = [10.0]

        def advance(seconds):
            clock[0] += seconds

        with (
            patch.object(BOT.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(BOT.time, "sleep", side_effect=advance),
            patch.object(BOT, "tap") as tapped,
        ):
            actual = BOT.pickup_approach_for_duration(
                "adb", "device", [1175, 466], 3.0, 0.09
            )
        self.assertAlmostEqual(3.0, actual)
        self.assertGreater(tapped.call_count, 30)

    def test_world_boss_loot_taps_continuously_for_twenty_seconds(self):
        clock = [20.0]
        move_times = []
        device = {
            "pickup_point": [1175, 466],
            "joystick_center": [117, 546],
            "loot_micro_move_points": [[117, 510], [153, 546]],
        }
        cfg = {
            "loot_approach_seconds": 3.0,
            "loot_micro_move_seconds": 3.0,
            "loot_collection_seconds": 20.0,
            "pickup_burst_delay_seconds": 0.1,
            "loot_micro_move_interval_seconds": 0.65,
            "loot_micro_move_duration_ms": 180,
        }

        def advance(seconds):
            clock[0] += seconds

        with (
            patch.object(BOT.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(BOT.time, "sleep", side_effect=advance),
            patch.object(BOT, "tap") as tapped,
            patch.object(BOT, "swipe", side_effect=lambda *args: move_times.append(clock[0])) as moved,
        ):
            actual = BOT.collect_world_boss_loot_continuously(
                "adb", "device", device, cfg, BOT.WorldBossRuntime()
            )
        self.assertAlmostEqual(20.0, actual)
        self.assertGreaterEqual(tapped.call_count, 199)
        self.assertGreater(moved.call_count, 3)
        self.assertTrue(all(23.0 <= value < 26.0 for value in move_times))

    def test_world_boss_micro_moves_are_immediate_out_and_back_pairs(self):
        clock = [0.0]
        device = {
            "pickup_point": [1175, 466], "joystick_center": [117, 546],
            "loot_micro_move_pairs": [[[117, 510], [117, 582]], [[153, 546], [81, 546]]],
        }
        cfg = {
            "loot_approach_seconds": 0.0, "loot_micro_move_seconds": 0.36,
            "loot_collection_seconds": 0.36, "pickup_burst_delay_seconds": 0.1,
            "loot_micro_move_interval_seconds": 0.35, "loot_micro_move_duration_ms": 120,
        }

        def advance(seconds):
            clock[0] += seconds

        with (
            patch.object(BOT.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(BOT.time, "sleep", side_effect=advance),
            patch.object(BOT, "tap"),
            patch.object(BOT, "swipe") as moved,
        ):
            BOT.collect_world_boss_loot_continuously(
                "adb", "device", device, cfg, BOT.WorldBossRuntime()
            )
        first_pair = [call.args[3] for call in moved.call_args_list[:2]]
        self.assertEqual([[117, 510], [117, 582]], first_pair)
        self.assertTrue(all(call.args[4] == 120 for call in moved.call_args_list))

    def test_loot_approach_timeout_starts_micro_move_despite_continuous_animation(self):
        runtime = BOT.WorldBossRuntime(
            loot_movement_seen=True,
            loot_stationary_frames=0,
        )
        cfg = {"loot_stationary_confirm_frames": 2, "loot_arrival_timeout_seconds": 4.0}
        self.assertIsNone(BOT.loot_approach_arrival_reason(runtime, 3.9, cfg))
        self.assertEqual("approach-timeout", BOT.loot_approach_arrival_reason(runtime, 4.0, cfg))

    def test_world_boss_loot_does_not_contain_auto_off_action(self):
        source = (BOT.ROOT / "tools" / "ldplayer_auto_hunt.py").read_text(encoding="utf-8")
        self.assertNotIn("disable AUTO before continuous world-boss pickup", source)

    def test_world_boss_does_not_cancel_auto_with_manual_attack(self):
        source = (BOT.ROOT / "tools" / "ldplayer_auto_hunt.py").read_text(encoding="utf-8")
        self.assertIn("ensure_auto_active(adb, device, device_boss, logger)", source)
        self.assertNotIn('tap(adb, device, *device_boss["attack_point"])', source)

    def test_world_boss_pickup_approaches_for_four_seconds_before_micro_move(self):
        config = json.loads((BOT.ROOT / "config" / "auto_hunt.json").read_text(encoding="utf-8"))
        self.assertEqual(4.0, config["world_boss"]["loot_approach_seconds"])
        self.assertEqual(3.0, config["world_boss"]["loot_micro_move_seconds"])
        self.assertEqual(20.0, config["world_boss"]["loot_collection_seconds"])
        self.assertEqual(0.0, config["world_boss"]["loot_arrival_wait_seconds"])
        source = (BOT.ROOT / "tools" / "ldplayer_auto_hunt.py").read_text(encoding="utf-8")
        self.assertIn('cfg.get("loot_approach_seconds", 4.0)', source)

    def test_thin_text_filter_rejects_spell_explosion_and_accepts_actual_drops(self):
        config = json.loads((BOT.ROOT / "config" / "auto_hunt.json").read_text(encoding="utf-8"))
        cfg = config["world_boss"]
        live = Image.open(
            BOT.ROOT / "data/bot-evidence/20260905-230123-022355-emulator-5554-world-boss-loot-detected.png"
        ).convert("RGB")
        drops = Image.open(
            BOT.ROOT / "data/bot-evidence/20260905-220138-222278-emulator-5554-world-boss-loot-collection-complete.png"
        ).convert("RGB")
        live_thin = BOT.count_thin_loot_text(live, cfg["loot_region"])
        drop_thin = BOT.count_thin_loot_text(drops, cfg["loot_region"])
        self.assertLess(live_thin, cfg["minimum_thin_loot_text_pixels"])
        self.assertGreaterEqual(drop_thin, cfg["minimum_thin_loot_text_pixels"])

    def test_world_boss_uses_fast_single_frame_drop_polling(self):
        config = json.loads((BOT.ROOT / "config" / "auto_hunt.json").read_text(encoding="utf-8"))
        cfg = config["world_boss"]
        self.assertEqual(1, cfg["loot_confirm_frames"])
        self.assertLessEqual(cfg["combat_poll_interval_seconds"], 0.05)

    def test_loot_background_motion_uses_quietest_terrain_region(self):
        previous = Image.new("RGB", (1280, 720), "black")
        current = previous.copy()
        for x in range(100, 260, 8):
            for y in range(100, 260, 8):
                previous.putpixel((x, y), (255, 255, 255))
                current.putpixel((x + 4, y), (255, 255, 255))
        # The second region is unchanged, representing terrain unaffected by
        # players or spell animation, so stationary camera motion remains zero.
        score = BOT.loot_background_motion_score(
            previous, current, [[100, 100, 300, 300], [700, 100, 900, 300]]
        )
        self.assertEqual(0.0, score)

    def test_loot_background_motion_detects_camera_travel_in_all_regions(self):
        previous = Image.new("RGB", (1280, 720), "black")
        current = Image.new("RGB", (1280, 720), "white")
        score = BOT.loot_background_motion_score(
            previous, current, [[100, 100, 300, 300], [700, 100, 900, 300]]
        )
        self.assertGreater(score, 8.0)



if __name__ == "__main__":
    unittest.main()
