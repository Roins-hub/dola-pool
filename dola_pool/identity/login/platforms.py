"""站点的浏览器参数和登录态判定。"""
from dataclasses import dataclass

from protocol.doubao_site import USER_AGENT as DOUBAO_USER_AGENT


@dataclass(frozen=True)
class Platform:
    key: str
    label: str
    chat_url: str
    locale: str
    timezone: str | None = None
    session_cookie: str = "sessionid"
    user_agent: str | None = None

    def signed_in(self, cookies: list[dict]) -> bool:
        return any(c.get("name") == self.session_cookie and c.get("value") for c in cookies)


DOLA = Platform("dola", "Dola", "https://www.dola.com/chat", "ja-JP", "Asia/Tokyo")
DOUBAO = Platform("doubao", "豆包（Doubao）", "https://www.doubao.com/chat/", "zh-CN",
                  "Asia/Shanghai", user_agent=DOUBAO_USER_AGENT)
