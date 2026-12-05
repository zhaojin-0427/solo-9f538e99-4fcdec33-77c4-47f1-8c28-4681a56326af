# 院系收发室投递 API（FastAPI + SQLite）

院系换办公室期间，收发室持续投递文件袋。本服务用 SQLite 记录**门牌、投递单、回执**，
支持部门门牌登记、凭袋号开单、投递员核门牌签收、门牌整批互换（重号整批退回、改址撤单重开）。

## 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/docs 即可在线演示（Swagger UI）
```

SQLite 数据持久化在命名卷 `mailroom-data`（容器内 `/data/mailroom.db`）。

本地无 Docker 时：

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 数据模型

| 表 | 关键字段 | 约束 |
|---|---|---|
| `departments` | code、name、door、updated_at | 部门 code 唯一；门牌应用层保证全局唯一 |
| `deliveries` | tracking_no、bag_no、dept_code、**door_on_slip（开单时门牌快照）**、status | 单号唯一；部分唯一索引保证每袋至多一张 `active` 单、至多一张 `signed` 单 |
| `receipts` | receipt_no、delivery_id、door_on_slip、actual_door、signed_at | 回执号唯一，外键关联投递单 |

投递单状态：`active`（待签收）→ `signed`（已签收）/ `cancelled`（改址撤销）。

## 业务规则与对应接口

1. **登记部门门牌**：`POST /api/departments`，门牌重复返回 409。
2. **凭袋号+收件部门开单**：`POST /api/deliveries`，单上快照部门当前门牌；
   同袋已有未签收单或已签收单均拒绝（409，每袋只签收一次）。
3. **核门牌签收**：`POST /api/deliveries/sign`，报单号+实到门牌，
   与单上门牌不一致拒绝签收；一致则置 `signed` 并出具回执。
   已签收单重报**幂等返回原回执**（`result=already_signed`），改址后重报也给原回执。
4. **门牌整批互换**：
   - `POST /api/departments/door-changes/preview` 先预览：改后是否重号、哪些未签收单受影响。
   - `POST /api/departments/door-changes` 执行，整个过程在一个 `BEGIN IMMEDIATE` 事务里：
     - 改后出现重号 / 存在未登记部门 → **整批退回**，不写任何数据（409/404）。
     - `mode=hold`：存在“门牌将变且未签收”的单 → 整批暂缓，响应里列出这些单，旧单仍可按原门牌签收。
     - `mode=force`：立即改址并撤销受影响的未签收单（记撤销原因），投递员**凭原袋号重开**，
       新单快照新门牌；旧撤销单签收返回 409。
   - 门牌不在变更批次里的部门，其投递单不受影响、照常签收；已签收单永不撤销。
5. **追溯**：`GET /api/bags/{bag_no}` 查一个袋号的全部投递单（含撤销链 `superseded_by`）和最新回执。

## 自测

```bash
pip install -r requirements.txt httpx pytest
pytest tests/ -q          # 9 个端到端用例（TestClient）
python tests/smoke_http.py  # 需先起 uvicorn，真实 HTTP 全流程冒烟
```

## 目录

```
app/main.py        API 路由与业务规则
app/database.py    SQLite 连接、事务、建表/索引
app/schemas.py     Pydantic 模型
tests/             pytest 自测 + HTTP 冒烟脚本
Dockerfile / docker-compose.yml
```
