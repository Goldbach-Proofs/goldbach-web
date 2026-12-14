# 独立前端的页面数据接口

[goldbach-frontend](https://github.com/Goldbach-Proofs/goldbach-frontend) 通过同源的 `/api/frontend/` 读取 JSON。以下接口都支持 GET 与 HEAD，`lang` 可选 `zh` 或 `en`，默认 `zh`。展示文本交给 React 以纯文本或数学公式渲染。链接使用站内路径或 HTTP(S) URL。

## 接口

| 路径（相对 `/api/frontend/`） | 返回内容 |
| --- | --- |
| `site` | `lang`、交流与报名二维码 `groups`、署名 `credits`、已审核单位和赞助方 `walls`、备案 `filing`、公开的 `proofmesh_url` 和捐赠板文案 `donations`。关闭捐赠板时 `donations` 为 `null`。 |
| `account` | 当前浏览器的账号入口 `label`、`url`。已登录时另有 `name` 和 `avatar_url`。只读预览可返回 `url: null`。 |
| `problems` | 按页面顺序排列的公开研究台 `items`，每项含 `slug`、`title`、`formula`、`question` 和 `preview`。 |
| `desks/<slug>` | 目录卡片字段、`summary`、`background`、参考链接 `materials`、参与提示词 `prompt` 和路线 `routes`。部分研究台有 `baseline`。若 `preview` 为真，只展示预览文案，跳过任务请求。 |
| `community` | 审核通过且链接有效的社区投稿 `items` 和投稿入口 `submit_url`。每项含 `title`、`description`、`purpose`、`url`、`author`。 |
| `research-changes` | 每页至多 20 条，最新在前。每项含 `at`、`title`、`url`，有 CI 记录时附 `actor` 和 `run_url`。用返回的 `previous_end`、`next_end` 作为查询参数 `end` 翻页，`null` 表示已到边界。 |
| `donations` | 公开展示行 `items` 及 `page`、`pages`、`total`、`empty`、`count_label`、`more_label`、`empty_title`、`empty_text`。支持 `tab=today\|month\|all`、`page=1..999` 和至多 40 字符的昵称查询 `q`。默认读取今日第一页，昵称查询仅在 `all` 生效。 |

子研究台的每条路线含 `id`、`title`、`description`、任务数 `total`、反证说明 `refutations` 和下游链接 `feeds`。主研究台使用 `/api/overview` 的研究图，`desks/goldbach` 的 `routes` 为空。任务、榜单与核验记录沿用根路径或 `/problems/<slug>/` 下的既有 API。原 `/api/donations` 仍返回 `html`，供现有网页使用。

## 缓存与可见性

- 代理应保留 Host、查询参数和账号请求的 Cookie。账号响应使用 `Cache-Control: private, no-store` 和 `Vary: Cookie`，不得共享缓存。其余接口独立于登录状态，支持 ETag 再验证。捐赠分页可缓存 20 秒。
- 捐赠行只有公开昵称、头像首字、匿名标记、展示金额和可选时间、说明或公开留言。隐藏金额时 `amount` 为 `null`。匿名捐赠者从昵称搜索中排除。订单标识、原始备注、个人账号标识不进入响应。
- 非法、重复或未支持的查询参数返回 400。隐藏或不存在的研究台返回 404，关闭的捐赠板也返回 404。目录可见性读取失败返回 503。错误响应带 `error` 字段，客户端应尊重该结果。旧版 web 对未识别的 API 路径返回 404 和空对象 `{}`。

## 联调

用 `python -m unittest tests.test_frontend_api` 运行接口测试。独立前端的 `GOLDBACH_BACKEND` 指向本地 web 服务时，Vite 会转发这些同源请求。填写实际端口后可直接核对响应。

```sh
curl -i "$GOLDBACH_BACKEND/api/frontend/problems?lang=zh"
curl -i "$GOLDBACH_BACKEND/api/frontend/desks/goldbach?lang=en"
curl -I "$GOLDBACH_BACKEND/api/frontend/account?lang=zh"
```
