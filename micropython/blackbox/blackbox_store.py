# blackbox_store.py - 通用掉电安全环形 CSV 黑匣子存储库（可复用于黑匣子/冷链箱/机柜哨兵）
# 特性：
# 1. 介质自适应：优先挂载 EC200U SD1 TF 卡 ("SD:")，无卡自动降级模组 UFS，支持 CPython 本地目录注入；
# 2. 标准分段 CSV：每个分片均带完整 CSV 表头，拔卡插入电脑即可直接用 Excel/编辑器打开验真；
# 3. 环形缓冲管理：超分片上限自动淘汰最旧分片，并精确统计被覆盖的未确认条数 (overrun_count)；
# 4. 确认后推进（ACK-before-advance）+ 断点续传：仅当 mark_acked(seq) 后才推进 acked_seq；
# 5. 掉电自恢复：每次写完立即 close 刷盘，重启自动核对活跃分片尾部修正元数据，不断链不重号；
# 6. 内置 SHA-256 链式防篡改证据签名。

import json
import os

from bb_crypto import (
    CSV_HEADER,
    GENESIS_HASH,
    compute_evidence_hash,
    csv_line_to_record,
    record_to_csv_line,
)


class QuectelFileBackend:
    """适配 UniKnect EC200U quectel.File 的存储后端。"""

    def __init__(self, FileCls):
        self._File = FileCls

    def probe_sd(self):
        try:
            list(self._File.listdir("SD:*"))
            return True
        except Exception:
            try:
                f = self._File.open("SD:_bb_probe.tmp", "w")
                f.write(b"1")
                f.close()
                self._File.remove("SD:_bb_probe.tmp")
                return True
            except Exception:
                return False

    def _split_prefix(self, path):
        if path.startswith("SD:"):
            return "SD:*", path[3:]
        return "*", path

    def exists(self, path):
        # 实机避坑：EC200U File.listdir("*") 存在列表截断问题，直接以 'r' 打开判定最可靠
        try:
            f = self._File.open(path, "r")
            f.close()
            return True
        except Exception:
            return False

    def file_size(self, path):
        # 实机避坑：通过 open('r') + seek(0, SEEK_END) + tell() 获取 O(1) 精确字节数
        try:
            f = self._File.open(path, "r")
            try:
                f.seek(0, self._File.SEEK_END)
                sz = f.tell()
                return sz if sz >= 0 else 0
            finally:
                f.close()
        except Exception:
            return 0

    def append_bytes(self, path, data):
        f = self._File.open(path, "a")
        try:
            # 实机避坑：EC200U ql_fopen('a') 打开已有文件指针停在 0，必须显式 seek 至末尾
            f.seek(0, self._File.SEEK_END)
            f.write(data)
        finally:
            f.close()

    def write_bytes(self, path, data):
        f = self._File.open(path, "w")
        try:
            f.write(data)
        finally:
            f.close()

    def read_chunk(self, path, offset, size):
        f = self._File.open(path, "r")
        try:
            f.seek(offset, self._File.SEEK_SET)
            return f.read(size)
        finally:
            f.close()

    def remove(self, path):
        try:
            if self.exists(path):
                self._File.remove(path)
        except Exception:
            pass


class LocalFSBackend:
    """CPython 本地目录后端（供单元测试、桌面仿真及共用库演示使用）。"""

    def __init__(self, root_dir, simulate_sd=True):
        self.root_dir = root_dir
        self._simulate_sd = simulate_sd
        if not os.path.isdir(root_dir):
            os.makedirs(root_dir)

    def probe_sd(self):
        return self._simulate_sd

    def _real(self, path):
        name = path[3:] if path.startswith("SD:") else path
        return os.path.join(self.root_dir, name)

    def exists(self, path):
        return os.path.isfile(self._real(path))

    def file_size(self, path):
        p = self._real(path)
        return os.path.getsize(p) if os.path.isfile(p) else 0

    def append_bytes(self, path, data):
        with open(self._real(path), "ab") as f:
            f.write(data)
            f.flush()

    def write_bytes(self, path, data):
        with open(self._real(path), "wb") as f:
            f.write(data)
            f.flush()

    def read_chunk(self, path, offset, size):
        with open(self._real(path), "rb") as f:
            f.seek(offset)
            return f.read(size)

    def remove(self, path):
        p = self._real(path)
        if os.path.isfile(p):
            os.remove(p)


class BlackboxStore:
    """掉电安全、分段环形 CSV、支持证据哈希链与断点续传的黑匣子存储引擎。"""

    def __init__(
        self,
        backend=None,
        sd_segment_bytes=131072,
        sd_max_segments=8,
        ufs_segment_bytes=24576,
        ufs_max_segments=4,
    ):
        if backend is None:
            from quectel import File
            backend = QuectelFileBackend(File)
        self._b = backend
        self.use_sd = self._b.probe_sd()
        self.prefix = "SD:" if self.use_sd else ""
        self.max_segment_bytes = sd_segment_bytes if self.use_sd else ufs_segment_bytes
        self.max_segments = sd_max_segments if self.use_sd else ufs_max_segments
        self.meta_path = self.prefix + "bb_meta.json"

        self.next_seq = 1
        self.acked_seq = 0
        self.dropped_through_seq = 0
        self.overrun_count = 0
        self.last_hash = GENESIS_HASH
        self.oldest_seg = 1
        self.active_seg = 1
        self.total_written = 0

        self._load_meta()
        self._reconcile_active_segment()

    @property
    def media_name(self):
        return "SD" if self.use_sd else "UFS"

    def segment_path(self, seg_id):
        return "%sbb_%04d.csv" % (self.prefix, seg_id)

    def active_segment_path(self):
        return self.segment_path(self.active_seg)

    def _load_meta(self):
        if not self._b.exists(self.meta_path):
            return
        try:
            raw = self._b.read_chunk(self.meta_path, 0, 1024)
            txt = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
            m = json.loads(txt)
            self.next_seq = int(m.get("next_seq", 1))
            self.acked_seq = int(m.get("acked_seq", 0))
            self.dropped_through_seq = int(m.get("dropped_through_seq", 0))
            self.overrun_count = int(m.get("overrun_count", 0))
            self.last_hash = str(m.get("last_hash", GENESIS_HASH))
            self.oldest_seg = int(m.get("oldest_seg", 1))
            self.active_seg = int(m.get("active_seg", 1))
            self.total_written = int(m.get("total_written", 0))
        except Exception:
            pass

    def _save_meta(self):
        meta = {
            "next_seq": self.next_seq,
            "acked_seq": self.acked_seq,
            "dropped_through_seq": self.dropped_through_seq,
            "overrun_count": self.overrun_count,
            "last_hash": self.last_hash,
            "oldest_seg": self.oldest_seg,
            "active_seg": self.active_seg,
            "total_written": self.total_written,
        }
        self._b.write_bytes(self.meta_path, json.dumps(meta).encode("utf-8"))

    def _iter_segment_records(self, seg_id):
        """流式逐行解析单个 CSV 分片，低 RAM 占用（每次 256B）。"""
        path = self.segment_path(seg_id)
        size = self._b.file_size(path)
        if size <= 0:
            return
        pos = 0
        buf = b""
        while pos < size:
            chunk = self._b.read_chunk(path, pos, 256)
            if not chunk:
                break
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8")
            pos += len(chunk)
            buf += chunk
            while b"\n" in buf:
                idx = buf.index(b"\n")
                raw_line = buf[:idx]
                buf = buf[idx + 1:]
                rec = csv_line_to_record(raw_line.decode("utf-8", "ignore"))
                if rec is not None:
                    yield rec
        if buf.strip():
            rec = csv_line_to_record(buf.decode("utf-8", "ignore"))
            if rec is not None:
                yield rec

    def _reconcile_active_segment(self):
        """掉电自恢复：若上次写入 CSV 后在写 meta 前断电，自动从分片尾部续接 seq 与 hash。"""
        last_rec = None
        for rec in self._iter_segment_records(self.active_seg):
            last_rec = rec
        if last_rec is not None and last_rec["seq"] >= self.next_seq:
            self.next_seq = last_rec["seq"] + 1
            self.last_hash = last_rec["hash"]
            if self.total_written < last_rec["seq"]:
                self.total_written = last_rec["seq"]
            self._save_meta()

    def _ensure_header(self, path):
        if self._b.file_size(path) == 0:
            self._b.append_bytes(path, (CSV_HEADER + "\n").encode("utf-8"))

    def _evict_oldest_segment(self):
        """环形满载时淘汰最旧分片，并精确统计被丢弃的未确认条数 (overrun_count)。"""
        seg_id = self.oldest_seg
        floor = max(self.acked_seq, self.dropped_through_seq)
        lost_unacked = 0
        max_seen_seq = floor
        for rec in self._iter_segment_records(seg_id):
            s = rec["seq"]
            if s > floor:
                lost_unacked += 1
            if s > max_seen_seq:
                max_seen_seq = s
        if lost_unacked > 0:
            self.overrun_count += lost_unacked
        if max_seen_seq > self.dropped_through_seq:
            self.dropped_through_seq = max_seen_seq
        self._b.remove(self.segment_path(seg_id))
        self.oldest_seg += 1

    def _rotate_if_needed(self, incoming_len):
        cur_path = self.segment_path(self.active_seg)
        cur_size = self._b.file_size(cur_path)
        if cur_size > 0 and (cur_size + incoming_len) > self.max_segment_bytes:
            self.active_seg += 1
            while (self.active_seg - self.oldest_seg + 1) > self.max_segments:
                self._evict_oldest_segment()

    def append_sample(self, sample_dict):
        """
        为采样分配递增 seq 与 SHA-256 链式哈希，追加写入本地 CSV 分片并持久化元数据。
        返回补齐 seq/prev_hash/hash 后的完整记录字典。
        """
        rec = dict(sample_dict)
        rec["seq"] = self.next_seq
        rec["prev_hash"] = self.last_hash
        rec["hash"] = compute_evidence_hash(rec, self.last_hash)

        line_bytes = (record_to_csv_line(rec) + "\n").encode("utf-8")
        self._rotate_if_needed(len(line_bytes))
        seg_path = self.segment_path(self.active_seg)
        self._ensure_header(seg_path)
        self._b.append_bytes(seg_path, line_bytes)

        self.next_seq += 1
        self.last_hash = rec["hash"]
        self.total_written += 1
        self._save_meta()
        return rec

    def effective_floor_seq(self):
        return max(self.acked_seq, self.dropped_through_seq)

    def unacked_count(self):
        latest = self.next_seq - 1
        floor = self.effective_floor_seq()
        return latest - floor if latest > floor else 0

    def has_unacked(self):
        return self.unacked_count() > 0

    def read_unacked_batch(self, limit=5):
        """按 seq 严格升序读取最多 limit 条尚未确认的记录，供 DRAIN 补传。"""
        floor = self.effective_floor_seq()
        if self.next_seq - 1 <= floor:
            return []
        batch = []
        for seg_id in range(self.oldest_seg, self.active_seg + 1):
            for rec in self._iter_segment_records(seg_id):
                if rec["seq"] > floor:
                    batch.append(rec)
                    if len(batch) >= limit:
                        return batch
        return batch

    def mark_acked(self, seq):
        """仅在收到云端/Broker 确认后推进 acked_seq 并落盘持久化。"""
        seq = int(seq)
        if seq > self.acked_seq:
            self.acked_seq = seq
            self._save_meta()

    def total_storage_bytes(self):
        total = 0
        for seg_id in range(self.oldest_seg, self.active_seg + 1):
            total += self._b.file_size(self.segment_path(seg_id))
        return total

    def list_segment_paths(self):
        paths = []
        for seg_id in range(self.oldest_seg, self.active_seg + 1):
            p = self.segment_path(seg_id)
            if self._b.exists(p):
                paths.append(p)
        return paths

    def reset_all(self):
        """清空所有黑匣子分片与元数据（供重新开场演示或测试使用）。"""
        for seg_id in range(self.oldest_seg, self.active_seg + 1):
            self._b.remove(self.segment_path(seg_id))
        self._b.remove(self.meta_path)
        self.next_seq = 1
        self.acked_seq = 0
        self.dropped_through_seq = 0
        self.overrun_count = 0
        self.last_hash = GENESIS_HASH
        self.oldest_seg = 1
        self.active_seg = 1
        self.total_written = 0
