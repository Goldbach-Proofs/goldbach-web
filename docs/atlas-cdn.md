# 哥德巴赫引理全图的自动发布

适用于独立前端的哥德巴赫研究台。开关默认关闭。开启后，由 Web 进程的[后台发布线程](../deploy/web/atlas_cdn.py)读取公开看板快照。引理提交、审核和页面请求都无需等待 OSS。

## 从引理变动到地图更新

1. 引理公开、变更、撤下或证明通过后，现有业务会使看板缓存失效并刷新。发布线程每轮检查内存中的主研究台快照后等待 5 秒。首次启动或变更后缺少可用快照时，线程复用看板已有的后台刷新机制。同一版本已发布后，单纯的缓存到期不会触发额外的快照重建。
2. 发布线程只提取已公开的编号、路线、方向、角色、依赖、拆题来源及中英文命题。明确隐藏的引理和指向它的引用会被过滤。完整证明、分配状态、用户和会话信息不进入文件。
3. 每次变更最多生成三份 gzip JSON。公共图结构为一个有序数组，中文和英文各一个同序的字符串数组。发布线程按压缩字节的 SHA-256 命名对象。已经核验过的相同对象可复用。仅修改英文时只需上传英文文件，仅更新证明结果时无需上传。增加或删除引理会改变三份文件的顺序或长度，通常要重新上传三份。
4. 服务端先在内存中一次性发布三份压缩文件，概览中的 `atlas_origin` 仅表明整图可从同源读取，独立前端不会下载该版本。开启 CDN 后，[OSS 写入器](../deploy/web/oss_cdn.py)使用禁止覆盖的 PutObject，并从公网地址逐个回读。已有同名文件也须通过字节和响应头验证。三份都通过且当前公开结构仍匹配后，概览切换到 `atlas`。
5. 前端沿用 `GET /api/overview?lang=zh`，进入地图时按需下载图结构和当前语言，校验后展示。原有页面在前台通常每 120 秒刷新概览。若只有证明结果改变，客户端复用文件并更新位图。

### 版本格式

| 字段 | 含义 |
| --- | --- |
| `v` | 当前为数字 1 |
| `environment` | `staging` 或 `production` |
| `origin` | 为 `true` 时支持按内容摘要从同源获取文件 |
| `core`、`zh`、`en` | 三个 gzip 文件各自的 SHA-256，小写十六进制 |
| `count` | 三个数组的共同长度，等于同一概览的 `counts.published` |
| `proofs` | Base64 编码的证明状态位图。第 i 行对应字节 `i >> 3` 的位 `1 << (i & 7)`。置位总数等于 `counts.accepted` |

对象存放在网站已有的静态资源目录，按环境使用不同的授权范围。

| 概览中的 `environment` | CDN 地址 |
| --- | --- |
| `staging` | `https://static.goldbach.tech/assets/site/staging/atlas/v1/<sha256>.gz` |
| `production` | `https://static.goldbach.tech/assets/site/prod/atlas/v1/<sha256>.gz` |

结构行只包含 `id`、`route`、`program`、`role`、`parents` 和可选的 `originId`。每个文件上限为压缩后 8 MiB、解压后 64 MiB，最多 100,000 行。

### 只补齐少量新增引理

当新版仍在上传，且上一版已经完成 CDN 回读，后台可为**纯新增**生成一份补丁。最多新增 48 条，压缩后不超过 32 KiB，解压后不超过 256 KiB。只有旧引理的相对顺序、关系、双语文字等字段全部不变时才可使用。每次合并连续新增都会重新计算总量上限。撤下、修改、重排或超过上限时，前端等待新整图通过 CDN 校验。

- 概览只返回 `atlas`、`atlas_delta`、`atlas_origin` 中的一个，也可能暂时都没有。`atlas_delta` 的 `core`、`zh`、`en` 和 `base_count` 描述已验证的 CDN 底图。`count` 与 `proofs` 对应最新顺序，`delta` 为补丁压缩文件的 SHA-256。
- 前端先从 CDN 读取结构和所选语言，核对文件摘要、长度、字段和编号唯一性。成功后才按需发一次 `GET /api/atlas-delta?sha256=<delta>`。同一文件的并发下载会合并。补丁是 gzip JSON 数组，每一项包含结构字段、双语文本 `zh` 和 `en`，以及最新数组中从零开始的 `index`。插入位置严格递增，合并完成后再套用最新证明位图。
- 补丁由后台预先生成。接口只读当前公开版本的补丁，不接受整图摘要。新版 CDN 上传完成后，概览改回 `atlas`。正在下载旧底图的浏览器仍可补齐当前版本，公开内容一旦变化，旧补丁立即失效。

### 源站缓存

- `GET /api/atlas?sha256=<摘要>` 和 HEAD 只接受当前公开版本的 64 位小写十六进制摘要。接口复用内存中字节，不触发看板重建、任务分页、数据库聚合、JSON 编码、gzip 或 OSS 请求。图结构和两种语言合计只保留一套当前文件。正在上传的文件可临时保留至该次请求结束。
- ETag 直接使用文件摘要，`Cache-Control: public, no-cache, no-transform` 允许存储但每次须重新验证。先核对当前公开快照再处理 `If-None-Match`，命中时返回 304。撤下导致旧摘要不再匹配、看板被清空或超过允许的过期窗口时返回 404 和 `no-store`。请保留完整查询参数，不要给该路径设置忽略校验的边缘缓存。
- 哥德巴赫首页概览与 compact 目录复用各自快照的 JSON、gzip 和 ETag。同一响应首次生成时合并并发工作。语言、路线是否省略、可领取数、地图版本和证明状态都会影响概览缓存。目录根据清单是否命中、版本和编码复用，不按任意客户端哈希创建条目。任务分页继续实时读取展示人数。

### 失败与撤下

- 每个实例的地图准备任务和 OSS 上传独立运行，同时最多一个上传线程。两次启动上传至少间隔 15 秒。OSS 失败后等待从 15 秒逐步增加到 5 分钟，期间继续更新同源缓存。
- 哥德巴赫全图缺少已发布的 CDN 版本、文件下载失败或校验不通过时显示错误。不会自动重试、改用同源整图、请求目录或批量读取任务分页。用户可以手动重试 CDN，或切换到路线导览。
- 补丁失败时停止加载，等待正常概览刷新。其他研究台的分页逻辑不变。旧版前端可忽略新增字段。
- 撤下后，新的公开快照不会再引用该版本的旧结构。已经发布的不可变文件可能仍能通过历史地址读取。若要撤回历史内容，还需要根据发布记录独立清理 OSS 对象及 CDN 缓存。运行时账号不需要删除和刷新权限。

## 启用与验证

| `GOLDBACH_ATLAS_CDN` | `GOLDBACH_ATLAS_ORIGIN` | 行为 |
| --- | --- | --- |
| 0 | 0 | 默认关闭，独立前端的引理全图不可用 |
| 0 | 1 | 仅启用源站内存缓存，供独立检查，前端不展示全图 |
| 1 | 任意 | 启用 CDN 发布、受限增量及同源缓存 |

仅使用源站时，可在现有 Web 环境设置对应开关和正确的 `PUBLIC_ORIGIN`，无需执行下面的 OSS 授权、CDN 设置步骤。用 `/api/overview?lang=zh` 检查 `atlas_origin`，使用其中的摘要核对同源文件和 304。上线后观察 `atlas` 和 `atlas_delta` 路由组、源站带宽、P95 和 429/5xx。

1. 同步宿主机上安装的 Compose 模板。预发使用 [compose.yaml](../ops/compose/compose.yaml)，生产使用 [compose.prod.yaml](../ops/compose/compose.prod.yaml)。控制器用宿主机模板创建下一版本的容器，合并代码本身不会替换该模板。
2. 在 Web 容器现有的凭据目录中挂载专用 `oss-atlas.json`，或使用本环境已有的 OSS 配置或实例角色。北京桶 `goldbach-web` 的写入身份只需对应的 `assets/site/staging/atlas/v1/*` 或 `assets/site/prod/atlas/v1/*` 的 `oss:PutObject`。CDN 回源角色需要相应目录的读取权限。
   - 预发也可将 `STAGING_ATLAS_OSS_ENV_FILE` 设为预发 OSS 配置文件的绝对路径。Compose 在创建 Web 容器时以 raw 模式注入该文件的全部变量。只使用 root 管理、权限为 0600、只含预发 OSS 设置的文件。留空时不注入。停用时清空这个路径并重建容器。
   - 生产沿用生产 Web 的 OSS 环境。不要向预发分发生产凭据。
3. CDN 需提供原始 gzip 字节，设置 `Content-Type: application/octet-stream`，不设置 `Content-Encoding`，缓存策略为 `public, max-age=31536000, immutable`。允许对应站点的跨域 GET。预发与生产的 `PUBLIC_ORIGIN` 分别为 `https://staging.goldbach.tech` 和 `https://www.goldbach.tech`。本地跨域调试也需匹配允许的来源。自定义 CSP 如限制 `connect-src`，需允许 `https://static.goldbach.tech`。
4. 先在预发服务器环境设置 `GOLDBACH_ATLAS_CDN=1`，通过正常 CI 部署流程重建 Web 进程。用 `/health` 核对 `site_revision`，待首轮发布完成后检查概览中的 `atlas`。首次打开地图应只看到两次地图文件下载，且没有额外的目录和分页访问。核对一次正常的公开变更，检查 `count` 和相应哈希同步更新。
5. 预发通过后再按同样流程开启生产。观察上传失败日志、地图目录与分页请求量、概览 P95、CPU 和带宽。回退时将两个开关均设回 `0` 并按原发布流程重建进程，全图会暂时不可用，路线导览和其他功能仍可使用，无需数据库迁移。

本地测试使用模拟存储，无需云端权限。

```sh
python3 -B -m unittest tests.site.test_atlas_cdn tests.site.test_atlas_oss tests.site.test_atlas_origin tests.research.test_board_read_perf
```
