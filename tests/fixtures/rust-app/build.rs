use std::env;
use std::path::PathBuf;
use std::process::Command;

fn main() {
    println!("cargo:rerun-if-changed=src/avail_check.m");

    let target = env::var("TARGET").expect("TARGET env var must be set by Cargo");
    if !target.contains("apple-darwin") {
        return;
    }

    let out_dir = PathBuf::from(env::var("OUT_DIR").expect("OUT_DIR must be set"));
    let obj_path = out_dir.join("avail_check.o");
    let lib_path = out_dir.join("libavail_check.a");

    let target_key = target.replace('-', "_");
    let cc = env::var(format!("CC_{}", target_key))
        .or_else(|_| env::var("CC"))
        .unwrap_or_else(|_| {
            if target.starts_with("aarch64") {
                "macos-arm64-clang".to_string()
            } else {
                "macos-x64-clang".to_string()
            }
        });

    let status = Command::new(&cc)
        .args([
            "-x",
            "objective-c",
            "-fobjc-arc",
            "-O2",
            "-Wno-unused-command-line-argument",
            "-c",
            "src/avail_check.m",
            "-o",
        ])
        .arg(&obj_path)
        .status()
        .unwrap_or_else(|err| panic!("failed to invoke compiler '{}': {}", cc, err));
    assert!(status.success(), "Objective-C compilation failed with {}", status);

    let ar = env::var(format!("AR_{}", target_key))
        .or_else(|_| env::var("AR"))
        .unwrap_or_else(|_| "llvm-ar-18".to_string());

    let ar_status = Command::new(&ar)
        .args(["rcs"])
        .arg(&lib_path)
        .arg(&obj_path)
        .status()
        .or_else(|_| {
            Command::new("ar")
                .args(["rcs"])
                .arg(&lib_path)
                .arg(&obj_path)
                .status()
        })
        .expect("failed to invoke llvm-ar-18 or ar");
    assert!(ar_status.success(), "archiving libavail_check.a failed");

    println!("cargo:rustc-link-search=native={}", out_dir.display());
    println!("cargo:rustc-link-lib=static=avail_check");
    println!("cargo:rustc-link-lib=framework=CoreFoundation");
    println!("cargo:rustc-link-lib=framework=Foundation");
    println!("cargo:rustc-link-lib=framework=AppKit");
}
