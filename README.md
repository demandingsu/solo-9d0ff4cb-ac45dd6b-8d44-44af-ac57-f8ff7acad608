# 版画坊续印台

海报印到一半时的续印管理网页：登记印台当前色版与每张纸的应印/已印版序，
自动把**错版纸单列重印**，为其余纸排出**换版次数最少**的续印单；
师傅按批回报实装色版与本批实印纸张，系统只登记勾中的纸，按实报结果更新
重印名单并重排余下批次，**旧批回报一律退回**。进度全部保存在 SQLite。

印完的海报还要叠齐一次裁成同样大小：新增的**叠裁页**（导航栏「叠裁页」或
仪表盘按钮进入 `/cut`）按 0.1 毫米刻度登记纸面/成品宽高、每张已印完纸的
矩形图文框与至多两处矩形瑕疵，求出**整叠共用的最优裁位**（同裁张数最多），
出裁单、师傅凭单领纸后整叠记为已领；作业重建或尺寸/候选纸/标注变化时
**旧单自动退回、纸张状态照旧**。

## 启动（Docker Compose）

```bash
docker compose up --build
# 浏览器打开 http://localhost:5000
```

- 数据库落在命名卷 `printshop-data` 的 `/data/printshop.db`，容器重建不丢进度。
- 生产环境请通过环境变量覆盖 `SECRET_KEY`；数据库路径由 `DATABASE` 控制。

本地无 Docker 时也可直接运行：

```bash
pip install -r requirements.txt
DATABASE=./instance/printshop.db python wsgi.py
# 或 gunicorn -b 0.0.0.0:5000 wsgi:app
```

## 业务规则与实现

### 建档（`/setup` → `/create`）

- 最多 6 张纸，每张应印/已印版序最多 4 道，色版用逗号分隔（如 `青,品,黄,黑`）。
- 已印版序与应印版序**开头对不上**的纸标记为 `reprint`，单列在仪表盘的
  「重印名单」，不参与续印排程；已印完（前缀等长）的纸标记为 `done`。
- 其余 `active` 纸按剩余版序进入排程。校验：空作业拒收、超 4 道拒收、纸号重复拒收。

### 最小换版排程（`printshop/scheduler.py`）

把每张纸的剩余版序看成队列，一批只能印同一种色版，本批把所有「队首正好是
该色版」的纸各推进一步。问题规模极小（≤6 张 × ≤4 道），用 **Dijkstra 状态
搜索**求换版次数最少的批次序列，状态为每张纸的已推进步数，边权为「本批色版
与当前装机色版不同则 1」——首批若与印台当前色版相同则零换版。
`tests/test_scheduler.py` 用逐纸顺序全排列穷举对照，验证换版次数确实最优。

### 回报（仪表盘批次卡片 → `/report`）

- 师傅填**实装色版**、勾选本批实际印过的纸；只有勾中的纸会登记。
- 实装色版与该纸应印的下一道相同：已印版序追加一道，印完转 `done`。
- 实装色版不符：勾中的纸判错版，转 `reprint`，版序不追加。
- 未勾选的纸不做任何改动；批次关闭后，按当前所有 `active` 纸的实际剩余队列、
  以**实装色版为新的装机色版**重新排程（已回报批次保留为审计轨迹）。
- 已回报批次再次提交 → 提示「旧批回报一律退回」，库内零改动；
  非队首的待回报批次同样拒收，保证严格按批顺序回报。

### 叠裁页（`/cut` → `/cut/plan`、`/cut/annotate`、`/cut/order/<id>/claim`）

把印完的海报叠齐、按同一成品框一次裁成同样大小。所有几何量一律以
**0.1 毫米为整数刻度**存储（表单填毫米、最多一位小数，`1200` → 12000、
`20.5` → 205；拒绝两位以上小数与非数字），坐标原点为每张纸**左上角**；
纸面宽、高各最多 `1200.0 mm`（12000 刻度），成品宽高不得超过纸面。

- **标注**：只列出当前作业中 `done`/`reprint_done`（已印完）的纸；每张纸
  填一个必填的矩形图文框 `(x,y,w,h)` 与至多两个可选矩形瑕疵（四项全空即
  无此瑕疵，填则四项齐全），所有矩形必须在纸面内。已领走的纸标注锁定、
  只读展示。
- **共用裁位优化**（`printshop/cutting.py` 的 `best_shared_cut`）：
  对候选纸（已印完 + 有标注 + `cut_status='available'`）选**同一个**
  `(x,y)` 裁位，使可行纸数最多；并列取最靠上、再最靠左的裁位。
  可行条件：成品框在纸内（`0≤x`、`x+fw≤pw` 等）、完整包住该纸图文框
  （边重合允许）、与每个瑕疵**无正面积重叠**——仅共边/共点的「贴边」合法。
  搜索在整数刻度网格上进行；每张纸的可行域是图文框 containment 区间
  减去至多两个瑕疵的禁放矩形，成员关系只在整数边界变化，故收集全部
  x/y 边界做坐标压缩，逐单元代表点评估（规模 ≤6 纸 × 3 矩形，毫秒级），
  结果与全网格逐点穷举在 120 组随机小例上完全一致（见
  `tests/test_cutting.py` 的 `test_optimizer_matches_exhaustive_grid`）。
- **出单**：`POST /cut/plan` 保存尺寸、实时预览并生成 `cut_order`
  （状态 `issued`，快照含共用裁位、入选纸号、每纸矩形与上下文指纹）。
  最优张数为 0（无候选纸，或图文框超成品/瑕疵封死所有裁位）时
  **只给「无纸可裁」提示、不落单**。页面同时有不落单的实时预览。
- **凭单领纸**：师傅下刀前在裁单卡片点「凭单领纸」
  （`POST /cut/order/<id>/claim`）；领纸成功把单内**整叠**纸的
  `sheet.cut_status` 置为 `claimed` 并回写 `cut_order_id`，裁单转
  `claimed`。此后出单的候选集合排除已领纸（可对剩余纸再出下一单）。
  重复领纸、领已退回单均被拒收。
- **旧单退回**：每次打开 `/cut`、保存标注或领纸前，用
  `context_fingerprint`（尺寸 + 全部纸状态 + 标注的 SHA-256 前 16 位）
  核对所有 `issued` 裁单；指纹不符（尺寸/候选纸/标注有变）或所属作业
  已不是最新作业（`/create` 重建、`/job/<id>/reset` 清空时也会主动把
  全部待领单置 `returned`）时，旧单记为 `returned` 并写退回原因与时间，
  页面提示「旧单已退回」。**退回只改裁单状态，不动纸张领纸状态**；
  已领裁单是审计记录，不受后续变化影响。裁单记录最近 12 单在页面底部。

### 数据模型（SQLite，`printshop/db.py`）

| 表 | 关键字段 |
| --- | --- |
| `job` | `current_plate`（建档时装机色版） |
| `sheet` | `paper_no`、`should_seq`、`printed_seq`、`status`（active/done/reprint/reprint_done）、`cut_status`（available/claimed）、`cut_order_id` |
| `batch` | `seq_no`、`plate`、`paper_nos`、`status`（pending/reported）、`actual_plate`、`reported_papers`、`reported_at` |
| `cut_setting` | 单行 `id=1`：`paper_w/paper_h/finish_w/finish_h`（0.1mm 整数） |
| `cut_annotation` | 每纸一行：`art_x/y/w/h`（必填图文框）、`defect1_*`、`defect2_*`（各四列，可空），`UNIQUE(job_id,sheet_id)` |
| `cut_order` | `seq_no`、尺寸四列、共用裁位 `cut_x/cut_y`、`paper_nos`、`plan_json`、`fingerprint`、`status`（issued/claimed/returned）、`return_reason`、`claimed_at/returned_at` |

单作业模型：重新建档会清空旧作业（页面上有「清空重建」按钮，带确认）。
旧库启动时 `init_db` 自动给 `sheet` 补 `cut_status/cut_order_id` 两列
（并发迁移对 `duplicate column` 幂等），新表 `CREATE TABLE IF NOT EXISTS`。

## 实测

```bash
pip install pytest
PYTHONPATH=. pytest tests -q
```

本次叠裁功能交付时本机结果（Python 3.11 虚拟环境，Flask 3.1.3 / pytest 9）：

- `pytest tests -q` → **158 passed**：
  - 原有续印排程/端到端 11 个测试全部保持通过；
  - `tests/test_cutting.py` 137 项：刻度解析与校验、贴边/面积重叠语义、
    手工共用裁位场景，以及 **120 组随机小例与全网格逐点穷举对照**
    （最优张数与字典序最小裁位全部一致）；
  - `tests/test_cut_app.py` 10 个端到端场景：无作业跳转、标注→预览→出单→
    改标注退单→重出单→凭单领纸→已领纸排除且剩余纸无纸可裁、
    绕开页面直接改库后领旧单被指纹拒收、`/create` 与 `/reset` 重建退单、
    无标注提示、超 1200mm/成品超纸/两位小数校验、越界标注拒收、
    贴边入选而压瑕疵排除、跨应用实例持久化。
- **真实 HTTP 网页试跑**：用与 Dockerfile 相同的
  `gunicorn --bind 127.0.0.1:5000 --workers 2 wsgi:app` 启动
  （`DATABASE=/tmp/cut_trial/data/printshop.db`），再用 curl 带 cookie
  罐按浏览器路径逐表单操作，脚本 `web_trial.sh` 的 **60 项断言全部 PASS**
  （脚本与逐页 HTML 留档在交付环境 `/tmp/cut_trial/`，含
  `transcript.log` 与 `pages/`）。试跑场景与结果：
  - 建档 4 张全部印完的纸（纸面 300.0×200.0mm、成品 200.0×150.0mm），
    逐张标注图文框与瑕疵；p1/p2 的瑕疵分别与 `(20.0,10.0)` 裁位的
    左/上边**贴边**，p4 图文框宽 250mm 超过成品宽；
  - 预览与裁单 #1 均给出**共用裁位 `x=20.0mm, y=10.0mm`，同裁 p1、p2、p3
    共 3 张**（p4 排除）；
  - 修改 p3 图文框高度（100→101mm）后，旧单 #1 在保存标注/页面核对时
    自动置「已退回」，原因记录为「出单后尺寸、候选纸或其标注发生变化…」，
    纸张状态未变；按新标注重出单 #2，共用裁位变为 `(20.0, 11.0)mm`；
  - 凭单领取 #2 → 页面与库内确认 p1/p2/p3 整叠 `claimed`、裁单 `claimed`
    并记录领纸时间，再次出单只剩 p4 → 页面给出「无纸可裁」；
  - 再建作业 B 出裁单 #3 后用 `/create` 重建作业 C，#3 被主动退回，
    页面裁单记录显示「作业已重建，旧单退回」；gunicorn 错误日志无异常。

> 余项：本交付沙箱内没有 Docker 守护进程与 `docker` CLI（仅有容器内
> 环境），因此未能在此机实际执行 `docker compose up --build`；
> `docker-compose.yml`/`Dockerfile` 未改启动方式，新模块位于被
> `COPY printshop ./printshop` 整体复制的包内，且已用相同 gunicorn
> 命令（2 worker）+ SQLite 卷路径环境实测通过。在带 Docker 的环境执行
> `docker compose up --build` 后打开 http://localhost:5000/cut 即可复核。

## 目录

```
printshop/
  app.py         # Flask 路由：建档、仪表盘、回报、清空重建；重建时联动退单/清标注
  cut_routes.py  # 叠裁蓝图：/cut 页面、标注保存、出单、凭单领纸、指纹核对与旧单退回
  cutting.py     # 0.1mm 刻度解析、矩形几何、坐标压缩的共用裁位最优解、上下文指纹
  scheduler.py   # 前缀判定 + Dijkstra 最小换版排程
  db.py          # SQLite 连接、建表、旧库补列迁移
  templates/     # base / setup / dashboard / cut 四个页面
tests/           # 排程单测（含穷举对照）、续印端到端、叠裁算法穷举对照、叠裁端到端
wsgi.py         # gunicorn 入口
Dockerfile, docker-compose.yml, requirements.txt
```
