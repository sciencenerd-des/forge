#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use forge_desktop::{bridge, runtime};

use std::sync::{Arc, Mutex};
use tauri::{Manager, State, WebviewUrl, WebviewWindow, WebviewWindowBuilder};

#[derive(Clone)]
struct Desktop(Arc<Mutex<runtime::Runtime>>);

fn local(window: &WebviewWindow) -> Result<(), &'static str> {
    if window.label() != "main" {
        return Err("The local console is required.");
    }
    Ok(())
}

#[tauri::command]
fn desktop_status(
    window: WebviewWindow,
    desktop: State<'_, Desktop>,
) -> Result<runtime::Status, &'static str> {
    local(&window)?;
    Ok(match desktop.inner().0.try_lock() {
        Ok(mut owned) => owned.status(),
        Err(std::sync::TryLockError::WouldBlock) => runtime::Status {
            state: "starting",
            message: "Updating the local runtime",
            config_path: Default::default(),
        },
        Err(_) => return Err("The desktop runtime could not be inspected."),
    })
}

#[tauri::command]
async fn desktop_start(
    window: WebviewWindow,
    desktop: State<'_, Desktop>,
) -> Result<runtime::Status, &'static str> {
    local(&window)?;
    let owned = desktop.inner().0.clone();
    tauri::async_runtime::spawn_blocking(move || {
        Ok(owned
            .lock()
            .map_err(|_| "The desktop runtime could not be started.")?
            .start())
    })
    .await
    .map_err(|_| "The desktop startup worker exited.")?
}

#[tauri::command]
async fn desktop_stop(
    window: WebviewWindow,
    desktop: State<'_, Desktop>,
) -> Result<runtime::Status, &'static str> {
    local(&window)?;
    let owned = desktop.inner().0.clone();
    tauri::async_runtime::spawn_blocking(move || {
        Ok(owned
            .lock()
            .map_err(|_| "The desktop runtime could not be stopped.")?
            .stop())
    })
    .await
    .map_err(|_| "The desktop shutdown worker exited.")?
}

#[tauri::command]
async fn desktop_request(
    window: WebviewWindow,
    desktop: State<'_, Desktop>,
    request: bridge::Request,
) -> Result<bridge::Reply, &'static str> {
    local(&window)?;
    let service = desktop
        .inner()
        .0
        .try_lock()
        .ok()
        .and_then(|mut state| state.service())
        .ok_or("The desktop runtime is offline. Check Desktop runtime on this screen.")?;
    tauri::async_runtime::spawn_blocking(move || bridge::send(service, request))
        .await
        .map_err(|_| "The local transport worker exited.")?
}

fn main() {
    let app = tauri::Builder::default()
        .invoke_handler(tauri::generate_handler![
            desktop_status,
            desktop_start,
            desktop_stop,
            desktop_request
        ])
        .setup(|app| {
            let state = Desktop(Arc::new(Mutex::new(runtime::Runtime::new(
                app.path().app_data_dir()?,
            ))));
            app.manage(state.clone());
            WebviewWindowBuilder::new(app, "main", WebviewUrl::App("index.html".into()))
                .title("Forge")
                .inner_size(1160.0, 820.0)
                .min_inner_size(640.0, 480.0)
                .on_navigation(|url| {
                    url.port().is_none()
                        && url.username().is_empty()
                        && url.password().is_none()
                        && matches!(
                            (url.scheme(), url.host_str()),
                            ("tauri", Some("localhost")) | ("http", Some("tauri.localhost"))
                        )
                })
                .build()?;
            tauri::async_runtime::spawn_blocking(move || {
                if let Ok(mut owned) = state.0.lock() {
                    owned.start();
                }
            });
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("build the Forge desktop host");
    app.run(|handle, event| {
        if matches!(event, tauri::RunEvent::Exit) {
            if let Ok(mut owned) = handle.state::<Desktop>().inner().0.lock() {
                owned.stop();
            }
        }
    });
}
