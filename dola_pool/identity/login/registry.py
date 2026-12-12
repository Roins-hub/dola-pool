"""按平台注册登录方式。顺序即面板展示顺序，同名方式可以跨平台复用。"""
from dataclasses import dataclass
from typing import Awaitable, Callable

from .interaction import LoginControl
from .models import LoginActions, LoginRequest, LoginResult
from .platforms import Platform


@dataclass(frozen=True)
class Provider:
    key: str
    label: str
    form: str
    source: str
    validate: Callable[[LoginRequest], None]
    run: Callable[[LoginRequest, LoginControl, LoginActions], Awaitable[LoginResult]]
    bind_before_login: bool = True
    requires_proxy: bool = False
    save_credentials: bool = False
    cancellable: bool = False


class LoginRegistry:
    def __init__(self, normalize: Callable[[LoginRequest], LoginRequest] | None = None):
        self.normalize = normalize or (lambda body: body)
        self.platforms: dict[str, Platform] = {}
        self.methods: dict[str, dict[str, Provider]] = {}

    def register(self, platform: Platform, *providers: Provider):
        if self.platforms.get(platform.key, platform) != platform:
            raise ValueError("同一平台不能使用不同的配置")
        self.platforms[platform.key] = platform
        choices = self.methods.setdefault(platform.key, {})
        for provider in providers:
            if provider.key in choices:
                raise ValueError(f"重复登录方式 {platform.key}/{provider.key}")
            choices[provider.key] = provider

    def resolve(self, site: str, method: str) -> Provider:
        try:
            return self.methods[site][method]
        except KeyError:
            raise ValueError("所选平台不支持该登录方式") from None

    def catalog(self) -> dict:
        return {key: {
            "label": platform.label,
            "methods": {p.key: {"label": p.label, "form": p.form, "requires_proxy": p.requires_proxy}
                        for p in self.methods[key].values()},
        } for key, platform in self.platforms.items()}
