#[cfg(target_os = "macos")]
unsafe extern "C" {
    fn smoke_check_macos_runtime() -> i32;
}

fn main() {
    #[cfg(target_os = "macos")]
    let tier = unsafe { smoke_check_macos_runtime() };

    #[cfg(not(target_os = "macos"))]
    let tier = 0;

    println!(
        "rust-smoke-app ok (arch={}, runtime_tier={})",
        std::env::consts::ARCH,
        tier
    );
}
