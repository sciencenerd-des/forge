use super::{
    bridge::{send, Request, TaskOperation},
    runtime::Runtime,
};
use serde_json::{json, Value};
use std::{
    fs,
    process::Command,
    time::{Duration, SystemTime, UNIX_EPOCH},
};
use uuid::Uuid;

fn git(checkout: &std::path::Path, args: &[&str]) {
    assert!(Command::new("git")
        .current_dir(checkout)
        .args(args)
        .status()
        .unwrap()
        .success());
}

#[test]
fn rust_owns_real_python_and_persists_an_approved_git_receipt() {
    let Ok(python) = std::env::var("FORGE_DESKTOP_TEST_PYTHON") else {
        eprintln!("Set FORGE_DESKTOP_TEST_PYTHON to run the managed process smoke.");
        return;
    };
    let root = std::env::temp_dir().join(format!(
        "forge-rust-sidecar-{}-{}",
        std::process::id(),
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    let checkout = root.join("repository");
    let data = root.join("application ?révision#% & @");
    fs::create_dir_all(&checkout).unwrap();
    fs::create_dir_all(&data).unwrap();
    fs::write(
        checkout.join("synthetic.txt"),
        "Synthetic local repository\n",
    )
    .unwrap();
    git(&checkout, &["init", "-q"]);
    git(&checkout, &["add", "synthetic.txt"]);
    git(
        &checkout,
        &[
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "fixture",
        ],
    );
    fs::write(
        data.join("runtime.json"),
        json!({"python": python,
        "projects": [{"id":"fixture","name":"Fixture","checkout":checkout}]})
        .to_string(),
    )
    .unwrap();
    let mut runtime = Runtime::new(data.clone());
    let ready = runtime.start();
    assert_eq!(ready.state, "ready", "{}", ready.message);
    let mut second = Runtime::new(data.clone());
    assert_eq!(second.start().state, "blocked");
    let endpoint = runtime.service().unwrap();
    let call = |req| -> Value {
        let reply = serde_json::to_value(send(endpoint.clone(), req).unwrap()).unwrap();
        assert!(reply["status"].as_u64().unwrap() < 300, "{reply}");
        reply["body"].clone()
    };
    let session = Uuid::parse_str("80936c0e-0b28-4600-9000-000000000081").unwrap();
    let task = Uuid::parse_str("80936c0e-0b28-4600-9000-000000000082").unwrap();
    call(Request::CreateSession {
        body: json!({"id":session,"title":"Check pinned repository", "project_id":"fixture"}),
    });
    let row = call(Request::CreateTask {
        session,
        body: json!({"id":task,"action":"repo_watch.check_head.v1"}),
    });
    let digest = &row["digest"];
    call(Request::Task {
        session,
        task,
        operation: TaskOperation::Decide,
        body: json!({"digest":digest,"approved":true}),
        provider: None,
    });
    let result = call(Request::Task {
        session,
        task,
        operation: TaskOperation::Run,
        body: json!({"digest":digest}),
        provider: None,
    });
    assert_eq!(result["receipt"]["status"], "passed");
    let preference = call(serde_json::from_value(json!({
        "op": "save_preference", "project": "fixture", "key": "export_format",
        "body": {"value": "csv", "expected_revision": 0, "expires_in_days": 7}
    })).unwrap());
    assert_eq!(preference["value"], "csv");
    let forgotten = call(serde_json::from_value(json!({
        "op": "forget_preference", "project": "fixture", "key": "export_format",
        "expected_revision": 1
    })).unwrap());
    assert_eq!(forgotten["status"], "forgotten");
    assert_eq!(forgotten["value"], Value::Null);
    assert_eq!(runtime.stop().state, "stopped");
    assert!(endpoint
        .http
        .get(format!("http://127.0.0.1:{}/health", endpoint.port))
        .timeout(Duration::from_secs(1))
        .send()
        .is_err());
    assert_eq!(runtime.start().state, "ready");
    let persisted =
        serde_json::to_value(send(runtime.service().unwrap(), Request::Tasks { session }).unwrap())
            .unwrap();
    assert_eq!(persisted["body"][0]["receipt"]["status"], "passed");
    let preference_after_restart = serde_json::to_value(
        send(runtime.service().unwrap(), Request::Preferences { project: "fixture".into() }).unwrap(),
    ).unwrap();
    assert_eq!(preference_after_restart["body"], json!([forgotten]));
    runtime.stop();

    // Upgrade/restart verification uses a consistent SQLite backup, not a
    // potentially live raw file copy. The original stopped state stays intact.
    let db = data.join("state/control.db");
    let original = fs::read(&db).unwrap();
    let restored_dir = root.join("restored-copy");
    fs::create_dir_all(restored_dir.join("state")).unwrap();
    fs::copy(data.join("runtime.json"), restored_dir.join("runtime.json")).unwrap();
    assert!(Command::new(&python)
        .args(["-I", "-B", "-c",
            "import sqlite3,sys; a=sqlite3.connect(sys.argv[1]); b=sqlite3.connect(sys.argv[2]); a.backup(b); b.close(); a.close()"])
        .arg(&db).arg(restored_dir.join("state/control.db")).status().unwrap().success());
    let mut restored = Runtime::new(restored_dir);
    assert_eq!(restored.start().state, "ready");
    let persisted = serde_json::to_value(send(restored.service().unwrap(), Request::Tasks { session }).unwrap()).unwrap();
    assert_eq!(persisted["body"][0]["receipt"]["status"], "passed");
    assert_eq!(restored.stop().state, "stopped");
    drop(restored);
    assert_eq!(fs::read(&db).unwrap(), original);

    drop(runtime);
    drop(second);
    fs::remove_dir_all(root).unwrap();
}

#[cfg(unix)]
#[test]
fn isolated_import_and_config_failures_recover_in_same_runtime() {
    let Ok(python) = std::env::var("FORGE_DESKTOP_TEST_PYTHON") else {
        eprintln!("Set FORGE_DESKTOP_TEST_PYTHON to run the managed recovery smoke.");
        return;
    };
    let root = std::env::temp_dir().join(format!(
        "forge-recovery-{}-{}",
        std::process::id(),
        SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_nanos()
    ));
    let data = root.join("app");
    let venv = root.join("empty-venv");
    fs::create_dir_all(&data).unwrap();
    let mut runtime = Runtime::new(data.clone());

    assert_eq!(runtime.start().message, "Add a trusted Forge Python installation to runtime.json.");
    fs::write(runtime.config_path(), "{invalid").unwrap();
    assert_eq!(runtime.start().message, "runtime.json has an invalid format.");
    fs::write(runtime.config_path(), json!({"python": "relative-python"}).to_string()).unwrap();
    assert!(runtime.start().message.contains("absolute, existing"));

    assert!(Command::new(&python).args(["-m", "venv", "--without-pip"]).arg(&venv)
        .status().unwrap().success());
    let isolated = venv.join("bin/python");
    let state = data.join("state");
    let checkout_pkg = state.join("forge_pge/control_plane");
    fs::create_dir_all(&checkout_pkg).unwrap();
    fs::write(state.join("forge_pge/__init__.py"), "").unwrap();
    fs::write(checkout_pkg.join("__init__.py"), "").unwrap();
    fs::write(checkout_pkg.join("desktop.py"), "").unwrap();
    // The same empty venv imports from the current directory in normal mode.
    assert!(Command::new(&isolated).current_dir(&state)
        .args(["-B", "-c", "import forge_pge.control_plane.desktop"])
        .status().unwrap().success());
    fs::write(runtime.config_path(), json!({"python": isolated}).to_string()).unwrap();
    assert!(runtime.start().message.starts_with("Isolated Forge import failed."));
    assert!(runtime.service().is_none());

    // The package is now in this venv, but its dependency is missing.
    let paths = Command::new(&isolated).args(["-I", "-B", "-c",
        "import sysconfig; print(sysconfig.get_path('purelib'))"]).output().unwrap();
    assert!(paths.status.success());
    let site = std::path::PathBuf::from(String::from_utf8(paths.stdout).unwrap().trim());
    assert!(fs::canonicalize(&site).unwrap().starts_with(fs::canonicalize(&venv).unwrap()));
    let package = site.join("forge_pge/control_plane");
    fs::create_dir_all(&package).unwrap();
    fs::write(site.join("forge_pge/__init__.py"), "").unwrap();
    fs::write(package.join("__init__.py"), "").unwrap();
    fs::write(package.join("desktop.py"), "import forge_fixture_nonexistent_dependency\n").unwrap();
    let failed = runtime.start();
    assert!(failed.message.starts_with("Isolated Forge import failed."));
    assert!(!failed.message.contains("forge_fixture_nonexistent_dependency"));
    assert!(runtime.service().is_none());

    // A valid-looking but unpaired runtime is rejected before the DB is opened.
    fs::write(package.join("desktop.py"), "def require_pair(revision, protocol):\n    raise RuntimeError('mismatch')\n").unwrap();
    let failed = runtime.start();
    assert!(failed.message.starts_with("Runtime version or profile mismatch."));
    assert!(runtime.service().is_none());
    assert!(!state.join("control.db").exists());

    // A valid interpreter but invalid project config is a distinct startup failure.
    fs::write(runtime.config_path(), json!({"python": python,
        "projects": [{"id":"bad","name":"Bad","checkout":"relative"}]}).to_string()).unwrap();
    let failed = runtime.start();
    assert!(failed.message.starts_with("Python passed the isolated import check"), "{}", failed.message);
    assert!(runtime.service().is_none());

    // Repair the file while retaining the exact Runtime owner. Protected
    // readiness, not the probe's success, permits calls.
    fs::write(runtime.config_path(), json!({"python": python, "projects": []}).to_string()).unwrap();
    assert_eq!(runtime.start().state, "ready");
    assert!(runtime.service().is_some());
    assert_eq!(runtime.stop().state, "stopped");
    drop(runtime);
    fs::remove_dir_all(root).unwrap();
}
