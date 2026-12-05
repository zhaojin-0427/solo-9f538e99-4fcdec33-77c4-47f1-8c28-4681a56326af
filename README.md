# 院系收发室投递 API（FastAPI + SQLite）

收发室持续处理各寄件点送来的文件袋。v2 在原“部门门牌 + 投递单 + 回执”能力上，
新增**寄件点 + 标签印号**袋身份：两个寄件点都送来印着 `018` 的袋子，系统认作
**两个不同的袋**，可以分开开单、分开签收、分开追溯。

- 柜员录入**寄件点 + 印号**即办新袋首单：`POST /api/bags`（袋登记与首张投递单同一事务）。
- 此后二选一（本服务两种标识都支持，演示主线用“保留原标签，每次报寄件点+印号”）：
  - **保留原标签**：开单/重开/查袋都报 `sender_code + printed_no`；
  - **加贴收发室号**：`POST /api/bags/{bag_no}/stickers` 贴号后，凭 `room_sticker_no` 重开/查袋。
  - 原袋号 `bag_no`（含旧 SQLite 卷里的原袋号）始终可用。
- 同一寄件点的同一印号**只认一袋**（数据库部分唯一索引 + `BEGIN IMMEDIATE`）；
  各袋独立换单；每袋最多签收一次。
- 原 SQLite 卷里的旧袋启动时自动补登为袋骨架，可凭原袋号继续办理；
  `POST /api/bags/backfill` 补记寄件点+印号后，按新标识可查到原投递单、换单链与回执。
- **补记与新袋开单争用同一（寄件点, 印号）**：先提交的一方取得该号，
  另一方收到 `409 conflict`（带 `conflict` 上下文）并整体回滚，原记录保留。
- 完整保留 v1：部门门牌登记、核门牌签收、幂等回执、门牌整批互换
  （重号整批退回、hold 暂缓、force 改址撤单、凭袋标识重开）。

## 启动（Docker Compose，推荐）

```bash
docker compose up --build
# 打开 http://localhost:8000/docs 即可在 Swagger UI 里逐接口演示
```

- 服务：`http://localhost:8000`，交互式文档：`http://localhost:8000/docs`（OpenAPI：`/openapi.json`）。
- SQLite 持久化在命名卷 `mailroom-data`（容器内 `/data/mailroom.db`），重建容器不丢数据；
  想从头演示：`docker compose down -v`。
- 容器自带健康检查（`GET /`）。

### 一键自动化演示（三条主线全断言）

```bash
# 全新卷上启动栈并运行 tests/demo_http.py（69 项 HTTP 断言）
docker compose --profile demo up --build --abort-on-container-exit --exit-code-from demo
```

### 演示“原 SQLite 卷旧袋 + 补记冲突”

```bash
docker compose down -v
# 用一次性容器往同一命名卷写入 v1 旧 schema 数据（BAG-LEG-018 带撤单重开链+回执）
docker compose --profile seed run --rm seed-legacy
# 启动新服务：启动时自动迁移旧卷（旧袋补登 bags 骨架）
docker compose up --build -d
# 此时在 /docs 走补记，或运行（宿主机有 Python 即可，脚本仅用标准库）：
BASE=http://localhost:8000 python tests/demo_http.py   # 会自动识别种子旧卷并校验迁移分支
```

本地无 Docker 时（与容器相同的启动命令）：

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
# 另开终端：
python tests/demo_http.py
python tests/smoke_http.py   # v1 全流程回归
```

## 从 /docs 演示的标准脚本

下面每个请求都可以直接在 `http://localhost:8000/docs` 对应接口的 “Try it out” 里提交。
建议先 `docker compose down -v && docker compose up --build` 得到干净库。

### 0. 登记收件部门（若尚未登记）

`POST /api/departments`

```json
{"code": "PHY", "name": "物理系", "door": "A101"}
{"code": "CHEM", "name": "化学系", "door": "A102"}
```

### 1. 两个寄件点都送来印着 018 的袋 → 分开办首单（同号袋）

`POST /api/bags`（录入寄件点+印号，同时开首单，单上快照部门当前门牌）

```json
{"sender_code": "S-EAST", "sender_name": "东区寄件点", "printed_no": "018", "dept_code": "PHY"}
{"sender_code": "S-WEST", "sender_name": "西区寄件点", "printed_no": "018", "dept_code": "CHEM"}
```

响应里两个 `bag.bag_no` 不同、两张 `delivery.tracking_no` 不同
（如 `BAG-47490A34` / `BAG-FE81884F`），但印号都是 `018`。
再提交一次第一条 → `409`，`conflict.reason = "label_taken"`，并回指已取得该号的袋。

### 2. 分别核门牌签收（每袋一次）

`POST /api/deliveries/sign`

```json
{"tracking_no": "<东区首单号>", "actual_door": "A101"}   // result=signed，出回执
{"tracking_no": "<西区首单号>", "actual_door": "A102"}   // result=signed，出另一张回执
```

错门牌（如 `A999`）→ `409` 拒签；对已签单重报 → `200 result=already_signed`，回执号不变。
对任一已签的 `(寄件点,018)` 再 `POST /api/deliveries` → `409 bag_already_signed`。

查袋（不串袋）：

- `GET /api/bags/by-label?sender_code=S-EAST&printed_no=018`
- `GET /api/bags/by-label?sender_code=S-WEST&printed_no=018`

### 3. 改址重开（标签模式；贴号模式见下）

先给一个待签袋造改址场景：`POST /api/bags` 建
`{"sender_code":"S-NORTH","printed_no":"020","dept_code":"PHY"}`，
然后 `POST /api/departments/door-changes` 用 `mode:"force"` 把 PHY 门牌 `A101 → B201`：
旧单被撤销（响应 `cancelled_deliveries`），旧单签收返回 `409 已撤销`。

凭原标签重开（`POST /api/deliveries`）：

```json
{"sender_code": "S-NORTH", "printed_no": "020", "dept_code": "PHY"}
```

新单 `door_on_slip = "B201"`、`bag_no` 与旧袋相同、旧单 `superseded_by` 指向新单；
按 `B201` 签收后，`GET /api/bags/by-label?sender_code=S-NORTH&printed_no=020`
可见 `deliveries: [cancelled, signed]` 与最新回执。

**贴号模式（可选的第二种标识）**：

1. `POST /api/bags/{bag_no}/stickers`，body `{"room_sticker_no": "RM-1001"}`（贴号全局唯一、每袋至多一个）；
2. 改址撤单后 `POST /api/deliveries`，body `{"room_sticker_no": "RM-1001", "dept_code": "PHY"}` 重开；
3. `GET /api/bags/by-sticker?room_sticker_no=RM-1001` 查同一换单链。

### 4. 旧卷袋补记与补记冲突

旧卷（`seed-legacy` profile 或升级前已有 `mailroom-data` 卷）里的袋
`BAG-LEG-018` 自带 `DN-LEG-001(cancelled) → DN-LEG-002(signed)` 换单链和回执 `RC-LEG-002`。
新服务启动迁移后：

- `GET /api/bags/BAG-LEG-018`：`origin="legacy"`，原链与回执都在；
- 旧待签袋 `DN-LEG-W1` 仍可 `POST /api/deliveries/sign`（实到 `A102`）；
- 补记：`POST /api/bags/backfill`

```json
{"bag_no": "BAG-LEG-018", "sender_code": "S-LEG", "printed_no": "018"}
```

之后 `GET /api/bags/by-label?sender_code=S-LEG&printed_no=018` 即可找到
原投递单、换单记录和回执；`GET /api/receipts/RC-LEG-002` 照常。

**争用冲突**（两种先后都验证）：

- 补记已取得 `(S-LEG,018)` 后，`POST /api/bags` 同标识开新袋 → `409`，
  `conflict.existing_bag_no = "BAG-LEG-018"`，旧记录不变；
- 若新袋 `POST /api/bags` 先提交成功，再对另一个旧袋 `POST /api/bags/backfill`
  补记同一标识 → 补记 `409 label_taken` 并回滚，旧袋标识仍为空、原单保留。

并发安全由 SQLite 部分唯一索引 + 写事务 `BEGIN IMMEDIATE` + `busy_timeout` 保证；
`tests/test_sender_bags.py::test_concurrent_backfill_vs_create_race_first_committer_wins`
用 8 轮双线程屏障争用验证“恰好一方成功”。

## 数据模型

| 表 | 关键字段 | 约束 / 说明 |
|---|---|---|
| `senders` | code、name、created_at | 寄件点 code 主键；新袋录入未知寄件点时自动登记 |
| `bags` | `bag_no`、`sender_code`、`printed_no`、`room_sticker_no`、`origin`、`created_at`、`backfilled_at` | `bag_no` 唯一（deliveries 始终引用它）；部分唯一索引 `(sender_code, printed_no)` 保证同点同印号一袋；`room_sticker_no` 唯一；`origin ∈ new/backfill/legacy/direct` |
| `departments` | code、name、door、updated_at | code 唯一；门牌应用层保证全局唯一 |
| `deliveries` | tracking_no、bag_no、dept_code、**door_on_slip（开单快照）**、status、superseded_by | 单号唯一；部分唯一索引保证每袋至多一张 `active`、至多一张 `signed` |
| `receipts` | receipt_no、delivery_id、bag_no、door_on_slip、actual_door、signed_at | 回执号唯一，外键关联投递单 |

投递单状态：`active`（待签收）→ `signed`（已签收）/ `cancelled`（改址撤销）。

## 接口一览（/docs 可交互）

| 方法与路径 | 说明 |
|---|---|
| `POST /api/senders` / `GET /api/senders` | 寄件点登记 / 列表 |
| `POST /api/bags` | 录入寄件点+印号登记新袋，可同时办首单（`dept_code` 可选） |
| `GET /api/bags` | 袋列表，过滤 `sender_code/printed_no/room_sticker_no/origin` |
| `POST /api/bags/backfill` | 旧袋凭原袋号补记寄件点+印号（冲突 409） |
| `POST /api/bags/{bag_no}/stickers` | 加贴/幂等重复贴收发室号 |
| `GET /api/bags/by-label` | 按 `(寄件点,印号)` 查袋历史（单链+回执） |
| `GET /api/bags/by-sticker` | 按收发室贴号查袋历史 |
| `GET /api/bags/{bag_no}` | 按原袋号查袋历史（v1 兼容，响应新增身份字段） |
| `POST /api/deliveries` | 开单/重开；标识三选一：`bag_no` / `sender_code+printed_no` / `room_sticker_no` |
| `GET /api/deliveries`、`GET /api/deliveries/{tracking_no}` | 单列表（可按袋标识过滤）/ 单详情 |
| `POST /api/deliveries/sign` | 核门牌签收；已签重报幂等返回原回执 |
| `GET /api/receipts/{receipt_no}` | 回执查询 |
| `POST /api/departments`、`GET /api/departments` | 部门门牌登记 / 列表 |
| `POST /api/departments/door-changes/preview`、`/door-changes` | 改址预览 / 执行（hold/force，重号整批退回） |

冲突响应统一为 HTTP 409 + `{"detail": "<中文原因>", "conflict": {...结构化上下文...}}`；
v1 既有接口的字符串 `detail` 风格保持不变。

## 自测

```bash
pip install -r requirements.txt pytest httpx
python -m pytest tests/ -q
# 17 个端到端用例：test_api.py 9 个（v1 全规则回归）
# + test_sender_bags.py 8 个（同号袋签收 / 标签+贴号改址重开 / 补记追溯与两种冲突先后 /
#   真实旧 schema 卷迁移 / 8 轮线程并发争用 / 参数校验）

# 真实 HTTP（先起 uvicorn 或 docker compose up）：
python tests/smoke_http.py    # v1 全流程冒烟（默认 127.0.0.1:8000）
python tests/demo_http.py     # v2 三主线 69 项断言（BASE 环境变量可改地址）

# 构造旧版卷数据（也可通过 compose seed-legacy profile 运行）：
python -m app.legacy_seed /tmp/legacy-volume/mailroom.db
```

实测结果与待补项见 `TEST_REPORT.md`。

## 目录

```
app/main.py          API 路由与业务规则（身份解析、争用冲突、改址、签收）
app/database.py      SQLite 连接、事务、v2 建表/索引、旧袋迁移
app/schemas.py       Pydantic 模型与标识校验
app/errors.py        ApiConflict(409) 与结构化 conflict 处理器
app/legacy_seed.py   旧版 SQLite 卷演示数据生成器（CLI / 可 import）
tests/test_api.py    v1 端到端用例（9）
tests/test_sender_bags.py  v2 端到端 + 并发用例（8）
tests/smoke_http.py  v1 真实 HTTP 冒烟
tests/demo_http.py   v2 真实 HTTP 三主线演示断言（69 项）
Dockerfile / docker-compose.yml   可启动栈（mailroom + seed-legacy/demo profiles + 健康检查）
```
