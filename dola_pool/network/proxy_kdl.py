"""快代理私密代理 getdps。SDK 负责调用和签名，节点继续使用共享节点池。"""
import re
import secrets
from ipaddress import IPv4Address
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from dola_pool.identity.cred_store import decrypt_credentials, encrypt_credentials

ENDPOINT = "https://dps.kdlapi.com/api/getdps"


class KdlPreset(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    secret_id: SecretStr = SecretStr("")
    secret: SecretStr = SecretStr("")
    sign_type: Literal["token", "hmacsha1"] = "token"
    num: int = Field(1, ge=1)
    format: Literal["text", "json"] = "text"
    area: str = ""
    area_ex: str = ""
    carrier: Literal["0", "1", "2", "3"] = "0"
    dedup: bool = False
    f_auth: bool = False

    def options(self):
        return self.model_dump(exclude={"secret", "secret_id"})

    def params(self):
        values = {"num": self.num, "format": self.format, "sign_type": self.sign_type}
        if self.format == "text":
            values["sep"] = 1
        for field in ("area", "area_ex"):
            if getattr(self, field):
                values[field] = getattr(self, field)
        if self.carrier != "0":
            values["carrier"] = self.carrier
        if self.dedup:
            values["dedup"] = 1
        if self.f_auth:
            values.update(f_auth=1, generateType=1)
        return values


def is_endpoint(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return (parts.scheme == "https" and parts.netloc.lower() == "dps.kdlapi.com"
            and parts.path in ("/api/getdps", "/api/getdps/"))


def from_link(url: str) -> KdlPreset:
    """兼容以前用「提取链接」保存的 Token 地址以及预设生成的无凭据地址。"""
    pairs = parse_qsl(urlsplit(url).query)
    params = dict(pairs)
    if (len(pairs) != len(params) or params.pop("sep", "1") != "1"
            or params.pop("generateType", "1") != "1" or "secret" in params):
        raise ValueError("快代理预设仅支持默认分隔符和节点格式")
    if "signature" in params:
        if params.get("sign_type", "token") != "token":
            raise ValueError("动态签名链接不能重复使用，请在预设中配置 SecretKey")
        params["secret"] = params.pop("signature")
    try:
        return KdlPreset.model_validate(params)
    except ValidationError:
        raise ValueError("快代理提取参数不支持，请检查预设") from None


def credentials(info: dict) -> tuple[str, str]:
    if info.get("extract_auth"):
        try:
            saved = decrypt_credentials(info["extract_auth"])
            return saved["id"], saved["secret"]
        except Exception:
            raise ValueError("快代理凭据无法解密，请恢复 cred.key 或重新填写凭据") from None
    old = from_link(info["extract_url"])
    return old.secret_id.get_secret_value(), old.secret.get_secret_value()


def prepare(preset: KdlPreset, previous: dict | None = None) -> tuple[str, str]:
    order = preset.secret_id.get_secret_value().strip()
    secret = preset.secret.get_secret_value().strip()
    if (not order or not secret) and previous and is_endpoint(previous.get("extract_url") or ""):
        old_order, old_secret = credentials(previous)
        old_type = from_link(previous["extract_url"]).sign_type
        order = order or old_order
        if not secret and order == old_order and preset.sign_type == old_type:
            secret = old_secret
    if not order or not secret:
        raise ValueError("请填写快代理 SecretId 和对应的 SecretToken 或 SecretKey，切换鉴权方式需重新填写密钥")
    auth = encrypt_credentials({"id": order, "secret": secret})
    return ENDPOINT + "?" + urlencode(preset.params()), auth


class KdlError(ValueError):
    """可安全显示的供应商错误。"""


def error_message(code: str) -> str:
    hint = {
        "1": "今日提取额度已用尽", "2": "订单提取额度已用尽", "3": "没有符合筛选条件的代理",
        "-3": "请检查提取参数", "-6": "请检查提取接口的服务器 IP 白名单",
        "-51": "请检查订单调用 IP 数量限制", "-15": "订单已过期",
        "-102": "订单无效或已过期，请核对订单 SecretId 和有效期",
        "-104": "签名错误，请检查订单密钥与鉴权方式是否匹配",
        "-107": "令牌过期，请更新 SecretToken",
        "-108": "请将服务器公网出口 IP 加入 API 白名单",
        "-112": "时间戳过期，请校准服务器时间",
        "-120": "调用过于频繁，请稍后再试",
        "-121": "订单要求 HMAC-SHA1 数字签名",
        "-122": "订单要求使用 SecretToken",
        "-123": "请使用订单级 SecretId 和密钥",
        "-131": "订单无效或已过期，请核对订单 SecretId 和有效期",
    }.get(code, "请检查订单、鉴权方式及令牌有效期")
    return f"快代理提取失败（{code}），{hint}"


def _error(exc) -> KdlError:
    # SDK 把文本格式 ERROR(code) 统一包装为 -3，恢复其中的实际错误码。
    match = re.search(r"ERROR\((-?\d{1,6})\)", str(exc.message))
    code = match.group(1) if match else str(exc.code)
    if not re.fullmatch(r"-?\d{1,6}", code):
        code = "未知"
    return KdlError(error_message(code))


def fetch(info: dict, *, timeout: int, ttl: int) -> list[dict]:
    import kdl
    from kdl.exceptions import KdlException

    try:
        preset = from_link(info["extract_url"])
        order, secret = credentials(info)
    except ValueError as exc:
        raise KdlError(str(exc)) from None
    if not order or not secret:
        raise KdlError("快代理鉴权信息不完整，请重新配置预设")
    params = preset.params()
    if preset.sign_type == "token":
        # 现有 signature 就是令牌。跳过 SDK 的共享 .secret 文件和令牌兑换。
        params.update(sign_type=None, signature=secret)
        auth = kdl.Auth(order, "")
    else:
        auth = kdl.Auth(order, secret)
        params["nonce"] = secrets.randbelow(100_000_000) + 1
    client = kdl.Client(auth, timeout=timeout, max_retries=0)
    try:
        result = client.get_dps(**params)
    except KdlException as exc:
        raise _error(exc) from None
    finally:
        client.session.close()

    rows = result.splitlines() if isinstance(result, str) else result
    nodes = []
    for line in rows if isinstance(rows, list) else []:
        if not isinstance(line, str):
            continue
        parts = line.strip().split(":", 3)
        if len(parts) != (4 if preset.f_auth else 2):
            continue
        host, port = parts[:2]
        try:
            IPv4Address(host)
        except ValueError:
            continue
        if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
            continue
        user, password = parts[2:] if preset.f_auth else ("", "")
        if preset.f_auth and not (user and password):
            continue
        nodes.append(dict(host=host, port=int(port), username=user, password=password,
                          exit_hint="", ttl=ttl))
    if not nodes:
        raise KdlError("快代理没有返回有效节点，请检查筛选条件和节点鉴权设置")
    return nodes
