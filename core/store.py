"""世界书存储与匹配引擎 v2

数据文件：{data_dir}/worldbook.json
结构：
{
  "version": 2,
  "settings": {...},
  "entries": [...]
}

设计原则：
- 单文件 JSON 存储，写入走临时文件原子替换，坏文件不阻塞插件启动
- 匹配/优先级/预算/递归/清理 全在 select_entries 一条流水线里，可独立测试
- 会话轮次状态（冷却、续留）由调用方传入 sess 字典，本模块只读写状态
"""

import json
import random
import re
import time
import uuid
from pathlib import Path

DEFAULT_SETTINGS = {
    "scan_depth": 10,
    "include_ai": True,
    "case_sensitive": False,
    "inject_position": "system",
    "max_entries": 12,
    "header": "【世界书】以下设定与当前对话相关，请在合适的时候自然运用，不要逐条复述：",
    "sticky_rounds": 0,
    "budget_enabled": False,
    "budget_tokens": 3000,
    "recursion_enabled": False,
    "recursion_depth": 2,
    "capture_enabled": True,
    "capture_limit": 20,
}

MATCH_MODES = ("any", "all", "regex")

SCOPE_VALUES = ("all", "conversation", "user")
SCOPE_LABELS = {
    "all": "所有对话",
    "conversation": "仅指定会话",
    "user": "仅指定用户",
}

POSITION_ORDER = ("system", "system_start", "user", "user_after", "context_start", "context_end")

POSITION_LABELS = {
    "auto": "跟随全局设置",
    "system": "系统提示词末尾",
    "system_start": "系统提示词开头",
    "user": "当前消息之前",
    "user_after": "当前消息之后",
    "context_start": "对话历史开头",
    "context_end": "对话历史末尾",
}

_POSITION_VALUES = set(POSITION_ORDER)


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


def _split_keys(value) -> list:
    """把关键词输入统一成列表：支持字符串（逗号/分号/换行分隔）和列表"""
    if isinstance(value, str):
        parts = re.split(r"[,，;；\n]", value)
        return [p.strip() for p in parts if p.strip()]
    if isinstance(value, (list, tuple)):
        out = []
        for v in value:
            if v is None:
                continue
            s = str(v).strip()
            if s:
                out.append(s)
        return out
    return []


def _to_int(v, dflt=0, lo=None, hi=None) -> int:
    try:
        n = int(v)
    except Exception:
        n = dflt
    if lo is not None and n < lo:
        n = lo
    if hi is not None and n > hi:
        n = hi
    return n


def estimate_tokens(text) -> int:
    """粗略估算 token 数：CJK 字符按 0.65 计，其余字符按 1/4 计"""
    t = str(text or "")
    cjk = 0
    for ch in t:
        o = ord(ch)
        if (
            0x4E00 <= o <= 0x9FFF
            or 0x3400 <= o <= 0x4DBF
            or 0x3040 <= o <= 0x30FF
            or 0xAC00 <= o <= 0xD7AF
        ):
            cjk += 1
    other = len(t) - cjk
    return int(cjk * 0.65 + other / 4.0 + 0.5)

class WorldBookStore:
    """世界书数据存储：条目 CRUD + 设置 + 导入导出"""

    def __init__(self, data_dir: str):
        self.file = Path(data_dir) / "worldbook.json"
        self.data = {"version": 2, "settings": dict(DEFAULT_SETTINGS), "entries": []}
        self.load()

    # ── 读写 ─────────────────────────────────────────────
    def load(self):
        try:
            if not self.file.exists():
                return
            raw = json.loads(self.file.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            settings = self._coerce_settings(raw.get("settings") or {})
            entries = raw.get("entries")
            if not isinstance(entries, list):
                entries = []
            norm = []
            for e in entries:
                if isinstance(e, dict):
                    norm.append(self._normalize(e, keep_meta=True))
            self.data = {"version": 2, "settings": settings, "entries": norm}
        except Exception:
            # 坏文件保持默认空表，不阻塞插件
            pass

    def save(self):
        self.file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.file.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        tmp.replace(self.file)

    @property
    def entries(self) -> list:
        return self.data["entries"]

    @property
    def settings(self) -> dict:
        return self.data["settings"]

    # ── 条目 CRUD ────────────────────────────────────────
    def get_entry(self, entry_id: str):
        for e in self.entries:
            if e.get("id") == entry_id:
                return e
        return None

    def add_entry(self, patch: dict) -> dict:
        entry = self._normalize(patch or {})
        entry["id"] = _new_id()
        entry["created_at"] = _now()
        entry["updated_at"] = entry["created_at"]
        self.entries.append(entry)
        self.save()
        return entry

    def update_entry(self, entry_id: str, patch: dict):
        e = self.get_entry(entry_id)
        if not e:
            return None
        merged = dict(e)
        merged.update(patch or {})
        normalized = self._normalize(merged, keep_meta=True)
        normalized["id"] = entry_id
        normalized["created_at"] = e.get("created_at") or _now()
        normalized["updated_at"] = _now()
        self.entries[self.entries.index(e)] = normalized
        self.save()
        return normalized

    def delete_entry(self, entry_id: str) -> bool:
        e = self.get_entry(entry_id)
        if not e:
            return False
        self.entries.remove(e)
        self.save()
        return True

    def _normalize(self, patch: dict, keep_meta: bool = False) -> dict:
        match_mode = str(patch.get("match_mode") or "any").lower()
        if match_mode not in MATCH_MODES:
            match_mode = "any"
        pos = str(patch.get("position") or "auto").lower()
        if pos == "system_end":
            pos = "system"
        if pos not in POSITION_LABELS:
            pos = "auto"
        scope = str(patch.get("scope") or "all").lower()
        if scope not in SCOPE_VALUES:
            scope = "all"
        target = str(patch.get("target") or "").strip()[:200]
        if scope == "all":
            target = ""
        entry = {
            "title": str(patch.get("title") or "").strip()[:100],
            "content": str(patch.get("content") or ""),
            "keys": _split_keys(patch.get("keys")),
            "secondary_keys": _split_keys(patch.get("secondary_keys")),
            "selective": bool(patch.get("selective", False)),
            "match_mode": match_mode,
            "case_sensitive": bool(patch.get("case_sensitive", False)),
            "constant": bool(patch.get("constant", False)),
            "priority": _to_int(patch.get("priority", 100), 100),
            "probability": _to_int(patch.get("probability", 100), 100, 0, 100),
            "cooldown": _to_int(patch.get("cooldown", 0), 0, 0, 99),
            "position": pos,
            "scope": scope,
            "target": target,
            "exclude_recursion": bool(patch.get("exclude_recursion", False)),
            "prevent_recursion": bool(patch.get("prevent_recursion", False)),
            "enabled": bool(patch.get("enabled", True)),
        }
        if keep_meta:
            for k in ("id", "created_at", "updated_at", "extra"):
                if k in patch:
                    entry[k] = patch[k]
        return entry
    # ── 设置 ─────────────────────────────────────────────
    def _coerce_settings(self, s: dict) -> dict:
        if not isinstance(s, dict):
            s = {}
        out = dict(DEFAULT_SETTINGS)
        for k, v in s.items():
            if k in DEFAULT_SETTINGS:
                out[k] = v
        out["scan_depth"] = _to_int(out.get("scan_depth"), 10, 0, 200)
        out["max_entries"] = _to_int(out.get("max_entries"), 12, 1, 100)
        out["sticky_rounds"] = _to_int(out.get("sticky_rounds"), 0, 0, 50)
        out["budget_tokens"] = _to_int(out.get("budget_tokens"), 3000, 50, 200000)
        out["recursion_depth"] = _to_int(out.get("recursion_depth"), 2, 0, 5)
        out["capture_limit"] = _to_int(out.get("capture_limit"), 20, 5, 200)
        pos = str(out.get("inject_position") or "system")
        if pos == "system_end":
            pos = "system"
        if pos not in _POSITION_VALUES:
            pos = "system"
        out["inject_position"] = pos
        for k in ("include_ai", "case_sensitive", "budget_enabled", "recursion_enabled", "capture_enabled"):
            out[k] = bool(out.get(k, DEFAULT_SETTINGS[k]))
        out["header"] = str(out.get("header") or "")
        return out

    def update_settings(self, patch: dict) -> dict:
        if not isinstance(patch, dict):
            return self.settings
        for k, v in patch.items():
            if k not in DEFAULT_SETTINGS:
                continue
            default = DEFAULT_SETTINGS[k]
            try:
                if isinstance(default, bool):
                    self.settings[k] = bool(v)
                elif isinstance(default, int):
                    self.settings[k] = int(v)
                else:
                    self.settings[k] = str(v)
            except Exception:
                continue
        self.data["settings"] = self._coerce_settings(self.settings)
        self.save()
        return self.data["settings"]

    # ── 导入导出 ─────────────────────────────────────────
    def export_data(self) -> dict:
        return {
            "format": "astrbot_plugin_worldbook",
            "version": 2,
            "exported_at": _now(),
            "settings": self.settings,
            "entries": self.entries,
        }
    def import_data(self, raw, mode: str = "append") -> dict:
        """导入世界书。

        支持：
        1) 本插件导出格式（format=astrbot_plugin_worldbook）
        2) SillyTavern 世界书（entries 为 dict 或数组）
        mode: append=追加 / replace=替换全部
        """
        if isinstance(raw, list):
            items = raw
            fmt = "auto"
            settings_patch = None
        elif isinstance(raw, dict):
            settings_patch = raw.get("settings") if isinstance(raw.get("settings"), dict) else None
            if raw.get("format") == "astrbot_plugin_worldbook":
                fmt = "native"
                items = raw.get("entries") if isinstance(raw.get("entries"), list) else []
            else:
                entries_raw = raw.get("entries")
                if isinstance(entries_raw, dict):
                    items = list(entries_raw.values())
                    fmt = "st"
                elif isinstance(entries_raw, list):
                    items = entries_raw
                    fmt = "auto"
                else:
                    items = []
                    fmt = "st"
        else:
            raise ValueError("无法识别的内容格式")

        converted = []
        skipped = 0
        for item in items:
            if not isinstance(item, dict):
                skipped += 1
                continue
            try:
                converted.append(self._convert_import(item, fmt))
            except Exception:
                skipped += 1

        if mode == "replace":
            self.data["entries"] = converted
        else:
            self.entries.extend(converted)
        if settings_patch:
            self.update_settings(settings_patch)
        else:
            self.save()
        return {
            "added": len(converted),
            "skipped": skipped,
            "mode": mode,
            "total": len(self.entries),
        }

    def _convert_import(self, item: dict, fmt: str) -> dict:
        is_native = False
        if fmt == "native":
            is_native = True
        elif fmt == "auto":
            # 裸列表/未标记格式：带 keys 字段按本插件处理，带单数 key 按 SillyTavern 处理
            is_native = ("keys" in item) or ("title" in item and "key" not in item)

        if is_native:
            n = self._normalize(item, keep_meta=True)
            if not n.get("id"):
                n["id"] = _new_id()
            n["created_at"] = n.get("created_at") or _now()
            n["updated_at"] = _now()
            n["extra"] = dict(item.get("extra") or {})
            return n

        # SillyTavern 格式转换
        keys = item.get("key")
        if isinstance(keys, str):
            keys = _split_keys(keys)
        if not isinstance(keys, list):
            keys = []
        sec = item.get("keysecondary")
        if not isinstance(sec, list):
            sec = []
        return {
            "title": str(item.get("comment") or item.get("title") or "")[:100],
            "content": str(item.get("content") or ""),
            "keys": [str(k).strip() for k in keys if str(k).strip()],
            "secondary_keys": [str(k).strip() for k in sec if str(k).strip()],
            "selective": bool(item.get("selective", False)),
            "match_mode": "any",
            "case_sensitive": bool(item.get("caseSensitive", False)),
            "constant": bool(item.get("constant", False)),
            "priority": _to_int(item.get("order", 100) or 100, 100),
            "probability": _to_int(item.get("probability"), 100, 0, 100),
            "cooldown": 0,
            "position": "auto",
            "scope": "all",
            "target": "",
            "exclude_recursion": bool(item.get("exclude_recursion", False)),
            "prevent_recursion": bool(item.get("prevent_recursion", False)),
            "enabled": not bool(item.get("disable")),
            "extra": {
                "source": "sillytavern",
                "st_position": item.get("position"),
                "st_depth": item.get("depth"),
                "st_probability": item.get("probability"),
            },
            "id": _new_id(),
            "created_at": _now(),
            "updated_at": _now(),
        }
def _entry_hit(keys, text: str, mode: str, cs: bool) -> bool:
    if not keys:
        return False
    if mode == "regex":
        flags = 0 if cs else re.IGNORECASE
        for k in keys:
            try:
                if re.search(str(k), text, flags):
                    return True
            except re.error:
                continue
        return False
    hay = text if cs else text.lower()

    def _one(k) -> bool:
        k = str(k)
        if not k:
            return False
        kk = k if cs else k.lower()
        return kk in hay

    if mode == "all":
        return all(_one(k) for k in keys)
    return any(_one(k) for k in keys)


def _match_one(e, text, global_cs) -> bool:
    keys = e.get("keys") or []
    if not keys:
        return False
    mode = str(e.get("match_mode") or "any").lower()
    cs = bool(e.get("case_sensitive", False)) or global_cs
    if not _entry_hit(keys, text, mode, cs):
        return False
    sec = e.get("secondary_keys") or []
    if e.get("selective") and sec and not _entry_hit(sec, text, "any", cs):
        return False
    return True


def match_entries(entries, text, settings: dict = None) -> list:
    """基础匹配（无状态）：命中条目按优先级降序（兼容旧调用）"""
    settings = settings or {}
    global_cs = bool(settings.get("case_sensitive", False))
    hits = []
    for e in entries or []:
        if not isinstance(e, dict) or not e.get("enabled", True):
            continue
        if e.get("constant"):
            hits.append(e)
            continue
        if _match_one(e, text, global_cs):
            hits.append(e)
    hits.sort(key=lambda e: -_to_int(e.get("priority"), 100))
    return hits


def render_entry(e: dict) -> str:
    """把单条条目渲染成注入块里的一行"""
    content = str(e.get("content") or "").strip()
    title = str(e.get("title") or "").strip()
    if title:
        return f"◆ {title}：{content}"
    return f"◆ {content}"


def effective_position(e: dict, settings: dict) -> str:
    """条目实际生效的注入位置：条目没指定就跟随全局"""
    pos = str((e or {}).get("position") or "auto").lower()
    if pos not in _POSITION_VALUES:
        pos = str((settings or {}).get("inject_position") or "system")
    if pos not in _POSITION_VALUES:
        pos = "system"
    return pos


def build_block(selected, settings: dict = None) -> str:
    """把选中的条目拼成注入块文本"""
    settings = settings or {}
    header = str(settings.get("header") or "").strip()
    lines = []
    for e in selected or []:
        if not str(e.get("content") or "").strip():
            continue
        lines.append(render_entry(e))
    if not lines:
        return ""
    body = "\n".join(lines)
    return f"{header}\n{body}" if header else body


def select_entries(entries, text: str, settings: dict = None, sess: dict = None, round_no: int = 0, rng=None):
    """一条流水线选出本轮要注入的条目。

    顺序：常驻/命中/续留 -> 冷却与概率过滤 -> 递归扩展 -> 优先级排序 -> 条数上限 -> Token 预算。
    返回 (selected, meta)：
    - selected: 最终注入的条目列表
    - meta: {"items": 明细, "counts": 统计, "tokens": 总估算, "budget": {...}}
    """
    settings = settings or {}
    rng = rng or random
    global_cs = bool(settings.get("case_sensitive", False))
    sticky = _to_int(settings.get("sticky_rounds"), 0, 0, 50)
    st_map = sess.setdefault("entries", {}) if isinstance(sess, dict) else None

    def st_of(eid):
        if st_map is None or not eid:
            return None
        st = st_map.get(eid)
        if st is None:
            st = {}
            st_map[eid] = st
        return st

    counts = {"constant": 0, "hit": 0, "sticky": 0, "recursion": 0,
              "cooldown": 0, "probability": 0, "over_max": 0, "budget": 0}
    skipped = []

    # 1) 基础候选：常驻 + 关键词命中 + 续留
    candidates = []
    for idx, e in enumerate(entries or []):
        if not isinstance(e, dict) or not e.get("enabled", True):
            continue
        if not str(e.get("content") or "").strip():
            continue
        eid = str(e.get("id") or "")
        st = st_of(eid)
        if e.get("constant"):
            counts["constant"] += 1
            candidates.append((e, "constant", idx))
            continue
        if _match_one(e, text, global_cs):
            counts["hit"] += 1
            if st is not None:
                st["last_hit"] = round_no
            candidates.append((e, "hit", idx))
            continue
        if sticky > 0 and st is not None:
            lh = st.get("last_hit")
            if lh is not None and (round_no - _to_int(lh, -9999)) <= sticky:
                counts["sticky"] += 1
                candidates.append((e, "sticky", idx))

    # 2) 冷却 / 概率过滤
    filtered = []
    for e, reason, idx in candidates:
        st = st_of(str(e.get("id") or ""))
        cd = _to_int(e.get("cooldown"), 0, 0, 99)
        if cd > 0 and st is not None:
            li = st.get("last_inject")
            if li is not None and (round_no - _to_int(li, -9999)) <= cd:
                counts["cooldown"] += 1
                skipped.append({"id": e.get("id"), "title": e.get("title"), "reason": "cooldown"})
                continue
        prob = _to_int(e.get("probability"), 100, 0, 100)
        if prob < 100 and rng.random() * 100 >= prob:
            counts["probability"] += 1
            skipped.append({"id": e.get("id"), "title": e.get("title"), "reason": "probability"})
            continue
        filtered.append((e, reason, idx))

    # 3) 递归扩展：被激活条目的内容再扫出别的条目
    max_depth = _to_int(settings.get("recursion_depth"), 2, 0, 5)
    if settings.get("recursion_enabled") and max_depth > 0:
        seen = {str(e.get("id") or "") for e, _, _ in filtered}
        frontier = [e for e, _, _ in filtered if not e.get("prevent_recursion")]
        depth = 0
        while frontier and depth < max_depth:
            depth += 1
            new_frontier = []
            for src in frontier:
                src_text = str(src.get("content") or "")
                if not src_text:
                    continue
                for idx, e in enumerate(entries or []):
                    if not isinstance(e, dict) or not e.get("enabled", True):
                        continue
                    if not str(e.get("content") or "").strip():
                        continue
                    eid = str(e.get("id") or "")
                    if eid in seen or e.get("exclude_recursion") or e.get("constant"):
                        continue
                    if not _match_one(e, src_text, global_cs):
                        continue
                    st = st_of(eid)
                    cd = _to_int(e.get("cooldown"), 0, 0, 99)
                    if cd > 0 and st is not None:
                        li = st.get("last_inject")
                        if li is not None and (round_no - _to_int(li, -9999)) <= cd:
                            seen.add(eid)
                            counts["cooldown"] += 1
                            skipped.append({"id": e.get("id"), "title": e.get("title"), "reason": "cooldown"})
                            continue
                    prob = _to_int(e.get("probability"), 100, 0, 100)
                    if prob < 100 and rng.random() * 100 >= prob:
                        seen.add(eid)
                        counts["probability"] += 1
                        skipped.append({"id": e.get("id"), "title": e.get("title"), "reason": "probability"})
                        continue
                    seen.add(eid)
                    counts["recursion"] += 1
                    filtered.append((e, "recursion", idx))
                    new_frontier.append(e)
            frontier = new_frontier

    # 4) 排序：优先级降序，同优先级按列表顺序
    filtered.sort(key=lambda t: (-_to_int(t[0].get("priority"), 100), t[2]))

    # 5) 条数上限
    max_n = _to_int(settings.get("max_entries"), 12, 1, 100)
    selected = filtered[:max_n]
    for e, _, _ in filtered[max_n:]:
        counts["over_max"] += 1
        skipped.append({"id": e.get("id"), "title": e.get("title"), "reason": "over_max"})

    # 6) Token 预算
    header = str(settings.get("header") or "")
    budget_enabled = bool(settings.get("budget_enabled"))
    budget = _to_int(settings.get("budget_tokens"), 3000, 50, 200000)
    final = []
    used = estimate_tokens(header) if header else 0
    for e, reason, idx in selected:
        line_tokens = estimate_tokens(render_entry(e))
        if budget_enabled and used + line_tokens > budget:
            counts["budget"] += 1
            skipped.append({"id": e.get("id"), "title": e.get("title"), "reason": "budget"})
            continue
        used += line_tokens
        final.append((e, reason, idx))

    # 7) 回写会话状态：本轮注入过的记 last_inject（冷却用）
    for e, _, _ in final:
        st = st_of(str(e.get("id") or ""))
        if st is not None:
            st["last_inject"] = round_no
            st["count"] = _to_int(st.get("count"), 0) + 1

    # 8) 结果明细
    items = []
    for e, reason, _ in final:
        items.append({
            "id": e.get("id"),
            "title": e.get("title"),
            "reason": reason,
            "included": True,
            "priority": _to_int(e.get("priority"), 100),
            "tokens": estimate_tokens(render_entry(e)),
            "position": e.get("position") or "auto",
            "scope": e.get("scope") or "all",
            "target": e.get("target") or "",
        })
    for s in skipped:
        items.append({
            "id": s.get("id"), "title": s.get("title"), "reason": s.get("reason"),
            "included": False, "priority": None, "tokens": 0, "position": "auto",
        })
    meta = {
        "items": items,
        "counts": counts,
        "tokens": sum(i["tokens"] for i in items if i["included"]),
        "budget": {"enabled": budget_enabled, "tokens": budget},
    }
    selected_list = [e for e, _, _ in final]
    return selected_list, meta
