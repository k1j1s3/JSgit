#!/usr/bin/env python3
"""Screen-driven safety automation for the local Lineage M test server.

The tool intentionally uses only ADB screenshots and taps.  It does not inject
code into the game process or inspect game memory.  A PvP threat is declared
only when a meaningful HP drop and a nearby cyan player-name signal occur in
the same short time window.
"""

from __future__ import annotations

import argparse
import copy
import ctypes
import io
import json
import logging
import random
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
from PIL import Image, ImageChops, ImageStat


ROOT = Path(__file__).resolve().parents[1]
SHUTDOWN_REQUEST = ROOT / "data" / "auto-hunt" / "shutdown-request"
DEFAULT_CONFIG = ROOT / "config" / "auto_hunt.json"
_manual_pause_until = 0.0
_manual_pause_lock = threading.Lock()
_adb_input_lock = threading.Lock()
_instance_mutex_handles: list[int] = []


def acquire_device_instance_lock(device: str) -> bool:
    """Prevent two independent workers from controlling the same emulator."""
    if sys.platform != "win32":
        return True
    safe_device = "".join(ch if ch.isalnum() else "_" for ch in device)
    handle = ctypes.windll.kernel32.CreateMutexW(
        None, False, f"Local\\LineageMAutoHunt_{safe_device}"
    )
    if not handle:
        raise OSError("CreateMutexW failed")
    if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        ctypes.windll.kernel32.CloseHandle(handle)
        return False
    _instance_mutex_handles.append(handle)
    return True


def manual_control_active(now: float | None = None) -> bool:
    with _manual_pause_lock:
        return (time.monotonic() if now is None else now) < _manual_pause_until


class ManualInputMonitor:
    """Pause ADB actions while a real mouse button is used in LDPlayer."""

    def __init__(self, cfg: dict):
        self.enabled = bool(cfg.get("enabled", True)) and sys.platform == "win32"
        self.pause_seconds = float(cfg.get("pause_after_input_seconds", 10.0))
        self.title_keywords = tuple(
            str(value).lower() for value in cfg.get("window_title_keywords", ["LDPlayer"])
        )
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None

    def start(self):
        if not self.enabled:
            return
        self.thread = threading.Thread(target=self._run, name="manual-input-monitor", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=1.0)

    def _foreground_title(self) -> str:
        user32 = ctypes.windll.user32
        window = user32.GetForegroundWindow()
        length = user32.GetWindowTextLengthW(window)
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(window, buffer, len(buffer))
        return buffer.value.lower()

    def _run(self):
        user32 = ctypes.windll.user32
        buttons = (0x01, 0x02, 0x04)  # left, right, middle mouse buttons
        while not self.stop_event.is_set():
            title = self._foreground_title()
            in_emulator = any(keyword in title for keyword in self.title_keywords)
            if in_emulator and any(user32.GetAsyncKeyState(vk) & 0x8000 for vk in buttons):
                global _manual_pause_until
                with _manual_pause_lock:
                    _manual_pause_until = time.monotonic() + self.pause_seconds
            self.stop_event.wait(0.02)


@dataclass(frozen=True)
class FrameState:
    timestamp: float
    hp_ratio: float
    cyan_pixels: int
    hostile_magenta_pixels: int
    pvp_red_pixels: int
    safe_zone_pixels: int
    pvp_swords_red_pixels: int = 0
    pvp_skull_red_pixels: int = 0
    pvp_target_red_pixels: int = 0


@dataclass
class WorldBossRuntime:
    state: str = "idle"
    state_since: float = 0.0
    last_action: float = 0.0
    loot_frames: int = 0
    suppress_until: float = 0.0
    icon_frames: int = 0
    completed_slot: str = ""
    loot_empty_frames: int = 0
    motion_index: int = 0
    entered_at_wall: float = 0.0
    pending_slot: str = ""
    spawn_icon_seen: bool = False
    spawn_icon_missing_frames: int = 0
    spawn_disappeared_at: float = 0.0
    entry_repositioned: bool = False
    spawn_buffs_used: bool = False
    arena_missing_frames: int = 0
    loot_arrived_at: float = 0.0
    loot_motion_reference: Image.Image | None = None
    loot_movement_seen: bool = False
    loot_stationary_frames: int = 0
    icon_fallback_attempts: int = 0
    icon_fallback_last_at: float = 0.0
    entry_via_icon_fallback: bool = False
    detected_icon_offset: int = 0
    pickup_tapper: threading.Thread | None = None
    pickup_tapper_stop: threading.Event | None = None
    last_loot_pixels: int = 0


def run_adb(adb: str, device: str, *args: str, binary: bool = False):
    command = [adb, "-s", device, *args]
    return subprocess.run(
        command,
        check=True,
        capture_output=True,
        text=not binary,
        timeout=20,
    ).stdout


def screenshot(adb: str, device: str) -> Image.Image:
    data = run_adb(adb, device, "exec-out", "screencap", "-p", binary=True)
    return Image.open(io.BytesIO(data)).convert("RGB")


def crop_pixels(image: Image.Image, rect: list[int]):
    x1, y1, x2, y2 = rect
    region = image.crop((x1, y1, x2, y2))
    pixels = region.load()
    width, height = region.size
    return (pixels[x, y] for y in range(height) for x in range(width))


def measure_hp(image: Image.Image, rect: list[int]) -> float:
    """Estimate HP from the dense horizontal fill, excluding animated texture."""
    region = image.crop(tuple(rect))
    width, height = region.size
    if width <= 0 or height <= 0:
        return 0.0

    # The actual bar occupies the middle scanlines. The outer scanlines contain
    # the numeric caption and a moving dark-red texture; those were responsible
    # for readings that jumped from 2% to 100% on an unchanged 82/1927 bar.
    y_start = max(0, height // 5)
    y_end = max(y_start + 1, height - max(1, height // 4))
    row_ratios = []
    window = min(7, width)
    required = max(2, (window * 2 + 2) // 3)
    for y in range(y_start, y_end):
        filled = []
        dark_filled = []
        for x in range(width):
            r, g, b = region.getpixel((x, y))
            red_hp = r >= 135 and r >= g * 1.45 and r >= b * 1.35
            green_hp = g >= 105 and g >= r * 1.25 and g >= b * 1.15
            filled.append(red_hp or green_hp)
            # The alternate character's HP skin uses a much darker red fill.
            # Color separation from the gray empty track is more reliable
            # than absolute brightness for this variant.
            dark_filled.append(
                red_hp or (r >= 70 and r - g >= 38 and r - b >= 30)
            )
        edge = -1
        for x in range(width):
            left = max(0, x - window + 1)
            if sum(filled[left:x + 1]) >= required:
                edge = x
        # The empty HP bar retains a small saturated-red ornament at its far
        # right edge.  Treating that isolated ornament as the fill boundary
        # produced false 99% readings on real death frames.  A genuine fill
        # has substantial red/green coverage before its trailing edge.
        if edge >= 0:
            coverage = sum(filled[:edge + 1]) / (edge + 1)
            if coverage < 0.35:
                edge = -1
        # A partially filled trailing window can extend `edge` beyond the real
        # color boundary by window-required pixels.
        adjusted_edge = edge - (window - required) if edge >= 0 else -1
        bright_ratio = (adjusted_edge + 1) / width

        # Follow the dark-red run from the left edge, allowing short gaps from
        # the white numeric caption. Stop at a real empty-track gap so the red
        # ornament at the far right cannot look like a full bar.
        dark_edge = -1
        gap = 0
        for x, present in enumerate(dark_filled):
            if present:
                dark_edge = x
                gap = 0
            else:
                gap += 1
                if gap > 12:
                    break
        dark_ratio = (dark_edge + 1) / width
        row_ratios.append(max(bright_ratio, dark_ratio))
    if not row_ratios:
        return 0.0
    row_ratios.sort()
    # Upper quartile tolerates a few scanlines obscured by white HP digits,
    # while the middle-only crop prevents caption pixels from extending HP.
    upper_quartile = row_ratios[int((len(row_ratios) - 1) * 0.75)]
    return max(0.0, min(1.0, upper_quartile))


def count_cyan(image: Image.Image, rect: list[int]) -> int:
    count = 0
    for r, g, b in crop_pixels(image, rect):
        if b >= 125 and g >= 80 and b >= r * 1.25 and (b - r) >= 45:
            count += 1
    return count


def count_hostile_magenta(image: Image.Image, rect: list[int]) -> int:
    """Count the pink/purple hostile-player name and targeting treatment."""
    count = 0
    for r, g, b in crop_pixels(image, rect):
        if r >= 130 and b >= 130 and g < min(r, b) * 0.82 and abs(r - b) < 100:
            count += 1
    return count


def count_pvp_red(image: Image.Image, rect: list[int]) -> int:
    count = 0
    for r, g, b in crop_pixels(image, rect):
        if r >= 150 and g <= 95 and b <= 95 and r >= g * 1.8 and r >= b * 1.8:
            count += 1
    return count


def count_safe_zone_color(image: Image.Image, rect: list[int]) -> int:
    # The Safety Zone label is cyan/blue in the verified 1280x720 UI.
    return count_cyan(image, rect)


def count_world_boss_red(image: Image.Image, rect: list[int]) -> int:
    count = 0
    for r, g, b in crop_pixels(image, rect):
        if r >= 150 and r >= g * 1.5 and r >= b * 1.4:
            count += 1
    return count


def count_gold(image: Image.Image, rect: list[int]) -> int:
    count = 0
    for r, g, b in crop_pixels(image, rect):
        if r >= 150 and g >= 90 and b < 110 and r >= g * 1.05:
            count += 1
    return count


def world_boss_icon_offset(image: Image.Image, cfg: dict) -> int | None:
    """Find the normal slot or the left-shifted slot used beside recovery."""
    minimum_quadrant = int(cfg["minimum_icon_quadrant_red_pixels"])
    for offset in cfg.get("icon_horizontal_offsets", [0]):
        quadrants = [
            [rect[0] + offset, rect[1], rect[2] + offset, rect[3]]
            for rect in cfg["icon_quadrants"]
        ]
        diamond = all(
            count_world_boss_red(image, rect) >= minimum_quadrant for rect in quadrants
        )
        caption_rect = cfg["icon_caption_region"]
        shifted_caption = [
            caption_rect[0] + offset,
            caption_rect[1],
            caption_rect[2] + offset,
            caption_rect[3],
        ]
        caption = count_gold(image, shifted_caption) >= int(
            cfg["minimum_icon_caption_gold_pixels"]
        )
        if diamond and caption:
            return int(offset)
    return None


def world_boss_icon_visible(image: Image.Image, cfg: dict) -> bool:
    return world_boss_icon_offset(image, cfg) is not None


def world_boss_menu_visible(image: Image.Image, cfg: dict) -> bool:
    """Verify the orange raid title and the unlocked first boss card."""
    title_gold = count_gold(image, cfg["menu_title_region"])
    first_card_red = count_world_boss_red(image, cfg["menu_first_card_region"])
    return (
        title_gold >= int(cfg.get("minimum_menu_title_gold_pixels", 1500))
        and first_card_red >= int(cfg.get("minimum_menu_first_card_red_pixels", 500))
    )


def world_boss_entry_accepted(
    still_menu: bool, safe_pixels: int, safe_minimum: int, elapsed: float, cfg: dict
) -> bool:
    """Accept a consumed entry once its menu stays gone, even if zone text is obscured."""
    if still_menu:
        return False
    return safe_pixels >= safe_minimum or elapsed >= float(
        cfg.get("entry_menu_disappear_grace_seconds", 3.0)
    )


def count_loot_text(image: Image.Image, rect: list[int]) -> int:
    """Count bright, low-saturation pixels from the dense ground-item labels."""
    pixels = np.asarray(image.crop(tuple(rect)).convert("RGB"))
    minimum = pixels.min(axis=2)
    spread = pixels.max(axis=2) - minimum
    return int(np.count_nonzero((minimum >= 175) & (spread < 55)))


def count_thin_loot_text(image: Image.Image, rect: list[int]) -> int:
    """Count thin bright strokes while rejecting broad white spell explosions."""
    x1, y1, x2, y2 = rect
    pixels = np.asarray(image.crop((x1, y1, x2, y2)).convert("RGB"))
    minimum = pixels.min(axis=2)
    spread = pixels.max(axis=2) - minimum
    mask = (minimum >= 175) & (spread < 55)
    neighbors = np.zeros(mask.shape, dtype=np.uint8)
    padded = np.pad(mask, 1, mode="constant", constant_values=False)
    for dy in range(3):
        for dx in range(3):
            neighbors += padded[dy:dy + mask.shape[0], dx:dx + mask.shape[1]]
    return int(np.count_nonzero(mask & (neighbors <= 5)))


def find_priority_loot_target(image: Image.Image, rect: list[int]) -> tuple[str, tuple[int, int]] | None:
    """Find the densest legendary, hero, then rare colored label area."""
    x1, y1, x2, y2 = rect
    rules = (
        ("legendary-purple", lambda r, g, b: r >= 140 and b >= 150 and g <= 115),
        ("hero-red", lambda r, g, b: r >= 180 and g <= 130 and b <= 125 and r >= g * 1.35),
        ("rare-blue", lambda r, g, b: b >= 150 and g >= 80 and r <= 125 and b >= r * 1.3),
    )
    # Text crosses several small bins. Picking the densest bin is more stable
    # than averaging all same-colored combat effects and player names.
    bin_size = 32
    for label, matches in rules:
        bins: dict[tuple[int, int], list[int]] = {}
        for y in range(y1, y2, 2):
            for x in range(x1, x2, 2):
                r, g, b = image.getpixel((x, y))
                if matches(r, g, b):
                    key = ((x - x1) // bin_size, (y - y1) // bin_size)
                    bucket = bins.setdefault(key, [0, 0, 0])
                    bucket[0] += 1
                    bucket[1] += x
                    bucket[2] += y
        if bins:
            count, sx, sy = max(bins.values(), key=lambda item: item[0])
            if count >= 5:
                return label, (sx // count, sy // count)
    return None


def loot_target_arrived(target: tuple[int, int], anchor: list[int], radius: int) -> bool:
    """Treat a prioritized item label near the player as pickup-range arrival."""
    dx = target[0] - anchor[0]
    dy = target[1] - anchor[1]
    return dx * dx + dy * dy <= radius * radius


def loot_background_motion_score(
    previous: Image.Image, current: Image.Image, regions: list[list[int]]
) -> float:
    """Estimate camera travel from quiet terrain, ignoring crowded/effect-heavy regions.

    Camera travel changes every terrain crop.  Player and spell animation generally
    changes only some crops, so the quietest crop is the most reliable arrival signal.
    """
    scores = []
    for rect in regions:
        before = previous.crop(tuple(rect)).convert("L").resize((80, 48))
        after = current.crop(tuple(rect)).convert("L").resize((80, 48))
        scores.append(ImageStat.Stat(ImageChops.difference(before, after)).mean[0])
    return min(scores) if scores else 0.0


def tap(
    adb: str, device: str, x: int, y: int, *, bypass_manual_control: bool = False
):
    if SHUTDOWN_REQUEST.exists() or (
        manual_control_active() and not bypass_manual_control
    ):
        return False
    # Serialize state-machine input with the continuous world-boss pickup
    # thread so critical buff/AUTO taps cannot overlap another ADB tap.
    with _adb_input_lock:
        if SHUTDOWN_REQUEST.exists() or (
            manual_control_active() and not bypass_manual_control
        ):
            return False
        run_adb(adb, device, "shell", "input", "tap", str(x), str(y))
    return True


def swipe(adb: str, device: str, start: list[int], end: list[int], duration_ms: int):
    if SHUTDOWN_REQUEST.exists() or manual_control_active():
        return
    run_adb(
        adb,
        device,
        "shell",
        "input",
        "swipe",
        str(start[0]),
        str(start[1]),
        str(end[0]),
        str(end[1]),
        str(duration_ms),
    )


def is_auto_active(image: Image.Image, rect: list[int], minimum_orange_pixels: int) -> bool:
    """Detect the orange AUTO ring shown while automatic combat is active."""
    orange_pixels = 0
    for r, g, b in crop_pixels(image, rect):
        if r >= 150 and 60 <= g <= 180 and b < 80 and r >= g * 1.25:
            orange_pixels += 1
    return orange_pixels >= minimum_orange_pixels


def is_auto_combat_active(image: Image.Image, device_cfg: dict) -> bool:
    """Use both the animated AUTO ring and the stable '자동 전투 중' banner."""
    boss_cfg = device_cfg.get("world_boss", {})
    if is_auto_active(
        image,
        boss_cfg.get("auto_region", [960, 500, 1040, 590]),
        int(boss_cfg.get("minimum_auto_orange_pixels", 500)),
    ):
        return True
    rect = device_cfg.get("auto_combat_banner_region", [565, 445, 720, 495])
    banner_pixels = sum(
        1 for r, g, b in crop_pixels(image, rect)
        if r >= 120 and g >= 80 and b <= 170
        and r >= g * .9 and g >= b * .75
    )
    return banner_pixels >= int(device_cfg.get("minimum_auto_combat_banner_pixels", 1000))


def is_close_overlay_open(image: Image.Image, rect: list[int], minimum_red_pixels: int = 80) -> bool:
    red_pixels = sum(
        1 for r, g, b in crop_pixels(image, rect)
        if r >= 120 and r >= g * 1.45 and r >= b * 1.35
    )
    return red_pixels >= minimum_red_pixels


def is_main_menu_open(image: Image.Image, rect: list[int], minimum_panel_pixels: int = 10000) -> bool:
    """Detect the large navy main-menu panel, ignoring the red notification dot."""
    panel_pixels = sum(
        1 for r, g, b in crop_pixels(image, rect)
        if b >= 25 and b >= r * 1.25 and b >= g * 1.12
    )
    return panel_pixels >= minimum_panel_pixels


def is_potion_quick_settings_open(image: Image.Image, minimum_blue_pixels: int = 30000) -> bool:
    """Detect the full-screen dimmed potion quick-settings overlay."""
    blue = sum(
        1 for r, g, b in (
            image.get_flattened_data() if hasattr(image, "get_flattened_data") else image.getdata()
        )
        if b >= 90 and b >= r * 1.30 and b >= g * 1.05 and g >= 45
    )
    return blue >= minimum_blue_pixels


def is_confirmation_dialog_open(
    image: Image.Image,
    rect: list[int] = [640, 560, 860, 620],
    minimum_blue_pixels: int = 2000,
) -> bool:
    """Detect the blue confirmation button on a dimmed full-screen dialog."""
    blue = sum(
        1 for r, g, b in crop_pixels(image, rect)
        if b >= 50 and b >= r * 1.25 and b >= g * 1.10
    )
    return blue >= minimum_blue_pixels


def threat_monitoring_blocked(image: Image.Image) -> bool:
    """Do not interpret shop/menu artwork as the field PvP HUD."""
    return (
        is_confirmation_dialog_open(image)
        or is_main_menu_open(image, [900, 80, 1270, 680])
    )


def is_death_panel_visible(image: Image.Image, cfg: dict) -> bool:
    """Recognize the death modal only while the character HP bar is empty."""
    button = cfg.get("death_restart_button_region", [555, 547, 725, 591])
    panel = cfg.get("death_panel_region", [390, 65, 890, 605])
    title = cfg.get("death_title_region", [500, 75, 780, 140])
    hp_region = cfg.get("regions", {}).get("hp_bar", [88, 41, 319, 58])
    hp = measure_hp(image, hp_region)
    blue = sum(
        1 for r, g, b in crop_pixels(image, button)
        if b >= 55 and b >= r * 1.15 and b >= g * 1.05
    )
    brown = sum(
        1 for r, g, b in crop_pixels(image, panel)
        if r >= 35 and r >= g * 1.15 and g >= b * 1.05
    )
    title_dark = sum(
        1 for r, g, b in crop_pixels(image, title)
        if max(r, g, b) < 35
    )
    panel_confirmed = (
        blue >= int(cfg.get("minimum_death_button_blue_pixels", 4000))
        and brown >= int(cfg.get("minimum_death_panel_brown_pixels", 100000))
    )
    strong_button_threshold = cfg.get("strong_death_button_blue_pixels")
    strong_button = (
        strong_button_threshold is not None
        and blue >= int(strong_button_threshold)
        and title_dark >= int(cfg.get("minimum_death_title_dark_pixels", 3000))
    )
    return panel_confirmed and (
        hp <= float(cfg.get("maximum_death_hp_ratio", 0.08)) or strong_button
    )


def reference_similarity(image: Image.Image, reference: Image.Image, regions: list[list[int]]) -> float:
    scores = []
    for rect in regions:
        current = image.crop(tuple(rect)).convert("RGB")
        expected = reference.crop(tuple(rect)).convert("RGB")
        difference = ImageChops.difference(current, expected)
        mean = sum(ImageStat.Stat(difference).mean) / (3 * 255)
        scores.append(1.0 - mean)
    return sum(scores) / max(1, len(scores))


def warehouse_overlay_visible(image: Image.Image, device_cfg: dict) -> bool:
    """Detect a warehouse UI left behind after an interrupted town routine."""
    cfg = device_cfg.get("warehouse_watchdog", {})
    reference_path = ROOT / cfg.get("reference", "")
    if not cfg.get("enabled", False) or not reference_path.is_file():
        return False
    reference = Image.open(reference_path).convert("RGB")
    return reference_similarity(image, reference, cfg["regions"]) >= float(
        cfg.get("minimum_similarity", .97)
    )


def shop_overlay_visible(image: Image.Image, device_cfg: dict) -> bool:
    """Detect the general-goods shop even while the town label is hidden."""
    cfg = device_cfg.get("shop_watchdog", {})
    reference_path = ROOT / cfg.get("reference", "")
    if not cfg.get("enabled", False) or not reference_path.is_file():
        return False
    reference = Image.open(reference_path).convert("RGB")
    return reference_similarity(image, reference, cfg["regions"]) >= float(
        cfg.get("minimum_similarity", .97)
    )


def town_location_visible(image: Image.Image, device_cfg: dict) -> bool:
    """Recognize Giran by its name even on the shop-door Combat Zone tiles."""
    cfg = device_cfg.get("town_watchdog", {})
    reference_path = ROOT / cfg.get("reference", "")
    if not cfg.get("enabled", False) or not reference_path.is_file():
        return False
    reference = Image.open(reference_path).convert("RGB")
    return reference_similarity(image, reference, cfg["regions"]) >= float(
        cfg.get("minimum_similarity", .84)
    )


def generic_overlay_close_allowed(image: Image.Image, device_cfg: dict) -> bool:
    """Never click the top-right close/menu coordinate outside verified town."""
    # Event dungeons also display Safety Zone, so cyan zone text is not proof
    # that an apparent close icon is a real NPC overlay.
    return town_location_visible(image, device_cfg)


def execute_actions(adb: str, device: str, actions: list[dict], logger):
    for action in actions:
        kind = action.get("type")
        if kind == "tap":
            x, y = action["point"]
            bypass = bool(action.get("bypass_manual_control", False))
            if bypass:
                executed = tap(
                    adb, device, x, y, bypass_manual_control=True
                )
            else:
                executed = tap(adb, device, x, y)
            logger.info(
                "tap (%s, %s) executed=%s bypass_manual=%s: %s",
                x,
                y,
                executed,
                bypass,
                action.get("label", ""),
            )
        elif kind == "swipe":
            start = action["start"]
            end = action["end"]
            duration_ms = int(action.get("duration_ms", 450))
            logger.info(
                "swipe %s -> %s (%sms): %s",
                start,
                end,
                duration_ms,
                action.get("label", ""),
            )
            swipe(adb, device, start, end, duration_ms)
        elif kind == "ensure_auto":
            rect = action.get("region", [960, 500, 1040, 590])
            minimum = int(action.get("minimum_orange_pixels", 500))
            # The orange AUTO ring can be absent for a frame while the field HUD
            # is still settling after teleport.  Treat any positive sample as
            # active so an already-running AUTO mode is never toggled off.
            sample_count = int(action.get("sample_count", 5))
            sample_interval = float(action.get("sample_interval_seconds", 0.35))
            samples = []
            for index in range(sample_count):
                samples.append(is_auto_active(screenshot(adb, device), rect, minimum))
                if samples[-1]:
                    break
                if index + 1 < sample_count:
                    time.sleep(sample_interval)
            active = any(samples)
            logger.info("AUTO state active=%s: %s", active, action.get("label", ""))
            if not active:
                x, y = action["point"]
                logger.info("tap (%s, %s): enable AUTO combat", x, y)
                tap(adb, device, x, y)
        elif kind == "ensure_auto_off":
            rect = action.get("region", [960, 500, 1040, 590])
            minimum = int(action.get("minimum_orange_pixels", 500))
            sample_count = int(action.get("sample_count", 1))
            sample_interval = float(action.get("sample_interval_seconds", 0.2))
            active = False
            for index in range(sample_count):
                active = is_auto_active(screenshot(adb, device), rect, minimum)
                if active:
                    break
                if index + 1 < sample_count:
                    time.sleep(sample_interval)
            logger.info("AUTO state active=%s: %s", active, action.get("label", ""))
            if active:
                x, y = action["point"]
                logger.info("tap (%s, %s): disable AUTO during town chores", x, y)
                tap(adb, device, x, y)
        elif kind == "close_overlay_if_open":
            rect = action.get("region", [1200, 5, 1270, 75])
            open_ = is_close_overlay_open(screenshot(adb, device), rect)
            logger.info("close overlay open=%s: %s", open_, action.get("label", ""))
            if open_:
                x, y = action.get("point", [1235, 43])
                tap(adb, device, x, y)
        elif kind == "close_main_menu_if_open":
            rect = action.get("region", [900, 80, 1270, 680])
            minimum = int(action.get("minimum_panel_pixels", 10000))
            open_ = is_main_menu_open(screenshot(adb, device), rect, minimum)
            logger.info("main menu open=%s: %s", open_, action.get("label", ""))
            if open_:
                x, y = action.get("point", [1235, 43])
                tap(adb, device, x, y)
                wait_after = float(action.get("wait_after_seconds", 0.0))
                if wait_after > 0:
                    logger.info("wait %.2fs for main menu close animation", wait_after)
                    time.sleep(wait_after)
        elif kind == "close_potion_quick_settings_if_open":
            frame = screenshot(adb, device)
            open_ = is_potion_quick_settings_open(
                frame, int(action.get("minimum_blue_pixels", 30000))
            )
            logger.info("potion quick settings open=%s: %s", open_, action.get("label", ""))
            if open_:
                x, y = action.get("point", [354, 51])
                tap(adb, device, x, y)
                time.sleep(float(action.get("wait_after_seconds", 0.5)))
        elif kind == "wait_for_gameplay":
            timeout = float(action.get("timeout_seconds", 3.0))
            deadline = time.monotonic() + timeout
            time.sleep(float(action.get("initial_delay_seconds", 0.5)))
            ready = False
            while time.monotonic() < deadline:
                frame = screenshot(adb, device)
                hp = measure_hp(frame, action.get("hp_region", [88, 41, 319, 58]))
                # A normal field HUD can have a red notification dot beside the
                # hamburger button.  The old generic red-X detector treated that
                # dot as an open overlay, timed out, and silently skipped AUTO.
                # Only the actual dark main-menu panel should block the click.
                menu_open = is_main_menu_open(
                    frame,
                    action.get("main_menu_region", [900, 80, 1270, 680]),
                    int(action.get("minimum_main_menu_panel_pixels", 10000)),
                )
                minimum_hp = float(action.get("minimum_hp_ratio", 0.05))
                if hp > minimum_hp and not menu_open:
                    ready = True
                    auto_point = action.get("enable_auto_point")
                    if auto_point:
                        auto_region = action.get("auto_region", [960, 500, 1040, 590])
                        minimum = int(action.get("minimum_auto_orange_pixels", 100))
                        active = is_auto_active(frame, auto_region, minimum)
                        logger.info("post-teleport AUTO state active=%s", active)
                        if not active:
                            logger.info("tap (%s, %s): enable AUTO immediately after field HUD", auto_point[0], auto_point[1])
                            tap(adb, device, auto_point[0], auto_point[1])
                    break
                time.sleep(0.15)
            logger.info("gameplay ready=%s within %.1fs: %s", ready, timeout, action.get("label", ""))
            if not ready:
                logger.error("field HUD was not confirmed; refusing to report hunting resumed without AUTO")
                return False
        elif kind == "verify_reference":
            reference_path = ROOT / action["reference"]
            if not reference_path.exists():
                logger.error("verification reference missing: %s", reference_path)
                return False
            reference = Image.open(reference_path).convert("RGB")
            minimum = float(action.get("minimum_similarity", 0.90))
            timeout = float(action.get("timeout_seconds", 0.0))
            retry_interval = float(action.get("retry_interval_seconds", 0.5))
            deadline = time.monotonic() + timeout
            while True:
                current = screenshot(adb, device)
                score = reference_similarity(current, reference, action["regions"])
                if score >= minimum or time.monotonic() >= deadline:
                    break
                time.sleep(retry_interval)
            logger.info("reference verification score=%.3f minimum=%.3f: %s", score, minimum, action.get("label", ""))
            if score < minimum:
                logger.error("unexpected UI; aborting remaining actions")
                return False
        elif kind == "close_reference_until_absent":
            reference = Image.open(ROOT / action["reference"]).convert("RGB")
            deadline = time.monotonic() + float(action.get("timeout_seconds", 5.0))
            point = action.get("point", [1235, 43])
            while True:
                current = screenshot(adb, device)
                score = reference_similarity(current, reference, action["regions"])
                if score < float(action.get("minimum_similarity", .97)):
                    logger.info("verified overlay closed score=%.3f: %s", score, action.get("label", ""))
                    break
                if time.monotonic() >= deadline:
                    logger.error("overlay close verification timed out score=%.3f", score)
                    return False
                logger.warning("overlay still open score=%.3f; tap close again", score)
                tap(adb, device, point[0], point[1])
                time.sleep(float(action.get("retry_interval_seconds", .5)))
        elif kind == "wait":
            seconds = float(action["seconds"])
            logger.info("wait %.1fs: %s", seconds, action.get("label", ""))
            time.sleep(seconds)
        else:
            raise ValueError(f"unknown action type: {kind!r}")
    return True


def save_evidence(image: Image.Image, output: Path, device: str, label: str):
    output.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    path = output / f"{stamp}-{device.replace(':', '_')}-{label}.png"
    image.save(path)
    return path


def save_diagnostic_frame(image: Image.Image, output: Path, device: str, slot: int):
    """Keep a small overwrite-only ring so a reported death has pre-event frames."""
    ring = output / "recent" / device.replace(":", "_")
    ring.mkdir(parents=True, exist_ok=True)
    path = ring / f"frame-{slot:02d}.jpg"
    image.save(path, format="JPEG", quality=72, optimize=False)
    return path


def reliable_hp_history(history: deque[FrameState], cfg: dict) -> list[FrameState]:
    """Discard short, impossible-looking recovery spikes from screen HP readings.

    Healing can be fast, but a real recovery remains visible. Combat effects on
    the HP bar commonly create a one- or two-frame 99% island surrounded by much
    lower readings. Such an island must never become the baseline for a rapid
    drop return.
    """
    samples = list(history)
    if len(samples) < 3:
        return samples
    detection = cfg["detection"]
    jump = float(detection.get("hp_recovery_spike_ratio", 0.25))
    confirmations = int(detection.get("hp_recovery_confirm_frames", 3))
    excluded: set[int] = set()
    index = 1
    while index < len(samples):
        baseline = samples[index - 1].hp_ratio
        if samples[index].hp_ratio - baseline < jump:
            index += 1
            continue
        end = index
        while end < len(samples) and samples[end].hp_ratio - baseline >= jump:
            end += 1
        run_length = end - index
        returned_low = end < len(samples) and samples[end].hp_ratio - baseline < jump
        if returned_low and run_length < confirmations:
            excluded.update(range(index, end))
        index = max(end, index + 1)
    return [sample for i, sample in enumerate(samples) if i not in excluded]


def detect_threat(
    history: deque[FrameState], cfg: dict, emergency_in_safe_zone: bool = False,
    emergency_only: bool = False, zero_hp_is_valid: bool = True,
) -> tuple[bool, str]:
    now = history[-1]
    not_safe = now.safe_zone_pixels < int(cfg["detection"]["safe_zone_cyan_pixels"])
    critical_limit = float(cfg["detection"].get("critical_hp_ratio", 0.15))
    critical_hp = 0.0 < now.hp_ratio <= critical_limit
    emergency_limit = float(cfg["detection"].get("emergency_hp_ratio", 0.25))
    emergency_frames = int(cfg["detection"].get("emergency_confirm_frames", 2))
    recent_emergency = list(history)[-emergency_frames:]
    emergency_hp = len(recent_emergency) == emergency_frames and all(
        0.0 < sample.hp_ratio <= emergency_limit for sample in recent_emergency
    )
    # At the last few percent the red fill can become too narrow/dark for the
    # scanline filter and is reported as exactly zero before the death dialog
    # exists.  Treat that collapse as critical only when the immediately
    # preceding HUD sample was already low; this avoids mistaking an ordinary
    # full-HP menu/transition for an empty life bar.
    prior_visible_hp = next(
        (sample.hp_ratio for sample in reversed(list(history)[:-1]) if sample.hp_ratio > 0.0),
        None,
    )
    collapsed_low_hp = (
        now.hp_ratio == 0.0
        and zero_hp_is_valid
        and prior_visible_hp is not None
        and prior_visible_hp
        <= float(cfg["detection"].get("zero_hp_collapse_ceiling", 0.65))
    )
    if (critical_hp or emergency_hp or collapsed_low_hp) and (
        not_safe or emergency_in_safe_zone
    ):
        tier = "collapsed-low" if collapsed_low_hp else (
            "critical" if critical_hp else "confirmed-low"
        )
        return True, f"{tier}-hp hp={now.hp_ratio:.3f} safe={now.safe_zone_pixels}"
    if emergency_only:
        return False, f"quest-mode hp={now.hp_ratio:.3f} safe={now.safe_zone_pixels}"
    # The skull crop is deliberately restricted to the center of the circular
    # PK button.  This excludes red monster legs around it while still allowing
    # an immediate escape before the top target mark has finished rendering.
    tight_skull = now.pvp_skull_red_pixels >= int(
        cfg["detection"].get("unmistakable_pvp_skull_center_red_pixels", 330)
    )
    swords_with_target = (
        now.pvp_swords_red_pixels
        >= int(cfg["detection"].get("unmistakable_pvp_swords_red_pixels", 1000))
        and now.pvp_target_red_pixels
        >= int(cfg["detection"].get("unmistakable_pvp_target_red_pixels", 40))
    )
    # The tight circular skull center is specific enough to flee on its own.
    # Waiting for the separate crossed-swords animation can miss a fast PK.
    unmistakable_pvp_ui = tight_skull or swords_with_target
    if (
        cfg["detection"].get("pvp_detection_enabled", True)
        and unmistakable_pvp_ui
        and not_safe
    ):
        return True, (
            f"hp={now.hp_ratio:.3f} pvp_swords={now.pvp_swords_red_pixels} "
            f"pvp_skull={now.pvp_skull_red_pixels} "
            f"pvp_target={now.pvp_target_red_pixels} safe={now.safe_zone_pixels} "
            "unmistakable-pvp-ui"
        )
    if len(history) < 2:
        return False, "warming-up"
    window = float(cfg["detection"]["hp_drop_window_seconds"])
    reliable = reliable_hp_history(history, cfg)
    prior = [
        sample for sample in reliable
        if sample.timestamp < now.timestamp and now.timestamp - sample.timestamp <= window
    ]
    if not prior:
        prior = [now]
    highest = max(sample.hp_ratio for sample in prior)
    hp_drop = max(0.0, highest - now.hp_ratio)
    rapid_drop_limit = float(cfg["detection"].get("rapid_drop_ratio", 1.0))
    rapid_drop_ceiling = float(cfg["detection"].get("rapid_drop_hp_ceiling", 0.0))
    rapid_drop = (
        0.0 < now.hp_ratio <= rapid_drop_ceiling
        and hp_drop >= rapid_drop_limit
    )
    if rapid_drop and not_safe:
        return True, (
            f"rapid-hp-drop hp={now.hp_ratio:.3f} drop={hp_drop:.3f} "
            f"safe={now.safe_zone_pixels}"
        )
    cyan = now.cyan_pixels
    hostile = now.hostile_magenta_pixels
    pvp_red = now.pvp_red_pixels
    pvp_swords_red = now.pvp_swords_red_pixels
    pvp_skull_red = now.pvp_skull_red_pixels
    enough_drop = hp_drop >= float(cfg["detection"]["minimum_hp_drop_ratio"])
    player_nearby = cyan >= int(cfg["detection"]["minimum_cyan_pixels"])
    hostile_visible = hostile >= int(
        cfg["detection"]["minimum_hostile_magenta_pixels"]
    )
    pvp_visible = pvp_red >= int(cfg["detection"]["minimum_pvp_red_pixels"])
    reason = (
        f"hp={now.hp_ratio:.3f} drop={hp_drop:.3f} "
        f"cyan={cyan} hostile={hostile} pvp_red={pvp_red} "
        f"pvp_swords={pvp_swords_red} pvp_skull={pvp_skull_red} "
        f"safe={now.safe_zone_pixels}"
    )
    if not cfg["detection"].get("pvp_detection_enabled", True):
        return False, reason + " pvp-detection-disabled"
    strong_frames = int(cfg["detection"].get("strong_pvp_confirm_frames", 2))
    strong_threshold = int(cfg["detection"].get("strong_pvp_red_pixels", 2000))
    recent_pvp = list(history)[-strong_frames:]
    strong_pvp = len(recent_pvp) == strong_frames and all(
        sample.pvp_red_pixels >= strong_threshold for sample in recent_pvp
    )
    # Bright red combat effects around AUTO/attack controls can fill the PvP
    # sampling region in crowded hunting areas.  Red pixels alone must never
    # interrupt a healthy character; require a corroborating HP loss (or an
    # already-dangerous HP level) before emergency return.
    strong_damage_confirmed = enough_drop or now.hp_ratio <= float(
        cfg["detection"].get("strong_pvp_emergency_hp_ratio", .50)
    )
    if strong_pvp and strong_damage_confirmed and not_safe:
        return True, reason + " strong-pvp-confirmed"
    if not cfg["detection"].get("legacy_pvp_detection_enabled", False):
        return False, reason
    # Ordinary monster packs also produce cyan/magenta combat pixels.  A HP
    # drop is only treated as PvP when the dedicated PvP UI is visible too.
    hp_signal = enough_drop and player_nearby and hostile_visible and pvp_visible
    pvp_ui_signal = pvp_visible and hostile_visible and player_nearby
    return (hp_signal or pvp_ui_signal) and not_safe, reason


def world_boss_schedule_active(now: datetime, cfg: dict) -> bool:
    before = int(cfg.get("schedule_before_seconds", 90))
    after = int(cfg.get("schedule_after_seconds", 1200))
    for value in cfg.get("schedule", []):
        hour, minute = (int(part) for part in value.split(":"))
        scheduled = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        scheduled += timedelta(seconds=int(cfg.get("schedule_offset_seconds", 0)))
        if scheduled - timedelta(seconds=before) <= now <= scheduled + timedelta(seconds=after):
            return True
    return False


def world_boss_schedule_slot(now: datetime, cfg: dict) -> str:
    before = int(cfg.get("schedule_before_seconds", 90))
    after = int(cfg.get("schedule_after_seconds", 180))
    for value in cfg.get("schedule", []):
        hour, minute = (int(part) for part in value.split(":"))
        scheduled = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        scheduled += timedelta(seconds=int(cfg.get("schedule_offset_seconds", 0)))
        if scheduled - timedelta(seconds=before) <= now <= scheduled + timedelta(seconds=after):
            return scheduled.strftime("%Y-%m-%dT%H:%M")
    return ""


def world_boss_marker_path(device: str) -> Path:
    return ROOT / "data" / "auto-hunt" / f"world-boss-{device}.json"


def load_world_boss_marker(device: str) -> str:
    path = world_boss_marker_path(device)
    try:
        return str(json.loads(path.read_text(encoding="utf-8")).get("slot", ""))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return ""


def load_world_boss_session(device: str) -> dict:
    try:
        return json.loads(world_boss_marker_path(device).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def world_boss_session_is_restorable(session: dict, now: datetime, cfg: dict) -> bool:
    """Only resume an arena marker while its fixed event window is still alive."""
    if session.get("phase") != "arena":
        return False
    try:
        scheduled = datetime.strptime(str(session["slot"]), "%Y-%m-%dT%H:%M")
    except (KeyError, TypeError, ValueError):
        return False
    deadline = scheduled + timedelta(
        seconds=float(cfg.get("hard_stop_after_schedule_seconds", 180))
    )
    return now < deadline


def save_world_boss_marker(device: str, slot: str, phase: str = "complete", entered_at: float = 0.0):
    path = world_boss_marker_path(device)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"slot": slot, "phase": phase, "entered_at": entered_at}),
        encoding="utf-8",
    )


def hunting_route_marker_path(device: str) -> Path:
    return ROOT / "data" / "auto-hunt" / f"hunting-route-{device}.json"


def load_hunting_route_index(device: str, route_count: int) -> int:
    if route_count <= 0:
        return 0
    try:
        payload = json.loads(hunting_route_marker_path(device).read_text(encoding="utf-8"))
        return int(payload.get("next_index", 0)) % route_count
    except (FileNotFoundError, OSError, ValueError, TypeError, json.JSONDecodeError):
        return 0


def save_hunting_route_index(device: str, next_index: int):
    path = hunting_route_marker_path(device)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"next_index": next_index}), encoding="utf-8")


def burst_tap(adb: str, device: str, point: list[int], count: int, delay: float):
    executed = 0
    for _ in range(count):
        executed += int(tap(adb, device, point[0], point[1]))
        time.sleep(delay)
    return executed


def ensure_auto_active(
    adb: str, device: str, device_boss: dict, logger: logging.Logger
) -> bool:
    """Enable AUTO and verify the orange ring instead of trusting a tap log."""
    point = device_boss["auto_point"]
    region = device_boss.get("auto_region", [960, 500, 1040, 590])
    minimum = int(device_boss.get("minimum_auto_orange_pixels", 100))
    attempts = int(device_boss.get("auto_enable_attempts", 3))
    settle = float(device_boss.get("auto_settle_seconds", 0.35))
    verify_samples = int(device_boss.get("auto_verify_samples", 3))
    verify_interval = float(device_boss.get("auto_verify_interval_seconds", 0.25))
    # A user may enable AUTO at the scheduled second before this sequence
    # reaches the AUTO step. Never blindly toggle an already-active button.
    already_active = is_auto_active(screenshot(adb, device), region, minimum)
    logger.info("world boss AUTO precheck active=%s", already_active)
    if already_active:
        return True
    for attempt in range(1, attempts + 1):
        executed = tap(adb, device, *point)
        logger.info(
            "world boss AUTO tap attempt=%s/%s executed=%s",
            attempt,
            attempts,
            executed,
        )
        if not executed:
            return False
        time.sleep(settle)
        for sample in range(1, verify_samples + 1):
            active = is_auto_active(screenshot(adb, device), region, minimum)
            logger.info(
                "world boss AUTO verification attempt=%s sample=%s/%s active=%s",
                attempt,
                sample,
                verify_samples,
                active,
            )
            if active:
                return True
            if sample < verify_samples:
                time.sleep(verify_interval)
    logger.error("world boss AUTO failed to activate after %s attempts", attempts)
    return False


def pickup_approach_for_duration(
    adb: str, device: str, point: list[int], duration: float, delay: float
) -> float:
    """Tap pickup immediately for an exact wall-clock window.

    Keeping this loop independent of the screenshot cadence prevents the
    three-second ownership boundary from slipping to the next slow frame.
    """
    started = time.monotonic()
    deadline = started + max(0.0, duration)
    while time.monotonic() < deadline:
        tap(adb, device, point[0], point[1])
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(max(0.0, delay), remaining))
    return time.monotonic() - started


def start_world_boss_pickup_tapper(
    adb: str, device: str, point: list[int], cfg: dict, runtime: WorldBossRuntime
) -> bool:
    """Start one daemon tapper that remains continuous across screenshot ticks."""
    if runtime.pickup_tapper and runtime.pickup_tapper.is_alive():
        return True
    stop = threading.Event()
    delay = float(cfg.get("pickup_burst_delay_seconds", 0.09))
    maximum = float(cfg.get("pickup_tapper_maximum_seconds", 180.0))

    def run():
        deadline = time.monotonic() + maximum
        while not stop.is_set() and time.monotonic() < deadline:
            tap(adb, device, point[0], point[1])
            stop.wait(max(0.01, delay))

    runtime.pickup_tapper_stop = stop
    runtime.pickup_tapper = threading.Thread(
        target=run, name=f"world-boss-pickup-{device}", daemon=True
    )
    runtime.pickup_tapper.start()
    return True


def stop_world_boss_pickup_tapper(runtime: WorldBossRuntime):
    if runtime.pickup_tapper_stop:
        runtime.pickup_tapper_stop.set()
    if runtime.pickup_tapper and runtime.pickup_tapper.is_alive():
        runtime.pickup_tapper.join(timeout=1.0)
    runtime.pickup_tapper = None
    runtime.pickup_tapper_stop = None


def collect_world_boss_loot_continuously(
    adb: str,
    device: str,
    device_boss: dict,
    cfg: dict,
    runtime: WorldBossRuntime,
    external_tapper_active: bool = False,
) -> float:
    """Tap pickup without frame-loop gaps, adding micro-moves after approach time."""
    started = time.monotonic()
    approach_deadline = started + float(cfg.get("loot_approach_seconds", 4.0))
    micro_move_deadline = approach_deadline + float(
        cfg.get("loot_micro_move_seconds", 3.0)
    )
    deadline = started + float(cfg.get("loot_collection_seconds", 15.0))
    delay = float(cfg.get("pickup_burst_delay_seconds", 0.09))
    move_interval = float(cfg.get("loot_micro_move_interval_seconds", 0.65))
    next_move = approach_deadline
    pickup = device_boss["pickup_point"]
    pairs = device_boss.get("loot_micro_move_pairs")
    if not pairs:
        directions = device_boss["loot_micro_move_points"]
        pairs = [
            [directions[index], directions[(index + len(directions) // 2) % len(directions)]]
            for index in range(len(directions) // 2)
        ]

    while time.monotonic() < deadline:
        if not external_tapper_active:
            tap(adb, device, pickup[0], pickup[1])
        now = time.monotonic()
        if approach_deadline <= now < micro_move_deadline and now >= next_move:
            outward, return_point = pairs[runtime.motion_index % len(pairs)]
            runtime.motion_index += 1
            swipe(
                adb,
                device,
                device_boss["joystick_center"],
                outward,
                int(cfg.get("loot_micro_move_duration_ms", 120)),
            )
            # Each attempt is an immediate out-and-back pair. If a crowd
            # blocks one axis, the following pairs quickly try other axes.
            swipe(
                adb,
                device,
                device_boss["joystick_center"],
                return_point,
                int(cfg.get("loot_micro_move_duration_ms", 120)),
            )
            next_move = now + move_interval
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(max(0.0, delay), remaining))
    return time.monotonic() - started


def radar_select_first_target(adb: str, device: str, device_boss: dict, logger):
    """Refresh the in-game target radar and select its first row."""
    logger.info("radar refresh and select target row 1")
    tap(adb, device, *device_boss["radar_point"])
    time.sleep(float(device_boss.get("radar_wait_seconds", 0.35)))
    tap(adb, device, *device_boss["radar_first_target_point"])


def move_toward_world_boss(adb: str, device: str, device_boss: dict, logger):
    """Move once from the lower entry spawn so the boss enters radar range."""
    start = device_boss.get("entry_move_start")
    end = device_boss.get("entry_move_end")
    if not start or not end:
        return
    duration_ms = int(device_boss.get("entry_move_duration_ms", 700))
    logger.info("world boss entry reposition toward 10 o'clock duration_ms=%s", duration_ms)
    swipe(adb, device, start, end, duration_ms)
    time.sleep(float(device_boss.get("entry_move_settle_seconds", 0.8)))


def loot_motion_cycle(adb: str, device: str, device_boss: dict, cfg: dict, runtime: WorldBossRuntime):
    """Continuously pick up while making a short collision-resistant 8-way move."""
    pickup = device_boss["pickup_point"]
    count = int(cfg.get("pickup_burst_count", 8))
    delay = float(cfg.get("pickup_burst_delay_seconds", 0.06))
    first = max(1, count // 2)
    burst_tap(adb, device, pickup, first, delay)
    directions = device_boss["loot_micro_move_points"]
    end = directions[runtime.motion_index % len(directions)]
    runtime.motion_index += 1
    swipe(
        adb,
        device,
        device_boss["joystick_center"],
        end,
        int(cfg.get("loot_micro_move_duration_ms", 180)),
    )
    burst_tap(adb, device, pickup, max(1, count - first), delay)


def loot_approach_arrival_reason(
    runtime: WorldBossRuntime, elapsed: float, cfg: dict
) -> str | None:
    required = int(cfg.get("loot_stationary_confirm_frames", 2))
    if runtime.loot_movement_seen and runtime.loot_stationary_frames >= required:
        return "travel-complete"
    if (
        elapsed >= float(cfg.get("loot_stationary_fallback_seconds", 5.0))
        and runtime.loot_stationary_frames >= required
    ):
        return "blocked-or-already-close"
    # Spell/player animation can keep every sampled background region moving
    # after the character has reached the drop.  This is a true hard timeout:
    # proceed to micro-move pickup even when no stationary frame is available.
    if elapsed >= float(cfg.get("loot_arrival_timeout_seconds", 4.0)):
        return "approach-timeout"
    return None


def world_boss_tick(
    image: Image.Image,
    monotonic_now: float,
    wall_now: datetime,
    adb: str,
    device: str,
    global_cfg: dict,
    device_cfg: dict,
    runtime: WorldBossRuntime,
    logger,
) -> str:
    cfg = global_cfg.get("world_boss", {})
    device_boss = device_cfg.get("world_boss", {})
    if not cfg.get("enabled", False) or not device_boss.get("enabled", False):
        return runtime.state
    if monotonic_now < runtime.suppress_until:
        # A long post-completion cooldown must not hide the next hourly boss.
        # The completed-slot check below already prevents re-entering the same
        # event, so allow a different scheduled slot through immediately.
        current_slot = world_boss_schedule_slot(wall_now, cfg)
        if not current_slot or current_slot == runtime.completed_slot:
            return runtime.state

    actions_enabled = not global_cfg["dry_run"] and device_cfg.get("actions_enabled", False)
    elapsed = monotonic_now - runtime.state_since

    if runtime.state == "idle" and runtime.pickup_tapper:
        stop_world_boss_pickup_tapper(runtime)

    # Arena animation can keep the background-motion detector active even
    # after every drop is gone.  Never allow that visual signal to extend a
    # boss session indefinitely: the configured wall-clock deadline applies
    # to every active phase, including the pre-arrival pickup loop.
    if runtime.state != "idle" and (runtime.pending_slot or runtime.completed_slot):
        # Before arena verification, pending_slot is the new event while
        # completed_slot still names the previous event.  Using the stale
        # completed slot here would close every later boss menu immediately.
        active_slot = runtime.pending_slot or runtime.completed_slot
        scheduled = datetime.strptime(active_slot, "%Y-%m-%dT%H:%M")
        hard_deadline = scheduled + timedelta(
            seconds=float(cfg.get("hard_stop_after_schedule_seconds", 180))
        )
        if wall_now >= hard_deadline:
            logger.warning(
                "world boss hard deadline reached phase=%s slot=%s; stop pickup and resume hunting",
                runtime.state,
                active_slot,
            )
            if actions_enabled:
                recover_and_resume(adb, device, device_cfg, logger)
                save_world_boss_marker(device, runtime.completed_slot, "complete")
            runtime.state = "idle"
            runtime.suppress_until = monotonic_now + float(cfg["completion_cooldown_seconds"])
            runtime.state_since = monotonic_now
            runtime.loot_frames = 0
            runtime.loot_empty_frames = 0
            runtime.loot_motion_reference = None
            runtime.loot_movement_seen = False
            runtime.loot_stationary_frames = 0
            return runtime.state

    if runtime.state == "idle":
        slot = world_boss_schedule_slot(wall_now, cfg)
        signature = bool(slot) and world_boss_icon_visible(image, cfg)
        if signature:
            detected_offset = (
                world_boss_icon_offset(image, cfg) if "icon_quadrants" in cfg else 0
            )
            runtime.detected_icon_offset = int(detected_offset or 0)
        runtime.icon_frames = runtime.icon_frames + 1 if signature else 0
        if (
            slot
            and slot != runtime.completed_slot
            and runtime.icon_frames >= int(cfg.get("icon_confirm_frames", 3))
        ):
            logger.warning("world boss icon signature confirmed slot=%s", slot)
            if cfg.get("observe_only", False):
                evidence = save_evidence(
                    image,
                    ROOT / global_cfg.get("evidence_directory", "data/bot-evidence"),
                    device,
                    "world-boss-icon-candidate",
                )
                logger.warning("world boss observe-only candidate saved: %s", evidence)
                runtime.icon_frames = 0
                runtime.suppress_until = monotonic_now + float(cfg.get("observe_cooldown_seconds", 30))
                return runtime.state
            if actions_enabled:
                point = device_boss["icon_point"]
                tap(adb, device, point[0] + runtime.detected_icon_offset, point[1])
            runtime.pending_slot = slot
            runtime.state = "menu"
            runtime.state_since = monotonic_now
            runtime.last_action = monotonic_now
            runtime.icon_frames = 0
            runtime.entry_via_icon_fallback = False
        elif slot and slot != runtime.completed_slot and actions_enabled:
            scheduled = datetime.strptime(slot, "%Y-%m-%dT%H:%M")
            fallback_ready = wall_now >= scheduled - timedelta(
                seconds=float(cfg.get("icon_fallback_before_seconds", 65))
            )
            retry_ready = monotonic_now - runtime.icon_fallback_last_at >= float(
                cfg.get("icon_fallback_retry_seconds", 8)
            )
            attempts = int(cfg.get("icon_fallback_max_attempts", 4))
            if fallback_ready and retry_ready and runtime.icon_fallback_attempts < attempts:
                runtime.icon_fallback_attempts += 1
                runtime.icon_fallback_last_at = monotonic_now
                runtime.entry_via_icon_fallback = True
                logger.warning(
                    "world boss icon not confirmed; verified-menu fallback attempt=%s/%s slot=%s",
                    runtime.icon_fallback_attempts,
                    attempts,
                    slot,
                )
                offsets = cfg.get("icon_horizontal_offsets", [0])
                offset = int(offsets[(runtime.icon_fallback_attempts - 1) % len(offsets)])
                point = device_boss["icon_point"]
                tap(adb, device, point[0] + offset, point[1])
                runtime.detected_icon_offset = offset
                runtime.pending_slot = slot
                runtime.state = "menu"
                runtime.state_since = monotonic_now
                runtime.last_action = monotonic_now
    elif runtime.state == "menu" and elapsed >= float(cfg["menu_wait_seconds"]):
        menu_frame = screenshot(adb, device)
        if world_boss_menu_visible(menu_frame, cfg):
            evidence = save_evidence(
                menu_frame,
                ROOT / global_cfg.get("evidence_directory", "data/bot-evidence"),
                device,
                "world-boss-menu-verified",
            )
            logger.info("world boss menu evidence saved: %s", evidence)
            logger.info("verified world boss menu; select fixed first boss card")
            if actions_enabled:
                card_point = device_boss.get("menu_card_point")
                if card_point:
                    tap(adb, device, *card_point)
                    time.sleep(float(device_boss.get("menu_card_wait_seconds", 0.8)))
                    detail_frame = screenshot(adb, device)
                    detail_evidence = save_evidence(
                        detail_frame,
                        ROOT / global_cfg.get("evidence_directory", "data/bot-evidence"),
                        device,
                        "world-boss-entry-detail",
                    )
                    logger.info("world boss entry-detail evidence saved: %s", detail_evidence)
                tap(adb, device, *device_boss["entry_point"])
            runtime.state = "entry_verify"
            runtime.state_since = monotonic_now
            runtime.last_action = monotonic_now
        elif elapsed >= float(cfg.get("menu_verify_timeout_seconds", 5.0)):
            logger.error("world boss menu verification failed; back out without entry")
            if actions_enabled:
                run_adb(adb, device, "shell", "input", "keyevent", "4")
            runtime.state = "idle"
            runtime.pending_slot = ""
            runtime.suppress_until = monotonic_now + float(
                cfg.get(
                    "icon_fallback_failure_cooldown_seconds"
                    if runtime.entry_via_icon_fallback
                    else "menu_failure_cooldown_seconds",
                    2 if runtime.entry_via_icon_fallback else 60,
                )
            )
            runtime.entry_via_icon_fallback = False
            runtime.icon_frames = 0
    elif runtime.state == "entry_verify":
        safe_pixels = count_safe_zone_color(image, device_cfg["regions"]["zone_label"])
        still_menu = world_boss_menu_visible(image, cfg)
        safe_minimum = int(device_cfg.get("safe_zone_cyan_pixels", 150))
        if world_boss_entry_accepted(
            still_menu, safe_pixels, safe_minimum, elapsed, cfg
        ):
            runtime.completed_slot = runtime.pending_slot
            runtime.entered_at_wall = time.time()
            save_world_boss_marker(
                device, runtime.completed_slot, "arena", runtime.entered_at_wall
            )
            logger.info(
                "world boss arena entry verified safe_pixels=%s menu_gone_seconds=%.2f",
                safe_pixels,
                elapsed,
            )
            evidence = save_evidence(
                image,
                ROOT / global_cfg.get("evidence_directory", "data/bot-evidence"),
                device,
                "world-boss-arena-verified",
            )
            logger.info("world boss arena evidence saved: %s", evidence)
            runtime.state = "arena_wait"
            runtime.state_since = monotonic_now
            runtime.last_action = monotonic_now
            runtime.spawn_icon_seen = False
            runtime.spawn_icon_missing_frames = 0
            runtime.spawn_disappeared_at = 0.0
            runtime.entry_repositioned = False
            runtime.spawn_buffs_used = False
            runtime.last_loot_pixels = 0
            runtime.icon_fallback_attempts = 0
            runtime.entry_via_icon_fallback = False
        elif elapsed >= float(cfg.get("arena_verify_timeout_seconds", 8.0)):
            logger.error("world boss arena entry verification failed; radar remains disabled")
            if actions_enabled:
                run_adb(adb, device, "shell", "input", "keyevent", "4")
            runtime.state = "idle"
            runtime.pending_slot = ""
            runtime.suppress_until = monotonic_now + float(cfg.get("entry_failure_cooldown_seconds", 10))
    elif runtime.state == "arena_wait":
        scheduled_spawn = None
        if runtime.completed_slot:
            scheduled_spawn = datetime.strptime(
                runtime.completed_slot, "%Y-%m-%dT%H:%M"
            )
        if (
            elapsed >= float(cfg.get("entry_reposition_delay_seconds", 4.0))
            and not runtime.entry_repositioned
        ):
            if actions_enabled:
                move_toward_world_boss(adb, device, device_boss, logger)
            runtime.entry_repositioned = True

        spawn_icon_visible = world_boss_icon_visible(image, cfg)
        if spawn_icon_visible:
            runtime.spawn_icon_seen = True
            runtime.spawn_icon_missing_frames = 0
        elif runtime.spawn_icon_seen and not runtime.spawn_disappeared_at:
            runtime.spawn_icon_missing_frames += 1
            if (
                scheduled_spawn is not None
                and wall_now >= scheduled_spawn
                and runtime.spawn_icon_missing_frames
                >= int(cfg.get("spawn_icon_missing_confirm_frames", 3))
            ):
                logger.info("world boss countdown icon disappeared at scheduled spawn")
                evidence = save_evidence(
                    image,
                    ROOT / global_cfg.get("evidence_directory", "data/bot-evidence"),
                    device,
                    "world-boss-spawn-confirmed",
                )
                logger.info("world boss spawn evidence saved: %s", evidence)

        # Bosses spawn at the configured minute exactly (for example 22:01).
        # Use that wall-clock time for both players.  The countdown icon can be
        # hidden by notifications or remain visible for a few frames, so it is
        # evidence only and must never advance or delay buffs.
        if (
            not runtime.spawn_disappeared_at
            and scheduled_spawn is not None
            and wall_now >= scheduled_spawn
        ):
            runtime.spawn_disappeared_at = monotonic_now
            logger.info("world boss scheduled spawn reached; activate buffs and radar timer")

        if runtime.spawn_disappeared_at and not runtime.spawn_buffs_used:
            logger.info("world boss spawn buffs: Immune to Harm then Dragon Pearl")
            if actions_enabled:
                immune_taps = burst_tap(
                    adb, device, device_boss["immune_scroll_point"], 1, 0.25
                )
                pearl_taps = burst_tap(
                    adb, device, device_boss["dragon_pearl_point"], 1, 0.25
                )
                logger.info(
                    "world boss buff input result immune=%s pearl=%s",
                    immune_taps,
                    pearl_taps,
                )
            runtime.spawn_buffs_used = True

        ready_to_attack = (
            runtime.spawn_disappeared_at > 0
            and monotonic_now - runtime.spawn_disappeared_at
            >= float(cfg.get("post_spawn_lag_seconds", 5.0))
        )
        if ready_to_attack:
            evidence = save_evidence(
                image,
                ROOT / global_cfg.get("evidence_directory", "data/bot-evidence"),
                device,
                "world-boss-radar-acquire",
            )
            logger.info("world boss radar evidence saved: %s", evidence)
            logger.info("world boss spawn lag elapsed; radar target row 1 acquisition and AUTO")
            if actions_enabled:
                radar_select_first_target(adb, device, device_boss, logger)
                # World-boss entry always resets AUTO to OFF. Buffs have already
                # been used above, so force exactly one AUTO click. Do not tap the
                # separate attack button afterwards: on this client that manual
                # input cancels AUTO a few seconds after it was enabled.
                logger.info("world boss AUTO: preserve active state or enable and verify")
                ensure_auto_active(adb, device, device_boss, logger)
                # Start loot-toggle input only after the scheduled buffs,
                # radar selection, and AUTO input have completed. Previously
                # this thread started first and interleaved taps with them.
                if not (runtime.pickup_tapper and runtime.pickup_tapper.is_alive()):
                    logger.warning(
                        "world boss combat ready; continuous pickup toggle starts"
                    )
                    start_world_boss_pickup_tapper(
                        adb, device, device_boss["pickup_point"], cfg, runtime
                    )
            runtime.state = "combat"
            runtime.state_since = monotonic_now
            runtime.last_action = monotonic_now
            runtime.last_loot_pixels = count_loot_text(image, cfg["loot_region"])
    elif runtime.state == "combat":
        safe_pixels = count_safe_zone_color(image, device_cfg["regions"]["zone_label"])
        safe_minimum = int(device_cfg.get("safe_zone_cyan_pixels", 150))
        runtime.arena_missing_frames = (
            runtime.arena_missing_frames + 1 if safe_pixels < safe_minimum else 0
        )
        if runtime.arena_missing_frames >= int(cfg.get("arena_exit_confirm_frames", 3)):
            evidence = save_evidence(
                image,
                ROOT / global_cfg.get("evidence_directory", "data/bot-evidence"),
                device,
                "world-boss-arena-exited",
            )
            logger.warning("world boss arena exit confirmed; evidence=%s", evidence)
            save_world_boss_marker(device, runtime.completed_slot, "complete")
            runtime.state = "idle"
            runtime.suppress_until = monotonic_now + float(cfg["completion_cooldown_seconds"])
            runtime.state_since = monotonic_now
            return runtime.state
        if (
            runtime.entered_at_wall
            and time.time() - runtime.entered_at_wall
            >= float(cfg.get("maximum_arena_session_seconds", 900))
        ):
            logger.error("world boss arena session exceeded limit; restart game and resume hunting")
            if actions_enabled and restart_game_and_resume(adb, device, device_cfg, logger):
                save_world_boss_marker(device, runtime.completed_slot, "complete")
                runtime.state = "idle"
            return runtime.state
        loot_pixels = count_loot_text(image, cfg["loot_region"])
        loot_change = max(0, loot_pixels - runtime.last_loot_pixels)
        thin_loot_pixels = count_thin_loot_text(image, cfg["loot_region"])
        drop_signature = (
            loot_pixels >= int(cfg["minimum_loot_text_pixels"])
            and thin_loot_pixels >= int(cfg.get("minimum_thin_loot_text_pixels", 10000))
        )
        runtime.last_loot_pixels = loot_pixels
        if elapsed >= float(cfg["minimum_combat_seconds"]) and drop_signature:
            runtime.loot_frames += 1
        else:
            runtime.loot_frames = 0
        if runtime.loot_frames >= int(cfg.get("loot_confirm_frames", 2)):
            logger.warning(
                "world boss death/drop detected loot_pixels=%s change_pixels=%s thin_pixels=%s",
                loot_pixels,
                loot_change,
                thin_loot_pixels,
            )
            evidence = save_evidence(
                image,
                ROOT / global_cfg.get("evidence_directory", "data/bot-evidence"),
                device,
                "world-boss-loot-detected",
            )
            logger.info("world boss loot evidence saved: %s", evidence)
            runtime.state = "loot"
            runtime.state_since = monotonic_now
            runtime.last_action = 0.0
            runtime.loot_empty_frames = 0
            runtime.motion_index = 0
            # During the configured approach window, pickup taps alone move the character
            # to the first drop.  Micro-movement begins when ownership opens.
            runtime.loot_arrived_at = 0.0
            runtime.loot_motion_reference = None
            runtime.loot_movement_seen = False
            runtime.loot_stationary_frames = 0
            if actions_enabled:
                approach_seconds = float(cfg.get("loot_approach_seconds", 4.0))
                collection_seconds = float(cfg.get("loot_collection_seconds", 15.0))
                logger.warning(
                    "world boss continuous pickup starts immediately total=%.2f approach=%.2f",
                    collection_seconds,
                    approach_seconds,
                )
                tapper_active = bool(
                    runtime.pickup_tapper and runtime.pickup_tapper.is_alive()
                )
                if not tapper_active:
                    start_world_boss_pickup_tapper(
                        adb, device, device_boss["pickup_point"], cfg, runtime
                    )
                    tapper_active = True
                actual = collect_world_boss_loot_continuously(
                    adb, device, device_boss, cfg, runtime,
                    external_tapper_active=tapper_active,
                )
                stop_world_boss_pickup_tapper(runtime)
                runtime.loot_arrived_at = time.monotonic()
                logger.warning(
                    "world boss continuous pickup complete actual=%.2f; return and resume",
                    actual,
                )
                final_image = screenshot(adb, device)
                final_evidence = save_evidence(
                    final_image,
                    ROOT / global_cfg.get("evidence_directory", "data/bot-evidence"),
                    device,
                    "world-boss-loot-collection-complete",
                )
                logger.info("world boss final loot evidence saved: %s", final_evidence)
                recover_and_resume(adb, device, device_cfg, logger)
                save_world_boss_marker(device, runtime.completed_slot, "complete")
                runtime.state = "idle"
                runtime.suppress_until = time.monotonic() + float(
                    cfg["completion_cooldown_seconds"]
                )
                runtime.state_since = time.monotonic()
                runtime.loot_frames = 0
                runtime.loot_empty_frames = 0
                runtime.loot_motion_reference = None
                runtime.loot_movement_seen = False
                runtime.loot_stationary_frames = 0
                runtime.last_loot_pixels = 0
                return runtime.state
            else:
                runtime.loot_arrived_at = monotonic_now
        elif monotonic_now - runtime.last_action >= float(cfg["reacquire_seconds"]):
            logger.info(
                "world boss combat sample loot_pixels=%s safe_pixels=%s",
                loot_pixels,
                safe_pixels,
            )
            if actions_enabled:
                radar_select_first_target(adb, device, device_boss, logger)
            runtime.last_action = monotonic_now
    elif runtime.state == "loot":
        loot_pixels = count_loot_text(image, cfg["loot_region"])
        if not runtime.loot_arrived_at:
            approach_seconds = float(cfg.get("loot_approach_seconds", 3.0))
            if elapsed >= approach_seconds:
                runtime.loot_arrived_at = monotonic_now
                logger.info(
                    "world boss first-drop approach complete elapsed=%.2f; start micro-move pickup",
                    elapsed,
                )
                evidence = save_evidence(
                    image,
                    ROOT / global_cfg.get("evidence_directory", "data/bot-evidence"),
                    device,
                    "world-boss-loot-arrived",
                )
                logger.info("world boss loot-arrival evidence saved: %s", evidence)
                if actions_enabled:
                    loot_motion_cycle(adb, device, device_boss, cfg, runtime)
            elif actions_enabled:
                burst_tap(
                    adb,
                    device,
                    device_boss["pickup_point"],
                    int(cfg.get("loot_approach_pickup_count", 4)),
                    float(cfg.get("pickup_burst_delay_seconds", 0.09)),
                )
            return runtime.state

        if monotonic_now - runtime.loot_arrived_at < float(
            cfg.get("loot_arrival_wait_seconds", 1.0)
        ):
            return runtime.state

        if elapsed >= float(cfg.get("minimum_loot_seconds", 5.0)):
            if loot_pixels < int(cfg["minimum_loot_text_pixels"]):
                runtime.loot_empty_frames += 1
            else:
                runtime.loot_empty_frames = 0
        finished = (
            elapsed > float(cfg["loot_duration_seconds"])
            or runtime.loot_empty_frames >= int(cfg.get("loot_empty_confirm_frames", 4))
        )
        if not finished:
            if actions_enabled:
                loot_motion_cycle(adb, device, device_boss, cfg, runtime)
        else:
            logger.info(
                "world boss loot complete elapsed=%.1f empty_frames=%s; return and resume",
                elapsed,
                runtime.loot_empty_frames,
            )
            if actions_enabled:
                recover_and_resume(adb, device, device_cfg, logger)
                save_world_boss_marker(device, runtime.completed_slot, "complete")
            runtime.state = "idle"
            runtime.suppress_until = monotonic_now + float(cfg["completion_cooldown_seconds"])
            runtime.state_since = monotonic_now
            runtime.loot_frames = 0
            runtime.loot_empty_frames = 0
            runtime.loot_motion_reference = None
            runtime.loot_movement_seen = False
            runtime.loot_stationary_frames = 0
    return runtime.state


def close_blocking_ui_for_return(
    adb: str, device: str, device_cfg: dict, logger, attempts: int = 3
) -> bool:
    """Close known modal UI before tapping the return-scroll hotbar slot."""
    for attempt in range(1, attempts + 1):
        frame = screenshot(adb, device)
        if is_potion_quick_settings_open(frame):
            logger.warning("emergency return closes potion quick-settings attempt=%s", attempt)
            tap(adb, device, 354, 51, bypass_manual_control=True)
        elif is_main_menu_open(frame, [900, 80, 1270, 680]):
            logger.warning("emergency return closes main menu attempt=%s", attempt)
            tap(adb, device, 1235, 43, bypass_manual_control=True)
        elif (
            is_confirmation_dialog_open(frame)
            or warehouse_overlay_visible(frame, device_cfg)
            or shop_overlay_visible(frame, device_cfg)
        ):
            logger.warning("emergency return closes modal/NPC UI with BACK attempt=%s", attempt)
            run_adb(adb, device, "shell", "input", "keyevent", "4")
        else:
            return True
        time.sleep(0.25)

    frame = screenshot(adb, device)
    blocked = (
        is_potion_quick_settings_open(frame)
        or is_main_menu_open(frame, [900, 80, 1270, 680])
        or is_confirmation_dialog_open(frame)
        or warehouse_overlay_visible(frame, device_cfg)
        or shop_overlay_visible(frame, device_cfg)
    )
    if blocked:
        logger.error("emergency return UI remained open after %s close attempts", attempts)
    return not blocked


def return_to_town(adb: str, device: str, device_cfg: dict, logger) -> bool:
    """Issue return and retry quickly until the safe-zone label is visible."""
    attempts = int(device_cfg.get("return_retry_attempts", 3))
    timeout = float(device_cfg.get("return_verify_timeout_seconds", 2.5))
    interval = float(device_cfg.get("return_verify_interval_seconds", 0.2))
    minimum = int(device_cfg.get("safe_zone_cyan_pixels", 150))
    required_safe_frames = int(device_cfg.get("return_safe_confirm_frames", 2))
    for attempt in range(1, attempts + 1):
        logger.warning("return attempt %s/%s", attempt, attempts)
        # A hotbar tap cannot activate the return scroll while a menu, dialog,
        # warehouse, shop, or potion panel owns input. Close and re-check those
        # overlays before every retry; never assume the slot tap reached the HUD.
        close_blocking_ui_for_return(adb, device, device_cfg, logger)
        actions = (
            device_cfg.get("emergency_return_actions", device_cfg["return_actions"])
            if attempt == 1 else device_cfg["return_actions"]
        )
        execute_actions(adb, device, actions, logger)
        deadline = time.monotonic() + timeout
        safe = 0
        safe_frames = 0
        while time.monotonic() < deadline:
            frame = screenshot(adb, device)
            safe = count_safe_zone_color(frame, device_cfg["regions"]["zone_label"])
            if safe >= minimum:
                safe_frames += 1
                if safe_frames >= required_safe_frames:
                    logger.info(
                        "return verified safe=%s minimum=%s frames=%s attempt=%s",
                        safe, minimum, safe_frames, attempt,
                    )
                    return True
            else:
                safe_frames = 0
            time.sleep(interval)
        logger.error("return attempt %s failed safe=%s minimum=%s", attempt, safe, minimum)
    return False


def wait_for_town_hp_recovery(adb: str, device: str, device_cfg: dict, logger) -> bool:
    """Never enter a hunting field while a revived character is still weak."""
    target = float(device_cfg.get("death_recovery_hp_ratio", 0.90))
    timeout = float(device_cfg.get("death_recovery_timeout_seconds", 180))
    deadline = time.monotonic() + timeout
    confirmed = 0
    recovery_item_point = device_cfg.get("town_hp_recovery_item_point")
    recovery_item_interval = float(device_cfg.get("town_hp_recovery_item_interval_seconds", 0.35))
    next_recovery_tap = 0.0
    while time.monotonic() < deadline:
        frame = screenshot(adb, device)
        safe = count_safe_zone_color(frame, device_cfg["regions"]["zone_label"])
        hp = measure_hp(frame, device_cfg["regions"]["hp_bar"])
        logger.info("town HP recovery hp=%.3f safe=%s target=%.3f", hp, safe, target)
        in_town = (
            safe >= int(device_cfg.get("safe_zone_cyan_pixels", 150))
            or town_location_visible(frame, device_cfg)
        )
        if not in_town:
            logger.error("safe-zone marker disappeared during HP recovery")
            return False
        if hp >= target:
            confirmed += 1
            if confirmed >= 2:
                return True
        else:
            confirmed = 0
            # Giran can show "natural recovery unavailable" when the character
            # is overweight. Waiting in front of the merchant can therefore
            # never raise HP and used to strand the worker here indefinitely.
            # Consume the explicitly configured hotbar recovery item while the
            # town/safe-zone check above is still valid.
            now = time.monotonic()
            if recovery_item_point and now >= next_recovery_tap:
                tap(adb, device, *recovery_item_point)
                next_recovery_tap = now + recovery_item_interval
                logger.info(
                    "town natural recovery unavailable/slow; use recovery item at %s",
                    recovery_item_point,
                )
        time.sleep(1.0)
    return False


def recover_and_resume(
    adb: str,
    device: str,
    device_cfg: dict,
    logger,
    already_in_town: bool = False,
):
    """Return to town, finish mandatory town chores, then resume hunting."""
    if not already_in_town:
        if "regions" in device_cfg and not return_to_town(adb, device, device_cfg, logger):
            logger.critical("all return attempts failed; follow-up clicks aborted")
            return None
        if "regions" not in device_cfg:
            execute_actions(adb, device, device_cfg["return_actions"], logger)
    else:
        logger.warning("safe-town watchdog recovery: skip redundant return command")
    fixed_town_actions = device_cfg.get("fixed_town_actions", [])
    if fixed_town_actions and not execute_actions(adb, device, fixed_town_actions, logger):
        logger.error("fixed-town routing failed; town chores aborted")
        return None
    if device_cfg.get("town_actions_enabled", True):
        if not execute_actions(adb, device, device_cfg.get("town_actions", []), logger):
            logger.error("town routine verification failed; hunting route aborted")
            return None
    else:
        logger.info("town NPC clicks disabled; waiting for safe HP recovery")
        deadline = time.monotonic() + float(device_cfg.get("town_recovery_timeout_seconds", 60))
        target = float(device_cfg.get("town_recovery_hp_ratio", 0.90))
        while time.monotonic() < deadline:
            hp = measure_hp(screenshot(adb, device), device_cfg["regions"]["hp_bar"])
            logger.info("town recovery hp=%.3f target=%.3f", hp, target)
            if hp >= target:
                break
            time.sleep(1.0)
        execute_actions(adb, device, device_cfg.get("recovery_cleanup_actions", []), logger)
    if "regions" in device_cfg and not wait_for_town_hp_recovery(adb, device, device_cfg, logger):
        logger.error("HP did not recover after town chores; hunting route aborted")
        return None
    routes = device_cfg["hunting_routes"]
    round_robin = device_cfg.get("hunting_route_mode") == "round_robin"
    route_index = load_hunting_route_index(device, len(routes)) if round_robin else -1
    route = routes[route_index] if round_robin else random.choice(routes)
    logger.info(
        "%s hunting route selected: %s",
        "alternating" if round_robin else "random",
        route.get("name", ""),
    )
    completed = execute_actions(adb, device, route["actions"], logger)
    if round_robin and completed:
        save_hunting_route_index(device, (route_index + 1) % len(routes))
    if not completed:
        logger.critical(
            "hunting route did not confirm AUTO; return to town instead of leaving character exposed"
        )
        if "regions" in device_cfg:
            return_to_town(adb, device, device_cfg, logger)
        return None
    return route


def update_town_watchdog(
    safe_since: float | None,
    now: float,
    watchable_safe_town: bool,
    timeout_seconds: float,
) -> tuple[float | None, bool]:
    """Track a continuous safe-town stay without coupling it to the UI loop."""
    if not watchable_safe_town:
        return None, False
    started = now if safe_since is None else safe_since
    return started, now - started >= timeout_seconds


def update_auto_inactive_frames(current: int, active: bool, watchable: bool) -> int:
    """Require a sustained missing AUTO ring; its combat animation blinks off briefly."""
    if not watchable or active:
        return 0
    return current + 1


def restart_game_and_resume(adb: str, device: str, device_cfg: dict, logger) -> bool:
    """Leave teleport-blocked instances by reconnecting the same character."""
    package = device_cfg.get("game_package", "com.tuhota.tuhota")
    logger.warning("restart game to leave blocked instance package=%s", package)
    run_adb(adb, device, "shell", "am", "force-stop", package)
    time.sleep(float(device_cfg.get("game_restart_delay_seconds", 2)))
    run_adb(
        adb, device, "shell", "monkey", "-p", package,
        "-c", "android.intent.category.LAUNCHER", "1",
    )
    time.sleep(float(device_cfg.get("game_title_wait_seconds", 20)))
    tap(adb, device, *device_cfg.get("game_title_start_point", [640, 500]))
    time.sleep(float(device_cfg.get("character_select_wait_seconds", 12)))
    tap(adb, device, *device_cfg.get("current_character_enter_point", [1085, 660]))
    time.sleep(float(device_cfg.get("character_enter_wait_seconds", 18)))
    return recover_and_resume(adb, device, device_cfg, logger) is not None


def recover_after_death(adb: str, device: str, device_cfg: dict, logger, resume_hunting: bool = True):
    """Restart after death, recover safely, perform town chores, and hunt again."""
    point = device_cfg.get("death_restart_point", [640, 570])
    logger.critical("death panel detected; restarting character at %s", point)
    tap(adb, device, *point)
    time.sleep(float(device_cfg.get("death_restart_load_seconds", 5.0)))

    deadline = time.monotonic() + float(device_cfg.get("death_recovery_timeout_seconds", 180))
    recovered_frames = 0
    last_restart_tap = time.monotonic()
    retry_seconds = float(device_cfg.get("death_restart_retry_seconds", 3.0))
    while time.monotonic() < deadline:
        frame = screenshot(adb, device)
        safe = count_safe_zone_color(frame, device_cfg["regions"]["zone_label"])
        hp = measure_hp(frame, device_cfg["regions"]["hp_bar"])
        logger.info("death restart verification hp=%.3f safe=%s", hp, safe)
        if safe >= int(device_cfg.get("safe_zone_cyan_pixels", 150)):
            recovered_frames += 1
            if recovered_frames >= 2:
                break
        else:
            recovered_frames = 0
            # A dialogue/quest overlay behind the death panel can swallow the
            # first restart input. Do not spend the whole recovery timeout only
            # observing the same panel; retry the verified restart button.
            if (
                time.monotonic() - last_restart_tap >= retry_seconds
                and is_death_panel_visible(frame, device_cfg)
            ):
                executed = tap(adb, device, *point)
                logger.warning("death restart retry executed=%s", executed)
                last_restart_tap = time.monotonic()
        time.sleep(2.0)
    if recovered_frames < 2:
        logger.error("death restart did not reach a safe town; risky clicks aborted")
        return None

    if not resume_hunting:
        logger.warning("quest-mode death recovery complete; staying in safe town without chores or hunting route")
        return {"name": "quest-safe-town"}

    fixed = device_cfg.get("fixed_town_actions", [])
    if fixed and not execute_actions(adb, device, fixed, logger):
        return None
    if device_cfg.get("town_actions_enabled", True):
        if not execute_actions(adb, device, device_cfg.get("town_actions", []), logger):
            return None
    if not wait_for_town_hp_recovery(adb, device, device_cfg, logger):
        logger.error("post-death HP did not recover after town chores; hunting route aborted")
        return None
    routes = device_cfg["hunting_routes"]
    index = load_hunting_route_index(device, len(routes))
    route = routes[index]
    logger.info("post-death hunting route selected: %s", route.get("name", ""))
    completed = execute_actions(adb, device, route["actions"], logger)
    if completed:
        save_hunting_route_index(device, (index + 1) % len(routes))
    return route if completed else None


def recover_quest_to_town(adb: str, device: str, device_cfg: dict, logger):
    """Quest mode must never choose a normal hunting route after escape."""
    if "regions" in device_cfg and not return_to_town(adb, device, device_cfg, logger):
        logger.critical("all quest return attempts failed; follow-up clicks aborted")
        return None
    if "regions" not in device_cfg:
        execute_actions(adb, device, device_cfg["return_actions"], logger)
    fixed_town_actions = device_cfg.get("fixed_town_actions", [])
    if fixed_town_actions:
        execute_actions(adb, device, fixed_town_actions, logger)
    execute_actions(adb, device, device_cfg.get("town_actions", []), logger)
    logger.warning("quest recovery complete; normal hunting route intentionally skipped")


def quest_mode_enabled(global_cfg: dict) -> bool:
    """Quest mode is opt-in; a stale marker must never change normal hunting."""
    marker = global_cfg.get("quest_mode_marker")
    if not marker:
        return False
    try:
        payload = json.loads((ROOT / marker).read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, ValueError, TypeError, json.JSONDecodeError):
        return False
    return payload.get("enabled") is True and payload.get("mode") == "daily-quests"


def device_loop(global_cfg: dict, device_cfg: dict, once: bool = False):
    adb = global_cfg["adb_path"]
    device = device_cfg["device"]
    interval = float(global_cfg["poll_interval_seconds"])
    output = ROOT / global_cfg["evidence_directory"]
    history: deque[FrameState] = deque(maxlen=30)
    cooldown_until = 0.0
    logger = logging.getLogger(device)
    boss_session = load_world_boss_session(device)
    world_boss = WorldBossRuntime(
        completed_slot=str(boss_session.get("slot", "")),
        entered_at_wall=float(boss_session.get("entered_at", 0.0) or 0.0),
    )
    boss_enabled = (
        global_cfg.get("world_boss", {}).get("enabled", False)
        and device_cfg.get("world_boss", {}).get("enabled", False)
    )
    if boss_enabled and world_boss_session_is_restorable(
        boss_session, datetime.now(), global_cfg.get("world_boss", {})
    ):
        world_boss.state = "combat"
        world_boss.state_since = time.monotonic()
        world_boss.last_action = world_boss.state_since
        logger.warning("restored unfinished world boss arena session from disk")
    elif boss_enabled and boss_session.get("phase") == "arena":
        save_world_boss_marker(device, world_boss.completed_slot, "complete")
        logger.warning(
            "discarded expired world boss arena session slot=%s",
            world_boss.completed_slot,
        )
    auto_watchdog_at = 0.0
    auto_inactive_frames = 0
    town_safe_since = None
    town_last_safe_at = None
    town_watchdog_cooldown_until = 0.0
    warehouse_visible_since = None
    warehouse_last_seen_at = None
    shop_visible_since = None
    overlay_visible_since = None
    diagnostic_at = 0.0
    diagnostic_slot = 0
    manual_pause_logged = False

    while True:
        if SHUTDOWN_REQUEST.exists():
            stop_world_boss_pickup_tapper(world_boss)
            logger.info("shutdown request detected; monitor exits cleanly")
            return None
        image = screenshot(adb, device)
        now = time.monotonic()
        if now >= diagnostic_at:
            save_diagnostic_frame(image, output, device, diagnostic_slot)
            diagnostic_slot = (diagnostic_slot + 1) % 24
            diagnostic_at = now + 5.0
        if manual_control_active(now):
            if not manual_pause_logged:
                logger.info("physical LDPlayer mouse input detected; suspend macro actions")
                if bool(global_cfg.get("manual_control", {}).get("disable_auto_on_input", True)):
                    boss_cfg = device_cfg.get("world_boss", {})
                    if is_auto_combat_active(image, device_cfg):
                        point = boss_cfg.get("auto_point", [998, 548])
                        executed = tap(
                            adb, device, *point, bypass_manual_control=True
                        )
                        logger.info(
                            "manual takeover: disable game AUTO executed=%s", executed
                        )
                manual_pause_logged = True
            history.clear()
            if once:
                return None
            time.sleep(interval)
            continue
        if manual_pause_logged:
            logger.info("manual input quiet period elapsed; resume macro monitoring")
            manual_pause_logged = False
        quest_mode = quest_mode_enabled(global_cfg)
        if is_death_panel_visible(image, device_cfg):
            evidence = save_evidence(image, output, device, "death")
            logger.critical("death detected evidence=%s", evidence)
            if not global_cfg["dry_run"] and device_cfg.get("actions_enabled", False):
                recover_after_death(adb, device, device_cfg, logger, resume_hunting=not quest_mode)
            history.clear()
            world_boss.state = "idle"
            auto_watchdog_at = time.monotonic() + 10.0
            if once:
                return None
            time.sleep(interval)
            continue
        shop_detected = shop_overlay_visible(image, device_cfg)
        if shop_detected:
            if shop_visible_since is None:
                shop_visible_since = now
                logger.warning("shop UI remained open; start dedicated close watchdog")
            shop_cfg = device_cfg.get("shop_watchdog", {})
            if now - shop_visible_since >= float(shop_cfg.get("stale_timeout_seconds", 8.0)):
                evidence = save_evidence(image, output, device, "shop-stuck")
                logger.warning("shop UI stuck; close and resume town recovery evidence=%s", evidence)
                # A shop cannot coexist with an active boss arena.  Clear any
                # persisted/interrupted boss state before starting the normal
                # town route, otherwise its deadline can trigger a second
                # return immediately after teleporting to the hunting field.
                stop_world_boss_pickup_tapper(world_boss)
                active_boss_slot = world_boss.pending_slot or world_boss.completed_slot
                if world_boss.state != "idle" and active_boss_slot:
                    save_world_boss_marker(device, active_boss_slot, "complete")
                world_boss.state = "idle"
                world_boss.pending_slot = ""
                if not global_cfg["dry_run"] and device_cfg.get("actions_enabled", False):
                    tap(adb, device, *shop_cfg.get("close_point", [1235, 43]))
                    time.sleep(float(shop_cfg.get("close_wait_seconds", .8)))
                    recover_and_resume(adb, device, device_cfg, logger, already_in_town=True)
                shop_visible_since = None
            history.clear()
            if once:
                return None
            time.sleep(interval)
            continue
        shop_visible_since = None

        warehouse_detected = warehouse_overlay_visible(image, device_cfg)
        if warehouse_detected:
            warehouse_last_seen_at = now
        warehouse_detection_grace = float(
            device_cfg.get("warehouse_watchdog", {}).get(
                "detection_loss_grace_seconds", 30
            )
        )
        warehouse_session_active = warehouse_detected or (
            warehouse_visible_since is not None
            and warehouse_last_seen_at is not None
            and now - warehouse_last_seen_at < warehouse_detection_grace
        )
        if warehouse_session_active:
            if warehouse_visible_since is None:
                warehouse_visible_since = now
                logger.info("warehouse UI opened; suspend automation for manual interaction")
            warehouse_open_seconds = now - warehouse_visible_since
            stale_timeout = float(
                device_cfg["warehouse_watchdog"].get("stale_timeout_seconds", 300)
            )
            if warehouse_open_seconds < stale_timeout:
                history.clear()
                if once:
                    return None
                time.sleep(interval)
                continue
            evidence = save_evidence(image, output, device, "warehouse-stuck")
            logger.warning(
                "warehouse UI remained open for %.1fs; close it and resume town watchdog evidence=%s",
                warehouse_open_seconds,
                evidence,
            )
            if not global_cfg["dry_run"] and device_cfg.get("actions_enabled", False):
                close_point = device_cfg["warehouse_watchdog"].get("close_point", [1235, 43])
                tap(adb, device, *close_point)
                time.sleep(float(device_cfg["warehouse_watchdog"].get("close_wait_seconds", .8)))
            history.clear()
            world_boss.state = "idle"
            town_safe_since = None
            town_last_safe_at = None
            town_watchdog_cooldown_until = 0.0
            warehouse_visible_since = None
            warehouse_last_seen_at = None
            if once:
                return None
            continue
        warehouse_visible_since = None
        warehouse_last_seen_at = None
        generic_overlay_open = is_close_overlay_open(image, [1200, 5, 1247, 75])
        confirmation_dialog_open = is_confirmation_dialog_open(image)
        # A field combat effect can resemble the generic top-right close icon.
        # Only suspend monitoring for this UI while town is independently
        # confirmed; field survival monitoring must never be paused by it.
        overlay_is_safe_to_suspend = False
        if generic_overlay_open:
            overlay_is_safe_to_suspend = generic_overlay_close_allowed(image, device_cfg)
        if generic_overlay_open and overlay_is_safe_to_suspend:
            if overlay_visible_since is None:
                overlay_visible_since = now
                logger.info("NPC/overlay UI remained after a routine; start generic close watchdog")
            overlay_timeout = float(device_cfg.get("overlay_watchdog_seconds", 20.0))
            if now - overlay_visible_since >= overlay_timeout:
                evidence = save_evidence(image, output, device, "overlay-stuck")
                logger.warning(
                    "generic overlay remained open for %.1fs; close it so town recovery can continue evidence=%s",
                    now - overlay_visible_since,
                    evidence,
                )
                if not global_cfg["dry_run"] and device_cfg.get("actions_enabled", False):
                    tap(adb, device, *device_cfg.get("overlay_close_point", [1235, 43]))
                    time.sleep(float(device_cfg.get("overlay_close_wait_seconds", 0.8)))
                overlay_visible_since = None
                history.clear()
                town_safe_since = None
                town_last_safe_at = None
                town_watchdog_cooldown_until = 0.0
                if once:
                    return None
                continue
            history.clear()
            if once:
                return None
            time.sleep(interval)
            continue
        overlay_visible_since = None
        state = FrameState(
            timestamp=now,
            hp_ratio=measure_hp(image, device_cfg["regions"]["hp_bar"]),
            cyan_pixels=count_cyan(image, device_cfg["regions"]["world_player_names"]),
            hostile_magenta_pixels=count_hostile_magenta(
                image, device_cfg["regions"]["world_player_names"]
            ),
            pvp_red_pixels=count_pvp_red(
                image, device_cfg["regions"]["pvp_indicator"]
            ),
            safe_zone_pixels=count_safe_zone_color(
                image, device_cfg["regions"]["zone_label"]
            ),
            pvp_swords_red_pixels=count_pvp_red(
                image,
                device_cfg["regions"].get("pvp_swords", [1030, 450, 1170, 600]),
            ),
            pvp_skull_red_pixels=count_pvp_red(
                image,
                device_cfg["regions"].get("pvp_skull", [1170, 450, 1270, 600]),
            ),
            pvp_target_red_pixels=count_pvp_red(
                image,
                device_cfg["regions"].get("pvp_target", [610, 0, 690, 95]),
            ),
        )
        history.append(state)
        blocking_ui = threat_monitoring_blocked(image)
        threat, reason = detect_threat(
            history,
            global_cfg,
            # Safety-zone cyan is only a routing hint; combat effects can
            # imitate it in Normal Zone. Never suppress real low HP.
            emergency_in_safe_zone=True,
            # Menus/dialogs contain artwork that resembles PvP indicators, so
            # suppress visual PvP rules while they are open. Critical HP must
            # still escape; blocking every threat caused recorded deaths.
            emergency_only=quest_mode or blocking_ui,
            zero_hp_is_valid=True,
        )
        if blocking_ui and not threat:
            reason = "blocking-ui-open"
        logger.info("state %s threat=%s", reason, threat)

        if threat and now >= cooldown_until:
            evidence = save_evidence(image, output, device, "threat")
            logger.warning("PvP threat detected: %s evidence=%s", reason, evidence)
            if global_cfg["dry_run"] or not device_cfg.get("actions_enabled", False):
                logger.warning(
                    "actions disabled: dry_run=%s device.actions_enabled=%s",
                    global_cfg["dry_run"],
                    device_cfg.get("actions_enabled", False),
                )
            else:
                if quest_mode:
                    recover_quest_to_town(adb, device, device_cfg, logger)
                else:
                    recover_and_resume(adb, device, device_cfg, logger)
            world_boss.state = "idle"
            # A normal HP/PK recovery is not a completed world boss. Resume
            # icon detection almost immediately so an imminent raid is not
            # skipped for the full completion cooldown.
            world_boss.suppress_until = time.monotonic() + float(
                global_cfg.get("world_boss", {}).get("threat_recovery_cooldown_seconds", 5)
            )
            cooldown_until = now + float(global_cfg["detection"]["cooldown_seconds"])
            history.clear()

        if not threat:
            world_boss_tick(
                image,
                now,
                datetime.now(),
                adb,
                device,
                global_cfg,
                device_cfg,
                world_boss,
                logger,
            )

        safe_minimum = int(device_cfg.get("safe_zone_cyan_pixels", 150))
        town_location = town_location_visible(image, device_cfg)
        field_ready = (
            state.hp_ratio > 0.40
            and state.safe_zone_pixels < safe_minimum
            and not town_location
        )
        menus_closed = (
            not is_main_menu_open(image, [900, 80, 1270, 680])
            # The menu notification badge sits at x=1250..1265 and used to
            # look like an overlay close button, permanently suppressing the
            # town watchdog. Real top-right close buttons remain left of it.
            and not is_close_overlay_open(image, [1200, 5, 1247, 75])
        )
        town_watchdog_context = (
            not threat
            and not quest_mode
            and world_boss.state == "idle"
            and menus_closed
            and now >= town_watchdog_cooldown_until
        )
        # Safety Zone is not equivalent to town: event dungeons can be safe
        # while the character is legitimately hunting. Start the town-idle
        # recovery only from the independently verified Giran location label.
        if town_watchdog_context and town_location:
            town_last_safe_at = now
        safe_detection_grace = float(
            device_cfg.get("town_safe_detection_grace_seconds", 5.0)
        )
        watchable_safe_town = (
            town_watchdog_context
            and town_last_safe_at is not None
            and now - town_last_safe_at <= safe_detection_grace
        )
        if not town_watchdog_context:
            town_last_safe_at = None
        town_safe_since, town_recovery_due = update_town_watchdog(
            town_safe_since,
            now,
            watchable_safe_town,
            float(device_cfg.get("town_idle_watchdog_seconds", 15.0)),
        )
        if town_recovery_due:
            evidence = save_evidence(image, output, device, "town-idle-watchdog")
            logger.warning(
                "continuous safe-town stay detected; resume town chores and hunting evidence=%s",
                evidence,
            )
            if not global_cfg["dry_run"] and device_cfg.get("actions_enabled", False):
                recover_and_resume(adb, device, device_cfg, logger, already_in_town=True)
            town_safe_since = None
            town_last_safe_at = None
            history.clear()
            town_watchdog_cooldown_until = time.monotonic() + float(
                device_cfg.get("town_idle_watchdog_cooldown_seconds", 60.0)
            )
            auto_watchdog_at = time.monotonic() + 10.0
            if once:
                return state
            time.sleep(interval)
            continue
        if (
            not threat
            and not quest_mode
            and world_boss.state == "idle"
            and field_ready
            and menus_closed
        ):
            boss_cfg = device_cfg.get("world_boss", {})
            auto_active = is_auto_combat_active(image, device_cfg)
            auto_inactive_frames = update_auto_inactive_frames(
                auto_inactive_frames, auto_active, True
            )
            if auto_active and now >= auto_watchdog_at:
                logger.info("AUTO state active=True: field idle watchdog keeps hunting active")
                auto_watchdog_at = now + float(device_cfg.get("auto_watchdog_seconds", 8.0))
            required_frames = int(device_cfg.get("auto_watchdog_inactive_frames", 4))
            if auto_inactive_frames >= required_frames and now >= auto_watchdog_at:
                point = boss_cfg.get("auto_point", [998, 548])
                logger.warning(
                    "AUTO ring absent for %s consecutive frames; tap (%s, %s) once",
                    auto_inactive_frames,
                    point[0],
                    point[1],
                )
                tap(adb, device, *point)
                auto_inactive_frames = 0
                auto_watchdog_at = now + float(device_cfg.get("auto_watchdog_seconds", 8.0))
        else:
            auto_inactive_frames = 0

        if once:
            return state
        sleep_seconds = interval
        if world_boss.state in ("arena_wait", "combat"):
            sleep_seconds = float(
                global_cfg.get("world_boss", {}).get(
                    "combat_poll_interval_seconds", 0.05
                )
            )
        time.sleep(sleep_seconds)


def validate(config: dict):
    if not Path(config["adb_path"]).exists():
        raise FileNotFoundError(f"ADB not found: {config['adb_path']}")
    if not config.get("devices"):
        raise ValueError("at least one device must be configured")
    for device in config["devices"]:
        for name in ("hp_bar", "world_player_names", "pvp_indicator", "zone_label"):
            rect = device["regions"][name]
            if len(rect) != 4 or rect[2] <= rect[0] or rect[3] <= rect[1]:
                raise ValueError(f"invalid {name} region for {device['device']}: {rect}")
        if not config["dry_run"] and not device.get("hunting_routes"):
            raise ValueError(f"no hunting routes configured for {device['device']}")


def resolve_device_config(config: dict, device: dict) -> dict:
    """Let a test emulator reuse calibrated UI actions without enabling its source."""
    source_name = device.get("inherits_from")
    if not source_name:
        return device
    source = next((item for item in config["devices"] if item.get("name") == source_name), None)
    if source is None:
        raise ValueError(f"unknown inherited device config: {source_name}")
    resolved = copy.deepcopy(source)
    calibrated_keys = {"regions", "return_actions", "fixed_town_actions", "town_actions", "hunting_routes"}
    resolved.update({
        key: value for key, value in device.items()
        if key not in calibrated_keys | {"inherits_from", "world_boss"}
    })
    if "world_boss" in device:
        resolved["world_boss"].update(device["world_boss"])
    return resolved


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--device", help="monitor only this ADB serial")
    parser.add_argument("--once", action="store_true", help="measure one frame and exit")
    parser.add_argument("--log-file", type=Path, help="also write logs to this file")
    args = parser.parse_args()

    config = json.loads(args.config.read_text(encoding="utf-8"))
    validate(config)
    handlers = [logging.StreamHandler()]
    if args.log_file:
        args.log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(args.log_file, encoding="utf-8"))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        handlers=handlers,
    )
    devices = [resolve_device_config(config, item) for item in config["devices"]]
    if args.device:
        devices = [item for item in devices if item["device"] == args.device]
        if not devices:
            raise SystemExit(f"device is not configured: {args.device}")

    # One-device mode is intentional for actionable automation. Run one process
    # per player so a stalled emulator cannot delay the other player's escape.
    if len(devices) > 1 and not args.once:
        raise SystemExit("Select one device with --device; run one process per player.")
    if not args.once:
        for device in devices:
            if not acquire_device_instance_lock(device["device"]):
                raise SystemExit(
                    f"macro worker already running for {device['device']}; duplicate start refused"
                )
    manual_input = ManualInputMonitor(config.get("manual_control", {}))
    manual_input.start()
    try:
        for device in devices:
            if args.once:
                state = device_loop(config, device, once=True)
                print(
                    f"{device['device']} hp={state.hp_ratio:.3f} "
                    f"cyan={state.cyan_pixels} hostile={state.hostile_magenta_pixels} "
                    f"pvp_red={state.pvp_red_pixels} safe={state.safe_zone_pixels}"
                )
                continue

            # Keep the device lock in this process and recover transient ADB,
            # screenshot, or UI-loop failures without relying on a parent
            # supervisor process that Windows may terminate independently.
            restart_delay = 2.0
            while not SHUTDOWN_REQUEST.exists():
                started = time.monotonic()
                try:
                    device_loop(config, device, once=False)
                except Exception:
                    logging.getLogger(device["device"]).exception(
                        "worker loop failed; restarting in %.1fs", restart_delay
                    )
                if SHUTDOWN_REQUEST.exists():
                    break
                runtime = time.monotonic() - started
                time.sleep(restart_delay)
                restart_delay = 2.0 if runtime >= 60 else min(30.0, restart_delay * 2)
    finally:
        manual_input.stop()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("stopped", file=sys.stderr)
