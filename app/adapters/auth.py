"""卡04a认证薄适配：真实Argon2id、固定HS256与游客HMAC凭证。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from datetime import UTC, datetime
from typing import Any

from jose import JWTError, jwt

from app.core.config import Settings
from app.domain.entities import AccessTokenClaims, DomainError, GuestCredentialClaims
from app.domain.ports import GuestCredentialPort, JwtPort, PasswordHasherPort

try:
    from argon2 import PasswordHasher as _Argon2PasswordHasher
    from argon2.exceptions import HashingError, InvalidHashError, VerificationError
    from argon2.low_level import Type as _Argon2Type
except ImportError:  # pragma: no cover - 正常环境已安装，缺后端由单元测试注入覆盖
    _Argon2PasswordHasher = None  # type: ignore[assignment,misc]
    _Argon2Type = None  # type: ignore[assignment,misc]
    HashingError = InvalidHashError = VerificationError = Exception  # type: ignore[misc]

_ARGON_MEMORY_KIB = 65536
_ARGON_TIME_COST = 3
_ARGON_PARALLELISM = 4
_ARGON_HASH_LEN = 32
_ARGON_SALT_LEN = 16
_JWT_CLAIMS = {"sub", "token_version", "iss", "aud", "iat", "exp"}
_GUEST_CLAIMS = {"device_id", "fingerprint_hmac", "iss", "aud", "iat"}


def _require_secret(value: object) -> str:
    """读取已由Settings校验的SecretStr，缺失时返回稳定配置错误。"""
    if value is None or not hasattr(value, "get_secret_value"):
        raise DomainError("auth_configuration_invalid")
    secret = value.get_secret_value()
    if len(secret.encode("utf-8")) < 32:
        raise DomainError("auth_configuration_invalid")
    return secret


def _numeric_date(value: datetime) -> int:
    """把带时区UTC时间转换为JWT整数NumericDate。"""
    if value.tzinfo is None or value.utcoffset() is None:
        raise DomainError("invalid_token")
    return int(value.astimezone(UTC).timestamp())


def _parse_numeric_date(value: object) -> datetime:
    """把严格整数NumericDate还原为UTC时间。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise DomainError("invalid_token")
    try:
        return datetime.fromtimestamp(value, UTC)
    except (OverflowError, OSError, ValueError):
        raise DomainError("invalid_token") from None


def _b64encode(value: bytes) -> str:
    """返回不带填充的URL安全Base64文本。"""
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    """解码不带填充的URL安全Base64文本。"""
    padding = "=" * (-len(value) % 4)
    try:
        return base64.b64decode(value + padding, altchars=b"-_", validate=True)
    except (ValueError, TypeError):
        raise DomainError("invalid_device_credential") from None


class Argon2PasswordHasher(PasswordHasherPort):
    """用批准参数封装argon2-cffi的Argon2id哈希和验证。"""

    def __init__(self) -> None:
        """初始化固定强度后端，缺失或初始化失败时禁止算法降级。"""
        if _Argon2PasswordHasher is None or _Argon2Type is None:
            raise DomainError("auth_backend_unavailable")
        try:
            self._hasher = _Argon2PasswordHasher(
                time_cost=_ARGON_TIME_COST,
                memory_cost=_ARGON_MEMORY_KIB,
                parallelism=_ARGON_PARALLELISM,
                hash_len=_ARGON_HASH_LEN,
                salt_len=_ARGON_SALT_LEN,
                type=_Argon2Type.ID,
            )
        except Exception:
            raise DomainError("auth_backend_unavailable") from None

    def hash(self, password: str) -> str:
        """以随机盐生成固定参数Argon2id哈希。

        Args:
            password: 仅在本次调用内使用的明文密码。

        Returns:
            可持久化的Argon2id编码哈希。

        Raises:
            DomainError: 后端运行时不可用。
        """
        try:
            return self._hasher.hash(password)
        except HashingError:
            raise DomainError("auth_backend_unavailable") from None

    def verify(self, password: str, password_hash: str) -> bool:
        """只验证Argon2id编码，错误密码或其他算法格式均返回False。

        Args:
            password: 待验证明文密码。
            password_hash: 数据库读取的编码哈希。

        Returns:
            密码和Argon2id哈希是否匹配。
        """
        if not password_hash.startswith("$argon2id$"):
            return False
        try:
            return self._hasher.verify(password_hash, password)
        except (InvalidHashError, VerificationError):
            return False


class JoseJwtAdapter(JwtPort):
    """用python-jose固定HS256签名，并自行按显式now校验时间声明。"""

    def __init__(self, settings: Settings) -> None:
        """读取并校验JWT密钥、算法、签发者和受众配置。

        Args:
            settings: 卡04冻结的认证配置。

        Raises:
            DomainError: 任一JWT配置无效。
        """
        self._secret = _require_secret(settings.jwt_secret)
        if (
            settings.jwt_algorithm != "HS256"
            or not settings.jwt_issuer
            or not settings.jwt_audience
        ):
            raise DomainError("auth_configuration_invalid")
        self._algorithm = settings.jwt_algorithm
        self._issuer = settings.jwt_issuer
        self._audience = settings.jwt_audience

    def encode(self, claims: AccessTokenClaims) -> str:
        """签发只含冻结六声明的HS256访问令牌。

        Args:
            claims: 用户ID、撤销版本、签发边界与显式UTC时间。

        Returns:
            已签名访问令牌。
        """
        payload = {
            "sub": claims.sub,
            "token_version": claims.token_version,
            "iss": claims.iss,
            "aud": claims.aud,
            "iat": _numeric_date(claims.iat),
            "exp": _numeric_date(claims.exp),
        }
        return jwt.encode(payload, self._secret, algorithm=self._algorithm)

    def decode(self, token: str, now: datetime) -> AccessTokenClaims:
        """验证签名、固定声明和显式时间，完全禁用机器时钟期限判断。

        Args:
            token: 待验证的访问令牌。
            now: 调用方时钟提供的UTC当前时间。

        Returns:
            精确六字段访问声明。

        Raises:
            DomainError: 签名、算法、声明或时间任一无效。
        """
        try:
            header = jwt.get_unverified_header(token)
            if header.get("alg") != self._algorithm:
                raise DomainError("invalid_token")
            payload = jwt.decode(
                token,
                self._secret,
                algorithms=[self._algorithm],
                audience=self._audience,
                issuer=self._issuer,
                options={
                    "verify_exp": False,
                    "verify_iat": False,
                    "verify_nbf": False,
                    "require_sub": True,
                    # python-jose会把require_exp/iat反向改成verify=True并读取机器时间；
                    # 完整六字段由下方精确集合检查，时间只由传入now判定。
                    "require_exp": False,
                    "require_iat": False,
                    "require_aud": True,
                    "require_iss": True,
                },
            )
            if set(payload) != _JWT_CLAIMS:
                raise DomainError("invalid_token")
            sub = payload["sub"]
            token_version = payload["token_version"]
            if not isinstance(sub, str) or not sub:
                raise DomainError("invalid_token")
            if (
                isinstance(token_version, bool)
                or not isinstance(token_version, int)
                or token_version < 0
            ):
                raise DomainError("invalid_token")
            issued_at = _parse_numeric_date(payload["iat"])
            expires_at = _parse_numeric_date(payload["exp"])
            if now.tzinfo is None or now.utcoffset() is None:
                raise DomainError("invalid_token")
            checked_at = now.astimezone(UTC)
            if expires_at <= issued_at or checked_at < issued_at or checked_at >= expires_at:
                raise DomainError("invalid_token")
            return AccessTokenClaims(
                sub=sub,
                token_version=token_version,
                iss=payload["iss"],
                aud=payload["aud"],
                iat=issued_at,
                exp=expires_at,
            )
        except DomainError:
            raise
        except (JWTError, KeyError, TypeError, ValueError):
            raise DomainError("invalid_token") from None


class HmacGuestCredentialAdapter(GuestCredentialPort):
    """用独立HMAC密钥生成设备摘要并签发无自动TTL的游客凭证。"""

    def __init__(self, settings: Settings) -> None:
        """读取独立游客HMAC密钥和固定签发边界。

        Args:
            settings: 卡04冻结的认证配置。

        Raises:
            DomainError: 游客密钥、签发者或受众无效。
        """
        self._secret = _require_secret(settings.guest_device_hmac_secret).encode("utf-8")
        if not settings.jwt_issuer or not settings.jwt_audience:
            raise DomainError("auth_configuration_invalid")
        self._issuer = settings.jwt_issuer
        self._audience = settings.jwt_audience

    def fingerprint(self, raw_device_id: str) -> str:
        """对随机原始设备秘密计算SHA-256 HMAC摘要。

        Args:
            raw_device_id: 只交给客户端保存的随机设备秘密。

        Returns:
            可持久化的十六进制HMAC摘要。

        Raises:
            DomainError: 原始设备秘密为空。
        """
        if not raw_device_id:
            raise DomainError("invalid_device_credential")
        return hmac.new(self._secret, raw_device_id.encode("utf-8"), hashlib.sha256).hexdigest()

    def encode(self, claims: GuestCredentialClaims) -> str:
        """签发只含冻结五声明的游客HMAC凭证。

        Args:
            claims: 服务端设备ID、摘要、签发边界与显式UTC时间。

        Returns:
            URL安全载荷与签名组成的游客凭证。
        """
        payload = {
            "device_id": claims.device_id,
            "fingerprint_hmac": claims.fingerprint_hmac,
            "iss": claims.iss,
            "aud": claims.aud,
            "iat": _numeric_date(claims.iat),
        }
        body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        signature = hmac.new(self._secret, body, hashlib.sha256).digest()
        return f"{_b64encode(body)}.{_b64encode(signature)}"

    def decode(self, token: str, now: datetime) -> GuestCredentialClaims:
        """验证游客凭证签名、边界和签发时点，不设置自动过期时间。

        Args:
            token: 待验证游客凭证。
            now: 调用方时钟提供的UTC当前时间。

        Returns:
            精确五字段游客凭证声明。

        Raises:
            DomainError: 签名、结构、声明或签发时点无效。
        """
        try:
            encoded_body, encoded_signature = token.split(".")
            body = _b64decode(encoded_body)
            signature = _b64decode(encoded_signature)
            expected = hmac.new(self._secret, body, hashlib.sha256).digest()
            if not secrets.compare_digest(signature, expected):
                raise DomainError("invalid_device_credential")
            payload: Any = json.loads(body)
            if not isinstance(payload, dict) or set(payload) != _GUEST_CLAIMS:
                raise DomainError("invalid_device_credential")
            if payload["iss"] != self._issuer or payload["aud"] != self._audience:
                raise DomainError("invalid_device_credential")
            if not isinstance(payload["device_id"], str) or not payload["device_id"]:
                raise DomainError("invalid_device_credential")
            if not isinstance(payload["fingerprint_hmac"], str) or not payload["fingerprint_hmac"]:
                raise DomainError("invalid_device_credential")
            issued_at = _parse_numeric_date(payload["iat"])
            if now.tzinfo is None or now.utcoffset() is None:
                raise DomainError("invalid_device_credential")
            if now.astimezone(UTC) < issued_at:
                raise DomainError("invalid_device_credential")
            return GuestCredentialClaims(
                device_id=payload["device_id"],
                fingerprint_hmac=payload["fingerprint_hmac"],
                iss=payload["iss"],
                aud=payload["aud"],
                iat=issued_at,
            )
        except DomainError as error:
            if error.code == "invalid_device_credential":
                raise
            raise DomainError("invalid_device_credential") from None
        except (ValueError, TypeError, KeyError, json.JSONDecodeError):
            raise DomainError("invalid_device_credential") from None
