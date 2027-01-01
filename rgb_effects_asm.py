#!/usr/bin/env python3
"""
Creative Procedural & Key-Reactive RGB Lighting Effects in ARMv6-M Thumb
for HEXCORE AnnePro 2D (HT32F52352, 5x14 RGB Matrix @ 0x20000530).

Implements 7 brand-new real-time procedural & interactive RGB effects:
  type = 20 (auto-replaces Solid Red    #FF0000) : Cyberpunk Matrix Rain + Glitch Surge
  type = 22 (auto-replaces Solid Yellow #FFFF00) : Volcanic Hearth Fire + Key Ember Flares
  type = 24 (auto-replaces Solid Green  #00FF00) : Aurora Borealis + Shooting Starlight
  type = 25 (auto-replaces Solid Cyan   #00FFFF) : Quantum Pond Ripples (6x Additive Waves + Auto Raindrops)
  type = 26 (auto-replaces Solid Blue   #0000FF) : Neon Cyberpunk Plasma + Crosshair Lasers
  type = 27 (auto-replaces Solid Purple #FF00FF) : Typing Velocity Thermal Heatmap + WPM Energy Bar
  type =  8 (bonus 7th dedicated slot)           : 11-Layer Cyber Radar & Live Layer HUD

Memory footprint:
  - Internal Flash: ~2.6 KB appended inside free flash (>= 0x014200, <= 0x01FFFF).
  - Persistent SRAM: 278 B inside freed old keymap .bss @ 0x20001318..0x2000142D
    (well inside free 0x20001318..0x2000150B; zero overlap with 11-layer bitmask or heap/stack).
"""
import math
import struct

# Persistent SRAM state block inside freed old keymap .bss (0x20001318..0x2000150B = 500 B free)
RGB_STATE = 0x20001318
# Layout offsets from RGB_STATE:
OFF_TICK      = 0x000  # uint32_t monotonic frame tick
OFF_RNG       = 0x004  # uint32_t xorshift32 state
OFF_IDLE      = 0x008  # uint16_t idle ticks for autonomous raindrops
OFF_LAST_FX   = 0x00A  # uint8_t  last active custom fx_id
OFF_WPM       = 0x00B  # uint8_t  typing velocity energy (0..255)
OFF_RIPPLE_RR = 0x00C  # uint8_t  round-robin ripple slot (0..5)
OFF_PAD       = 0x00D  # uint8_t  alignment pad
OFF_PREV_KEYS = 0x00E  # uint16_t[5] previous polled key_mask (10 B -> 0x00E..0x017)
OFF_NEW_KEYS  = 0x018  # uint16_t[5] newly pressed edge-detected keys (10 B -> 0x018..0x021)
OFF_GRID_A    = 0x024  # uint8_t[70] primary 5x14 per-key grid (0x024..0x069)
OFF_GRID_B    = 0x06A  # uint8_t[70] secondary 5x14 per-key grid (0x06A..0x0AF)
OFF_COLS      = 0x0B0  # uint8_t[56] 14 columns x 4 B: [pos_q4, speed, glitch, pad] (0x0B0..0x0E7)
OFF_RIPPLES   = 0x0E8  # uint8_t[48] 6 ripples x 8 B: [active, cx, cy, rad_q2, hue64, 0, 0, 0] (0x0E8..0x117)
RGB_STATE_SZ  = 0x118  # 280 B (0x20001318..0x2000142F)

# Dedicated Global 11-Layer Row-0 Indicator Overlay state (NOT cleared on custom fx switch!)
# Placed right after RGB_STATE inside freed .bss: 0x20001430..0x20001437 (8 B; 204 B still spare before 0x2000150C!)
LAYER_IND_STATE = 0x20001430
# Offsets from LAYER_IND_STATE:
#   +0: valid (0/1)
#   +1: saved_col (0..10)
#   +2..4: saved original [R, G, B]
#   +5..7: written indicator [R, G, B]

# Firmware addresses (AP2D 3.08)
FW_MEMSET       = 0x00640C  # memset(dst, len, val)  -- NOTE: check arg order! 0x00DDC8: r0=dst, r1=len, r2=val!
FW_SET_PIXEL    = 0x0105A4  # set_pixel(ctx=r0, col=r1, row=r2, rgb24=r3)
FW_LED_RESET    = 0x00DDBE  # led_reset(ctx=r0)
FW_ACTIVE_LAYER = 0x200026FA

# ==============================================================================
# Cinema-Grade Palette & Sine LUT Generators (Compiled into Flash)
# ==============================================================================

def _pack_rgb(r, g, b):
    return (int(r) & 0xFF) | ((int(g) & 0xFF) << 8) | ((int(b) & 0xFF) << 16)


def _lerp_palette(stops, n=64):
    """Interpolate list of (pos_0_to_1, (r,g,b)) into n packed 0x00BBGGRR uint32s."""
    out = []
    for i in range(n):
        t = i / (n - 1) if n > 1 else 0.0
        for s in range(len(stops) - 1):
            p0, c0 = stops[s]
            p1, c1 = stops[s + 1]
            if p0 <= t <= p1:
                f = (t - p0) / (p1 - p0) if p1 > p0 else 0.0
                r = round(c0[0] + (c1[0] - c0[0]) * f)
                g = round(c0[1] + (c1[1] - c0[1]) * f)
                b = round(c0[2] + (c1[2] - c0[2]) * f)
                out.append(_pack_rgb(r, g, b))
                break
        else:
            out.append(_pack_rgb(*stops[-1][1]))
    return out


def _hsv_wheel(n=64):
    out = []
    for i in range(n):
        h = (i / n) * 6.0
        sec = int(h) % 6
        f = h - int(h)
        q = int(round(255 * (1.0 - f)))
        t = int(round(255 * f))
        if sec == 0: r, g, b = 255, t, 0
        elif sec == 1: r, g, b = q, 255, 0
        elif sec == 2: r, g, b = 0, 255, t
        elif sec == 3: r, g, b = 0, q, 255
        elif sec == 4: r, g, b = t, 0, 255
        else: r, g, b = 255, 0, q
        out.append(_pack_rgb(r, g, b))
    return out


SIN256_BYTES = bytes(int(round(127.5 + 127.5 * math.sin(2.0 * math.pi * i / 256.0))) for i in range(256))

PAL_FIRE = _lerp_palette([
    (0.00, (0, 0, 0)),
    (0.14, (28, 2, 0)),
    (0.32, (120, 12, 0)),
    (0.52, (220, 48, 0)),
    (0.70, (255, 120, 0)),
    (0.86, (255, 210, 40)),
    (1.00, (255, 255, 230)),
], 64)

PAL_AURORA = _lerp_palette([
    (0.00, (4, 10, 32)),
    (0.18, (6, 48, 72)),
    (0.38, (0, 185, 120)),
    (0.56, (10, 255, 155)),
    (0.72, (0, 225, 255)),
    (0.88, (115, 65, 255)),
    (1.00, (200, 90, 255)),
], 64)

PAL_PLASMA = _lerp_palette([
    (0.00, (10, 0, 38)),
    (0.18, (62, 0, 155)),
    (0.36, (220, 0, 130)),
    (0.50, (255, 45, 70)),
    (0.64, (255, 165, 0)),
    (0.80, (0, 225, 255)),
    (0.92, (20, 35, 145)),
    (1.00, (10, 0, 38)),
], 64)

PAL_THERMAL = _lerp_palette([
    (0.00, (5, 10, 34)),
    (0.16, (18, 28, 110)),
    (0.34, (92, 16, 155)),
    (0.52, (200, 22, 110)),
    (0.68, (255, 55, 20)),
    (0.84, (255, 168, 0)),
    (0.95, (255, 245, 80)),
    (1.00, (255, 255, 255)),
], 64)

PAL_RAINBOW64 = _hsv_wheel(64)

# 11 distinct vivid layer signature colors for 11-Layer Cyber Radar (Layers 0..10)
LAYER_COLORS = [
    _pack_rgb(0, 210, 255),    # Layer 0  TOP : Electric Cyan
    _pack_rgb(255, 180, 0),    # Layer 1  FN1 : Amber Gold
    _pack_rgb(0, 255, 110),    # Layer 2  FN2 : Emerald Green
    _pack_rgb(255, 255, 255),  # Layer 3  TAP : Pure White
    _pack_rgb(255, 30, 80),    # Layer 4  FN3 : Crimson Rose
    _pack_rgb(165, 55, 255),   # Layer 5  FN4 : Royal Purple
    _pack_rgb(255, 0, 195),    # Layer 6  FN5 : Hot Magenta
    _pack_rgb(40, 120, 255),   # Layer 7  FN6 : Sapphire Blue
    _pack_rgb(155, 255, 0),    # Layer 8  FN7 : Cyber Lime
    _pack_rgb(255, 95, 0),     # Layer 9  FN8 : Solar Orange
    _pack_rgb(0, 255, 215),    # Layer 10 FN9 : Hyper Mint
]


def _emit_u32_table(a, label, words):
    a.align4()
    a.label(label)
    for w in words:
        a.emit32(w)


def emit_rgb_effects(a):
    """Emit all lookup tables, helpers, dispatcher hook, and 7 creative RGB effects."""
    a.flush_pool()
    a.align4()

    # ==========================================================================
    # DATA TABLES (Flash ROM)
    # ==========================================================================
    a.label("SIN256")
    a.emit_bytes(SIN256_BYTES)
    _emit_u32_table(a, "PAL_FIRE", PAL_FIRE)
    _emit_u32_table(a, "PAL_AURORA", PAL_AURORA)
    _emit_u32_table(a, "PAL_PLASMA", PAL_PLASMA)
    _emit_u32_table(a, "PAL_THERMAL", PAL_THERMAL)
    _emit_u32_table(a, "PAL_RAINBOW64", PAL_RAINBOW64)
    _emit_u32_table(a, "LAYER_COLORS", LAYER_COLORS)

    # ==========================================================================
    # SHARED HELPERS (strictly 8-byte SP aligned, AAPCS compliant)
    # ==========================================================================

    # --------------------------------------------------------------------------
    # rgb_rand() -> r0 (32-bit xorshift32, never returns 0)
    # --------------------------------------------------------------------------
    a.label("rgb_rand")
    a.ldr_lit(1, RGB_STATE)
    a.ldr_i(0, 1, OFF_RNG)
    a.cmp_i(0, 0)
    a.bcc("ne", "rand_nz")
    a.ldr_lit(0, 0x9E3779B9)
    a.label("rand_nz")
    a.lsls_i(2, 0, 13)
    a.eors(0, 2)
    a.lsrs_i(2, 0, 17)
    a.eors(0, 2)
    a.lsls_i(2, 0, 5)
    a.eors(0, 2)
    a.str_i(0, 1, OFF_RNG)
    a.bx_lr()

    # --------------------------------------------------------------------------
    # rgb_scale(r0=rgb24, r1=bri[0..255]) -> r0=scaled_rgb24
    # Preserves r4..r7. Uses r0..r3 + r4.
    # --------------------------------------------------------------------------
    a.label("rgb_scale")
    a.push([4], lr=False)
    # R channel
    a.uxtb(2, 0)
    a.muls(2, 1)
    a.lsrs_i(2, 2, 8)
    # G channel
    a.lsrs_i(3, 0, 8)
    a.uxtb(3, 3)
    a.muls(3, 1)
    a.lsrs_i(3, 3, 8)
    a.lsls_i(3, 3, 8)
    a.orrs(2, 3)
    # B channel
    a.lsrs_i(4, 0, 16)
    a.uxtb(4, 4)
    a.muls(4, 1)
    a.lsrs_i(4, 4, 8)
    a.lsls_i(4, 4, 16)
    a.orrs(2, 4)
    a.mov_r(0, 2)
    a.pop([4], pc=False)
    a.bx_lr()

    # --------------------------------------------------------------------------
    # rgb_add_sat(r0=c1, r1=c2) -> r0=saturated(c1 + c2) per channel
    # --------------------------------------------------------------------------
    a.label("rgb_add_sat")
    a.push([4, 5], lr=False)
    # R
    a.uxtb(2, 0)
    a.uxtb(3, 1)
    a.adds_r(2, 2, 3)
    a.cmp_i(2, 255)
    a.bcc("ls", "add_r_ok")
    a.movs_i(2, 255)
    a.label("add_r_ok")
    # G
    a.lsrs_i(3, 0, 8)
    a.uxtb(3, 3)
    a.lsrs_i(4, 1, 8)
    a.uxtb(4, 4)
    a.adds_r(3, 3, 4)
    a.cmp_i(3, 255)
    a.bcc("ls", "add_g_ok")
    a.movs_i(3, 255)
    a.label("add_g_ok")
    a.lsls_i(3, 3, 8)
    a.orrs(2, 3)
    # B
    a.lsrs_i(4, 0, 16)
    a.uxtb(4, 4)
    a.lsrs_i(5, 1, 16)
    a.uxtb(5, 5)
    a.adds_r(4, 4, 5)
    a.cmp_i(4, 255)
    a.bcc("ls", "add_b_ok")
    a.movs_i(4, 255)
    a.label("add_b_ok")
    a.lsls_i(4, 4, 16)
    a.orrs(2, 4)
    a.mov_r(0, 2)
    a.pop([4, 5], pc=False)
    a.bx_lr()

    # --------------------------------------------------------------------------
    # rgb_poll_keys(r0=ctx) -> updates RGB_STATE.NEW_KEYS[0..4] (edge-detected)
    # Reads ctx->key_mask[row] (@ctx+0x18+row*2), clears it, computes cur & ~prev.
    # --------------------------------------------------------------------------
    a.label("rgb_poll_keys")
    a.push([4, 5, 6, 7], lr=False)
    a.ldr_lit(4, RGB_STATE)
    a.movs_i(5, 0)          # row_off = 0, 2, 4, 6, 8
    a.movs_i(7, 0)
    a.label("poll_loop")
    a.adds_r(1, 0, 5)
    a.ldrh_i(2, 1, 0x18)    # cur = ctx->key_mask[row]
    a.strh_i(7, 1, 0x18)    # clear ctx->key_mask[row]
    a.adds_r(3, 4, 5)
    a.ldrh_i(6, 3, OFF_PREV_KEYS)  # prev
    a.strh_i(2, 3, OFF_PREV_KEYS)  # prev = cur
    a.bics(2, 6)                   # new = cur & ~prev
    a.strh_i(2, 3, OFF_NEW_KEYS)
    a.adds_i3(5, 5, 2)
    a.cmp_i(5, 10)
    a.bcc("lt", "poll_loop")
    a.pop([4, 5, 6, 7], pc=False)
    a.bx_lr()

    a.flush_pool()

    # ==========================================================================
    # MASTER RGB DISPATCH HOOK (called from 0x00E2FC inside led_render_effect)
    # Input:  r0 = ctx (0x20000478)
    # Output: r0 = 0 (custom effect rendered!) OR r0 = effect_type (fall back to stock)
    # ==========================================================================
    a.label("patch_rgb_hook")
    a.push([4, 5, 6], lr=True)
    a.mov_r(4, 0)           # r4 = ctx
    # 1. Perform original prev_type transition reset (0x00E300..0x00E319)
    a.mov_r(5, 4)
    a.adds_i8(5, 0xB6)      # r5 = &ctx->effect_type
    a.ldrb_i(0, 5, 0)       # r0 = effect_type
    a.ldrb_i(1, 5, 1)       # r1 = prev_type
    a.cmp_r(1, 0)
    a.bcc("eq", "hook_same_type")
    a.cmp_i(0, 1)
    a.bcc("eq", "hook_set_prev")
    a.cmp_i(0, 2)
    a.bcc("eq", "hook_set_prev")
    a.mov_r(0, 4)
    a.bl(FW_LED_RESET)      # led_reset(ctx)
    a.label("hook_set_prev")
    a.ldrb_i(0, 5, 0)
    a.strb_i(0, 5, 1)       # ctx->prev_type = ctx->effect_type
    a.label("hook_same_type")
    a.ldrb_i(6, 5, 0)       # r6 = fx_id = ctx->effect_type

    # 2. Smart Auto-Upgrade of the 6 redundant pure-primary solid presets (type == 1)
    #    Red    #FF0000 -> 20 (Matrix Rain)
    #    Yellow #FFFF00 -> 22 (Volcanic Fire)
    #    Green  #00FF00 -> 24 (Aurora Borealis)
    #    Cyan   #00FFFF -> 25 (Quantum Ripples)
    #    Blue   #0000FF -> 26 (Cyberpunk Plasma)
    #    Purple #FF00FF -> 27 (Thermal Heatmap)
    #    White  #FFFFFF or ANY custom solid color -> stays type 1 (static solid)!
    a.cmp_i(6, 1)
    a.bcc("ne", "hook_check_custom")
    a.ldr_i(1, 4, 0x10)     # r1 = ctx->static_buf ([R, G, B])
    a.ldrb_i(0, 1, 0)       # R
    a.ldrb_i(2, 1, 1)       # G
    a.ldrb_i(3, 1, 2)       # B
    a.lsls_i(2, 2, 8)
    a.orrs(0, 2)
    a.lsls_i(3, 3, 16)
    a.orrs(0, 3)            # r0 = 0x00BBGGRR
    a.ldr_lit(1, 0x000000FF); a.cmp_r(0, 1); a.bcc("ne", "chk_yel"); a.movs_i(6, 20); a.b("hook_check_custom")
    a.label("chk_yel")
    a.ldr_lit(1, 0x0000FFFF); a.cmp_r(0, 1); a.bcc("ne", "chk_grn"); a.movs_i(6, 22); a.b("hook_check_custom")
    a.label("chk_grn")
    a.ldr_lit(1, 0x0000FF00); a.cmp_r(0, 1); a.bcc("ne", "chk_cyn"); a.movs_i(6, 24); a.b("hook_check_custom")
    a.label("chk_cyn")
    a.ldr_lit(1, 0x00FFFF00); a.cmp_r(0, 1); a.bcc("ne", "chk_blu"); a.movs_i(6, 25); a.b("hook_check_custom")
    a.label("chk_blu")
    a.ldr_lit(1, 0x00FF0000); a.cmp_r(0, 1); a.bcc("ne", "chk_pur"); a.movs_i(6, 26); a.b("hook_check_custom")
    a.label("chk_pur")
    a.ldr_lit(1, 0x00FF00FF); a.cmp_r(0, 1); a.bcc("ne", "hook_fallback"); a.movs_i(6, 27)

    # 3. Check if r6 is one of our 7 creative effects: 8, 20, 22, 24, 25, 26, 27
    a.label("hook_check_custom")
    a.cmp_i(6, 8);  a.bcc("eq", "hook_is_custom")
    a.cmp_i(6, 20); a.bcc("eq", "hook_is_custom")
    a.cmp_i(6, 22); a.bcc("eq", "hook_is_custom")
    a.cmp_i(6, 24); a.bcc("eq", "hook_is_custom")
    a.cmp_i(6, 25); a.bcc("eq", "hook_is_custom")
    a.cmp_i(6, 26); a.bcc("eq", "hook_is_custom")
    a.cmp_i(6, 27); a.bcc("eq", "hook_is_custom")

    a.label("hook_fallback")
    a.ldrb_i(0, 5, 0)       # return original ctx->effect_type to run stock switch
    a.pop([4, 5, 6], pc=True)

    # 4. Custom effect matched! Reset RGB_STATE cleanly when switching effects
    a.label("hook_is_custom")
    a.ldr_lit(5, RGB_STATE)
    a.ldrb_i(0, 5, OFF_LAST_FX)
    a.cmp_r(0, 6)
    a.bcc("eq", "hook_tick_inc")
    # Zero RGB_STATE (0x118 bytes), preserve non-zero RNG seed
    a.mov_r(0, 5)
    a.ldr_lit(1, RGB_STATE_SZ)
    a.movs_i(2, 0)
    a.bl(FW_MEMSET)
    a.strb_i(6, 5, OFF_LAST_FX)
    a.ldr_lit(0, 0xA5C35A17)
    a.str_i(0, 5, OFF_RNG)

    a.label("hook_tick_inc")
    a.ldr_i(0, 5, OFF_TICK)
    a.adds_i3(0, 0, 1)
    a.str_i(0, 5, OFF_TICK)

    # Dispatch to the selected effect renderer(ctx=r4)
    a.mov_r(0, 4)
    a.cmp_i(6, 20); a.bcc("ne", "d_22"); a.bl("fx_matrix_rain");    a.b("hook_done")
    a.label("d_22")
    a.cmp_i(6, 22); a.bcc("ne", "d_24"); a.bl("fx_volcanic_fire");  a.b("hook_done")
    a.label("d_24")
    a.cmp_i(6, 24); a.bcc("ne", "d_25"); a.bl("fx_aurora");         a.b("hook_done")
    a.label("d_25")
    a.cmp_i(6, 25); a.bcc("ne", "d_26"); a.bl("fx_quantum_ripples"); a.b("hook_done")
    a.label("d_26")
    a.cmp_i(6, 26); a.bcc("ne", "d_27"); a.bl("fx_cyber_plasma");   a.b("hook_done")
    a.label("d_27")
    a.cmp_i(6, 27); a.bcc("ne", "d_08"); a.bl("fx_thermal_heatmap"); a.b("hook_done")
    a.label("d_08")
    a.bl("fx_layer_radar")

    a.label("hook_done")
    a.movs_i(0, 0)          # 0 = rendered by custom effect
    a.pop([4, 5, 6], pc=True)

    a.flush_pool()

    # ==========================================================================
    # EFFECT 1 (type=20): CYBERPUNK MATRIX RAIN + KEY GLITCH SURGE
    # ==========================================================================
    a.label("fx_matrix_rain")
    a.push([4, 5, 6, 7], lr=True)
    a.sub_sp(12)            # [sp+0]=ctx (SP 20+12=32B aligned)
    a.str_sp(0, 0)
    a.ldr_lit(4, RGB_STATE)
    a.ldr_i(1, 4, OFF_TICK)
    # Initialize columns on tick == 1
    a.cmp_i(1, 1)
    a.bcc("ne", "mat_tick_chk")
    a.movs_i(5, 0)          # col = 0..13
    a.label("mat_init_col")
    a.bl("rgb_rand")
    a.lsls_i(6, 5, 2)       # col * 4
    a.adds_i8(6, OFF_COLS)
    a.adds_r(6, 4, 6)       # &cols[col]
    a.movs_i(1, 0x7F)
    a.ands(1, 0)            # random pos_q4 (0..127)
    a.strb_i(1, 6, 0)
    a.lsrs_i(0, 0, 8)
    a.movs_i(1, 3)
    a.ands(0, 1)
    a.adds_i3(0, 0, 2)      # speed 2..5
    a.strb_i(0, 6, 1)
    a.adds_i3(5, 5, 1)
    a.cmp_i(5, 14)
    a.bcc("lt", "mat_init_col")

    a.label("mat_tick_chk")
    # Update physics at smooth 25 fps (odd ticks of 50 Hz Animate thread -> immediate render on tick 1!)
    a.ldr_i(0, 4, OFF_TICK)
    a.movs_i(1, 1)
    a.ands(0, 1)
    a.cmp_i(0, 1)
    a.bcc("eq", "mat_go")
    a.b("mat_exit")
    a.label("mat_go")

    # Poll keys
    a.ldr_sp(0, 0)
    a.bl("rgb_poll_keys")

    # 1. Decay grid_a (-=9) and grid_b (-=13) across all 70 cells (silky 25 fps trails!)
    a.movs_i(5, 0)
    a.label("mat_decay")
    a.adds_i3(6, 5, 0)
    a.adds_i8(6, OFF_GRID_A)
    a.ldrb_r(0, 4, 6)
    a.cmp_i(0, 9)
    a.bcc("hi", "mat_da_sub")
    a.movs_i(0, 0)
    a.b("mat_da_st")
    a.label("mat_da_sub")
    a.subs_i8(0, 9)
    a.label("mat_da_st")
    a.strb_r(0, 4, 6)
    # grid_b
    a.adds_i3(6, 5, 0)
    a.adds_i8(6, OFF_GRID_B)
    a.ldrb_r(0, 4, 6)
    a.cmp_i(0, 13)
    a.bcc("hi", "mat_db_sub")
    a.movs_i(0, 0)
    a.b("mat_db_st")
    a.label("mat_db_sub")
    a.subs_i8(0, 13)
    a.label("mat_db_st")
    a.strb_r(0, 4, 6)
    a.adds_i3(5, 5, 1)
    a.cmp_i(5, 70)
    a.bcc("lt", "mat_decay")

    # 2. Inject newly pressed keys -> glitch flash + spawn drop at pressed cell!
    a.movs_i(5, 0)          # row = 0..4
    a.label("mat_krow")
    a.lsls_i(0, 5, 1)
    a.adds_r(0, 4, 0)
    a.ldrh_i(6, 0, OFF_NEW_KEYS)
    a.cmp_i(6, 0)
    a.bcc("eq", "mat_krow_next")
    a.movs_i(7, 0)          # col = 0..13
    a.label("mat_kcol")
    a.movs_i(0, 1)
    a.lsls_r(0, 7)
    a.tst(6, 0)
    a.bcc("eq", "mat_kcol_next")
    # cell idx = row*14 + col
    a.movs_i(1, 14)
    a.muls(1, 5)
    a.adds_r(1, 1, 7)
    a.movs_i(2, 255)
    a.adds_i8(1, OFF_GRID_B)
    a.strb_r(2, 4, 1)       # grid_b[cell] = 255 (electric glitch spark)
    # Reset column drop head right onto this key!
    a.lsls_i(1, 7, 2)
    a.adds_i8(1, OFF_COLS)
    a.adds_r(1, 4, 1)
    a.lsls_i(0, 5, 4)
    a.strb_i(0, 1, 0)       # pos_q4 = row << 4
    a.strb_i(2, 1, 2)       # glitch = 255
    a.label("mat_kcol_next")
    a.adds_i3(7, 7, 1)
    a.cmp_i(7, 14)
    a.bcc("lt", "mat_kcol")
    a.label("mat_krow_next")
    a.adds_i3(5, 5, 1)
    a.cmp_i(5, 5)
    a.bcc("lt", "mat_krow")

    # 3. Advance all 14 falling drops
    a.movs_i(5, 0)          # col = 0..13
    a.label("mat_adv")
    a.lsls_i(6, 5, 2)
    a.adds_i8(6, OFF_COLS)
    a.adds_r(6, 4, 6)       # &cols[col]
    a.ldrb_i(0, 6, 0)       # pos_q4
    a.ldrb_i(1, 6, 1)       # speed
    a.adds_r(0, 0, 1)
    a.cmp_i(0, 128)
    a.bcc("lo", "mat_pos_ok")
    a.bl("rgb_rand")
    a.movs_i(1, 3)
    a.ands(1, 0)
    a.adds_i3(1, 1, 1)      # new speed 1..4 (silky 25 fps!)
    a.strb_i(1, 6, 1)
    a.lsrs_i(0, 0, 4)
    a.movs_i(1, 0x1F)
    a.ands(0, 1)            # delay start (0..31 -> wrapped below 128)
    a.movs_i(1, 0)
    a.strb_i(1, 6, 2)       # clear glitch
    a.label("mat_pos_ok")
    a.strb_i(0, 6, 0)
    # Visible row = pos_q4 >> 4; if < 5, stamp bright head (255) into grid_a!
    a.lsrs_i(0, 0, 4)
    a.cmp_i(0, 5)
    a.bcc("hs", "mat_adv_next")
    a.movs_i(1, 14)
    a.muls(0, 1)
    a.adds_r(0, 0, 5)       # idx = row*14 + col
    a.movs_i(2, 255)
    a.mov_r(3, 0)
    a.adds_i8(3, OFF_GRID_A)
    a.strb_r(2, 4, 3)
    # If column glitch active, also stamp cyan/magenta glitch along head & decay glitch
    a.ldrb_i(1, 6, 2)
    a.cmp_i(1, 20)
    a.bcc("lo", "mat_adv_next")
    a.adds_i8(0, OFF_GRID_B)
    a.strb_r(1, 4, 0)
    a.subs_i8(1, 24)
    a.strb_i(1, 6, 2)
    a.label("mat_adv_next")
    a.adds_i3(5, 5, 1)
    a.cmp_i(5, 14)
    a.bcc("lt", "mat_adv")

    # 4. Render 5x14 Matrix Rain pixels to framebuffer
    a.movs_i(5, 0)          # row = 0..4
    a.label("mat_rrow")
    a.movs_i(6, 0)          # col = 0..13
    a.label("mat_rcol")
    a.movs_i(0, 14)
    a.muls(0, 5)
    a.adds_r(0, 0, 6)       # idx
    a.mov_r(1, 0)
    a.adds_i8(1, OFF_GRID_A)
    a.ldrb_r(2, 4, 1)       # a = trail brightness (0..255)
    a.adds_i8(0, OFF_GRID_B)
    a.ldrb_r(7, 4, 0)       # b = glitch spark (0..255)
    # Build emerald/mint-white RGB in r0:
    a.cmp_i(2, 215)
    a.bcc("hi", "mat_head_col")
    # Emerald phosphor: R=0, G=a, B=a>>3
    a.lsls_i(0, 2, 8)
    a.lsrs_i(1, 2, 3)
    a.lsls_i(1, 1, 16)
    a.orrs(0, 1)
    a.b("mat_add_glitch")
    a.label("mat_head_col")
    # Mint-white drop head: R=(a-215)*5, G=255, B=(a-215)*4
    a.subs_i8(2, 215)
    a.lsls_i(0, 2, 2)
    a.adds_r(0, 0, 2)       # R (0..200)
    a.movs_i(1, 255)
    a.lsls_i(1, 1, 8)       # G=255
    a.orrs(0, 1)
    a.lsls_i(1, 2, 2)       # B (0..160)
    a.lsls_i(1, 1, 16)
    a.orrs(0, 1)
    a.label("mat_add_glitch")
    a.cmp_i(7, 0)
    a.bcc("eq", "mat_put")
    # Glitch color: electric cyan-magenta (R=b, G=b>>1, B=b)
    a.mov_r(1, 7)
    a.lsrs_i(2, 7, 1)
    a.lsls_i(2, 2, 8)
    a.orrs(1, 2)
    a.lsls_i(2, 7, 16)
    a.orrs(1, 2)
    a.bl("rgb_add_sat")
    a.label("mat_put")
    a.mov_r(3, 0)           # rgb24
    a.mov_r(2, 5)           # row
    a.mov_r(1, 6)           # col
    a.ldr_sp(0, 0)          # ctx
    a.bl(FW_SET_PIXEL)
    a.adds_i3(6, 6, 1)
    a.cmp_i(6, 14)
    a.bcc("lt", "mat_rcol")
    a.adds_i3(5, 5, 1)
    a.cmp_i(5, 5)
    a.bcc("lt", "mat_rrow")

    a.label("mat_exit")
    a.add_sp(12)
    a.pop([4, 5, 6, 7], pc=True)

    a.flush_pool()

    # ==========================================================================
    # EFFECT 2 (type=22): VOLCANIC HEARTH FIRE + TYPING EMBER FLARES
    # ==========================================================================
    a.label("fx_volcanic_fire")
    a.push([4, 5, 6, 7], lr=True)
    a.sub_sp(12)            # [sp+0]=ctx (32B aligned)
    a.str_sp(0, 0)
    a.ldr_lit(4, RGB_STATE)
    a.ldr_i(0, 4, OFF_TICK)
    a.movs_i(1, 1)
    a.ands(0, 1)
    a.cmp_i(0, 1)
    a.bcc("eq", "fire_go")
    a.b("fire_exit")
    a.label("fire_go")

    a.ldr_sp(0, 0)
    a.bl("rgb_poll_keys")

    # 1. Inject flickering coals on bottom row (row=4: cells 56..69)
    a.movs_i(5, 0)          # col = 0..13
    a.label("fire_coal")
    a.bl("rgb_rand")
    a.movs_i(1, 0x7F)
    a.ands(0, 1)
    a.adds_i8(0, 128)       # 128..255 glowing coals
    a.movs_i(1, 56)
    a.adds_r(1, 1, 5)
    a.adds_i8(1, OFF_GRID_A)
    a.strb_r(0, 4, 1)
    a.adds_i3(5, 5, 1)
    a.cmp_i(5, 14)
    a.bcc("lt", "fire_coal")

    # 2. Diffuse & cool upward: for row=0..3, col=0..13 -> grid_b[row][col]
    a.movs_i(5, 0)          # row = 0..3
    a.label("fire_drow")
    a.movs_i(6, 0)          # col = 0..13
    a.label("fire_dcol")
    # below = (row+1)*14 + col
    a.adds_i3(0, 5, 1)
    a.movs_i(1, 14)
    a.muls(0, 1)
    a.adds_r(0, 0, 6)       # below_idx
    a.mov_r(2, 0)
    a.adds_i8(2, OFF_GRID_A)
    a.ldrb_r(7, 4, 2)       # center below
    a.lsls_i(7, 7, 1)       # 2 * center
    # left neighbor (clamped)
    a.cmp_i(6, 0)
    a.bcc("eq", "fire_l_cl")
    a.subs_i3(1, 2, 1)
    a.ldrb_r(1, 4, 1)
    a.b("fire_l_add")
    a.label("fire_l_cl")
    a.ldrb_r(1, 4, 2)
    a.label("fire_l_add")
    a.adds_r(7, 7, 1)
    # right neighbor (clamped)
    a.cmp_i(6, 13)
    a.bcc("eq", "fire_r_cl")
    a.adds_i3(1, 2, 1)
    a.ldrb_r(1, 4, 1)
    a.b("fire_r_add")
    a.label("fire_r_cl")
    a.ldrb_r(1, 4, 2)
    a.label("fire_r_add")
    a.adds_r(7, 7, 1)
    a.lsrs_i(7, 7, 2)       # avg = (L + 2*C + R) >> 2
    # Cooling = 16 + (rand & 31)
    a.bl("rgb_rand")
    a.movs_i(1, 31)
    a.ands(0, 1)
    a.adds_i8(0, 16)
    a.cmp_r(7, 0)
    a.bcc("hi", "fire_sub_c")
    a.movs_i(7, 0)
    a.b("fire_st_b")
    a.label("fire_sub_c")
    a.subs_r(7, 7, 0)
    a.label("fire_st_b")
    a.movs_i(0, 14)
    a.muls(0, 5)
    a.adds_r(0, 0, 6)
    a.adds_i8(0, OFF_GRID_B)
    a.strb_r(7, 4, 0)
    a.adds_i3(6, 6, 1)
    a.cmp_i(6, 14)
    a.bcc("lt", "fire_dcol")
    a.adds_i3(5, 5, 1)
    a.cmp_i(5, 4)
    a.bcc("lt", "fire_drow")

    # Copy grid_b[0..55] -> grid_a[0..55]
    a.movs_i(5, 0)
    a.label("fire_cp")
    a.mov_r(0, 5); a.adds_i8(0, OFF_GRID_B); a.ldrb_r(1, 4, 0)
    a.mov_r(0, 5); a.adds_i8(0, OFF_GRID_A); a.strb_r(1, 4, 0)
    a.adds_i3(5, 5, 1)
    a.cmp_i(5, 56)
    a.bcc("lt", "fire_cp")

    # 3. Keypress white-hot ember flares!
    a.movs_i(5, 0)
    a.label("fire_krow")
    a.lsls_i(0, 5, 1)
    a.adds_r(0, 4, 0)
    a.ldrh_i(6, 0, OFF_NEW_KEYS)
    a.cmp_i(6, 0)
    a.bcc("eq", "fire_krow_n")
    a.movs_i(7, 0)
    a.label("fire_kcol")
    a.movs_i(0, 1)
    a.lsls_r(0, 7)
    a.tst(6, 0)
    a.bcc("eq", "fire_kcol_n")
    a.movs_i(1, 14); a.muls(1, 5); a.adds_r(1, 1, 7)
    a.adds_i8(1, OFF_GRID_A)
    a.movs_i(2, 255)
    a.strb_r(2, 4, 1)       # center = 255 white-hot
    a.movs_i(2, 215)
    a.cmp_i(7, 0);  a.bcc("eq", "fk_nr"); a.subs_i3(0, 1, 1); a.strb_r(2, 4, 0)
    a.label("fk_nr")
    a.cmp_i(7, 13); a.bcc("eq", "fk_nu"); a.adds_i3(0, 1, 1); a.strb_r(2, 4, 0)
    a.label("fk_nu")
    a.cmp_i(5, 0);  a.bcc("eq", "fire_kcol_n"); a.subs_i8(1, 14); a.strb_r(2, 4, 1)
    a.label("fire_kcol_n")
    a.adds_i3(7, 7, 1); a.cmp_i(7, 14); a.bcc("lt", "fire_kcol")
    a.label("fire_krow_n")
    a.adds_i3(5, 5, 1); a.cmp_i(5, 5); a.bcc("lt", "fire_krow")

    # 4. Render via PAL_FIRE[heat >> 2]
    a.ldr_lbl(7, "PAL_FIRE")
    a.movs_i(5, 0)
    a.label("fire_rrow")
    a.movs_i(6, 0)
    a.label("fire_rcol")
    a.movs_i(0, 14); a.muls(0, 5); a.adds_r(0, 0, 6)
    a.adds_i8(0, OFF_GRID_A)
    a.ldrb_r(0, 4, 0)
    a.lsrs_i(0, 0, 2)       # 0..63
    a.lsls_i(0, 0, 2)       # * 4 bytes
    a.ldr_r(3, 7, 0)        # PAL_FIRE[idx]
    a.mov_r(2, 5)           # row
    a.mov_r(1, 6)           # col
    a.ldr_sp(0, 0)          # ctx
    a.bl(FW_SET_PIXEL)
    a.adds_i3(6, 6, 1); a.cmp_i(6, 14); a.bcc("lt", "fire_rcol")
    a.adds_i3(5, 5, 1); a.cmp_i(5, 5);  a.bcc("lt", "fire_rrow")

    a.label("fire_exit")
    a.add_sp(12)
    a.pop([4, 5, 6, 7], pc=True)

    a.flush_pool()

    # ==========================================================================
    # EFFECT 3 (type=24): AURORA BOREALIS & ARCTIC STARLIGHT
    # ==========================================================================
    a.label("fx_aurora")
    a.push([4, 5, 6, 7], lr=True)
    a.sub_sp(12)            # [sp+0]=ctx, [sp+4]=t (32B aligned)
    a.str_sp(0, 0)
    a.ldr_lit(4, RGB_STATE)
    a.ldr_i(0, 4, OFF_TICK)
    a.movs_i(1, 1)
    a.ands(1, 0)
    a.cmp_i(1, 1)
    a.bcc("eq", "aur_go")
    a.b("aur_exit")
    a.label("aur_go")
    a.lsrs_i(0, 0, 1)       # t = tick >> 1 (smooth 25 fps northern lights!)
    a.uxtb(0, 0)
    a.str_sp(0, 4)

    # Poll keys & decay starlight every rendered frame (25 fps)
    a.ldr_sp(0, 0)
    a.bl("rgb_poll_keys")
    # Decay starlight glints (-= 8)
    a.movs_i(5, 0)
    a.label("aur_dec")
    a.mov_r(0, 5); a.adds_i8(0, OFF_GRID_A)
    a.ldrb_r(1, 4, 0)
    a.cmp_i(1, 8); a.bcc("hi", "aur_ds"); a.movs_i(1, 0); a.b("aur_dst")
    a.label("aur_ds"); a.subs_i8(1, 8)
    a.label("aur_dst"); a.strb_r(1, 4, 0)
    a.adds_i3(5, 5, 1); a.cmp_i(5, 70); a.bcc("lt", "aur_dec")
    # Occasional gentle arctic star twinkle
    a.bl("rgb_rand")
    a.movs_i(1, 15)
    a.tst(0, 1)
    a.bcc("ne", "aur_keys")
    a.lsrs_i(0, 0, 8)
    a.movs_i(1, 63)
    a.ands(0, 1)            # 0..63 (< 70)
    a.adds_i8(0, OFF_GRID_A)
    a.movs_i(1, 190)
    a.strb_r(1, 4, 0)
    # Keypress -> ice-white shooting star glint
    a.label("aur_keys")
    a.movs_i(5, 0)
    a.label("aur_kr")
    a.lsls_i(0, 5, 1); a.adds_r(0, 4, 0); a.ldrh_i(6, 0, OFF_NEW_KEYS)
    a.cmp_i(6, 0); a.bcc("eq", "aur_kr_n")
    a.movs_i(7, 0)
    a.label("aur_kc")
    a.movs_i(0, 1); a.lsls_r(0, 7); a.tst(6, 0); a.bcc("eq", "aur_kc_n")
    a.movs_i(1, 14); a.muls(1, 5); a.adds_r(1, 1, 7); a.adds_i8(1, OFF_GRID_A)
    a.movs_i(2, 255); a.strb_r(2, 4, 1)
    a.label("aur_kc_n")
    a.adds_i3(7, 7, 1); a.cmp_i(7, 14); a.bcc("lt", "aur_kc")
    a.label("aur_kr_n")
    a.adds_i3(5, 5, 1); a.cmp_i(5, 5); a.bcc("lt", "aur_kr")

    # Render 2D Aurora Curtain
    a.label("aur_render")
    a.ldr_lbl(7, "SIN256")
    a.movs_i(5, 0)          # row = 0..4
    a.label("aur_rrow")
    a.movs_i(6, 0)          # col = 0..13
    a.label("aur_rcol")
    a.ldr_sp(3, 4)          # r3 = t
    # v1 = SIN256[(col*14 + t) & 255]
    a.movs_i(0, 14); a.muls(0, 6); a.adds_r(0, 0, 3); a.uxtb(0, 0)
    a.ldrb_r(0, 7, 0)
    # v2 = SIN256[(row*32 - (t>>1)) & 255]
    a.lsls_i(1, 5, 5); a.lsrs_i(2, 3, 1); a.subs_r(1, 1, 2); a.uxtb(1, 1)
    a.ldrb_r(1, 7, 1)
    a.adds_r(0, 0, 1)
    # v3 = SIN256[(col*9 + row*18 + (t>>1)) & 255]
    a.movs_i(1, 9); a.muls(1, 6); a.movs_i(2, 18); a.muls(2, 5); a.adds_r(1, 1, 2)
    a.lsrs_i(2, 3, 1); a.adds_r(1, 1, 2); a.uxtb(1, 1)
    a.ldrb_r(1, 7, 1)
    a.lsls_i(1, 1, 1)       # 2 * v3 -> total 0..1020
    a.adds_r(0, 0, 1)
    a.lsrs_i(0, 0, 4)       # idx 0..63
    a.lsls_i(0, 0, 2)
    a.ldr_lbl(1, "PAL_AURORA")
    a.ldr_r(0, 1, 0)        # base aurora RGB
    # Add ice-white starlight glint from grid_a
    a.movs_i(1, 14); a.muls(1, 5); a.adds_r(1, 1, 6); a.adds_i8(1, OFF_GRID_A)
    a.ldrb_r(1, 4, 1)
    a.cmp_i(1, 0)
    a.bcc("eq", "aur_put")
    # gl = (gl << 16) | (gl << 8) | gl
    a.lsls_i(2, 1, 8); a.orrs(1, 2); a.lsls_i(2, 1, 8); a.orrs(1, 2)
    a.bl("rgb_add_sat")
    a.label("aur_put")
    a.mov_r(3, 0); a.mov_r(2, 5); a.mov_r(1, 6); a.ldr_sp(0, 0)
    a.bl(FW_SET_PIXEL)
    a.adds_i3(6, 6, 1); a.cmp_i(6, 14); a.bcc("lt", "aur_rcol")
    a.adds_i3(5, 5, 1); a.cmp_i(5, 5);  a.bcc("lt", "aur_rrow")

    a.label("aur_exit")
    a.add_sp(12)
    a.pop([4, 5, 6, 7], pc=True)

    a.flush_pool()

    # ==========================================================================
    # EFFECT 4 (type=25): QUANTUM POND RIPPLES (6x ADDITIVE WAVES + RAINDROPS)
    # ==========================================================================
    a.label("fx_quantum_ripples")
    a.push([4, 5, 6, 7], lr=True)
    a.sub_sp(20)            # [sp+0]=ctx, [sp+4]=acc_rgb, [sp+8]=row, [sp+12]=col (40B aligned)
    a.str_sp(0, 0)
    a.ldr_lit(4, RGB_STATE)
    a.ldr_i(0, 4, OFF_TICK)
    a.movs_i(1, 1)
    a.ands(1, 0)
    a.cmp_i(1, 1)
    a.bcc("ne", "rip_exit_tramp")

    a.ldr_sp(0, 0)
    a.bl("rgb_poll_keys")

    # 1. Spawn ripples on newly pressed keys (helper inline via loop)
    a.movs_i(5, 0)          # row
    a.movs_i(7, 0)          # any_key flag
    a.label("rip_kr")
    a.lsls_i(0, 5, 1); a.adds_r(0, 4, 0); a.ldrh_i(6, 0, OFF_NEW_KEYS)
    a.cmp_i(6, 0); a.bcc("eq", "rip_kr_n")
    a.movs_i(2, 0)          # col
    a.label("rip_kc")
    a.movs_i(0, 1); a.lsls_r(0, 2); a.tst(6, 0); a.bcc("eq", "rip_kc_n")
    # Allocate round-robin ripple slot (0..5)
    a.movs_i(7, 1)
    a.ldrb_i(0, 4, OFF_RIPPLE_RR)
    a.adds_i3(1, 0, 1)
    a.cmp_i(1, 6); a.bcc("lo", "rip_rr_ok"); a.movs_i(1, 0)
    a.label("rip_rr_ok")
    a.strb_i(1, 4, OFF_RIPPLE_RR)
    a.lsls_i(0, 0, 3)       # slot * 8
    a.adds_i8(0, OFF_RIPPLES)
    a.adds_r(3, 4, 0)
    a.movs_i(0, 1); a.strb_i(0, 3, 0)   # active = 1
    a.strb_i(2, 3, 1)                   # cx = col
    a.strb_i(5, 3, 2)                   # cy = row
    a.movs_i(0, 0); a.strb_i(0, 3, 3)   # rad_q2 = 0
    a.ldr_i(0, 4, OFF_TICK); a.lsrs_i(0, 0, 3); a.adds_r(0, 0, 2); a.adds_r(0, 0, 5)
    a.movs_i(1, 63); a.ands(0, 1)
    a.strb_i(0, 3, 4)                   # hue64
    a.label("rip_kc_n")
    a.adds_i3(2, 2, 1); a.cmp_i(2, 14); a.bcc("lt", "rip_kc")
    a.label("rip_kr_n")
    a.adds_i3(5, 5, 1); a.cmp_i(5, 5); a.bcc("lt", "rip_kr")

    # 2. Autonomous raindrop if idle >= 28 physics ticks (~1s) or on first frame!
    a.cmp_i(7, 0)
    a.bcc("eq", "rip_idle_chk")
    a.movs_i(0, 0); a.strh_i(0, 4, OFF_IDLE)
    a.b("rip_advance")
    a.label("rip_exit_tramp")
    a.b("rip_exit")
    a.label("rip_idle_chk")
    a.ldrh_i(0, 4, OFF_IDLE)
    a.adds_i3(0, 0, 1)
    a.strh_i(0, 4, OFF_IDLE)
    a.ldr_i(1, 4, OFF_TICK)
    a.cmp_i(1, 4)           # immediate opening raindrop on startup!
    a.bcc("lo", "rip_spawn_auto")
    a.cmp_i(0, 44)          # ~1.8s at 25 fps
    a.bcc("lo", "rip_advance")
    a.label("rip_spawn_auto")
    a.movs_i(0, 0); a.strh_i(0, 4, OFF_IDLE)
    a.bl("rgb_rand")
    a.mov_r(5, 0)
    a.ldrb_i(0, 4, OFF_RIPPLE_RR)
    a.adds_i3(1, 0, 1); a.cmp_i(1, 6); a.bcc("lo", "rip_ar_ok"); a.movs_i(1, 0)
    a.label("rip_ar_ok")
    a.strb_i(1, 4, OFF_RIPPLE_RR)
    a.lsls_i(0, 0, 3); a.adds_i8(0, OFF_RIPPLES); a.adds_r(3, 4, 0)
    a.movs_i(1, 1); a.strb_i(1, 3, 0)   # active = 1
    a.movs_i(1, 15); a.ands(1, 5); a.cmp_i(1, 14); a.bcc("lo", "rip_cx_ok"); a.subs_i8(1, 14)
    a.label("rip_cx_ok")
    a.strb_i(1, 3, 1)                   # cx = 0..13 (all 14 cols!)
    a.lsrs_i(5, 5, 4); a.movs_i(1, 7); a.ands(1, 5); a.cmp_i(1, 5); a.bcc("lo", "rip_cy_ok"); a.subs_i3(1, 1, 5)
    a.label("rip_cy_ok")
    a.strb_i(1, 3, 2)                   # cy = 0..4 (all 5 rows!)
    a.movs_i(1, 0); a.strb_i(1, 3, 3)   # rad_q2 = 0
    a.lsrs_i(5, 5, 4); a.movs_i(1, 63); a.ands(1, 5); a.strb_i(1, 3, 4)

    # 3. Advance active ripples (rad_q2 += 1 at 25 fps -> ultra-liquid smooth rings; deactivate if >= 64)
    a.label("rip_advance")
    a.movs_i(5, 0)
    a.label("rip_adv_l")
    a.lsls_i(0, 5, 3); a.adds_i8(0, OFF_RIPPLES); a.adds_r(3, 4, 0)
    a.ldrb_i(0, 3, 0)
    a.cmp_i(0, 0); a.bcc("eq", "rip_adv_n")
    a.ldrb_i(1, 3, 3)
    a.adds_i3(1, 1, 1)
    a.cmp_i(1, 64)
    a.bcc("lo", "rip_adv_st")
    a.movs_i(0, 0); a.strb_i(0, 3, 0)
    a.b("rip_adv_n")
    a.label("rip_adv_st")
    a.strb_i(1, 3, 3)
    a.label("rip_adv_n")
    a.adds_i3(5, 5, 1); a.cmp_i(5, 6); a.bcc("lt", "rip_adv_l")

    # 4. Render 5x14 pond with additive multi-wave interference!
    a.movs_i(5, 0)          # row = 0..4
    a.label("rip_rrow")
    a.str_sp(5, 8)
    a.movs_i(6, 0)          # col = 0..13
    a.label("rip_rcol")
    a.str_sp(6, 12)
    # Deep obsidian-ocean base color #040B1A
    a.ldr_lit(0, 0x001A0B04)
    a.str_sp(0, 4)

    # Accumulate all 6 ripples
    a.movs_i(7, 0)          # ripple slot 0..5
    a.label("rip_sl")
    a.lsls_i(0, 7, 3); a.adds_i8(0, OFF_RIPPLES); a.adds_r(5, 4, 0)  # r5 = &ripples[slot]
    a.ldrb_i(0, 5, 0)
    a.cmp_i(0, 0); a.bcc("eq", "rip_sl_n")
    # dist_q2 = |col - cx|*4 + |row - cy|*5
    a.ldr_sp(0, 12); a.ldrb_i(1, 5, 1); a.subs_r(0, 0, 1)
    a.bcc("ge", "rip_dx_p"); a.rsbs_0(0, 0)
    a.label("rip_dx_p")
    a.lsls_i(0, 0, 2)       # |dx| * 4
    a.ldr_sp(1, 8); a.ldrb_i(2, 5, 2); a.subs_r(1, 1, 2)
    a.bcc("ge", "rip_dy_p"); a.rsbs_0(1, 1)
    a.label("rip_dy_p")
    a.lsls_i(2, 1, 2); a.adds_r(1, 2, 1)  # |dy| * 5
    a.adds_r(0, 0, 1)       # dist_q2
    a.ldrb_i(2, 5, 3)       # rad_q2
    a.subs_r(0, 0, 2)
    a.bcc("ge", "rip_dd_p"); a.rsbs_0(0, 0)
    a.label("rip_dd_p")     # delta = |dist_q2 - rad_q2|
    a.cmp_i(0, 6)
    a.bcc("hs", "rip_sl_n")
    # ring amplitude = (6 - delta) * (68 - rad_q2) -> scaled into 0..255
    a.movs_i(1, 6); a.subs_r(1, 1, 0)   # 1..6
    a.movs_i(3, 68); a.subs_r(3, 3, 2)  # 4..68
    a.muls(1, 3)                        # 4..408
    a.lsrs_i(1, 1, 1)                   # 2..204 (boost slightly)
    a.adds_i8(1, 45)
    a.cmp_i(1, 255); a.bcc("ls", "rip_amp_ok"); a.movs_i(1, 255)
    a.label("rip_amp_ok")
    # Lookup vivid hue from PAL_RAINBOW64[(hue64 + (rad_q2>>2)) & 63]
    a.ldrb_i(0, 5, 4)
    a.lsrs_i(2, 2, 2)
    a.adds_r(0, 0, 2)
    a.movs_i(3, 63); a.ands(0, 3)
    a.lsls_i(0, 0, 2)
    a.ldr_lbl(3, "PAL_RAINBOW64")
    a.ldr_r(0, 3, 0)
    a.bl("rgb_scale")       # r0 = scaled wave RGB
    a.ldr_sp(1, 4)          # r1 = acc_rgb
    a.bl("rgb_add_sat")
    a.str_sp(0, 4)
    a.label("rip_sl_n")
    a.adds_i3(7, 7, 1); a.cmp_i(7, 6); a.bcc("lt", "rip_sl")

    # Write pixel
    a.ldr_sp(3, 4)          # rgb24
    a.ldr_sp(2, 8)          # row
    a.ldr_sp(1, 12)         # col
    a.ldr_sp(0, 0)          # ctx
    a.bl(FW_SET_PIXEL)
    a.ldr_sp(6, 12); a.adds_i3(6, 6, 1); a.cmp_i(6, 14); a.bcc("lt", "rip_rcol")
    a.ldr_sp(5, 8);  a.adds_i3(5, 5, 1); a.cmp_i(5, 5);  a.bcc("lt", "rip_rrow")

    a.label("rip_exit")
    a.add_sp(20)
    a.pop([4, 5, 6, 7], pc=True)

    a.flush_pool()

    # ==========================================================================
    # EFFECT 5 (type=26): NEON CYBERPUNK PLASMA WAVE + CROSSHAIR LASERS
    # ==========================================================================
    a.label("fx_cyber_plasma")
    a.push([4, 5, 6, 7], lr=True)
    a.sub_sp(12)            # [sp+0]=ctx, [sp+4]=t (32B aligned)
    a.str_sp(0, 0)
    a.ldr_lit(4, RGB_STATE)
    a.ldr_i(0, 4, OFF_TICK)
    a.movs_i(1, 1)
    a.ands(1, 0)
    a.cmp_i(1, 1)
    a.bcc("eq", "pla_go")
    a.b("pla_exit")
    a.label("pla_go")
    a.uxtb(0, 0)            # smooth 25 fps Synthwave tempo
    a.str_sp(0, 4)

    # Poll keys & decay row/col crosshair lasers every rendered frame (25 fps)
    a.ldr_sp(0, 0)
    a.bl("rgb_poll_keys")
    # Decay row lasers grid_a[0..4] (-=14) & col lasers grid_b[0..13] (-=16)
    a.movs_i(5, 0)
    a.label("pla_dr")
    a.mov_r(0, 5); a.adds_i8(0, OFF_GRID_A); a.ldrb_r(1, 4, 0)
    a.cmp_i(1, 14); a.bcc("hi", "pla_drs"); a.movs_i(1, 0); a.b("pla_drst")
    a.label("pla_drs"); a.subs_i8(1, 14)
    a.label("pla_drst"); a.strb_r(1, 4, 0)
    a.adds_i3(5, 5, 1); a.cmp_i(5, 5); a.bcc("lt", "pla_dr")
    a.movs_i(5, 0)
    a.label("pla_dc")
    a.mov_r(0, 5); a.adds_i8(0, OFF_GRID_B); a.ldrb_r(1, 4, 0)
    a.cmp_i(1, 16); a.bcc("hi", "pla_dcs"); a.movs_i(1, 0); a.b("pla_dcst")
    a.label("pla_dcs"); a.subs_i8(1, 16)
    a.label("pla_dcst"); a.strb_r(1, 4, 0)
    a.adds_i3(5, 5, 1); a.cmp_i(5, 14); a.bcc("lt", "pla_dc")
    # Trigger crosshair lasers on newly pressed keys!
    a.movs_i(5, 0)
    a.label("pla_kr")
    a.lsls_i(0, 5, 1); a.adds_r(0, 4, 0); a.ldrh_i(6, 0, OFF_NEW_KEYS)
    a.cmp_i(6, 0); a.bcc("eq", "pla_kr_n")
    a.movs_i(7, 0)
    a.label("pla_kc")
    a.movs_i(0, 1); a.lsls_r(0, 7); a.tst(6, 0); a.bcc("eq", "pla_kc_n")
    a.movs_i(2, 255)
    a.mov_r(0, 5); a.adds_i8(0, OFF_GRID_A); a.strb_r(2, 4, 0)  # row laser = 255
    a.mov_r(0, 7); a.adds_i8(0, OFF_GRID_B); a.strb_r(2, 4, 0)  # col laser = 255
    a.label("pla_kc_n")
    a.adds_i3(7, 7, 1); a.cmp_i(7, 14); a.bcc("lt", "pla_kc")
    a.label("pla_kr_n")
    a.adds_i3(5, 5, 1); a.cmp_i(5, 5); a.bcc("lt", "pla_kr")

    # Render Synthwave 2D Plasma + Crosshair Glow
    a.label("pla_render")
    a.ldr_lbl(7, "SIN256")
    a.movs_i(5, 0)
    a.label("pla_rrow")
    a.movs_i(6, 0)
    a.label("pla_rcol")
    a.ldr_sp(3, 4)          # t
    # p1 = SIN[(col*16 + t) & 255]
    a.lsls_i(0, 6, 4); a.adds_r(0, 0, 3); a.uxtb(0, 0); a.ldrb_r(0, 7, 0)
    # p2 = SIN[(row*36 - t) & 255]
    a.movs_i(1, 36); a.muls(1, 5); a.subs_r(1, 1, 3); a.uxtb(1, 1); a.ldrb_r(1, 7, 1)
    a.adds_r(0, 0, 1)
    # p3 = SIN[(col*12 - row*20 + (t>>1)) & 255]
    a.movs_i(1, 12); a.muls(1, 6); a.movs_i(2, 20); a.muls(2, 5); a.subs_r(1, 1, 2)
    a.lsrs_i(2, 3, 1); a.adds_r(1, 1, 2); a.uxtb(1, 1); a.ldrb_r(1, 7, 1)
    a.adds_r(0, 0, 1)
    # p4 = SIN[t]
    a.ldrb_r(1, 7, 3)
    a.adds_r(0, 0, 1)
    a.lsrs_i(0, 0, 4)       # 0..63
    a.lsls_i(0, 0, 2)
    a.ldr_lbl(1, "PAL_PLASMA")
    a.ldr_r(0, 1, 0)        # base plasma RGB
    # Crosshair laser beam = (row_laser >> 1) + (col_laser >> 1)
    a.mov_r(1, 5); a.adds_i8(1, OFF_GRID_A); a.ldrb_r(1, 4, 1); a.lsrs_i(1, 1, 1)
    a.mov_r(2, 6); a.adds_i8(2, OFF_GRID_B); a.ldrb_r(2, 4, 2); a.lsrs_i(2, 2, 1)
    a.adds_r(1, 1, 2)
    a.cmp_i(1, 0); a.bcc("eq", "pla_put")
    a.mov_r(2, 0)           # save base RGB? Wait: rgb_scale clobbers r0..r3 -> save in [sp+...]? Even faster: swap!
    # Laser color = #60F8FF scaled by r1, then add_sat to base!
    # Save base in r3? rgb_scale clobbers r3; let's compute laser via simple shifts inline!
    # laser_r = r1 >> 1, laser_g = r1, laser_b = r1 -> pack in r1 directly (ZERO extra calls!)
    a.lsrs_i(2, 1, 1)       # R
    a.lsls_i(3, 1, 8)       # G
    a.orrs(2, 3)
    a.lsls_i(3, 1, 16)      # B
    a.orrs(2, 3)
    a.mov_r(1, 2)
    a.bl("rgb_add_sat")
    a.label("pla_put")
    a.mov_r(3, 0); a.mov_r(2, 5); a.mov_r(1, 6); a.ldr_sp(0, 0)
    a.bl(FW_SET_PIXEL)
    a.adds_i3(6, 6, 1); a.cmp_i(6, 14); a.bcc("lt", "pla_rcol")
    a.adds_i3(5, 5, 1); a.cmp_i(5, 5);  a.bcc("lt", "pla_rrow")

    a.label("pla_exit")
    a.add_sp(12)
    a.pop([4, 5, 6, 7], pc=True)

    a.flush_pool()

    # ==========================================================================
    # EFFECT 6 (type=27): TYPING VELOCITY THERMAL HEATMAP + WPM ENERGY BAR
    # ==========================================================================
    a.label("fx_thermal_heatmap")
    a.push([4, 5, 6, 7], lr=True)
    a.sub_sp(12)            # [sp+0]=ctx (32B aligned)
    a.str_sp(0, 0)
    a.ldr_lit(4, RGB_STATE)
    a.ldr_i(0, 4, OFF_TICK)
    a.movs_i(1, 1)
    a.ands(1, 0)
    a.cmp_i(1, 1)
    a.bcc("eq", "thm_go")
    a.b("thm_exit")
    a.label("thm_go")

    a.ldr_sp(0, 0)
    a.bl("rgb_poll_keys")

    # 1. Smoothly cool all 70 keys (-= 1) and WPM energy (-= 1) at 25 fps
    a.ldrb_i(0, 4, OFF_WPM)
    a.cmp_i(0, 1); a.bcc("hi", "thm_ws"); a.movs_i(0, 0); a.b("thm_wst")
    a.label("thm_ws"); a.subs_i3(0, 0, 1)
    a.label("thm_wst"); a.strb_i(0, 4, OFF_WPM)

    a.movs_i(5, 0)
    a.label("thm_cool")
    a.mov_r(0, 5); a.adds_i8(0, OFF_GRID_A); a.ldrb_r(1, 4, 0)
    a.cmp_i(1, 1); a.bcc("hi", "thm_cs"); a.movs_i(1, 0); a.b("thm_cst")
    a.label("thm_cs"); a.subs_i3(1, 1, 1)
    a.label("thm_cst"); a.strb_r(1, 4, 0)
    a.adds_i3(5, 5, 1); a.cmp_i(5, 70); a.bcc("lt", "thm_cool")

    # 2. Inject heat on newly pressed keys (+ neighbors + WPM energy!)
    a.movs_i(5, 0)
    a.label("thm_kr")
    a.lsls_i(0, 5, 1); a.adds_r(0, 4, 0); a.ldrh_i(6, 0, OFF_NEW_KEYS)
    a.cmp_i(6, 0); a.bcc("eq", "thm_kr_n")
    a.movs_i(7, 0)
    a.label("thm_kc")
    a.movs_i(0, 1); a.lsls_r(0, 7); a.tst(6, 0); a.bcc("eq", "thm_kc_n")
    # Center = 255 white-hot
    a.movs_i(1, 14); a.muls(1, 5); a.adds_r(1, 1, 7); a.adds_i8(1, OFF_GRID_A)
    a.movs_i(2, 255); a.strb_r(2, 4, 1)
    # Warm left & right neighbors (+64 clamped to 210)
    a.cmp_i(7, 0); a.bcc("eq", "thm_nr")
    a.subs_i3(0, 1, 1); a.ldrb_r(2, 4, 0); a.adds_i8(2, 64)
    a.cmp_i(2, 210); a.bcc("ls", "thm_nl_s"); a.movs_i(2, 210)
    a.label("thm_nl_s"); a.strb_r(2, 4, 0)
    a.label("thm_nr")
    a.cmp_i(7, 13); a.bcc("eq", "thm_wpm")
    a.adds_i3(0, 1, 1); a.ldrb_r(2, 4, 0); a.adds_i8(2, 64)
    a.cmp_i(2, 210); a.bcc("ls", "thm_nr_s"); a.movs_i(2, 210)
    a.label("thm_nr_s"); a.strb_r(2, 4, 0)
    # Boost WPM energy (+32 clamped to 255)
    a.label("thm_wpm")
    a.ldrb_i(0, 4, OFF_WPM); a.adds_i8(0, 32)
    a.cmp_i(0, 255); a.bcc("ls", "thm_wpm_s"); a.movs_i(0, 255)
    a.label("thm_wpm_s"); a.strb_i(0, 4, OFF_WPM)
    a.label("thm_kc_n")
    a.adds_i3(7, 7, 1); a.cmp_i(7, 14); a.bcc("lt", "thm_kc")
    a.label("thm_kr_n")
    a.adds_i3(5, 5, 1); a.cmp_i(5, 5); a.bcc("lt", "thm_kr")

    # 3. Render FLIR Thermal Palette + Top-Row WPM Energy HUD + Ambient Idle Breathing
    a.ldr_lbl(7, "PAL_THERMAL")
    a.movs_i(5, 0)
    a.label("thm_rrow")
    a.movs_i(6, 0)
    a.label("thm_rcol")
    a.movs_i(0, 14); a.muls(0, 5); a.adds_r(0, 0, 6); a.adds_i8(0, OFF_GRID_A)
    a.ldrb_r(0, 4, 0)       # key temp 0..255
    # Subtle cool ambient pulse on idle keys (0..32) so keyboard glows sleek midnight indigo
    a.ldr_i(1, 4, OFF_TICK); a.lsrs_i(1, 1, 3); a.adds_r(1, 1, 6); a.lsls_i(1, 1, 2); a.uxtb(1, 1)
    a.ldr_lbl(2, "SIN256"); a.ldrb_r(1, 2, 1); a.lsrs_i(1, 1, 3)  # 0..31
    a.cmp_r(0, 1); a.bcc("hs", "thm_wpm_hud"); a.mov_r(0, 1)
    # Row 0, cols 1..10: WPM Energy Bar overlay
    a.label("thm_wpm_hud")
    a.cmp_i(5, 0); a.bcc("ne", "thm_pal")
    a.cmp_i(6, 1); a.bcc("lo", "thm_pal")
    a.cmp_i(6, 10); a.bcc("hi", "thm_pal")
    a.ldrb_i(1, 4, OFF_WPM)
    a.subs_i3(2, 6, 1)      # 0..9
    a.movs_i(3, 24); a.muls(2, 3)  # threshold 0..216
    a.cmp_r(1, 2); a.bcc("ls", "thm_pal")
    # Boost bar cell to lively orange-gold heat (100 + col*12)
    a.movs_i(2, 12); a.muls(2, 6); a.adds_i8(2, 88)
    a.cmp_r(0, 2); a.bcc("hs", "thm_pal"); a.mov_r(0, 2)
    a.label("thm_pal")
    a.lsrs_i(0, 0, 2); a.lsls_i(0, 0, 2)
    a.ldr_r(3, 7, 0)        # PAL_THERMAL[temp >> 2]
    a.mov_r(2, 5); a.mov_r(1, 6); a.ldr_sp(0, 0)
    a.bl(FW_SET_PIXEL)
    a.adds_i3(6, 6, 1); a.cmp_i(6, 14); a.bcc("lt", "thm_rcol")
    a.adds_i3(5, 5, 1); a.cmp_i(5, 5);  a.bcc("lt", "thm_rrow")

    a.label("thm_exit")
    a.add_sp(12)
    a.pop([4, 5, 6, 7], pc=True)

    a.flush_pool()

    # ==========================================================================
    # EFFECT 7 (type=8): 11-LAYER CYBER RADAR & LIVE LAYER HUD
    # Reads live active_layer @ 0x200026FA (0..10) -> unique color per layer,
    # sweeping radar wave, pure-white active layer indicator key on Row 0,
    # and reactive white keystroke sparkles!
    # ==========================================================================
    a.label("fx_layer_radar")
    a.push([4, 5, 6, 7], lr=True)
    a.sub_sp(12)            # [sp+0]=ctx, [sp+4]=layer_rgb, [sp+8]=active_layer (SP + 20 + 12 = 32B aligned!)
    a.str_sp(0, 0)
    a.ldr_lit(4, RGB_STATE)
    a.ldr_i(0, 4, OFF_TICK)
    a.movs_i(1, 1)
    a.ands(1, 0)
    a.cmp_i(1, 1)
    a.bcc("eq", "rad_go")
    a.b("rad_exit")
    a.label("rad_go")

    # Poll keys & decay sparkles every rendered frame (25 fps)
    a.ldr_sp(0, 0)
    a.bl("rgb_poll_keys")
    a.movs_i(5, 0)
    a.label("rad_dec")
    a.mov_r(0, 5); a.adds_i8(0, OFF_GRID_A); a.ldrb_r(1, 4, 0)
    a.cmp_i(1, 12); a.bcc("hi", "rad_ds"); a.movs_i(1, 0); a.b("rad_dst")
    a.label("rad_ds"); a.subs_i8(1, 12)
    a.label("rad_dst"); a.strb_r(1, 4, 0)
    a.adds_i3(5, 5, 1); a.cmp_i(5, 70); a.bcc("lt", "rad_dec")
    a.movs_i(5, 0)
    a.label("rad_kr")
    a.lsls_i(0, 5, 1); a.adds_r(0, 4, 0); a.ldrh_i(6, 0, OFF_NEW_KEYS)
    a.cmp_i(6, 0); a.bcc("eq", "rad_kr_n")
    a.movs_i(7, 0)
    a.label("rad_kc")
    a.movs_i(0, 1); a.lsls_r(0, 7); a.tst(6, 0); a.bcc("eq", "rad_kc_n")
    a.movs_i(1, 14); a.muls(1, 5); a.adds_r(1, 1, 7); a.adds_i8(1, OFF_GRID_A)
    a.movs_i(2, 255); a.strb_r(2, 4, 1)
    a.label("rad_kc_n")
    a.adds_i3(7, 7, 1); a.cmp_i(7, 14); a.bcc("lt", "rad_kc")
    a.label("rad_kr_n")
    a.adds_i3(5, 5, 1); a.cmp_i(5, 5); a.bcc("lt", "rad_kr")

    # Read live active_layer (0..10) and lookup signature LAYER_COLORS[active_layer]
    a.label("rad_prep")
    a.ldr_lit(0, FW_ACTIVE_LAYER)
    a.ldrb_i(0, 0, 0)
    a.cmp_i(0, 10); a.bcc("ls", "rad_l_ok"); a.movs_i(0, 0)
    a.label("rad_l_ok")
    a.str_sp(0, 8)          # save active_layer
    a.lsls_i(0, 0, 2)
    a.ldr_lbl(1, "LAYER_COLORS")
    a.ldr_r(0, 1, 0)
    a.str_sp(0, 4)          # save theme RGB

    a.ldr_lbl(7, "SIN256")
    a.movs_i(5, 0)          # row
    a.label("rad_rrow")
    a.movs_i(6, 0)          # col
    a.label("rad_rcol")
    # Global layer_ind_apply_post handles the Row-0 active-layer beacon uniformly across ALL effects!
    a.label("rad_wave")
    # Radar sweep brightness = 52 + (SIN256[(col*18 + row*8 - (tick>>1)) & 255] * 3 >> 2)
    a.movs_i(0, 18); a.muls(0, 6)
    a.lsls_i(1, 5, 3); a.adds_r(0, 0, 1)
    a.ldr_i(1, 4, OFF_TICK); a.lsrs_i(1, 1, 1); a.subs_r(0, 0, 1); a.uxtb(0, 0)
    a.ldrb_r(1, 7, 0)
    a.lsrs_i(2, 1, 1); a.lsrs_i(1, 1, 2); a.adds_r(1, 1, 2)  # 0..190
    a.adds_i8(1, 55)        # 55..245
    a.ldr_sp(0, 4)          # theme RGB
    a.bl("rgb_scale")
    # Add white keypress sparkle
    a.movs_i(1, 14); a.muls(1, 5); a.adds_r(1, 1, 6); a.adds_i8(1, OFF_GRID_A)
    a.ldrb_r(1, 4, 1)
    a.cmp_i(1, 0); a.bcc("eq", "rad_put")
    a.lsls_i(2, 1, 8); a.orrs(1, 2); a.lsls_i(2, 1, 8); a.orrs(1, 2)
    a.bl("rgb_add_sat")
    a.label("rad_put")
    a.mov_r(3, 0); a.mov_r(2, 5); a.mov_r(1, 6); a.ldr_sp(0, 0)
    a.bl(FW_SET_PIXEL)
    a.adds_i3(6, 6, 1); a.cmp_i(6, 14); a.bcc("lt", "rad_rcol")
    a.adds_i3(5, 5, 1); a.cmp_i(5, 5);  a.bcc("lt", "rad_rrow")

    a.label("rad_exit")
    a.add_sp(12)
    a.pop([4, 5, 6, 7], pc=True)

    a.flush_pool()

    # ==========================================================================
    # GLOBAL 11-LAYER HARDWARE INDICATOR OVERLAY (ALL EFFECTS: CUSTOM + STOCK!)
    # Layer 0 (TOP) -> Row 0, Col 0  (Esc)
    # Layer 1 (FN1) -> Row 0, Col 1  (1)
    # Layer 2 (FN2) -> Row 0, Col 2  (2)
    # ...
    # Layer 9 (FN8) -> Row 0, Col 9  (9)
    # Layer 10(FN9) -> Row 0, Col 10 (0)
    #
    # Wrapped around 0x00E2F8 via Hook 13 (@ 0x00E536):
    #   1. layer_ind_restore_pre(ctx)  -> restores prior pixel BEFORE effect runs (zero ghost/bleed!)
    #   2. bl 0x00E2F8                 -> runs active custom or stock effect
    #   3. layer_ind_apply_post(ctx)   -> saves pixel at (0, active_layer) & lights steady indicator
    #      (Pure White #FFFFFF on dark/colored effects; vivid LAYER_COLORS[L] if background is near-white!)
    # ==========================================================================
    a.label("patch_led_frame_wrapper")
    a.push([4], lr=True)
    a.mov_r(4, 0)
    # Hook 29 integration: if ANY overlay (BLE pairing, CapsLock, Battery, Gamepad, Low-Batt)
    # or RGB-OFF just exited, clear stale fb & reset HUD/tick for instant 0-frame repaint!
    a.ldr_lit(1, 0x20001438)    # SYS_PATCH_FLAGS
    a.ldrb_i(2, 1, 1)           # overlay_was_active
    a.cmp_i(2, 0)
    a.bcc("eq", "lfw_normal")
    a.movs_i(2, 0)
    a.strb_i(2, 1, 1)           # clear overlay_was_active
    a.bl("patch_clear_after_overlay")
    a.label("lfw_normal")
    a.mov_r(0, 4)
    a.bl("layer_ind_restore_pre")
    a.mov_r(0, 4)
    a.bl(0x00E2F8)
    a.mov_r(0, 4)
    a.bl("layer_ind_apply_post")
    a.pop([4], pc=True)

    a.label("layer_ind_restore_pre")
    a.push([4, 5], lr=False)
    a.ldr_lit(4, LAYER_IND_STATE)
    a.ldrb_i(1, 4, 0)           # valid?
    a.cmp_i(1, 0)
    a.bcc("eq", "ind_pre_done")
    # If ctx->effect_type != ctx->prev_type, invalidate without restoring onto upcoming reset
    a.mov_r(2, 0)
    a.adds_i8(2, 0xB6)
    a.ldrb_i(1, 2, 0)
    a.ldrb_i(3, 2, 1)
    a.cmp_r(1, 3)
    a.bcc("ne", "ind_pre_clr")
    # Compute Row-0 pixel ptr: fb + saved_col * 3
    a.ldrb_i(1, 4, 1)           # saved_col (0..10)
    a.cmp_i(1, 10)
    a.bcc("hi", "ind_pre_clr")
    a.ldr_i(2, 0, 4)            # ctx->fb
    a.lsls_i(3, 1, 1)
    a.adds_r(1, 3, 1)           # col * 3
    a.adds_r(2, 2, 1)           # p = fb + col*3
    # Only restore if pixel still equals our written indicator RGB (don't overwrite fresh frames!)
    a.ldrb_i(3, 2, 0); a.ldrb_i(5, 4, 5); a.cmp_r(3, 5); a.bcc("ne", "ind_pre_clr")
    a.ldrb_i(3, 2, 1); a.ldrb_i(5, 4, 6); a.cmp_r(3, 5); a.bcc("ne", "ind_pre_clr")
    a.ldrb_i(3, 2, 2); a.ldrb_i(5, 4, 7); a.cmp_r(3, 5); a.bcc("ne", "ind_pre_clr")
    # Restore original [R, G, B]
    a.ldrb_i(3, 4, 2); a.strb_i(3, 2, 0)
    a.ldrb_i(3, 4, 3); a.strb_i(3, 2, 1)
    a.ldrb_i(3, 4, 4); a.strb_i(3, 2, 2)
    a.label("ind_pre_clr")
    a.movs_i(1, 0)
    a.strb_i(1, 4, 0)           # valid = 0
    a.label("ind_pre_done")
    a.pop([4, 5], pc=False)
    a.bx_lr()

    a.label("layer_ind_apply_post")
    a.push([4, 5, 6], lr=True)  # 16 B = 8-byte SP aligned!
    a.mov_r(5, 0)               # r5 = ctx
    a.ldr_lit(4, LAYER_IND_STATE)
    a.ldr_lit(0, FW_ACTIVE_LAYER)
    a.ldrb_i(6, 0, 0)           # r6 = active_layer (0..10)
    a.cmp_i(6, 10)
    a.bcc("ls", "ind_l_ok")
    a.movs_i(6, 0)
    a.label("ind_l_ok")
    # Read underlying pixel at (row=0, col=r6)
    a.ldr_i(3, 5, 4)            # ctx->fb
    a.lsls_i(1, 6, 1)
    a.adds_r(1, 1, 6)           # col * 3
    a.adds_r(3, 3, 1)           # p = fb + col*3
    a.ldrb_i(0, 3, 0)           # R
    a.ldrb_i(1, 3, 1)           # G
    a.ldrb_i(2, 3, 2)           # B
    # Save original pixel & col
    a.strb_i(6, 4, 1)           # saved_col = active_layer
    a.strb_i(0, 4, 2)           # saved_R
    a.strb_i(1, 4, 3)           # saved_G
    a.strb_i(2, 4, 4)           # saved_B
    # Smart contrast: if R >= 190 && G >= 190 && B >= 190 (e.g., Static White), use vivid LAYER_COLORS[L]
    # Otherwise use pure crisp White #FFFFFF (always unmistakably bright on dark/colored effects!)
    a.cmp_i(0, 190); a.bcc("lo", "ind_use_white")
    a.cmp_i(1, 190); a.bcc("lo", "ind_use_white")
    a.cmp_i(2, 190); a.bcc("lo", "ind_use_white")
    # Near-white background -> use vivid contrast color
    a.cmp_i(6, 3)               # Layer 3 (TAP) in LAYER_COLORS is white -> use Crimson #FF1848
    a.bcc("ne", "ind_pal_col")
    a.ldr_lit(3, 0x004818FF)
    a.b("ind_write")
    a.label("ind_pal_col")
    a.lsls_i(0, 6, 2)
    a.ldr_lbl(1, "LAYER_COLORS")
    a.ldr_r(3, 1, 0)
    a.b("ind_write")
    a.label("ind_use_white")
    a.ldr_lit(3, 0x00FFFFFF)
    a.label("ind_write")
    # Record written indicator [R, G, B] and valid=1
    a.uxtb(0, 3); a.strb_i(0, 4, 5)
    a.lsrs_i(0, 3, 8); a.uxtb(0, 0); a.strb_i(0, 4, 6)
    a.lsrs_i(0, 3, 16); a.uxtb(0, 0); a.strb_i(0, 4, 7)
    a.movs_i(0, 1); a.strb_i(0, 4, 0)
    # Paint indicator pixel via FW_SET_PIXEL(ctx=r5, col=r6, row=0, rgb24=r3)
    a.mov_r(0, 5)
    a.mov_r(1, 6)
    a.movs_i(2, 0)
    a.bl(FW_SET_PIXEL)
    a.pop([4, 5, 6], pc=True)

    a.flush_pool()
