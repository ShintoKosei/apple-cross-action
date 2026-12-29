#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Pure-Python + `swift-plugin-server` hybrid SwiftCompilerPlugin JSON-IPC server.

Implements Swift 6.x compiler plugin wire framing (`uint64_le` byte length + UTF-8 JSON,
`protocolVersion: 8`) so modern Apple SDK `#externalMacro` declarations expand cleanly on
Linux, WSL2, Pure Native Windows, and Android Termux without Xcode's proprietary macOS-only
macro host bundles:

  - `FoundationMacros` (`#Predicate`, `#Expression`, `#bundle`): proxies live SwiftSyntax AST
    expansion to the host toolchain's `swift-plugin-server` + `libFoundationMacros` and rewrites
    Linux `FoundationEssentials` module qualifiers to Apple Darwin `Foundation`.
  - `PreviewsMacros` (`#Preview`, `@Previewable`): expands `#Preview` declarations cleanly to
    no-op top-level items in non-Xcode builds and satisfies `@Previewable` peer checks.
  - `SwiftUIMacros` (`@Entry`, `@Animatable`, `@AnimatableIgnored`, plus internal helper macros):
    synthesizes `EnvironmentKey` / `TransactionKey` / `ContainerValueKey` / `FocusedValueKey`
    storage & accessors for `@Entry`, and `SwiftUICore.Animatable` `AnimatablePair` conformances
    for `@Animatable` / `@AnimatableIgnored`.
  - `TipKitMacros` (`@Parameter`, `#Rule`), `StateReportingMacros`, `AppIntentsMacros`,
    `FoundationModelsMacros`, `SwiftDataMacros`: safe no-op or diagnostic-preserving fallbacks
    when third-party or SDK interfaces reference macro modules absent on non-macOS hosts.
"""

from __future__ import annotations

import json
import os
import re
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any, BinaryIO, Mapping

PROTOCOL_VERSION = 8

INTERCEPTED_MACRO_MODULES: tuple[str, ...] = (
    "FoundationMacros",
    "PreviewsMacros",
    "SwiftUIMacros",
    "SwiftDataMacros",
    "TipKitMacros",
    "StateReportingMacros",
    "AppIntentsMacros",
    "FoundationModelsMacros",
)

_VAR_DECL_RE = re.compile(
    r"(?:^|\s)(public|package|internal|fileprivate|private)?\s*"
    r"(?:static\s+)?var\s+(`?[A-Za-z_][A-Za-z0-9_]*`?)"
    r"(?:\s*:\s*([^=\{\n]+?))?"
    r"(?:\s*=\s*(.+))?$",
    re.DOTALL,
)

_STRUCT_HEADER_RE = re.compile(
    r"^(?:(public|package|internal|fileprivate|private)\s+)?(?:final\s+)?(?:struct|class)\s+(`?[A-Za-z_][A-Za-z0-9_]*`?)",
)


def _strip_comments_and_attrs_head(source: str) -> str:
    """Strip leading `@Attribute(...)` prefixes and single-line comments before `var`."""
    s = source.strip()
    idx = 0
    n = len(s)
    while idx < n:
        while idx < n and s[idx].isspace():
            idx += 1
        if idx + 1 < n and s[idx : idx + 2] == "//":
            nl = s.find("\n", idx)
            idx = n if nl == -1 else nl + 1
            continue
        if idx < n and s[idx] == "@":
            idx += 1
            while idx < n and (s[idx].isalnum() or s[idx] in ("_", ".")):
                idx += 1
            if idx < n and s[idx] == "(":
                depth = 1
                idx += 1
                in_str = False
                while idx < n and depth > 0:
                    ch = s[idx]
                    if in_str:
                        if ch == "\\" and idx + 1 < n:
                            idx += 2
                            continue
                        if ch == '"':
                            in_str = False
                    else:
                        if ch == '"':
                            in_str = True
                        elif ch == "(":
                            depth += 1
                        elif ch == ")":
                            depth -= 1
                    idx += 1
            continue
        break
    return s[idx:].strip()


def parse_entry_var_decl(decl_source: str) -> tuple[str, str, str, str | None] | None:
    """Parse `(access, ident, type_str, default_expr)` from an `@Entry var ...` declaration."""
    cleaned = _strip_comments_and_attrs_head(decl_source)
    m = _VAR_DECL_RE.search(cleaned)
    if not m:
        return None
    access = (m.group(1) or "").strip()
    ident = m.group(2).strip()
    type_str = (m.group(3) or "").strip()
    default_expr = m.group(4).strip() if m.group(4) is not None else None
    if not type_str and not default_expr:
        return None
    if default_expr is not None:
        # Trim trailing accessor block if present
        if default_expr.endswith("}") and "{" in default_expr:
            pass
    return (access, ident, type_str, default_expr)


def _resolve_entry_key_protocol(parent_source: str) -> tuple[str, bool]:
    """Return `(protocol_name, is_focused_values)` from enclosing `extension ...` syntax."""
    if re.search(r"\bFocusedValues\b", parent_source):
        return ("SwiftUI.FocusedValueKey", True)
    if re.search(r"\bTransaction\b", parent_source):
        return ("SwiftUICore.TransactionKey", False)
    if re.search(r"\bContainerValues\b", parent_source):
        return ("SwiftUICore.ContainerValueKey", False)
    return ("SwiftUICore.EnvironmentKey", False)


def expand_entry_macro(
    *,
    macro_role: str,
    decl_source: str,
    parent_source: str = "",
) -> tuple[list[str], list[dict[str, Any]]]:
    """Expand SwiftUI `@Entry` (`accessor` and `peer` roles)."""
    parsed = parse_entry_var_decl(decl_source)
    if parsed is None:
        return (
            [],
            [
                {
                    "severity": "error",
                    "position": {"fileName": "", "offset": 0},
                    "message": "@Entry requires a type annotation or default value on a 'var' declaration",
                    "highlights": [],
                    "notes": [],
                    "fixIts": [],
                }
            ],
        )
    _access, raw_ident, type_str, default_expr = parsed
    bare_ident = raw_ident.strip("`")
    key_name = f"__Key_{bare_ident}"
    protocol_name, is_focused = _resolve_entry_key_protocol(parent_source)

    if macro_role == "peer":
        if is_focused:
            base_type = type_str[:-1].strip() if type_str.endswith("?") else type_str
            return (
                [
                    f"private struct {key_name}: {protocol_name} {{\n"
                    f"    typealias Value = {base_type}\n"
                    f"}}"
                ],
                [],
            )
        eff_default = default_expr if (default_expr is not None and default_expr != "") else "nil"
        if type_str:
            key_body = f"    static var defaultValue: {type_str} {{ {eff_default} }}\n"
        elif re.match(r"^(?:true|false|-?\d+(?:\.\d+)?|\".*\"|nil)$", eff_default):
            key_body = f"    static let defaultValue = {eff_default}\n"
        else:
            key_body = f"    nonisolated(unsafe) static let defaultValue = {eff_default}\n"
        return (
            [
                f"private struct {key_name}: {protocol_name} {{\n"
                f"{key_body}"
                f"}}"
            ],
            [],
        )

    if macro_role == "accessor":
        return (
            [
                f"get {{ self[{key_name}.self] }}",
                f"set {{ self[{key_name}.self] = newValue }}",
            ],
            [],
        )

    return ([], [])


def _extract_animatable_properties(decl_source: str) -> tuple[str, list[tuple[str, str]]]:
    """Extract `(type_access, [(prop_name, prop_type), ...])` from an `@Animatable` struct/class."""
    hm = _STRUCT_HEADER_RE.search(_strip_comments_and_attrs_head(decl_source))
    type_access = (hm.group(1) or "").strip() if hm else ""

    open_brace = decl_source.find("{")
    close_brace = decl_source.rfind("}")
    if open_brace == -1 or close_brace <= open_brace:
        return (type_access, [])

    body = decl_source[open_brace + 1 : close_brace]
    props: list[tuple[str, str]] = []
    depth = 0
    pending_ignored = False

    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("//"):
            continue
        if depth == 0:
            if "@AnimatableIgnored" in line:
                pending_ignored = True
            cleaned = _strip_comments_and_attrs_head(line)
            if (
                cleaned.startswith(("var ", "public var ", "internal var ", "package var "))
                and "static " not in cleaned
            ):
                # Exclude computed properties (`var x: Double { ... }`) unless observer-only
                var_part = cleaned.split("{", 1)[0].strip()
                m = re.match(
                    r"^(?:(?:public|internal|package)\s+)?var\s+(`?[A-Za-z_][A-Za-z0-9_]*`?)\s*:\s*([^=]+?)(?:\s*=.*)?$",
                    var_part,
                )
                has_computed_body = "{" in cleaned and "=" not in cleaned.split("{", 1)[0] and (
                    "get" in cleaned or "return" in cleaned or "didSet" not in cleaned and "willSet" not in cleaned
                )
                if m and not pending_ignored and not has_computed_body:
                    pname = m.group(1).strip()
                    ptype = m.group(2).strip()
                    if pname != "animatableData" and pname != "body":
                        props.append((pname, ptype))
                pending_ignored = False
            elif not line.startswith("@"):
                pending_ignored = False

        # Update brace depth outside string literals
        in_str = False
        i = 0
        while i < len(line):
            ch = line[i]
            if in_str:
                if ch == "\\" and i + 1 < len(line):
                    i += 2
                    continue
                if ch == '"':
                    in_str = False
            else:
                if ch == "/" and i + 1 < len(line) and line[i + 1] == "/":
                    break
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth = max(0, depth - 1)
            i += 1

    return (type_access, props)


def _build_animatable_pair_member(access_prefix: str, props: list[tuple[str, str]]) -> str:
    vis = f"{access_prefix} " if access_prefix in ("public", "package") else ""
    if not props:
        return (
            f"{vis}var animatableData: SwiftUICore.EmptyAnimatableData {{\n"
            f"    get {{ .init() }}\n"
            f"    set {{}}\n"
            f"}}"
        )
    if len(props) == 1:
        name, t0 = props[0]
        return (
            f"{vis}var animatableData: {t0} {{\n"
            f"    get {{ {name} }}\n"
            f"    set {{ {name} = newValue }}\n"
            f"}}"
        )

    def _pair_type(items: list[tuple[str, str]]) -> str:
        if len(items) == 1:
            return items[0][1]
        return f"SwiftUICore.AnimatablePair<{items[0][1]}, {_pair_type(items[1:])}>"

    def _pair_init(items: list[tuple[str, str]]) -> str:
        if len(items) == 1:
            return items[0][0]
        return f".init({items[0][0]}, {_pair_init(items[1:])})"

    set_lines: list[str] = []
    cursor = "newValue"
    for idx, (pname, _ptype) in enumerate(props):
        if idx == len(props) - 1:
            set_lines.append(f"        {pname} = {cursor}")
        else:
            set_lines.append(f"        {pname} = {cursor}.first")
            cursor = f"{cursor}.second"

    pair_t = _pair_type(props)
    pair_v = _pair_init(props)
    set_block = "\n".join(set_lines)
    return (
        f"{vis}var animatableData: {pair_t} {{\n"
        f"    get {{ {pair_v} }}\n"
        f"    set {{\n{set_block}\n    }}\n"
        f"}}"
    )


def expand_animatable_macro(
    *,
    macro_role: str,
    decl_source: str,
    extended_type_source: str = "",
) -> tuple[list[str], list[dict[str, Any]]]:
    """Expand SwiftUI `@Animatable` (`extension` and `member` roles)."""
    if macro_role in ("extension", "conformance"):
        ext_type = extended_type_source.strip()
        if not ext_type:
            hm = _STRUCT_HEADER_RE.search(_strip_comments_and_attrs_head(decl_source))
            ext_type = hm.group(2).strip() if hm else ""
        if not ext_type:
            return ([], [])
        return ([f"extension {ext_type}: SwiftUICore.Animatable {{}}"], [])

    if macro_role == "member":
        access, props = _extract_animatable_properties(decl_source)
        return ([_build_animatable_pair_member(access, props)], [])

    return ([], [])


_CLASS_HEADER_RE = re.compile(
    r"^(?:(public|package|internal|fileprivate|private)\s+)?(final\s+)?(class|actor)\s+(`?[A-Za-z_][A-Za-z0-9_]*`?)",
)


def _extract_attr_call_args(raw_line: str, attr_name: str) -> str | None:
    """Extract verbatim argument text inside `@Attribute(...)` or `@Relationship(...)` if present."""
    needle = f"@{attr_name}"
    pos = raw_line.find(needle)
    if pos == -1:
        return None
    idx = pos + len(needle)
    n = len(raw_line)
    while idx < n and raw_line[idx].isspace():
        idx += 1
    if idx >= n or raw_line[idx] != "(":
        return ""
    depth = 1
    idx += 1
    start = idx
    in_str = False
    while idx < n and depth > 0:
        ch = raw_line[idx]
        if in_str:
            if ch == "\\" and idx + 1 < n:
                idx += 2
                continue
            if ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return raw_line[start:idx].strip()
        idx += 1
    return ""


def _is_persisted_stored_var_decl(member_source: str) -> tuple[bool, str, str, str | None, str | None, str | None]:
    """Inspect a class member declaration for `@Model` persistence.

    Returns `(is_persisted, prop_name, prop_type, default_expr, attr_args, rel_args)`.
    """
    raw = member_source.strip()
    if "@Transient" in raw or "@_PersistedProperty" in raw or "@_TransformablePersistedProperty" in raw:
        return (False, "", "", None, None, None)
    attr_args = _extract_attr_call_args(raw, "Attribute")
    rel_args = _extract_attr_call_args(raw, "Relationship")
    cleaned = _strip_comments_and_attrs_head(raw)
    if not re.match(r"^(?:(?:public|package|internal|fileprivate|private)\s+)?var\s+", cleaned):
        return (False, "", "", None, None, None)
    if re.search(r"\b(static|class|lazy)\s+var\b", cleaned):
        return (False, "", "", None, None, None)

    # Check if computed property (`var x: Int { ... }` without `=`)
    brace_pos = cleaned.find("{")
    eq_pos = cleaned.find("=")
    if brace_pos != -1 and (eq_pos == -1 or brace_pos < eq_pos):
        body_inside = cleaned[brace_pos + 1 :].strip()
        if not (body_inside.startswith("didSet") or body_inside.startswith("willSet")):
            return (False, "", "", None, None, None)

    head_part = cleaned[:brace_pos].strip() if (brace_pos != -1 and (eq_pos == -1 or brace_pos < eq_pos)) else cleaned
    m = re.match(
        r"^(?:(?:public|package|internal|fileprivate|private)\s+)?var\s+(`?[A-Za-z_][A-Za-z0-9_]*`?)\s*:\s*([^=\n]+?)(?:\s*=\s*(.+))?$",
        head_part,
        re.DOTALL,
    )
    if not m:
        return (False, "", "", None, None, None)
    pname = m.group(1).strip()
    ptype = m.group(2).strip()
    def_expr = m.group(3).strip() if m.group(3) is not None else None
    if pname.strip("`").startswith("_$"):
        return (False, "", "", None, None, None)
    return (True, pname, ptype, def_expr, attr_args, rel_args)


def _parse_model_class_info(
    decl_source: str,
) -> tuple[str, bool, str, bool, list[tuple[str, str, str | None, str | None, str | None]]]:
    """Return `(access, is_final, class_name, has_explicit_init, persisted_props)`."""
    hm = _CLASS_HEADER_RE.search(_strip_comments_and_attrs_head(decl_source))
    access = (hm.group(1) or "").strip() if hm else ""
    is_final = bool(hm and hm.group(2))
    cls_name = hm.group(4).strip() if hm else "Model"

    open_b = decl_source.find("{")
    close_b = decl_source.rfind("}")
    if open_b == -1 or close_b <= open_b:
        return (access, is_final, cls_name, False, [])

    body = decl_source[open_b + 1 : close_b]
    props: list[tuple[str, str, str | None, str | None, str | None]] = []
    has_explicit_init = False
    depth = 0
    attr_Carry: list[str] = []

    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("//"):
            continue
        if depth == 0:
            if line.startswith("@") and "var " not in line and "func " not in line and "init" not in line:
                attr_Carry.append(line)
            else:
                combined = (" ".join(attr_Carry) + " " + line).strip() if attr_Carry else line
                attr_Carry.clear()
                stripped_member = _strip_comments_and_attrs_head(combined)
                if re.match(r"^(?:(?:public|package|internal|fileprivate|private|required|convenience)\s+)*init\s*[\(<]", stripped_member):
                    has_explicit_init = True
                ok, pname, ptype, def_expr, a_args, r_args = _is_persisted_stored_var_decl(combined)
                if ok:
                    props.append((pname, ptype, def_expr, a_args, r_args))

        in_str = False
        i = 0
        while i < len(line):
            ch = line[i]
            if in_str:
                if ch == "\\" and i + 1 < len(line):
                    i += 2
                    continue
                if ch == '"':
                    in_str = False
            else:
                if ch == "/" and i + 1 < len(line) and line[i + 1] == "/":
                    break
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth = max(0, depth - 1)
            i += 1

    return (access, is_final, cls_name, has_explicit_init, props)


def expand_swiftdata_model_macro(
    *,
    macro_role: str,
    decl_source: str,
    extended_type_source: str = "",
) -> tuple[list[str], list[dict[str, Any]]]:
    """Expand SwiftData `@Model` (`PersistentModelMacro`)."""
    if macro_role == "memberAttribute":
        ok, _pn, _pt, _df, _aa, _ra = _is_persisted_stored_var_decl(decl_source)
        return (["@_PersistedProperty"] if ok else [], [])

    if macro_role in ("extension", "conformance"):
        ext_t = extended_type_source.strip()
        if not ext_t:
            _acc, _fin, ext_t, _hi, _pr = _parse_model_class_info(decl_source)
        if not ext_t:
            return ([], [])
        return (
            [
                f"extension {ext_t}: SwiftData.PersistentModel {{}}",
                f"extension {ext_t}: Observation.Observable {{}}",
            ],
            [],
        )

    if macro_role == "member":
        access, is_final, cls_name, has_init, props = _parse_model_class_info(decl_source)
        vis = f"{access} " if access in ("public", "package") else ""
        req_kw = "" if is_final else "required "

        meta_items: list[str] = []
        for pname, _ptype, def_expr, a_args, r_args in props:
            bare = pname.strip("`")
            def_arg = def_expr if def_expr is not None else "nil"
            meta_expr = "nil"
            if a_args is not None:
                meta_expr = f"SwiftData.Schema.Attribute({a_args})" if a_args else "SwiftData.Schema.Attribute()"
            elif r_args is not None:
                meta_expr = f"SwiftData.Schema.Relationship({r_args})" if r_args else "SwiftData.Schema.Relationship()"
            meta_items.append(
                f'        SwiftData.Schema.PropertyMetadata(name: "{bare}", keypath: \\{cls_name}.{pname}, defaultValue: {def_arg}, metadata: {meta_expr})'
            )
        meta_body = ",\n".join(meta_items)

        members: list[str] = [
            f"@Transient private var _$backingData: any SwiftData.BackingData<{cls_name}> = {cls_name}.createBackingData()",
            f"{vis}var persistentBackingData: any SwiftData.BackingData<{cls_name}> {{\n"
            f"    get {{ self._$backingData }}\n"
            f"    set {{ self._$backingData = newValue }}\n"
            f"}}",
            f"{vis}static var schemaMetadata: [SwiftData.Schema.PropertyMetadata] {{\n"
            f"    return [\n{meta_body}\n    ]\n"
            f"}}",
            f"{vis}{req_kw}init(backingData: any SwiftData.BackingData<{cls_name}>) {{\n"
            + "".join(f"    _{p[0].strip('`')} = _SwiftDataNoType()\n" for p in props)
            + f"    self._$backingData = backingData\n"
            f"}}",
            "@Transient private let _$observationRegistrar = Observation.ObservationRegistrar()",
            f"internal nonisolated func access<Member>(keyPath: KeyPath<{cls_name}, Member>) {{\n"
            f"    _$observationRegistrar.access(self, keyPath: keyPath)\n"
            f"}}",
            f"internal nonisolated func withMutation<Member, MutationResult>(keyPath: KeyPath<{cls_name}, Member>, _ mutation: () throws -> MutationResult) rethrows -> MutationResult {{\n"
            f"    try _$observationRegistrar.withMutation(of: self, keyPath: keyPath, mutation)\n"
            f"}}",
            "struct _SwiftDataNoType {}",
        ]
        if not has_init and all(p[2] is not None for p in props):
            init_assigns = "".join(f"    self.{p[0]} = {p[2]}\n" for p in props if p[2] is not None)
            members.append(f"{vis}init() {{\n{init_assigns}}}")
        return (members, [])

    return ([], [])


def expand_swiftdata_persisted_property_macro(
    *,
    macro_role: str,
    decl_source: str,
    transformable: bool = False,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Expand `@_PersistedProperty` / `@_TransformablePersistedProperty` (`peer` and `accessor`)."""
    ok, pname, _ptype, _def_expr, _aa, _ra = _is_persisted_stored_var_decl(
        decl_source.replace("@_PersistedProperty", "").replace("@_TransformablePersistedProperty", "")
    )
    if not ok:
        parsed = parse_entry_var_decl(decl_source)
        if parsed is None:
            return ([], [])
        pname = parsed[1]
    bare = pname.strip("`")
    peer_var = f"_{bare}"
    getter_fn = "getTransformableValue" if transformable else "getValue"
    setter_fn = "setTransformableValue" if transformable else "setValue"

    if macro_role == "peer":
        return ([f"@Transient private var {peer_var}: _SwiftDataNoType = _SwiftDataNoType()"], [])

    if macro_role == "accessor":
        return (
            [
                f"@storageRestrictions(accesses: _$backingData, initializes: {peer_var})\n"
                f"init(initialValue) {{\n"
                f"    _$backingData.{setter_fn}(forKey: \\.{pname}, to: initialValue)\n"
                f"    {peer_var} = _SwiftDataNoType()\n"
                f"}}",
                f"get {{\n"
                f"    _$observationRegistrar.access(self, keyPath: \\.{pname})\n"
                f"    return self.{getter_fn}(forKey: \\.{pname})\n"
                f"}}",
                f"set {{\n"
                f"    _$observationRegistrar.withMutation(of: self, keyPath: \\.{pname}) {{\n"
                f"        self.{setter_fn}(forKey: \\.{pname}, to: newValue)\n"
                f"    }}\n"
                f"}}",
            ],
            [],
        )

    return ([], [])


def expand_swiftdata_model_actor_macro(
    *,
    macro_role: str,
    decl_source: str,
    extended_type_source: str = "",
) -> tuple[list[str], list[dict[str, Any]]]:
    """Expand `@ModelActor` (`PersistentModelActorMacro`)."""
    hm = _CLASS_HEADER_RE.search(_strip_comments_and_attrs_head(decl_source))
    access = (hm.group(1) or "").strip() if hm else ""
    actor_name = extended_type_source.strip() or (hm.group(4).strip() if hm else "ModelActor")
    vis = f"{access} " if access in ("public", "package") else ""

    if macro_role in ("extension", "conformance"):
        return ([f"extension {actor_name}: SwiftData.ModelActor {{}}"], [])

    if macro_role == "member":
        return (
            [
                f"{vis}nonisolated let modelExecutor: any SwiftData.ModelExecutor",
                f"{vis}nonisolated let modelContainer: SwiftData.ModelContainer",
                f"{vis}init(modelContainer: SwiftData.ModelContainer) {{\n"
                f"    let modelContext = SwiftData.ModelContext(modelContainer)\n"
                f"    self.modelExecutor = SwiftData.DefaultSerialModelExecutor(modelContext: modelContext)\n"
                f"    self.modelContainer = modelContainer\n"
                f"}}",
            ],
            [],
        )

    return ([], [])


def _extract_query_element_type(result_type: str) -> str:
    t = result_type.strip()
    if t.startswith("[") and t.endswith("]"):
        return t[1:-1].strip()
    m_arr = re.match(r"^(?:Swift\.)?Array<(.+)>$", t)
    if m_arr:
        return m_arr.group(1).strip()
    m_sec = re.match(r"^(?:SwiftData\.)?SectionedResults<([^,>]+),.+>$", t)
    if m_sec:
        return m_sec.group(1).strip()
    return t


def expand_swiftdata_query_macro(
    *,
    macro_role: str,
    decl_source: str,
    attr_source: str = "",
) -> tuple[list[str], list[dict[str, Any]]]:
    """Expand `_SwiftData_SwiftUI` `@Query` (`QueryMacro` `peer` and `accessor` roles)."""
    call_args = _extract_attr_call_args(attr_source, "Query") if attr_source else None
    if call_args is None:
        call_args = _extract_attr_call_args(decl_source, "Query") or ""

    cleaned = _strip_comments_and_attrs_head(decl_source)
    m = re.match(
        r"^(?:(public|package|internal|fileprivate|private)(?:\(set\))?\s+)?var\s+(`?[A-Za-z_][A-Za-z0-9_]*`?)\s*:\s*([^=\{\n]+)",
        cleaned,
    )
    if not m:
        return ([], [])
    access = (m.group(1) or "").strip()
    pname = m.group(2).strip()
    result_type = m.group(3).strip()
    bare = pname.strip("`")
    elem_type = _extract_query_element_type(result_type)

    if macro_role == "peer":
        vis = f"{access} " if access in ("private", "fileprivate", "public", "package") else "private "
        return (
            [f"{vis}var _{bare}: _SwiftData_SwiftUI.Query<{elem_type}, {result_type}> = .init({call_args})"],
            [],
        )

    if macro_role == "accessor":
        return (
            [
                f"get {{\n"
                f"    _{bare}.wrappedValue\n"
                f"}}"
            ],
            [],
        )

    return ([], [])


def rewrite_foundation_essentials_for_darwin(expanded_source: str) -> str:
    """Rewrite Linux `FoundationEssentials` references to Apple Darwin `Foundation`."""
    out = expanded_source.replace("FoundationEssentials::", "Foundation::")
    out = out.replace("FoundationEssentials.", "Foundation.")
    return out


class UpstreamPluginProxy:
    """Lazy persistent JSON-IPC proxy to `swift-plugin-server` for native `.so`/`.dll` macros."""

    def __init__(self, config: Mapping[str, Any]) -> None:
        self._server_bin = str(config.get("plugin_server_bin") or "")
        self._foundation_lib = str(config.get("foundation_plugin_lib") or "")
        self._extra_env = dict(config.get("env") or {})
        self._proc: subprocess.Popen[bytes] | None = None
        self._loaded = False

    def available(self) -> bool:
        return bool(
            self._server_bin
            and self._foundation_lib
            and Path(self._server_bin).is_file()
            and Path(self._foundation_lib).is_file()
        )

    def _ensure_started(self) -> bool:
        if self._proc is not None and self._proc.poll() is None:
            return True
        if not self.available():
            return False

        child_env = dict(os.environ)
        for k, v in self._extra_env.items():
            if k == "LD_LIBRARY_PATH" and child_env.get("LD_LIBRARY_PATH"):
                child_env[k] = f"{v}:{child_env['LD_LIBRARY_PATH']}"
            elif k == "PATH" and child_env.get("PATH"):
                child_env[k] = f"{v}{os.pathsep}{child_env['PATH']}"
            else:
                child_env[k] = str(v)

        self._proc = subprocess.Popen(
            [self._server_bin],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=sys.stderr,
            env=child_env,
        )
        cap_resp = self.roundtrip(
            {"getCapability": {"capability": {"protocolVersion": PROTOCOL_VERSION}}}
        )
        if cap_resp is None:
            return False
        load_resp = self.roundtrip(
            {
                "loadPluginLibrary": {
                    "libraryPath": self._foundation_lib,
                    "moduleName": "FoundationMacros",
                }
            }
        )
        self._loaded = bool(
            load_resp and load_resp.get("loadPluginLibraryResult", {}).get("loaded")
        )
        return self._loaded

    def roundtrip(self, payload: Mapping[str, Any]) -> dict[str, Any] | None:
        if self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
            if payload.get("getCapability") is None and not self._ensure_started():
                return None
        assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
        raw = json.dumps(payload).encode("utf-8")
        try:
            self._proc.stdin.write(struct.pack("<Q", len(raw)) + raw)
            self._proc.stdin.flush()
            hdr = _read_exact_bytes(self._proc.stdout, 8)
            if not hdr:
                return None
            resp_len = struct.unpack("<Q", hdr)[0]
            body = _read_exact_bytes(self._proc.stdout, resp_len)
            if len(body) != resp_len:
                return None
            return json.loads(body.decode("utf-8"))
        except OSError:
            return None

    def expand_foundation(self, msg: Mapping[str, Any]) -> dict[str, Any] | None:
        if not self._ensure_started():
            return None
        resp = self.roundtrip(msg)
        if resp is None:
            return None
        for key in ("expandMacroResult", "expandFreestandingMacroResult"):
            if key in resp and isinstance(resp[key], dict):
                src = resp[key].get("expandedSource")
                if isinstance(src, str):
                    resp[key]["expandedSource"] = rewrite_foundation_essentials_for_darwin(src)
        if "expandAttachedMacroResult" in resp and isinstance(resp["expandAttachedMacroResult"], dict):
            srcs = resp["expandAttachedMacroResult"].get("expandedSources")
            if isinstance(srcs, list):
                resp["expandAttachedMacroResult"]["expandedSources"] = [
                    rewrite_foundation_essentials_for_darwin(s) if isinstance(s, str) else s
                    for s in srcs
                ]
        return resp

    def close(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            try:
                if self._proc.stdin:
                    self._proc.stdin.close()
                self._proc.wait(timeout=2)
            except Exception:
                self._proc.kill()
        self._proc = None


def _read_exact_bytes(stream: BinaryIO, n: int) -> bytes:
    chunks: list[bytes] = []
    remaining = n
    while remaining > 0:
        piece = stream.read(remaining)
        if not piece:
            break
        chunks.append(piece)
        remaining -= len(piece)
    return b"".join(chunks)


def handle_plugin_message(
    msg: Mapping[str, Any],
    *,
    upstream: UpstreamPluginProxy | None = None,
) -> dict[str, Any]:
    """Dispatch a single decoded HostToPluginMessage and return a PluginToHostMessage."""
    if "getCapability" in msg:
        return {
            "getCapabilityResult": {
                "capability": {
                    "protocolVersion": PROTOCOL_VERSION,
                }
            }
        }

    if "loadPluginLibrary" in msg:
        return {"loadPluginLibraryResult": {"loaded": True, "diagnostics": []}}

    if "expandFreestandingMacro" in msg:
        req = msg["expandFreestandingMacro"]
        macro = req.get("macro") or {}
        module_name = str(macro.get("moduleName") or "")
        type_name = str(macro.get("typeName") or "")
        syntax = req.get("syntax") or {}
        source = str(syntax.get("source") or "")

        if module_name == "FoundationMacros":
            if upstream is not None:
                proxied = upstream.expand_foundation(msg)
                if proxied is not None:
                    return proxied
            if type_name == "BundleMacro":
                return {
                    "expandMacroResult": {
                        "expandedSource": "Foundation.Bundle.main",
                        "diagnostics": [],
                    }
                }

        if module_name == "PreviewsMacros":
            # `#Preview` freestanding declaration macro expands cleanly to empty top-level source
            return {"expandMacroResult": {"expandedSource": "", "diagnostics": []}}

        if module_name == "SwiftUIMacros":
            if type_name in ("EntryTypeCheckMacro", "EntryTypeCheckClassMacro"):
                return {"expandMacroResult": {"expandedSource": "()", "diagnostics": []}}
            if type_name in ("SendableEntryDefaultMacro", "UnsafeEntryDefaultMacro"):
                m_val = re.search(r"#_EntryDefaultValue\((.+),\s*macroName:", source, re.DOTALL)
                val_expr = m_val.group(1).strip() if m_val else "nil"
                return {
                    "expandMacroResult": {
                        "expandedSource": f"static var defaultValue: Value {{ {val_expr} }}",
                        "diagnostics": [],
                    }
                }
            if type_name == "AnimatablePropertyMacro":
                m_t = re.search(r"#_SwiftUIAnimatableProperty\((.+)\)", source, re.DOTALL)
                inner = m_t.group(1).strip() if m_t else "SwiftUICore.EmptyAnimatableData.self"
                return {"expandMacroResult": {"expandedSource": inner, "diagnostics": []}}
            if type_name == "InvalidAnimatablePropertyMacro":
                return {
                    "expandMacroResult": {
                        "expandedSource": "SwiftUICore.EmptyAnimatableData.self",
                        "diagnostics": [],
                    }
                }
            return {"expandMacroResult": {"expandedSource": "", "diagnostics": []}}

        return {"expandMacroResult": {"expandedSource": "", "diagnostics": []}}

    if "expandAttachedMacro" in msg:
        req = msg["expandAttachedMacro"]
        macro = req.get("macro") or {}
        module_name = str(macro.get("moduleName") or "")
        type_name = str(macro.get("typeName") or "")
        macro_role = str(req.get("macroRole") or "")
        decl_source = str((req.get("declSyntax") or {}).get("source") or "")
        parent_source = str((req.get("parentDeclSyntax") or {}).get("source") or "")
        ext_type_source = str((req.get("extendedTypeSyntax") or {}).get("source") or "")
        attr_source = str((req.get("attributeSyntax") or {}).get("source") or "")

        if module_name == "FoundationMacros" and upstream is not None:
            proxied = upstream.expand_foundation(msg)
            if proxied is not None:
                return proxied

        if module_name == "PreviewsMacros":
            return {"expandAttachedMacroResult": {"expandedSources": [], "diagnostics": []}}

        if module_name == "SwiftUIMacros":
            if type_name == "EntryMacro":
                sources, diags = expand_entry_macro(
                    macro_role=macro_role,
                    decl_source=decl_source,
                    parent_source=parent_source,
                )
                return {
                    "expandAttachedMacroResult": {
                        "expandedSources": sources,
                        "diagnostics": diags,
                    }
                }
            if type_name == "AnimatableValuesMacro":
                sources, diags = expand_animatable_macro(
                    macro_role=macro_role,
                    decl_source=decl_source,
                    extended_type_source=ext_type_source,
                )
                return {
                    "expandAttachedMacroResult": {
                        "expandedSources": sources,
                        "diagnostics": diags,
                    }
                }
            if type_name == "AnimatableIgnoredMacro":
                if macro_role == "accessor":
                    return {
                        "expandAttachedMacroResult": {
                            "expandedSources": ["willSet {}"],
                            "diagnostics": [],
                        }
                    }
                return {"expandAttachedMacroResult": {"expandedSources": [], "diagnostics": []}}

            return {"expandAttachedMacroResult": {"expandedSources": [], "diagnostics": []}}

        if module_name == "SwiftDataMacros":
            if type_name == "PersistentModelMacro":
                sources, diags = expand_swiftdata_model_macro(
                    macro_role=macro_role,
                    decl_source=decl_source,
                    extended_type_source=ext_type_source,
                )
                return {"expandAttachedMacroResult": {"expandedSources": sources, "diagnostics": diags}}
            if type_name in ("PersistedPropertyMacro", "TransformablePersistedPropertyMacro"):
                sources, diags = expand_swiftdata_persisted_property_macro(
                    macro_role=macro_role,
                    decl_source=decl_source,
                    transformable=(type_name == "TransformablePersistedPropertyMacro"),
                )
                return {"expandAttachedMacroResult": {"expandedSources": sources, "diagnostics": diags}}
            if type_name == "PersistentModelActorMacro":
                sources, diags = expand_swiftdata_model_actor_macro(
                    macro_role=macro_role,
                    decl_source=decl_source,
                    extended_type_source=ext_type_source,
                )
                return {"expandAttachedMacroResult": {"expandedSources": sources, "diagnostics": diags}}
            if type_name == "QueryMacro":
                sources, diags = expand_swiftdata_query_macro(
                    macro_role=macro_role,
                    decl_source=decl_source,
                    attr_source=attr_source,
                )
                return {"expandAttachedMacroResult": {"expandedSources": sources, "diagnostics": diags}}
            return {"expandAttachedMacroResult": {"expandedSources": [], "diagnostics": []}}

        if module_name == "TipKitMacros" and type_name == "ParameterMacro":
            parsed = parse_entry_var_decl(decl_source)
            if parsed is not None:
                _acc, raw_id, _t_str, def_expr = parsed
                bare_id = raw_id.strip("`")
                backing = f"__tip_param_{bare_id}"
                if macro_role == "peer":
                    init_part = f" = {def_expr}" if def_expr else ""
                    return {
                        "expandAttachedMacroResult": {
                            "expandedSources": [f"private static var {backing}: {_t_str}{init_part}"],
                            "diagnostics": [],
                        }
                    }
                if macro_role == "accessor":
                    return {
                        "expandAttachedMacroResult": {
                            "expandedSources": [
                                f"get {{ Self.{backing} }}",
                                f"set {{ Self.{backing} = newValue }}",
                            ],
                            "diagnostics": [],
                        }
                    }

        return {"expandAttachedMacroResult": {"expandedSources": [], "diagnostics": []}}

    return {}


def load_plugin_config(config_path: str | Path | None = None) -> dict[str, Any]:
    """Load `macro-plugin-config.json` adjacent to launcher or passed explicitly."""
    candidates: list[Path] = []
    if config_path:
        candidates.append(Path(config_path))
    env_cfg = os.environ.get("APPLE_CROSS_MACRO_PLUGIN_CONFIG", "").strip()
    if env_cfg:
        candidates.append(Path(env_cfg))
    candidates.append(Path(__file__).resolve().parent / "macro-plugin-config.json")
    for cand in candidates:
        if cand.is_file():
            try:
                data = json.loads(cand.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except (OSError, json.JSONDecodeError):
                continue
    return {}


def serve_stdio(config: Mapping[str, Any] | None = None) -> int:
    """Run the SwiftCompilerPlugin JSON-IPC loop over binary stdin/stdout."""
    if os.name == "nt":
        try:
            import msvcrt

            if hasattr(sys.stdin, "fileno"):
                msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
            if hasattr(sys.stdout, "fileno"):
                msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)
        except (ImportError, OSError):
            pass

    cfg = dict(config) if config is not None else load_plugin_config()
    upstream = UpstreamPluginProxy(cfg)
    stdin_buf = sys.stdin.buffer
    stdout_buf = sys.stdout.buffer

    try:
        while True:
            hdr = _read_exact_bytes(stdin_buf, 8)
            if not hdr or len(hdr) < 8:
                break
            msg_len = struct.unpack("<Q", hdr)[0]
            if msg_len == 0:
                continue
            body = _read_exact_bytes(stdin_buf, msg_len)
            if len(body) < msg_len:
                break
            msg = json.loads(body.decode("utf-8"))
            resp = handle_plugin_message(msg, upstream=upstream)
            out_bytes = json.dumps(resp).encode("utf-8")
            stdout_buf.write(struct.pack("<Q", len(out_bytes)) + out_bytes)
            stdout_buf.flush()
    finally:
        upstream.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    cfg_path: str | None = None
    idx = 0
    while idx < len(args):
        if args[idx] == "--config" and idx + 1 < len(args):
            cfg_path = args[idx + 1]
            idx += 2
            continue
        if args[idx].startswith("--config="):
            cfg_path = args[idx].split("=", 1)[1]
            idx += 1
            continue
        idx += 1
    return serve_stdio(load_plugin_config(cfg_path))


if __name__ == "__main__":
    raise SystemExit(main())
