/-
  SPDX-License-Identifier: Apache-2.0
  Formal/HooksUriAndMachoAlign.lean — Dart `package:hooks` RFC 3986 Directory URI Resolution (`F70`)
  & Mach-O 64-Bit `__LINKEDIT` 8-Byte `stroff` / `@rpath` Framework Header-Pad Invariants (`bv_decide`).

  Directly formalizes:
    1. Finding `F70` (`ShintoKosei/autonitor` CI run `53181707431`, `objective_c-9.6.4/hook/build.dart` line 42/48):
       Under RFC 3986 §5.2.3 relative reference merging, resolving relative path `rel` against a directory URI
       without a trailing slash (`trailingSlash = false`) drops the final directory name segment (`dropLast`),
       whereas `ensureDirTrailingSlash` (`trailingSlash = true`) preserves 100% of `base.segments` as a strict prefix!
    2. Mach-O `LC_SYMTAB.stroff` 8-byte alignment (`alignUp8`) required by Apple `codesign --strict` & `dyld4`,
       and `LC_ID_DYLIB` `@rpath/<fw>.framework/<fw>` header-pad replacement bounds.
-/
import Std.Tactic.BVDecide

namespace Formal.HooksUriAndMachoAlign

/-! ## 1. RFC 3986 §5.2.3 Relative Path Merging & `package:hooks` Directory Trailing-Slash Invariant (`F70`) -/

/-- Structured hierarchical POSIX/file URI path separating directory segments from trailing-slash status:
    - `/home/runner/.pub-cache/hosted/pub.dev/objective_c-9.6.4`  has `trailingSlash = false`
    - `/home/runner/.pub-cache/hosted/pub.dev/objective_c-9.6.4/` has `trailingSlash = true` -/
structure UriPath where
  segments      : List String
  trailingSlash : Bool
  deriving DecidableEq, Repr

/-- Drop the final element of a non-empty segment list (RFC 3986 §5.2.3 base-path parent truncation when no trailing `/`). -/
def dropLastSeg : List String → List String
  | []           => []
  | [_]          => []
  | x :: y :: zs => x :: dropLastSeg (y :: zs)

/-- RFC 3986 §5.2.3 `merge` operation for non-empty relative reference `rel` against `base`:
    - When `base.trailingSlash = true`, `rel.segments` appends directly after ALL `base.segments`.
    - When `base.trailingSlash = false`, the last segment of `base.segments` is treated as a file leaf and stripped! -/
def rfc3986ResolveRelative (base rel : UriPath) : UriPath :=
  let baseDirSegs :=
    if base.trailingSlash then base.segments
    else dropLastSeg base.segments
  { segments := baseDirSegs ++ rel.segments
    trailingSlash := rel.trailingSlash }

/-- Normalization helper `_ensure_dir_uri_slash` (`flutter_ios_builder.py` F70 fix). -/
def ensureDirTrailingSlash (p : UriPath) : UriPath :=
  { p with trailingSlash := true }

/-- Normalization helper `_ensure_file_no_trailing_slash` (`out_file`, `c_compiler.cc`, `assets[].file`). -/
def ensureFileNoTrailingSlash (p : UriPath) : UriPath :=
  { p with trailingSlash := false }

/-- **Exact Bug Reproduction Theorem (`missing_slash_drops_package_leaf`)**:
    Reproduces the exact `objective_c-9.6.4/hook/build.dart` failure: when `package_root` is serialized without
    a trailing `/` (`["home", "runner", ".pub-cache", "hosted", "pub.dev", "objective_c-9.6.4"]`, `false`),
    resolving `"src/"` produces `["home", "runner", ".pub-cache", "hosted", "pub.dev", "src"]`—losing `"objective_c-9.6.4"`! -/
theorem missing_slash_drops_package_leaf :
    let badPkgRoot : UriPath :=
      { segments := ["home", "runner", ".pub-cache", "hosted", "pub.dev", "objective_c-9.6.4"]
        trailingSlash := false }
    let srcRel : UriPath := { segments := ["src"], trailingSlash := true }
    (rfc3986ResolveRelative badPkgRoot srcRel).segments =
      ["home", "runner", ".pub-cache", "hosted", "pub.dev", "src"] := rfl

/-- **F70 Fix Soundness Theorem (`ensureDirTrailingSlash_preserves_all_base_segments`)**:
    For EVERY directory `base` (`package_root`, `out_dir`, `out_dir_shared`) and EVERY relative reference `rel`
    (`src/`, `net-rust/`, `obj/`, `objective_c.dylib`), normalizing `base` via `ensureDirTrailingSlash` guarantees
    that `rfc3986ResolveRelative` preserves 100% of `base.segments` (`base.segments ++ rel.segments`) and is idempotent! -/
theorem ensureDirTrailingSlash_preserves_all_base_segments (base rel : UriPath) :
    (rfc3986ResolveRelative (ensureDirTrailingSlash base) rel).segments =
      base.segments ++ rel.segments ∧
    ensureDirTrailingSlash (ensureDirTrailingSlash base) = ensureDirTrailingSlash base := by
  simp [rfc3986ResolveRelative, ensureDirTrailingSlash]

/-- Resolving a nested relative directory (ending in `/`) then resolving an object filename preserves associativity! -/
theorem ensureDirTrailingSlash_chained_resolve_exact (pkgRoot subDir leafFile : List String) :
    let rootUri := ensureDirTrailingSlash { segments := pkgRoot, trailingSlash := false }
    let dirRel  : UriPath := { segments := subDir, trailingSlash := true }
    let fileRel : UriPath := { segments := leafFile, trailingSlash := false }
    let resolved := rfc3986ResolveRelative (rfc3986ResolveRelative rootUri dirRel) fileRel
    resolved.segments = pkgRoot ++ subDir ++ leafFile ∧
    resolved.trailingSlash = false := by
  simp [ensureDirTrailingSlash, rfc3986ResolveRelative, List.append_assoc]

/-- Framework stem canonicalization (`_derive_framework_name_from_asset_id`):
    Stripping `.dylib` from `"objective_c.dylib"` yields `"objective_c"` (not `"objective_c_dylib"`). -/
def stripDylibSuffix (leaf : String) : String :=
  if leaf.endsWith ".dylib" then (leaf.dropRight 6)
  else if leaf.endsWith ".dart" then (leaf.dropRight 5)
  else if leaf.endsWith ".so" then (leaf.dropRight 3)
  else if leaf.endsWith ".a" then (leaf.dropRight 2)
  else leaf

theorem objective_c_dylib_canonicalizes_to_clean_framework :
    stripDylibSuffix "objective_c.dylib" = "objective_c" ∧
    stripDylibSuffix "my_bindings.dart" = "my_bindings" := by
  decide

/-! ## 2. Mach-O 64-Bit `__LINKEDIT` 8-Byte `stroff` Alignment & `LC_ID_DYLIB` Command Sizing (`bv_decide`) -/

/-- Round any 64-bit Mach-O offset or load-command size up to an 8-byte (`uint64_t`) pointer boundary. -/
def alignUp8 (x : BitVec 64) : BitVec 64 :=
  (x + 7#64) &&& 0xFFFFFFFFFFFFFFF8#64

/-- **Mach-O 64-Bit 8-Byte Alignment Theorem (`alignUp8_sound`)**:
    For all non-overflowing 64-bit offsets, `alignUp8 x` is divisible by 8 (`& 7 == 0`), `>= x`,
    strictly within `x + 7`, and idempotent (`alignUp8 (alignUp8 x) = alignUp8 x`). -/
theorem alignUp8_sound (x : BitVec 64)
    (hbound : x <= 0xFFFFFFFFFFFFFFF0#64) :
    (alignUp8 x &&& 7#64) = 0#64 ∧
    x <= alignUp8 x ∧
    alignUp8 x - x <= 7#64 ∧
    alignUp8 (alignUp8 x) = alignUp8 x := by
  bv_decide

/-- Size of a 64-bit Mach-O `dylib_command` (`24`-byte fixed header + `installNameLen` + NUL terminator, padded to 8 bytes). -/
def lcIdDylibCmdSize (installNameLen : BitVec 32) : BitVec 64 :=
  alignUp8 (24#64 + installNameLen.zeroExtend 64 + 1#64)

/-- **`LC_ID_DYLIB` Command Alignment & Header-Pad Safety Theorem**:
    For any framework install name `@rpath/<name>.framework/<name>` up to `1024` bytes, `lcIdDylibCmdSize`
    is strictly 8-byte aligned (`cmdsize % 8 == 0`), at least `32` bytes, and fits inside Mach-O header space
    whenever `sizeofcmds + newCmdSize <= firstSectionOffset`. -/
theorem lc_id_dylib_cmdsize_aligned8_and_bounded (nameLen : BitVec 32)
    (hlen : nameLen <= 1024#32) :
    let cmdSz := lcIdDylibCmdSize nameLen
    (cmdSz &&& 7#64) = 0#64 ∧
    32#64 <= cmdSz ∧
    cmdSz <= 1056#64 := by
  bv_decide

end Formal.HooksUriAndMachoAlign
