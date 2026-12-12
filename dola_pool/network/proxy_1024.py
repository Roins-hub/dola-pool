"""1024Proxy 白名单提取接口。会话时长来自请求链接，响应只包含地址和端口。"""
import json
import re
from ipaddress import IPv4Address
from urllib.parse import parse_qs, urlsplit


def parse_white_api(url: str, text: str) -> list[dict] | None:
    """非本接口返回 None，交给通用提取解析器。"""
    parts = urlsplit(url)
    if parts.hostname != "white.1024proxy.com" or parts.path != "/white/api":
        return None
    times = parse_qs(parts.query, keep_blank_values=True).get("time", [])
    if len(times) != 1 or not re.fullmatch(r"[0-9]{1,3}", times[0]) or not 1 <= int(times[0]) <= 120:
        return None  # 仅处理明确指定黏性时长的链接
    ttl = int(times[0]) * 60
    text = text.lstrip("\ufeff \t\r\n")
    if text.startswith("["):
        rows = json.loads(text)
    else:
        rows = []
        for line in text.splitlines():
            host, _, port = line.strip().partition(":")
            rows.append({"host": host, "port": port})

    nodes = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        host, port = row.get("host"), str(row.get("port"))
        if not isinstance(host, str):
            continue
        try:
            IPv4Address(host)
        except ValueError:
            continue
        if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
            continue
        nodes.append({"host": host, "port": int(port), "username": "", "password": "",
                      "exit_hint": "", "ttl": ttl})
    if not nodes:
        raise ValueError("1024Proxy 未返回可用节点，请检查服务器出口 IP 白名单、提取参数和配额")
    return nodes
