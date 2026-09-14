import importlib.util, json, sys, tempfile, unittest
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch
from PIL import Image, ImageDraw

ROOT = Path(__file__).parents[1]; MODULE_PATH = ROOT / "tools" / "daily_quest_rotation.py"
SPEC = importlib.util.spec_from_file_location("daily_quest_rotation", MODULE_PATH)
ROTATION = importlib.util.module_from_spec(SPEC); sys.modules[SPEC.name] = ROTATION; SPEC.loader.exec_module(ROTATION)

class DailyQuestRotationTest(unittest.TestCase):
    def setUp(self): self.config = json.loads((ROOT / "config" / "daily_quest_rotation.json").read_text(encoding="utf-8"))
    def test_first_three_characters_run_card_draws(self):
        for name in ("마검1", "광전1", "암기2"): self.assertIn("daily_card_relic", ROTATION.tasks_for(self.config, name))
    def test_fourth_character_skips_account_limited_card_draws(self):
        tasks = ROTATION.tasks_for(self.config, "쫄법1"); self.assertIn("daily_claw", tasks); self.assertIn("daily_mail_all", tasks); self.assertIn("clan_adena_donation_5", tasks); self.assertNotIn("daily_card_transform", tasks)
    def test_automatic_policy_excludes_crafting_for_every_character(self):
        for item in self.config["characters"]:
            self.assertNotIn("daily_craft_engraved_box", ROTATION.tasks_for(self.config, item["name"]))

    def test_completed_donation_closes_modal_without_extra_adena_taps(self):
        image = Image.open(ROTATION.ROOT / self.config["donation"]["zero_remaining_reference"]).convert("RGB")
        with patch.object(ROTATION, "adb_screenshot", return_value=image), patch.object(ROTATION, "adb_tap") as tap, patch.object(ROTATION.time, "sleep"):
            self.assertTrue(ROTATION.donate_adena(self.config, "adb"))
        points = [call.args[2] for call in tap.call_args_list]
        self.assertNotIn(self.config["donation"]["adena_button_point"], points)
        self.assertIn(self.config["donation"]["modal_close_point"], points)
    def test_rotation_returns_to_main(self):
        state = ROTATION.new_state(self.config, date(2026, 8, 16)); state.active_character = "쫄법1"; state.completed["쫄법1"] = ROTATION.tasks_for(self.config, "쫄법1"); self.assertEqual("마검1", ROTATION.next_character(self.config, state))
    def test_rotation_refuses_to_leave_incomplete_character(self):
        state = ROTATION.new_state(self.config, date(2026, 8, 16)); state.active_character = "광전1"
        with self.assertRaises(RuntimeError): ROTATION.next_character(self.config, state)
    def test_safe_town_return_retries_every_five_seconds(self):
        safety = self.config["safety"]
        self.assertEqual(5, safety["return_retry_interval_seconds"])
        self.assertTrue(ROTATION.return_retry_due(10.0, None, 5.0))
        self.assertFalse(ROTATION.return_retry_due(14.9, 10.0, 5.0))
        self.assertTrue(ROTATION.return_retry_due(15.0, 10.0, 5.0))
    def test_completed_task_is_persisted(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "state.json"
            with patch.object(ROTATION, "state_path", return_value=path):
                state = ROTATION.new_state(self.config, date(2026, 8, 16)); first = ROTATION.next_task(self.config, state, "광전1")
                state.complete("광전1", first); ROTATION.save_state(self.config, state); loaded = ROTATION.load_state(self.config, date(2026, 8, 16))
                self.assertNotEqual(first, ROTATION.next_task(self.config, loaded, "광전1"))
    def test_switch_sequence_uses_recorded_row(self):
        with patch.object(ROTATION, "adb_tap") as tap, patch.object(ROTATION, "wait_for_character_select"), patch.object(ROTATION, "selected_character_row_visible", return_value=True), patch.object(ROTATION, "wait_for_login_gameplay"), patch.object(ROTATION, "ensure_safe_town") as safe, patch.object(ROTATION.time, "sleep"): ROTATION.switch_character(self.config, "adb", "암기2")
        points = [call.args[2] for call in tap.call_args_list]; self.assertEqual([1235, 43], points[0]); self.assertNotIn([1232, 635], points); self.assertIn([110, 335], points); self.assertEqual([1085, 660], points[-1]); safe.assert_called()
    def test_reward_ready_requires_red_reward_button(self):
        image = Image.new("RGB", (200, 80), "black"); self.assertFalse(ROTATION.reward_ready(image, [0, 0, 200, 80]))
        ImageDraw.Draw(image).rectangle((0, 0, 100, 50), fill=(145, 40, 35)); self.assertTrue(ROTATION.reward_ready(image, [0, 0, 200, 80]))
    def test_start_alt_clan_hard_never_taps_normal_or_auto(self):
        gameplay = Image.new("RGB", (1280, 720), "black")
        draw = ImageDraw.Draw(gameplay); draw.rectangle((88, 41, 319, 58), fill=(190, 30, 25)); draw.rectangle((960, 500, 1040, 590), fill=(210, 120, 25))
        with patch.object(ROTATION, "adb_tap") as tap, patch.object(ROTATION, "adb_screenshot", return_value=gameplay), patch.object(ROTATION.time, "sleep"): ROTATION.start_quest(self.config, "adb", "clan_hard")
        points = [call.args[2] for call in tap.call_args_list]; self.assertIn([1145, 355], points); self.assertNotIn([1145, 270], points); self.assertNotIn([998, 548], points); self.assertEqual([750, 590], points[-1])
    def test_card_draws_buy_three_normal_products(self):
        frame = Image.new("RGB", (1280, 720), "black")
        with patch.object(ROTATION, "require_safe_town"), patch.object(ROTATION, "modal_matches", return_value=True), patch.object(ROTATION, "result_visible", return_value=True), patch.object(ROTATION, "adb_screenshot", return_value=frame), patch.object(ROTATION, "adb_tap") as tap, patch.object(ROTATION, "adb_swipe") as swipe, patch.object(ROTATION.time, "sleep"): ROTATION.buy_daily_card_draws(self.config, "adb")
        points = [call.args[2] for call in tap.call_args_list]
        self.assertIn([810, 270], points); self.assertIn([810, 500], points); self.assertIn([790, 270], points)
        self.assertEqual(3, points.count([750, 523]))
        self.assertEqual(16, swipe.call_count)
    def test_card_draw_price_tiers_follow_character_order(self):
        frame = Image.new("RGB", (1280, 720), "black")
        expected = {
            0: [[810, 270], [810, 500], [790, 270]],
            1: [[1120, 270], [1120, 500], [790, 500]],
            2: [[500, 270], [500, 500], [1120, 270]],
        }
        for character_index, tier_points in expected.items():
            with patch.object(ROTATION, "require_safe_town"), patch.object(ROTATION, "modal_matches", return_value=True), patch.object(ROTATION, "result_visible", return_value=True), patch.object(ROTATION, "adb_screenshot", return_value=frame), patch.object(ROTATION, "adb_tap") as tap, patch.object(ROTATION, "adb_swipe"), patch.object(ROTATION.time, "sleep"):
                ROTATION.buy_daily_card_draws(self.config, "adb", character_index)
            points = [call.args[2] for call in tap.call_args_list]
            for point in tier_points:
                self.assertIn(point, points)
    def test_claw_completion_uses_tight_two_frame_replacement_match(self):
        replacement = self.config["quest"]["completion_replacements"]["daily_claw"]
        self.assertEqual([365, 238, 760, 306], replacement["region"])
        self.assertGreaterEqual(replacement["minimum_foreground_iou"], 0.55)
        self.assertEqual(2, replacement["required_confirmations"])
        reference = ROOT / replacement["reference"]
        mission2 = Image.open(ROOT / "data/auto-hunt/alt-quest-audit-daily.png").convert("RGB")
        mission1 = Image.open(ROOT / "data/auto-hunt/alt-second-daily2.png").convert("RGB")
        self.assertGreater(ROTATION.reference_foreground_iou(mission2, reference, replacement["region"]), 0.55)
        self.assertLess(ROTATION.reference_foreground_iou(mission1, reference, replacement["region"]), 0.55)
    def test_wrong_card_modal_never_confirms_purchase(self):
        frame = Image.new("RGB", (1280, 720), "black")
        with patch.object(ROTATION, "require_safe_town"), patch.object(ROTATION, "modal_matches", return_value=False), patch.object(ROTATION, "adb_screenshot", return_value=frame), patch.object(ROTATION, "adb_tap") as tap, patch.object(ROTATION, "adb_swipe"), patch.object(ROTATION.time, "sleep"):
            self.assertEqual("unavailable", ROTATION.buy_daily_card(self.config, "adb", "daily_card_transform"))
        points = [call.args[2] for call in tap.call_args_list]
        self.assertNotIn([750, 523], points)
        self.assertIn(self.config["card_draws"]["product_modal_close_point"], points)
    def test_upper_card_tiers_verify_common_purchase_modal(self):
        flow = self.config["card_draws"]
        modal = Image.open(ROOT / flow["modal_references"]["daily_card_transform"]).convert("RGB")
        self.assertTrue(ROTATION.purchase_modal_visible(modal, flow))
        self.assertFalse(ROTATION.purchase_modal_visible(Image.new("RGB", (1280, 720), "black"), flow))
    def test_card_modal_templates_distinguish_all_three_products(self):
        flow = self.config["card_draws"]
        for expected, reference in flow["modal_references"].items():
            image = Image.open(ROOT / reference).convert("RGB")
            self.assertTrue(ROTATION.modal_matches(image, flow, expected))
            for different in flow["modal_references"]:
                if different != expected:
                    self.assertFalse(ROTATION.modal_matches(image, flow, different))
    def test_test_device_uses_its_real_character_names(self):
        resolved = ROTATION.apply_device_profile(self.config, "emulator-5556")
        self.assertEqual(["암기1", "쫄법2", "총사2", "투사1"], [item["name"] for item in resolved["characters"]])
        self.assertTrue(resolved["state_file"].endswith("daily-quest-rotation-emulator-5556.json"))
    def test_craft_box_uses_recorded_single_quantity_flow(self):
        active = Image.new("RGB", (1280, 720), "black")
        ImageDraw.Draw(active).rectangle((1050, 610, 1235, 690), fill=(210, 150, 40))
        with patch.object(ROTATION, "require_safe_town"), patch.object(ROTATION, "adb_tap") as tap, patch.object(ROTATION, "adb_screenshot", return_value=active), patch.object(ROTATION.time, "sleep"): ROTATION.craft_engraved_box(self.config, "adb")
        points = [call.args[2] for call in tap.call_args_list]
        self.assertEqual([[1235, 43], [934, 108], [460, 105], [140, 535], [450, 285], [1148, 657], [640, 634]], points)
    def test_craft_without_materials_skips_clicking_craft(self):
        disabled = Image.new("RGB", (1280, 720), "black")
        with patch.object(ROTATION, "require_safe_town"), patch.object(ROTATION, "adb_tap") as tap, patch.object(ROTATION, "adb_screenshot", return_value=disabled), patch.object(ROTATION.time, "sleep"):
            self.assertFalse(ROTATION.craft_engraved_box(self.config, "adb"))
        points = [call.args[2] for call in tap.call_args_list]
        self.assertNotIn([1148, 657], points)
        self.assertEqual([1235, 43], points[-1])
    def test_skipped_task_does_not_block_character_rotation(self):
        state = ROTATION.new_state(self.config, date(2026, 8, 16)); name = state.active_character
        for task in ROTATION.tasks_for(self.config, name): state.skip(name, task, "test")
        self.assertEqual("광전1", ROTATION.next_character(self.config, state))
    def test_empty_mailbox_does_not_tap_receive_button(self):
        empty = Image.new("RGB", (1280, 720), "black")
        with patch.object(ROTATION, "adb_tap") as tap, patch.object(ROTATION, "adb_screenshot", return_value=empty), patch.object(ROTATION.time, "sleep"):
            self.assertFalse(ROTATION.receive_all_mail(self.config, "adb"))
        points = [call.args[2] for call in tap.call_args_list]
        self.assertNotIn([1145, 660], points)
        self.assertEqual([1235, 43], points[-1])
    def test_active_mailbox_receives_all_and_confirms(self):
        active = Image.new("RGB", (1280, 720), "black")
        ImageDraw.Draw(active).rectangle((1035, 610, 1245, 700), fill=(35, 75, 140))
        with patch.object(ROTATION, "adb_tap") as tap, patch.object(ROTATION, "adb_screenshot", return_value=active), patch.object(ROTATION.time, "sleep"):
            self.assertTrue(ROTATION.receive_all_mail(self.config, "adb"))
        points = [call.args[2] for call in tap.call_args_list]
        self.assertIn([1145, 660], points)
        self.assertIn([750, 590], points)
    def test_mail_only_visits_every_character_and_returns_to_main(self):
        config = ROTATION.apply_device_profile(self.config, "emulator-5556")
        names = [item["name"] for item in config["characters"]]
        with patch.object(ROTATION, "acquire_device_lock") as acquire, patch.object(ROTATION, "switch_character") as switch, patch.object(ROTATION, "ensure_safe_town"), patch.object(ROTATION, "receive_all_mail", return_value=True):
            acquire.return_value.unlink = Mock()
            result = ROTATION.run_mail_only(config, "adb")
        self.assertEqual(set(names), set(result))
        self.assertEqual([names[0], names[1], names[2], names[3], names[0]], [call.args[2] for call in switch.call_args_list])

if __name__ == "__main__": unittest.main()
