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

## 同伴互评（可补位）

交卷后老师可发起一轮同伴互评，让学生评阅同题单同学的已交卷方法。

- **建轮**：老师从同一题单选若干**已交卷**方法，每位学生至多入选一份，
  取原作答人的学生标识为作者；本轮只由这些学生互评，老师给每人一个
  非负整数评阅上限。每份卷需**两位不同同学**评阅，不能评自己的卷。
- **派单**：建轮或修改回避关系后，服务用最小费用最大流在这些约束下
  **覆盖尽可能多的名额**；同覆盖下**优先保留数量最多的未认领派单**。
  已认领/已交评语且仍合格的任务钉住不动并继续占用额度；允许缺额，
  教师视图里每份卷都能看到 `missing`（还缺几位评阅人）。
- **回避**：发布前老师可随时整体替换有向回避关系（某学生不能评某作者），
  修改与派单重排在**同一事务**提交——不会看到新回避配旧派单。
  失去资格的任务即时失效（已交评语随任务退出本轮结果）；被取消的旧任务
  不可复用，重新获派一律发新任务；被调换的未认领任务同样失效。
- **认领与评语**：学生列出派给自己的任务，认领后阅读冻结卷快照并交一条
  评语。重送同一认领或同一评语（同内容或同 `client_token`）返回既有结果，
  不多占名额、不多写评语。
- **发布**：每份卷都收满两条有效评语才能一次发布；发布后派单与评语冻结，
  作者可读回自己的完整评语，原交卷保持原样。失效评语不会被纳入发布。
- **身份**：调用者身份由可信上游以请求头提供（无需接入学校登录）——
  教师端 `X-Role: teacher`；学生端 `X-Student-Id`（非 ASCII 标识按
  百分号编码携带 UTF-8）。评阅人只能操作本人任务，作者只能读本人结果。

## 正式小测（限时答卷）

老师可把现有题单用作**限时小测**：指定题单、学生名册、入场起止时刻与每人可用时长，
按名册收回每人的一份正式答卷。正式答卷**独立于普通练习**：它使用自己的
`attempt`/`method`（`formal=1`），普通练习接口不能看到或改写它，也不能把它
送入普通交卷或同伴互评；原有练习/互评行为不变。

- **入场**：名册内学生可从入场开始时刻起、在结束时刻前**首次入场**并开始计时；
  重连或重送入场请求返回**同一份卷**，不重置计时。名册外学生拒绝入场。
  入场前的时间、以及入场前的停表时间都不计入个人时长。
- **计时**：个人可用时长为墙钟时长，但**停表区间不计入消耗**。到期时刻随停表
  顺延；所有量都由库中持久化的墙钟时刻计算，服务重启后仍按实际经过时间计时。
- **停表/解除**：老师可随时对**全班**或**单个学生**发起停表，凭停表标识解除。
  同一作用域存在未解除停表时重送停表返回既有结果；重复解除返回既有结果。
  只要还有适用于该学生的停表，其个人时长就不消耗；**重叠停表取并集**，不会
  额外增加可用时长。停表期间学生**可查看**自己的答卷，但不能填写、确认或交卷。
- **收卷**：学生可提前交卷；时长用尽则自动收卷。两种方式都按**当时**的作答状态
  冻结整份卷（含未完成的空），并记录收卷**原因**（`submitted` / `timeout`）与
  收卷时刻。到期时刻起拒绝新作答；即使到期后无人访问或服务离线，之后查询也会
  得到按**实际到期时刻**冻结的同一份卷。重复查询/重送交卷返回同一结果。
- **并发**：停表、解除、作答与收卷的写事务都取服务端判定时刻并在
  `BEGIN IMMEDIATE` 内串行化；作答写事务先结算到期再写入，停表创建事务先结算
  全部到期卷再落停表，因此**已到期或已交卷的作答不会被后来的停表恢复**。
- **身份**：教师 `X-Role: teacher`；学生 `X-Student-Id`（非 ASCII 标识按百分号
  编码携带 UTF-8）。学生只能作答/查看自己的卷；老师管理小测并查看名册进度与
  已收卷面。

## 正式小测成绩（发布、勘误与申诉）

收卷结束后老师可为小测发布正式成绩，之后用**勘误**改正全班评分细则，用**申诉
裁决**兑现给个别学生的定分。评分只读收卷冻结快照，不改写收卷证据，也不影响
普通练习与同伴互评。

- **发布**：入场窗口已结束且所有入场学生均已收卷后才能首次发布；按小测规则
  已到期的卷在发布时按实际到期时刻结算收卷并参与评分，即使此前无人查询。
  未入场者记缺考，无分数。老师给每空设**整数满分**，并给该空的若干合法卡片
  设 0 到满分之间的分数；只有处于 `confirmed` 状态的卡片按细则取分，未列的
  卡片和其他状态得零，总分为各空之和。
- **勘误**：首次发布后各空满分固定。老师提交以**现行细则版本**为基础的勘误，
  修改部分空的卡片给分规则并一次向全班发布（产生新细则版本与成绩版本）。
  申诉裁决不产生新细则版本，因此不会使勘误过期；但已有另一版细则发布时，
  基于旧细则的勘误被拒绝（`stale_rubric_base`）。
- **申诉**：学生对本人**当前成绩版本**上的一个空提交申诉（附所见版本与理由），
  同一空至多一宗待裁决申诉。老师可驳回或给该空定一个不超过满分的非负整数分，
  均须附裁决理由。批准即产生新成绩版本并更新该生成绩，此后该空以定分为准、
  不再受理新申诉；勘误重评也必须兑现该定分。
- **勘误与待裁决申诉**：发布勘误时，若某宗待裁决申诉所针对的空按细则算出的
  分数改变，该申诉结束并标为 `needs_resubmit`（需重提，终态——即使之后分数
  改回也不能再裁决）；其他待裁决申诉继续有效。
- **版本**：首次发布、勘误发布、申诉批准各产生一个正式成绩版本；旧版本的
  分项、总分与分数来源（哪版细则 / 哪次批准裁决）均可按版本查阅。老师可看
  全班，学生只看本人（含本人旧版与缺考记录）。
- **并发与幂等**：发布、勘误、申诉、裁决都在 `BEGIN IMMEDIATE` 事务内串行化，
  成绩与申诉状态一起反映某个串行顺序。写操作支持 `client_token` 重送：同一
  调用者在同一小测内同标识同内容返回原操作结果，异内容拒绝
  （`idempotency_conflict`）。

## 目录

```
fraction_lab/
  db.py             SQLite 连接与表结构
  engine.py         纯领域逻辑（无 IO）：模板匹配、有根推导、级联待复查
  review.py         互评派单匹配（无 IO）：最小费用最大流，最大覆盖 + 最多保留
  schemas.py        Pydantic 请求模型与错误类型
  storage.py        事务服务：填写/确认/分支/交卷，乐观锁与事件流
  review_storage.py 互评事务服务：建轮/回避/派单重排/认领/评语/发布
  formal_clock.py   正式小测计时（无 IO）：停表并集、已用/剩余/到期时刻
  formal_storage.py 正式小测事务服务：建测/入场/停表/作答/收卷/进度
  grading.py        小测评分（无 IO）：细则校验、勘误合并、冻结卷面评分
  grading_storage.py 成绩事务服务：发布/勘误/申诉/裁决/版本与幂等
  main.py           FastAPI 路由
seed.py        分数基本性质（1/2 = 2/4 或 3/6）示例题单
smoke_http.py  真实 HTTP 端到端冒烟
tests/         规则 + 互评 + 正式小测 & 计时测试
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

互评·教师端（需 `X-Role: teacher`）：

- `POST /api/worksheets/{id}/review-rounds` 建互评轮
  （`{"method_ids": [...], "quotas": {"学生": 上限}}`，立即完成首轮派单）
- `GET  /api/worksheets/{id}/review-rounds` 本轮次列表
- `GET  /api/review-rounds/{id}` 教师视图：配额使用、回避关系、
  每份卷的派单、`missing` 缺额与有效评语录数
- `PUT  /api/review-rounds/{id}/avoidances` 整体替换回避关系并原子重派
- `POST /api/review-rounds/{id}/publish` 发布（每卷须两条有效评语）

互评·学生端（需 `X-Student-Id`）：

- `GET  /api/review-rounds/{id}/my-tasks` 列出派给我的任务（含冻结卷快照）
- `GET  /api/review-tasks/{id}` 任务详情（限本人）
- `POST /api/review-tasks/{id}/claim` 认领（重送幂等）
- `POST /api/review-tasks/{id}/comment` 交一条评语（`client_token` 幂等）
- `GET  /api/review-rounds/{id}/my-results` 发布后读回自己试卷的完整评语

正式小测·教师端（需 `X-Role: teacher`）：

- `POST /api/formal-quizzes` 建正式小测
  （`{"worksheet_id", "students", "entry_start", "entry_end", "duration_seconds"}`，
  可选 `title` 与 `client_token` 幂等键）
- `GET  /api/formal-quizzes` 小测列表
- `GET  /api/formal-quizzes/{id}` 名册进度（未入场/作答中/已交/已到期）、
  收卷统计、停表列表与已收卷面
- `GET  /api/formal-quizzes/{id}/papers` 全部已入场答卷（含未收卷当前卷面）
- `GET  /api/formal-quizzes/{id}/papers/{student}` 指定学生答卷
- `GET  /api/formal-quizzes/{id}/pauses` 停表记录
- `POST /api/formal-quizzes/{id}/pauses` 发起停表
  （`{"student": ...}` 为单人，缺省为全班；可选 `client_token`）
- `POST /api/formal-quizzes/{id}/pauses/{pause_id}/resolve` 解除停表（幂等）
- `GET  /api/formal-papers/{paper_id}/submission` 收卷面（教师可读任意卷）

正式小测·学生端（需 `X-Student-Id`）：

- `POST /api/formal-quizzes/{id}/enter` 首次入场并开始计时；重送返回同一份卷
- `GET  /api/formal-papers/{id}` 查看本人答卷（含剩余时长、是否停表、收卷结果）
- `POST /api/formal-papers/{id}/fill` 填写（沿用演算规则；停表/收卷后拒绝）
- `POST /api/formal-papers/{id}/confirm` 确认（沿用演算规则）
- `POST /api/formal-papers/{id}/submit` 提前交卷（重送/到期后返回同一份收卷结果）
- `GET  /api/formal-papers/{id}/submission` 本人收卷面

成绩·教师端（需 `X-Role: teacher`）：

- `POST /api/formal-quizzes/{id}/grading/publish` 首次发布成绩
  （`{"max_scores": {"空": 满分}, "card_scores": {"空": {"卡片": 分数}}}`，
  可选 `client_token`；前提：入场窗口结束且全部入场学生已收卷）
- `POST /api/formal-quizzes/{id}/grading/errata` 发布勘误
  （`{"base_rubric_version": n, "changes": {"空": {"卡片": 分数}}}`，
  一次向全班重评并结束受影响待裁决申诉）
- `GET  /api/formal-quizzes/{id}/grading` 当前细则 + 当前版本全班成绩单 + 申诉统计
- `GET  /api/formal-quizzes/{id}/grading/versions` 成绩版本列表
- `GET  /api/formal-quizzes/{id}/grading/versions/{n}` 指定版本全班成绩单
  （分项、总分与分数来源）
- `GET  /api/formal-quizzes/{id}/appeals` 全部申诉（可按 `?state=` 过滤）
- `POST /api/formal-quizzes/{id}/appeals/{appeal_id}/ruling` 裁决
  （`{"decision": "approve" | "reject", "score": 定分, "ruling_reason": "..."}`，
  批准产生新成绩版本）

成绩·学生端（需 `X-Student-Id`）：

- `GET  /api/formal-quizzes/{id}/my-grade` 本人当前已发布成绩（含缺考记录）
- `GET  /api/formal-quizzes/{id}/my-grade/versions/{n}` 本人旧版成绩
- `POST /api/formal-quizzes/{id}/appeals` 提交申诉
  （`{"blank_id", "report_version", "reason"}`，可选 `client_token`；
  只接受当前成绩版本）
- `GET  /api/formal-quizzes/{id}/my-appeals` 本人申诉及处理结果

错误统一为 `{"error": {"code", "message"}}`，典型 code：`engine`（违反领域规则）、
`ungrounded_confirmation`（无有根推导/循环自证）、`revision_conflict`（并发冲突）、
`method_frozen`（已交卷只读）、`required_blanks_unconfirmed`、`blank_empty`、
`task_cancelled`（任务已失效）、`task_not_claimed`（未认领先交评语）、
`comment_conflict`（重复/改写评语）、`incomplete_reviews`（评语不足不能发布）、
`round_published` / `round_closed`（发布后冻结）、`formal_paper`（正式答卷不能走
普通练习接口/互评）、`not_in_roster`、`entry_not_open` / `entry_closed`（不在入场
窗口）、`paper_paused`（停表中不能作答）、`paper_collected`（已收卷不能再作答）、
`not_collected`（尚未收卷）、`entry_window_open` / `papers_pending`（未到发布
时机）、`already_published` / `not_published`、`invalid_rubric`（细则非法）、
`stale_rubric_base`（勘误基于旧细则）、`stale_report_version`（申诉基于旧成绩
版本）、`appeal_pending` / `blank_finalized` / `appeal_closed`（申诉状态冲突）、
`not_graded`（缺考无成绩）、`invalid_score`（裁决定分非法）、
`idempotency_conflict`（同标识异内容重送）。
