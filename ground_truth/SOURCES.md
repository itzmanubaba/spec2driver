# Ground-truth provenance (Gate 3 reference register maps)

Each `ground_truth/<chip>.json` is a complete `RegisterMapIR` (validated by `tests/test_ground_truth_files.py`). Every one
was transcribed from the exact datasheet PDF listed below (the file `scripts/fetch_datasheets.py` downloads and hashes into
`datasheets/manifest.json`). Register addresses were then cross-checked against the open-source driver or vendor header listed
for each chip (results below). `source_page` values are
**1-indexed page numbers in that downloaded PDF**, not printed page numbers.

This file covers the 8 chips in this batch plus pca9685. `bme280.json` and `ina219.json` are maintained separately.

## Per-chip sources

| chip | datasheet (as fetched) | sha256 | revision | driver cross-check | registers |
|---|---|---|---|---|---|
| bmp280 | https://www.bosch-sensortec.com/media/boschsensortec/downloads/datasheets/bst-bmp280-ds001.pdf | `473ff27d9df698b4757e36b36209f83b9f637b592c999d5fabe2a9453a488da6` | BST-BMP280-DS001-26, rev 1.26 (Oct 2021) | `bmp280-ehal` (copterust/bmp280) | 35 |
| ads1115 | https://www.ti.com/lit/ds/symlink/ads1115.pdf | `eefff4d412ce2dcd7e659f47238edc9b2fa02e5971f2625af730502033701834` | SBAS444E (Dec 2024) | `ads1x1x` (eldruin) | 4 |
| mpu6050 | https://cdn.sparkfun.com/datasheets/Sensors/Accelerometers/RM-MPU-6000A.pdf | `ccaa6312b9d86a9da79e26e511101e1150dc85a48255600010a854369cf7c05d` | RM-MPU-6000A-00 Rev 4.0 (03/09/2012) | `mpu6050` (juliangaal) | 84 |
| mcp23017 | https://ww1.microchip.com/downloads/aemDocuments/documents/APID/ProductDocuments/DataSheets/MCP23017-Data-Sheet-DS20001952.pdf | `63cb5f2bec44434cdeeada1790d0316c9dc06b33febb489ad87bb0e2d540496a` | DS20001952D | `mcp23017` (lucazulian) | 22 |
| lsm6ds3 | https://cdn.sparkfun.com/assets/learn_tutorials/4/1/6/DM00133076.pdf | `ec33c24904ddeeb246f04cdf714af5d0ebaacb637c9936f45bb9b3963f88af51` | DocID026899 Rev 4 (Apr 2015) | ST `lsm6ds3-pid` `lsm6ds3_reg.h` (addresses and bitfields; the C header the Rust `lsm6ds3` crates mirror; no Rust crate fetched) | 86 |
| adxl345 | https://people.ece.ubc.ca/edc/7660.jan2018/ADXL345.pdf | `889e63f7503a0115054f9cbc5bdcdf175e549dabb629fa688167cb4dcbf80c74` | Rev. E | `adxl343` crate register map (NeoBirth/ADXL343.rs; ADXL343 and ADXL345 share the map; no `adxl345` crate fetched) | 30 |
| lis3dh | https://cdn-learn.adafruit.com/assets/assets/000/085/846/original/lis3dh.pdf | `852bfcf1a993f04cc147f26a26612a22fdc307c234f3e53d2c24c850ad421533` | DocID17530 Rev 2 (Dec 2016) | `lis3dh` (BenBergman/lis3dh-rs); ST `lis3dh-pid` `lis3dh_reg.h` (bitfields) | 42 |
| ds3231 | https://cdn-shop.adafruit.com/product-files/3013/DS3231.pdf | `5ead8440e491059cf9fa20d0c1bd00793dcefef014d7cbdd55577417012d4c82` | 19-5170 Rev 10 | `ds323x` (eldruin) | 19 |
| pca9685 | https://cdn-shop.adafruit.com/datasheets/PCA9685.pdf | `237d47f339cac4c3a0d56a5f0b4d3c93df71e3eb43f36ac57ea4ff38e6b2e585` | Rev. 4 (16 Apr 2015) | none (no crate ref; PDF only) | 75 |

Mirrors: st.com and analog.com block automated downloads (bot-wall stalls and HTTP/2 resets, also from alternate hosts).
invensense.tdk.com now serves HTML. For these chips an unmodified manufacturer PDF was fetched from a reputable mirror;
`datasheets/sources.json` records the official URL as a fallback.

## Automated cross-check results (register addresses, then bitfields)

Driver constants were fetched as plain text and regex-parsed; no driver code was executed.

- **lis3dh:** all 42 driver register addresses match the GT exactly; only names differ (`CTRL1` vs `CTRL_REG1`). Bitfield spans
  match ST's `lis3dh_reg.h` for 27 of 28 registers. The one difference is CTRL_REG2 bits 2:0, which ST groups as `hp[2:0]`.
  The datasheet names them HPCLICK / HP_IA2 / HP_IA1, so the GT keeps three 1-bit fields.
- **bmp280:** the `bmp280-ehal` (copterust/bmp280) `Register` enum agrees with the GT: id 0xD0, reset 0xE0, status 0xF3,
  ctrl_meas 0xF4, config 0xF5, press 0xF7 (burst start of 0xF7–0xFC) and calib00 0x88 (burst start of the calibration
  block). It also checks chip id 0x58 and writes the 0xB6 soft-reset value. The crate does not list each calibration byte
  or 0xF8–0xFC separately; those come from the datasheet only.
- **ads1115:** all 4 addresses match `ads1x1x`.
- **adxl345:** all 30 addresses match the ADXL343 register table.
- **mcp23017:** all 22 BANK=0 addresses match the crate.
- **ds3231:** all 14 timekeeping/control addresses match `ds323x`. Its extra `0x13 TEMP_CONV` belongs to the DS3232/DS3234
  and is not in the DS3231 datasheet.
- **mpu6050:** all driver addresses present except `0x20 MOT_DUR`. That register appears in older MPU-6050 maps but not in
  RM-MPU-6000A Rev 4.0, so it is excluded here.
- **lsm6ds3:**
  - All main-bank addresses in ST's `lsm6ds3_reg.h` are present.
  - 33 registers match the header's bitfield spans exactly.
  - Where the header groups bits the datasheet names individually, the GT follows the datasheet:
    - ORIENT_CFG_G SignX/Y/Z_G
    - CTRL2_G FS_G[1:0] + FS_125
    - CTRL6_C TRIG_EN/LVLen/LVL2_EN
    - SENSORHUBn_REG
  - The header omits MODE3_EN and EV_BOOT; the datasheet documents both.
  - CTRL7_G differs from the header. The rendered datasheet table on PDF page 57 was checked: G_HM_MODE b7, HP_G_EN b6,
    HPCF_G[1:0] b5:4, HP_G_RST b3, ROUNDING_STATUS b2. The GT follows it.

## Conventions (same rules the Stage 2 extraction prefix uses)

- **Hex:** uppercase with a `0x` prefix (`0x0F`, `0x8583`). Access maps R→RO, W→WO, R/W→RW.
- **Registers:** every documented functional register in the datasheet's register map.
  - Reserved, "do not modify" and undocumented addresses are excluded.
  - Multi-byte outputs are separate 8-bit registers when the datasheet lists them separately (MPU6050 ACCEL_XOUT_H 0x3B /
    ACCEL_XOUT_L 0x3C; LIS3DH OUT_X_L/OUT_X_H).
  - ADS1115 registers are true 16-bit registers (`width_bits: 16`, big-endian).
- **Fields:** follow the datasheet's bit diagram / field table literally.
  - Consecutive bits that share a name with an index suffix (ODR3..ODR0, FTH_11..FTH_8, D7..D0) form one span.
  - Bits named individually (TAP_X/TAP_Y/TAP_Z, SignX_G…) are separate 1-bit fields.
  - Reserved / fixed `0`/`1` bits are never emitted as fields.
  - Registers whose datasheet section has no named bit diagram get `fields: []`. Examples: ADXL345 THRESH_TAP / DATAX0,
    LIS3DH OUT_X_L, ID registers whose diagram only shows the fixed value bits.
- **Reset values:** `reset_value` is the datasheet POR / default value. It is `null` where the datasheet gives none: ST
  "output" registers, BMP280 calibration bytes ("individual"), DS3231 alarm registers, and DS3231 STATUS (POR `1000 1XXX`).
- **Access conflicts:** when a summary map conflicts with the register's detail section, the detail section wins and the
  `description` notes it (MPU6050 SIGNAL_PATH_RESET = WO, FIFO_COUNTH/L = RO).
- **Field names:** lowercase and never Rust keywords. For example, LIS3DH REFERENCE uses `reference`, and BMP280's `mode` is
  `power_mode`. The Gate 3 scorer compares bit spans, not names.

## Chip-specific modelling decisions

- **bmp280:** includes calib00…calib23 (0x88–0x9F) as 8-bit RO registers. They are documented byte-by-byte in Table 17
  (PDF p.21) and in memory-map Table 18. 0xA0/0xA1 are excluded because Table 17 marks them reserved. RESET (0xE0) is WO per
  the memory map. Chip ID 0xD0 = 0x58.
  - **Coordination note for `bme280.json`:** BME280 has the same calibration-byte layout. Whether it includes its calibration
    bytes (0x88–0xA1, 0xE1–0xE7) should match this choice so the two Bosch chips are scored consistently.
- **ads1115:**
  - The write-only Address Pointer register has no address, so it is excluded.
  - CONFIG resets to 0x8583.
  - There is no ID register, so `chip_id_check` is null.
  - The init sequence writes CONFIG = 0x8483 (continuous, ±2.048 V, 128 SPS, comparator off).
- **mpu6050:**
  - The source is the RM-MPU-6000A register-map document; the product spec has no register map.
  - Reset values are 0x00 except PWR_MGMT_1 = 0x40 and WHO_AM_I = 0x68, per section 3.
  - The WHO_AM_I field is [6:1].
  - GYRO_CONFIG XG/YG/ZG_ST bits come from the detail section on p.14; the summary map shows them as `-`.
  - The init sequence wakes the device (PWR_MGMT_1 = 0x00).
- **mcp23017:**
  - Uses IOCON.BANK = 0 addressing (0x00–0x15).
  - IOCON appears at both 0x0A and 0x0B, which are the same physical register; they are named IOCONA / IOCONB.
  - INTF and INTCAP are RO. Each port register is a single [7:0] field, following the datasheet field table `bit 7-0 IO<7:0>`.
- **lsm6ds3:**
  - Main register bank only, 0x01–0x6B.
  - The embedded-functions bank (selected by FUNC_CFG_ACCESS.FUNC_CFG_EN, 0x02–0x32) reuses addresses and is deliberately
    excluded.
  - WHO_AM_I 0x0F = 0x69. The I2C address is 0x6A/0x6B and multi-byte data is little-endian.
- **adxl345:**
  - Modelled for the SPI interface, as the manifest specifies: `spi_read_mask` 0x80, `address_bits` 8.
  - SPI multi-byte transfers also set bit 0x40 (MB bit). The IR schema has no field for it, so it is noted in the DATAx
    register descriptions.
  - DEVID 0x00 = 0xE5; BW_RATE resets to 0x0A and INT_SOURCE to 0x02.
- **lis3dh:**
  - SPI, `spi_read_mask` 0x80. The MS (auto-increment) bit is 0x40.
  - Uses Rev 2 of the datasheet, which adds CTRL_REG0 (0x1E, reset 0x10); Rev 1 does not have it.
  - WHO_AM_I 0x0F = 0x33. CTRL_REG1 resets to 0x07.
- **ds3231:**
  - 0x00–0x12, I2C address 0x68.
  - Time/date POR values are 01/01/00 01 00:00:00 (p.10). CONTROL POR is 0x1C. Temperature registers default to 0 °C.
  - There is no ID register, so `chip_id_check` is null.

## Confidence and what was not independently verified

- **High:** register addresses, access and reset values for all 8 chips. They come from each datasheet's summary table and
  were address-cross-checked against an independent driver.
- **High:** bitfield spans for bmp280, ads1115, mcp23017, ds3231, adxl345 and lis3dh. These are small maps, read from detail
  tables.
- **Medium-high:** mpu6050 and lsm6ds3 bitfields.
  - Most were extracted programmatically from the PDF tables (PyMuPDF table and geometry parsing), then corrected by hand
    where cells merged.
  - lsm6ds3 was checked against ST's C header (differences explained above).
  - No rendered-page visual check was done for every mpu6050 bit diagram.
- **Page citations:** `source_page` is the page holding each register's detail section or table, located by text search in
  the fetched PDF. Pages were not visually confirmed one by one.

## pca9685 (added from the parallel `wave2-codegen` branch)

Transcribed by an agent from the same NXP datasheet PDF the corpus uses (identical SHA-256). Judgment calls:
TestMode 0xFF is excluded (Table 4 footnote [2]: "Reserved. Writes to this register may cause unpredictable
results"); ALL_LED_* are WO (Table 8 "W only"); ALL_LED_ON_H/OFF_H reset 0x10 follows Table 8's literal default.
The production prediction scores register F1 0.993 against it; the only disagreement is 0xFF.
