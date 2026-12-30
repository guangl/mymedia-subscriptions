//! Stateless ConnectRPC endpoint. Scheduling and writes belong to MyMedia.
use connectrpc::{ConnectError, RequestContext, Response, ServiceRequest, ServiceResult};
use mymedia::subscriptions::v1::{ExecuteRequest, ExecuteResponse, SubscriptionsService};
use mymedia_subscriptions::{Sources, catalog, discovery::Query, feeds, releases};
use serde_json::{Value, json};
use std::{env, sync::Arc};
use subtle::ConstantTimeEq;
use tokio::{net::TcpListener, signal, task::spawn_blocking};

connectrpc::include_generated!();

struct Discovery(String);

fn lookup(action: &str, input: &str) -> Result<Value, &'static str> {
    let Ok(mut body @ Value::Object(_)) = serde_json::from_str(input) else {
        return Err("订阅参数必须为对象");
    };
    let text = |key: &str| body[key].as_str().unwrap_or_default();
    match action {
        "query" => serde_json::from_value::<Query>(body["query"].take())
            .map_err(|_| "无效的资源查询")?
            .run(Sources::default()),
        "capabilities" => Ok(json!({"discovery":true,"stateful":false})),
        "discover" => catalog::discover(Sources::default(), &body),
        "original" => catalog::original(Sources::default(), &body),
        "seasons" => Ok(json!({"seasons":catalog::seasons(Sources::default(), text("ref"))?})),
        "torrent" => feeds::torrent(text("source").trim()),
        "resources" if matches!(text("kind"), "movie" | "series") => {
            let mut show = catalog::original(Sources::default(), &body)?;
            if body["season"].is_i64() {
                show["season"] = body["season"].take();
            }
            releases::search(Sources::default(), "", &mut show).map(Value::Array)
        }
        _ => Err("此端点只提供资源查询，订阅和下载由片屿主服务管理"),
    }
}

#[allow(refining_impl_trait)]
impl SubscriptionsService for Discovery {
    async fn execute(
        &self,
        ctx: RequestContext,
        req: ServiceRequest<'_, ExecuteRequest>,
    ) -> ServiceResult<ExecuteResponse> {
        let auth = ctx
            .header("authorization")
            .map(|h| h.as_bytes())
            .unwrap_or_default();
        if !bool::from(auth.ct_eq(format!("Bearer {}", self.0).as_bytes())) {
            return Err(ConnectError::unauthenticated("服务令牌无效"));
        }
        let query = req.to_owned_message();
        let result = spawn_blocking(move || lookup(&query.action, &query.parameters_json))
            .await
            .map_err(|_| ConnectError::internal("查询失败"))?
            .map_err(ConnectError::invalid_argument)?;
        Response::ok(ExecuteResponse {
            result_json: result.to_string(),
            ..Default::default()
        })
    }
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let token = env::var("TOKEN")?;
    if token.chars().count() < 16 {
        return Err("请输入至少 16 位的服务令牌".into());
    }
    let listener =
        TcpListener::bind(env::var("MYMEDIA_BIND").unwrap_or("127.0.0.1:8879".into())).await?;
    eprintln!("资源查询正在监听 {}", listener.local_addr()?);
    let rpc = connectrpc::Router::new()
        .add_service(Arc::new(Discovery(token)))
        .with_route_limits(
            "/mymedia.subscriptions.v1.SubscriptionsService/Execute",
            connectrpc::Limits::default()
                .with_max_request_body_size(4 * 1024 * 1024)
                .with_max_message_size(20 * 1024 * 1024),
        )
        .into_axum_service();
    axum::serve(
        listener,
        axum::Router::new().route_service(
            "/mymedia.subscriptions.v1.SubscriptionsService/{method}",
            rpc,
        ),
    )
    .with_graceful_shutdown(async {
        let _ = signal::ctrl_c().await;
    })
    .await?;
    Ok(())
}
