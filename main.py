"""
百度网盘直链下载助手 v8.7.0
内置转存（BDUSS Cookie）+ refresh_token 刷新 + filemetas API 获取直链
支持多文件时用户选择要提取直链的文件，以及直链站一次性验证码生成与查询

v8.7.0: 合并「百度直链站验证码助手」（astrbot_plugin_webdl）全部功能：
/bdl [数量] [备注]、/bdl查询 及「生成验证码」触发词，会话白名单统一跟随 allow_sessions，
且 web_base_url / web_api_key / web_site_url 均支持热更新。
v8.6.1: 配置支持热更新（面板保存新 Cookie 立即生效，无需重载插件）；
分享页解析兼容百度改版后的内联 JSON 数据形态。
"""

from __future__ import annotations

import asyncio
import copy
import os
import time
import json
import re
import random

import aiohttp
import urllib.parse
from curl_cffi import requests as cffi_requests

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import filter
from astrbot.api.star import Context, Star
from astrbot.core.platform.astr_message_event import AstrMessageEvent


def _parse(text: str) -> dict:
    r = {"surl": "", "pwd": ""}
    for is_short_path, p in [
        (True, r"pan\.baidu\.com/s/([a-zA-Z0-9_-]+)"),
        (False, r"surl=([a-zA-Z0-9_-]+)"),
    ]:
        m = re.search(p, text)
        if m:
            s = m.group(1)
            # 百度短链前缀：传统为 1（/s/1xxx），新版/订阅分享出现 5（/s/5xxx，23 位）
            # /share/verify 与 /s/1{surl} 均要求使用去掉该前缀后的真实 surl
            if len(s) > 1 and (
                s[0] == "1"
                or (is_short_path and len(s) == 23 and s[0].isdigit())
            ):
                s = s[1:]
            r["surl"] = s
            break
    for p in [
        r"提取码[：:\s]*([a-zA-Z0-9]{4})",
        r"密码[：:\s]*([a-zA-Z0-9]{4})",
        r"pwd[=：:\s]*([a-zA-Z0-9]{4})",
        # 兜底：仅接受前文有明确分隔且含字母的 4 位组合，避免把"2024"这类年份当提取码
        r"[:\s](?=[a-zA-Z0-9]{4}$)(?=[a-zA-Z0-9]*[a-zA-Z])([a-zA-Z0-9]{4})\s*$",
    ]:
        m = re.search(p, text, re.IGNORECASE)
        if m:
            r["pwd"] = m.group(1)
            break
    return r


# 需要支持热更新的配置项（面板保存/手动改配置文件后，下一次流程即生效）
_LIVE_CONFIG_KEYS = (
    "allow_sessions",
    "save_dir",
    "openlist_url",
    "openlist_user",
    "openlist_pass",
    "openlist_pan_path",
    "show_curl_command",
    "file_retention_hours",
    "enable_file_selection",
    "folder_browse_threshold",
    "baidu_cookies",
    "push_mode",
    "push_whitelist",
    "motrix_rpc_url",
    "motrix_rpc_token",
    "motrix_download_dir",
    "web_base_url",
    "web_api_key",
    "web_site_url",
)


class BaiduCurlPlugin(Star):
    _RE = re.compile(r"https?://pan\.baidu\.com/s/[a-zA-Z0-9_-]+")
    _RE_OTP_TRIGGER = re.compile(r"生成验证码")
    _OTP_TIMEOUT_SECONDS = 10
    _OTP_MAX_CODES = 10
    _OTP_MAX_LIST = 10
    _SELECTION_TIMEOUT = 120  # 文件选择超时时间（秒）
    _PUSH_TIMEOUT = 60  # 推送确认超时时间（秒）
    # 推送下载器时携带的 User-Agent（与插件生成的 cURL 命令一致，百度网盘会员不限速关键）
    _PUSH_UA = "pan.baidu.com"

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        cfg = dict(config or {})
        self.allow_sessions: list = cfg.get("allow_sessions", [])
        # 转存目录
        self.save_dir: str = cfg.get("save_dir", "/来自Bot")
        # OpenList (用于获取 refresh_token 等凭证)
        self.openlist_url: str = cfg.get("openlist_url", "").rstrip("/")
        self.openlist_user: str = cfg.get("openlist_user", "")
        self.openlist_pass: str = cfg.get("openlist_pass", "")
        self.openlist_pan_path: str = cfg.get("openlist_pan_path", "/百度")
        # 显示设置
        self.show_curl_command: bool = cfg.get("show_curl_command", True)
        # 文件清理
        self.file_retention_hours: int = int(cfg.get("file_retention_hours", 0) or 0)
        # 多文件选择
        self.enable_file_selection: bool = cfg.get("enable_file_selection", True)
        # 展平选择→目录浏览的切换阈值：分享文件数超过该值时按文件夹浏览选择
        # 0 = 关闭目录浏览（任何文件数都用平铺选择）
        try:
            _thr = int(cfg.get("folder_browse_threshold", 0) or 0)
        except (TypeError, ValueError):
            _thr = 0
        self.folder_browse_threshold: int = max(0, _thr)
        # 百度网盘 Cookie
        self.baidu_cookies: str = cfg.get("baidu_cookies", "")
        # ---- 下载器推送 ----
        # 推送模式: link_only=只提取直链 / push_only=提取后直接推送 / link_and_push=显示直链后询问是否推送
        self.push_mode: str = cfg.get("push_mode", "link_only")
        # 推送白名单（独立于 allow_sessions，仅白名单内会话可触发推送）
        self.push_whitelist: list = cfg.get("push_whitelist", [])
        # Motrix（aria2 RPC）
        self.motrix_rpc_url: str = cfg.get("motrix_rpc_url", "").strip()
        self.motrix_rpc_token: str = cfg.get("motrix_rpc_token", "")
        self.motrix_download_dir: str = cfg.get("motrix_download_dir", "")
        # ---- 直链站一次性验证码（合并自 astrbot_plugin_webdl）----
        self.web_base_url: str = str(cfg.get("web_base_url", "") or "").strip().rstrip("/")
        self.web_api_key: str = str(cfg.get("web_api_key", "") or "").strip()
        self.web_site_url: str = (
            str(cfg.get("web_site_url", "") or "").strip().rstrip("/") or self.web_base_url
        )

        # ---- 配置热更新（v8.6.1）----
        # 上面 self.xxx 各属性只是初始化快照（兼容旧引用），运行时一律通过
        # _cfg()/各 _get_xxx() 实时读取，保证面板保存新 Cookie 后下一条消息即生效。
        # AstrBotConfig 是 dict 子类：保存配置时会原地 update 同一对象，持有原引用即可读到新值；
        # 若配置对象被整体替换/用户直接编辑配置文件，则按 mtime 兜底重读磁盘配置文件。
        self._config_ref = config if isinstance(config, dict) else {}
        self._config_snapshot: dict = {k: copy.deepcopy(cfg.get(k)) for k in _LIVE_CONFIG_KEYS}
        self._config_file_path = self._resolve_config_file_path(config)
        self._disk_cfg_cache: dict | None = None
        self._disk_cfg_sig = None
        # 缓存
        self._access_token: str = ""
        self._token_expire: float = 0  # token 过期时间戳
        # 待选择的文件状态: session_id -> {share_files, surl, pwd, uk, share_id, bdstoken, timestamp}
        self._pending_selections: dict = {}
        self._selection_lock = asyncio.Lock()
        # 待推送确认的状态: session_id -> {dlinks, timestamp}
        self._pending_pushes: dict = {}
        self._push_lock = asyncio.Lock()

    # ==================== 配置热更新（v8.6.1） ====================

    @staticmethod
    def _resolve_config_file_path(config) -> str | None:
        """定位磁盘配置文件（用于配置对象不更新时的兜底重读）。找不到返回 None。"""
        # 1) AstrBotConfig 自带 config_path（最可靠）
        try:
            p = getattr(config, "config_path", None)
            if p:
                return str(p)
        except Exception:
            pass
        # 2) AstrBot 数据目录 + 固定文件名
        try:
            from astrbot.core.utils.astrbot_path import get_astrbot_data_path

            data_path = get_astrbot_data_path()
            if data_path:
                p = os.path.join(
                    data_path, "config", "astrbot_plugin_baidu_curl_config.json"
                )
                if os.path.isfile(p):
                    return p
        except Exception:
            pass
        # 3) 从插件文件位置反推：<data>/plugins/<name>/main.py → <data>/config/<name>_config.json
        try:
            plugin_dir = os.path.dirname(os.path.abspath(__file__))
            name = os.path.basename(plugin_dir)
            p = os.path.join(
                os.path.dirname(os.path.dirname(plugin_dir)),
                "config",
                f"{name}_config.json",
            )
            if os.path.isfile(p):
                return p
        except Exception:
            pass
        return None

    def _read_disk_config(self) -> dict | None:
        """按 mtime+size 缓存读取磁盘配置文件（utf-8-sig，兼容 BOM）。

        任何异常都不抛出：读取失败时沿用上次缓存（可能为 None）。
        """
        path = getattr(self, "_config_file_path", None)
        if not path:
            return None
        try:
            st = os.stat(path)
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            return self._disk_cfg_cache
        if self._disk_cfg_sig == sig and self._disk_cfg_cache is not None:
            return self._disk_cfg_cache
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
        except Exception:
            return self._disk_cfg_cache
        if isinstance(data, dict):
            self._disk_cfg_cache = data
            self._disk_cfg_sig = sig
            return data
        return self._disk_cfg_cache

    def _cfg(self, key: str, default=None):
        """实时读取配置项（修复：面板保存新 Cookie 后无需重载插件即生效）。

        读取顺序：
        1. 内存配置对象：AstrBot 保存配置时会原地更新同一个 AstrBotConfig 对象，
           与快照不同即视为最新值（并滚动更新快照）；
        2. 磁盘配置文件：按 mtime 兜底重读（兼容配置对象被整体替换、
           或用户直接编辑配置文件的场景）；
        3. 初始化快照 / default：都不可用时兜底，行为与旧版一致。

        任何异常静默降级，绝不抛出；日志不打印任何配置值（含 Cookie）。
        """
        ref = getattr(self, "_config_ref", None)
        if isinstance(ref, dict) and key in ref:
            try:
                cur = ref.get(key)
                if cur != self._config_snapshot.get(key):
                    self._config_snapshot[key] = copy.deepcopy(cur)
                    return cur
            except Exception:
                pass
        disk = self._read_disk_config()
        if isinstance(disk, dict) and key in disk:
            try:
                return disk.get(key)
            except Exception:
                pass
        snap = getattr(self, "_config_snapshot", None)
        if isinstance(snap, dict) and key in snap:
            return snap.get(key)
        return default

    def _get_allow_sessions(self) -> list:
        v = self._cfg("allow_sessions", [])
        return v if isinstance(v, list) else []

    def _get_save_dir(self) -> str:
        return self._cfg("save_dir", "/来自Bot")

    def _get_openlist_url(self) -> str:
        return (self._cfg("openlist_url", "") or "").rstrip("/")

    def _get_openlist_user(self) -> str:
        return self._cfg("openlist_user", "") or ""

    def _get_openlist_pass(self) -> str:
        return self._cfg("openlist_pass", "") or ""

    def _get_openlist_pan_path(self) -> str:
        return self._cfg("openlist_pan_path", "/百度")

    def _get_show_curl_command(self):
        return self._cfg("show_curl_command", True)

    def _get_file_retention_hours(self) -> int:
        try:
            return int(self._cfg("file_retention_hours", 0) or 0)
        except (TypeError, ValueError):
            return 0

    def _get_enable_file_selection(self):
        return self._cfg("enable_file_selection", True)

    def _get_folder_browse_threshold(self) -> int:
        try:
            v = int(self._cfg("folder_browse_threshold", 0) or 0)
        except (TypeError, ValueError):
            return 0
        return max(0, v)

    def _get_push_mode(self) -> str:
        return self._cfg("push_mode", "link_only")

    def _get_push_whitelist(self) -> list:
        v = self._cfg("push_whitelist", [])
        return v if isinstance(v, list) else []

    def _get_baidu_cookies(self) -> str:
        return self._cfg("baidu_cookies", "") or ""

    def _get_motrix_rpc_url(self) -> str:
        return (self._cfg("motrix_rpc_url", "") or "").strip()

    def _get_motrix_rpc_token(self) -> str:
        return self._cfg("motrix_rpc_token", "") or ""

    def _get_motrix_download_dir(self) -> str:
        return self._cfg("motrix_download_dir", "") or ""

    def _get_web_base_url(self) -> str:
        return str(self._cfg("web_base_url", "") or "").strip().rstrip("/")

    def _get_web_api_key(self) -> str:
        return str(self._cfg("web_api_key", "") or "").strip()

    def _get_web_site_url(self) -> str:
        url = str(self._cfg("web_site_url", "") or "").strip().rstrip("/")
        return url or self._get_web_base_url()

    def _check_allow_session(self, event: AstrMessageEvent) -> tuple[bool, str | None]:
        """检查会话是否在 allow_sessions 白名单内。

        返回 (是否放行, 阻止时的提示文案或 None)。
        白名单为空时阻止并提示；非空且不在列表内时静默阻止。
        """
        allow_sessions = self._get_allow_sessions()
        if allow_sessions:
            if event.session_id in allow_sessions:
                return True, None
            return False, None
        return False, (
            "⚠️ 插件未配置允许的会话，已自动阻止。\n"
            "请在 设置 → allow_sessions 中添加允许的 session_id。\n"
            "⚠️ 严禁在所有会话下开放此插件，否则可能导致百度凭据泄露！"
        )

    async def terminate(self):
        pass


    async def _get_pending_state(self, sid: str):
        """原子读取 sid 的待选择状态（不删除）"""
        async with self._selection_lock:
            return self._pending_selections.get(sid)

    async def _remove_pending_state(self, sid: str):
        """原子删除 sid 的待选择状态"""
        async with self._selection_lock:
            self._pending_selections.pop(sid, None)

    async def _set_pending_state(self, sid: str, state: dict):
        """原子设置 sid 的待选择状态"""
        async with self._selection_lock:
            self._pending_selections[sid] = state

    async def _get_pending_push(self, sid: str):
        """原子读取 sid 的待推送确认状态（不删除）"""
        async with self._push_lock:
            return self._pending_pushes.get(sid)

    async def _remove_pending_push(self, sid: str):
        """原子删除 sid 的待推送确认状态"""
        async with self._push_lock:
            self._pending_pushes.pop(sid, None)

    async def _set_pending_push(self, sid: str, state: dict):
        """原子设置 sid 的待推送确认状态"""
        async with self._push_lock:
            self._pending_pushes[sid] = state


    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_message(self, event: AstrMessageEvent):
        text = event.message_str
        sid = event.session_id

        # ---- 检查是否有待处理的文件选择 ----
        state = await self._get_pending_state(sid)
        if state:
            # 超时：静默清理（不发提示）；本条消息按无选择状态继续判断
            if time.time() - state["timestamp"] > self._SELECTION_TIMEOUT:
                await self._remove_pending_state(sid)
                state = None
            else:
                selection_text = text.strip()
                # 目录浏览模式：处理导航/选择/确认
                if state.get("mode") == "browse":
                    async for msg in self._handle_browse(event, selection_text, state):
                        if msg is not None:
                            yield msg
                    # browse 未处理的消息（普通聊天）静默放行
                    return

                # 如果是选择消息（数字/范围 1-4/一到四/all/全部 等），交给选择处理
                if self._looks_like_selection(selection_text):
                    async for msg in self._handle_selection(event, selection_text):
                        yield msg
                    return

                # 如果是新的分享链接，取消上次选择，继续处理新链接
                if self._RE.search(text):
                    await self._remove_pending_state(sid)
                    yield event.plain_result("ℹ️ 已取消上次的文件选择，开始处理新链接...")
                    # 继续往下处理新链接（不 return）
                else:
                    # 非选择消息：静默放行（不劫持会话，其他插件可正常处理），等待状态保持
                    return

        # ---- 检查是否有待推送确认（link_and_push 模式）----
        pstate = await self._get_pending_push(sid)
        if pstate:
            # 超时：静默清理（不发提示），后续新链接正常处理
            if time.time() - pstate["timestamp"] > self._PUSH_TIMEOUT:
                await self._remove_pending_push(sid)
            # 只认 y/n；新分享链接取消上次确认继续处理；其他消息静默放行
            elif self._RE.search(text):
                await self._remove_pending_push(sid)
                yield event.plain_result("ℹ️ 已取消上次的推送确认，开始处理新链接...")
                # 继续往下处理新链接（不 return）
            else:
                ans = text.strip().lower()
                if ans == "y":
                    await self._remove_pending_push(sid)
                    async for msg in self._do_push(event, pstate["dlinks"]):
                        yield msg
                    return
                if ans == "n":
                    await self._remove_pending_push(sid)
                    yield event.plain_result("⏭️ 已跳过推送，请自行复制直链下载")
                    return
                # 其他消息：静默放行（不劫持会话，其他插件可正常处理）
                return

        # 如果是影视转存命令，跳过（由 media_save 插件处理）
        stripped = text.strip()
        if re.match(
            r"^(电影|电视剧|动漫|综艺|纪录片|movie|tv|anime|动画|转存)", stripped
        ):
            return
        # /bdl 与 /bdl查询 由 command 过滤器处理，避免重复响应或误触发链接解析
        first_token = stripped.split(None, 1)[0].lower() if stripped else ""
        if first_token in ("/bdl", "/bdl查询"):
            return
        # 消息包含「生成验证码」时触发直链站一次性验证码生成
        if self._RE_OTP_TRIGGER.search(stripped):
            if first_token.lstrip("/") in ("bdl", "bdl查询"):
                return
            async for msg in self._handle_otp_generate(event, stripped):
                yield msg
            return
        if not self._RE.search(text):
            return
        allowed, warn = self._check_allow_session(event)
        if not allowed:
            if warn:
                yield event.plain_result(warn)
            return
        if not self._get_baidu_cookies():
            yield event.plain_result(
                "⚠️ 未配置百度网盘 Cookie\n"
                "请在设置中填入 baidu_cookies（完整 Cookie 字符串）"
            )
            return

        parsed = _parse(text)
        if not parsed["surl"]:
            yield event.plain_result("❌ 无法解析链接")
            return

        surl, pwd = parsed["surl"], parsed["pwd"]
        yield event.plain_result("🔍 surl=" + surl + (" 提取码=" + pwd if pwd else ""))

        async for msg in self._run(event, surl, pwd):
            yield msg

    async def _run(self, ev: AstrMessageEvent, surl: str, pwd: str):
        # 1. 列出分享文件（不转存）
        yield ev.plain_result("📋 获取分享文件列表...")
        lr = await self._list_share_files(surl, pwd)
        if not lr.get("success"):
            yield ev.plain_result("❌ " + lr.get("error", "未知"))
            return

        share_files = lr["files"]  # [{name, fs_id, path}]（展平）
        tree = lr.get("tree") or share_files  # 顶层结构（文件夹不展平），旧缓存无 tree 时退化为展平

        # 2. 多文件选择
        if self._get_enable_file_selection() and len(share_files) > 1:
            base_state = {
                "surl": surl,
                "pwd": pwd,
                "uk": lr.get("uk"),
                "share_id": lr.get("share_id"),
                "bdstoken": lr.get("bdstoken", ""),
                "share_url": lr.get("share_url", ""),
                "timestamp": time.time(),
            }

            # 阈值 0 = 关闭目录浏览，任何文件数都走平铺选择
            folder_browse_threshold = self._get_folder_browse_threshold()
            if folder_browse_threshold <= 0 or len(share_files) <= folder_browse_threshold:
                # 少量文件：维持旧的平铺选择策略
                lines = []
                for i, f in enumerate(share_files, 1):
                    size_str = self._format_size(f.get("size", 0))
                    if size_str:
                        lines.append(f"{i}. {f['name']}（{size_str}）")
                    else:
                        lines.append(f"{i}. {f['name']}")

                await self._set_pending_state(ev.session_id, {
                    **base_state,
                    "share_files": share_files,
                })

                yield ev.plain_result(
                    f"📂 共 {len(share_files)} 个文件，请选择要转存并提取直链的文件：\n\n"
                    + "\n".join(lines)
                    + "\n\n💡 回复数字选择（多个用空格/逗号分隔，如 1 3）\n"
                    + "💡 支持范围：1-4、7-9（中间隔着的也行），也可写 1到4、一到四\n"
                    + "💡 回复 0 或 all 选择全部\n"
                    + f"⏱️ {self._SELECTION_TIMEOUT}秒内有效"
                )
                return  # 等待用户选择

            # 大量文件：目录浏览模式（文件夹不展平，逐级进入，返回上级）
            await self._set_pending_state(ev.session_id, {
                **base_state,
                "mode": "browse",
                "tree": tree,
                "cwd": [],        # 当前所在层级路径（顶层文件夹 index 链）
                "selected": [],   # 已选集合 [{name, fs_id, isdir, path}]
                "share_files": share_files,  # 展平列表（all 快捷键用）
            })
            yield ev.plain_result(self._render_browse_view(tree, [], [], len(share_files)))
            return  # 等待用户浏览

        # 单文件或未启用选择：直接转存全部
        selected_indices = list(range(len(share_files)))
        share_info = {
            "files": share_files,
            "uk": lr.get("uk"),
            "share_id": lr.get("share_id"),
            "bdstoken": lr.get("bdstoken", ""),
            "share_url": lr.get("share_url", ""),
        }
        async for msg in self._do_transfer_and_dlinks(ev, surl, pwd, share_files, selected_indices, share_info):
            yield msg

    _CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
                  "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}

    @classmethod
    def _cn_to_int(cls, s: str):
        """中文数字转整数（支持 零〇一二两三...九 + 十/百），非法返回 None。

        覆盖文件选择场景的常见写法：一、二/两、十、十一、二十、二十三...
        """
        s = s.strip()
        if not s or len(s) > 4:
            return None
        if all(ch in "0123456789" for ch in s):
            return int(s) if len(s) <= 3 else None
        total, num = 0, 0
        for ch in s:
            if ch in cls._CN_DIGITS:
                num = cls._CN_DIGITS[ch]
            elif ch == "十":
                total += (num or 1) * 10
                num = 0
            elif ch == "百":
                num = (num or 1) * 100
                total += num
                num = 0
            else:
                return None
        # 纯"X十"结尾（如 二十）个位为 0，total 已含；混合"二十三"由 total+num 得出
        if num and total >= 100:
            # 百位后再出现个位数字且无十位衔接（如 一百二十三 走不到这里；一百三 走到这里）
            total += num
            num = 0
        return total + num if total else (num or None)

    @classmethod
    def _looks_like_selection(cls, text: str) -> bool:
        """判断等待选择状态下的消息是否像"文件选择"（宽松匹配，防止 1-4/一到四 这类被漏掉）"""
        t = text.strip().lower()
        if t in ("0", "all", "全部", "所有"):
            return True
        if not t:
            return False
        # "1 到 4" 中间的空格先合并，否则 "到" 单独成段会被判非选择
        t = re.sub(
            r"([0-9]+|[零〇一二两三四五六七八九十百]+)\s*([-~～—至到])\s*([0-9]+|[零〇一二两三四五六七八九十百]+)",
            r"\1\2\3",
            t,
        )
        # 消息只由数字/范围/分隔符/中文数字组成才认（避免把普通聊天当选择）
        for seg in re.split(r"[,，、\s]+", t):
            if not seg:
                continue
            if re.match(r"^[0-9]+([-~～—至到][0-9]+)?$", seg):
                continue
            if re.match(r"^[零〇一二两三四五六七八九十百]+([-~～—至到][零〇一二两三四五六七八九十百]+)?$", seg):
                continue
            return False
        return True

    @classmethod
    def _parse_selection(cls, text: str, total: int):
        """解析文件选择文本，返回选中索引列表（0-based）或 None（无法解析）。

        支持格式（可混合、逗号/空格/顿号分隔）：
          1 3        / 1,3
          0 / all / 全部 / 所有
          1-4 7-9    / 1到4 7到9 / 1至4（多段范围，含端点）
          一到四     / 一至三（中文数字）
          1-4 7      （范围与单数混写）
        越界数字忽略；全部越界或无有效内容返回 None。
        """
        t = text.strip().lower()
        if t in ("0", "all", "全部", "所有"):
            return list(range(total))

        # "A 到 B" 中间的分隔符先合并（1 到 4 → 1到4）
        t = re.sub(
            r"([0-9]+|[零〇一二两三四五六七八九十百]+)\s*([-~～—至到])\s*([0-9]+|[零〇一二两三四五六七八九十百]+)",
            r"\1\2\3",
            t,
        )
        items = re.split(r"[,，、\s]+", t)
        indices = []
        for seg in items:
            if not seg:
                continue
            # 范围段：A-B / A到B / A至B（A、B 均可为阿拉伯或中文数字）
            m = re.match(r"^([0-9]+|[零〇一二两三四五六七八九十百]+)[-~～—至到]([0-9]+|[零〇一二两三四五六七八九十百]+)$", seg)
            if m:
                a = cls._cn_to_int(m.group(1))
                b = cls._cn_to_int(m.group(2))
                if a is None or b is None:
                    continue
                if a > b:
                    a, b = b, a
                for i in range(a, b + 1):
                    if 1 <= i <= total:
                        indices.append(i - 1)
                continue
            # 单个数：阿拉伯或中文
            n = cls._cn_to_int(seg)
            if n is not None and 1 <= n <= total:
                indices.append(n - 1)
        return sorted(set(indices)) if indices else None

    # ---- 目录浏览模式（大分享按文件夹选择）----

    def _browse_items_at(self, tree: list, cwd: list) -> list:
        """按 cwd（顶层/子层文件夹 index 链）取当前层级的条目列表"""
        items = tree
        for idx in cwd:
            if not items or idx < 0 or idx >= len(items):
                return []
            node = items[idx]
            if not node.get("isdir"):
                return []
            items = node.get("files") or []
        return items

    def _browse_crumbs(self, tree: list, cwd: list) -> str:
        """浏览路径面包屑：按 cwd 逐层取文件夹名，如 "根目录 / 文件夹A / 子B\""""
        names = []
        items = tree
        for idx in cwd:
            if not items or idx < 0 or idx >= len(items):
                break
            node = items[idx]
            names.append(node.get("name", "?"))
            items = node.get("files") or []
        if not names:
            return "根目录"
        return "根目录 / " + " / ".join(names)

    def _render_browse_view(self, tree: list, cwd: list, selected: list, total_files: int) -> str:
        """渲染当前浏览层：条目列表（文件夹带文件数）+ 已选清单 + 操作提示"""
        items = self._browse_items_at(tree, cwd)
        lines = []
        for i, it in enumerate(items, 1):
            if it.get("isdir"):
                cnt = it.get("file_count")
                if cnt is None:
                    cnt = len(it.get("files") or [])
                lines.append(f"{i}. 📁 {it['name']}（{cnt} 个文件）")
            else:
                size_str = self._format_size(it.get("size", 0))
                suffix = f"（{size_str}）" if size_str else ""
                lines.append(f"{i}. 📄 {it['name']}{suffix}")

        view = f"📂 {self._browse_crumbs(tree, cwd)}（分享共 {total_files} 个文件）\n\n"
        view += "\n".join(lines) if lines else "（空目录）"
        view += "\n\n💡 回复数字：选中/取消该项；数字加 / 或 d：进入文件夹（如 3/）\n"
        view += "💡 1-4 7-9 范围混选；回复 0 或 all 选中本层全部；再发一次可取消\n"
        if cwd:
            view += "💡 回复 b 或 返回：上一级；回复 r 或 根目录：直接回根目录\n"
        view += "💡 回复 取消 或 清空：清空全部已选项\n"
        view += "💡 选好后回复 ok 或 完成：开始转存\n"
        view += f"⏱️ {self._SELECTION_TIMEOUT}秒内有效"

        if selected:
            sel_lines = []
            for s in selected:
                tag = "📁" if s.get("isdir") else "📄"
                sel_lines.append(f"  {tag} {s['name']}")
            view += "\n\n✅ 已选 " + str(len(selected)) + " 项：\n" + "\n".join(sel_lines)
        return view

    def _selected_key(self, it: dict):
        return (it.get("isdir", 0), it.get("name"))

    async def _handle_browse(self, ev: AstrMessageEvent, text: str, state: dict):
        """目录浏览模式的交互处理：导航/选择/确认；未识别的消息不产出（上层静默放行）"""
        sid = ev.session_id
        tree = state["tree"]
        cwd = state.get("cwd", [])
        selected = state.get("selected", [])
        items = self._browse_items_at(tree, cwd)
        t = text.strip().lower()

        # 确认转存
        if t in ("ok", "完成", "确认", "转存"):
            if not selected:
                yield ev.plain_result("❌ 还没有选中任何文件，请先回复数字选择")
                return
            await self._remove_pending_state(sid)
            async for msg in self._do_transfer_selected_set(ev, state, selected):
                yield msg
            return

        # 返回上一级
        if t in ("b", "back", "返回", "上级"):
            if not cwd:
                yield ev.plain_result("ℹ️ 已经在根目录了")
                return
            state["cwd"] = cwd[:-1]
            await self._set_pending_state(sid, state)
            yield ev.plain_result(self._render_browse_view(tree, state["cwd"], selected, len(state["share_files"])))
            return

        # 直接回根目录（保留已选）
        if t in ("r", "root", "根目录"):
            if not cwd:
                yield ev.plain_result("ℹ️ 已经在根目录了")
                return
            state["cwd"] = []
            await self._set_pending_state(sid, state)
            yield ev.plain_result(self._render_browse_view(tree, [], selected, len(state["share_files"])))
            return

        # 清空已选（浏览状态保留，重新选）
        if t in ("取消", "cancel", "清空", "重选"):
            if not selected:
                yield ev.plain_result("ℹ️ 当前没有已选的文件")
                return
            state["selected"] = []
            await self._set_pending_state(sid, state)
            yield ev.plain_result("🧹 已清空全部已选项\n\n" +
                                  self._render_browse_view(tree, cwd, [], len(state["share_files"])))
            return

        # 当前层全选/取消
        if t in ("0", "all", "全部", "所有"):
            if not items:
                yield ev.plain_result("❌ 当前层没有可选的项")
                return
            sel_map = {self._selected_key(s): s for s in selected}
            all_on = all(self._selected_key(it) in sel_map for it in items)
            if all_on:
                for it in items:
                    sel_map.pop(self._selected_key(it), None)
                state["selected"] = list(sel_map.values())
            else:
                for it in items:
                    sel_map[self._selected_key(it)] = {"name": it["name"], "fs_id": it.get("fs_id"),
                                                       "path": it.get("path", ""), "isdir": it.get("isdir", 0)}
                state["selected"] = list(sel_map.values())
            await self._set_pending_state(sid, state)
            yield ev.plain_result(self._render_browse_view(tree, cwd, state["selected"], len(state["share_files"])))
            return

        # "1 到 4" 空格合并（复用选择解析的预处理）
        t2 = re.sub(
            r"([0-9]+|[零〇一二两三四五六七八九十百]+)\s*([-~～—至到])\s*([0-9]+|[零〇一二两三四五六七八九十百]+)",
            r"\1\2\3",
            t,
        )

        # 逐段处理：支持 选中 / 进入 / 混合（如 "1/ 2 3-5"）
        entered = False
        changed = False
        for seg in re.split(r"[,，、\s]+", t2):
            if not seg:
                continue
            # 进入文件夹：数字+/ 或 数字+d
            m = re.match(r"^(\d+)(?:/|d)$", seg)
            if m:
                idx = int(m.group(1)) - 1
                if 0 <= idx < len(items) and items[idx].get("isdir"):
                    cwd.append(idx)
                    entered = True
                    continue
                if 0 <= idx < len(items):
                    yield ev.plain_result(f"❌ 第 {idx + 1} 项是文件，不能进入")
                    return
                continue
            # 范围段
            m = re.match(r"^([0-9]+|[零〇一二两三四五六七八九十百]+)[-~～—至到]([0-9]+|[零〇一二两三四五六七八九十百]+)$", seg)
            if m:
                a = self._cn_to_int(m.group(1))
                b = self._cn_to_int(m.group(2))
                if a is None or b is None:
                    continue
                if a > b:
                    a, b = b, a
                for i in range(a, b + 1):
                    if 1 <= i <= len(items):
                        it = items[i - 1]
                        key = self._selected_key(it)
                        sel_map = {self._selected_key(s): s for s in selected}
                        if key in sel_map:
                            sel_map.pop(key)
                        else:
                            sel_map[key] = {"name": it["name"], "fs_id": it.get("fs_id"),
                                            "path": it.get("path", ""), "isdir": it.get("isdir", 0)}
                        selected = list(sel_map.values())
                        changed = True
                continue
            # 单个数字：选中/取消
            n = self._cn_to_int(seg)
            if n is not None and 1 <= n <= len(items):
                it = items[n - 1]
                key = self._selected_key(it)
                sel_map = {self._selected_key(s): s for s in selected}
                if key in sel_map:
                    sel_map.pop(key)
                else:
                    sel_map[key] = {"name": it["name"], "fs_id": it.get("fs_id"),
                                    "path": it.get("path", ""), "isdir": it.get("isdir", 0)}
                selected = list(sel_map.values())
                changed = True

        if not entered and not changed:
            return  # 不像浏览指令，交给上层静默放行

        state["cwd"] = cwd
        state["selected"] = selected
        await self._set_pending_state(sid, state)
        yield ev.plain_result(self._render_browse_view(tree, cwd, selected, len(state["share_files"])))

    async def _do_transfer_selected_set(self, ev: AstrMessageEvent, state: dict, selected: list):
        """转存浏览模式选中的集合（文件夹整体 + 散文件混合），然后展开提取直链"""
        surl, pwd = state["surl"], state["pwd"]
        tree = state["tree"]
        # 选中集合在浏览时可能来自任意层级；share_info.files 统一用"当前选中来源层"不可行，
        # 所以把 tree 拍平成带完整相对路径的条目表（含文件夹本体与内部文件），按 (name,isdir) 唯一匹配
        flat_tree = []

        def _flatten(items, prefix=""):
            for it in items:
                entry = {"name": it["name"], "fs_id": it.get("fs_id"), "path": prefix + it["name"],
                         "size": it.get("size", 0), "isdir": it.get("isdir", 0)}
                flat_tree.append(entry)
                if it.get("isdir"):
                    _flatten(it.get("files") or [], prefix + it["name"] + "/")

        _flatten(tree)
        share_info = {
            "files": flat_tree,
            "uk": state.get("uk"),
            "share_id": state.get("share_id"),
            "bdstoken": state.get("bdstoken", ""),
            "share_url": state.get("share_url", ""),
        }

        # 选中项 → flat_tree 索引（name+isdir 唯一匹配；重名时取第一个，分享同层不会重名）
        indices = []
        for s in selected:
            idx = None
            for i, it in enumerate(flat_tree):
                if it["name"] == s["name"] and it.get("isdir", 0) == s.get("isdir", 0):
                    idx = i
                    break
            if idx is None:
                logger.warning(f"[browse] 选中项未匹配到分享列表: {s}")
                continue
            indices.append(idx)

        if not indices:
            yield ev.plain_result("❌ 选中项与分享列表不匹配，请重新发送链接")
            return

        # 转存（文件夹 fs_id 与文件 fs_id 混在一个 fsidlist，百度支持整体转存）
        yield ev.plain_result("📦 转存中...")
        tr = await self._transfer_selected_files(surl, pwd, indices, share_info)
        if not tr.get("success"):
            yield ev.plain_result("❌ 转存失败: " + tr.get("error", "未知"))
            return

        save_dir = tr.get("save_dir", self._get_save_dir())
        transfer_files = tr.get("files", [])
        existed = tr.get("existed", False)

        # 文件夹整体转存时，转存返回的是文件夹名；用 tree 缓存展开为内部文件相对路径
        folder_map = {}
        def _collect_folders(items):
            for it in items:
                if it.get("isdir"):
                    folder_map[it["name"]] = self._find_tree_folder_files(tree, it["name"]) or []
                    _collect_folders(it.get("files") or [])
        _collect_folders(tree)

        expanded_names = []
        for fn in transfer_files:
            if fn in folder_map and folder_map[fn]:
                expanded_names.extend(folder_map[fn])
            else:
                expanded_names.append(fn)
        if expanded_names != transfer_files:
            logger.info(f"[builtin] 文件夹展开: {transfer_files} -> {len(expanded_names)} 个文件")
        transfer_files = expanded_names

        yield ev.plain_result(
            "✅ 转存成功！\n📁 " + save_dir + "\n📄 " + ", ".join(transfer_files[:20])
            + ("…" if len(transfer_files) > 20 else "")
        )

        # 后续扫描+直链（与 _do_transfer_and_dlinks 相同）
        async for msg in self._scan_and_dlinks(ev, surl, save_dir, transfer_files, existed):
            yield msg

    def _find_tree_folder_files(self, tree: list, folder_name: str, prefix: str = "") -> list:
        """在 tree 里按文件夹名找其内部文件的相对路径（相对 save_dir，形如 "父/夹/文件.ext"），找不到返回 []"""
        for it in tree:
            if it.get("isdir"):
                full = prefix + it["name"]
                if it["name"] == folder_name:
                    return [f"{full}/{f.get('name', '')}" for f in (it.get("files") or []) if not f.get("isdir")]
                sub = self._find_tree_folder_files(it.get("files") or [], folder_name, full + "/")
                if sub:
                    return sub
        return []

    async def _scan_and_dlinks(self, ev: AstrMessageEvent, surl: str, save_dir: str,
                               transfer_files: list, existed: bool):
        """扫描匹配 + 提取直链（从 _do_transfer_and_dlinks 的步骤 2-4 提取复用）"""
        await asyncio.sleep(3)
        cutoff_time = 0 if existed else (int(time.time()) - 300)
        if existed:
            logger.info("[scan] 文件已存在，跳过时间过滤")
        logger.info(f"[scan] 要匹配的文件: {transfer_files}, 已存在: {existed}")

        files = []
        was_cached = bool(self._access_token and self._token_expire and time.time() < self._token_expire)

        token_ok = await self._refresh_access_token()
        if token_ok and self._access_token:
            scan_files = transfer_files if transfer_files else None
            at = self._access_token
            loop = asyncio.get_running_loop()
            files, final_dir = await loop.run_in_executor(
                None,
                self._scan_files_sync,
                at,
                scan_files,
                self._get_save_dir(),
                save_dir,
                cutoff_time,
            )
            if final_dir:
                save_dir = final_dir

        if not files and was_cached and transfer_files:
            logger.warning("[scan] 缓存 token 扫描结果为空，可能 token 已失效，重新获取...")
            self._invalidate_token()
            token_ok = await self._refresh_access_token()
            if token_ok and self._access_token:
                scan_files = transfer_files if transfer_files else None
                at = self._access_token
                loop = asyncio.get_running_loop()
                files, final_dir = await loop.run_in_executor(
                    None,
                    self._scan_files_sync,
                    at,
                    scan_files,
                    self._get_save_dir(),
                    save_dir,
                    cutoff_time,
                )
                if final_dir:
                    save_dir = final_dir

        if not files:
            files = [f"{save_dir}/{fn}" for fn in transfer_files]
        elif transfer_files:
            matched = set()
            for p in files:
                b = p.rsplit("/", 1)[-1]
                matched.add(b)
                matched.add(self._strip_dup_suffix(b))
            missing = [fn for fn in transfer_files if fn not in matched]
            if missing:
                logger.info(f"[scan] 未匹配到 {missing}，按原始文件名兜底")
                files = list(files) + [f"{save_dir}/{fn}" for fn in missing]
            seen = set()
            deduped = []
            for p in files:
                key = (p.rsplit("/", 1)[0] if "/" in p else "", self._strip_dup_suffix(p.rsplit("/", 1)[-1]))
                if key in seen:
                    continue
                seen.add(key)
                deduped.append(p)
            if len(deduped) != len(files):
                logger.info(f"[scan] 同一文件多副本命中，去重 {len(files)} -> {len(deduped)}")
            files = deduped

        async for msg in self._run_dlinks(ev, files, save_dir, surl):
            yield msg

    async def _handle_selection(self, ev: AstrMessageEvent, selection_text: str):
        """处理用户的多文件选择"""
        sid = ev.session_id
        state = await self._get_pending_state(sid)
        if not state:
            yield ev.plain_result("❌ 没有待选择的文件，请重新发送链接")
            return

        # 超时检查（正常流程在 on_message 已静默清理，这里兜底）
        if time.time() - state["timestamp"] > self._SELECTION_TIMEOUT:
            await self._remove_pending_state(sid)
            return

        share_files = state["share_files"]
        surl = state["surl"]
        pwd = state["pwd"]

        # 解析选择（支持 1 3 / 1-4 7-9 / 1到4 / 一到四 / 0/all/全部）
        indices = self._parse_selection(selection_text, len(share_files))
        if indices is None:
            yield ev.plain_result(
                f"❌ 无效的选择，请回复数字（1-{len(share_files)}）\n"
                + "支持范围：1-4、7-9 可混写，空格/逗号分隔\n"
                + "也支持 1到4、一到四；回复 0 或 all 选择全部"
            )
            return

        # 清理待选择状态
        await self._remove_pending_state(sid)

        # 显示已选文件
        selected_names = [share_files[i]["name"] for i in indices]
        yield ev.plain_result(
            f"📋 已选择 {len(indices)} 个文件：\n" + "\n".join(selected_names)
        )

        # 转存选中的文件并提取直链
        share_info = {
            "files": share_files,
            "uk": state.get("uk"),
            "share_id": state.get("share_id"),
            "bdstoken": state.get("bdstoken", ""),
            "share_url": state.get("share_url", ""),
        }
        async for msg in self._do_transfer_and_dlinks(ev, surl, pwd, share_files, indices, share_info):
            yield msg

    async def _do_transfer_and_dlinks(
        self,
        ev: AstrMessageEvent,
        surl: str,
        pwd: str,
        share_files: list,
        selected_indices: list,
        share_info: dict = None,
    ):
        """转存选中的文件，然后提取直链、移动、清理"""
        # 1. 转存
        yield ev.plain_result("📦 转存中...")
        tr = await self._transfer_selected_files(surl, pwd, selected_indices, share_info)
        if not tr.get("success"):
            yield ev.plain_result("❌ 转存失败: " + tr.get("error", "未知"))
            return

        save_dir = tr.get("save_dir", self._get_save_dir())
        transfer_files = tr.get("files", [])
        existed = tr.get("existed", False)

        yield ev.plain_result(
            "✅ 转存成功！\n📁 " + save_dir + "\n📄 " + ", ".join(transfer_files)
        )

        # 2-4. 扫描 + 直链
        async for msg in self._scan_and_dlinks(ev, surl, save_dir, transfer_files, existed):
            yield msg

    async def _run_dlinks(
        self,
        ev: AstrMessageEvent,
        files: list,
        save_dir: str,
        surl: str,
    ):
        """提取直链、移动文件夹、清理（从 _run 分离，可被选择流程复用）"""
        search_dirs = set()
        search_dirs.add(save_dir)
        # 只把每个文件实际所在的父目录加入搜索范围，避免扩大全盘递归
        for f in files:
            parts = f.strip("/").split("/")
            if len(parts) > 1:
                search_dirs.add("/" + "/".join(parts[:-1]))
        logger.info(f"[dlink] 搜索目录: {search_dirs}")

        if self._get_openlist_url() and self._get_openlist_user():
            yield ev.plain_result("🔑 刷新百度 token...")
            was_cached = bool(self._access_token and self._token_expire and time.time() < self._token_expire)
            token_ok = await self._refresh_access_token()
            if not token_ok:
                yield ev.plain_result("⚠️ token 刷新失败")

            # 用 filemetas API 获取直链
            yield ev.plain_result("🔗 获取百度直链...")
            dlinks = await self._get_dlinks(list(search_dirs), files)

            # 如果使用了缓存 token 但获取直链为空，可能 token 已失效，重试一次
            if not dlinks and was_cached and files:
                logger.warning("[dlink] 缓存 token 获取直链为空，可能 token 已失效，重新获取...")
                self._invalidate_token()
                token_ok = await self._refresh_access_token()
                if token_ok and self._access_token:
                    yield ev.plain_result("🔗 重试获取百度直链...")
                    dlinks = await self._get_dlinks(list(search_dirs), files)

            if dlinks:
                out = []
                if self._get_show_curl_command():
                    out.append("🔧 cURL 命令:")
                    for dl in dlinks:
                        fn = dl["name"].replace('"', '\\"')
                        cmd = (
                            'curl -L -o "'
                            + fn
                            + '" -H "User-Agent:pan.baidu.com" "'
                            + dl["dlink"]
                            + '"'
                        )
                        out.append("📄 " + dl["name"] + ":\n```\n" + cmd + "\n```")
                else:
                    for dl in dlinks:
                        out.append("📄 " + dl["name"] + ": " + dl["dlink"])
                # 移动文件夹到 /来自Bot
                move_msg = ""
                yield ev.plain_result("📁 移动文件夹到 " + self._get_save_dir() + "...")
                # 先移动实际转存目录（如 /2024/202402/20240205）
                if (
                    save_dir != self._get_save_dir()
                    and not save_dir.startswith("/来自Bot")
                    and "/sharelink" not in save_dir
                ):
                    move_ok = await self._move_single_dir(save_dir, self._get_save_dir())
                    if move_ok:
                        move_msg += (
                            "\n\n✅ " + save_dir + " 已移动到 " + self._get_save_dir()
                        )

                # 再移动 sharelink 文件夹
                move_ok = await self._move_folder("", self._get_save_dir())
                if move_ok:
                    move_msg += "\n\n✅ sharelink 文件夹已移动到 " + self._get_save_dir()
                elif not move_msg:
                    move_msg = "\n\n⚠️ 移动失败"

                # 清理 /来自Bot 中的过期文件
                await self._cleanup_old_files()

                # 合并输出：cURL 命令 + 移动结果
                base_msg = "\n\n".join(out) + move_msg

                # ---- 下载器推送（按模式分流）----
                if self._get_push_mode() == "link_only":
                    yield ev.plain_result(base_msg)
                    return
                if self._get_push_mode() == "push_only":
                    if self._can_push(ev):
                        push_msg = await self._push_downloaders(dlinks)
                        yield ev.plain_result(base_msg + "\n\n" + push_msg)
                    else:
                        yield ev.plain_result(
                            base_msg
                            + "\n\n⚠️ 当前会话不在推送白名单中，已跳过推送\n"
                            + "（管理员可在 推送白名单 push_whitelist 中添加本会话）"
                        )
                    return
                if self._get_push_mode() == "link_and_push":
                    if self._can_push(ev):
                        await self._set_pending_push(
                            ev.session_id,
                            {"dlinks": dlinks, "timestamp": time.time()},
                        )
                        yield ev.plain_result(
                            base_msg
                            + "\n\n🚀 是否推送到下载器（Motrix）？\n"
                            + "回复 y 推送，回复 n 跳过（仅认 y/n，60秒内有效，超时静默作废）"
                        )
                    else:
                        yield ev.plain_result(
                            base_msg
                            + "\n\n⚠️ 当前会话不在推送白名单中，已跳过推送\n"
                            + "（管理员可在 推送白名单 push_whitelist 中添加本会话）"
                        )
                    return
            else:
                yield ev.plain_result("⚠️ 获取直链失败")

        # 即使没有获取直链，也尝试移动文件夹
        yield ev.plain_result("📁 移动文件夹到 " + self._get_save_dir() + "...")
        move_ok = await self._move_folder("", self._get_save_dir())
        if move_ok:
            yield ev.plain_result("✅ 文件夹已移动到 " + self._get_save_dir())
            save_dir = self._get_save_dir()

        # 清理 /来自Bot 中的过期文件
        await self._cleanup_old_files()

        yield ev.plain_result("💡 文件已转存，路径: " + save_dir)

    # ---- 从 OpenList 获取凭证并刷新 token ----
    _TOKEN_CACHE_TTL = 3600  # token 缓存有效期（秒），1 小时

    async def _refresh_access_token(self) -> bool:
        """从 OpenList 加载百度 AccessToken（带缓存，未过期时直接返回）"""
        # 检查缓存
        if self._access_token and self._token_expire and time.time() < self._token_expire:
            logger.info(f"[token] 使用缓存 AccessToken（剩余 {int(self._token_expire - time.time())}s）")
            return True

        try:
            async with aiohttp.ClientSession() as sess:
                r = await sess.post(
                    self._get_openlist_url() + "/api/auth/login",
                    json={
                        "username": self._get_openlist_user(),
                        "password": self._get_openlist_pass(),
                    },
                    allow_redirects=False,
                    timeout=10,
                )
                admin_token = (await r.json()).get("data", {}).get("token", "")

                r2 = await sess.get(
                    self._get_openlist_url() + "/api/admin/storage/list",
                    headers={"Authorization": admin_token},
                    timeout=10,
                )
                for s in (await r2.json()).get("data", {}).get("content", []):
                    if "Baidu" in s.get("driver", ""):
                        a = json.loads(s.get("addition", "{}"))
                        self._access_token = a.get("AccessToken", "")
                        self._token_expire = time.time() + self._TOKEN_CACHE_TTL
                        logger.info(
                            f"[token] 加载 AccessToken: {self._access_token[:25]}... (缓存 {self._TOKEN_CACHE_TTL}s)"
                        )
                        return bool(self._access_token)
        except Exception as e:
            logger.exception(f"[token] 加载失败: {e}")
        return False

    def _invalidate_token(self):
        """清除 token 缓存（当 API 返回 -6 认证失败时调用）"""
        self._access_token = ""
        self._token_expire = 0
        logger.info("[token] 缓存已失效，下次将重新获取")

    def _get_dlinks_sync(self, search_dirs: list, file_names: list = None) -> list:
        with cffi_requests.Session(impersonate="chrome120") as s:
            at = self._access_token
            all_files = []

            def _list_dir(dir_path, depth=0):
                """递归列出目录下所有文件（最大深度 3 层）"""
                if depth > 3:
                    logger.warning(f"[dlink] 跳过深层目录: {dir_path}")
                    return
                try:
                    encoded_path = urllib.parse.quote(dir_path)
                    url = f"https://pan.baidu.com/rest/2.0/xpan/file?method=list&dir={encoded_path}&dlink=1&web=1&app_id=250528&access_token={at}"
                    r = s.get(url, timeout=15)
                    data = r.json()
                    logger.info(
                        f"[dlink] list {dir_path}: errno={data.get('errno')}, count={len(data.get('list', []))}"
                    )
                    if data.get("errno") != 0:
                        return
                    for f in data.get("list", []):
                        if f.get("isdir"):
                            _list_dir(f.get("path", ""), depth + 1)
                        else:
                            all_files.append(f)
                except Exception as e:
                    logger.warning("[dlink] list error", exc_info=True)

            for d in search_dirs:
                _list_dir(d)

            # 如果有文件名列表，只保留匹配的
            if file_names:
                # 提取纯文件名（去掉路径前缀）
                name_set = set()
                for n in file_names:
                    name_set.add(n.split("/")[-1] if "/" in n else n)
                all_files = [f for f in all_files if f.get("server_filename") in name_set]

            fsids = [f["fs_id"] for f in all_files]
            nmap = {f["fs_id"]: f.get("server_filename", "?") for f in all_files}

            if not fsids:
                logger.warning("[dlink] 未找到文件, all_files=" + str(len(all_files)))
                return []

            # filemetas 获取 dlink
            r2 = s.get(
                f"https://pan.baidu.com/rest/2.0/xpan/multimedia?method=filemetas&dlink=1&fsids={json.dumps(fsids)}&access_token={at}",
                timeout=15,
            )
            d2 = r2.json()

            dlinks = []
            logger.info(
                "[dlink] filemetas errno="
                + str(d2.get("errno"))
                + ", list_len="
                + str(len(d2.get("list", [])))
            )
            if d2.get("errno") == 0:
                for f in d2.get("list", []):
                    dl = f.get("dlink", "")
                    if dl:
                        dl = dl + "&access_token=" + at
                        # filemetas 的 server_filename 可能为 null（get 默认值不生效），回退 path/nmap
                        name = (
                            f.get("server_filename")
                            or f.get("filename")
                            or (f.get("path", "").split("/")[-1] if f.get("path") else None)
                            or nmap.get(f.get("fs_id"))
                            or "?"
                        )
                        dlinks.append({"name": name, "dlink": dl})
            return dlinks


    @staticmethod
    def _list_dir_api(session, at, dir_path, timeout=15):
        """调用百度 API 列出目录内容，返回 list 或空列表"""
        encoded = urllib.parse.quote(dir_path, safe="/")
        resp = session.get(
            f"https://pan.baidu.com/rest/2.0/xpan/file?method=list&dir={encoded}&dlink=1&web=1&app_id=250528&access_token={at}",
            timeout=timeout,
        )
        data = resp.json()
        if data.get("errno") != 0:
            logger.warning(f"[scan] list {dir_path}: errno={data.get('errno')}")
            return []
        return data.get("list", [])

    def _scan_recursive(self, session, at, dir_path, scan_files, min_mtime,
                        depth, files, state):
        """通用递归扫描：列出目录，匹配文件，递归子目录（最大 3 层）"""
        if depth > 3 or state["done"]:
            return
        try:
            items = self._list_dir_api(session, at, dir_path)
            # 同一目录内按"逻辑文件名"去重：精确名与改名副本视为同一文件，只保留一个
            # （旧文件在时间窗外被滤掉时副本命中；existed 模式无时间过滤时两者会同时命中）
            best = {}
            order = []
            for f in items:
                fname = f.get("server_filename", "")
                if f.get("isdir"):
                    self._scan_recursive(session, at, f.get("path", ""),
                                         scan_files, min_mtime, depth + 1,
                                         files, state)
                    continue
                if scan_files is not None and fname not in scan_files:
                    # 转存重名时百度会自动改名副本（原名_时间戳.ext），也视为命中
                    if not self._is_renamed_variant(fname, scan_files):
                        continue
                if min_mtime and f.get("server_mtime", 0) < min_mtime:
                    continue
                logical = self._strip_dup_suffix(fname) if scan_files is not None else fname
                order.append(logical)
                prev = best.get(logical)
                if prev is None:
                    best[logical] = f
                else:
                    # 精确名优先；都精确/都副本时取最新的
                    p_exact = prev.get("server_filename") in scan_files if scan_files is not None else True
                    c_exact = fname in scan_files if scan_files is not None else True
                    if (c_exact and not p_exact) or (
                        c_exact == p_exact
                        and f.get("server_mtime", 0) > prev.get("server_mtime", 0)
                    ):
                        best[logical] = f
            for logical in order:
                f = best.get(logical)
                if f is None or f.get("_dup_taken"):
                    continue
                f["_dup_taken"] = True
                files.append(f.get("path", ""))
                state["save_dir"] = dir_path
                logger.info(f"[scan] 匹配到文件: {f.get('server_filename')}")
        except Exception as e:
            logger.warning(f"[scan] 递归扫描错误 ({dir_path}): {e}", exc_info=True)

    def _scan_files_sync(
        self,
        at,
        scan_files,
        save_dir_param="/来自Bot",
        actual_dir=None,
        min_mtime=0,
    ):
        """同步扫描百度网盘文件（在线程池中调用）

        扫描策略（按优先级）：
        1. 扫描指定目录列表（actual_dir, save_dir_param）
        2. 搜索根目录的 sharelink 文件夹
        3. 搜索 save_dir_param 下的 sharelink 子目录
        """
        files = []
        state = {"save_dir": save_dir_param, "done": False}
        if scan_files is not None:
            scan_files = set(scan_files)

        try:
            with cffi_requests.Session(impersonate="chrome120") as s:

                # 阶段 1: 扫描指定目录列表
                dirs_to_scan = []
                if actual_dir:
                    dirs_to_scan.append(actual_dir)
                if save_dir_param not in dirs_to_scan:
                    dirs_to_scan.append(save_dir_param)

                for scan_dir in dirs_to_scan:
                    if files:
                        break
                    logger.info(f"[scan] 扫描目录: {scan_dir}")
                    self._scan_recursive(s, at, scan_dir, scan_files, min_mtime,
                                         0, files, state)

                # 阶段 2: 搜索根目录的 sharelink 文件夹
                if not files:
                    logger.info(f"[scan] 搜索根目录 sharelink")
                    root_items = self._list_dir_api(s, at, "/")
                    for item in root_items:
                        if files:
                            break
                        if item.get("isdir") and "sharelink" in item.get("path", ""):
                            self._scan_recursive(s, at, item["path"], scan_files,
                                                 min_mtime, 0, files, state)
                            if files:
                                state["save_dir"] = item["path"]

                # 阶段 3: 搜索 save_dir_param 下的 sharelink 子目录
                if not files:
                    logger.info(f"[scan] 搜索 {save_dir_param} 子目录")
                    bot_items = self._list_dir_api(s, at, save_dir_param)
                    for item in bot_items:
                        if files:
                            break
                        if item.get("isdir") and "sharelink" in item.get("path", ""):
                            self._scan_recursive(s, at, item["path"], scan_files,
                                                 min_mtime, 0, files, state)
                            if files:
                                state["save_dir"] = item["path"]

        except Exception as e:
            logger.exception(f"[scan] 扫描失败: {e}")

        save_dir = state["save_dir"]
        logger.info(f"[scan] 最终文件: {files}, 目录: {save_dir}")
        return files, save_dir

    async def _cleanup_date_dirs(self, dir_path: str):
        """用百度 API 逐级删除空日期目录（OpenList 可能无法访问这些路径）"""
        if not self._access_token:
            return
        try:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(
                None, self._cleanup_date_dirs_sync, dir_path, self._access_token
            )
        except Exception as e:
            logger.warning(f"[cleanup] 清理目录失败: {e}", exc_info=True)

    def _cleanup_date_dirs_sync(self, dir_path: str, at: str):
        """同步清理日期目录（在线程池中执行）"""
        try:
            with cffi_requests.Session(impersonate="chrome120") as s:
                parts = dir_path.strip("/").split("/")
                # 从最深目录向上逐级尝试删除
                for i in range(len(parts), 0, -1):
                    path = "/" + "/".join(parts[:i])
                    filelist = json.dumps([path])
                    url = f"https://pan.baidu.com/rest/2.0/xpan/file?method=filemanager&opera=delete&access_token={at}"
                    resp = s.post(
                        url,
                        data={"async": 0, "filelist": filelist, "ondup": "fail"},
                        timeout=15,
                    )
                    data = resp.json()
                    logger.info(
                        f"[cleanup] 删除 {path}: errno={data.get('errno')}, info={data.get('info')}"
                    )
        except Exception as e:
            logger.warning(f"[cleanup] 删除目录异常: {e}", exc_info=True)

    async def _cleanup_old_files(self):
        """清理 /来自Bot 中超过保留时长的文件"""
        if not self._get_file_retention_hours() or not self._access_token:
            return
        try:
            loop = asyncio.get_running_loop()
            deleted = await loop.run_in_executor(
                None, self._cleanup_old_files_sync, self._access_token
            )
            if deleted:
                logger.info(f"[cleanup] 清理了 {deleted} 个过期文件")
        except Exception as e:
            logger.warning(f"[cleanup] 清理旧文件失败: {e}", exc_info=True)

    def _cleanup_old_files_sync(self, at: str) -> int:
        """同步清理过期文件（在线程池中执行）"""
        cutoff = int(time.time()) - self._get_file_retention_hours() * 3600
        all_files = []

        try:
            with cffi_requests.Session(impersonate="chrome120") as s:

                def _list_recursive(dir_path, depth=0):
                    if depth > 3:
                        return
                    try:
                        encoded = urllib.parse.quote(dir_path, safe="/")
                        resp = s.get(
                            f"https://pan.baidu.com/rest/2.0/xpan/file?method=list&dir={encoded}&dlink=1&web=1&app_id=250528&access_token={at}",
                            timeout=15,
                        )
                        data = resp.json()
                        for f in data.get("list", []):
                            if f.get("isdir"):
                                _list_recursive(f.get("path", ""), depth + 1)
                            else:
                                mtime = f.get("server_mtime", 0)
                                if mtime < cutoff:
                                    all_files.append(f.get("path", ""))
                    except Exception as e:
                        logger.warning(f"[cleanup] 列出目录失败: {e}", exc_info=True)

                _list_recursive(self._get_save_dir())

                if not all_files:
                    return 0

                # 批量删除过期文件
                logger.info(f"[cleanup] 发现 {len(all_files)} 个过期文件，开始删除")
                # 每批最多删 100 个
                deleted = 0
                for i in range(0, len(all_files), 100):
                    batch = all_files[i : i + 100]
                    filelist = json.dumps(batch)
                    url = f"https://pan.baidu.com/rest/2.0/xpan/file?method=filemanager&opera=delete&access_token={at}"
                    resp = s.post(
                        url,
                        data={"async": 0, "filelist": filelist, "ondup": "fail"},
                        timeout=30,
                    )
                    data = resp.json()
                    logger.info(
                        f"[cleanup] 批次 {i // 100 + 1}: errno={data.get('errno')}, info={data.get('info')}"
                    )
                    # 只统计删除请求确认成功的数量
                    if data.get("errno") == 0:
                        deleted += len(batch)

                return deleted
        except Exception as e:
            logger.warning(f"[cleanup] 清理旧文件异常: {e}", exc_info=True)
            return 0


    @staticmethod
    def _format_size(size_bytes: int) -> str:
        """将字节数格式化为可读的文件大小字符串"""
        if not size_bytes:
            return ""
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if size_bytes < 1024:
                return f"{size_bytes:.1f}{unit}" if unit != "B" else f"{size_bytes}B"
            size_bytes /= 1024
        return f"{size_bytes:.1f}PB"

    # ==================== 内置转存（BDUSS Cookie） ====================

    async def _list_share_files(self, surl: str, pwd: str) -> dict:
        """列出分享文件（不转存）"""
        try:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(
                None, self._list_share_files_sync, surl, pwd
            )
        except Exception as e:
            logger.exception(f"[builtin] 列出分享文件失败: {e}")
            return {"success": False, "error": str(e)}

    async def _transfer_selected_files(self, surl: str, pwd: str, selected_indices: list, share_info: dict = None) -> dict:
        """转存选中的文件"""
        try:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(
                None, self._transfer_files_sync, surl, pwd, selected_indices, share_info
            )
        except Exception as e:
            logger.exception(f"[builtin] 转存失败: {e}")
            return {"success": False, "error": str(e)}

    @staticmethod
    def _cffi_request(session, method: str, url: str, **kwargs):
        """发起 curl_cffi 请求；遇 curl(61) 解压失败时自动改用 Accept-Encoding: identity 重试。

        百度网盘部分响应（如失效分享的 404 页）会在请求头含压缩编码时返回
        错误的 Content-Encoding（实际响应体未压缩），导致 libcurl 报
        curl: (61) Error while processing content unencoding: incorrect header check。
        """
        try:
            return session.request(method, url, **kwargs)
        except Exception as e:
            err_code = getattr(e, "code", None)
            err_msg = str(e)
            if err_code == 61 or "curl: (61)" in err_msg or "content unencoding" in err_msg.lower():
                logger.warning(f"[curl] 解压失败 (code={err_code})，改用 Accept-Encoding: identity 重试: {url}")
                req_kwargs = dict(kwargs)
                headers = dict(req_kwargs.get("headers") or {})
                for k in list(headers):
                    if k.lower() == "accept-encoding":
                        del headers[k]
                headers["Accept-Encoding"] = "identity"
                req_kwargs["headers"] = headers
                return session.request(method, url, **req_kwargs)
            raise

    @staticmethod
    def _parse_cookie_string(cookie_str: str) -> dict:
        """解析 Cookie 字符串为字典，如 'BDUSS=xxx; STOKEN=yyy' -> {BDUSS: xxx, STOKEN: yyy}"""
        cookies = {}
        if not cookie_str:
            return cookies
        for item in cookie_str.split(";"):
            item = item.strip()
            if "=" in item:
                key, value = item.split("=", 1)
                cookies[key.strip()] = value.strip()
        return cookies

    # ---- 分享页数据提取（v8.6.1 起兼容多种页面形态）----

    @staticmethod
    def _extract_braced_json(html: str, start: int) -> str | None:
        """从 html[start:] 提取第一个配平的 {...} 文本。

        健壮的 JSON 提取：记录字符串状态，避免字符串中的花括号干扰。
        找不到配平的花括号时返回 None。
        """
        brace_count = 0
        in_string = False
        escaped = False
        end = start
        for i, c in enumerate(html[start:], start):
            if in_string:
                if escaped:
                    escaped = False
                elif c == '\\':
                    escaped = True
                elif c == '"':
                    in_string = False
            elif c == '"':
                in_string = True
            elif c == '{':
                brace_count += 1
            elif c == '}':
                brace_count -= 1
                if brace_count == 0:
                    end = i + 1
                    return html[start:end]
        return None

    @staticmethod
    def _find_enclosing_object_start(html: str, pos: int) -> int | None:
        """从 pos 反向扫描，找到包住该位置的最近一层 '{'（字符串感知），返回其下标。"""
        depth = 0
        in_string = False
        i = pos - 1
        while i >= 0:
            c = html[i]
            if c == '"':
                # 统计前面连续反斜杠数量：奇数说明是转义引号，不算字符串边界
                bs = 0
                j = i - 1
                while j >= 0 and html[j] == '\\':
                    bs += 1
                    j -= 1
                if bs % 2 == 0:
                    in_string = not in_string
            elif not in_string:
                if c == '}':
                    depth += 1
                elif c == '{':
                    if depth == 0:
                        return i
                    depth -= 1
            i -= 1
        return None

    @classmethod
    def _extract_share_data(cls, html: str) -> tuple[dict | None, str | None]:
        """从分享页 HTML 提取分享数据（share_uk/shareid/bdstoken/file_list）。

        兼容三种页面形态：
        1. 旧版: yunData.setData({...}) / locals.mset({...})
        2. 改版（2026-11 线上实测）: 分享数据以内联 JSON 嵌在 <script> 里，
           window.yunData = {...} 仅引用字段（share_uk: data.share_uk）不承载数据，
           旧正则两个锚点都不存在 → 以 "shareid"/"file_list" 为锚点反查所属 JSON 对象。

        Returns:
            (data_dict, None)              成功
            (None, "bad_json")             找到旧锚点但内容不是合法 JSON
            (None, "no_anchor")            页面里找不到任何已知数据锚点
        """
        m = re.search(r"(?:yunData\.setData|locals\.mset)\(", html)
        if m:
            blob = cls._extract_braced_json(html, m.end())
            if blob:
                try:
                    data = json.loads(blob)
                    if isinstance(data, dict):
                        return data, None
                except json.JSONDecodeError:
                    pass
            return None, "bad_json"

        # 改版页面：带引号锚点只会命中内联 JSON（window.yunData 里是未加引号的字段引用）
        for anchor in ('"shareid"', '"file_list"'):
            pos = html.find(anchor)
            while pos != -1:
                start = cls._find_enclosing_object_start(html, pos)
                if start is not None:
                    blob = cls._extract_braced_json(html, start)
                    if blob:
                        try:
                            data = json.loads(blob)
                            if isinstance(data, dict) and (
                                "shareid" in data
                                or "share_uk" in data
                                or "file_list" in data
                            ):
                                return data, None
                        except json.JSONDecodeError:
                            pass
                # 该处锚点解析失败，尝试下一处出现位置
                pos = html.find(anchor, pos + len(anchor))
        return None, "no_anchor"

    @staticmethod
    def _looks_like_login_page(html: str) -> bool:
        """判断页面是否像登录/验证页（Cookie 失效的典型特征）"""
        markers = (
            "passport.baidu.com",
            "/user/login",
            "请登录",
            "登录百度帐号",
            "百度帐号登录",
            "百度账号登录",
        )
        return any(mk in html for mk in markers)

    @staticmethod
    def _log_share_page_diagnosis(resp, html: str) -> None:
        """解析失败时记录页面特征，便于区分 Cookie 失效 / 分享失效 / 百度再改版。

        只记录结构与状态信息，绝不打印 Cookie 等凭据内容。
        """
        try:
            title = ""
            m = re.search(r"<title>(.*?)</title>", html or "", re.S)
            if m:
                title = m.group(1).strip()[:60]
            logger.warning(
                "[builtin] 无法从分享页提取数据: http=%s html_len=%s title=%r "
                "yunData.setData=%s locals.mset=%s window.yunData=%s "
                "shareid_anchor=%s file_list_anchor=%s login_like=%s",
                getattr(resp, "status_code", "?"),
                len(html or ""),
                title,
                "yunData.setData(" in (html or ""),
                "locals.mset(" in (html or ""),
                "window.yunData" in (html or ""),
                '"shareid"' in (html or ""),
                '"file_list"' in (html or ""),
                BaiduCurlPlugin._looks_like_login_page(html or ""),
            )
        except Exception:
            logger.warning("[builtin] 无法从分享页提取数据（诊断日志生成失败）")

    def _list_share_files_sync(self, surl: str, pwd: str) -> dict:
        """列出分享中的所有文件（不转存）

        流程:
        1. 用 Cookie 访问分享链接，验证密码（如有）
        2. 解析分享页面获取文件列表
        3. 递归列出文件夹内容，收集所有文件信息

        Returns:
            dict: {success, files: [{name, fs_id, path}], uk, share_id, bdstoken, share_url}
        """
        try:
            with cffi_requests.Session(impersonate="chrome120") as s:

                # 解析 Cookie
                cookies = self._parse_cookie_string(self._get_baidu_cookies())
                if not cookies.get("BDUSS"):
                    return {"success": False, "error": "Cookie 中缺少 BDUSS，请检查 Cookie 是否正确"}
                if not cookies.get("STOKEN"):
                    logger.warning("[builtin] Cookie 中缺少 STOKEN，部分分享可能无法转存")
                for k, v in cookies.items():
                    if v:
                        s.cookies.set(k, v)

                share_url = f"https://pan.baidu.com/s/1{surl}"
                init_url = f"https://pan.baidu.com/share/init?surl={surl}"

                # ---- 步骤1: 验证密码（如有）----
                if pwd:
                    logger.info(f"[builtin] 验证密码: surl={surl}")
                    params = {
                        "surl": surl,
                        "t": str(int(time.time() * 1000)),
                        "channel": "chunlei",
                        "web": "1",
                        "bdstoken": "null",
                        "clienttype": "0",
                        "app_id": "250528",
                    }
                    data = {"pwd": pwd, "vcode": "", "vcode_str": ""}
                    headers = {"Referer": init_url}
                    resp = self._cffi_request(
                        s,
                        "POST",
                        "https://pan.baidu.com/share/verify",
                        params=params,
                        data=data,
                        headers=headers,
                        timeout=15,
                    )
                    result = resp.json()
                    logger.info(f"[builtin] 密码验证结果: errno={result.get('errno')}")
                    if result.get("errno") != 0:
                        return {
                            "success": False,
                            "error": f"密码验证失败 (errno={result.get('errno')})",
                        }

                # ---- 步骤2: 访问分享页面，解析文件列表 ----
                logger.info(f"[builtin] 访问分享页面: {share_url}")
                resp = self._cffi_request(s, "GET", share_url, timeout=15)
                if resp.status_code == 404:
                    return {"success": False, "error": "分享链接不存在或已失效 (HTTP 404)"}
                html = resp.text

                shared_data, parse_err = self._extract_share_data(html)
                if shared_data is None:
                    if parse_err == "bad_json":
                        return {"success": False, "error": "解析分享数据失败"}
                    self._log_share_page_diagnosis(resp, html)
                    return {"success": False, "error": "无法解析分享页面，可能 Cookie 已过期或分享已失效"}

                uk = int(shared_data.get("share_uk") or shared_data.get("uk", 0))
                share_id = shared_data.get("shareid")
                bdstoken = shared_data.get("bdstoken", "") or ""

                if not uk or not share_id:
                    return {"success": False, "error": "无法获取分享信息 (uk/shareid 为空)"}

                file_list_raw = shared_data.get("file_list", {})
                if isinstance(file_list_raw, list):
                    root_files = file_list_raw
                elif isinstance(file_list_raw, dict):
                    root_files = file_list_raw.get("list", [])
                else:
                    root_files = []

                if not root_files:
                    return {"success": False, "error": "分享中没有文件"}

                logger.info(f"[builtin] 分享根目录有 {len(root_files)} 项, uk={uk}, share_id={share_id}")

                # ---- 步骤3: 递归收集所有文件信息（限制深度，防止超大分享触发风控）----
                all_files = []  # [{name, fs_id, path}]（展平，兼容旧选择策略）
                tree = []       # 顶层项（文件夹保留 isdir=1 + files 子项，供目录浏览模式）
                max_depth = 5

                def _collect_files(file_items, depth=0, into=None):
                    if depth >= max_depth:
                        logger.warning(f"[builtin] 分享目录超过 {max_depth} 层，跳过: 当层 {len(file_items)} 项")
                        return
                    for f in file_items:
                        if f.get("isdir") == 1:
                            dir_path = f.get("path", "")
                            logger.info(f"[builtin] 列出共享目录: {dir_path}")
                            sub_files = self._list_shared_dir_builtin(
                                s, dir_path, uk, share_id
                            )
                            folder = {
                                "name": f.get("server_filename") or dir_path.split("/")[-1],
                                "fs_id": f.get("fs_id"),
                                "path": dir_path,
                                "size": f.get("size", 0),
                                "isdir": 1,
                            }
                            # 记录文件夹内部文件（递归展平，供转存后展开直链）
                            sub_flat = []
                            _collect_files(sub_files, depth + 1, into=sub_flat)
                            folder["files"] = sub_flat
                            folder["file_count"] = len(sub_flat)
                            if into is not None:
                                into.append(folder)
                            else:
                                tree.append(folder)
                        else:
                            fs_id = f.get("fs_id")
                            if fs_id:
                                name = f.get("server_filename") or f.get("path", "").split("/")[-1]
                                path = f.get("path", name)
                                size = f.get("size", 0)
                                item = {"name": name, "fs_id": fs_id, "path": path, "size": size}
                                all_files.append(item)
                                if into is not None:
                                    into.append(dict(item))
                                else:
                                    tree.append(dict(item))
                                logger.info(f"[builtin] 记录文件: {name}")

                _collect_files(root_files)

                if not all_files:
                    return {"success": False, "error": "没有可转存的文件（可能全是空文件夹）"}

                logger.info(f"[builtin] 共 {len(all_files)} 个文件")

                return {
                    "success": True,
                    "files": all_files,
                    "tree": tree,
                    "uk": uk,
                    "share_id": share_id,
                    "bdstoken": bdstoken,
                    "share_url": share_url,
                }

        except Exception as e:
            logger.exception(f"[builtin] 列出分享文件异常: {e}")
            return {"success": False, "error": str(e)}

    @staticmethod
    def _strip_dup_suffix(fname: str) -> str:
        """剥离"转存重命名副本"的后缀，返回原始文件名（无后缀时原样返回）。

        百度转存遇到目标目录已有同名文件时会自动改名，如：
          五月天-恋爱ing.flac → 五月天-恋爱ing_1009192706.flac（_MMDDHHMMSS）
          歌曲.mp3 → 歌曲(1).mp3
        扫描/直链提取按文件名匹配，改过名的副本匹配不上会被静默漏掉。
        """
        if not fname:
            return fname
        cur = fname
        for _ in range(3):
            m = re.match(r"^(.*?)(?:[_\-\s]\d{6,14}|[\(（]\d+[\)）])(\.[^.]*)?$", cur)
            if not m:
                break
            cur = m.group(1) + (m.group(2) or "")
        return cur

    @classmethod
    def _is_renamed_variant(cls, fname: str, names) -> bool:
        """判断 fname 是否为 names 中某个文件的"转存重命名副本"（含多层后缀）"""
        cur = fname
        for _ in range(3):
            cur = cls._strip_dup_suffix(cur)
            if cur == fname:
                return False
            if cur in names:
                return True
            fname = cur
        return False

    def _transfer_files_sync(self, surl: str, pwd: str, selected_indices: list, share_info: dict = None) -> dict:
        """转存选中的文件

        Args:
            surl: 分享 surl
            pwd: 提取码
            selected_indices: 选中的文件索引列表（对应 _list_share_files 返回的 files 列表）
            share_info: 可选的预获取分享信息 {uk, share_id, bdstoken, share_url, files}，避免重复请求
        """
        try:
            # 如果 share_info 提供了分享信息，跳过重新列出；否则先列出文件获取 uk/share_id/bdstoken
            if share_info:
                all_files = share_info.get("files") or share_info.get("share_files")
                uk = share_info.get("uk")
                share_id = share_info.get("share_id")
                bdstoken = share_info.get("bdstoken", "")
                share_url = share_info.get("share_url", "")
                if not all_files or not uk or not share_id:
                    share_info = None  # 信息不完整，回退到重新列出
                    
            if not share_info:
                lr = self._list_share_files_sync(surl, pwd)
                if not lr.get("success"):
                    return lr
                all_files = lr["files"]
                uk = lr["uk"]
                share_id = lr["share_id"]
                bdstoken = lr["bdstoken"]
                share_url = lr["share_url"]

            # 筛选选中的文件
            selected = []
            for idx in selected_indices:
                if 0 <= idx < len(all_files):
                    selected.append(all_files[idx])

            if not selected:
                return {"success": False, "error": "没有选中任何文件"}

            fs_ids = [f["fs_id"] for f in selected]
            file_names = [f["name"] for f in selected]

            logger.info(f"[builtin] 转存 {len(fs_ids)} 个选中文件: {file_names}")

            # 创建 session 并设置 cookie
            with cffi_requests.Session(impersonate="chrome120") as s:
                cookies = self._parse_cookie_string(self._get_baidu_cookies())
                for k, v in cookies.items():
                    if v:
                        s.cookies.set(k, v)

                # 重新验证密码（transfer 需要验证后的 cookie）
                if pwd:
                    init_url = f"https://pan.baidu.com/share/init?surl={surl}"
                    params = {
                        "surl": surl,
                        "t": str(int(time.time() * 1000)),
                        "channel": "chunlei",
                        "web": "1",
                        "bdstoken": "null",
                        "clienttype": "0",
                        "app_id": "250528",
                    }
                    self._cffi_request(
                        s,
                        "POST",
                        "https://pan.baidu.com/share/verify",
                        params=params,
                        data={"pwd": pwd, "vcode": "", "vcode_str": ""},
                        headers={"Referer": init_url},
                        timeout=15,
                    )

                # 确保目标目录存在
                save_dir = self._get_save_dir()
                self._ensure_dir_exists(s, save_dir)

                # 调用 transfer API
                transfer_params = {
                    "shareid": str(share_id),
                    "from": str(uk),
                    "bdstoken": bdstoken if bdstoken else "null",
                    "channel": "chunlei",
                    "clienttype": "0",
                    "web": "1",
                    "app_id": "250528",
                }
                transfer_data = {
                    "fsidlist": json.dumps(fs_ids),
                    "path": save_dir,
                }
                transfer_headers = {
                    "X-Requested-With": "XMLHttpRequest",
                    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                    "Origin": "https://pan.baidu.com",
                    "Referer": share_url,
                }

                logger.info(f"[builtin] 转存到 {save_dir}")
                resp = self._cffi_request(
                    s,
                    "POST",
                    "https://pan.baidu.com/share/transfer",
                    params=transfer_params,
                    data=transfer_data,
                    headers=transfer_headers,
                    timeout=30,
                )
                result = resp.json()
                logger.info(f"[builtin] 转存结果: errno={result.get('errno')}")

                errno = result.get("errno", -1)

                if errno == 0:
                    transferred = []
                    for item in result.get("info", []):
                        if item.get("errno") == 0:
                            transferred.append(item.get("path", "").split("/")[-1])
                    file_names = transferred if transferred else file_names
                    return {
                        "success": True,
                        "files": file_names,
                        "save_dir": save_dir,
                    }
                elif errno in (4, 12, -33):
                    logger.info(f"[builtin] 文件已存在(errno={errno})")
                    return {
                        "success": True,
                        "files": file_names,
                        "save_dir": save_dir,
                        "existed": True,
                    }
                elif errno == -20:
                    return {"success": False, "error": "转存失败: 可能 Cookie 已过期，请更新 BDUSS/STOKEN"}
                elif errno == -130:
                    return {"success": False, "error": "转存失败: 分享已失效或被取消"}
                else:
                    partial = [item for item in result.get("info", []) if item.get("errno") == 0]
                    if partial:
                        file_names = [item.get("path", "").split("/")[-1] for item in partial]
                        return {"success": True, "files": file_names, "save_dir": save_dir}
                    return {"success": False, "error": f"转存失败 (errno={errno})"}

        except Exception as e:
            logger.exception(f"[builtin] 转存异常: {e}")
            return {"success": False, "error": str(e)}

    def _list_shared_dir_builtin(self, session, dir_path: str, uk: int, share_id: int) -> list:
        """列出分享目录中的文件（分页获取，最多 3 层深度）"""
        all_files = []
        page = 1
        while True:
            params = {
                "channel": "chunlei",
                "clienttype": "0",
                "web": "1",
                "page": str(page),
                "num": "100",
                "dir": dir_path,
                "t": str(random.random()),
                "uk": str(uk),
                "shareid": str(share_id),
                "desc": "1",
                "order": "other",
                "bdstoken": "null",
                "showempty": "0",
                "app_id": "250528",
            }
            try:
                resp = self._cffi_request(
                    session,
                    "GET",
                    "https://pan.baidu.com/share/list",
                    params=params,
                    timeout=15,
                )
                data = resp.json()
                if data.get("errno") != 0:
                    logger.warning(f"[builtin] 列出目录失败: {dir_path}, errno={data.get('errno')}")
                    break
                file_list = data.get("list", [])
                all_files.extend(file_list)
                if len(file_list) < 100:
                    break
                page += 1
                if page > 10:  # 安全限制，最多 1000 个文件
                    break
            except Exception as e:
                logger.warning(f"[builtin] 列出目录异常: {e}", exc_info=True)
                break
        return all_files

    def _get_bdstoken(self, session) -> str:
        """从百度网盘首页获取当前用户的 bdstoken"""
        try:
            resp = self._cffi_request(session, "GET", "https://pan.baidu.com/disk/home", timeout=15)
            html = resp.text
            m = re.search(r'bdstoken["\':\s]+([0-9a-f]{32})', html)
            if m:
                return m.group(1)
            # 尝试另一种格式
            m = re.search(r'"bdstoken":"?([0-9a-f]{32})"?', html)
            if m:
                return m.group(1)
        except Exception as e:
            logger.warning(f"[builtin] 获取 bdstoken 失败: {e}", exc_info=True)
        return ""

    def _ensure_dir_exists(self, session, dir_path: str):
        """确保网盘目录存在，逐级创建（类似 mkdir -p）"""
        if not dir_path or dir_path == "/":
            return

        # 先获取当前用户的 bdstoken
        bdstoken = self._get_bdstoken(session)

        parts = dir_path.strip("/").split("/")
        current = ""
        for part in parts:
            current = current + "/" + part
            # 尝试创建目录（已存在则忽略）
            try:
                # 方式1: 用 create 接口（不需要 bdstoken）
                params = {
                    "a": "mkdir",
                    "channel": "chunlei",
                    "web": "1",
                    "app_id": "250528",
                    "bdstoken": bdstoken or "null",
                    "clienttype": "0",
                }
                data = {"path": current, "isdir": "1"}
                resp = session.post(
                    "https://pan.baidu.com/api/filemanager",
                    params=params,
                    data=data,
                    timeout=10,
                )
                result = resp.json()
                errno = result.get("errno")
                # errno 0=成功, -8=目录已存在, 都算正常
                if errno in (0, -8):
                    logger.info(f"[builtin] 目录就绪: {current}")
                elif errno == 2 and bdstoken:
                    # bdstoken 无效，尝试用 create 接口
                    logger.info(f"[builtin] filemanager 失败(errno=2)，尝试 create 接口: {current}")
                    resp2 = session.post(
                        "https://pan.baidu.com/api/create",
                        params={"a": "mkdir", "channel": "chunlei", "web": "1", "app_id": "250528", "clienttype": "0"},
                        data={"path": current, "isdir": "1"},
                        timeout=10,
                    )
                    result2 = resp2.json()
                    if result2.get("errno") in (0, -8):
                        logger.info(f"[builtin] 目录就绪(create): {current}")
                    else:
                        logger.warning(f"[builtin] 创建目录失败: {current}, errno={result2.get('errno')}")
                else:
                    logger.warning(f"[builtin] 创建目录失败: {current}, errno={errno}")
            except Exception as e:
                logger.warning(f"[builtin] 创建目录异常: {current}, {e}", exc_info=True)

    async def _get_dlinks(self, search_dirs: list, file_names: list = None) -> list:
        loop = asyncio.get_running_loop()

        return await loop.run_in_executor(
            None, self._get_dlinks_sync, search_dirs, file_names
        )

    # ---- 移动文件夹 ----

    async def _move_single_dir(self, from_dir: str, to_dir: str) -> bool:
        """移动单个目录到目标目录"""
        if not self._get_openlist_url() or not self._get_openlist_user():
            logger.warning("[move] 未配置 OpenList，跳过移动")
            return False

        try:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(
                None, self._move_single_dir_sync, from_dir, to_dir
            )
        except Exception as e:
            logger.exception(f"[move] _move_single_dir 失败: {e}")
            return False

    def _openlist_login_sync(self, session) -> tuple:
        """用已有 session 登录 OpenList，返回 (headers, pan_prefix) 或 (None, None)"""
        try:
            login_resp = session.post(
                f"{self._get_openlist_url()}/api/auth/login",
                json={"username": self._get_openlist_user(), "password": self._get_openlist_pass()},
                allow_redirects=False,
                timeout=15,
            )
            admin_token = login_resp.json().get("data", {}).get("token", "")
            if not admin_token:
                logger.error("[move] OpenList 登录失败")
                return None, None
            return {"Authorization": admin_token}, self._get_openlist_pan_path()
        except Exception as e:
            logger.exception(f"[move] OpenList 登录异常: {e}")
            return None, None

    def _move_single_dir_sync(self, from_dir: str, to_dir: str) -> bool:
        """同步移动单个目录"""
        try:
            with cffi_requests.Session(impersonate="chrome120") as s:
                headers, pan_prefix = self._openlist_login_sync(s)
                if not headers:
                    return False

                # 获取源目录里的文件
                src_path = f"{pan_prefix}{from_dir}"
                resp = s.post(
                    f"{self._get_openlist_url()}/api/fs/list",
                    headers=headers,
                    json={
                        "path": src_path,
                        "page": 1,
                        "per_page": 100,
                        "refresh": True,
                    },
                    timeout=10,
                )
                data = resp.json()

                if data.get("code") != 200:
                    logger.error(f"[move] 获取目录失败: {data}")
                    return False

                files = [
                    f.get("name") for f in (data.get("data", {}).get("content") or [])
                ]

                if not files:
                    logger.info(f"[move] 目录为空: {from_dir}")
                    return True

                logger.info(f"[move] 移动 {from_dir} -> {to_dir}, 文件: {files}")

                # 创建目标子目录
                folder_name = from_dir.rstrip("/").split("/")[-1]
                dst_path = f"{pan_prefix}{to_dir}/{folder_name}"
                s.post(
                    f"{self._get_openlist_url()}/api/fs/mkdir",
                    headers=headers,
                    json={"path": dst_path},
                    timeout=10,
                )

                # 移动文件
                move_resp = s.post(
                    f"{self._get_openlist_url()}/api/fs/move",
                    headers=headers,
                    json={"src_dir": src_path, "dst_dir": dst_path, "names": files},
                    timeout=30,
                )
                result = move_resp.json()
                logger.info(f"[move] 移动结果: {result}")

                if result.get("code") == 200:
                    # 删除源目录（从正确的父目录中删除，并递归清理空目录）
                    parts = from_dir.strip("/").split("/")
                    # 从最深目录向上逐级删除空目录
                    for i in range(len(parts), 0, -1):
                        parent = "/" + "/".join(parts[: i - 1]) if i > 1 else ""
                        name = parts[i - 1]
                        parent_path = pan_prefix + parent
                        s.post(
                            f"{self._get_openlist_url()}/api/fs/remove",
                            headers=headers,
                            json={"dir": parent_path, "names": [name]},
                            timeout=10,
                        )
                        logger.info(f"[move] 删除目录: {parent_path}/{name}")
                    return True

                return False

        except Exception as e:
            logger.exception(f"[move] 移动失败: {e}")
            return False

    async def _move_folder(self, from_dir: str, to_dir: str) -> bool:
        """用 OpenList API 移动整个文件夹"""
        if not self._get_openlist_url() or not self._get_openlist_user():
            logger.warning("[move] 未配置 OpenList，跳过移动")
            return False

        try:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(
                None, self._move_folder_sync, from_dir, to_dir
            )
        except Exception as e:
            logger.exception(f"[move] 移动失败: {e}")
            return False

    def _move_folder_sync(self, from_dir: str, to_dir: str) -> bool:
        """扫描百度网盘找最近创建的 sharelink 文件夹并移动"""
        try:
            with cffi_requests.Session(impersonate="chrome120") as s:

                headers, pan_prefix = self._openlist_login_sync(s)
                if not headers:
                    return False

                # 扫描百度网盘根目录，找最近的 sharelink 文件夹
                resp = s.post(
                    f"{self._get_openlist_url()}/api/fs/list",
                    headers=headers,
                    json={
                        "path": f"{pan_prefix}/",
                        "page": 1,
                        "per_page": 100,
                        "refresh": True,
                    },
                    timeout=10,
                )
                data = resp.json()

                if data.get("code") != 200:
                    logger.error(f"[move] 获取根目录失败: {data}")
                    return False

                content_list = data.get("data", {}).get("content") or []

                # 找所有 sharelink 开头的文件夹
                sharelink_dirs = []
                for item in content_list:
                    name = item.get("name", "")
                    if name.startswith("sharelink") and item.get("is_dir"):
                        sharelink_dirs.append(
                            {"name": name, "modified": item.get("modified", 0)}
                        )

                if not sharelink_dirs:
                    logger.info("[move] 没有找到 sharelink 文件夹，文件可能已在目标目录")
                    return True

                # 按修改时间排序，找最近的
                sharelink_dirs.sort(key=lambda x: x["modified"], reverse=True)
                newest_dir = sharelink_dirs[0]

                logger.info(
                    f"[move] 找到最新 sharelink 文件夹: {newest_dir['name']} (修改时间: {newest_dir['modified']})"
                )

                # 移动这个文件夹到目标目录
                src_path = f"{pan_prefix}/{newest_dir['name']}"
                dst_path = f"{pan_prefix}{to_dir}/{newest_dir['name']}"

                logger.info(f"[move] 移动: {src_path} -> {dst_path}")

                # 获取源目录里的所有文件
                resp2 = s.post(
                    f"{self._get_openlist_url()}/api/fs/list",
                    headers=headers,
                    json={"path": src_path, "page": 1, "per_page": 100, "refresh": True},
                    timeout=10,
                )
                data2 = resp2.json()

                files = [
                    f.get("name") for f in (data2.get("data", {}).get("content") or [])
                ]

                if not files:
                    logger.warning("[move] 源目录为空")
                    return False

                logger.info(f"[move] 源目录文件: {files}")

                # 创建目标子目录
                s.post(
                    f"{self._get_openlist_url()}/api/fs/mkdir",
                    headers=headers,
                    json={"path": dst_path},
                    timeout=10,
                )

                # 移动所有文件
                move_resp = s.post(
                    f"{self._get_openlist_url()}/api/fs/move",
                    headers=headers,
                    json={"src_dir": src_path, "dst_dir": dst_path, "names": files},
                    timeout=30,
                )
                result = move_resp.json()
                logger.info(f"[move] 移动结果: {result}")

                code = result.get("code")
                msg = result.get("message", "")
                if code == 200:
                    # 删除空的源目录
                    s.post(
                        f"{self._get_openlist_url()}/api/fs/remove",
                        headers=headers,
                        json={"dir": f"{pan_prefix}", "names": [newest_dir["name"]]},
                        timeout=10,
                    )
                    logger.info(f"[move] 已删除源目录: {newest_dir['name']}")
                    return True
                if "exists" in msg:
                    logger.info(f"[move] 文件已存在，跳过移动")
                    # 文件已存在说明之前移过了，也删除源目录
                    s.post(
                        f"{self._get_openlist_url()}/api/fs/remove",
                        headers=headers,
                        json={"dir": f"{pan_prefix}", "names": [newest_dir["name"]]},
                        timeout=10,
                    )
                    return True
                return False

        except Exception as e:
            logger.exception(f"[move] 移动失败: {e}")
            return False

    # ==================== 下载器推送（Motrix / aria2 RPC） ====================

    def _can_push(self, ev: AstrMessageEvent) -> bool:
        """推送白名单检查：仅 push_whitelist 中的会话可触发推送"""
        push_whitelist = self._get_push_whitelist()
        if not push_whitelist:
            return False
        return ev.session_id in push_whitelist

    def _get_bduss(self) -> str:
        """从 baidu_cookies 提取 BDUSS（推送下载器时需要，配合 UA 实现会员满速）"""
        cookies = self._parse_cookie_string(self._get_baidu_cookies())
        return cookies.get("BDUSS", "")

    async def _do_push(self, ev: AstrMessageEvent, dlinks: list):
        """推送确认后的执行入口"""
        yield ev.plain_result("🚀 推送到下载器中...")
        push_msg = await self._push_downloaders(dlinks)
        yield ev.plain_result(push_msg)

    async def _push_downloaders(self, dlinks: list) -> str:
        """把直链推送到 Motrix（aria2 RPC），返回结果文本

        推送时携带 User-Agent + BDUSS Cookie（会员不限速关键）
        """
        bduss = self._get_bduss()
        if not bduss:
            return (
                "⚠️ 未找到 BDUSS Cookie，无法推送\n"
                "（会员满速下载需要携带 UA + BDUSS Cookie，请检查 baidu_cookies 配置）"
            )
        if not self._get_motrix_rpc_url():
            return (
                "⚠️ 未配置 Motrix\n"
                "请在设置中配置 motrix_rpc_url（如 http://127.0.0.1:16800/jsonrpc）"
            )

        results = []
        # 非本机 RPC 且未设置密钥时，BDUSS 将明文经过网络传输，给出警告
        rpc_url = self._get_motrix_rpc_url().lower()
        is_local = any(
            h in rpc_url for h in ("//127.0.0.1", "//localhost", "//[::1]")
        )
        if not is_local and not self._get_motrix_rpc_token():
            logger.warning(
                "[push] Motrix RPC 地址非本机且未设置密钥，BDUSS 将明文过网，"
                "建议配置 motrix_rpc_token 或改用 127.0.0.1"
            )
            results.append(
                "⚠️ Motrix RPC 地址非本机且未设置密钥，BDUSS Cookie 将明文经过网络。\n"
                "建议在 Motrix 设置 RPC 密钥并填入 motrix_rpc_token，或改用 127.0.0.1 地址"
            )

        for dl in dlinks:
            name = dl["name"]
            url = dl["dlink"]
            ok, err = await self._push_motrix(name, url, bduss)
            icon = "✅" if ok else "❌"
            err_text = err or "已添加任务"
            results.append(f"📄 {name}\n{icon} Motrix: {err_text}")

        return "🚀 推送结果：\n\n" + "\n\n".join(results)

    @staticmethod
    def _sanitize_filename(name: str) -> str:
        """净化文件名：去除路径分隔符等危险字符，防止 aria2 out 选项越界写入"""
        cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", str(name)).strip(". ")
        return cleaned or "download"

    async def _push_motrix(self, filename: str, url: str, bduss: str) -> tuple:
        """推送到 Motrix（aria2 JSON-RPC），带 UA + BDUSS Cookie"""
        headers = [
            f"User-Agent: {self._PUSH_UA}",
            f"Cookie: BDUSS={bduss}",
        ]
        options = {"out": self._sanitize_filename(filename), "header": headers}
        if self._get_motrix_download_dir():
            options["dir"] = self._get_motrix_download_dir()
        params = [[url], options]
        if self._get_motrix_rpc_token():
            params.insert(0, f"token:{self._get_motrix_rpc_token()}")
        payload = {
            "id": str(int(time.time() * 1000)),
            "jsonrpc": "2.0",
            "method": "aria2.addUri",
            "params": params,
        }
        try:
            async with aiohttp.ClientSession() as sess:
                async with sess.post(
                    self._get_motrix_rpc_url(),
                    json=payload,
                    timeout=15,
                ) as resp:
                    data = await resp.json(content_type=None)
            if data.get("result"):
                return True, ""
            err = data.get("error", {})
            msg = err.get("message", "") if isinstance(err, dict) else str(err)
            return False, f"RPC 错误: {msg or data}"
        except Exception as e:
            return False, f"连接失败: {e}"

    # ==================== 直链站一次性验证码（合并自 astrbot_plugin_webdl） ====================

    def _otp_configured(self) -> bool:
        return bool(self._get_web_base_url() and self._get_web_api_key())

    @filter.command("bdl")
    async def cmd_bdl(self, event: AstrMessageEvent):
        """生成直链站一次性验证码：/bdl [数量] [备注]；/bdl 查询 等价 /bdl查询"""
        if self._strip_otp_cmd(event.message_str).strip() == "查询":
            async for msg in self._handle_otp_list(event):
                yield msg
            return
        async for msg in self._handle_otp_generate(event, event.message_str):
            yield msg

    @filter.command("bdl查询")
    async def cmd_bdl_list(self, event: AstrMessageEvent):
        """查询直链站最近验证码：/bdl查询"""
        async for msg in self._handle_otp_list(event):
            yield msg

    async def _handle_otp_generate(self, event: AstrMessageEvent, text: str):
        """生成直链站一次性验证码：检查白名单 → 检查配置 → 解析参数 → 请求 → 回复。"""
        allowed, warn = self._check_allow_session(event)
        if not allowed:
            if warn:
                yield event.plain_result(warn)
            return
        if not self._otp_configured():
            yield event.plain_result(
                "⚠️ 直链站验证码功能未配置完成：请在设置中填写 web_base_url 和 web_api_key"
            )
            return
        count, note = self._parse_otp_args(text)
        params: dict = {"count": count}
        if note:
            params["note"] = note
        body, error = await self._otp_api_call(
            "POST", self._get_web_base_url() + "/api/bot/otp", params
        )
        if error:
            yield event.plain_result(error)
            return

        codes = [str(c) for c in body.get("codes", [])]
        ttl = self._otp_to_int(body.get("ttl_minutes"), 60)
        tip = str(body.get("tip", "")).strip()
        if not codes:
            yield event.plain_result("❌ 网站返回数据异常（codes 为空）")
            return
        site = self._get_web_site_url().rstrip("/")
        lines = ["━━━━━━━━━━━━━━━━", "🎫 一次性提取验证码", "━━━━━━━━━━━━━━━━"]
        for i, code in enumerate(codes, 1):
            lines.append(f"  {i}. {code}")
        lines.append(f"⏱ 有效期 {ttl} 分钟 · 每码限用 1 次")
        lines.append("")
        lines.append("📖 使用步骤：")
        lines.append(f"  1️⃣ 打开 {site}")
        lines.append("  2️⃣ 选「验证码登录」")
        lines.append("  3️⃣ 粘贴上面的验证码")
        lines.append("  4️⃣ 粘贴网盘分享链接 → 选文件 → 提取")
        lines.append("")
        lines.append("🚀 提取完成后可在页面一键推送到 Motrix/aria2 满速下载，或用 API 下载（≤100MB）")
        if tip:
            lines.append(f"💬 {tip}")
        yield event.plain_result("\n".join(lines))

    async def _handle_otp_list(self, event: AstrMessageEvent):
        """查询直链站最近验证码（码、状态、过期时间），最多显示 10 条。"""
        allowed, warn = self._check_allow_session(event)
        if not allowed:
            if warn:
                yield event.plain_result(warn)
            return
        if not self._otp_configured():
            yield event.plain_result(
                "⚠️ 直链站验证码功能未配置完成：请在设置中填写 web_base_url 和 web_api_key"
            )
            return
        body, error = await self._otp_api_call(
            "GET", self._get_web_base_url() + "/api/bot/otp/list"
        )
        if error:
            yield event.plain_result(error)
            return

        otps = body.get("otps", [])
        if not otps:
            yield event.plain_result("📭 暂无验证码记录")
            return
        now = int(time.time())
        shown = otps[: self._OTP_MAX_LIST]
        lines = [f"📋 最近 {len(shown)} 个验证码："]
        for o in shown:
            code = str(o.get("code", ""))
            status = self._otp_status(o, now)
            expires_at = self._otp_to_int(o.get("expires_at"))
            expires = (
                time.strftime("%m-%d %H:%M", time.localtime(expires_at))
                if expires_at
                else "未知"
            )
            note = str(o.get("note", "")).strip()
            suffix = f"（{note}）" if note else ""
            lines.append(f"{code} | {status} | 过期 {expires}{suffix}")
        yield event.plain_result("\n".join(lines))

    @staticmethod
    def _strip_otp_cmd(text: str) -> str:
        """去掉开头的 bdl / bdl查询 指令词（command 过滤器可能剥离也可能保留，双保险）。"""
        parts = text.split(None, 1)
        if parts and parts[0].lower().lstrip("/") in ("bdl", "bdl查询"):
            return parts[1] if len(parts) > 1 else ""
        return text

    def _parse_otp_args(self, text: str) -> tuple[int, str]:
        """解析数量与备注，返回 (count, note)。"""
        rest = self._strip_otp_cmd(text).replace("生成验证码", " ", 1)
        parts = rest.split()
        count = 1
        note_parts: list[str] = []
        if parts and parts[0].isdigit():
            count = int(parts[0])
            note_parts = parts[1:]
        else:
            note_parts = parts
        count = max(1, min(self._OTP_MAX_CODES, count))
        note = " ".join(note_parts)[:100]
        return count, note

    def _otp_headers(self) -> dict:
        return {"X-API-Key": self._get_web_api_key()}

    async def _otp_api_call(
        self, method: str, url: str, params: dict | None = None
    ) -> tuple[dict, str | None]:
        """请求直链站 Bot API，返回 (body, error)。"""
        try:
            timeout = aiohttp.ClientTimeout(total=self._OTP_TIMEOUT_SECONDS)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.request(
                    method, url, headers=self._otp_headers(), params=params
                ) as resp:
                    if resp.status == 401:
                        return {}, "❌ API Key 不匹配：请核对网站 config.json 的 bot_api_key 与插件配置"
                    body = await resp.json(content_type=None)
                    if resp.status != 200:
                        return {}, f"❌ 网站 API 异常（HTTP {resp.status}）：{body}"
                    return (body if isinstance(body, dict) else {}), None
        except (asyncio.TimeoutError, aiohttp.ClientError) as e:
            logger.warning(f"直链站验证码请求失败 {url}: {e!r}")
            return {}, f"❌ 无法连接网站 {url}，请确认网站在运行"
        except Exception:
            logger.exception("直链站验证码请求出现未知异常")
            return {}, "❌ 请求网站时发生未知错误，详见 AstrBot 日志"

    @staticmethod
    def _otp_to_int(value, default: int = 0) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _otp_status(o: dict, now: int) -> str:
        used_at = BaiduCurlPlugin._otp_to_int(o.get("used_at"))
        if used_at:
            return "已用"
        if BaiduCurlPlugin._otp_to_int(o.get("expires_at")) <= now:
            return "已过期"
        return "未用"

