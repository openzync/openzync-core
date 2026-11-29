"""Auth throttle — Redis-backed rate limiting for login/signup endpoints.

Protects public authentication endpoints from brute-force and
credential-stuffing attacks by limiting attempts per-email and per-IP.
"""

from __future__ import annotations

from redis.asyncio import Redis as AsyncRedis

from core.exceptions import RateLimitError


# Atomic INCR + EXPIRE-on-first-hit. The old read-then-expire pair raced:
# two concurrent first-hits both saw count == 1... or neither set the TTL
# when a crash landed between INCR and EXPIRE, leaking a counter that
# never expires and permanently throttles the key. One script, no window.
_INCR_WITH_TTL_LUA: str = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then
  redis.call('EXPIRE', KEYS[1], ARGV[1])
end
return count
"""


# Decr-if-positive in one script: concurrent successes cannot
# double-decrement into the negative. Returns the post-decr value, or -1
# when the key is missing/zero (caller treats both as "floor, no-op").
_DECR_IF_POSITIVE_LUA: str = """
local current = tonumber(redis.call('GET', KEYS[1]) or 0)
if current > 0 then
  return redis.call('DECR', KEYS[1])
end
return -1
"""


class AuthThrottle:
    """Rate-limits authentication attempts per-email and per-IP.

    Uses Redis counters for login (per-email and per-IP) and signup
    (per-IP).  Limits are configurable at construction time; defaults
    match the original hardcoded values for backward compatibility.

    Args:
        redis: An async Redis client.
        login_max_per_ip: Max failed login attempts per IP before
            throttling (default 20).
        login_window_sec: Login throttle window in seconds (default 900
            = 15 minutes).
        login_max_per_email: Max failed login attempts per email before
            throttling (default 5).
        signup_max_per_ip: Max signup attempts per IP before throttling
            (default 3).
        signup_window_sec: Signup throttle window in seconds (default
            3600 = 1 hour).
    """

    def __init__(
        self,
        redis: AsyncRedis,
        login_max_per_ip: int = 20,
        login_window_sec: int = 900,
        login_max_per_email: int = 5,
        signup_max_per_ip: int = 3,
        signup_window_sec: int = 3600,
    ) -> None:
        self._redis = redis
        self._login_max_per_ip = login_max_per_ip
        self._login_window_sec = login_window_sec
        self._login_max_per_email = login_max_per_email
        self._signup_max_per_ip = signup_max_per_ip
        self._signup_window_sec = signup_window_sec

    async def _incr(self, key: str, window_sec: int) -> int:
        """Atomically increment a throttle counter, arming its TTL.

        Single Lua script: INCR + EXPIRE-on-first-hit with no interleaving
        — concurrent first-hits cannot orphan a counter without a TTL.
        Falls back to INCR + EXPIRE when the client has no EVAL support
        (fakeredis in unit tests) — slightly racy but TTL-armed on every
        hit, so a leaked counter is impossible.

        Args:
            key: The Redis counter key.
            window_sec: TTL in seconds, applied when the counter is created.

        Returns:
            The counter value after incrementing.
        """
        import logging

        from redis.exceptions import ResponseError

        try:
            result: object = await self._redis.eval(
                _INCR_WITH_TTL_LUA, 1, key, str(window_sec)
            )
        except ResponseError:
            # No EVAL support (fakeredis in unit tests) — INCR + an
            # unconditional EXPIRE keeps the TTL armed so a leaked
            # counter is impossible. Other Redis errors (connection,
            # timeout) propagate — throttling fails closed, never open.
            logging.getLogger(__name__).debug(
                "auth_throttle.lua_unavailable_using_incr_expire",
                extra={"key": key},
            )
            count = int(await self._redis.incr(key))
            await self._redis.expire(key, window_sec)
            return count
        return int(result)

    async def check_login_attempt(self, email: str, ip: str) -> None:
        """Check and increment login attempt counters.

        Keys are normalized (email lowercased + stripped, IP stripped) so
        case-variant emails share one counter and cannot bypass the limit.

        Args:
            email: The email address being used to log in.
            ip: The client IP address.

        Raises:
            RateLimitError: If the rate limit is exceeded.
        """
        email_key = f"auth:throttle:login:email:{self._normalize_email(email)}"
        email_attempts = await self._incr(email_key, self._login_window_sec)

        ip_key = f"auth:throttle:login:ip:{self._normalize_ip(ip)}"
        ip_attempts = await self._incr(ip_key, self._login_window_sec)

        if email_attempts > self._login_max_per_email:
            raise RateLimitError(
                "Too many login attempts for this account. "
                "Try again later.",
                retry_after=self._login_window_sec,
            )
        if ip_attempts > self._login_max_per_ip:
            raise RateLimitError(
                "Too many login attempts from this IP address. "
                "Try again later.",
                retry_after=self._login_window_sec,
            )

    async def record_login_success(self, email: str, ip: str) -> None:
        """Decrement login counters after a successful password login.

        Compensates the increments from :meth:`check_login_attempt` so
        failed attempts from an attacker do not permanently lock out the
        account owner.  Call exactly once per successful login.  Counters
        are floored at zero — never decremented below.

        Args:
            email: The email address used for the successful login.
            ip: The client IP address.
        """
        email_key = f"auth:throttle:login:email:{self._normalize_email(email)}"
        ip_key = f"auth:throttle:login:ip:{self._normalize_ip(ip)}"
        await self._decrement_if_positive(email_key)
        await self._decrement_if_positive(ip_key)

    async def _decrement_if_positive(self, key: str) -> None:
        """Decrement a Redis counter only when it is above zero.

        Atomic Lua decr-if-positive — concurrent successes cannot
        double-decrement into the negative. Falls back to read-then-decr
        when the client has no EVAL support (fakeredis in unit tests).

        Args:
            key: The Redis counter key.
        """
        import logging

        from redis.exceptions import ResponseError

        try:
            await self._redis.eval(_DECR_IF_POSITIVE_LUA, 1, key)
        except ResponseError:
            # No EVAL support (fakeredis in unit tests) — best-effort
            # read-then-decr. Other Redis errors (connection, timeout)
            # propagate — throttling fails closed, never open.
            logging.getLogger(__name__).debug(
                "auth_throttle.lua_unavailable_using_get_decr",
                extra={"key": key},
            )
            current = await self._redis.get(key)
            if current is not None and int(current) > 0:
                await self._redis.decr(key)

    @staticmethod
    def _normalize_email(email: str) -> str:
        """Lowercase and strip an email for case-insensitive throttle keys.

        Args:
            email: The raw email address.

        Returns:
            The normalized email key component.
        """
        return email.strip().lower()

    @staticmethod
    def _normalize_ip(ip: str) -> str:
        """Strip an IP string for throttle key construction.

        Args:
            ip: The raw client IP.

        Returns:
            The stripped IP key component.
        """
        return ip.strip()

    async def check_signup_attempt(self, ip: str) -> None:
        """Check and increment signup attempt counter.

        Args:
            ip: The client IP address.

        Raises:
            RateLimitError: If the rate limit is exceeded.
        """
        key = f"auth:throttle:signup:ip:{self._normalize_ip(ip)}"
        attempts = await self._incr(key, self._signup_window_sec)
        if attempts > self._signup_max_per_ip:
            raise RateLimitError(
                "Too many signup attempts from this IP address. "
                "Try again later."
            )

    async def check_sensitive_attempt(self, scope: str, key: str, ip: str) -> None:
        """Check and increment a generic per-key + per-IP throttle counter.

        Shared by endpoints that previously had no throttle
        (resend-otp, refresh, invites): 10 attempts per key per 15 min,
        30 per IP per 15 min.

        Args:
            scope: Endpoint scope (e.g. ``resend_otp``, ``refresh``).
            key: Per-actor key (email or token fingerprint).
            ip: The client IP address.

        Raises:
            RateLimitError: If the rate limit is exceeded.
        """
        norm_key = self._normalize_email(key)
        norm_ip = self._normalize_ip(ip)
        key_counter = f"auth:throttle:{scope}:key:{norm_key}"
        key_attempts = await self._incr(key_counter, 900)  # 15 min window

        ip_counter = f"auth:throttle:{scope}:ip:{norm_ip}"
        ip_attempts = await self._incr(ip_counter, 900)  # 15 min window

        if key_attempts > 10:
            raise RateLimitError(
                "Too many attempts. Please try again later."
            )
        if ip_attempts > 30:
            raise RateLimitError(
                "Too many attempts from this IP address. "
                "Try again later."
            )

    async def check_verify_attempt(self, email: str, ip: str) -> None:
        """Check and increment email-verification attempt counter.

        Protects the ``/v1/auth/verify-email`` endpoint from brute-force
        OTP guessing.

        Args:
            email: The email being verified.
            ip: The client IP address.

        Raises:
            RateLimitError: If the rate limit is exceeded.
        """
        email_key = f"auth:throttle:verify:email:{self._normalize_email(email)}"
        email_attempts = await self._incr(email_key, 900)  # 15 min window

        ip_key = f"auth:throttle:verify:ip:{self._normalize_ip(ip)}"
        ip_attempts = await self._incr(ip_key, 900)  # 15 min window

        if email_attempts > 10:
            raise RateLimitError(
                "Too many verification attempts for this email. "
                "Please request a new code."
            )
        if ip_attempts > 20:
            raise RateLimitError(
                "Too many verification attempts from this IP address. "
                "Try again later."
            )

    async def check_forgot_password_attempt(self, email: str, ip: str) -> None:
        """Check and increment forgot-password request counters.

        Limits: 3 requests per email per hour, 10 per IP per 15 min.

        Args:
            email: The email requesting a password reset.
            ip: The client IP address.

        Raises:
            RateLimitError: If the rate limit is exceeded.
        """
        email_key = f"auth:throttle:forgot:email:{self._normalize_email(email)}"
        email_attempts = await self._incr(email_key, 3600)  # 1 hour window

        ip_key = f"auth:throttle:forgot:ip:{self._normalize_ip(ip)}"
        ip_attempts = await self._incr(ip_key, 900)  # 15 min window

        if email_attempts > 3:
            raise RateLimitError(
                "Too many password reset requests for this email. "
                "Try again later."
            )
        if ip_attempts > 10:
            raise RateLimitError(
                "Too many password reset requests from this IP address. "
                "Try again later."
            )

    async def check_reset_attempt(self, email: str, ip: str) -> None:
        """Check and increment password-reset (OTP verify) attempt counters.

        Protects the ``/v1/auth/reset-password`` endpoint from brute-force
        OTP guessing.  Limits: 10 attempts per email per 15 min, 20 per IP
        per 15 min.  Keys are normalized (email lowercased + stripped, IP
        stripped) so case-variant emails share one counter and cannot
        bypass the limit.

        Args:
            email: The email being reset.
            ip: The client IP address.

        Raises:
            RateLimitError: If the rate limit is exceeded.
        """
        email_key = f"auth:throttle:reset:email:{self._normalize_email(email)}"
        email_attempts = await self._incr(email_key, 900)  # 15 min window

        ip_key = f"auth:throttle:reset:ip:{self._normalize_ip(ip)}"
        ip_attempts = await self._incr(ip_key, 900)  # 15 min window

        if email_attempts > 10:
            raise RateLimitError(
                "Too many reset attempts for this email. "
                "Please request a new code."
            )
        if ip_attempts > 20:
            raise RateLimitError(
                "Too many reset attempts from this IP address. "
                "Try again later."
            )

    async def record_reset_success(self, email: str, ip: str) -> None:
        """Decrement password-reset counters after a successful reset.

        Compensates the increments from :meth:`check_reset_attempt` so
        failed attempts from an attacker do not permanently lock out the
        account owner.  Call exactly once per successful reset.  Counters
        are floored at zero — never decremented below.

        Args:
            email: The email address used for the successful reset.
            ip: The client IP address.
        """
        email_key = f"auth:throttle:reset:email:{self._normalize_email(email)}"
        ip_key = f"auth:throttle:reset:ip:{self._normalize_ip(ip)}"
        await self._decrement_if_positive(email_key)
        await self._decrement_if_positive(ip_key)

    async def check_passwordless_send(self, email: str, ip: str) -> None:
        """Check and increment passwordless-login OTP send counters.

        Limits: 5 sends per email per hour, 10 per IP per 15 min.

        Args:
            email: The email requesting a login code.
            ip: The client IP address.

        Raises:
            RateLimitError: If the rate limit is exceeded.
        """
        email_key = (
            f"auth:throttle:passwordless:send:email:{self._normalize_email(email)}"
        )
        email_attempts = await self._incr(email_key, 3600)  # 1 hour window

        ip_key = f"auth:throttle:passwordless:send:ip:{self._normalize_ip(ip)}"
        ip_attempts = await self._incr(ip_key, 900)  # 15 min window

        if email_attempts > 5:
            raise RateLimitError(
                "Too many login code requests for this email. "
                "Try again later."
            )
        if ip_attempts > 10:
            raise RateLimitError(
                "Too many login code requests from this IP address. "
                "Try again later."
            )

    async def check_passwordless_verify(self, email: str, ip: str) -> None:
        """Check and increment passwordless-login OTP verify counters.

        Limits: 10 attempts per email per 15 min, 20 per IP per 15 min.

        Args:
            email: The email verifying a login code.
            ip: The client IP address.

        Raises:
            RateLimitError: If the rate limit is exceeded.
        """
        email_key = (
            f"auth:throttle:passwordless:verify:email:{self._normalize_email(email)}"
        )
        email_attempts = await self._incr(email_key, 900)  # 15 min window

        ip_key = f"auth:throttle:passwordless:verify:ip:{self._normalize_ip(ip)}"
        ip_attempts = await self._incr(ip_key, 900)  # 15 min window

        if email_attempts > 10:
            raise RateLimitError(
                "Too many login verification attempts for this email. "
                "Please request a new code."
            )
        if ip_attempts > 20:
            raise RateLimitError(
                "Too many login verification attempts from this IP address. "
                "Try again later."
            )

    async def check_mfa_send(self, email: str, ip: str) -> None:
        """Check and increment MFA OTP send attempt counters.

        Limits: 5 MFA sends per email per hour, 10 per IP per 15 min.

        Args:
            email: The email requesting an MFA code.
            ip: The client IP address.

        Raises:
            RateLimitError: If the rate limit is exceeded.
        """
        email_key = f"auth:throttle:mfa:send:email:{self._normalize_email(email)}"
        email_attempts = await self._incr(email_key, 3600)  # 1 hour window

        ip_key = f"auth:throttle:mfa:send:ip:{self._normalize_ip(ip)}"
        ip_attempts = await self._incr(ip_key, 900)  # 15 min window

        if email_attempts > 5:
            raise RateLimitError(
                "Too many MFA code requests for this email. "
                "Try again later."
            )
        if ip_attempts > 10:
            raise RateLimitError(
                "Too many MFA code requests from this IP address. "
                "Try again later."
            )

    async def check_mfa_verify(self, email: str, ip: str) -> None:
        """Check and increment MFA OTP verify attempt counters.

        Limits: 10 verify attempts per email per 15 min, 20 per IP per 15 min.

        Args:
            email: The email verifying an MFA code.
            ip: The client IP address.

        Raises:
            RateLimitError: If the rate limit is exceeded.
        """
        email_key = f"auth:throttle:mfa:verify:email:{self._normalize_email(email)}"
        email_attempts = await self._incr(email_key, 900)  # 15 min window

        ip_key = f"auth:throttle:mfa:verify:ip:{self._normalize_ip(ip)}"
        ip_attempts = await self._incr(ip_key, 900)  # 15 min window

        if email_attempts > 10:
            raise RateLimitError(
                "Too many MFA verification attempts for this email. "
                "Please request a new code."
            )
        if ip_attempts > 20:
            raise RateLimitError(
                "Too many MFA verification attempts from this IP address. "
                "Try again later."
            )
