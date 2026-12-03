# 盐田晒卤结晶台（27-saltbrine）

**所属领域**：其它垂类 · 盐业晒卤结晶与堆坨发运

## 主链路

纳潮池账登记 → 蒸发池卤度采集 → 卤度快照封存 → 结晶出盐分级 → 堆坨入库 → 发运扣坨余盐

## 技术栈

- FastAPI + SQLite（`SALTBRINE_DB`）
- Vue 3 CDN 多页前台（全中文）
- 单服务 Docker，端口 **13140**

## 一键起栈

```bash
cd projects/27-saltbrine
docker compose up -d --build
```

浏览器访问 `http://127.0.0.1:13111/login`

## 本地开发

```bash
pip install -r requirements.txt
set SALTBRINE_DB=data/saltbrine.db
uvicorn app:app --host 127.0.0.1 --port 13140
pytest
```

## 账号

| 账号 | 口令 | 权限 |
|------|------|------|
| salter | brine-demo | 写 |
| viewer | brine-demo | 只读 |

## 空桩

- `backend/refract_stub.py` 外置折光盐度计
- `backend/humidity_stub.py` 滩面湿度仪

未接通时禁止用缓存顶替 live 读数。

## 后端模块

`store` `identity` `mutex` `policy` `tide_flow` `evaporate_flow` `brine_seal_flow`
`gate_flow` `crystal_flow` `mound_flow` `ship_flow` `refract_stub` `humidity_stub` `chronicle`

## sb_f01 · 东门结晶廊拓印闸（SLP-01 缺批绿灯出证）

晨巡东门结晶廊见封存拓印模糊（编号 **saltbrine-01**）。主链路口径**择甲落地，不与乙（影子分级草案簿）混用**：

- **甲口径（已落地）**：开证与「卤度封存齐备性 + 拓印/骑缝批号同窗核对」捆进
  **同一个数据库事务**（`CrystalGradeFlow.issue_formal_grade` 内同一连接完成
  闸判定 → 活跃证去重 → 正式证 INSERT → 审计 INSERT）。快照缺席、拓印缺失/模糊、
  批号不符、借邻池批号/硫酸纸蘸影、窗口未核，一律 `PolicyViolation`（HTTP 409）
  并整段回滚，`sb_crystal_grade` 正式证表与 `issue_grade` 审计**零增**。
- 闸链三表（schema v4）：`sb_rubbing`（拓印）、`sb_gate_window`（同窗核对窗口）、
  `sb_gate_ledger`（东门廊出证闸册骑缝批号）；
  另有部分唯一索引 `ux_sb_grade_active_seal ON sb_crystal_grade(brine_seal_id) WHERE voided=0`
  兜底双会话/跨进程争用，落败方返回 `GRADE_DUP`/`GATE_RACE`。
- 拓印批号与闸册骑缝批号必须在同一 `window_code` 内一致且池属相同；
  种子内置 saltbrine-01 模糊拓印场景（`SEAL-SB01` / `WIN-SB01-0612`）。

闸口接口：`POST /api/gate/rubbing`、`POST /api/gate/window/open`、
`POST /api/gate/ledger/cross-batch`、`POST /api/gate/window/verify`、
`GET /api/gate/state`、`GET /api/gate/rubbings`、`GET /api/gate/ledger`；
`POST /api/crystal/issue` 新增可选 `rubbing_code`、`window_code`。

红 → 绿 TDD 交付：

```bash
# 三个规定测试文件（首跑须见红；实现后全绿）
pytest tests/sb_f01_snap_cert_jia.py tests/sb_f01_ui_mirage_yi.py tests/sb_f01_gate_race.py -v
pytest                      # 全量 28 项
node tests/sb_f01_ui_harness.js   # 真实 app.js 的结晶页假绿行为 harness
python3 race_sb_f01_snap_cert.py # 自起 uvicorn，双会话双请求 + 8 连对打
```

- `tests/sb_f01_snap_cert_jia.py`：甲事务回滚/零增/邻池借批/同窗/ saltbrine-01 模糊；
  并盯卤度封存服务不得报假绿。
- `tests/sb_f01_ui_mirage_yi.py` + `tests/sb_f01_ui_harness.js`：盯结晶分级页假绿
  （拒绝显红、请求带闸字段、合格/不合格红绿徽标）与五页可达。
- `tests/sb_f01_gate_race.py`：双会话双请求/8 连屏障并发断言仅一成、正式证恒一行。
