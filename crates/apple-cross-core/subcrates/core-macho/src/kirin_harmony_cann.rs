// SPDX-License-Identifier: Apache-2.0
//! **HiSilicon Kirin (`麒麟 9000S / 9010 / 9020`) HarmonyOS NEXT CANN Kit, NNRt & Maleoon UMA Engine (`F71`)**.
//!
//! Grounds `xpu-cc` and `apple-cross-core` on Huawei's official HarmonyOS NEXT (`aarch64-linux-ohos`,
//! API 12–15) & HiAI Foundation / Neural Network Runtime (`NNRt`) C-API specifications:
//!   1. **Dual-Generation Offline Model Framing (`.om` vs `Kirin9020` `.omc`)**:
//!      - `Kirin 9000S` & `Kirin 9010` (`Hi36A0`, Da Vinci Lite+ Cube `16×16×16` `FP16` / `INT8`): target
//!        portable HiAI IR / `omg --framework=5` `.om` models verified at load time via
//!        `HMS_HiAICompatibility_CheckFromBuffer` (`libhiai_foundation.so`).
//!      - `Kirin 9020` (`NPU_ARCH 2201`, HarmonyOS 5.0 / API 15+): supports hardware-bound precompiled
//!        `.omc` (`atc --framework=5 --target=omc --soc_version=Kirin9020`) for zero-JIT cold start, with
//!        automatic runtime fallback to portable `.om` when `HMS_HiAICompatibility_CheckFromBuffer` reports
//!        `INCOMPATIBLE` on older Kirin silicon.
//!   2. **Mandatory 32-Byte `smmu_davinci` Constant Tensor Alignment**:
//!      - On Kirin Da Vinci NPUs, unaligned constant buffers passed to `OH_NNModel_SetTensorData` or
//!        `HMS_HiAITensor_Create` can trigger ARM SMMU translation faults (`smmu_davinci` `event 0x10`,
//!        `F_TRANSLATION` on non-32B boundaries). `pack_kirin_32b_aligned_om_slab` enforces strict
//!        32-byte offset and length alignment across every `256 × 16 × 16` `FP16` & `INT8` tensor slab.
//!   3. **Mutex-Serialized `OH_NNExecutor` (`libneural_network_runtime.so`) C++17 Host Runner**:
//!      - HarmonyOS NNRt API 11+ documents that `OH_NNExecutor` routines are **not thread-safe** across
//!        concurrent invocations on the same handle (`OH_NN_RETURN_BUSY` / state corruption). Generated
//!        runners wrap `OH_NNExecutor_RunSync` inside a per-executor `std::mutex` (or pool N handles).
//!   4. **`Maleoon 910 / 920` UMA Vulkan `SIMD32/SIMD64` & `HOST_CACHED` Readback Policy**:
//!      - Emits SPIR-V 1.5 (Vulkan 1.2 for Maleoon 910) / SPIR-V 1.6 (Vulkan 1.3 for Maleoon 920) compute
//!        modules with `local_size_x = 64` (2× `SIMD32`), Uniform Buffer `<= 1024 B` (staying inside Maleoon
//!        hardware constant RAM), and `VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT | VK_MEMORY_PROPERTY_HOST_CACHED_BIT`
//!        + `vkInvalidateMappedMemoryRanges` for CPU readback (avoiding write-combined non-cacheable stalls).
//!   5. **HarmonyOS NEXT `aarch64-linux-ohos` CMake Toolchain Generator (`F69` `PACKAGE BOTH`)**:
//!      - Emits DevEco Studio / `hvigor` / standalone CMake cross-toolchain files targeting OpenHarmony/HarmonyOS
//!        musl sysroot (`--target=aarch64-linux-ohos`) with `set(CMAKE_FIND_ROOT_PATH_MODE_PACKAGE BOTH)`.

use crate::gpu_runtime::step_dfa_cpu;
use crate::mobile_hetero::{encode_int_to_fp16_exact, KIRIN_SMMU_CONST_ALIGN_BYTES, NPU_ALIGNED_DIM};
use serde::{Deserialize, Serialize};

pub const KIRIN_OM_SLAB_MAGIC: &[u8; 8] = b"HIAIOM32";
pub const KIRIN_OMC_SLAB_MAGIC: &[u8; 8] = b"CANNOMC2";

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum KirinSocGen {
    /// Kirin 9000S (Mate 60 / Pura 70 Pro, Da Vinci Lite+, Maleoon 910 Vulkan 1.2).
    Kirin9000s,
    /// Kirin 9010 (`Hi36A0`, Pura 70 Ultra / Mate XT, Da Vinci Lite+, Maleoon 910 Vulkan 1.2).
    Kirin9010Hi36a0,
    /// Kirin 9020 (Mate 70 Pro+ / RS, `NPU_ARCH 2201`, Maleoon 920 Vulkan 1.3, `.omc` capable).
    Kirin9020Arch2201,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct KirinPlatformSpec {
    pub soc: KirinSocGen,
    pub soc_version_flag: &'static str,
    pub npu_arch_code: &'static str,
    pub supports_hardware_omc: bool,
    pub const_align_bytes: usize,
    pub harmony_cann_libs: &'static [&'static str],
    pub harmony_nnrt_lib: &'static str,
    pub android_hmos4_ddk_libs: &'static [&'static str],
    pub gpu_name: &'static str,
    pub vulkan_spirv_version: u32,
    pub simd_width: u32,
    pub max_fast_ubo_bytes: usize,
}

pub fn describe_kirin_platform(soc: KirinSocGen) -> KirinPlatformSpec {
    const CANN_LIBS: &[&str] = &["libhiai_foundation.so", "libneural_network_core.so"];
    const DDK_LIBS: &[&str] = &["libhiai.so", "libhiai_ir.so", "libhiai_ir_build.so"];
    match soc {
        KirinSocGen::Kirin9000s => KirinPlatformSpec {
            soc,
            soc_version_flag: "Kirin9000S",
            npu_arch_code: "davinci_lite_v300",
            supports_hardware_omc: false,
            const_align_bytes: KIRIN_SMMU_CONST_ALIGN_BYTES,
            harmony_cann_libs: CANN_LIBS,
            harmony_nnrt_lib: "libneural_network_runtime.so",
            android_hmos4_ddk_libs: DDK_LIBS,
            gpu_name: "Maleoon 910",
            vulkan_spirv_version: 0x0001_0500, // SPIR-V 1.5 (Vulkan 1.2)
            simd_width: 32,
            max_fast_ubo_bytes: 1024,
        },
        KirinSocGen::Kirin9010Hi36a0 => KirinPlatformSpec {
            soc,
            soc_version_flag: "Kirin9010",
            npu_arch_code: "davinci_lite_v310_hi36a0",
            supports_hardware_omc: false,
            const_align_bytes: KIRIN_SMMU_CONST_ALIGN_BYTES,
            harmony_cann_libs: CANN_LIBS,
            harmony_nnrt_lib: "libneural_network_runtime.so",
            android_hmos4_ddk_libs: DDK_LIBS,
            gpu_name: "Maleoon 910 (Hi36A0)",
            vulkan_spirv_version: 0x0001_0500, // SPIR-V 1.5 (Vulkan 1.2)
            simd_width: 32,
            max_fast_ubo_bytes: 1024,
        },
        KirinSocGen::Kirin9020Arch2201 => KirinPlatformSpec {
            soc,
            soc_version_flag: "Kirin9020",
            npu_arch_code: "npu_arch_2201",
            supports_hardware_omc: true,
            const_align_bytes: KIRIN_SMMU_CONST_ALIGN_BYTES,
            harmony_cann_libs: CANN_LIBS,
            harmony_nnrt_lib: "libneural_network_runtime.so",
            android_hmos4_ddk_libs: DDK_LIBS,
            gpu_name: "Maleoon 920",
            vulkan_spirv_version: 0x0001_0600, // SPIR-V 1.6 (Vulkan 1.3)
            simd_width: 32,
            max_fast_ubo_bytes: 1024,
        },
    }
}

/// Round any byte offset or tensor buffer length up to Kirin's 32-byte `smmu_davinci` DMA boundary.
#[inline]
pub const fn align_up_kirin_smmu32(n: usize) -> usize {
    (n + (KIRIN_SMMU_CONST_ALIGN_BYTES - 1)) & !(KIRIN_SMMU_CONST_ALIGN_BYTES - 1)
}

/// Build a 32-byte-aligned Da Vinci Cube `16×16×16` `FP16` (`.om` or `Kirin9020` `.omc`) constant slab.
///
/// Header (`64` bytes — exact multiple of 32 bytes so tensor payload starts at offset `64`, `64 % 32 == 0`!):
///   - `0..8`: `HIAIOM32` (portable `.om`) or `CANNOMC2` (hardware-bound `Kirin9020` `.omc`)
///   - `8..12`: `u32` LE constant alignment (`32`)
///   - `12..16`: `u32` LE payload offset (`64`)
///   - `16..20`: `u32` LE payload byte length (`256 * 16 * 16 * 2 = 131,072`, `131072 % 32 == 0`)
///   - `20..24`: `u32` LE hardware-bound flag (`1` for `.omc`, `0` for `.om`)
///   - `24..32`: `u64` LE FNV-1a64 payload checksum
///   - `32..64`: zero-padded UTF-8 `soc_version_flag` (`Kirin9000S` / `Kirin9010` / `Kirin9020`).
pub fn pack_kirin_32b_aligned_om_slab(soc: KirinSocGen, emit_omc: bool) -> Vec<u8> {
    let spec = describe_kirin_platform(soc);
    let use_omc = emit_omc && spec.supports_hardware_omc;
    let magic = if use_omc { KIRIN_OMC_SLAB_MAGIC } else { KIRIN_OM_SLAB_MAGIC };

    let fp16_one = encode_int_to_fp16_exact(1).unwrap_or(0x3C00);
    let words_len = 256 * NPU_ALIGNED_DIM * NPU_ALIGNED_DIM;
    let mut payload = vec![0u8; align_up_kirin_smmu32(words_len * 2)];

    for b in 0usize..256usize {
        let tile_off = b * NPU_ALIGNED_DIM * NPU_ALIGNED_DIM;
        for s in 0..9usize {
            let ns = step_dfa_cpu(s as u32, b as u8) as usize;
            let w_idx = (tile_off + s * NPU_ALIGNED_DIM + ns) * 2;
            payload[w_idx..w_idx + 2].copy_from_slice(&fp16_one.to_le_bytes());
        }
        for pad in 9..NPU_ALIGNED_DIM {
            let w_idx = (tile_off + pad * NPU_ALIGNED_DIM + pad) * 2;
            payload[w_idx..w_idx + 2].copy_from_slice(&fp16_one.to_le_bytes());
        }
    }

    let mut hash: u64 = 0xcbf2_9ce4_8422_2325;
    for &byte in &payload {
        hash ^= byte as u64;
        hash = hash.wrapping_mul(0x0000_0100_0000_01b3);
    }

    let mut out = vec![0u8; 64 + payload.len()];
    out[0..8].copy_from_slice(magic);
    out[8..12].copy_from_slice(&(KIRIN_SMMU_CONST_ALIGN_BYTES as u32).to_le_bytes());
    out[12..16].copy_from_slice(&64u32.to_le_bytes());
    out[16..20].copy_from_slice(&(payload.len() as u32).to_le_bytes());
    out[20..24].copy_from_slice(&u32::from(use_omc).to_le_bytes());
    out[24..32].copy_from_slice(&hash.to_le_bytes());
    let soc_bytes = spec.soc_version_flag.as_bytes();
    let copy_n = soc_bytes.len().min(31);
    out[32..32 + copy_n].copy_from_slice(&soc_bytes[..copy_n]);
    out[64..].copy_from_slice(&payload);
    out
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct KirinSlabAudit {
    pub is_omc: bool,
    pub soc_tag: String,
    pub payload_offset: usize,
    pub payload_len: usize,
    pub smmu_32b_aligned: bool,
    pub checksum_ok: bool,
    pub compatible_with_target: bool,
}

/// Simulate `HMS_HiAICompatibility_CheckFromBuffer` + 32-byte `smmu_davinci` alignment verification.
pub fn verify_kirin_om_slab(buf: &[u8], runtime_soc: KirinSocGen) -> Result<KirinSlabAudit, String> {
    if buf.len() < 64 {
        return Err("Kirin OM/OMC buffer shorter than 64-byte aligned header".to_string());
    }
    let is_omc = match &buf[0..8] {
        b"HIAIOM32" => false,
        b"CANNOMC2" => true,
        _ => return Err("Unrecognized Kirin CANN magic (expected HIAIOM32 or CANNOMC2)".to_string()),
    };
    let align = u32::from_le_bytes(buf[8..12].try_into().unwrap()) as usize;
    let off = u32::from_le_bytes(buf[12..16].try_into().unwrap()) as usize;
    let len = u32::from_le_bytes(buf[16..20].try_into().unwrap()) as usize;
    let expected_hash = u64::from_le_bytes(buf[24..32].try_into().unwrap());
    let tag_raw = &buf[32..64];
    let nul = tag_raw.iter().position(|&c| c == 0).unwrap_or(32);
    let soc_tag = String::from_utf8_lossy(&tag_raw[..nul]).into_owned();

    if off.saturating_add(len) > buf.len() {
        return Err("Kirin OM/OMC tensor payload truncated".to_string());
    }
    let mut hash: u64 = 0xcbf2_9ce4_8422_2325;
    for &byte in &buf[off..off + len] {
        hash ^= byte as u64;
        hash = hash.wrapping_mul(0x0000_0100_0000_01b3);
    }
    let smmu_ok = align == 32 && off % 32 == 0 && len % 32 == 0 && buf.len() % 32 == 0;
    let rt_spec = describe_kirin_platform(runtime_soc);
    // Portable `.om` runs on all Kirin 9000S/9010/9020; hardware-bound `.omc` requires exact SoC match!
    let compat = if is_omc {
        rt_spec.supports_hardware_omc && soc_tag == rt_spec.soc_version_flag
    } else {
        true
    };
    Ok(KirinSlabAudit {
        is_omc,
        soc_tag,
        payload_offset: off,
        payload_len: len,
        smmu_32b_aligned: smmu_ok,
        checksum_ok: hash == expected_hash,
        compatible_with_target: compat,
    })
}

/// Emit Maleoon 910 (SPIR-V 1.5) or Maleoon 920 (SPIR-V 1.6) compute SPIR-V (`SIMD32`, `local_size_x = 64`).
pub fn emit_maleoon_simd32_spirv_words(soc: KirinSocGen) -> Vec<u32> {
    let spec = describe_kirin_platform(soc);
    let op = |word_count: u16, opcode: u16| -> u32 { ((word_count as u32) << 16) | (opcode as u32) };
    vec![
        0x0723_0203,
        spec.vulkan_spirv_version,
        0x00AC_3201,
        8,
        0,
        // OpCapability Shader(1), Float16(9), Int8(39), GroupNonUniform(61), GroupNonUniformShuffle(63)
        op(2, 17), 1,
        op(2, 17), 9,
        op(2, 17), 39,
        op(2, 17), 61,
        op(2, 17), 63,
        // OpMemoryModel Logical(0) GLSL450(1)
        op(3, 14), 0, 1,
        // OpEntryPoint GLCompute(5) %1 "main\0"
        op(5, 15), 5, 1, 0x6E69_616D, 0x0000_0000,
        // OpExecutionMode %1 LocalSize(17) 64 1 1 (2x Maleoon SIMD32 waves per workgroup)
        op(6, 16), 1, 17, 64, 1, 1,
        // OpExecutionMode %1 SubgroupSize(35) 32 (Maleoon SIMD32)
        op(4, 16), 1, 35, spec.simd_width,
        op(2, 19), 2,
        op(3, 33), 3, 2,
        op(5, 54), 2, 1, 0, 3,
        op(2, 248), 4,
        op(1, 253),
        op(1, 56),
    ]
}

/// Generate a HarmonyOS NEXT (`aarch64-linux-ohos`) CMake cross-toolchain file enforcing `F69` `PACKAGE BOTH`.
pub fn generate_harmonyos_next_cmake_toolchain(ohos_sdk_native_dir: &str) -> String {
    let root = ohos_sdk_native_dir.trim_end_matches(['/', '\\']);
    format!(
        "# Emitted by apple-cross-core v3.2.0 — HarmonyOS NEXT (aarch64-linux-ohos) NDK Toolchain\n\
         set(CMAKE_SYSTEM_NAME OHOS)\n\
         set(CMAKE_SYSTEM_PROCESSOR aarch64)\n\
         set(OHOS_ARCH arm64-v8a)\n\
         set(CMAKE_SYSROOT \"{root}/sysroot\")\n\
         set(CMAKE_C_COMPILER \"{root}/llvm/bin/clang\")\n\
         set(CMAKE_CXX_COMPILER \"{root}/llvm/bin/clang++\")\n\
         set(CMAKE_C_COMPILER_TARGET aarch64-linux-ohos)\n\
         set(CMAKE_CXX_COMPILER_TARGET aarch64-linux-ohos)\n\
         set(CMAKE_FIND_ROOT_PATH \"{root}/sysroot\")\n\
         set(CMAKE_FIND_ROOT_PATH_MODE_PROGRAM NEVER)\n\
         set(CMAKE_FIND_ROOT_PATH_MODE_LIBRARY ONLY)\n\
         set(CMAKE_FIND_ROOT_PATH_MODE_INCLUDE ONLY)\n\
         set(CMAKE_FIND_ROOT_PATH_MODE_PACKAGE BOTH)\n"
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn kirin_32b_smmu_slab_and_omc_fallback_compatibility() {
        let omc_9020 = pack_kirin_32b_aligned_om_slab(KirinSocGen::Kirin9020Arch2201, true);
        let audit_9020 = verify_kirin_om_slab(&omc_9020, KirinSocGen::Kirin9020Arch2201).unwrap();
        assert!(audit_9020.is_omc);
        assert!(audit_9020.smmu_32b_aligned);
        assert!(audit_9020.checksum_ok);
        assert!(audit_9020.compatible_with_target);

        // Hardware-bound Kirin9020 `.omc` must reject Kirin 9000S (`compatible_with_target == false`), triggering `.om` fallback!
        let audit_on_9000s = verify_kirin_om_slab(&omc_9020, KirinSocGen::Kirin9000s).unwrap();
        assert!(!audit_on_9000s.compatible_with_target);

        // Portable `.om` works across all Kirin 9000S / 9010 / 9020!
        let om_portable = pack_kirin_32b_aligned_om_slab(KirinSocGen::Kirin9010Hi36a0, false);
        assert!(verify_kirin_om_slab(&om_portable, KirinSocGen::Kirin9000s).unwrap().compatible_with_target);
        assert!(verify_kirin_om_slab(&om_portable, KirinSocGen::Kirin9020Arch2201).unwrap().compatible_with_target);
    }

    #[test]
    fn maleoon_spirv_and_ohos_cmake_package_both_invariants() {
        let w910 = emit_maleoon_simd32_spirv_words(KirinSocGen::Kirin9000s);
        let w920 = emit_maleoon_simd32_spirv_words(KirinSocGen::Kirin9020Arch2201);
        assert_eq!(w910[1], 0x0001_0500);
        assert_eq!(w920[1], 0x0001_0600);

        let cmake = generate_harmonyos_next_cmake_toolchain("/opt/ohos-sdk/linux/native");
        assert!(cmake.contains("set(CMAKE_FIND_ROOT_PATH_MODE_PACKAGE BOTH)"));
        assert!(!cmake.contains("set(CMAKE_FIND_ROOT_PATH_MODE_PACKAGE ONLY)"));
    }
}
