# OpenAnnePro2D — 11-Layer Firmware Mod, Global Layer LED HUD & Creative RGB Studio

[![Target MCU](https://img.shields.io/badge/MCU-Holtek%20HT32F52352%20(Cortex--M0%2B)-blue)](#architecture--memory-map)
[![USB ID](https://img.shields.io/badge/USB%20VID%3APID-3311%3Aa298-informational)](#quick-start-linux)
[![Base Firmware](https://img.shields.io/badge/Base%20FW-HEXCORE%203.08-success)](#firmware-binaries)
[![Emulator Tests](https://img.shields.io/badge/ARMv6--M%20Emu-26%2F26%20PASS-brightgreen)](#build--verify-from-source)

針對 **HEXCORE AnnePro 2D（USB `3311:a298`，HT32F52352 ARM Cortex-M0+）** 原廠 **3.08** 韌體進行底層 ARMv6-M 逆向與精準二進位修補，在**零犧牲任何原廠功能**的前提下，一次解鎖三大核心升級：

1. **11 層板載鍵位架構**（`TOP + FN1..FN9` 共 10 個完整可編輯功能層 + 1 個獨立 `TAP` 層），原生支援 **瞬時切層 `MO(0..10)`** 與 **單按鎖定 `TG(0..10)`**、全 11 層跨層防卡鍵、SPI Flash 斷電記憶，並無縫相容升級舊有 Layers 0–4 設定。
2. **全域硬體 11 層頂排常亮指示（Global Row-0 Layer HUD）**：無論切換至**哪一套燈效**（所有創意燈效、純白靜態、極簡純層級燈、或原廠動態燈效），頂排按鍵皆即時常亮顯示目前所在層數（**Layer 0=`Esc`、Layer 1=`1`、Layer 2=`2` … Layer 9=`9`、Layer 10=`0`**），具備智慧高對比反色與 0-frame 延遲零殘影復原機制。
3. **7 套全新 ARMv6-M 即時運算／按鍵互動創意 RGB 燈效 + 極簡純層級燈**：自動取代原廠 6 組重複純色靜態燈（紅／黃／綠／青／藍／紫），保留純淨靜態白光與精選原廠動態燈效，並附帶**零依賴純 Python 互動式網頁改鍵與燈效模擬器 (`ap2d_studio.py`)** 與安全 IAP 燒錄器。

![ARMv6-M Emulated RGB Effects and Global 11-Layer Row-0 Indicator](docs/rgb_effects_contact_sheet.png)
> 上圖直接執行改造後韌體機器碼（讀取 HT32F52352 `0x20000530` 5×14 RGB Framebuffer）所擷取之 9 列 × 4 欄預覽：由左至右依序切換 **`Layer 0 (Esc)` → `Layer 1 (1)` → `Layer 4 (4)` → `Layer 10 (0)`**。

---

## Features / 核心功能亮點

### 1. 11 Onboard Layers (`TOP + FN1..FN9 + TAP`)
| Layer | Name | Momentary Keycode (`MO`) | Toggle Lock Keycode (`TG`) | Row-0 Indicator Key |
| :---: | :--- | :---: | :---: | :---: |
| **0** | `TOP` (Base) | `0xA0C0` | `0xA0D0` | **`Esc`** (`col 0`) |
| **1** | `FN1` | `0xA0C1` | `0xA0D1` | **`1`** (`col 1`) |
| **2** | `FN2` | `0xA0C2` | `0xA0D2` | **`2`** (`col 2`) |
| **3** | `TAP` (Dedicated Tap) | — | — | **`3`** (`col 3`) |
| **4** | `FN3` | `0xA0C4` | `0xA0D4` | **`4`** (`col 4`) |
| **5** | `FN4` | `0xA0C5` | `0xA0D5` | **`5`** (`col 5`) |
| **6** | `FN5` | `0xA0C6` | `0xA0D6` | **`6`** (`col 6`) |
| **7** | `FN6` | `0xA0C7` | `0xA0D7` | **`7`** (`col 7`) |
| **8** | `FN7` | `0xA0C8` | `0xA0D8` | **`8`** (`col 8`) |
| **9** | `FN8` | `0xA0C9` | `0xA0D9` | **`9`** (`col 9`) |
| **10** | `FN9` | `0xA0CA` | `0xA0DA` | **`0`** (`col 10`) |

- **100% 原廠功能保留**：USB 1000Hz NKRO、BLE 5.0 4 裝置連線、RGB 開關 (`FN2+0`) 與亮度調節 (`FN2+-/=`)、電量指示 (`FN2+8`)、CapsLock 指示燈、IMU 手把模式 (`0xA002`)、TAP 層、Magic FN、巨集 Macro (Layers 0–6)、USB 休眠修復。
- **反卡鍵升級**：`pressed_keys_bitmask` 同步擴充為 11 層（`110 B`），鬆開任何 `MO(FN1..FN9)` 時自動乾淨釋放所有按住中的高層按鍵。

### 2. Global Row-0 11-Layer Hardware Indicator (Hook 13 @ `0x00E536`)
- **全燈效常駐運作**：包裝 `led_frame_tick (0x00E488)` 唯一呼叫點 `0x00E536`（位於所有系統提示燈之後），對全部創意燈效與原廠燈效一致生效。
- **智慧高對比反色**：
  - 暗色／彩色背景 → 常亮 **純白 `#FFFFFF`**。
  - 近白色背景（`R,G,B >= 190`，如「純淨靜態白光」）→ 自動切換各層專屬高對比霓虹色（`L0` 電光青 `#00D2FF`、`L1` 琥珀金 `#FFB400`、`L2` 翡翠綠 `#00FF6E`、`L3` 鮮紅 `#FF1848`、`L4` 緋紅 `#FF1E50`、`L5` 皇家紫 `#A537FF`、`L6` 洋紅 `#FF00C3`、`L7` 鈷藍 `#2878FF`、`L8` 萊姆綠 `#9BFF00`、`L9` 熔岩橘 `#FF5F00`、`L10` 冰川青綠 `#00FFD7`）。
- **零殘影／不污染淡出效果**：渲染前自動檢查並還原前幀覆寫之原始 RGB（`layer_ind_restore_pre`），跳幀切層一樣 0-frame 即時更新且不干擾 `FN2+0` 關燈、電量顯示與藍牙配對燈。

### 3. 7 Brand-New Creative Procedural / Key-Reactive RGB Effects
| Row | Effect ID | Replaces Stock Solid | Name | Description |
| :-: | :-: | :--- | :--- | :--- |
| 1 | `20` | Solid Red (`#FF0000`) | **Cyberpunk Matrix Rain**（駭客任務數位雨） | 14 欄獨立速度數位雨瀑布 + 按鍵觸發電光青紫故障脈衝 |
| 2 | `22` | Solid Yellow (`#FFFF00`) | **Volcanic Hearth Fire**（真實熱力學火山火焰） | 5×14 2D 熱力擴散火焰模擬 + 按鍵引爆白熱火星向上竄燒 |
| 3 | `24` | Solid Green (`#00FF00`) | **Aurora Borealis**（北極光流動幕簾） | 翡翠綠／冰川青／極光紫 2D 正弦干涉極光波 + 冰白流星閃爍 |
| 4 | `25` | Solid Cyan (`#00FFFF`) | **Quantum Pond Ripples**（量子水波漣漪干涉） | 深海曜石底色 + 最多 6 道加法光學干涉圓形水波 + 待機自動雨滴 |
| 5 | `26` | Solid Blue (`#0000FF`) | **Neon Cyberpunk Plasma**（賽博龐克電漿 + 雷射準星） | 80s Synthwave 雙波干涉電漿 + 敲擊即時發射整列／整欄十字霓虹雷射 |
| 6 | `27` | Solid Purple (`#FF00FF`) | **Thermal Typing Heatmap**（打字熱力圖 + WPM 能量條） | FLIR 紅外線按鍵溫度記憶（白熱→橘紅→深藍冷卻）+ 頂排即時打字速度能量條 |
| 7 | `8` | Bonus Free Slot | **11-Layer Cyber Radar**（11 層即時雷達 HUD） | 全鍵盤隨目前啟用層切換 11 色專屬雷達掃描波 + 按鍵星芒 |
| 8 | `1` (`#000000`) | New Minimal Preset | **Layer Beacon Only**（極簡純層級燈） | 60 顆按鍵全暗，只純白常亮目前所在層級鍵（`Esc / 1..9 / 0`） |
| 9 | `1` (`#FFFFFF`) | Preserved Stock White | **Clean Static White**（純淨靜態白光） | 純白實用背光 + 頂排智慧高對比彩色層級常亮提示 |

> **雙重無縫升級**：刷入韌體後即使不重寫燈效清單，原本 6 組純色（紅黃綠青藍紫）也會自動升級為前 6 套創意燈效；執行 `python3 ap2d_studio.py install-lights` 可將全部 **15 組精選清單**（含 11 層雷達與極簡純層級燈）寫入 SPI Flash `0x10000`，直接按鍵盤 `FN2 + 9` 循環切換。

---

## Quick Start (Linux)

本工具 (`ap2d_studio.py`) 僅使用 **Python 3 標準函式庫（零第三方相依）**，直接透過 Linux `/dev/hidraw*` 與鍵盤 Liana USB HID 協定通訊。

### 1. 下載本專案並設定 udev 權限（僅需執行一次）
```bash
git clone https://github.com/TWcamel/OpenAnnePro2D.git
cd OpenAnnePro2D

sudo cp 70-annepro2d.rules /etc/udev/rules.d/70-annepro2d.rules
sudo udevadm control --reload-rules && sudo udevadm trigger
# 完成後重新插拔鍵盤 USB（請將鍵盤背面無線／藍牙開關切至 OFF）
```

### 2. 偵測鍵盤並備份原有鍵位
```bash
python3 ap2d_studio.py info
python3 ap2d_studio.py backup-keymap -n 4 -o my_stock_keymap_backup.json
```

### 3. 燒錄整合韌體 & 安裝 15 組創意燈效清單
```bash
# 燒錄「11 層 + 全域層級常亮指示 + 7 套創意 RGB 燈效」韌體
python3 ap2d_studio.py flash

# 寫入 15 組精選板載燈效（移除 6 組重複單色，加入 11 層雷達與極簡純層級燈）
python3 ap2d_studio.py install-lights
```

### 4. 開啟視覺化 11 層改鍵與 RGB 燈效模擬器（Web Studio）
```bash
python3 ap2d_studio.py gui
# 瀏覽器自動開啟 http://127.0.0.1:8765/
# 支援：即時互動 61 鍵 RGB 模擬、Active Layer HUD (Esc..0) 層級預覽、鍵盤即時預覽、11 層改鍵讀寫與 JSON 匯出入
```

### 5. 隨時一鍵還原官方原廠 3.08 韌體
IAP Bootloader 區域（`0x0000–0x3DFF`）**絕不更動**，且燒錄前程式會主動驗證 Bootloader 回報之 `start_addr == 0x4000`。若需還原原廠：
```bash
# 藍牙開關切 OFF → 按住 Esc 重新插上 USB 進入 IAP 模式 → 執行：
python3 ap2d_studio.py flash --stock
```

---

## Architecture & Memory Map

Target Hardware: **Holtek HT32F52352** (ARMv6-M Cortex-M0+, 128 KB Internal Flash `0x00000000–0x0001FFFF`, 16 KB SRAM `0x20000000–0x20003FFF`) + External **W25X20CL** 256 KB SPI NOR Flash.

| Memory Region | Address Range | Size | Purpose |
| :--- | :--- | :---: | :--- |
| **IAP Bootloader** | `0x00000000 – 0x00003DFF` | 15.5 KB | **Untouched** (hardware recovery always available via holding `Esc`) |
| **Stock 3.08 App** | `0x00004000 – 0x00013A73` | 64,116 B | Only **118 bytes** surgically patched across 13 hooks |
| **Patch Code Cave** | `0x00014000 – 0x000152F7` | 4,856 B | 11-layer handlers + 7 RGB engines + LUTs + Hook 13 Global Layer HUD (>44 KB Flash still free) |
| **Relocated `keymap_ram`** | `0x20003A18 – 0x20003F55` | 1,342 B | 11 layers × 61 keys × 2 B (166 B buffer before IAP magic @ `0x20003FFC`) |
| **11-Layer `pressed_mask`** | `0x200012A8 – 0x20001315` | 110 B | Relocated into freed old keymap `.bss` |
| **`RGB_STATE`** | `0x20001318 – 0x2000142F` | 280 B | Persistent physics state for creative RGB engines |
| **`LAYER_IND_STATE`** | `0x20001430 – 0x20001437` | 8 B | Global Row-0 overlay save/restore state (212 B `.bss` still spare) |
| **SPI Flash Sector 2** | `0x002000 – 0x002AFF` | 2,816 B | 11 layers × 256 B/slot (`122 B keymap + 2 B XOR 0x55AA checksum`) |
| **SPI Flash Lights** | `0x010000 – 0x010FFF` | 4 KB | Curated 15-effect lighting playlist (`190 B` payload via `cmd=0x20/0x02`) |

- **RTOS Stack Safety**：Animate 執行緒擁有 `288 B` 堆疊，經 ARMv6-M 模擬器實測包含 Hook 13 全域層級疊加在內，峰值堆疊僅 **`116 B`**（< 41% 上限）。

---

## Build & Verify from Source

所有修補與驗證皆為 100% 決定性（Deterministic），可隨時從頭重新組譯並執行內建 ARMv6-M CPU 模擬器（26 項完整測試）：

```bash
# 1. 從原廠 3.08 決定性重建整合韌體（應產生完全相同之 SHA-256）
python3 patch_ap2d_11layers.py

# 2. 執行 26 項 ARMv6-M 實體機器碼模擬、Liana 封包往返與燈效／層級指示測試
python3 verify_patch_emu.py
```

### Firmware Binaries
| File | Size | SHA-256 |
| :--- | :---: | :--- |
| `firmware/stock/annepro2_discovery_KEY_APP.bin` (Stock 3.08) | `64,116 B` | `ab7a91fe4150b18face32df40cb122b8fa95e4821ebeac63927b60ca6f69f7c1` |
| `annepro2_discovery_KEY_APP_3.08_11layers.bin` (Patched 11-Layer + HUD + RGB) | `70,392 B` | `4d62024a14392d95f58ee5c01ce90b485e5d9f122d4298fab7b7e9f6db646c22` |

---

## Repository Contents

- [`ap2d_studio.py`](ap2d_studio.py) — CLI + 視覺化 Web Configurator（11 層改鍵、60fps 燈效與層級指示模擬、鍵盤即時預覽、安全 IAP 燒錄）
- [`patch_ap2d_11layers.py`](patch_ap2d_11layers.py) — 決定性二進位整合修補器（13 個 ARMv6-M Hook）
- [`rgb_effects_asm.py`](rgb_effects_asm.py) — 7 套創意燈效 + Hook 13 全域層級常亮指示 ARMv6-M Thumb 組合語言與色盤
- [`verify_patch_emu.py`](verify_patch_emu.py) — ARMv6-M Cortex-M0+ CPU 模擬器與 26 項自動化驗證套件
- [`thumb_disasm.py`](thumb_disasm.py) — 輕量級 ARMv6-M Thumb 反組譯器
- [`70-annepro2d.rules`](70-annepro2d.rules) — Linux `/dev/hidraw*` udev 規則
- [`annepro2_discovery_KEY_APP_3.08_11layers.bin`](annepro2_discovery_KEY_APP_3.08_11layers.bin) — 預編譯並通過 26/26 驗證之整合韌體
- [`firmware/stock/annepro2_discovery_KEY_APP.bin`](firmware/stock/annepro2_discovery_KEY_APP.bin) — 官方 3.08 原廠參考／還原韌體
- [`docs/rgb_effects_contact_sheet.png`](docs/rgb_effects_contact_sheet.png) — 實體機器碼模擬擷取之 9 列燈效與全域層級常亮指示對照圖

---

## Disclaimer

本專案為個人硬體逆向與開源研究工具，與 HEXCORE / ObinsLab 無任何關聯。刷寫自訂韌體前請務必確認設備為 **HEXCORE AnnePro 2D (`3311:a298`)**（非舊版 Anne Pro 2 `04d9:8008`），並建議先執行 `backup-keymap` 備份原鍵位。本改造不觸碰 IAP Bootloader，任何情況下皆可透過按住 `Esc` 插入 USB 還原官方 3.08 韌體。
