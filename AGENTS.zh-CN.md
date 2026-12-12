# Repository Guidelines

## 项目结构

FastAPI 入口 `server.py` 提供生成接口和管理接口。业务包按职责放在 `dola_pool/` 下。`scheduling/browser_pool.py` 负责账号调度，`tasks/store.py` 用 SQLite 保存任务，`config.py` 读取配置。修改上游请求时，先查看 `protocol/` 下对应站点的实现。完整导航见 [架构说明](ARCHITECTURE.md)。

管理面板和接口文档分别位于 `web/index.html` 和 `web/docs.html`。字体放在 `web/fonts/`，说明文档配图放在 `assets/`。修改静态页面后刷新浏览器即可，无需执行 npm 构建。

## 本地开发与构建

建议使用与 CI 一致的 Python 3.12，并确保命令行能找到 Node.js 18+、`ffmpeg` 和 `ffprobe`。在仓库根目录执行以下命令。

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt
uvicorn server:app --host 127.0.0.1 --port 8000
```

启动后访问 `http://127.0.0.1:8000/`。调试 Patchright 浏览器流程前，运行 `python -m patchright install chromium`。

使用 `docker build -t dola-pool:local .` 从本地源码构建镜像。默认的 `docker compose up -d` 使用预构建镜像，启动前需按 `deploy/dola.env.example` 准备根目录的 `dola.env`。

## 代码风格

Python 使用四个空格缩进。模块、函数和变量采用 `snake_case`，类名采用 `PascalCase`，常量采用 `UPPER_SNAKE_CASE`。沿用相邻代码的类型标注和异步写法。仓库未统一配置格式化或静态检查工具，修改 HTML 和 JavaScript 时保留原有排版及多语言文案。

## 测试

在 `tests/test_<功能>.py` 中编写 pytest 用例，函数名用 `test_<预期行为>`。用 `tmp_path` 隔离数据库，用 `monkeypatch` 模拟上游响应。修改重试逻辑时，验证已有会话的任务在等待超时后不会重复提交。

- 运行 `python -m pytest -q tests/test_store.py` 检查任务存储和恢复。
- 提交前运行 `python -m pytest -q tests`，与 CI 保持一致。当前未设置最低覆盖率。

## 提交与合并请求

提交标题可用简短中文概括改动，也可沿用 `fix(queue): ...`、`feat(panel): ...` 或 `docs: ...`。合并请求应说明问题、行为变化和验证结果。有关联议题时附上链接，修改面板时附截图。接口或使用方式变化时同步更新 `API.md` 或 `USAGE.md`。

## 配置与敏感数据

配置优先级从高到低依次为进程环境变量、`DOLA_ENV_FILE` 指定的文件和 `.env.local`。对外提供服务前设置 `DOLA_API_KEYS` 和 `DOLA_ADMIN_KEY`。请勿提交密钥、Cookie、`accounts/`、数据库或 `debug/` 中的截图。
