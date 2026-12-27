# 独立前端的页面数据接口

[goldbach-frontend](https://github.com/Goldbach-Proofs/goldbach-frontend) 通过同源的 `/api/frontend/` 读取 JSON。以下接口都支持 GET 与 HEAD，`lang` 可选 `zh` 或 `en`，默认 `zh`。展示文本交给 React 以纯文本或数学公式渲染。链接使用站内路径或 HTTP(S) URL。

## 接口

| 路径（相对 `/api/frontend/`） | 返回内容 |
| --- | --- |
| `site` | `lang`、交流与报名二维码 `groups`、署名 `credits`、已审核单位和赞助方 `walls`、备案 `filing`、公开的 `proofmesh_url` 和捐赠板文案 `donations`。关闭捐赠板时 `donations` 为 `null`。 |
| `account` | 当前浏览器的账号入口 `label`、`url`。已登录时另有 `name` 和 `avatar_url`。只读预览可返回 `url: null`。 |
| `my-proofs` | 当前账号已通过权威核验的题目分页 `items` 及 `state`、`handle`、`fetched_at`、`accepted_count`（全部已通过数）、`total`（筛选后总数）、`page`、`limit`、`pages`、`stats`（全量统计：`accepted`、`desks`、`points`、`highest`、`grades`、`desk_counts`）。默认每页 200 条，`limit` 最大 200；支持 `page`、`grade=all\|UR\|SSR\|SR\|R\|N\|EX\|C\|none`、`desk`、`sort=recent\|grade\|power\|alpha`、`q`（至多 200 字符）。不传 `handle` 时按知乎会话绑定的 GitHub 账号读取，`state` 为 `ready`、`link`（已登录未绑定）或 `login`；传 `handle` 时按公开记录读取，`state` 为 `public`。每项含题号、研究台、模块、等级、题面与提交信息。 |
| `problems` | 按页面顺序排列的公开研究台 `items`，每项含 `slug`、`title`、`formula`、`question` 和 `preview`。 |
| `desks/<slug>` | 目录卡片字段、`summary`、`background`、参考链接 `materials`、参与提示词 `prompt` 和路线 `routes`。部分研究台有 `baseline`。若 `preview` 为真，只展示预览文案，跳过任务请求。 |
| `community` | 审核通过且链接有效的社区投稿 `items`、投稿入口 `submit_url` 和翻页游标 `next_cursor`。每项含 `title`、`description`、`purpose`、`url`、`author`。 |
| `research-changes` | 每页至多 20 条，最新在前。每项含 `at`、`title`、`url`，有 CI 记录时附 `actor` 和 `run_url`。用返回的 `previous_end`、`next_end` 作为查询参数 `end` 翻页，`null` 表示已到边界。 |
| `donations` | 公开展示行 `items` 及 `page`、`pages`、`total`、`empty`、`count_label`、`more_label`、`empty_title`、`empty_text`。支持 `tab=today\|month\|all`、`page=1..999` 和至多 40 字符的昵称查询 `q`。默认读取今日第一页，昵称查询仅在 `all` 生效。 |

子研究台的每条路线含 `id`、`title`、`description`、任务数 `total`、反证说明 `refutations` 和下游链接 `feeds`。主研究台使用 `/api/overview` 的研究图，`desks/goldbach` 的 `routes` 为空。任务、榜单与核验记录沿用根路径或 `/problems/<slug>/` 下的既有 API。原 `/api/donations` 仍返回 `html`，供现有网页使用。

## 社区投稿翻页

首屏请求 `GET /api/frontend/community?lang=zh`。每页按 ID 降序读取至多 24 条已审核记录，过滤无效链接后页面可能不足 24 条。若 `next_cursor` 为字符串，将其原样传给下一次请求的 `before` 参数，如 `GET /api/frontend/community?lang=zh&before=125`。当游标为 `null` 时停止，旧版本响应缺少此字段时也停止。新增或撤下作品不会改变已有游标的位置。每页重新核对审核状态。

## 缓存与可见性

- `my-proofs` 按 GitHub 用户名（不区分大小写）合并新提交与旧研究台核验通过的 `prove`、`cut`。旧记录要求原台、当前台和任务均公开，且题面哈希匹配；同题同类型优先展示新提交，否则只取最新旧记录。结果按页返回（默认每页 200 条，上限 200 条）；`stats` 与贡献者战绩分享卡保持一致（通过引理、研究台、积分、等级计数和最高等级均按战绩分享口径计算，旧研究台 cut 等不计入分享卡引理的内容也不会进入列表统计）。旧记录带 `submission.legacy: true`，`submission.id` 为展示用的 `legacy:研究台:run_id`，并非提交查询凭据。旧积分和耗时等未核实字段用 0 占位，不代表实际获奖积分。
- 代理应保留 Host、查询参数和账号请求的 Cookie。账号与 `my-proofs` 响应使用 `Cache-Control: private, no-store` 和 `Vary: Cookie`，不得共享缓存。其余接口独立于登录状态，支持 ETag 再验证。捐赠分页可缓存 20 秒。
- 捐赠行只有公开昵称、头像首字、匿名标记、展示金额和可选时间、说明或公开留言。隐藏金额时 `amount` 为 `null`。匿名捐赠者从昵称搜索中排除。订单标识、原始备注、个人账号标识不进入响应。
- 非法、重复或未支持的查询参数返回 400。隐藏或不存在的研究台返回 404，关闭的捐赠板也返回 404。目录可见性读取失败返回 503。错误响应带 `error` 字段，客户端应尊重该结果。旧版 web 对未识别的 API 路径返回 404 和空对象 `{}`。

## 读请求与数据更新

- 站点只在进程内缓存公开署名和单位标识，最长 5 秒。两个查询共用一次连接池借用，审核、编辑、排序提交成功后清除当前站点的缓存。语言、备案域名和限时邀请按请求处理。
- 总榜按工作区在进程内构建 SQLite 内存汇总表，昵称搜索、分页和不同语言共用。表里不保留订单号、用户 ID、匿名昵称或隐藏金额。订单确认、更正、退款及昵称同步和 `afdian_sync` 表里的 `supporters_revision` 在同一事务内提交。版本变化后的首个读取负责重建，其余读取等待同一次重建。对旧版写入和外部导入，汇总表最长保留 20 秒。无需新增持久表。
- 目录和单桌路线读取先短暂等待现有连接，竞争持续时使用控制平面的备用只读连接。写事务内的读取仍然使用本事务，目录和详情不缓存可见性判断。

## 联调

哥德巴赫全图通过 `/api/overview` 的 `atlas` 或 `atlas_delta` 确定 CDN 底图及最新证明位图。仅在已验证底图且概览明确提供少量新增时，读取一次 `/api/atlas-delta?sha256=<摘要>`。下载失败或仅有 `atlas_origin` 时不回源取整图。见[全图发布与增量格式](atlas-cdn.md)。

用 `python -m unittest tests.site.test_frontend_api tests.site.test_frontend_my_proofs` 运行接口测试。独立前端的 `GOLDBACH_BACKEND` 指向本地 web 服务时，Vite 会转发这些同源请求。填写实际端口后可直接核对响应。

```sh
curl -i "$GOLDBACH_BACKEND/api/frontend/problems?lang=zh"
curl -i "$GOLDBACH_BACKEND/api/frontend/desks/goldbach?lang=en"
curl -I "$GOLDBACH_BACKEND/api/frontend/account?lang=zh"
```
