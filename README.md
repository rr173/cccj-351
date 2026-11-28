# 课堂分数演算服务

用 Python + FastAPI + SQLite 实现的课堂演算服务。**不识别自然语言**：学生只能从教师
为每个空定义的有限卡片集合里选值，只能引用教师预定义的证明模板。

## 领域模型

- **空（Blank）**：题单上的一个位置，带一个有限的可填卡片集合 `cards`、是否必填、
  以及一个或多个**可替代的证明模板**。
- **模板（Template）**：含本空的允许值 `allowed_value` 和若干必须**同时**满足的
  先修空（每个先修空要求当前已确认且取值落在其允许集合内）。不含先修空的模板是
  **基础模板**，可作为推导起点。
- **条目状态机**（每个方法内、每个空一条）：
  - `empty` 未填
  - `filled` 已填卡片但未显式确认，**不能作为前提**
  - `confirmed` 已显式确认，且当前由某模板 + 已确认先修空（或基础模板）支持，可作前提
  - `review` 原确认失去全部支持，**原答仍展示**但不能作前提，须学生重新请求确认

## 规则如何落地

| 需求 | 实现位置 |
| --- | --- |
| 有限卡片、自由文本拒绝 | `engine.check_card`，`storage.fill_entry` |
| 每个空须显式确认才能作下一步前提 | `Entry.usable_as_premise`，`matching_templates` 只认 `confirmed` |
| 可替代模板，先修空须同时满足 | `engine.Template.requires`，`matching_templates` |
| 组整体提交、循环不能自证、系统判定模板与次序、最终须有根 | `engine.resolve_grounded`（不动点求解，组内未落地空不进前提视图） |
| 纠正后失去全部证据的下游转待复查、原答保留 | `engine.cascade_review` + `invalidate` 事件 |
| 另一套模板仍被已确认空支持则保留 | `cascade_review` 只在 `is_supported` 为假时降级 |
| 条件恢复也须重新确认 | review 不自动回 confirmed；被改的空自身回到 filled |
| 两条方法、分支继承确认快照、之后彼此独立 | `storage.branch_method`（深拷贝 entry 快照） |
| 兄弟分支可见但不可引用其确认 | 前提查找严格限定在同一方法的 entry 集合内 |
| 交卷必填空全部确认 + 历史冻结 | `storage.submit_method`（审计 + 快照 + `status=submitted`） |
| 已交方案分草稿不改原卷 | 分支对已提交方法强制 `is_draft`，原方法只读、快照独立 |
| 两个终端不得让无依据确认混入交卷 | 每方法 `revision` 乐观锁（`BEGIN IMMEDIATE` 串行化）+ 交卷前全量证据审计 |

## 目录

```
fraction_lab/
  db.py        SQLite 连接与表结构
  engine.py    纯领域逻辑（无 IO）：模板匹配、有根推导、级联待复查
  schemas.py   Pydantic 请求模型与错误类型
  storage.py   事务服务：填写/确认/分支/交卷，乐观锁与事件流
  main.py      FastAPI 路由
seed.py        分数基本性质（1/2 = 2/4 或 3/6）示例题单
smoke_http.py  真实 HTTP 端到端冒烟
tests/         14 项规则测试
```

## 运行

依赖在本环境装在项目本地 `.pylibs`（系统 Python 无 pip、用户 site 被禁用）：

```bash
python3 -m pip install --target=.pylibs -r requirements.txt   # 有 pip 的环境
./run.sh                                                      # 启动，默认 :8000
# 或：PYTHONPATH=.pylibs python3 -m uvicorn fraction_lab.main:app --reload
```

交互式文档：`http://localhost:8000/docs`。

初始化示例题单并测试：

```bash
PYTHONPATH=.pylibs:. python3 seed.py
PYTHONPATH=.pylibs:. python3 -m pytest -q
python3 smoke_http.py        # 需先启动服务
```

## 主要 API

教师端：

- `POST /api/worksheets` 定义题单（空、卡片集合、模板与先修空，服务端做完整性校验）
- `GET  /api/worksheets` / `GET /api/worksheets/{id}`
- `GET  /api/worksheets/{id}/attempts`

学生端（所有写请求都带 `expected_revision` 做乐观并发控制）：

- `POST /api/worksheets/{id}/attempts` 开题，自动建根方法
- `GET  /api/attempts/{id}` 查看同一尝试下全部方法（**兄弟方法可见**）
- `GET  /api/methods/{id}` / `GET /api/methods/{id}/events`
- `POST /api/methods/{id}/fill` 填/纠正一个空（触发下游级联待复查）
- `POST /api/methods/{id}/confirm` 显式确认一个空或相互引用的步骤组
  （`{"blank_ids": [...], "updates": {...}, "expected_revision": n}`）
- `POST /api/methods/{id}/branch` 从**当前已确认**步骤创建分支，继承当时证明快照
- `POST /api/methods/{id}/submit` 交卷（必填空全确认 + 证据审计，通过后冻结）
- `GET  /api/methods/{id}/submission` 取冻结快照

错误统一为 `{"error": {"code", "message"}}`，典型 code：`engine`（违反领域规则）、
`ungrounded_confirmation`（无有根推导/循环自证）、`revision_conflict`（并发冲突）、
`method_frozen`（已交卷只读）、`required_blanks_unconfirmed`、`blank_empty`。
