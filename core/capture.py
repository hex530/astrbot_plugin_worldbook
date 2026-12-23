"""上下文捕获：记录每次喂给模型的完整请求，供面板翻阅与清理"""

import json
import time
import uuid
from pathlib import Path

MAX_CONTEXTS = 60
MAX_MSG_CHARS = 8000
MAX_TEXT_CHARS = 8000


class CaptureStore:
    """捕获记录存储：{data_dir}/captures.json，最新的在最前"""

    def __init__(self, data_dir: str, limit: int = 20):
        self.file = Path(data_dir) / "captures.json"
        self.limit = max(5, min(200, int(limit or 20)))
        self.items = []
        self.load()

    def load(self):
        try:
            if not self.file.exists():
                return
            raw = json.loads(self.file.read_text(encoding="utf-8"))
            items = raw.get("items") if isinstance(raw, dict) else None
            if isinstance(items, list):
                self.items = [x for x in items if isinstance(x, dict)][: self.limit]
        except Exception:
            self.items = []

    def save(self):
        self.file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.file.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"items": self.items}, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.file)

    def set_limit(self, limit):
        self.limit = max(5, min(200, int(limit or 20)))
        if len(self.items) > self.limit:
            self.items = self.items[: self.limit]
            self.save()

    def add(self, record: dict) -> dict:
        rec = dict(record or {})
        rec.setdefault("id", uuid.uuid4().hex[:12])
        rec.setdefault("ts", time.strftime("%Y-%m-%d %H:%M:%S"))
        self.items.insert(0, rec)
        if len(self.items) > self.limit:
            self.items = self.items[: self.limit]
        self.save()
        return rec

    def summaries(self) -> list:
        out = []
        for r in self.items:
            out.append({
                "id": r.get("id"),
                "ts": r.get("ts"),
                "session": r.get("session") or "",
                "model": r.get("model") or "",
                "tokens": r.get("tokens") or {},
                "context_count": len(r.get("contexts") or []),
                "has_injection": bool(r.get("injected")),
                "sizes": r.get("sizes") or {},
            })
        return out

    def get(self, cid: str):
        for r in self.items:
            if r.get("id") == cid:
                return r
        return None

    def clear(self) -> int:
        n = len(self.items)
        self.items = []
        self.save()
        return n

    def delete(self, cid: str) -> bool:
        for i, r in enumerate(self.items):
            if r.get("id") == cid:
                self.items.pop(i)
                self.save()
                return True
        return False

    @staticmethod
    def trim_contexts(contexts) -> list:
        """历史消息瘦身：最多保留 60 条，单条超长截断"""
        out = []
        arr = list(contexts or [])[-MAX_CONTEXTS:]
        for ctx in arr:
            if not isinstance(ctx, dict):
                continue
            role = str(ctx.get("role") or "")
            content = ctx.get("content")
            if isinstance(content, list):
                parts = []
                for p in content:
                    if isinstance(p, dict) and p.get("type") == "text":
                        parts.append(str(p.get("text") or ""))
                content = " ".join(parts)
            text = str(content or "")
            if len(text) > MAX_MSG_CHARS:
                text = text[:MAX_MSG_CHARS] + "…【截断】"
            out.append({"role": role, "content": text})
        return out

    @staticmethod
    def trim_text(text, limit: int = MAX_TEXT_CHARS) -> str:
        t = str(text or "")
        if len(t) > limit:
            return t[:limit] + "…【截断】"
        return t