# OpenAnnePro2D v8.0 — 11 層鍵位、零漏鍵防誤觸掃描架構、板載巨集、互動 RGB 與藍芽自動休眠

[![Target MCU](https://img.shields.io/badge/MCU-Holtek%20HT32F52352%20(Cortex--M0%2B)-blue)](#architecture--memory-map)
[![USB ID](https://img.shields.io/badge/USB%20VID%3APID-3311%3Aa298-informational)](#quick-start-linux)
[![Base Firmware](https://img.shields.io/badge/Base%20FW-HEXCORE%203.08-success)](#firmware-binaries)
[![Emulator Tests](https://img.shields.io/badge/ARMv6--M%20Emu-75%2F75%20PASS-brightgreen)](#build--verify-from-source)
[![System Sim](https://img.shields.io/badge/Whole--System%20Sim-15%2F15%20PASS-brightgreen)](#build--verify-from-source)

適用於 **HEXCORE AnnePro 2D（USB `3311:a298`，HT32F52352 ARM Cortex-M0+）**，以原廠 3.08 韌體為基底。v8.0 在 v7.0 全機中斷驅動與按需時鐘門控基礎上，從物理層與協定層徹底根除實機「輕按一次 Backspace 變連發刪字」的三項根因，並將熱路徑推至 HT32F52352 硬體物理極限：

1. **零漏鍵、零誤斷連發與物理極限延遲架構（v8.0）**。以硬體定時逐鍵非對稱防抖 **`asym_eager_defer_pk`**（0.00 ms 即時觸發、5 ms 按下鎖定、4.5–5.0 ms 連續斷開釋放確認、5 ms 釋放鎖定）徹底免疫 61 µs～4.5 ms 觸點誤斷連發並支援 100 次/秒極速連按；導入**待機欄位拉低 0 µA 防漏電**、**3.8 µs 類比穩定**、**18.7 µs 原子放電中止**與 **`SCTM0` 抗活鎖超限保護**；新增高優先零遺失 **`HID_BLE_Q`**（搶佔所有供應商封包、飽和高水位保留最新 ALL-UP、`USART1->SIFR.TXC` 深睡防截斷）、**單一 `PRIMASK` 原子 USB 鍵盤傳送／EP1 IN／Suspend 喚醒（Hooks 67a–67d，徹底消除原廠雙 `0x00C9F8` TOCTOU 競態）**、**熱存鍵位保留長按保護（Hook 69）**與 **Hook 68 O(1) 按鍵快速派發**（跳過 5,607 週期 70 鍵迴圈），將端對端按壓至 UART 首位元時間由原廠 **387.6 µs** 壓降至 **181.4 µs**（從 34 µA DeepSleep1 喚醒僅 **251.0 µs**），閒置首鍵平均/最差延遲降至 **0.27 ms / 0.36 ms**（徹底根除 2.11 ms 尾延遲）。[四版本整機模擬數據與硬體物理極限](docs/ble_sleep.md#v80-零漏鍵防誤斷與物理極限重構)。
2. **藍芽開燈自動休眠**。可設定 **10～3600 秒**，空白或無效值預設 **60 秒**。升級保留有效的舊值，包括 600 秒。計時採用 RTOS 時鐘，與 RGB 幀率無關。[逆向分析與驗證](docs/ble_sleep.md) 記錄設定格式、休眠條件和測試範圍。
3. **完整 `MO` + `TG` + `TAP` 滾鍵防誤觸雙功引擎（v5 修正 `TG` 回歸並涵蓋全 4 種旗標組合）**：徹底根除原廠 3.08 空白鍵雙功滾鍵誤觸 `FN2`／藍芽切機，並完整區分 `MO (0xA0C0..0xA0CA)`、`TG (0xA0D0..0xA0DA)` 與一般鍵／巨集：無論 `TG` 綁在純一般鍵 (`flags=0x00`)、與他層 `MO` 共位無 TAP (`flags=0x01`)、純 TAP 鍵 (`flags=0x02`) 或雙功 `TAP + TG` 鍵（如 `FN1 = TG(L4) + TAP Left`，`flags=0x03`），切換後放開按鍵**必定穩定鎖定目標層、絕不回彈**，且在 `TG` 層內長按 `MO` 放開會自動還原 `TG` 層、在 `MO` 內按 `TG` 放開 `MO` 亦不覆蓋 `TG` 層。
4. **全 11 層板載巨集引擎 + 網頁巨集編輯器（11-Layer Onboard Macro Studio）**：逆向相容原廠 Hexcore Link Liana `0x30` 巨集協定並擴展至**全部 11 層（`0..10`）**；修復 Priority-6 空 Flash／未終止巨集死當、空層中止載入、`clearMacro` 即時還原鍵位與存鍵位自動重套巨集；`ap2d_studio.py` 提供即時錄製、組合鍵、文字轉巨集、時間軸編輯與 JSON 匯出入。
5. **USB、BLE 5.0 與 RTOS 穩定性**。處理 USB 端點與列舉忙等、BLE 封包初始化、UART 傳輸與佇列背壓、環形緩衝區、共用 Liana 傳送緩衝區、I2C1 跨執行緒所有權與執行緒堆疊問題。
6. **11 層板載鍵位架構 + 全域硬體頂排層級指示燈（Global Row-0 Layer HUD）**：`TOP + FN1..FN9 + TAP` 共 11 層，所有燈效常駐頂排層級燈（**Layer 0=`Esc`、1..9=`1..9`、10=`0`**）。
7. **7 套 25 fps ARMv6-M 創意互動 RGB 燈效 + 零依賴 Web Studio (`ap2d_studio.py`)**：取代 6 組重複單色。v6 在建置時決定 RGB 接線對應，每次組裝 SPI 封包的模擬指令數由 5,520 降到 380。v6.1 改寫填色和單點寫入，純白靜態燈每輪更新的估計週期從原廠的 15,405 降到 1,094。[各燈效的量測結果](docs/ble_sleep.md#rgb-繪圖路徑)。

![ARMv6-M Emulated RGB Effects and Global 11-Layer Row-0 Indicator](docs/rgb_effects_contact_sheet.png)
> 上圖直接執行改造後韌體機器碼（讀取 HT32F52352 `0x20000530` 5×14 RGB Framebuffer）所擷取之 9 列 × 4 欄預覽：由左至右依序切換 **`Layer 0 (Esc)` → `Layer 1 (1)` → `Layer 4 (4)` → `Layer 10 (0)`**。

---

## Full-Stack Stability, BLE 5.0 & Efficiency Fixes (First-Principles Audit)

以下紀錄原廠 3.08 和歷版修改的逆向結果。模擬器能檢查指令、暫存器、事件順序和記憶體範圍。實際電流、續航與喚醒延遲需另以硬體量測。

| # | 子系統 | 現象與原因 | 修復方式 |
| :-: | :--- | :--- | :--- |
| **1** | **USB 有線** | `usb_ep2_tx (0x00944C)` 無逾時自旋死等 EP2 IN；Linux 無 `/dev/hidraw*` 讀取時，第 2 筆狀態封包在 **Priority 9 永久死鎖整顆 MCU**（鍵盤當機、LED 凍結須拔線）。 | **Hook 14 (`0x00944C`)**：30 ms 讓出式逾時 + 自癒旗標 (`0x20001438`)，無讀者時 **0 ms 快速丟棄 (`∞×`)**；開啟 `ap2d_studio.py` 瞬間自動恢復全速 I/O。 |
| **2** | **電量顯示** | 插線按第 2 次 `FN2+8` 時 `0x00A8B8` 呼叫 `0x00BDC2 → 0x009436` 在 Prio 9 死鎖，綠色電量條永遠關不掉。 | **Hooks 21a/21b (`0x00A8B8`, `0x00E4F2`)**：直接安全更新電量並以 `0x00BDA6(1)` 即時開／關（移除無效 EP2 封包），手動關閉與 5 秒自動期滿皆 0-frame 切回現行燈效。 |
| **3** | **USB 休眠** | EP4 多媒體 (`0x0092C4`, `0x009332`) 與 EP5 手把 (`0x00939A`) 無逾時自旋且缺少 USB `CONFIGURED`/`SUSPENDED` 狀態檢查。 | **Hooks 15–17**：統一接入 `patch_usb_ep_wait_bounded`，補齊 `SUSPENDED` 遠端喚醒 (`0x00C9EC`) 與 20 ms 讓出式逾時。 |
| **4** | **藍芽 BLE 5.0** | `0x007DF4`（`FN2+1..4` 藍芽切機／長按配對）未歸零 28 B 堆疊 Liana 封包，直接讀取未初始化 `[r4+8]` bit 7，隨機把配對／切機指令損毀成 `0xC0`（BLE SoC 靜默丟棄）及 LED 閃燈損毀成 `0xA0`。 | **Hook 26 (`0x007E02`)**：建立封包前以 `0x00642C(r4, 28, 0)` 完整歸零，100% 消除藍芽切機與配對失靈。 |
| **5** | **藍芽 UART 效能** | `Thread Uart (0x00CE82)` 在 Priority 5 以 `while (uart1_tx_busy)` 100% CPU 忙等 115,200 baud PDMA 傳輸（每筆 24 B 連發封包浪費 **~100,000 週期**並餓死 KeyMatrix/RGB/GamePad），且 `0x00CEA2` 缺少封包長度上限檢查（>240 B 會溢位覆寫緩衝區標頭）。 | **Hooks 27a–27d (`0x00CE08/82/A2/B4`)**：PDMA CH3 ISR 設定專屬事件位元 `0x08`，`Thread Uart` 改為 0% CPU 事件休眠（僅 **28 指令 / ~38 週期 → 減少 ~2,630× 浪費週期**、DMA 結束 <5 µs 即時喚醒、零額外延遲）＋強制 `1 <= len <= 240` 邊界檢查。 |
| **6** | **BLE / 協定佇列** | `ringbuf_push/pop (0x00DC20/0x00DC9A)` 同時被 Prio 9/5/4/2 與 USART0/USART1(BLE)/USB ISR 呼叫卻**完全無臨界區保護**；且容量檢查 off-by-one（塞滿 `cap` 使 `wr==rd` 靜默丟失整塊 256 B）；每次操作呼叫 ~100 週期軟體除法 `0x0085E8`。 | **Hooks 28a–28d (`0x00DBEC/DD1A/DC20/DC9A`)**：加入 ISR 安全 `PRIMASK` 原子保存／還原、修正 `cap-1` 防靜默清空、完全移除軟體除法（`used/avail` **3.1–4.2× 加速**，`push/pop` **1.6–2.0× 加速**）。 |
| **7** | **多執行緒 Liana TX** | `0x009F96` 與 `0x00A106` 共用單一全域 256 B 緩衝區 `0x20002374` 無鎖保護，Prio 9 搶佔 Prio 5 時會於傳輸中途覆寫 USB/BLE 多幀封包。 | **Hooks 30a–30d (`0x009FA0/A0AE/A10E/A13E`)**：以 `PRIMASK` 原子鎖 + 有界讓出等待保護 `0x20002374`，無優先權反轉、無死鎖、零封包互踩。 |
| **8** | **全 5 種提示燈退出** | 藍芽配對閃燈 (`+0x20`)、CapsLock (`+0x08`)、電量 (`+0x14`)、手把 (`+0x1C`)、低電量 (`+0x27`) 或關燈喚醒退出時未清除殘留像素與 HUD 快取。 | **Hook 29 (`0x00E48C`) + Hook 13**：統一追蹤全部 5 種覆蓋層與關燈狀態，退出瞬間 0-frame 清空重繪現行燈效與頂排層級燈。 |
| **9** | **RTOS 堆疊** | 原廠多個工作堆疊在巢狀呼叫或切換工作時餘裕不足。 | Hooks 18–20、24–25 擴大 Keyboard、Protocl、Tap、Animate、Misc 的堆疊。v6 的 Hook 48 將 Idle 移到舊 Misc 的 256 B 空間。 |
| **10** | **LED 狀態封包** | `0x00EFC5` 未歸零 28 B 堆疊封包，洩漏垃圾 `sent_offset`。 | **Hook 22 (`0x00F032`)**：呼叫 `0x00642C(r5, 28, 0)` 完整歸零。 |
| **11** | **SPI0 匯流排競態** | Prio 9 亮度命令 `0x01228E` 未等 Prio 3 燈效 PDMA CH1 完成即拉低 CS `0x31`。 | **Hook 23 (`0x01229A`)**：拉低 CS 前等待 `TXDMAE==0 && SR.BUSY==0`。 |
| **12** | **跨層防卡鍵** | `TG(La) → TG(Lb)` 直接切層放鍵時 Site B (`0x00663A`) 跳過釋放舊層按鍵。 | **Site B 升級 (`0x00663A`)**：每次 key-up 掃描 11 層遮罩並避開 `layer == active_layer` 重複釋放。 |
| **13** | **RGB 效能與幀率** | 實測 `SysTick = 100 Hz`、`Thread Animiate Driver = 50 Hz`，原分頻僅 6.25 fps 且首幀延遲。 | 全部 7 套創意燈效升級為奇數 tick **順滑 25 fps**（首幀 0 延遲）。v6.1 整個燈效執行緒估計佔 48 MHz CPU 的 **0.47%–0.86%**，已包含畫面比對與封包組裝。 |
| **14** | **空白鍵雙功防誤觸** | 原廠 `Thread KeyMatrix (0x00A640..0x00A694)` 對同時具 `MO(FN)` 與 `TAP` 的雙功鍵（如空白鍵＝Tap `Space`/Hold `FN2`）**於按下第 0 ms 立即切換至 `FN2`**，高速打字滾鍵（如 `Space↓→W↓→Space↑→W↑` 或 `Space↓→1↓→Space↑`）必然誤觸 `FN2+W`/`FN2+1` 並吞掉空白鍵；且每 10.9 分鐘發生 16-bit SysTick 溢位。 | **Hooks 31a–31d (`0x00A63C`, `0x00670E`, `0x0065A8`, `0x0068DC`, `0x0069D2`)**：全新 **QMK 等級 Rollover-Safe Dual-Role 狀態機 (`0x20001440`)**——延遲切層、4 事件 FIFO 緩衝、精準區分快速滾鍵／巢狀滾鍵／前字尾釋放 vs 刻意長按 (`>= tap_term`) 與 Permissive Hold 組合鍵 (`>= max(80ms, tap_term/2)`)、同步保護藍芽鍵 `1..4`、修正 `uxth` 16-bit 溢位、並保留 `TG` 層狀態。 |
| **15** | **矩陣掃描、防抖與 TAP 吞鍵** | 原廠 `0x007152` Make-Before-Break 且按鍵時 100% CPU 自旋；v7.0 縮短穩定時間至 1.65 µs、7 µs 放電盲讀且保留原廠單樣本立即釋放，使 61 µs 誤斷脈衝觸發連發；`0x007DC8` TAP 脈寬高達 50 ms。 | **v8.0 `emit_matrix` + Hook 68 (`0x00A5AC`) + Hook 69 (`0x007768`) + Hook 33 (`0x007DC8`)**：活動期間欄位拉低 **0 µA 漏電**、**3.8 µs** 穩定、**18.7 µs** 原子放電中止（跳過防抖步進）與 `SCTM0` 抗活鎖超限保護；硬體定時逐鍵 **`asym_eager_defer_pk`**（0 ms 按下 / 4.5–5.0 ms 連續斷開釋放確認）；32 格有序 `KEY_FIFO_BUF`（溢位原子清空重同步）＋O(1) `patch_km_fast_dispatch` 跳過 5,607 週期 70 鍵迴圈（按壓至 UART **181.4 µs**）；熱存鍵位僅清除 `+10` 並保留進行中長按與防抖；TAP 脈寬 **12 ms**。 |
| **16** | **11 層巨集與 Prio-6 死當修復** | 原廠巨集僅載入 Layers `0..4`，任一空層 (`0xFF`) 在 `0x0079E8` 直接中止載入其餘層；`Thread Macro Driver (0x007AFE/0x007B12)` 遇空 Flash `0xFF` 或未終止巨集會漏跳出迴圈於 **Priority 6 永久死鎖整顆鍵盤**；清除巨集未即時還原鍵位；存鍵位會覆蓋 RAM 中的巨集碼。 | **Hooks 11, 34–37**：擴充至**全 11 層 (`0..6 @ 0x20100..0x207FF`、`7..10 @ 0x20C00..0x20FFF`，完全不碰 `0x20800` 偏移表)**、修復空層中止與 Priority-6 死鎖、`clearMacro` 即時重載原鍵位、存鍵位自動重套巨集。 |
| **17** | **`TG` 雙功與多層共位修復** | v4 重構 `handle_fn_key` 僅以高字節 `0xA0` 判定，誤把 `TG(L4)` + `TAP Left` (`flags=0x03`) 當作 `MO` 在放鍵時還原舊層，並漏處理無 TAP 的 `flags=0x01` `TG` 鍵與同位置一般鍵。 | **v5 `patch_classify_layer_kc` + `patch_handle_fn_key` (`0x00670E`)**：嚴格區分 `MO`/`TG`/`OTHER` 三類鍵碼；`TG` 放鍵絕不回彈、無 TAP `TG` 0 ms 即時切換、保留雙功/純 `MO` 巢狀互動，58 項模擬含真實鍵盤設定全數驗證。 |
| **18** | **Idle** | 原廠空轉並以軟體除法算時間。 | Hook 38 改用無號時間差與 `WFI`。等待 BLE 回覆期間避免重複送出休眠事件。 |
| **19** | **BLE 休眠交握** | 原廠送出要求後才清 ACK，可能漏掉快速回覆。 | Hooks 39、46 先清 ACK 再傳送。保留鍵盤、雙功鍵、UART 與 USB 保護，等候 ACK 最多 50 個 RTOS tick。 |
| **20** | **SAR ADC** | 電池取樣間隔約 60 秒，其餘時間無須持續上電。 | Hook 43 在取樣前開啟 ADC，讀完後關閉。 |
| **21** | **周邊電源** | IMU、SPI Flash、LED 電源與 USB PHY 在部分模式下持續耗電。 | Hooks 40–44 依需要切換電源、休眠與時鐘，關燈喚醒時保持 LED 供電關閉。 |
| **22** | **`Veto_LED`** | 以 10 ms tick 比對秒數上限，且只存 16 位元。37 秒起可能無法休眠，656 秒起乘法結果遭截斷。 | Hook 45 合併 RTOS 計數和回捲次數。以 32 位元計算經過時間，拔線後重新起算。 |
| **23** | **設定儲存** | 原廠重複寫入相同秒數仍會擦除設定區。 | Hook 47 檢查封包長度與設定值，只在值變更時要求寫入。Studio 另發讀取命令核對秒數。 |
| **24** | **RGB 更新** | v5 雜湊會漏掉相距 128 B 的相同位元變化。 | Hook 41c 直接比較 210 B 畫面，遇到差異就更新。靜態畫面每 50 幀重新整理一次。 |
| **25** | **鎖定鍵** | 原廠 Caps Lock 可永遠阻止休眠，還會讓電量和配對燈的倒數停止。Num Lock 或 Scroll Lock 也會讓已關閉的 RGB 電源重新開啟。 | Hook 49 讓限時提示燈優先顯示，只為實際可見的指示燈供電。 |
| **26** | **RGB 封包** | 原廠每幀逐格計算 70 個來源位址並複製色彩。 | Hook 50 利用原廠接線表產生對齊的複製指令。測試逐一比對 213 組完整 SPI 封包。 |
| **27** | **韌體辨識** | 原廠與修改版都回報 3.08。 | Hook 51 只在收到 Studio 附加的查詢碼時回覆版本標記。`AP2V` 回覆 **`v8.0`**（`41 50 32 44 08 00`），舊版 `AP2D` 查詢維持相容回覆。 |
| **28** | **RGB 繪圖** | 原廠填滿一個顏色要呼叫 70 次單點函式，每點再以 `memcpy` 複製 3 個位元組。 | Hook 52 一次寫入 4 個像素，整面填色從 4,445 降到 47 條指令。Hook 53 直接寫入三個色彩通道，單點從 48 降到 23 條。 |
| **29** | **全機周邊時鐘門控** | 原廠開機啟用 22 個周邊時鐘（含 6 個完全無使用者的 UART0/1、USART0、I2C0、GPTM0/1）且 WFI 時 Flash/SRAM/PDMA/SPI/I2C/BFTM/ADC/BKPREN 全部常開。 | **Hooks 57–62、65a–65c**：開機移除 6 個無用周邊；`patch_idle_clocks` 嚴格遵循 HT32F52352 手冊 §5.3.1 僅關閉閒置周邊與 `FMCEN`/`SRAMEN`/`PDMAEN`（維持 `BMEN`/`APBEN` 常開）；SPI0/SPI1/I2C1/BFTM/ADC/PDMA 與所有 `RTC/PWRCU`（`0x12624`/`0x12694`/`0x0DA0E`）皆按需開啟＋`DSB`，靜態待機降至 **7 個常開時鐘**。 |
| **30** | **BLE 佇列背壓與上傳保護** | 原廠 `0x00CF16` 在 BLE UART 環形緩衝滿時直接靜默丟棄封包；藍芽設定分片傳輸空檔可能提早送出深睡要求。 | **Hooks 63–64 (`0x00CF16`, `0x00C100`)**：佇列滿時以 `osDelay(1)` 重試（最長 500 ms 安全上限，逾時明確回傳 0）；`HOST_ACTIVE`/`HOST_TICK` 記錄 BLE 主機（`src=2`）設定封包維持 500 ms 窗口，冷開機零延遲且防 16-bit 回捲誤觸。 |
| **31** | **I2C1 / IMU 跨執行緒競態與 USB 列舉忙等** | Keyboard (Prio 9) 或 `cmd 0x50` (Prio 5) 搶佔 GamePad (Prio 4) 操作 LIS2DH 會破壞共用 `i2c_ctx` 造成 `0x00B266` 死鎖或漏電；USB `0x00F170` 500 ms 延遲以 48 MHz 自旋且 16-bit 回捲會卡死。 | **Hooks 40b–40e (`0x00B4DC/B4E4/B5D2/B5E4`) + `0x00F170`**：以三態 `IMU_AWAKE`（`0=關 / 1=GamePad / 2=Protocol`）與原子 `IMU_XYZ_CACHE` 消除所有 I2C1 競態與重複關閉漏電；`0x00F170` 改接 `osDelay` 讓 USB 列舉期間可進入 WFI。 |
| **32** | **BLE 鍵盤零遺失優先佇列與 `TXC` 防截斷** | 255 B BLE 環形緩衝滿或 PDMA 暫停逾 500 ms 時 `Backspace UP` 遭丟棄導致 OS 連發刪字；定期供應商狀態幀造成 2.11 ms 喚醒尾延遲；PDMA TC 早於 USART1 TX FIFO/TSR 排空 ~700 µs，深睡可能截斷放鍵尾端。 | **Hooks 66a–66c (`0x00925E/CEE8/CE88`) + `Veto_UART` (`0x00CDC0`)**：獨立 4 格高優先 **`HID_BLE_Q`** 搶佔全部供應商封包、飽和高水位保留最新權威狀態（ALL-UP 永不丟失）、`USART1->SIFR.TXC`（bit 8）確保移位暫存器完全清空才允許 DeepSleep1。 |
| **33** | **USB EP1 IN 零遺失交接、Suspend/Resume 競態與 WFI 記憶體時鐘** | 原廠 `0x009218` 呼叫 `0x00BB0A` 不檢查回傳 0（忙碌），於前鍵後 0.65 ms 釋放按鍵會永久丟棄 Key-Up；NKRO 路徑 `0x009226` 另有 65,536 次忙等迴圈；原廠 `0x009200`/`0x009250` 兩次無鎖 `0x00C9F8` 檢查在 Resume 搶佔時會靜默丟棄報告，且 Suspend 放鍵未補送報告；BLE 活動掃描期間關閉 `FMCEN/SRAMEN` 增加 2 kHz WFI 喚醒風險。 | **Hooks 67a–67d (`0x009200/C99E/C92C/C91C`) + `patch_matrix_start`/`patch_idle_clocks`**：統一於 `0x009200` 單一 `PRIMASK` 原子臨界區內依 `pUSBDCore->state` 決定直發／暫存／Suspend 暫存＋`0x00C9EC` 喚醒（`state==6` 直發且免匯流排重置死鎖、`state==3` 原子暫存與喚醒、`state==4` 安全捨棄，徹底零 TOCTOU 窗口），EP1 完成與 Resume 中斷立即補發、Bus Reset 清除殘留；活動掃描維持 `FMCEN\|SRAMEN` 開啟（閒置即關 `PDMAEN`），回歸靜止全數關閉。 |

### v8.0 Whole-System Simulation Summary (`tools/verify_system.py --report`)

以下數據由 [tools/system_sim.py](tools/system_sim.py) 與 [tools/verify_system.py](tools/verify_system.py) 在完整 HT32F52352 + RTOS + 矩陣 + BLE UART（含真實 `TXC` 與 8 格 RX FIFO）+ SPI Flash + AW20216 + LIS2DH + USB PHY/EP1 模擬環境中量測同一組工作負載所得。估計電流依規格書典型值換算（48 MHz Run 10.1–20 mA、Sleep 2–12 mA、DeepSleep1 34 µA，周邊時鐘等權重假設），不含 RGB LED 與藍芽晶片耗電，實機續航仍須以電流表驗證。

| 場景 / 指標 | Stock 3.08 | v6.1 | v7.0 | **v8.0** |
| :--- | ---: | ---: | ---: | ---: |
| 單鍵長按 — CPU 執行率 / 周邊時鐘 / 估計 MCU mA | 100.00% / 22.0 / 17.4 mA | 100.00% / 21.0 / 17.0 mA | 2.03% / 8.0 / 4.8 mA | **3.32% / 8.0 / 4.9 mA**（且 0 µA 下拉漏電） |
| 10 鍵/秒打字 — CPU 執行率 / 周邊時鐘 / 估計 MCU mA | 100.00% / 22.0 / 17.4 mA | 60.56% / 21.0 / 13.9 mA | 2.15% / 7.6 / 4.7 mA | **3.38% / 7.7 / 4.8 mA** |
| 靜態亮燈待機 — CPU 執行率 / 周邊時鐘 / 估計 MCU mA | 100.00% / 22.0 / 17.4 mA | 0.37% / 21.0 / 9.0 mA | 0.36% / 7.0 / 4.4 mA | **0.36% / 7.0 / 4.4 mA** |
| 待機首鍵按壓延遲（平均 / 最差） | 0.41 / 0.43 ms | 0.49 / 0.51 ms | 0.35 / 0.37 ms（衝突尾 2.11 ms） | **0.27 / 0.36 ms**（零衝突尾） |
| 按住他鍵時按壓延遲（平均 / 最差） | 0.47 / 0.65 ms | 0.49 / 0.62 ms | 0.52 / 0.75 ms | **0.44 / 0.77 ms** |
| 釋放確認防抖延遲（平均 / 最差） | 0.41 / 0.60 ms（無防誤斷） | 0.41 / 0.61 ms（無防誤斷） | 0.51 / 0.77 ms（無防誤斷） | **4.89 / 5.11 ms**（免疫 ≤4.5 ms 誤斷） |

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

本工具 (`ap2d_studio.py`) 僅使用 **Python 3 標準函式庫（零第三方相依）**，直接透過 Linux `/dev/hidraw*` 與鍵盤 Liana USB HID 協定通訊。使用 v8.0 壓縮包時，解壓縮後進入專案資料夾，略過下面的 Git 下載步驟。已刷 v8.0 可以直接從第 3 步開始。

```bash
git clone https://github.com/TWcamel/OpenAnnePro2D.git
cd OpenAnnePro2D

# 1. 設定 udev 權限（僅需執行一次，完成後重插 USB，背面藍牙開關切 OFF）
sudo cp 70-annepro2d.rules /etc/udev/rules.d/70-annepro2d.rules
sudo udevadm control --reload-rules && sudo udevadm trigger

# 2. 偵測鍵盤、備份鍵位與巨集、燒錄 v8.0。已使用 11 層韌體時備份 11 層，原廠韌體請改用 -n 5
python3 ap2d_studio.py info
python3 ap2d_studio.py backup-keymap -n 11 -o my_keymap_backup.json
python3 ap2d_studio.py read-macros -o my_macros_backup.json
python3 ap2d_studio.py flash
# 等待鍵盤重新連線，確認顯示 v8.0 confirmed 與原有秒數
python3 ap2d_studio.py info
# 選用，這會替換原有燈效清單。只更新休眠與功耗架構可略過。
# python3 ap2d_studio.py install-lights

# 3. 開啟視覺化 11 層改鍵、板載巨集編輯器與 RGB 燈效模擬器（http://127.0.0.1:8765/）
python3 ap2d_studio.py gui

# 選用，只有要調整 TAP 門檻或從備份覆寫巨集時才執行
# python3 ap2d_studio.py tap-timeout 200
# python3 ap2d_studio.py write-macros my_macros_backup.json
```

### 藍芽開燈自動休眠秒數

使用 USB 連接鍵盤，開啟 **Creative RGB Effects Studio**，在鍵盤預覽下方選擇常用時間，或輸入 **10～3600** 的整數再按「套用」。重新接線後可按 **Detect** 重新讀取。只修改秒數會保留 TAP/Hold 門檻、鍵位、巨集和燈效。

```bash
python3 ap2d_studio.py ble-sleep       # 讀取目前秒數
python3 ap2d_studio.py ble-sleep 30    # 設成 30 秒並讀回
```

**需使用 v6 以上韌體才有新的計時行為。** 舊韌體也能回覆秒數。Studio 會另外顯示「v8.0 已確認」、「v7.0 已確認」、「v6.1 已確認」、「v6 已確認」或升級提示。切換至藍芽並拔除 USB 後才開始計時。按鍵和喚醒會重新起算，巨集播放、手把模式、藍芽配對與電量提示期間暫停。Caps Lock、Num Lock 和 Scroll Lock 不會阻止休眠。到期後，鍵盤會等待其他休眠條件和藍芽控制器確認，接著熄燈進入 DeepSleep1。RGB 已關閉時直接走原有快速休眠流程。USB 供電時不進入此模式。

**還原原廠 3.08**。藍牙開關切 OFF，按住 `Esc` 重插 USB，執行 `python3 ap2d_studio.py flash --stock`。

---

## Architecture & Memory Map

Target Hardware: **Holtek HT32F52352** (ARMv6-M Cortex-M0+, 128 KB Internal Flash `0x00000000–0x0001FFFF`, 16 KB SRAM `0x20000000–0x20003FFF`) + External **W25X20CL** 256 KB SPI NOR Flash.

| Memory Region | Address Range | Size | Purpose |
| :--- | :--- | :---: | :--- |
| **IAP Bootloader** | `0x00000000 – 0x00003DFF` | 15.5 KB | **Untouched** (hardware recovery always available via holding `Esc`) |
| **Stock 3.08 App** | `0x00004000 – 0x00013A73` | 64,116 B | 742 bytes changed in the stock region |
| **Patch Code Cave** | `0x00014000 – 0x0001745B` | 13,404 B | v8.0 code and literals, 35,748 B free |
| **Idle stack** | `0x20000010 – 0x2000010F` | 256 B | Former Misc stack, original Idle TCB retained |
| **Previous RGB frame** | `0x200007AC – 0x2000087D` | 210 B | Former Animate stack, exact SPI0 frame comparison |
| **11-Layer `pressed_mask`** | `0x200012A8 – 0x20001315` | 110 B | Relocated into freed old keymap `.bss` |
| **`RGB_STATE`** | `0x20001318 – 0x2000142F` | 280 B | Persistent physics state for creative RGB engines |
| **`LAYER_IND_STATE`** | `0x20001430 – 0x20001437` | 8 B | Global Row-0 overlay save/restore state |
| **`SYS_PATCH_FLAGS`** | `0x20001438 – 0x2000143B` | 4 B | EP2 recovery, overlay tracking, atomic TX lock and BLE sleep in progress |
| **`DUAL_ROLE_STATE`** | `0x20001440 – 0x2000145B` | 28 B | Rollover-safe `TAP + MO/TG` state machine + 4-event FIFO + pure-`MO` layer memory |
| **`PWR_STATE`** | `0x20001460 – 0x2000146F` | 16 B | Frame cache flags, USB clock gate, pause flag, last activity and timeout (32-bit ticks) |
| **`MATRIX` / `KEY_FIFO` / `HID_BLE_Q` / `USB_EP1`** | `0x20001470 – 0x200014F3` | 132 B | `MATRIX_STATE` (44 B), `HOST`/`IMU`/`IMU_XYZ_CACHE` (10 B), `KEY_FIFO` (36 B), `HID_BLE_Q` (36 B), `USB_EP1_HDR`/`KM_FAST_FLAGS`/`HIGH_SRAM_INITED` (4 B); 24 B spare `.bss` free |
| **Expanded RTOS Stacks** | `0x20002A20 – 0x200031FF` | 2,016 B | `Keyboard 448 B` · `Protocl 448 B` · `Tap 416 B` · `Animate 384 B` · `Misc 320 B` |
| **MSP Boot & ISR Stack** | `0x20003200 – 0x20003417` | 536 B | Pure interrupt/boot stack (measured peak 240 B; 296 B free) |
| **Keil Heap** | `0x20003418 – 0x20003A17` | 1,536 B | Stock dynamic heap (100% untouched) |
| **Relocated `keymap_ram` + `DEBOUNCE_CTR` + `USB_EP1_BUF`** | `0x20003A18 – 0x20003FBF` | 1,448 B | 11-layer keymap (1,342 B) + 70 B `asym_eager_defer_pk` FSM (`0x20003F58`) + 32 B `USB_EP1_BUF` (`0x20003FA0`), cold-boot zeroed via `HIGH_SRAM_INITED` and preserved across runtime saves; 64 B guard before IAP magic @ `0x20003FFC` |
| **SPI Flash config** | `0x000000 – 0x00000D` | 14 B | BLE timeout in seconds at offsets `0x0B..0x0C`, little-endian |
| **SPI Flash Sector 2** | `0x002000 – 0x002AFF` | 2,816 B | 11 layers × 256 B/slot (`122 B keymap + 2 B XOR 0x55AA checksum`) |
| **SPI Flash Lights** | `0x010000 – 0x010FFF` | 4 KB | Curated 15-effect lighting playlist (`190 B` payload via `cmd=0x20/0x02`) |
| **SPI Flash Macros** | `0x020000 – 0x02FFFF` | 64 KB | `0x20000`: count · `0x20100..0x207FF`: L0..6 maps · `0x20800..0x20BFF`: offsets · `0x20C00..0x20FFF`: L7..10 maps · `0x21000+`: Macro bytecode + UTF-16BE names |

---

## Build & Verify from Source

```bash
# 1. 從原廠 3.08 決定性重建 v8.0 整合韌體
python3 patch_ap2d_11layers.py

# 2. 執行 75 項 ARMv6-M 韌體模擬，包含全部 3,591 個合法秒數、防抖狀態機、HID_BLE_Q、USB EP1/Suspend 競態與熱存鍵位保護
python3 verify_patch_emu.py

# 3. 離線測試 Studio 的裝置命令、HTTP API 和 CLI
python3 -m unittest -v

# 4. 選用，以獨立的 Unicorn 模擬器驗證休眠計時、27 種燈效與完整 15 項整機＋反例驗收模擬
uv run tools/verify_unicorn.py
uv run tools/verify_system.py
# 輸出原廠 3.08 與 v8.0 整機效能比較報告
uv run tools/verify_system.py --report
```

### Firmware Binaries
| File | Size | SHA-256 |
| :--- | :---: | :--- |
| `firmware/stock/annepro2_discovery_KEY_APP.bin` (Stock 3.08) | `64,116 B` | `ab7a91fe4150b18face32df40cb122b8fa95e4821ebeac63927b60ca6f69f7c1` |
| `annepro2_discovery_KEY_APP_3.08_11layers.bin` (v8.0) | `78,940 B` | `458cfcdd4f8082eb58ca4f525ba725dd6ff18433c8a3358777f015ec85bf2dd8` |

---

## Disclaimer

本專案為個人硬體逆向與開源研究工具，與 HEXCORE / ObinsLab 無任何關聯。刷寫自訂韌體前請務必確認設備為 **HEXCORE AnnePro 2D (`3311:a298`)**（非舊版 Anne Pro 2 `04d9:8008`），並先備份鍵位及巨集。刷寫期間請保持供電和 USB 連線。此工具只寫入應用程式區。若鍵盤無法正常啟動而 IAP Bootloader 仍可使用，可按住 `Esc` 插入 USB，再執行 `python3 ap2d_studio.py flash --stock`。
