# 维修单事务撤销台（Flask + SQLite + Docker Compose）

> 场景：数据库运维曾用**一笔事务**批量修改了 4 张内置维修单的「优先级」和「处理组」
> （种子误提交号 **`TX-000001`**）。本应用提供撤销网页：可在页面上批量批改这两个字段并取得
> 提交号、可单独更正一张单；凭提交号撤销时做**字段级精确回滚**，并对“待还原字段的后续修改”
> 做整笔冲突保护，重复撤销幂等。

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
| POST | `/api/undo` | `{"commit_no":"TX-000001"}`：成功 200；冲突 409；不存在 404 |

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

- 批量批改与单张更正都在“一个请求一个 SQLite 连接 + 一个事务”内完成：先做白名单字段与枚举值
  校验，再逐单逐字段比对当前值，仅对有差异的列执行 `UPDATE`，最后写入 `commits` 与
  `commit_changes`。任何校验失败/异常整体回滚，不会产生“半批”提交。
- 没有任何实际变化时拒绝生成提交号（页面 flash / API 400），避免空提交干扰台账。
- 字段名经 `FIELD_SPECS` 白名单映射到列名后才进入 SQL，不存在表单拼接标识符的注入面；
  值全部参数化。

### 3.3 撤销算法（`undo_by_commit`，同一事务内完成检查与写入）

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
- `docker-compose.yml` 用命名卷 `repair-data` 持久化数据库，配置端口映射、
  `SECRET_KEY`/`HOST_PORT` 变量与 `/api/health` 健康检查。
- 应用启动时 `init_db()` 幂等建表、空库才播种，所以容器首次启动即得到完整演示场景。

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
│   └── selftest.py         # 端到端自测（Flask test client + 临时 SQLite，63 项断言）
└── data/.gitkeep           # 运行时数据库目录（*.db 已 gitignore）
```

## 5. 自测与实测结果

### 5.1 自动化自测

```bash
python3 scripts/selftest.py
```

脚本在两个临时库上分别跑完整交错场景（不占用端口），结果：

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
- **场景 B（冲突交错）**：依次制造 WO-1001 状态编辑（其他字段）、WO-1002 优先级后改
  （`TX-000003`）、WO-1003 优先级“紧急→中”恰好改回旧值（`TX-000004`）、WO-1004 处理组后改
  （`TX-000005`）、WO-1001 处理组后改（`TX-000006`）；撤销 → HTTP 409，恰为 4 处冲突且键集合
  精确匹配；WO-1003 在 `restore_to == current_value == 中` 时仍报冲突；拒绝后所有当前值不变、
  无 `undo_records`；重复撤销清单一致；HTML 冲突页含冲突单与后续提交号。
- **入口与校验**：HTML 批量/单张表单路径、flash 提交号提取、未选单/未选字段/全相同值/非法枚举
  均 400 且不产生空提交（含 HTML 单张更正非法值时的错误重渲染、不存在单据 404）、
  未知提交号 404、首页与编辑页渲染。

### 5.2 真实 HTTP + curl 实测（本机起 `python3 app.py`，非 test client）

在两个临时库上以真实进程分别复现冲突与成功两条链路，关键输出：

冲突库（端口 5050）撤销 `TX-000001`：

```
HTTP 409
outcome = conflict
  冲突 WX-2026-1001 处理组: 应还原[一组] 当前[二组] <- TX-000006:三组->二组
  冲突 WX-2026-1002 优先级: 应还原[低]   当前[紧急] <- TX-000003:高->紧急
  冲突 WX-2026-1003 优先级: 应还原[中]   当前[中]   <- TX-000004:紧急->中   # 值已改回仍冲突
  冲突 WX-2026-1004 处理组: 应还原[四组] 当前[一组] <- TX-000005:三组->一组
第二次撤销: HTTP 409, conflicts: 4
HTML POST /undo: 200，页面含“整笔撤销已拒绝 · 发现 4 处字段冲突”“即使后来的值已经改回原值”
```

成功库（端口 5051）撤销 `TX-000001` 后实际落库值：

```
WX-2026-1001  优先级=中  处理组=一组  状态=已挂起  经办人=周婷   # 两个目标字段已还原，其他字段保留
WX-2026-1002  优先级=低  处理组=二组  状态=待处理  经办人=王芳
WX-2026-1003  优先级=中  处理组=一组  状态=处理中  经办人=张敏
WX-2026-1004  优先级=高  处理组=四组  状态=待处理  经办人=赵强
WX-2026-1005  优先级=中  处理组=二组  状态=待处理  经办人=陈杰   # 后续批量编辑保留
WX-2026-1006  优先级=中  处理组=四组  状态=已完成  经办人=刘洋   # 后续批量编辑保留
```

幂等与留痕（直接查 SQLite）：

```
undo_records for TX-000001: 1 行 (status=undone, created_at=2026-12-03 23:35:03)
undo_attempts: [success, already_undone, already_undone]   # API 首次 + API 重放 + HTML 重放
冲突库 undo_records 行数: 0；undo_attempts: [conflict, conflict, conflict]
```

另验证：`GET /`、`/orders/1/edit`、`/static/style.css`（200, 10997B）、`/static/app.js`（200）
均正常；`docker-compose.yml` 通过 YAML 解析校验；`app.py` 与自测脚本 `py_compile` 通过。

### 5.3 关于 Docker 实测的环境限制（如实说明）

本交付/自测所在沙箱**没有安装 docker / docker compose，也没有 Docker daemon 或 socket**
（环境本身是一个容器，`which docker` 无结果、`/var/run/docker.sock` 不存在、无 sudo）。
因此未能在本机实际执行 `docker compose up --build`。已做的替代验证：

- Compose 文件 YAML 结构与服务/端口/卷/健康检查配置解析无误；
- Dockerfile 的运行命令 `python app.py`、依赖 `Flask==3.1.3` 已在本机 Python 3.11
  （与镜像 `python:3.12-slim` 同属 3.11+ 语法/依赖兼容范围）真实安装并运行，
  全部页面、API、静态资源与两条业务链路均实测通过；
- 应用不依赖任何 Docker 专有行为，数据库路径由 `REPAIR_DB_PATH` 指定，容器内路径已按此配置。

在具备 Docker 的环境中按第 1 节命令即可启动；若构建时拉取 `python:3.12-slim` 或 pip 源受限，
需保证构建网络可访问 Docker Hub / PyPI（本环境访问 PyPI 正常）。

## 6. 未完成项 / 已知限制

1. **未在真实 Docker Engine 上跑过 Compose**（沙箱缺 Docker 运行时）；配置已静态校验、
   应用已用相同启动方式实测，建议交付环境首次 `docker compose up --build` 后看一眼
   `/api/health` 与 `docker compose logs`。
2. **无登录鉴权 / CSRF 防护 / 操作权限模型**：定位是内网运维演示与核对工具；
   `SECRET_KEY` 仅用于 flash 会话，默认值仅供本地。生产化需加认证、CSRF、HTTPS 与审计人身份。
3. **使用 Flask 内置服务器**（`python app.py`）单进程运行，契合 SQLite 单写者与演示规模；
   高并发/生产应换 gunicorn（`gunicorn -w 1 -b 0.0.0.0:5000 app:app`，多 worker 对 SQLite
   写锁不友好）并考虑 WAL/备份策略。
4. **冲突后没有“强制撤销 / 冲突解决”UI**：按需求口径，存在同字段后续修改即整笔拒绝并列出冲突；
   目前处置方式是人工核对台账后决定（例如先更正后续编辑），不提供绕过冲突的开关——这是刻意的
   安全语义。
5. **数据规模为内置 6 张单的演示集**，列表无分页/搜索；表结构与服务层已按通用字段台账设计，
   扩展订单量与字段只需补充 `FIELD_SPECS` 与种子。
6. 撤销本身不生成新的 `commits` 行（避免撤销动作反过来污染冲突判定），其留痕在
   `undo_records / undo_attempts`；如需把“撤销”也纳入统一提交台账，可再加一类
   `undo` 提交并在冲突查询中排除撤销镜像。
