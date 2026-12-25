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
    let data = root.join("application");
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
    let mut second = Runtime::new(data);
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
    runtime.stop();
    drop(runtime);
    drop(second);
    fs::remove_dir_all(root).unwrap();
}
