# Hala — ESP32-S3 DIY Bilingual AI Voice & OLED Assistant

![Hala ESP32-S3 Hero Banner](assets/hala_hero.jpg)

A custom breadboard-built smart assistant powered by an **ESP32-S3-N16R8**, an **INMP441 I2S MEMS microphone**, a **1.3" SH1106 128×64 I2C OLED display**, and an optional **18650 Li-Ion battery + TP4056 + MT3608** portable 5V power stage. Built on top of [`78/xiaozhi-esp32`](https://github.com/78/xiaozhi-esp32) with custom GPIO mappings, speakerless multi-line OLED text-reply mode, 12 Mbps Native USB-CDC audio streaming, Hala Hub web dashboard, live World Wide Web & social search, and optional local Python bridge to a Kaggle-hosted LLM.

![Hala Voice, Audio & Web Architecture](assets/hala_voice_flow.gif)

---

## 1. Bill of Materials (BOM)

### Core Electronics (Required)

| Qty | Component | Specification / Model | Role in Build |
| :-- | :--- | :--- | :--- |
| 1 | **ESP32-S3 DevKitC-1** | **N16R8** (16 MB Flash, 8 MB Octal PSRAM, dual USB-C) | Main MCU, Wi-Fi, Opus audio encoding, LVGL OLED UI |
| 1 | **1.3" I2C OLED Display** | **SH1106** driver, 128×64 monochrome, I2C addr `0x3C` | Displays animated eyes, status, and multi-line text replies |
| 1 | **INMP441 Microphone** | Omnidirectional I2S MEMS digital microphone breakout | Captures voice input (`WS`, `SCK`, `SD`) |
| 1 | **Solderless Breadboard** | **840-point** standard breadboard (Columns `A–J`, Rows `1–63`) | Main prototyping platform |
| 10 | **Male-to-Male Jumper Wires** | 10 cm / 20 cm DuPont wires | Breadboard power rails, rail bridges, and mic connections |
| 4 | **Male-to-Female Jumper Wires** | 20 cm DuPont wires | Connects off-board 4-pin OLED header to breadboard |

### Portable Battery Power Stage (Optional — Untethered Operation)

| Qty | Component | Specification / Model | Role in Build |
| :-- | :--- | :--- | :--- |
| 1 | **18650 Li-Ion Cell** | 3.7V rechargeable cell (2600–3500 mAh) | Portable battery power source |
| 1 | **18650 Battery Holder** | 1-slot holder with red (`+`) and black (`-`) wire leads | Holds 18650 cell safely |
| 1 | **TP4056 Charger Module** | USB-C 1A Li-Ion charger **with protection** (`B+`, `B-`, `OUT+`, `OUT-`) | Charges 18650 cell and prevents over-discharge |
| 1 | **MT3608 Boost Converter** | 2A DC-DC step-up module (`VIN+`, `VIN-`, `VOUT+`, `VOUT-`) | Boosts 3.7V battery voltage to regulated **5.0V** |

### Optional Future Audio Output Expansion

| Qty | Component | Specification / Model | Role in Build |
| :-- | :--- | :--- | :--- |
| 1 | **Audio Amplifier** | **MAX98357A** I2S Class-D amp (or **PAM8403** 5V analog amp) | Drives external speaker (`GPIO 16`, `17`, `18` reserved) |
| 1 | **Mini Speaker** | 3W 4Ω (or 8Ω) enclosed speaker | Voice playback when amplifier is installed |

---

## 2. Breadboard Coordinate Map & Placement

![Hala Breadboard Wiring Diagram](assets/hala_wiring.jpg)

Orient the **840-point breadboard** vertically with **Row 1 at the top** and the **Red (`+`) / Blue (`-`) power rails on the right edge**:

* **ESP32-S3-N16R8 DevKitC-1:** Straddles the center trench in **Columns `J` (left pins) and `B` (right pins)** across **Rows `2–23`**, with both USB-C ports facing **up** (top-right port = `UART`). **Column `A` (Rows `2–23`)** remains exposed along the right side of the board for jumper connections.
* **Right-Side Power Rails:**
  * **Right Red (`+`) Rail:** `3.3V` bus (bridged across the middle break between **Row `29`** and **Row `31`**).
  * **Right Blue (`-`) Rail:** `GND` bus (bridged across the middle break between **Row `29`** and **Row `31`**).
* **INMP441 Microphone:** Straddles the center trench in **Columns `F` and `B`** across **Rows `34–36`**, leaving **Column `G`** and **Column `A`** open for jumpers.
* **1.3" SH1106 OLED Display:** Positioned off-board using 4 Male-to-Female jumper wires.

---

## 3. Complete Wiring Table (14 Core Connections)

| Wire # | Component & Pin | From (Breadboard / Header) | To (Breadboard Hole / Rail) | ESP32-S3 Signal | Function |
| :-- | :--- | :--- | :--- | :--- | :--- |
| **1** | ESP32-S3 `GND` | **Hole `A2`** | **Right Blue (`-`) Rail** (Row 2) | `GND` | Feeds main ground bus |
| **2** | ESP32-S3 `3V3` | **Hole `A23`** | **Right Red (`+`) Rail** (Row 23) | `3.3V` | Feeds main 3.3V bus |
| **3** | Power Bus Bridge (`+`) | **Right Red (`+`)** (Row 29) | **Right Red (`+`)** (Row 31) | `3.3V` | Bridges middle `+` rail break |
| **4** | Power Bus Bridge (`-`) | **Right Blue (`-`)** (Row 29) | **Right Blue (`-`)** (Row 31) | `GND` | Bridges middle `-` rail break |
| **5** | INMP441 `GND` | **Hole `A34`** | **Right Blue (`-`) Rail** (Row 34) | `GND` | Microphone ground |
| **6** | INMP441 `VDD` | **Hole `A35`** | **Right Red (`+`) Rail** (Row 35) | `3.3V` | Microphone 3.3V supply |
| **7** | INMP441 `SD` | **Hole `A36`** | **Hole `A18`** | **`GPIO 6`** | I2S audio data (`DIN`) |
| **8** | INMP441 `L/R` | **Hole `G34`** | **Right Blue (`-`) Rail** (Row 33) | `GND` | Selects Left I2S channel |
| **9** | INMP441 `WS` | **Hole `G35`** | **Hole `A20`** | **`GPIO 4`** | I2S word select (`WS`) |
| **10** | INMP441 `SCK` | **Hole `G36`** | **Hole `A19`** | **`GPIO 5`** | I2S bit clock (`SCK`) |
| **11** | OLED `VCC` (Pin 1) | **OLED `VCC`** (Female) | **Right Red (`+`) Rail** (Male) | `3.3V` | OLED 3.3V supply |
| **12** | OLED `GND` (Pin 2) | **OLED `GND`** (Female) | **Right Blue (`-`) Rail** (Male) | `GND` | OLED ground |
| **13** | OLED `SCK` (Pin 3) | **OLED `SCK`** (Female) | **Hole `A16`** (Male) | **`GPIO 15`** | I2C clock (`SCL`) |
| **14** | OLED `SDA` (Pin 4) | **OLED `SDA`** (Female) | **Hole `A17`** (Male) | **`GPIO 7`** | I2C data (`SDA`) |

> **Note:** Always verify the silkscreen labels (`VCC`, `GND`, `SCK`, `SDA`) printed on the back of your OLED PCB before connecting power—some 1.3" SH1106 modules swap Pin 1 (`GND`) and Pin 2 (`VCC`).

---

## 4. Portable Battery Power Wiring (TP4056 + MT3608)

> **Important:** Calibrate the MT3608 output voltage to **`5.00V – 5.10V`** using a multimeter *before* connecting `VOUT+` to the ESP32-S3. New MT3608 modules often ship preset above 12V. Never connect the USB-C cable while `VOUT+` is powering `Hole A3` unless a physical disconnect switch or Schottky diode is installed.

1. **18650 Holder → TP4056 Charger:**
   * Battery Red (`+`) → TP4056 **`B+`**
   * Battery Black (`-`) → TP4056 **`B-`**
2. **TP4056 → MT3608 Step-Up Converter:**
   * TP4056 **`OUT+`** → MT3608 **`VIN+`**
   * TP4056 **`OUT-`** → MT3608 **`VIN-`**
3. **MT3608 → Breadboard (After Setting Output to 5.0V):**
   * MT3608 **`VOUT+`** → **Hole `A3`** (ESP32-S3 `5V` pin)
   * MT3608 **`VOUT-`** → **Right Blue (`-`) Rail** (`GND`)

---

## 5. Step-by-Step Breadboard Assembly Guide

### Step 1: Solder Header Pins
1. Solder the two 22-pin header strips onto the **ESP32-S3-N16R8** (pins pointing down, chip/USB-C facing up).
2. Solder the 6-pin header strip onto the **INMP441** module (pins pointing down away from the circular acoustic port hole).
3. Inspect all joints for smooth concave solder fillets and ensure zero solder bridges exist between adjacent pins (`3V3`, `GND`, `GPIO 4`, `5`, `6`, `7`, `15`).

### Step 2: Seat Modules on the Breadboard
1. Press the **ESP32-S3-N16R8** firmly across the center gap into **Columns `J` and `B`**, **Rows `2–23`** (top-right `UART` port at Row 2).
2. Press the **INMP441** across the center gap into **Columns `F` and `B`**, **Rows `34–36`**.

### Step 3: Wire Power Rails & Rail Bridges
1. Connect **Hole `A2`** (`GND`) → **Right Blue (`-`) Rail** (Wire 1).
2. Connect **Hole `A23`** (`3V3`) → **Right Red (`+`) Rail** (Wire 2).
3. Bridge **Right Red (`+`) Row 29** → **Right Red (`+`) Row 31** (Wire 3).
4. Bridge **Right Blue (`-`) Row 29** → **Right Blue (`-`) Row 31** (Wire 4).

### Step 4: Wire the INMP441 Microphone & 1.3" SH1106 OLED
1. Connect the 6 INMP441 pins (`Wires 5–10` in the table above), keeping **Hole `A21` (`RST`)** completely unobstructed.
2. Connect the 4 Male-to-Female OLED wires (`Wires 11–14`) to `3.3V`, `GND`, `A16` (`GPIO 15`), and `A17` (`GPIO 7`).

### Step 5: Power-On & Continuity Verification
1. With USB-C disconnected, check continuity between the **Right Red (`+`)** and **Right Blue (`-`)** rails to confirm zero short circuits.
2. Plug a USB-C data cable into the top-right **`UART`** port: the ESP32-S3 power LED illuminates steadily and both the OLED and INMP441 remain cool at room temperature.

---

## 6. Firmware Configuration & Flashing (`78/xiaozhi-esp32`)

In `main/boards/bread-compact-wifi/config.h`:

```cpp
// 1.3" SH1106 I2C OLED (128x64)
#define DISPLAY_SDA_PIN GPIO_NUM_7
#define DISPLAY_SCL_PIN GPIO_NUM_15
#define DISPLAY_WIDTH   128
#define DISPLAY_HEIGHT  64
#define SH1106

// INMP441 I2S Simplex Microphone
#define AUDIO_I2S_METHOD_SIMPLEX
#define AUDIO_I2S_MIC_GPIO_WS   GPIO_NUM_4
#define AUDIO_I2S_MIC_GPIO_SCK  GPIO_NUM_5
#define AUDIO_I2S_MIC_GPIO_DIN  GPIO_NUM_6

// Reserved Speaker Pins (Kept clear of GPIO 7 & GPIO 15)
#define AUDIO_I2S_SPK_GPIO_DOUT GPIO_NUM_16
#define AUDIO_I2S_SPK_GPIO_BCLK GPIO_NUM_17
#define AUDIO_I2S_SPK_GPIO_LRCK GPIO_NUM_18
```

### Flashing Prebuilt Firmware
Flash `releases/bread-compact-wifi_hala-watchdog-ui_20261205-215923.bin` at offset **`0x0`**:

```powershell
python -m esptool --chip esp32s3 -p COM6 -b 460800 --before default-reset --after hard-reset write-flash --flash-mode dio --flash-size 16MB --flash-freq 80m 0x0 releases/bread-compact-wifi_hala-watchdog-ui_20261205-215923.bin
```

![SH1106 OLED Live State Demo](assets/hala_oled_demo.gif)

---

## 7. Hala Companion (`HalaCompanion.exe` & Hala Hub)

![Hala Hub Desktop & Mobile Preview](assets/hala_hub_preview.gif)

Run **`companion/HalaCompanion.exe`** on any Windows 10/11 PC (**no Python or pip required!**) or `python companion/tcp_audio_player.py`:

- **12 Mbps Native USB-CDC Audio** (`COMx` on the ESP32 `USB` port) + automatic Wi-Fi TCP `8001` fallback
- **Hala Hub (`http://localhost:8080/`):** Responsive obsidian/glass UI for desktop & mobile phone on your LAN
  - **Direct Song & Music Streaming:** Ask Jarvis to play *any* song — streams directly to the ESP32 via `yt-dlp` (with YouTube Music fallback)
  - **Live Web & Social Search:** Real-time DuckDuckGo web results/snippets + quick launchers for **Instagram, Facebook, TikTok, X, Reddit, LinkedIn, YouTube, GitHub**
  - **Voice FX & Sleep Mode:** Rain, Ocean, Night, Fireplace, Deep Hum, Forest + custom uploads, `Sleep Vol`, `Tone Hz`, `Voice FX`, `FX Mix %`, `Voice Pace`
  - **Prayer Times & Azan Reminder:** Live Aladhan prayer schedule + automatic Azan chime
  - **Azkar Mode:** Morning, Evening, and Sleep Azkar by voice
  - **Online Radio:** Search & stream live stations via Radio Browser API (press **`BOOT`** on ESP32 to stop)
  - **Hala Library & PC Control:** Books/PDFs/webpages/music + Windows app/media/window/mouse/keyboard/Qwen control

---

## 8. Repository Structure

```text
Hala-ESP32/
├── assets/         # Hardware hero banner & breadboard wiring diagram
├── companion/      # HalaCompanion.exe (standalone) + Python bridge scripts
├── docs/           # Hala_Complete_Guide.pdf
├── firmware/       # Custom xiaozhi-esp32 source overrides & sdkconfig
├── releases/       # Ready-to-flash 16MB merged .bin images
├── .gitignore
└── README.md
```
