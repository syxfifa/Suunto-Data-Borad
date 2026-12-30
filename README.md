# Suunto Data Borad

Suunto Data Borad 是运行在 NAS、PVE 或 Linux 主机上的自托管个人运动看板。它通过官方 Suunto MCP 只读同步运动活动、睡眠、恢复、日常活动和保存路线，并将记录持久化在本地 SQLite，提供面向专业训练者的体能/负荷/恢复分析与本地训练日志。网页采用「深空遥测」暗色 HUD 主题，适配手机、平板与桌面。

当前版本 **V1.0.50** · 默认端口 **7383** · 时区 **北京时间（Asia/Shanghai）**

## 在 NAS 上部署

1. 在 NAS 的 Docker 管理界面创建一个 Compose 项目，选择项目目录。
2. 将仓库的 [docker-compose.yml](docker-compose.yml) 粘贴到项目配置并启动。Compose 会直接拉取 `jjsyx123/suunto-data-borad:latest`。
3. 在同一内网用浏览器打开 `http://NAS的IP:7383`（例如 `http://192.168.1.20:7383`）。

使用 SSH 部署时，在 Compose 项目目录执行：

```sh
docker compose pull app
docker compose up -d
docker compose ps
```

项目仅运行单个 `app` 容器（`suunto-data-borad`），无需 `.env`、Grafana 或独立数据库容器。`./suunto-storage:/data` 将全部数据保存在宿主机目录，镜像启动时自动初始化目录权限，并以非 root 用户（UID/GID `10001:10001`）运行服务。请通过 NAS 防火墙将端口限制在可信内网。

### 在内网通过 HTTP 使用访问密码

仓库提供的 Compose 已在 `services.app` 下开启 HTTP 密码访问（HTTP 流量为明文传输，请仅在可信内网使用）：

```yaml
    environment:
      SUUNTO_ALLOW_HTTP_PASSWORD: "1"
```

访问 **设置 → 维护 → 访问控制**，确认显示「已允许 HTTP 密码访问」后设置 12–128 位密码并启用，之后使用用户名 `suunto` 登录。若仅允许通过 HTTPS 使用密码，移除 `SUUNTO_ALLOW_HTTP_PASSWORD` 后重新部署即可。

## 连接 Suunto

1. 在看板首页点击 **连接 Suunto**，在同一浏览器内登录并同意授权。
2. 授权完成后浏览器会返回设置页并自动开始同步（默认先拉取近 28 天）。
3. 在 **设置 → Suunto 连接与同步** 查看实时进度；活动入库后可直接点击 **查看已同步活动**。

看板在发起授权时自动注册 OAuth 客户端并按当前访问地址生成回调。若通过反向代理访问，请从长期使用的 HTTPS 地址进入，并将代理 IP 加入 `FORWARDED_ALLOW_IPS`。已有数据的实例重新授权时请登录原 Suunto 账号；不同账号请使用独立的 Compose 项目目录、数据目录、容器名与端口。

## 核心功能与页面

| 页面 | 功能亮点 |
| --- | --- |
| **概览** | • **智能默认复盘日与今日宽限**：今日尚未同步到睡眠、恢复或活动且昨日已有数据时自动展示昨日并提示，同步到今日任意数据后自动切回；在同步周期内以最近成功同步时刻作为今日截止，避免刚过 1 分钟误报未同步。<br>• **昨夜与晨间**：身体资源圆环、跨夜醒来日归集睡眠时长（含自适应纵轴近 7 天迷你曲线）、睡眠质量半圆仪表盘、睡眠阶段分解条，以及 HRV / 静息心率 **14 天中位基线偏离**。<br>• **当日与本周训练**：距离 / 时长 / TSS 三色指标卡（配竖向分段条与滚动 7 天迷你曲线）、右侧内嵌 **滚动 7 天渐变柱状图与趋势折线**、多项目混合周拆解，以及支持距离/时长/爬升与限定运动类型的 **多维度周目标**。 |
| **训练趋势** | • 日/周维度距离、时长、TSS 柱图，点击柱子可下钻活动列表。<br>• **进阶分析**（支持 84 天历史预热）：**PMC 体能/疲劳/状态（CTL / ATL / TSB）**、**心率区间 80/20 极化分布（Z1–Z2 / Z3 / Z4–Z5）**、**单一运动有氧效率趋势（EF = 速度 ÷ 均心率）** 与 **ACWR**。<br>• **周期对比（近 4 周 vs 前 4 周）** 与 **历史个人里程碑**（全历史单次最长距离/最大爬升/最长时长/最高负荷及单周最高时长/爬升，支持一键直达对应活动或周明细）。<br>• 周报与月报切换，周报可展开每周分项目运动构成。 |
| **运动活动** | • 支持快捷日期、自定义日期、运动类型、最短距离/时长/TSS、**训练标签**、**装备/跑鞋**筛选与排序，关键词搜索同步覆盖活动名称、描述与本地训练笔记。<br>• 自动统计已登记装备的 **累计里程与使用次数**，点击即可筛选对应装备的全部活动。<br>• **活动详情页**展示 Suunto 实测指标、区间图、**较近 90 天同类均值微对比**（配速/均心率/EF），以及仅存于本地 SQLite 的 **本地训练日志**（快捷标签、装备/跑鞋、体感 RPE 1–10、训练笔记）。 |
| **运动对比** | 在活动列表勾选两条同类活动，或按名称与日期搜索选择 A / B，支持一键交换 A/B 并直观呈现配速、时长、距离、爬升、心率与 TSS 差值。 |
| **睡眠与恢复** | 跨夜睡眠按醒来日期归集（缺醒来时间时按入睡时间加时长推算），总时长合并当日晚睡与午睡，并在「单日复盘」与「睡眠记录」表中严格依据 Suunto 原生字段（`IsNap` / `SleepType`）区分晚睡与午睡。自动识别睡眠阶段、质量、HRV 与静息心率并展示 14 天个人基线，缺失日期留空不造假。 |
| **日常活动** | 按来源与日/周/月查看步数与日常能量（kcal），支持设置每日步数目标，周/月柱图自动标注有效天数。 |
| **保存路线** | 按名称、类型、距离或更新时间筛选，预览 Suunto 位置点并复制坐标，支持 OpenStreetMap 或可选高德地图底图。 |

**常用视图与数据状态。** 训练趋势与运动活动页支持「记住此视图」（保存于当前浏览器）。页面严格区分「已确认无活动（0）」「同步未完成（本地小计）」与「缺字段（`—`）」；若检测到失败窗口可直接跳转到设置页单窗口重试。

## 同步、导出与备份

### 同步与诊断

- **常规同步**：默认每 30 分钟自动增量同步（可在 **设置 → 同步频率** 调整），恢复数据采用 12 小时重叠，睡眠窗口对齐自然日 00:00，并在触发 Suunto 429 限流冷却时立刻早退避免连锁失败。
- **同步更早历史**：在 **设置 → Suunto 连接与同步 → 同步更早历史** 可一键扩展至近 90 天、近一年或指定日期，自动跳过已完整覆盖时段并优先拉取运动、睡眠与日常活动。
- **24/7 原始字段体检与失败窗口**：在 **设置 → 同步详情与诊断** 可查看最近睡眠/恢复记录的脱敏字段键名与识别状态（不含个人数值），并管理或重试待修复窗口。

### 导出 CSV

在活动列表点击 **导出或分享当前筛选** 或进入 **设置 → 导出数据**，支持沿用运动类型、关键词、训练标签、装备及阈值筛选。所有导出均已防护电子表格公式注入。

| 格式 | 适用场景 |
| --- | --- |
| 分享 CSV | 分享统计，保留日期与可用指标，严格省略名称、坐标、设备来源、记录编号、本地训练日志与原始 JSON。 |
| 完整分列 CSV | 个人表格分析，包含记录编号、名称、完整时间、指标列及本地训练日志（`tags`、`gear`、`rpe`、`note`）。 |
| 原始 CSV | 个人存档，包含本地保存的完整 Suunto JSON。 |

### 备份与恢复

在 Compose 项目目录执行以下命令即可完成在线一致备份、完整性校验与临时目录恢复演练（默认包含数据库与 `config.json`，如需包含 Suunto 令牌可加 `--include-token`）：

```sh
umask 077
archive="$HOME/suunto-backup-$(date +%F-%H%M%S).zip"
docker compose exec -T --user 10001:10001 app python -m suunto backup > "$archive"
docker compose exec -T --user 10001:10001 app python -m suunto verify --record < "$archive"
docker compose exec -T --user 10001:10001 app python -m suunto drill --record < "$archive"
```

当本地已有数据且未验证备份或距离上次备份验证超过 30 天时，设置页顶部会显示温和提醒。离线恢复数据卷时请先停止 `app` 容器：

```sh
docker compose stop app
docker compose run --rm --no-deps -T app python -m suunto restore --component database --replace --same-account < "$archive"
docker compose run --rm --no-deps -T app python -m suunto restore --component settings --replace < "$archive"
docker compose up -d
```

## 可选的高德地图

1. 在高德开放平台申请 **Web 端（JS API）** Key 与安全密钥，如启用域名白名单请填写浏览器实际访问看板的域名。
2. 在 **设置 → 高德地图预览** 填写凭据与 Suunto 路线坐标系（WGS84 或 GCJ-02），勾选自动显示并保存后点击 **测试连接**。
3. 安全密钥始终保存在服务端，仅通过 `/_AMapService/` 代理白名单转发所需接口（每分钟上限 30 次），不会暴露给前端。

## 项目架构与安全设计

应用基于 **Python / FastAPI / Jinja2 / Chart.js / SQLite** 构建，无前端构建链，静态资源自动绑定应用版本号（`?v={{ app_version }}`）避免缓存错乱。

| 模块 | 职责 |
| --- | --- |
| `suunto/mcp.py`、`suunto/sync.py` | 官方 Suunto MCP Streamable HTTP 通信、OAuth 授权与自动续期、增量/历史同步与限流退避 |
| `suunto/store.py` | SQLite（WAL 模式）数据持久化：同步记录、覆盖区间、游标、失败窗口及本地训练日志（`workout_notes`） |
| `suunto/reports.py`、`suunto/reports_wellness.py` | 训练趋势、PMC / 80-20 / EF / ACWR、周期对比、里程碑、同类基线、滚动迷你图、跨夜睡眠归集与 14 天恢复基线 |
| `suunto/wellness_fields.py` | Suunto 24/7 原生睡眠/恢复字段与单位自动识别、原生晚睡/午睡判定及字段体检 |
| `suunto/web.py`、`suunto/report_routes.py`、`suunto/library.py`、`suunto/maintenance_routes.py` | Web 路由、页面渲染、活动/路线检索对比、CSV 导出与运维接口 |
| `suunto/web_security.py`、`suunto/access.py`、`suunto/amap.py` | 请求体与 Host 校验、CSP（`script-src 'self'` 等安全响应头）、同源 Origin/CSRF 校验、`scrypt` 本地密码门禁与高德服务端代理 |
| `suunto/maintenance.py`、`suunto/container_start.py` | 一致性 ZIP 备份、SHA-256 清单与表白名单校验、离线恢复、备份提醒及容器非 root 启动 |
| `suunto/templates/`、`suunto/static/` | 暗色 HUD 主题模板（含 `partials/settings_sync.html`、`partials/sync_diagnostics.html` 等拆分片段）与纯原生静态脚本 |

**本地数据目录（`./suunto-storage`）**：`suunto.sqlite` 保存全部同步数据与训练日志，`config.json` 保存偏好与周目标，`token.json` 保存 Suunto 授权，`amap.json` 保存高德凭据，`access.json` 保存密码哈希。数据目录已从 Git 与镜像构建上下文排除。

## 更新与排查

在原 Compose 项目目录执行以下命令即可无痛升级（保留 `./suunto-storage`）：

```sh
docker compose pull app
docker compose up -d
```

如需锁定版本，可将 `docker-compose.yml` 中的镜像改为 `jjsyx123/suunto-data-borad:1.0.50`。

| 现象 | 排查方式 |
| --- | --- |
| 浏览器打不开 | 执行 `docker compose ps` 与 `docker compose logs --tail 100 app`，检查端口占用与 NAS 防火墙。 |
| 日志提示目录权限错误 | 确认 `suunto-storage` 位于支持 Linux 文件所有权的本机可写目录。 |
| 授权后回不到看板 | 在长期使用的同一地址与浏览器发起授权；反代环境请核对 HTTPS 与 `FORWARDED_ALLOW_IPS`。 |
| 同步限流或部分日期缺失 | 在 **设置 → 同步详情与诊断** 查看覆盖区间、限流冷却时间与待修复窗口。 |
| 看不到 HRV 或睡眠阶段 | 打开 **设置 → 同步详情与诊断 → 24/7 原始字段体检**，确认 Suunto 返回的原始键名与识别状态。 |

**CI 与发布。** GitHub Actions 每次发布均在 AMD64 与 ARM64 双架构上运行单元测试、3 视口（390/834/1440px）Chromium 端到端冒烟、SQLite 并发写入基准、Compose 新装与升级持久化验证及 Grype 漏洞扫描，全部通过后推送 `latest`、版本号与短提交 SHA 标签至 Docker Hub。[GitHub Actions](https://github.com/syxfifa/Suunto-Data-Borad/actions)
