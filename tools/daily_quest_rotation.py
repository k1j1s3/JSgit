#!/usr/bin/env python3
"""Persistent policy and recorded switching for four-character daily quests."""

from __future__ import annotations
import argparse, copy, io, json, logging, os, subprocess, time
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from PIL import Image, ImageChops, ImageStat

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG = ROOT / "config" / "daily_quest_rotation.json"

def image_pixels(image: Image.Image):
    """Use Pillow's non-deprecated flat pixel iterator when available."""
    flattened = getattr(image, "get_flattened_data", None)
    return flattened() if flattened else image.getdata()

class FatalAutomationError(RuntimeError):
    """Stop the whole character rotation when the gameplay HUD cannot be verified."""

@dataclass
class RotationState:
    day: str
    active_character: str
    completed: dict[str, list[str]] = field(default_factory=dict)
    skipped: dict[str, dict[str, str]] = field(default_factory=dict)
    version: int = 2
    def complete(self, character: str, task: str) -> None:
        tasks = self.completed.setdefault(character, [])
        if task not in tasks: tasks.append(task)
    def skip(self, character: str, task: str, reason: str) -> None:
        self.skipped.setdefault(character, {})[task] = reason

def new_state(config: dict, today: date | None = None) -> RotationState:
    chars = config["characters"]
    return RotationState((today or date.today()).isoformat(), chars[0]["name"], {c["name"]: [] for c in chars}, {c["name"]: {} for c in chars})

def state_path(config: dict) -> Path: return ROOT / config["state_file"]

def load_state(config: dict, today: date | None = None) -> RotationState:
    expected = (today or date.today()).isoformat()
    try:
        payload = json.loads(state_path(config).read_text(encoding="utf-8"))
        if payload.get("version") != 2:
            return new_state(config, today)
        state = RotationState(**payload)
        if state.day == expected and state.version == 2: return state
    except (FileNotFoundError, OSError, ValueError, TypeError, json.JSONDecodeError): pass
    return new_state(config, today)

def save_state(config: dict, state: RotationState) -> None:
    path = state_path(config); path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"day": state.day, "active_character": state.active_character, "completed": state.completed, "skipped": state.skipped, "version": state.version}
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)

def character(config: dict, name: str) -> dict:
    for item in config["characters"]:
        if item["name"] == name: return item
    raise ValueError(f"unknown character: {name}")

def apply_device_profile(config: dict, device: str) -> dict:
    resolved = copy.deepcopy(config)
    resolved["device"] = device
    for key, value in resolved.get("device_profiles", {}).get(device, {}).items():
        resolved[key] = copy.deepcopy(value)
    original = Path(resolved["state_file"])
    resolved["state_file"] = str(original.with_name(f"{original.stem}-{device}{original.suffix}"))
    return resolved

def tasks_for(config: dict, name: str) -> list[str]:
    item = character(config, name)
    tasks = list(config["task_policy"][item["role"]])
    index = [entry["name"] for entry in config["characters"]].index(name)
    if index >= int(config.get("card_draws", {}).get("eligible_character_count", 3)):
        tasks = [task for task in tasks if not task.startswith("daily_card_")]
    return tasks

def next_task(config: dict, state: RotationState, name: str | None = None) -> str | None:
    selected = name or state.active_character
    done = set(state.completed.get(selected, [])) | set(state.skipped.get(selected, {}))
    return next((task for task in tasks_for(config, selected) if task not in done), None)

def next_character(config: dict, state: RotationState) -> str:
    done = set(state.completed.get(state.active_character, [])) | set(state.skipped.get(state.active_character, {}))
    pending = [task for task in tasks_for(config, state.active_character) if task not in done]
    if pending:
        raise RuntimeError(f"cannot switch from {state.active_character}; pending: {','.join(pending)}")
    names = [item["name"] for item in config["characters"]]; index = names.index(state.active_character)
    return names[(index + 1) % len(names)]

def adb_tap(adb: str, device: str, point: list[int]) -> None:
    subprocess.run([adb, "-s", device, "shell", "input", "tap", str(point[0]), str(point[1])], check=True, capture_output=True, timeout=20)

def adb_swipe(adb: str, device: str, gesture: list) -> None:
    start, end, duration = gesture
    subprocess.run([adb, "-s", device, "shell", "input", "swipe", str(start[0]), str(start[1]), str(end[0]), str(end[1]), str(duration)], check=True, capture_output=True, timeout=20)

def require_safe_town(config: dict, adb: str) -> None:
    """Never open shops or crafting while monsters can attack the character."""
    import ldplayer_auto_hunt as hunt
    flow = config.get("safety", {})
    image = adb_screenshot(adb, config["device"])
    safe = hunt.count_safe_zone_color(image, flow.get("zone_region", [1070, 285, 1265, 345]))
    if safe < int(flow.get("minimum_safe_pixels", 100)):
        raise FatalAutomationError(f"town-only action refused outside safety zone device={config['device']} safe={safe}")

def return_retry_due(now: float, last_attempt: float | None, interval: float) -> bool:
    return last_attempt is None or now - last_attempt >= interval

def ensure_safe_town(config: dict, adb: str) -> None:
    """Close quest UI and retry return until town and HP recovery are verified."""
    import ldplayer_auto_hunt as hunt
    device = config["device"]; safety = config.get("safety", {}); switch = config["switch"]
    logger = logging.getLogger(f"daily.{device}")
    zone = safety.get("zone_region", [1070, 285, 1265, 345])
    minimum = int(safety.get("minimum_safe_pixels", 100))
    target_hp = float(safety.get("minimum_town_hp_ratio", .9))
    deadline = time.monotonic() + float(safety.get("town_recovery_timeout_seconds", 180))
    retry_interval = float(safety.get("return_retry_interval_seconds", 5.0))
    minimum_hud_hp = float(config["quest"].get("minimum_gameplay_hp_pixels_ratio", .05))
    last_attempt = None
    attempt = 0
    while time.monotonic() < deadline:
        image = adb_screenshot(adb, device)
        safe = hunt.count_safe_zone_color(image, zone)
        hp = measure_hp(image, config["quest"]["hp_region"])
        if safe >= minimum and hp >= target_hp:
            logger.info("daily safe-town recovery verified attempts=%s safe=%s hp=%.3f", attempt, safe, hp)
            return
        now = time.monotonic()
        if safe < minimum and return_retry_due(now, last_attempt, retry_interval):
            # The quest panel often remains over the field after claiming the
            # reward. A return tap beneath it is ignored, which caused the old
            # implementation to wait for three minutes without trying again.
            if hunt.is_main_menu_open(image, [900, 80, 1270, 680]):
                adb_tap(adb, device, switch["menu_point"]); time.sleep(.5)
            elif hp < minimum_hud_hp:
                adb_tap(adb, device, config["quest"]["close_point"]); time.sleep(.5)
            adb_tap(adb, device, switch["return_point"])
            attempt += 1
            last_attempt = now
            logger.warning("daily return attempt %s issued safe=%s hp=%.3f", attempt, safe, hp)
        time.sleep(1)
    raise FatalAutomationError(
        f"safe town recovery timed out device={device} attempts={attempt}"
    )

def modal_matches(image: Image.Image, flow: dict, task: str) -> bool:
    reference = ROOT / flow["modal_references"][task]
    if not reference.exists():
        return False
    region = flow.get("modal_reference_region", [420, 120, 870, 490])
    return reference_region_similarity(image, reference, region) >= float(flow.get("minimum_modal_similarity", .92))

def purchase_modal_visible(image: Image.Image, flow: dict) -> bool:
    """Verify the common blue purchase-confirm button for upper card tiers."""
    region = flow.get("purchase_confirm_region", [640, 495, 855, 550])
    blue = sum(
        1 for r, g, b in image_pixels(image.crop(tuple(region)))
        if b >= 70 and b >= r * 1.15 and b >= g * 1.05
    )
    return blue >= int(flow.get("minimum_purchase_confirm_blue_pixels", 5000))

def result_visible(image: Image.Image, flow: dict) -> bool:
    region = flow.get("result_title_region", [500, 45, 780, 130])
    orange = sum(1 for r, g, b in image_pixels(image.crop(tuple(region))) if r >= 120 and g >= 55 and r >= g * 1.15 and g >= b * 1.1)
    return orange >= int(flow.get("minimum_result_title_orange_pixels", 1200))

def buy_daily_card(config: dict, adb: str, task: str, character_index: int = 0) -> str:
    """Buy the verified card product assigned to this character's price tier.

    Returns purchased, unavailable, or raises before a wrong-product purchase.
    """
    flow = config["card_draws"]; device = config["device"]
    tiers = flow["price_tiers"]
    if not 0 <= character_index < len(tiers):
        raise FatalAutomationError(f"no card price tier for character index={character_index}")
    tier = tiers[character_index]
    require_safe_town(config, adb)
    adb_tap(adb, device, flow["shop_point"]); time.sleep(1.5)
    adb_tap(adb, device, flow["card_tab_point"]); time.sleep(.8)
    for _ in range(int(flow.get("normalize_right_count", 4))):
        adb_swipe(adb, device, flow["list_swipe_right"]); time.sleep(.25)
    adb_swipe(adb, device, flow["list_swipe_left"]); time.sleep(.7)
    if task == "daily_card_relic":
        adb_swipe(adb, device, flow["list_swipe_left"]); time.sleep(.8)
    point = tier["product_points"][task]
    adb_tap(adb, device, point); time.sleep(.8)
    frame = adb_screenshot(adb, device)
    verified_modal = (
        modal_matches(frame, flow, task)
        if character_index == 0
        else purchase_modal_visible(frame, flow)
    )
    if not verified_modal:
        # A daily 1/1 product no longer opens its purchase modal.  Close the
        # shop and skip safely; never press the generic confirmation coordinate.
        adb_tap(adb, device, flow["product_modal_close_point"]); time.sleep(.5)
        adb_tap(adb, device, flow["result_close_point"]); time.sleep(.5)
        return "unavailable"
    adb_tap(adb, device, flow["purchase_confirm_point"]); time.sleep(3)
    if not result_visible(adb_screenshot(adb, device), flow):
        raise FatalAutomationError(f"verified {task} purchase did not reach result screen")
    adb_tap(adb, device, flow["reveal_all_point"]); time.sleep(2)
    adb_tap(adb, device, flow["result_close_point"]); time.sleep(.8)
    return "purchased"

def buy_daily_card_draws(config: dict, adb: str, character_index: int = 0) -> dict[str, str]:
    return {task: buy_daily_card(config, adb, task, character_index) for task in (
        "daily_card_transform", "daily_card_doll", "daily_card_relic"
    )}

def count_orange(image: Image.Image, region: list[int]) -> int:
    return sum(1 for r, g, b in image_pixels(image.crop(tuple(region))) if r >= 120 and r >= g * 1.15 and g >= b * 1.25)

def craft_engraved_box(config: dict, adb: str) -> bool:
    """Craft exactly one upper-grade engraved equipment box."""
    flow = config["craft_engraved_box"]; device = config["device"]
    require_safe_town(config, adb)
    for key, delay in (("menu_point", .5), ("craft_point", 2), ("other_tab_point", 1),
                       ("box_category_point", 1), ("item_point", 1)):
        adb_tap(adb, device, flow[key]); time.sleep(delay)
    image = adb_screenshot(adb, device)
    if count_orange(image, flow["craft_button_region"]) < int(flow.get("minimum_craft_button_orange_pixels", 250)):
        adb_tap(adb, device, flow["close_point"])
        return False
    adb_tap(adb, device, flow["craft_button_point"]); time.sleep(float(flow.get("result_wait_seconds", 6)))
    adb_tap(adb, device, flow["result_confirm_point"]); time.sleep(1)
    return True

def adb_screenshot(adb: str, device: str) -> Image.Image:
    result = subprocess.run([adb, "-s", device, "exec-out", "screencap", "-p"], check=True, capture_output=True, timeout=20)
    return Image.open(io.BytesIO(result.stdout)).convert("RGB")

def reward_ready(image: Image.Image, region: list[int], minimum_red_pixels: int = 1200) -> bool:
    red = 0
    for r, g, b in image_pixels(image.crop(tuple(region))):
        if r >= 105 and r >= g * 1.35 and r >= b * 1.25: red += 1
    return red >= minimum_red_pixels

def reference_region_similarity(image: Image.Image, reference_path: Path, region: list[int]) -> float:
    reference = Image.open(reference_path).convert("RGB")
    difference = ImageChops.difference(image.crop(tuple(region)).convert("RGB"), reference.crop(tuple(region)))
    return 1.0 - sum(ImageStat.Stat(difference).mean) / (3 * 255)

def reference_foreground_iou(image: Image.Image, reference_path: Path, region: list[int]) -> float:
    """Compare only bright Korean quest glyphs, excluding the shared brown panel."""
    reference = Image.open(reference_path).convert("RGB").crop(tuple(region))
    current = image.crop(tuple(region)).convert("RGB")
    def foreground(pixel: tuple[int, int, int]) -> bool:
        r, g, b = pixel
        gold = r > 145 and g > 105 and b < 120 and r > g * 1.15
        white = min(r, g, b) > 150 and max(r, g, b) - min(r, g, b) < 65
        return gold or white
    reference_mask = [foreground(pixel) for pixel in image_pixels(reference)]
    current_mask = [foreground(pixel) for pixel in image_pixels(current)]
    intersection = sum(a and b for a, b in zip(reference_mask, current_mask))
    union = sum(a or b for a, b in zip(reference_mask, current_mask))
    return intersection / max(1, union)

def quest_replacement_visible(config: dict, adb: str, task: str, logger: logging.Logger) -> bool:
    quest = config["quest"]; replacement = quest.get("completion_replacements", {}).get(task)
    if not replacement: return False
    adb_tap(adb, config["device"], quest["icon_point"]); time.sleep(.8)
    adb_tap(adb, config["device"], quest["mission_tab_point"]); time.sleep(.5)
    if quest_progress_complete_visible(config, adb, task, logger):
        region = quest["reward_button_regions"][task]
        adb_tap(adb, config["device"], [(region[0] + region[2]) // 2, (region[1] + region[3]) // 2])
        time.sleep(1)
        adb_tap(adb, config["device"], quest["close_point"]); time.sleep(.8)
        logger.info("%s preflight completed because numeric progress reached the target", task)
        return True
    reference_path = ROOT / replacement["reference"]
    visible = False
    if reference_path.exists():
        required = int(replacement.get("required_confirmations", 2))
        minimum = float(replacement.get("minimum_foreground_iou", .55))
        confirmations = 0
        for attempt in range(required):
            similarity = reference_foreground_iou(adb_screenshot(adb, config["device"]), reference_path, replacement["region"])
            logger.info("%s preflight replacement foreground-iou=%.3f", task, similarity)
            if similarity < minimum:
                break
            confirmations += 1
            if attempt + 1 < required:
                time.sleep(float(replacement.get("confirmation_interval_seconds", .6)))
        visible = confirmations >= required
    adb_tap(adb, config["device"], quest["close_point"]); time.sleep(.8)
    return visible

def quest_progress_complete_visible(config: dict, adb: str, task: str, logger: logging.Logger) -> bool:
    """Verify a task's numeric completion text (for example 10/10)."""
    rule = config["quest"].get("progress_completion", {}).get(task)
    if not rule:
        return False
    reference_path = ROOT / rule["reference"]
    if not reference_path.exists():
        return False
    required = int(rule.get("required_confirmations", 2))
    minimum = float(rule.get("minimum_similarity", .96))
    for attempt in range(required):
        score = reference_region_similarity(
            adb_screenshot(adb, config["device"]), reference_path, rule["region"]
        )
        logger.info("%s numeric-completion similarity=%.3f", task, score)
        if score < minimum:
            return False
        if attempt + 1 < required:
            time.sleep(float(rule.get("confirmation_interval_seconds", .5)))
    return True

def measure_hp(image: Image.Image, region: list[int]) -> float:
    import ldplayer_auto_hunt as hunt
    return hunt.measure_hp(image, region)

def auto_active(image: Image.Image, region: list[int], minimum: int) -> bool:
    orange = sum(1 for r, g, b in image_pixels(image.crop(tuple(region))) if r >= 110 and g >= 45 and r >= g * 1.15 and g >= b * 1.20)
    return orange >= minimum

def wait_for_gameplay_and_enable_auto(config: dict, adb: str) -> None:
    quest = config["quest"]; device = config["device"]
    deadline = time.monotonic() + float(quest.get("gameplay_verify_timeout_seconds", 12))
    time.sleep(float(quest.get("gameplay_initial_delay_seconds", .4)))
    while time.monotonic() < deadline:
        image = adb_screenshot(adb, device)
        if measure_hp(image, quest["hp_region"]) >= float(quest.get("minimum_gameplay_hp_pixels_ratio", .05)):
            if not auto_active(image, quest["auto_region"], int(quest.get("minimum_auto_orange_pixels", 100))):
                adb_tap(adb, device, quest["auto_point"])
            return
        time.sleep(.15)
    raise FatalAutomationError(f"gameplay HUD not found after quest teleport device={device}")

def wait_for_login_gameplay(config: dict, adb: str) -> None:
    quest = config["quest"]; device = config["device"]
    deadline = time.monotonic() + float(config["switch"].get("login_verify_timeout_seconds", 25))
    while time.monotonic() < deadline:
        if measure_hp(adb_screenshot(adb, device), quest["hp_region"]) >= float(quest.get("minimum_gameplay_hp_pixels_ratio", .05)):
            return
        time.sleep(.5)
    raise FatalAutomationError(f"gameplay HUD not found after character login device={device}")

def selected_character_row_visible(config: dict, adb: str, target: dict) -> bool:
    image = adb_screenshot(adb, config["device"])
    x, y = target["row_point"]
    region = target.get("row_region", [130, y - 38, 490, y + 38])
    red = sum(1 for r, g, b in image_pixels(image.crop(tuple(region))) if r >= 90 and r >= g * 1.45 and r >= b * 1.25)
    return red >= int(config["switch"].get("minimum_selected_row_red_pixels", 500))

def wait_for_character_select(config: dict, adb: str) -> None:
    flow = config["switch"]; reference_path = ROOT / flow["selection_reference"]
    reference = Image.open(reference_path).convert("RGB")
    deadline = time.monotonic() + float(flow.get("selection_screen_timeout_seconds", 20))
    while time.monotonic() < deadline:
        image = adb_screenshot(adb, config["device"])
        scores = [reference_region_similarity(image, reference_path, region) for region in flow["selection_reference_regions"]]
        if min(scores) >= float(flow.get("minimum_selection_screen_similarity", .75)):
            return
        time.sleep(.5)
    raise FatalAutomationError(f"character selection screen not found device={config['device']}")

def start_quest(config: dict, adb: str, task: str) -> None:
    """Open the proper quest tab and use 바로 가기 without toggling AUTO blindly."""
    quest = config["quest"]; device = config["device"]
    adb_tap(adb, device, quest["icon_point"]); time.sleep(.8)
    adb_tap(adb, device, quest["clan_tab_point"] if task.startswith("clan_") else quest["mission_tab_point"]); time.sleep(.5)
    adb_tap(adb, device, quest["go_points"][task]); time.sleep(.8)
    adb_tap(adb, device, quest["teleport_confirm_point"])
    wait_for_gameplay_and_enable_auto(config, adb)

def donation_zero_remaining_visible(config: dict, image: Image.Image) -> bool:
    flow = config["donation"]
    reference = ROOT / flow["zero_remaining_reference"]
    return reference.exists() and reference_region_similarity(
        image, reference, flow["remaining_count_region"]
    ) >= float(flow.get("minimum_zero_remaining_similarity", .94))


def donate_adena(config: dict, adb: str) -> bool:
    """Donate until the verified remaining-count state reaches zero."""
    donation = config["donation"]; device = config["device"]
    adb_tap(adb, device, donation["menu_point"]); time.sleep(.6)
    adb_tap(adb, device, donation["clan_point"]); time.sleep(1.5)
    adb_tap(adb, device, donation["donation_page_point"]); time.sleep(.8)
    complete = donation_zero_remaining_visible(config, adb_screenshot(adb, device))
    if not complete:
        for _ in range(int(donation["count"])):
            adb_tap(adb, device, donation["adena_button_point"])
            time.sleep(float(donation["tap_delay_seconds"]))
        complete = donation_zero_remaining_visible(config, adb_screenshot(adb, device))
    adb_tap(adb, device, donation["modal_close_point"]); time.sleep(.5)
    adb_tap(adb, device, donation["close_point"]); time.sleep(.8)
    return complete

def receive_all_mail(config: dict, adb: str) -> bool:
    """Receive all mail only when the bottom action button is visibly active."""
    flow = config["mailbox"]; device = config["device"]
    adb_tap(adb, device, flow["menu_point"]); time.sleep(.6)
    adb_tap(adb, device, flow["mailbox_point"]); time.sleep(1.0)
    image = adb_screenshot(adb, device)
    region = flow["receive_all_button_region"]
    active_pixels = sum(
        1 for r, g, b in image_pixels(image.crop(tuple(region)))
        if (b >= 65 and b >= r * 1.08) or (r >= 105 and g >= 70 and r >= b * 1.20)
    )
    received = active_pixels >= int(flow.get("minimum_active_button_pixels", 500))
    if received:
        adb_tap(adb, device, flow["receive_all_point"]); time.sleep(.8)
        adb_tap(adb, device, flow["confirm_point"]); time.sleep(1.0)
    adb_tap(adb, device, flow["close_point"]); time.sleep(.8)
    return received

def switch_character(config: dict, adb: str, target_name: str) -> None:
    target = character(config, target_name); flow = config["switch"]; device = config["device"]
    # Every caller first brings the character to a verified safety zone.  The
    # old unconditional return-slot tap could open a quest teleport dialog on
    # characters whose last shortcut differs, preventing restart entirely.
    ensure_safe_town(config, adb)
    sequence = [(flow["menu_point"], .8), (flow["restart_point"], .8),
                (flow["character_select_confirm_point"], .5)]
    for point, delay in sequence: adb_tap(adb, device, point); time.sleep(float(delay))
    wait_for_character_select(config, adb)
    adb_tap(adb, device, target["row_point"]); time.sleep(float(flow["selection_wait_seconds"]))
    selection_deadline = time.monotonic() + float(flow.get("selected_row_verify_timeout_seconds", 5))
    selected = False
    while time.monotonic() < selection_deadline:
        if selected_character_row_visible(config, adb, target):
            selected = True
            break
        time.sleep(.25)
    if not selected:
        raise FatalAutomationError(f"character row selection not verified target={target_name} device={device}")
    adb_tap(adb, device, flow["enter_point"]); time.sleep(float(flow["login_wait_seconds"]))
    wait_for_login_gameplay(config, adb)
    ensure_safe_town(config, adb)

def describe(config: dict, state: RotationState) -> str:
    lines = [f"day={state.day} active={state.active_character}"]
    for item in config["characters"]:
        done = set(state.completed.get(item["name"], [])) | set(state.skipped.get(item["name"], {}))
        pending = [t for t in tasks_for(config, item["name"]) if t not in done]
        lines.append(f"{item['name']} ({item['role']}): pending={','.join(pending) or 'none'}")
    return "\n".join(lines)

def wait_for_quest_reward(config: dict, adb: str, task: str, logger: logging.Logger) -> bool:
    quest = config["quest"]; device = config["device"]
    deadline = time.monotonic() + float(quest.get("task_timeout_seconds", 10800))
    interval = float(quest.get("reward_check_interval_seconds", 20))
    progress_region = quest.get("progress_regions", {}).get(task)
    previous_progress = None
    last_progress_change = time.monotonic()
    stall_seconds = float(quest.get("progress_stall_seconds", 600))
    difference_threshold = float(quest.get("progress_change_mean_threshold", 2.0))
    replacement_confirmations = 0
    while time.monotonic() < deadline:
        time.sleep(interval)
        adb_tap(adb, device, quest["icon_point"]); time.sleep(.8)
        adb_tap(adb, device, quest["mission_tab_point"]); time.sleep(.5)
        image = adb_screenshot(adb, device)
        region = quest["reward_button_regions"][task]
        if quest_progress_complete_visible(config, adb, task, logger):
            adb_tap(adb, device, [(region[0] + region[2]) // 2, (region[1] + region[3]) // 2])
            time.sleep(1)
            adb_tap(adb, device, quest["close_point"])
            logger.info("%s completed because its numeric progress reached the target", task)
            return True
        replacement = quest.get("completion_replacements", {}).get(task)
        if replacement:
            reference_path = ROOT / replacement["reference"]
            if reference_path.exists():
                similarity = reference_foreground_iou(image, reference_path, replacement["region"])
                logger.info("%s replacement foreground-iou=%.3f", task, similarity)
                if similarity >= float(replacement.get("minimum_foreground_iou", .55)):
                    replacement_confirmations += 1
                    if replacement_confirmations >= int(replacement.get("required_confirmations", 2)):
                        adb_tap(adb, device, quest["close_point"]); time.sleep(.8)
                        logger.info("%s completed because its row changed to the chained mission", task)
                        return True
                else:
                    replacement_confirmations = 0
        if not replacement and reward_ready(image, region, int(quest.get("minimum_reward_red_pixels", 1200))):
            adb_tap(adb, device, [(region[0] + region[2]) // 2, (region[1] + region[3]) // 2])
            time.sleep(1); adb_tap(adb, device, quest["close_point"])
            return True
        if progress_region:
            current_progress = image.crop(tuple(progress_region)).convert("L")
            if previous_progress is None:
                previous_progress = current_progress.copy()
                last_progress_change = time.monotonic()
            else:
                old = previous_progress.tobytes(); new = current_progress.tobytes()
                mean_difference = sum(abs(a - b) for a, b in zip(old, new)) / max(1, len(old))
                if mean_difference >= difference_threshold:
                    previous_progress = current_progress.copy()
                    last_progress_change = time.monotonic()
        adb_tap(adb, device, quest["close_point"])
        # Opening the quest panel can leave AUTO disabled (observed on the
        # gunslinger while waiting for the claw counter).  A quest character
        # must never remain idle in the field, so verify the gameplay HUD and
        # restore AUTO after every polling cycle, not only after teleporting.
        wait_for_gameplay_and_enable_auto(config, adb)
        if progress_region and time.monotonic() - last_progress_change >= stall_seconds:
            logger.warning("%s progress unchanged for %.0fs; routing back to quest area", task, stall_seconds)
            start_quest(config, adb, task)
            previous_progress = None
            last_progress_change = time.monotonic()
        logger.info("waiting for %s completion", task)
    return False

def set_quest_marker(config: dict, enabled: bool) -> None:
    marker = ROOT / config.get("quest_mode_marker", "data/auto-hunt/quest-mode.json")
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"enabled": enabled, "mode": "daily-quests", "updated_at": time.time()}), encoding="utf-8")

def acquire_device_lock(config: dict) -> Path:
    lock = ROOT / "data" / "auto-hunt" / f"daily-quest-{config['device']}.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    if lock.exists() and time.time() - lock.stat().st_mtime > 4 * 3600:
        lock.unlink()
    try:
        descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        raise FatalAutomationError(f"another quest controller already owns device={config['device']}") from exc
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump({"pid": os.getpid(), "started_at": time.time()}, stream)
    return lock

def run_all(config: dict, adb: str, manage_marker: bool = True) -> RotationState:
    logger = logging.getLogger(f"daily.{config['device']}")
    lock = acquire_device_lock(config)
    state = load_state(config)
    if manage_marker: set_quest_marker(config, True)
    try:
        characters = config["characters"]
        active_index = next((i for i, item in enumerate(characters) if item["name"] == state.active_character), 0)
        remaining_characters = characters[active_index:]
        for index, item in enumerate(remaining_characters):
            name = item["name"]
            if state.active_character != name:
                switch_character(config, adb, name); state.active_character = name; save_state(config, state)
            ensure_safe_town(config, adb)
            pending = []
            while (task := next_task(config, state, name)) is not None:
                try:
                    if task.startswith("daily_card_"):
                        ensure_safe_town(config, adb)
                        character_index = next(
                            i for i, entry in enumerate(config["characters"])
                            if entry["name"] == name
                        )
                        result = buy_daily_card(config, adb, task, character_index)
                        if result == "purchased":
                            state.complete(name, task)
                        else:
                            state.skip(name, task, "daily-product-unavailable-already-bought-or-limit-used")
                    elif task == "daily_mail_all":
                        ensure_safe_town(config, adb)
                        receive_all_mail(config, adb)
                        # An empty inbox is also a successfully completed check.
                        state.complete(name, task)
                    elif task == "clan_adena_donation_5":
                        ensure_safe_town(config, adb)
                        if donate_adena(config, adb):
                            state.complete(name, task)
                        else:
                            state.skip(name, task, "five-donations-not-verified")
                    elif task == "daily_craft_engraved_box":
                        ensure_safe_town(config, adb)
                        if craft_engraved_box(config, adb): state.complete(name, task)
                        else: state.skip(name, task, "materials-or-active-craft-button-not-found")
                    elif task == "daily_claw":
                        if quest_replacement_visible(config, adb, task, logger):
                            state.complete(name, task)
                            save_state(config, state)
                            continue
                        start_quest(config, adb, task)
                        if wait_for_quest_reward(config, adb, task, logger): state.complete(name, task)
                        else: state.skip(name, task, "quest-timeout")
                    else:
                        state.skip(name, task, "unsupported-task")
                except FatalAutomationError:
                    logger.critical("unsafe screen state; aborting the entire rotation", exc_info=True)
                    raise
                except Exception as exc:
                    state.skip(name, task, f"action-error:{type(exc).__name__}")
                    logger.exception("task skipped character=%s task=%s", name, task)
                save_state(config, state)
            if index + 1 < len(remaining_characters):
                target = remaining_characters[index + 1]["name"]
                switch_character(config, adb, target); state.active_character = target; save_state(config, state)
        main_name = config["characters"][0]["name"]
        if state.active_character != main_name:
            switch_character(config, adb, main_name); state.active_character = main_name; save_state(config, state)
        resume_normal_hunting(config, adb, logger)
        return state
    finally:
        if manage_marker: set_quest_marker(config, False)
        lock.unlink(missing_ok=True)

def run_mail_only(config: dict, adb: str) -> dict[str, bool]:
    """Visit every configured character, receive mail, and return to main."""
    logger = logging.getLogger(f"mail.{config['device']}")
    lock = acquire_device_lock(config)
    characters = config["characters"]
    main_name = characters[0]["name"]
    results: dict[str, bool] = {}
    try:
        # Daily state may be stale; explicitly begin from the first character.
        switch_character(config, adb, main_name)
        for index, item in enumerate(characters):
            name = item["name"]
            ensure_safe_town(config, adb)
            results[name] = receive_all_mail(config, adb)
            logger.info("mail checked character=%s received=%s", name, results[name])
            if index + 1 < len(characters):
                switch_character(config, adb, characters[index + 1]["name"])
        switch_character(config, adb, main_name)
        logger.info("mail-only rotation complete; returned to main character=%s", main_name)
        return results
    finally:
        lock.unlink(missing_ok=True)

def resume_normal_hunting(config: dict, adb: str, logger: logging.Logger | None = None) -> bool:
    """Use the proven normal recovery route after a daily rotation leaves town."""
    import ldplayer_auto_hunt as hunt
    log = logger or logging.getLogger(f"daily.resume.{config['device']}")
    auto_path = ROOT / "config" / "auto_hunt.json"
    auto_config = json.loads(auto_path.read_text(encoding="utf-8"))
    raw = next(item for item in auto_config["devices"] if item["device"] == config["device"])
    device_cfg = hunt.resolve_device_config(auto_config, raw)
    frame = hunt.screenshot(adb, config["device"])
    hp = hunt.measure_hp(frame, device_cfg["regions"]["hp_bar"])
    if hp <= .05:
        raise FatalAutomationError(f"cannot resume hunting without gameplay HUD device={config['device']}")
    result = hunt.recover_and_resume(adb, config["device"], device_cfg, log)
    return result is not None

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__); parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--show-plan", action="store_true"); parser.add_argument("--switch-to"); parser.add_argument("--donate-adena", action="store_true"); parser.add_argument("--resume-hunting", action="store_true"); parser.add_argument("--run-all", action="store_true"); parser.add_argument("--mail-only", action="store_true"); parser.add_argument("--no-marker", action="store_true"); parser.add_argument("--device"); parser.add_argument("--adb", default=r"C:\LDPlayer\LDPlayer9\adb.exe")
    args = parser.parse_args(); config = json.loads(args.config.read_text(encoding="utf-8"))
    if args.device:
        config = apply_device_profile(config, args.device)
    state = load_state(config)
    if args.switch_to:
        switch_character(config, args.adb, args.switch_to); state.active_character = args.switch_to; save_state(config, state)
    if args.donate_adena:
        if donate_adena(config, args.adb): state.complete(state.active_character, "clan_adena_donation_5")
        else: state.skip(state.active_character, "clan_adena_donation_5", "five-donations-not-verified")
        save_state(config, state)
    if args.resume_hunting:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
        resume_normal_hunting(config, args.adb)
    if args.mail_only:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
        print(json.dumps(run_mail_only(config, args.adb), ensure_ascii=False))
    if args.run_all:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
        logger = logging.getLogger(f"daily.{config['device']}")
        attempts = int(config.get("fatal_retry_attempts", 2))
        for attempt in range(1, attempts + 1):
            try:
                state = run_all(config, args.adb, manage_marker=not args.no_marker)
                break
            except FatalAutomationError:
                logger.exception("daily rotation attempt %d/%d failed", attempt, attempts)
                if attempt < attempts:
                    time.sleep(float(config.get("fatal_retry_delay_seconds", 3)))
                    continue
                # Never leave a character idle just because the optional daily
                # workflow failed.  Release quest mode and hand control back to
                # the proven normal recovery/hunting route.
                if not args.no_marker:
                    set_quest_marker(config, False)
                try:
                    resume_normal_hunting(config, args.adb, logger)
                    logger.warning("daily rotation abandoned; normal hunting resumed")
                except Exception:
                    logger.exception("daily rotation and normal-hunting fallback both failed")
                state = load_state(config)
    print(describe(config, state))

if __name__ == "__main__": main()
