"""astrbot_plugin_worldbook

世界书插件：关键词触发注入 + 常驻注入 + 递归扩展 + Token 预算 + 上下文查看。

- 注入：@filter.on_llm_request 扫描当前消息与最近上下文，按优先级/预算拼块注入
- 位置：系统提示词 / 当前消息 / 对话历史 多个位置可选（条目可单独覆盖）
- 查看：捕获每次喂给模型的完整请求，面板里可翻阅、清空（存本插件数据目录）
- 存储：core/store.py 单文件 JSON；捕获：core/capture.py
"""

import json
import os
import re
import time
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Star, register

try:
    from .core import (
        WorldBookStore,
        CaptureStore,
        build_block,
        select_entries,
        estimate_tokens,
        render_entry,
        effective_position,
        POSITION_LABELS,
        POSITION_ORDER,
        SCOPE_LABELS,
        SCOPE_VALUES,
    )
except ImportError:  # 兼容非包方式加载
    from core import (
        WorldBookStore,
        CaptureStore,
        build_block,
        select_entries,
        estimate_tokens,
        render_entry,
        effective_position,
        POSITION_LABELS,
        POSITION_ORDER,
        SCOPE_LABELS,
        SCOPE_VALUES,
    )

P = "astrbot_plugin_worldbook"
VERSION = "1.2.0"
PAGE_INDEX = Path(__file__).resolve().parent / "pages" / "router" / "index.html"


def _content_to_text(content) -> str:
    """把 OpenAI 消息 content 统一成纯文本，兼容多模态块"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for part in content:
            if isinstance(part, dict):
                if part.get("type") == "text":
                    out.append(str(part.get("text") or ""))
            elif isinstance(part, str):
                out.append(part)
        return " ".join(x for x in out if x)
    return str(content) if content else ""


@register(
    P,
    "夕小柠",
    "世界书：关键词触发注入 + 常驻注入 + Token 预算 + 递归触发 + 生效范围（所有对话/指定会话/指定用户）+ 上下文查看，WUI 管理面板，支持 SillyTavern 导入",
    f"v{VERSION}",
)
class WorldBookPlugin(Star):
    """世界书：把设定按关键词命中/常驻方式注入给模型。"""

    def __init__(self, context, config=None):
        super().__init__(context)
        self._cfg = config or {}
        self._data_dir = self._resolve_data_dir()
        self.store = WorldBookStore(self._data_dir)
        try:
            limit = int(self.store.settings.get("capture_limit") or 20)
        except Exception:
            limit = 20
        self.captures = CaptureStore(self._data_dir, limit)
        self._sessions = {}
        self._bridge_cache = {"mtime": 0.0, "data": {}}
        try:
            self._setup_routes()
        except Exception as e:
            logger.error(f"worldbook WUI 路由注册失败: {e}", exc_info=True)

    async def terminate(self):
        try:
            self.store.save()
        except Exception:
            pass
        try:
            self.captures.save()
        except Exception:
            pass

    # ── 配置与路径 ──────────────────────────────────────
    def _cfg_get(self, key, default=None):
        cfg = self._cfg
        if isinstance(cfg, dict):
            return cfg.get(key, default)
        return getattr(cfg, key, default)

    def _resolve_data_dir(self) -> str:
        try:
            return self.context.get_data_dir()
        except Exception:
            return os.path.join(os.getcwd(), "data", "plugin_data", P)

    @property
    def _enabled(self) -> bool:
        return bool(self._cfg_get("enabled", True))

    @property
    def _debug(self) -> bool:
        return bool(self._cfg_get("debug_log", False))

    # ── 生效范围 ───────────────────────────────────────
    @staticmethod
    def _target_list(raw) -> list:
        return [
            x.strip()
            for x in re.split(r"[,，;；\n]", str(raw or ""))
            if x.strip()
        ]

    def _bridge_mapping(self) -> dict:
        p = Path(self._data_dir).parent / "astrbot_plugin_bridge" / "mappings.json"
        try:
            mtime = p.stat().st_mtime
        except Exception:
            return {}
        if mtime != self._bridge_cache.get("mtime"):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    data = {}
            except Exception:
                data = {}
            self._bridge_cache = {"mtime": mtime, "data": data}
        return self._bridge_cache.get("data") or {}

    def _sender_matches(self, targets: list, umo: str, sender: str, platform: str) -> bool:
        umo = str(umo or "").strip()
        sender = str(sender or "").strip()
        platform = str(platform or "").strip()
        if not sender and umo:
            parts = umo.split(":")
            if len(parts) >= 3 and "Friend" in parts[1]:
                sender = parts[-1]
        keys = set()
        if sender:
            keys.add(sender)
        for p in (platform, umo.split(":", 1)[0] if umo else ""):
            if p and sender:
                keys.add(f"{p}:{sender}")
        if umo:
            keys.add(umo)
        if any(t in keys for t in targets):
            return True
        data = self._bridge_mapping()
        for key in keys:
            rec = data.get(key)
            if not isinstance(rec, dict):
                continue
            for field in ("person", "unified_id"):
                val = str(rec.get(field) or "").strip()
                if val and val in targets:
                    return True
        return False

    def _scope_match(self, entry: dict, umo: str, sender: str, platform: str) -> bool:
        scope = str((entry or {}).get("scope") or "all").lower()
        targets = self._target_list((entry or {}).get("target"))
        if scope == "all":
            return True
        if not targets:
            return False
        if scope == "conversation":
            umo = str(umo or "")
            for t in targets:
                if t == umo:
                    return True
                if t.endswith("*") and umo.startswith(t[:-1]):
                    return True
            return False
        if scope == "user":
            return self._sender_matches(targets, umo, sender, platform)
        return True

    def _filter_for_event(self, event) -> list:
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        try:
            sender = str(event.get_sender_id() or "")
        except Exception:
            sender = ""
        try:
            platform = str(event.get_platform_name() or "")
        except Exception:
            platform = ""
        return [
            e for e in self.store.entries
            if self._scope_match(e, umo, sender, platform)
        ]

    def _filter_for_values(self, umo: str, sender: str, platform: str = "") -> list:
        return [
            e for e in self.store.entries
            if self._scope_match(e, umo, sender, platform)
        ]

    @staticmethod
    def _session_label(session: str) -> str:
        s = str(session or "")
        parts = s.split(":")
        if len(parts) >= 3:
            platform, kind = parts[0], parts[1]
            ident = ":".join(parts[2:])
            names = {
                "aiocqhttp": "QQ", "qq": "QQ",
                "wecom": "微信", "wechat": "微信",
                "bilibili": "B站",
            }
            pname = names.get(platform.lower(), platform)
            if "Friend" in kind:
                kname = "私聊"
            elif "Group" in kind:
                kname = "群聊"
            else:
                kname = kind
            return f"{pname}{kname} · {ident}"
        return s

    async def _session_options(self) -> list:
        out = []
        seen = set()

        def add(session, title=""):
            s = str(session or "").strip()
            if not s or s in seen:
                return
            seen.add(s)
            label = self._session_label(s)
            t = str(title or "").strip()
            if t:
                label += f"（{t[:20]}）"
            out.append({"value": s, "label": label})

        for rec in self.captures.summaries():
            s = str(rec.get("session") or "")
            if s and not s.lower().startswith("webchat:"):
                add(s)
        try:
            convs, _ = await self.context.conversation_manager.get_filtered_conversations(
                page=1, page_size=100, include_history=False
            )
            for c in convs:
                s = str(getattr(c, "user_id", "") or "")
                if len(s.split(":")) < 3 or s.lower().startswith("webchat:"):
                    continue
                add(s, getattr(c, "title", ""))
        except Exception as e:
            logger.debug(f"worldbook 读取会话列表失败: {e}")
        for e in self.store.entries:
            if str(e.get("scope") or "") != "conversation":
                continue
            for t in self._target_list(e.get("target")):
                if "*" not in t:
                    add(t)
        return out[:100]

    # ── 会话轮次状态（冷却/续留用，内存态，重启清零） ──
    def _get_session(self, key: str) -> dict:
        now = time.time()
        sess = self._sessions.get(key)
        if sess is None:
            if len(self._sessions) > 300:
                oldest = sorted(
                    self._sessions.items(), key=lambda kv: kv[1].get("touched", 0)
                )[:80]
                for k, _ in oldest:
                    self._sessions.pop(k, None)
            sess = {"round": 0, "entries": {}, "touched": now}
            self._sessions[key] = sess
        sess["touched"] = now
        return sess

    # ── 注入主逻辑 ─────────────────────────────────────
    @filter.on_llm_request(priority=10)
    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest):
        """LLM 请求前：匹配世界书并注入 + 捕获本次请求"""
        if not self._enabled:
            return
        injected = ""
        try:
            injected = self._inject(event, req)
        except Exception as e:
            logger.error(f"worldbook 注入异常: {e}", exc_info=True)
        try:
            if self.store.settings.get("capture_enabled", True):
                limit = int(self.store.settings.get("capture_limit") or 20)
                if self.captures.limit != limit:
                    self.captures.set_limit(limit)
                self._capture(event, req, injected)
        except Exception as e:
            logger.error(f"worldbook 捕获异常: {e}", exc_info=True)

    def _inject(self, event: AstrMessageEvent, req: ProviderRequest) -> str:
        settings = self.store.settings
        entries = self._filter_for_event(event)
        if not entries:
            return ""
        umo = str(getattr(event, "unified_msg_origin", "") or "default")
        sess = self._get_session(umo)
        sess["round"] = int(sess.get("round") or 0) + 1
        round_no = sess["round"]
        scan_text = self._collect_scan_text(req, settings)
        selected, meta = select_entries(entries, scan_text, settings, sess, round_no)
        if self._debug:
            counts = meta.get("counts") or {}
            used = [str(e.get("title") or e.get("id")) for e in selected]
            logger.info(f"worldbook 第{round_no}轮: 注入 {len(used)} 条 {used} | 统计 {counts}")
        if not selected:
            return ""
        # 按生效位置分组，各组单独拼块
        groups = {}
        for e in selected:
            pos = effective_position(e, settings)
            groups.setdefault(pos, []).append(e)
        injected_texts = []
        for pos in POSITION_ORDER:
            items = groups.get(pos)
            if not items:
                continue
            block = build_block(items, settings)
            if not block:
                continue
            self._apply_block(pos, req, block)
            injected_texts.append(block)
        return "\n\n".join(injected_texts)

    def _apply_block(self, pos: str, req: ProviderRequest, block: str):
        """把注入块放到请求的指定位置（带防重复检查）"""
        fp = block[:60]
        if pos in ("system", "system_start"):
            cur = str(req.system_prompt or "")
            if fp in cur:
                return
            if pos == "system_start":
                req.system_prompt = f"{block}\n\n{cur}" if cur else block
            else:
                req.system_prompt = f"{cur}\n\n{block}" if cur else block
            return
        if pos in ("user", "user_after"):
            cur = str(req.prompt or "")
            if fp in cur:
                return
            if pos == "user":
                req.prompt = f"{block}\n\n{cur}" if cur else block
            else:
                req.prompt = f"{cur}\n\n{block}" if cur else block
            return
        if pos in ("context_start", "context_end"):
            if not isinstance(req.contexts, list):
                req.contexts = []
            for c in req.contexts:
                if isinstance(c, dict) and fp in str(c.get("content") or ""):
                    return
            msg = {"role": "user", "content": block}
            if pos == "context_start":
                req.contexts.insert(0, msg)
            else:
                req.contexts.append(msg)

    def _collect_scan_text(self, req: ProviderRequest, settings: dict) -> str:
        parts = []
        if req.prompt:
            parts.append(str(req.prompt))
        try:
            depth = int(settings.get("scan_depth") or 0)
        except Exception:
            depth = 0
        include_ai = bool(settings.get("include_ai", True))
        contexts = req.contexts if isinstance(req.contexts, list) else []
        if depth > 0 and contexts:
            for ctx in contexts[-depth:]:
                if not isinstance(ctx, dict):
                    continue
                role = str(ctx.get("role") or "")
                if role == "assistant" and not include_ai:
                    continue
                if role not in ("user", "assistant"):
                    continue
                text = _content_to_text(ctx.get("content"))
                if text:
                    parts.append(text)
        return "\n".join(parts)

    # ── 捕获本次请求 ───────────────────────────────────
    def _capture(self, event: AstrMessageEvent, req: ProviderRequest, injected: str):
        contexts = CaptureStore.trim_contexts(getattr(req, "contexts", []) or [])
        system_prompt = CaptureStore.trim_text(getattr(req, "system_prompt", "") or "", 20000)
        prompt = CaptureStore.trim_text(getattr(req, "prompt", "") or "", 8000)
        injected_text = CaptureStore.trim_text(injected or "", 20000)
        tokens = {
            "system": estimate_tokens(system_prompt),
            "injected": estimate_tokens(injected_text),
            "contexts": sum(estimate_tokens(c.get("content") or "") for c in contexts),
            "prompt": estimate_tokens(prompt),
        }
        tokens["total"] = sum(tokens.values())
        rec = {
            "session": str(getattr(event, "unified_msg_origin", "") or ""),
            "model": str(getattr(req, "model", "") or ""),
            "tokens": tokens,
            "system_prompt": system_prompt,
            "prompt": prompt,
            "contexts": contexts,
            "injected": injected_text,
            "sizes": {
                "system": len(system_prompt),
                "contexts": sum(len(c.get("content") or "") for c in contexts),
                "prompt": len(prompt),
            },
        }
        self.captures.add(rec)
    # ── 路由注册 ───────────────────────────────────────
    def _setup_routes(self):
        ctx = self.context
        for route, handler, methods, desc in [
            (f"/{P}/router", self._serve_page, ["GET"], "世界书面板"),
            (f"/{P}/router/api/state", self._api_state, ["GET"], "世界书数据概览"),
            (f"/{P}/router/api/entry/save", self._api_entry_save, ["POST"], "保存条目"),
            (f"/{P}/router/api/entry/delete", self._api_entry_delete, ["POST"], "删除条目"),
            (f"/{P}/router/api/settings", self._api_settings, ["POST"], "更新设置"),
            (f"/{P}/router/api/test", self._api_test, ["POST"], "测试匹配"),
            (f"/{P}/router/api/import", self._api_import, ["POST"], "导入世界书"),
            (f"/{P}/router/api/export", self._api_export, ["GET"], "导出世界书"),
            (f"/{P}/router/api/captures", self._api_captures, ["GET"], "捕获列表"),
            (f"/{P}/router/api/captures/get", self._api_capture_get, ["POST"], "捕获详情"),
            (f"/{P}/router/api/captures/clear", self._api_capture_clear, ["POST"], "清空捕获记录"),
            (f"/{P}/router/api/captures/delete", self._api_capture_delete, ["POST"], "删除捕获记录"),
        ]:
            ctx.register_web_api(route, handler, methods, desc)
        # bridge 短路径别名：老面板拼 /api/plug/{P}/{ep} 时直接命中
        for ep, handler, methods, desc in [
            ("state", self._api_state, ["GET"], "世界书数据(短路径)"),
            ("entry/save", self._api_entry_save, ["POST"], "保存条目(短路径)"),
            ("entry/delete", self._api_entry_delete, ["POST"], "删除条目(短路径)"),
            ("settings", self._api_settings, ["POST"], "更新设置(短路径)"),
            ("test", self._api_test, ["POST"], "测试匹配(短路径)"),
            ("import", self._api_import, ["POST"], "导入(短路径)"),
            ("export", self._api_export, ["GET"], "导出(短路径)"),
            ("captures", self._api_captures, ["GET"], "捕获列表(短路径)"),
            ("captures/get", self._api_capture_get, ["POST"], "捕获详情(短路径)"),
            ("captures/clear", self._api_capture_clear, ["POST"], "清空捕获(短路径)"),
            ("captures/delete", self._api_capture_delete, ["POST"], "删除捕获(短路径)"),
        ]:
            ctx.register_web_api(f"/{P}/{ep}", handler, methods, desc)

    # ── 页面 ───────────────────────────────────────────
    async def _serve_page(self):
        from starlette.responses import Response

        if PAGE_INDEX.exists():
            return Response(
                content=PAGE_INDEX.read_text(encoding="utf-8"),
                media_type="text/html",
                headers={"Cache-Control": "no-store, max-age=0"},
            )
        return Response(content="worldbook page not found", status_code=404)

    # ── API：数据 ──────────────────────────────────────
    async def _api_state(self):
        from quart import jsonify

        entries = []
        for e in self.store.entries:
            x = dict(e)
            x["token_est"] = estimate_tokens(render_entry(e))
            entries.append(x)
        stats = {
            "total": len(entries),
            "enabled": sum(1 for e in entries if e.get("enabled", True)),
            "constant": sum(1 for e in entries if e.get("constant")),
        }
        positions = [{"value": "auto", "label": POSITION_LABELS["auto"], "auto": True}]
        for v in POSITION_ORDER:
            positions.append({"value": v, "label": POSITION_LABELS[v], "auto": False})
        scopes = [
            {"value": v, "label": SCOPE_LABELS[v]}
            for v in SCOPE_VALUES
        ]
        sessions = await self._session_options()
        return jsonify(
            {
                "code": 0,
                "msg": "ok",
                "data": {
                    "entries": entries,
                    "settings": self.store.settings,
                    "stats": stats,
                    "plugin_enabled": self._enabled,
                    "version": VERSION,
                    "capture_count": len(self.captures.items),
                    "positions": positions,
                    "scopes": scopes,
                    "sessions": sessions,
                },
            }
        )

    # ── API：条目 ──────────────────────────────────────
    async def _api_entry_save(self):
        from quart import jsonify, request

        data = await request.get_json(silent=True) or {}
        patch = data.get("entry") if isinstance(data.get("entry"), dict) else data
        entry_id = str(data.get("id") or patch.get("id") or "")
        if entry_id and self.store.get_entry(entry_id) is not None:
            saved = self.store.update_entry(entry_id, patch)
        else:
            saved = self.store.add_entry(patch)
        return jsonify({"code": 0, "msg": "ok", "data": saved})

    async def _api_entry_delete(self):
        from quart import jsonify, request

        data = await request.get_json(silent=True) or {}
        entry_id = str(data.get("id") or "")
        ok = self.store.delete_entry(entry_id) if entry_id else False
        if not ok:
            return jsonify({"status": "error", "message": "条目不存在"}), 400
        return jsonify({"code": 0, "msg": "ok", "data": {"deleted": True}})

    # ── API：设置 ──────────────────────────────────────
    async def _api_settings(self):
        from quart import jsonify, request

        data = await request.get_json(silent=True) or {}
        patch = data.get("settings") if isinstance(data.get("settings"), dict) else data
        settings = self.store.update_settings(patch)
        try:
            self.captures.set_limit(int(settings.get("capture_limit") or 20))
        except Exception:
            pass
        return jsonify({"code": 0, "msg": "ok", "data": settings})
    # ── API：测试 ──────────────────────────────────────
    async def _api_test(self):
        from quart import jsonify, request

        data = await request.get_json(silent=True) or {}
        text = str(data.get("text") or "")
        session = str(data.get("session") or "")
        sender = str(data.get("sender") or "")
        platform = str(data.get("platform") or "")
        settings = self.store.settings
        entries = self._filter_for_values(session, sender, platform)
        selected, meta = select_entries(entries, text, settings, None, 0)
        groups = {}
        for e in selected:
            pos = effective_position(e, settings)
            groups.setdefault(pos, []).append(e)
        blocks = []
        for pos in POSITION_ORDER:
            items = groups.get(pos)
            if not items:
                continue
            block = build_block(items, settings)
            if not block:
                continue
            blocks.append(
                {
                    "position": pos,
                    "label": POSITION_LABELS.get(pos, pos),
                    "count": len(items),
                    "block": block,
                    "tokens": estimate_tokens(block),
                }
            )
        return jsonify(
            {
                "code": 0,
                "msg": "ok",
                "data": {
                    "items": meta.get("items") or [],
                    "counts": meta.get("counts") or {},
                    "blocks": blocks,
                    "block": "\n\n".join(b["block"] for b in blocks),
                    "tokens": sum(b["tokens"] for b in blocks),
                    "budget": meta.get("budget") or {},
                },
            }
        )

    # ── API：上下文捕获 ────────────────────────────────
    async def _api_captures(self):
        from quart import jsonify

        return jsonify(
            {
                "code": 0,
                "msg": "ok",
                "data": {
                    "items": self.captures.summaries(),
                    "limit": self.captures.limit,
                    "enabled": bool(self.store.settings.get("capture_enabled", True)),
                },
            }
        )

    async def _api_capture_get(self):
        from quart import jsonify, request

        data = await request.get_json(silent=True) or {}
        cid = str(data.get("id") or "")
        rec = self.captures.get(cid) if cid else None
        if not rec:
            return jsonify({"status": "error", "message": "记录不存在"}), 404
        return jsonify({"code": 0, "msg": "ok", "data": rec})

    async def _api_capture_clear(self):
        from quart import jsonify

        n = self.captures.clear()
        return jsonify({"code": 0, "msg": "ok", "data": {"cleared": n}})

    async def _api_capture_delete(self):
        from quart import jsonify, request

        data = await request.get_json(silent=True) or {}
        ok = self.captures.delete(str(data.get("id") or ""))
        if not ok:
            return jsonify({"status": "error", "message": "记录不存在"}), 404
        return jsonify({"code": 0, "msg": "ok", "data": {"deleted": True}})

    # ── API：导入导出 ──────────────────────────────────
    async def _api_import(self):
        from quart import jsonify, request

        data = await request.get_json(silent=True) or {}
        raw = data.get("data") if "data" in data else data.get("payload")
        mode = str(data.get("mode") or "append")
        if mode not in ("append", "replace"):
            mode = "append"
        try:
            result = self.store.import_data(raw, mode)
        except Exception as e:
            return jsonify({"status": "error", "message": f"导入失败: {e}"}), 400
        return jsonify({"code": 0, "msg": "ok", "data": result})

    async def _api_export(self):
        from quart import jsonify

        return jsonify({"code": 0, "msg": "ok", "data": self.store.export_data()})
