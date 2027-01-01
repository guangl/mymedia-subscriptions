# 片屿订阅查询模块

本模块是无状态 Rust 库。主服务传入本轮查询所需的作品、季集和排除条件，取得来源资料、磁力链接或 BT 种子。每次请求独立运行，进程重启无需恢复业务数据。

| 能力 | 源码 |
| --- | --- |
| 作品、别名、季集与人物 | [catalog](src/catalog.rs)、[people](src/people.rs) |
| 番剧周历、播出与续集候选 | [anime](src/anime.rs)、[RSS](src/feeds.rs) |
| 资源查找、匹配和种子校验 | [releases](src/releases.rs)、[torrent](src/torrent.rs)、[整季包](src/season_packs/mod.rs)、[公开档案](src/archive.rs) |
| 只读查询端点 | [main](src/main.rs)、[协议](src/rpc.proto) |

订阅、下载器、换源、交付、周历缓存、公开种子清单缓存和刷新时间由片屿主服务管理。查询模块无需状态目录、下载器凭据或媒体库挂载。内置正则、字典和无 Cookie 的 HTTP 客户端可复用。

主服务按需对查询结果进行本地化。模块本身不读取其他服务的地址或令牌。独立查询端点只访问外部资料源和资源索引。电影和剧集的常规资源检索统一使用 [Torrents.csv](https://torrents-csv.com/)，无需索引密钥。配置 TMDB 只会改变作品资料来源。

## 只读查询端点

升级时先更新查询服务，再更新主服务。调度器用 `FeedReport` 区分主来源错误和辅助来源警告。原有的 `Feeds` 查询保留两项返回值，供旧版主服务和画质比较使用。蜜柑仅核对前五个不同的有效番剧编号，跳过未归类的零编号，并按 Bangumi 条目核实季度。

片屿通过 `MYMEDIA_DISCOVERY_URL` 和 `MYMEDIA_DISCOVERY_TOKEN` 调用本服务的 `Execute`。操作 `query` 接收[单次查询](src/discovery.rs)。独立构建只需本仓库。单独调试时设置至少 16 个字符的 `TOKEN`，执行 `cargo run --locked --bin mymedia-discovery`。默认只监听 `127.0.0.1:8879`。使用 Bearer 认证，通过 `SubscriptionsService.Execute` 调用 `capabilities`、`discover`、`original`、`seasons`、`torrent` 或电影和剧集的 `resources`。

旧的有状态服务和查询端点用途不同。请勿用查询镜像覆盖已保存订阅的旧容器，也不要将它用作 `MYMEDIA_SUBSCRIPTIONS_URL`。切换前停止旧调度器，备份整个状态目录并挂载到片屿主服务。移除旧的订阅地址和令牌。主服务 v41 使用 PostgreSQL 保存调度和下载状态。用 `MYMEDIA_SUBSCRIPTIONS_STATE` 指向原状态文件的绝对路径，执行主服务的 `--import-subscriptions`，核对后改用 `MYMEDIA_SUBSCRIPTIONS_ENABLED=1`。

## 验证

执行 `bash ci/coverage.sh` 检查格式、Clippy、单元测试和只读 RPC。主仓库的 `server/acquisition/ci/coverage.sh` 联合验证主服务、提供方和两种入口的完整覆盖率。
