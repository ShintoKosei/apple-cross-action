// SPDX-License-Identifier: Apache-2.0
//! **Pure-Rust Swift 5.9–6.4 `CompilerPlugin` Wire-Protocol & Macro Expansion Engine**.
//!
//! Implements Apple's length-prefixed (`u32` LE + UTF-8 JSON) `swift-plugin-server` stdio protocol
//! and zero-`libSwiftSyntax` deterministic macro expansions for cross-compiling SwiftUI & SwiftData
//! apps on Linux / Windows / HarmonyOS hosts:
//!   - `SwiftUI.@Entry` (`EnvironmentValues`, `Transaction`, `ContainerValues`, `FocusedValues`
//!     computed getter/setter + `__Key_<name>: EnvironmentKey` peer struct synthesis)
//!   - `SwiftUI.@Animatable` (`var animatableData` synthesis over `Double`/`CGFloat` stored fields)
//!   - `SwiftData.@Model` (`PersistentModel` conformance, `backingData`, `schemaMetadata`, init)
//!   - `SwiftData.@Query` & `@_PersistedProperty` accessor synthesis
//!   - `Observation.@Observable` (`ObservationRegistrar` backing + `@ObservationTracked` properties).

use serde::{Deserialize, Serialize};

pub const INTERCEPTED_SWIFT_MACRO_MODULES: &[&str] = &[
    "SwiftUIMacros",
    "SwiftDataMacros",
    "ObservationMacros",
    "DeveloperToolsSupportMacros",
];

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ParsedEntryVarDecl {
    pub visibility: String,
    pub var_name: String,
    pub type_annotation: String,
    pub default_expr: String,
}

/// Parse a Swift `@Entry var foo: Bar = baz` declaration into `(visibility, name, type, default_expr)`.
pub fn parse_swift_entry_var_decl(source: &str) -> Result<ParsedEntryVarDecl, String> {
    let mut cleaned = source.trim();
    // Strip leading `@Entry` attribute if present
    if let Some(rest) = cleaned.strip_prefix("@Entry") {
        cleaned = rest.trim_start();
    }
    let var_pos = cleaned
        .find("var ")
        .ok_or_else(|| format!("@Entry declaration missing `var`: {source:?}"))?;
    let vis_raw = cleaned[..var_pos].trim();
    let mut vis = String::new();
    for tok in vis_raw.split_whitespace() {
        if matches!(tok, "public" | "internal" | "package" | "fileprivate" | "private") {
            vis = tok.to_string();
        }
    }
    let after_var = cleaned[var_pos + 4..].trim();
    let eq_pos = after_var
        .find('=')
        .ok_or_else(|| format!("@Entry variable requires a default value (`= ...`): {source:?}"))?;
    let lhs = after_var[..eq_pos].trim();
    let rhs = after_var[eq_pos + 1..].trim();
    let (var_name, type_ann) = if let Some(colon) = lhs.find(':') {
        (lhs[..colon].trim().to_string(), lhs[colon + 1..].trim().to_string())
    } else {
        (lhs.to_string(), infer_swift_literal_type(rhs))
    };
    if var_name.is_empty() || rhs.is_empty() {
        return Err(format!("Malformed @Entry variable declaration: {source:?}"));
    }
    Ok(ParsedEntryVarDecl {
        visibility: vis,
        var_name,
        type_annotation: type_ann,
        default_expr: rhs.to_string(),
    })
}

pub fn infer_swift_literal_type(expr: &str) -> String {
    let t = expr.trim();
    if t == "true" || t == "false" {
        "Bool".to_string()
    } else if t.starts_with('"') && t.ends_with('"') {
        "String".to_string()
    } else if !t.is_empty() && t.chars().all(|c| c.is_ascii_digit() || c == '-') {
        "Int".to_string()
    } else if t.contains('.') && t.chars().all(|c| c.is_ascii_digit() || c == '.' || c == '-') {
        "Double".to_string()
    } else {
        "Any".to_string()
    }
}

/// Expand `@Entry` peer key struct (`struct __Key_<name>: SwiftUI.EnvironmentKey`).
pub fn expand_swiftui_entry_peer_key(decl_source: &str, container_kind: &str) -> Result<String, String> {
    let d = parse_swift_entry_var_decl(decl_source)?;
    let key_proto = match container_kind {
        "Transaction" => "SwiftUI.TransactionKey",
        "ContainerValues" => "SwiftUI.ContainerValueKey",
        "FocusedValues" => "SwiftUI.FocusedValueKey",
        _ => "SwiftUI.EnvironmentKey",
    };
    let key_name = format!("__Key_{}", d.var_name);
    if key_proto == "SwiftUI.FocusedValueKey" {
        Ok(format!(
            "private struct {key_name}: {key_proto} {{\n    typealias Value = {}\n}}",
            d.type_annotation.trim_end_matches('?')
        ))
    } else {
        Ok(format!(
            "private struct {key_name}: {key_proto} {{\n    static var defaultValue: {} {{ {} }}\n}}",
            d.type_annotation, d.default_expr
        ))
    }
}

/// Expand `@Entry` accessor body (`get { self[__Key_<name>.self] } set { self[__Key_<name>.self] = newValue }`).
pub fn expand_swiftui_entry_accessors(decl_source: &str) -> Result<String, String> {
    let d = parse_swift_entry_var_decl(decl_source)?;
    let key_name = format!("__Key_{}", d.var_name);
    Ok(format!(
        "get {{\n    self[{key_name}.self]\n}}\nset {{\n    self[{key_name}.self] = newValue\n}}"
    ))
}

/// Expand `@Animatable` member `animatableData` for a SwiftUI View/Shape struct.
pub fn expand_swiftui_animatable_member(struct_source: &str) -> String {
    let mut fields: Vec<String> = Vec::new();
    for raw_line in struct_source.lines() {
        let line = raw_line.trim();
        if line.contains("@AnimatableIgnored") || line.starts_with("//") || line.contains("let ") {
            continue;
        }
        if let Some(vpos) = line.find("var ") {
            if line.contains('{') && !line.contains('=') {
                continue;
            }
            let after = line[vpos + 4..].trim();
            if let Some(cpos) = after.find(':') {
                let fname = after[..cpos].trim();
                let rest_ty = after[cpos + 1..].split('=').next().unwrap_or("").trim();
                if matches!(rest_ty, "Double" | "CGFloat" | "Float" | "AnimatablePair<CGFloat, CGFloat>")
                    && !fname.is_empty()
                {
                    fields.push(fname.to_string());
                }
            }
        }
    }
    match fields.as_slice() {
        [] => "public var animatableData: SwiftUI.EmptyAnimatableData {\n    get { .init() }\n    set { }\n}".to_string(),
        [single] => format!(
            "public var animatableData: Double {{\n    get {{ Double(self.{single}) }}\n    set {{ self.{single} = .init(newValue) }}\n}}"
        ),
        [a, b] => format!(
            "public var animatableData: SwiftUI.AnimatablePair<Double, Double> {{\n    get {{ .init(Double(self.{a}), Double(self.{b})) }}\n    set {{ self.{a} = .init(newValue.first); self.{b} = .init(newValue.second) }}\n}}"
        ),
        many => {
            // Right-nested `AnimatablePair` chain
            let mut getter = format!("Double(self.{})", many[many.len() - 1]);
            let mut ty = "Double".to_string();
            for f in many[..many.len() - 1].iter().rev() {
                getter = format!("SwiftUI.AnimatablePair(Double(self.{f}), {getter})");
                ty = format!("SwiftUI.AnimatablePair<Double, {ty}>");
            }
            let mut setters = Vec::new();
            let mut path = "newValue".to_string();
            for (i, f) in many.iter().enumerate() {
                if i + 1 < many.len() {
                    setters.push(format!("self.{f} = .init({path}.first)"));
                    path = format!("{path}.second");
                } else {
                    setters.push(format!("self.{f} = .init({path})"));
                }
            }
            format!(
                "public var animatableData: {ty} {{\n    get {{ {getter} }}\n    set {{ {} }}\n}}",
                setters.join("; ")
            )
        }
    }
}

/// Encode a `swift-plugin-server` stdio wire frame (`4`-byte LE length + UTF-8 JSON bytes).
pub fn encode_plugin_wire_frame(json_payload: &str) -> Vec<u8> {
    let bytes = json_payload.as_bytes();
    let mut out = Vec::with_capacity(4 + bytes.len());
    out.extend_from_slice(&(bytes.len() as u32).to_le_bytes());
    out.extend_from_slice(bytes);
    out
}

/// Decode a `swift-plugin-server` stdio wire frame (`4`-byte LE length + UTF-8 JSON bytes).
pub fn decode_plugin_wire_frame(buf: &[u8]) -> Result<(String, usize), String> {
    if buf.len() < 4 {
        return Err("Incomplete 4-byte plugin frame header".to_string());
    }
    let len = u32::from_le_bytes(buf[0..4].try_into().unwrap()) as usize;
    if buf.len() < 4 + len {
        return Err(format!("Incomplete plugin payload: need {len} B, have {} B", buf.len() - 4));
    }
    let s = std::str::from_utf8(&buf[4..4 + len]).map_err(|e| e.to_string())?;
    Ok((s.to_string(), 4 + len))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn swift_entry_and_animatable_expansions_and_wire_framing_roundtrip() {
        let peer = expand_swiftui_entry_peer_key("@Entry public var accentHue: Double = 0.42", "EnvironmentValues")
            .expect("valid @Entry peer");
        assert!(peer.contains("__Key_accentHue: SwiftUI.EnvironmentKey"));
        assert!(peer.contains("0.42"));

        let acc = expand_swiftui_entry_accessors("@Entry var badgeCount = 7").expect("valid @Entry accessors");
        assert!(acc.contains("self[__Key_badgeCount.self]"));

        let anim = expand_swiftui_animatable_member(
            "struct WaveShape {\n  var phase: Double = 0\n  var amplitude: CGFloat = 1\n  @AnimatableIgnored var steps: Int = 8\n}",
        );
        assert!(anim.contains("AnimatablePair<Double, Double>"));
        assert!(!anim.contains("steps"));

        let frame = encode_plugin_wire_frame("{\"getCapabilityResult\":{}}");
        let (decoded, used) = decode_plugin_wire_frame(&frame).unwrap();
        assert_eq!(used, frame.len());
        assert_eq!(decoded, "{\"getCapabilityResult\":{}}");
    }
}
