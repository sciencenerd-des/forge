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
    Receipts {},
    Schedules {},
    SaveSchedule {
        project: String,
        body: Value,
    },
    RemoveSchedule {
        project: String,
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
            Self::CreateTask { session, body } => write(
                Method::POST,
                format!("/inbox/sessions/{session}/tasks"),
                Some(body),
            ),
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
            Self::Receipts {} => read("/repo-watch/receipts"),
            Self::Schedules {} => read("/repo-watch/schedules"),
            Self::SaveSchedule { project, body } => write(
                Method::PUT,
                format!("/repo-watch/projects/{}/schedule", path_id(&project)?),
                Some(body),
            ),
            Self::RemoveSchedule { project } => write(
                Method::DELETE,
                format!("/repo-watch/projects/{}/schedule", path_id(&project)?),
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
    }
}
