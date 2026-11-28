# Spec 04 — Deterministic `#![no_std]` Rust Codegen Contract

## 1. Zero-Token Codegen Philosophy
Stage 3 (`src/spec2driver/codegen.py`) uses **pure deterministic Jinja2 templates**—zero LLM calls. This eliminates boilerplate syntax bugs, cuts output token spend dramatically, and guarantees every generated crate adheres to a clean, idiomatic embedded Rust API.

---

## 2. Generated Workspace & Crate Layout
```text
generated_crates/
├── Cargo.toml                     # Workspace root listing all passing chip crates
└── <chip_id>/
    ├── ir.json                    # Final verified RegisterMapIR snapshot
    ├── Cargo.toml                 # #![no_std] crate manifest
    ├── src/
    │   ├── lib.rs                 # Driver<BUS>, Error<E>, new(), verify_chip_id(), init(), read/write
    │   └── regs.rs                # Register enum, address consts, reset consts, typed bitfield structs
    └── tests/
        └── bus_sim.rs             # Gate 1b + Gate 2 embedded-hal-mock test suite
```

### Cargo Dependencies (`templates/crate_Cargo.toml.j2`)
```toml
[package]
name = "spec2driver-{{ chip_id }}"
version = "0.1.0"
edition = "2021"

[dependencies]
embedded-hal = "1.0"

[dev-dependencies]
embedded-hal-mock = { version = "0.11", features = ["eh1"] }
```
> **IMPORTANT:** `embedded-hal-mock` `0.11` requires `features = ["eh1"]` to expose `embedded_hal_mock::eh1::{i2c, spi}`. Verify exact API paths against `cargo test` in Wave 2 before running any API calls!

---

## 3. `src/regs.rs` Contract
- `#![no_std]` compatible (no `std` imports).
- `pub enum Register` with `#[repr(u8)]` (if `address_bits == 8`) or `#[repr(u16)]` (if `address_bits == 16`), deriving `Debug, Clone, Copy, PartialEq, Eq`.
- Each register has:
  - `pub const ADDR: u8` (or `u16`)
  - `pub const RESET: u8` / `u16` / `u32` (when `reset_value` is not null)
  - `pub const WIDTH_BITS: u8`
- For every register with `fields`, generate a typed bitfield wrapper struct `pub struct <PascalRegName>Bits(pub <RawType>);`:
  - `pub const fn from_raw(raw: <RawType>) -> Self`
  - `pub const fn raw(self) -> <RawType>`
  - For each field with `[msb, lsb]` (bit width `w = msb - lsb + 1`, mask `m = ((1u64 << w) - 1) as <RawType>`):
    - Getter `pub const fn <field_name>(self) -> <RawType>` (if field access in `{"RO", "RW"}` or register readable): `(self.0 >> lsb) & m`
    - Setter `pub const fn with_<field_name>(self, val: <RawType>) -> Self` (if field access in `{"WO", "RW"}` and register writable): clears bits `m << lsb` and ORs `(val & m) << lsb`.
  - Unit tests (`#[cfg(test)] mod tests`) inside `regs.rs` verifying:
    - Every field mask fits inside `width_bits`
    - No two fields within a register have overlapping bit masks (`(mask_a & mask_b) == 0`)
    - Round-trip `with_<field>(max_val).<field>() == max_val` leaves adjacent fields untouched.

---

## 4. `src/lib.rs` Contract
- `#![cfg_attr(not(test), no_std)]`
- `pub mod regs;`
- `#[derive(Debug, PartialEq, Eq)] pub enum DriverError<E> { Bus(E), InvalidChipId { expected: u32, actual: u32 } }`
- **I2C Driver (`bus.protocol == "i2c"`):**
  - `pub const DEFAULT_I2C_ADDR: u8 = <first i2c_addresses>;`
  - `pub struct Driver<I2C> { i2c: I2C, address: u8 }`
  - `impl<I2C, E> Driver<I2C> where I2C: embedded_hal::i2c::I2c<Error = E>`:
    - `pub fn new(i2c: I2C) -> Self` (uses `DEFAULT_I2C_ADDR`)
    - `pub fn new_with_address(i2c: I2C, address: u8) -> Self`
    - `pub fn release(self) -> I2C` (critical so `embedded-hal-mock` tests can call `bus.done()`!)
    - Typed per-register methods enforcing hardware access safety at compile time:
      - `RO`: `read_<reg_snake>(&mut self)` ONLY (no write method generated)
      - `WO`: `write_<reg_snake>(&mut self, val)` ONLY (no read method generated)
      - `RW`: both `read_<reg_snake>` and `write_<reg_snake>`
    - Multi-byte endianness handled strictly per `bus.byte_order` (`to_be_bytes`/`from_be_bytes` vs `to_le_bytes`/`from_le_bytes`).
    - `verify_chip_id(&mut self) -> Result<(), DriverError<E>>` (generated when `chip_id_check` is non-null).
    - `init(&mut self) -> Result<(), DriverError<E>>` (executes `init_sequence` writes and `read_expect` checks).
- **SPI Driver (`bus.protocol == "spi"`):**
  - `pub const SPI_READ_MASK: u8 = <spi_read_mask or 0x80>;`
  - `pub struct Driver<SPI> { spi: SPI }`
  - `impl<SPI, E> Driver<SPI> where SPI: embedded_hal::spi::SpiDevice<Error = E>` using `spi.transaction(...)` with `Operation::Write` / `Operation::Read`, plus `release(self) -> SPI`, typed register accessors, `verify_chip_id`, and `init`.

---

## 5. `tests/bus_sim.rs` Contract (Gate 2 — Mock Hardware Bus Simulation)
Generated automatically for every chip using `embedded_hal_mock::eh1::{i2c, spi}`:
1. **`test_chip_id_handshake`** (when `chip_id_check` present): Sets up mock expectation for reading `chip_id_check.register_address` returning `expected_value`, asserts `Ok(())`, and asserts mismatch returns `Err(DriverError::InvalidChipId { .. })`. Calls `bus.done()`.
2. **`test_init_sequence`** (when `init_sequence` non-empty): Sets up exact ordered mock bus transactions for every step in `init_sequence`, calls `driver.init()`, asserts `Ok(())`, and calls `bus.done()`.
3. **`test_rw_register_roundtrip`**: Picks up to 3 `RW` registers (preferring ones with bitfields), simulates writing a masked bitfield value and reading it back on the mock bus, verifies exact wire bytes (including big/little endian byte order!), and calls `bus.done()`.
4. **`test_static_address_uniqueness`**: Verifies all `Register` addresses are strictly unique and within bus bit range.

---

## 6. Rust Identifier Safety Rules (`codegen.py`)
Sanitize all names before rendering templates:
- Escape Rust reserved keywords (`type`, `match`, `in`, `ref`, `mod`, `self`, `loop`, `use`, `fn`, `let`, `mut`, `pub`, `static`, `const`, `struct`, `enum`, `impl`, `trait`, `where`, `async`, `await`, `move`, `override`, `final`, `try`) by appending `_` (e.g., `type_`).
- Strip non-alphanumeric characters to `_`, collapse repeated `_`, and prefix `r_` / `R_` if an identifier starts with a digit.
- Ensure every generated crate compiles with `#![allow(dead_code)]` cleanly with **zero compiler warnings**.
