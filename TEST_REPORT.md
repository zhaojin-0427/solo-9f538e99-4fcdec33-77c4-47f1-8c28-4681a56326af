# 交付说明与实测报告（v2：寄件点 + 印号袋身份）

日期：2026-12-05　分支：main（基线提交 `8cf0e7f`，改动均在工作区，未提交）

## 1. 需求对照与已实现内容

| 题目要求 | 实现 | 验证 |
|---|---|---|
| 两个寄件点都印 `018`，收发室分开投递 | 新增 `bags` 登记表，自然键 `(sender_code, printed_no)` + 部分唯一索引 `ux_bag_sender_printed`；`POST /api/bags` 录入寄件点+印号并同事务办首单。`S-EAST/018` 与 `S-WEST/018` 是两个 `bag_no`、两张单 | pytest `test_same_printed_no_from_two_senders_are_two_bags_and_both_sign`；HTTP demo A 段 |
| 柜员录入寄件点和印号，办首单 | `POST /api/bags` body `{sender_code, printed_no, dept_code?, sender_name?}`，返回 `{bag, delivery}`；未知寄件点自动登记 `senders`；`dept_code` 可省略（只登记袋） | 同上，69 项 HTTP 断言 |
| 可加贴收发室号，凭新贴号重开和查袋 | `POST /api/bags/{bag_no}/stickers`（贴号全局唯一、每袋至多一个、同号幂等）；`POST /api/deliveries` 支持 `room_sticker_no` 重开；`GET /api/bags/by-sticker` 查链 | pytest `test_reopen_after_address_change_by_label_and_sticker`；demo B 段方式二 |
| 也可保留原标签，每次报寄件点和印号（选一种即可） | `POST /api/deliveries` 支持 `sender_code+printed_no` 重开；`GET /api/bags/by-label` 查袋。两种方式同时支持，demo 主线采用标签模式 | 同上 |
| 同一寄件点同一印号只认一袋 | 数据库唯一索引兜底 + 事务内预检；重复请求 `409 label_taken`，响应带 `conflict.existing_bag_no` | 单测 + HTTP |
| 各袋独立换单 | 所有投递单/部分唯一索引按稳定 `bag_no` 隔离；改址 force 逐单撤销、逐袋重开，`superseded_by` 串链 | v1 9 个回归用例 + v2 改址用例 |
| 每袋最多签收一次 | `ux_bag_signed` 部分唯一索引 + 开单前 active/signed 双检查；签收幂等返回原回执 | 同号袋各自签收 + 已签再开 409 |
| 原 SQLite 卷旧袋可补记寄件点，凭原袋号仍能办理 | `init_db()` 建表后把 `deliveries.bag_no` 中未登记的袋自动补登为 `bags(origin='legacy')` 骨架，旧表一行不动；v1 接口与 `bag_no` 全兼容；旧 active 单仍可签收 | `test_faithful_legacy_sqlite_volume_migration`（用 `app.legacy_seed` 造纯 v1 schema 卷）；HTTP 对 8001 旧卷服务 67/67 |
| 按补记后的标识找到原投递单、换单记录、回执 | `POST /api/bags/backfill` 写 `(sender,printed)` 后，`GET /api/bags/by-label` 返回完整 `BagHistory`（deliveries 含 cancelled→signed 链与 `superseded_by`，latest_receipt） | 单测 + demo C 段（含种子卷 `DN-LEG-001→DN-LEG-002`/`RC-LEG-002`） |
| 补记与新袋开单争用同一标识，先办成者得，另一方冲突、保留原记录 | 写事务一律 `BEGIN IMMEDIATE` + `busy_timeout=30s` + 唯一索引；冲突统一 `409 {detail, conflict}` 并回滚。覆盖两个先后顺序 + 8 轮双线程屏障争用 | `test_conflict_when_new_bag_wins_then_backfill_loses`、`..._backfill_wins_...`、`test_concurrent_backfill_vs_create_race_first_committer_wins` |
| 可启动的 Docker Compose 从 /docs 演示 | `docker-compose.yml` 含 `mailroom`（端口 8000、命名卷 `mailroom-data`、健康检查）、`seed-legacy`（profile `seed`，写旧卷）、`demo`（profile `demo`，跑 `tests/demo_http.py`，依赖 healthy）；Dockerfile 拷贝 app+tests；README 有完整 /docs 操作脚本 | YAML 解析通过；容器启动命令与本地验证命令完全一致；`/docs` 返回 200 Swagger UI，`/openapi.json` 19 个操作 |
| 交付前核对改动、自测三场景、说明结果与待补 | 全量 pytest、两套 HTTP 脚本、旧卷迁移实测；本报告 + README | 见下 |

## 2. 改动文件

新增：

- `app/errors.py`：`ApiConflict`（409，中文 `detail` + 结构化 `conflict`）与 FastAPI 处理器。
- `app/legacy_seed.py`：生成纯 v1 旧 schema SQLite 卷（`BAG-LEG-018` 撤单重开链+回执、`BAG-LEG-WAIT` 待签单），可 `python -m app.legacy_seed <path>` 或被测试 import。
- `tests/test_sender_bags.py`：8 个 v2 端到端/并发用例。
- `tests/demo_http.py`：仅标准库的真实 HTTP 三主线演示断言脚本（fresh 库 69 项；旧卷分支 67 项）。
- `TEST_REPORT.md`（本文件）、`.dockerignore`。

修改：

- `app/database.py`：新增 `senders`、`bags` 表与 `ux_bag_sender_printed`（部分唯一）、贴号唯一等索引；`init_db()` 增加旧袋自动迁移。
- `app/schemas.py`：新增 `Sender*`、`BagOut/BagCreate/BagCreateResponse/BagBackfill/StickerAttach/BagHistory`；`DeliveryCreate` 支持三种标识且校验“至少一种/标签成对”；`DeliveryOut`、`ReceiptOut`、`AffectedDelivery` 增加袋身份可选字段。
- `app/main.py`：新增寄件点、袋登记/列表/补记/贴号/by-label/by-sticker 路由；`POST /api/bags` 首单事务；`POST /api/deliveries` 三标识解析（旧 `bag_no` 调用自动补登 `direct` 袋，完全兼容）；改址预览/撤单文案带袋身份与重开指引；冲突走结构化 409；版本 2.0.0。
- `Dockerfile`：额外 `COPY tests ./tests`（供 compose demo profile）。
- `docker-compose.yml`：健康检查 + `seed-legacy`、`demo` 两个 profile 服务。
- `README.md`：v2 模型、Compose 启动、/docs 逐步脚本、旧卷与冲突演示、自测说明。

未改动：`tests/test_api.py`、`tests/smoke_http.py`（原样保留并全部通过，证明 v1 行为零回归）、`requirements.txt`（无新增依赖）。

## 3. 实测结果（本沙箱真实执行）

环境：Linux x86_64，Python 3.11.2；用 `uv` 建 `/workspace/.venv` 按 `requirements.txt` 安装，
关键版本与 Docker 钉版完全一致：`fastapi 0.165.2`、`uvicorn 0.40.0`、`pydantic 2.14.4`
（另装 `pytest 9.2.0`、`httpx 0.29.0` 供测试）。

1. **全量 pytest**：`python -m pytest tests/ -q` → **17 passed**
   （`test_api.py` 9 个 v1 用例 + `test_sender_bags.py` 8 个 v2 用例；
   并发用例跑 8 轮双线程争用，每轮恰好一个成功、一个 409，库内自然键计数恒为 1）。
2. **v1 真实 HTTP 回归**：以 Dockerfile 同款命令
   `MAILROOM_DB=/tmp/mailroom-fresh.db python -m uvicorn app.main:app --host 127.0.0.1 --port 8000`
   启动后运行 `python tests/smoke_http.py` → 末尾“全部断言通过”（21 个调用点，含重号退回、
   hold、force 撤单重开、互换、幂等回执）。
3. **v2 三主线 HTTP 演示（全新库，:8002，最终版脚本）**：
   `BASE=http://127.0.0.1:8002 python tests/demo_http.py` → 退出码 0，
   **69/69 项断言通过**。覆盖：同 018 两袋分开签收与不串袋、重复标识 409、已签再开 409、
   标签重开与贴号重开两条改址链路、换单链/回执追溯、补记成功、冲突两个先后方向、败方记录保留。
4. **真实旧 SQLite 卷 HTTP 迁移**：先 `python -m app.legacy_seed /tmp/legacy-volume/mailroom.db`
   （文件中仅 v1 三张表、3 张投递单、1 张回执），再用 `MAILROOM_DB` 指向它启动 :8001。
   启动后自动出现 `bags/senders` 表，`BAG-LEG-018`、`BAG-LEG-WAIT` 以 `origin=legacy`
   自动补登且身份字段为空；运行同一 demo（自动识别种子分支）→ **67/67 项断言通过**：
   旧链 `DN-LEG-001(cancelled)→DN-LEG-002(signed)` 与 `RC-LEG-002` 可读、
   `DN-LEG-W1` 凭原单号签收成功、补记 `S-LEG/018` 后 by-label 追溯完整、
   新袋争用返回 409 且 `existing_bag_no=BAG-LEG-018`；直接查库确认旧表行数未被迁移改动。
5. **/docs 与 OpenAPI**：`GET /docs` → 200 且页面含 Swagger UI；`/openapi.json` 正常，
   共 15 个路径 / 19 个操作，新路由（`/api/bags`、`/api/bags/backfill`、
   `/api/bags/by-label`、`/api/bags/by-sticker`、`/api/bags/{bag_no}/stickers`、
   `/api/senders` 等）均已注册且字面路由先于 `{bag_no}` 匹配。
6. **Compose 配置**：`docker-compose.yml` 通过 YAML 解析，三个服务与命名卷、健康检查
   命令、profile 命令均符合预期；所有 Python 文件 `py_compile` 通过。

## 4. 待补项 / 限制（如实说明）

- **本沙箱没有 Docker**：`docker` 二进制与 daemon 均不存在、当前用户无 root/sudo，
  因此未能在本机实际执行 `docker compose up --build`。已用与 Dockerfile 完全相同的
  Python 3.11 + 钉版依赖 + 同款 uvicorn CMD 完成全部运行验证，并静态校验了 compose；
  在带 Docker 的交付环境按 README 三条命令即可复现（含 `--profile demo` 自动化演示）。
  这是本次唯一未能在沙箱内闭环的验证项。
- 接口沿用基线的“无鉴权”信任模型（收发室内网演示）；如需多柜员权限/审计，待后续加认证。
- 一个旧袋的补记标识只允许一次（重复同一补记幂等；改成另一标识返回 409），
  未提供管理员更正接口；如业务需要可再加 `PATCH /api/bags/{bag_no}/label`（带审计）。
- 收发室贴号每袋至多一个、不可改贴（同号重复幂等）；这是按题意“加贴号”的严格解读。
- 并发争用的自动化用例是“多线程直接调用路由函数 + 真实 SQLite 文件库”，
  已能触发真实锁与唯一索引竞争；多进程/多容器争用由同一索引与 `BEGIN IMMEDIATE` 保证，
  未额外写多进程压测。
- FastAPI 默认 Swagger 静态资源走 CDN；完全离线的演示环境可改为本地挂载 swagger-ui 资源。
- `tests/demo_http.py` 的固定业务编码面向全新库（compose demo profile 即全新卷）；
  对同一库重复运行需 `docker compose down -v` 或更换 `BASE` 指向新库（脚本对旧卷种子有自适应分支）。

## 5. 建议的交付复核命令

```bash
python -m pytest tests/ -q
docker compose config                      # 有 Docker 时校验编排
docker compose up --build                   # 打开 http://localhost:8000/docs
docker compose --profile demo up --build --abort-on-container-exit --exit-code-from demo
```
