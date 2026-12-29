// SPDX-License-Identifier: Apache-2.0
//! Pure-Rust core engine for Apple SDK synthesis, native multicall compiler/linker
//! dispatch, Mach-O alignment & verification, parallel UDZO DMG compression, and
//! quantitative LRU cache garbage collection.

pub use core_archive::{cache_gc, fetch_range, udzo};
pub use core_crypto::{asc_jwt, certs, codesign, entitlements};
pub use core_macho::{constants, framework_symlinks, macho, xcfw};
pub use core_sdk::{driver, swiftinterface, synth_sdks, tbd};

pub mod doctor;
