# 媒体订阅服务

独立 Python 服务，通过片屿现有 Web、Mac 和 iPhone 管理。客户端只连接片屿。片屿通过固定的服务地址和令牌转发操作，不持有下载器密码。此服务不提供单独的客户端。

## 本地验收

打开 [片屿订阅](http://127.0.0.1:18879/subscriptions)。如已停止，双击本目录的「打开验收版.command」。验收使用独立片屿进程和本机订阅副本，不连接生产数据库。仅允许管理副本和读取资源，调度线程、下载器和整理入口均关闭。其他依赖生产媒体库的片屿页面没有数据。模拟检查会请求真实 RSS，搜索优先请求 AniBT 公开接口，服务异常时回退到 Bangumi。目录清单是导入时的快照。

## 一键订阅

在添加订阅中选择番剧，点新番日历或搜索结果中的海报、加号即可订阅。时间表按北京时间滚动展示七天，使用 AniBT 的放送时刻和集数，缺失时标为待公布。周历不可用时回退到 Bangumi。海报墙可查看上一季、当季、下一季的 TV 动画。切换季度时保留所选视图。上一季和下一季的时间表按星期展示，不显示本周日期和实时倒计时。点击海报或右上角加号订阅，已订阅时点击勾直接取消，保留已入库文件。优先显示简体中文，保留原名供检索。缺少中文名时可通过 MYMEDIA_TRANSLATION_URL 和 MYMEDIA_TRANSLATION_TOKEN 对接片屿翻译服务，翻译不可用时保留原名。少量作品使用本地暂译。

新订阅优先选择简中高清单集，其次选择其他中文、外语字幕或无字幕版，支持 1080p 和 2160p。使用 ffprobe 确认实际视频高度。字幕标记只影响排序，随片外挂一并交付。旧订阅保留原始配置，独立的字幕语言与封装标签改为加分项，其他匹配规则照常生效。

片屿开启 MYMEDIA_AUTO_IMPORT 和 MYMEDIA_AUTO_CAPTION_REVIEW 后，监听到新视频时自动检查中文内封、外挂和硬字幕，按需从外语字幕翻译或从音轨转写翻译。在线字幕可配置 MYMEDIA_SUBTITLE_MIRROR 或 MYMEDIA_OPENSUBTITLES_API_KEY。刮削复用媒体库原有来源设置。

视频和外挂字幕进入片屿监听的媒体目录后，由片屿执行扫描、自动整理和刮削。需启用该库的目录监听、自动入库和元数据来源。验收模式不执行这些写入。

## 模块

- subscriptions/model.py 定义通用订阅字段和番剧规则、ANI-RSS 导入、正则、偏移及版本排序。
- subscriptions/summary.py 统一生成作品、媒体类型、进度、更新时间与状态。当前下载来源仅实现番剧。新增类型需注册自己的搜索、匹配与入库逻辑。
- subscriptions/anibt.py 对接 [AniBT 公开接口](https://wiki.anibt.net/docs/open-api)，使用季度、标题、条目编号、字幕组和系列集数对照表，支持同站 RSS 地址变更、条件请求和限流退避。自动订阅在应用系列编号对照表后再核对多组发片时间。旧订阅保留原有集数偏移。
- subscriptions/calendar_feed.py 从公开周历补充本周具体播出集数。
- subscriptions/providers.py 管理 Bangumi 发现和 AniBT 来源。自定义来源支持 HTTPS RSS 2.0。
- subscriptions/engine.py 负责检查、提交、恢复、补集、续订和消息。当前为单进程、单写入者。状态文件包含订阅地址，备份应按敏感数据保管。
- subscriptions/io.py 对接 qBittorrent，使用独立暂存路径。验证单视频后优先硬链接，跨文件系统复制。自动升级默认关闭，只有此服务管理且身份未变的原文件可以替换。字幕冲突或多视频任务转人工处理。回滚仅恢复上一版视频。
- subscriptions/app.py 提供 JSON 接口。媒体文件进入目标目录后由片屿目录监听继续处理。入库成功不代表片屿已完成刮削或实际播放。

## 上线前字幕验收

生产切换前需在片屿服务端接入字幕镜像或 OpenSubtitles 密钥，使用授权样片核对真实下载、翻译、音轨转写和刮削。隔离测试使用本地镜像及翻译替身。验收副本不会提交实际下载，不能代替生产来源验证。

## 部署条件

Python 3.12 以上，uv、ffprobe。运行测试用 uv run python -m pytest。Docker 构建使用 compose.yaml，服务用户必须可写 data、媒体库及独立下载暂存目录。LIBRARY 和 STAGE 两个不同挂载点都检查 .media-subscriptions-root 标记。QB_STAGE 对应 qBittorrent 看到的同一暂存目录。QB_URL、QB_USER、QB_PASSWORD 由环境提供。TOKEN 最少 16 字符。WEBHOOK 可选，按 JSON POST 发送 title、text、body。不要把该服务或未认证的片屿端口公开到公网。

片屿端设置 MYMEDIA_SUBSCRIPTIONS_URL 和 MYMEDIA_SUBSCRIPTIONS_TOKEN。未配置时订阅页显示连接提示。切换工具 cutover.py 只在 Docker 宿主使用，默认仅预检。生产切换尚未执行。须先实测 qBittorrent 路径、通知和回滚，停用旧 Compose 自动启动项，避免两个调度器同时写入。验收副本不能直接用于生产。

## AniBT 与蜜柑

片屿 Web 打开「设置 → 订阅」，在「AniBT 个人订阅」粘贴[个人 RSS 完整链接](https://wiki.anibt.net/docs/open-api/rss-subscriptions)。Apple 客户端入口为「设置 → 订阅 → AniBT 个人订阅」。只在本机或受信任的 HTTPS 连接中使用。私人凭证单独保存在状态文件同目录的同名 .anibt 文件，权限为 0600，导出订阅不含凭证。断开会删除凭证并暂停由个人 RSS 导入的作品，保留已入库文件。此连接为整台订阅服务器共享。

个人 RSS 仅返回最近匹配的发布，默认 50 条，可使用链接的 limit 参数指定 1 到 200 条。连接时读取一次，开启调度后按检查间隔同步。验收版可手动同步，不启动下载。subscriptions/personal.py 按 Bangumi ID 导入带作品编号和标题的番剧，已订阅的作品保留原来源，片屿取消的作品不会被后续同步重新添加。个人订阅仅使用匹配的发布，不回写 AniBT 账号。需要改为公开源时，可在片屿取消后从日历重新订阅。

从日历和搜索创建的自动订阅同时查询 AniBT 和[蜜柑计划](https://mikanani.me/)。subscriptions/mikan.py 按标题定位候选并核验 Bangumi ID，无法确认时跳过。旧订阅沿用原来源和集数偏移。subscriptions/torrents.py 按 AniBT 发布编号批量读取[做种统计](https://wiki.anibt.net/docs/tracker)，同分候选优先做种较多的版本。统计不可用时照常匹配。仅对 AniBT 官方种子检查和补充站点 Tracker。

Web 的「更多操作 → 下载任务」可填写 AniBT 番剧或其他类的发布网址、rel_ 或 orel_ 编号、磁力链接，保存 .torrent 文件。磁力转换只提交 xt 标识。此入口不向下载器添加任务。自动调度只处理番剧，其他类资源不会作为番剧入库。
