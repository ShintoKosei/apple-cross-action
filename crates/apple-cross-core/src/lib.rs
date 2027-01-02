// SPDX-License-Identifier: Apache-2.0
//! Pure-Rust core engine for Apple SDK synthesis, Automatic Multi-PCH planning,
//! Multi-Backend GPU Acceleration (`CUDA` / `Vulkan` / `SIMD`), zero-`.o` zero-`ld64.lld`
//! direct Mach-O `MH_EXECUTE` linking, zero-fork in-memory bundle packaging, native multicall
//! compiler/linker dispatch, Mach-O alignment & verification, parallel UDZO DMG compression,
//! and LRU cache GC.

pub use core_archive::{apple_assets, cache_gc, dmg_pack, fetch_range, pkg_pack, udzo};
pub use core_crypto::{asc_jwt, certs, codesign, entitlements};
pub use core_macho::{
    dimensity_neuropilot, kirin_harmony_cann,
    constants, framework_symlinks, gpu_direct_linker, gpu_kernels, gpu_linker, gpu_runtime, macho,
    mobile_hetero, multiarch_elf, verified_isa, xcfw, xpu_cc,
};
pub use core_sdk::{
    hooks_macho_framework, swift_macro_expander,
    auto_pch, driver, gpu_cc, gpu_kernel_lower, sdk_symtab, shader_pipeline, swiftinterface,
    synth_sdks, tbd,
};

pub mod artifact_verify;
pub mod bundle_pipeline;
pub mod doctor;
pub mod ecosystem_builders;
pub mod flutter_hooks;
pub mod lean_apple;
pub mod lean_rust_fusion;
pub mod linker_matrix;
pub mod lsp_bsp;
pub mod mobile_bridge;
pub mod polyglot_builders;
pub mod release_gate;
pub mod runner_probe;
pub mod rust_gpu_cc;
pub mod template_assets;
pub mod worker_mesh;
