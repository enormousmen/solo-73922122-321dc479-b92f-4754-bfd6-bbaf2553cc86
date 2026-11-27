"""检查点保存/恢复测试：进度可续、并发 CAS、故障不毁旧档、I/O 不阻塞状态锁。"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app import checkpoint as checkpoint_module
from app.checkpoint import CheckpointManager, canonical_json_bytes
from app.engine import DrillError, DrillStore
from app.engine import store as global_store
from app.main import app

client = TestClient(app)

OLD = "2001:db8:10:1::/64"
NEW = "2001:db8:20:2::/64"
OLD_HOST = "2001:db8:10:1::23"
NEW_HOST = "2001:db8:20:2::1234"
BETA = "uplink-beta"
USUAL_VALID = 86_400


@pytest.fixture(autouse=True)
def _isolate_checkpoint(tmp_path, monkeypatch):
    """每个测试用独立检查点目录，并重置 API 单例管理器与演练状态。"""
    cp_dir = tmp_path / "cp"
    fresh = CheckpointManager(str(cp_dir), drill_store=global_store)
    monkeypatch.setattr("app.main.checkpoints", fresh)
    r = client.post("/api/demo/reset")
    assert r.status_code == 200
    yield fresh


def submit(**overrides):
    body = {
        "new_prefix": NEW,
        "new_uplink": BETA,
        "valid_lifetime_seconds": 7200,
    }
    body.update(overrides)
    return client.post("/api/renumbering", json=body)


def build_paused_midway_state():
    """构造“暂停安装、时钟推进、有已发 RA、有待发队列”的综合进度。"""
    client.post("/api/clock/advance", json={"to": 100})
    client.post("/api/ra/send", json={"note": "保存前已发的照常 RA"})  # deadline -> 86500
    oid = submit(install_delay_seconds=1000).json()["order"]["id"]
    client.post("/api/clock/advance", json={"seconds": 20})  # 安装累计 20/1000
    client.post(f"/api/renumbering/{oid}/pause")
    client.post("/api/clock/advance", json={"seconds": 50})  # 暂停期间不计安装量
    client.post("/api/ra/queue", json={"note": "保存时仍在排队的 RA"})
    return oid


# ---------------------------------------------------------------------- #
# 1. 保存 -> 恢复：同一状态的完整往返
# ---------------------------------------------------------------------- #
def test_save_and_restore_roundtrip_via_api():
    oid = build_paused_midway_state()

    saved = client.post("/api/checkpoint", json={"note": "值班员暂停存档"})
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["saved"] is True
    assert body["snapshot_seq"] == 1
    assert os.path.exists(body["path"])

    status = client.get("/api/checkpoint").json()
    assert status["latest"]["available"] is True
    assert status["latest"]["snapshot_seq"] == 1
    assert status["latest"]["note"] == "值班员暂停存档"

    # 恢复前先把内存演练改乱（继续推进、发 RA），证明恢复确实回到了保存点
    client.post("/api/clock/advance", json={"seconds": 999})
    client.post("/api/ra/send")
    assert client.get("/api/clock").json()["now_seconds"] == 100 + 20 + 50 + 999

    restored = client.post("/api/checkpoint/restore")
    assert restored.status_code == 200, restored.text
    state = restored.json()["state"]

    # 虚拟时钟
    assert state["clock"]["now_seconds"] == 170
    # 工单进度：仍 paused，安装累计停在 20（暂停期间的 50 不计）
    order = state["order"]
    assert order["id"] == oid
    assert order["status"] == "paused"
    assert order["install_elapsed_seconds"] == 20
    # 路由：原前缀 active、新前缀 paused
    routes = {r["prefix"]: r for r in state["routes"]}
    assert routes[OLD]["route_state"] == "active"
    assert routes[NEW]["route_state"] == "paused"
    # 已发 RA：基线 + 保存前那一条，共 2 条；旧前缀承诺被推到 86500
    assert len(state["advertisements_sent"]) == 2
    assert state["original_prefix_deadline"] == 100 + USUAL_VALID
    # 待发队列原样保留
    assert len(state["ra_queue"]) == 1
    assert state["ra_queue"][0]["queued_at"] == 170

    # 恢复动作本身写入了一条可追溯事件
    restore_events = [e for e in state["events"] if e["type"] == "checkpoint_restored"]
    assert len(restore_events) == 1
    assert restore_events[0]["snapshot_seq"] == 1


def test_restore_then_continue_install_and_cutover():
    """恢复后从保存进度继续安装；旧路期限仍按已发 RA 承诺计算。"""
    oid = build_paused_midway_state()
    client.post("/api/checkpoint")

    # 用一个全新的内存 store 模拟“服务重启”，从同一份磁盘检查点恢复
    new_store = DrillStore()
    new_store.reset()
    cp_dir = client.get("/api/checkpoint").json()["checkpoint_dir"]
    manager = CheckpointManager(cp_dir, drill_store=new_store)
    result = manager.restore()
    assert result["restored"] is True
    assert result["snapshot_seq"] == 1

    # 新 store 的状态与保存点一致
    assert new_store.now == 170
    assert new_store.order["id"] == oid
    assert new_store.order["status"] == "paused"
    assert new_store.order["install_elapsed_seconds"] == 20

    # 从该进度继续：resume 后再推进 980s，累计满 1000s 自动就绪换代
    new_store.resume_install(oid)
    advance = new_store.advance_clock(seconds=980)
    assert advance["auto_completed_at"] == 170 + 980
    assert new_store.order["status"] == "ready"
    assert new_store.preferred_prefix == NEW

    # 旧路保留期限仍由恢复回来的已发 RA 承诺决定（t=100 发的 RA -> 86500）
    assert new_store.promised_deadline(OLD) == 100 + USUAL_VALID
    routes = {r["prefix"]: r for r in new_store.route_views()}
    assert routes[OLD]["route_state"] == "retained"

    # 待发 RA 仍在队列里，实际发送时按换代后的新首选前缀选前缀
    assert len(new_store.queue) == 1
    flushed = new_store.flush_queue()
    ra = flushed["sent"][0]
    assert ra["preferred_prefix"] == NEW
    assert ra["generation"] == 2
    assert ra["queued_at"] == 170  # 排队时刻被完整保留
    old_entry = next(p for p in ra["prefixes"] if p["prefix"] == OLD)
    # 截断通告的 valid_until 仍等于已发 RA 承诺的 86500，不被延长
    assert old_entry["valid_until"] == 100 + USUAL_VALID

    # 走到承诺截止时刻，旧路撤回；新路不受影响
    new_store.advance_clock(to=100 + USUAL_VALID)
    assert new_store.prefixes[OLD]["route_state"] == "withdrawn"
    q = new_store.query_source(NEW_HOST)
    assert q["disposition"] == "forward" and q["uplink"] == BETA
    qold = new_store.query_source(OLD_HOST)
    assert qold["disposition"] == "withdrawn" and qold["uplink"] is None


def test_restored_id_sequences_do_not_collide():
    """恢复后继续产生的 RA/队列/工单 ID 不与恢复回来的记录冲突。"""
    build_paused_midway_state()
    client.post("/api/checkpoint")
    client.post("/api/checkpoint/restore")

    ra = client.post("/api/ra/send").json()["advertisement"]
    assert ra["id"] == "ra-0003"  # 基线 ra-0001 + 保存前 ra-0002
    queued = client.post("/api/ra/queue", json={}).json()["queued"][0]
    assert queued["id"] == "q-2"  # 保存前已排过 q-1
    # 已暂停工单不能重提，先 fail 当前工单再重提
    client.post("/api/renumbering/rn-1/fail")
    new_order = submit(valid_lifetime_seconds=1800).json()["order"]
    assert new_order["id"] == "rn-2"


# ---------------------------------------------------------------------- #
# 2. 并发保存：较早快照不能覆盖较晚快照（CAS）
# ---------------------------------------------------------------------- #
def test_stale_snapshot_cannot_overwrite_newer_one(tmp_path):
    local_store = DrillStore()
    local_store.reset()
    manager = CheckpointManager(str(tmp_path / "cas"), drill_store=local_store)

    first = manager.save(note="first")
    second = manager.save(note="second")
    assert first["snapshot_seq"] == 1
    assert second["snapshot_seq"] == 2

    # 模拟较早取得的快照（seq=1）在 seq=2 已落盘后才完成写入：
    # 强制 manager 取到一份序号为 1 的旧快照，CAS 必须拒绝替换。
    stale_payload = local_store.export_checkpoint()
    stale_payload["snapshot_seq"] = 1
    stale_payload["state"]["snapshot_seq"] = 1
    orig_export = manager._store.export_checkpoint
    manager._store.export_checkpoint = lambda: stale_payload  # type: ignore[method-assign]
    try:
        result = manager.save(note="stale")
    finally:
        manager._store.export_checkpoint = orig_export  # type: ignore[method-assign]

    assert result["superseded"] is True
    assert result["saved"] is False
    assert result["superseded_by_snapshot_seq"] == 2

    # 磁盘上仍是 seq=2 的那份
    with open(manager.path, encoding="utf-8") as handle:
        on_disk = json.loads(handle.read())
    assert on_disk["snapshot_seq"] == 2
    assert on_disk["meta"]["note"] == "second"


def test_parallel_save_threads_leave_single_consistent_file(tmp_path):
    local_store = DrillStore()
    local_store.reset()
    # 先制造一些状态
    local_store.submit_renumbering(new_prefix=NEW, new_uplink=BETA, valid_lifetime_seconds=7200)
    local_store.advance_clock(seconds=5)
    manager = CheckpointManager(str(tmp_path / "parallel"), drill_store=local_store)

    barrier = threading.Barrier(8)

    def one_save(_):
        barrier.wait()
        return manager.save()

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(one_save, range(8)))

    # 顺序提交闸门保证 8 个快照都按快照序号依次原子落盘（无乱序覆盖），
    # 磁盘上最终且唯一有效的是序号最大（状态最新）的那份。
    assert all(r["saved"] for r in results)
    assert all(not r["superseded"] for r in results)
    seqs = sorted(r["snapshot_seq"] for r in results)
    # 每次 save 都会在 store 上取一个新快照序号，8 个线程拿到 8 个连续序号
    assert len(seqs) == 8
    assert seqs == list(range(seqs[0], seqs[0] + 8))
    assert all(os.path.exists(r["path"]) for r in results)
    # 所有临时文件都已被消费/清理，目录里只剩正式检查点
    leftovers = [name for name in os.listdir(manager.directory) if name.endswith(".tmp")]
    assert leftovers == []

    with open(manager.path, encoding="utf-8") as handle:
        document = json.loads(handle.read())
    # 落盘的一定是序号最大的快照
    assert document["snapshot_seq"] == max(seqs)
    # 文件可被正常读回并通过校验和验证
    assert manager.restore()["restored"] is True


def test_gate_skips_failed_earlier_sequence(tmp_path, monkeypatch):
    """较早序号的临时文件写失败时，后续序号不被闸门饿死，最新快照仍落盘。"""
    local_store = DrillStore()
    local_store.reset()
    manager = CheckpointManager(str(tmp_path / "skipfail"), drill_store=local_store)

    real_open = checkpoint_module.builtin_open

    def flaky_open(path, *args, **kwargs):
        # 第一次 save（seq=1）创建临时文件时模拟磁盘故障；之后恢复正常。
        if (
            isinstance(path, str)
            and path.endswith(".tmp")
            and not getattr(flaky_open, "failed", False)
        ):
            flaky_open.failed = True  # type: ignore[attr-defined]
            raise OSError("模拟：临时文件写入失败")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(checkpoint_module, "builtin_open", flaky_open)

    with pytest.raises(OSError):
        manager.save(note="first-will-fail")

    # 闸门已跳过失败序号：后续保存正常提交，磁盘上是成功的最新快照
    ok = manager.save(note="second")
    assert ok["saved"] is True
    with open(manager.path, encoding="utf-8") as handle:
        document = json.loads(handle.read())
    assert document["snapshot_seq"] == ok["snapshot_seq"]
    assert manager.restore()["restored"] is True


def test_concurrent_saves_with_clock_and_ra_activity(tmp_path):
    """高并发保存与时钟推进/RA 发送同时进行：无异常、文件自洽、不变量保持。"""
    local_store = DrillStore()
    local_store.reset()
    local_store.submit_renumbering(
        new_prefix=NEW,
        new_uplink=BETA,
        valid_lifetime_seconds=7200,
        install_delay_seconds=100_000,
    )
    manager = CheckpointManager(str(tmp_path / "stress"), drill_store=local_store)
    errors: list[tuple] = []

    def saver(i):
        try:
            manager.save(note=f"stress-{i}")
        except Exception as exc:  # noqa: BLE001 - 压力测试需要捕获一切异常
            errors.append(("save", i, repr(exc)))

    def advancer(i):
        try:
            for _ in range(20):
                local_store.advance_clock(seconds=1)
                local_store.send_now(note=f"stress-ra-{i}")
        except Exception as exc:  # noqa: BLE001
            errors.append(("advance", i, repr(exc)))

    with ThreadPoolExecutor(max_workers=12) as pool:
        futures = [pool.submit(saver, i) for i in range(24)]
        futures += [pool.submit(advancer, i) for i in range(4)]
        for future in futures:
            future.result()

    assert errors == []
    with open(manager.path, encoding="utf-8") as handle:
        document = json.loads(handle.read())
    # 磁盘上是序号最大的快照（latest 读回的序号一致），且可正常恢复
    assert document["snapshot_seq"] == manager.latest()["snapshot_seq"]
    assert manager.restore()["restored"] is True
    # 恢复后承诺 deadline 与已发 RA 中的最晚 valid_until 严格一致
    deadline = local_store.promised_deadline(OLD)
    promised = [
        entry["valid_until"]
        for ra in local_store.advertisements
        for entry in ra["prefixes"]
        if entry["prefix"] == OLD
    ]
    assert deadline == max(promised)
    # 所有临时文件都已清理
    assert not [name for name in os.listdir(manager.directory) if name.endswith(".tmp")]


def test_save_failure_keeps_previous_checkpoint(tmp_path):
    local_store = DrillStore()
    manager = CheckpointManager(str(tmp_path / "fail"), drill_store=local_store)
    first = manager.save(note="good")
    assert first["saved"] is True

    # 让保存的临时文件阶段失败：目录不可写，无法创建临时文件
    os.chmod(manager.directory, 0o555)
    try:
        with pytest.raises(OSError):
            manager.save(note="will-fail")
    finally:
        os.chmod(manager.directory, 0o755)

    # 旧检查点文件原样保留且仍可恢复
    assert manager.latest()["available"] is True
    assert manager.restore()["restored"] is True


# ---------------------------------------------------------------------- #
# 3. 恢复失败：当前演练照常运行
# ---------------------------------------------------------------------- #
def test_restore_without_checkpoint_returns_404_and_drill_continues():
    r = client.post("/api/checkpoint/restore")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "checkpoint_not_found"
    # 当前演练不受影响
    assert client.get("/api/clock").json()["now_seconds"] == 0
    assert client.get("/api/state").json()["preferred_prefix"] == OLD


def test_corrupt_checkpoint_rejected_and_drill_continues(tmp_path):
    local_store = DrillStore()
    manager = CheckpointManager(str(tmp_path / "corrupt"), drill_store=local_store)
    manager.save(note="good")

    # 3a. JSON 损坏
    with open(manager.path, "wb") as handle:
        handle.write(b"{not valid json")
    with pytest.raises(DrillError) as exc_info:
        manager.restore()
    assert exc_info.value.code == "checkpoint_corrupt"
    assert local_store.now == 0  # 内存演练原样

    # 3b. 校验和被篡改（改了状态但没重算 sha256）
    manager2 = CheckpointManager(str(tmp_path / "tamper"), drill_store=local_store)
    manager2.save(note="good2")
    with open(manager2.path, encoding="utf-8") as handle:
        document = json.loads(handle.read())
    document["state"]["now"] = 99999
    with open(manager2.path, "w", encoding="utf-8") as handle:
        json.dump(document, handle)
    with pytest.raises(DrillError) as exc_info:
        manager2.restore()
    assert exc_info.value.code == "checkpoint_checksum_mismatch"
    assert local_store.now == 0

    # 3c. 结构缺字段（重算合法校验和，专门测结构校验）
    manager3 = CheckpointManager(str(tmp_path / "broken"), drill_store=local_store)
    manager3.save(note="good3")
    with open(manager3.path, encoding="utf-8") as handle:
        document = json.loads(handle.read())
    del document["state"]["advertisements"]
    document["meta"].pop("sha256", None)
    digest = hashlib.sha256(canonical_json_bytes(document)).hexdigest()
    document["meta"]["sha256"] = digest
    with open(manager3.path, "w", encoding="utf-8") as handle:
        json.dump(document, handle)
    with pytest.raises(DrillError) as exc_info:
        manager3.restore()
    assert exc_info.value.code == "checkpoint_corrupt"
    assert local_store.now == 0


# ---------------------------------------------------------------------- #
# 4. 文件 I/O 期间状态锁不被持有：时钟/RA 可继续推进
# ---------------------------------------------------------------------- #
def test_save_io_does_not_block_clock_and_ra(tmp_path, monkeypatch):
    local_store = DrillStore()
    local_store.reset()
    local_store.submit_renumbering(new_prefix=NEW, new_uplink=BETA, valid_lifetime_seconds=7200)
    manager = CheckpointManager(str(tmp_path / "nonblock"), drill_store=local_store)

    entered = threading.Event()
    release = threading.Event()
    real_replace = os.replace

    def slow_replace(src, dst):
        entered.set()
        assert release.wait(timeout=5), "测试挂死：replace 阻塞事件未释放"
        return real_replace(src, dst)

    monkeypatch.setattr(checkpoint_module.os, "replace", slow_replace)

    save_thread = threading.Thread(target=manager.save, kwargs={"note": "slow"})
    save_thread.start()
    assert entered.wait(timeout=5), "保存线程没有走到 os.replace"

    # 保存线程正卡在文件替换阶段：此时状态锁必须是空闲的
    assert local_store.lock.acquire(blocking=False), "保存 I/O 期间状态锁被持有"
    local_store.lock.release()

    # 时钟推进与 RA 发送都能立即成功
    advance = local_store.advance_clock(seconds=123)
    assert advance["clock"]["now_seconds"] == 123
    ra = local_store.send_now(note="保存期间照发")
    assert ra["sent_at"] == 123

    release.set()
    save_thread.join(timeout=5)
    assert not save_thread.is_alive()

    # 保存的快照取自 I/O 之前（now=0），之后的推进不属于这份检查点
    with open(manager.path, encoding="utf-8") as handle:
        document = json.loads(handle.read())
    assert document["state"]["now"] == 0
    assert len(document["state"]["advertisements"]) == 1  # 仅基线 RA


# ---------------------------------------------------------------------- #
# 5. 启动自动恢复 / 无检查点 / 损坏不崩
# ---------------------------------------------------------------------- #
def test_lifespan_auto_restore(tmp_path, monkeypatch):
    import asyncio

    from app.main import lifespan

    cp_dir = tmp_path / "boot"
    boot_store = DrillStore()
    boot_store.reset()
    boot_store.advance_clock(to=321)
    CheckpointManager(str(cp_dir), drill_store=boot_store).save(note="boot")

    # 新进程视角：另一个 store + 管理器指向同一持久目录
    fresh_store = DrillStore()
    fresh_manager = CheckpointManager(str(cp_dir), drill_store=fresh_store)
    monkeypatch.setattr("app.main.checkpoints", fresh_manager)
    monkeypatch.setenv("CHECKPOINT_AUTO_RESTORE", "true")

    async def run_lifespan():
        async with lifespan(app):
            return fresh_store.now

    assert asyncio.run(run_lifespan()) == 321


def test_lifespan_without_checkpoint_starts_clean(tmp_path, monkeypatch):
    import asyncio

    from app.main import lifespan

    fresh_store = DrillStore()
    fresh_manager = CheckpointManager(str(tmp_path / "empty-boot"), drill_store=fresh_store)
    monkeypatch.setattr("app.main.checkpoints", fresh_manager)

    async def run_lifespan():
        async with lifespan(app):
            return fresh_store.now

    # 无检查点不应报错，演练从初始态启动
    assert asyncio.run(run_lifespan()) == 0


def test_lifespan_corrupt_checkpoint_does_not_crash(tmp_path, monkeypatch):
    import asyncio

    from app.main import lifespan

    fresh_store = DrillStore()
    corrupt_dir = tmp_path / "corrupt-boot"
    corrupt_dir.mkdir()
    with open(corrupt_dir / "drill-checkpoint.json", "wb") as handle:
        handle.write(b"broken")
    fresh_manager = CheckpointManager(str(corrupt_dir), drill_store=fresh_store)
    monkeypatch.setattr("app.main.checkpoints", fresh_manager)

    async def run_lifespan():
        async with lifespan(app):
            return fresh_store.now

    # 恢复失败被吞掉并记录，服务照常启动，演练保持初始态
    assert asyncio.run(run_lifespan()) == 0


def test_auto_restore_disabled_by_env(tmp_path, monkeypatch):
    import asyncio

    from app.main import lifespan, startup_restore

    cp_dir = tmp_path / "disabled-boot"
    boot_store = DrillStore()
    boot_store.reset()
    boot_store.advance_clock(to=777)
    CheckpointManager(str(cp_dir), drill_store=boot_store).save()

    fresh_store = DrillStore()
    fresh_manager = CheckpointManager(str(cp_dir), drill_store=fresh_store)
    monkeypatch.setattr("app.main.checkpoints", fresh_manager)
    monkeypatch.setenv("CHECKPOINT_AUTO_RESTORE", "0")
    startup_restore.update({"attempted": False, "restored": False, "error": None})

    async def run_lifespan():
        async with lifespan(app):
            return fresh_store.now

    assert asyncio.run(run_lifespan()) == 0
    assert startup_restore["attempted"] is False


# ---------------------------------------------------------------------- #
# 6. 删除与 reset 语义
# ---------------------------------------------------------------------- #
def test_delete_checkpoint(tmp_path):
    local_store = DrillStore()
    manager = CheckpointManager(str(tmp_path / "delete"), drill_store=local_store)
    manager.save()
    assert manager.latest()["available"] is True
    result = manager.delete()
    assert result["deleted"] is True
    assert manager.latest()["available"] is False
    with pytest.raises(DrillError) as exc_info:
        manager.restore()
    assert exc_info.value.code == "checkpoint_not_found"
    # 内存演练不受删除影响
    assert local_store.now == 0


def test_reset_does_not_touch_persisted_checkpoint():
    build_paused_midway_state()
    saved = client.post("/api/checkpoint").json()
    client.post("/api/demo/reset")
    # reset 只清内存，持久卷上的检查点仍在且可恢复
    assert os.path.exists(saved["path"])
    status = client.get("/api/checkpoint").json()["latest"]
    assert status["available"] is True
    restored = client.post("/api/checkpoint/restore").json()["state"]
    assert restored["clock"]["now_seconds"] == 170
