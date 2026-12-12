# 三平台部署

核心路由在 `cloud-functions/backend.py`，哔咔协议在 `cloud-functions/pica.py`，图片处理及缓存
在 `cloud-functions/runtime.py`。根 `index.py` 提供 Vercel / Gunicorn 入口；EdgeOne 两个入口转发同一个 WSGI 应用。
所有平台只需 Python，无需额外启动 Java 服务。

## 漫画源配置

至少配置一种服务端鉴权，或由每个调用方携带自己的哔咔 Authorization Token / `pica_token` Cookie：

| 环境变量 | 说明 |
| --- | --- |
| `PICA_TOKEN` | 已有哔咔 Token；优先于服务端账号，过期需更新 |
| `PICA_EMAIL` / `PICA_PASSWORD` | 自动登录账号；两项同时设置，401 后自动重新登录一次 |
| `PICA_API_URL` | 可选，固定 HTTPS API 源，不能有路径、查询参数或账号信息 |
| `PICA_API_DOMAINS` | 可选，按顺序尝试的 API 域名，逗号分隔；配置 `PICA_API_URL` 后忽略此项 |
| `PICA_IMAGE_QUALITY` | `low` / `medium` / `high` / `original`，默认 `medium` |
| `PUBLIC_URL` | 可选，公网 URL，可含代理前缀 |

默认域名池来自参考 Java 项目的固定提交，连通性取决于部署网络。
每次 API 请求按实际路径和查询串生成 HMAC-SHA256 签名。网络失败 / 5xx 尝试下一个源，
401 / 403 / 404 / 429 保留对应状态，不通过切换域名隐藏业务错误。
图片使用 `fileServer/static/path` 下载，不转发 API 鉴权。原 Bilibili Cookie / CPX / buvid 逻辑已移除。

调用方和服务端账号、域名池及上游图片质量进入缓存身份，凭据只以哈希参与缓存键。
自动登录的 Token 保存在配置的缓存中，账号密码不持久化到缓存值。
缓存路径应只允许服务进程访问。鉴权响应一律 `private, no-store`，CDN 应跳过缓存读写。

## 本地 / VPS

安装 Python 3.12 或兼容版本，创建虚拟环境并安装 `requirements.txt`。复制 `.env.example` 为 `.env`
后填写账号或 Token。Flask CLI 自动读取 `.env`：

```bash
flask --app index run --host 0.0.0.0 --port 3003
```

Linux VPS 使用 Gunicorn；可让进程管理器注入 `.env` 中的变量，或使用 python-dotenv 包装启动：

```bash
dotenv -f .env run -- gunicorn -c gunicorn.conf.py index:app
```

PM2 配置 `ecosystem.config.js` 使用 `dotenv` 命令读取根目录 `.env`。
从项目根目录运行 `pm2 start ecosystem.config.js`。若 `.env` 未设置固定域名，`PUBLIC_URL` 留空即可。

持久 VPS 设置 `CACHE_DB=./data/cache.sqlite3`，多个 worker 共用；Serverless 留空，
使用暖实例内存协调。可选 `REDIS_URL` 用于跨实例元数据 / 成品 / 会话 / 租约；Redis 使用
`noeviction`。默认 namespace 为 `pica`，与原 Bilibili 缓存隔离。

Nginx 转发到 `127.0.0.1:3003`，传递 Host / X-Forwarded-Host / X-Forwarded-Proto，读超时至少 25 秒。

## Vercel / EdgeOne

Vercel 使用根 `index.py`；EdgeOne 使用 `cloud-functions/index.py` 和 `cloud-functions/[[default]].py`。
在平台环境变量中设置鉴权；`CACHE_DB` 留空，不依赖持久磁盘。选择可以访问哔咔 API 和图片 CDN 的区域。
`vercel.json` 中超时为 60 秒，`edgeone.json` 中为 120 秒，应用默认请求预算 16 秒。
章节较多、首次需要多页 API 请求时可适当增大 `REQUEST_BUDGET_SECONDS`，保持小于平台超时。

部署后检查 `/health`、`/health/runtime` 和 `/config`，再用有效 Token 验证搜索、详情及图片。
自动化回归使用模拟上游；平台网络和真实账号链路仍需部署环境验证。

## 资源和缓存限制

默认同时下载 4 张图片，每个进程同时解码 / 缩放 / 编码 1 张，下载阶段可以重叠。
本地或共享配额占满时最多排队 5 秒；处理阶段另有最多 5 秒的等待，两段都受请求总预算限制。
缓存命中直接返回，相同图片的并发请求仍只下载和处理一次。

| 环境变量 | 默认值 | 作用 |
| --- | --- | --- |
| `IMAGE_CONCURRENCY` | `4` | 每个进程中下载及等待处理的冷图片数量上限 |
| `IMAGE_GLOBAL_CONCURRENCY` | `8` | 共享缓存中的冷图片数量上限；没有 SQLite / Redis 时仅在当前进程内生效 |
| `IMAGE_PROCESS_CONCURRENCY` | `1` | 每个进程中同时解码及编码的图片数量上限，单独控制大图内存峰值 |
| `IMAGE_QUEUE_TIMEOUT_SECONDS` | `5` | 下载配额、处理配额各自的最长等待秒数，仍受请求预算限制 |
| `WEB_WORKERS` / `WEB_THREADS` | `2` / `8` | 仅 Gunicorn / VPS 的 worker 数和每个 worker 的请求线程数 |

EdgeOne 在环境变量中设置前四项并重新部署，`WEB_WORKERS` / `WEB_THREADS` 不控制平台运行时。
如果已有 `IMAGE_CONCURRENCY=1` / `IMAGE_GLOBAL_CONCURRENCY=2`，需要覆盖旧值。
部署后检查 `/health/runtime` 返回的 `image_concurrency`、`image_global_concurrency`、
`image_process_concurrency`、`image_queue_timeout_seconds`，确认实际加载的配置。
应用配额只限制同时进入应用的请求；客户端也需要并发请求图片，串行下载不会自动变成并行。

内存缓存默认 64 MiB / worker，磁盘内容缓存 512 MiB。
SQLite 事务原子提交、90 秒所有者租约、TTL 和容量淘汰；实际磁盘还包含 WAL / 空闲页。
共享协调异常返回 503，避免不受限回源。默认下载限制 20 MiB、解码限制 3200 万像素、响应限制 4 MiB。
`MEMORY_CACHE_BYTES`、`DISK_CACHE_BYTES`、`REQUEST_BUDGET_SECONDS`、`MAX_DOWNLOAD_BYTES`、
`MAX_IMAGE_PIXELS`、`MAX_OUTPUT_BYTES` 可覆盖默认值。

图片成品缓存命中优先于章节元数据与上游解析。正文按章节 ID 和有序图片路径生成内容版本，
分页过程中章节 ID / 页数变化返回 409。图片处理继续支持 JPEG / PNG / LVGL 8/9，
透明白底、LVGL 宽高不超过 2047、完整 Content-Length 和尺寸响应头。
