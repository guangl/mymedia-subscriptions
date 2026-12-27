//! Run an isolated service process on a kernel-assigned loopback port.
use reqwest::{blocking::Client, redirect::Policy};
use serde_json::Value;
use std::{
    collections::BTreeMap,
    env,
    io::{BufRead, BufReader},
    net::SocketAddr,
    process::{Child, Command, Stdio},
    sync::mpsc,
    thread,
    time::{Duration, Instant},
};

pub struct Service {
    process: Child,
    http: Client,
    token: String,
    base: String,
}

impl Service {
    pub fn start(vars: &BTreeMap<String, String>) -> Self {
        assert!(vars.contains_key("STATE"));
        let token = vars["TOKEN"].clone();
        let mut cmd = if let Some(binary) = env::var_os("MYMEDIA_TEST_INSTRUMENTED_BIN") {
            let mut command = Command::new(binary);
            command
                .args(["--exact", "tests::runtime_fixture", "--nocapture"])
                .env_clear()
                .env("MYMEDIA_TEST_RUNTIME", "1")
                .env(
                    "LLVM_PROFILE_FILE",
                    env::var_os("LLVM_PROFILE_FILE").unwrap(),
                );
            command
        } else {
            let mut command = Command::new(env!("CARGO_BIN_EXE_mymedia-subscriptions"));
            command.env_clear();
            command
        };
        let http = Client::builder()
            .no_proxy()
            .redirect(Policy::none())
            .timeout(Duration::from_secs(10))
            .build()
            .unwrap();
        let mut service = Self {
            http,
            token,
            base: String::new(),
            process: cmd
                .env("PATH", env::var_os("PATH").unwrap())
                .envs(vars)
                .env("MYMEDIA_BIND", "127.0.0.1:0")
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::piped())
                .spawn()
                .unwrap(),
        };
        let stderr = service.process.stderr.take().unwrap();
        let (tx, rx) = mpsc::channel();
        thread::spawn(move || {
            let mut lines = BufReader::new(stderr).lines();
            let _ = tx.send(lines.next());
            for line in lines.map_while(Result::ok) {
                eprintln!("{line}");
            }
        });
        let line = rx
            .recv_timeout(Duration::from_secs(12))
            .expect("service startup timed out")
            .expect("service exited before binding")
            .unwrap();
        let address: SocketAddr = line
            .strip_prefix("订阅服务正在监听 ")
            .unwrap_or_else(|| panic!("startup: {line}"))
            .parse()
            .unwrap();
        assert!(address.ip().is_loopback() && address.port() > 0);
        service.base = format!("http://{address}/api");
        service
    }

    pub fn post(&self, action: &str, body: Value) -> Value {
        self.expect(action, body, 200)
    }

    pub fn expect(&self, action: &str, body: Value, status: u16) -> Value {
        self.auth(action, body, status, &self.token)
    }

    pub fn auth(&self, action: &str, body: Value, status: u16, token: &str) -> Value {
        let response = self
            .http
            .post(format!("{}/{action}", self.base))
            .bearer_auth(token)
            .json(&body)
            .send()
            .unwrap();
        let actual = response.status().as_u16();
        assert_eq!(response.headers()["cache-control"], "no-store");
        let result: Value = response.json().unwrap();
        assert_eq!(actual, status, "{action}: {result}");
        result
    }
}

impl Drop for Service {
    fn drop(&mut self) {
        let process = &mut self.process;
        let early = process.try_wait().unwrap().is_some();
        if !early {
            let _ = Command::new("/bin/kill")
                .arg("-TERM")
                .arg(process.id().to_string())
                .status();
        }
        let deadline = Instant::now() + Duration::from_secs(15);
        while matches!(process.try_wait(), Ok(None)) && Instant::now() < deadline {
            thread::sleep(Duration::from_millis(20));
        }
        let _ = process.kill();
        let status = process.wait().unwrap();
        if !thread::panicking() {
            assert!(
                !early && status.success(),
                "process did not shut down cleanly: {status}"
            );
        }
    }
}
