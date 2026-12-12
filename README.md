# 哔咔漫画 RESTful API

基于 Flask 的 PicaComic（哔咔漫画）RESTful API，支持 EdgeOne Pages、Vercel 和 VPS。
漫画源协议参照 [JUKOMU/PicaComic-Api-Java](https://github.com/JUKOMU/PicaComic-Api-Java)
的提交 `4858eac46177846c5f6c093028699bfc9250db92` 移植，直接由 Python 请求哔咔，部署时无需 Java 服务。
来源和 MIT 许可见 [第三方声明](docs/THIRD_PARTY_NOTICES.md)。

支持关键词搜索、漫画详情、完整章节分页、封面和正文图片代理；保留 JPEG / PNG / LVGL 8/9
图片处理、请求预算、并发限制及内存 / SQLite / Redis 缓存。漫画 ID 为字符串。

## 本地运行

```bash
python -m venv .venv
# 激活虚拟环境后：
pip install -r requirements.txt
cp .env.example .env
# 编辑 .env，配置 PICA_TOKEN，或 PICA_EMAIL + PICA_PASSWORD。
# 如不需要固定域名，删除 PUBLIC_URL，让服务按请求头生成图片 URL。
flask --app index run --host 0.0.0.0 --port 3003
```

Flask CLI 通过 `python-dotenv` 自动加载 `.env`。Windows PowerShell 复制文件可用
`Copy-Item .env.example .env`。也可以由平台注入环境变量，然后执行
`python cloud-functions/backend.py`。

```bash
python -m unittest discover -s tests -v
```

测试使用模拟 API 和生成的图片，不需要哔咔账号。

## 鉴权

搜索、详情、章节和未命中缓存的图片需要有效的哔咔登录。支持以下方式，按顺序选择：

1. 请求头 `Authorization: Bearer <pica-token>` 或 `Authorization: <pica-token>`。
2. 请求 Cookie `pica_token=<pica-token>`；也兼容 `token` / `authorization` Cookie。
3. 服务端环境变量 `PICA_TOKEN`。
4. 服务端环境变量 `PICA_EMAIL` 和 `PICA_PASSWORD`，自动登录并读取用户资料，确认成功后缓存会话。

账号登录的 Token 收到 401 后，服务端重新登录一次并重试。调用方提供的无效 Token 返回 401，
不会自动替换成服务端账号。未配置鉴权时返回 401；`/config` 和健康检查不需要登录。
`PICA_TOKEN` 过期时需更新；`PICA_EMAIL` / `PICA_PASSWORD` 支持自动续登。

不同调用方及服务端账号的元数据、图片缓存分别隔离。鉴权响应使用 `private, no-store`，
图片 URL 不包含 Token；客户端获取图片时仍需携带原鉴权，或使用已配置的服务端账号。
API 签名、Token、Cookie 不会发送到图片 fileServer。

## API

| 端点 | 返回内容 |
| --- | --- |
| `GET /config` | `PicaComic` 源配置，`type=pica`、`idType=string` |
| `GET /search/<keyword>/<page>` | `{page, has_more, results}`，页码从 1 开始 |
| `GET /album/<comic_id>` | 漫画标题、封面、作者、标签、首章页数、章节数和总页数 |
| `GET /album/<comic_id>/cover` | 封面图片 |
| `GET /image/cover/<comic_id>/cover.jpg` | 与详情和搜索响应中的封面 URL 对应 |
| `GET /photo/<comic_id>/chapter/<chapter>` | `{title, images: [{url}]}`，章节从 1 开始 |
| `GET /photo/<comic_id>/chapter/<chapter>/<page>.jpg` | 指定章节中的一页，页码从 1 开始 |
| `GET /image/episode/<comic_id>/<order>/<version>/<page>` | 章节列表生成的图片 URL，校验章节身份及图片内容版本 |
| `GET /health` | 服务存活和当前源名称 |
| `GET /health/runtime` | 图片处理器、缓存和协调状态 |
| `GET /debug/headers` | 脱敏请求头和解析出的公网地址 |

`/search/<keyword>` 默认第一页。搜索支持 `?sort=dd`（新到旧，默认）、`da`（旧到新）、
`ld`（喜欢数）、`vd`（浏览数）。关键词由 Flask 解码一次，中文关键词无需额外编码处理。

漫画 ID 使用哔咔 `_id` 字符串，例如 `507f1f77bcf86cd799439011`，原哔哩哔哩数字 ID 不可继续使用。
客户端章节编号按上游 `order` 升序排列，从 1 开始；实际图片请求使用上游章节 `order`。
章节索引和图片页均完整读取上游所有分页，分页期间章节身份变化返回 409，避免拼接错误章节。
`page_count` 保持为首章页数，`total_pages` 为全本页数。

### 图片参数

| 参数 | 说明 |
| --- | --- |
| `width` / `w` | 目标宽度，封面默认 200、正文默认 600，1–2047 |
| `quality` / `q` | JPEG 质量 / PNG 量化，1–100，默认 50 |
| `ifPNG` | `1` 时返回 PNG |
| `ifLVGL` | `1` 时返回 LVGL indexed-8 二进制，优先于 PNG |
| `lvgl` | `8` 或 `9`；未指定时按兼容的设备 User-Agent 选择 |

保留透明图片白底合成、尺寸响应头、`ETag`、`X-Cache` 和 `Content-Length`。
`PICA_IMAGE_QUALITY` 控制上游图片质量（`low` / `medium` / `high` / `original`，默认 `medium`）；
查询参数 `quality` 控制服务输出图片的编码质量。

## 部署

在部署平台设置 `PICA_TOKEN` 或 `PICA_EMAIL` + `PICA_PASSWORD`。
默认按上游 Java 项目的域名池尝试连接，网络失败或 5xx 时切换域名；
可用 `PICA_API_URL=https://your-api-host` 固定源，或用 `PICA_API_DOMAINS` 配置逗号分隔的 HTTPS 域名。
选择能够连通哔咔 API 和图片 CDN 的部署区域。

EdgeOne 的两个入口和 Vercel / Gunicorn 的根入口共享 `cloud-functions/backend.py`。
`PUBLIC_URL` 可指定公网地址与反向代理前缀；留空时识别 `Eo-Pages-Host` / `X-Forwarded-Host` / `X-Forwarded-Proto`。
完整环境变量、缓存和部署步骤见 [部署说明](docs/DEPLOYMENT.md)。

图片默认并发下载 4 张、每个进程同时处理 1 张，配额占满时最多排队 5 秒。
可通过 `IMAGE_CONCURRENCY`、`IMAGE_GLOBAL_CONCURRENCY`、`IMAGE_PROCESS_CONCURRENCY`、
`IMAGE_QUEUE_TIMEOUT_SECONDS` 调整；`/health/runtime` 可查看已生效的值。
已有部署需更新环境变量并重新部署，VPS 修改后重启服务。

## 许可

MIT。漫画内容版权归原作者和权利人所有，请遵守来源平台的使用规则。
