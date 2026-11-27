# 园区 IPv6 前缀换代本地演练（FastAPI）

园区接入路由器更换 IPv6 前缀时，已经通过 SLAAC 拿到旧地址的终端不能立刻断网。
本项目用一个**虚拟时钟 + 内存状态机**的 FastAPI 服务，本地演练以下完整过程：

- 预置一个局域网、原 `/64` 前缀、原上联和一条基线 RA；
- 提交新 `/64`、对应的新上联和通告有效时长；
- 控制新路由安装：**暂停 / 恢复 / 报错 / 重试 / 完成**（也可按虚拟时长自动就绪）；
- 推进**虚拟时钟**、立即发送或先排队再批量发送路由器通告（RA）；
- 按终端**源地址查询当前出站上联**；
- 路由就绪前照常通告原前缀；安装失败则一切沿用原配置；
- 换代后只**推荐**新前缀，旧前缀 `preferred-lifetime=0`（不推荐）并按剩余有效期截断附带；
- 旧地址继续走原上联，直到**所有已发送 RA 为旧前缀承诺的最晚 `valid_until`** 才撤路；
- 换代前排队、换代后才实际发出的 RA，以**发送时刻**的首选前缀为准；
- **检查点保存/恢复**：随时把虚拟时钟、工单进度、路由、已发 RA、待发队列
  原子落盘；重启服务（或重建容器并挂同一持久卷）后自动从最近一份保存
  成功的检查点继续，保存期间时钟推进与 RA 发送不受阻塞。

> 这是控制面策略/时序的**状态演练**，不发送真实 ICMPv6 报文、不操作真实路由表或网卡。

---

## 1. 快速开始

### 方式 A：Docker Compose（推荐）

```bash
docker compose up --build
# API + 交互式文档：
#   http://127.0.0.1:8000/docs
#   http://127.0.0.1:8000/healthz
```

另开一个终端，对 Compose 里的服务跑三个关键场景的断言演示：

```bash
docker compose --profile demo run --rm demo
```

也可以直接在宿主机跑 Python 演示 / curl 示例：

```bash
python3 examples/demo.py                      # 仅用标准库，27 项断言
BASE_URL=http://127.0.0.1:8000 ./examples/api_examples.sh
```

Compose 把端口绑定在 `127.0.0.1`，因为演练 API 没有鉴权，不应对局域网暴露。

### 方式 B：本地虚拟环境

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --port 8000
# 或：python -m app.main
```

跑测试：

```bash
pip install pytest httpx        # 测试依赖
pytest                          # 40 passed
```

---

## 2. 预置数据

| 项 | 值 |
|---|---|
| 局域网 | `lan-park` 园区接入网段（本地演练） |
| 路由器 link-local | `fe80::1` |
| 原前缀 | `2001:db8:10:1::/64`（文档保留段） |
| 原上联 | `uplink-alpha`（ISP-A） |
| 原前缀“照常”有效期 | valid 86400s / preferred 14400s |
| 基线 RA | `t=0` 已发送一条，承诺原前缀 `valid_until=86400` |
| 新前缀（示例） | `2001:db8:20:2::/64` |
| 新上联（示例） | `uplink-beta`（提交时自动登记） |

虚拟时钟从 `2026-01-01T00:00:00Z` 起以整数秒计，状态里同时给出易读的
`*_iso` 时间。运行态数据保存在内存中，`POST /api/demo/reset` 随时恢复
初始态；需要跨重启保留进度时用 `POST /api/checkpoint` 落盘（见第 6 节），
检查点默认写在 `./data/checkpoints`（容器内为命名卷 `/data/checkpoints`）。

---

## 3. 核心规则（代码不变量）

实现集中在 `app/engine.py`，与 Web 框架无关。

1. **未就绪不变**：新路由处于 `installing / paused / install_failed` 时，
   RA 只含原前缀，且使用“照常”的完整有效期。
2. **失败回退**：`fail` 后首选前缀、路由表、源地址查询全部维持原配置；
   可 `retry`，也可重新提交工单（旧失败工单标记 `superseded_by`）。
3. **就绪即换代（cutover）**：`complete` 或安装耗时达到
   `install_delay_seconds` 后，首选前缀切到新前缀，新路由 `active`，
   原路由转为 `retained`。
4. **只推荐新前缀**：换代后的 RA 中，新前缀 `recommended=true` 并给提交的
   完整寿命；旧前缀若仍在保留期，则 `preferred_lifetime=0`、
   `recommended=false`，这正是 RFC 4861/8978 重编号时“弃用但仍有效”的写法。
5. **最晚承诺决定撤路时刻**：
   `deadline(old) = max(valid_until of every SENT RA entry for old prefix)`。
   - 换代前每发一条“照常”RA，都可能把 deadline 向后推；
   - 换代后旧前缀条目的寿命被截成 `deadline - now`，其 `valid_until`
     恰好等于现有 deadline，因此**不会再延长承诺**。
6. **到期撤路**：时钟 `now >= deadline` 时，原路由置 `withdrawn` 并写
   `route_withdrawn` 事件；旧源地址查询返回
   `disposition=withdrawn, uplink=null`，新源地址仍走新上联。
7. **排队不固化前缀**：入队时只记录 `queued_at` 和备注；`/api/ra/flush`
   实际构造 RA 时才读取当前首选前缀，并回显 `queue_wait_seconds`。

> 边界说明：如果换代前从未发送过任何旧前缀 RA（没有承诺），旧路由没有
> 保留依据，会在换代当时到期撤回。预置的基线 RA 保证开箱即有一个 deadline。

### 安装状态机

```
            submit
              │
              ▼
        ┌─ installing ◀──── resume ──── paused
        │     │  ▲                       │
   clock/delay  complete              pause()
        │     │  └──── retry ── failed ◀─ fail (from installing/paused)
        ▼     ▼
      ready(cutover)
```

`install_delay_seconds` 是可选的：设置后，只有 `installing` 状态下推进时钟
才累计安装耗时；`paused` 期间推进时钟不计工作量。不设置时用
`/complete` 显式完成，便于确定性演练。

---

## 4. API 一览

打开 `http://127.0.0.1:8000/docs` 可用 Swagger UI 直接试。

| 方法 & 路径 | 作用 |
|---|---|
| `POST /api/demo/reset` | 恢复预置初始状态 |
| `GET  /api/state` | 全量状态：时钟/局域网/上联/路由/工单/队列/已发 RA/事件 |
| `GET  /api/clock` · `POST /api/clock/advance` | 读时钟；`{"seconds":N}` 或 `{"to":T}` 推进 |
| `POST /api/renumbering` | 提交新 `/64`、`new_uplink`、`valid_lifetime_seconds` 等 |
| `GET  /api/renumbering/current` | 当前工单 |
| `POST /api/renumbering/{id}/pause` | 暂停安装 |
| `POST /api/renumbering/{id}/resume` | 恢复安装 |
| `POST /api/renumbering/{id}/fail` | 上报失败（可带 `reason`） |
| `POST /api/renumbering/{id}/complete` | 显式安装完成 → 换代 |
| `POST /api/renumbering/{id}/retry` | 失败后重新安装 |
| `POST /api/ra/send` | 立即构造并发送一条 RA |
| `POST /api/ra/queue` · `GET /api/ra/queue` | 排队（支持 `count`）/ 查看队列 |
| `POST /api/ra/flush` | 按当前首选前缀发送全部排队 RA |
| `GET  /api/advertisements` | 已发送 RA（可用 `?since_sequence=N` 增量拉取） |
| `GET  /api/routes` | 路由表视图（含 deadline/remaining） |
| `GET  /api/routes/query?source=...` | **按源地址查询出站上联** |
| `POST /api/routes/query` | 同上，JSON body `{"source": "..."}` |
| `GET  /api/events` | 事件流（`?after_seq=N`） |
| `POST /api/checkpoint` | **保存检查点**（可带 `{"note":"..."}`），只保留最近一份保存成功的 |
| `POST /api/checkpoint/restore` | **从最近一份检查点恢复**当前演练 |
| `GET  /api/checkpoint` | 检查点元数据 + 启动自动恢复情况 |
| `DELETE /api/checkpoint` | 删除磁盘检查点（不影响当前内存演练） |

错误统一形如 `{"error":{"code":"...","message":"...","details":{...}}}`，
并带合适的 HTTP 状态码（400 地址非法 / 404 工单不存在 / 409 状态冲突 /
422 前缀不是 `/64` 等校验失败）。

### 最短 curl 流程

```bash
B=http://127.0.0.1:8000
curl -s -XPOST $B/api/demo/reset >/dev/null

# 提交新前缀/上联/有效期
curl -s -XPOST $B/api/renumbering -H 'Content-Type: application/json' -d '{
  "new_prefix":"2001:db8:20:2::/64",
  "new_uplink":"uplink-beta",
  "valid_lifetime_seconds":7200}'

curl -s -XPOST $B/api/renumbering/rn-1/complete
curl -s "$B/api/routes/query?source=2001:db8:10:1::23"   # 旧址：retained -> alpha
curl -s -XPOST $B/api/clock/advance -H 'Content-Type: application/json' \
  -d '{"to":86400}'                                       # 到期撤路
curl -s "$B/api/routes/query?source=2001:db8:10:1::23"   # withdrawn, uplink=null
```

完整可复制脚本见 [`examples/api_examples.sh`](examples/api_examples.sh)，
带 27 项断言的标准库演示见 [`examples/demo.py`](examples/demo.py)，
一次真实运行的完整输出留档在
[`examples/sample-output.txt`](examples/sample-output.txt)。

---

## 5. 三个规定演示的时间线

### 5.1 安装失败 → 沿用原配置

```
t=0    基线 RA：OLD/64 valid=86400 -> deadline=86400
       POST /renumbering NEW/64 via uplink-beta, valid=7200   [installing]
       pause -> paused；此时 complete -> 409 install_paused
       resume -> installing；fail(reason=PD 协商超时) -> failed
       POST /ra/send
         └─ RA gen=1，仅 OLD，valid_lifetime=86400（照常、完整）
       query 2001:db8:10:1::23   -> forward / uplink-alpha
       query 2001:db8:20:2::1234 -> install_failed / uplink=null
```

### 5.2 跨换代发送（先排队，发送时再选首选前缀）

```
t=60   POST /ra/queue "换代前排队"                 （只存 queued_at=60）
       POST /renumbering ...
t=120  complete -> cutover，preferred=NEW
t=200  POST /ra/flush
         └─ RA gen=2 preferred=NEW，queue_wait=140
            NEW  : recommended, valid=7200, until=9200
            OLD  : recommended=false, preferred=0,
                   valid=86400-200=86200 (capped), until=86400
```

### 5.3 旧路由到期

```
t=10   complete -> cutover；query OLD -> retained/alpha, remaining=86390
t=86340 send RA：OLD 被截到 60s，valid_until=86400（不延长 deadline）
t=86400 advance：route_withdrawn
       query OLD -> withdrawn, uplink=null
       query NEW -> forward / uplink-beta（新业务不受影响）
       此后 RA 不再包含 OLD；事件流中 route_withdrawn 恰有 1 条
```

---

## 6. 检查点：保存、重启恢复与持久卷

值班员暂停新路由安装后，需要在**服务重启 / 容器重建**后仍能从原进度继续。
检查点把演练的同一状态整体落盘，重启后自动恢复。

### 6.1 保存的内容与恢复后的语义

每次保存都从同一状态导出（`app/engine.py: export_checkpoint`）：

| 状态 | 恢复后的保证 |
|---|---|
| 虚拟时钟 `now` | 回到保存时刻，时钟单调性不变 |
| 工单与安装进度 | `status`、`install_elapsed_seconds`、暂停标记原样恢复，可继续 resume/complete |
| 路由表 `prefixes` | active/retained/withdrawn/installing/paused 等状态完整恢复 |
| 已发 RA `advertisements` | 全部恢复；**旧路保留期限仍按这些已发 RA 承诺的最晚 `valid_until` 重新计算** |
| 待发队列 `queue` | 排队时刻/备注原样恢复；**仍在实际发送（flush）时才选当时的首选前缀** |
| 自增序号 | ra/q/order/snapshot 序号一并恢复，后续 ID 不与历史记录冲突 |

### 6.2 并发与故障语义（对应实现保证）

1. **I/O 不阻塞演练**：快照在演练状态锁内深拷贝并取一个单调 `snapshot_seq`
   后立刻放锁；JSON 序列化、临时文件、`fsync`、rename 都在锁外完成，
   保存期间时钟推进和 RA 发送照常进行（有专门测试断言保存卡在
   `os.replace` 时状态锁仍可获取、时钟与 RA 立即成功）。
2. **原子落盘，只留最近一份**：固定文件名 `drill-checkpoint.json`，
   写同目录临时文件再 `os.replace`；任何时刻磁盘上要么是旧文件、要么是新文件。
3. **并发保存旧快照不能盖新快照**：临时文件可并发写，但提交闸门按
   `snapshot_seq` 从小到大顺序 `replace`；即使磁盘写入乱序完成，最终
   落盘的一定是序号最大（状态最新）的快照，过期快照返回
   `saved=false / superseded=true`。
4. **保存失败仍可用上次成功检查点**：失败只发生在临时文件阶段，正式文件
   不动；较早序号写失败时闸门会跳过它，不饿死后续保存。
5. **恢复失败当前演练照常运行**：文件缺失返回 404；JSON 损坏、SHA256
   校验和不符、结构非法返回 5xx，且都在替换内存状态 *之前* 拦截。
6. **重启自动恢复**：服务启动（FastAPI lifespan）时若检查点目录有文件则
   自动恢复；可用环境变量 `CHECKPOINT_AUTO_RESTORE=0` 关闭。恢复结果可在
   `GET /healthz` 的 `startup_restore` 字段查看。

检查点文档带 `schema_version`、`meta`（保存时间、序号、备注、SHA256），
校验和用确定性 JSON（排序键、紧凑分隔符）对除 `meta.sha256` 外的内容计算。

### 6.3 Docker Compose 持久卷

`docker-compose.yml` 把命名卷 `ipv6-renumber-drill-checkpoints` 挂到
容器内 `/data/checkpoints`（`Dockerfile` 用 `ENV CHECKPOINT_DIR` 指向它），
因此 `docker compose restart`、`up --force-recreate` 甚至删除容器后重建，
检查点都随卷保留：

```bash
docker compose up --build -d
# ……演练到一半，暂停安装后保存
curl -s -XPOST localhost:8000/api/checkpoint -H 'Content-Type: application/json' \
  -d '{"note":"值班员暂停存档"}'
docker compose restart api          # 或 down 后重新 up（卷不删就还在）
curl -s localhost:8000/healthz       # startup_restore.restored = true
```

> 注意 `docker compose down -v` 会连命名卷一起删除，检查点随之消失。

### 6.4 重启恢复的 API 请求演示

- **Docker 模式（默认）**：

  ```bash
  ./examples/checkpoint_demo.sh
  ```

  脚本构造“暂停安装 + 已发 RA + 待发队列”的中途进度并保存，执行
  `docker compose restart api`，再断言新进程从保存点恢复并继续到换代、
  截止撤路，共 30 项断言。

- **本地进程模式（无 Docker）**：用全新进程挂同一检查点目录，模拟
  “容器重建 + 同一持久卷”：

  ```bash
  CHECKPOINT_DIR=./data/checkpoints RESTART_MODE=local \
    BASE_URL=http://127.0.0.1:8000 ./examples/checkpoint_demo.sh
  ```

  重启辅助脚本 `examples/local_restart.sh` 会在新端口起一个全新 uvicorn
  进程并通过 `NEW_BASE_URL` 切换后续请求地址。

---

## 7. 交付前检查与实测结果

以下均在本工作区真实执行（Python 3.11.2，依赖安装在用户 site-packages）：

| 检查 | 命令 | 结果 |
|---|---|---|
| 单元/API 测试 | `pytest` | **40 passed**（原 23 个 + 检查点 17 个，含并发 CAS、乱序提交、故障不毁旧档、I/O 不持锁、启动恢复） |
| 端到端演示断言 | `python examples/demo.py`（对真实 uvicorn） | **27 项断言全部 PASS，退出码 0** |
| 检查点重启恢复演示 | `RESTART_MODE=local ./examples/checkpoint_demo.sh`（真实全新进程 + 同一持久目录） | **30 项断言全部 PASS，退出码 0** |
| curl 示例脚本 | `bash examples/api_examples.sh` | 退出码 0，仅出现预期的一次 409 `install_paused`，无 traceback |
| 静态检查/格式 | `ruff check app tests examples` / `ruff format --check` | **All checks passed** |
| 字节码编译 | `python -m compileall app` | 通过 |
| OpenAPI | `GET /docs`、`/openapi.json` | 200，23 个路径（新增 4 个检查点路径） |
| 依赖可解析 | `pip install --dry-run -r requirements.txt` | 退出码 0 |
| Compose 配置 | PyYAML 解析 `docker-compose.yml` | 通过；命名卷 `ipv6-renumber-drill-checkpoints` 挂到 `/data/checkpoints` |

检查点测试覆盖点：保存/恢复完整往返（时钟、暂停工单安装进度、路由、
已发 RA、待发队列、自增 ID 不冲突）、恢复后继续安装到自动换代且旧路
deadline 仍由已发 RA 承诺决定、待发 RA flush 时才选前缀、8 线程并发
保存最终只留序号最大的一份、乱序 I/O 不回退、较早序号写失败不饿死闸门、
保存失败旧检查点不动、无文件 404 / JSON 损坏 / SHA256 篡改 / 结构缺字段
均被拦截且内存演练不变、保存 I/O 期间状态锁空闲、启动自动恢复/无文件/
损坏不崩/环境变量关闭、删除与 reset 不影响持久档、24 并发保存叠加
4 线程持续推进时钟发 RA 的压力场景零异常。

### Docker 验证的诚实说明

`docker-compose.yml` 与 `Dockerfile` 已更新（镜像标签 1.1.0、新增
`CHECKPOINT_DIR/CHECKPOINT_AUTO_RESTORE` 环境变量与命名卷），YAML 已用
PyYAML 解析通过，Compose 中 `api`（带 healthcheck）和 `demo`
（`profiles: ["demo"]`）两个服务定义正确。**但当前交付环境没有
docker/podman/nerdctl 守护进程，因此没有在此实际执行
`docker compose build/up`。** 检查点的“重启后从持久卷恢复”已用等价方式
实测：在同一持久检查点目录上启动一个**全新的 uvicorn 进程**，确认其
lifespan 自动恢复到保存点（`/healthz` 中 `startup_restore.restored=true`），
随后从该进度继续安装、flush、撤路全部符合预期（即
`examples/checkpoint_demo.sh` 的 30 项断言）。首次在有 Docker 的机器上
建议执行 `docker compose up --build` 与 `./examples/checkpoint_demo.sh`
做一次容器终验。

---

## 8. 目录结构

```
.
├── app/
│   ├── engine.py        # 虚拟时钟、状态机、RA 构造、承诺期限、检查点导出/恢复
│   ├── checkpoint.py    # 检查点原子落盘、SHA256、顺序提交闸门、启动水位校准
│   ├── schemas.py       # 请求模型（OpenAPI 文档/校验）
│   └── main.py          # FastAPI 路由、lifespan 启动自动恢复、错误处理
├── tests/
│   ├── test_drill.py        # 23 个原有 API 测试
│   └── test_checkpoint.py   # 17 个检查点测试（含并发/故障/重启）
├── examples/
│   ├── demo.py              # 零三方依赖的三场景断言演示（compose demo 入口）
│   ├── checkpoint_demo.sh   # 保存 -> 重启 -> 恢复 -> 继续 的 30 项断言演示
│   ├── local_restart.sh     # 本地模式重启辅助（全新进程挂同一持久目录）
│   ├── api_examples.sh      # 可复制执行的 curl 全流程
│   └── sample-output.txt
├── Dockerfile
├── docker-compose.yml       # 含命名卷 drill-checkpoint-data
├── requirements.txt
├── pyproject.toml           # ruff 配置
└── pytest.ini
```

---

## 9. 做成了什么 / 测到了什么 / 待完成

### 已做成

- 题目要求的全部可操作能力：预置 LAN/原前缀、提交新 `/64`+上联+有效时长、
  推进虚拟时钟、发送/排队 RA、按源地址查询上联、安装暂停与报错
  （另加 resume/retry/complete/自动安装进度）。
- 三条核心时序语义全部按要求实现并有自动化断言：
  失败沿用原配置、跨换代发送采用当时首选前缀、旧路由按“已发 RA 最晚承诺”
  保留并到期撤回。
- **检查点保存/恢复（本次新增）**：
  - `POST/GET/DELETE /api/checkpoint` 与 `POST /api/checkpoint/restore`，
    保存虚拟时钟、工单进度、路由、已发 RA、待发队列的同一状态；
  - 快照锁内取、磁盘 I/O 锁外做，保存期间时钟与 RA 不阻塞；
  - 临时文件 + `os.replace` 原子落盘，只留最近一份保存成功的检查点；
  - 单调 `snapshot_seq` + 顺序提交闸门，并发保存时较早快照盖不掉较晚一份；
  - 保存失败旧档不动、恢复失败当前演练照常；启动 lifespan 自动恢复；
  - Docker Compose 命名卷持久化，附重启恢复的 API 演示脚本（30 项断言）。
- 可启动的 Docker Compose（含 healthcheck、持久卷与一键 demo profile）、
  Swagger 文档、curl 脚本、样例输出、40 个 pytest 与两套在线断言演示。

### 已测到

- 上述全部状态机合法/非法迁移、4xx 校验、承诺 deadline 的取最大值与
  “截断通告不延长 deadline”、到期时刻边界（`now == deadline` 即撤）、
  时钟单调性、reset，以及“一次大跳同时触发自动换代与旧路由到期”的复合边界。
- 检查点的保存/恢复往返、恢复后续装到换代、待发 RA 发送时选前缀、
  并发顺序提交与乱序 I/O 不回退、写失败跳过与旧档保留、损坏/篡改/缺字段
  拦截、I/O 不持状态锁、全新进程从持久目录自动恢复，以及 24 并发保存叠加
  持续时钟/RA 活动的压力测试；并对真实运行的 uvicorn 做了 HTTP 级
  端到端验证（含一次真实的“新进程 + 同一持久目录”重启恢复）。

### 已知限制 / 待完成（按优先级）

1. **Docker 未在本环境实跑 build**：交付环境无容器运行时，Compose/YAML 与
   Dockerfile 已校验，重启恢复用全新进程挂同一持久目录等价实测；需在有
   Docker 的机器上做一次 `docker compose up --build` 终验。
2. **单 LAN / 单次换代模型**：当前聚焦“一个局域网、一次前缀换代”；
   多次连续换代、多 `/64`、多 LAN、ECMP/主备多上联尚未建模
   （引擎里 prefixes 已是字典，扩展多代有基础，但 deadline/首选切换仍按单旧前缀）。
3. **纯模拟，不碰真实网络**：不发真实 ICMPv6 RA、不操作 netlink/路由表、
   不抓包；若要上真机，需要接 `rtnetlink` 安装/撤回 /64 路由并用
   `scapy`/`ndppd` 之类发 RA。
4. **检查点为单文件、单 worker 模型**：目前一份 JSON 检查点 + 进程内
   闸门保证单实例正确性；多 worker/多实例需要共享存储与分布式锁（如
   fcntl/数据库乐观锁），检查点轮转与多份历史留存也尚未实现。
5. **无鉴权**：演练 API（含保存/恢复/reset）没有认证，Compose 仅绑定
   127.0.0.1；如需跨主机使用要加鉴权与网络策略。
6. **RA 细节可继续补**：目前建模了 PIO 的 valid/preferred lifetime 与
   RA header 的 hop limit/router lifetime；RDNSS、MTU、A/L flag、
   Home Agent 等选项未实现。
7. **没有后台周期 RA**：RA 全部由 `/ra/send`、`/ra/queue`+`/flush` 显式驱动；
   可加“虚拟 tick 自动周期通告 + 到期自动 flush”的调度器。
8. **未做高并发压测调优**：状态用一把 `RLock`、检查点提交用一把短锁，
   功能正确性有并发测试覆盖，但未评估极端并发下的吞吐与锁竞争。
