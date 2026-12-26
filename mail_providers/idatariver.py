"""iDataRiver 临时邮箱 provider（apiok.us /api/cbea）。

接口文档：https://www.idatariver.com/project/temp-mail-api-cbea
  - GET /generate/v1?apikey=xxx        随机生成一个临时邮箱（当前仅 uselesss.org 域）
  - GET /messages/v1?apikey=xxx&id=..  拉取该邮箱的邮件列表（id 来自 generate 响应）
  - GET /message/detail/v1?apikey=xxx&id=..  取单封邮件的正文详情

响应统一信封 {"code", "credits", "result", "msg", "tip"}：
  - HTTP 状态恒为 200，code==0 才算成功
  - 1000（内部错误）/ 1003（繁忙）可重试；1002/1004/1005 不可重试

能力：pooled=False（自己造地址，不走号池）
      ephemeral=True（每次新地址 → Muse 永远当新号）
"""
from __future__ import annotations

import json as _json
import logging
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Optional

from .base import (
    ConfigField,
    MailProvider,
    MailProviderError,
    extract_otp,
    register,
)

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://apiok.us/api/cbea"

# 信封 code：0 成功；1000/1003 值得重试；其余不可重试
_RETRYABLE_CODES = {1000, 1003}


def _parse_dt(raw: Any) -> Optional[float]:
    """把邮件时间字段解析成 epoch 秒；解析不出来返回 None（保守当旧信）。

    实测 messages 接口的 time 字段直接是 epoch 秒数（如 1798259106），
    日期字符串反而少见 —— 纯数字直接当秒数。
    """
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    s = str(raw).strip()
    if s.isdigit():
        return float(s)
    s = s.replace("T", " ").replace("Z", "")
    s = s.split(".")[0].split("+")[0]
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s, fmt)
            return dt.replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
    return None


# 163.com 等国内邮箱正文内联 CSS 里的颜色函数，会产出 6 位数字串
# （oklab(0.952693 …)），extract_otp 的 6 位正则会误命中 —— 提码前先剔除。
_RE_CSS_COLOR = re.compile(r"(?i)\b(?:oklab|lab|lch|rgb|rgba|hsl|hsla)\s*\([^)]*\)")


def _sanitize_body(body: str) -> str:
    """剔除 CSS 颜色函数等噪声后再提 OTP，避免 oklab(0.952693) 之类的假码。"""
    return _RE_CSS_COLOR.sub(" ", body or "")


@register
class IDataRiverMailProvider(MailProvider):
    """iDataRiver 临时邮箱：自动生成地址 → 注册时自动轮询收件箱与正文找验证码。"""

    kind = "idatariver"
    display_name = "iDataRiver 临时邮箱"
    pooled = False          # 地址自己造，无限，不走号池
    ephemeral = True        # 每次新地址 → Muse 永远当新号

    line_segments = 0       # 不支持导入
    import_hint = ""
    import_placeholder = ""

    config_fields = [
        ConfigField(
            "idr_apikey", "API Keys（每行一个）",
            type="secret",
            placeholder="idr_***",
            help="iDataRiver 控制台复制的 apikey，每行一个；批量注册时自动轮流使用，可任意添加数量",
        ),
        ConfigField(
            "idr_base_url", "接口地址",
            placeholder=DEFAULT_BASE_URL,
            help=f"默认 {DEFAULT_BASE_URL}，一般不用改",
        ),
    ]

    def __init__(self, apikey: str = "", base_url: str = ""):
        keys = [k.strip() for k in (apikey or "").splitlines() if k.strip()]
        if not keys:
            raise ValueError("idatariver apikey 不能为空（每行一个）")
        self._keys = keys
        self._key_idx = 0
        self._key_lock = threading.Lock()
        self.apikey = keys[0]          # 兼容旧代码/日志展示
        self.base_url = (base_url or DEFAULT_BASE_URL).strip().rstrip("/")
        self._mailbox_id: str = ""      # generate 返回的邮箱 id（messages 接口要用）
        self._seen_msg_ids: set[str] = set()
        self._rng = secrets.SystemRandom()

    def _next_key(self) -> str:
        """轮换取下一个 apikey（线程安全，批量并发时自动分摊到多个 key）。"""
        with self._key_lock:
            k = self._keys[self._key_idx % len(self._keys)]
            self._key_idx += 1
            return k

    # ──────────────────────── 构造入口 ────────────────────────

    @classmethod
    def from_config(cls, settings: dict, account: Optional[dict] = None):
        apikey = (settings.get("idr_apikey") or "").strip()
        base_url = (settings.get("idr_base_url") or "").strip()
        if not apikey:
            raise RuntimeError(
                "iDataRiver 临时邮箱未配置（缺 apikey），请去「邮箱配置」Tab 填写"
            )
        return cls(apikey=apikey, base_url=base_url)

    # ──────────────────────── HTTP 工具 ────────────────────────

    def _request(self, path: str, params: dict, timeout: int = 20, retries: int = 2):
        """GET 请求信封接口。code 为 1000/1003 时退避重试。"""
        params = dict(params or {})
        params["apikey"] = self._next_key()
        url = f"{self.base_url}{path}?" + urllib.parse.urlencode(params)

        last_err = ""
        for attempt in range(retries + 1):
            try:
                req = urllib.request.Request(url, headers={
                    "accept": "application/json, text/plain, */*",
                    "user-agent": "Mozilla/5.0 (muse-register)",
                })
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    body = r.read().decode("utf-8", errors="replace")
                data = _json.loads(body)
                code = data.get("code")
                if code == 0:
                    return data
                last_err = f"code={code} msg={data.get('msg') or ''}"
                logger.debug(f"[idatariver] {path} 非成功响应: {last_err} credits={data.get('credits')}")
                if code not in _RETRYABLE_CODES:
                    raise MailProviderError(
                        f"iDataRiver {path} 失败: {last_err}", fatal=True
                    )
            except urllib.error.HTTPError as e:
                last_err = f"HTTP {e.code}"
                logger.debug(f"[idatariver] {path} HTTP 错误: {last_err}")
            except Exception as e:
                last_err = str(e)[:160]
                logger.debug(f"[idatariver] {path} 请求异常: {last_err}")

            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
        raise MailProviderError(
            f"iDataRiver {path} 重试耗尽: {last_err}", fatal=False
        )

    # ──────────────────────── 公共 API ────────────────────────

    def create_mailbox(self) -> str:
        """GET /generate/v1：随机生成一个临时邮箱，缓存邮箱 id 供后续收信。"""
        data = self._request("/generate/v1", {"type": "*"})
        result = data.get("result") or {}
        if not isinstance(result, dict):
            raise MailProviderError(f"iDataRiver generate 响应异常: {str(data)[:200]}", fatal=True)

        email = (
            result.get("email")
            or result.get("address")
            or result.get("mailbox")
            or ""
        ).strip()
        if not email:
            raise MailProviderError(
                f"iDataRiver generate 响应缺邮箱字段: {str(result)[:200]}", fatal=True
            )

        # 邮箱 id：messages 接口按 id 拉列表，字段名未知就多取几个候选
        self._mailbox_id = str(
            result.get("id")
            or result.get("mailbox_id")
            or result.get("address_id")
            or result.get("addressId")
            or ""
        ).strip()
        self._seen_msg_ids = set()
        logger.info(f"[idatariver] 创建邮箱: {email} (id={self._mailbox_id or 'NONE'})")
        return email

    def _list_messages(self) -> list[dict]:
        """GET /messages/v1：拉当前邮箱的邮件列表。"""
        if not self._mailbox_id:
            raise MailProviderError("iDataRiver 未持有邮箱 id，无法拉邮件列表", fatal=True)
        data = self._request("/messages/v1", {"id": self._mailbox_id})
        result = data.get("result")
        if isinstance(result, list):
            return result
        if isinstance(result, dict):
            for key in ("messages", "mails", "items", "data", "list"):
                if isinstance(result.get(key), list):
                    return result[key]
        logger.debug(f"[idatariver] messages 响应结构未知: {str(data)[:200]}")
        return []

    def _message_body(self, msg_id: str) -> str:
        """GET /message/detail/v1：取单封邮件正文。"""
        data = self._request("/message/detail/v1", {"id": msg_id})
        result = data.get("result") or {}
        if not isinstance(result, dict):
            return ""
        for key in ("body", "text", "content", "html", "raw", "text_content"):
            v = result.get(key)
            if isinstance(v, str) and v.strip():
                return v
        return str(result)[:4000]

    @staticmethod
    def _msg_epoch(msg: dict) -> Optional[float]:
        for key in ("created_at", "received_at", "date", "time", "timestamp"):
            if msg.get(key):
                return _parse_dt(msg.get(key))
        return None

    def wait_for_otp(
        self,
        email_addr: str,
        timeout: int = 120,
        issued_after: Optional[float] = None,
    ) -> str:
        """轮询收件箱：列表里出现新邮件 → 立刻请求正文 → 提取验证码。

        - 首拍快照：进来时已躺着的邮件全部标记 seen，避免旧信污染
        - issued_after 之后的信即使已落地也照认（信可能抢在等待前到达）
        - 列表接口拿不到时间戳时退化为纯 id 增量
        """
        timeout = max(int(timeout or 45), 15)
        deadline = time.time() + timeout
        logger.info(f"[idatariver] 等待 OTP -> {email_addr} (timeout={timeout}s)")

        # 首拍快照
        try:
            for m in self._list_messages():
                mid = self._msg_id(m)
                if mid:
                    self._seen_msg_ids.add(mid)
        except Exception as e:
            logger.warning(f"[idatariver] 初始邮件列表拉取异常: {e}")

        poll_n = 0
        while time.time() < deadline:
            poll_n += 1
            try:
                for m in self._list_messages():
                    mid = self._msg_id(m)
                    if not mid or mid in self._seen_msg_ids:
                        continue
                    self._seen_msg_ids.add(mid)

                    if issued_after is not None:
                        ts = self._msg_epoch(m)
                        if ts is not None and ts < issued_after - 2:
                            continue  # 旧信，不认

                    # 新邮件 → 请求正文找验证码
                    # detail 接口返回的是纯正文（无 MIME 头），必须跳过
                    # 「\r\n\r\n 之前当 header」的切分，否则整封被丢
                    body = self._message_body(mid)
                    otp = extract_otp(
                        _sanitize_body(body), skip_header_cut=True
                    )
                    if otp:
                        logger.info(
                            f"[idatariver] ✅ OTP={otp} (msg={mid}, "
                            f"第 {poll_n} 次轮询, body_len={len(body)})"
                        )
                        return otp
                    logger.debug(
                        f"[idatariver] msg={mid} 正文未命中 OTP "
                        f"(keys={list(m.keys())[:8]})"
                    )
            except MailProviderError as e:
                if e.fatal:
                    raise
                logger.warning(f"[idatariver] 轮询异常（吃掉重试）: {e}")
            except Exception as e:
                logger.warning(f"[idatariver] 轮询异常（吃掉重试）: {e}")

            # 接口限流 qpm=5（每分钟 5 次），轮询间隔必须 ≥12s，否则 code=1003 限流
            time.sleep(12)

        raise TimeoutError(f"IDataRiver OTP timeout {timeout}s for {email_addr}")

    @staticmethod
    def _msg_id(m: dict) -> str:
        """消息 id：字段名未知就多取几个候选。"""
        for key in ("id", "message_id", "mid", "uid", "_id"):
            v = m.get(key)
            if v not in (None, ""):
                return str(v)
        return ""

    # ──────────────────────── 自检 ────────────────────────

    def self_test(self) -> dict:
        """WebUI「测试」按钮：真实生成一个邮箱验证连通性。"""
        try:
            email = self.create_mailbox()
            return {"ok": True, "message": f"连接成功，测试邮箱: {email}"}
        except Exception as e:
            return {"ok": False, "message": str(e)}
