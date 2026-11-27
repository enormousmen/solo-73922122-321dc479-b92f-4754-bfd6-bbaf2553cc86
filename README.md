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
- 换代前排队、换代后才实际发出的 RA，以**发送时刻**的首选前缀为准。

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
pytest                          # 23 passed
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
`*_iso` 时间。所有数据在内存中，`POST /api/demo/reset` 随时恢复初始态。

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

## 6. 交付前检查与实测结果

以下均在本工作区真实执行（Python 3.11.2，虚拟环境 `.venv`）：

| 检查 | 命令 | 结果 |
|---|---|---|
| 单元/API 测试 | `pytest` | **23 passed**（含 5 组前缀校验参数化 + 1 个跨自动换代/到期大跳回归） |
| 端到端演示断言 | `python examples/demo.py`（对真实 uvicorn） | **27 项断言全部 PASS，退出码 0** |
| curl 示例脚本 | `bash examples/api_examples.sh` | 退出码 0，仅出现预期的一次 409 `install_paused`，无 traceback |
| 静态检查/格式 | `ruff check app tests examples` / `ruff format --check` | **All checks passed**（ruff 0.17.6） |
| 字节码编译 | `python -m compileall app` | 通过 |
| OpenAPI | `GET /docs`、`/openapi.json` | 200，21 个路径 |
| 依赖可解析 | `pip install --dry-run -r requirements.txt` | 退出码 0 |
| 容器工作目录模拟 | 把 `app/` 复制到独立目录后用 TestClient 调 `/healthz`、reset、query | 全部符合预期 |

测试覆盖点：预置基线承诺、`/64`/IPv6/主机位规范化/寿命校验、单活动工单、
失败沿用原配置、失败后重提、暂停拒绝 complete、暂停时钟不计安装量、
状态非法迁移 409、换代 RA 新前缀全额+旧前缀截断且不延长 deadline、
跨换代排队 flush、批量 flush 顺序、保留→到期撤路→新址不受影响、
时钟不可回退、reset。

### Docker 验证的诚实说明

`docker-compose.yml` 与 `Dockerfile` 已提供，YAML 已用 PyYAML 解析通过，
Compose 中 `api`（带 healthcheck）和 `demo`（`profiles: ["demo"]`，
等待 api 健康后运行 `examples/demo.py`）两个服务定义正确。
**但当前交付环境没有 docker/podman/nerdctl 守护进程，因此没有在此实际执行
`docker compose build/up`。** 镜像内的启动命令
`uvicorn app.main:app --host 0.0.0.0 --port 8000` 已用同一套锁定依赖在本机
真实起服务并跑通全部演示；基础镜像 `python:3.12-slim` 与所锁版本均提供
linux x86_64 的 wheel。首次在有 Docker 的机器上建议按上面的命令实际 build 一次。

---

## 7. 目录结构

```
.
├── app/
│   ├── engine.py        # 虚拟时钟、状态机、RA 构造、承诺期限与撤路（纯逻辑+锁）
│   ├── schemas.py       # 请求模型（OpenAPI 文档/校验）
│   └── main.py          # FastAPI 路由与错误处理
├── tests/test_drill.py  # 23 个 API 测试
├── examples/
│   ├── demo.py          # 零三方依赖的三场景断言演示（可作 compose demo 入口）
│   ├── api_examples.sh  # 可复制执行的 curl 全流程
│   └── sample-output.txt
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── pyproject.toml       # ruff 配置
└── pytest.ini
```

---

## 8. 做成了什么 / 测到了什么 / 待完成

### 已做成

- 题目要求的全部可操作能力：预置 LAN/原前缀、提交新 `/64`+上联+有效时长、
  推进虚拟时钟、发送/排队 RA、按源地址查询上联、安装暂停与报错
  （另加 resume/retry/complete/自动安装进度）。
- 三条核心时序语义全部按要求实现并有自动化断言：
  失败沿用原配置、跨换代发送采用当时首选前缀、旧路由按“已发 RA 最晚承诺”
  保留并到期撤回。
- 可启动的 Docker Compose（含 healthcheck 与一键 demo profile）、
  Swagger 文档、curl 脚本、样例输出、23 个 pytest 与 27 项在线断言。

### 已测到

- 上述全部状态机合法/非法迁移、4xx 校验、承诺 deadline 的取最大值与
  “截断通告不延长 deadline”、到期时刻边界（`now == deadline` 即撤）、
  时钟单调性、reset，以及“一次大跳同时触发自动换代与旧路由到期”的复合边界
（该边界在交付前自查中发现并修复了 `withdrawn_prefixes` 汇总为空的问题，
已加回归测试）；并对真实运行的 uvicorn 做了 HTTP 级端到端验证。

### 已知限制 / 待完成（按优先级）

1. **Docker 未在本环境实跑 build**：交付环境无容器运行时，需在有 Docker 的
   机器上做一次 `docker compose up --build` 终验。
2. **单 LAN / 单次换代模型**：当前聚焦“一个局域网、一次前缀换代”；
   多次连续换代、多 `/64`、多 LAN、ECMP/主备多上联尚未建模
   （引擎里 prefixes 已是字典，扩展多代有基础，但 deadline/首选切换仍按单旧前缀）。
3. **纯模拟，不碰真实网络**：不发真实 ICMPv6 RA、不操作 netlink/路由表、
   不抓包；若要上真机，需要接 `rtnetlink` 安装/撤回 /64 路由并用
   `scapy`/`ndppd` 之类发 RA。
4. **无持久化/无鉴权/单 worker**：状态在内存，重启即失（可随时 reset）；
   如需留档可加 JSON/SQLite 快照与启动恢复；多 worker 需换共享存储。
5. **RA 细节可继续补**：目前建模了 PIO 的 valid/preferred lifetime 与
   RA header 的 hop limit/router lifetime；RDNSS、MTU、A/L flag、
   Home Agent 等选项未实现。
6. **没有后台周期 RA**：RA 全部由 `/ra/send`、`/ra/queue`+`/flush` 显式驱动；
   可加“虚拟 tick 自动周期通告 + 到期自动 flush”的调度器。
7. **未做并发压测**：服务用一把 `RLock` 保护状态，足以支撑本地演练和串行
   demo，未评估高并发下的锁竞争。
