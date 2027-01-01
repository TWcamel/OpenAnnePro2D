# OpenAnnePro2D — 11-Layer Firmware Mod, Global Layer LED HUD, Creative RGB & Full USB/BLE Stability Fixes

[![Target MCU](https://img.shields.io/badge/MCU-Holtek%20HT32F52352%20(Cortex--M0%2B)-blue)](#architecture--memory-map)
[![USB ID](https://img.shields.io/badge/USB%20VID%3APID-3311%3Aa298-informational)](#quick-start-linux)
[![Base Firmware](https://img.shields.io/badge/Base%20FW-HEXCORE%203.08-success)](#firmware-binaries)
[![Emulator Tests](https://img.shields.io/badge/ARMv6--M%20Emu-39%2F39%20PASS-brightgreen)](#build--verify-from-source)

針對 **HEXCORE AnnePro 2D（USB `3311:a298`，HT32F52352 ARM Cortex-M0+）** 原廠 **3.08** 韌體進行全系統 ARMv6-M 逆向與精準二進位修補，在**零犧牲任何原廠功能**的前提下，完成**四大核心升級與全棧（USB + BLE 5.0 + RTOS + SPI0）穩定性與效率重構**：

1. **原廠 3.08 全棧（USB + BLE 5.0 + RTOS）13 項底層缺陷與效能瓶頸徹底修復（v3 穩定版）**：完整審計 64 KB 原廠機器碼、12 個 RTOS 執行緒、全部中斷向量與 70 處硬體輪詢迴圈，根除 **Linux 有線模式 `FN2+8` 電量顯示卡死**、**有線模式隨機整機凍結（USB EP2/EP4/EP5 無限自旋死鎖）**、**藍芽 BLE `FN2+1..4` 配對／切機堆疊垃圾損毀封包**、**藍芽 `Thread Uart` Priority-5 100% CPU 忙等（以事件驅動消除 ~2,630× 浪費週期）**、**BLE／協定環形緩衝區多執行緒與中斷競態及滿載 off-by-one 靜默丟包**、**共用 Liana TX 緩衝區 `0x20002374` 搶佔覆寫**、**5 個 RTOS 執行緒堆疊溢位**、**SPI0 PDMA 匯流排競態**、**全 5 種系統提示燈（含藍芽配對／CapsLock／電量／手把）退出殘影**、**`TG→TG` 跨層卡鍵**，並將全部創意 RGB 升級至 **25 fps（平均 CPU < 0.8%）**。
2. **11 層板載鍵位架構**（`TOP + FN1..FN9` 共 10 個完整可編輯功能層 + 1 個獨立 `TAP` 層），原生支援 **瞬時切層 `MO(0..10)`** 與 **單按鎖定 `TG(0..10)`**、全 11 層跨層防卡鍵、SPI Flash 斷電記憶，USB 與 BLE 皆完整支援。
3. **全域硬體 11 層頂排常亮指示（Global Row-0 Layer HUD）**：無論切換至**哪一套燈效**（所有創意燈效、純白靜態、極簡純層級燈、或原廠動態燈效），頂排按鍵皆即時常亮顯示目前所在層數（**Layer 0=`Esc`、Layer 1=`1`、Layer 2=`2` … Layer 9=`9`、Layer 10=`0`**），具備智慧高對比反色與 0-frame 延遲零殘影復原機制。
4. **7 套全新 ARMv6-M 即時運算／按鍵互動創意 RGB 燈效 + 極簡純層級燈**：自動取代原廠 6 組重複純色靜態燈（紅／黃／綠／青／藍／紫），保留純淨靜態白光與精選原廠動態燈效，並附帶**零依賴純 Python 互動式網頁改鍵與燈效模擬器 (`ap2d_studio.py`)** 與安全 IAP 燒錄器。

![ARMv6-M Emulated RGB Effects and Global 11-Layer Row-0 Indicator](docs/rgb_effects_contact_sheet.png)
> 上圖直接執行改造後韌體機器碼（讀取 HT32F52352 `0x20000530` 5×14 RGB Framebuffer）所擷取之 9 列 × 4 欄預覽：由左至右依序切換 **`Layer 0 (Esc)` → `Layer 1 (1)` → `Layer 4 (4)` → `Layer 10 (0)`**。

---

## Full-Stack Stability, BLE 5.0 & Efficiency Fixes (First-Principles Audit)

針對原廠 3.08 韌體全盤逆向與 ARMv6-M 實體機器碼驗證所發現並徹底修復的 **13 項底層硬體／藍芽／並發／效能缺陷**：

| # | 子系統 | 現象 / 缺陷（原廠 3.08 機器碼實證） | 底層修復方案與實測效益 |
| :-: | :--- | :--- | :--- |
| **1** | **USB 有線** | `usb_ep2_tx (0x00944C)` 無逾時自旋死等 EP2 IN；Linux 無 `/dev/hidraw*` 讀取時，第 2 筆狀態封包在 **Priority 9 永久死鎖整顆 MCU**（鍵盤當機、LED 凍結須拔線）。 | **Hook 14 (`0x00944C`)**：30 ms 讓出式逾時 + 自癒旗標 (`0x20001438`)，無讀者時 **0 ms 快速丟棄 (`∞×`)**；開啟 `ap2d_studio.py` 瞬間自動恢復全速 I/O。 |
| **2** | **電量顯示** | 插線按第 2 次 `FN2+8` 時 `0x00A8B8` 呼叫 `0x00BDC2 → 0x009436` 在 Prio 9 死鎖，綠色電量條永遠關不掉。 | **Hooks 21a/21b (`0x00A8B8`, `0x00E4F2`)**：直接安全更新電量並以 `0x00BDA6(1)` 即時開／關（移除無效 EP2 封包），手動關閉與 5 秒自動期滿皆 0-frame 切回現行燈效。 |
| **3** | **USB 休眠** | EP4 多媒體 (`0x0092C4`, `0x009332`) 與 EP5 手把 (`0x00939A`) 無逾時自旋且缺少 USB `CONFIGURED`/`SUSPENDED` 狀態檢查。 | **Hooks 15–17**：統一接入 `patch_usb_ep_wait_bounded`，補齊 `SUSPENDED` 遠端喚醒 (`0x00C9EC`) 與 20 ms 讓出式逾時。 |
| **4** | **藍芽 BLE 5.0** | `0x007DF4`（`FN2+1..4` 藍芽切機／長按配對）未歸零 28 B 堆疊 Liana 封包，直接讀取未初始化 `[r4+8]` bit 7，隨機把配對／切機指令損毀成 `0xC0`（BLE SoC 靜默丟棄）及 LED 閃燈損毀成 `0xA0`。 | **Hook 26 (`0x007E02`)**：建立封包前以 `0x00642C(r4, 28, 0)` 完整歸零，100% 消除藍芽切機與配對失靈。 |
| **5** | **藍芽 UART 效能** | `Thread Uart (0x00CE82)` 在 Priority 5 以 `while (uart1_tx_busy)` 100% CPU 忙等 115,200 baud PDMA 傳輸（每筆 24 B 連發封包浪費 **~100,000 週期**並餓死 KeyMatrix/RGB/GamePad），且 `0x00CEA2` 缺少封包長度上限檢查（>240 B 會溢位覆寫緩衝區標頭）。 | **Hooks 27a–27d (`0x00CE08/82/A2/B4`)**：PDMA CH3 ISR 設定專屬事件位元 `0x08`，`Thread Uart` 改為 0% CPU 事件休眠（僅 **28 指令 / ~38 週期 → 減少 ~2,630× 浪費週期**、DMA 結束 <5 µs 即時喚醒、零額外延遲）＋強制 `1 <= len <= 240` 邊界檢查。 |
| **6** | **BLE / 協定佇列** | `ringbuf_push/pop (0x00DC20/0x00DC9A)` 同時被 Prio 9/5/4/2 與 USART0/USART1(BLE)/USB ISR 呼叫卻**完全無臨界區保護**；且容量檢查 off-by-one（塞滿 `cap` 使 `wr==rd` 靜默丟失整塊 256 B）；每次操作呼叫 ~100 週期軟體除法 `0x0085E8`。 | **Hooks 28a–28d (`0x00DBEC/DD1A/DC20/DC9A`)**：加入 ISR 安全 `PRIMASK` 原子保存／還原、修正 `cap-1` 防靜默清空、完全移除軟體除法（`used/avail` **3.1–4.2× 加速**，`push/pop` **1.6–2.0× 加速**）。 |
| **7** | **多執行緒 Liana TX** | `0x009F96` 與 `0x00A106` 共用單一全域 256 B 緩衝區 `0x20002374` 無鎖保護，Prio 9 搶佔 Prio 5 時會於傳輸中途覆寫 USB/BLE 多幀封包。 | **Hooks 30a–30d (`0x009FA0/A0AE/A10E/A13E`)**：以 `PRIMASK` 原子鎖 + 有界讓出等待保護 `0x20002374`，無優先權反轉、無死鎖、零封包互踩。 |
| **8** | **全 5 種提示燈退出** | 藍芽配對閃燈 (`+0x20`)、CapsLock (`+0x08`)、電量 (`+0x14`)、手把 (`+0x1C`)、低電量 (`+0x27`) 或關燈喚醒退出時未清除殘留像素與 HUD 快取。 | **Hook 29 (`0x00E48C`) + Hook 13**：統一追蹤全部 5 種覆蓋層與關燈狀態，退出瞬間 0-frame 清空重繪現行燈效與頂排層級燈。 |
| **9** | **RTOS 堆疊安全** | 全晶片 12 個執行緒靜態審計發現 3 個實質溢位（`Keyboard 380/256 B` 緊鄰 Keil `malloc`、`Protocl 384/256 B`、`Tap 364/256 B`）、1 個 0 B 餘裕（`Misc 256/256 B` 緊貼 `usb_mode`）、1 個僅 16 B 餘裕（`Animate 272/288 B`）。 | **Hooks 18–20, 24–25**：全 5 執行緒重定位擴容（`Keyboard 448 B` · `Protocl 448 B` · `Tap 416 B` · `Animate 384 B` · `Misc 320 B`），保留 `536 B` 純 MSP 中斷堆疊，全晶片 12 執行緒皆具 ≥52–112 B 數學證明餘裕。 |
| **10** | **LED 狀態封包** | `0x00EFC5` 未歸零 28 B 堆疊封包，洩漏垃圾 `sent_offset`。 | **Hook 22 (`0x00F032`)**：呼叫 `0x00642C(r5, 28, 0)` 完整歸零。 |
| **11** | **SPI0 匯流排競態** | Prio 9 亮度命令 `0x01228E` 未等 Prio 3 燈效 PDMA CH1 完成即拉低 CS `0x31`。 | **Hook 23 (`0x01229A`)**：拉低 CS 前等待 `TXDMAE==0 && SR.BUSY==0`。 |
| **12** | **跨層防卡鍵** | `TG(La) → TG(Lb)` 直接切層放鍵時 Site B (`0x00663A`) 跳過釋放舊層按鍵。 | **Site B 升級 (`0x00663A`)**：每次 key-up 掃描 11 層遮罩並避開 `layer == active_layer` 重複釋放。 |
| **13** | **RGB 效能與幀率** | 實測 `SysTick = 100 Hz`、`Thread Animiate Driver = 50 Hz`，原分頻僅 6.25 fps 且首幀延遲。 | 全部 7 套創意燈效升級為奇數 tick **順滑 25 fps**（首幀 0 延遲，單幀僅 `59–158 µs`，48 MHz CPU 平均佔用 **0.29%–0.79%**）。 |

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

- **100% 原廠功能保留**：USB 1000Hz NKRO、BLE 5.0 4 裝置連線與配對 (`FN2+1..4`)、RGB 開關 (`FN2+0`) 與亮度調節 (`FN2+-/=`)、電量指示 (`FN2+8`)、CapsLock 指示燈、IMU 手把模式 (`0xA002`)、TAP 層、Magic FN、巨集 Macro (Layers 0–6)、USB/BLE 休眠喚醒。

### 2. Global Row-0 11-Layer Hardware Indicator (Hook 13 @ `0x00E536`)
- **全燈效常駐運作**：包裝 `led_frame_tick (0x00E488)` 唯一呼叫點 `0x00E536`（位於所有系統提示燈之後），對全部創意燈效與原廠燈效一致生效。
- **智慧高對比反色**：暗／彩色背景常亮 **純白 `#FFFFFF`**；近白色背景（`R,G,B >= 190`）自動切換各層專屬高對比霓虹色。
- **零殘影**：渲染前自動還原前幀像素，搭配 Hook 29 讓所有系統覆蓋層退出後皆 0-frame 即時重繪。

### 3. 7 Brand-New Creative Procedural / Key-Reactive RGB Effects (25 fps)
| Row | Effect ID | Replaces Stock Solid | Name | CPU @ 48 MHz (50 Hz avg) |
| :-: | :-: | :--- | :--- | :---: |
| 1 | `20` | Solid Red (`#FF0000`) | **Cyberpunk Matrix Rain**（駭客任務數位雨） | `67.2 µs` (`0.34%`) |
| 2 | `22` | Solid Yellow (`#FFFF00`) | **Volcanic Hearth Fire**（真實熱力學火山火焰） | `84.4 µs` (`0.42%`) |
| 3 | `24` | Solid Green (`#00FF00`) | **Aurora Borealis**（北極光流動幕簾） | `72.4 µs` (`0.36%`) |
| 4 | `25` | Solid Cyan (`#00FFFF`) | **Quantum Pond Ripples**（量子水波漣漪干涉） | `158.6 µs` (`0.79%`) |
| 5 | `26` | Solid Blue (`#0000FF`) | **Neon Cyberpunk Plasma**（賽博龐克電漿 + 雷射準星） | `67.7 µs` (`0.34%`) |
| 6 | `27` | Solid Purple (`#FF00FF`) | **Thermal Typing Heatmap**（打字熱力圖 + WPM 能量條） | `59.0 µs` (`0.29%`) |
| 7 | `8` | Bonus Free Slot | **11-Layer Cyber Radar**（11 層即時雷達 HUD） | `79.1 µs` (`0.40%`) |
| 8 | `1` (`#000000`) | New Minimal Preset | **Layer Beacon Only**（極簡純層級燈） | `7.6 µs` (`0.04%`) |
| 9 | `1` (`#FFFFFF`) | Preserved Stock White | **Clean Static White**（純淨靜態白光） | `7.6 µs` (`0.04%`) |

---

## Quick Start (Linux)

本工具 (`ap2d_studio.py`) 僅使用 **Python 3 標準函式庫（零第三方相依）**，直接透過 Linux `/dev/hidraw*` 與鍵盤 Liana USB HID 協定通訊。

```bash
git clone https://github.com/TWcamel/OpenAnnePro2D.git
cd OpenAnnePro2D

# 1. 設定 udev 權限（僅需執行一次，完成後重插 USB，背面藍牙開關切 OFF）
sudo cp 70-annepro2d.rules /etc/udev/rules.d/70-annepro2d.rules
sudo udevadm control --reload-rules && sudo udevadm trigger

# 2. 偵測鍵盤、備份鍵位、燒錄 v3 穩定整合韌體 & 安裝 15 組燈效
python3 ap2d_studio.py info
python3 ap2d_studio.py backup-keymap -n 11 -o my_keymap_backup.json
python3 ap2d_studio.py flash
python3 ap2d_studio.py install-lights

# 3. 開啟視覺化 11 層改鍵與 RGB 燈效模擬器（http://127.0.0.1:8765/）
python3 ap2d_studio.py gui
```

**隨時一鍵還原原廠 3.08**（IAP Bootloader `0x0000–0x3DFF` 絕不更動）：藍牙開關切 OFF → 按住 `Esc` 重插 USB → `python3 ap2d_studio.py flash --stock`。

---

## Architecture & Memory Map

Target Hardware: **Holtek HT32F52352** (ARMv6-M Cortex-M0+, 128 KB Internal Flash `0x00000000–0x0001FFFF`, 16 KB SRAM `0x20000000–0x20003FFF`) + External **W25X20CL** 256 KB SPI NOR Flash.

| Memory Region | Address Range | Size | Purpose |
| :--- | :--- | :---: | :--- |
| **IAP Bootloader** | `0x00000000 – 0x00003DFF` | 15.5 KB | **Untouched** (hardware recovery always available via holding `Esc`) |
| **Stock 3.08 App** | `0x00004000 – 0x00013A73` | 64,116 B | Only **298 bytes** surgically patched across 30 verified hooks |
| **Patch Code Cave** | `0x00014000 – 0x000156CF` | 5,840 B | 11-layer + USB/BLE stability + atomic ringbuf + 7×25fps RGB + HUD (>42 KB Flash free) |
| **11-Layer `pressed_mask`** | `0x200012A8 – 0x20001315` | 110 B | Relocated into freed old keymap `.bss` |
| **`RGB_STATE`** | `0x20001318 – 0x2000142F` | 280 B | Persistent physics state for creative RGB engines |
| **`LAYER_IND_STATE`** | `0x20001430 – 0x20001437` | 8 B | Global Row-0 overlay save/restore state |
| **`SYS_PATCH_FLAGS`** | `0x20001438 – 0x2000143B` | 4 B | `+0`: EP2 self-heal, `+1`: 5-overlay exit flag, `+2`: `0x20002374` atomic TX lock (`208 B` spare) |
| **Expanded RTOS Stacks** | `0x20002A20 – 0x200031FF` | 2,016 B | `Keyboard 448 B` · `Protocl 448 B` · `Tap 416 B` · `Animate 384 B` · `Misc 320 B` |
| **MSP Boot & ISR Stack** | `0x20003200 – 0x20003417` | 536 B | Pure interrupt/boot stack (deepest ISR 152 B; triple-nested 384 B) |
| **Keil Heap** | `0x20003418 – 0x20003A17` | 1,536 B | Stock dynamic heap (100% untouched) |
| **Relocated `keymap_ram`** | `0x20003A18 – 0x20003F55` | 1,342 B | 11 layers × 61 keys × 2 B (`166 B` guard before IAP magic @ `0x20003FFC`) |
| **SPI Flash Sector 2** | `0x002000 – 0x002AFF` | 2,816 B | 11 layers × 256 B/slot (`122 B keymap + 2 B XOR 0x55AA checksum`) |
| **SPI Flash Lights** | `0x010000 – 0x010FFF` | 4 KB | Curated 15-effect lighting playlist (`190 B` payload via `cmd=0x20/0x02`) |

---

## Build & Verify from Source

```bash
# 1. 從原廠 3.08 決定性重建 v3 穩定整合韌體
python3 patch_ap2d_11layers.py

# 2. 執行 39 項 ARMv6-M 實體機器碼模擬（含 USB + BLE 5.0 + 並發鎖 + 環形緩衝區 + 燈效/HUD + 硬體陷阱）
python3 verify_patch_emu.py
```

### Firmware Binaries
| File | Size | SHA-256 |
| :--- | :---: | :--- |
| `firmware/stock/annepro2_discovery_KEY_APP.bin` (Stock 3.08) | `64,116 B` | `ab7a91fe4150b18face32df40cb122b8fa95e4821ebeac63927b60ca6f69f7c1` |
| `annepro2_discovery_KEY_APP_3.08_11layers.bin` (v3 Patched 11-Layer + HUD + 25fps RGB + USB/BLE Stability) | `71,376 B` | `59857296b10297ab2e27a38a52df52f036ef527670f3a59bb611ac0e578236da` |

---

## Disclaimer

本專案為個人硬體逆向與開源研究工具，與 HEXCORE / ObinsLab 無任何關聯。刷寫自訂韌體前請務必確認設備為 **HEXCORE AnnePro 2D (`3311:a298`)**（非舊版 Anne Pro 2 `04d9:8008`），並建議先執行 `backup-keymap` 備份原鍵位。本改造不觸碰 IAP Bootloader，任何情況下皆可透過按住 `Esc` 插入 USB 還原官方 3.08 韌體。
