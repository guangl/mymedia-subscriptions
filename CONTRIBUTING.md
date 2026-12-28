# 参与片屿订阅服务

欢迎修正文档、补充回归用例或改进实现。请遵守[行为准则](CODE_OF_CONDUCT.md)。安全问题请通过[私密报告](SECURITY.md)联系维护者。

## 本地验证

从最新的 `main` 开始，在仓库根目录使用稳定版 Rust。只提交有权公开的合成样例，请勿提交个人 RSS 链接、下载器凭据、磁链、任务记录、私密片单及目录路径。

```sh
cargo fmt --all --check
cargo clippy --locked --workspace --all-targets --all-features -- -D warnings
cargo test --locked --workspace
```

按 [模块职责](README.md#模块)放置规则。改动状态结构或 HTTP 操作时，补充[合成快照回归](tests/compatibility.rs)和[运行时测试](tests/runtime.rs)，验证重启不会重复提交任务。测试需要 FFmpeg，请用本地模拟来源和临时目录，避免连接真实下载器。

完整检查见[验证说明](README.md#回归与覆盖率)与[工作流](.github/workflows/ci.yml)。新增行为请更新[场景清单](ci/scenarios.json)并运行 `bash ci/coverage.sh`。

## 提交改动

每个拉取请求聚焦一个改动，说明复现条件、验证命令、结果和未测范围。影响客户端或部署时请更新 [README](README.md) 和[版本记录](CHANGELOG.md)，写明兼容性、迁移与回退办法。
