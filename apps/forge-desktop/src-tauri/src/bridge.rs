use crate::runtime::Service;
use reqwest::Method;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::io::Read;
use uuid::Uuid;
use zeroize::Zeroizing;

#[derive(Clone, Copy, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Provider {
    Strata,
    Unsloth,
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TaskOperation {
    Decide,
    Revoke,
    Recover,
    Run,
    Preflight,
    Code,
    Cancel,
}

#[derive(Clone, Copy, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum PreferenceKey {
    ExportFormat,
    AnswerLength,
    CodeStyle,
    Language,
}

impl PreferenceKey {
    fn path(self) -> &'static str {
        match self {
            Self::ExportFormat => "export_format",
            Self::AnswerLength => "answer_length",
            Self::CodeStyle => "code_style",
            Self::Language => "language",
        }
    }

    fn allows(self, value: PreferenceValue) -> bool {
        matches!(
            (self, value),
            (
                Self::ExportFormat,
                PreferenceValue::Csv
                    | PreferenceValue::Xlsx
                    | PreferenceValue::Json
                    | PreferenceValue::Markdown
            ) | (
                Self::AnswerLength,
                PreferenceValue::Concise | PreferenceValue::Balanced | PreferenceValue::Detailed
            ) | (
                Self::CodeStyle,
                PreferenceValue::Readable | PreferenceValue::Minimal
            ) | (
                Self::Language,
                PreferenceValue::English | PreferenceValue::Bengali | PreferenceValue::Hindi
            )
        )
    }
}

#[derive(Clone, Copy, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum PreferenceValue {
    Csv,
    Xlsx,
    Json,
    Markdown,
    Concise,
    Balanced,
    Detailed,
    Readable,
    Minimal,
    English,
    Bengali,
    Hindi,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct PreferenceWrite {
    value: PreferenceValue,
    expected_revision: u32,
    expires_in_days: Option<u16>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct MemoryReference {
    key: PreferenceKey,
    revision: u32,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct MemorySelection {
    project_id: String,
    preferences: Vec<MemoryReference>,
}

fn validate_task_memory(body: &Value) -> Result<(), &'static str> {
    if let Some(raw) = body.get("memory").filter(|value| !value.is_null()) {
        if body.get("action").and_then(Value::as_str) != Some("review.strata_python_batch.v1") {
            return Err("Memory is available only for a Strata batch review.");
        }
        let selection: MemorySelection =
            serde_json::from_value(raw.clone()).map_err(|_| "Invalid memory selection.")?;
        path_id(&selection.project_id)?;
        let refs = &selection.preferences;
        if refs.is_empty()
            || refs.len() > 4
            || refs.iter().enumerate().any(|(i, reference)| {
                !(1..=2_147_483_647).contains(&reference.revision)
                    || refs[..i].iter().any(|previous| previous.key == reference.key)
            })
        {
            return Err("Invalid memory revision selection.");
        }
    }
    Ok(())
}

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub enum Request {
    System {},
    Config {},
    Projects {},
    Runs {},
    Approvals {},
    Sessions {},
    CreateSession {
        body: Value,
    },
    Tasks {
        session: Uuid,
    },
    Events {
        session: Uuid,
    },
    CreateTask {
        session: Uuid,
        body: Value,
    },
    Task {
        session: Uuid,
        task: Uuid,
        operation: TaskOperation,
        body: Value,
        provider: Option<Provider>,
    },
    Preferences {
        project: String,
    },
    SavePreference {
        project: String,
        key: PreferenceKey,
        body: PreferenceWrite,
    },
    ForgetPreference {
        project: String,
        key: PreferenceKey,
        expected_revision: u32,
    },
    Receipts {},
    Schedules {},
    SaveSchedule {
        project: String,
        body: Value,
    },
    PauseSchedule {
        project: String,
        expected_revision: Uuid,
        paused: bool,
    },
    RemoveSchedule {
        project: String,
        expected_revision: Uuid,
    },
    CheckRepo {
        project: String,
        body: Value,
    },
    LocalModel {
        body: Value,
    },
}

struct Route {
    method: Method,
    path: String,
    body: Option<Value>,
    provider: Option<Provider>,
}

fn path_id(id: &str) -> Result<&str, &'static str> {
    if id.is_empty()
        || id.len() > 64
        || !id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
    {
        return Err("Invalid registered project ID.");
    }
    Ok(id)
}

impl Request {
    fn route(self) -> Result<Route, &'static str> {
        let read = |path: &str| Route {
            method: Method::GET,
            path: path.into(),
            body: None,
            provider: None,
        };
        let write = |method: Method, path: String, body: Option<Value>| Route {
            method,
            path,
            body,
            provider: None,
        };
        Ok(match self {
            Self::System {} => read("/runtime/system"),
            Self::Config {} => read("/runtime/config"),
            Self::Projects {} => read("/runtime/projects"),
            Self::Runs {} => read("/runtime/runs"),
            Self::Approvals {} => read("/approvals?status=pending"),
            Self::Sessions {} => read("/inbox/sessions"),
            Self::CreateSession { body } => {
                write(Method::POST, "/inbox/sessions".into(), Some(body))
            }
            Self::Tasks { session } => read(&format!("/inbox/sessions/{session}/tasks")),
            Self::Events { session } => read(&format!("/inbox/sessions/{session}/events")),
            Self::CreateTask { session, body } => {
                validate_task_memory(&body)?;
                write(
                    Method::POST,
                    format!("/inbox/sessions/{session}/tasks"),
                    Some(body),
                )
            }
            Self::Task {
                session,
                task,
                operation,
                body,
                provider,
            } => {
                let action = match operation {
                    TaskOperation::Decide => "decision",
                    TaskOperation::Revoke => "revoke",
                    TaskOperation::Recover => "recover",
                    TaskOperation::Run => "run",
                    TaskOperation::Preflight => "preflight",
                    TaskOperation::Code => "code",
                    TaskOperation::Cancel => "cancel",
                };
                if matches!(operation, TaskOperation::Preflight | TaskOperation::Code)
                    != provider.is_some()
                {
                    return Err("This operation requires the matching local provider.");
                }
                Route {
                    provider,
                    ..write(
                        Method::POST,
                        format!("/inbox/sessions/{session}/tasks/{task}/{action}"),
                        Some(body),
                    )
                }
            }
            Self::Preferences { project } => {
                read(&format!("/memory/projects/{}", path_id(&project)?))
            }
            Self::SavePreference { project, key, body } => {
                if !key.allows(body.value) {
                    return Err("Invalid preference value for this key.");
                }
                if body.expected_revision > 2_147_483_646
                    || body
                        .expires_in_days
                        .is_some_and(|days| !(1..=365).contains(&days))
                {
                    return Err("Invalid preference revision or expiry.");
                }
                write(
                    Method::PUT,
                    format!("/memory/projects/{}/{}", path_id(&project)?, key.path()),
                    Some(serde_json::to_value(body).map_err(|_| "Invalid preference.")?),
                )
            }
            Self::ForgetPreference {
                project,
                key,
                expected_revision,
            } => {
                if !(1..=2_147_483_646).contains(&expected_revision) {
                    return Err("Invalid preference revision.");
                }
                write(
                    Method::DELETE,
                    format!(
                        "/memory/projects/{}/{}?expected_revision={expected_revision}",
                        path_id(&project)?,
                        key.path()
                    ),
                    None,
                )
            }
            Self::Receipts {} => read("/repo-watch/receipts"),
            Self::Schedules {} => read("/repo-watch/schedules"),
            Self::SaveSchedule { project, body } => write(
                Method::PUT,
                format!("/repo-watch/projects/{}/schedule", path_id(&project)?),
                Some(body),
            ),
            Self::PauseSchedule {
                project,
                expected_revision,
                paused,
            } => write(
                Method::POST,
                format!("/repo-watch/projects/{}/schedule", path_id(&project)?),
                Some(serde_json::json!({"expected_revision": expected_revision, "paused": paused})),
            ),
            Self::RemoveSchedule {
                project,
                expected_revision,
            } => write(
                Method::DELETE,
                format!(
                    "/repo-watch/projects/{}/schedule?expected_revision={expected_revision}",
                    path_id(&project)?
                ),
                None,
            ),
            Self::CheckRepo { project, body } => write(
                Method::POST,
                format!("/repo-watch/projects/{}/check", path_id(&project)?),
                Some(body),
            ),
            Self::LocalModel { body } => Route {
                provider: Some(Provider::Unsloth),
                ..write(Method::POST, "/repo-watch/local-model".into(), Some(body))
            },
        })
    }
}

#[derive(Serialize)]
pub struct Reply {
    status: u16,
    body: Value,
}

fn key_for(provider: Provider) -> Result<Zeroizing<String>, &'static str> {
    let service = match provider {
        Provider::Strata => "io.forgepge.desktop.strata",
        Provider::Unsloth => "io.forgepge.desktop.unsloth",
    };
    #[cfg(all(target_os = "macos", feature = "native-ui"))]
    {
        let bytes = Zeroizing::new(
            security_framework::passwords::get_generic_password(service, "forge").map_err(
                |_| "Add the local provider key in macOS Keychain Access for account forge.",
            )?,
        );
        let key = std::str::from_utf8(&bytes).map_err(|_| "Invalid local provider credential.")?;
        if key.is_empty() || key.len() > 512 || !key.bytes().all(|b| (33..=126).contains(&b)) {
            return Err("Invalid local provider credential.");
        }
        Ok(Zeroizing::new(key.into()))
    }
    #[cfg(not(all(target_os = "macos", feature = "native-ui")))]
    {
        let _ = service;
        Err("Desktop model credentials are supported on macOS only.")
    }
}

pub fn send(service: Service, request: Request) -> Result<Reply, &'static str> {
    let route = request.route()?;
    let url = format!("http://127.0.0.1:{}{}", service.port, route.path);
    let mut call = service
        .http
        .request(route.method, url)
        .bearer_auth(service.token.as_str());
    if let Some(body) = route.body {
        let encoded = serde_json::to_vec(&body).map_err(|_| "Invalid desktop request.")?;
        if encoded.len() > 32 * 1024 {
            return Err("Desktop request is too large.");
        }
        call = call
            .header("Content-Type", "application/json")
            .body(encoded);
    }
    if let Some(provider) = route.provider {
        let name = match provider {
            Provider::Strata => "X-Forge-Strata",
            Provider::Unsloth => "X-Forge-Unsloth",
        };
        let key = key_for(provider)?;
        let mut header = reqwest::header::HeaderValue::from_str(key.as_str())
            .map_err(|_| "Invalid local provider credential.")?;
        header.set_sensitive(true);
        call = call.header(name, header);
    }
    let response = call
        .send()
        .map_err(|_| "The local Forge runtime is unavailable or timed out.")?;
    let status = response.status();
    if status.is_redirection() {
        return Err("The local Forge runtime attempted a redirect.");
    }
    let limit = 4 * 1024 * 1024;
    let mut bytes = Vec::new();
    response
        .take(limit + 1)
        .read_to_end(&mut bytes)
        .map_err(|_| "Cannot read the local Forge response.")?;
    if bytes.len() as u64 > limit {
        return Err("The local Forge response exceeded its limit.");
    }
    let body = serde_json::from_slice(&bytes).map_err(|_| "Invalid local Forge response.")?;
    Ok(Reply {
        status: status.as_u16(),
        body,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn batch_memory_selection_accepts_only_typed_references() {
        let session = Uuid::nil();
        let body = serde_json::json!({
            "id": Uuid::from_u128(2), "action": "review.strata_python_batch.v1",
            "memory": {"project_id": "fixture", "preferences": [{"key":"export_format","revision":1}]}
        });
        let route = Request::CreateTask { session, body: body.clone() }.route().unwrap();
        assert_eq!(route.body, Some(body.clone()));
        assert!(route.provider.is_none());
        for invalid in [
            serde_json::json!({"project_id":"../other","preferences":[{"key":"export_format","revision":1}]}),
            serde_json::json!({"project_id":"fixture","preferences":[{"key":"export_format","revision":1,"value":"csv"}]}),
            serde_json::json!({"project_id":"fixture","preferences":[{"key":"export_format","revision":0}]}),
            serde_json::json!({"project_id":"fixture","preferences":[{"key":"language","revision":1},{"key":"language","revision":2}]}),
            serde_json::json!({"project_id":"fixture","preferences":[]}),
        ] {
            let mut bad = body.clone();
            bad["memory"] = invalid;
            assert!(Request::CreateTask { session, body: bad }.route().is_err());
        }
        let mut bad = body;
        bad["action"] = serde_json::json!("repo_watch.check_head.v1");
        assert!(Request::CreateTask { session, body: bad }.route().is_err());
    }

    #[test]
    fn candidate_verification_uses_existing_keyless_task_operations() {
        let session = Uuid::from_u128(1);
        let task = Uuid::from_u128(2);
        let source = Uuid::from_u128(3);
        let body = serde_json::json!({
            "id": task, "action": "sandbox.verify_strata_batch.v1", "source_review_id": source
        });
        let create = Request::CreateTask {
            session,
            body: body.clone(),
        }
        .route()
        .unwrap();
        assert_eq!(create.path, format!("/inbox/sessions/{session}/tasks"));
        assert_eq!(create.method, Method::POST);
        assert_eq!(create.body, Some(body));
        assert!(create.provider.is_none());
        for (operation, suffix) in [
            (TaskOperation::Run, "run"),
            (TaskOperation::Cancel, "cancel"),
            (TaskOperation::Recover, "recover"),
        ] {
            let route = Request::Task {
                session,
                task,
                operation,
                body: Value::Null,
                provider: None,
            }
            .route()
            .unwrap();
            assert_eq!(
                route.path,
                format!("/inbox/sessions/{session}/tasks/{task}/{suffix}")
            );
            assert!(route.provider.is_none());
        }
        assert!(Request::Task {
            session,
            task,
            operation: TaskOperation::Run,
            body: Value::Null,
            provider: Some(Provider::Strata)
        }
        .route()
        .is_err());
    }

    #[test]
    fn pause_and_remove_bind_a_local_schedule_revision() {
        let rev = Uuid::from_u128(7);
        let request = serde_json::json!({
            "op":"pause_schedule", "project":"p", "expected_revision":rev, "paused":true
        });
        let route = serde_json::from_value::<Request>(request.clone())
            .unwrap()
            .route()
            .unwrap();
        assert_eq!(route.method, Method::POST);
        assert_eq!(route.path, "/repo-watch/projects/p/schedule");
        assert!(route.provider.is_none());
        assert_eq!(
            route.body.unwrap(),
            serde_json::json!({"expected_revision":rev, "paused":true})
        );
        for (key, value) in [
            ("paused", serde_json::json!("true")),
            ("expected_revision", serde_json::json!("invalid")),
            ("provider", serde_json::json!("strata")),
        ] {
            let mut bad = request.clone();
            bad[key] = value;
            assert!(serde_json::from_value::<Request>(bad).is_err());
        }
        let route = Request::RemoveSchedule {
            project: "p".into(),
            expected_revision: rev,
        }
        .route()
        .unwrap();
        assert_eq!(route.method, Method::DELETE);
        assert_eq!(
            route.path,
            format!("/repo-watch/projects/p/schedule?expected_revision={rev}")
        );
        assert!(route.provider.is_none() && route.body.is_none());
    }

    #[test]
    fn preference_operations_are_typed_local_and_keyless() {
        let list: Request =
            serde_json::from_str(r#"{"op":"preferences","project":"fixture"}"#).unwrap();
        let route = list.route().unwrap();
        assert_eq!(route.method, Method::GET);
        assert_eq!(route.path, "/memory/projects/fixture");
        assert!(route.provider.is_none());
        let write: Request = serde_json::from_value(serde_json::json!({
            "op": "save_preference", "project": "fixture", "key": "export_format",
            "body": {"value": "csv", "expected_revision": 0, "expires_in_days": 7}
        }))
        .unwrap();
        let route = write.route().unwrap();
        assert_eq!(route.method, Method::PUT);
        assert_eq!(route.path, "/memory/projects/fixture/export_format");
        assert_eq!(route.body.unwrap()["value"], "csv");
        assert!(route.provider.is_none());
        let forget: Request = serde_json::from_str(
            r#"{"op":"forget_preference","project":"fixture","key":"export_format","expected_revision":1}"#,
        )
        .unwrap();
        let route = forget.route().unwrap();
        assert_eq!(route.method, Method::DELETE);
        assert_eq!(
            route.path,
            "/memory/projects/fixture/export_format?expected_revision=1"
        );
        assert!(route.body.is_none() && route.provider.is_none());
        for invalid in [
            r#"{"op":"preferences","project":"fixture","provider":"strata"}"#,
            r#"{"op":"save_preference","project":"fixture","key":"url","body":{"value":"csv","expected_revision":0}}"#,
            r#"{"op":"save_preference","project":"fixture","key":"export_format","body":{"value":"secret","expected_revision":0}}"#,
            r#"{"op":"save_preference","project":"fixture","key":"export_format","body":{"value":"csv","expected_revision":0,"source":"model"}}"#,
        ] {
            assert!(serde_json::from_str::<Request>(invalid).is_err());
        }
        assert!(Request::Preferences {
            project: "../health".into()
        }
        .route()
        .is_err());
        assert!(Request::ForgetPreference {
            project: "fixture".into(),
            key: PreferenceKey::ExportFormat,
            expected_revision: 0,
        }
        .route()
        .is_err());
    }

    #[test]
    fn request_is_an_operation_not_a_url_or_legacy_run() {
        for invalid in [
            r#"{"op":"projects","url":"https://invalid.test"}"#,
            r#"{"op":"start_run","body":{}}"#,
            r#"{"op":"tasks","session":"../../health"}"#,
            r#"{"op":"events","session":"../../health"}"#,
            r#"{"op":"events","session":"00000000-0000-4000-8000-000000000001","url":"https://invalid.test"}"#,
            r#"{"op":"local_model","key":"do-not-forward"}"#,
        ] {
            assert!(
                serde_json::from_str::<Request>(invalid).is_err(),
                "{invalid}"
            );
        }
        assert!(Request::CheckRepo {
            project: "../elsewhere".into(),
            body: Value::Null
        }
        .route()
        .is_err());
        let session = Uuid::nil();
        let route = Request::Events { session }.route().unwrap();
        assert_eq!(route.path, format!("/inbox/sessions/{session}/events"));
        assert_eq!(route.method, Method::GET);
        assert!(route.body.is_none() && route.provider.is_none());
        assert_eq!(
            (Request::Projects {}).route().unwrap().path,
            "/runtime/projects"
        );
        let mismatched: Request = serde_json::from_str(
            r#"{"op":"save_preference","project":"fixture","key":"export_format","body":{"value":"hindi","expected_revision":0}}"#,
        )
        .unwrap();
        assert!(mismatched.route().is_err());
    }
}
