use std::process::Command;

fn main() {
    println!("cargo:rerun-if-env-changed=FORGE_DESKTOP_BUILD_REVISION");
    let revision = std::env::var("FORGE_DESKTOP_BUILD_REVISION").unwrap_or_else(|_| {
        if let Ok(head_out) = Command::new("git").args(["rev-parse", "--git-path", "HEAD"]).output() {
            if head_out.status.success() {
                let head_path = String::from_utf8_lossy(&head_out.stdout).trim().to_owned();
                if !head_path.is_empty() {
                    println!("cargo:rerun-if-changed={head_path}");
                    if let Ok(contents) = std::fs::read_to_string(&head_path) {
                        if let Some(target) = contents.strip_prefix("ref: ").map(str::trim) {
                            if let Ok(ref_out) = Command::new("git")
                                .args(["rev-parse", "--git-path", target])
                                .output()
                            {
                                if ref_out.status.success() {
                                    let ref_path =
                                        String::from_utf8_lossy(&ref_out.stdout).trim().to_owned();
                                    if !ref_path.is_empty() {
                                        println!("cargo:rerun-if-changed={ref_path}");
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
        let value = Command::new("git")
            .args(["rev-parse", "HEAD"])
            .output()
            .expect("Build Forge desktop from a Git checkout");
        assert!(
            value.status.success(),
            "Cannot resolve Forge build revision"
        );
        String::from_utf8(value.stdout).unwrap().trim().to_owned()
    });
    assert!(
        revision.len() == 40
            && revision
                .bytes()
                .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase()),
        "Invalid Forge build revision"
    );
    println!("cargo:rustc-env=FORGE_DESKTOP_REVISION={revision}");
    #[cfg(feature = "native-ui")]
    tauri_build::try_build(tauri_build::Attributes::new().app_manifest(
        tauri_build::AppManifest::new().commands(&[
            "desktop_status",
            "desktop_start",
            "desktop_stop",
            "desktop_request",
        ]),
    ))
    .expect("build the desktop capability manifest");
}
