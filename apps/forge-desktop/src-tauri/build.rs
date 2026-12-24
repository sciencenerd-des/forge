fn main() {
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
