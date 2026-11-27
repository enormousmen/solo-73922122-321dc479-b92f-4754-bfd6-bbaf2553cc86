"""演练检查点的落盘 / 恢复管理。

设计要点（对应用题面要求）
--------------------------
1. **只保留最近一份保存成功的检查点**：固定文件名
   ``drill-checkpoint.json``，写入走“同目录临时文件 + ``os.replace``
   原子替换”，任何时刻磁盘上要么是旧的完整文件、要么是新的完整文件。
2. **快照在状态锁内取、文件 I/O 在锁外做**：``save()`` 先调用
   ``store.export_checkpoint()``（锁内深拷贝 + 分配单调快照序号），
   随后的 JSON 序列化、临时文件、fsync 都不持有演练状态锁，因此保存
   期间虚拟时钟推进、RA 发送等操作可以照常进行。
3. **并发保存的新旧比较 + 顺序提交闸门**：每份快照带单调
   ``snapshot_seq``。多个保存请求可以并发写各自的临时文件，但最终
   ``os.replace`` 必须在提交闸门处按快照序号 *从小到大* 依次进行；
   序号小于“已提交水位”的快照直接丢弃。这样即使两个保存请求的磁盘
   写入乱序完成，较早取的快照也盖不掉较晚的一份，磁盘上最终一定是
   序号最大（状态最新）的检查点。
4. **保存失败不影响旧检查点**：任何一步抛异常都发生在临时文件阶段，
   正式文件保持上一次保存成功的内容不动；闸门等待也会放行后续序号。
5. **恢复失败不影响当前演练**：文件缺失/JSON 损坏/校验和不符/结构
   非法都抛 :class:`~app.engine.DrillError`（HTTP 4xx/5xx），调用方
   捕获后内存中的演练照常运行。
6. **跨进程水位校准**：管理器初始化时若磁盘上已有检查点，会把已提交
   水位校准为该文件的快照序号，服务重启后的第一次保存也不会回退。
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from builtins import open as builtin_open
from datetime import UTC, datetime
from typing import Any

from .engine import DrillError, store

CHECKPOINT_FILE_NAME = "drill-checkpoint.json"
CHECKPOINT_SCHEMA_VERSION = 1
_TMP_SUFFIX = ".tmp"


def _utc_now_iso() -> str:
    return datetime.now(tz=UTC).isoformat()


def canonical_json_bytes(document: dict[str, Any]) -> bytes:
    """确定性 JSON 序列化：排序键、无多余空白，便于复算校验和。"""
    return json.dumps(document, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )


class CheckpointManager:
    """检查点文件管理器；线程安全，不持有演练状态锁做 I/O。"""

    def __init__(self, directory: str, drill_store: Any = None) -> None:
        self.directory = os.path.abspath(directory)
        self.path = os.path.join(self.directory, CHECKPOINT_FILE_NAME)
        self._store = drill_store if drill_store is not None else store
        # 保护“已提交水位/元数据”这一小块内存状态，临界区里不做 I/O。
        self._meta_lock = threading.Lock()
        self._commit_gate = threading.Condition(self._meta_lock)
        self._latest_seq: int | None = None
        self._latest_saved_at: str | None = None
        # 已取号、尚未走完提交流程的快照序号集合，用于顺序提交与故障跳过。
        self._pending_seqs: set[int] = set()
        self._bootstrap_from_disk()

    # ------------------------------------------------------------------ #
    # 内部工具
    # ------------------------------------------------------------------ #
    def _bootstrap_from_disk(self) -> None:
        """进程启动时从已有检查点校准提交水位（读不到就从 0 水位起步）。"""
        if not os.path.exists(self.path):
            return
        try:
            document = self._read_document_unlocked()
            seq = document.get("snapshot_seq")
            if isinstance(seq, int) and not isinstance(seq, bool) and seq >= 1:
                meta = document.get("meta")
                saved_at = meta.get("saved_at") if isinstance(meta, dict) else None
                self._latest_seq = seq
                self._latest_saved_at = saved_at
        except DrillError:
            # 磁盘文件损坏时不强行校准：后续保存会以新文件原子替换它。
            pass

    def _read_document_unlocked(self) -> dict[str, Any]:
        """读取并解析检查点文件；任何问题统一转成 DrillError。"""
        try:
            with builtin_open(self.path, "rb") as handle:
                raw = handle.read()
        except FileNotFoundError as exc:
            raise DrillError(404, "checkpoint_not_found", "还没有保存过任何检查点") from exc
        except OSError as exc:
            raise DrillError(
                500,
                "checkpoint_read_failed",
                f"读取检查点文件失败: {exc}",
                {"path": self.path},
            ) from exc
        try:
            document = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DrillError(
                500,
                "checkpoint_corrupt",
                f"检查点文件不是合法 JSON: {exc}",
                {"path": self.path},
            ) from exc
        if not isinstance(document, dict):
            raise DrillError(500, "checkpoint_corrupt", "检查点文件内容不是 JSON 对象")
        return document

    @staticmethod
    def _verify_checksum(document: dict[str, Any]) -> None:
        meta = document.get("meta")
        if not isinstance(meta, dict) or not isinstance(meta.get("sha256"), str):
            raise DrillError(500, "checkpoint_corrupt", "检查点缺少 meta.sha256 校验和")
        expected = meta["sha256"]
        # 校验和只对除 meta.sha256 之外的文档内容计算，保存/恢复两侧保持一致。
        without_hash = dict(document)
        without_hash["meta"] = {k: v for k, v in meta.items() if k != "sha256"}
        actual = hashlib.sha256(canonical_json_bytes(without_hash)).hexdigest()
        if actual != expected:
            raise DrillError(
                500,
                "checkpoint_checksum_mismatch",
                "检查点校验和不一致，文件可能已损坏或被外部修改",
                {"expected": expected, "actual": actual},
            )

    # ------------------------------------------------------------------ #
    # 保存
    # ------------------------------------------------------------------ #
    def save(self, note: str | None = None) -> dict[str, Any]:
        """取当前演练快照并原子落盘。返回本次保存的元数据。

        并发语义见模块 docstring：临时文件可并发写，提交按快照序号
        排队；序号较旧的快照即使后写完也不会替换已保存的较新检查点，
        此时返回 ``saved=False`` 与 ``superseded_by_snapshot_seq``。
        """
        # 1) 状态锁内：深拷贝 + 分配单调快照序号（很快）。
        checkpoint = self._store.export_checkpoint()
        seq = checkpoint["snapshot_seq"]
        saved_at = _utc_now_iso()
        meta: dict[str, Any] = {
            "saved_at": saved_at,
            "snapshot_seq": seq,
            "schema_version": CHECKPOINT_SCHEMA_VERSION,
            "note": note,
        }

        # 2) 状态锁外：校验和、序列化、临时文件全部不阻塞演练操作。
        document = {"schema_version": CHECKPOINT_SCHEMA_VERSION, "meta": meta, **checkpoint}
        digest = hashlib.sha256(canonical_json_bytes(document)).hexdigest()
        document["meta"] = {**meta, "sha256": digest}
        serialized = canonical_json_bytes(document)

        os.makedirs(self.directory, exist_ok=True)
        tmp_name = f".{seq}-{os.getpid()}-{threading.get_ident()}{_TMP_SUFFIX}"
        tmp_path = os.path.join(self.directory, tmp_name)
        committed = False
        stale = False
        superseded_by: int | None = None
        # 先登记取号：其他序号的提交需要知道本序号仍在途。
        with self._commit_gate:
            self._pending_seqs.add(seq)
        try:
            with builtin_open(tmp_path, "wb") as handle:
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())

            # 提交闸门：只允许“在途序号里最小”的快照落盘，
            # 保证 os.replace 严格按快照序号顺序发生；
            # 若水位已超过本序号（跨进程/异常路径），按过期快照丢弃。
            with self._commit_gate:
                while self._pending_seqs and seq > min(self._pending_seqs):
                    if not self._commit_gate.wait(timeout=30):
                        raise DrillError(
                            500,
                            "checkpoint_commit_timeout",
                            f"检查点快照 {seq} 等待顺序提交超时（30s）",
                        )
                if self._latest_seq is not None and seq <= self._latest_seq:
                    stale = True
                    superseded_by = self._latest_seq
                else:
                    os.replace(tmp_path, self.path)
                    self._latest_seq = seq
                    self._latest_saved_at = saved_at
                    committed = True
                    tmp_path = ""  # 已被 rename 消费，跳过 finally 清理
        finally:
            with self._commit_gate:
                self._pending_seqs.discard(seq)
                self._commit_gate.notify_all()
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

        result = {
            "saved": committed,
            "replaced": committed,
            "superseded": stale,
            "superseded_by_snapshot_seq": superseded_by,
            "snapshot_seq": seq,
            "saved_at": saved_at,
            "path": self.path,
            "bytes": len(serialized),
            "note": note,
        }
        if stale:
            result["message"] = (
                f"快照序号 {seq} 早于/等于已保存的最新序号 {superseded_by}，"
                "本次保存未覆盖已有的较新检查点"
            )
        return result

    # ------------------------------------------------------------------ #
    # 恢复
    # ------------------------------------------------------------------ #
    def restore(self) -> dict[str, Any]:
        """从磁盘检查点恢复演练；失败抛 DrillError，当前内存演练不受影响。"""
        document = self._read_document_unlocked()
        self._verify_checksum(document)
        snapshot_seq = document.get("snapshot_seq")
        saved_meta = document.get("meta") if isinstance(document.get("meta"), dict) else {}

        # 结构校验在状态锁外先做，非法文件根本不会进入替换阶段。
        result = self._store.load_checkpoint(document)
        with self._meta_lock:
            if self._latest_seq is None or int(snapshot_seq) > self._latest_seq:
                self._latest_seq = int(snapshot_seq)
                self._latest_saved_at = str(saved_meta.get("saved_at", ""))
        return {
            "restored": True,
            "snapshot_seq": snapshot_seq,
            "saved_at": saved_meta.get("saved_at"),
            "note": saved_meta.get("note"),
            "state": result,
        }

    # ------------------------------------------------------------------ #
    # 查询 / 删除
    # ------------------------------------------------------------------ #
    def latest(self) -> dict[str, Any]:
        """返回最近一次保存成功的检查点元数据；无文件或损坏时 available=false。"""
        if not os.path.exists(self.path):
            return {
                "available": False,
                "path": self.path,
                "snapshot_seq": None,
                "saved_at": None,
                "note": None,
            }
        try:
            document = self._read_document_unlocked()
            meta = document.get("meta")
            if not isinstance(meta, dict):
                raise DrillError(500, "checkpoint_corrupt", "检查点缺少 meta 对象")
            stat = os.stat(self.path)
            return {
                "available": True,
                "path": self.path,
                "snapshot_seq": meta.get("snapshot_seq"),
                "saved_at": meta.get("saved_at"),
                "note": meta.get("note"),
                "schema_version": document.get("schema_version"),
                "size_bytes": stat.st_size,
            }
        except DrillError:
            # 文件存在但损坏：如实报告，保留上次成功保存的元数据缓存。
            with self._meta_lock:
                return {
                    "available": False,
                    "path": self.path,
                    "snapshot_seq": self._latest_seq,
                    "saved_at": self._latest_saved_at,
                    "note": None,
                    "corrupt": True,
                }

    def delete(self) -> dict[str, Any]:
        """删除磁盘检查点（不影响当前内存演练）。"""
        existed = os.path.exists(self.path)
        if existed:
            os.unlink(self.path)
        with self._meta_lock:
            self._latest_seq = None
            self._latest_saved_at = None
            self._pending_seqs.clear()
            self._commit_gate.notify_all()
        return {"deleted": existed, "path": self.path}
