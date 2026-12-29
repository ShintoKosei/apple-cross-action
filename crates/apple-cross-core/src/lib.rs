// SPDX-License-Identifier: Apache-2.0
//! Pure-Rust core engine for Apple SDK synthesis, native multicall compiler/linker
//! dispatch, Mach-O alignment & verification, parallel UDZO DMG compression, and
//! quantitative LRU cache garbage collection.

pub mod cache_gc;
pub mod certs;
pub mod constants;
pub mod doctor;
pub mod driver;
pub mod entitlements;
pub mod fetch_range;
pub mod framework_symlinks;
pub mod macho;
pub mod swiftinterface;
pub mod synth_sdks;
pub mod tbd;
pub mod udzo;
pub mod xcfw;
