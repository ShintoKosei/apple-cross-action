// SPDX-License-Identifier: Apache-2.0
//! Hot Path 5: `apple-cross-core cache-gc`
//!
//! Cross-workspace quantitative LRU garbage collector for `shared-spm/` caches:
//! - Detects actively locked cache units via OS file locks (`flock` / `LockFileEx`)
//!   and optional live-PID lockfile metadata, skipping locked units safely
//! - Computes per-unit recursive byte sizes in parallel with `rayon`
//! - Evicts expired (`> max_unused_secs`) and over-quota (`> max_size_bytes`)
//!   units in strict LRU order (`.last_used` mtime preferred, else newest mtime)
//! - Emits single-line structured JSON with reclaimed bytes and statistics.

use core_macho::constants::safe_process_id;
#[cfg(not(target_arch = "wasm32"))]
use rayon::prelude::*;
use serde::Serialize;
use std::fs::{self, File, OpenOptions};
use std::path::{Path, PathBuf};
#[cfg(any(unix, windows))]
use std::process::Command;
use std::time::{Instant, SystemTime, UNIX_EPOCH};
use walkdir::WalkDir;

#[cfg(unix)]
unsafe extern "C" {
    fn flock(fd: i32, operation: i32) -> i32;
}

#[cfg(windows)]
#[repr(C)]
struct WinOverlapped {
    internal: usize,
    internal_high: usize,
    offset: u32,
    offset_high: u32,
    h_event: *mut core::ffi::c_void,
}

#[cfg(windows)]
#[link(name = "kernel32")]
unsafe extern "system" {
    fn LockFileEx(
        h_file: *mut core::ffi::c_void,
        dw_flags: u32,
        dw_reserved: u32,
        n_number_of_bytes_to_lock_low: u32,
        n_number_of_bytes_to_lock_high: u32,
        lp_overlapped: *mut WinOverlapped,
    ) -> i32;
    fn UnlockFileEx(
        h_file: *mut core::ffi::c_void,
        dw_reserved: u32,
        n_number_of_bytes_to_lock_low: u32,
        n_number_of_bytes_to_lock_high: u32,
        lp_overlapped: *mut WinOverlapped,
    ) -> i32;
}

/// Non-blocking OS exclusive file lock compatible with Rust 1.85+ (POSIX `flock` / Win32 `LockFileEx`).
pub fn try_lock_exclusive(file: &File) -> std::io::Result<bool> {
    #[cfg(unix)]
    {
        use std::os::fd::AsRawFd;
        const LOCK_EX: i32 = 2;
        const LOCK_NB: i32 = 4;
        let rc = unsafe { flock(file.as_raw_fd(), LOCK_EX | LOCK_NB) };
        if rc == 0 {
            Ok(true)
        } else {
            let err = std::io::Error::last_os_error();
            if err.kind() == std::io::ErrorKind::WouldBlock {
                Ok(false)
            } else {
                Err(err)
            }
        }
    }
    #[cfg(windows)]
    {
        use std::os::windows::io::AsRawHandle;
        const LOCKFILE_FAIL_IMMEDIATELY: u32 = 0x0000_0001;
        const LOCKFILE_EXCLUSIVE_LOCK: u32 = 0x0000_0002;
        let mut ov = WinOverlapped {
            internal: 0,
            internal_high: 0,
            offset: 0,
            offset_high: 0,
            h_event: core::ptr::null_mut(),
        };
        let ok = unsafe {
            LockFileEx(
                file.as_raw_handle(),
                LOCKFILE_EXCLUSIVE_LOCK | LOCKFILE_FAIL_IMMEDIATELY,
                0,
                u32::MAX,
                u32::MAX,
                &mut ov,
            )
        };
        if ok != 0 {
            Ok(true)
        } else {
            let err = std::io::Error::last_os_error();
            if matches!(err.raw_os_error(), Some(33) | Some(32))
                || err.kind() == std::io::ErrorKind::WouldBlock
            {
                Ok(false)
            } else {
                Err(err)
            }
        }
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = file;
        Ok(true)
    }
}

/// Blocking OS exclusive file lock compatible with Rust 1.85+.
pub fn lock_exclusive(file: &File) -> std::io::Result<()> {
    #[cfg(unix)]
    {
        use std::os::fd::AsRawFd;
        const LOCK_EX: i32 = 2;
        let rc = unsafe { flock(file.as_raw_fd(), LOCK_EX) };
        if rc == 0 {
            Ok(())
        } else {
            Err(std::io::Error::last_os_error())
        }
    }
    #[cfg(windows)]
    {
        use std::os::windows::io::AsRawHandle;
        const LOCKFILE_EXCLUSIVE_LOCK: u32 = 0x0000_0002;
        let mut ov = WinOverlapped {
            internal: 0,
            internal_high: 0,
            offset: 0,
            offset_high: 0,
            h_event: core::ptr::null_mut(),
        };
        let ok = unsafe {
            LockFileEx(
                file.as_raw_handle(),
                LOCKFILE_EXCLUSIVE_LOCK,
                0,
                u32::MAX,
                u32::MAX,
                &mut ov,
            )
        };
        if ok != 0 {
            Ok(())
        } else {
            Err(std::io::Error::last_os_error())
        }
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = file;
        Ok(())
    }
}

/// Release an OS exclusive file lock compatible with Rust 1.85+.
pub fn unlock_file(file: &File) -> std::io::Result<()> {
    #[cfg(unix)]
    {
        use std::os::fd::AsRawFd;
        const LOCK_UN: i32 = 8;
        let rc = unsafe { flock(file.as_raw_fd(), LOCK_UN) };
        if rc == 0 {
            Ok(())
        } else {
            Err(std::io::Error::last_os_error())
        }
    }
    #[cfg(windows)]
    {
        use std::os::windows::io::AsRawHandle;
        let mut ov = WinOverlapped {
            internal: 0,
            internal_high: 0,
            offset: 0,
            offset_high: 0,
            h_event: core::ptr::null_mut(),
        };
        let ok = unsafe { UnlockFileEx(file.as_raw_handle(), 0, u32::MAX, u32::MAX, &mut ov) };
        if ok != 0 {
            Ok(())
        } else {
            Err(std::io::Error::last_os_error())
        }
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = file;
        Ok(())
    }
}

#[derive(Debug, Clone)]
pub struct CacheGcConfig {
    pub cache_dir: PathBuf,
    pub max_size_bytes: u64,
    pub max_unused_secs: u64,
    pub dry_run: bool,
}

#[derive(Debug, Serialize)]
pub struct CacheGcReport {
    pub ok: bool,
    pub cache_dir: String,
    pub dry_run: bool,
    pub max_size_bytes: u64,
    pub max_unused_secs: u64,
    pub scanned_units: u64,
    pub evicted_units: u64,
    pub skipped_locked_units: u64,
    pub reclaimed_bytes: u64,
    pub remaining_bytes: u64,
    pub evicted_names: Vec<String>,
    pub elapsed_ms: f64,
}

#[derive(Debug, Clone)]
struct CacheUnit {
    name: String,
    path: PathBuf,
    size_bytes: u64,
    last_used_secs: u64,
    locked: bool,
    sibling_locks: Vec<PathBuf>,
}

fn is_lock_filename(name: &str) -> bool {
    name == ".lock" || name.ends_with(".lock") || name.ends_with(".lck")
}

fn system_time_to_secs(t: SystemTime) -> u64 {
    t.duration_since(UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0)
}

fn extract_pid_from_lock_text(text: &str) -> Option<u32> {
    let trimmed = text.trim();
    if trimmed.is_empty() {
        return None;
    }
    if let Ok(pid) = trimmed.parse::<u32>() {
        return if pid > 0 { Some(pid) } else { None };
    }
    if let Ok(val) = serde_json::from_str::<serde_json::Value>(trimmed) {
        if let Some(pid) = val.get("pid").and_then(|v| v.as_u64()) {
            return if pid > 0 && pid <= u32::MAX as u64 {
                Some(pid as u32)
            } else {
                None
            };
        
        }
    }
    for line in trimmed.lines() {
        let l = line.trim();
        if let Some(rest) = l.strip_prefix("pid=").or_else(|| l.strip_prefix("PID=")) {
            if let Ok(pid) = rest.trim().parse::<u32>() {
                if pid > 0 {
                    return Some(pid);
                
                }
            }
        }
    }
    None
}

fn is_pid_alive(pid: u32) -> bool {
    if pid == 0 {
        return false;
    }
    if pid == safe_process_id() {
        return true;
    }
    #[cfg(unix)]
    {
        if Path::new("/proc").is_dir() {
            return Path::new(&format!("/proc/{pid}")).exists();
        }
        Command::new("kill")
            .args(["-0", &pid.to_string()])
            .output()
            .map(|o| o.status.success())
            .unwrap_or(false)
    }
    #[cfg(windows)]
    {
        Command::new("tasklist")
            .args(["/FI", &format!("PID eq {pid}"), "/NH", "/FO", "CSV"])
            .output()
            .ok()
            .map(|o| {
                let out = String::from_utf8_lossy(&o.stdout);
                out.contains(&format!("\"{pid}\""))
            })
            .unwrap_or(false)
    }
    #[cfg(not(any(unix, windows)))]
    {
        false
    }
}

/// Probe whether a lock file is actively held via OS exclusive non-blocking lock
/// (`flock` on Unix, `LockFileEx` on Windows) or live PID payload.
fn is_lock_file_active(lock_path: &Path) -> bool {
    if !lock_path.is_file() {
        return false;
    }

    // 1. OS-level lock probe (handles fcntl.flock, msvcrt.locking, and Win32 LockFileEx)
    match OpenOptions::new().read(true).write(true).open(lock_path) {
        Ok(fh) => match try_lock_exclusive(&fh) {
            Ok(true) => {
                let _ = unlock_file(&fh);
            }
            Ok(false) | Err(_) => return true,
        },
        Err(e) => {
            // Sharing violation / permission denied while another process holds mandatory lock
            if matches!(
                e.kind(),
                std::io::ErrorKind::PermissionDenied | std::io::ErrorKind::WouldBlock
            ) {
                return true;
            }
            #[cfg(windows)]
            if matches!(e.raw_os_error(), Some(32) | Some(33)) {
                return true;
            }
        }
    }

    // 2. Advisory PID check for lockfiles created without OS flock (e.g. O_EXCL PID lockfiles)
    if let Ok(raw) = fs::read_to_string(lock_path) {
        if let Some(pid) = extract_pid_from_lock_text(&raw) {
            if is_pid_alive(pid) {
                return true;
            
            }
        }
    }

    false
}

fn inspect_unit(cache_dir: &Path, entry_path: PathBuf) -> Option<CacheUnit> {
    let name = entry_path.file_name()?.to_string_lossy().into_owned();
    if is_lock_filename(&name) {
        return None;
    }

    let sibling_locks: Vec<PathBuf> = [
        cache_dir.join(format!("{name}.lock")),
        cache_dir.join(format!(".{name}.lock")),
        cache_dir.join(format!("{name}.lck")),
    ]
    .into_iter()
    .filter(|p| p.is_file())
    .collect();

    let mut locked = sibling_locks.iter().any(|lp| is_lock_file_active(lp));

    let meta = fs::symlink_metadata(&entry_path).ok()?;
    let mut size_bytes = 0u64;
    let mut newest_mtime = meta.modified().map(system_time_to_secs).unwrap_or(0);
    let mut explicit_last_used: Option<u64> = None;

    if meta.is_dir() {
        let marker = entry_path.join(".last_used");
        if marker.is_file() {
            if let Ok(mm) = fs::metadata(&marker).and_then(|m| m.modified()) {
                explicit_last_used = Some(system_time_to_secs(mm));
            
            }
        }
        for inner_lock_name in [".lock", "build.lock"] {
            let ilp = entry_path.join(inner_lock_name);
            if !locked && ilp.is_file() && is_lock_file_active(&ilp) {
                locked = true;
            }
        }
        if let Ok(rd) = fs::read_dir(&entry_path) {
            for child in rd.filter_map(|e| e.ok()) {
                if !locked && is_lock_filename(&child.file_name().to_string_lossy())
                    && is_lock_file_active(&child.path()) {
                        locked = true;
                    }
            }
        }

        for ent in WalkDir::new(&entry_path).follow_links(false) {
            let Ok(e) = ent else { continue };
            let Ok(m) = e.metadata() else { continue };
            if m.is_file() {
                size_bytes = size_bytes.saturating_add(m.len());
            }
            if let Ok(mt) = m.modified() {
                let s = system_time_to_secs(mt);
                if s > newest_mtime {
                    newest_mtime = s;
                }
            }
        }
    } else if meta.is_file() {
        size_bytes = meta.len();
    }

    let last_used_secs = explicit_last_used.unwrap_or(newest_mtime);

    Some(CacheUnit {
        name,
        path: entry_path,
        size_bytes,
        last_used_secs,
        locked,
        sibling_locks,
    })
}

fn remove_unit(unit: &CacheUnit) -> std::io::Result<()> {
    let Ok(meta) = fs::symlink_metadata(&unit.path) else {
        return Ok(());
    };
    if meta.is_dir() && !meta.file_type().is_symlink() {
        fs::remove_dir_all(&unit.path)?;
    } else {
        fs::remove_file(&unit.path)?;
    }
    for sl in &unit.sibling_locks {
        if !is_lock_file_active(sl) {
            let _ = fs::remove_file(sl);
        }
    }
    Ok(())
}

pub fn run_cache_gc(cfg: &CacheGcConfig) -> Result<CacheGcReport, String> {
    let t0 = Instant::now();
    if !cfg.cache_dir.exists() {
        return Ok(CacheGcReport {
            ok: true,
            cache_dir: cfg.cache_dir.to_string_lossy().into_owned(),
            dry_run: cfg.dry_run,
            max_size_bytes: cfg.max_size_bytes,
            max_unused_secs: cfg.max_unused_secs,
            scanned_units: 0,
            evicted_units: 0,
            skipped_locked_units: 0,
            reclaimed_bytes: 0,
            remaining_bytes: 0,
            evicted_names: Vec::new(),
            elapsed_ms: t0.elapsed().as_secs_f64() * 1000.0,
        });
    }
    if !cfg.cache_dir.is_dir() {
        return Err(format!(
            "Cache path is not a directory: {}",
            cfg.cache_dir.display()
        ));
    }

    let raw_entries: Vec<PathBuf> = fs::read_dir(&cfg.cache_dir)
        .map_err(|e| format!("Failed reading {}: {e}", cfg.cache_dir.display()))?
        .filter_map(|e| e.ok().map(|x| x.path()))
        .collect();

    #[cfg(not(target_arch = "wasm32"))]
    let raw_iter = raw_entries.into_par_iter();
    #[cfg(target_arch = "wasm32")]
    let raw_iter = raw_entries.into_iter();
    let units: Vec<CacheUnit> = raw_iter
        .filter_map(|p| inspect_unit(&cfg.cache_dir, p))
        .collect();

    let scanned_units = units.len() as u64;
    let mut locked_units: Vec<CacheUnit> = Vec::new();
    let mut unlocked_units: Vec<CacheUnit> = Vec::new();
    for u in units {
        if u.locked {
            locked_units.push(u);
        } else {
            unlocked_units.push(u);
        }
    }
    let skipped_locked_units = locked_units.len() as u64;

    // Sort unlocked units oldest-first (LRU)
    unlocked_units.sort_by(|a, b| {
        a.last_used_secs
            .cmp(&b.last_used_secs)
            .then_with(|| a.name.cmp(&b.name))
    });

    let now_secs = system_time_to_secs(SystemTime::now());
    let mut to_evict: Vec<CacheUnit> = Vec::new();
    let mut kept_unlocked: Vec<CacheUnit> = Vec::new();

    // Pass 1: TTL expiry (> max_unused_secs)
    for u in unlocked_units {
        let age = now_secs.saturating_sub(u.last_used_secs);
        if age > cfg.max_unused_secs {
            to_evict.push(u);
        } else {
            kept_unlocked.push(u);
        }
    }

    // Pass 2: Size quota (total remaining includes locked units)
    let locked_bytes: u64 = locked_units.iter().map(|u| u.size_bytes).sum();
    let mut remaining_bytes: u64 = locked_bytes
        .saturating_add(kept_unlocked.iter().map(|u| u.size_bytes).sum::<u64>());

    for u in kept_unlocked {
        if remaining_bytes > cfg.max_size_bytes {
            remaining_bytes = remaining_bytes.saturating_sub(u.size_bytes);
            to_evict.push(u);
        }
    }

    let mut evicted_units = 0u64;
    let mut reclaimed_bytes = 0u64;
    let mut evicted_names: Vec<String> = Vec::new();

    for u in to_evict {
        if cfg.dry_run || remove_unit(&u).is_ok() {
            evicted_units += 1;
            reclaimed_bytes = reclaimed_bytes.saturating_add(u.size_bytes);
            evicted_names.push(u.name);
        } else {
            remaining_bytes = remaining_bytes.saturating_add(u.size_bytes);
        }
    }

    Ok(CacheGcReport {
        ok: true,
        cache_dir: cfg.cache_dir.to_string_lossy().into_owned(),
        dry_run: cfg.dry_run,
        max_size_bytes: cfg.max_size_bytes,
        max_unused_secs: cfg.max_unused_secs,
        scanned_units,
        evicted_units,
        skipped_locked_units,
        reclaimed_bytes,
        remaining_bytes,
        evicted_names,
        elapsed_ms: t0.elapsed().as_secs_f64() * 1000.0,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs::File;
    use std::time::Duration;

    #[test]
    fn evicts_lru_and_respects_active_os_file_lock_and_pid_lock() {
        let tmp = std::env::temp_dir().join(format!(
            "apple-cross-gc-test-{}-{}",
            safe_process_id(),
            system_time_to_secs(SystemTime::now())
        ));
        let _ = fs::remove_dir_all(&tmp);
        fs::create_dir_all(&tmp).unwrap();

        let now = SystemTime::now();
        let make_unit = |name: &str, bytes: usize, age_secs: u64| {
            let d = tmp.join(name);
            fs::create_dir_all(&d).unwrap();
            let f = d.join("lib.a");
            fs::write(&f, vec![0x55u8; bytes]).unwrap();
            let marker = d.join(".last_used");
            let fh = File::create(&marker).unwrap();
            let ts = now - Duration::from_secs(age_secs);
            let _ = fh.set_modified(ts);
            d
        };

        // 1. Expired unit (10 days old, 2000 B) -> evicted by TTL
        let u_expired = make_unit("unit-expired", 2000, 10 * 86400);
        // 2. Old unlocked unit (3 days old, 4000 B) -> evicted by quota
        let u_old = make_unit("unit-old", 4000, 3 * 86400);
        // 3. Old OS-locked unit (5 days old, 3000 B) -> MUST be skipped!
        let u_os_locked = make_unit("unit-os-locked", 3000, 5 * 86400);
        let os_lock_path = tmp.join("unit-os-locked.lock");
        let os_lock_file = OpenOptions::new()
            .create(true)
            .truncate(false)
            .read(true)
            .write(true)
            .open(&os_lock_path)
            .unwrap();
        lock_exclusive(&os_lock_file).unwrap();

        // 4. Old PID-locked unit (6 days old, 2500 B + .lock bytes) -> MUST be skipped!
        let u_pid_locked = make_unit("unit-pid-locked", 2500, 6 * 86400);
        let pid_lock_payload = format!("{{\"pid\":{}}}", safe_process_id());
        let pid_lock_len = pid_lock_payload.len() as u64;
        fs::write(u_pid_locked.join(".lock"), &pid_lock_payload).unwrap();

        // 5. Fresh unlocked unit (10s old, 2000 B) -> kept within quota!
        let u_fresh = make_unit("unit-fresh", 2000, 10);

        // Quota = 8000 B:
        // locked bytes = 3000 + (2500 + pid_lock_len); fresh = 2000 B -> total <= 8000 B
        // old (4000 B) exceeds 8000 B -> evicted!
        let dry = run_cache_gc(&CacheGcConfig {
            cache_dir: tmp.clone(),
            max_size_bytes: 8000,
            max_unused_secs: 7 * 86400,
            dry_run: true,
        })
        .unwrap();
        assert_eq!(dry.evicted_units, 2);
        assert!(u_expired.exists());

        let report = run_cache_gc(&CacheGcConfig {
            cache_dir: tmp.clone(),
            max_size_bytes: 8000,
            max_unused_secs: 7 * 86400,
            dry_run: false,
        })
        .unwrap();

        assert!(report.ok);
        assert_eq!(report.scanned_units, 5);
        assert_eq!(report.skipped_locked_units, 2);
        assert_eq!(report.evicted_units, 2);
        assert_eq!(report.reclaimed_bytes, 6000);
        assert_eq!(report.remaining_bytes, 7500 + pid_lock_len);
        assert!(!u_expired.exists());
        assert!(!u_old.exists());
        assert!(u_os_locked.exists());
        assert!(u_pid_locked.exists());
        assert!(u_fresh.exists());

        let _ = unlock_file(&os_lock_file);
        drop(os_lock_file);
        let _ = fs::remove_dir_all(&tmp);
    }
}
