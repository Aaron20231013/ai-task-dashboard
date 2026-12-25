import hashlib
import hmac
import ipaddress
import logging
import math
import secrets
import threading
import time
from collections import deque
from datetime import timedelta
from typing import Deque, Dict, Optional, Tuple

from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.config import (
    LOGIN_LOCKOUT_SECONDS,
    LOGIN_MAX_FAILS_PER_IP,
    LOGIN_MAX_FAILS_PER_USER,
    LOGIN_WINDOW_SECONDS,
    REGISTER_MAX_PER_IP,
    WEB_TOKEN_DAYS,
)
from app.database import get_db
from app.models import AuthToken, User, utcnow

PBKDF2_ROUNDS = 240_000
# 最近使用时间只在间隔超过这么久时才回写，避免每个请求都写库
TOUCH_INTERVAL = timedelta(minutes=10)


_TRUSTED_PROXY_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


def _normalize_ip(raw: str) -> Optional[str]:
    """校验并规范化 IP 地址字符串（自动解包 IPv4-mapped IPv6），非法返回 None"""
    val = (raw or "").strip()
    if not val or len(val) > 64:
        return None
    try:
        addr = ipaddress.ip_address(val)
        if getattr(addr, "ipv4_mapped", None) is not None:
            addr = addr.ipv4_mapped
        return str(addr)
    except ValueError:
        return None


def _is_trusted_proxy(host: str) -> bool:
    """仅当直连对端为回环、RFC1918/ULA 私网（如 Docker 桥接/本机 Nginx）或测试客户端时信任 X-Real-IP"""
    h = (host or "").strip().lower()
    if not h:
        return False
    if h in ("localhost", "testclient"):
        return True
    try:
        addr = ipaddress.ip_address(h)
        if getattr(addr, "ipv4_mapped", None) is not None:
            addr = addr.ipv4_mapped
        return any(addr in net for net in _TRUSTED_PROXY_NETS)
    except ValueError:
        return False


def client_ip_from_request(request: Request) -> str:
    """提取客户端真实 IP：直连来自可信反向代理时读取其覆盖写入的合法 X-Real-IP，否则取直连 socket 地址"""
    peer = (request.client.host if request.client and request.client.host else "").strip()
    if _is_trusted_proxy(peer):
        real_ip = (request.headers.get("x-real-ip") or "").strip()
        if real_ip:
            first_ip = real_ip.split(",")[0].strip()
            normalized = _normalize_ip(first_ip)
            if normalized:
                return normalized
    norm_peer = _normalize_ip(peer)
    if norm_peer:
        return norm_peer
    clean_peer = "".join(ch for ch in peer if 32 <= ord(ch) < 127)[:64]
    return clean_peer or "unknown"


class LoginRateLimiter:
    """基于滑动窗口与临时锁定的内存登录/注册防爆破限流器（线程安全，带惰性淘汰防内存增长）"""

    def __init__(
        self,
        window_seconds: int = LOGIN_WINDOW_SECONDS,
        lockout_seconds: int = LOGIN_LOCKOUT_SECONDS,
        max_fails_per_user: int = LOGIN_MAX_FAILS_PER_USER,
        max_fails_per_ip: int = LOGIN_MAX_FAILS_PER_IP,
        max_register_per_ip: int = REGISTER_MAX_PER_IP,
    ) -> None:
        self.window_seconds = window_seconds
        self.lockout_seconds = lockout_seconds
        self.max_fails_per_user = max_fails_per_user
        self.max_fails_per_ip = max_fails_per_ip
        self.max_register_per_ip = max_register_per_ip
        self._lock = threading.Lock()
        self._user_fails: Dict[Tuple[str, str], Deque[float]] = {}
        self._ip_fails: Dict[str, Deque[float]] = {}
        self._register_hits: Dict[str, Deque[float]] = {}
        self._locked_until: Dict[Tuple[str, str], float] = {}
        self._last_gc_at: Optional[float] = None

    def reset(self) -> None:
        with self._lock:
            self._user_fails.clear()
            self._ip_fails.clear()
            self._register_hits.clear()
            self._locked_until.clear()
            self._last_gc_at = None

    def _prune_deque(self, dq: Deque[float], now: float) -> None:
        cutoff = now - self.window_seconds
        while dq and dq[0] <= cutoff:
            dq.popleft()

    _MAX_TRACKED_KEYS = 5000
    _GC_INTERVAL_SECONDS = 30.0

    def _gc_if_needed(self, now: float) -> None:
        stores = (self._user_fails, self._ip_fails, self._register_hits, self._locked_until)
        total = sum(len(s) for s in stores)
        if total < 2000:
            return
        max_store = max(len(s) for s in stores)
        if (
            max_store < self._MAX_TRACKED_KEYS + 500
            and self._last_gc_at is not None
            and (now - self._last_gc_at) < self._GC_INTERVAL_SECONDS
        ):
            return
        self._last_gc_at = now
        for store in (self._user_fails, self._ip_fails, self._register_hits):
            stale = []
            for k, dq in store.items():
                self._prune_deque(dq, now)
                if not dq:
                    stale.append(k)
            for k in stale:
                store.pop(k, None)
        expired_locks = [k for k, until in self._locked_until.items() if until <= now]
        for k in expired_locks:
            self._locked_until.pop(k, None)
        # 分布式突发泛洪兜底：若清理后键数仍超过上限，淘汰最旧条目防止内存无界增长
        for store in (self._user_fails, self._ip_fails, self._register_hits, self._locked_until):
            while len(store) > self._MAX_TRACKED_KEYS:
                store.pop(next(iter(store)), None)

    def check_login_allowed(self, ip: str, username: str) -> Optional[int]:
        """检查是否处于锁定期；被锁定时返回剩余秒数 Retry-After，否则返回 None"""
        now = time.monotonic()
        user_key = (ip, (username or "").strip().lower())
        ip_key = (ip, "*")
        with self._lock:
            rem = 0.0
            for k in (user_key, ip_key):
                until = self._locked_until.get(k)
                if until is not None:
                    if until > now:
                        rem = max(rem, until - now)
                    else:
                        self._locked_until.pop(k, None)
            if rem > 0:
                return max(1, int(math.ceil(rem)))
            return None

    def record_login_failure(self, ip: str, username: str) -> Optional[int]:
        """记录一次登录失败；触发锁定阈值时返回锁定时长（秒），否则返回 None"""
        now = time.monotonic()
        user_key = (ip, (username or "").strip().lower())
        ip_key = (ip, "*")
        with self._lock:
            self._gc_if_needed(now)
            u_dq = self._user_fails.setdefault(user_key, deque())
            self._prune_deque(u_dq, now)
            u_dq.append(now)

            ip_dq = self._ip_fails.setdefault(ip, deque())
            self._prune_deque(ip_dq, now)
            ip_dq.append(now)

            locked_for: Optional[int] = None
            if len(u_dq) >= self.max_fails_per_user:
                self._locked_until[user_key] = now + self.lockout_seconds
                self._user_fails.pop(user_key, None)
                locked_for = self.lockout_seconds
            if len(ip_dq) >= self.max_fails_per_ip:
                self._locked_until[ip_key] = now + self.lockout_seconds
                self._ip_fails.pop(ip, None)
                locked_for = self.lockout_seconds
            return locked_for

    def clear_login_failures(self, ip: str, username: str) -> None:
        user_key = (ip, (username or "").strip().lower())
        with self._lock:
            self._user_fails.pop(user_key, None)
            self._locked_until.pop(user_key, None)

    def check_register_allowed(self, ip: str) -> Optional[int]:
        """限制同 IP 窗口内注册尝试次数，防止接口被刷"""
        now = time.monotonic()
        with self._lock:
            self._gc_if_needed(now)
            dq = self._register_hits.setdefault(ip, deque())
            self._prune_deque(dq, now)
            if len(dq) >= self.max_register_per_ip:
                retry = max(1, int(math.ceil(dq[0] + self.window_seconds - now)))
                return retry
            dq.append(now)
            return None


login_limiter = LoginRateLimiter()


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ROUNDS)
    return f"pbkdf2_sha256${PBKDF2_ROUNDS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, rounds, salt, digest = stored.split("$")
    except ValueError:
        return False
    if algo != "pbkdf2_sha256":
        return False
    calc = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(rounds))
    return hmac.compare_digest(calc.hex(), digest)


def _hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def issue_token(db: Session, user: User, kind: str = "web", name: Optional[str] = None) -> Tuple[str, AuthToken]:
    """签发登录令牌，返回 (明文令牌, 记录)；明文只在这里出现一次"""
    raw = secrets.token_urlsafe(32)
    now = utcnow()
    db.query(AuthToken).filter(
        AuthToken.user_id == user.id,
        AuthToken.expires_at.isnot(None),
        AuthToken.expires_at <= now,
    ).delete()
    record = AuthToken(
        user_id=user.id, token_hash=_hash_token(raw), kind=kind, name=name,
        created_at=now, last_used_at=now,
        expires_at=now + timedelta(days=WEB_TOKEN_DAYS) if kind == "web" else None,
    )
    db.add(record)
    db.commit()
    return raw, record


def authenticate(db: Session, username: str, password: str) -> Optional[User]:
    user = db.query(User).filter(User.username == username).first()
    if not user:
        # 账号不存在也算一遍哈希，响应时间不暴露账号是否存在
        verify_password(password, f"pbkdf2_sha256${PBKDF2_ROUNDS}${'00' * 16}${'00' * 32}")
        return None
    return user if verify_password(password, user.password_hash) else None


def _unauthorized(detail: str = "未登录或登录已过期"):
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED, detail=detail, headers={"WWW-Authenticate": "Bearer"}
    )


logger = logging.getLogger("ai_task_dashboard.auth")


def resolve_token(db: Session, raw: str) -> Optional[Tuple[AuthToken, User]]:
    """校验明文令牌（供 HTTP 与 WebSocket 共用），有效时返回 (AuthToken, User)"""
    token_str = (raw or "").strip()
    if not token_str:
        return None
    record = db.query(AuthToken).filter(AuthToken.token_hash == _hash_token(token_str)).first()
    now = utcnow()
    if not record or (record.expires_at and record.expires_at <= now):
        return None
    user = db.get(User, record.user_id)
    if not user:
        return None
    if now - (record.last_used_at or record.created_at) > TOUCH_INTERVAL:
        record.last_used_at = now
        db.commit()
    return record, user


def current_token(authorization: Optional[str] = Header(None), db: Session = Depends(get_db)) -> AuthToken:
    scheme, _, raw = (authorization or "").partition(" ")
    token_str = raw.strip()
    if scheme.lower() != "bearer" or not token_str:
        if (authorization or "").strip():
            logger.warning("Bearer 令牌格式非法: scheme=%s", scheme[:16] or "-")
        raise _unauthorized()
    resolved = resolve_token(db, token_str)
    if not resolved:
        logger.warning("Bearer 令牌无效或已过期: token_prefix=%s len=%s", token_str[:4], len(token_str))
        raise _unauthorized()
    return resolved[0]


def current_user(token: AuthToken = Depends(current_token), db: Session = Depends(get_db)) -> User:
    user = db.get(User, token.user_id)
    if not user:
        raise _unauthorized()
    return user
