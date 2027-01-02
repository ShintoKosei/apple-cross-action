/-
  SPDX-License-Identifier: Apache-2.0
  Formal/IsaRoundtrip.lean — Multi-Architecture Instruction, Relocation & SIMT Bitfield Proofs (`bv_decide`)
  Machine-checked across full bitvector domains (`2^32` / `2^64`) for RISC-V 64, LoongArch64, ARM64,
  x86_64, SIMT GPU (`PTX` / `SPIR-V` / `Metal` `psb64`), and Apple `dyld4` `LC_DYLD_CHAINED_FIXUPS`.
-/
import Std.Tactic.BVDecide

namespace Formal.IsaRoundtrip

/-! ## 1. RISC-V 64 (`RV64IMAFD`) -/

def rv64Hi20Upper (off : BitVec 32) : BitVec 32 :=
  (off + 0x00000800#32) &&& 0xFFFFF000#32

def rv64Lo12Imm (off : BitVec 32) : BitVec 12 :=
  (off - rv64Hi20Upper off).truncate 12

theorem rv64_pcrel_hi20_lo12_exact (off : BitVec 32) :
    rv64Hi20Upper off + (rv64Lo12Imm off).signExtend 32 = off := by
  bv_decide

def encodeRv64Jal (rd : BitVec 5) (imm20 : BitVec 20) : BitVec 32 :=
  let b20    : BitVec 32 := ((imm20 >>> 19) &&& 0x1#20).zeroExtend 32
  let b10_1  : BitVec 32 := (imm20 &&& 0x3FF#20).zeroExtend 32
  let b11    : BitVec 32 := ((imm20 >>> 10) &&& 0x1#20).zeroExtend 32
  let b19_12 : BitVec 32 := ((imm20 >>> 11) &&& 0xFF#20).zeroExtend 32
  (b20 <<< 31) ||| (b10_1 <<< 21) ||| (b11 <<< 20) ||| (b19_12 <<< 12) |||
    ((rd.zeroExtend 32) <<< 7) ||| 0x6F#32

def decodeRv64JalImm20 (inst : BitVec 32) : BitVec 20 :=
  let b20    : BitVec 20 := ((inst >>> 31) &&& 0x1#32).truncate 20
  let b10_1  : BitVec 20 := ((inst >>> 21) &&& 0x3FF#32).truncate 20
  let b11    : BitVec 20 := ((inst >>> 20) &&& 0x1#32).truncate 20
  let b19_12 : BitVec 20 := ((inst >>> 12) &&& 0xFF#32).truncate 20
  (b20 <<< 19) ||| (b19_12 <<< 11) ||| (b11 <<< 10) ||| b10_1

def decodeRv64Rd (inst : BitVec 32) : BitVec 5 :=
  ((inst >>> 7) &&& 0x1F#32).truncate 5

theorem rv64_jal_scrambled_roundtrip (rd : BitVec 5) (imm20 : BitVec 20) :
    let inst := encodeRv64Jal rd imm20
    decodeRv64JalImm20 inst = imm20 ∧
    decodeRv64Rd inst = rd ∧
    (inst &&& 0x7F#32) = 0x6F#32 := by
  dsimp only
  bv_decide

/-! ## 2. LoongArch64 (`LA64`) -/

def encodeLa64B26 (opcode6 : BitVec 6) (offs26 : BitVec 26) : BitVec 32 :=
  let lo16 : BitVec 32 := (offs26.truncate 16).zeroExtend 32
  let hi10 : BitVec 32 := ((offs26 >>> 16).truncate 10).zeroExtend 32
  ((opcode6.zeroExtend 32) <<< 26) ||| (lo16 <<< 10) ||| hi10

def decodeLa64B26Offs (inst : BitVec 32) : BitVec 26 :=
  let lo16 : BitVec 26 := ((inst >>> 10) &&& 0xFFFF#32).truncate 26
  let hi10 : BitVec 26 := (inst &&& 0x3FF#32).truncate 26
  (hi10 <<< 16) ||| lo16

def decodeLa64Opcode6 (inst : BitVec 32) : BitVec 6 :=
  ((inst >>> 26) &&& 0x3F#32).truncate 6

theorem la64_b26_roundtrip (opcode6 : BitVec 6) (offs26 : BitVec 26) :
    decodeLa64B26Offs (encodeLa64B26 opcode6 offs26) = offs26 ∧
    decodeLa64Opcode6 (encodeLa64B26 opcode6 offs26) = opcode6 := by
  bv_decide

def la64PcadduHi20 (off : BitVec 32) : BitVec 20 :=
  (((off + 0x00000800#32) >>> 12) &&& 0xFFFFF#32).truncate 20

def la64AddiLo12 (off : BitVec 32) : BitVec 12 :=
  off.truncate 12

theorem la64_pcaddu12i_addi_exact (off : BitVec 32) :
    (((la64PcadduHi20 off).signExtend 32) <<< 12) + (la64AddiLo12 off).signExtend 32 = off := by
  bv_decide

/-! ## 3. ARM64 (`AArch64` Mach-O & Linux ELF) -/

def encodeArm64Adrp (rd : BitVec 5) (pageDelta21 : BitVec 21) : BitVec 32 :=
  let immlo : BitVec 32 := (pageDelta21 &&& 0x3#21).zeroExtend 32
  let immhi : BitVec 32 := ((pageDelta21 >>> 2) &&& 0x7FFFF#21).zeroExtend 32
  0x90000000#32 ||| (immlo <<< 29) ||| (immhi <<< 5) ||| rd.zeroExtend 32

def decodeArm64AdrpDelta (inst : BitVec 32) : BitVec 21 :=
  let immlo : BitVec 21 := ((inst >>> 29) &&& 0x3#32).truncate 21
  let immhi : BitVec 21 := ((inst >>> 5) &&& 0x7FFFF#32).truncate 21
  (immhi <<< 2) ||| immlo

def decodeArm64Rd (inst : BitVec 32) : BitVec 5 :=
  (inst &&& 0x1F#32).truncate 5

theorem arm64_adrp_split_imm21_roundtrip (rd : BitVec 5) (pageDelta21 : BitVec 21) :
    let inst := encodeArm64Adrp rd pageDelta21
    decodeArm64AdrpDelta inst = pageDelta21 ∧
    decodeArm64Rd inst = rd ∧
    (inst &&& 0x9F000000#32) = 0x90000000#32 := by
  dsimp only
  bv_decide

def arm64PageBase (addr : BitVec 64) : BitVec 64 :=
  addr &&& 0xFFFFFFFFFFFFF000#64

def arm64PageOff12 (addr : BitVec 64) : BitVec 12 :=
  addr.truncate 12

theorem arm64_page_base_plus_off12_exact (target : BitVec 64) :
    arm64PageBase target + (arm64PageOff12 target).zeroExtend 64 = target := by
  bv_decide

def encodeArm64Bl (imm26 : BitVec 26) : BitVec 32 :=
  0x94000000#32 ||| imm26.zeroExtend 32

def decodeArm64BlImm26 (inst : BitVec 32) : BitVec 26 :=
  (inst &&& 0x03FFFFFF#32).truncate 26

theorem arm64_bl_imm26_roundtrip (imm26 : BitVec 26) :
    decodeArm64BlImm26 (encodeArm64Bl imm26) = imm26 ∧
    (encodeArm64Bl imm26 >>> 26) = 0x25#32 := by
  bv_decide

def arm64MovzMovk64 (w0 w1 w2 w3 : BitVec 16) : BitVec 64 :=
  (w3.zeroExtend 64 <<< 48) |||
  (w2.zeroExtend 64 <<< 32) |||
  (w1.zeroExtend 64 <<< 16) |||
  w0.zeroExtend 64

theorem arm64_movz_movk_64bit_exact (val : BitVec 64) :
    let w0 : BitVec 16 := val.truncate 16
    let w1 : BitVec 16 := (val >>> 16).truncate 16
    let w2 : BitVec 16 := (val >>> 32).truncate 16
    let w3 : BitVec 16 := (val >>> 48).truncate 16
    arm64MovzMovk64 w0 w1 w2 w3 = val := by
  dsimp only
  bv_decide

/-! ## 4. x86_64 `REX.WRXB + ModRM + SIB` -/

def encodeX86RexModRmRR (w : Bool) (reg4 rm4 : BitVec 4) : BitVec 16 :=
  let wBit : BitVec 8 := if w then 0x08#8 else 0x00#8
  let rBit : BitVec 8 := (((reg4 >>> 3) &&& 0x1#4).zeroExtend 8) <<< 2
  let bBit : BitVec 8 := ((rm4 >>> 3) &&& 0x1#4).zeroExtend 8
  let rex  : BitVec 8 := 0x40#8 ||| wBit ||| rBit ||| bBit
  let modrm : BitVec 8 := 0xC0#8 ||| ((reg4 &&& 0x7#4).zeroExtend 8 <<< 3) ||| (rm4 &&& 0x7#4).zeroExtend 8
  (rex.zeroExtend 16 <<< 8) ||| modrm.zeroExtend 16

def decodeX86Reg4 (pair : BitVec 16) : BitVec 4 :=
  let rexR := ((pair >>> 10) &&& 0x1#16).truncate 4
  let modReg := ((pair >>> 3) &&& 0x7#16).truncate 4
  (rexR <<< 3) ||| modReg

def decodeX86Rm4 (pair : BitVec 16) : BitVec 4 :=
  let rexB := ((pair >>> 8) &&& 0x1#16).truncate 4
  let modRm := (pair &&& 0x7#16).truncate 4
  (rexB <<< 3) ||| modRm

theorem x86_rex_modrm_roundtrip (w : Bool) (reg4 rm4 : BitVec 4) :
    decodeX86Reg4 (encodeX86RexModRmRR w reg4 rm4) = reg4 ∧
    decodeX86Rm4 (encodeX86RexModRmRR w reg4 rm4) = rm4 := by
  bv_decide

def encodeX86RexSib (w : Bool) (reg4 index4 base4 : BitVec 4) (scale2 : BitVec 2) : BitVec 24 :=
  let wBit : BitVec 8 := if w then 0x08#8 else 0x00#8
  let rBit : BitVec 8 := (((reg4 >>> 3) &&& 0x1#4).zeroExtend 8) <<< 2
  let xBit : BitVec 8 := (((index4 >>> 3) &&& 0x1#4).zeroExtend 8) <<< 1
  let bBit : BitVec 8 := ((base4 >>> 3) &&& 0x1#4).zeroExtend 8
  let rex  : BitVec 8 := 0x40#8 ||| wBit ||| rBit ||| xBit ||| bBit
  let modrm : BitVec 8 := ((reg4 &&& 0x7#4).zeroExtend 8 <<< 3) ||| 0x04#8
  let sib : BitVec 8 :=
    ((scale2.zeroExtend 8) <<< 6) |||
    (((index4 &&& 0x7#4).zeroExtend 8) <<< 3) |||
    ((base4 &&& 0x7#4).zeroExtend 8)
  (rex.zeroExtend 24 <<< 16) ||| (modrm.zeroExtend 24 <<< 8) ||| sib.zeroExtend 24

def decodeX86SibIndex4 (tri : BitVec 24) : BitVec 4 :=
  let rexX := ((tri >>> 17) &&& 0x1#24).truncate 4
  let sibIdx := ((tri >>> 3) &&& 0x7#24).truncate 4
  (rexX <<< 3) ||| sibIdx

def decodeX86SibBase4 (tri : BitVec 24) : BitVec 4 :=
  let rexB := ((tri >>> 16) &&& 0x1#24).truncate 4
  let sibBase := (tri &&& 0x7#24).truncate 4
  (rexB <<< 3) ||| sibBase

def decodeX86SibScale2 (tri : BitVec 24) : BitVec 2 :=
  ((tri >>> 6) &&& 0x3#24).truncate 2

theorem x86_rex_sib_index_base_roundtrip
    (w : Bool) (reg4 index4 base4 : BitVec 4) (scale2 : BitVec 2) :
    let tri := encodeX86RexSib w reg4 index4 base4 scale2
    decodeX86SibIndex4 tri = index4 ∧
    decodeX86SibBase4 tri = base4 ∧
    decodeX86SibScale2 tri = scale2 := by
  dsimp only
  bv_decide

/-! ## 5. PTX / SPIR-V `psb64` Pointer Alignment & Apple `dyld4` Fixups -/

def packSimtLocalId3D (lx ly lz : BitVec 10) (waveTag : BitVec 2) : BitVec 32 :=
  (waveTag.zeroExtend 32 <<< 30) |||
  (lz.zeroExtend 32 <<< 20) |||
  (ly.zeroExtend 32 <<< 10) |||
  lx.zeroExtend 32

theorem ptx_spirv_local_id_3d_roundtrip (lx ly lz : BitVec 10) (waveTag : BitVec 2) :
    let p := packSimtLocalId3D lx ly lz waveTag
    (p &&& 0x3FF#32).truncate 10 = lx ∧
    ((p >>> 10) &&& 0x3FF#32).truncate 10 = ly ∧
    ((p >>> 20) &&& 0x3FF#32).truncate 10 = lz ∧
    ((p >>> 30) &&& 0x3#32).truncate 2 = waveTag := by
  dsimp only
  bv_decide

def psb64FromPair (lo32 hi32 : BitVec 32) : BitVec 64 :=
  (hi32.zeroExtend 64 <<< 32) ||| lo32.zeroExtend 64

theorem psb64_pair_roundtrip_and_stride16_alignment (addr : BitVec 64) (idx : BitVec 32)
    (halign : (addr &&& 0xF#64) = 0#64) :
    let lo := addr.truncate 32
    let hi := (addr >>> 32).truncate 32
    psb64FromPair lo hi = addr ∧
    ((addr + (idx.zeroExtend 64 <<< 4)) &&& 0xF#64) = 0#64 := by
  dsimp only
  bv_decide

def encodeDyldChainedBind64 (ordinal : BitVec 24) (addend : BitVec 8) (next : BitVec 12) : BitVec 64 :=
  (1#64 <<< 63) ||| ((next.zeroExtend 64) <<< 51) ||| ((addend.zeroExtend 64) <<< 24) ||| ordinal.zeroExtend 64

theorem dyld_chained_bind64_disjoint (ordinal : BitVec 24) (addend : BitVec 8) (next : BitVec 12) :
    let word := encodeDyldChainedBind64 ordinal addend next
    (word >>> 63) = 1#64 ∧
    ((word >>> 51) &&& 0xFFF#64).truncate 12 = next ∧
    ((word >>> 24) &&& 0xFF#64).truncate 8 = addend ∧
    (word &&& 0xFFFFFF#64).truncate 24 = ordinal := by
  dsimp only
  bv_decide

def encodeDyldChainedRebase64 (target36 : BitVec 36) (high8 : BitVec 8) (next12 : BitVec 12) : BitVec 64 :=
  ((next12.zeroExtend 64) <<< 51) ||| ((high8.zeroExtend 64) <<< 36) ||| target36.zeroExtend 64

theorem dyld_chained_rebase64_disjoint (target36 : BitVec 36) (high8 : BitVec 8) (next12 : BitVec 12) :
    let word := encodeDyldChainedRebase64 target36 high8 next12
    (word >>> 63) = 0#64 ∧
    ((word >>> 51) &&& 0xFFF#64).truncate 12 = next12 ∧
    ((word >>> 36) &&& 0xFF#64).truncate 8 = high8 ∧
    (word &&& 0xFFFFFFFFF#64).truncate 36 = target36 := by
  dsimp only
  bv_decide

end Formal.IsaRoundtrip
