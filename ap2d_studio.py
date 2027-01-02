#!/usr/bin/env python3
"""
AnnePro 2D 11-Layer, Global Layer HUD & Creative RGB Studio — Configurator, CLI & Safe IAP Flasher
for HEXCORE AnnePro 2D (USB 3311:a298) Patched 3.08 Firmware (11 Layers + Global Row-0 Layer Indicator + 7 Creative RGB Effects).

Zero third-party dependencies (pure Python 3 standard library).

Features:
- Vial-style visual 61-key ANSI Web Configurator (`python3 ap2d_studio.py gui`):
  * BLE RGB-on idle timeout (10..3600 seconds, firmware v6 or later).
  * 11-Layer Keymap Editor (TOP, FN1..FN9, TAP) with MO & TG support.
  * Creative RGB Effects Studio with an interactive 61-key preview,
    1-click Live Preview on physical keyboard (cmd 0x20/0x03), and 1-click
    Creative Playlist Installer (cmd 0x20/0x02) that replaces the 6 redundant
    solid-color factory presets with 7 creative procedural/reactive effects.
- Direct Linux /dev/hidraw* Liana USB HID transport.
- Safe IAP Flasher with SHA-256 verification, read-only start_addr==0x4000 check
  before erasing, and 1-click official stock 3.08 recovery.
"""
import argparse
import glob
import hashlib
import http.server
import json
import os
import select
import socketserver
import struct
import sys
import threading
import time
import urllib.parse
import webbrowser
import zlib

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PATCHED_FW_DEFAULT = os.path.join(SCRIPT_DIR, "annepro2_discovery_KEY_APP_3.08_11layers.bin")
_STOCK_CANDIDATES = (
    os.path.join(SCRIPT_DIR, "firmware", "stock", "annepro2_discovery_KEY_APP.bin"),
    os.path.join(SCRIPT_DIR, "annepro2-firmware", "annepro2d", "firmware", "3.08", "annepro2_discovery_KEY_APP.bin"),
)
STOCK_FW_DEFAULT = next((p for p in _STOCK_CANDIDATES if os.path.isfile(p)), _STOCK_CANDIDATES[0])
STOCK_FW_SHA256 = "ab7a91fe4150b18face32df40cb122b8fa95e4821ebeac63927b60ca6f69f7c1"

VID = 0x3311
PID = 0xA298
NUM_LAYERS = 11
NUM_KEYS = 61
BLE_SLEEP_MIN_S, BLE_SLEEP_DEFAULT_S, BLE_SLEEP_MAX_S = 10, 60, 3600
# Appended to the BLE timeout read, in order of preference, with the length of
# the reply. AP2V returns the major and minor version, AP2D only the major.
MOD_TAG = b"AP2D"
MOD_PROBES = ((b"AP2V", 8), (MOD_TAG, 7))
FLASH_START_ADDR = 0x00004000
MAX_FW_SIZE = 0x20000 - FLASH_START_ADDR  # 112 KB max inside 128 KB HT32F52352 Flash

LAYER_META = [
    {"id": 0,  "short": "TOP", "name": "Layer 0 — TOP (Base)",          "kind": "base", "mo": 0xA0C0, "tg": 0xA0D0},
    {"id": 1,  "short": "FN1", "name": "Layer 1 — FN1",                 "kind": "fn",   "mo": 0xA0C1, "tg": 0xA0D1},
    {"id": 2,  "short": "FN2", "name": "Layer 2 — FN2",                 "kind": "fn",   "mo": 0xA0C2, "tg": 0xA0D2},
    {"id": 3,  "short": "TAP", "name": "Layer 3 — TAP (Dedicated Tap)", "kind": "tap",  "mo": None,   "tg": None},
    {"id": 4,  "short": "FN3", "name": "Layer 4 — FN3",                 "kind": "fn",   "mo": 0xA0C4, "tg": 0xA0D4},
    {"id": 5,  "short": "FN4", "name": "Layer 5 — FN4",                 "kind": "fn",   "mo": 0xA0C5, "tg": 0xA0D5},
    {"id": 6,  "short": "FN5", "name": "Layer 6 — FN5",                 "kind": "fn",   "mo": 0xA0C6, "tg": 0xA0D6},
    {"id": 7,  "short": "FN6", "name": "Layer 7 — FN6",                 "kind": "fn",   "mo": 0xA0C7, "tg": 0xA0D7},
    {"id": 8,  "short": "FN7", "name": "Layer 8 — FN7",                 "kind": "fn",   "mo": 0xA0C8, "tg": 0xA0D8},
    {"id": 9,  "short": "FN8", "name": "Layer 9 — FN8",                 "kind": "fn",   "mo": 0xA0C9, "tg": 0xA0D9},
    {"id": 10, "short": "FN9", "name": "Layer 10 — FN9",                "kind": "fn",   "mo": 0xA0CA, "tg": 0xA0DA},
]

# Curated RGB Effect Catalog (7 brand-new Creative Firmware Effects + Clean Static White + Best Stock Dynamics)
# Redundant 6 solid primary colors (Red, Yellow, Green, Cyan, Blue, Purple) are removed & replaced!
RGB_EFFECTS = [
    {
        "id": 20, "custom": True, "replaces": "Solid Red",
        "name": "Cyberpunk Matrix Rain", "zh": "駭客任務數位雨",
        "desc": "14 獨立數位雨瀑布 + 按鍵觸發電光洋紅/青色故障脈衝",
        "palette": [0, 255, 85],
    },
    {
        "id": 22, "custom": True, "replaces": "Solid Yellow",
        "name": "Volcanic Hearth Fire", "zh": "真實熱力學火山火焰",
        "desc": "2D 熱力學細胞火焰模擬 + 每次敲擊引爆白熱火星向上竄升",
        "palette": [255, 110, 0],
    },
    {
        "id": 24, "custom": True, "replaces": "Solid Green",
        "name": "Aurora Borealis", "zh": "北極光流動幕簾",
        "desc": "極地翡翠綠／冰川青／極光紫 2D 幕簾波 + 打字觸發冰白流星閃爍",
        "palette": [0, 255, 160],
    },
    {
        "id": 25, "custom": True, "replaces": "Solid Cyan",
        "name": "Quantum Pond Ripples", "zh": "量子水波漣漪干涉",
        "desc": "最多 6 道圓形水波同時擴散疊加干涉 + 待機自動隨機落雨滴",
        "palette": [0, 220, 255],
    },
    {
        "id": 26, "custom": True, "replaces": "Solid Blue",
        "name": "Neon Cyberpunk Plasma", "zh": "賽博龐克電漿 + 雷射準星",
        "desc": "80s Synthwave 電漿波 + 敲擊即時發射整列／整欄霓虹雷射十字光束",
        "palette": [255, 0, 140],
    },
    {
        "id": 27, "custom": True, "replaces": "Solid Purple",
        "name": "Thermal Typing Heatmap", "zh": "打字熱力圖 + WPM 能量條",
        "desc": "FLIR 紅外線按鍵溫度記憶（白熱→橙紅→靛藍冷卻）+ 數字列即時打字連擊能量條",
        "palette": [255, 65, 20],
    },
    {
        "id": 8, "custom": True, "replaces": "Bonus Free Slot",
        "name": "11-Layer Cyber Radar", "zh": "11 層即時雷達 HUD",
        "desc": "即時讀取目前 11 層狀態切換專屬主題色，並在頂排白燈精準標示目前所在層數",
        "palette": [0, 210, 255],
    },
    {
        "id": 1, "custom": False, "replaces": None,
        "name": "Clean Static White", "zh": "純淨靜態白光（智慧高對比層級燈）",
        "desc": "純白背光下，目前所在層級鍵自動以高對比彩色常亮（Layer 0=Esc, 1..9=1..9, 10=0）",
        "palette": [255, 255, 255],
    },
    {
        "id": 1, "custom": False, "replaces": None,
        "name": "Layer Beacon Only", "zh": "極簡純層級燈（僅常亮目前層鍵）",
        "desc": "60 顆按鍵全暗，只純白常亮目前所在層級鍵（Layer 0=Esc, 1..9=1..9, 10=0）",
        "palette": [0, 0, 0],
    },
    {
        "id": 6, "custom": False, "replaces": None,
        "name": "Stock Rainbow Wave", "zh": "原廠彩虹流光",
        "desc": "原廠經典水平彩虹流動（完整保留）",
        "palette": [255,0,0, 255,160,0, 255,255,0, 0,255,0, 0,255,255, 0,80,255, 180,0,255],
    },
    {
        "id": 4, "custom": False, "replaces": None,
        "name": "Stock Breath Gradient", "zh": "原廠多彩呼吸",
        "desc": "原廠柔順多彩循環呼吸燈（完整保留）",
        "palette": [255,0,90, 0,220,255, 120,255,0, 180,0,255],
    },
    {
        "id": 13, "custom": False, "replaces": None,
        "name": "Stock Starry Sky", "zh": "原廠繁星點點",
        "desc": "原廠夜空星辰閃爍（完整保留）",
        "palette": [0,200,255, 255,120,255, 255,255,180],
    },
    {
        "id": 18, "custom": False, "replaces": None,
        "name": "Stock Black Hole", "zh": "原廠黑洞漩渦",
        "desc": "原廠中心漩渦光影（完整保留）",
        "palette": [140,0,255, 0,220,255, 255,0,120],
    },
    {
        "id": 14, "custom": False, "replaces": None,
        "name": "Stock Comet", "zh": "原廠流星劃過",
        "desc": "原廠橫向流星尾跡（完整保留）",
        "palette": [0,240,255, 255,255,255, 100,80,255],
    },
    {
        "id": 15, "custom": False, "replaces": None,
        "name": "Stock Trigger Pulse", "zh": "原廠觸發脈衝",
        "desc": "原廠按鍵觸發擴散波（完整保留）",
        "palette": [255,60,160, 0,220,255, 255,200,0],
    },
]

# Official ANSI 61-key row lengths & widths (from Hexcore anne-61b9bd00.js)
ROW_LENGTHS = [14, 14, 13, 12, 8]
KEY_WIDTHS = [
    1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 2,
    1.5, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1.5,
    1.75, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 2.25,
    2.25, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 2.75,
    1.25, 1.25, 1.25, 6.25, 1.25, 1.25, 1.25, 1.25,
]

# Exact 5x14 matrix (row, col) for each of the 61 ANSI keys (from annepro2d-d7f01b79.js)
KEY_MATRIX_POS = [
    # Row 0 (14)
    (0,0),(0,1),(0,2),(0,3),(0,4),(0,5),(0,6),(0,7),(0,8),(0,9),(0,10),(0,11),(0,12),(0,13),
    # Row 1 (14)
    (1,0),(1,1),(1,2),(1,3),(1,4),(1,5),(1,6),(1,7),(1,8),(1,9),(1,10),(1,11),(1,12),(1,13),
    # Row 2 (13)
    (2,0),(2,1),(2,2),(2,3),(2,4),(2,5),(2,6),(2,7),(2,8),(2,9),(2,10),(2,11),(2,12),
    # Row 3 (12)
    (3,0),(3,2),(3,3),(3,4),(3,5),(3,6),(3,7),(3,8),(3,9),(3,10),(3,11),(3,12),
    # Row 4 (8)
    (4,0),(4,2),(4,3),(4,6),(4,9),(4,10),(4,11),(4,12),
]
MATRIX_POS_TO_KEY = {r * 14 + c: idx for idx, (r, c) in enumerate(KEY_MATRIX_POS)}

# Official Hexcore Onboard Macro Bytecode Opcodes (Verified vs KEY_APP 3.08 @ 0x007AD4..0x007B56)
MACRO_OP_KEY_UP   = 1
MACRO_OP_KEY_DOWN = 2
MACRO_OP_DELAY    = 3
MAX_MACROS        = 64
MAX_MACRO_BYTES   = 4000


def xor_checksum(data):
    x = 0
    for b in data:
        x ^= (b & 0xFF)
    return x & 0xFF


def encode_macro_steps(steps):
    """Encode list of macro steps into 3-byte Hexcore firmware bytecode tuples."""
    out = bytearray()
    for st in steps:
        op = st.get("op")
        if op == "down":
            code = int(st.get("code", 0)) & 0xFFFF
            if code:
                out += struct.pack("<BH", MACRO_OP_KEY_DOWN, code)
        elif op == "up":
            code = int(st.get("code", 0)) & 0xFFFF
            if code:
                out += struct.pack("<BH", MACRO_OP_KEY_UP, code)
        elif op == "delay":
            ms = max(1, min(65535, int(st.get("ms", 10))))
            out += struct.pack("<BH", MACRO_OP_DELAY, ms)
    return bytes(out)


def decode_macro_steps(bytecode):
    """Decode raw 3-byte Hexcore macro bytecode (without 0,0,0 terminator) into step dicts."""
    steps = []
    for off in range(0, len(bytecode) - 2, 3):
        op, val = struct.unpack_from("<BH", bytecode, off)
        if op == 0:
            break
        if op == MACRO_OP_KEY_DOWN:
            steps.append({"op": "down", "code": val})
        elif op == MACRO_OP_KEY_UP:
            steps.append({"op": "up", "code": val})
        elif op == MACRO_OP_DELAY:
            steps.append({"op": "delay", "ms": val})
    return steps


def encode_macro_app(macro_id, name, steps):
    """Encode a complete Hexcore Macro App SPI Flash record (exact match to 0x008C16 & Hexcore Link)."""
    bc = encode_macro_steps(steps)
    if len(bc) > MAX_MACRO_BYTES:
        raise ValueError(f"Macro '{name}' exceeds {MAX_MACRO_BYTES} bytes ({len(bc)} B)")
    name_u16 = str(name or f"Macro {macro_id + 1}").encode("utf-16-be")[:128]
    vlen = len(bc) + 3  # includes trailing 0x00, 0x00, 0x00 terminator
    nlen = len(name_u16)
    crc = zlib.crc32(bc) & 0xFFFFFFFF
    return struct.pack("<HHHI", macro_id & 0xFFFF, vlen, nlen, crc) + bc + b"\x00\x00\x00" + name_u16


def decode_macro_app(raw):
    """Decode a raw Hexcore Macro App record returned by Liana 0xB0/0x0D."""
    if len(raw) < 13:
        raise ValueError(f"Macro App record too short ({len(raw)} B)")
    mid, vlen, nlen, crc = struct.unpack_from("<HHHI", raw, 0)
    bc_end = min(len(raw), 10 + max(0, vlen - 3))
    bc = raw[10:bc_end]
    name_start = 10 + vlen
    name_bytes = raw[name_start:name_start + nlen] if name_start + nlen <= len(raw) else raw[-nlen:] if nlen else b""
    name = name_bytes.decode("utf-16-be", errors="replace").rstrip("\x00") or f"Macro {mid + 1}"
    return {
        "id": mid,
        "name": name,
        "crc": f"{crc:08x}",
        "steps": decode_macro_steps(bc),
        "raw_len": len(raw),
    }

# Exact factory 3.08 Layers 0..3 + transparent Layers 4..10
FACTORY_LAYERS = {
    0: [
        0xF029,0xF01E,0xF01F,0xF020,0xF021,0xF022,0xF023,0xF024,0xF025,0xF026,0xF027,0xF02D,0xF02E,0xF02A,
        0xF02B,0xF014,0xF01A,0xF008,0xF015,0xF017,0xF01C,0xF018,0xF00C,0xF012,0xF013,0xF02F,0xF030,0xF031,
        0xF039,0xF004,0xF016,0xF007,0xF009,0xF00A,0xF00B,0xF00D,0xF00E,0xF00F,0xF033,0xF034,0xF028,
        0xF0E1,0xF01D,0xF01B,0xF006,0xF019,0xF005,0xF011,0xF010,0xF036,0xF037,0xF038,0xF0E5,
        0xF0E0,0xF0E3,0xF0E2,0xF02C,0xF0E6,0xA0C1,0xA0C2,0xF0E4,
    ],
    1: [
        0xF035,0xF03A,0xF03B,0xF03C,0xF03D,0xF03E,0xF03F,0xF040,0xF041,0xF042,0xF043,0xF044,0xF045,0xF000,
        0xF000,0xF000,0xF052,0xF000,0xF000,0xF000,0xF000,0xF000,0xF000,0xF000,0xF046,0xF04A,0xF04D,0xF000,
        0xF000,0xF050,0xF051,0xF04F,0xF000,0xF000,0xF000,0xF000,0xF000,0xF000,0xF04B,0xF04E,0xF000,
        0xF000,0xF000,0xF000,0xF000,0xF000,0xF000,0xF000,0xF000,0xF000,0xF049,0xF04C,0xF000,
        0xF000,0xF000,0xF000,0xF000,0xF000,0xA0C1,0xA0C2,0xF000,
    ],
    2: [
        0xF000,0xA030,0xA031,0xA032,0xA033,0xF000,0xF000,0xF000,0xA0F6,0xA0F1,0xA0F0,0xA0F4,0xA0F3,0xF000,
        0xF000,0xF000,0xD0E9,0xF000,0xF000,0xF000,0xF000,0xF000,0xF000,0xF000,0xF000,0xF000,0xF000,0xF000,
        0xF000,0xD0B6,0xD0EA,0xD0B5,0xF000,0xF000,0xF000,0xF000,0xF000,0xF000,0xF000,0xF000,0xF000,
        0xF000,0xF000,0xF000,0xF000,0xF000,0xF000,0xF000,0xF000,0xF000,0xF000,0xF000,0xF000,
        0xF000,0xF000,0xF000,0xF000,0xF000,0xA0C1,0xA0C2,0xF000,
    ],
    3: [0xF000] * 52 + [0xF052] + [0xF000] * 5 + [0xF050, 0xF051, 0xF04F],
}
for _L in range(4, NUM_LAYERS):
    FACTORY_LAYERS[_L] = [0xF000] * NUM_KEYS


# ==============================================================================
# SPI Flash 0x10000 Lighting Playlist Binary Builder (Verified vs 0x00A918 & 0x00AA24)
# ==============================================================================

def build_light_playlist_blob(effects=None):
    """Encode a list of RGB effect dicts into the exact SPI Flash 0x10000 blob format.

    Header (4 B): [count, (~count)&0xFF, 0, 0]
    Each entry:   [type, len_lo, len_hi, extra_lo(0), extra_hi(0), 0] + palette_bytes
    """
    if effects is None:
        effects = RGB_EFFECTS
    n = len(effects)
    assert 1 <= n <= 32
    out = bytearray([n, (~n) & 0xFF, 0, 0])
    for fx in effects:
        t = int(fx["id"]) & 0xFF
        pal = bytes(int(b) & 0xFF for b in fx.get("palette", [255, 255, 255]))
        if t == 1:
            pal = (pal + b"\xFF\xFF\xFF")[:3]
        elif len(pal) == 0:
            pal = b"\xFF\xFF\xFF"
        out += struct.pack("<BHHB", t, len(pal), 0, 0)
        out += pal
    return bytes(out)


# ==============================================================================
# Liana USB HID Framing (Exact Match to KEY_APP 3.08 & HID_hidraw.node)
# ==============================================================================

def build_liana_frames(cmd, subcmd, payload=b"", prefix=b"", version=0x12, dst=3, src=1, sync_id=1, max_data=53):
    """Build one or more 64-byte Liana HID packets."""
    chunk_cap = max_data - len(prefix)
    assert chunk_cap > 0
    if len(payload) == 0:
        chunks = [b""]
    else:
        chunks = [payload[i:i + chunk_cap] for i in range(0, len(payload), chunk_cap)]
    total = len(chunks)
    frames = []
    for idx, ch in enumerate(chunks):
        data = prefix + ch
        if version == 0x12:
            b3 = (0x80 if idx < total - 1 else 0x00) | (idx & 0x7F)
            b6 = sync_id & 0xFF
        else:
            b3 = ((total & 0xF) << 4) | (idx & 0xF)
            b6 = 0x00
        hdr = struct.pack(
            "<BBBBHBBBB",
            0x7B,
            version,
            ((dst & 0xF) << 4) | (src & 0xF),
            b3,
            2 + len(data),
            b6,
            0x7D,
            cmd & 0xFF,
            subcmd & 0xFF,
        )
        pkt = hdr + data
        assert len(pkt) <= 64, f"Liana packet overflow: {len(pkt)} B"
        frames.append(pkt.ljust(64, b"\x00"))
    return frames


def parse_liana_packet(raw):
    """Parse a 64- or 65-byte raw HID IN report into Liana fields."""
    if len(raw) == 65 and raw[0] == 0x00:
        raw = raw[1:]
    if len(raw) < 10 or raw[0] != 0x7B or raw[7] != 0x7D:
        return None
    ver = raw[1]
    route = raw[2]
    b3 = raw[3]
    length = struct.unpack_from("<H", raw, 4)[0]
    sync_id = raw[6]
    cmd = raw[8]
    subcmd = raw[9]
    pay_len = max(0, min(length - 2, len(raw) - 10))
    payload = bytes(raw[10:10 + pay_len])
    if ver == 0x12:
        more = bool(b3 & 0x80)
        idx = b3 & 0x7F
        is_last = not more
    else:
        total = (b3 >> 4) & 0xF
        idx = b3 & 0xF
        is_last = (total == 0) or (idx + 1 >= total)
    return {
        "version": ver,
        "route": route,
        "dst": (route >> 4) & 0xF,
        "src": route & 0xF,
        "b3": b3,
        "idx": idx,
        "is_last": is_last,
        "sync_id": sync_id,
        "cmd": cmd,
        "subcmd": subcmd,
        "payload": payload,
    }


# ==============================================================================
# Linux /dev/hidraw* Auto-Discovery & Device Transport
# ==============================================================================

def find_ap2d_devices():
    found = []
    for sys_path in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        uevent_p = os.path.join(sys_path, "device", "uevent")
        if not os.path.exists(uevent_p):
            continue
        info = {}
        try:
            with open(uevent_p, "r", errors="ignore") as f:
                for line in f:
                    if "=" in line:
                        k, v = line.strip().split("=", 1)
                        info[k] = v
        except OSError:
            continue
        hid_id = info.get("HID_ID", "").upper()
        if f"{VID:08X}:{PID:08X}" not in hid_id:
            continue
        dev_name = os.path.basename(sys_path)
        dev_node = f"/dev/{dev_name}"
        hid_name = info.get("HID_NAME", "")
        phys = info.get("HID_PHYS", "")
        usage_page = None
        rdesc_p = os.path.join(sys_path, "device", "report_descriptor")
        try:
            rdesc = open(rdesc_p, "rb").read(16)
            if len(rdesc) >= 3 and rdesc[0] == 0x06:
                usage_page = rdesc[1] | (rdesc[2] << 8)
            elif len(rdesc) >= 2 and rdesc[0] == 0x05:
                usage_page = rdesc[1]
        except OSError:
            pass
        real_dev = os.path.realpath(os.path.join(sys_path, "device"))
        iface_num = None
        bcd_device = None
        cur = real_dev
        for _ in range(5):
            if iface_num is None and os.path.exists(os.path.join(cur, "bInterfaceNumber")):
                try:
                    iface_num = int(open(os.path.join(cur, "bInterfaceNumber")).read().strip(), 16)
                except Exception:
                    pass
            if bcd_device is None and os.path.exists(os.path.join(cur, "bcdDevice")):
                try:
                    bcd_device = open(os.path.join(cur, "bcdDevice")).read().strip()
                except Exception:
                    pass
            cur = os.path.dirname(cur)

        is_iap = ("IAP" in hid_name.upper()) or (bcd_device == "0100")
        is_vendor_comm = (not is_iap) and (usage_page == 0xFF00 or iface_num == 1)
        readable = os.access(dev_node, os.R_OK | os.W_OK)
        found.append({
            "path": dev_node,
            "name": hid_name,
            "phys": phys,
            "interface": iface_num,
            "bcdDevice": bcd_device,
            "usage_page": usage_page,
            "is_iap": is_iap,
            "is_vendor_comm": is_vendor_comm,
            "accessible": readable,
        })
    return found


def pick_device(mode="normal"):
    devs = find_ap2d_devices()
    matches = [d for d in devs if d["is_iap"]] if mode == "iap" else [d for d in devs if d["is_vendor_comm"]]
    return (matches[0], devs) if matches else (None, devs)


def validate_ble_sleep_secs(secs):
    if type(secs) is not int or not BLE_SLEEP_MIN_S <= secs <= BLE_SLEEP_MAX_S:
        raise ValueError(f"ble_sleep_secs must be an integer in {BLE_SLEEP_MIN_S}..{BLE_SLEEP_MAX_S}")
    return secs


class AnnePro2DDevice:
    """Linux /dev/hidraw* Liana client for AnnePro 2D Normal & IAP modes."""

    def __init__(self, dev_path, version=0x12):
        self.dev_path = dev_path
        self.version = version
        self.mod_version = None  # "v8.0", "v7.0", "v6.1", "v6", or None for stock and v5
        self.sync_id = 1
        self.fd = os.open(dev_path, os.O_RDWR | os.O_NONBLOCK)

    def close(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def _drain_rx(self):
        while True:
            r, _, _ = select.select([self.fd], [], [], 0.0)
            if not r:
                break
            try:
                os.read(self.fd, 128)
            except BlockingIOError:
                break

    def _write_pkt(self, pkt64):
        assert len(pkt64) == 64
        written = os.write(self.fd, b"\x00" + pkt64)
        if written != 65:
            raise IOError(f"Short HID write: {written}/65 bytes")

    def _read_response(self, expect_cmd, expect_subcmd, timeout=2.0):
        deadline = time.monotonic() + timeout
        buf = bytearray()
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(
                    f"Timeout waiting for reply cmd=0x{expect_cmd:02X} sub=0x{expect_subcmd:02X}"
                )
            r, _, _ = select.select([self.fd], [], [], min(rem, 0.1))
            if not r:
                continue
            try:
                raw = os.read(self.fd, 128)
            except BlockingIOError:
                continue
            pkt = parse_liana_packet(raw)
            if not pkt:
                continue
            if (pkt["cmd"] & 0x7F) != (expect_cmd & 0x7F) or pkt["subcmd"] != expect_subcmd:
                continue
            buf.extend(pkt["payload"])
            if pkt["is_last"]:
                return bytes(buf), pkt

    def transact(self, cmd, subcmd, payload=b"", prefix=b"", timeout=2.0, wait_reply=True, version=None, reply_each_frame=False):
        ver = self.version if version is None else version
        self.sync_id = (self.sync_id % 250) + 1
        frames = build_liana_frames(
            cmd, subcmd, payload=payload, prefix=prefix, version=ver, dst=3, src=1, sync_id=self.sync_id
        )
        self._drain_rx()
        last_reply = (b"", None)
        for idx, frame in enumerate(frames):
            self._write_pkt(frame)
            if wait_reply:
                if reply_each_frame or idx == len(frames) - 1:
                    last_reply = self._read_response(cmd, subcmd, timeout=timeout)
            else:
                time.sleep(0.01)
        return last_reply

    # --- Normal Mode Commands ---

    def read_fw_version(self):
        data, _ = self.transact(0x01, 0x03, b"", timeout=1.5)
        return data

    def read_layer(self, layer_id):
        assert 0 <= layer_id < NUM_LAYERS
        data, _ = self.transact(0x90, 0x01, bytes([layer_id]), timeout=2.0)
        if len(data) != NUM_KEYS * 2:
            raise ValueError(f"Expected 122 bytes for layer {layer_id}, got {len(data)}")
        return list(struct.unpack("<61H", data))

    def write_layer(self, layer_id, keycodes):
        assert 0 <= layer_id < NUM_LAYERS and len(keycodes) == NUM_KEYS
        raw = struct.pack("<61H", *[kc & 0xFFFF for kc in keycodes])
        resp, _ = self.transact(
            0x10, 0x01, payload=raw, prefix=bytes([layer_id]), timeout=3.0, version=0x12, reply_each_frame=True
        )
        if resp != b"\x00":
            raise IOError(f"Keyboard rejected write to layer {layer_id}: status={resp.hex()}")
        return True

    def write_layers_and_commit(self, layers_dict):
        ids = sorted(layers_dict.keys())
        for lid in ids:
            self.write_layer(lid, layers_dict[lid])
        if ids and max(ids) < 3:
            tap_layer = self.read_layer(3)
            self.write_layer(3, tap_layer)
        return True

    # --- RGB Lighting Control Commands (cmd=0x20, verified vs 0x00AB78) ---

    def preview_light(self, effect_id, palette=None):
        """Instant live preview of any RGB effect (cmd=0x20, subcmd=0x03) without writing SPI Flash."""
        pal = bytes(palette) if palette else b"\xFF\xFF\xFF"
        if effect_id == 1:
            pal = (pal + b"\xFF\xFF\xFF")[:3]
        resp, _ = self.transact(
            0x20, 0x03, payload=pal, prefix=bytes([0xFF, effect_id & 0xFF]),
            timeout=2.0, version=0x12, reply_each_frame=True
        )
        if resp != b"\x00":
            raise IOError(f"previewLight failed for effect {effect_id}: {resp.hex()}")
        return True

    def download_light_playlist(self, effects=None):
        """Write complete RGB lighting preset playlist to External SPI Flash 0x10000 (cmd=0x20, subcmd=0x02)."""
        blob = build_light_playlist_blob(effects)
        resp, _ = self.transact(
            0x20, 0x02, payload=blob, prefix=b"", timeout=4.0, version=0x12, reply_each_frame=True
        )
        if resp != b"\x00":
            raise IOError(f"downloadLight failed: {resp.hex()}")
        return len(blob)

    def light_toggle(self):
        self.transact(0x20, 0x01, b"", wait_reply=False)

    def light_brightness(self, up=True):
        self.transact(0x20, 0x06, bytes([0xF3 if up else 0xF4]), wait_reply=False)

    # --- Tap / Hold Timing Settings (cmd=0x10/0x90, subcmd=0x13, 10ms SysTick ticks) ---

    def read_tap_timeout_ms(self):
        data, _ = self.transact(0x90, 0x13, b"", timeout=1.5)
        if not data:
            return 200
        return int(data[0]) * 10

    def write_tap_timeout_ms(self, ms):
        ticks = max(5, min(200, int(round(int(ms) / 10.0))))
        resp, _ = self.transact(0x10, 0x13, bytes([ticks]), timeout=2.0, version=0x12)
        if resp != b"\x00":
            raise IOError(f"write_tap_timeout_ms failed: {resp.hex()}")
        return ticks * 10

    # Slot 3, cfg[11:13]. The stock protocol carries seconds, never RTOS ticks.
    def _read_ble_sleep_slot(self):
        # Every build reports 3.08. Stock and v5 ignore the query payload and
        # v6 ignores AP2V, so an unknown probe returns just the two seconds bytes.
        self.mod_version = None
        for probe, size in MOD_PROBES:
            data, _ = self.transact(0x81, 0x0F, probe, timeout=1.5)
            if len(data) == size and data[2:6] == MOD_TAG:
                self.mod_version = "v" + ".".join(map(str, data[6:]))
                break
            if len(data) != 2:
                raise IOError(f"Invalid BLE sleep reply: {data.hex()}")
        return struct.unpack_from("<H", data)[0]

    def read_ble_sleep_secs(self):
        secs = self._read_ble_sleep_slot()
        return secs if BLE_SLEEP_MIN_S <= secs <= BLE_SLEEP_MAX_S else BLE_SLEEP_DEFAULT_S

    def write_ble_sleep_secs(self, secs):
        payload = struct.pack("<H", validate_ble_sleep_secs(secs))
        resp, _ = self.transact(0x01, 0x0F, payload, timeout=2.0, version=0x12)
        # The stock setter echoes even rejected requests. Read back the raw
        # slot, so a corrupt value cannot be mistaken for a successful 60.
        if resp != payload or self._read_ble_sleep_slot() != secs:
            raise IOError(f"Keyboard did not confirm BLE sleep timeout of {secs} s")
        return secs

    # --- Onboard Macro Commands (cmd=0x30/0xB0, verified vs 0x008B00..0x008D64 & Hexcore Link) ---

    def read_macros(self, num_layers=NUM_LAYERS):
        """Read all onboard macros and their trigger bindings across all layers."""
        cfg, _ = self.transact(0xB0, 0x0C, b"", timeout=2.0)
        if len(cfg) < 2:
            return {"macros": [], "bindings": []}
        count = struct.unpack_from("<H", cfg, 0)[0]
        if count == 0 or count == 0xFFFF or count > MAX_MACROS:
            return {"macros": [], "bindings": []}
        bindings = []
        for lid in range(min(num_layers, NUM_LAYERS)):
            mdata, _ = self.transact(0xB0, 0x0B, bytes([lid]), timeout=2.0)
            # Safety guard for unpatched stock/v3 firmware where layer 7 maps to 0x20800 offset table (offset[0]==0)
            if lid >= 7 and len(mdata) >= 8 and mdata[0:4] == b"\x00\x00\x00\x00" and mdata[6:8] == b"\x00\x00":
                break
            for mat_idx, mid in enumerate(mdata[:70]):
                if mid != 0xFF and mid < count and mat_idx in MATRIX_POS_TO_KEY:
                    bindings.append({
                        "layer": lid,
                        "key_index": MATRIX_POS_TO_KEY[mat_idx],
                        "macro_id": int(mid),
                    })
        macros = []
        for mid in range(count):
            raw, _ = self.transact(0xB0, 0x0D, struct.pack("<H", mid), timeout=3.0)
            macros.append(decode_macro_app(raw))
        return {"macros": macros, "bindings": bindings}

    def clear_macros(self):
        """Erase all onboard macros (cmd=0x30, subcmd=0x0A) and reload keymap immediately."""
        resp, _ = self.transact(0x30, 0x0A, b"\x00\x00\x00\x00", timeout=4.0, version=0x12)
        if resp != b"\x00":
            raise IOError(f"clearMacro failed: {resp.hex()}")
        return True

    def write_macros(self, macros, bindings, num_layers=NUM_LAYERS):
        """Write onboard macros and 11-layer trigger bindings to SPI Flash 0x20000 & 0x21000+."""
        if not macros:
            return self.clear_macros()
        if len(macros) > MAX_MACROS:
            raise ValueError(f"Too many macros ({len(macros)} > {MAX_MACROS})")
        # Build per-layer 70-byte matrix trigger maps
        maps = [bytearray([0xFF] * 70) for _ in range(min(num_layers, NUM_LAYERS))]
        for b in bindings:
            lid = int(b["layer"])
            kidx = int(b["key_index"])
            mid = int(b["macro_id"])
            if 0 <= lid < len(maps) and 0 <= kidx < NUM_KEYS and 0 <= mid < len(macros):
                r, c = KEY_MATRIX_POS[kidx]
                maps[lid][r * 14 + c] = mid & 0xFF
        # 1. Erase Sector 0x20000 and write macro_count + offset[0] = 0
        resp, _ = self.transact(0x30, 0x0C, struct.pack("<H", len(macros)), timeout=4.0, version=0x12)
        if resp != b"\x00":
            raise IOError(f"writeMacroConfig failed: {resp.hex()}")
        # 2. Write 70-byte map + 1-byte XOR checksum for every layer
        for lid, lmap in enumerate(maps):
            payload = bytes(lmap) + bytes([xor_checksum(lmap)])
            resp, _ = self.transact(
                0x30, 0x0B, payload=payload, prefix=bytes([lid]),
                timeout=3.0, version=0x12, reply_each_frame=True
            )
            if resp != b"\x00":
                raise IOError(f"writeMacroMap failed for layer {lid}: {resp.hex()}")
        # 3. Write each Macro App record (multi-frame Liana with 2-byte uint16_le id prefix)
        for mid, m in enumerate(macros):
            blob = encode_macro_app(mid, m.get("name", f"Macro {mid + 1}"), m.get("steps", []))
            resp, _ = self.transact(
                0x30, 0x0D, payload=blob, prefix=struct.pack("<H", mid),
                timeout=4.0, version=0x12, reply_each_frame=True
            )
            if resp != b"\x00":
                raise IOError(f"writeMacroApp failed for macro #{mid}: {resp.hex()}")
        return True

    def enter_iap_mode(self):
        self.transact(0x02, 0x01, bytes([0x01]), wait_reply=False)


# ==============================================================================
# Safe IAP Flasher (Auto-Probes Protocol + Verifies Start Addr 0x4000 First!)
# ==============================================================================

def probe_iap_protocol(dev_path):
    for ver in (0x10, 0x12):
        try:
            with AnnePro2DDevice(dev_path, version=ver) as dev:
                mode_data, _ = dev.transact(0x02, 0x02, b"", timeout=1.0, version=ver)
                if mode_data and mode_data[0] == 1:
                    return ver
        except Exception:
            continue
    return None


def flash_firmware_iap(fw_path, progress_cb=None, auto_enter_iap=True):
    def report(stage, pct, msg):
        if progress_cb:
            progress_cb(stage, pct, msg)
        else:
            print(f"[{pct:3d}%] {stage}: {msg}")

    if not os.path.isfile(fw_path):
        raise FileNotFoundError(f"Firmware file not found: {fw_path}")
    fw = open(fw_path, "rb").read()
    if len(fw) < 0x4000 or len(fw) > MAX_FW_SIZE:
        raise ValueError(f"Invalid firmware size: {len(fw)} bytes (expected 16KB..112KB)")
    msp, reset_vec = struct.unpack_from("<II", fw, 0)
    if not (0x20000400 <= msp <= 0x20004000):
        raise ValueError(f"Invalid Cortex-M0+ initial MSP in firmware: 0x{msp:08X}")
    if not (0x00004001 <= reset_vec <= 0x0001FFFF and (reset_vec & 1) == 1):
        raise ValueError(f"Invalid Cortex-M0+ Reset vector in firmware: 0x{reset_vec:08X}")

    sha = hashlib.sha256(fw).hexdigest()
    report("verify", 2, f"Validated image ({len(fw)} B, MSP=0x{msp:08X}, Reset=0x{reset_vec:08X}, SHA256={sha[:12]}...)")

    iap_dev, _ = pick_device("iap")
    if iap_dev is None and auto_enter_iap:
        norm_dev, _ = pick_device("normal")
        if norm_dev is None:
            raise RuntimeError(
                "No AnnePro 2D found (normal or IAP). Plug in via USB (wireless switch OFF), "
                "or hold Esc while plugging in USB to enter IAP mode manually."
            )
        if not norm_dev["accessible"]:
            raise PermissionError(f"Permission denied on {norm_dev['path']}. Install 70-annepro2d.rules first!")
        report("enter_iap", 5, f"Requesting IAP mode via {norm_dev['path']}...")
        with AnnePro2DDevice(norm_dev["path"], version=0x12) as dev:
            dev.enter_iap_mode()
        for _ in range(24):
            time.sleep(0.5)
            iap_dev, _ = pick_device("iap")
            if iap_dev is not None:
                break
        if iap_dev is None:
            raise TimeoutError("Timed out waiting for IAP bootloader. Hold Esc while plugging USB and retry.")
        time.sleep(0.6)

    if iap_dev is None:
        raise RuntimeError("AnnePro 2D is not in IAP mode. Hold Esc while plugging USB.")
    if not iap_dev["accessible"]:
        raise PermissionError(f"Permission denied on IAP device {iap_dev['path']}. Install 70-annepro2d.rules!")

    report("handshake", 8, f"Probing IAP bootloader on {iap_dev['path']}...")
    ver = probe_iap_protocol(iap_dev["path"])
    if ver is None:
        raise RuntimeError("IAP bootloader did not respond to readIapMode (0x02/0x02) on Liana 0x10 or 0x12.")

    with AnnePro2DDevice(iap_dev["path"], version=ver) as dev:
        fw_info, _ = dev.transact(0x02, 0x03, b"", timeout=2.0, version=ver)
        if len(fw_info) < 6:
            raise RuntimeError(f"Unexpected readIapFwVersion reply ({len(fw_info)} B): {fw_info.hex()}")
        start_addr = struct.unpack_from("<I", fw_info, 2)[0]
        if start_addr != FLASH_START_ADDR:
            raise RuntimeError(f"SAFETY ABORT: Bootloader start_addr=0x{start_addr:08X} != 0x{FLASH_START_ADDR:08X}!")
        report("handshake", 12, f"IAP confirmed (Liana 0x{ver:02X}, start_addr=0x{start_addr:08X}). Erasing app flash...")

        addr_le = struct.pack("<I", start_addr)
        dev.transact(0x02, 0x43, addr_le, timeout=8.0, version=ver)
        report("flash", 18, "Erase complete. Writing firmware in 48-byte chunks...")

        chunk_sz = 48
        total_chunks = (len(fw) + chunk_sz - 1) // chunk_sz
        cur_addr = start_addr
        for i in range(total_chunks):
            chunk = fw[i * chunk_sz:(i + 1) * chunk_sz]
            pfx = struct.pack("<I", cur_addr)
            try:
                dev.transact(0x02, 0x31, payload=chunk, prefix=pfx, timeout=2.0, version=ver)
            except Exception:
                dev.transact(0x02, 0x31, payload=chunk, prefix=pfx, timeout=2.0, version=ver)
            cur_addr += len(chunk)
            if i % 40 == 0 or i == total_chunks - 1:
                pct = 18 + int(77 * (i + 1) / total_chunks)
                report("flash", pct, f"Written {min((i+1)*chunk_sz, len(fw))}/{len(fw)} bytes")

        report("reboot", 97, "Flashing complete! Rebooting keyboard into APP mode...")
        dev.transact(0x02, 0x01, bytes([0x02]), wait_reply=False, version=ver)

    report("done", 100, "Success! AnnePro 2D rebooted into new firmware.")
    return {"status": "ok", "size": len(fw), "sha256": sha}


# ==============================================================================
# Keycode Catalog (Firmware-Verified Hexcore 16-bit Keycodes)
# ==============================================================================

KEYCODE_CATALOG = [
    ("Layers (MO / TG)", [
        (0xF000, "▽", "Transparent (fall through to TOP)"),
        (0x0001, "✕", "Disabled / KC_NO"),
        (0xA0C0, "MO(TOP)", "Momentary Base (Layer 0)"),
        (0xA0C1, "MO(FN1)", "Momentary FN1 (Layer 1)"),
        (0xA0C2, "MO(FN2)", "Momentary FN2 (Layer 2)"),
        (0xA0C4, "MO(FN3)", "Momentary FN3 (Layer 4)"),
        (0xA0C5, "MO(FN4)", "Momentary FN4 (Layer 5)"),
        (0xA0C6, "MO(FN5)", "Momentary FN5 (Layer 6)"),
        (0xA0C7, "MO(FN6)", "Momentary FN6 (Layer 7)"),
        (0xA0C8, "MO(FN7)", "Momentary FN7 (Layer 8)"),
        (0xA0C9, "MO(FN8)", "Momentary FN8 (Layer 9)"),
        (0xA0CA, "MO(FN9)", "Momentary FN9 (Layer 10)"),
        (0xA0D0, "TG(TOP)", "Return to Base (Layer 0)"),
        (0xA0D1, "TG(FN1)", "Toggle FN1 (Layer 1)"),
        (0xA0D2, "TG(FN2)", "Toggle FN2 (Layer 2)"),
        (0xA0D4, "TG(FN3)", "Toggle FN3 (Layer 4)"),
        (0xA0D5, "TG(FN4)", "Toggle FN4 (Layer 5)"),
        (0xA0D6, "TG(FN5)", "Toggle FN5 (Layer 6)"),
        (0xA0D7, "TG(FN6)", "Toggle FN6 (Layer 7)"),
        (0xA0D8, "TG(FN7)", "Toggle FN7 (Layer 8)"),
        (0xA0D9, "TG(FN8)", "Toggle FN8 (Layer 9)"),
        (0xA0DA, "TG(FN9)", "Toggle FN9 (Layer 10)"),
    ]),
    ("Basic Letters & Numbers", [
        (0xF004,"A","A"),(0xF005,"B","B"),(0xF006,"C","C"),(0xF007,"D","D"),(0xF008,"E","E"),(0xF009,"F","F"),
        (0xF00A,"G","G"),(0xF00B,"H","H"),(0xF00C,"I","I"),(0xF00D,"J","J"),(0xF00E,"K","K"),(0xF00F,"L","L"),
        (0xF010,"M","M"),(0xF011,"N","N"),(0xF012,"O","O"),(0xF013,"P","P"),(0xF014,"Q","Q"),(0xF015,"R","R"),
        (0xF016,"S","S"),(0xF017,"T","T"),(0xF018,"U","U"),(0xF019,"V","V"),(0xF01A,"W","W"),(0xF01B,"X","X"),
        (0xF01C,"Y","Y"),(0xF01D,"Z","Z"),
        (0xF01E,"1","1 !"),(0xF01F,"2","2 @"),(0xF020,"3","3 #"),(0xF021,"4","4 $"),(0xF022,"5","5 %"),
        (0xF023,"6","6 ^"),(0xF024,"7","7 &"),(0xF025,"8","8 *"),(0xF026,"9","9 ("),(0xF027,"0","0 )"),
    ]),
    ("Modifiers & Control", [
        (0xF029,"Esc","Escape"),(0xF02B,"Tab","Tab"),(0xF039,"Caps","Caps Lock"),
        (0xF028,"Enter","Enter"),(0xF02A,"Bksp","Backspace"),(0xF02C,"Space","Space"),
        (0xF0E0,"LCtrl","Left Ctrl"),(0xF0E1,"LShift","Left Shift"),(0xF0E2,"LAlt","Left Alt"),(0xF0E3,"LWin","Left Win/Super"),
        (0xF0E4,"RCtrl","Right Ctrl"),(0xF0E5,"RShift","Right Shift"),(0xF0E6,"RAlt","Right Alt"),(0xF0E7,"RWin","Right Win/Super"),
        (0xF065,"Menu","Application/Menu"),
    ]),
    ("Symbols & Punctuation", [
        (0xF035,"` ~","Grave / Tilde"),(0xF02D,"- _","Minus"),(0xF02E,"= +","Equal"),
        (0xF02F,"[ {","Left Bracket"),(0xF030,"] }","Right Bracket"),(0xF031,"\\ |","Backslash"),
        (0xF033,"; :","Semicolon"),(0xF034,"' \"","Quote"),(0xF036,", <","Comma"),
        (0xF037,". >","Period"),(0xF038,"/ ?","Slash"),
    ]),
    ("Navigation & Function (F1–F24)", [
        (0xF052,"↑","Up Arrow"),(0xF051,"↓","Down Arrow"),(0xF050,"←","Left Arrow"),(0xF04F,"→","Right Arrow"),
        (0xF049,"Ins","Insert"),(0xF04C,"Del","Delete"),(0xF04A,"Home","Home"),(0xF04D,"End","End"),
        (0xF04B,"PgUp","Page Up"),(0xF04E,"PgDn","Page Down"),
        (0xF046,"PrtSc","Print Screen"),(0xF047,"ScrLk","Scroll Lock"),(0xF048,"Pause","Pause/Break"),
        (0xF03A,"F1","F1"),(0xF03B,"F2","F2"),(0xF03C,"F3","F3"),(0xF03D,"F4","F4"),
        (0xF03E,"F5","F5"),(0xF03F,"F6","F6"),(0xF040,"F7","F7"),(0xF041,"F8","F8"),
        (0xF042,"F9","F9"),(0xF043,"F10","F10"),(0xF044,"F11","F11"),(0xF045,"F12","F12"),
        (0xF068,"F13","F13"),(0xF069,"F14","F14"),(0xF06A,"F15","F15"),(0xF06B,"F16","F16"),
        (0xF06C,"F17","F17"),(0xF06D,"F18","F18"),(0xF06E,"F19","F19"),(0xF06F,"F20","F20"),
    ]),
    ("Numpad", [
        (0xF053,"NumLk","Num Lock"),(0xF054,"KP/","KP /"),(0xF055,"KP*","KP *"),(0xF056,"KP-","KP -"),
        (0xF057,"KP+","KP +"),(0xF058,"KPEnt","KP Enter"),(0xF063,"KP.","KP ."),
        (0xF062,"KP0","KP 0"),(0xF059,"KP1","KP 1"),(0xF05A,"KP2","KP 2"),(0xF05B,"KP3","KP 3"),
        (0xF05C,"KP4","KP 4"),(0xF05D,"KP5","KP 5"),(0xF05E,"KP6","KP 6"),(0xF05F,"KP7","KP 7"),
        (0xF060,"KP8","KP 8"),(0xF061,"KP9","KP 9"),
    ]),
    ("Media, Bluetooth, RGB & IMU", [
        (0xD0E9,"Vol+","Volume Up"),(0xD0EA,"Vol-","Volume Down"),(0xD0E2,"Mute","Mute"),
        (0xD0CD,"Play","Play / Pause"),(0xD0B5,"Next","Next Track"),(0xD0B6,"Prev","Prev Track"),(0xD0B7,"Stop","Stop"),
        (0xA030,"BT1","Bluetooth Host 1"),(0xA031,"BT2","Bluetooth Host 2"),
        (0xA032,"BT3","Bluetooth Host 3"),(0xA033,"BT4","Bluetooth Host 4"),
        (0xA0F0,"RGB","RGB Toggle ON/OFF"),(0xA0F1,"RGBFx","RGB Next Effect"),
        (0xA0F3,"Bri+","RGB Brightness Up"),(0xA0F4,"Bri-","RGB Brightness Down"),
        (0xA0F6,"Batt","Battery Status LED"),(0xA002,"IMU","Gamepad / IMU Mode Toggle"),
    ]),
]


# ==============================================================================
# Interactive Web Configurator: 11-Layer Keymap + Live Creative RGB Effects Studio
# ==============================================================================

HTML_PAGE = r"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>AnnePro 2D — 11-Layer &amp; Creative RGB Studio</title>
<style>
:root{--bg:#0d1117;--panel:#161b22;--card:#1f2630;--border:#30363d;--text:#e6edf3;--muted:#8b949e;
  --accent:#58a6ff;--green:#3fb950;--amber:#d29922;--red:#f85149;--purple:#a371f7;--key:#21262d;--key-sel:#1f6feb;}
*{box-sizing:border-box}
body{margin:0;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:var(--bg);color:var(--text);padding:16px}
.wrap{max-width:1260px;margin:0 auto}
header{display:flex;flex-wrap:wrap;gap:12px;align-items:center;justify-content:space-between;background:var(--panel);
  border:1px solid var(--border);border-radius:12px;padding:12px 16px;margin-bottom:14px}
h1{margin:0;font-size:18px;display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.badge{font-size:12px;padding:3px 9px;border-radius:999px;font-weight:600;border:1px solid var(--border)}
.badge.ok{background:#122d1b;color:var(--green);border-color:#238636}
.badge.warn{background:#2e220c;color:var(--amber);border-color:#9e6a03}
.badge.err{background:#301315;color:var(--red);border-color:#da3633}
.mode-switch{display:flex;gap:8px;margin-bottom:14px}
.mode-btn{padding:10px 18px;border-radius:10px;font-size:14px;font-weight:700;background:var(--panel);border:1px solid var(--border);color:var(--text);cursor:pointer}
.mode-btn.active{background:linear-gradient(135deg,#1f6feb,#8957e5);border-color:#79c0ff;color:#fff}
.toolbar{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.sleep-settings{margin-top:14px;padding-top:12px;border-top:1px solid var(--border);font-size:13px}
.sleep-settings input,.sleep-settings select{background:var(--bg);color:var(--text);border:1px solid var(--border);border-radius:6px;padding:6px}
.sleep-settings input{width:76px}
.sleep-settings small{color:var(--muted);font-size:12px}
.sleep-settings button:disabled{opacity:.55;cursor:default}
button{background:var(--card);color:var(--text);border:1px solid var(--border);border-radius:8px;padding:7px 12px;
  font-size:13px;font-weight:600;cursor:pointer;transition:.12s}
button:hover{border-color:var(--accent);background:#26303e}
button.primary{background:#1f6feb;border-color:#388bfd;color:#fff}
button.primary:hover{background:#388bfd}
button.success{background:#238636;border-color:#2ea043;color:#fff}
button.success:hover{background:#2ea043}
button.purple{background:#6e40c9;border-color:#a371f7;color:#fff}
button.purple:hover{background:#8957e5}
button.danger{background:#6e1b20;border-color:#da3633;color:#fff}
.tabs{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:12px}
.tab{padding:7px 12px;border-radius:8px;background:var(--panel);border:1px solid var(--border);cursor:pointer;font-size:13px;font-weight:600}
.tab.active{background:#1f6feb;border-color:#58a6ff;color:#fff}
.tab.tap{border-color:#8957e5}
.tab.dirty::after{content:" •";color:var(--amber)}
.kbd-box{background:var(--panel);border:1px solid var(--border);border-radius:14px;padding:18px;margin-bottom:14px;overflow-x:auto}
.kbd-row{display:flex;gap:6px;margin-bottom:6px;min-width:860px}
.kbd-row:last-child{margin-bottom:0}
.key{height:58px;border-radius:8px;background:var(--key);border:1px solid var(--border);display:flex;flex-direction:column;
  align-items:center;justify-content:center;cursor:pointer;user-select:none;padding:3px;position:relative;transition:.08s}
.key:hover{border-color:var(--accent);transform:translateY(-1px)}
.key.sel{background:var(--key-sel);border-color:#79c0ff;box-shadow:0 0 0 2px rgba(88,166,255,.35)}
.key.trans{opacity:.72;border-style:dashed}
.key.layer-key{border-color:var(--purple);background:#251c38}
.key.special-key{border-color:var(--green);background:#14281d}
.key.macro-key{border-color:var(--amber);background:#332409;box-shadow:inset 0 0 0 1px rgba(210,153,34,.45)}
.key.macro-bound{border-color:#f0c674;background:#3a280a;box-shadow:0 0 10px rgba(210,153,34,.35)}
.key .lbl{font-size:13px;font-weight:700;line-height:1.1;text-align:center}
.key .sub{font-size:10px;color:var(--muted);margin-top:3px;font-family:monospace}
.key.sel .sub{color:#dbeafe}
.macro-grid{display:grid;grid-template-columns:280px 1fr;gap:14px}
@media(max-width:960px){.macro-grid{grid-template-columns:1fr}}
.macro-item{background:var(--card);border:1px solid var(--border);border-radius:9px;padding:9px 11px;cursor:pointer;margin-bottom:7px;transition:.1s}
.macro-item:hover{border-color:var(--accent)}
.macro-item.active{border-color:var(--amber);background:#292112;box-shadow:0 0 0 2px rgba(210,153,34,.25)}
.step-list{max-height:320px;overflow-y:auto;display:flex;flex-direction:column;gap:5px;padding-right:4px}
.step-row{display:flex;align-items:center;gap:6px;background:var(--card);border:1px solid var(--border);border-radius:7px;padding:5px 8px;font-size:12px}
.step-row.op-down{border-left:3px solid var(--green)}
.step-row.op-up{border-left:3px solid var(--accent)}
.step-row.op-delay{border-left:3px solid var(--amber)}
.step-row select,.step-row input{background:var(--bg);color:var(--text);border:1px solid var(--border);border-radius:5px;padding:3px 6px;font-size:12px;font-family:monospace}
.rec-btn.recording{background:#b91c1c;border-color:#f85149;color:#fff;animation:recpulse 1s infinite}
@keyframes recpulse{0%,100%{box-shadow:0 0 0 0 rgba(248,81,73,.65)}50%{box-shadow:0 0 0 6px rgba(248,81,73,0)}}
.grid{display:grid;grid-template-columns:1fr 360px;gap:14px}
@media(max-width:960px){.grid{grid-template-columns:1fr}}
.panel{background:var(--panel);border:1px solid var(--border);border-radius:12px;padding:14px}
.panel h2{margin:0 0 10px;font-size:14px;color:var(--muted);text-transform:uppercase;letter-spacing:.5px}
.cat-tabs{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:10px}
.cat-btn{font-size:12px;padding:5px 9px}
.cat-btn.active{background:#1f6feb;border-color:#58a6ff;color:#fff}
.kc-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(78px,1fr));gap:6px;max-height:280px;overflow-y:auto;padding-right:4px}
.kc-btn{padding:8px 4px;font-size:12px;display:flex;flex-direction:column;align-items:center;gap:2px}
.kc-btn small{font-size:9px;color:var(--muted);font-family:monospace}
.row-inline{display:flex;gap:8px;align-items:center;margin-top:10px;flex-wrap:wrap}
input[type=text]{background:var(--bg);color:var(--text);border:1px solid var(--border);border-radius:6px;padding:6px 9px;font-family:monospace;font-size:13px}
.log{background:#090c10;border:1px solid var(--border);border-radius:8px;padding:10px;font-family:monospace;font-size:12px;
  height:140px;overflow-y:auto;white-space:pre-wrap;color:#9ecbff;margin-top:10px}
.warn-box{background:#2d210a;border:1px solid #9e6a03;color:#f0c674;border-radius:8px;padding:8px 10px;font-size:12px;margin-bottom:10px;display:none}
.fx-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:10px}
.fx-card{background:var(--card);border:1px solid var(--border);border-radius:10px;padding:12px;cursor:pointer;transition:.12s;display:flex;flex-direction:column;gap:6px}
.fx-card:hover{border-color:var(--accent);transform:translateY(-1px)}
.fx-card.active{border-color:#a371f7;box-shadow:0 0 0 2px rgba(163,113,247,.35);background:#221c33}
.fx-card .tag{font-size:10px;padding:2px 7px;border-radius:999px;font-weight:700;display:inline-block}
.tag.new{background:#2d1a4d;color:#d2a8ff;border:1px solid #8957e5}
.tag.stock{background:#1b2838;color:#79c0ff;border:1px solid #30363d}
.rgb-sim-key{height:54px;border-radius:8px;border:1px solid rgba(255,255,255,.15);display:flex;align-items:center;justify-content:center;
  font-size:11px;font-weight:700;cursor:pointer;user-select:none;color:rgba(255,255,255,.92);text-shadow:0 1px 3px rgba(0,0,0,.9)}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>⌨️ AnnePro 2D — 11-Layer &amp; Creative RGB Studio <span id="devBadge" class="badge warn">Checking USB...</span></h1>
      <div id="devInfo" style="font-size:12px;color:var(--muted);margin-top:4px">11 Onboard Layers (TOP + FN1..FN9 + TAP) • Global Row-0 Layer Indicator (Esc=L0, 1..9=L1..L9, 0=L10) • 7 Creative RGB Effects</div>
    </div>
    <div class="toolbar">
      <button onclick="refreshStatus()">🔄 Detect</button>
      <button class="primary" onclick="readAllLayers()">⬇️ Read 11 Layers</button>
      <button class="success" onclick="writeAllLayers()">⬆️ Save Layers</button>
      <button onclick="exportJson()">💾 Export JSON</button>
      <button onclick="document.getElementById('importFile').click()">📂 Import JSON</button>
      <input id="importFile" type="file" accept=".json" style="display:none" onchange="importJson(event)"/>
    </div>
  </header>

  <div id="warnBox" class="warn-box"></div>

  <div class="mode-switch">
    <button id="btnViewRgb" class="mode-btn active" onclick="switchView('rgb')">✨ Creative RGB Effects Studio (7 New Effects)</button>
    <button id="btnViewKeymap" class="mode-btn" onclick="switchView('keymap')">⌨️ 11-Layer Keymap Editor (TOP + FN1..FN9 + TAP)</button>
    <button id="btnViewMacro" class="mode-btn" onclick="switchView('macro')">⚡ Macro Editor (板載巨集 • 11 層支援)</button>
  </div>

  <!-- ===================== VIEW 1: CREATIVE RGB EFFECTS STUDIO ===================== -->
  <div id="viewRgb">
    <div class="kbd-box">
      <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;margin-bottom:12px">
        <div>
          <strong id="rgbTitle" style="font-size:15px">Cyberpunk Matrix Rain</strong>
          <span id="rgbSubtitle" style="font-size:12px;color:var(--muted);margin-left:10px">Click or type keys below to trigger interactive RGB physics!</span>
        </div>
        <div class="toolbar">
          <span id="radarLayerCtrl" style="display:inline-flex;align-items:center;gap:6px;font-size:12px;background:var(--card);border:1px solid var(--border);border-radius:8px;padding:4px 8px">
            📍 Active Layer HUD: <select id="simLayerSel" onchange="simActiveLayer=Number(this.value); updateSimTimer()" style="background:var(--bg);color:var(--text);border:1px solid var(--border);border-radius:6px;padding:3px 6px"></select>
          </span>
          <button onclick="hwLightCmd('toggle')">💡 On/Off</button>
          <button onclick="hwLightCmd('bri_down')">🔅 Bri-</button>
          <button onclick="hwLightCmd('bri_up')">🔆 Bri+</button>
          <button class="primary" onclick="previewSelectedOnHw()">👁️ Live Preview on Keyboard</button>
          <button class="purple" onclick="installCreativePack()">✨ Install Creative Pack (Remove 6 Solid Colors)</button>
        </div>
      </div>
      <div id="rgbKeyboard"></div>
      <form class="toolbar sleep-settings" onsubmit="event.preventDefault(); saveBleSleep()">
        <label for="bleSleepSecs"><strong>藍芽開燈自動休眠秒數</strong></label>
        <select id="bleSleepPreset" aria-label="常用休眠時間" onchange="onBleSleepPreset(this.value)">
          <option value="10">10 秒</option><option value="30">30 秒</option><option value="60" selected>1 分鐘</option>
          <option value="120">2 分鐘</option><option value="300">5 分鐘</option><option value="600">10 分鐘</option>
          <option value="1800">30 分鐘</option><option value="3600">60 分鐘</option><option value="custom">自訂…</option>
        </select>
        <input id="bleSleepSecs" type="number" min="10" max="3600" step="1" required value="60"
               aria-describedby="bleSleepHint" oninput="syncBleSleepPreset()"/> 秒
        <button class="primary" id="bleSleepApply" disabled>套用</button>
        <output id="bleSleepStatus" aria-live="polite"></output>
        <small id="bleSleepHint">10 ～ 3600 秒。需 v6 以上韌體，拔除 USB 後生效。閒置時熄燈並進入 DeepSleep1，按鍵喚醒。</small>
      </form>
    </div>

    <div class="grid">
      <div class="panel">
        <h2>Onboard Lighting Effects (7 Brand-New Creative + Curated Stock)</h2>
        <div id="fxGrid" class="fx-grid"></div>
      </div>
      <div class="panel">
        <h2>Firmware &amp; Recovery</h2>
        <div style="font-size:12px;color:var(--muted);line-height:1.5;margin-bottom:10px">
          <b>11-Layer + Global Layer HUD + 7-Creative-RGB 3.08 Mod</b>: 全域硬體層級常亮指示（<b>Layer 0=Esc、1..9=1..9、10=0</b>）在<b>所有燈效</b>上皆常駐生效；並自動將原本 6 組重複單色升級為 6 套全新創意動態燈效，另附 <b>11 層雷達 HUD</b> 與 <b>極簡純層級燈</b>。<br>
          IAP Bootloader (<code>0x0000–0x3DFF</code>) 絕不更動，按住 <b>Esc</b> 重插 USB 隨時可還原原廠 3.08。
        </div>
        <div style="display:flex;flex-direction:column;gap:8px">
          <button class="primary" onclick="flashFw('patched')">⚡ Flash v8.0 · 11-Layer + Creative RGB Firmware</button>
          <button class="danger" onclick="flashFw('stock')">🛡️ Restore Official Stock 3.08 Firmware</button>
        </div>
        <div id="logBoxRgb" class="log">Ready. Click any key in the simulator above to see reactive lighting!</div>
      </div>
    </div>
  </div>

  <!-- ===================== VIEW 2: 11-LAYER KEYMAP EDITOR ===================== -->
  <div id="viewKeymap" style="display:none">
    <div id="layerTabs" class="tabs"></div>
    <div class="kbd-box">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;font-size:13px;flex-wrap:wrap;gap:8px">
        <strong id="layerTitle">Layer 0 — TOP</strong>
        <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
          <span style="display:inline-flex;align-items:center;gap:6px;font-size:12px;background:var(--card);border:1px solid var(--border);border-radius:8px;padding:4px 8px" title="Space/Esc 等 TAP+FN 雙功鍵長按判定時間（v4 內建滾鍵防誤觸演算法，快速連打空白鍵不會誤觸 FN2）">
            ⏱️ TAP/Hold 門檻: <input id="tapMsSlider" type="range" min="100" max="400" step="10" value="200" oninput="document.getElementById('tapMsLbl').textContent=this.value+'ms'" style="width:90px"/>
            <b id="tapMsLbl">200ms</b>
            <button style="padding:3px 7px;font-size:11px" onclick="saveTapTimeout()">套用</button>
          </span>
          <span id="selHint" style="color:var(--muted)">Click any key to edit</span>
          <button onclick="clearCurrentLayer()">Clear Layer (▽)</button>
          <button onclick="loadFactoryDefaults()">Load Factory Defaults</button>
        </div>
      </div>
      <div id="keyboard"></div>
    </div>
    <div class="grid">
      <div class="panel">
        <h2>Keycode Picker</h2>
        <div id="catTabs" class="cat-tabs"></div>
        <div id="kcGrid" class="kc-grid"></div>
        <div class="row-inline">
          <label style="font-size:12px;color:var(--muted)">Raw 16-bit hex:</label>
          <input id="rawHex" type="text" placeholder="0xA0C4" style="width:100px"/>
          <button onclick="assignRawHex()">Apply Raw</button>
          <span style="font-size:12px;color:var(--muted)">MO=<code>0xA0C0+L</code> • TG=<code>0xA0D0+L</code></span>
        </div>
      </div>
      <div class="panel">
        <h2>Activity Log</h2>
        <div id="logBoxKm" class="log">Ready.</div>
      </div>
    </div>
  </div>

  <!-- ===================== VIEW 3: ONBOARD MACRO EDITOR ===================== -->
  <div id="viewMacro" style="display:none">
    <div class="kbd-box">
      <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;margin-bottom:10px">
        <div>
          <strong style="font-size:15px">⚡ 板載巨集觸發鍵配置（支援全部 11 層 TOP + FN1..FN9 + TAP）</strong>
          <div style="font-size:12px;color:var(--muted);margin-top:2px">先在下方選取一個巨集，再點擊鍵盤上任意按鍵即可<b>綁定／解除綁定</b>到該層！</div>
        </div>
        <div class="toolbar">
          <button class="primary" onclick="readMacrosHw()">⬇️ 讀取鍵盤巨集</button>
          <button class="success" onclick="writeMacrosHw()">⬆️ 寫入鍵盤 Flash</button>
          <button class="danger" onclick="clearMacrosHw()">🗑️ 清除全部巨集</button>
          <button onclick="exportMacrosJson()">💾 匯出 JSON</button>
          <button onclick="document.getElementById('importMacroFile').click()">📂 匯入 JSON</button>
          <input id="importMacroFile" type="file" accept=".json" style="display:none" onchange="importMacrosJson(event)"/>
        </div>
      </div>
      <div id="macroLayerTabs" class="tabs"></div>
      <div id="macroKeyboard"></div>
    </div>

    <div class="macro-grid">
      <div class="panel">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px">
          <h2 style="margin:0">巨集清單 (<span id="macroCountLbl">0</span>)</h2>
          <button class="primary" style="padding:4px 9px;font-size:12px" onclick="addNewMacro()">+ 新增巨集</button>
        </div>
        <div id="macroListBox" style="max-height:420px;overflow-y:auto"></div>
        <div style="margin-top:10px;border-top:1px solid var(--border);padding-top:10px">
          <h2 style="margin:0 0 6px">Activity Log</h2>
          <div id="logBoxMacro" class="log" style="height:120px">Ready. 點擊「⬇️ 讀取鍵盤巨集」載入目前已儲存的板載巨集！</div>
        </div>
      </div>

      <div class="panel">
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;margin-bottom:10px">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
            <h2 style="margin:0">巨集編輯器</h2>
            <input id="macroNameInput" type="text" placeholder="巨集名稱" style="width:190px" oninput="onMacroNameEdit(this.value)"/>
            <span id="macroStats" style="font-size:12px;color:var(--muted)">0 步驟 • 0 ms • 0 B</span>
          </div>
          <div class="toolbar">
            <button id="btnRecMacro" class="rec-btn" onclick="toggleMacroRec()">🔴 開始錄製按鍵</button>
            <label style="font-size:12px;color:var(--muted);display:inline-flex;align-items:center;gap:4px">
              <input id="recFixedDelay" type="checkbox" checked/> 固定延遲 <input id="recDelayMs" type="number" value="10" min="1" max="5000" style="width:54px;background:var(--bg);color:var(--text);border:1px solid var(--border);border-radius:5px;padding:2px 5px"/> ms
            </label>
            <button onclick="duplicateSelectedMacro()">📋 複製</button>
            <button class="danger" onclick="deleteSelectedMacro()">🗑️ 刪除</button>
          </div>
        </div>

        <!-- Quick Builders: Shortcut Combo & Text-to-Macro -->
        <div style="background:var(--card);border:1px solid var(--border);border-radius:9px;padding:9px 10px;margin-bottom:10px;display:flex;flex-direction:column;gap:8px">
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;font-size:12px">
            <b>⚡ 快速建立組合鍵：</b>
            <label><input type="checkbox" id="scCtrl" checked/> Ctrl</label>
            <label><input type="checkbox" id="scShift"/> Shift</label>
            <label><input type="checkbox" id="scAlt"/> Alt</label>
            <label><input type="checkbox" id="scGui"/> Win/Cmd</label>
            <select id="scKeySel" style="background:var(--bg);color:var(--text);border:1px solid var(--border);border-radius:5px;padding:3px 6px"></select>
            <button class="primary" style="padding:4px 9px;font-size:12px" onclick="buildShortcutMacro()">套用組合鍵</button>
          </div>
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;font-size:12px">
            <b>📝 文字轉巨集：</b>
            <input id="txtMacroInput" type="text" placeholder="輸入要自動打出的文字，例如 git status" style="flex:1;min-width:180px"/>
            <button style="padding:4px 9px;font-size:12px" onclick="buildTextMacro()">產生打字步驟</button>
          </div>
        </div>

        <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:8px">
          <button onclick="addMacroStep('down')">➕ 按下鍵 (Key Down)</button>
          <button onclick="addMacroStep('up')">➕ 放開鍵 (Key Up)</button>
          <button onclick="addMacroStep('delay')">⏱️ 插入延遲 (Delay)</button>
          <button onclick="clearMacroSteps()">🧹 清空步驟</button>
        </div>

        <div id="macroStepList" class="step-list"></div>
      </div>
    </div>
  </div>
</div>

<script>
let META = null;
let layers = {};
let dirty = new Set();
let curLayer = 0;
let selKey = 0;
let curCat = 0;
let kcMap = {};
let curFxIdx = 0;
let simActiveLayer = 0;
let macros = [];
let macroBindings = [];
let curMacroLayer = 1;
let selMacroIdx = -1;
let isRecordingMacro = false;
let recLastTs = 0;
function curFx(){ return META ? META.rgb_effects[curFxIdx] : {id:20, palette:[0,255,85]}; }

function log(msg){
  const ts = new Date().toLocaleTimeString();
  for (const id of ['logBoxRgb', 'logBoxKm', 'logBoxMacro']){
    const el = document.getElementById(id);
    if (el){ el.textContent += `\n[${ts}] ${msg}`; el.scrollTop = el.scrollHeight; }
  }
}

function switchView(v){
  if (isRecordingMacro) toggleMacroRec();
  document.getElementById('viewRgb').style.display = (v==='rgb') ? 'block' : 'none';
  document.getElementById('viewKeymap').style.display = (v==='keymap') ? 'block' : 'none';
  document.getElementById('viewMacro').style.display = (v==='macro') ? 'block' : 'none';
  document.getElementById('btnViewRgb').classList.toggle('active', v==='rgb');
  document.getElementById('btnViewKeymap').classList.toggle('active', v==='keymap');
  document.getElementById('btnViewMacro').classList.toggle('active', v==='macro');
  updateSimTimer();
  if (v === 'macro'){ renderMacroLayerTabs(); renderMacroKeyboard(); renderMacroList(); renderMacroSteps(); }
}

function fmtKc(code){
  if ((code & 0xFF00) === 0xE000) return '⚡M' + (code & 0xFF);
  if (kcMap[code]) return kcMap[code].short;
  return '0x' + code.toString(16).toUpperCase().padStart(4,'0');
}

// ============================================================================
// JavaScript preview of the 7 ARMv6-M firmware RGB algorithms
// ============================================================================
const SIN256 = new Uint8Array(256);
for (let i=0;i<256;i++) SIN256[i] = Math.round(127.5 + 127.5*Math.sin(2*Math.PI*i/256));
function lerpPal(stops){
  const out = [];
  for (let i=0;i<64;i++){
    const t = i/63;
    let c = stops[stops.length-1][1];
    for (let s=0;s<stops.length-1;s++){
      if (t>=stops[s][0] && t<=stops[s+1][0]){
        const f = (t-stops[s][0])/(stops[s+1][0]-stops[s][0]);
        c = [0,1,2].map(k=>Math.round(stops[s][1][k] + (stops[s+1][1][k]-stops[s][1][k])*f));
        break;
      }
    }
    out.push(c);
  }
  return out;
}
const PAL_FIRE = lerpPal([[0,[0,0,0]],[.14,[28,2,0]],[.32,[120,12,0]],[.52,[220,48,0]],[.70,[255,120,0]],[.86,[255,210,40]],[1,[255,255,230]]]);
const PAL_AURORA = lerpPal([[0,[4,10,32]],[.18,[6,48,72]],[.38,[0,185,120]],[.56,[10,255,155]],[.72,[0,225,255]],[.88,[115,65,255]],[1,[200,90,255]]]);
const PAL_PLASMA = lerpPal([[0,[10,0,38]],[.18,[62,0,155]],[.36,[220,0,130]],[.50,[255,45,70]],[.64,[255,165,0]],[.80,[0,225,255]],[.92,[20,35,145]],[1,[10,0,38]]]);
const PAL_THERMAL = lerpPal([[0,[5,10,34]],[.16,[18,28,110]],[.34,[92,16,155]],[.52,[200,22,110]],[.68,[255,55,20]],[.84,[255,168,0]],[.95,[255,245,80]],[1,[255,255,255]]]);
const PAL_RAINBOW = Array.from({length:64}, (_,i)=>{
  const h=(i/64)*6, sec=Math.floor(h)%6, f=h-Math.floor(h), q=Math.round(255*(1-f)), t=Math.round(255*f);
  return [[255,t,0],[q,255,0],[0,255,t],[0,q,255],[t,0,255],[255,0,q]][sec];
});
const LAYER_COLS = [[0,210,255],[255,180,0],[0,255,110],[255,255,255],[255,30,80],[165,55,255],[255,0,195],[40,120,255],[155,255,0],[255,95,0],[0,255,215]];

const sim = { tick:0, wpm:0, idle:0, gridA:new Uint8Array(70), gridB:new Uint8Array(70),
  cols:Array.from({length:14},()=>({pos:Math.floor(Math.random()*128),spd:2+Math.floor(Math.random()*4),gl:0})),
  ripples:Array.from({length:6},()=>({act:0,cx:0,cy:0,rad:0,hue:0})), rr:0, fb:Array.from({length:70},()=>[0,0,0]) };
let rgbKeyEls = [];

function resetSim(){
  sim.tick=0; sim.wpm=0; sim.idle=25; sim.gridA.fill(0); sim.gridB.fill(0);
  sim.cols.forEach(c=>{c.pos=Math.floor(Math.random()*128);c.spd=2+Math.floor(Math.random()*4);c.gl=0;});
  sim.ripples.forEach(r=>r.act=0);
}

function triggerSimKey(r, c){
  const curFxId = curFx().id;
  const idx = r*14 + c;
  if (curFxId===20){ sim.gridB[idx]=255; sim.cols[c].pos=r<<4; sim.cols[c].gl=255; }
  else if (curFxId===22){ sim.gridA[idx]=255; if(c>0)sim.gridA[idx-1]=215; if(c<13)sim.gridA[idx+1]=215; if(r>0)sim.gridA[idx-14]=215; }
  else if (curFxId===24 || curFxId===8){ sim.gridA[idx]=255; }
  else if (curFxId===25){
    const s = sim.ripples[sim.rr]; sim.rr=(sim.rr+1)%6;
    s.act=1; s.cx=c; s.cy=r; s.rad=0; s.hue=(sim.tick+c*5+r*11)&63; sim.idle=0;
  }
  else if (curFxId===26){ sim.gridA[r]=255; sim.gridB[c]=255; }
  else if (curFxId===27){
    sim.gridA[idx]=255;
    if(c>0) sim.gridA[idx-1]=Math.min(210,sim.gridA[idx-1]+64);
    if(c<13) sim.gridA[idx+1]=Math.min(210,sim.gridA[idx+1]+64);
    sim.wpm=Math.min(255, sim.wpm+32);
  }
}

function stepSim(){
  const fx = curFx();
  const curFxId = fx.id;
  sim.tick++;
  const t = sim.tick;
  if (curFxId===20){
    for(let i=0;i<70;i++){ sim.gridA[i]=Math.max(0,sim.gridA[i]-16); sim.gridB[i]=Math.max(0,sim.gridB[i]-22); }
    for(let c=0;c<14;c++){
      const col=sim.cols[c]; col.pos+=col.spd;
      if(col.pos>=128){ col.pos=Math.floor(Math.random()*32); col.spd=2+Math.floor(Math.random()*4); col.gl=0; }
      const r=col.pos>>4;
      if(r<5){
        sim.gridA[r*14+c]=255;
        if(col.gl>=20){ sim.gridB[r*14+c]=col.gl; col.gl=Math.max(0,col.gl-24); }
      }
    }
    for(let i=0;i<70;i++){
      const a=sim.gridA[i], b=sim.gridB[i];
      let R=0,G=a,B=a>>3;
      if(a>215){ R=(a-215)*5; G=255; B=(a-215)*4; }
      sim.fb[i]=[Math.min(255,R+b), Math.min(255,G+(b>>1)), Math.min(255,B+b)];
    }
  } else if (curFxId===22){
    for(let c=0;c<14;c++) sim.gridA[56+c]=128+Math.floor(Math.random()*128);
    for(let r=0;r<4;r++) for(let c=0;c<14;c++){
      const b=(r+1)*14+c;
      const avg=(sim.gridA[c>0?b-1:b]+2*sim.gridA[b]+sim.gridA[c<13?b+1:b])>>2;
      sim.gridB[r*14+c]=Math.max(0, avg-(16+Math.floor(Math.random()*32)));
    }
    for(let i=0;i<56;i++) sim.gridA[i]=sim.gridB[i];
    for(let i=0;i<70;i++) sim.fb[i]=PAL_FIRE[sim.gridA[i]>>2];
  } else if (curFxId===24){
    for(let i=0;i<70;i++) sim.gridA[i]=Math.max(0,sim.gridA[i]-12);
    if(Math.random()<0.1) sim.gridA[Math.floor(Math.random()*70)]=190;
    const ph=(t*2)&255;
    for(let r=0;r<5;r++) for(let c=0;c<14;c++){
      const v1=SIN256[(c*14+ph)&255], v2=SIN256[(r*32-(ph>>1))&255], v3=SIN256[(c*9+r*18+(ph>>1))&255];
      const base=PAL_AURORA[(v1+v2+2*v3)>>4], g=sim.gridA[r*14+c];
      sim.fb[r*14+c]=[Math.min(255,base[0]+g),Math.min(255,base[1]+g),Math.min(255,base[2]+g)];
    }
  } else if (curFxId===25){
    sim.idle++;
    if(sim.idle>=24){ sim.idle=0; const s=sim.ripples[sim.rr]; sim.rr=(sim.rr+1)%6; s.act=1; s.cx=Math.floor(Math.random()*14); s.cy=Math.floor(Math.random()*5); s.rad=0; s.hue=Math.floor(Math.random()*64); }
    for(const s of sim.ripples) if(s.act){ s.rad+=2; if(s.rad>=64) s.act=0; }
    for(let r=0;r<5;r++) for(let c=0;c<14;c++){
      let R=4,G=11,B=26;
      for(const s of sim.ripples) if(s.act){
        const d=Math.abs(Math.abs(c-s.cx)*4+Math.abs(r-s.cy)*5-s.rad);
        if(d<6){
          const amp=Math.min(255,(((6-d)*(68-s.rad))>>1)+45);
          const col=PAL_RAINBOW[(s.hue+(s.rad>>2))&63];
          R=Math.min(255,R+((col[0]*amp)>>8)); G=Math.min(255,G+((col[1]*amp)>>8)); B=Math.min(255,B+((col[2]*amp)>>8));
        }
      }
      sim.fb[r*14+c]=[R,G,B];
    }
  } else if (curFxId===26){
    for(let r=0;r<5;r++) sim.gridA[r]=Math.max(0,sim.gridA[r]-24);
    for(let c=0;c<14;c++) sim.gridB[c]=Math.max(0,sim.gridB[c]-28);
    const ph=(t*3)&255;
    for(let r=0;r<5;r++) for(let c=0;c<14;c++){
      const p1=SIN256[(c*16+ph)&255], p2=SIN256[(r*36-ph)&255], p3=SIN256[(c*12-r*20+(ph>>1))&255], p4=SIN256[ph];
      const base=PAL_PLASMA[(p1+p2+p3+p4)>>4];
      const bm=(sim.gridA[r]>>1)+(sim.gridB[c]>>1);
      sim.fb[r*14+c]=[Math.min(255,base[0]+(bm>>1)),Math.min(255,base[1]+bm),Math.min(255,base[2]+bm)];
    }
  } else if (curFxId===27){
    sim.wpm=Math.max(0,sim.wpm-2);
    for(let i=0;i<70;i++) sim.gridA[i]=Math.max(0,sim.gridA[i]-2);
    for(let r=0;r<5;r++) for(let c=0;c<14;c++){
      let tmp=sim.gridA[r*14+c];
      const amb=SIN256[((t+c)*4)&255]>>3;
      if(amb>tmp) tmp=amb;
      if(r===0 && c>=1 && c<=10 && sim.wpm>(c-1)*24) tmp=Math.max(tmp, 88+c*12);
      sim.fb[r*14+c]=PAL_THERMAL[tmp>>2];
    }
  } else if (curFxId===8){
    for(let i=0;i<70;i++) sim.gridA[i]=Math.max(0,sim.gridA[i]-20);
    const th=LAYER_COLS[simActiveLayer];
    for(let r=0;r<5;r++) for(let c=0;c<14;c++){
      const s=SIN256[(c*18+r*8-t*3)&255];
      const bri=55+(s>>1)+(s>>2);
      const sp=sim.gridA[r*14+c];
      sim.fb[r*14+c]=[Math.min(255,((th[0]*bri)>>8)+sp),Math.min(255,((th[1]*bri)>>8)+sp),Math.min(255,((th[2]*bri)>>8)+sp)];
    }
  } else if (curFxId===1){
    const p=fx.palette||[255,255,255];
    for(let i=0;i<70;i++) sim.fb[i]=[p[0],p[1],p[2]];
  } else {
    // Generic animated preview for stock dynamic effects
    for(let r=0;r<5;r++) for(let c=0;c<14;c++){
      sim.fb[r*14+c]=PAL_RAINBOW[(c*4+r*3+t)&63];
    }
  }
  // Global Row-0 11-Layer Hardware Indicator Overlay (exact mirror of Hook 13 layer_ind_apply_post!)
  const bg = sim.fb[simActiveLayer];
  if (bg[0] >= 190 && bg[1] >= 190 && bg[2] >= 190) {
    sim.fb[simActiveLayer] = (simActiveLayer === 3) ? [255, 24, 72] : LAYER_COLS[simActiveLayer].slice();
  } else {
    sim.fb[simActiveLayer] = [255, 255, 255];
  }
  for(let i=0;i<rgbKeyEls.length;i++){
    const [r,c]=META.key_matrix_pos[i];
    const [R,G,B]=sim.fb[r*14+c];
    const isInd = (r===0 && c===simActiveLayer);
    rgbKeyEls[i].style.background=`rgb(${R},${G},${B})`;
    rgbKeyEls[i].style.boxShadow=isInd?`0 0 16px rgba(${R},${G},${B},0.95), inset 0 0 0 2px rgba(255,255,255,0.85)`:((R+G+B>280)?`0 0 12px rgba(${R},${G},${B},0.55)`:'none');
  }
}

function buildRgbKeyboard(){
  const box=document.getElementById('rgbKeyboard'); box.innerHTML=''; rgbKeyEls=[];
  let idx=0;
  for(const rlen of META.row_lengths){
    const row=document.createElement('div'); row.className='kbd-row';
    for(let c=0;c<rlen;c++){
      const kIdx=idx++;
      const [mr,mc]=META.key_matrix_pos[kIdx];
      const d=document.createElement('div');
      d.className='rgb-sim-key'; d.style.flex=String(META.key_widths[kIdx]);
      d.textContent=fmtKc(META.factory['0'][kIdx]);
      d.onmousedown=()=>triggerSimKey(mr,mc);
      row.appendChild(d); rgbKeyEls.push(d);
    }
    box.appendChild(row);
  }
}

function renderFxCards(){
  const grid=document.getElementById('fxGrid'); grid.innerHTML='';
  META.rgb_effects.forEach((fx, idx)=>{
    const d=document.createElement('div');
    d.className='fx-card'+(idx===curFxIdx?' active':'');
    const tag=fx.custom?`<span class="tag new">NEW #${fx.id} • 取代 ${fx.replaces}</span>`:`<span class="tag stock">STOCK #${fx.id}</span>`;
    d.innerHTML=`<div>${tag}</div><div style="font-weight:700;font-size:14px">${fx.zh} <span style="color:var(--muted);font-size:12px">(${fx.name})</span></div><div style="font-size:12px;color:var(--muted);line-height:1.4">${fx.desc}</div>`;
    d.onclick=()=>{
      curFxIdx=idx; resetSim(); updateSimTimer();
      document.getElementById('rgbTitle').textContent=`${fx.zh} (${fx.name})`;
      renderFxCards();
    };
    grid.appendChild(d);
  });
}

async function previewSelectedOnHw(){
  const fx=curFx();
  log(`Sending live previewLight for [${fx.zh}] (type=${fx.id})...`);
  const res=await fetch('/api/rgb_preview',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:fx.id,palette:fx.palette})});
  const data=await res.json();
  if(!res.ok){ log('ERROR: '+data.error); alert(data.error); return; }
  log(`Live preview active on keyboard: ${fx.zh}!`);
}

async function installCreativePack(){
  if(!confirm(`將 ${META.rgb_effects.length} 套精選燈效（7 套創意動態 + 純白背光 + 極簡純層級燈 + 6 套精選原廠動態）寫入鍵盤板載記憶體（移除原本 6 組重複單色）？\n\n完成後直接按鍵盤 FN2 + 9 即可循環切換所有新燈效！`)) return;
  log(`Installing curated ${META.rgb_effects.length}-effect Creative Lighting Pack to SPI Flash 0x10000...`);
  const res=await fetch('/api/rgb_install',{method:'POST'});
  const data=await res.json();
  if(!res.ok){ log('ERROR: '+data.error); alert(data.error); return; }
  log(`Installed ${data.count} onboard lighting effects (${data.bytes} B)! Press FN2 + 9 on your keyboard to cycle them.`);
}

async function hwLightCmd(action){
  const res=await fetch('/api/rgb_ctrl',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action})});
  const data=await res.json();
  if(!res.ok) log('ERROR: '+data.error);
  else log(`RGB control sent: ${action}`);
}

// ============================================================================
// 11-Layer Keymap Editor Logic
// ============================================================================
async function init(){
  const res = await fetch('/api/meta');
  META = await res.json();
  for (const [, items] of META.catalog) for (const [code, short, desc] of items) kcMap[code] = {short, desc};
  for (let i=0;i<META.layers.length;i++) layers[i] = META.factory[String(i)].slice();
  const sel = document.getElementById('simLayerSel');
  const row0Keys = ['Esc','1','2','3','4','5','6','7','8','9','0'];
  for (const m of META.layers){
    const o = document.createElement('option'); o.value=m.id; o.textContent=`[${row0Keys[m.id]}] L${m.id} ${m.short}`; sel.appendChild(o);
  }
  buildRgbKeyboard(); renderFxCards();
  renderTabs(); renderKeyboard(); renderCatalog();
  populateMacroKeySelect();
  document.addEventListener('visibilitychange', updateSimTimer);
  document.addEventListener('keydown', onSimKeyDown);
  updateSimTimer();
  await refreshStatus();
}

let simTimer;
function updateSimTimer(){
  clearInterval(simTimer);
  if (document.hidden || document.getElementById('viewRgb').style.display === 'none') return;
  // A static effect only changes with the effect or the layer. Draw it once.
  if (curFx().id === 1) stepSim();
  else simTimer = setInterval(stepSim, 42);
}

// Typing drives the preview too. Keys are matched by their factory position.
function onSimKeyDown(ev){
  if (ev.repeat || document.getElementById('viewRgb').style.display === 'none') return;
  if (ev.target.closest('input, select, textarea')) return;
  const key = META.factory['0'].indexOf(DOM_CODE_TO_HID[ev.code]);
  if (key >= 0) triggerSimKey(...META.key_matrix_pos[key]);
}

const sleepInput = document.getElementById('bleSleepSecs');
const sleepPreset = document.getElementById('bleSleepPreset');
const sleepApply = document.getElementById('bleSleepApply');
const sleepStatus = document.getElementById('bleSleepStatus');

function syncBleSleepPreset(){
  const match = Array.from(sleepPreset.options).some(opt => opt.value === sleepInput.value);
  sleepPreset.value = match ? sleepInput.value : 'custom';
  sleepStatus.textContent = '';
}

function onBleSleepPreset(value){
  if (value === 'custom'){ sleepInput.focus(); sleepInput.select(); return; }
  sleepInput.value = value;
  syncBleSleepPreset();
}

async function loadSettings(){
  sleepApply.disabled = sleepInput.disabled = sleepPreset.disabled = true;
  try {
    const res = await fetch('/api/settings');
    const d = await res.json();
    if (!res.ok) throw new Error(d.error);
    if (d.tap_timeout_ms){
      document.getElementById('tapMsSlider').value = d.tap_timeout_ms;
      document.getElementById('tapMsLbl').textContent = d.tap_timeout_ms + 'ms';
    }
    if (d.tap_timeout_ms_error) log('TAP: ' + d.tap_timeout_ms_error);
    if (d.ble_sleep_secs_error !== undefined) throw new Error(d.ble_sleep_secs_error);
    sleepInput.value = d.ble_sleep_secs;
    syncBleSleepPreset();
    sleepStatus.textContent = d.connected ? sleepConfirmation(d) : '請接上 USB 並按 Detect';
    sleepApply.disabled = sleepInput.disabled = sleepPreset.disabled = !d.connected;
  } catch (e) {
    sleepStatus.textContent = '讀取失敗，請按 Detect 重試';
    log('ERROR: ' + e.message);
  }
}

function sleepConfirmation(d){
  return d.mod_version ? d.mod_version + ' 已確認 ' + d.ble_sleep_secs + ' 秒'
    : '讀回 ' + d.ble_sleep_secs + ' 秒，未偵測到 v6，請升級韌體以修正計時';
}

async function saveBleSleep(){
  if (sleepApply.disabled || !sleepInput.reportValidity()) return;
  const secs = sleepInput.valueAsNumber;
  sleepApply.disabled = sleepInput.disabled = sleepPreset.disabled = true;
  sleepStatus.textContent = '寫入中…';
  try {
    const res = await fetch('/api/settings', {
      method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({ble_sleep_secs:secs})
    });
    const d = await res.json();
    if (!res.ok || d.ble_sleep_secs !== secs) throw new Error(d.error || '讀回的秒數不符');
    sleepStatus.textContent = sleepConfirmation(d);
    log('藍芽開燈自動休眠 ' + sleepStatus.textContent);
  } catch (e) {
    sleepStatus.textContent = '設定失敗，請重新偵測鍵盤';
    log('ERROR: ' + e.message);
  } finally {
    sleepApply.disabled = sleepInput.disabled = sleepPreset.disabled = false;
  }
}

async function saveTapTimeout(){
  const ms = Number(document.getElementById('tapMsSlider').value);
  const res = await fetch('/api/settings', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({tap_timeout_ms:ms})});
  const d = await res.json();
  if (!res.ok){ log('ERROR: '+d.error); alert(d.error); return; }
  document.getElementById('tapMsLbl').textContent = d.tap_timeout_ms + 'ms';
  log(`已更新 TAP/Hold 門檻為 ${d.tap_timeout_ms} ms（Permissive Hold 最小組合鍵時間 = ${Math.max(80, Math.floor(d.tap_timeout_ms/2))} ms）`);
}

async function refreshStatus(){
  const res = await fetch('/api/status');
  const st = await res.json();
  const b = document.getElementById('devBadge');
  const info = document.getElementById('devInfo');
  const w = document.getElementById('warnBox');
  w.style.display = 'none';
  if (st.normal){
    if (st.normal.accessible){
      b.className = 'badge ok'; b.textContent = `Connected (${st.normal.path})`;
      info.textContent = `HEXCORE AnnePro 2D • ${st.normal.path} • FW raw: ${st.fw_hex || 'ready'}`;
      log(`Detected AnnePro 2D on ${st.normal.path}`);
    } else {
      b.className = 'badge err'; b.textContent = `Permission Denied (${st.normal.path})`;
      w.style.display = 'block';
      w.innerHTML = `⚠️ <b>No write permission on ${st.normal.path}</b>. Run once:<br><code>sudo cp 70-annepro2d.rules /etc/udev/rules.d/ && sudo udevadm control --reload-rules && sudo udevadm trigger</code> (then replug USB).`;
    }
  } else if (st.iap){
    b.className = 'badge warn'; b.textContent = `IAP Bootloader (${st.iap.path})`;
    info.textContent = `AnnePro 2D in IAP Bootloader Mode (${st.iap.path}) — Ready to flash!`;
  } else {
    b.className = 'badge err'; b.textContent = 'Not Connected';
    info.textContent = 'No AnnePro 2D (3311:a298) detected on USB. Interactive RGB & Keymap preview still works offline.';
  }
  await loadSettings();
}

function renderTabs(){
  const box = document.getElementById('layerTabs'); box.innerHTML = '';
  for (const m of META.layers){
    const d = document.createElement('div');
    d.className = 'tab' + (m.id===curLayer?' active':'') + (m.kind==='tap'?' tap':'') + (dirty.has(m.id)?' dirty':'');
    d.textContent = `${m.short} (${m.id})`; d.title = m.name;
    d.onclick = ()=>{ curLayer = m.id; renderTabs(); renderKeyboard(); };
    box.appendChild(d);
  }
}

function renderKeyboard(){
  const m = META.layers[curLayer];
  document.getElementById('layerTitle').textContent = m.name;
  const kbd = document.getElementById('keyboard'); kbd.innerHTML = '';
  let idx = 0;
  for (const rlen of META.row_lengths){
    const row = document.createElement('div'); row.className = 'kbd-row';
    for (let c=0;c<rlen;c++){
      const kIdx = idx++;
      const kc = layers[curLayer][kIdx];
      const div = document.createElement('div');
      let cls = 'key' + (kIdx===selKey?' sel':'');
      if (kc === 0xF000 || kc === 0x0000) cls += ' trans';
      else if ((kc & 0xFF00) === 0xE000) cls += ' macro-key';
      else if ((kc & 0xFF00) === 0xA000 && ((kc & 0xFF) >= 0xC0 && (kc & 0xFF) <= 0xDA)) cls += ' layer-key';
      else if ((kc & 0xFF00) === 0xA000 || (kc & 0xFF00) === 0xD000) cls += ' special-key';
      div.className = cls; div.style.flex = String(META.key_widths[kIdx]);
      const baseFallback = (curLayer !== 0 && (kc === 0xF000 || kc === 0x0000)) ? fmtKc(layers[0][kIdx]) : ('#' + kIdx);
      div.innerHTML = `<span class="lbl">${fmtKc(kc)}</span><span class="sub">${baseFallback}</span>`;
      div.onclick = ()=>{
        selKey = kIdx;
        document.getElementById('selHint').textContent = `Key #${kIdx} = 0x${kc.toString(16).toUpperCase().padStart(4,'0')} (${kcMap[kc]?.desc || 'Raw'})`;
        document.getElementById('rawHex').value = '0x' + kc.toString(16).toUpperCase().padStart(4,'0');
        renderKeyboard();
      };
      row.appendChild(div);
    }
    kbd.appendChild(row);
  }
}

function renderCatalog(){
  const ct = document.getElementById('catTabs'); ct.innerHTML = '';
  META.catalog.forEach(([name], i)=>{
    const b = document.createElement('button');
    b.className = 'cat-btn' + (i===curCat?' active':''); b.textContent = name;
    b.onclick = ()=>{ curCat = i; renderCatalog(); }; ct.appendChild(b);
  });
  const grid = document.getElementById('kcGrid'); grid.innerHTML = '';
  for (const [code, short, desc] of META.catalog[curCat][1]){
    const b = document.createElement('button'); b.className = 'kc-btn';
    b.title = `${desc} (0x${code.toString(16).toUpperCase().padStart(4,'0')})`;
    b.innerHTML = `<span>${short}</span><small>0x${code.toString(16).toUpperCase().padStart(4,'0')}</small>`;
    b.onclick = ()=>assignKeycode(code); grid.appendChild(b);
  }
}

function assignKeycode(code){ layers[curLayer][selKey] = code & 0xFFFF; dirty.add(curLayer); if (selKey < 60) selKey++; renderTabs(); renderKeyboard(); }
function assignRawHex(){ const v = parseInt(document.getElementById('rawHex').value.trim(), 16); if (isNaN(v)||v<0||v>0xFFFF){ alert('Invalid 16-bit hex'); return; } assignKeycode(v); }
function clearCurrentLayer(){ if (!confirm(`Clear Layer ${curLayer} to Transparent?`)) return; layers[curLayer]=new Array(61).fill(0xF000); dirty.add(curLayer); renderTabs(); renderKeyboard(); }
function loadFactoryDefaults(){ if (!confirm('Reset editor buffer to factory defaults?')) return; for (let i=0;i<META.layers.length;i++){ layers[i]=META.factory[String(i)].slice(); dirty.add(i); } renderTabs(); renderKeyboard(); }

async function readAllLayers(){
  log('Reading all 11 layers from keyboard...');
  const res = await fetch('/api/read_all', {method:'POST'});
  const data = await res.json();
  if (!res.ok){ log('ERROR: '+data.error); alert(data.error); return; }
  for (const [k, arr] of Object.entries(data.layers)) layers[Number(k)] = arr;
  dirty.clear(); renderTabs(); renderKeyboard();
  log(`Read ${Object.keys(data.layers).length} layers successfully!`);
}

async function writeAllLayers(){
  const toSave = dirty.size > 0 ? Array.from(dirty) : META.layers.map(m=>m.id);
  const payload = {}; for (const id of toSave) payload[String(id)] = layers[id];
  log(`Writing layers [${toSave.join(', ')}] to SPI Flash...`);
  const res = await fetch('/api/write_layers', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({layers:payload})});
  const data = await res.json();
  if (!res.ok){ log('ERROR: '+data.error); alert(data.error); return; }
  dirty.clear(); renderTabs(); log(`Saved ${toSave.length} layer(s) to keyboard!`);
}

function exportJson(){
  const blob = new Blob([JSON.stringify({device:'AnnePro 2D 11-Layer', layers}, null, 2)], {type:'application/json'});
  const a = document.createElement('a'); a.href = URL.createObjectURL(blob); a.download = 'annepro2d_11layer_keymap.json'; a.click();
}
function importJson(ev){
  const f = ev.target.files[0]; if (!f) return;
  const r = new FileReader();
  r.onload = ()=>{
    try{
      const src = JSON.parse(r.result).layers || JSON.parse(r.result);
      for (let i=0;i<META.layers.length;i++) if (Array.isArray(src[String(i)]) && src[String(i)].length===61){ layers[i]=src[String(i)].map(x=>x&0xFFFF); dirty.add(i); }
      renderTabs(); renderKeyboard(); log(`Imported keymap from ${f.name}.`);
    }catch(e){ alert('Invalid JSON: '+e); }
  };
  r.readAsText(f);
}

async function flashFw(target){
  const label = target === 'stock' ? 'OFFICIAL STOCK 3.08' : 'OpenAnnePro2D v8.0 (3.08)';
  if (!confirm(`Flash ${label} firmware to AnnePro 2D?\n\nConfirm wireless switch is OFF and USB is connected.`)) return;
  log(`Starting IAP flash (${label})...`);
  const res = await fetch('/api/flash', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({target})});
  const data = await res.json();
  if (!res.ok){ log('FLASH ERROR: '+data.error); alert(data.error); return; }
  log(`FLASH COMPLETE! (${data.size} B, SHA256=${data.sha256.slice(0,12)}...)`);
  setTimeout(refreshStatus, 2500);
}

// ============================================================================
// Onboard Macro Editor (100% Compatible with Official Hexcore Link + 11 Layers)
// ============================================================================
const DOM_CODE_TO_HID = {
  KeyA:0xF004,KeyB:0xF005,KeyC:0xF006,KeyD:0xF007,KeyE:0xF008,KeyF:0xF009,KeyG:0xF00A,KeyH:0xF00B,
  KeyI:0xF00C,KeyJ:0xF00D,KeyK:0xF00E,KeyL:0xF00F,KeyM:0xF010,KeyN:0xF011,KeyO:0xF012,KeyP:0xF013,
  KeyQ:0xF014,KeyR:0xF015,KeyS:0xF016,KeyT:0xF017,KeyU:0xF018,KeyV:0xF019,KeyW:0xF01A,KeyX:0xF01B,
  KeyY:0xF01C,KeyZ:0xF01D,
  Digit1:0xF01E,Digit2:0xF01F,Digit3:0xF020,Digit4:0xF021,Digit5:0xF022,Digit6:0xF023,Digit7:0xF024,
  Digit8:0xF025,Digit9:0xF026,Digit0:0xF027,
  Enter:0xF028,Escape:0xF029,Backspace:0xF02A,Tab:0xF02B,Space:0xF02C,
  Minus:0xF02D,Equal:0xF02E,BracketLeft:0xF02F,BracketRight:0xF030,Backslash:0xF031,
  Semicolon:0xF033,Quote:0xF034,Backquote:0xF035,Comma:0xF036,Period:0xF037,Slash:0xF038,CapsLock:0xF039,
  F1:0xF03A,F2:0xF03B,F3:0xF03C,F4:0xF03D,F5:0xF03E,F6:0xF03F,F7:0xF040,F8:0xF041,F9:0xF042,F10:0xF043,F11:0xF044,F12:0xF045,
  PrintScreen:0xF046,ScrollLock:0xF047,Pause:0xF048,Insert:0xF049,Home:0xF04A,PageUp:0xF04B,
  Delete:0xF04C,End:0xF04D,PageDown:0xF04E,ArrowRight:0xF04F,ArrowLeft:0xF050,ArrowDown:0xF051,ArrowUp:0xF052,
  ControlLeft:0xF0E0,ShiftLeft:0xF0E1,AltLeft:0xF0E2,MetaLeft:0xF0E3,
  ControlRight:0xF0E4,ShiftRight:0xF0E5,AltRight:0xF0E6,MetaRight:0xF0E7,
};
const ASCII_TO_HID = {};
'abcdefghijklmnopqrstuvwxyz'.split('').forEach((ch,i)=>{ ASCII_TO_HID[ch]=[0xF004+i,false]; ASCII_TO_HID[ch.toUpperCase()]=[0xF004+i,true]; });
'1234567890'.split('').forEach((ch,i)=>{ ASCII_TO_HID[ch]=[0xF01E+i,false]; });
'!@#$%^&*()'.split('').forEach((ch,i)=>{ ASCII_TO_HID[ch]=[0xF01E+i,true]; });
Object.assign(ASCII_TO_HID,{
  ' ':[0xF02C,false],'\n':[0xF028,false],'\t':[0xF02B,false],
  '-':[0xF02D,false],'_':[0xF02D,true],'=':[0xF02E,false],'+':[0xF02E,true],
  '[':[0xF02F,false],'{':[0xF02F,true],']':[0xF030,false],'}':[0xF030,true],
  '\\':[0xF031,false],'|':[0xF031,true],';':[0xF033,false],':':[0xF033,true],
  "'":[0xF034,false],'"':[0xF034,true],'`':[0xF035,false],'~':[0xF035,true],
  ',':[0xF036,false],'<':[0xF036,true],'.':[0xF037,false],'>':[0xF037,true],
  '/':[0xF038,false],'?':[0xF038,true],
});

let MACRO_KEY_OPTIONS = [];
function populateMacroKeySelect(){
  MACRO_KEY_OPTIONS = [];
  for (const [catName, items] of META.catalog){
    if (catName.startsWith('Layers')) continue;
    for (const [code, short, desc] of items){
      if ((code & 0xFF00) === 0xF000 && code !== 0xF000){
        MACRO_KEY_OPTIONS.push([code, short, desc]);
      }
    }
  }
  const sel = document.getElementById('scKeySel');
  sel.innerHTML = '';
  for (const [code, short, desc] of MACRO_KEY_OPTIONS){
    const o = document.createElement('option');
    o.value = code; o.textContent = `${short} (${desc})`;
    if (code === 0xF04B) o.selected = true;
    sel.appendChild(o);
  }
}

function macroDurationMs(m){
  return (m.steps || []).reduce((acc, s)=> acc + (s.op === 'delay' ? (Number(s.ms)||0) : 0), 0);
}

function renderMacroLayerTabs(){
  const box = document.getElementById('macroLayerTabs'); box.innerHTML = '';
  for (const m of META.layers){
    const cnt = macroBindings.filter(b => b.layer === m.id).length;
    const d = document.createElement('div');
    d.className = 'tab' + (m.id===curMacroLayer?' active':'') + (m.kind==='tap'?' tap':'');
    d.textContent = `${m.short} (${m.id})` + (cnt ? ` ⚡${cnt}` : '');
    d.onclick = ()=>{ curMacroLayer = m.id; renderMacroLayerTabs(); renderMacroKeyboard(); };
    box.appendChild(d);
  }
}

function renderMacroKeyboard(){
  const kbd = document.getElementById('macroKeyboard'); kbd.innerHTML = '';
  let idx = 0;
  for (const rlen of META.row_lengths){
    const row = document.createElement('div'); row.className = 'kbd-row';
    for (let c=0;c<rlen;c++){
      const kIdx = idx++;
      const bind = macroBindings.find(b => b.layer === curMacroLayer && b.key_index === kIdx);
      const baseKc = layers[curMacroLayer] ? layers[curMacroLayer][kIdx] : META.factory['0'][kIdx];
      const div = document.createElement('div');
      let cls = 'key';
      if (bind) cls += (bind.macro_id === selMacroIdx ? ' sel macro-bound' : ' macro-bound');
      div.className = cls; div.style.flex = String(META.key_widths[kIdx]);
      const topLbl = bind ? ('⚡' + (macros[bind.macro_id]?.name || ('M'+bind.macro_id)).slice(0, 7)) : fmtKc(baseKc);
      const subLbl = bind ? `M${bind.macro_id} • ${fmtKc(META.factory['0'][kIdx])}` : ('#' + kIdx);
      div.title = bind ? `已綁定巨集 #${bind.macro_id}: ${macros[bind.macro_id]?.name || ''}（點擊解除或切換綁定）` : `點擊將目前選取的巨集綁定到 L${curMacroLayer} Key #${kIdx}`;
      div.innerHTML = `<span class="lbl">${topLbl}</span><span class="sub">${subLbl}</span>`;
      div.onclick = ()=>toggleMacroBinding(curMacroLayer, kIdx);
      row.appendChild(div);
    }
    kbd.appendChild(row);
  }
}

function toggleMacroBinding(layer, keyIdx){
  const existingIdx = macroBindings.findIndex(b => b.layer === layer && b.key_index === keyIdx);
  if (existingIdx >= 0){
    const existing = macroBindings[existingIdx];
    if (selMacroIdx < 0 || existing.macro_id === selMacroIdx){
      macroBindings.splice(existingIdx, 1);
      log(`已解除綁定：L${layer} Key #${keyIdx}`);
    } else {
      existing.macro_id = selMacroIdx;
      log(`已重新綁定：L${layer} Key #${keyIdx} → 巨集 #${selMacroIdx} (${macros[selMacroIdx].name})`);
    }
  } else {
    if (selMacroIdx < 0 || !macros[selMacroIdx]){
      alert('請先在左側選取或新增一個巨集，再點擊鍵盤按鍵綁定！');
      return;
    }
    macroBindings.push({layer, key_index: keyIdx, macro_id: selMacroIdx});
    log(`已綁定：L${layer} Key #${keyIdx} → 巨集 #${selMacroIdx} (${macros[selMacroIdx].name})`);
  }
  renderMacroLayerTabs(); renderMacroKeyboard(); renderMacroList();
}

function renderMacroList(){
  document.getElementById('macroCountLbl').textContent = String(macros.length);
  const box = document.getElementById('macroListBox'); box.innerHTML = '';
  if (macros.length === 0){
    box.innerHTML = '<div style="color:var(--muted);font-size:12px;padding:12px;text-align:center">尚無巨集。點擊「⬇️ 讀取鍵盤巨集」或「+ 新增巨集」開始！</div>';
    return;
  }
  macros.forEach((m, idx)=>{
    const binds = macroBindings.filter(b => b.macro_id === idx);
    const bindStr = binds.length ? binds.map(b => `${META.layers[b.layer]?.short || ('L'+b.layer)}:${fmtKc(META.factory['0'][b.key_index])}`).join(', ') : '未綁定按鍵';
    const div = document.createElement('div');
    div.className = 'macro-item' + (idx === selMacroIdx ? ' active' : '');
    div.innerHTML = `<div style="display:flex;justify-content:space-between;align-items:center">
        <strong>#${idx} ${m.name || ('Macro '+(idx+1))}</strong>
        <span style="font-size:11px;color:var(--muted)">${(m.steps||[]).length} 步 • ${macroDurationMs(m)}ms</span>
      </div>
      <div style="font-size:11px;color:${binds.length?'var(--amber)':'var(--muted)'};margin-top:4px">⚡ ${bindStr}</div>`;
    div.onclick = ()=>{ selMacroIdx = idx; renderMacroList(); renderMacroKeyboard(); renderMacroSteps(); };
    box.appendChild(div);
  });
}

function renderMacroSteps(){
  const nameIn = document.getElementById('macroNameInput');
  const stats = document.getElementById('macroStats');
  const list = document.getElementById('macroStepList');
  list.innerHTML = '';
  const m = macros[selMacroIdx];
  if (!m){
    nameIn.value = ''; nameIn.disabled = true;
    stats.textContent = '請選取或新增一個巨集';
    list.innerHTML = '<div style="color:var(--muted);font-size:12px;padding:16px;text-align:center">請先從左側選擇或新增巨集</div>';
    return;
  }
  nameIn.disabled = false;
  if (nameIn.value !== m.name) nameIn.value = m.name;
  const steps = m.steps || [];
  stats.textContent = `${steps.length} 步驟 • ${macroDurationMs(m)} ms • ${steps.length * 3} / 4000 B`;
  if (steps.length === 0){
    list.innerHTML = '<div style="color:var(--muted);font-size:12px;padding:16px;text-align:center">尚無步驟。點擊「🔴 開始錄製按鍵」、快速建立組合鍵或手動新增步驟！</div>';
    return;
  }
  steps.forEach((st, i)=>{
    const row = document.createElement('div');
    row.className = 'step-row op-' + st.op;
    const idxSpan = document.createElement('span');
    idxSpan.style.cssText = 'color:var(--muted);width:26px;font-family:monospace';
    idxSpan.textContent = String(i+1).padStart(2,'0');
    row.appendChild(idxSpan);

    const opSel = document.createElement('select');
    [['down','⬇️ Key Down'],['up','⬆️ Key Up'],['delay','⏱️ Delay (ms)']].forEach(([v,lbl])=>{
      const o = document.createElement('option'); o.value=v; o.textContent=lbl; if(st.op===v) o.selected=true; opSel.appendChild(o);
    });
    opSel.onchange = ()=>{
      st.op = opSel.value;
      if (st.op === 'delay'){ st.ms = st.ms || 10; delete st.code; }
      else { st.code = st.code || 0xF004; delete st.ms; }
      renderMacroSteps(); renderMacroList();
    };
    row.appendChild(opSel);

    if (st.op === 'delay'){
      const inp = document.createElement('input');
      inp.type = 'number'; inp.min = 1; inp.max = 65535; inp.value = st.ms || 10; inp.style.width = '90px';
      inp.onchange = ()=>{ st.ms = Math.max(1, Math.min(65535, Number(inp.value)||10)); renderMacroSteps(); renderMacroList(); };
      row.appendChild(inp);
      const u = document.createElement('span'); u.style.color='var(--muted)'; u.textContent='ms'; row.appendChild(u);
    } else {
      const kSel = document.createElement('select');
      kSel.style.flex = '1';
      let found = false;
      for (const [code, short, desc] of MACRO_KEY_OPTIONS){
        const o = document.createElement('option'); o.value=code; o.textContent=`${short} — ${desc} (0x${code.toString(16).toUpperCase()})`;
        if (code === st.code){ o.selected=true; found=true; }
        kSel.appendChild(o);
      }
      if (!found && st.code){
        const o = document.createElement('option'); o.value=st.code; o.textContent=`Raw 0x${st.code.toString(16).toUpperCase()}`; o.selected=true; kSel.appendChild(o);
      }
      kSel.onchange = ()=>{ st.code = Number(kSel.value); };
      row.appendChild(kSel);
    }

    const spacer = document.createElement('div'); spacer.style.flex = st.op==='delay'?'1':'0'; row.appendChild(spacer);
    const btnUp = document.createElement('button'); btnUp.textContent='↑'; btnUp.style.padding='2px 7px';
    btnUp.onclick = ()=>{ if(i>0){ [steps[i-1],steps[i]]=[steps[i],steps[i-1]]; renderMacroSteps(); } };
    const btnDn = document.createElement('button'); btnDn.textContent='↓'; btnDn.style.padding='2px 7px';
    btnDn.onclick = ()=>{ if(i<steps.length-1){ [steps[i+1],steps[i]]=[steps[i],steps[i+1]]; renderMacroSteps(); } };
    const btnDel = document.createElement('button'); btnDel.textContent='✕'; btnDel.className='danger'; btnDel.style.padding='2px 7px';
    btnDel.onclick = ()=>{ steps.splice(i,1); renderMacroSteps(); renderMacroList(); };
    row.appendChild(btnUp); row.appendChild(btnDn); row.appendChild(btnDel);
    list.appendChild(row);
  });
}

function addNewMacro(){
  macros.push({id: macros.length, name: `Macro ${macros.length+1}`, steps: []});
  selMacroIdx = macros.length - 1;
  renderMacroList(); renderMacroSteps(); renderMacroKeyboard();
}

function duplicateSelectedMacro(){
  const m = macros[selMacroIdx]; if (!m) return;
  macros.push({id: macros.length, name: m.name + ' (copy)', steps: m.steps.map(s => ({...s}))});
  selMacroIdx = macros.length - 1;
  renderMacroList(); renderMacroSteps();
}

function deleteSelectedMacro(){
  if (selMacroIdx < 0 || !macros[selMacroIdx]) return;
  if (!confirm(`確定刪除巨集 #${selMacroIdx} (${macros[selMacroIdx].name})？`)) return;
  macros.splice(selMacroIdx, 1);
  // Remove bindings to deleted macro and shift higher macro_ids down
  macroBindings = macroBindings
    .filter(b => b.macro_id !== selMacroIdx)
    .map(b => b.macro_id > selMacroIdx ? {...b, macro_id: b.macro_id - 1} : b);
  macros.forEach((m, i)=> m.id = i);
  selMacroIdx = macros.length ? Math.min(selMacroIdx, macros.length - 1) : -1;
  renderMacroLayerTabs(); renderMacroKeyboard(); renderMacroList(); renderMacroSteps();
}

function onMacroNameEdit(val){
  if (macros[selMacroIdx]){ macros[selMacroIdx].name = val; renderMacroList(); renderMacroKeyboard(); }
}

function addMacroStep(op){
  if (!macros[selMacroIdx]) addNewMacro();
  const st = op === 'delay' ? {op:'delay', ms:10} : {op, code:0xF004};
  macros[selMacroIdx].steps.push(st);
  renderMacroSteps(); renderMacroList();
}

function clearMacroSteps(){
  if (!macros[selMacroIdx]) return;
  macros[selMacroIdx].steps = [];
  renderMacroSteps(); renderMacroList();
}

function buildShortcutMacro(){
  if (!macros[selMacroIdx]) addNewMacro();
  const mods = [];
  if (document.getElementById('scCtrl').checked) mods.push(0xF0E0);
  if (document.getElementById('scShift').checked) mods.push(0xF0E1);
  if (document.getElementById('scAlt').checked) mods.push(0xF0E2);
  if (document.getElementById('scGui').checked) mods.push(0xF0E3);
  const key = Number(document.getElementById('scKeySel').value);
  const steps = [];
  for (const mod of mods) steps.push({op:'down', code:mod});
  if (mods.length) steps.push({op:'delay', ms:10});
  steps.push({op:'down', code:key}, {op:'delay', ms:15}, {op:'up', code:key});
  if (mods.length) steps.push({op:'delay', ms:10});
  for (const mod of mods.slice().reverse()) steps.push({op:'up', code:mod});
  macros[selMacroIdx].steps = steps;
  renderMacroSteps(); renderMacroList();
  log(`已套用組合鍵巨集步驟（${steps.length} 步）`);
}

function buildTextMacro(){
  const txt = document.getElementById('txtMacroInput').value;
  if (!txt) return;
  if (!macros[selMacroIdx]) addNewMacro();
  const dMs = Math.max(1, Number(document.getElementById('recDelayMs').value) || 10);
  const steps = [];
  for (const ch of txt){
    const info = ASCII_TO_HID[ch];
    if (!info) continue;
    const [code, shift] = info;
    if (shift){ steps.push({op:'down', code:0xF0E1}, {op:'delay', ms:5}); }
    steps.push({op:'down', code}, {op:'delay', ms:dMs}, {op:'up', code});
    if (shift){ steps.push({op:'delay', ms:5}, {op:'up', code:0xF0E1}); }
    steps.push({op:'delay', ms:dMs});
  }
  macros[selMacroIdx].steps = steps;
  renderMacroSteps(); renderMacroList();
  log(`已將文字轉為 ${steps.length} 步巨集！`);
}

function toggleMacroRec(){
  const btn = document.getElementById('btnRecMacro');
  if (!isRecordingMacro){
    if (!macros[selMacroIdx]) addNewMacro();
    isRecordingMacro = true; recLastTs = 0;
    btn.classList.add('recording'); btn.textContent = '⏹️ 停止錄製 (按下鍵盤任意鍵...)';
    window.addEventListener('keydown', onRecKeyDown, true);
    window.addEventListener('keyup', onRecKeyUp, true);
    log('開始錄製鍵盤巨集... 完成後請按「⏹️ 停止錄製」。');
  } else {
    isRecordingMacro = false;
    btn.classList.remove('recording'); btn.textContent = '🔴 開始錄製按鍵';
    window.removeEventListener('keydown', onRecKeyDown, true);
    window.removeEventListener('keyup', onRecKeyUp, true);
    renderMacroSteps(); renderMacroList();
    log('已停止錄製巨集。');
  }
}

function _recordEvt(ev, op){
  if (!isRecordingMacro || ev.repeat) return;
  const code = DOM_CODE_TO_HID[ev.code];
  if (!code) return;
  ev.preventDefault(); ev.stopPropagation();
  const m = macros[selMacroIdx];
  const now = performance.now();
  if (recLastTs > 0 && m.steps.length > 0){
    const fixed = document.getElementById('recFixedDelay').checked;
    const ms = fixed ? Math.max(1, Number(document.getElementById('recDelayMs').value)||10) : Math.max(1, Math.min(5000, Math.round(now - recLastTs)));
    m.steps.push({op:'delay', ms});
  }
  recLastTs = now;
  m.steps.push({op, code});
  renderMacroSteps(); renderMacroList();
}
function onRecKeyDown(ev){ _recordEvt(ev, 'down'); }
function onRecKeyUp(ev){ _recordEvt(ev, 'up'); }

async function readMacrosHw(){
  log('正在從鍵盤讀取全部板載巨集 (11 層)...');
  const res = await fetch('/api/macros_read', {method:'POST'});
  const data = await res.json();
  if (!res.ok){ log('ERROR: '+data.error); alert(data.error); return; }
  macros = data.macros || [];
  macroBindings = data.bindings || [];
  selMacroIdx = macros.length ? 0 : -1;
  renderMacroLayerTabs(); renderMacroKeyboard(); renderMacroList(); renderMacroSteps();
  log(`已讀取 ${macros.length} 個板載巨集、${macroBindings.length} 個按鍵綁定！`);
}

async function writeMacrosHw(){
  log(`正在將 ${macros.length} 個巨集與 ${macroBindings.length} 個按鍵綁定寫入鍵盤 SPI Flash...`);
  const res = await fetch('/api/macros_write', {
    method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({macros, bindings: macroBindings})
  });
  const data = await res.json();
  if (!res.ok){ log('ERROR: '+data.error); alert(data.error); return; }
  log(`✅ 已成功將 ${macros.length} 個巨集寫入鍵盤並立即生效！`);
}

async function clearMacrosHw(){
  if (!confirm('確定清除鍵盤中所有板載巨集？原本綁定巨集的按鍵將會立即恢復成一般按鍵。')) return;
  const res = await fetch('/api/macros_clear', {method:'POST'});
  const data = await res.json();
  if (!res.ok){ log('ERROR: '+data.error); alert(data.error); return; }
  macros = []; macroBindings = []; selMacroIdx = -1;
  renderMacroLayerTabs(); renderMacroKeyboard(); renderMacroList(); renderMacroSteps();
  log('✅ 已清除所有板載巨集並立即恢復鍵盤按鍵配置！');
}

function exportMacrosJson(){
  const blob = new Blob([JSON.stringify({device:'AnnePro 2D Macros', macros, bindings: macroBindings}, null, 2)], {type:'application/json'});
  const a = document.createElement('a'); a.href = URL.createObjectURL(blob); a.download = 'annepro2d_macros.json'; a.click();
}

function importMacrosJson(ev){
  const f = ev.target.files[0]; if (!f) return;
  const r = new FileReader();
  r.onload = ()=>{
    try{
      const src = JSON.parse(r.result);
      if (!Array.isArray(src.macros)) throw new Error('Missing macros array');
      macros = src.macros.map((m, i)=>({id:i, name:String(m.name||`Macro ${i+1}`), steps:Array.isArray(m.steps)?m.steps:[]}));
      macroBindings = Array.isArray(src.bindings) ? src.bindings : [];
      selMacroIdx = macros.length ? 0 : -1;
      renderMacroLayerTabs(); renderMacroKeyboard(); renderMacroList(); renderMacroSteps();
      log(`已從 ${f.name} 匯入 ${macros.length} 個巨集！點擊「⬆️ 寫入鍵盤 Flash」套用到硬體。`);
    }catch(e){ alert('Invalid Macro JSON: '+e); }
  };
  r.readAsText(f);
}

init();
</script>
</body>
</html>
"""


def make_http_handler(patched_fw_path, stock_fw_path):
    hw_lock = threading.Lock()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send_json(self, code, obj):
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = urllib.parse.urlparse(self.path).path
            if path == "/":
                body = HTML_PAGE.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/api/meta":
                self._send_json(200, {
                    "layers": LAYER_META,
                    "rgb_effects": RGB_EFFECTS,
                    "row_lengths": ROW_LENGTHS,
                    "key_widths": KEY_WIDTHS,
                    "key_matrix_pos": KEY_MATRIX_POS,
                    "catalog": KEYCODE_CATALOG,
                    "factory": {str(k): v for k, v in FACTORY_LAYERS.items()},
                })
                return
            if path == "/api/status":
                norm, all_devs = pick_device("normal")
                iap, _ = pick_device("iap")
                fw_hex = None
                if norm and norm["accessible"]:
                    with hw_lock:
                        try:
                            with AnnePro2DDevice(norm["path"], version=0x12) as dev:
                                fw_hex = dev.read_fw_version().hex()
                        except Exception:
                            pass
                self._send_json(200, {"normal": norm, "iap": iap, "devices": all_devs, "fw_hex": fw_hex})
                return
            if path == "/api/settings":
                norm, _ = pick_device("normal")
                if not norm or not norm["accessible"]:
                    return self._send_json(200, {"tap_timeout_ms": 200, "ble_sleep_secs": BLE_SLEEP_DEFAULT_S, "connected": False})
                with hw_lock:
                    try:
                        with AnnePro2DDevice(norm["path"], version=0x12) as dev:
                            settings = {"connected": True}
                            for key, read in (("tap_timeout_ms", dev.read_tap_timeout_ms),
                                              ("ble_sleep_secs", dev.read_ble_sleep_secs)):
                                try:
                                    settings[key] = read()
                                except OSError as exc:
                                    settings[key + "_error"] = str(exc)
                            if "ble_sleep_secs" in settings:
                                settings["mod_version"] = dev.mod_version
                        return self._send_json(200, settings)
                    except Exception as e:
                        return self._send_json(500, {"error": str(e)})
            self._send_json(404, {"error": "not found"})

        def do_POST(self):
            path = urllib.parse.urlparse(self.path).path
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
            except Exception:
                body = {}

            if path in ("/api/read_all", "/api/write_layers", "/api/rgb_preview", "/api/rgb_install", "/api/rgb_ctrl",
                        "/api/macros_read", "/api/macros_write", "/api/macros_clear", "/api/settings"):
                norm, _ = pick_device("normal")
                if not norm:
                    return self._send_json(400, {"error": "AnnePro 2D not connected in normal mode."})
                if not norm["accessible"]:
                    return self._send_json(403, {"error": f"Permission denied on {norm['path']}. Install 70-annepro2d.rules."})

            if path == "/api/read_all":
                with hw_lock:
                    try:
                        out = {}
                        with AnnePro2DDevice(norm["path"], version=0x12) as dev:
                            for lid in range(NUM_LAYERS):
                                out[str(lid)] = dev.read_layer(lid)
                        return self._send_json(200, {"layers": out})
                    except Exception as e:
                        return self._send_json(500, {"error": str(e)})

            if path == "/api/write_layers":
                raw_layers = body.get("layers", {})
                try:
                    parsed = {}
                    for k, arr in raw_layers.items():
                        lid = int(k)
                        if not (0 <= lid < NUM_LAYERS) or len(arr) != NUM_KEYS:
                            raise ValueError(f"Invalid layer {k}")
                        parsed[lid] = [int(x) & 0xFFFF for x in arr]
                except Exception as e:
                    return self._send_json(400, {"error": str(e)})
                with hw_lock:
                    try:
                        with AnnePro2DDevice(norm["path"], version=0x12) as dev:
                            dev.write_layers_and_commit(parsed)
                        return self._send_json(200, {"status": "ok", "written": sorted(parsed.keys())})
                    except Exception as e:
                        return self._send_json(500, {"error": str(e)})

            if path == "/api/rgb_preview":
                fx_id = int(body.get("id", 20))
                pal = body.get("palette", [255, 255, 255])
                with hw_lock:
                    try:
                        with AnnePro2DDevice(norm["path"], version=0x12) as dev:
                            dev.preview_light(fx_id, pal)
                        return self._send_json(200, {"status": "ok", "id": fx_id})
                    except Exception as e:
                        return self._send_json(500, {"error": str(e)})

            if path == "/api/rgb_install":
                with hw_lock:
                    try:
                        with AnnePro2DDevice(norm["path"], version=0x12) as dev:
                            nbytes = dev.download_light_playlist(RGB_EFFECTS)
                        return self._send_json(200, {"status": "ok", "count": len(RGB_EFFECTS), "bytes": nbytes})
                    except Exception as e:
                        return self._send_json(500, {"error": str(e)})

            if path == "/api/rgb_ctrl":
                act = body.get("action", "toggle")
                with hw_lock:
                    try:
                        with AnnePro2DDevice(norm["path"], version=0x12) as dev:
                            if act == "toggle": dev.light_toggle()
                            elif act == "bri_up": dev.light_brightness(True)
                            elif act == "bri_down": dev.light_brightness(False)
                        return self._send_json(200, {"status": "ok"})
                    except Exception as e:
                        return self._send_json(500, {"error": str(e)})

            if path == "/api/settings":
                if not isinstance(body, dict) or not body or body.keys() - {"tap_timeout_ms", "ble_sleep_secs"}:
                    return self._send_json(400, {"error": "Expected tap_timeout_ms or ble_sleep_secs"})
                out = {"status": "ok"}
                try:
                    want_sleep = validate_ble_sleep_secs(body["ble_sleep_secs"]) if "ble_sleep_secs" in body else None
                    want_tap = int(body["tap_timeout_ms"]) if "tap_timeout_ms" in body else None
                except (TypeError, ValueError, OverflowError) as exc:
                    return self._send_json(400, {"error": str(exc)})
                with hw_lock:
                    try:
                        with AnnePro2DDevice(norm["path"], version=0x12) as dev:
                            if want_tap is not None:
                                out["tap_timeout_ms"] = dev.write_tap_timeout_ms(want_tap)
                            if want_sleep is not None:
                                out["ble_sleep_secs"] = dev.write_ble_sleep_secs(want_sleep)
                                out["mod_version"] = dev.mod_version
                        return self._send_json(200, out)
                    except Exception as e:
                        return self._send_json(500, {"error": str(e)})

            if path == "/api/macros_read":
                with hw_lock:
                    try:
                        with AnnePro2DDevice(norm["path"], version=0x12) as dev:
                            res = dev.read_macros(NUM_LAYERS)
                        return self._send_json(200, res)
                    except Exception as e:
                        return self._send_json(500, {"error": str(e)})

            if path == "/api/macros_write":
                m_list = body.get("macros", [])
                b_list = body.get("bindings", [])
                with hw_lock:
                    try:
                        with AnnePro2DDevice(norm["path"], version=0x12) as dev:
                            dev.write_macros(m_list, b_list, NUM_LAYERS)
                        return self._send_json(200, {"status": "ok", "macros": len(m_list), "bindings": len(b_list)})
                    except Exception as e:
                        return self._send_json(500, {"error": str(e)})

            if path == "/api/macros_clear":
                with hw_lock:
                    try:
                        with AnnePro2DDevice(norm["path"], version=0x12) as dev:
                            dev.clear_macros()
                        return self._send_json(200, {"status": "ok"})
                    except Exception as e:
                        return self._send_json(500, {"error": str(e)})

            if path == "/api/flash":
                target = body.get("target", "patched")
                fw_path = stock_fw_path if target == "stock" else patched_fw_path
                with hw_lock:
                    try:
                        res = flash_firmware_iap(fw_path)
                        return self._send_json(200, res)
                    except Exception as e:
                        return self._send_json(500, {"error": str(e)})

            self._send_json(404, {"error": "not found"})

    return Handler


# ==============================================================================
# CLI Entry Point
# ==============================================================================

def print_ble_sleep_status(dev, secs):
    firmware = f"{dev.mod_version} confirmed" if dev.mod_version else "v6 not detected, upgrade to fix timing"
    print(f"BLE RGB-on idle timeout: {secs} s ({firmware})")


def cmd_info(args):
    devs = find_ap2d_devices()
    if not devs:
        print("No HEXCORE AnnePro 2D (3311:a298) detected on USB.")
        return 1
    print("Detected AnnePro 2D HID interfaces:")
    for d in devs:
        role = "IAP" if d["is_iap"] else ("VENDOR_COMM" if d["is_vendor_comm"] else "OTHER")
        up = f"0x{d['usage_page']:04X}" if d["usage_page"] is not None else "?"
        print(f"  {d['path']}  [{role:11s}]  iface={d['interface']}  bcd={d['bcdDevice']}  usagePage={up}  access={'RW' if d['accessible'] else 'NO_PERM'}  name={d['name']!r}")
    norm, _ = pick_device("normal")
    if norm and norm["accessible"]:
        try:
            with AnnePro2DDevice(norm["path"], version=0x12) as dev:
                ver = dev.read_fw_version()
                print(f"\nLive Firmware Version reply ({len(ver)} B): {ver.hex()}")
                try:
                    print_ble_sleep_status(dev, dev.read_ble_sleep_secs())
                except OSError as exc:
                    print(f"BLE sleep settings unavailable: {exc}", file=sys.stderr)
        except Exception as e:
            print(f"\nWarning: failed to query live firmware version: {e}")
    elif norm and not norm["accessible"]:
        print(f"\nPermission denied on {norm['path']}. Install udev rule:")
        print(f"  sudo cp {os.path.join(SCRIPT_DIR, '70-annepro2d.rules')} /etc/udev/rules.d/ && sudo udevadm control --reload-rules && sudo udevadm trigger")
    return 0


def cmd_backup(args):
    norm, _ = pick_device("normal")
    if not norm:
        print("ERROR: AnnePro 2D not connected in normal mode.", file=sys.stderr)
        return 1
    out = {}
    with AnnePro2DDevice(norm["path"], version=0x12) as dev:
        for lid in range(args.layers):
            out[str(lid)] = dev.read_layer(lid)
            print(f"  Read Layer {lid:2d} ({LAYER_META[lid]['short']})")
    with open(args.output, "w") as f:
        json.dump({"device": "AnnePro 2D", "layers": out}, f, indent=2)
    print(f"Saved {args.layers} layers to {args.output}")
    return 0


def cmd_restore_keymap(args):
    norm, _ = pick_device("normal")
    if not norm:
        print("ERROR: AnnePro 2D not connected in normal mode.", file=sys.stderr)
        return 1
    src = json.load(open(args.input)).get("layers", {})
    parsed = {int(k): [int(x) & 0xFFFF for x in v] for k, v in src.items()}
    with AnnePro2DDevice(norm["path"], version=0x12) as dev:
        dev.write_layers_and_commit(parsed)
    print(f"Restored {len(parsed)} layers from {args.input} and saved to SPI Flash.")
    return 0


def cmd_install_lights(args):
    norm, _ = pick_device("normal")
    if not norm:
        print("ERROR: AnnePro 2D not connected in normal mode.", file=sys.stderr)
        return 1
    with AnnePro2DDevice(norm["path"], version=0x12) as dev:
        nbytes = dev.download_light_playlist(RGB_EFFECTS)
    print(f"Installed {len(RGB_EFFECTS)} curated lighting effects ({nbytes} B) into keyboard SPI Flash 0x10000!")
    print("Removed all 6 redundant solid-color presets. Press FN2 + 9 on your keyboard to cycle them!")
    return 0


def cmd_preview_light(args):
    norm, _ = pick_device("normal")
    if not norm:
        print("ERROR: AnnePro 2D not connected in normal mode.", file=sys.stderr)
        return 1
    fx = next((x for x in RGB_EFFECTS if x["id"] == args.effect_id), None)
    pal = fx["palette"] if fx else [255, 255, 255]
    with AnnePro2DDevice(norm["path"], version=0x12) as dev:
        dev.preview_light(args.effect_id, pal)
    print(f"Live preview active on keyboard: effect #{args.effect_id} ({fx['zh'] if fx else 'custom'})")
    return 0


def cmd_flash(args):
    fw_path = STOCK_FW_DEFAULT if args.stock else (args.firmware or PATCHED_FW_DEFAULT)
    if args.stock:
        sha = hashlib.sha256(open(fw_path, "rb").read()).hexdigest()
        assert sha == STOCK_FW_SHA256, f"Stock firmware SHA-256 mismatch: {sha}"
    flash_firmware_iap(fw_path, auto_enter_iap=not args.iap_only)
    return 0


def cmd_read_macros(args):
    norm, _ = pick_device("normal")
    if not norm:
        print("ERROR: AnnePro 2D not connected in normal mode.", file=sys.stderr)
        return 1
    with AnnePro2DDevice(norm["path"], version=0x12) as dev:
        data = dev.read_macros(NUM_LAYERS)
    if args.output:
        with open(args.output, "w") as f:
            json.dump({"device": "AnnePro 2D Macros", **data}, f, indent=2, ensure_ascii=False)
        print(f"Saved {len(data['macros'])} macro(s) and {len(data['bindings'])} binding(s) to {args.output}")
    else:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    return 0


def cmd_write_macros(args):
    norm, _ = pick_device("normal")
    if not norm:
        print("ERROR: AnnePro 2D not connected in normal mode.", file=sys.stderr)
        return 1
    src = json.load(open(args.input))
    macros = src.get("macros", [])
    bindings = src.get("bindings", [])
    with AnnePro2DDevice(norm["path"], version=0x12) as dev:
        dev.write_macros(macros, bindings, NUM_LAYERS)
    print(f"Wrote {len(macros)} macro(s) and {len(bindings)} binding(s) from {args.input} to keyboard SPI Flash.")
    return 0


def cmd_clear_macros(args):
    norm, _ = pick_device("normal")
    if not norm:
        print("ERROR: AnnePro 2D not connected in normal mode.", file=sys.stderr)
        return 1
    with AnnePro2DDevice(norm["path"], version=0x12) as dev:
        dev.clear_macros()
    print("Cleared all onboard macros and restored keymap.")
    return 0


def cmd_tap_timeout(args):
    norm, _ = pick_device("normal")
    if not norm:
        print("ERROR: AnnePro 2D not connected in normal mode.", file=sys.stderr)
        return 1
    with AnnePro2DDevice(norm["path"], version=0x12) as dev:
        if args.ms is None:
            print(f"Current TAP/Hold timeout: {dev.read_tap_timeout_ms()} ms")
        else:
            actual = dev.write_tap_timeout_ms(args.ms)
            print(f"Updated TAP/Hold timeout to {actual} ms")
    return 0


def cmd_ble_sleep(args):
    try:
        if args.secs is not None:
            validate_ble_sleep_secs(args.secs)
        norm, _ = pick_device("normal")
        if not norm:
            raise IOError("AnnePro 2D not connected in normal mode.")
        with AnnePro2DDevice(norm["path"]) as dev:
            secs = dev.read_ble_sleep_secs() if args.secs is None else dev.write_ble_sleep_secs(args.secs)
        print_ble_sleep_status(dev, secs)
        return 0
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


def cmd_gui(args):
    handler = make_http_handler(args.patched_fw, args.stock_fw)
    socketserver.TCPServer.allow_reuse_address = True
    httpd = socketserver.TCPServer((args.host, args.port), handler)
    url = f"http://{args.host}:{args.port}/"
    print(f"AnnePro 2D 11-Layer & Creative RGB Studio running at {url}")
    print("Press Ctrl+C to stop.")
    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        httpd.server_close()
    return 0


def main():
    p = argparse.ArgumentParser(description="AnnePro 2D 11-Layer & Creative RGB Studio")
    sub = p.add_subparsers(dest="cmd", required=True)

    s_info = sub.add_parser("info", help="Detect AnnePro 2D USB HID interfaces and read firmware version")
    s_info.set_defaults(func=cmd_info)

    s_bk = sub.add_parser("backup-keymap", help="Backup current onboard keymap layers to JSON")
    s_bk.add_argument("-o", "--output", default="ap2d_keymap_backup.json")
    s_bk.add_argument("-n", "--layers", type=int, default=4)
    s_bk.set_defaults(func=cmd_backup)

    s_rs = sub.add_parser("restore-keymap", help="Write keymap JSON to keyboard and save to SPI Flash")
    s_rs.add_argument("input")
    s_rs.set_defaults(func=cmd_restore_keymap)

    s_il = sub.add_parser("install-lights", help="Install curated 15-effect Creative RGB + Layer Beacon pack (removes 6 redundant solid colors)")
    s_il.set_defaults(func=cmd_install_lights)

    s_pl = sub.add_parser("preview-light", help="Live-preview an RGB effect ID on keyboard (20,22,24,25,26,27,8,1,6...)")
    s_pl.add_argument("effect_id", type=int)
    s_pl.set_defaults(func=cmd_preview_light)

    s_fl = sub.add_parser("flash", help="Safely flash 11-layer + Creative RGB firmware (or --stock to restore 3.08)")
    s_fl.add_argument("firmware", nargs="?", default=None)
    s_fl.add_argument("--stock", action="store_true")
    s_fl.add_argument("--iap-only", action="store_true")
    s_fl.set_defaults(func=cmd_flash)

    s_rm = sub.add_parser("read-macros", help="Read all onboard macros & 11-layer bindings from keyboard")
    s_rm.add_argument("-o", "--output", default=None, help="Optional output JSON file")
    s_rm.set_defaults(func=cmd_read_macros)

    s_wm = sub.add_parser("write-macros", help="Write macros & bindings JSON to keyboard SPI Flash")
    s_wm.add_argument("input")
    s_wm.set_defaults(func=cmd_write_macros)

    s_cm = sub.add_parser("clear-macros", help="Clear all onboard macros and immediately restore keymap")
    s_cm.set_defaults(func=cmd_clear_macros)

    s_tt = sub.add_parser("tap-timeout", help="Read or set TAP/Hold threshold in ms (50..2000)")
    s_tt.add_argument("ms", type=int, nargs="?", default=None)
    s_tt.set_defaults(func=cmd_tap_timeout)

    s_bs = sub.add_parser("ble-sleep", help="Read or set BLE RGB-ON idle auto-sleep seconds (10..3600, default 60)")
    s_bs.add_argument("secs", type=int, nargs="?", default=None)
    s_bs.set_defaults(func=cmd_ble_sleep)

    s_gui = sub.add_parser("gui", help="Launch visual 11-Layer, Macro & Creative RGB Studio Web UI")
    s_gui.add_argument("--host", default="127.0.0.1")
    s_gui.add_argument("--port", type=int, default=8765)
    s_gui.add_argument("--no-browser", action="store_true")
    s_gui.add_argument("--patched-fw", default=PATCHED_FW_DEFAULT)
    s_gui.add_argument("--stock-fw", default=STOCK_FW_DEFAULT)
    s_gui.set_defaults(func=cmd_gui)

    args = p.parse_args()
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
