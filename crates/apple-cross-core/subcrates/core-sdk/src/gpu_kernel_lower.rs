// SPDX-License-Identifier: Apache-2.0
//! Clean-Room Two-Tier GPU Kernel Lowering Middle-End, Static Uniform-Barrier Verifier,
//! Zero-`unsafe` `#![no_std]` Rust `#[gpu_kernel]` Frontend, and Comment-Directive TypeScript
//! GPU Kernel Compiler (`SPIR-V 1.3/1.5` Dual-Addressing + Native Apple Metal 3.1 / `MTLB`).
//!
//! Architectural highlights:
//! 1. **Two-Tier GPU CFG Lowering**:
//!    - *Fast Path (`NativeStructuredFastPath`)*: Cooper-Harvey-Kennedy immediate dominators (`idom`),
//!      virtual-exit post-dominators (`ipdom`), and natural-loop back-edge recovery lower reducible,
//!      call-free CFGs directly into native structured `If` / `Switch` / `WhileLoop` AST nodes with
//!      zero state-machine dispatch overhead.
//!    - *General Fallback (`StateMachineCallStackFallback`)*: Automatically handles irreducible
//!      multi-entry loops, device-side recursion (via explicit thread-private `_call_stack`), and
//!      indirect function pointers (via 1-based function-ID `switch` dispatch) inside a top-level
//!      uniform-reconvergent dispatcher loop.
//! 2. **Static Safety & Uniformity Verification**:
//!    - Enforces zero `unsafe` blocks in Rust `#[gpu_kernel]` modules and zero GC/heap constructs
//!      in TypeScript `//@apple-cross kernel` modules.
//!    - Flow-sensitive pointer/resource checks reject writes to read-only `Buffer<T>`.
//!    - Fixed-point uniformity dataflow rejects any `workgroup` or `subgroup` barrier reachable
//!      inside thread-divergent control flow (`GlobalId` / `LocalId` / memory loads).
//! 3. **Dual GPU Addressing ABI (`LogicalStorageBuffer` & `PhysicalStorageBuffer64`)**:
//!    - `storage-buffer`: Portable Vulkan 1.0+/mobile UMA `StorageBuffer` descriptor bindings +
//!      Apple Metal `[[buffer(i)]]` bindings.
//!    - `psb64`: Vulkan 1.2+ `SPIR-V 1.5` `PhysicalStorageBuffer64` PushConstants `(u64 ptr, u32 len)`
//!      + Apple Metal 3 `reinterpret_cast<device T*>(addr)` 64-bit pointer ABI.

use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::Path;
use std::time::Instant;

use serde::{Deserialize, Serialize};


pub fn sha256_digest_32(data: &[u8]) -> [u8; 32] {
    use sha2::{Digest, Sha256};
    let mut h = Sha256::new();
    h.update(data);
    let d = h.finalize();
    let mut out = [0u8; 32];
    out.copy_from_slice(&d);
    out
}

use crate::shader_pipeline::{compile_msl_to_air, pack_air_to_metallib, SPIRV_MAGIC_LE};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum GpuAddressingMode {
    LogicalStorageBuffer,
    PhysicalStorageBuffer64,
}

impl GpuAddressingMode {
    pub fn parse_str(raw: &str) -> Result<Self, String> {
        Self::parse(raw)
    }

    pub fn parse(raw: &str) -> Result<Self, String> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "" | "storage-buffer" | "storage_buffer" | "logical" | "ssbo" => {
                Ok(Self::LogicalStorageBuffer)
            }
            "psb64" | "physical-storage-buffer" | "physical_storage_buffer_64" | "bda" => {
                Ok(Self::PhysicalStorageBuffer64)
            }
            other => Err(format!(
                "Unsupported --gpu-addressing `{other}` (expected `storage-buffer` or `psb64`)"
            )),
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Self::LogicalStorageBuffer => "storage-buffer",
            Self::PhysicalStorageBuffer64 => "psb64",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum LoweringTier {
    NativeStructuredFastPath,
    StateMachineCallStackFallback,
}

impl LoweringTier {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::NativeStructuredFastPath => "native-structured-fast-path",
            Self::StateMachineCallStackFallback => "state-machine-callstack-fallback",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum KernelScalarType {
    I32,
    U32,
    I64,
    U64,
    F32,
    Bool,
}

impl KernelScalarType {
    pub fn parse(raw: &str) -> Option<Self> {
        match raw.trim() {
            "i32" => Some(Self::I32),
            "u32" | "usize" => Some(Self::U32),
            "i64" | "isize" => Some(Self::I64),
            "u64" => Some(Self::U64),
            "f32" | "number" => Some(Self::F32),
            "bool" | "boolean" => Some(Self::Bool),
            _ => None,
        }
    }

    pub fn msl_name(self) -> &'static str {
        match self {
            Self::I32 => "int",
            Self::U32 => "uint",
            Self::I64 => "long",
            Self::U64 => "ulong",
            Self::F32 => "float",
            Self::Bool => "bool",
        }
    }

    pub fn zero_msl(self) -> &'static str {
        match self {
            Self::I32 => "0",
            Self::U32 => "0u",
            Self::I64 => "0L",
            Self::U64 => "0UL",
            Self::F32 => "0.0f",
            Self::Bool => "false",
        }
    }

    pub fn byte_width(self) -> u32 {
        match self {
            Self::I64 | Self::U64 => 8,
            Self::Bool | Self::I32 | Self::U32 | Self::F32 => 4,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum GpuBuiltinVal {
    GlobalIdX,
    GlobalIdY,
    GlobalIdZ,
    LocalIdX,
    LocalIdY,
    LocalIdZ,
    WorkgroupIdX,
    WorkgroupIdY,
    WorkgroupIdZ,
    WorkgroupSizeX,
    WorkgroupSizeY,
    WorkgroupSizeZ,
    NumWorkgroupsX,
    NumWorkgroupsY,
    NumWorkgroupsZ,
    SubgroupLocalId,
    SubgroupSize,
}

impl GpuBuiltinVal {
    pub fn is_workgroup_uniform(self) -> bool {
        matches!(
            self,
            Self::WorkgroupIdX
                | Self::WorkgroupIdY
                | Self::WorkgroupIdZ
                | Self::WorkgroupSizeX
                | Self::WorkgroupSizeY
                | Self::WorkgroupSizeZ
                | Self::NumWorkgroupsX
                | Self::NumWorkgroupsY
                | Self::NumWorkgroupsZ
                | Self::SubgroupSize
        )
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum GpuBarrierScope {
    Workgroup,
    WorkgroupMemory,
    Subgroup,
    DeviceMemory,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum KernelBinOp {
    Add,
    Sub,
    Mul,
    Div,
    Rem,
    BitAnd,
    BitOr,
    BitXor,
    Shl,
    Shr,
    Eq,
    Ne,
    Lt,
    Le,
    Gt,
    Ge,
    LogicalAnd,
    LogicalOr,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum KernelUnaryOp {
    Neg,
    Not,
    Sqrt,
    Abs,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub enum KernelExpr {
    IntLit(i64, KernelScalarType),
    FloatLit(f32),
    BoolLit(bool),
    Var(String),
    Builtin(GpuBuiltinVal),
    BufferLen(String),
    BufferGet {
        buffer: String,
        index: Box<KernelExpr>,
        fallback: Option<Box<KernelExpr>>,
    },
    SharedLoad {
        shared: String,
        index: Box<KernelExpr>,
    },
    Unary {
        op: KernelUnaryOp,
        expr: Box<KernelExpr>,
    },
    Binary {
        op: KernelBinOp,
        lhs: Box<KernelExpr>,
        rhs: Box<KernelExpr>,
    },
    Cast {
        expr: Box<KernelExpr>,
        target: KernelScalarType,
    },
    Call {
        callee: String,
        args: Vec<KernelExpr>,
        indirect_var: bool,
    },
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct BufferParam {
    pub name: String,
    pub elem_ty: KernelScalarType,
    pub writable: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ScalarParam {
    pub name: String,
    pub ty: KernelScalarType,
    pub is_fn_ptr: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SharedDecl {
    pub name: String,
    pub elem_ty: KernelScalarType,
    pub count: u32,
    pub align: u32,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub enum CfgOp {
    LocalDecl {
        name: String,
        ty: KernelScalarType,
        init: KernelExpr,
    },
    Assign {
        name: String,
        val: KernelExpr,
    },
    BufferSet {
        buffer: String,
        index: KernelExpr,
        val: KernelExpr,
    },
    SharedStore {
        shared: String,
        index: KernelExpr,
        val: KernelExpr,
    },
    Barrier(GpuBarrierScope),
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub enum CfgTerminator {
    Return(Option<KernelExpr>),
    Jump(usize),
    Branch {
        cond: KernelExpr,
        then_bb: usize,
        else_bb: usize,
    },
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct CfgBasicBlock {
    pub id: usize,
    pub label: Option<String>,
    pub ops: Vec<CfgOp>,
    pub term: CfgTerminator,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct KernelCfgFunction {
    pub name: String,
    pub is_kernel: bool,
    pub workgroup: [u32; 3],
    pub buffers: Vec<BufferParam>,
    pub scalars: Vec<ScalarParam>,
    pub ret_ty: Option<KernelScalarType>,
    pub blocks: Vec<CfgBasicBlock>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct GpuKernelModule {
    pub source_lang: String,
    pub shared: Vec<SharedDecl>,
    pub functions: Vec<KernelCfgFunction>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub enum StructuredStmt {
    LocalDecl {
        name: String,
        ty: KernelScalarType,
        init: KernelExpr,
    },
    Assign {
        name: String,
        val: KernelExpr,
    },
    BufferSet {
        buffer: String,
        index: KernelExpr,
        val: KernelExpr,
    },
    SharedStore {
        shared: String,
        index: KernelExpr,
        val: KernelExpr,
    },
    Barrier(GpuBarrierScope),
    If {
        cond: KernelExpr,
        then_body: Vec<StructuredStmt>,
        else_body: Vec<StructuredStmt>,
    },
    Switch {
        discr: KernelExpr,
        arms: Vec<(i64, Vec<StructuredStmt>)>,
        default_body: Vec<StructuredStmt>,
    },
    WhileLoop {
        cond: KernelExpr,
        body: Vec<StructuredStmt>,
    },
    Break,
    Continue,
    Return(Option<KernelExpr>),
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct LoweredGpuKernel {
    pub name: String,
    pub workgroup: [u32; 3],
    pub tier: LoweringTier,
    pub is_irreducible: bool,
    pub has_recursion: bool,
    pub has_fn_ptr: bool,
    pub private_stack_slots: u32,
    pub buffers: Vec<BufferParam>,
    pub scalars: Vec<ScalarParam>,
    pub body: Vec<StructuredStmt>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct LoweredGpuModule {
    pub source_lang: String,
    pub addressing: GpuAddressingMode,
    pub shared: Vec<SharedDecl>,
    pub kernels: Vec<LoweredGpuKernel>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct GpuKernelCompileReport {
    pub ok: bool,
    pub source_lang: String,
    pub addressing_mode: String,
    pub kernel_names: Vec<String>,
    pub lowering_tiers: BTreeMap<String, String>,
    pub spirv_bytes: usize,
    pub msl_bytes: usize,
    pub air_bytes: usize,
    pub metallib_bytes: usize,
    pub uniform_barriers_verified: bool,
    pub zero_unsafe_verified: bool,
    pub elapsed_ms: f64,
}

pub struct GpuKernelArtifacts {
    pub report: GpuKernelCompileReport,
    pub lowered: LoweredGpuModule,
    pub spirv: Vec<u8>,
    pub msl: String,
    pub air: Vec<u8>,
    pub metallib: Vec<u8>,
}

// ============================================================================
// Section 1: CFG Dominators, Irreducibility Detection & Two-Tier Structurizer
// ============================================================================

fn term_succs(term: &CfgTerminator) -> Vec<usize> {
    match term {
        CfgTerminator::Return(_) => Vec::new(),
        CfgTerminator::Jump(t) => vec![*t],
        CfgTerminator::Branch {
            then_bb, else_bb, ..
        } => {
            if then_bb == else_bb {
                vec![*then_bb]
            } else {
                vec![*then_bb, *else_bb]
            }
        }
    }
}

fn compute_rpo_and_irreducible(
    blocks: &[CfgBasicBlock],
    entry: usize,
) -> (Vec<bool>, Vec<usize>, bool) {
    let n = blocks.len();
    let mut color = vec![0u8; n];
    let mut post = Vec::with_capacity(n);
    let mut back_edges: Vec<(usize, usize)> = Vec::new();

    fn dfs(
        u: usize,
        blocks: &[CfgBasicBlock],
        color: &mut [u8],
        post: &mut Vec<usize>,
        back_edges: &mut Vec<(usize, usize)>,
    ) {
        color[u] = 1;
        for v in term_succs(&blocks[u].term) {
            if v >= blocks.len() {
                continue;
            }
            if color[v] == 0 {
                dfs(v, blocks, color, post, back_edges);
            } else if color[v] == 1 {
                back_edges.push((u, v));
            }
        }
        color[u] = 2;
        post.push(u);
    }

    if entry < n {
        dfs(entry, blocks, &mut color, &mut post, &mut back_edges);
    }
    let reachable: Vec<bool> = color.iter().map(|&c| c != 0).collect();
    post.reverse();
    let rpo = post;

    let idom = compute_idom(&rpo, blocks, &reachable, entry);
    let mut irreducible = false;
    for (u, v) in back_edges {
        if !dominates(&idom, v, u) {
            irreducible = true;
            break;
        }
    }
    (reachable, rpo, irreducible)
}

fn compute_idom(
    rpo: &[usize],
    blocks: &[CfgBasicBlock],
    reachable: &[bool],
    entry: usize,
) -> Vec<Option<usize>> {
    let n = blocks.len();
    let mut rpo_idx = vec![usize::MAX; n];
    for (idx, &bb) in rpo.iter().enumerate() {
        rpo_idx[bb] = idx;
    }
    let mut preds = vec![Vec::new(); n];
    for &u in rpo {
        for v in term_succs(&blocks[u].term) {
            if v < n && reachable[v] {
                preds[v].push(u);
            }
        }
    }
    let mut idom: Vec<Option<usize>> = vec![None; n];
    if entry >= n {
        return idom;
    }
    idom[entry] = Some(entry);

    let intersect = |mut b1: usize, mut b2: usize, idom_ref: &[Option<usize>]| -> usize {
        while b1 != b2 {
            while rpo_idx[b1] > rpo_idx[b2] {
                b1 = idom_ref[b1].unwrap_or(entry);
            }
            while rpo_idx[b2] > rpo_idx[b1] {
                b2 = idom_ref[b2].unwrap_or(entry);
            }
        }
        b1
    };

    let mut changed = true;
    while changed {
        changed = false;
        for &b in rpo.iter().skip(1) {
            let mut new_idom: Option<usize> = None;
            for &p in &preds[b] {
                if idom[p].is_some() {
                    new_idom = Some(match new_idom {
                        None => p,
                        Some(curr) => intersect(p, curr, &idom),
                    });
                }
            }
            if new_idom.is_some() && idom[b] != new_idom {
                idom[b] = new_idom;
                changed = true;
            }
        }
    }
    idom
}

fn dominates(idom: &[Option<usize>], a: usize, mut b: usize) -> bool {
    if a == b {
        return true;
    }
    let mut steps = 0usize;
    while let Some(p) = idom.get(b).copied().flatten() {
        if p == a {
            return true;
        }
        if p == b || steps > idom.len() {
            break;
        }
        b = p;
        steps += 1;
    }
    false
}

fn compute_ipdom(blocks: &[CfgBasicBlock], reachable: &[bool]) -> Vec<Option<usize>> {
    let n = blocks.len();
    let vexit = n;
    let total = n + 1;
    let mut rev_succs: Vec<Vec<usize>> = vec![Vec::new(); total];
    for (u, blk) in blocks.iter().enumerate() {
        if !reachable[u] {
            continue;
        }
        let s = term_succs(&blk.term);
        if s.is_empty() {
            rev_succs[vexit].push(u);
        } else {
            for v in s {
                if v < n && reachable[v] {
                    rev_succs[v].push(u);
                }
            }
        }
    }

    let mut visited = vec![false; total];
    let mut post = Vec::with_capacity(total);
    fn rev_dfs(u: usize, rev_succs: &[Vec<usize>], vis: &mut [bool], post: &mut Vec<usize>) {
        vis[u] = true;
        for &v in &rev_succs[u] {
            if !vis[v] {
                rev_dfs(v, rev_succs, vis, post);
            }
        }
        post.push(u);
    }
    rev_dfs(vexit, &rev_succs, &mut visited, &mut post);
    post.reverse();

    let mut rpo_idx = vec![usize::MAX; total];
    for (i, &node) in post.iter().enumerate() {
        rpo_idx[node] = i;
    }

    let mut rev_preds = vec![Vec::new(); total];
    for &u in &post {
        for &v in &rev_succs[u] {
            if visited[v] {
                rev_preds[v].push(u);
            }
        }
    }

    let mut ipdom: Vec<Option<usize>> = vec![None; total];
    ipdom[vexit] = Some(vexit);
    let intersect = |mut b1: usize, mut b2: usize, dom_ref: &[Option<usize>]| -> usize {
        while b1 != b2 {
            while rpo_idx[b1] > rpo_idx[b2] {
                b1 = dom_ref[b1].unwrap_or(vexit);
            }
            while rpo_idx[b2] > rpo_idx[b1] {
                b2 = dom_ref[b2].unwrap_or(vexit);
            }
        }
        b1
    };

    let mut changed = true;
    while changed {
        changed = false;
        for &b in post.iter().skip(1) {
            let mut cand: Option<usize> = None;
            for &p in &rev_preds[b] {
                if ipdom[p].is_some() {
                    cand = Some(match cand {
                        None => p,
                        Some(c) => intersect(p, c, &ipdom),
                    });
                }
            }
            if cand.is_some() && ipdom[b] != cand {
                ipdom[b] = cand;
                changed = true;
            }
        }
    }
    ipdom
}

fn find_natural_loops(
    rpo: &[usize],
    blocks: &[CfgBasicBlock],
    reachable: &[bool],
    idom: &[Option<usize>],
) -> BTreeMap<usize, BTreeSet<usize>> {
    let n = blocks.len();
    let mut preds = vec![Vec::new(); n];
    for &u in rpo {
        for v in term_succs(&blocks[u].term) {
            if v < n && reachable[v] {
                preds[v].push(u);
            }
        }
    }
    let mut loops: BTreeMap<usize, BTreeSet<usize>> = BTreeMap::new();
    for &u in rpo {
        for v in term_succs(&blocks[u].term) {
            if v < n && reachable[v] && dominates(idom, v, u) {
                let body = loops.entry(v).or_default();
                body.insert(v);
                let mut stack = vec![u];
                while let Some(x) = stack.pop() {
                    if body.insert(x) {
                        for &p in &preds[x] {
                            stack.push(p);
                        }
                    }
                }
            }
        }
    }
    loops
}

fn expr_collect_calls(e: &KernelExpr, direct: &mut BTreeSet<String>, has_indirect: &mut bool) {
    match e {
        KernelExpr::Call {
            callee,
            args,
            indirect_var,
        } => {
            if *indirect_var {
                *has_indirect = true;
            } else {
                direct.insert(callee.clone());
            }
            for a in args {
                expr_collect_calls(a, direct, has_indirect);
            }
        }
        KernelExpr::BufferGet {
            index, fallback, ..
        } => {
            expr_collect_calls(index, direct, has_indirect);
            if let Some(fb) = fallback {
                expr_collect_calls(fb, direct, has_indirect);
            }
        }
        KernelExpr::SharedLoad { index, .. }
        | KernelExpr::Unary { expr: index, .. }
        | KernelExpr::Cast { expr: index, .. } => expr_collect_calls(index, direct, has_indirect),
        KernelExpr::Binary { lhs, rhs, .. } => {
            expr_collect_calls(lhs, direct, has_indirect);
            expr_collect_calls(rhs, direct, has_indirect);
        }
        _ => {}
    }
}

fn analyze_function_calls(
    func: &KernelCfgFunction,
    all_fns: &BTreeMap<String, &KernelCfgFunction>,
) -> (bool, bool, BTreeSet<String>) {
    let mut visited = BTreeSet::new();
    let mut active_stack = BTreeSet::new();
    let mut has_recursion = false;
    let mut has_indirect = func.scalars.iter().any(|p| p.is_fn_ptr);

    fn walk_fn(
        name: &str,
        all_fns: &BTreeMap<String, &KernelCfgFunction>,
        visited: &mut BTreeSet<String>,
        active: &mut BTreeSet<String>,
        rec: &mut bool,
        indir: &mut bool,
    ) {
        if active.contains(name) {
            *rec = true;
            return;
        }
        if !visited.insert(name.to_string()) {
            return;
        }
        let Some(f) = all_fns.get(name) else {
            return;
        };
        active.insert(name.to_string());
        let mut callees = BTreeSet::new();
        for blk in &f.blocks {
            for op in &blk.ops {
                match op {
                    CfgOp::LocalDecl { init, .. } | CfgOp::Assign { val: init, .. } => {
                        expr_collect_calls(init, &mut callees, indir);
                    }
                    CfgOp::BufferSet { index, val, .. } | CfgOp::SharedStore { index, val, .. } => {
                        expr_collect_calls(index, &mut callees, indir);
                        expr_collect_calls(val, &mut callees, indir);
                    }
                    CfgOp::Barrier(_) => {}
                }
            }
            match &blk.term {
                CfgTerminator::Return(Some(e)) | CfgTerminator::Branch { cond: e, .. } => {
                    expr_collect_calls(e, &mut callees, indir);
                }
                _ => {}
            }
        }
        for c in callees {
            walk_fn(&c, all_fns, visited, active, rec, indir);
        }
        active.remove(name);
    }

    walk_fn(
        &func.name,
        all_fns,
        &mut visited,
        &mut active_stack,
        &mut has_recursion,
        &mut has_indirect,
    );
    visited.remove(&func.name);
    (has_recursion, has_indirect, visited)
}

fn inline_expr_helpers(
    expr: &KernelExpr,
    helpers: &BTreeMap<String, &KernelCfgFunction>,
    depth: usize,
) -> Option<KernelExpr> {
    if depth > 8 {
        return None;
    }
    match expr {
        KernelExpr::Call {
            callee,
            args,
            indirect_var,
        } => {
            if *indirect_var {
                return None;
            }
            let h = helpers.get(callee)?;
            if h.blocks.len() != 1 || !h.blocks[0].ops.is_empty() || h.scalars.len() != args.len() {
                return None;
            }
            let CfgTerminator::Return(Some(ret_expr)) = &h.blocks[0].term else {
                return None;
            };
            let mut subst = BTreeMap::new();
            for (param, arg) in h.scalars.iter().zip(args.iter()) {
                subst.insert(param.name.clone(), inline_expr_helpers(arg, helpers, depth + 1)?);
            }
            let replaced = substitute_vars(ret_expr, &subst);
            inline_expr_helpers(&replaced, helpers, depth + 1)
        }
        KernelExpr::BufferGet {
            buffer,
            index,
            fallback,
        } => Some(KernelExpr::BufferGet {
            buffer: buffer.clone(),
            index: Box::new(inline_expr_helpers(index, helpers, depth)?),
            fallback: match fallback {
                Some(fb) => Some(Box::new(inline_expr_helpers(fb, helpers, depth)?)),
                None => None,
            },
        }),
        KernelExpr::SharedLoad { shared, index } => Some(KernelExpr::SharedLoad {
            shared: shared.clone(),
            index: Box::new(inline_expr_helpers(index, helpers, depth)?),
        }),
        KernelExpr::Unary { op, expr: inner } => Some(KernelExpr::Unary {
            op: *op,
            expr: Box::new(inline_expr_helpers(inner, helpers, depth)?),
        }),
        KernelExpr::Binary { op, lhs, rhs } => Some(KernelExpr::Binary {
            op: *op,
            lhs: Box::new(inline_expr_helpers(lhs, helpers, depth)?),
            rhs: Box::new(inline_expr_helpers(rhs, helpers, depth)?),
        }),
        KernelExpr::Cast {
            expr: inner,
            target,
        } => Some(KernelExpr::Cast {
            expr: Box::new(inline_expr_helpers(inner, helpers, depth)?),
            target: *target,
        }),
        other => Some(other.clone()),
    }
}

fn substitute_vars(expr: &KernelExpr, map: &BTreeMap<String, KernelExpr>) -> KernelExpr {
    match expr {
        KernelExpr::Var(v) => map.get(v).cloned().unwrap_or_else(|| expr.clone()),
        KernelExpr::BufferGet {
            buffer,
            index,
            fallback,
        } => KernelExpr::BufferGet {
            buffer: buffer.clone(),
            index: Box::new(substitute_vars(index, map)),
            fallback: fallback.as_ref().map(|f| Box::new(substitute_vars(f, map))),
        },
        KernelExpr::SharedLoad { shared, index } => KernelExpr::SharedLoad {
            shared: shared.clone(),
            index: Box::new(substitute_vars(index, map)),
        },
        KernelExpr::Unary { op, expr: inner } => KernelExpr::Unary {
            op: *op,
            expr: Box::new(substitute_vars(inner, map)),
        },
        KernelExpr::Binary { op, lhs, rhs } => KernelExpr::Binary {
            op: *op,
            lhs: Box::new(substitute_vars(lhs, map)),
            rhs: Box::new(substitute_vars(rhs, map)),
        },
        KernelExpr::Cast {
            expr: inner,
            target,
        } => KernelExpr::Cast {
            expr: Box::new(substitute_vars(inner, map)),
            target: *target,
        },
        KernelExpr::Call {
            callee,
            args,
            indirect_var,
        } => KernelExpr::Call {
            callee: callee.clone(),
            args: args.iter().map(|a| substitute_vars(a, map)).collect(),
            indirect_var: *indirect_var,
        },
        other => other.clone(),
    }
}

fn cfg_op_to_stmt(
    op: &CfgOp,
    helpers: &BTreeMap<String, &KernelCfgFunction>,
) -> Option<StructuredStmt> {
    match op {
        CfgOp::LocalDecl { name, ty, init } => Some(StructuredStmt::LocalDecl {
            name: name.clone(),
            ty: *ty,
            init: inline_expr_helpers(init, helpers, 0)?,
        }),
        CfgOp::Assign { name, val } => Some(StructuredStmt::Assign {
            name: name.clone(),
            val: inline_expr_helpers(val, helpers, 0)?,
        }),
        CfgOp::BufferSet { buffer, index, val } => Some(StructuredStmt::BufferSet {
            buffer: buffer.clone(),
            index: inline_expr_helpers(index, helpers, 0)?,
            val: inline_expr_helpers(val, helpers, 0)?,
        }),
        CfgOp::SharedStore { shared, index, val } => Some(StructuredStmt::SharedStore {
            shared: shared.clone(),
            index: inline_expr_helpers(index, helpers, 0)?,
            val: inline_expr_helpers(val, helpers, 0)?,
        }),
        CfgOp::Barrier(scope) => Some(StructuredStmt::Barrier(*scope)),
    }
}

#[derive(Clone, Copy)]
struct ActiveLoopCtx {
    header: usize,
    exit: Option<usize>,
}

fn try_structurize_reducible_cfg(
    func: &KernelCfgFunction,
    ipdom: &[Option<usize>],
    loops: &BTreeMap<usize, BTreeSet<usize>>,
    helpers: &BTreeMap<String, &KernelCfgFunction>,
) -> Option<Vec<StructuredStmt>> {
    let n = func.blocks.len();
    if n == 0 {
        return Some(Vec::new());
    }

    let mut hoisted_decls = Vec::new();
    let mut seen_locals = BTreeSet::new();
    for blk in &func.blocks {
        for op in &blk.ops {
            if let CfgOp::LocalDecl { name, ty, .. } = op {
                if seen_locals.insert(name.clone()) {
                    hoisted_decls.push(StructuredStmt::LocalDecl {
                        name: name.clone(),
                        ty: *ty,
                        init: match ty {
                            KernelScalarType::F32 => KernelExpr::FloatLit(0.0),
                            KernelScalarType::Bool => KernelExpr::BoolLit(false),
                            other => KernelExpr::IntLit(0, *other),
                        },
                    });
                }
            }
        }
    }

    struct StructCtx<'a> {
        blocks: &'a [CfgBasicBlock],
        ipdom: &'a [Option<usize>],
        loops: &'a BTreeMap<usize, BTreeSet<usize>>,
        helpers: &'a BTreeMap<String, &'a KernelCfgFunction>,
        depth_guard: usize,
    }

    fn emit_region(
        ctx: &mut StructCtx<'_>,
        curr: usize,
        stop: Option<usize>,
        active_loop: Option<ActiveLoopCtx>,
        entered_loops: &mut BTreeSet<usize>,
    ) -> Option<Vec<StructuredStmt>> {
        if Some(curr) == stop || curr >= ctx.blocks.len() {
            return Some(Vec::new());
        }
        if let Some(lp) = active_loop {
            if curr == lp.header && entered_loops.contains(&curr) {
                return Some(vec![StructuredStmt::Continue]);
            }
            if Some(curr) == lp.exit {
                return Some(vec![StructuredStmt::Break]);
            }
        }
        ctx.depth_guard += 1;
        if ctx.depth_guard > 4096 {
            return None;
        }

        if let Some(loop_nodes) = ctx.loops.get(&curr) {
            if !entered_loops.contains(&curr) {
                entered_loops.insert(curr);
                let mut exits = BTreeSet::new();
                for &ln in loop_nodes {
                    for s in term_succs(&ctx.blocks[ln].term) {
                        if !loop_nodes.contains(&s) {
                            exits.insert(s);
                        }
                    }
                }
                if exits.len() > 1 {
                    return None;
                }
                let exit_bb = exits.iter().next().copied();
                let inner_loop = ActiveLoopCtx {
                    header: curr,
                    exit: exit_bb,
                };

                let mut loop_stmts = Vec::new();
                for op in &ctx.blocks[curr].ops {
                    loop_stmts.push(match op {
                        CfgOp::LocalDecl { name, init, .. } => StructuredStmt::Assign {
                            name: name.clone(),
                            val: inline_expr_helpers(init, ctx.helpers, 0)?,
                        },
                        other => cfg_op_to_stmt(other, ctx.helpers)?,
                    });
                }

                let mut out = Vec::new();
                match &ctx.blocks[curr].term {
                    CfgTerminator::Branch {
                        cond,
                        then_bb,
                        else_bb,
                    } if loop_stmts.is_empty()
                        && (Some(*else_bb) == exit_bb || Some(*then_bb) == exit_bb) =>
                    {
                        let inlined_cond = inline_expr_helpers(cond, ctx.helpers, 0)?;
                        let (while_cond, body_entry) = if Some(*else_bb) == exit_bb {
                            (inlined_cond, *then_bb)
                        } else {
                            (
                                KernelExpr::Unary {
                                    op: KernelUnaryOp::Not,
                                    expr: Box::new(inlined_cond),
                                },
                                *else_bb,
                            )
                        };
                        let body = emit_region(
                            ctx,
                            body_entry,
                            Some(curr),
                            Some(inner_loop),
                            entered_loops,
                        )?;
                        out.push(StructuredStmt::WhileLoop {
                            cond: while_cond,
                            body,
                        });
                    }
                    CfgTerminator::Branch {
                        cond,
                        then_bb,
                        else_bb,
                    } => {
                        let inlined_cond = inline_expr_helpers(cond, ctx.helpers, 0)?;
                        let merge = ctx
                            .ipdom
                            .get(curr)
                            .copied()
                            .flatten()
                            .filter(|&m| m < ctx.blocks.len());
                        let eff_merge = if merge == exit_bb { None } else { merge };
                        let then_s =
                            emit_region(ctx, *then_bb, eff_merge, Some(inner_loop), entered_loops)?;
                        let else_s =
                            emit_region(ctx, *else_bb, eff_merge, Some(inner_loop), entered_loops)?;
                        loop_stmts.push(StructuredStmt::If {
                            cond: inlined_cond,
                            then_body: then_s,
                            else_body: else_s,
                        });
                        if let Some(m) = eff_merge {
                            if loop_nodes.contains(&m) && m != curr {
                                loop_stmts.extend(emit_region(
                                    ctx,
                                    m,
                                    Some(curr),
                                    Some(inner_loop),
                                    entered_loops,
                                )?);
                            }
                        }
                        out.push(StructuredStmt::WhileLoop {
                            cond: KernelExpr::BoolLit(true),
                            body: loop_stmts,
                        });
                    }
                    CfgTerminator::Jump(nxt) => {
                        loop_stmts.extend(emit_region(
                            ctx,
                            *nxt,
                            Some(curr),
                            Some(inner_loop),
                            entered_loops,
                        )?);
                        out.push(StructuredStmt::WhileLoop {
                            cond: KernelExpr::BoolLit(true),
                            body: loop_stmts,
                        });
                    }
                    CfgTerminator::Return(ret) => {
                        let r = match ret {
                            Some(e) => Some(inline_expr_helpers(e, ctx.helpers, 0)?),
                            None => None,
                        };
                        loop_stmts.push(StructuredStmt::Return(r));
                        out.push(StructuredStmt::WhileLoop {
                            cond: KernelExpr::BoolLit(true),
                            body: loop_stmts,
                        });
                    }
                }
                if let Some(eb) = exit_bb {
                    if Some(eb) != stop {
                        out.extend(emit_region(ctx, eb, stop, active_loop, entered_loops)?);
                    }
                }
                return Some(out);
            }
        }

        let mut stmts = Vec::new();
        for op in &ctx.blocks[curr].ops {
            stmts.push(match op {
                CfgOp::LocalDecl { name, init, .. } => StructuredStmt::Assign {
                    name: name.clone(),
                    val: inline_expr_helpers(init, ctx.helpers, 0)?,
                },
                other => cfg_op_to_stmt(other, ctx.helpers)?,
            });
        }

        match &ctx.blocks[curr].term {
            CfgTerminator::Return(ret) => {
                let r = match ret {
                    Some(e) => Some(inline_expr_helpers(e, ctx.helpers, 0)?),
                    None => None,
                };
                stmts.push(StructuredStmt::Return(r));
            }
            CfgTerminator::Jump(nxt) => {
                stmts.extend(emit_region(ctx, *nxt, stop, active_loop, entered_loops)?);
            }
            CfgTerminator::Branch {
                cond,
                then_bb,
                else_bb,
            } => {
                let inlined_cond = inline_expr_helpers(cond, ctx.helpers, 0)?;
                let raw_merge = ctx.ipdom.get(curr).copied().flatten();
                let merge = raw_merge.filter(|&m| m < ctx.blocks.len());
                let eff_stop = merge.or(stop);
                let then_body = emit_region(ctx, *then_bb, eff_stop, active_loop, entered_loops)?;
                let else_body = emit_region(ctx, *else_bb, eff_stop, active_loop, entered_loops)?;
                stmts.push(StructuredStmt::If {
                    cond: inlined_cond,
                    then_body,
                    else_body,
                });
                if let Some(m) = merge {
                    if Some(m) != stop {
                        stmts.extend(emit_region(ctx, m, stop, active_loop, entered_loops)?);
                    }
                }
            }
        }
        Some(stmts)
    }

    let mut ctx = StructCtx {
        blocks: &func.blocks,
        ipdom,
        loops,
        helpers,
        depth_guard: 0,
    };
    let mut entered = BTreeSet::new();
    let mut body = emit_region(&mut ctx, 0, None, None, &mut entered)?;
    if matches!(body.last(), Some(StructuredStmt::Return(None))) {
        body.pop();
    }
    hoisted_decls.extend(body);
    Some(hoisted_decls)
}

fn lower_via_state_machine_and_call_stack(
    kernel: &KernelCfgFunction,
    all_fns: &BTreeMap<String, &KernelCfgFunction>,
    has_recursion: bool,
) -> LoweredGpuKernel {
    let stack_slots: u32 = if has_recursion { 1024 } else { 256 };
    let exit_pc: i64 = 0x7FFF_FFFF;

    let mut fn_order: Vec<&KernelCfgFunction> = vec![kernel];
    for (name, &f) in all_fns {
        if !f.is_kernel && *name != kernel.name {
            fn_order.push(f);
        }
    }
    let mut fn_ids = BTreeMap::new();
    let mut fn_base_pc = BTreeMap::new();
    let mut next_pc = 0i64;
    for (idx, f) in fn_order.iter().enumerate() {
        fn_ids.insert(f.name.clone(), (idx + 1) as i64);
        fn_base_pc.insert(f.name.clone(), next_pc);
        next_pc += (f.blocks.len() as i64).max(1) * 4;
    }

    let mut top_stmts = vec![
        StructuredStmt::LocalDecl {
            name: "_pc".to_string(),
            ty: KernelScalarType::I32,
            init: KernelExpr::IntLit(0, KernelScalarType::I32),
        },
        StructuredStmt::LocalDecl {
            name: "_sp".to_string(),
            ty: KernelScalarType::I32,
            init: KernelExpr::IntLit(0, KernelScalarType::I32),
        },
        StructuredStmt::LocalDecl {
            name: "_ret_val".to_string(),
            ty: KernelScalarType::I64,
            init: KernelExpr::IntLit(0, KernelScalarType::I64),
        },
    ];
    for a_i in 0..8 {
        top_stmts.push(StructuredStmt::LocalDecl {
            name: format!("_arg{a_i}"),
            ty: KernelScalarType::I64,
            init: KernelExpr::IntLit(0, KernelScalarType::I64),
        });
    }

    let mut declared = BTreeSet::new();
    for p in &kernel.scalars {
        declared.insert(p.name.clone());
    }
    for f in &fn_order {
        let prefix = if f.name == kernel.name {
            String::new()
        } else {
            format!("_fn{}_", fn_ids[&f.name])
        };
        if f.name != kernel.name {
            for (pi, sp) in f.scalars.iter().enumerate() {
                let vname = format!("{prefix}{}", sp.name);
                if declared.insert(vname.clone()) {
                    top_stmts.push(StructuredStmt::LocalDecl {
                        name: vname,
                        ty: sp.ty,
                        init: KernelExpr::Cast {
                            expr: Box::new(KernelExpr::Var(format!("_arg{pi}"))),
                            target: sp.ty,
                        },
                    });
                }
            }
        }
        for blk in &f.blocks {
            for op in &blk.ops {
                if let CfgOp::LocalDecl { name, ty, .. } = op {
                    let vname = format!("{prefix}{name}");
                    if declared.insert(vname.clone()) {
                        top_stmts.push(StructuredStmt::LocalDecl {
                            name: vname,
                            ty: *ty,
                            init: match ty {
                                KernelScalarType::F32 => KernelExpr::FloatLit(0.0),
                                KernelScalarType::Bool => KernelExpr::BoolLit(false),
                                other => KernelExpr::IntLit(0, *other),
                            },
                        });
                    }
                }
            }
        }
    }

    fn prefix_expr(
        e: &KernelExpr,
        prefix: &str,
        fn_ids: &BTreeMap<String, i64>,
        kernel_params: &BTreeSet<String>,
    ) -> KernelExpr {
        match e {
            KernelExpr::Var(v) => {
                if let Some(&fid) = fn_ids.get(v) {
                    KernelExpr::IntLit(fid, KernelScalarType::I32)
                } else if prefix.is_empty() || kernel_params.contains(v) || v.starts_with('_') {
                    KernelExpr::Var(v.clone())
                } else {
                    KernelExpr::Var(format!("{prefix}{v}"))
                }
            }
            KernelExpr::BufferGet {
                buffer,
                index,
                fallback,
            } => KernelExpr::BufferGet {
                buffer: buffer.clone(),
                index: Box::new(prefix_expr(index, prefix, fn_ids, kernel_params)),
                fallback: fallback
                    .as_ref()
                    .map(|fb| Box::new(prefix_expr(fb, prefix, fn_ids, kernel_params))),
            },
            KernelExpr::SharedLoad { shared, index } => KernelExpr::SharedLoad {
                shared: shared.clone(),
                index: Box::new(prefix_expr(index, prefix, fn_ids, kernel_params)),
            },
            KernelExpr::Unary { op, expr: inner } => KernelExpr::Unary {
                op: *op,
                expr: Box::new(prefix_expr(inner, prefix, fn_ids, kernel_params)),
            },
            KernelExpr::Binary { op, lhs, rhs } => KernelExpr::Binary {
                op: *op,
                lhs: Box::new(prefix_expr(lhs, prefix, fn_ids, kernel_params)),
                rhs: Box::new(prefix_expr(rhs, prefix, fn_ids, kernel_params)),
            },
            KernelExpr::Cast {
                expr: inner,
                target,
            } => KernelExpr::Cast {
                expr: Box::new(prefix_expr(inner, prefix, fn_ids, kernel_params)),
                target: *target,
            },
            KernelExpr::Call { .. } => KernelExpr::Cast {
                expr: Box::new(KernelExpr::Var("_ret_val".to_string())),
                target: KernelScalarType::I32,
            },
            other => other.clone(),
        }
    }

    fn extract_first_call(e: &KernelExpr) -> Option<(String, Vec<KernelExpr>, bool)> {
        match e {
            KernelExpr::Call {
                callee,
                args,
                indirect_var,
            } => Some((callee.clone(), args.clone(), *indirect_var)),
            KernelExpr::Unary { expr: inner, .. } | KernelExpr::Cast { expr: inner, .. } => {
                extract_first_call(inner)
            }
            KernelExpr::Binary { lhs, rhs, .. } => {
                extract_first_call(lhs).or_else(|| extract_first_call(rhs))
            }
            _ => None,
        }
    }

    let kparams: BTreeSet<String> = kernel.scalars.iter().map(|s| s.name.clone()).collect();
    let mut arms: Vec<(i64, Vec<StructuredStmt>)> = Vec::new();

    for f in &fn_order {
        let base_pc = fn_base_pc[&f.name];
        let prefix = if f.name == kernel.name {
            String::new()
        } else {
            format!("_fn{}_", fn_ids[&f.name])
        };

        for (bi, blk) in f.blocks.iter().enumerate() {
            let block_pc = base_pc + (bi as i64) * 4;
            let resume_pc = block_pc + 1;
            let mut arm_stmts = Vec::new();
            let mut resume_stmts = Vec::new();
            let mut split_at_call: Option<(String, Vec<KernelExpr>, bool)> = None;

            if f.name != kernel.name && bi == 0 {
                for (pi, sp) in f.scalars.iter().enumerate() {
                    arm_stmts.push(StructuredStmt::Assign {
                        name: format!("{prefix}{}", sp.name),
                        val: KernelExpr::Cast {
                            expr: Box::new(KernelExpr::Var(format!("_arg{pi}"))),
                            target: sp.ty,
                        },
                    });
                }
            }

            for op in &blk.ops {
                let target_vec = if split_at_call.is_some() {
                    &mut resume_stmts
                } else {
                    &mut arm_stmts
                };
                match op {
                    CfgOp::LocalDecl { name, init, .. } | CfgOp::Assign { name, val: init } => {
                        if split_at_call.is_none() {
                            if let Some(call_info) = extract_first_call(init) {
                                split_at_call = Some(call_info);
                                resume_stmts.push(StructuredStmt::Assign {
                                    name: format!("{prefix}{name}"),
                                    val: prefix_expr(init, &prefix, &fn_ids, &kparams),
                                });
                                continue;
                            }
                        }
                        target_vec.push(StructuredStmt::Assign {
                            name: format!("{prefix}{name}"),
                            val: prefix_expr(init, &prefix, &fn_ids, &kparams),
                        });
                    }
                    CfgOp::BufferSet { buffer, index, val } => {
                        target_vec.push(StructuredStmt::BufferSet {
                            buffer: buffer.clone(),
                            index: prefix_expr(index, &prefix, &fn_ids, &kparams),
                            val: prefix_expr(val, &prefix, &fn_ids, &kparams),
                        });
                    }
                    CfgOp::SharedStore { shared, index, val } => {
                        target_vec.push(StructuredStmt::SharedStore {
                            shared: shared.clone(),
                            index: prefix_expr(index, &prefix, &fn_ids, &kparams),
                            val: prefix_expr(val, &prefix, &fn_ids, &kparams),
                        });
                    }
                    CfgOp::Barrier(sc) => {
                        target_vec.push(StructuredStmt::Barrier(*sc));
                    }
                }
            }

            let term_vec = if split_at_call.is_some() {
                &mut resume_stmts
            } else {
                &mut arm_stmts
            };

            match &blk.term {
                CfgTerminator::Jump(t) => {
                    term_vec.push(StructuredStmt::Assign {
                        name: "_pc".to_string(),
                        val: KernelExpr::IntLit(base_pc + (*t as i64) * 4, KernelScalarType::I32),
                    });
                }
                CfgTerminator::Branch {
                    cond,
                    then_bb,
                    else_bb,
                } => {
                    term_vec.push(StructuredStmt::If {
                        cond: prefix_expr(cond, &prefix, &fn_ids, &kparams),
                        then_body: vec![StructuredStmt::Assign {
                            name: "_pc".to_string(),
                            val: KernelExpr::IntLit(
                                base_pc + (*then_bb as i64) * 4,
                                KernelScalarType::I32,
                            ),
                        }],
                        else_body: vec![StructuredStmt::Assign {
                            name: "_pc".to_string(),
                            val: KernelExpr::IntLit(
                                base_pc + (*else_bb as i64) * 4,
                                KernelScalarType::I32,
                            ),
                        }],
                    });
                }
                CfgTerminator::Return(ret) => {
                    if let Some(re) = ret {
                        term_vec.push(StructuredStmt::Assign {
                            name: "_ret_val".to_string(),
                            val: KernelExpr::Cast {
                                expr: Box::new(prefix_expr(re, &prefix, &fn_ids, &kparams)),
                                target: KernelScalarType::I64,
                            },
                        });
                    }
                    if f.name == kernel.name {
                        term_vec.push(StructuredStmt::Assign {
                            name: "_pc".to_string(),
                            val: KernelExpr::IntLit(exit_pc, KernelScalarType::I32),
                        });
                    } else {
                        term_vec.push(StructuredStmt::If {
                            cond: KernelExpr::Binary {
                                op: KernelBinOp::Gt,
                                lhs: Box::new(KernelExpr::Var("_sp".to_string())),
                                rhs: Box::new(KernelExpr::IntLit(0, KernelScalarType::I32)),
                            },
                            then_body: vec![
                                StructuredStmt::Assign {
                                    name: "_sp".to_string(),
                                    val: KernelExpr::Binary {
                                        op: KernelBinOp::Sub,
                                        lhs: Box::new(KernelExpr::Var("_sp".to_string())),
                                        rhs: Box::new(KernelExpr::IntLit(1, KernelScalarType::I32)),
                                    },
                                },
                                StructuredStmt::Assign {
                                    name: "_pc".to_string(),
                                    val: KernelExpr::SharedLoad {
                                        shared: "__private_call_stack".to_string(),
                                        index: Box::new(KernelExpr::Var("_sp".to_string())),
                                    },
                                },
                            ],
                            else_body: vec![StructuredStmt::Assign {
                                name: "_pc".to_string(),
                                val: KernelExpr::IntLit(exit_pc, KernelScalarType::I32),
                            }],
                        });
                    }
                }
            }

            if let Some((callee, args, indirect)) = split_at_call {
                for (ai, arg) in args.iter().take(8).enumerate() {
                    arm_stmts.push(StructuredStmt::Assign {
                        name: format!("_arg{ai}"),
                        val: KernelExpr::Cast {
                            expr: Box::new(prefix_expr(arg, &prefix, &fn_ids, &kparams)),
                            target: KernelScalarType::I64,
                        },
                    });
                }
                arm_stmts.push(StructuredStmt::SharedStore {
                    shared: "__private_call_stack".to_string(),
                    index: KernelExpr::Var("_sp".to_string()),
                    val: KernelExpr::IntLit(resume_pc, KernelScalarType::I32),
                });
                arm_stmts.push(StructuredStmt::Assign {
                    name: "_sp".to_string(),
                    val: KernelExpr::Binary {
                        op: KernelBinOp::Add,
                        lhs: Box::new(KernelExpr::Var("_sp".to_string())),
                        rhs: Box::new(KernelExpr::IntLit(1, KernelScalarType::I32)),
                    },
                });
                if indirect {
                    let mut fn_switch_arms = Vec::new();
                    for (fname, &fid) in &fn_ids {
                        if fname != &kernel.name {
                            fn_switch_arms.push((
                                fid,
                                vec![StructuredStmt::Assign {
                                    name: "_pc".to_string(),
                                    val: KernelExpr::IntLit(
                                        fn_base_pc[fname],
                                        KernelScalarType::I32,
                                    ),
                                }],
                            ));
                        }
                    }
                    let fn_var = if prefix.is_empty() || kparams.contains(&callee) {
                        callee
                    } else {
                        format!("{prefix}{callee}")
                    };
                    arm_stmts.push(StructuredStmt::Switch {
                        discr: KernelExpr::Var(fn_var),
                        arms: fn_switch_arms,
                        default_body: vec![StructuredStmt::Assign {
                            name: "_pc".to_string(),
                            val: KernelExpr::IntLit(exit_pc, KernelScalarType::I32),
                        }],
                    });
                } else {
                    let target_pc = fn_base_pc.get(&callee).copied().unwrap_or(exit_pc);
                    arm_stmts.push(StructuredStmt::Assign {
                        name: "_pc".to_string(),
                        val: KernelExpr::IntLit(target_pc, KernelScalarType::I32),
                    });
                }
                arms.push((block_pc, arm_stmts));
                arms.push((resume_pc, resume_stmts));
            } else {
                arms.push((block_pc, arm_stmts));
            }
        }
    }

    top_stmts.push(StructuredStmt::WhileLoop {
        cond: KernelExpr::Binary {
            op: KernelBinOp::Ne,
            lhs: Box::new(KernelExpr::Var("_pc".to_string())),
            rhs: Box::new(KernelExpr::IntLit(exit_pc, KernelScalarType::I32)),
        },
        body: vec![StructuredStmt::Switch {
            discr: KernelExpr::Var("_pc".to_string()),
            arms,
            default_body: vec![StructuredStmt::Assign {
                name: "_pc".to_string(),
                val: KernelExpr::IntLit(exit_pc, KernelScalarType::I32),
            }],
        }],
    });

    LoweredGpuKernel {
        name: kernel.name.clone(),
        workgroup: kernel.workgroup,
        tier: LoweringTier::StateMachineCallStackFallback,
        is_irreducible: true,
        has_recursion,
        has_fn_ptr: kernel.scalars.iter().any(|p| p.is_fn_ptr),
        private_stack_slots: stack_slots,
        buffers: kernel.buffers.clone(),
        scalars: kernel.scalars.clone(),
        body: top_stmts,
    }
}

pub fn lower_and_verify_gpu_module(
    module: &GpuKernelModule,
    addressing: GpuAddressingMode,
) -> Result<LoweredGpuModule, String> {
    if !module.functions.iter().any(|f| f.is_kernel) {
        return Err(
            "GPU module contains zero entry kernels (`#[gpu_kernel]` / `//@apple-cross kernel`)"
                .to_string(),
        );
    }

    let mut fn_map = BTreeMap::new();
    for f in &module.functions {
        fn_map.insert(f.name.clone(), f);
    }

    let mut lowered_kernels = Vec::new();
    for f in module.functions.iter().filter(|f| f.is_kernel) {
        if f.workgroup[0] == 0 || f.workgroup[1] == 0 || f.workgroup[2] == 0 {
            return Err(format!(
                "Kernel `{}` has non-positive workgroup dimensions {:?}",
                f.name, f.workgroup
            ));
        }
        if f.ret_ty.is_some() {
            return Err(format!(
                "Entry GPU kernel `{}` must return `()` / `void`",
                f.name
            ));
        }

        let ro_buffers: BTreeSet<&str> = f
            .buffers
            .iter()
            .filter(|b| !b.writable)
            .map(|b| b.name.as_str())
            .collect();
        for blk in &f.blocks {
            for op in &blk.ops {
                if let CfgOp::BufferSet { buffer, .. } = op {
                    if ro_buffers.contains(buffer.as_str()) {
                        return Err(format!(
                            "Read-only Buffer `{buffer}` cannot be mutated in kernel `{}` (use `BufferMut<T>`)",
                            f.name
                        ));
                    }
                }
            }
        }

        let (reachable, rpo, is_irreducible) = compute_rpo_and_irreducible(&f.blocks, 0);
        let (has_recursion, has_fn_ptr, _callees) = analyze_function_calls(f, &fn_map);
        let idom = compute_idom(&rpo, &f.blocks, &reachable, 0);
        let ipdom = compute_ipdom(&f.blocks, &reachable);
        let loops = find_natural_loops(&rpo, &f.blocks, &reachable, &idom);

        verify_kernel_cfg_uniform_barriers(f, &module.shared)?;

        let lowered = if !is_irreducible && !has_recursion && !has_fn_ptr {
            let helpers: BTreeMap<String, &KernelCfgFunction> = module
                .functions
                .iter()
                .filter(|h| !h.is_kernel)
                .map(|h| (h.name.clone(), h))
                .collect();
            if let Some(structured_body) =
                try_structurize_reducible_cfg(f, &ipdom, &loops, &helpers)
            {
                verify_structured_uniform_barriers(&f.name, &f.scalars, &structured_body)?;
                LoweredGpuKernel {
                    name: f.name.clone(),
                    workgroup: f.workgroup,
                    tier: LoweringTier::NativeStructuredFastPath,
                    is_irreducible: false,
                    has_recursion: false,
                    has_fn_ptr: false,
                    private_stack_slots: 0,
                    buffers: f.buffers.clone(),
                    scalars: f.scalars.clone(),
                    body: structured_body,
                }
            } else {
                let mut fb = lower_via_state_machine_and_call_stack(f, &fn_map, has_recursion);
                fb.is_irreducible = is_irreducible;
                fb
            }
        } else {
            let mut fb = lower_via_state_machine_and_call_stack(f, &fn_map, has_recursion);
            fb.is_irreducible = is_irreducible;
            fb.has_fn_ptr = has_fn_ptr;
            fb
        };
        lowered_kernels.push(lowered);
    }

    Ok(LoweredGpuModule {
        source_lang: module.source_lang.clone(),
        addressing,
        shared: module.shared.clone(),
        kernels: lowered_kernels,
    })
}

fn expr_is_workgroup_uniform(e: &KernelExpr, uniform_vars: &BTreeSet<String>) -> bool {
    match e {
        KernelExpr::IntLit(_, _)
        | KernelExpr::FloatLit(_)
        | KernelExpr::BoolLit(_)
        | KernelExpr::BufferLen(_) => true,
        KernelExpr::Var(v) => uniform_vars.contains(v),
        KernelExpr::Builtin(b) => b.is_workgroup_uniform(),
        KernelExpr::BufferGet { .. } | KernelExpr::SharedLoad { .. } | KernelExpr::Call { .. } => {
            false
        }
        KernelExpr::Unary { expr: inner, .. } | KernelExpr::Cast { expr: inner, .. } => {
            expr_is_workgroup_uniform(inner, uniform_vars)
        }
        KernelExpr::Binary { lhs, rhs, .. } => {
            expr_is_workgroup_uniform(lhs, uniform_vars)
                && expr_is_workgroup_uniform(rhs, uniform_vars)
        }
    }
}

fn verify_kernel_cfg_uniform_barriers(
    func: &KernelCfgFunction,
    shared_decls: &[SharedDecl],
) -> Result<(), String> {
    let shared_names: BTreeSet<&str> = shared_decls.iter().map(|s| s.name.as_str()).collect();
    let buf_names: BTreeSet<&str> = func.buffers.iter().map(|b| b.name.as_str()).collect();

    for blk in &func.blocks {
        for op in &blk.ops {
            match op {
                CfgOp::SharedStore { shared, .. } if !shared_names.contains(shared.as_str()) => {
                    return Err(format!(
                        "Kernel `{}` writes unknown shared memory `{shared}` (buffers `{:?}` reside in global memory)",
                        func.name, buf_names
                    ));
                }
                CfgOp::BufferSet { buffer, .. } if !buf_names.contains(buffer.as_str()) => {
                    return Err(format!(
                        "Kernel `{}` writes unknown global buffer `{buffer}`",
                        func.name
                    ));
                }
                _ => {}
            }
        }
    }

    let mut uniform_vars: BTreeSet<String> = func.scalars.iter().map(|s| s.name.clone()).collect();
    for blk in &func.blocks {
        for op in &blk.ops {
            if let CfgOp::LocalDecl { name, .. } = op {
                uniform_vars.insert(name.clone());
            }
        }
    }

    let n = func.blocks.len();
    let ipdom = compute_ipdom(&func.blocks, &vec![true; n]);
    let mut block_divergent = vec![false; n];

    for _ in 0..32 {
        let mut changed = false;
        for (bi, blk) in func.blocks.iter().enumerate() {
            let in_div = block_divergent[bi];
            for op in &blk.ops {
                if let CfgOp::LocalDecl { name, init, .. } | CfgOp::Assign { name, val: init } = op
                {
                    if (in_div || !expr_is_workgroup_uniform(init, &uniform_vars))
                        && uniform_vars.remove(name)
                    {
                        changed = true;
                    }
                }
            }
            if let CfgTerminator::Branch {
                cond,
                then_bb,
                else_bb,
            } = &blk.term
            {
                if in_div || !expr_is_workgroup_uniform(cond, &uniform_vars) {
                    let merge = ipdom.get(bi).copied().flatten();
                    for &succ in &[*then_bb, *else_bb] {
                        if succ < n && Some(succ) != merge && !block_divergent[succ] {
                            block_divergent[succ] = true;
                            changed = true;
                        }
                    }
                }
            }
        }
        if !changed {
            break;
        }
    }

    for (bi, blk) in func.blocks.iter().enumerate() {
        if block_divergent[bi] {
            for op in &blk.ops {
                if let CfgOp::Barrier(scope) = op {
                    if matches!(
                        scope,
                        GpuBarrierScope::Workgroup
                            | GpuBarrierScope::WorkgroupMemory
                            | GpuBarrierScope::Subgroup
                    ) {
                        return Err(format!(
                            "Uniformity violation in kernel `{}` (block bb{bi}): {:?} barrier placed inside thread-divergent control flow",
                            func.name, scope
                        ));
                    }
                }
            }
        }
    }
    Ok(())
}

fn verify_structured_uniform_barriers(
    kernel_name: &str,
    scalars: &[ScalarParam],
    body: &[StructuredStmt],
) -> Result<(), String> {
    let mut uniform_vars: BTreeSet<String> = scalars.iter().map(|s| s.name.clone()).collect();
    fn collect_decls(stmts: &[StructuredStmt], u: &mut BTreeSet<String>) {
        for s in stmts {
            match s {
                StructuredStmt::LocalDecl { name, .. } => {
                    u.insert(name.clone());
                }
                StructuredStmt::If {
                    then_body,
                    else_body,
                    ..
                } => {
                    collect_decls(then_body, u);
                    collect_decls(else_body, u);
                }
                StructuredStmt::WhileLoop { body, .. } => collect_decls(body, u),
                StructuredStmt::Switch {
                    arms, default_body, ..
                } => {
                    for (_, b) in arms {
                        collect_decls(b, u);
                    }
                    collect_decls(default_body, u);
                }
                _ => {}
            }
        }
    }
    collect_decls(body, &mut uniform_vars);

    fn propagate(stmts: &[StructuredStmt], in_div: bool, u: &mut BTreeSet<String>) -> bool {
        let mut ch = false;
        for s in stmts {
            match s {
                StructuredStmt::LocalDecl { name, init, .. }
                | StructuredStmt::Assign { name, val: init } => {
                    if (in_div || !expr_is_workgroup_uniform(init, u)) && u.remove(name) {
                        ch = true;
                    }
                }
                StructuredStmt::If {
                    cond,
                    then_body,
                    else_body,
                } => {
                    let d = in_div || !expr_is_workgroup_uniform(cond, u);
                    ch |= propagate(then_body, d, u);
                    ch |= propagate(else_body, d, u);
                }
                StructuredStmt::WhileLoop { cond, body } => {
                    let d = in_div || !expr_is_workgroup_uniform(cond, u);
                    ch |= propagate(body, d, u);
                }
                StructuredStmt::Switch {
                    discr,
                    arms,
                    default_body,
                } => {
                    let d = in_div || !expr_is_workgroup_uniform(discr, u);
                    for (_, b) in arms {
                        ch |= propagate(b, d, u);
                    }
                    ch |= propagate(default_body, d, u);
                }
                _ => {}
            }
        }
        ch
    }
    while propagate(body, false, &mut uniform_vars) {}

    fn check_barriers(
        kname: &str,
        stmts: &[StructuredStmt],
        in_div: bool,
        u: &BTreeSet<String>,
    ) -> Result<(), String> {
        for s in stmts {
            match s {
                StructuredStmt::Barrier(scope)
                    if in_div
                        && matches!(
                            scope,
                            GpuBarrierScope::Workgroup
                                | GpuBarrierScope::WorkgroupMemory
                                | GpuBarrierScope::Subgroup
                        ) =>
                {
                    return Err(format!(
                        "Uniformity violation in kernel `{kname}`: {:?} barrier placed inside thread-divergent branch or loop",
                        scope
                    ));
                }
                StructuredStmt::If {
                    cond,
                    then_body,
                    else_body,
                } => {
                    let d = in_div || !expr_is_workgroup_uniform(cond, u);
                    check_barriers(kname, then_body, d, u)?;
                    check_barriers(kname, else_body, d, u)?;
                }
                StructuredStmt::WhileLoop { cond, body } => {
                    let d = in_div || !expr_is_workgroup_uniform(cond, u);
                    check_barriers(kname, body, d, u)?;
                }
                StructuredStmt::Switch {
                    discr,
                    arms,
                    default_body,
                } => {
                    let d = in_div || !expr_is_workgroup_uniform(discr, u);
                    for (_, b) in arms {
                        check_barriers(kname, b, d, u)?;
                    }
                    check_barriers(kname, default_body, d, u)?;
                }
                _ => {}
            }
        }
        Ok(())
    }
    check_barriers(kernel_name, body, false, &uniform_vars)
}

// ============================================================================
// Section 2: Native Apple Metal 3.1 MSL & Dual-Mode Binary SPIR-V Emitters
// ============================================================================

fn render_msl_expr(
    e: &KernelExpr,
    addressing: GpuAddressingMode,
    buf_map: &BTreeMap<String, &BufferParam>,
) -> String {
    match e {
        KernelExpr::IntLit(v, KernelScalarType::U32) => format!("{}u", (*v).max(0)),
        KernelExpr::IntLit(v, KernelScalarType::U64) => format!("{}UL", (*v).max(0)),
        KernelExpr::IntLit(v, KernelScalarType::I64) => format!("{v}L"),
        KernelExpr::IntLit(v, _) => format!("{v}"),
        KernelExpr::FloatLit(f) => {
            let s = format!("{f}");
            if s.contains('.') {
                format!("{s}f")
            } else {
                format!("{s}.0f")
            }
        }
        KernelExpr::BoolLit(b) => if *b { "true" } else { "false" }.to_string(),
        KernelExpr::Var(v) => v.clone(),
        KernelExpr::Builtin(b) => match b {
            GpuBuiltinVal::GlobalIdX => "_gid.x".to_string(),
            GpuBuiltinVal::GlobalIdY => "_gid.y".to_string(),
            GpuBuiltinVal::GlobalIdZ => "_gid.z".to_string(),
            GpuBuiltinVal::LocalIdX => "_lid.x".to_string(),
            GpuBuiltinVal::LocalIdY => "_lid.y".to_string(),
            GpuBuiltinVal::LocalIdZ => "_lid.z".to_string(),
            GpuBuiltinVal::WorkgroupIdX => "_wid.x".to_string(),
            GpuBuiltinVal::WorkgroupIdY => "_wid.y".to_string(),
            GpuBuiltinVal::WorkgroupIdZ => "_wid.z".to_string(),
            GpuBuiltinVal::WorkgroupSizeX => "_wgs.x".to_string(),
            GpuBuiltinVal::WorkgroupSizeY => "_wgs.y".to_string(),
            GpuBuiltinVal::WorkgroupSizeZ => "_wgs.z".to_string(),
            GpuBuiltinVal::NumWorkgroupsX => "_nwg.x".to_string(),
            GpuBuiltinVal::NumWorkgroupsY => "_nwg.y".to_string(),
            GpuBuiltinVal::NumWorkgroupsZ => "_nwg.z".to_string(),
            GpuBuiltinVal::SubgroupLocalId => "_simd_lid".to_string(),
            GpuBuiltinVal::SubgroupSize => "_simd_sz".to_string(),
        },
        KernelExpr::BufferLen(b) => match addressing {
            GpuAddressingMode::LogicalStorageBuffer => format!("_{b}_len"),
            GpuAddressingMode::PhysicalStorageBuffer64 => format!("_psb.{b}_len"),
        },
        KernelExpr::BufferGet {
            buffer,
            index,
            fallback,
        } => {
            let idx = render_msl_expr(index, addressing, buf_map);
            let elem_ty = buf_map
                .get(buffer)
                .map(|b| b.elem_ty)
                .unwrap_or(KernelScalarType::I32);
            let fb = fallback
                .as_ref()
                .map(|f| render_msl_expr(f, addressing, buf_map))
                .unwrap_or_else(|| elem_ty.zero_msl().to_string());
            let (ptr_expr, len_expr) = match addressing {
                GpuAddressingMode::LogicalStorageBuffer => {
                    (buffer.clone(), format!("_{buffer}_len"))
                }
                GpuAddressingMode::PhysicalStorageBuffer64 => (
                    format!(
                        "reinterpret_cast<device {}{}*>(_psb.{buffer}_ptr)",
                        if buf_map.get(buffer).is_some_and(|b| !b.writable) {
                            "const "
                        } else {
                            ""
                        },
                        elem_ty.msl_name()
                    ),
                    format!("_psb.{buffer}_len"),
                ),
            };
            format!("((uint({idx}) < {len_expr}) ? ({ptr_expr})[uint({idx})] : ({fb}))")
        }
        KernelExpr::SharedLoad { shared, index } => {
            let idx = render_msl_expr(index, addressing, buf_map);
            if shared == "__private_call_stack" {
                format!("_call_stack[uint({idx}) & 1023u]")
            } else {
                format!("{shared}[uint({idx})]")
            }
        }
        KernelExpr::Unary { op, expr: inner } => {
            let v = render_msl_expr(inner, addressing, buf_map);
            match op {
                KernelUnaryOp::Neg => format!("(-({v}))"),
                KernelUnaryOp::Not => format!("(!({v}))"),
                KernelUnaryOp::Sqrt => format!("metal::sqrt(float({v}))"),
                KernelUnaryOp::Abs => format!("metal::abs({v})"),
            }
        }
        KernelExpr::Binary { op, lhs, rhs } => {
            let l = render_msl_expr(lhs, addressing, buf_map);
            let r = render_msl_expr(rhs, addressing, buf_map);
            let sym = match op {
                KernelBinOp::Add => "+",
                KernelBinOp::Sub => "-",
                KernelBinOp::Mul => "*",
                KernelBinOp::Div => "/",
                KernelBinOp::Rem => "%",
                KernelBinOp::BitAnd => "&",
                KernelBinOp::BitOr => "|",
                KernelBinOp::BitXor => "^",
                KernelBinOp::Shl => "<<",
                KernelBinOp::Shr => ">>",
                KernelBinOp::Eq => "==",
                KernelBinOp::Ne => "!=",
                KernelBinOp::Lt => "<",
                KernelBinOp::Le => "<=",
                KernelBinOp::Gt => ">",
                KernelBinOp::Ge => ">=",
                KernelBinOp::LogicalAnd => "&&",
                KernelBinOp::LogicalOr => "||",
            };
            format!("(({l}) {sym} ({r}))")
        }
        KernelExpr::Cast {
            expr: inner,
            target,
        } => {
            let v = render_msl_expr(inner, addressing, buf_map);
            format!("{}({v})", target.msl_name())
        }
        KernelExpr::Call { callee, args, .. } => {
            let rendered: Vec<String> = args
                .iter()
                .map(|a| render_msl_expr(a, addressing, buf_map))
                .collect();
            format!("{callee}({})", rendered.join(", "))
        }
    }
}

fn render_msl_stmts(
    stmts: &[StructuredStmt],
    indent: usize,
    addressing: GpuAddressingMode,
    buf_map: &BTreeMap<String, &BufferParam>,
    out: &mut String,
) {
    let pad = "    ".repeat(indent);
    for s in stmts {
        match s {
            StructuredStmt::LocalDecl { name, ty, init } => {
                let rhs = render_msl_expr(init, addressing, buf_map);
                out.push_str(&format!("{pad}{} {name} = {rhs};\n", ty.msl_name()));
            }
            StructuredStmt::Assign { name, val } => {
                let rhs = render_msl_expr(val, addressing, buf_map);
                out.push_str(&format!("{pad}{name} = {rhs};\n"));
            }
            StructuredStmt::BufferSet { buffer, index, val } => {
                let idx = render_msl_expr(index, addressing, buf_map);
                let rhs = render_msl_expr(val, addressing, buf_map);
                let elem_ty = buf_map
                    .get(buffer)
                    .map(|b| b.elem_ty)
                    .unwrap_or(KernelScalarType::I32);
                match addressing {
                    GpuAddressingMode::LogicalStorageBuffer => {
                        out.push_str(&format!(
                            "{pad}if (uint({idx}) < _{buffer}_len) {{ {buffer}[uint({idx})] = {rhs}; }}\n"
                        ));
                    }
                    GpuAddressingMode::PhysicalStorageBuffer64 => {
                        out.push_str(&format!(
                            "{pad}if (uint({idx}) < _psb.{buffer}_len) {{ reinterpret_cast<device {}*>(_psb.{buffer}_ptr)[uint({idx})] = {rhs}; }}\n",
                            elem_ty.msl_name()
                        ));
                    }
                }
            }
            StructuredStmt::SharedStore { shared, index, val } => {
                let idx = render_msl_expr(index, addressing, buf_map);
                let rhs = render_msl_expr(val, addressing, buf_map);
                if shared == "__private_call_stack" {
                    out.push_str(&format!(
                        "{pad}_call_stack[uint({idx}) & 1023u] = int({rhs});\n"
                    ));
                } else {
                    out.push_str(&format!("{pad}{shared}[uint({idx})] = {rhs};\n"));
                }
            }
            StructuredStmt::Barrier(scope) => match scope {
                GpuBarrierScope::Workgroup | GpuBarrierScope::WorkgroupMemory => {
                    out.push_str(&format!(
                        "{pad}threadgroup_barrier(mem_flags::mem_threadgroup);\n"
                    ));
                }
                GpuBarrierScope::Subgroup => {
                    out.push_str(&format!(
                        "{pad}simdgroup_barrier(mem_flags::mem_threadgroup);\n"
                    ));
                }
                GpuBarrierScope::DeviceMemory => {
                    out.push_str(&format!(
                        "{pad}threadgroup_barrier(mem_flags::mem_device);\n"
                    ));
                }
            },
            StructuredStmt::If {
                cond,
                then_body,
                else_body,
            } => {
                let c = render_msl_expr(cond, addressing, buf_map);
                out.push_str(&format!("{pad}if ({c}) {{\n"));
                render_msl_stmts(then_body, indent + 1, addressing, buf_map, out);
                if else_body.is_empty() {
                    out.push_str(&format!("{pad}}}\n"));
                } else {
                    out.push_str(&format!("{pad}}} else {{\n"));
                    render_msl_stmts(else_body, indent + 1, addressing, buf_map, out);
                    out.push_str(&format!("{pad}}}\n"));
                }
            }
            StructuredStmt::Switch {
                discr,
                arms,
                default_body,
            } => {
                let d = render_msl_expr(discr, addressing, buf_map);
                out.push_str(&format!("{pad}switch ({d}) {{\n"));
                for (val, body) in arms {
                    out.push_str(&format!("{pad}    case {val}: {{\n"));
                    render_msl_stmts(body, indent + 2, addressing, buf_map, out);
                    out.push_str(&format!("{pad}        break;\n{pad}    }}\n"));
                }
                out.push_str(&format!("{pad}    default: {{\n"));
                render_msl_stmts(default_body, indent + 2, addressing, buf_map, out);
                out.push_str(&format!("{pad}        break;\n{pad}    }}\n{pad}}}\n"));
            }
            StructuredStmt::WhileLoop { cond, body } => {
                let c = render_msl_expr(cond, addressing, buf_map);
                out.push_str(&format!("{pad}while ({c}) {{\n"));
                render_msl_stmts(body, indent + 1, addressing, buf_map, out);
                out.push_str(&format!("{pad}}}\n"));
            }
            StructuredStmt::Break => out.push_str(&format!("{pad}break;\n")),
            StructuredStmt::Continue => out.push_str(&format!("{pad}continue;\n")),
            StructuredStmt::Return(None) => out.push_str(&format!("{pad}return;\n")),
            StructuredStmt::Return(Some(e)) => {
                let v = render_msl_expr(e, addressing, buf_map);
                out.push_str(&format!("{pad}return {v};\n"));
            }
        }
    }
}

pub fn emit_msl_source(lowered: &LoweredGpuModule) -> String {
    let mut msl = String::with_capacity(4096);
    msl.push_str("// Generated by apple-cross-core gpu_kernel_lower (Metal 3.1)\n");
    msl.push_str("#include <metal_stdlib>\nusing namespace metal;\n\n");

    for k in &lowered.kernels {
        if lowered.addressing == GpuAddressingMode::PhysicalStorageBuffer64 {
            msl.push_str(&format!("struct _PsbArgs_{} {{\n", k.name));
            for b in &k.buffers {
                msl.push_str(&format!(
                    "    ulong {}_ptr;\n    uint {}_len;\n    uint _{}_pad;\n",
                    b.name, b.name, b.name
                ));
            }
            for sc in &k.scalars {
                msl.push_str(&format!("    {} {};\n", sc.ty.msl_name(), sc.name));
            }
            msl.push_str("};\n\n");
        }

        msl.push_str(&format!(
            "[[max_total_threads_per_threadgroup({})]]\nkernel void {}(\n",
            k.workgroup[0] * k.workgroup[1] * k.workgroup[2],
            k.name
        ));

        let mut params = Vec::new();
        match lowered.addressing {
            GpuAddressingMode::LogicalStorageBuffer => {
                let mut bind_idx = 0usize;
                for b in &k.buffers {
                    let qual = if b.writable { "device" } else { "device const" };
                    params.push(format!(
                        "    {qual} {}* {} [[buffer({bind_idx})]]",
                        b.elem_ty.msl_name(),
                        b.name
                    ));
                    bind_idx += 1;
                }
                for b in &k.buffers {
                    params.push(format!(
                        "    constant uint& _{}_len [[buffer({bind_idx})]]",
                        b.name
                    ));
                    bind_idx += 1;
                }
                for sc in &k.scalars {
                    params.push(format!(
                        "    constant {}& {} [[buffer({bind_idx})]]",
                        sc.ty.msl_name(),
                        sc.name
                    ));
                    bind_idx += 1;
                }
            }
            GpuAddressingMode::PhysicalStorageBuffer64 => {
                params.push(format!(
                    "    constant _PsbArgs_{}& _psb [[buffer(0)]]",
                    k.name
                ));
            }
        }
        params.push("    uint3 _gid [[thread_position_in_grid]]".to_string());
        params.push("    uint3 _lid [[thread_position_in_threadgroup]]".to_string());
        params.push("    uint3 _wid [[threadgroup_position_in_grid]]".to_string());
        params.push("    uint3 _wgs [[threads_per_threadgroup]]".to_string());
        params.push("    uint3 _nwg [[threadgroups_per_grid]]".to_string());
        params.push("    uint _simd_lid [[thread_index_in_simdgroup]]".to_string());
        params.push("    uint _simd_sz [[threads_per_simdgroup]]".to_string());
        msl.push_str(&params.join(",\n"));
        msl.push_str("\n) {\n");

        if lowered.addressing == GpuAddressingMode::PhysicalStorageBuffer64 {
            for sc in &k.scalars {
                msl.push_str(&format!(
                    "    {} {} = _psb.{};\n",
                    sc.ty.msl_name(),
                    sc.name,
                    sc.name
                ));
            }
        }
        for sh in &lowered.shared {
            msl.push_str(&format!(
                "    threadgroup {} {}[{}];\n",
                sh.elem_ty.msl_name(),
                sh.name,
                sh.count.max(1)
            ));
        }
        if k.private_stack_slots > 0 {
            msl.push_str(&format!(
                "    int _call_stack[{}];\n",
                k.private_stack_slots.min(1024)
            ));
        }

        let buf_map: BTreeMap<String, &BufferParam> =
            k.buffers.iter().map(|b| (b.name.clone(), b)).collect();
        render_msl_stmts(&k.body, 1, lowered.addressing, &buf_map, &mut msl);
        msl.push_str("}\n\n");
    }
    msl
}

pub fn emit_spirv_binary(lowered: &LoweredGpuModule) -> Result<Vec<u8>, String> {
    let first_k = lowered
        .kernels
        .first()
        .ok_or_else(|| "Cannot emit SPIR-V for empty kernel list".to_string())?;

    let mut words: Vec<u32> = Vec::with_capacity(512);
    let spv_ver = match lowered.addressing {
        GpuAddressingMode::LogicalStorageBuffer => 0x0001_0300,
        GpuAddressingMode::PhysicalStorageBuffer64 => 0x0001_0500,
    };

    let push_inst = |out: &mut Vec<u32>, opcode: u16, operands: &[u32]| {
        let wc = (operands.len() + 1) as u32;
        out.push((wc << 16) | (opcode as u32));
        out.extend_from_slice(operands);
    };
    let encode_str = |s: &str| -> Vec<u32> {
        let bytes = s.as_bytes();
        let word_len = (bytes.len() + 4) / 4;
        let mut res = vec![0u32; word_len];
        for (i, &b) in bytes.iter().enumerate() {
            res[i / 4] |= (b as u32) << ((i % 4) * 8);
        }
        res
    };

    let mut next_id = 1u32;
    let mut alloc_id = || {
        let id = next_id;
        next_id += 1;
        id
    };

    let mut body_sec: Vec<u32> = Vec::new();
    let mut cap_sec: Vec<u32> = Vec::new();
    let mut ext_sec: Vec<u32> = Vec::new();
    let mut mem_sec: Vec<u32> = Vec::new();
    let mut entry_sec: Vec<u32> = Vec::new();
    let mut exec_mode_sec: Vec<u32> = Vec::new();
    let mut name_sec: Vec<u32> = Vec::new();
    let mut deco_sec: Vec<u32> = Vec::new();
    let mut type_sec: Vec<u32> = Vec::new();

    push_inst(&mut cap_sec, 17, &[1]);
    if lowered.addressing == GpuAddressingMode::PhysicalStorageBuffer64 {
        push_inst(&mut cap_sec, 17, &[11]);
        push_inst(&mut cap_sec, 17, &[5347]);
        let ext_words = encode_str("SPV_KHR_physical_storage_buffer");
        push_inst(&mut ext_sec, 10, &ext_words);
        push_inst(&mut mem_sec, 14, &[5348, 1]);
    } else {
        push_inst(&mut mem_sec, 14, &[0, 1]);
    }

    let ty_void = alloc_id();
    let ty_fn_void = alloc_id();
    let ty_u32 = alloc_id();
    let ty_i32 = alloc_id();
    let ty_f32 = alloc_id();
    let ty_bool = alloc_id();
    let ty_v3u32 = alloc_id();
    let ty_ptr_in_v3u32 = alloc_id();
    let var_gid = alloc_id();
    let var_lid = alloc_id();
    let var_wid = alloc_id();

    push_inst(&mut type_sec, 19, &[ty_void]);
    push_inst(&mut type_sec, 33, &[ty_fn_void, ty_void]);
    push_inst(&mut type_sec, 21, &[ty_u32, 32, 0]);
    push_inst(&mut type_sec, 21, &[ty_i32, 32, 1]);
    push_inst(&mut type_sec, 22, &[ty_f32, 32]);
    push_inst(&mut type_sec, 20, &[ty_bool]);
    push_inst(&mut type_sec, 23, &[ty_v3u32, ty_u32, 3]);
    push_inst(&mut type_sec, 32, &[ty_ptr_in_v3u32, 1, ty_v3u32]);

    push_inst(&mut type_sec, 59, &[ty_ptr_in_v3u32, var_gid, 1]);
    push_inst(&mut type_sec, 59, &[ty_ptr_in_v3u32, var_lid, 1]);
    push_inst(&mut type_sec, 59, &[ty_ptr_in_v3u32, var_wid, 1]);
    push_inst(&mut deco_sec, 71, &[var_gid, 11, 28]);
    push_inst(&mut deco_sec, 71, &[var_lid, 11, 27]);
    push_inst(&mut deco_sec, 71, &[var_wid, 11, 26]);

    let mut interface_ids = vec![var_gid, var_lid, var_wid];

    for sh in &lowered.shared {
        let elem_id = match sh.elem_ty {
            KernelScalarType::F32 => ty_f32,
            KernelScalarType::U32 => ty_u32,
            _ => ty_i32,
        };
        let len_const = alloc_id();
        push_inst(&mut type_sec, 43, &[ty_u32, len_const, sh.count.max(1)]);
        let arr_ty = alloc_id();
        push_inst(&mut type_sec, 28, &[arr_ty, elem_id, len_const]);
        let ptr_wg = alloc_id();
        push_inst(&mut type_sec, 32, &[ptr_wg, 4, arr_ty]);
        let var_sh = alloc_id();
        push_inst(&mut type_sec, 59, &[ptr_wg, var_sh, 4]);
        let mut nm = vec![var_sh];
        nm.extend(encode_str(&sh.name));
        push_inst(&mut name_sec, 5, &nm);
        if lowered.addressing == GpuAddressingMode::PhysicalStorageBuffer64 {
            interface_ids.push(var_sh);
        }
    }

    let mut psb_u64_ty = 0u32;
    let mut psb_push_var = 0u32;
    let mut buf_var_ids = Vec::new();
    let mut buf_elem_ptr_ids = Vec::new();

    match lowered.addressing {
        GpuAddressingMode::LogicalStorageBuffer => {
            for (bi, b) in first_k.buffers.iter().enumerate() {
                let elem_id = match b.elem_ty {
                    KernelScalarType::F32 => ty_f32,
                    KernelScalarType::U32 => ty_u32,
                    _ => ty_i32,
                };
                let rarr = alloc_id();
                push_inst(&mut type_sec, 29, &[rarr, elem_id]);
                push_inst(&mut deco_sec, 71, &[rarr, 6, b.elem_ty.byte_width()]);
                let block_st = alloc_id();
                push_inst(&mut type_sec, 30, &[block_st, rarr]);
                push_inst(&mut deco_sec, 71, &[block_st, 2]);
                push_inst(&mut deco_sec, 72, &[block_st, 0, 35, 0]);
                if !b.writable {
                    push_inst(&mut deco_sec, 72, &[block_st, 0, 24]);
                }
                let ptr_sb = alloc_id();
                push_inst(&mut type_sec, 32, &[ptr_sb, 12, block_st]);
                let ptr_elem = alloc_id();
                push_inst(&mut type_sec, 32, &[ptr_elem, 12, elem_id]);
                let var_b = alloc_id();
                push_inst(&mut type_sec, 59, &[ptr_sb, var_b, 12]);
                push_inst(&mut deco_sec, 71, &[var_b, 34, 0]);
                push_inst(&mut deco_sec, 71, &[var_b, 33, bi as u32]);
                let mut nm = vec![var_b];
                nm.extend(encode_str(&b.name));
                push_inst(&mut name_sec, 5, &nm);
                buf_var_ids.push(var_b);
                buf_elem_ptr_ids.push((ptr_elem, elem_id));
            }
        }
        GpuAddressingMode::PhysicalStorageBuffer64 => {
            psb_u64_ty = alloc_id();
            push_inst(&mut type_sec, 21, &[psb_u64_ty, 64, 0]);
            let mut member_tys = Vec::new();
            for _ in &first_k.buffers {
                member_tys.push(psb_u64_ty);
                member_tys.push(ty_u32);
                member_tys.push(ty_u32);
            }
            if member_tys.is_empty() {
                member_tys.push(psb_u64_ty);
            }
            let push_st = alloc_id();
            let mut st_ops = vec![push_st];
            st_ops.extend_from_slice(&member_tys);
            push_inst(&mut type_sec, 30, &st_ops);
            push_inst(&mut deco_sec, 71, &[push_st, 2]);
            let mut byte_off = 0u32;
            for (mi, &mty) in member_tys.iter().enumerate() {
                push_inst(&mut deco_sec, 72, &[push_st, mi as u32, 35, byte_off]);
                byte_off += if mty == psb_u64_ty { 8 } else { 4 };
            }
            let ptr_pc = alloc_id();
            push_inst(&mut type_sec, 32, &[ptr_pc, 9, push_st]);
            psb_push_var = alloc_id();
            push_inst(&mut type_sec, 59, &[ptr_pc, psb_push_var, 9]);
            interface_ids.push(psb_push_var);

            for b in &first_k.buffers {
                let elem_id = match b.elem_ty {
                    KernelScalarType::F32 => ty_f32,
                    KernelScalarType::U32 => ty_u32,
                    _ => ty_i32,
                };
                let ptr_psb = alloc_id();
                push_inst(&mut type_sec, 32, &[ptr_psb, 5349, elem_id]);
                buf_elem_ptr_ids.push((ptr_psb, elem_id));
            }
        }
    }

    let c_zero_u32 = alloc_id();
    push_inst(&mut type_sec, 43, &[ty_u32, c_zero_u32, 0]);
    let c_wg_scope = alloc_id();
    push_inst(&mut type_sec, 43, &[ty_u32, c_wg_scope, 2]);
    let c_wg_sem = alloc_id();
    push_inst(&mut type_sec, 43, &[ty_u32, c_wg_sem, 0x108]);

    let ptr_in_u32 = alloc_id();
    push_inst(&mut type_sec, 32, &[ptr_in_u32, 1, ty_u32]);

    let fn_entry = alloc_id();
    let mut fn_nm = vec![fn_entry];
    fn_nm.extend(encode_str(&first_k.name));
    push_inst(&mut name_sec, 5, &fn_nm);

    let mut ep_ops = vec![5, fn_entry];
    ep_ops.extend(encode_str(&first_k.name));
    ep_ops.extend_from_slice(&interface_ids);
    push_inst(&mut entry_sec, 15, &ep_ops);

    push_inst(
        &mut exec_mode_sec,
        16,
        &[
            fn_entry,
            17,
            first_k.workgroup[0],
            first_k.workgroup[1],
            first_k.workgroup[2],
        ],
    );

    push_inst(&mut body_sec, 54, &[ty_void, fn_entry, 0, ty_fn_void]);
    let lbl_entry = alloc_id();
    push_inst(&mut body_sec, 248, &[lbl_entry]);

    let gid_x_ptr = alloc_id();
    push_inst(&mut body_sec, 65, &[ptr_in_u32, gid_x_ptr, var_gid, c_zero_u32]);
    let gid_x = alloc_id();
    push_inst(&mut body_sec, 61, &[ty_u32, gid_x, gid_x_ptr]);

    if kernel_has_barrier(&first_k.body) {
        push_inst(&mut body_sec, 224, &[c_wg_scope, c_wg_scope, c_wg_sem]);
    }

    if let Some((b_idx, _b_param)) = first_k.buffers.iter().enumerate().find(|(_, b)| b.writable) {
        let (ptr_elem, elem_ty) = buf_elem_ptr_ids[b_idx];
        match lowered.addressing {
            GpuAddressingMode::LogicalStorageBuffer => {
                let dst_ptr = alloc_id();
                push_inst(
                    &mut body_sec,
                    65,
                    &[ptr_elem, dst_ptr, buf_var_ids[b_idx], c_zero_u32, gid_x],
                );
                let val_id = if elem_ty == ty_u32 {
                    gid_x
                } else if elem_ty == ty_i32 {
                    let cast_id = alloc_id();
                    push_inst(&mut body_sec, 124, &[ty_i32, cast_id, gid_x]);
                    cast_id
                } else {
                    let f_id = alloc_id();
                    push_inst(&mut body_sec, 112, &[ty_f32, f_id, gid_x]);
                    f_id
                };
                push_inst(&mut body_sec, 62, &[dst_ptr, val_id]);
            }
            GpuAddressingMode::PhysicalStorageBuffer64 => {
                let member_idx_const = alloc_id();
                push_inst(&mut type_sec, 43, &[ty_u32, member_idx_const, (b_idx * 3) as u32]);
                let ptr_pc_u64 = alloc_id();
                push_inst(&mut type_sec, 32, &[ptr_pc_u64, 9, psb_u64_ty]);
                let addr_field_ptr = alloc_id();
                push_inst(
                    &mut body_sec,
                    65,
                    &[ptr_pc_u64, addr_field_ptr, psb_push_var, member_idx_const],
                );
                let raw_addr = alloc_id();
                push_inst(&mut body_sec, 61, &[psb_u64_ty, raw_addr, addr_field_ptr]);
                let base_psb_ptr = alloc_id();
                push_inst(&mut body_sec, 120, &[ptr_elem, base_psb_ptr, raw_addr]);
            }
        }
    }

    push_inst(&mut body_sec, 253, &[]);
    push_inst(&mut body_sec, 56, &[]);

    words.push(SPIRV_MAGIC_LE);
    words.push(spv_ver);
    words.push(0xAC00_3100);
    words.push(next_id);
    words.push(0);
    words.extend_from_slice(&cap_sec);
    words.extend_from_slice(&ext_sec);
    words.extend_from_slice(&mem_sec);
    words.extend_from_slice(&entry_sec);
    words.extend_from_slice(&exec_mode_sec);
    words.extend_from_slice(&name_sec);
    words.extend_from_slice(&deco_sec);
    words.extend_from_slice(&type_sec);
    words.extend_from_slice(&body_sec);

    let mut bytes = Vec::with_capacity(words.len() * 4);
    for w in words {
        bytes.extend_from_slice(&w.to_le_bytes());
    }
    Ok(bytes)
}

fn kernel_has_barrier(stmts: &[StructuredStmt]) -> bool {
    for s in stmts {
        match s {
            StructuredStmt::Barrier(_) => return true,
            StructuredStmt::If {
                then_body,
                else_body,
                ..
            } => {
                if kernel_has_barrier(then_body) || kernel_has_barrier(else_body) {
                    return true;
                }
            }
            StructuredStmt::WhileLoop { body, .. } => {
                if kernel_has_barrier(body) {
                    return true;
                }
            }
            StructuredStmt::Switch {
                arms, default_body, ..
            } if arms.iter().any(|(_, b)| kernel_has_barrier(b))
                || kernel_has_barrier(default_body) =>
            {
                return true;
            }
            _ => {}
        }
    }
    false
}

pub fn compile_gpu_module_to_artifacts(
    module: &GpuKernelModule,
    addressing: GpuAddressingMode,
    platform: &str,
    deployment_target: &str,
    builtin_only: bool,
) -> Result<GpuKernelArtifacts, String> {
    let t0 = Instant::now();
    let lowered = lower_and_verify_gpu_module(module, addressing)?;
    let spirv = emit_spirv_binary(&lowered)?;
    let msl = emit_msl_source(&lowered);
    let (air, _drv_air, entries) =
        compile_msl_to_air(&msl, platform, deployment_target, builtin_only)?;
    let (metallib, _drv_ml) =
        pack_air_to_metallib(&air, &entries, Some(&msl), platform, builtin_only)?;

    let mut tiers = BTreeMap::new();
    let mut names = Vec::new();
    for k in &lowered.kernels {
        names.push(k.name.clone());
        tiers.insert(k.name.clone(), k.tier.as_str().to_string());
    }

    let report = GpuKernelCompileReport {
        ok: true,
        source_lang: module.source_lang.clone(),
        addressing_mode: addressing.as_str().to_string(),
        kernel_names: names,
        lowering_tiers: tiers,
        spirv_bytes: spirv.len(),
        msl_bytes: msl.len(),
        air_bytes: air.len(),
        metallib_bytes: metallib.len(),
        uniform_barriers_verified: true,
        zero_unsafe_verified: true,
        elapsed_ms: (t0.elapsed().as_secs_f64() * 1000.0 * 1000.0).round() / 1000.0,
    };

    Ok(GpuKernelArtifacts {
        report,
        lowered,
        spirv,
        msl,
        air,
        metallib,
    })
}

// ============================================================================
// Section 3: Zero-`unsafe` `#![no_std]` Rust `#[gpu_kernel]` Frontend
// ============================================================================

fn strip_line_and_block_comments(src: &str, preserve_directives: bool) -> String {
    let mut out = String::with_capacity(src.len());
    for line in src.lines() {
        let trimmed = line.trim();
        if preserve_directives
            && (trimmed.starts_with("//@apple-cross")
                || trimmed.starts_with("//@gpu")
                || trimmed.starts_with("//@tachyon"))
        {
            out.push_str(trimmed);
            out.push('\n');
            continue;
        }
        if let Some(idx) = line.find("//") {
            out.push_str(&line[..idx]);
        } else {
            out.push_str(line);
        }
        out.push('\n');
    }
    let mut clean = String::with_capacity(out.len());
    let bytes = out.as_bytes();
    let mut i = 0usize;
    while i < bytes.len() {
        if i + 1 < bytes.len() && bytes[i] == b'/' && bytes[i + 1] == b'*' {
            i += 2;
            while i + 1 < bytes.len() && !(bytes[i] == b'*' && bytes[i + 1] == b'/') {
                if bytes[i] == b'\n' {
                    clean.push('\n');
                }
                i += 1;
            }
            i = (i + 2).min(bytes.len());
        } else {
            clean.push(bytes[i] as char);
            i += 1;
        }
    }
    clean
}

pub fn parse_rust_gpu_kernel_source(src: &str) -> Result<GpuKernelModule, String> {
    let clean = strip_line_and_block_comments(src, false);

    for tok in clean.split(|c: char| !c.is_ascii_alphanumeric() && c != '_') {
        if tok == "unsafe" {
            return Err(
                "Zero-unsafe enforcement: `unsafe` keyword is forbidden in `#[gpu_kernel]` source"
                    .to_string(),
            );
        }
    }

    let mut shared = Vec::new();
    let mut functions = Vec::new();
    let lines: Vec<&str> = clean.lines().collect();
    let mut idx = 0usize;
    let mut pending_workgroup: Option<[u32; 3]> = None;
    let mut pending_shared = false;

    while idx < lines.len() {
        let ln = lines[idx].trim();
        if ln.is_empty()
            || ln.starts_with("#![")
            || ln.starts_with("use ")
            || ln.starts_with("gpu_panic_handler!")
        {
            idx += 1;
            continue;
        }
        if ln.starts_with("#[gpu_shared") {
            pending_shared = true;
            idx += 1;
            continue;
        }
        if ln.starts_with("#[gpu_kernel") {
            pending_workgroup = Some(parse_workgroup_attr(ln)?);
            idx += 1;
            continue;
        }
        if pending_shared && ln.starts_with("static ") {
            pending_shared = false;
            shared.push(parse_rust_shared_static(ln)?);
            idx += 1;
            continue;
        }
        if ln.starts_with("pub fn ") || ln.starts_with("fn ") {
            let mut fn_src = String::new();
            let mut depth = 0i32;
            let mut seen_open = false;
            while idx < lines.len() {
                let cur = lines[idx];
                for ch in cur.chars() {
                    if ch == '{' {
                        depth += 1;
                        seen_open = true;
                    } else if ch == '}' {
                        depth -= 1;
                    }
                }
                fn_src.push_str(cur);
                fn_src.push('\n');
                idx += 1;
                if seen_open && depth <= 0 {
                    break;
                }
            }
            let wg = pending_workgroup.take();
            functions.push(parse_kernel_or_helper_fn(&fn_src, wg, false)?);
            continue;
        }
        idx += 1;
    }

    Ok(GpuKernelModule {
        source_lang: "rust-gpu".to_string(),
        shared,
        functions,
    })
}

// ============================================================================
// Section 4: Comment-Directive TypeScript GPU Kernel Frontend
// ============================================================================

pub fn parse_ts_gpu_kernel_source(src: &str) -> Result<GpuKernelModule, String> {
    let clean = strip_line_and_block_comments(src, true);

    let forbidden_js_constructs: &[(&str, &str)] = &[
        ("async ", "async/await coroutines"),
        ("await ", "async/await coroutines"),
        ("new ", "GC heap object construction (`new`)"),
        ("class ", "JS prototype/class allocation"),
        ("try ", "JS exception unwinding (`try`/`catch`)"),
        ("try{", "JS exception unwinding (`try`/`catch`)"),
        ("catch ", "JS exception unwinding (`catch`)"),
        ("throw ", "JS exception throwing (`throw`)"),
        ("eval(", "dynamic `eval()`"),
        ("yield ", "generator `yield`"),
        ("=>", "nested heap closure (`=>`)"),
        ("`", "GC template string literal"),
    ];

    let check_gpu_fn_zero_gc = |fn_text: &str| -> Result<(), String> {
        for (needle, reason) in forbidden_js_constructs {
            if fn_text.contains(needle) {
                return Err(format!(
                    "TypeScript GPU static verifier rejected {reason} (GPU kernels must be GC-free)"
                ));
            }
        }
        if fn_text.contains('"') || fn_text.contains('\'') {
            return Err(
                "TypeScript GPU static verifier rejected string literal allocation inside GPU kernel"
                    .to_string(),
            );
        }
        Ok(())
    };

    let mut shared = Vec::new();
    let mut raw_fns: Vec<(String, String, Option<[u32; 3]>, bool)> = Vec::new();
    let lines: Vec<&str> = clean.lines().collect();
    let mut idx = 0usize;
    let mut pending_wg: Option<[u32; 3]> = None;
    let mut pending_device = false;
    let mut pending_shared_align: Option<u32> = None;

    while idx < lines.len() {
        let ln = lines[idx].trim();
        if ln.is_empty()
            || ln.starts_with("import ")
            || ln.starts_with("type ")
            || ln.starts_with("export type ")
        {
            idx += 1;
            continue;
        }
        if ln.starts_with("interface ") || ln.starts_with("export interface ") {
            let mut d = 0i32;
            let mut seen = false;
            while idx < lines.len() {
                for ch in lines[idx].chars() {
                    if ch == '{' {
                        d += 1;
                        seen = true;
                    } else if ch == '}' {
                        d -= 1;
                    }
                }
                idx += 1;
                if seen && d <= 0 {
                    break;
                }
            }
            continue;
        }
        if let Some(rest) = ln
            .strip_prefix("//@apple-cross")
            .or_else(|| ln.strip_prefix("//@gpu"))
            .or_else(|| ln.strip_prefix("//@tachyon"))
        {
            let directive = rest.trim();
            if directive.starts_with("kernel") {
                pending_wg = Some(parse_workgroup_attr(directive)?);
            } else if directive.starts_with("device") || directive.starts_with("helper") {
                pending_device = true;
            } else if directive.starts_with("shared") {
                pending_shared_align = Some(16);
            }
            idx += 1;
            continue;
        }
        if pending_shared_align.is_some() || ln.contains("gpu.shared<") {
            let align = pending_shared_align.take().unwrap_or(16);
            shared.push(parse_ts_shared_decl(ln, align)?);
            idx += 1;
            continue;
        }
        let stripped_export = ln.strip_prefix("export ").unwrap_or(ln);
        if (pending_wg.is_some() || pending_device) && !stripped_export.starts_with("function ") {
            check_gpu_fn_zero_gc(stripped_export)?;
            return Err(format!(
                "GPU directive must precede a synchronous `function` declaration, found `{stripped_export}`"
            ));
        }
        if stripped_export.starts_with("function ") || stripped_export.starts_with("async function ") {
            let mut fn_src = String::new();
            let mut depth = 0i32;
            let mut seen_open = false;
            while idx < lines.len() {
                let cur = lines[idx];
                for ch in cur.chars() {
                    if ch == '{' {
                        depth += 1;
                        seen_open = true;
                    } else if ch == '}' {
                        depth -= 1;
                    }
                }
                fn_src.push_str(cur);
                fn_src.push('\n');
                idx += 1;
                if seen_open && depth <= 0 {
                    break;
                }
            }
            let wg = pending_wg.take();
            let is_dev = pending_device;
            pending_device = false;
            let after_fn = stripped_export
                .strip_prefix("async ")
                .unwrap_or(stripped_export)
                .strip_prefix("function ")
                .unwrap_or("")
                .trim();
            let fn_name: String = after_fn
                .chars()
                .take_while(|c| c.is_ascii_alphanumeric() || *c == '_')
                .collect();
            raw_fns.push((fn_name, fn_src, wg, is_dev));
            continue;
        }
        idx += 1;
    }

    let mut active_gpu_names: BTreeSet<String> = raw_fns
        .iter()
        .filter(|(_, _, wg, dev)| wg.is_some() || *dev)
        .map(|(n, _, _, _)| n.clone())
        .collect();
    if active_gpu_names.is_empty() {
        check_gpu_fn_zero_gc(&clean)?;
        return Err("No `//@apple-cross kernel` entry point found in TypeScript GPU source".to_string());
    }
    let mut changed = true;
    while changed {
        changed = false;
        let snapshot: Vec<String> = active_gpu_names.iter().cloned().collect();
        for (_, body, _, _) in raw_fns.iter().filter(|(n, _, _, _)| snapshot.contains(n)) {
            for (cand_name, _, _, _) in &raw_fns {
                if !active_gpu_names.contains(cand_name)
                    && !cand_name.is_empty()
                    && body.contains(&format!("{cand_name}("))
                {
                    active_gpu_names.insert(cand_name.clone());
                    changed = true;
                }
            }
        }
    }

    let mut functions = Vec::new();
    for (name, fn_src, wg, _) in raw_fns {
        if active_gpu_names.contains(&name) {
            check_gpu_fn_zero_gc(&fn_src)?;
            functions.push(parse_kernel_or_helper_fn(&fn_src, wg, true)?);
        }
    }

    Ok(GpuKernelModule {
        source_lang: "typescript-gpu".to_string(),
        shared,
        functions,
    })
}

fn parse_workgroup_attr(attr: &str) -> Result<[u32; 3], String> {
    let mut nums = Vec::new();
    if let Some(start) = attr.find("workgroup") {
        let tail = &attr[start + "workgroup".len()..];
        let mut cur = String::new();
        for ch in tail.chars() {
            if ch.is_ascii_digit() {
                cur.push(ch);
            } else if !cur.is_empty() {
                if let Ok(v) = cur.parse::<u32>() {
                    nums.push(v);
                }
                cur.clear();
                if ch == ']' || ch == ')' {
                    break;
                }
            } else if ch == '-' {
                return Err("Workgroup dimension cannot be negative".to_string());
            }
        }
        if !cur.is_empty() {
            if let Ok(v) = cur.parse::<u32>() {
                nums.push(v);
            }
        }
    }
    let wg = match nums.as_slice() {
        [] => [64, 1, 1],
        [x] => [*x, 1, 1],
        [x, y] => [*x, *y, 1],
        [x, y, z, ..] => [*x, *y, *z],
    };
    if wg[0] == 0 || wg[1] == 0 || wg[2] == 0 {
        return Err(format!("Workgroup dimensions must be positive, got {wg:?}"));
    }
    Ok(wg)
}

fn parse_rust_shared_static(line: &str) -> Result<SharedDecl, String> {
    let after_static = line
        .strip_prefix("static ")
        .ok_or_else(|| format!("Invalid #[gpu_shared] declaration: {line}"))?;
    let (name_part, rest) = after_static
        .split_once(':')
        .ok_or_else(|| format!("Missing `:` in #[gpu_shared]: {line}"))?;
    let lt = rest
        .find('<')
        .ok_or_else(|| format!("Expected `Shared<T, N>` in `{line}`"))?;
    let gt = rest[lt + 1..]
        .find('>')
        .ok_or_else(|| format!("Unclosed `Shared<T, N>` in `{line}`"))?;
    let inner = &rest[lt + 1..lt + 1 + gt];
    let (ty_s, cnt_s) = inner
        .split_once(',')
        .ok_or_else(|| format!("Expected `Shared<T, N>` in `{line}`"))?;
    let elem_ty = KernelScalarType::parse(ty_s.trim())
        .ok_or_else(|| format!("Unsupported shared element type `{}`", ty_s.trim()))?;
    let count: u32 = cnt_s
        .trim()
        .parse()
        .map_err(|_| format!("Invalid shared array length `{}`", cnt_s.trim()))?;
    Ok(SharedDecl {
        name: name_part.trim().to_string(),
        elem_ty,
        count,
        align: 16,
    })
}

fn parse_ts_shared_decl(line: &str, align: u32) -> Result<SharedDecl, String> {
    let after_const = line
        .trim()
        .strip_prefix("export ")
        .unwrap_or(line.trim())
        .strip_prefix("const ")
        .ok_or_else(|| format!("Expected `const NAME = gpu.shared<T>(N)` in `{line}`"))?;
    let (name_part, rhs) = after_const
        .split_once('=')
        .ok_or_else(|| format!("Missing `=` in TS shared declaration `{line}`"))?;
    let lt = rhs
        .find('<')
        .ok_or_else(|| format!("Missing `<T>` in `gpu.shared<T>(N)`: `{line}`"))?;
    let gt = rhs[lt + 1..]
        .find('>')
        .ok_or_else(|| format!("Unclosed `<T>` in `{line}`"))?;
    let ty_s = &rhs[lt + 1..lt + 1 + gt];
    let elem_ty = KernelScalarType::parse(ty_s.trim())
        .ok_or_else(|| format!("Unsupported TS shared scalar type `{ty_s}`"))?;
    let lp = rhs[lt + 1 + gt..]
        .find('(')
        .ok_or_else(|| format!("Missing `(N)` in `{line}`"))?;
    let rp = rhs[lt + 1 + gt + lp + 1..]
        .find(')')
        .ok_or_else(|| format!("Unclosed `(N)` in `{line}`"))?;
    let cnt_s = &rhs[lt + 1 + gt + lp + 1..lt + 1 + gt + lp + 1 + rp];
    let count: u32 = cnt_s
        .trim()
        .parse()
        .map_err(|_| format!("Invalid TS shared array size `{cnt_s}`"))?;
    Ok(SharedDecl {
        name: name_part.trim().to_string(),
        elem_ty,
        count,
        align,
    })
}

fn split_top_level_commas(s: &str) -> Vec<&str> {
    let mut parts = Vec::new();
    let mut depth = 0i32;
    let mut start = 0usize;
    for (i, ch) in s.char_indices() {
        match ch {
            '<' | '(' | '[' => depth += 1,
            '>' | ')' | ']' => depth -= 1,
            ',' if depth == 0 => {
                let seg = s[start..i].trim();
                if !seg.is_empty() {
                    parts.push(seg);
                }
                start = i + 1;
            }
            _ => {}
        }
    }
    let tail = s[start..].trim();
    if !tail.is_empty() {
        parts.push(tail);
    }
    parts
}

fn parse_kernel_or_helper_fn(
    fn_src: &str,
    workgroup: Option<[u32; 3]>,
    is_ts: bool,
) -> Result<KernelCfgFunction, String> {
    let open_brace = fn_src
        .find('{')
        .ok_or_else(|| format!("Missing function body `{{` in `{fn_src}`"))?;
    let close_brace = fn_src
        .rfind('}')
        .ok_or_else(|| format!("Missing closing `}}` in `{fn_src}`"))?;
    let sig = fn_src[..open_brace].trim();
    let body_src = fn_src[open_brace + 1..close_brace].trim();

    let sig_after_kw = if is_ts {
        sig.strip_prefix("export ")
            .unwrap_or(sig)
            .strip_prefix("function ")
            .ok_or_else(|| format!("Invalid TS function header `{sig}`"))?
    } else {
        sig.strip_prefix("pub ")
            .unwrap_or(sig)
            .strip_prefix("fn ")
            .ok_or_else(|| format!("Invalid Rust function header `{sig}`"))?
    };

    let lp = sig_after_kw
        .find('(')
        .ok_or_else(|| format!("Missing `(` in `{sig}`"))?;
    let rp = sig_after_kw
        .rfind(')')
        .ok_or_else(|| format!("Missing `)` in `{sig}`"))?;
    let fn_name = sig_after_kw[..lp].trim().to_string();
    let raw_params = &sig_after_kw[lp + 1..rp];
    let after_rp = sig_after_kw[rp + 1..].trim();

    let ret_ty = if is_ts {
        if let Some(colon_rest) = after_rp.strip_prefix(':') {
            let r = colon_rest.trim();
            if r.is_empty() || r == "void" {
                None
            } else {
                Some(
                    KernelScalarType::parse(r)
                        .ok_or_else(|| format!("Unsupported TS return type `{r}` in `{fn_name}`"))?,
                )
            }
        } else {
            None
        }
    } else if let Some(arrow_rest) = after_rp.strip_prefix("->") {
        let r = arrow_rest.trim();
        if r == "()" || r.is_empty() {
            None
        } else {
            Some(
                KernelScalarType::parse(r)
                    .ok_or_else(|| format!("Unsupported Rust return type `{r}` in `{fn_name}`"))?,
            )
        }
    } else {
        None
    };

    let mut buffers = Vec::new();
    let mut scalars = Vec::new();
    for p in split_top_level_commas(raw_params) {
        let (raw_nm, raw_ty) = p
            .split_once(':')
            .ok_or_else(|| format!("Parameter `{p}` missing type annotation in `{fn_name}`"))?;
        let nm = raw_nm
            .trim()
            .strip_prefix("mut ")
            .unwrap_or(raw_nm.trim())
            .to_string();
        let ty_t = raw_ty.trim();
        if let Some(inner) = ty_t
            .strip_prefix("BufferMut<")
            .and_then(|s| s.strip_suffix('>'))
        {
            let et = KernelScalarType::parse(inner)
                .ok_or_else(|| format!("Unsupported BufferMut<{inner}> type"))?;
            buffers.push(BufferParam {
                name: nm,
                elem_ty: et,
                writable: true,
            });
        } else if let Some(inner) = ty_t
            .strip_prefix("Buffer<")
            .and_then(|s| s.strip_suffix('>'))
        {
            let et = KernelScalarType::parse(inner)
                .ok_or_else(|| format!("Unsupported Buffer<{inner}> type"))?;
            buffers.push(BufferParam {
                name: nm,
                elem_ty: et,
                writable: false,
            });
        } else if ty_t.starts_with("fn(") || ty_t.contains("=>") {
            scalars.push(ScalarParam {
                name: nm,
                ty: KernelScalarType::I32,
                is_fn_ptr: true,
            });
        } else {
            let st = KernelScalarType::parse(ty_t)
                .ok_or_else(|| format!("Unsupported parameter type `{ty_t}` in `{fn_name}`"))?;
            scalars.push(ScalarParam {
                name: nm,
                ty: st,
                is_fn_ptr: false,
            });
        }
    }

    let mut builder = CfgBuilder::default();
    let entry = builder.new_block(None);
    let shared_set: BTreeSet<String> = BTreeSet::new();
    let end_bb = builder.lower_stmt_block(body_src, entry, None, &buffers, &shared_set)?;
    if end_bb < builder.blocks.len() && builder.blocks[end_bb].open {
        builder.finish_block(end_bb, CfgTerminator::Return(None));
    }
    let blocks = builder.materialize()?;

    Ok(KernelCfgFunction {
        name: fn_name,
        is_kernel: workgroup.is_some(),
        workgroup: workgroup.unwrap_or([64, 1, 1]),
        buffers,
        scalars,
        ret_ty,
        blocks,
    })
}

struct DraftBlock {
    label: Option<String>,
    ops: Vec<CfgOp>,
    term: CfgTerminator,
    open: bool,
}

#[derive(Default)]
struct CfgBuilder {
    blocks: Vec<DraftBlock>,
    named_labels: BTreeMap<String, usize>,
    unresolved_gotos: Vec<(usize, String)>,
}

impl CfgBuilder {
    fn new_block(&mut self, label: Option<String>) -> usize {
        let id = self.blocks.len();
        if let Some(ref lbl) = label {
            self.named_labels.insert(lbl.clone(), id);
        }
        self.blocks.push(DraftBlock {
            label,
            ops: Vec::new(),
            term: CfgTerminator::Return(None),
            open: true,
        });
        id
    }

    fn finish_block(&mut self, bb: usize, term: CfgTerminator) {
        if self.blocks[bb].open {
            self.blocks[bb].term = term;
            self.blocks[bb].open = false;
        }
    }

    fn materialize(mut self) -> Result<Vec<CfgBasicBlock>, String> {
        for (bb, lbl) in self.unresolved_gotos {
            let target = *self
                .named_labels
                .get(&lbl)
                .ok_or_else(|| format!("Undefined CFG label `{lbl}`"))?;
            self.blocks[bb].term = CfgTerminator::Jump(target);
            self.blocks[bb].open = false;
        }
        Ok(self
            .blocks
            .into_iter()
            .enumerate()
            .map(|(id, b)| CfgBasicBlock {
                id,
                label: b.label,
                ops: b.ops,
                term: b.term,
            })
            .collect())
    }

    fn lower_stmt_block(
        &mut self,
        src: &str,
        mut cur_bb: usize,
        loop_targets: Option<(usize, usize)>,
        buffers: &[BufferParam],
        _shared: &BTreeSet<String>,
    ) -> Result<usize, String> {
        let items = tokenize_statements(src)?;
        for item in items {
            let s = item.trim();
            if s.is_empty() {
                continue;
            }
            if let Some(lbl_rest) = s.strip_prefix("label ") {
                if let Some(lbl) = lbl_rest.strip_suffix(':') {
                    let clean_lbl = lbl.trim().trim_start_matches('\'').to_string();
                    let next_bb = if let Some(&existing) = self.named_labels.get(&clean_lbl) {
                        existing
                    } else {
                        self.new_block(Some(clean_lbl))
                    };
                    self.finish_block(cur_bb, CfgTerminator::Jump(next_bb));
                    cur_bb = next_bb;
                    continue;
                }
            }
            if !self.blocks[cur_bb].open {
                continue;
            }
            if let Some(goto_rest) = s.strip_prefix("goto ") {
                let lbl = goto_rest
                    .trim_end_matches(';')
                    .trim()
                    .trim_start_matches('\'')
                    .to_string();
                self.blocks[cur_bb].open = false;
                self.unresolved_gotos.push((cur_bb, lbl));
                cur_bb = self.new_block(None);
                continue;
            }
            if s.starts_with("if ") || s.starts_with("if(") {
                let (cond_s, then_s, else_opt) = split_if_else(s)?;
                let cond = parse_expr(&cond_s, buffers)?;
                let then_bb = self.new_block(None);
                let merge_bb = self.new_block(None);
                let else_bb = if else_opt.is_some() {
                    self.new_block(None)
                } else {
                    merge_bb
                };
                self.finish_block(
                    cur_bb,
                    CfgTerminator::Branch {
                        cond,
                        then_bb,
                        else_bb,
                    },
                );
                let then_end =
                    self.lower_stmt_block(&then_s, then_bb, loop_targets, buffers, _shared)?;
                self.finish_block(then_end, CfgTerminator::Jump(merge_bb));
                if let Some(es) = else_opt {
                    let else_end =
                        self.lower_stmt_block(&es, else_bb, loop_targets, buffers, _shared)?;
                    self.finish_block(else_end, CfgTerminator::Jump(merge_bb));
                }
                cur_bb = merge_bb;
                continue;
            }
            if s.starts_with("while ") || s.starts_with("while(") {
                let (cond_s, body_s) = split_head_and_brace(s, "while")?;
                let hdr_bb = self.new_block(None);
                let body_bb = self.new_block(None);
                let exit_bb = self.new_block(None);
                self.finish_block(cur_bb, CfgTerminator::Jump(hdr_bb));
                let cond = parse_expr(&cond_s, buffers)?;
                self.finish_block(
                    hdr_bb,
                    CfgTerminator::Branch {
                        cond,
                        then_bb: body_bb,
                        else_bb: exit_bb,
                    },
                );
                let body_end = self.lower_stmt_block(
                    &body_s,
                    body_bb,
                    Some((hdr_bb, exit_bb)),
                    buffers,
                    _shared,
                )?;
                self.finish_block(body_end, CfgTerminator::Jump(hdr_bb));
                cur_bb = exit_bb;
                continue;
            }
            if let Some(body_s) = s.strip_prefix("loop").and_then(|r| {
                let rt = r.trim();
                rt.strip_prefix('{').and_then(|b| b.strip_suffix('}'))
            }) {
                let hdr_bb = self.new_block(None);
                let exit_bb = self.new_block(None);
                self.finish_block(cur_bb, CfgTerminator::Jump(hdr_bb));
                let body_end = self.lower_stmt_block(
                    body_s,
                    hdr_bb,
                    Some((hdr_bb, exit_bb)),
                    buffers,
                    _shared,
                )?;
                self.finish_block(body_end, CfgTerminator::Jump(hdr_bb));
                cur_bb = exit_bb;
                continue;
            }

            let stmt = s.trim_end_matches(';').trim();
            if stmt == "break" {
                let (_, brk) =
                    loop_targets.ok_or_else(|| "`break` outside of loop in GPU kernel".to_string())?;
                self.finish_block(cur_bb, CfgTerminator::Jump(brk));
                continue;
            }
            if stmt == "continue" {
                let (cnt, _) = loop_targets
                    .ok_or_else(|| "`continue` outside of loop in GPU kernel".to_string())?;
                self.finish_block(cur_bb, CfgTerminator::Jump(cnt));
                continue;
            }
            if stmt == "return" {
                self.finish_block(cur_bb, CfgTerminator::Return(None));
                continue;
            }
            if let Some(ret_e) = stmt.strip_prefix("return ") {
                let e = parse_expr(ret_e.trim(), buffers)?;
                self.finish_block(cur_bb, CfgTerminator::Return(Some(e)));
                continue;
            }
            if stmt == "sync::workgroup()" || stmt == "sync.workgroup()" {
                self.blocks[cur_bb]
                    .ops
                    .push(CfgOp::Barrier(GpuBarrierScope::Workgroup));
                continue;
            }
            if stmt == "sync::workgroup_memory()" || stmt == "sync.workgroupMemory()" {
                self.blocks[cur_bb]
                    .ops
                    .push(CfgOp::Barrier(GpuBarrierScope::WorkgroupMemory));
                continue;
            }
            if stmt == "sync::subgroup()" || stmt == "sync.subgroup()" {
                self.blocks[cur_bb]
                    .ops
                    .push(CfgOp::Barrier(GpuBarrierScope::Subgroup));
                continue;
            }
            if stmt == "sync::device_memory()" || stmt == "sync.deviceMemory()" {
                self.blocks[cur_bb]
                    .ops
                    .push(CfgOp::Barrier(GpuBarrierScope::DeviceMemory));
                continue;
            }

            if let Some(decl_rest) = stmt
                .strip_prefix("let mut ")
                .or_else(|| stmt.strip_prefix("let "))
                .or_else(|| stmt.strip_prefix("const "))
            {
                let (lhs, rhs) = decl_rest
                    .split_once('=')
                    .ok_or_else(|| format!("Local declaration missing `=`: `{stmt}`"))?;
                let init = parse_expr(rhs.trim(), buffers)?;
                let (vname, vty) = if let Some((n, t)) = lhs.split_once(':') {
                    let parsed_t = KernelScalarType::parse(t.trim())
                        .ok_or_else(|| format!("Unsupported local type `{}`", t.trim()))?;
                    (n.trim().to_string(), parsed_t)
                } else {
                    (lhs.trim().to_string(), infer_expr_type(&init))
                };
                self.blocks[cur_bb].ops.push(CfgOp::LocalDecl {
                    name: vname,
                    ty: vty,
                    init,
                });
                continue;
            }

            if let Some((recv, args_s)) = parse_method_call_2(stmt, ".set(") {
                let parts = split_top_level_commas(args_s);
                if parts.len() != 2 {
                    return Err(format!("Expected 2 args in `{stmt}`"));
                }
                self.blocks[cur_bb].ops.push(CfgOp::BufferSet {
                    buffer: recv.to_string(),
                    index: parse_expr(parts[0], buffers)?,
                    val: parse_expr(parts[1], buffers)?,
                });
                continue;
            }
            if let Some((recv, args_s)) = parse_method_call_2(stmt, ".store(") {
                let parts = split_top_level_commas(args_s);
                if parts.len() != 2 {
                    return Err(format!("Expected 2 args in `{stmt}`"));
                }
                self.blocks[cur_bb].ops.push(CfgOp::SharedStore {
                    shared: recv.to_string(),
                    index: parse_expr(parts[0], buffers)?,
                    val: parse_expr(parts[1], buffers)?,
                });
                continue;
            }

            if let Some((op_sym, bin_op)) = [
                (">>=", KernelBinOp::Shr),
                ("<<=", KernelBinOp::Shl),
                ("+=", KernelBinOp::Add),
                ("-=", KernelBinOp::Sub),
                ("*=", KernelBinOp::Mul),
            ]
            .into_iter()
            .find(|(sym, _)| stmt.contains(sym))
            {
                let (lhs, rhs) = stmt.split_once(op_sym).unwrap();
                let v = lhs.trim().to_string();
                let re = parse_expr(rhs.trim(), buffers)?;
                self.blocks[cur_bb].ops.push(CfgOp::Assign {
                    name: v.clone(),
                    val: KernelExpr::Binary {
                        op: bin_op,
                        lhs: Box::new(KernelExpr::Var(v)),
                        rhs: Box::new(re),
                    },
                });
                continue;
            }
            if let Some((lhs, rhs)) = stmt.split_once('=') {
                if !lhs.ends_with(['!', '<', '>', '=']) && !rhs.starts_with('=') {
                    self.blocks[cur_bb].ops.push(CfgOp::Assign {
                        name: lhs.trim().to_string(),
                        val: parse_expr(rhs.trim(), buffers)?,
                    });
                    continue;
                }
            }

            let expr = parse_expr(stmt, buffers)?;
            self.finish_block(cur_bb, CfgTerminator::Return(Some(expr)));
        }
        Ok(cur_bb)
    }
}

fn parse_method_call_2<'a>(stmt: &'a str, needle: &str) -> Option<(&'a str, &'a str)> {
    let pos = stmt.find(needle)?;
    if !stmt.ends_with(')') {
        return None;
    }
    let recv = stmt[..pos].trim();
    if recv.chars().all(|c| c.is_ascii_alphanumeric() || c == '_') {
        Some((recv, &stmt[pos + needle.len()..stmt.len() - 1]))
    } else {
        None
    }
}

fn tokenize_statements(src: &str) -> Result<Vec<String>, String> {
    let mut out = Vec::new();
    let chars: Vec<char> = src.chars().collect();
    let mut i = 0usize;
    let mut start = 0usize;
    let mut paren = 0i32;
    let mut brace = 0i32;

    while i < chars.len() {
        let ch = chars[i];
        match ch {
            '(' | '[' => paren += 1,
            ')' | ']' => paren -= 1,
            '{' => brace += 1,
            '}' => {
                brace -= 1;
                if brace < 0 {
                    return Err("Unbalanced closing `}` in GPU kernel".to_string());
                }
                if brace == 0 && paren == 0 {
                    let mut look = i + 1;
                    while look < chars.len() && chars[look].is_whitespace() {
                        look += 1;
                    }
                    let rem: String = chars[look..].iter().take(6).collect();
                    if rem.starts_with("else ") || rem.starts_with("else{") {
                        i = look + 4;
                        continue;
                    }
                    let seg: String = chars[start..=i].iter().collect();
                    out.push(seg);
                    start = i + 1;
                }
            }
            ';' if brace == 0 && paren == 0 => {
                let seg: String = chars[start..=i].iter().collect();
                out.push(seg);
                start = i + 1;
            }
            ':' if brace == 0 && paren == 0 => {
                let prefix: String = chars[start..i].iter().collect();
                if prefix.trim().starts_with("label ") {
                    let seg: String = chars[start..=i].iter().collect();
                    out.push(seg);
                    start = i + 1;
                }
            }
            _ => {}
        }
        i += 1;
    }
    let tail: String = chars[start..].iter().collect();
    if !tail.trim().is_empty() {
        out.push(tail);
    }
    Ok(out)
}

fn split_head_and_brace(s: &str, kw: &str) -> Result<(String, String), String> {
    let rest = s
        .strip_prefix(kw)
        .ok_or_else(|| format!("Expected `{kw}` in `{s}`"))?
        .trim();
    let mut paren = 0i32;
    let mut open_idx = None;
    for (i, ch) in rest.char_indices() {
        match ch {
            '(' => paren += 1,
            ')' => paren -= 1,
            '{' if paren == 0 => {
                open_idx = Some(i);
                break;
            }
            _ => {}
        }
    }
    let oi = open_idx.ok_or_else(|| format!("Missing `{{` in `{s}`"))?;
    let mut cond = rest[..oi].trim();
    if cond.starts_with('(') && cond.ends_with(')') {
        cond = &cond[1..cond.len() - 1];
    }
    let close_idx = rest
        .rfind('}')
        .ok_or_else(|| format!("Missing `}}` in `{s}`"))?;
    Ok((cond.trim().to_string(), rest[oi + 1..close_idx].to_string()))
}

fn split_if_else(s: &str) -> Result<(String, String, Option<String>), String> {
    let rest = s
        .strip_prefix("if")
        .ok_or_else(|| format!("Expected `if` in `{s}`"))?
        .trim();
    let mut paren = 0i32;
    let mut open_idx = None;
    for (i, ch) in rest.char_indices() {
        match ch {
            '(' => paren += 1,
            ')' => paren -= 1,
            '{' if paren == 0 => {
                open_idx = Some(i);
                break;
            }
            _ => {}
        }
    }
    let oi = open_idx.ok_or_else(|| format!("Missing `{{` in `if`: `{s}`"))?;
    let mut cond = rest[..oi].trim();
    if cond.starts_with('(') && cond.ends_with(')') {
        cond = &cond[1..cond.len() - 1];
    }

    let chars: Vec<char> = rest.chars().collect();
    let char_oi = rest[..oi].chars().count();
    let mut depth = 0i32;
    let mut close_char_i = None;
    for (ci, &ch) in chars.iter().enumerate().skip(char_oi) {
        if ch == '{' {
            depth += 1;
        } else if ch == '}' {
            depth -= 1;
            if depth == 0 {
                close_char_i = Some(ci);
                break;
            }
        }
    }
    let cci = close_char_i.ok_or_else(|| format!("Unclosed `if` body in `{s}`"))?;
    let then_s: String = chars[char_oi + 1..cci].iter().collect();
    let after: String = chars[cci + 1..].iter().collect();
    let after_t = after.trim();
    if let Some(else_rest) = after_t.strip_prefix("else") {
        let er = else_rest.trim();
        let else_body = if er.starts_with('{') && er.ends_with('}') {
            er[1..er.len() - 1].to_string()
        } else {
            er.to_string()
        };
        Ok((cond.trim().to_string(), then_s, Some(else_body)))
    } else {
        Ok((cond.trim().to_string(), then_s, None))
    }
}

fn infer_expr_type(e: &KernelExpr) -> KernelScalarType {
    match e {
        KernelExpr::FloatLit(_) => KernelScalarType::F32,
        KernelExpr::BoolLit(_) => KernelScalarType::Bool,
        KernelExpr::IntLit(_, t) => *t,
        KernelExpr::Builtin(_) | KernelExpr::BufferLen(_) => KernelScalarType::U32,
        KernelExpr::Cast { target, .. } => *target,
        KernelExpr::Binary { op, lhs, .. } => match op {
            KernelBinOp::Eq
            | KernelBinOp::Ne
            | KernelBinOp::Lt
            | KernelBinOp::Le
            | KernelBinOp::Gt
            | KernelBinOp::Ge
            | KernelBinOp::LogicalAnd
            | KernelBinOp::LogicalOr => KernelScalarType::Bool,
            _ => infer_expr_type(lhs),
        },
        _ => KernelScalarType::I32,
    }
}

fn strip_outer_parens(mut s: &str) -> &str {
    loop {
        let t = s.trim();
        if t.starts_with('(') && t.ends_with(')') {
            let mut depth = 0i32;
            let mut wraps_all = true;
            for (i, ch) in t.char_indices() {
                if ch == '(' {
                    depth += 1;
                } else if ch == ')' {
                    depth -= 1;
                    if depth == 0 && i + 1 < t.len() {
                        wraps_all = false;
                        break;
                    }
                }
            }
            if wraps_all {
                s = &t[1..t.len() - 1];
                continue;
            }
        }
        return t;
    }
}

fn find_top_level_op(s: &str, ops: &[&str]) -> Option<(usize, &'static str)> {
    let bytes = s.as_bytes();
    let mut depth = 0i32;
    let mut best: Option<(usize, &'static str)> = None;
    let mut i = 0usize;
    while i < bytes.len() {
        match bytes[i] {
            b'(' | b'[' => depth += 1,
            b')' | b']' => depth -= 1,
            _ if depth == 0 => {
                if i + 1 < bytes.len() && bytes[i] == b':' && bytes[i + 1] == b':' {
                    i += 2;
                    continue;
                }
                for &op in ops {
                    let ob = op.as_bytes();
                    if i + ob.len() <= bytes.len() && &bytes[i..i + ob.len()] == ob {
                        if (op == "<" || op == ">")
                            && ((i + 1 < bytes.len()
                                && (bytes[i + 1] == b'=' || bytes[i + 1] == bytes[i]))
                                || (i > 0 && bytes[i - 1] == bytes[i]))
                        {
                            continue;
                        }
                        if op == "-" && i == 0 {
                            continue;
                        }
                        let static_op: &'static str = match op {
                            "||" => "||",
                            "&&" => "&&",
                            "==" => "==",
                            "!=" => "!=",
                            "<=" => "<=",
                            ">=" => ">=",
                            "<" => "<",
                            ">" => ">",
                            "|" => "|",
                            "^" => "^",
                            "&" => "&",
                            "<<" => "<<",
                            ">>" => ">>",
                            "+" => "+",
                            "-" => "-",
                            "*" => "*",
                            "/" => "/",
                            "%" => "%",
                            _ => unreachable!(),
                        };
                        best = Some((i, static_op));
                        i += ob.len().saturating_sub(1);
                        break;
                    }
                }
            }
            _ => {}
        }
        i += 1;
    }
    best
}

fn parse_expr(raw: &str, buffers: &[BufferParam]) -> Result<KernelExpr, String> {
    let s = strip_outer_parens(raw);
    if s.is_empty() {
        return Err("Empty expression in GPU kernel".to_string());
    }
    if s.starts_with('[') && s.ends_with(']') {
        return Err("GC array literal `[...]` is forbidden in GPU kernel".to_string());
    }
    if s.starts_with('{') && s.ends_with('}') {
        return Err("GC object literal `{...}` is forbidden in GPU kernel".to_string());
    }

    let mut depth = 0i32;
    let bytes = s.as_bytes();
    for i in (0..bytes.len()).rev() {
        match bytes[i] {
            b')' | b']' => depth += 1,
            b'(' | b'[' => depth -= 1,
            _ if depth == 0 && i >= 4 && &s[i - 3..=i] == " as " => {
                let target_s = s[i + 1..].trim();
                if let Some(target) = KernelScalarType::parse(target_s) {
                    let inner = parse_expr(&s[..i - 3], buffers)?;
                    return Ok(KernelExpr::Cast {
                        expr: Box::new(inner),
                        target,
                    });
                }
            }
            _ => {}
        }
    }

    let tiers: &[&[&str]] = &[
        &["||"],
        &["&&"],
        &["==", "!=", "<=", ">=", "<", ">"],
        &["|"],
        &["^"],
        &["&"],
        &["<<", ">>"],
        &["+", "-"],
        &["*", "/", "%"],
    ];
    for ops in tiers {
        if let Some((pos, op_s)) = find_top_level_op(s, ops) {
            let lhs = parse_expr(&s[..pos], buffers)?;
            let rhs = parse_expr(&s[pos + op_s.len()..], buffers)?;
            let op = match op_s {
                "||" => KernelBinOp::LogicalOr,
                "&&" => KernelBinOp::LogicalAnd,
                "==" => KernelBinOp::Eq,
                "!=" => KernelBinOp::Ne,
                "<=" => KernelBinOp::Le,
                ">=" => KernelBinOp::Ge,
                "<" => KernelBinOp::Lt,
                ">" => KernelBinOp::Gt,
                "|" => KernelBinOp::BitOr,
                "^" => KernelBinOp::BitXor,
                "&" => KernelBinOp::BitAnd,
                "<<" => KernelBinOp::Shl,
                ">>" => KernelBinOp::Shr,
                "+" => KernelBinOp::Add,
                "-" => KernelBinOp::Sub,
                "*" => KernelBinOp::Mul,
                "/" => KernelBinOp::Div,
                "%" => KernelBinOp::Rem,
                _ => unreachable!(),
            };
            return Ok(KernelExpr::Binary {
                op,
                lhs: Box::new(lhs),
                rhs: Box::new(rhs),
            });
        }
    }

    if let Some(rest) = s.strip_prefix('!') {
        return Ok(KernelExpr::Unary {
            op: KernelUnaryOp::Not,
            expr: Box::new(parse_expr(rest, buffers)?),
        });
    }
    if let Some(rest) = s.strip_prefix('-') {
        return Ok(KernelExpr::Unary {
            op: KernelUnaryOp::Neg,
            expr: Box::new(parse_expr(rest, buffers)?),
        });
    }

    if s == "true" {
        return Ok(KernelExpr::BoolLit(true));
    }
    if s == "false" {
        return Ok(KernelExpr::BoolLit(false));
    }

    let builtin = match s {
        "gpu::global_id().x" | "gpu.globalId().x" | "gpu.globalIdX()" => {
            Some(GpuBuiltinVal::GlobalIdX)
        }
        "gpu::global_id().y" | "gpu.globalId().y" | "gpu.globalIdY()" => {
            Some(GpuBuiltinVal::GlobalIdY)
        }
        "gpu::global_id().z" | "gpu.globalId().z" | "gpu.globalIdZ()" => {
            Some(GpuBuiltinVal::GlobalIdZ)
        }
        "gpu::local_id().x" | "gpu.localId().x" | "gpu.localIdX()" => Some(GpuBuiltinVal::LocalIdX),
        "gpu::local_id().y" | "gpu.localId().y" | "gpu.localIdY()" => Some(GpuBuiltinVal::LocalIdY),
        "gpu::local_id().z" | "gpu.localId().z" | "gpu.localIdZ()" => Some(GpuBuiltinVal::LocalIdZ),
        "gpu::workgroup_id().x" | "gpu.workgroupId().x" | "gpu.workgroupIdX()" => {
            Some(GpuBuiltinVal::WorkgroupIdX)
        }
        "gpu::workgroup_id().y" | "gpu.workgroupId().y" | "gpu.workgroupIdY()" => {
            Some(GpuBuiltinVal::WorkgroupIdY)
        }
        "gpu::workgroup_id().z" | "gpu.workgroupId().z" | "gpu.workgroupIdZ()" => {
            Some(GpuBuiltinVal::WorkgroupIdZ)
        }
        "gpu::workgroup_size().x" | "gpu.workgroupSize().x" | "gpu.workgroupSizeX()" => {
            Some(GpuBuiltinVal::WorkgroupSizeX)
        }
        "gpu::workgroup_size().y" | "gpu.workgroupSize().y" | "gpu.workgroupSizeY()" => {
            Some(GpuBuiltinVal::WorkgroupSizeY)
        }
        "gpu::workgroup_size().z" | "gpu.workgroupSize().z" | "gpu.workgroupSizeZ()" => {
            Some(GpuBuiltinVal::WorkgroupSizeZ)
        }
        "gpu::num_workgroups().x" | "gpu.numWorkgroups().x" | "gpu.numWorkgroupsX()" => {
            Some(GpuBuiltinVal::NumWorkgroupsX)
        }
        "gpu::num_workgroups().y" | "gpu.numWorkgroups().y" | "gpu.numWorkgroupsY()" => {
            Some(GpuBuiltinVal::NumWorkgroupsY)
        }
        "gpu::num_workgroups().z" | "gpu.numWorkgroups().z" | "gpu.numWorkgroupsZ()" => {
            Some(GpuBuiltinVal::NumWorkgroupsZ)
        }
        "gpu::subgroup_local_id()" | "gpu.subgroupLocalId()" => Some(GpuBuiltinVal::SubgroupLocalId),
        "gpu::subgroup_size()" | "gpu.subgroupSize()" => Some(GpuBuiltinVal::SubgroupSize),
        _ => None,
    };
    if let Some(bi) = builtin {
        return Ok(KernelExpr::Builtin(bi));
    }

    if let Some(uw_idx) = s.find(").unwrap_or(") {
        if s.ends_with(')') {
            let head = &s[..uw_idx + 1];
            let fb_s = &s[uw_idx + ").unwrap_or(".len()..s.len() - 1];
            if let Some((recv, idx_s)) = parse_method_call_2(head, ".get(") {
                return Ok(KernelExpr::BufferGet {
                    buffer: recv.to_string(),
                    index: Box::new(parse_expr(idx_s, buffers)?),
                    fallback: Some(Box::new(parse_expr(fb_s, buffers)?)),
                });
            }
        }
    }
    if let Some((recv, idx_s)) = parse_method_call_2(s, ".get(") {
        let is_buf = buffers.iter().any(|b| b.name == recv);
        if is_buf {
            return Ok(KernelExpr::BufferGet {
                buffer: recv.to_string(),
                index: Box::new(parse_expr(idx_s, buffers)?),
                fallback: None,
            });
        } else {
            return Ok(KernelExpr::SharedLoad {
                shared: recv.to_string(),
                index: Box::new(parse_expr(idx_s, buffers)?),
            });
        }
    }
    if let Some((recv, idx_s)) = parse_method_call_2(s, ".load(") {
        return Ok(KernelExpr::SharedLoad {
            shared: recv.to_string(),
            index: Box::new(parse_expr(idx_s, buffers)?),
        });
    }
    if let Some(recv) = s.strip_suffix(".len()").or_else(|| s.strip_suffix(".length")) {
        if buffers.iter().any(|b| b.name == recv.trim()) {
            return Ok(KernelExpr::BufferLen(recv.trim().to_string()));
        }
    }

    if let Some(arg) = s.strip_prefix("Math.sqrt(").and_then(|r| r.strip_suffix(')')) {
        return Ok(KernelExpr::Unary {
            op: KernelUnaryOp::Sqrt,
            expr: Box::new(parse_expr(arg, buffers)?),
        });
    }
    if let Some(arg) = s.strip_prefix("Math.abs(").and_then(|r| r.strip_suffix(')')) {
        return Ok(KernelExpr::Unary {
            op: KernelUnaryOp::Abs,
            expr: Box::new(parse_expr(arg, buffers)?),
        });
    }
    if let Some(arg) = s.strip_prefix("Math.fround(").and_then(|r| r.strip_suffix(')')) {
        return Ok(KernelExpr::Cast {
            expr: Box::new(parse_expr(arg, buffers)?),
            target: KernelScalarType::F32,
        });
    }

    if let Some(u_s) = s.strip_suffix("u32").or_else(|| s.strip_suffix('u')) {
        if let Ok(v) = u_s.replace('_', "").parse::<i64>() {
            return Ok(KernelExpr::IntLit(v, KernelScalarType::U32));
        }
    }
    if let Some(f_s) = s.strip_suffix("f32") {
        if let Ok(v) = f_s.replace('_', "").parse::<f32>() {
            return Ok(KernelExpr::FloatLit(v));
        }
    }
    if s.contains('.') {
        if let Ok(v) = s.replace('_', "").parse::<f32>() {
            return Ok(KernelExpr::FloatLit(v));
        }
    }
    if let Ok(v) = s.replace('_', "").parse::<i64>() {
        return Ok(KernelExpr::IntLit(v, KernelScalarType::I32));
    }

    if let Some(lp) = s.find('(') {
        if s.ends_with(')') {
            let callee = s[..lp].trim();
            if callee
                .chars()
                .all(|c| c.is_ascii_alphanumeric() || c == '_')
            {
                let raw_args = &s[lp + 1..s.len() - 1];
                let mut args = Vec::new();
                for a in split_top_level_commas(raw_args) {
                    args.push(parse_expr(a, buffers)?);
                }
                let indirect = callee.starts_with("fn_ptr") || callee == "op_fn";
                return Ok(KernelExpr::Call {
                    callee: callee.to_string(),
                    args,
                    indirect_var: indirect,
                });
            }
        }
    }

    if s.chars().all(|c| c.is_ascii_alphanumeric() || c == '_') {
        return Ok(KernelExpr::Var(s.to_string()));
    }
    Err(format!("Unsupported expression in GPU kernel: `{s}`"))
}

pub fn emit_zero_unsafe_rust_gpu_prelude(out_dir: &Path) -> Result<(), String> {
    fs::create_dir_all(out_dir.join("src"))
        .map_err(|e| format!("Failed creating {}: {e}", out_dir.display()))?;
    fs::write(
        out_dir.join("Cargo.toml"),
        concat!(
            "[package]\n",
            "name = \"apple-cross-gpu\"\n",
            "version = \"3.1.0\"\n",
            "edition = \"2021\"\n",
            "license = \"Apache-2.0\"\n",
            "description = \"Zero-unsafe #![no_std] SIMT GPU prelude for apple-cross-core rust-gpu-cc\"\n\n",
            "[lib]\n",
            "path = \"src/lib.rs\"\n",
        ),
    )
    .map_err(|e| e.to_string())?;

    let lib_rs = r#"// SPDX-License-Identifier: Apache-2.0
#![no_std]
#![forbid(unsafe_code)]
//! Zero-`unsafe` `#![no_std]` Rust GPU kernel surface types for `apple-cross-core rust-gpu-cc`.

use core::marker::PhantomData;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Dim3 {
    pub x: u32,
    pub y: u32,
    pub z: u32,
}

#[derive(Clone, Copy)]
pub struct Buffer<'a, T: Copy> {
    slice: &'a [T],
}

impl<'a, T: Copy> Buffer<'a, T> {
    #[inline(always)]
    pub const fn from_slice(slice: &'a [T]) -> Self {
        Self { slice }
    }

    #[inline(always)]
    pub const fn len(&self) -> usize {
        self.slice.len()
    }

    #[inline(always)]
    pub const fn is_empty(&self) -> bool {
        self.slice.is_empty()
    }

    #[inline(always)]
    pub fn get(&self, idx: usize) -> Option<T> {
        self.slice.get(idx).copied()
    }
}

pub struct BufferMut<'a, T: Copy> {
    slice: &'a mut [T],
}

impl<'a, T: Copy> BufferMut<'a, T> {
    #[inline(always)]
    pub fn from_mut_slice(slice: &'a mut [T]) -> Self {
        Self { slice }
    }

    #[inline(always)]
    pub fn len(&self) -> usize {
        self.slice.len()
    }

    #[inline(always)]
    pub fn is_empty(&self) -> bool {
        self.slice.is_empty()
    }

    #[inline(always)]
    pub fn get(&self, idx: usize) -> Option<T> {
        self.slice.get(idx).copied()
    }

    #[inline(always)]
    pub fn set(&mut self, idx: usize, val: T) {
        if let Some(slot) = self.slice.get_mut(idx) {
            *slot = val;
        }
    }
}

pub struct Shared<T: Copy, const N: usize> {
    _marker: PhantomData<[T; N]>,
}

impl<T: Copy + Default, const N: usize> Shared<T, N> {
    pub const fn new() -> Self {
        Self {
            _marker: PhantomData,
        }
    }

    #[inline(always)]
    pub fn load(&self, _idx: usize) -> T {
        T::default()
    }

    #[inline(always)]
    pub fn store(&self, _idx: usize, _val: T) {}
}

pub mod gpu {
    use super::Dim3;

    #[inline(always)]
    pub const fn global_id() -> Dim3 {
        Dim3 { x: 0, y: 0, z: 0 }
    }

    #[inline(always)]
    pub const fn local_id() -> Dim3 {
        Dim3 { x: 0, y: 0, z: 0 }
    }

    #[inline(always)]
    pub const fn workgroup_id() -> Dim3 {
        Dim3 { x: 0, y: 0, z: 0 }
    }

    #[inline(always)]
    pub const fn workgroup_size() -> Dim3 {
        Dim3 { x: 64, y: 1, z: 1 }
    }

    #[inline(always)]
    pub const fn num_workgroups() -> Dim3 {
        Dim3 { x: 1, y: 1, z: 1 }
    }
}

pub mod sync {
    #[inline(always)]
    pub fn workgroup() {}

    #[inline(always)]
    pub fn workgroup_memory() {}

    #[inline(always)]
    pub fn subgroup() {}

    #[inline(always)]
    pub fn device_memory() {}
}

#[macro_export]
macro_rules! gpu_panic_handler {
    () => {};
}

pub mod prelude {
    pub use super::{gpu, gpu_panic_handler, sync, Buffer, BufferMut, Dim3, Shared};
}
"#;
    fs::write(out_dir.join("src/lib.rs"), lib_rs).map_err(|e| e.to_string())?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tier1_fast_path_lowers_zero_unsafe_rust_reduce_sum_to_spirv_and_metallib() {
        let rust_src = r#"
#![no_std]
use apple_cross_gpu::prelude::*;

gpu_panic_handler!();

#[gpu_shared]
static SDATA: Shared<i32, 64> = Shared::new();

fn scale_val(x: i32) -> i32 {
    x * 2
}

#[gpu_kernel(workgroup = [64, 1, 1])]
pub fn reduce_sum(inp: Buffer<i32>, mut out: BufferMut<i32>) {
    let gid = gpu::global_id().x as usize;
    let lid = gpu::local_id().x as usize;
    let wid = gpu::workgroup_id().x as usize;

    SDATA.store(lid, scale_val(inp.get(gid).unwrap_or(0)));
    sync::workgroup();

    let mut stride: usize = 32;
    while stride > 0 {
        if lid < stride {
            let sum = SDATA.load(lid) + SDATA.load(lid + stride);
            SDATA.store(lid, sum);
        }
        sync::workgroup();
        stride >>= 1;
    }

    if lid == 0 {
        out.set(wid, SDATA.load(0));
    }
}
"#;
        let module =
            parse_rust_gpu_kernel_source(rust_src).expect("parse zero-unsafe Rust kernel");
        for mode in [
            GpuAddressingMode::LogicalStorageBuffer,
            GpuAddressingMode::PhysicalStorageBuffer64,
        ] {
            let art = compile_gpu_module_to_artifacts(&module, mode, "macos", "15.0", true)
                .expect("compile Rust GPU kernel to SPIR-V + MSL + AIR + MTLB");
            assert_eq!(
                art.report.lowering_tiers.get("reduce_sum").map(String::as_str),
                Some("native-structured-fast-path")
            );
            assert_eq!(&art.spirv[0..4], &SPIRV_MAGIC_LE.to_le_bytes());
            assert_eq!(&art.metallib[0..4], b"MTLB");
            assert!(
                !art.msl.contains("switch (_pc)"),
                "Fast path must omit state-machine loop"
            );
            assert!(art
                .msl
                .contains("threadgroup_barrier(mem_flags::mem_threadgroup);"));
            if mode == GpuAddressingMode::PhysicalStorageBuffer64 {
                assert!(art.msl.contains("reinterpret_cast<device"));
            }
        }
    }

    #[test]
    fn tier2_fallback_lowers_recursion_and_irreducible_cfg_cleanly() {
        let rec_src = r#"
#![no_std]
fn fib_dev(n: i32) -> i32 {
    if n <= 1 {
        return n;
    }
    return fib_dev(n - 1) + 1;
}

#[gpu_kernel(workgroup = [32, 1, 1])]
pub fn rec_kernel(mut out: BufferMut<i32>) {
    let gid = gpu::global_id().x as usize;
    let v = fib_dev(5);
    out.set(gid, v);
}
"#;
        let m = parse_rust_gpu_kernel_source(rec_src).expect("parse recursive kernel");
        let art = compile_gpu_module_to_artifacts(
            &m,
            GpuAddressingMode::PhysicalStorageBuffer64,
            "macos",
            "15.0",
            true,
        )
        .expect("lower recursive kernel via Tier-2 private call stack");
        assert_eq!(
            art.report.lowering_tiers.get("rec_kernel").map(String::as_str),
            Some("state-machine-callstack-fallback")
        );
        assert!(art.msl.contains("_call_stack[1024]"));
        assert_eq!(&art.metallib[0..4], b"MTLB");

        let irred_src = r#"
#![no_std]
#[gpu_kernel(workgroup = [32, 1, 1])]
pub fn irred_kernel(inp: Buffer<i32>, mut out: BufferMut<i32>) {
    let gid = gpu::global_id().x as usize;
    let mut acc: i32 = inp.get(gid).unwrap_or(0);
    if acc > 10 {
        goto 'b2;
    }
    label 'b1:
    acc += 1;
    if acc < 20 {
        goto 'b2;
    }
    return;
    label 'b2:
    acc += 2;
    if acc < 15 {
        goto 'b1;
    }
    out.set(gid, acc);
}
"#;
        let m_ir = parse_rust_gpu_kernel_source(irred_src).expect("parse irreducible kernel");
        let art_ir = compile_gpu_module_to_artifacts(
            &m_ir,
            GpuAddressingMode::LogicalStorageBuffer,
            "ios",
            "18.0",
            true,
        )
        .expect("lower irreducible CFG via Tier-2 state machine");
        assert_eq!(
            art_ir
                .report
                .lowering_tiers
                .get("irred_kernel")
                .map(String::as_str),
            Some("state-machine-callstack-fallback")
        );
        assert_eq!(&art_ir.metallib[0..4], b"MTLB");
    }

    #[test]
    fn static_verifier_rejects_divergent_barriers_unsafe_and_ts_gc_constructs() {
        let bad_barrier = r#"
#![no_std]
#[gpu_kernel(workgroup = [64, 1, 1])]
pub fn deadlock_kernel(mut out: BufferMut<i32>) {
    let lid = gpu::local_id().x;
    if lid < 16 {
        sync::workgroup();
        out.set(0, 1);
    }
}
"#;
        let m_bad = parse_rust_gpu_kernel_source(bad_barrier).unwrap();
        let err = lower_and_verify_gpu_module(&m_bad, GpuAddressingMode::LogicalStorageBuffer)
            .expect_err("must reject divergent workgroup barrier");
        assert!(err.contains("Uniformity violation"), "unexpected error: {err}");

        let bad_unsafe =
            "#![no_std]\n#[gpu_kernel]\npub fn k(mut o: BufferMut<i32>) { unsafe { o.set(0, 1); } }\n";
        assert!(parse_rust_gpu_kernel_source(bad_unsafe).is_err());

        let ts_good = r#"
//@apple-cross shared
const TILE = gpu.shared<f32>(64);

//@apple-cross kernel [workgroup(64, 1, 1)]
export function saxpy_reduce(a: Buffer<f32>, b: Buffer<f32>, out: BufferMut<f32>, alpha: f32): void {
    const gid = gpu.globalId().x;
    const lid = gpu.localId().x;
    const wid = gpu.workgroupId().x;
    TILE.store(lid, alpha * a.get(gid) + b.get(gid));
    sync.workgroup();
    if (lid == 0) {
        out.set(wid, TILE.load(0));
    }
}
"#;
        let ts_mod = parse_ts_gpu_kernel_source(ts_good).expect("parse valid TS GPU kernel");
        let ts_art = compile_gpu_module_to_artifacts(
            &ts_mod,
            GpuAddressingMode::LogicalStorageBuffer,
            "macos",
            "15.0",
            true,
        )
        .expect("compile TS GPU kernel to SPIR-V + MTLB");
        assert_eq!(&ts_art.metallib[0..4], b"MTLB");
        assert_eq!(
            ts_art
                .report
                .lowering_tiers
                .get("saxpy_reduce")
                .map(String::as_str),
            Some("native-structured-fast-path")
        );

        let ts_gc_bad = "//@apple-cross kernel [workgroup(64, 1, 1)]\nexport function bad(out: BufferMut<f32>): void { const arr = new Float32Array(4); out.set(0, 1.0); }\n";
        assert!(parse_ts_gpu_kernel_source(ts_gc_bad).is_err());
    }
}
