use fs2::FileExt;
use rand::{rngs::OsRng, RngCore};
use reqwest::{blocking::Client, redirect::Policy};
use serde::{Deserialize, Serialize};
use std::{
    fs::{self, File, OpenOptions},
    io::Read,
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    thread,
    time::{Duration, Instant},
};
use zeroize::Zeroizing;

const BUILD_REVISION: &str = env!("FORGE_DESKTOP_REVISION");
const PROTOCOL: u64 = 1;

const RUNTIME_PATH: &str = "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin:/Applications/Docker.app/Contents/Resources/bin";

#[derive(Deserialize)]
struct Config {
    python: PathBuf,
}

#[derive(Deserialize)]
struct Ready {
    pid: u32,
    port: u16,
}

pub struct Runtime {
    pub dir: PathBuf,
    owner: Option<File>,
    child: Option<OwnedChild>,
    fault: Option<&'static str>,
}

#[derive(Serialize)]
pub struct Status {
    pub state: &'static str,
    pub message: &'static str,
    pub config_path: PathBuf,
}

struct OwnedChild {
    child: Child,
    ready_file: PathBuf,
    service: Option<Service>,
}

#[derive(Clone)]
pub struct Service {
    pub port: u16,
    pub token: Zeroizing<String>,
    pub http: Client,
}

impl Drop for OwnedChild {
    fn drop(&mut self) {
        drop(self.child.stdin.take());
        let deadline = Instant::now() + Duration::from_secs(5);
        while Instant::now() < deadline {
            if self.child.try_wait().ok().flatten().is_some() {
                let _ = fs::remove_file(&self.ready_file);
                return;
            }
            thread::sleep(Duration::from_millis(40));
        }
        // Child is the process this instance spawned. Never search by name or
        // use any PID read from the filesystem as a kill target.
        let _ = self.child.kill();
        let _ = self.child.wait();
        let _ = fs::remove_file(&self.ready_file);
    }
}

impl Drop for Runtime {
    fn drop(&mut self) {
        self.child.take();
    }
}

impl Runtime {
    pub fn new(dir: PathBuf) -> Self {
        Self {
            dir,
            owner: None,
            child: None,
            fault: None,
        }
    }

    pub fn config_path(&self) -> PathBuf {
        self.dir.join("runtime.json")
    }

    fn acquire_workspace(&mut self) -> Result<(), &'static str> {
        if self.owner.is_some() {
            return Ok(());
        }
        private_directory(&self.dir)?;
        let lock_path = self.dir.join("owner.lock");
        refuse_link(&lock_path)?;
        let lock = OpenOptions::new()
            .create(true)
            .truncate(false)
            .read(true)
            .write(true)
            .open(lock_path)
            .map_err(|_| "Cannot open the desktop workspace lock.")?;
        FileExt::try_lock_exclusive(&lock)
            .map_err(|_| "Another Forge desktop owns this workspace.")?;
        self.owner = Some(lock);
        Ok(())
    }

    pub fn status(&mut self) -> Status {
        self.check_child();
        if self.child.is_some() {
            self.describe("ready", "Local Forge runtime ready")
        } else if let Some(message) = self.fault {
            self.describe("blocked", message)
        } else {
            self.describe("stopped", "Local Forge runtime stopped")
        }
    }

    pub fn describe(&self, state: &'static str, message: &'static str) -> Status {
        Status {
            state,
            message,
            config_path: self.config_path(),
        }
    }

    fn check_child(&mut self) {
        if let Some(running) = self.child.as_mut() {
            if !matches!(running.child.try_wait(), Ok(None)) {
                self.child.take();
                self.fault = Some(
                    "The protected Forge runtime stopped. Retry from Settings; check the registered config and private runtime state if it repeats.",
                );
            }
        }
    }

    pub fn service(&mut self) -> Option<Service> {
        self.check_child();
        self.child.as_ref()?.service.clone()
    }

    pub fn start(&mut self) -> Status {
        self.check_child();
        if self.child.is_none() {
            self.fault = self.start_child(Duration::from_secs(25)).err();
        }
        self.status()
    }

    pub fn stop(&mut self) -> Status {
        self.child.take();
        self.fault = None;
        self.status()
    }

    fn start_child(&mut self, startup_timeout: Duration) -> Result<(), &'static str> {
        self.acquire_workspace()?;
        let config_path = self.config_path();
        let config_file = open_config_file(&config_path)?;
        validate_config_file(&config_path, &config_file)?;
        let config: Config = serde_json::from_reader(config_file.take(65537))
            .map_err(|_| "runtime.json has an invalid format.")?;
        // Do not canonicalize the executable. A Python virtualenv can be a
        // symlink, and launching its target changes Python's install context.
        if !config.python.is_absolute() || !config.python.is_file() {
            return Err("runtime.json must name an absolute, existing Forge Python executable.");
        }
        let state = self.dir.join("state");
        private_directory(&state)?;
        let database_path = state.join("control.db");
        refuse_link(&database_path)?;
        // Validate the paired wheel before passing a key or opening the DB.
        check_isolated_import(&config.python, &state)?;
        let token = Zeroizing::new(random_hex(32));
        let ready_file = self.dir.join(format!("ready-{}.json", random_hex(16)));
        let mut command = isolated_command(&config.python, &state);
        command
            .args(["-I", "-B", "-m", "forge_pge.control_plane.desktop"])
            .env("FORGE_CONTROL_TOKEN", token.as_str())
            .env("FORGE_DESKTOP_CONFIG", &config_path)
            .env("FORGE_DESKTOP_READY", &ready_file)
            .env("FORGE_DESKTOP_EXPECTED_REVISION", BUILD_REVISION)
            .stdin(Stdio::piped());
        let child = command
            .spawn()
            .map_err(|_| "Could not start the configured Forge Python runtime.")?;
        let mut owned = OwnedChild {
            child,
            ready_file,
            service: None,
        };
        let http = Client::builder()
            .no_proxy()
            .redirect(Policy::none())
            .connect_timeout(Duration::from_secs(2))
            .timeout(Duration::from_secs(370))
            .build()
            .map_err(|_| "Could not create the local transport.")?;
        let deadline = Instant::now() + startup_timeout;
        while Instant::now() < deadline {
            if !matches!(owned.child.try_wait(), Ok(None)) {
                return Err("Python passed the isolated import check, but the runtime exited during startup. Check runtime.json projects, private state, and Forge dependencies.");
            }
            if let Ok(file) = File::open(&owned.ready_file) {
                let ready: Ready = serde_json::from_reader(file.take(1024))
                    .map_err(|_| "Invalid desktop runtime handshake.")?;
                if ready.pid != owned.child.id() || ready.port == 0 {
                    return Err("Desktop runtime identity mismatch.");
                }
                let auth_url = format!("http://127.0.0.1:{}/inbox/sessions", ready.port);
                let unauthorized = http.get(&auth_url).timeout(Duration::from_secs(2)).send();
                let authenticated = http
                    .get(&auth_url)
                    .bearer_auth(token.as_str())
                    .timeout(Duration::from_secs(2))
                    .send();
                if !matches!(unauthorized, Ok(r) if r.status() == reqwest::StatusCode::UNAUTHORIZED)
                    || !matches!(authenticated, Ok(r) if r.status().is_success())
                {
                    return Err("The owned runtime did not prove protected readiness.");
                }
                let profile = http
                    .get(format!("http://127.0.0.1:{}/runtime/config", ready.port))
                    .bearer_auth(token.as_str())
                    .timeout(Duration::from_secs(2))
                    .send()
                    .ok()
                    .filter(|response| response.status().is_success())
                    .and_then(|response| response.json::<serde_json::Value>().ok());
                if !profile.as_ref().is_some_and(|value| {
                    let p = &value["runtime_profile"];
                    p["kind"] == "desktop-only"
                        && p["orjson_available"] == false
                        && p["revision"] == BUILD_REVISION
                        && p["protocol"] == PROTOCOL
                }) {
                    return Err("The protected runtime does not match this desktop build. Install its paired wheel.");
                }
                owned.service = Some(Service {
                    port: ready.port,
                    token,
                    http,
                });
                self.child = Some(owned);
                return Ok(());
            }
            thread::sleep(Duration::from_millis(50));
        }
        Err("The protected runtime did not become ready in time. Retry from Settings and check the configured Forge environment if it repeats.")
    }
}

// Both commands use the same interpreter, cleared environment and state
// directory. The probe receives no bearer, model key or ready-file path.
fn isolated_command(python: &Path, state: &Path) -> Command {
    let mut command = Command::new(python);
    command
        .env_clear()
        .env("FORGE_HOME", state)
        .env("PATH", RUNTIME_PATH)
        .current_dir(state)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    if let Some(home) = std::env::var_os("HOME") {
        command.env("HOME", home);
    }
    command
}

fn check_isolated_import(python: &Path, state: &Path) -> Result<(), &'static str> {
    let mut child = isolated_command(python, state)
        .args([
            "-I", "-B", "-c",
            "import sys; from forge_pge.control_plane.desktop import require_pair; \ntry: require_pair(sys.argv[1], int(sys.argv[2]))\nexcept RuntimeError: sys.exit(42)",
            BUILD_REVISION, &PROTOCOL.to_string(),
        ])
        .spawn()
        .map_err(|_| "Cannot execute the configured Python. Check the absolute executable path and permissions.")?;
    let deadline = Instant::now() + Duration::from_secs(12);
    loop {
        match child.try_wait() {
            Ok(Some(status)) if status.success() => return Ok(()),
            Ok(Some(status)) if status.code() == Some(42) => return Err("Runtime version or profile mismatch. Install this app's paired desktop-only wheel in a clean environment."),
            Ok(Some(_)) => return Err("Isolated Forge import failed. Install this Forge revision and its dependencies into the configured Python environment."),
            Ok(None) if Instant::now() < deadline => thread::sleep(Duration::from_millis(40)),
            _ => {
                // Reap only this owned probe. Never expose its stderr or run a
                // user-supplied command, and never leave a stuck probe behind.
                let _ = child.kill();
                let _ = child.wait();
                return Err("Isolated Forge import did not finish. Check the configured environment and retry.");
            }
        }
    }
}

fn refuse_link(path: &Path) -> Result<(), &'static str> {
    match fs::symlink_metadata(path) {
        Ok(metadata) if metadata.file_type().is_symlink() => {
            Err("Forge desktop paths cannot be symbolic links.")
        }
        Ok(_) => Ok(()),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(_) => Err("Cannot inspect the desktop data path."),
    }
}

fn private_directory(path: &Path) -> Result<(), &'static str> {
    refuse_link(path)?;
    fs::create_dir_all(path).map_err(|_| "Cannot create the desktop data directory.")?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(path, fs::Permissions::from_mode(0o700))
            .map_err(|_| "Cannot secure the desktop data directory.")?;
    }
    Ok(())
}

fn open_config_file(path: &Path) -> Result<File, &'static str> {
    refuse_link(path)?;
    let mut options = fs::OpenOptions::new();
    options.read(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        // Reject symlinks and avoid blocking on FIFOs/devices before fstat.
        #[cfg(target_os = "macos")]
        const NOFOLLOW_NONBLOCK: i32 = 0x0100 | 0x0004;
        #[cfg(target_os = "linux")]
        const NOFOLLOW_NONBLOCK: i32 = 0o400000 | 0o4000;
        #[cfg(any(target_os = "macos", target_os = "linux"))]
        options.custom_flags(NOFOLLOW_NONBLOCK);
    }
    options
        .open(path)
        .map_err(|_| "Add a trusted Forge Python installation to runtime.json.")
}

fn validate_config_file(path: &Path, file: &File) -> Result<(), &'static str> {
    let metadata = file
        .metadata()
        .map_err(|_| "Cannot inspect runtime.json.")?;
    if !metadata.is_file()
        || metadata.len() > 65536
        || fs::symlink_metadata(path)
            .map_err(|_| "Cannot inspect runtime.json.")?
            .file_type()
            .is_symlink()
    {
        return Err("Use an ordinary runtime.json in the desktop data directory.");
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        if metadata.permissions().mode() & 0o022 != 0 {
            return Err("runtime.json must be writable only by its owner.");
        }
    }
    Ok(())
}

fn random_hex(length: usize) -> String {
    let mut bytes = vec![0u8; length];
    OsRng.fill_bytes(&mut bytes);
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;
    use std::os::unix::fs::{symlink, PermissionsExt};

    #[test]
    fn startup_timeout_after_one_credential_free_pair_probe() {
        let root = std::env::temp_dir().join(format!("forge-timeout-{}", random_hex(12)));
        fs::create_dir(&root).unwrap();
        let interpreter = root.join("stalling-fixture");
        fs::write(
            &interpreter,
            "#!/bin/sh\nif [ \"$3\" = -c ]; then\n  [ -z \"${FORGE_CONTROL_TOKEN:-}\" ] || exit 88\n  printf 'probe\\n' >> pair-probes\n  exit 0\nfi\n[ -n \"${FORGE_CONTROL_TOKEN:-}\" ] || exit 89\ntouch launched\nread -r unused\n",
        )
        .unwrap();
        fs::set_permissions(&interpreter, fs::Permissions::from_mode(0o700)).unwrap();
        let mut runtime = Runtime::new(root.clone());
        fs::write(
            runtime.config_path(),
            serde_json::json!({"python": interpreter}).to_string(),
        )
        .unwrap();

        let failure = runtime.start_child(Duration::from_millis(750)).unwrap_err();
        assert!(failure.starts_with("The protected runtime did not become ready in time."));
        assert!(!failure.contains("import check"));
        assert_eq!(
            fs::read_to_string(root.join("state/pair-probes")).unwrap(),
            "probe\n"
        );
        assert!(root.join("state/launched").exists());
        assert!(!root.join("state/control.db").exists());
        assert!(runtime.service().is_none());
        drop(runtime);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn mismatched_pair_is_rejected_before_launching_the_service() {
        let root = std::env::temp_dir().join(format!("forge-mismatch-{}", random_hex(12)));
        fs::create_dir(&root).unwrap();
        let interpreter = root.join("mismatched-fixture");
        fs::write(
            &interpreter,
            "#!/bin/sh\nif [ \"$3\" = -c ]; then exit 42; fi\ntouch unexpected-launch\n",
        )
        .unwrap();
        fs::set_permissions(&interpreter, fs::Permissions::from_mode(0o700)).unwrap();
        let mut runtime = Runtime::new(root.clone());
        fs::write(
            runtime.config_path(),
            serde_json::json!({"python": interpreter}).to_string(),
        )
        .unwrap();
        let failure = runtime.start_child(Duration::from_millis(200)).unwrap_err();
        assert!(
            failure.starts_with("Runtime version or profile mismatch."),
            "Unexpected sanitized startup failure: {failure}"
        );
        assert!(!root.join("state/unexpected-launch").exists());
        assert!(!root.join("state/control.db").exists());
        assert!(runtime.service().is_none());
        drop(runtime);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn workspace_refuses_links_before_altering_permissions() {
        let root = std::env::temp_dir().join(format!("forge-owned-{}", random_hex(12)));
        let directory = root.join("unrelated");
        let link = root.join("link");
        fs::create_dir_all(&directory).unwrap();
        fs::set_permissions(&directory, fs::Permissions::from_mode(0o755)).unwrap();
        symlink(&directory, &link).unwrap();
        assert!(private_directory(&link).is_err());
        assert_eq!(
            fs::metadata(&directory).unwrap().permissions().mode() & 0o777,
            0o755
        );
        fs::remove_dir_all(root).unwrap();
    }
}
