# dola-pool 代码结构与调用链

首次阅读建议从 [应用入口](server.py#L167) → [视频任务提交](server.py#L1422) → [账号调度](dola_pool/scheduling/browser_pool.py#L2467) → [生成方式选择](dola_pool/scheduling/browser_pool.py#L1942) 开始。使用 CodeTour 时可打开 [18 步源码导览](.tours/architect-dola-pool.tour)。

## 1. 仓库布局

`server.py` 保留 FastAPI 应用、路由注册和跨模块任务编排。核心业务按职责放在 `dola_pool/`，独立的诊断工具放在 `scripts/`。

```text
dola-pool/
├── server.py                 服务入口，启动命令为 uvicorn server:app
├── config.py                 环境变量、本地文件和默认配置
├── dola_pool/
│   ├── api/                  客户和管理员模型、请求解析、校验、OpenAPI
│   ├── tasks/                任务持久化、结果组装
│   ├── scheduling/           派单、并发、账号分组、额度
│   ├── generation/           模型路由、纯 API 视频和图片生成
│   ├── automation/           浏览器会话、视频执行和工作模式
│   ├── dialogue/             提示词、追问应答、错误解释
│   ├── media/                参考图、视频元数据、超分、交付
│   ├── identity/             账号接入、凭据、管理员与会话
│   ├── network/              代理、账号绑定和连接
│   └── core/                 运行设置、服务生命周期、更新
├── protocol/                 两个站点复用的协议及 Node.js 脚本
├── web/                      管理面板和接口文档
├── extensions/               浏览器扩展
├── assets/                   文档图片
├── scripts/                  独立工具，按 python -m scripts.<模块名> 调用
├── tests/                    pytest 用例及 Node.js 测试脚本
├── deploy/、docker/          安装、部署、容器入口和更新脚本
└── .github/workflows/        自动测试和镜像构建
```

### 按修改目标定位代码

| 修改目标 | 先看 | 相关实现 |
| --- | --- | --- |
| 客户请求和响应字段 | [客户模型](dola_pool/api/schemas.py) | [解析 JSON 与表单](dola_pool/api/parsing.py)、[校验模型和时长](dola_pool/api/validation.py) |
| 面板接口字段 | [管理模型](dola_pool/api/admin_schemas.py) | [页面](web/index.html)和 [FastAPI 路由](server.py) |
| 账号状态与额度 | [账号分组](dola_pool/scheduling/groups.py) | [额度日和计费](dola_pool/scheduling/quota.py)、[并发限制](dola_pool/scheduling/concurrency.py) |
| 客户看到的成片 | [任务结果](dola_pool/tasks/results.py) | [视频元数据](dola_pool/media/metadata.py)、[短链接](dola_pool/media/video_link.py) |

从仓库根目录启动。原有 `login.py`、`verify_login.py` 和 `add_account.py` 保留命令行入口。直接使用 Python 模块的外部脚本需要更新导入，例如 `from dola_pool.tasks.store import TaskStore`。

## 2. 请求如何流转

箭头表示主要调用或数据写入方向。管理面板、客户接口和后台任务共享同一组服务对象。

```mermaid
flowchart TD
    V["视频客户端 · OpenAI / Ark"] --> S["server.py · _submit_task"]
    I["图片生成 / 编辑"] --> G["server.py · _generate_images"]
    UI["web/index.html"] --> A["server.py · /api/admin/*"]
    S -->|写入排队记录| T[("tasks.db")]
    S -->|启动后台协程| R["_run_task"]
    R -->|回调更新进度与结果| T
    R --> B["BrowserPool.generate_video"]
    G -->|等待结果| IMG["BrowserPool.generate_image"]
    A --> T
    A --> P["账号、代理、用户管理"]
    P --> U[("pool_usage.db")]
    B --> U
    B --> E["_generate_effective"]
    E --> D["Dola 协议 · pure_api_gen.py"]
    E --> DB["豆包协议 · doubao_gen.py"]
    E --> C["Dola 浏览器 · video_worker_ui.py"]
    E --> W["工作模式 · video_worker_agent.py"]
    IMG --> IM["豆包图片 · image_gen.py"]
    D --> H["protocol/"]
    DB --> H
    IM --> H
```

| 入口 | 处理位置 | 调用方拿到什么 |
| --- | --- | --- |
| `POST /v1/videos`、`/v1/videos/generations` | [create_video](server.py#L1380) | 任务 ID 和初始状态。前者通过[兼容入口](server.py#L1415)返回 HTTP 202 |
| `POST /api/v3/contents/generations/tasks` 等 | [Ark 解析](server.py#L2330)与[四组路径注册](server.py#L2445) | 复用视频任务，查询时将 `processing` 映射为 `running`，`completed` 映射为 `succeeded` |
| `GET /v1/videos/{task_id}` 及其 `/content` | [查询](server.py#L2175)和[下载](server.py#L2194) | 按 API Key 查找所属任务，分别返回任务详情、视频内容或重定向 |
| `POST /v1/images/generations`、`/v1/images/edits` | [_generate_images](server.py#L2234) → [generate_image](dola_pool/scheduling/browser_pool.py#L2194) → [image_gen.py](dola_pool/generation/image_gen.py#L145) | 同一次请求内返回图片结果，无需轮询视频任务 |
| `/`、`/api/admin/*`、`/docs` | [面板请求封装](web/index.html#L1067)、[管理鉴权](server.py#L300)、[文档及静态挂载](server.py#L4205) | 管理页面、后台操作和接口说明 |

## 3. 一条视频任务的生命周期

1. **接收与入库。** [_submit_task](server.py#L1422) 校验模型、时长和参考图，调用 [TaskStore.create](dola_pool/tasks/store.py#L239) 检查配额并写入 `queued`。随后 [asyncio.create_task](server.py#L1526) 在服务进程内启动后台协程。SQLite 保存任务记录，Python 协程负责执行。
2. **等待资源。** [_run_task](server.py#L391) 等待 API Key 的并发名额，准备参考图，再进入 [全局并发控制](dola_pool/scheduling/browser_pool.py#L2501)和[单账号互斥](dola_pool/scheduling/browser_pool.py#L231)。拿到 Key 名额时仍可能排队。
3. **选择账号和执行方式。** [sites.py](dola_pool/generation/sites.py#L43) 按模型表确定站点。[候选排序](dola_pool/scheduling/browser_pool.py#L554)和[派单循环](dola_pool/scheduling/browser_pool.py#L2601)结合额度、权重、账号状态与模式筛选。开始尝试账号时，[on_account_try](server.py#L483) 写入 `processing`。上游接受任务后，[on_conversation_id](server.py#L424) 保存账号和会话 ID。
4. **记录与交付。** [_completion_fields](dola_pool/tasks/results.py#L18) 将结果整理为本地 `/videos/` 地址或 `/v/` 短链接。原片完成后，后台可按设置执行[超分](server.py#L1736)和[对象存储转存](server.py#L1972)。启用自动超分时，[_client_video](server.py#L1720) 在高清版就绪前仍可返回 `processing`，超分失败则交付原片。

### 重启和超时如何处理

| 触发条件 | 处理方式 |
| --- | --- |
| 服务重启，任务仍在执行 | [recover_runtime_jobs](dola_pool/tasks/store.py#L652) 将 `processing` 退回 `queued`，保留已有会话对应的账号 |
| 排队记录有账号和会话 ID | [启动恢复](server.py#L1168) 调用 [_resume_task](server.py#L1014)，按模式续查原会话，避免重复提交 |
| 排队记录缺少账号或会话 ID | [recoverable_queued_tasks](dola_pool/tasks/store.py#L516) 找出记录，重新进入 `_run_task`。工作模式另有分段状态 |
| 等待上游超时 | [满足恢复条件时](server.py#L641) 设置 `recover_state=watching` 并后台续查。该字段与主任务的 `status` 分开记录 |

## 4. 模块职责与依赖

| 常见问题 | 先看哪里 | 再看哪里 |
| --- | --- | --- |
| 哪个号能接任务？ | [BrowserPool.generate_video](dola_pool/scheduling/browser_pool.py#L2467) 负责实际派单与重试 | [_sync_engine](dola_pool/scheduling/browser_pool.py#L2261) 用账号和代理状态构造 [AccountPool](dola_pool/scheduling/pool.py#L149)，用于路由预览、探测等操作 |
| 哪个模块提交视频？ | [_generate_effective](dola_pool/scheduling/browser_pool.py#L1942) 综合站点、账号类型和模式分流 | Dola [纯 API](dola_pool/generation/pure_api_gen.py#L1309)或[浏览器](dola_pool/automation/video_worker_ui.py#L1277)、[豆包普通模式](dola_pool/generation/doubao_gen.py#L715)、[两站工作模式](dola_pool/automation/video_worker_agent.py#L1646) |
| 工作模式怎样分段？ | [work_reply.py](dola_pool/dialogue/work_reply.py#L77) 判断模式，[generate_work_pair](dola_pool/scheduling/browser_pool.py#L1655) 组织两段任务 | [work_pair.py](dola_pool/automation/work_pair.py#L46) 负责取尾帧和拼接。普通协议路径的长视频逻辑另见 [pure_api_gen.py](dola_pool/generation/pure_api_gen.py) |
| 两个站点为什么会同时受影响？ | [doubao_site.load](protocol/doubao_site.py#L33) 为豆包加载独立的协议模块实例 | [dola_pure_api.py](protocol/dola_pure_api.py) 的公共逻辑由两站复用，站点参数各自保存 |
| 面板数据来自哪里？ | [loadTasks](web/index.html#L4546) 调用 [api](web/index.html#L1067) | [admin_tasks](server.py#L3973) 查询任务。客户接口另走 [get_for_client](dola_pool/tasks/store.py#L443)，按 API Key 区分任务 |
| 设置修改后怎样生效？ | [config.py](config.py#L6) 依次读取进程环境、指定文件和本地默认值 | 面板[保存运行参数](server.py#L3960)后更新进程内配置，重启时由 [apply_saved](dola_pool/core/runtime_settings.py#L87) 恢复 |

### 账号登录如何扩展

[管理面板](web/index.html#L3605) 从 `GET /api/admin/accounts` 的 `login_platforms` 读取平台、表单和代理要求。单账号请求通过 `POST /api/admin/accounts` 提交。旧客户端可省略平台和登录方式，Cookie 导入按域名识别站点。

```mermaid
flowchart LR
    A[添加账号] --> B[LoginRegistry 解析平台和方式]
    B --> C[LoginService 排队和绑定代理]
    C --> D[Google 或 Apple]
    C --> E[豆包扫码]
    C --> F[Cookie 导入]
    D --> G[持久化浏览器资料]
    E --> H[验证 Cookie 登录态]
    F --> H
    G --> I[LoginResult]
    H --> I
    I --> J[账号池记录来源和验证结果]
```

1. 在 [platforms.py](dola_pool/identity/login/platforms.py) 定义站点参数。在 [providers.py](dola_pool/identity/login/providers.py) 注册平台与策略的组合。两站共用同一个 Cookie 策略。
2. 策略提供参数校验和异步执行函数，返回 `LoginResult`。浏览器通过 [runtime.py](dola_pool/identity/login/runtime.py) 管理。新建的持久化资料仅在成功关闭浏览器后发布。扫码窗口用一次性上下文，扫码完成后复用 Cookie 导入。
3. [LoginService](dola_pool/identity/login/service.py) 管理排队、代理、任务状态与入池。[LoginControl](dola_pool/identity/login/interaction.py) 处理人工确认。优先复用已有表单，新增输入形式时再扩展面板的 `loginForms`。
4. 从 `GET /api/admin/jobs` 读取状态。`phase` 显示细分阶段，`verified` 表示登录态是否通过验证。任务成功只表示账号已添加。面板通过 `login-answer` 和 `login-cancel` 提交确认和取消，旧版 Apple 接口仍可用。

## 5. 数据存放位置

以下为从源码启动时的默认路径。容器路径由 [Dockerfile](Dockerfile) 和 [Compose](docker-compose.yml) 配置，默认将容器的 `/data` 挂载到宿主机 `./data`。

| 位置 | 内容 | 读写模块 |
| --- | --- | --- |
| `tasks.db` | 视频任务、客户 API Key、应用设置 | [TaskStore](dola_pool/tasks/store.py#L28) |
| `pool_usage.db` | 账号元数据、用量、代理及绑定关系、面板用户与会话 | [BrowserPool](dola_pool/scheduling/browser_pool.py#L278)、[proxy_store](dola_pool/network/proxy_store.py#L76)、[user_store](dola_pool/identity/user_store.py#L19) |
| `accounts/<账号>/` | 账号会话文件与浏览器配置目录 | [cookie_login](dola_pool/identity/cookie_login.py)、[browser](dola_pool/automation/browser.py)、[_pure_state](dola_pool/scheduling/browser_pool.py#L1878) |
| `refs/`、`thumbs/` | 参考图临时文件、供面板查看的缩略图 | [references.py](dola_pool/media/references.py#L48) |
| `downloads/` | 本地生成结果，映射到 `/videos/` | [静态挂载](server.py#L188)、[对象存储](dola_pool/media/object_storage.py#L209)、[超分](dola_pool/media/upscale.py) |

## 6. 按改动选择测试

| 改动范围 | 推荐回归用例 |
| --- | --- |
| 账号登录与扩展 | [注册与调度](tests/test_login_service.py)、[Apple 授权](tests/test_apple_login.py)、[豆包扫码](tests/test_doubao_login.py)、[面板交互](tests/test_ui_responsiveness.py) |
| 模型路由与执行方式 | [模型映射](tests/test_model_routing.py)、[执行模式](tests/test_execution_modes.py)、[工作模式](tests/test_work_execution.py) |
| 排队、并发与恢复 | [排队进度](tests/test_queue_progress.py)、[并发](tests/test_concurrency.py)、[重启](tests/test_restart_recovery.py)、[避免重复提交](tests/test_resume_no_resubmit.py) |
| 生图与媒体交付 | [生图](tests/test_image.py)、[参考图](tests/test_reference_images.py)、[超分](tests/test_upscale.py)、[对象存储](tests/test_object_storage.py) |
| 面板与运行配置 | [管理员会话](tests/test_admin_sessions.py)、[运行设置](tests/test_runtime_settings.py)、[任务列表](tests/test_task_ui_regressions.py)、[交互响应](tests/test_ui_responsiveness.py) |

在仓库根目录运行 `python -m pytest -q tests/test_model_routing.py` 可单独验证模型路由。完整命令见 [CI 工作流](.github/workflows/tests.yml)。

<details>
<summary>附录 · 按目录查找全部业务模块和独立工具</summary>

| 目录 | 源文件 |
| --- | --- |
| `dola_pool/identity/` | [add_account.py](dola_pool/identity/add_account.py)、[apple_login.py](dola_pool/identity/apple_login.py)、[cookie_export.py](dola_pool/identity/cookie_export.py)、[cookie_import.py](dola_pool/identity/cookie_import.py)、[cookie_login.py](dola_pool/identity/cookie_login.py)、[cred_store.py](dola_pool/identity/cred_store.py)、[credential_import.py](dola_pool/identity/credential_import.py)、[doubao_account.py](dola_pool/identity/doubao_account.py)、[doubao_login.py](dola_pool/identity/doubao_login.py)、[login/](dola_pool/identity/login/)、[login_verification.py](dola_pool/identity/login_verification.py)、[user_store.py](dola_pool/identity/user_store.py) |
| `dola_pool/api/` | [admin_schemas.py](dola_pool/api/admin_schemas.py)、[compress.py](dola_pool/api/compress.py)、[openapi_docs.py](dola_pool/api/openapi_docs.py)、[parsing.py](dola_pool/api/parsing.py)、[schemas.py](dola_pool/api/schemas.py)、[validation.py](dola_pool/api/validation.py) |
| `dola_pool/automation/` | [browser.py](dola_pool/automation/browser.py)、[browser_feedback.py](dola_pool/automation/browser_feedback.py)、[browser_hello_probe.py](dola_pool/automation/browser_hello_probe.py)、[browser_video_params.py](dola_pool/automation/browser_video_params.py)、[cloak_retry.py](dola_pool/automation/cloak_retry.py)、[gap.py](dola_pool/automation/gap.py)、[stress_test.py](dola_pool/automation/stress_test.py)、[video_probe.py](dola_pool/automation/video_probe.py)、[video_worker.py](dola_pool/automation/video_worker.py)、[video_worker_agent.py](dola_pool/automation/video_worker_agent.py)、[video_worker_ui.py](dola_pool/automation/video_worker_ui.py)、[work_pair.py](dola_pool/automation/work_pair.py) |
| `dola_pool/core/` | [runtime_settings.py](dola_pool/core/runtime_settings.py)、[service_state.py](dola_pool/core/service_state.py)、[updater.py](dola_pool/core/updater.py) |
| `dola_pool/dialogue/` | [dola_responder.py](dola_pool/dialogue/dola_responder.py)、[failure_text.py](dola_pool/dialogue/failure_text.py)、[generation_errors.py](dola_pool/dialogue/generation_errors.py)、[prompt_context.py](dola_pool/dialogue/prompt_context.py)、[upstream_error.py](dola_pool/dialogue/upstream_error.py)、[upstream_reply.py](dola_pool/dialogue/upstream_reply.py)、[work_reply.py](dola_pool/dialogue/work_reply.py) |
| `dola_pool/generation/` | [doubao_gen.py](dola_pool/generation/doubao_gen.py)、[image_gen.py](dola_pool/generation/image_gen.py)、[pure_api_gen.py](dola_pool/generation/pure_api_gen.py)、[pure_signer.py](dola_pool/generation/pure_signer.py)、[sites.py](dola_pool/generation/sites.py) |
| `dola_pool/media/` | [metadata.py](dola_pool/media/metadata.py)、[object_storage.py](dola_pool/media/object_storage.py)、[references.py](dola_pool/media/references.py)、[upscale.py](dola_pool/media/upscale.py)、[video_link.py](dola_pool/media/video_link.py) |
| `dola_pool/network/` | [account_proxy_selection.py](dola_pool/network/account_proxy_selection.py)、[account_transport.py](dola_pool/network/account_transport.py)、[proxy_1024.py](dola_pool/network/proxy_1024.py)、[proxy_kdl.py](dola_pool/network/proxy_kdl.py)、[proxy_store.py](dola_pool/network/proxy_store.py)、[socks_relay.py](dola_pool/network/socks_relay.py) |
| `dola_pool/scheduling/` | [browser_pool.py](dola_pool/scheduling/browser_pool.py)、[concurrency.py](dola_pool/scheduling/concurrency.py)、[groups.py](dola_pool/scheduling/groups.py)、[pool.py](dola_pool/scheduling/pool.py)、[quota.py](dola_pool/scheduling/quota.py) |
| `dola_pool/tasks/` | [results.py](dola_pool/tasks/results.py)、[store.py](dola_pool/tasks/store.py) |
| `scripts/` | [captcha_probe.py](scripts/captcha_probe.py)、[check_conv.py](scripts/check_conv.py)、[diag_conv.py](scripts/diag_conv.py)、[diag_raw.py](scripts/diag_raw.py)、[diag_raw2.py](scripts/diag_raw2.py)、[gap_exp.py](scripts/gap_exp.py)、[mini_test.py](scripts/mini_test.py)、[probe.py](scripts/probe.py)、[ui_explore.py](scripts/ui_explore.py) |

</details>
