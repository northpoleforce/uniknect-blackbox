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

    def open_read(self, path, start_offset=0):
        """以只读模式打开文件并定位到起始偏移，调用方必须在 finally 中显式 close()。"""
        f = self._File.open(path, "r")
        if start_offset > 0:
            try:
                f.seek(start_offset, self._File.SEEK_SET)
            except Exception:
                f.close()
                raise
        return f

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

    def open_read(self, path, start_offset=0):
        p = self._real(path)
        if not os.path.isfile(p):
            return None
        f = open(p, "rb")
        if start_offset > 0:
            f.seek(start_offset)
        return f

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
        self.acked_seg = 1
        self.acked_offset = 0
        self.dropped_through_seq = 0
        self.overrun_count = 0
        self.last_hash = GENESIS_HASH
        self.oldest_seg = 1
        self.active_seg = 1
        self.total_written = 0
        # 缓存最近写入/读取的 seq -> (seg_id, end_offset)，让 mark_acked O(1) 精准推进字节游标
        self._seq_end_pos = {}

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
            brace_idx = txt.find("{")
            if brace_idx > 0:
                txt = txt[brace_idx:]
            m = json.loads(txt)
            self.next_seq = int(m.get("next_seq", 1))
            self.acked_seq = int(m.get("acked_seq", 0))
            self.dropped_through_seq = int(m.get("dropped_through_seq", 0))
            self.overrun_count = int(m.get("overrun_count", 0))
            self.last_hash = str(m.get("last_hash", GENESIS_HASH))
            self.oldest_seg = int(m.get("oldest_seg", 1))
            self.active_seg = int(m.get("active_seg", 1))
            self.total_written = int(m.get("total_written", 0))
            self.acked_seg = int(m.get("acked_seg", self.oldest_seg))
            self.acked_offset = int(m.get("acked_offset", 0))
            if self.acked_seg < self.oldest_seg or self.acked_seg > self.active_seg or self.acked_offset < 0:
                self.acked_seg = self.oldest_seg
                self.acked_offset = 0
        except Exception:
            pass

    def _save_meta(self):
        meta = {
            "next_seq": self.next_seq,
            "acked_seq": self.acked_seq,
            "acked_seg": self.acked_seg,
            "acked_offset": self.acked_offset,
            "dropped_through_seq": self.dropped_through_seq,
            "overrun_count": self.overrun_count,
            "last_hash": self.last_hash,
            "oldest_seg": self.oldest_seg,
            "active_seg": self.active_seg,
            "total_written": self.total_written,
        }
        self._b.write_bytes(self.meta_path, json.dumps(meta).encode("utf-8"))

    def _scan_segment(self, seg_id, start_offset=0, on_record=None):
        """
        单次打开同步流式扫描分片（严禁在生成器内持有文件句柄，避免 MicroPython 无引用计数导致提早退出时句柄泄漏）。
        on_record(rec, line_end_offset) 返回 True 时立即停止扫描并同步关闭文件。
        """
        path = self.segment_path(seg_id)
        size = self._b.file_size(path)
        if size <= 0:
            return
        if start_offset < 0 or start_offset > size:
            start_offset = 0
        if start_offset == size:
            return
        cur_offset = start_offset
        buf = b""
        f = None
        try:
            open_fn = getattr(self._b, "open_read", None)
            if open_fn is not None:
                f = open_fn(path, start_offset)
                if f is None:
                    return
                while True:
                    chunk = f.read(256)
                    if not chunk:
                        break
                    if isinstance(chunk, str):
                        chunk = chunk.encode("utf-8")
                    buf += chunk
                    stop = False
                    while b"\n" in buf:
                        idx = buf.index(b"\n")
                        raw_line = buf[:idx]
                        buf = buf[idx + 1:]
                        cur_offset += idx + 1
                        rec = csv_line_to_record(raw_line.decode("utf-8", "ignore"))
                        if rec is not None and on_record is not None:
                            if on_record(rec, cur_offset):
                                stop = True
                                break
                    if stop:
                        return
            else:
                pos = start_offset
                while pos < size:
                    chunk = self._b.read_chunk(path, pos, 256)
                    if not chunk:
                        break
                    if isinstance(chunk, str):
                        chunk = chunk.encode("utf-8")
                    pos += len(chunk)
                    buf += chunk
                    stop = False
                    while b"\n" in buf:
                        idx = buf.index(b"\n")
                        raw_line = buf[:idx]
                        buf = buf[idx + 1:]
                        cur_offset += idx + 1
                        rec = csv_line_to_record(raw_line.decode("utf-8", "ignore"))
                        if rec is not None and on_record is not None:
                            if on_record(rec, cur_offset):
                                stop = True
                                break
                    if stop:
                        return
            if buf.strip():
                cur_offset += len(buf)
                rec = csv_line_to_record(buf.decode("utf-8", "ignore"))
                if rec is not None and on_record is not None:
                    on_record(rec, cur_offset)
        except Exception as e:
            print("[STORE] read error on %s@%d: %s" % (path, cur_offset, e))
        finally:
            if f is not None:
                try:
                    f.close()
                except Exception:
                    pass

    def _reconcile_active_segment(self):
        """掉电自恢复：若上次写入 CSV 后在写 meta 前断电，自动从分片尾部续接 seq 与 hash。"""
        start_off = self.acked_offset if self.acked_seg == self.active_seg and self.acked_offset > 0 else 0
        box = [None]

        def _capture(rec, _end_off):
            box[0] = rec
            return False

        self._scan_segment(self.active_seg, start_offset=start_off, on_record=_capture)
        last_rec = box[0]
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
        stats = [0, floor]  # [lost_unacked, max_seen_seq]

        def _count(rec, _end_off):
            s = rec["seq"]
            if s > floor:
                stats[0] += 1
            if s > stats[1]:
                stats[1] = s
            return False

        self._scan_segment(seg_id, start_offset=0, on_record=_count)
        if stats[0] > 0:
            self.overrun_count += stats[0]
        if stats[1] > self.dropped_through_seq:
            self.dropped_through_seq = stats[1]
        self._b.remove(self.segment_path(seg_id))
        self.oldest_seg += 1
        if self.acked_seg < self.oldest_seg:
            self.acked_seg = self.oldest_seg
            self.acked_offset = 0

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
        end_offset = self._b.file_size(seg_path)

        self.next_seq += 1
        self.last_hash = rec["hash"]
        self.total_written += 1
        # 记录本条结尾字节偏移，供在线即时 ACK 时 O(1) 同步推进 acked_seg/acked_offset
        if len(self._seq_end_pos) > 32:
            self._seq_end_pos = {}
        self._seq_end_pos[rec["seq"]] = (self.active_seg, end_offset)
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

    def _scan_unacked_from(self, start_seg, start_offset, floor, limit):
        batch = []
        last_acked_box = [None]

        for seg_id in range(start_seg, self.active_seg + 1):
            off = start_offset if seg_id == start_seg else 0

            def _collect(rec, end_off, _sid=seg_id):
                s = rec["seq"]
                if s <= floor:
                    last_acked_box[0] = (_sid, end_off)
                    return False
                if len(self._seq_end_pos) > 32:
                    self._seq_end_pos = {}
                self._seq_end_pos[s] = (_sid, end_off)
                batch.append(rec)
                return len(batch) >= limit

            self._scan_segment(seg_id, start_offset=off, on_record=_collect)
            if len(batch) >= limit:
                return batch, last_acked_box[0]
        return batch, last_acked_box[0]

    def read_unacked_batch(self, limit=5):
        """
        按 seq 严格升序读取最多 limit 条尚未确认的记录，供 DRAIN 补传。
        优先从 (acked_seg, acked_offset) O(1) 跳转读取；若因旧元数据或文件轮转未命中，自动安全回退全量重扫一次。
        """
        floor = self.effective_floor_seq()
        if self.next_seq - 1 <= floor:
            return []

        start_seg = self.acked_seg
        start_off = self.acked_offset
        if start_seg < self.oldest_seg or start_seg > self.active_seg or start_off < 0:
            start_seg = self.oldest_seg
            start_off = 0

        batch, last_acked_pos = self._scan_unacked_from(start_seg, start_off, floor, limit)
        if not batch and (start_seg > self.oldest_seg or start_off > 0):
            # 游标位置未读到待传记录，自动从 oldest_seg:0 回退重扫修正游标
            batch, last_acked_pos = self._scan_unacked_from(self.oldest_seg, 0, floor, limit)

        if last_acked_pos is not None:
            new_seg, new_off = last_acked_pos
            if new_seg != self.acked_seg or new_off != self.acked_offset:
                self.acked_seg = new_seg
                self.acked_offset = new_off
                self._save_meta()
        return batch

    def mark_acked(self, seq):
        """仅在收到云端/Broker 确认后推进 acked_seq 并同步推进字节游标落盘持久化。"""
        seq = int(seq)
        if seq > self.acked_seq:
            self.acked_seq = seq
            pos = self._seq_end_pos.get(seq)
            if pos is not None:
                self.acked_seg, self.acked_offset = pos
            # 清理已确认的旧缓存键，防止内存增长
            if self._seq_end_pos:
                self._seq_end_pos = {k: v for k, v in self._seq_end_pos.items() if k > self.acked_seq}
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
        self.acked_seg = 1
        self.acked_offset = 0
        self.dropped_through_seq = 0
        self.overrun_count = 0
        self.last_hash = GENESIS_HASH
        self.oldest_seg = 1
        self.active_seg = 1
        self.total_written = 0
        self._seq_end_pos = {}
