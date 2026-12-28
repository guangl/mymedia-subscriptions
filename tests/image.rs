use reqwest::blocking::Client;
use serde_json::{Value, json};
use std::{
    env,
    process::{Command, Output},
    thread::sleep,
    time::Duration,
};
use uuid::Uuid;

fn docker(args: &[&str]) -> Output {
    Command::new("docker")
        .args(args)
        .output()
        .expect("docker CLI")
}

fn success(output: Output) -> String {
    assert!(output.status.success(), "{output:?}");
    String::from_utf8(output.stdout).unwrap().trim().to_owned()
}

struct Container(String);

impl Drop for Container {
    fn drop(&mut self) {
        let _ = docker(&["rm", "--force", &self.0]);
    }
}

#[test]
#[ignore = "requires a locally built Docker image"]
fn rust_image_has_media_tools_and_serves_authenticated_preview() {
    let image = env::var("MYMEDIA_TEST_IMAGE").expect("run bash ci/image.sh");
    let token = Uuid::new_v4().simple().to_string();
    let container = Container(success(
        Command::new("docker")
            .args([
                "run",
                "--detach",
                "--rm",
                "--env",
                "TOKEN",
                "--env",
                "PREVIEW=1",
                "--publish",
                "127.0.0.1::8879",
                &image,
            ])
            .env("TOKEN", &token)
            .output()
            .unwrap(),
    ));
    let exec = |args: &[&str]| docker(&[&["exec", container.0.as_str()][..], args].concat());
    assert_eq!(
        success(exec(&["readlink", "/proc/1/exe"])),
        "/usr/local/bin/mymedia-subscriptions"
    );
    assert!(matches!(
        exec(&["sh", "-c", "command -v python3"]).status.code(),
        Some(1 | 127)
    ));
    for tool in ["ffmpeg", "ffprobe"] {
        success(exec(&[tool, "-version"]));
    }
    assert!(
        success(exec(&["tesseract", "--list-langs"]))
            .lines()
            .any(|language| language == "chi_sim")
    );
    for _ in 0..5 {
        if exec(&["subscriptions-healthcheck"]).status.success() {
            break;
        }
        sleep(Duration::from_secs(1));
    }
    success(exec(&["subscriptions-healthcheck"]));
    let address = success(docker(&["port", &container.0, "8879/tcp"]));
    let client = Client::builder()
        .no_proxy()
        .timeout(Duration::from_secs(8))
        .build()
        .unwrap();
    let request = || {
        client
            .post(format!(
                "http://{address}/mymedia.subscriptions.v1.SubscriptionsService/Execute"
            ))
            .header("connect-protocol-version", "1")
            .json(&json!({"action":"state","parametersJson":json!({"compact":true}).to_string()}))
    };
    assert!(request().send().unwrap().status().is_client_error());
    let state: Value = request()
        .bearer_auth(token)
        .send()
        .unwrap()
        .error_for_status()
        .unwrap()
        .json()
        .unwrap();
    let state: Value = serde_json::from_str(state["resultJson"].as_str().unwrap()).unwrap();
    assert_eq!(state["preview"], true);
    assert_eq!(state["live"], false);
    assert_eq!(state["shows"], json!({}));
}
