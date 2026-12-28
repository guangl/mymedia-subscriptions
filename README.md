# 片屿订阅服务 · MyMedia Subscriptions

[![持续集成](https://github.com/guangl/mymedia-subscriptions/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/guangl/mymedia-subscriptions/actions/workflows/ci.yml)
[![Rust](https://img.shields.io/badge/Rust-2024-934729)](Cargo.toml)
[![Apache 2.0](https://img.shields.io/badge/license-Apache--2.0-2767bc)](LICENSE)
[![正式版](https://img.shields.io/github/v/release/guangl/mymedia-subscriptions)](https://github.com/guangl/mymedia-subscriptions/releases/latest)

跟踪番剧、电影和电视剧的更新，检查缺集，把下载任务交给下载器，并在核验后将文件送入片库。服务、迁移工具和回归测试均使用 Rust，运行时无需 Python。

通过[片屿](https://github.com/guangl/my-media)的 Web、Mac 或 iPhone 客户端管理订阅。客户端只连接片屿，片屿用服务令牌转发请求，下载器凭据保存在订阅端。独立部署时，服务间统一使用 ConnectRPC。

[快速开始](#运行) · [部署条件](#部署条件) · [番剧订阅](#番剧订阅) · [回归与覆盖率](#回归与覆盖率) · [源码导览](#模块)

[完整手册](https://guangl.github.io/mymedia-subscriptions/) · [容器镜像](https://github.com/guangl/mymedia-subscriptions/pkgs/container/mymedia-subscriptions) · [离线下载](https://github.com/guangl/mymedia-subscriptions/releases/latest) · [发布与回退](https://guangl.github.io/mymedia-subscriptions/#release)

[版本记录](CHANGELOG.md) · [使用帮助](SUPPORT.md) · [参与贡献](CONTRIBUTING.md) · [安全政策](SECURITY.md) · [第三方声明](THIRD_PARTY.md)

> [!IMPORTANT]
> 初次试用请用独立目录并开启 `PREVIEW=1`。正式调度会提交下载任务并写入媒体目录。切换旧服务前，先暂停调度并备份完整状态目录。只订阅有权获取的内容。

[共享库](core/src/lib.rs)负责订阅标识、预取、下载目标和画质升级候选判断。片库查询和结果保存由主服务负责。

## 按原名订阅

向 `SubscriptionsService/Execute` 发送 `action=subscribe`，`parametersJson` 为 `{"originalTitle":"作品原名"}` 的 JSON 字符串。可选 `kind`、`year`、`season`。命中多部同名作品时返回错误，不创建下载。电视剧未指定季时订阅已查到的正季。重复请求会复查现有订阅，保持用户的暂停和忽略设置。

响应中的 `keys` 是订阅编号，`added` 为新增数，`live` 表示自动调度是否运行。配置好来源、媒体目录和下载器后，调度器自行查找、排序、提交并核对缺集。只为已播出且本地和下载队列都没有的集数补缺。

## 运行

从源码构建时，请把[整理模块](https://github.com/guangl/mymedia-organizer)检出到同级目录 `../organizer`。片屿主仓库已按此布局管理子模块。Compose 会自动传入构建上下文，单独构建镜像使用 `docker build --build-context organizer=../organizer .`。运行时无需额外启动整理服务。

使用稳定版 Rust 和 FFmpeg。以下命令在本机回环地址启动验收副本。请使用新的状态目录，令牌至少 16 个字符。

```sh
cargo build --locked --release
export TOKEN="$(openssl rand -hex 24)"
PREVIEW=1 STATE=data/preview.json \
  MYMEDIA_BIND=127.0.0.1:8879 target/release/mymedia-subscriptions &
preview_pid=$!
```

看到监听提示后，在同一个终端读取精简状态。用 Connect JSON 调试时，返回对象的 `resultJson` 字段包含精简状态的 JSON 字符串。检查结束后停止预览进程。

```sh
curl --fail-with-body -sS http://127.0.0.1:8879/mymedia.subscriptions.v1.SubscriptionsService/Execute \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Connect-Protocol-Version: 1' \
  --json '{"action":"state","parametersJson":"{\"compact\":true}"}'
kill "$preview_pid"
wait "$preview_pid"
```

[共享引擎](src/lib.rs)提供进程内调用。宿主独占状态文件，逐轮核对回执、处理恢复、检索候选，确认下载时再保存元数据并派单。宿主接收源路径并调用整理模块。兼容部署的[服务入口](src/main.rs)只公开 [SubscriptionsService.Execute](src/rpc.proto)。片屿网关发送带 Bearer 令牌的 Connect Protobuf 请求，`action` 指定命令，`parameters_json` 是参数对象的 JSON 字符串，`result_json` 是结果的 JSON 字符串。网关的客户端路径保持不变。升级时请同步更新片屿、订阅服务与已启用的元数据和翻译服务，并更新自定义探针。

正式服务默认读取 `data/state.json`，容器读取 `/data/state.json`。写入时先同步临时文件再原子替换。镜像使用 [subscriptions-healthcheck](healthcheck.sh) 在容器内带令牌调用精简状态接口。原有 Compose 若覆盖了健康检查，请将命令改为 `["CMD", "subscriptions-healthcheck"]`。

## 共用元数据服务

在订阅进程中设置 `MYMEDIA_METADATA_URL` 和 `MYMEDIA_METADATA_TOKEN`。进程直接运行时可用 `http://127.0.0.1:8789`，同一容器网络内可用 `http://metadata:8789`。只填服务根地址。令牌与元数据服务一致，和片屿调用订阅服务的 `TOKEN` 分开。

电影默认查 Wikidata，电视剧默认查 TVmaze。要优先使用 TMDB，在元数据服务配置 `MYMEDIA_TMDB_API_KEY`，在订阅服务设置 `MYMEDIA_METADATA_TMDB=1`，即可移除订阅侧的 `TMDB_API_KEY`。为兼容现有配置，保留旧密钥也会选用 TMDB，密钥不会发送给元数据服务。已订阅的人物和作品仍按原来源编号查询。

电影和电视剧检索共用 `MetadataService.Search`，返回原名、编号、年份和海报。公开人物、作品关系、季集、中文别名核对、Bangumi 检索与周历走 `MetadataService.Subscription`。订阅规则、分季判断、私有来源、资源检索与交付留在订阅进程。配置了服务地址而请求失败时，不会绕过服务直连该公开来源。清空地址并重启可恢复独立直连模式。

## 迅雷 NAS

默认使用 qB。设置 `XUNLEI_PRIMARY=1`、`XUNLEI_API_KEY`，接入内部网络上的 `http://xunlei-api:8080`，并将带有根标记的迅雷下载目录只读挂载到 `/xl-stage`（Rust 可用 `XUNLEI_STAGE` 修改）。迅雷需已登录、在线，且有唯一可写的 `/downloads` 映射。忽略迅雷列出的系统目录。qB 仍负责原任务、去重检查和其他来源。

公开电影、电视剧和通过检查的整季包只发送 BTIH 磁链。迅雷不可用或明确拒绝时交给 qB。收到不确定响应时使用原操作键在迅雷核对，避免重复派单。服务核对任务 ID、目录、磁链和完成状态后入库。迅雷持续零速时，服务按 `QB_STALL_SECONDS` 观察进度、下载字节和磁盘写入。设备离线、暂停、排队或恢复传输会重新计时。默认 15 分钟无进展后，服务向 qB 提交暂停的备用来源，复核选集和原任务进度，确认迅雷暂停后才启动备用任务。原文件保留，备用任务启动失败时尝试恢复原任务。取消只删除任务记录。关闭优先开关时保留接口和挂载，直至存量任务结束。

## 回归与覆盖率

本地安装 Rust 和 FFmpeg 后运行以下命令。

```sh
cargo fmt --all --check
cargo clippy --locked --all-targets -- -D warnings
cargo test --locked --all-targets
```

[运行时测试](tests/runtime.rs)启动真实服务和本机模拟来源，验证鉴权、下载、换源、重启、字幕与交付。[兼容性测试](tests/compatibility.rs)将服务响应和持久化状态与[旧版合成快照](tests/fixtures)对比。[元数据联调](tests/metadata.rs)使用真实的元数据调试程序与本机模拟上游。

运行完整检查需要 jq、nightly-2026-12-20 的 llvm-tools-preview 和 cargo-llvm-cov 0.8.7。先构建相邻的元数据服务，或设置 `MYMEDIA_TEST_METADATA_BIN` 指向已有的调试程序。

```sh
# 独立检出时，先在相邻目录准备元数据服务。已有 ../metadata 时跳过第一行。
git clone https://github.com/guangl/mymedia-metadata.git ../metadata
cargo build --locked --manifest-path ../metadata/Cargo.toml
bash ci/coverage.sh
```

[覆盖率检查](tests/coverage.rs)逐个核对 `src/` 和 `examples/` 下的生产 Rust 文件与 `coverage/subscriptions.json`、`coverage/subscriptions.lcov` 两份报告。[单元测试](tests/unit/)和集成测试都在 `tests/` 下，不计入生产代码覆盖率。行、函数、分支和[登记场景](ci/scenarios.json)均须达到 100%。运行时测试分别验证普通二进制和插桩服务。增加或更名测试时同步更新场景清单。

另用 `bash ci/image.sh` 构建 Docker 镜像，运行[容器测试](tests/image.rs)，检查入口、健康检查、媒体工具、中文 OCR 和 RPC 鉴权。

## 缺集补齐

番剧的 Bangumi 已播集号保留原始编号，计算缺集时按对应 RSS 源的偏移换算为季内集号。旧缓存中的重复总集号会在复查时清除。

启用调度后，番剧和电视剧的待补齐项每 15 分钟复查，常规检查同时到期时合并执行。通过片屿向 `POST /api/subscriptions/backfill` 提交 `{"key":"订阅编号"}` 或 `{"all":true}`，返回排队的作品数 `count`。手动请求持久化并优先处理，下载额度耗尽时等待下一轮。暂停、模拟、已完成、异常和已有进行中任务的作品不接受手动补齐。

## 日剧整季包

独立直连 TVmaze 的订阅服务可设置 `VIDEO_SEASON_PACKS=1`。默认关闭。订阅全部季时，服务以来源编号核对当前季列表，按季保存，跳过特别季和已有记录。每一季都独立检查下载条件。

当该季 2 至 100 集已全部播出、没有库存、跳过集、已有任务或可用单集时，[整季检索](src/season_packs/mod.rs)核对 TVmaze 编号、首播年份和剧名，向旋风动漫和 Anime Garden 查询日文别名。两站 BTIH 一致后，[文件清单核验](src/season_packs/manifest.rs)逐一核对原名或别名、季号、集号和同名字幕，只接受单层目录中不重不漏的正片。每季只占一个下载名额。qB 按文件进度确认完成，迅雷检查正式文件名、大小和稳定时间，跳过 `.xltd` 临时文件。单集视频和同名字幕全部就绪后，服务立即校验音视频、交付该集并保存回执，重启后跳过已入库的集数。缺少部分集数时仍用单集补齐。整季下载持续停滞后，[备用索引](src/season_packs/backup.rs)按英文别名查询 Knaben，再从 iTorrents 读取种子并复核全部文件。服务只勾选缺集及其同名字幕，按实际文件编号禁用其余集数并复查。没有同季、相同集数的有效候选时保留原任务。备用版的字幕语言可能不同。详见[测试](tests/unit/season_packs/tests.rs)和[重启交付验收](tests/runtime.rs)。

## 番剧订阅

在添加订阅中选择番剧，点新番日历或搜索结果中的海报、加号即可订阅。时间表按北京时间滚动展示七天，使用 AniBT 的放送时刻和集数，缺失时标为待公布。周历不可用时回退到 Bangumi。海报墙可查看上一季、当季、下一季的 TV 动画。切换季度时保留所选视图。上一季和下一季的时间表按星期展示，不显示本周日期和实时倒计时。点击海报或右上角加号订阅，已订阅时点击勾直接取消，保留已入库文件。优先显示简体中文，保留原名供检索。缺少中文名时可通过 MYMEDIA_TRANSLATION_URL 和 MYMEDIA_TRANSLATION_TOKEN 对接片屿翻译服务，翻译不可用时保留原名。少量作品使用本地暂译。

订阅服务先比较资源是否有做种，再选择更高分辨率的版本，同等画质时参考字幕和编码偏好。无中文字幕的 2160p 版本仍可优先于 1080p。使用 ffprobe 确认实际视频高度。字幕标记只影响排序，随片外挂一并交付。新旧订阅均不限制字幕组。自动移除旧 AniBT 条目 RSS 的字幕组筛选，保留作品编号与集数偏移。字幕组名单及组内编码、字幕标签只影响排序，分辨率要求对各组一致。

片屿开启 MYMEDIA_AUTO_IMPORT 和 MYMEDIA_AUTO_CAPTION_REVIEW 后，监听到新视频时自动检查中文内封、外挂和硬字幕，按需从外语字幕翻译或从音轨转写翻译。在线字幕可配置 MYMEDIA_SUBTITLE_MIRROR 或 MYMEDIA_OPENSUBTITLES_API_KEY。刮削复用媒体库原有来源设置。

视频和外挂字幕进入片屿监听的媒体目录后，由片屿执行扫描、自动整理和刮削。需启用该库的目录监听、自动入库和元数据来源。验收模式不执行这些写入。

## 电影和电视剧

在「订阅 → 添加订阅」按片名搜索，核对来源、年份和季号后订阅。电影使用普通电影来源和 `MOVIE_LIBRARY`，电视剧按季保存到 `SERIES_LIBRARY`。同一部电影可以通过导演或演员发现，服务会按来源编号去重。

### 旧订阅待迁移

升级前请先暂停调度、核对下载器任务并备份完整状态目录。旧的独立编号订阅和关联人物规则将退出调度，不会自动向电影来源发送旧编号或姓名，也不会移动已入库文件。下载器里已接收的任务由用户在下载器中处理。

[兼容处理](src/migration/mod.rs)在加载时将旧记录、关联下载任务及回执隔离。仅查看状态不会改写磁盘，下次正常保存时原记录写入 `_pendingMigration`。有待迁移记录时，`state` 命令 仅返回作品和人物规则总数 `pendingMigration`。请保留完整备份，按片名或人物重新检索并确认后订阅。新建订阅不会删除旧记录。旧的独立目录和来源开关不再启用订阅入口。回退前先停服务，恢复升级前的备份。

### 搜索和交付

| 类型 | 来源及配置 |
| --- | --- |
| 电影 | 默认查 [Wikidata](https://www.wikidata.org/wiki/Wikidata:Data_access) 的电影条目 |
| 电视剧 | 默认用 [TVmaze](https://www.tvmaze.com/api) 查询剧名、季和常规分集。只补确认已播的集数，可选日剧整季包，未确认全季集数时继续跟踪 |
| 可选片库 | 配置 `TMDB_API_KEY` 后，新片名检索使用 [TMDB](https://developer.themoviedb.org/docs/search-and-query-for-details)。支持 v3 密钥和读取令牌。已有订阅保留原始来源编号 |
| 电影和电视剧资源 | 默认查 [Torrents.csv](https://torrents-csv.com/)。同时配置 `PROWLARR_URL`、`PROWLARR_API_KEY` 可以改接 [Prowlarr](https://wiki.servarr.com/en/prowlarr/search) 中已启用的公开种子索引。只收取能验证种子哈希的结果。配置不全或访问失败时提示异常 |

只订阅有权获取的内容。片名检索结果无法保证存在可用资源或做种者。新类型排除样片、冲突编号和不明确的合集。交付时会再次检查实际视频的名称、匹配结果、视频轨和音频轨，保留已有文件。已交付的文件被片屿改名或移动后，服务保留收据，防止重复下载。新任务按实际负载和 `DOWNLOAD_CONCURRENCY` 调度，默认 5 个名额，完成即释放。

管理权限由整个服务共享。只允许可信设备访问，限制状态文件、备份、暂存目录和媒体目录的读取权限。

### 中文片名与公开档案

无 TMDB 密钥时，中文剧名先查 TVmaze。没有直接结果时才向 Wikidata 查询中文别名、外部编号及首播年份，再核对 TVmaze 详情。选择后仍按原剧和季号获取已播集数。电影同时保留可用的原名或英文别名，发行年份冲突时拒绝匹配。

影视 Compose 默认开启 `VIDEO_INTERNET_ARCHIVE=1`，可全局设为 `0` 关闭。直接运行二进制时需要显式开启。服务会把电影和电视剧的片名和年份提交到 [Internet Archive 检索](https://archive.org/advancedsearch.php)。电影在主索引无可用候选或换源时补查，剧集可按缺集补充。只接受可公开访问、片名、年份及文件身份均能核实的条目。请仅订阅自己有权获取的作品。

- 由[公开目录](https://archive.org/developers/metadata-schema/index.html)核对官方种子和文件。保留原始 info 字节和 BTIH，使用目录内的 HTTPS 文件节点。qB 先以停止状态接收，按它返回的文件编号，只启用与目录路径、大小完全相符的一项。确认优先级后再启动，交付前复核文件摘要。
- Rust 版目前只从档案中选择能按片名、年份、文件路径、字节数和 SHA-1 核实的视频。[媒体核验](src/playback/mod.rs)在后台运行。AVI 只在音视频时长、包长及时间戳一致时去除末尾残包，无重编码封装成 MKV，完成入库后清理暂存文件。
- 设置 `VIDEO_DVD_EPISODES=1` 可从第一季的单标题未加密 DVD 识别目标集。需要 FFmpeg、Tesseract 与 chi_sim 模型，容器已包含。仅处理可核验的 ISO9660 光盘，按片头文字与已播分集名称核对，不以章节顺序推断集号。当前按任务交付一集，无法核实的章节保留原件。

### 下载目录清理

[清理任务](src/quality/cleanup.rs)和入库回执一同保存。普通订阅核对每个已交付视频和随片字幕的路径、设备、文件编号、大小及修改时间。整季包须有全部分集回执。画质升级成功后复核新版和旧版备份，最终核验失败时沿用失败清理规则。播放历史、恢复备份和订阅回执均保留。

qBittorrent 先核对任务标签、哈希、保存路径和清单，再移除下载记录。确认任务消失后，按文件指纹删除暂存文件及分块残片，只移除空目录。跨设备同步时仅清理服务挂载的 `STAGE`。迅雷沿用只读挂载，核对专属目录内的全部文件、任务编号、目录编号及磁链后由迅雷删除，再检查实际文件是否消失。无法确认为本任务所有、文件变动或存在额外硬链接时保留文件。重试耗尽会记录事件。

### 画质升级

[自动换源](src/quality/failover.rs)复用普通订阅的停滞观察规则。画质升级在 qBittorrent 在线、任务处于下载状态、速度持续为零且下载字节数和进度都不变时开始换源，默认观察 15 分钟。可用 `QB_STALL_SECONDS` 调整，设为 0 关闭停滞换源。暂停、排队、掉线或进度恢复会重置观察。换源前先确认旧任务暂停，保留已下载的部分。无法确认正片或新版核验不通过时，也会重新检索。每轮最多换源两次，找不到其他合格版本就保留原片。

同一条目的原文件和作品编号不变时，重启、手动重查和下个月检查都会跳过失败的种子哈希及规范化后同名的版本。不同集分别记录，同一季包不会因为其中一集失败就被全季排除。

允许不同封装和硬字幕候选。先核验候选的实际画质、时长和音轨，再用 FFmpeg 复制音视频流到原容器，保留原路径。[换封装与字幕](src/quality/subtitles.rs)按目标格式转换文本字幕，写入 MKV 时还会在时长与三段音频对齐后保留旧字幕和字体附件。无法同步的旧字幕留在备份里。片屿扫描换版文件时按媒体库配置复核并补齐字幕。任务记录显示确定的核验失败原因。目录同步等临时错误每 5 分钟重试，最多重试 3 次。

[升级任务](src/quality.rs)使用片屿网关核验的媒体条目、相对路径和文件指纹。每月队列及单独请求由片屿发起，订阅服务保存进度，调度暂停时不提交。Bangumi 番剧使用 AniBT 和蜜柑。TMDB、TVmaze 番剧沿用番剧目录，按剧集索引和原季集号匹配。普通电影和剧集使用已配置的索引。新版在独立下载目录核验，原路径保留，旧文件以隐藏硬链接备份。升级前确认媒体卷支持硬链接且有足够空间。查看 [单元及文件交付测试](tests/unit/quality/tests.rs) 和 [片名检索规则](src/catalog.rs)。

### 下载与播放验收

下载完成后若 qB 重启，已在等待入库的任务会从回执首次缺失开始计时。超过三分钟显示异常，此后继续被动核对。原标签、哈希、路径及完成状态全部匹配后恢复交付，不会凭一次空列表重复提交。同一标签出现冲突或用户取消任务时停止自动接回。

- qBittorrent 登录兼容返回 `Ok.` 的旧版本和携带有效会话 Cookie 的 HTTP 204。普通电影、剧集可选 `VIDEO_PUBLIC_TRACKERS`，用空白分开最多 8 个公开的 UDP 或 HTTPS announce 地址。仅在提交公开裸磁链时附加，原链接不改，不发给番剧任务。公开 tracker 可以看到网络地址和种子标识，请勿在共用 qB 实例设置全局追加。
- 使用 Wikidata 的电影在原名和本地名无可用结果、或需要换源时，会按作品编号查询英文名。必须是同一部电影，年份相同，且本地名或原名一致。已核验的英文名仅保存在内部任务记录，重启后仍按年份、编号与实际视频文件名复核，不改写订阅名称。见[资源检索测试](tests/unit/releases/tests.rs)和[交付测试](tests/unit/delivery/tests.rs)。
- 普通公开电影、电视剧、番剧及其画质升级在下载前[选择正片](src/downloads/selection.rs)。qBittorrent 添加种子时先暂停，磁链在获得元数据后暂停。服务核对任务、目录和实际文件编号，把未选文件的优先级设为零，复查后才启动。迅雷先解析完整文件树，再按文件编号提交。单集任务只选目标集和匹配的字幕，明确核验过的整季包沿用整季规则。无法唯一确定时保留现场。
- [正片识别](src/delivery/feature.rs)按目录和文件名排除花絮、预告、PV、CM 等附片。已有的多文件下载还要核对附片时长和体积。最多允许 32 段，每段不超过 30 分钟，且时长和体积均须小于正片的一半。qBittorrent 选片后按保存的相对路径和字节数交付，忽略共享分块产生的其他文件。
- 旧任务的电影和剧集允许附带一个样片。样片必须与正片同扩展名、同发行名，位于相邻的 `Sample/` 目录，体积最多为正片的 5% 且不超过 64 MiB。交付时排除样片及其字幕，仍有多个正片时停止交付。
- 交付前核对视频轨、音轨、时长和字幕归属，候选无法唯一确定时保留现场。

- 订阅状态“完成”表示已交付。片屿处理后续整理、刮削、字幕、校对和播放判定。片屿网关调用 `state` 时可附带 `_readiness: true`，由此取得仅供内部核对的 `_deliveries`。它只取同一任务与收据对应的设备号、inode、大小和修改时间，网关移除该字段后向客户端提供就绪进度。未配置网关、旧收据或无法核实文件时，不猜测播放状态。
- 公共 tracker 策略见 [下载器](src/downloads.rs)，交付过滤见 [交付规则](src/delivery.rs)，候选选择见 [候选筛选](src/releases.rs)，收据过滤见 [状态投影](src/snapshot.rs)。相关测试包括[交付](tests/unit/delivery/tests.rs)、[索引匹配](tests/unit/releases/tests.rs)和[状态隔离](tests/unit/snapshot/tests.rs)。

### qBittorrent 跨设备交付

下载器与服务不共享暂存目录时，需要自行把 `QB_STAGE` 下的任务同步到 `STAGE`。先在本地临时目录写完全部文件，再将整个目录一次性改名为任务标签，让订阅服务看到完整内容。请勿提前创建空的任务目录。

各类订阅均支持「等待入库」。qB 须报告已完成且进度为 100%，任务唯一，标签、哈希和保存位置均可核实。服务会检查挂载和标记，只有本地最终任务目录尚未出现这一种情况会等待同步。空目录、同名文件、符号链接或映射不符都需要核查。

从首次确认目录尚未出现开始计时，重启后继续计时。等待期间会复核任务，不重新提交下载，也不占用视频探测的重试次数。满 30 分钟仍未同步时，任务转为「异常」。核对目录映射并完成同步后，手动重试原任务。

### 下载失败后怎样恢复

| 设置 | 默认值 | 作用 |
| --- | --- | --- |
| `QB_STALL_SECONDS` | 900 秒 | 持续零速且无新进度才开始换源。设为 0 关闭自动换源 |
| `QB_RETRY_SECONDS` | 900 秒 | 查不到备选或已尝试切换后，再次寻找备选的间隔 |

两项可设置 5 至 86400 秒。只处理启用调度、订阅有效、尚未入库的任务。暂停、锁定、忽略、校验和排队不计入停滞。下载速度恢复、已有字节数变化、qB 离线或连续两次采样超过 120 秒都会重算观察期。任务状态保存在 `STATE` 文件中。验收副本不会发起下载。

迅雷同时核对设备在线状态、任务身份、文件占用空间和最后写入时间。持续停滞时由 qBittorrent 接手续下缺集。迅雷已明确报错且速度为零时，再次确认失败后可直接切换，保留原任务和文件。

索引组异常时，按已选择的公开索引和合法别名分查。在当前 8 秒窗口内最多启动 4 次额外请求，连接失败或限流后同一轮冷却 15 秒。不会自动开放其他索引。选择备选时再次核对片名、年份、季集或作品编号，跳过已用资源和已知零做种资源。明确拒绝提交、下载器报错或确认无有效音视频轨时也可以尝试替换。多正片、错集、目标冲突或提交结果不明时保留现场。

备选必须能核实 BTIH，支持十六进制、Base32 磁链、番剧种子文件及经核实的档案种子。先将新标签、预期哈希和目录写盘，以停止状态提交新任务。确认 qB 回执后暂停旧下载并启动新任务，再次核对状态。启动失败时尝试恢复旧下载，不删除旧任务或原文件。服务重启后先核对任务，避免重复提交。每条任务链最多两次替换，换源按最近 15 分钟的提交数和配置的上限检查。找不到合适资源时保留原下载。

交付前先在目标卷完整写入临时文件，复核文件身份和库存后再发布，遇到同名冲突时保留原件。番剧升级必须能保留原视频的硬链接备份。片屿继续按媒体库语言验证字幕、资料和播放状态。

### 人物订阅

在片屿「添加订阅」中选择电影的导演或演员或电视剧的演员。先检索人物，核对来源、姓名和作品。要收录已有作品，请在片单中逐项订阅。

「订阅新作」首次只记录当前可确认的片单作为基线，不批量订阅旧作。服务优先复用同一人物 5 分钟内的预览，预览过期或不可用时重新读取。后续检查发现未记录的条目时，才会创建电影或分季订阅。来源补录或排序变化也可能让旧作首次进入可见片单。

- 电影通过 Wikidata 核对导演和演职员声明。电视剧通过 TVmaze 确认单季主演或有明确季号的客串，不推测多季主演的出演范围。配置 `TMDB_API_KEY` 后使用 TMDB 检索新人物，按导演职位和演员表区分身份，按演出记录核实季号。已保存的人物固定使用原来的来源编号。
- 电影每次最多返回 48 项，电视剧最多核实最近 10 条演出记录或剧目。来源失败保留上次记录。调度每轮处理最早到期的一条规则，验收副本可新增订阅但不会下载。

- 多个角色、人物或已有订阅命中同一作品和季时不会重复创建。手动删除作品后，现有人物规则会记住这次取消。暂停或取消人物订阅不影响已添加的作品。Web 导出备份只包含作品，请另外备份 `STATE` 文件以保留人物规则和已检查记录。

片屿网关将 `POST /api/subscriptions/people` 转换成 `Execute` 的 `people` 命令。完整与精简状态都有 `people` 数组，不返回内部已检查记录。请求示例如下，编号仅用于演示。

| 操作 | 请求体 |
| --- | --- |
| 搜索人物 | `{"op":"search","kind":"movie","role":"director","q":"示例"}` |
| 查看作品 | `{"op":"works","kind":"movie","role":"director","ref":"tmdb:123"}` |
| 订阅新作 | `{"op":"follow","kind":"movie","role":"director","ref":"tmdb:123","name":"示例"}` |
| 暂停或恢复 | `{"op":"toggle","key":"人物订阅编号","enabled":false}` |
| 手动检查或取消 | `{"op":"refresh","key":"人物订阅编号"}` 或 `{"op":"unfollow","key":"人物订阅编号"}` |

其他可用组合有 `movie/actor` 和 `series/actor`。作品列表可直接交给原来的 `save` 操作逐一订阅。

### 可选目录

基本配置继续使用 `compose.yaml`。电影、电视剧可在宿主机配置 `MOVIE_LIBRARY` 和 `SERIES_LIBRARY`，叠加 `compose.video.yaml` 后分别挂载到 `/movies` 和 `/series`。此文件同时需要两个目录。只需要一种时可在自己的 Compose 中添加对应的挂载和变量。

所有库和暂存目录均应使用不同的绝对路径，互不嵌套。先核实真实挂载，在各自根目录设置扩展属性 `user.media-subscriptions-root` 为字符串 `1`，也兼容普通文件 `.media-subscriptions-root`。[交付流程](src/delivery.rs)把核验后的下载原文件和元数据直接交给整理核心库规划视频和字幕路径。电影使用片名平铺，电视剧和番剧使用作品名、季目录和季集号。年份与来源编号仍用于识别。发布成功后任务的 `path` 为最终路径。主服务按文件身份和库内相对路径核对回执，跳过重复整理。请让片屿监听同一份媒体目录。以下命令只校验配置，未启用的叠加文件可省略。

```sh
docker-compose -f compose.yaml -f compose.video.yaml config --quiet
```

### 隔离验收

用[预览导入](src/preview.rs)生成独立的验收副本。运行 `cargo run --locked -- preview ani.v2.json /path/to/library` 按媒体目录读取库存，或运行 `cargo run --locked -- preview pair.json` 读取包含订阅数组与库存对象的二元数组。省略文件名时从标准输入读取同样的数据。默认写入 `demo/acceptance.json`，可用 `STATE` 指定新文件，已有文件不会被覆盖。

`PREVIEW=1` 关闭调度和下载。常规验收的手动检查仍会请求外部站点。不要使用生产状态文件。无网络和下载器的测试请使用 `cargo test --locked`，或在片屿项目内用 `tests/subscriptions_stack.py` 调用本仓库的 [Rust 网关测试进程](tests/unit/tests.rs)，后者使用临时令牌和合成来源。

片屿的 `tests/subscriptions_intake.py` 调用本仓库的 [Rust 运行时测试](tests/runtime.rs)，通过模拟下载器交付电影和剧集合成样片。片屿再通过真实目录监听检查入库、播放和字幕。

## 模块

- [服务契约](src/rpc.proto)定义命令入口。[合集订阅](src/collection.rs)在同一次调用中核对现有状态、检查所选成员并保存。[关联退订](src/removal.rs)只接收片库标识和文件指纹，核对交付记录并在用户确认后复查订阅身份。
- [订阅模型与导入](src/model.rs)、[状态与客户端字段](src/snapshot.rs)和[操作入口](src/commands.rs)负责兼容已有订阅、备份及客户端。
- [作品与季集](src/catalog.rs)、[番剧日历与续订](src/anime.rs)、[人物](src/people.rs)、[订阅源](src/feeds.rs)和[HTTP 访问](src/network.rs)负责资料获取。
- [调度与补集](src/scheduler.rs)、[候选匹配](src/releases.rs)、[整季包](src/season_packs/mod.rs)、[公开档案](src/archive.rs)、[qB](src/downloads.rs)、[迅雷](src/xunlei/mod.rs)和[换源](src/recovery.rs)处理下载任务。
- [下载选片](src/downloads/selection.rs)和[正片识别](src/delivery/feature.rs)共用附片规则。[交付](src/delivery.rs)复核挂载、媒体与字幕，[画质升级](src/quality.rs)保留可恢复的备份，[清理任务](src/quality/cleanup.rs)回收交付完成或升级核验失败的暂存文件。片屿继续负责扫描、刮削及播放。

## 上线前字幕验收

片屿服务端接入订阅服务后，开启 MYMEDIA_AUTO_CAPTION_REVIEW=1，并确认普通影视库的挂载标记有效。新入库作品默认按库语言检查已有字幕，缺少时自动查询射手指纹和 Internet Archive。字幕镜像与 OpenSubtitles 密钥可按需补充。

上线前用授权样片核对真实下载、翻译、音轨转写和刮削。预览副本不会提交实际下载。本地镜像和翻译替身只能用于回归，完整验收还应检查真实 qB 任务、字幕和播放回执。

## 部署条件

本机运行需要 Rust 编译出的可执行文件和 ffprobe。Docker 构建使用 compose.yaml，服务用户必须可写 data、媒体库及独立下载暂存目录。LIBRARY 和 STAGE 两个不同挂载点都检查挂载标记。QB_STAGE 指向 qBittorrent 看到的暂存目录。跨设备同步要求见[跨设备交付](#qbittorrent-跨设备交付)。QB_URL、QB_USER、QB_PASSWORD 由环境提供。TOKEN 最少 16 字符。WEBHOOK 可选，默认按 JSON POST 发送 title、text、body。[通知模块](src/network.rs)支持通过 WEBHOOK_AUTHORIZATION 传递完整的 Authorization 请求头。接入 Apprise 时设置 WEBHOOK_TAG 指定收件分组，此时发送 title、body、tag 和 type=info。鉴权字段只放在服务端的私密环境配置中。拒绝重定向，投递失败时保留队首重试。不要把该服务或未认证的片屿端口公开到公网。

片屿端设置 MYMEDIA_SUBSCRIPTIONS_URL 和 MYMEDIA_SUBSCRIPTIONS_TOKEN。未配置时订阅页显示连接提示。在 Docker 宿主运行[切换工具](examples/cutover.rs) `cargo run --locked --example cutover -- PATH`，默认只预检备份。确认切换时再追加 `--apply`。回滚行为见[切换测试](tests/unit/examples/cutover/tests.rs)。切换前须先实测 qBittorrent 路径、通知和回滚，停用旧 Compose 自动启动项，避免两个调度器同时写入。验收副本不能直接用于生产。

迁移时先检查 qB 中指向番剧目录的外部任务。对于 `ani-rss` 分类下的 `missingFiles` 任务，仅在下载器保留完整下载量、有效完成时间，且当前进度、完成字节和上下行速度均为零时，才允许切换。旧任务保持原样，库存只按媒体文件判定。其他未完成的外部任务仍会阻止切换。见[切换检查](tests/unit/downloads/tests.rs)和[通知配置测试](tests/unit/network/tests.rs)。

## AniBT 与蜜柑

片屿 Web 打开「设置 → 订阅」，在「AniBT 个人订阅」粘贴[个人 RSS 完整链接](https://wiki.anibt.net/docs/open-api/rss-subscriptions)。Apple 客户端入口为「设置 → 订阅 → AniBT 个人订阅」。只在本机或受信任的 HTTPS 连接中使用。私人凭证单独保存在状态文件同目录的同名 .anibt 文件，权限为 0600，导出订阅不含凭证。断开会删除凭证并暂停由个人 RSS 导入的作品，保留已入库文件。此连接为整台订阅服务器共享。

个人 RSS 仅返回最近匹配的发布，默认 50 条，可使用链接的 limit 参数指定 1 到 200 条。连接时读取一次，开启调度后按检查间隔同步。验收版可手动同步，不启动下载。[个人订阅](src/feeds.rs) 按 Bangumi ID 导入带作品编号和标题的番剧，已订阅的作品保留原来源，片屿取消的作品不会被后续同步重新添加。个人订阅仅使用匹配的发布，不回写 AniBT 账号。需要改为公开源时，可在片屿取消后从日历重新订阅。

从日历和搜索创建的自动订阅同时查询 AniBT 和[蜜柑计划](https://mikanani.me/)。[蜜柑来源](src/feeds.rs) 按标题定位候选并核验 Bangumi ID，无法确认时跳过。旧订阅沿用原来源和集数偏移。[来源模块](src/feeds.rs) 按 AniBT 发布编号批量读取[做种统计](https://wiki.anibt.net/docs/tracker)，同分候选优先做种较多的版本。统计不可用时照常匹配。仅对 AniBT 官方种子检查和补充站点 Tracker。

Web 在「任务 → 运行记录」中展示订阅事件。订阅服务仍通过 qBittorrent 自动下载，独立的种子文件接口不再提供 Web 入口。

### 暂停番剧的入库核对

调度开启时，服务按检查间隔核对暂停番剧的本地文件，包括从 ANI-RSS 导入的停用记录。核对沿用原季目录和整理目录的识别规则，不查询发布源、不提交下载、不恢复订阅。已知结束集、末集已入库、范围内没有未忽略的缺集且没有进行中任务时，普通订阅显示「已完成」。升级和续订规则保持暂停。完成仅指订阅范围收齐，不代表整部作品停止播出。

[文档站](docs/)由 [Pages 工作流](.github/workflows/pages.yml)验证并发布。修改后运行 `python3 tests/check_site.py` 和 `node --check docs/site.js`。
