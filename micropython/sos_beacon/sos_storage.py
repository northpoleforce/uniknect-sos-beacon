# sos_storage.py - SD/UFS 自适应持久化（配置、定位缓存、弱网离线告警重试队列）

import json


class _QuectelFileBackend:
    """适配 quectel.File（避开 listdir 截断与 AT+QFREAD EOF 阻塞两大实机陷阱）。"""

    def __init__(self, FileCls):
        self._File = FileCls
        self._flash_fallback = False

    def _fb_path(self, path):
        return "/flash/" + path.replace("SD:", "").replace(":", "_")

    def probe_sd(self):
        try:
            list(self._File.listdir("SD:*"))
            return True
        except Exception:
            try:
                f = self._File.open("SD:_sos_probe.tmp", "w")
                f.write(b"1")
                f.close()
                self._File.remove("SD:_sos_probe.tmp")
                return True
            except Exception:
                return False

    def exists(self, path):
        try:
            f = self._File.open(path, "r")
            f.close()
            return True
        except Exception:
            return False

    def write_text(self, path, text):
        data = text.encode("utf-8") if isinstance(text, str) else text
        if not self._flash_fallback:
            try:
                self.remove(path)
                f = self._File.open(path, "w")
                try:
                    f.write(data)
                finally:
                    f.close()
                return
            except Exception:
                self._flash_fallback = True
        with open(self._fb_path(path), "wb") as lf:
            lf.write(data)

    def read_text(self, path, max_bytes=32768):
        if self._flash_fallback:
            try:
                with open(self._fb_path(path), "rb") as lf:
                    return lf.read(max_bytes).decode("utf-8")
            except Exception:
                return None
        try:
            f = self._File.open(path, "r")
            try:
                f.seek(0, self._File.SEEK_END)
                size = f.tell()
                if size <= 0:
                    return ""
                target = min(size, max_bytes)
                f.seek(0, self._File.SEEK_SET)
                chunks = []
                total = 0
                while total < target:
                    want = min(512, target - total)
                    chunk = f.read(want)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                    if len(chunk) < want:
                        break
                return b"".join(chunks).decode("utf-8")
            finally:
                f.close()
        except Exception:
            try:
                with open(self._fb_path(path), "rb") as lf:
                    return lf.read(max_bytes).decode("utf-8")
            except Exception:
                return None

    def remove(self, path):
        try:
            if self.exists(path):
                self._File.remove(path)
        except Exception:
            pass


class MemoryFileBackend:
    """供 CPython 单元测试与离线仿真器使用的内存存储后端。"""

    def __init__(self, has_sd=False):
        self.has_sd = has_sd
        self.files = {}

    def probe_sd(self):
        return self.has_sd

    def exists(self, path):
        return path in self.files

    def write_text(self, path, text):
        self.files[path] = str(text)

    def read_text(self, path, max_bytes=32768):
        if path not in self.files:
            return None
        return self.files[path][:max_bytes]

    def remove(self, path):
        self.files.pop(path, None)


class SOSStorage:
    """
    SOS 跌倒信标持久化层：
    - 优先使用 SD: TF 卡，无卡自动降级模组 UFS:；
    - 持久化：
      1) sos_cfg.json   ：工人 ID、跌倒阈值、紧急联系人与升级策略；
      2) sos_loc.json   ：最近有效定位缓存（用于告警瞬间零阻塞携带坐标上报）；
      3) sos_queue.json ：弱网/断网期间待补发的告警与位置跟随队列（保证不丢告警）；
      4) sos_seq.json   ：持久化事件递增序列号（重启后保持 event_id 全局唯一）。
    """

    def __init__(self, backend=None, max_queue_items=64):
        if backend is None:
            from quectel import File
            backend = _QuectelFileBackend(File)
        self._b = backend
        self.use_sd = self._b.probe_sd()
        self.prefix = "SD:" if self.use_sd else ""
        self.max_queue_items = int(max_queue_items)
        self.cfg_path = self.prefix + "sos_cfg.json"
        self.loc_path = self.prefix + "sos_loc.json"
        self.queue_path = self.prefix + "sos_queue.json"
        self.seq_path = self.prefix + "sos_seq.json"

    @property
    def media_name(self):
        if getattr(self._b, "_flash_fallback", False):
            return "FLASH"
        return "SD" if self.use_sd else "UFS"

    def _read_json(self, path, default):
        try:
            raw = self._b.read_text(path)
            if not raw:
                return default
            return json.loads(raw)
        except Exception:
            return default

    def _write_json(self, path, obj):
        try:
            self._b.write_text(path, json.dumps(obj))
            return True
        except Exception as e:
            print("[STORAGE] write err:", path, e)
            return False

    def load_config(self):
        obj = self._read_json(self.cfg_path, None)
        return obj if isinstance(obj, dict) else None

    def save_config(self, cfg):
        return self._write_json(self.cfg_path, cfg)

    def load_last_location(self):
        obj = self._read_json(self.loc_path, None)
        return obj if isinstance(obj, dict) else None

    def save_last_location(self, loc_dict):
        return self._write_json(self.loc_path, loc_dict)

    def load_seq(self):
        obj = self._read_json(self.seq_path, {})
        if isinstance(obj, dict):
            return int(obj.get("seq", 0))
        return 0

    def save_seq(self, seq):
        return self._write_json(self.seq_path, {"seq": int(seq)})

    def load_queue(self):
        obj = self._read_json(self.queue_path, [])
        return obj if isinstance(obj, list) else []

    def save_queue(self, items):
        trimmed = list(items)[-self.max_queue_items:]
        return self._write_json(self.queue_path, trimmed)

    def enqueue_event(self, topic_kind, payload):
        q = self.load_queue()
        evt_id = payload.get("event_id")
        if evt_id:
            for existing in q:
                if existing.get("topic_kind") == topic_kind and existing.get("payload", {}).get("event_id") == evt_id:
                    return len(q)
        q.append({
            "topic_kind": topic_kind,
            "payload": payload,
            "attempts": 0,
        })
        if len(q) > self.max_queue_items:
            q = q[-self.max_queue_items:]
        self.save_queue(q)
        return len(q)

    def queue_size(self):
        return len(self.load_queue())
