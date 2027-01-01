# Orange Pi Zero 2W + PCM5102A I2S DAC — definitive pinout

Researched 2026-12-20. This is the wiring used by the
`orangepi_zero2w_pcm5102a` image and its device-tree patch.

## Short answer

For the common **GY-PCM5102 / purple PCM5102A I2S DAC module**, with the
image's default `soundcard-mach,mclk-fs = <0>` (PCM5102A internal PLL from
BCK):

| Orange Pi Zero 2W 40-pin header | H618 ball / mux | Official Orange Pi schematic net | PCM5102A module pin |
|---|---|---|---|
| pin 2 (or 4), 5 V | — | `VCC-5V` | `VIN` (board has 3.3 V LDOs) |
| pin 6 (or 9/14/20/25/30/34/39), GND | — | `GND` | `GND` |
| pin 12 | PI1, function 4 = `H_I2S0_BCLK` | `PCM_CLK` | `BCK` (bit clock) |
| pin 35 | PI2, function 4 = `H_I2S0_LRCK` | `PCM_FS` | `LCK` / `LRCK` (word clock) |
| pin 40 | PI3, function 4 = `H_I2S0_DOUT0` | `PCM_DOUT` | `DIN` (DAC data input) |
| DAC `SCK` → GND | — | — | `SCK` (system clock) |
| pin 38 | PI4, function 4 = `H_I2S0_DIN0` | `PCM_DIN` | **not connected** |
| pin 29 | PI0, function 4 = `H_I2S0_MCLK` | `GPIO` (net `PI0`) | **not connected by default** |

The two non-obvious points that cause most failed builds:

1. **The Orange Pi schematic's `PCM_CLK` on pin 12 is the I2S bit clock
   (`BCK`), not the DAC's `SCK` system clock.** The DAC's `SCK` (MCLK) is
   the H618 `H_I2S0_MCLK` on PI0 (pin 29), and the default image leaves it
   off and relies on the PCM5102A's internal BCK-referenced PLL.
2. **The DAC's `DIN` goes to the Orange Pi's `PCM_DOUT` (pin 40, PI3).**
   Pin 38 (`PI4` / `PCM_DIN`) is the SoC's data input and is unused with a
   PCM5102A.

For the default internal-PLL mode, the DAC `SCK` must be at GND. On
GY-PCM5102 boards this is usually the `SCK=GND` solder jumper on the module
near the SCK pin (component side on the board shown in the macsbug
schematic; some clones put it on the back); if that jumper is open, wire
the module's `SCK` pin to GND or bridge it. Do not leave `SCK` floating.

### Optional MCLK mode

If the module is not strapped for the internal PLL (or an external master
clock is preferred):

1. Open/remove the module's `SCK=GND` link.
2. Wire Orange Pi pin 29 (PI0 / `H_I2S0_MCLK`) to the DAC's `SCK`.
3. Change the machine node in the board DT from
   `soundcard-mach,mclk-fs = <0>;` to
   `soundcard-mach,mclk-fs = <256>;` (the AHUB driver then drives MCLK at
   256 fS: 11.2896 MHz for 44.1 kHz, 12.288 MHz for 48 kHz).

Do not do both: PI0 MCLK and a grounded `SCK` jumper at the same time
would fight each other.

## Onboard Bluetooth PCM (UWE5622/AW859A) on I2S2

Not on the 40-pin header: the board wires the UWE5622 Bluetooth PCM pins to
H616 port G, function 2 (`i2s2`):

| H616 ball | Board net | UWE5622 signal | Direction |
|---|---|---|---|
| PG11 | `BT-PCM-CLK` | PCM bit clock | SoC -> BT |
| PG12 | `BT-PCM-SYNC` | PCM frame/word sync | SoC -> BT |
| PG13 | `BT-PCM-DIN` | PCM data in | SoC -> BT |
| PG14 | `BT-PCM-DOUT` | PCM data out | BT -> SoC |

The `btpcm` card uses these four pins. On this board the UWE5622 drives its
own PCM clocks as master (~256 kHz BCLK, 8 kHz LRCK, 16-bit stereo-framed
slots), so the H616 is the bit/frame consumer (`frame-master` and
`bitclock-master` point at the codec node), with `slot-width = <16>` and
`soundcard-mach,frame-inversion` because the controller's LRCK edge is
opposite AHUB slot 0. PG10 (`H_I2S2_MCLK`) is not part of the Bluetooth PCM
nets on this board. HFP CVSD calls are 8 kHz mono S16_LE; the helper captures
mono from slot 0 and duplicates uplink samples into both 16-bit slots while
the kernel SCO socket carries only the call lifetime.

## Header orientation and physical locations

Top view of the Orange Pi Zero 2W with the 40-pin header along the bottom
edge, the 24-pin FPC connector on the left and the microSD slot on the
right:

- The header is 2×20; **odd pins are the inner row** (towards the SoC) and
  **even pins are the outer/board-edge row**.
- **Pin 1 is the square pad at the microSD end of the inner row.** Pin 2 is
  the outer-row pad immediately beside it at the microSD end.
- Pin numbers increase from the microSD end towards the 24-pin FPC end:
  inner row 1, 3, 5 … 39; outer row 2, 4, 6 … 40.
- So pin 39/40 are at the 24-pin FPC end, not pin 1/2. Do not assume the
  Raspberry Pi Zero 2 W pinout; the electrical pinout is different even
  though the 40-pin mechanical footprint is the same.

Used pins in this project:

- **Pin 2** = 5 V (outer row, microSD end), **pin 4** also 5 V.
- **Pin 6** = GND (outer row, third from microSD end); other grounds are
  pins 9, 14, 20, 25, 30, 34, 39.
- **Pin 12** = PI1 / `H_I2S0_BCLK` (outer row, sixth from microSD end).
- **Pin 29** = PI0 / `H_I2S0_MCLK` (inner row, sixth from FPC end; optional).
- **Pin 35** = PI2 / `H_I2S0_LRCK` (inner row, third from FPC end).
- **Pin 38** = PI4 / `H_I2S0_DIN0` (outer row, second from FPC end; unused).
- **Pin 40** = PI3 / `H_I2S0_DOUT0` (outer row, leftmost/FPC end).

All header GPIOs are 3.3 V logic, directly connected to the H618 with no
level shifters. Pins 1 and 17 are 3.3 V; pins 2 and 4 are the 5 V rail
(same rail as the USB-C VBUS pins, with no fuse or series diode). Only the
I2C pins 3/5 have onboard 10 kΩ pull-ups. Do not apply 5 V to PI/PCM pins.

## PCM5102A module (GY-PCM5102) details

### 6-pin I2S/power header (labelled on the module)

Common GY-PCM5102 silkscreen order, top to bottom in the usual orientation:
`SCK`, `BCK`, `DIN`, `LCK`, `GND`, `VIN`. Clones may reverse or reorder the
header, so wire by the printed labels.

- **VIN**: 3.3 V–5 V on GY-PCM5102 boards; schematic has ME6211C33 3.3 V
  LDOs for the PCM5102A's 3.3 V rails. Feeding 5 V from Orange Pi pin 2/4
  is recommended. A bare/minimal board with no regulator must get **3.3 V
  only** (Orange Pi pins 1 or 17) — check the board before applying 5 V.
- **SCK, BCK, LCK, DIN**: 3.3 V CMOS I2S inputs, PCB series resistors
  (22 Ω) on the common board.
- Analog output is the 3.5 mm jack (line level, about 2.1 Vrms ground
  centered); it is not a speaker amplifier.

### Back-side solder jumpers on GY-PCM5102

Rows `H1L`–`H4L` select low (GND) or high (3.3 V) for the option pins:

| Jumper | Signal | Low (GND) | High (3.3 V) | Typical factory default |
|---|---|---|---|---|
| H1L | FLT | normal latency | low latency | GND / normal latency |
| H2L | DEMP | de-emphasis off | de-emphasis on (44.1 kHz) | GND / off |
| H3L | XSMT | soft mute | soft un-mute | 3.3 V / un-mute |
| H4L | FMT | I2S | left-justified | GND / I2S |

Also on the module: the separate `SCK=GND` solder jumper near the SCK pin
(tying the DAC's SCK to GND for the internal PLL). Verify these on the
actual board; some clones ship with jumpers open or in a different state.
If `XSMT` is low the DAC stays muted; if `FMT` is high while the SoC
outputs I2S, audio is garbled or silent.

**Important clone caveat (seen on hardware):** many GY-PCM5102 clones ship
with **all** of H1L–H4L and `SCK=GND` left unbridged/open. In that state
`FMT` and `XSMT` float and the chip produces no clean output; touching the
back pads with a finger can briefly bias them and produce a dirty/humming
tone. Bridge the straps before judging the driver:

- H1L (FLT) → low/GND (normal latency)
- H2L (DEMP) → low/GND (de-emphasis off)
- H3L (XSMT) → high/3.3 V (un-mute)
- H4L (FMT) → low/GND (I2S)
- `SCK=GND` → bridged, unless using the optional PI0 MCLK mode above

The same signals are on the 9-pin header (`FLT`, `DEMP`, `XSMT`, `FMT`,
`A3V3`, `AGND`), so you can verify the settings with temporary jumper
wires first: FLT/DEMP/FMT to AGND, XSMT to A3V3, and the module's SCK pin
to GND. Do not connect Pi pin 29 to SCK while `SCK=GND` is bridged.

### 9-pin option/analog header

Silkscreen order on the common GY board (back side, left-to-right in the
usual orientation): `LROUT`, `AGND`, `ROUT`, `AGND`, `A3V3`, `FMT`,
`XSMT`, `DEMP`, `FLT`. The same signals are broken out to the pads for the
H1L–H4L jumpers. `A3V3` is the module's 3.3 V rail; `AGND` is analog
ground.

The PCM5102A chip itself is a 20-pin device (TI SLAS859C):

| Pin | Name | Pin | Name |
|---|---|---|---|
| 1 | CPVDD | 11 | FLT |
| 2 | CAPP | 12 | SCK |
| 3 | CPGND | 13 | BCK |
| 4 | CAPM | 14 | DIN |
| 5 | VNEG | 15 | LRCK |
| 6 | OUTL | 16 | FMT |
| 7 | OUTR | 17 | XSMT |
| 8 | AVDD | 18 | LDOO |
| 9 | AGND | 19 | DGND |
| 10 | DEMP | 20 | DVDD |

## Full Orange Pi Zero 2W 40-pin header

Official manual v1.3 table, with H618 mux additions from the H616/H618
datasheet and Linux pinctrl. "L#": Linux global GPIO number (bank × 32 +
pin; PI0 = 256).

| Pin | Signal | L# | Pin | Signal | L# |
|---:|---|---:|---:|---|---:|
| 1 | 3.3 V | — | 2 | 5 V | — |
| 3 | PI8 / TWI1-SDA | 264 | 4 | 5 V | — |
| 5 | PI7 / TWI1-SCL | 263 | 6 | GND | — |
| 7 | PI13 / PWM3 / UART4_TX | 269 | 8 | PH0 / UART0_TX (debug) | 224 |
| 9 | GND | — | 10 | PH1 / UART0_RX (debug) | 225 |
| 11 | PH2 / UART5_TX | 226 | 12 | **PI1 / I2S0_BCLK** | 257 |
| 13 | PH3 / UART5_RX | 227 | 14 | GND | — |
| 15 | PI5 / TWI0_SCL / UART2_TX | 261 | 16 | PI14 / PWM4 / UART4_RX | 270 |
| 17 | 3.3 V | — | 18 | PH4 | 228 |
| 19 | PH7 / SPI1_MOSI | 231 | 20 | GND | — |
| 21 | PH8 / SPI1_MISO | 232 | 22 | PI6 / TWI0_SDA / UART2_RX | 262 |
| 23 | PH6 / SPI1_CLK | 230 | 24 | PH5 / SPI1_CS0 | 229 |
| 25 | GND | — | 26 | PH9 / SPI1_CS1 | 233 |
| 27 | PI10 / TWI2-SDA / UART3_RX | 266 | 28 | PI9 / TWI2-SCL / UART3_TX | 265 |
| 29 | PI0 / I2S0_MCLK (optional) | 256 | 30 | GND | — |
| 31 | PI15 | 271 | 32 | PI11 / PWM1 | 267 |
| 33 | PI12 / PWM2 | 268 | 34 | GND | — |
| 35 | **PI2 / I2S0_LRCK** | 258 | 36 | PC12 | 76 |
| 37 | PI16 | 272 | 38 | PI4 / I2S0_DIN0 (unused) | 260 |
| 39 | GND | — | 40 | **PI3 / I2S0_DOUT0** | 259 |

H618 PI0–PI4 alternate functions (function 4 is I2S0):

| Ball | Function 2 | Function 3 | Function 4 | Function 5 | Function 6 |
|---|---|---|---|---|---|
| PI0 | RGMII_RXD3/RMII_NULL | DMIC_CLK | **H_I2S0_MCLK** | HDMI_SCL | PI_EINT0 |
| PI1 | RGMII_RXD2/RMII_NULL | DMIC_DATA0 | **H_I2S0_BCLK** | HDMI_SDA | PI_EINT1 |
| PI2 | RGMII_RXD1/RMII_RXD1 | DMIC_DATA1 | **H_I2S0_LRCK** | HDMI_CEC | PI_EINT2 |
| PI3 | RGMII_RXD0/RMII_RXD0 | DMIC_DATA2 | **H_I2S0_DOUT0** | H_I2S0_DIN1 | PI_EINT3 |
| PI4 | RGMII_RXCK/RMII_NULL | DMIC_DATA3 | **H_I2S0_DIN0** | H_I2S0_DOUT1 | PI_EINT4 |

## Sources checked

- **Orange Pi Zero 2W User Manual v1.3** (Allwinner H618, 2024-10-15),
  section 3.17 "40 Pin Interface pin description", printed p. 131–132;
  also section 2.9 (5 V pins) and the board photo showing pin 1/2 and
  39/40 at the microSD/FPC ends:
  <https://cdn.promelec.ru/upload/items/2026/10/22/OrangePi_Zero2w_H618_User%20Manual_v1.3.pdf>
  and the Orange Pi wiki page:
  <http://www.orangepi.org/orangepiwiki/index.php/Orange_Pi_Zero_2W>
- **Orange Pi Zero 2W schematic, Rev 1.0, 2023-09-26, sheet 5**
  ("ORANGEPI Zero 2W / 09 HDMI/TF/GPIO40/IO18"), 40-pin connector DP40,
  nets `PI0`, `PI1/PCM_CLK`, `PI2/PCM_FS`, `PI3/PCM_DOUT`,
  `PI4/PCM_DIN`, `VCC-5V`, `VDD33`, `GND`; sheet 6 confirms Pins 2/4
  are the same `VCC-5V` net as both USB-C VBUS pins:
  official Google Drive links from the Orange Pi wiki:
  <https://drive.google.com/file/d/1qHSjTOwCahCU6UsTiKuX7-MC0GXugBHZ/view>
  (schematic, sheet 5 reproduced at
  <https://deepbluembedded.com/orange-pi-zero-2w-pinout-datasheet-schematic/>).
- **Allwinner H616 User Manual, Rev 1.0**, section 9, Table 9-19 "PI
  Multiplex Function Select" and the PI_CFG register descriptions
  (PI0_SELECT = 100: `H_I2S0_MCLK`, PI1 = `H_I2S0_BCLK`, PI2 =
  `H_I2S0_LRCK`, PI3 = `H_I2S0_DOUT0`, PI4 = `H_I2S0_DIN0`), plus
  section 9.6.5 (PI configuration registers).
- **Linux mainline pinctrl** `drivers/pinctrl/sunxi/pinctrl-sun50i-h616.c`:
  PI0 "i2s0" /* MCLK */, PI1 "i2s0" /* BCLK */, PI2 "i2s0" /* SYNC */,
  PI3 "i2s0_dout0" /* DO0 */, PI4 "i2s0_din0" /* DI0 */.
- **TI PCM5102A datasheet**, SLAS859C: pin functions (SCK pin 12, BCK
  pin 13, DIN pin 14, LRCK pin 15, FMT pin 16, XSMT pin 17), 9.3.2
  audio serial interface, 9.3.3 XSMT, 9.3.5.2 external SCK, 9.3.5.3
  BCK PLL / 3-wire operation (SCK held at ground for 16 LRCK periods;
  BCK = 32/64 fS for 44.1/48 kHz), and supply limits (3.3 V chip rails):
  <https://www.ti.com/lit/ds/symlink/pcm5102a.pdf>
- **GY-PCM5102 module schematic** (macsbug, 2021-02-19): 6-pin I2S
  header, 9-pin option header, H1L–H4L jumper table and default states,
  ME6211C33 3.3 V regulators, `SCK=GND` jumper:
  <https://macsbug.wordpress.com/wp-content/uploads/2021/02/pcm5102a_dac_schematic.pdf>
- **Community confirmation on this exact board**: DietPi forum
  "Orangepi Zero 2w compact sound box ... PCM5102A via i2s" (Totof,
  2025-07-24/11-22) gives the same PI0/PI1/PI2/PI3 mapping and confirms
  stereo PCM5102A operation; the follow-up thread "OrangePi Zero 2w and
  I2S: only left channel" (2025-09) confirms Totof's PCM5102A setup with
  `mclk-fs = <0>` works in stereo. Armbian forum "enable i2s on Orange pi
  zero 2w" has the same `PI0..PI4` pinctrl functions.
