# OpenAnnePro2D — 11-Layer Firmware Mod, Dual-Role `MO/TG` Anti-Misfire, Ultra-Low-Power BLE Engine, 11-Layer Macros, Creative RGB & Full USB/BLE Stability Fixes

[![Target MCU](https://img.shields.io/badge/MCU-Holtek%20HT32F52352%20(Cortex--M0%2B)-blue)](#architecture--memory-map)
[![USB ID](https://img.shields.io/badge/USB%20VID%3APID-3311%3Aa298-informational)](#quick-start-linux)
[![Base Firmware](https://img.shields.io/badge/Base%20FW-HEXCORE%203.08-success)](#firmware-binaries)
[![Emulator Tests](https://img.shields.io/badge/ARMv6--M%20Emu-58%2F58%20PASS-brightgreen)](#build--verify-from-source)

針對 **HEXCORE AnnePro 2D（USB `3311:a298`，HT32F52352 ARM Cortex-M0+）** 原廠 **3.08** 韌體進行全系統 ARMv6-M 逆向與精準二進位修補，在**零犧牲任何原廠功能與 1000Hz 效能**的前提下，完成**六大核心升級與全棧（Power + KeyMatrix + TAP/MO/TG + Macro + USB + BLE 5.0 + RTOS + SPI0/SPI1/I2C1/ADC）底層重構（v5）**：

1. **第一性原理極致省電與藍芽續航引擎（Zero-Latency Ultra-Low-Power BLE Engine，v5 新增，Hooks 38–44）**：在不犧牲任何鍵盤延遲（實機 USB RTT `1.93–2.03 ms`、41 ns `WFI` 硬體喚醒、1000 Hz 矩陣掃描不降頻）的前提下，徹底砍光原廠 3.08 的 7 大硬體耗電黑洞——`IdleHook` 加入 **ARMv6-M `WFI`**（消除 48 MHz 每秒 ~250,000 次空轉）、**BLE DeepSleep1 進入時間自 `1,470 ms` 壓至 `~100 ms`（快 14.7×）**、**SAR ADC 改為按需供電（工作週期自 100% → 0.00005%＝`2,000,000×` 削減）**、**LIS2DH IMU 預設進入 `0.5 µA` Power-Down（GamePad 開啟才即時喚醒）**、**W25X20CL 外部 SPI Flash 休眠進入 `0xB9` Deep Power-Down (`20 µA → 1 µA`)**、**RGB 關閉與休眠喚醒時徹底切斷 5V LED 電源軌 (`pin 0x1A = 0`) 並以雜湊比對減少 2×–50× 無效 SPI0 DMA**、**純藍芽無線模式關閉 USB PHY (`PDWN | LPMODE`) 與 48 MHz `CKCU USBDEN` 時脈（熱插拔自動恢復）**。
2. **完整 `MO` + `TG` + `TAP` 滾鍵防誤觸雙功引擎（v5 修正 `TG` 回歸並涵蓋全 4 種旗標組合）**：徹底根除原廠 3.08 空白鍵雙功滾鍵誤觸 `FN2`／藍芽切機，並完整區分 `MO (0xA0C0..0xA0CA)`、`TG (0xA0D0..0xA0DA)` 與一般鍵／巨集：無論 `TG` 綁在純一般鍵 (`flags=0x00`)、與他層 `MO` 共位無 TAP (`flags=0x01`)、純 TAP 鍵 (`flags=0x02`) 或雙功 `TAP + TG` 鍵（如 `FN1 = TG(L4) + TAP Left`，`flags=0x03`），切換後放開按鍵**必定穩定鎖定目標層、絕不回彈**，且在 `TG` 層內長按 `MO` 放開會自動還原 `TG` 層、在 `MO` 內按 `TG` 放開 `MO` 亦不覆蓋 `TG` 層。
3. **全 11 層板載巨集引擎 + 網頁巨集編輯器（11-Layer Onboard Macro Studio）**：逆向相容原廠 Hexcore Link Liana `0x30` 巨集協定並擴展至**全部 11 層（`0..10`）**；修復 Priority-6 空 Flash／未終止巨集死當、空層中止載入、`clearMacro` 即時還原鍵位與存鍵位自動重套巨集；`ap2d_studio.py` 提供即時錄製、組合鍵、文字轉巨集、時間軸編輯與 JSON 匯出入。
4. **原廠 3.08 全棧（USB + BLE 5.0 + RTOS）13 項底層缺陷與效能瓶頸徹底修復**：根除 Linux 有線 `FN2+8` 卡死、EP2/4/5 無限自旋凍結、BLE `FN2+1..4` 堆疊垃圾封包、BLE `Thread Uart` 100% CPU 忙等（減少 `~2,630×` 浪費週期）、環形緩衝區競態與 off-by-one 丟包、共用 Liana TX `0x20002374` 搶佔覆寫、5 個 RTOS 堆疊溢位、SPI0 PDMA 競態與全 5 種提示燈殘影。
5. **11 層板載鍵位架構 + 全域硬體頂排層級指示燈（Global Row-0 Layer HUD）**：`TOP + FN1..FN9 + TAP` 共 11 層，所有燈效常駐頂排層級燈（**Layer 0=`Esc`、1..9=`1..9`、10=`0`**）。
6. **7 套 25 fps ARMv6-M 創意互動 RGB 燈效 + 零依賴 Web Studio (`ap2d_studio.py`)**：取代 6 組重複單色，平均 CPU 佔用僅 **0.29%–0.79%**。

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
| **14** | **空白鍵雙功防誤觸** | 原廠 `Thread KeyMatrix (0x00A640..0x00A694)` 對同時具 `MO(FN)` 與 `TAP` 的雙功鍵（如空白鍵＝Tap `Space`/Hold `FN2`）**於按下第 0 ms 立即切換至 `FN2`**，高速打字滾鍵（如 `Space↓→W↓→Space↑→W↑` 或 `Space↓→1↓→Space↑`）必然誤觸 `FN2+W`/`FN2+1` 並吞掉空白鍵；且每 10.9 分鐘發生 16-bit SysTick 溢位。 | **Hooks 31a–31d (`0x00A63C`, `0x00670E`, `0x0065A8`, `0x0068DC`, `0x0069D2`)**：全新 **QMK 等級 Rollover-Safe Dual-Role 狀態機 (`0x20001440`)**——延遲切層、4 事件 FIFO 緩衝、精準區分快速滾鍵／巢狀滾鍵／前字尾釋放 vs 刻意長按 (`>= tap_term`) 與 Permissive Hold 組合鍵 (`>= max(80ms, tap_term/2)`)、同步保護藍芽鍵 `1..4`、修正 `uxth` 16-bit 溢位、並保留 `TG` 層狀態。 |
| **15** | **矩陣掃描串擾與 TAP 吞鍵** | `0x007152` 先拉高新欄才拉低舊欄（Make-Before-Break）且 0 ns 穩定時間；`0x007DC8` TAP 脈寬高達 50 ms，快速連打雙空白會因 `tap_busy==1` 被靜默丟棄。 | **Hooks 32–33 (`0x007152`, `0x007DC8`)**：改為標準 **Break-Before-Make**（先拉低前欄＋80 ns 放電→拉高當前欄＋170 ns 穩定→掃描）＋TAP 脈寬縮減至 **12 ms**（4.2× 更快回復）。 |
| **16** | **11 層巨集與 Prio-6 死當修復** | 原廠巨集僅載入 Layers `0..4`，任一空層 (`0xFF`) 在 `0x0079E8` 直接中止載入其餘層；`Thread Macro Driver (0x007AFE/0x007B12)` 遇空 Flash `0xFF` 或未終止巨集會漏跳出迴圈於 **Priority 6 永久死鎖整顆鍵盤**；清除巨集未即時還原鍵位；存鍵位會覆蓋 RAM 中的巨集碼。 | **Hooks 11, 34–37**：擴充至**全 11 層 (`0..6 @ 0x20100..0x207FF`、`7..10 @ 0x20C00..0x20FFF`，完全不碰 `0x20800` 偏移表)**、修復空層中止與 Priority-6 死鎖、`clearMacro` 即時重載原鍵位、存鍵位自動重套巨集。 |
| **17** | **`TG` 雙功與多層共位修復** | v4 重構 `handle_fn_key` 僅以高字節 `0xA0` 判定，誤把 `TG(L4)` + `TAP Left` (`flags=0x03`) 當作 `MO` 在放鍵時還原舊層，並漏處理無 TAP 的 `flags=0x01` `TG` 鍵與同位置一般鍵。 | **v5 `patch_classify_layer_kc` + `patch_handle_fn_key` (`0x00670E`)**：嚴格區分 `MO`/`TG`/`OTHER` 三類鍵碼；`TG` 放鍵絕不回彈、無 TAP `TG` 0 ms 即時切換、保留雙功/純 `MO` 巢狀互動，58 項模擬含真實鍵盤設定全數驗證。 |
| **18** | **閒置核心 48 MHz 空轉** | `Idle Thread (0x00C832)` + `IdleHook (0x009C68)` **完全未執行 `WFI`**，清醒期間每秒以 48 MHz 空轉 ~250,000 次並呼叫軟體除法 `0x0085E8`，白燒 ~14–16 mA 核心電流。 | **Hook 38 (`0x009C68`)**：清除 `SLEEPDEEP` 後執行 **`DSB + WFI (0xBF30)`**（41 ns 瞬醒、零延遲懲罰），消除 **>2,500×（清醒）～>100,000×（休眠）** 空轉迴圈，核心待機電流直降 ~65–75%。 |
| **19** | **BLE DeepSleep1 1.47 秒拖尾** | 藍芽單按一鍵後：`Veto_UART (410 ms)` + `IdleHook (30 ms)` + `Misc (30 ms)` + `DeepSleep 0x00F364 (500 ms)` + `0x00F382 盲等 (500 ms)` = **1,470 ms 無法進入 µA 級 DeepSleep1**（正常打字幾乎 0% 休眠率）。 | **Hooks 39a–39e**：`Veto_KM/UART` 精簡至 **60 ms**（含 `DUAL_ROLE` 保護與 `uxth` 溢位修正）、`0x00F364` 縮至 **20 ms**、`0x00F382` 改為 **10 ms 輪詢 BLE ACK**（上限仍保 500 ms）→ 總進入時間 **`1,470 ms → ~100 ms`（快 14.7×）**，EXTI 硬件即時喚醒零漏鍵。 |
| **20** | **SAR ADC 24/7 空燒** | 電池 ADC (`0x40010000`) 每 **60 秒**才量測 1 次 (~30 µs)，原廠 `0x00D91E` 與 `0x009C4A` 卻全程維持 `ADEN = 1` 白燒 ~0.5–1.0 mA。 | **Hooks 43a–43d**：改為**按需上電 15 µs → 取樣 → ISR 立即關斷 `ADEN = 0`**，工作週期由 `100% → 0.00005%`（**`2,000,000×` 供電時間削減**）。 |
| **21** | **IMU / SPI Flash / 5V LED 軌 / USB PHY 漏電** | LIS2DH IMU 開機即 100 Hz 24/7 常駐；W25X20CL 外部 Flash 休眠未下 `0xB9` DPD；關燈與藍芽喚醒時仍拉高 5V LED 電源軌 `pin 0x1A` 且靜態燈效仍每秒狂打 50 次 SPI0 DMA；純藍芽模式未關 USB PHY (`PDWN\|LPMODE`) 與 48 MHz `USBDEN` 時脈。 | **Hooks 40–42, 44**：LIS2DH 預設 `0.5 µA` Power-Down（GamePad 開才醒）、Flash 休眠下 `0xB9` (`20 µA → 1 µA`) / 喚醒 `0xAB`+12.5 µs、關燈與關燈喚醒皆拉低 `pin 0x1A = 0`（0 µA）+ 雜湊比對減少 **2×–50×** SPI0 DMA、純藍芽模式關斷 USB PHY + 48 MHz `USBDEN`（插線 0 延遲熱恢復）。 |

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

- **100% 原廠功能保留並強化**：USB 1000Hz NKRO、BLE 5.0 4 裝置連線與配對 (`FN2+1..4`)、RGB 開關 (`FN2+0`) 與亮度調節 (`FN2+-/=`)、電量指示 (`FN2+8`)、CapsLock 指示燈、IMU 手把模式 (`0xA002`)、滾鍵防誤觸 TAP 層、Magic FN、**全 11 層板載巨集 Macro (Layers 0–10)**、USB/BLE 休眠喚醒。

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

# 2. 偵測鍵盤、備份鍵位與巨集、燒錄 v4 整合韌體 & 安裝 15 組燈效
python3 ap2d_studio.py info
python3 ap2d_studio.py backup-keymap -n 11 -o my_keymap_backup.json
python3 ap2d_studio.py read-macros -o my_macros_backup.json
python3 ap2d_studio.py flash
python3 ap2d_studio.py install-lights

# 3. 開啟視覺化 11 層改鍵、板載巨集編輯器與 RGB 燈效模擬器（http://127.0.0.1:8765/）
python3 ap2d_studio.py gui

# 4. 透過 CLI 管理板載巨集與 TAP/Hold 防誤觸門檻（ms）
python3 ap2d_studio.py tap-timeout 200
python3 ap2d_studio.py write-macros my_macros_backup.json
```

**隨時一鍵還原原廠 3.08**（IAP Bootloader `0x0000–0x3DFF` 絕不更動）：藍牙開關切 OFF → 按住 `Esc` 重插 USB → `python3 ap2d_studio.py flash --stock`。

---

## Architecture & Memory Map

Target Hardware: **Holtek HT32F52352** (ARMv6-M Cortex-M0+, 128 KB Internal Flash `0x00000000–0x0001FFFF`, 16 KB SRAM `0x20000000–0x20003FFF`) + External **W25X20CL** 256 KB SPI NOR Flash.

| Memory Region | Address Range | Size | Purpose |
| :--- | :--- | :---: | :--- |
| **IAP Bootloader** | `0x00000000 – 0x00003DFF` | 15.5 KB | **Untouched** (hardware recovery always available via holding `Esc`) |
| **Stock 3.08 App** | `0x00004000 – 0x00013A73` | 64,116 B | Only **501 bytes** (`0.78%`) surgically patched across 44 verified hooks |
| **Patch Code Cave** | `0x00014000 – 0x00016037` | 8,248 B | 11-layer + Dual-Role `MO/TG` + 7-subsystem Power Engine + 11-layer Macros + USB/BLE stability + 7×25fps RGB + HUD (>40.9 KB Flash free) |
| **11-Layer `pressed_mask`** | `0x200012A8 – 0x20001315` | 110 B | Relocated into freed old keymap `.bss` |
| **`RGB_STATE`** | `0x20001318 – 0x2000142F` | 280 B | Persistent physics state for creative RGB engines |
| **`LAYER_IND_STATE`** | `0x20001430 – 0x20001437` | 8 B | Global Row-0 overlay save/restore state |
| **`SYS_PATCH_FLAGS`** | `0x20001438 – 0x2000143B` | 4 B | `+0`: EP2 self-heal, `+1`: 5-overlay exit flag, `+2`: `0x20002374` atomic TX lock |
| **`DUAL_ROLE_STATE`** | `0x20001440 – 0x2000145B` | 28 B | Rollover-safe `TAP + MO/TG` state machine + 4-event FIFO + pure-`MO` layer memory |
| **`PWR_STATE`** | `0x20001460 – 0x2000146F` | 16 B | Smart SPI0 DMA hash/failsafe + USB clock-gate state (`156 B` still spare before `0x2000150C`) |
| **Expanded RTOS Stacks** | `0x20002A20 – 0x200031FF` | 2,016 B | `Keyboard 448 B` · `Protocl 448 B` · `Tap 416 B` · `Animate 384 B` · `Misc 320 B` |
| **MSP Boot & ISR Stack** | `0x20003200 – 0x20003417` | 536 B | Pure interrupt/boot stack (deepest ISR 152 B; triple-nested 384 B) |
| **Keil Heap** | `0x20003418 – 0x20003A17` | 1,536 B | Stock dynamic heap (100% untouched) |
| **Relocated `keymap_ram`** | `0x20003A18 – 0x20003F55` | 1,342 B | 11 layers × 61 keys × 2 B (`166 B` guard before IAP magic @ `0x20003FFC`) |
| **SPI Flash Sector 2** | `0x002000 – 0x002AFF` | 2,816 B | 11 layers × 256 B/slot (`122 B keymap + 2 B XOR 0x55AA checksum`) |
| **SPI Flash Lights** | `0x010000 – 0x010FFF` | 4 KB | Curated 15-effect lighting playlist (`190 B` payload via `cmd=0x20/0x02`) |
| **SPI Flash Macros** | `0x020000 – 0x02FFFF` | 64 KB | `0x20000`: count · `0x20100..0x207FF`: L0..6 maps · `0x20800..0x20BFF`: offsets · `0x20C00..0x20FFF`: L7..10 maps · `0x21000+`: Macro bytecode + UTF-16BE names |

---

## Build & Verify from Source

```bash
# 1. 從原廠 3.08 決定性重建 v5 整合韌體
python3 patch_ap2d_11layers.py

# 2. 執行 58 項 ARMv6-M 實體機器碼模擬（含 TG 全 4 類旗標 + 7 大硬體省電引擎 + 滾鍵防誤觸 + 11 層巨集 + USB/BLE 5.0 + 燈效/HUD）
python3 verify_patch_emu.py
```

### Firmware Binaries
| File | Size | SHA-256 |
| :--- | :---: | :--- |
| `firmware/stock/annepro2_discovery_KEY_APP.bin` (Stock 3.08) | `64,116 B` | `ab7a91fe4150b18face32df40cb122b8fa95e4821ebeac63927b60ca6f69f7c1` |
| `annepro2_discovery_KEY_APP_3.08_11layers.bin` (v5 Patched 11-Layer + `MO/TG` Dual-Role + Ultra-Low-Power BLE Engine + 11-Layer Macros + HUD + 25fps RGB + USB/BLE Stability) | `73,784 B` | `fb102141a45f42b255f0ffbb908fc757b87fd203f9052922ace426e307654834` |

---

## Disclaimer

本專案為個人硬體逆向與開源研究工具，與 HEXCORE / ObinsLab 無任何關聯。刷寫自訂韌體前請務必確認設備為 **HEXCORE AnnePro 2D (`3311:a298`)**（非舊版 Anne Pro 2 `04d9:8008`），並建議先執行 `backup-keymap` 備份原鍵位。本改造不觸碰 IAP Bootloader，任何情況下皆可透過按住 `Esc` 插入 USB 還原官方 3.08 韌體。
