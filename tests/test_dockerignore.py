"""确保 Docker 构建上下文和仓库忽略规则排除敏感数据、调试截图与本地交接资料。"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _rules(filename: str) -> set[str]:
    return {
        line.strip()
        for line in (ROOT / filename).read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }


def test_dockerignore_excludes_private_runtime_and_handoff_files():
    rules = _rules(".dockerignore")
    required = {
        ".handoff/",
        "HANDOFF.md",
        "accounts/",
        "data/",
        "downloads/",
        "refs/",
        "thumbs/",
        "debug/",
        "update/",
        "*.db",
        "*.db-*",
        "dola.env",
        ".env*",
        "cookies.txt",
        "cred.key",
        "*.key",
        "creds.json",
        "*.har",
        "*.log",
        ".venv/",
    }
    missing = sorted(required - rules)
    assert not missing, f".dockerignore 缺少敏感路径排除项: {missing}"


def test_gitignore_excludes_private_handoff_files():
    rules = _rules(".gitignore")
    for entry in (".handoff/", "HANDOFF.md", "/cred.key", "*.key", "debug/", "accounts/", "*.db"):
        assert entry in rules
