# 维修单事务撤销台（Flask + SQLite + Docker Compose）

> 场景：数据库运维曾用**一笔事务**批量修改了 4 张内置维修单的「优先级」和「处理组」
> （种子误提交号 **`TX-000001`**）。本应用提供撤销网页：可在页面上批量批改这两个字段并取得
> 提交号、可单独更正一张单；凭提交号撤销时做**字段级精确回滚**，并对“待还原字段的后续修改”
> 做整笔冲突保护，重复撤销幂等。
>
> **并发正确性（本次修复重点）**：所有写请求走 `BEGIN IMMEDIATE` 事务，两个值班员同时改单时
> 按实际入库顺序串行化，每笔提交镜像的 `old_value` 都是该提交拿到写锁时读到的真实最新值；
> 数据库运行在 WAL 模式，读快照不阻塞写，页面渲染期间其他提交照常进行。

## 1. 快速启动

### 方式一：Docker Compose（交付要求的启动方式）

```bash
cd /workspace
docker compose up --build
# 浏览器打开 http://localhost:5000
```

- 端口可用环境变量覆盖：`HOST_PORT=8080 docker compose up --build`（或复制 `.env.example` 为 `.env` 修改）。
- SQLite 数据保存在命名卷 `repair-data`（容器内 `/app/data/repair.db`），容器重建数据不丢；
  首次启动自动建表并播种 6 张维修单与误提交 `TX-000001`。
- 内置健康检查：`GET /api/health`。
- 停止：`docker compose down`（加 `-v` 会删除数据卷、恢复到初始种子状态）。

### 方式二：本机直接运行（已在本交付环境实测）

```bash
python3 -m pip install -r requirements.txt   # 本机为 Python 3.11 / Flask 3.1.3 实测
python3 app.py                                # 默认 0.0.0.0:5000
# 可选：PORT=5050 REPAIR_DB_PATH=/tmp/demo.db python3 app.py
```

## 2. 页面与操作流程

首页（`GET /`）自上而下：

1. **误提交横幅**：红色卡片显示内置误提交 `TX-000001` 的说明、时间、操作人、8 个字段变更，
   一键“凭号撤销这笔误提交”。
2. **维修单列表 + 批量批改**：勾选多张单，选择“优先级改为 / 处理组改为”（留“— 不修改 —”表示
   该字段不参与），可填备注，提交后整批是**一个 SQLite 事务、一个提交号**（形如 `TX-000002`），
   页面 flash 与下方台账都会给出提交号。
3. **每张单的“✏️ 单独更正”**：进入 `/orders/<id>/edit`，可改优先级、处理组、状态、经办人、
   标题、描述；保存后只记录实际变化的字段并生成提交号。
4. **凭提交号撤销**：输入框输入提交号（台账中点击提交号可自动填入），提交后结果直接渲染在本页：
   - 成功：列出每个被还原的字段（单号 / 字段 / 还原为的旧值 / 该提交曾写入的值）；
   - 冲突：整笔拒绝，红色清单逐行列出冲突单、字段、应还原值、误提交写入值、当前值，
     以及该字段之后每一笔提交的号、类型、时间和 `旧值 → 新值`；
   - 重复撤销已成功的提交：显示“♻️ 重复撤销 / 首次结果回放”，不再次写库。
5. **提交台账**：每笔提交的类型、备注、全部字段级前后镜像 chips、时间/操作人、撤销状态；
   未撤销提交可直接撤销，已撤销提交可“查看撤销结果”（回放）。

另有等价 JSON 接口便于核对/自动化：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/health` | 健康检查 |
| GET | `/api/orders` | 全部维修单当前值 |
| GET | `/api/commits` | 提交台账 + 每笔变更镜像 |
| POST | `/api/batch-edit` | `{"order_ids":[1,2],"priority":"高","handling_group":"三组","note":""}` → 201 `{commit_no,changes,...}`；输入错误 400 |
| POST | `/api/orders/<id>/edit` | `{"status":"已挂起","assignee":"周婷"}` 只传要改的字段 → 201 |
| POST | `/api/undo` | `{"commit_no":"TX-000001"}`：成功 200；冲突 409；不存在 404；写锁排队超时 503（`retryable:true`）|

所有写接口在并发写锁忙且等待超过 10 秒时返回 **503 + `retryable:true`**（HTML 表单路径为
“系统繁忙”友好页），由调用方稍后重试；正常并发下请求会在 `busy_timeout` 内自动排队完成。

HTML 表单路由：`POST /batch-edit`、`POST /orders/<id>/edit`、`POST /undo`（`/undo` 直接渲染结果页）。

## 3. 实现说明

### 3.1 数据模型（SQLite，`app.py` 中 `SCHEMA_SQL`）

- `repair_orders`：内置 6 张维修单。`WX-2026-1001~1004` 是误提交波及的 4 张单，
  当前值为误提交后的状态；`WX-2026-1005/1006` 未被误提交触及。
- `commits`：每一笔提交一行，`seq` 自增、`commit_no = TX-XXXXXX`（种子固定为 `TX-000001`），
  带 `kind`（`seed-mistake` / `batch-edit` / `single-edit`）、备注、操作人、时间。
- `commit_changes`：**字段级前后镜像**，每个 `(提交, 单, 字段)` 一行，只收录“提交时确实不同”的
  字段，保存 `old_value / new_value`。撤销范围完全由这张表决定——这就是“只还原该事务实际改变的字段”。
- `undo_records`：撤销成功结果（结果 JSON），`commit_no` 为主键，**一个提交最多一份撤销结果**。
- `undo_attempts`：每次撤销请求的审计日志（`success / conflict / not_found / already_undone`）。

### 3.2 编辑与提交号

- 批量批改与单张更正都在 `write_tx()` 的**一个 `BEGIN IMMEDIATE` 事务**内完成：先做白名单字段
  与枚举值校验，再逐单逐字段比对当前值，仅对有差异的列执行 `UPDATE`，最后写入 `commits` 与
  `commit_changes`。维修单与台账要么一起提交、要么一起回滚，不会产生“半批”提交。
- 没有任何实际变化时拒绝生成提交号（页面 flash / API 400），避免空提交干扰台账。
- 字段名经 `FIELD_SPECS` 白名单映射到列名后才进入 SQL，不存在表单拼接标识符的注入面；
  值全部参数化。

### 3.2.1 事务边界与并发控制（本次修复的核心）

旧实现使用 sqlite3 模块默认的 **deferred 隐式事务**：事务在第一条 `SELECT` 时才开始、第一条
写语句时才尝试升级写锁。两个连接并发改同一张单时，会在各自拿到写锁**之前**都 `SELECT` 到同一份
旧快照；后提交者据此写入的 `commit_changes.old_value` 是更更早的值（甚至出现 `old == new` 的
脏镜像），按号撤销就会越过中间状态、把单据还原到更早的状态。

修复后的连接与事务模型（`app.py` 中 `_connect / read_tx / write_tx`）：

1. **`isolation_level=None` 关闭隐式事务**，全部 `BEGIN / COMMIT / ROLLBACK` 显式管理。
2. **写事务一律 `BEGIN IMMEDIATE`**：事务起点即获取 RESERVED 写锁。事务内第一次 `SELECT`
   读到的必然是排在前面的写事务**提交之后**的最新已提交值，因此批改/单张更正记录的新旧值严格
   按实际入库顺序首尾相接；并发写者在 `BEGIN IMMEDIATE` 处经 `busy_timeout`（10s）排队，
   超时返回可重试的 **HTTP 503**（API 为 JSON、网页为友好提示页），绝不产生丢失更新。
3. **读事务为显式 `BEGIN`（deferred）快照**：首页的维修单与提交台账、`/api/commits` 的提交
   列表与字段明细都在**同一个读事务**内取齐，来自同一个已提交状态，不会读到“订单是新状态、
   台账还是旧列表”的撕裂数据；数据在事务内取齐后才渲染，渲染期间不持连接。
4. **WAL 日志模式**（`init_db` 一次性开启并持久化在库文件头，不支持的文件系统自动回退
   rollback journal）：读不阻塞写、写不阻塞读——取数时写入只需短暂等锁，页面渲染期间其他请求
   可以继续提交。
5. **撤销与后续编辑竞争**：撤销同样在 `BEGIN IMMEDIATE` 事务内完成“冲突检查 + 还原 + 留痕”。
   编辑先入则撤销按冲突规则整笔 409 拒绝；撤销先入则后入编辑读到的是还原后的值并据此记账，
   两种结局都自洽，不存在中间窗口。

### 3.3 撤销算法（`undo_by_commit`，同一 IMMEDIATE 事务内完成检查与写入）

1. 按 `commit_no` 找提交；不存在 → `not_found`（API 404）并记审计。
2. 若 `undo_records` 已有该提交的成功记录 → 直接反序列化首次结果返回，标记
   `idempotent_replay=true`，**不执行任何 UPDATE**（重复撤销只产生一份结果）。
3. 取目标提交的全部 `commit_changes`，对每条 `(order_id, field_name)` 执行冲突查询：
   关联 `commit_changes → commits`，查找 `c.seq > 目标提交.seq` 的同单同字段后续镜像。
   - 只要存在任意一条后续修改（**不比较当前值与目标旧值，所以“改回原值”也照样命中**），
     即收集为一个冲突，冲突明细带后续提交号与 `旧→新`。
4. 有冲突 → 返回 `conflict`（API 409），**整笔不执行任何还原**，写入冲突审计；页面列出全部冲突。
5. 无冲突 → 按镜像逐字段 `UPDATE ... SET <列>=old_value`（只动目标事务改过的列），
   写入 `undo_records` 与成功审计，返回还原清单。

因此：

- 后续只编辑了**其他字段**（如状态、经办人、标题、描述）或改了**无关单** → 不产生冲突，
  撤销只回滚优先级/处理组，其他编辑原样保留；
- 后续改过任一待还原字段（哪怕又改回目标旧值）→ 整笔拒绝并列出冲突，数据一行不动。

### 3.4 与 Docker 的衔接

- `Dockerfile` 基于 `python:3.12-slim`，先拷 `requirements.txt` 装依赖再拷代码，
  `CMD ["python","app.py"]`，暴露 5000；`REPAIR_DB_PATH=/app/data/repair.db`。
- `docker-compose.yml` 用命名卷 `repair-data` 持久化数据库（WAL 的 `-wal/-shm` 侧车与主库
  同目录，随卷持久化），配置端口映射、`SECRET_KEY`/`HOST_PORT` 变量与 `/api/health` 健康检查。
- 应用启动时 `init_db()` 幂等开启 WAL、建表，空库才播种，所以容器首次启动即得到完整演示场景。
- 容器内以 `python app.py` 运行，内置服务器显式 `threaded=True`：并发请求各开独立 SQLite
  连接，写事务由 `BEGIN IMMEDIATE + busy_timeout` 串行化，读事务走 WAL 快照不阻塞写。

## 4. 目录结构

```
/workspace
├── app.py                  # Flask 应用 + schema + 种子 + 编辑/撤销领域逻辑 + HTML/JSON 路由
├── requirements.txt        # Flask==3.1.3
├── Dockerfile
├── docker-compose.yml
├── .dockerignore / .gitignore / .env.example
├── templates/
│   ├── base.html           # 布局、flash、页脚
│   ├── index.html          # 首页：误提交横幅、批量批改+订单表、撤销框、台账
│   ├── order_edit.html     # 单张更正页
│   └── _undo_result.html  # 撤销结果（成功/冲突/回放）片段
├── static/
│   ├── style.css
│   └── app.js              # 全选、提交号填入
├── scripts/
│   ├── selftest.py         # 端到端功能自测（Flask test client + 临时 SQLite，63 项断言）
│   └── concurrency_test.py # 真实 HTTP 并发自测（多线程服务器 + 60 项并发断言）
└── data/.gitkeep           # 运行时数据库目录（*.db / *.db-wal / *.db-shm 已 gitignore）
```

## 5. 自测与实测结果

### 5.1 功能自测（Flask test client，不占端口）

```bash
python3 scripts/selftest.py
```

在两个临时库上分别跑完整交错场景，结果：

```
检查项 63 个，失败 0 个
RESULT: ALL CHECKS PASSED ✅
```

覆盖要点（节选）：

- **场景 A（可撤销的交错）**：误提交后，单张更正 WO-1001 的状态/经办人（`TX-000002`）、
  批量改无关单 WO-1005 优先级（`TX-000003`）、WO-1006 处理组（`TX-000004`）；
  HTML 表单撤销 `TX-000001` → 成功还原 8 个字段；断言 4 张单的优先级/处理组回到种子旧值，
  而 WO-1001 的 `状态=已挂起/经办人=周婷`、WO-1005 优先级 `中`、WO-1006 处理组 `四组` 全部保留；
  重复 API/HTML 撤销均为回放，`undo_records` 仅 1 行，审计为 `success + already_undone`；
  并继续验证了撤销后续提交 `TX-000002` 只回滚状态/经办人。
- **场景 B（冲突交错）**：同字段后改（含“紧急→中”恰好改回旧值）→ HTTP 409、逐字段列出冲突与
  后续提交号，值已改回仍判冲突；拒绝后所有当前值不变、无 `undo_records`；重复撤销清单一致。
- **入口与校验**：HTML 批量/单张表单路径、未选单/未选字段/全相同值/非法枚举均 400 且不产生空
  提交、未知提交号 404、不存在单据 404、首页与编辑页渲染。

### 5.2 并发自测（真实 HTTP 服务器 + 多线程，本次新增）

```bash
python3 scripts/concurrency_test.py
```

脚本为每个场景起一个真实的 `threaded=True` Flask 进程（与容器内 `python app.py` 同构），
通过 HTTP 并发打流量，结果：

```
并发检查项 60 个，失败 0 个
RESULT: ALL CONCURRENCY CHECKS PASSED ✅
```

五个场景与关键结论：

| 场景 | 构造 | 实测结论 |
| --- | --- | --- |
| 1 并发改单 | 4 线程同改 1 号单优先级（不同值）；6 线程各改 2 号单一个字段；另测重复值并发 | 同字段镜像链首尾相接（后一笔 `old`==前一笔 `new`），无 `old==new` 脏镜像，当前值==末笔新值；六字段并发修改全部落库；`commits.seq` 连续无断档 |
| 2 并发撤销 | 8 线程同时撤销同一提交 | 恰为 1 次首次成功 + 7 次 `idempotent_replay` 回放，8 份还原清单完全一致，`undo_records` 仅 1 行，审计 `success + 7×already_undone` |
| 3 撤销/编辑竞争 | 10 轮独立新库，撤销与编辑同字段同时发出 | 两种分支都实际出现（编辑先入 4 轮→撤销 409 且冲突明细指向先入编辑；撤销先入 6 轮→还原成功，后入编辑以还原后的值记账），无丢失更新、无 500 |
| 4 读写交错 | 一个线程持续提交、另一个线程持续拉首页/台账/订单 API 达 3 秒 | 期间成功提交 214 笔、完成 141 轮一致性查询；每次响应的提交列表计数与字段明细条数一致、镜像链自洽，无快照撕裂、无死锁 |
| 5 落库核对 | 直连 SQLite 检查 PRAGMA 与锁行为 | `journal_mode=wal`；后到的 `BEGIN IMMEDIATE` 事务能读到前一事务已提交的最新值 |

修复前后的最小对照复现（同一份两线程交错代码）：

```
旧（deferred 隐式事务）：TX-2 处理中->已挂起；TX-3 处理中->处理中   ← old_value 记错、撤销会越过中间态
新（BEGIN IMMEDIATE）：  TX-2 处理中->已挂起；TX-3 已挂起->处理中   ← 按实际入库顺序记账，RESULT ✅
```

### 5.3 真实 HTTP + curl 实测（本机起 `python3 app.py`，与容器 CMD 相同）

在临时库上以真实进程演示网页表单与 API 全链路（脚本留存于开发机 `/tmp/demo-scripts/http_demo.sh`），
关键实测输出：

- 网页 `POST /batch-edit`、`POST /orders/3/edit` 跟随 302 后正常渲染，flash 给出 `TX-000002/3`；
- 两值班员并发 API 改 5 号单处理组：`TX-000004 二组→四组`、`TX-000005 四组→三组`，镜像按入库顺序衔接；
- 8 路并发撤销同一提交：`首次成功 1 次，幂等回放 7 次；还原清单一致: True`；
- 冲突撤销 `TX-000001`：HTTP 409，逐字段列出应还原值/当前值/后续每笔提交的 `旧→新`；HTML 冲突页
  含“整笔撤销已拒绝”与“即使后来的值已经改回原值”口径；
- 写锁忙：外部连接持锁期间，API 返回 `HTTP 503 {"retryable": true, ...}`、网页返回“系统繁忙”
  友好页；锁释放后同一请求立即 201；
- 读写交错 2 秒：首页完整渲染 156 次的同时写入提交 194 笔，互不阻塞；并发期间 `repair.db-wal`、
  `repair.db-shm` 侧车文件存在，确认 WAL 生效。

### 5.4 关于 Docker 实测的环境限制（如实说明）

本交付/自测所在沙箱**没有安装 docker / docker compose，也没有 Docker daemon 或 socket**
（`which docker` 无结果、`/var/run/docker.sock` 不存在、无 sudo）。因此未能在本机实际执行
`docker compose up --build`。已做的替代验证：

- Compose 文件结构（服务/端口映射/命名卷/健康检查/环境变量）逐项核对无误；
- Dockerfile 的运行命令 `python app.py`、依赖 `Flask==3.1.3` 已在本机 Python 3.11
  （与镜像 `python:3.12-slim` 同属 3.11+ 兼容范围）真实安装并以**完全相同的启动命令**运行，
  页面、API、静态资源、并发改单/撤销/查询交错全部实测通过；
- 应用不依赖任何 Docker 专有行为，`REPAIR_DB_PATH` 在 compose 中指向命名卷
  `/app/data/repair.db`，WAL 侧车文件与主库同目录，随卷一起持久化。

在具备 Docker 的环境中按第 1 节命令即可启动；首次 `docker compose up --build` 后建议看一眼
`/api/health` 与 `docker compose logs`。

## 6. 未完成项 / 已知限制

1. **未在真实 Docker Engine 上跑过 Compose**（沙箱缺 Docker 运行时）；配置已逐项静态核对、
   应用已用相同启动命令与真实 HTTP 并发流量实测，剩余的仅是镜像构建/拉取这一层环境验证。
2. **无登录鉴权 / CSRF 防护 / 操作权限模型**：定位是内网运维演示与核对工具；
   `SECRET_KEY` 仅用于 flash 会话，默认值仅供本地。生产化需加认证、CSRF、HTTPS 与审计人身份。
3. **使用 Flask 内置服务器**（`python app.py`，已显式 `threaded=True`）单进程多线程运行，
   契合 SQLite 单写者 + WAL 与演示规模；高并发/生产应换 gunicorn 且**只开 1 个 worker**
   （`gunicorn -w 1 -k gthread --threads 16 -b 0.0.0.0:5000 app:app`，多 worker 进程对 SQLite
   写锁不友好），并规划 WAL checkpoint 与备份策略。
4. **冲突后没有“强制撤销 / 冲突解决”UI**：按需求口径，存在同字段后续修改即整笔拒绝并列出冲突；
   目前处置方式是人工核对台账后决定（例如先更正后续编辑），不提供绕过冲突的开关——这是刻意的
   安全语义。
5. **数据规模为内置 6 张单的演示集**，列表无分页/搜索；表结构与服务层已按通用字段台账设计，
   扩展订单量与字段只需补充 `FIELD_SPECS` 与种子。
6. 撤销本身不生成新的 `commits` 行（避免撤销动作反过来污染冲突判定），其留痕在
   `undo_records / undo_attempts`；如需把“撤销”也纳入统一提交台账，可再加一类
   `undo` 提交并在冲突查询中排除撤销镜像。
7. **503 重试由调用方负责**：写锁排队超过 10s（`BUSY_TIMEOUT_MS`）时返回可重试 503，服务端不做
   自动重试（避免非幂等表单重复提交）；浏览器场景给出友好提示页由人工重试。
