use std::process::Command;

fn main() {
    println!("cargo:rerun-if-env-changed=FORGE_DESKTOP_BUILD_REVISION");
    let revision = std::env::var("FORGE_DESKTOP_BUILD_REVISION").unwrap_or_else(|_| {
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
