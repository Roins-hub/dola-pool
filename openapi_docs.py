"""对外接口文档：/docs 与 /openapi.json 只列调用方使用的接口，按用途分组并配中文说明。

管理面板接口（/api/admin/*）、面板静态页和内部路由不进文档；路由本身照常工作。
"""
from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi
from fastapi.routing import APIRoute

TITLE = "dola-pool 接口文档"

DESCRIPTION = """\
dola-pool 提供 OpenAI 兼容的视频、图片生成接口，并兼容火山 Ark 任务式协议。

**鉴权**：除「模型与状态」和视频短链外，所有接口都需要请求头
`Authorization: Bearer <API Key>`。

**调用流程**：提交视频任务（立即返回任务 ID 与 `queued`）→ 每 3～5 秒查询一次 →
`status=completed` 时读取 `video_url`，或调用内容接口下载。

完整说明（时长与扣点、分辨率、错误码、接入示例）见仓库中的 API.md。
"""

TAGS = [
    {"name": "视频生成", "description": "提交视频生成任务，支持 JSON 与 multipart 表单。"},
    {"name": "任务查询", "description": "查询任务状态、进度并下载成片。只能查询本 Key 创建的任务。"},
    {"name": "图片生成", "description": "豆包 Seedream 生图，同步返回。"},
    {"name": "Ark 兼容", "description": (
        "火山 Ark 任务式协议。以下四个路径前缀等价，文档只列其中一个："
        "`/api/v3/contents/generations/tasks`、`/v1/contents/generations/tasks`、"
        "`/v1/video/contents/generations/tasks`、`/seedance/v3/contents/generations/tasks`。")},
    {"name": "视频文件", "description": "成片地址，无需鉴权。"},
    {"name": "模型与状态", "description": "模型列表与服务健康状态，无需鉴权。"},
]

ARK_PATH = "/api/v3/contents/generations/tasks"

# (方法, 路径) → (分组, 标题, 说明)
PUBLIC_OPERATIONS = {
    ("POST", "/v1/videos/generations"): (
        "视频生成", "创建视频任务",
        "提交后立即返回任务 ID，状态为 `queued`。时长字段按 `duration` → `seconds` → "
        "`duration_seconds` 的顺序读取，都没有时为 10 秒。多余字段会被忽略。"),
    ("POST", "/v1/videos"): (
        "视频生成", "创建视频任务（返回 202）",
        "与「创建视频任务」逻辑相同，成功时返回 HTTP 202，供 Sora / new-api 风格的任务插件使用。"),
    ("GET", "/v1/videos/{task_id}"): (
        "任务查询", "查询视频任务",
        "`status` 依次为 `queued` → `processing` → `completed` / `failed`。"
        "`progress` 给出排队位次与预计耗时，可直接展示给用户。"),
    ("GET", "/v1/videos/{task_id}/content"): (
        "任务查询", "下载视频内容",
        "任务完成后返回视频文件；直链交付的任务返回 302 跳转到视频地址。未完成返回 409。"),
    ("GET", "/v/{name}"): (
        "视频文件", "视频短链",
        "`name` 为 `<任务ID>.mp4`，超分结果为 `<任务ID>-1080p.mp4`（或 `-2k` / `-4k`）。"
        "返回 302 跳转到当前有效的视频地址。"),
    ("POST", "/v1/images/generations"): (
        "图片生成", "生成图片",
        "OpenAI 兼容生图，模型为 `doubao-seedream-*`，只派给豆包账号。"),
    ("POST", "/v1/images/edits"): (
        "图片生成", "图生图 / 改图",
        "上传参考图（multipart 的 `image` / `image[]`）或在 JSON 里给图片 URL。"),
    ("POST", ARK_PATH): (
        "Ark 兼容", "创建任务（Ark）",
        "`content` 中的 `text` 作为提示词，`image_url` 作为参考图。返回任务 ID。"),
    ("GET", ARK_PATH + "/{task_id}"): (
        "Ark 兼容", "查询任务（Ark）",
        "状态映射：`queued`→`queued`、`processing`→`running`、`completed`→`succeeded`、`failed`→`failed`。"),
    ("GET", "/v1/models"): (
        "模型与状态", "模型列表", "返回可用的视频与图片模型。"),
    ("GET", "/health"): (
        "模型与状态", "健康检查",
        "返回服务版本、账号额度概况与队列积压，可用于提交前的容量探测。"),
}

NO_AUTH_PATHS = {"/v1/models", "/health", "/v/{name}"}

FIELD_DOCS = {
    "VideoGenRequest": {
        "model": "模型名，可用值见 `GET /v1/models`",
        "prompt": "提示词",
        "size": "尺寸，如 `1280x720`、`720x1280`，会换算成画幅",
        "ratio": "画幅：`16:9` / `9:16` / `1:1` / `4:3` / `3:4` / `21:9`",
        "execution_mode": "执行方式：`auto`（默认，由号池决定）/ `chat` / `work`",
        "video_count": "视频条数；`2` 仅用于 Dola 工作模式 15 秒",
        "duration": "时长（秒），可用值由模型决定",
        "seconds": "`duration` 的别名",
        "duration_seconds": "`duration` 的别名",
        "resolution": "分辨率：`720p`（默认）/ `1080p` / `2k` / `4k`；高于 720p 时在后台开启自动超分后生效",
        "reference_images": "参考图：公网 http(s) URL 或 `data:image/...;base64,...`",
        "reference_source": "参考图来源说明：`ai_generated` / `unspecified`；不传按服务端默认",
        "image_url": "参考图的兼容写法",
        "image": "参考图的兼容写法",
        "input_image": "参考图的兼容写法",
        "input_images": "参考图的兼容写法",
    },
    "TaskResponse": {
        "id": "任务 ID",
        "status": "`queued` / `processing` / `completed` / `failed`",
        "model": "模型名",
        "prompt": "提示词",
        "video_url": "成片地址，`completed` 时有值",
        "videos": "多条视频时的列表，每项含地址和实际时长",
        "error": "失败原因，`failed` 时有值",
        "failure_code": "失败错误码；`429` 表示号池额度或次数已用完",
        "upstream_error": "上游诊断信息（不含凭据与地址）",
        "execution_mode": "实际执行方式 `chat` / `work`；尚未派到账号时可能为 `auto`",
        "progress": "排队与进度：`state`、`position`、`eta_seconds`、`message` 等",
        "video_url_hd": "超分后的高清地址；没有超分时为 null",
        "resolution": "服务端识别出的分辨率档位",
        "upscale_note": "自动超分的说明",
    },
    "ImageGenRequest": {
        "model": "生图模型，如 `doubao-seedream-5.0-flash`",
        "prompt": "提示词",
        "n": "张数",
        "size": "尺寸，如 `1536x1024`",
        "ratio": "画幅",
        "response_format": "`url`（默认）或 `b64_json`",
        "reference_images": "参考图 URL 或 data URL",
        "image": "参考图的兼容写法",
        "image_url": "参考图的兼容写法",
        "images": "参考图的兼容写法",
    },
}

VIDEO_MULTIPART = {
    "type": "object",
    "required": ["prompt"],
    "properties": {
        "model": {"type": "string"},
        "prompt": {"type": "string"},
        "seconds": {"type": "string", "description": "时长（秒）；也可写 `duration`"},
        "size": {"type": "string"},
        "ratio": {"type": "string"},
        "resolution": {"type": "string"},
        "execution_mode": {"type": "string", "enum": ["auto", "chat", "work"]},
        "reference_source": {"type": "string", "enum": ["ai_generated", "unspecified"]},
        "image[]": {"type": "array", "items": {"type": "string", "format": "binary"},
                    "description": "参考图文件；也接受 `image`、`input_image`、`first_frame`、`last_frame`"},
    },
}

IMAGE_MULTIPART = {
    "type": "object",
    "required": ["prompt"],
    "properties": {
        "model": {"type": "string"},
        "prompt": {"type": "string"},
        "n": {"type": "string"},
        "size": {"type": "string"},
        "response_format": {"type": "string"},
        "image[]": {"type": "array", "items": {"type": "string", "format": "binary"},
                    "description": "参考图文件；也接受 `image`"},
    },
}

ARK_REQUEST = {
    "type": "object",
    "required": ["content"],
    "properties": {
        "model": {"type": "string", "example": "seedance-2.0-fast"},
        "content": {
            "type": "array",
            "description": "`text` 项为提示词，`image_url` 项为参考图",
            "items": {"type": "object"},
            "example": [
                {"type": "text", "text": "一只柴犬在雪地里奔跑"},
                {"type": "image_url", "image_url": {"url": "https://example.com/dog.jpg"}},
            ],
        },
        "duration": {"type": "integer", "example": 10},
        "ratio": {"type": "string", "example": "16:9"},
        "resolution": {"type": "string"},
        "execution_mode": {"type": "string", "enum": ["auto", "chat", "work"]},
    },
}

VIDEO_EXAMPLE = {"model": "seedance-2.0-fast", "prompt": "一只猫在窗台上看雨",
                 "size": "720x1280", "duration": 10}
IMAGE_EXAMPLE = {"model": "doubao-seedream-5.0-flash", "prompt": "雪地里的红色狐狸", "size": "1536x1024"}
IMAGE_EDIT_EXAMPLE = {"model": "doubao-seedream-5.0-flash", "prompt": "把背景换成夜晚的城市",
                      "reference_images": ["https://example.com/ref.jpg"]}
ARK_EXAMPLE = {"model": "seedance-2.0-fast", "duration": 10, "ratio": "16:9", "content": [
    {"type": "text", "text": "一只柴犬在雪地里奔跑"},
    {"type": "image_url", "image_url": {"url": "https://example.com/dog.jpg"}}]}

TASK_QUEUED = {"id": "video_5f3c2a", "status": "queued", "model": "seedance-2.0-fast",
               "prompt": "一只猫在窗台上看雨", "execution_mode": "chat",
               "progress": {"state": "queued", "position": 1, "ahead": 0, "eta_seconds": 260,
                            "eta_text": "约 4 分钟", "message": "排队中，预计约 4 分钟"}}
TASK_DONE = {"id": "video_5f3c2a", "status": "completed", "model": "seedance-2.0-fast",
             "prompt": "一只猫在窗台上看雨", "execution_mode": "chat",
             "video_url": "https://your-domain/v/video_5f3c2a.mp4", "error": None,
             "progress": {"state": "done", "message": "已完成"}}


def _json(description: str, example, schema: dict | None = None) -> dict:
    media = {"example": example}
    if schema:
        media["schema"] = schema
    return {"description": description, "content": {"application/json": media}}


RESPONSES = {
    ("POST", "/v1/videos/generations"): {"200": _json("任务已受理", TASK_QUEUED, {"$ref": "#/components/schemas/TaskResponse"})},
    ("POST", "/v1/videos"): {"202": _json("任务已受理", TASK_QUEUED, {"$ref": "#/components/schemas/TaskResponse"})},
    ("GET", "/v1/videos/{task_id}"): {"200": _json("任务信息", TASK_DONE, {"$ref": "#/components/schemas/TaskResponse"})},
    ("GET", "/v1/videos/{task_id}/content"): {
        "200": {"description": "视频文件", "content": {"video/mp4": {"schema": {"type": "string", "format": "binary"}}}},
        "302": {"description": "直链交付的任务跳转到视频地址"},
        "409": {"description": "视频尚未完成"}},
    ("GET", "/v/{name}"): {"302": {"description": "跳转到当前有效的视频地址"},
                           "404": {"description": "视频不存在或未完成"}},
    ("POST", "/v1/images/generations"): {"200": _json("生成结果", {
        "created": 1792373000, "model": "Seedream 5.0 Flash",
        "data": [{"url": "https://your-domain/videos/img_8d1e.png"}]})},
    ("POST", "/v1/images/edits"): {"200": _json("生成结果", {
        "created": 1792373000, "model": "Seedream 5.0 Flash",
        "data": [{"url": "https://your-domain/videos/img_8d1f.png"}]})},
    ("POST", ARK_PATH): {"200": _json("任务已受理", {"id": "video_5f3c2a", "status": "queued"})},
    ("GET", ARK_PATH + "/{task_id}"): {"200": _json("任务信息", {
        "id": "video_5f3c2a", "model": "seedance-2.0-fast", "status": "succeeded",
        "created_at": 1789804800, "updated_at": 1789804923,
        "content": {"video_url": "https://your-domain/v/video_5f3c2a.mp4"}})},
    ("GET", "/v1/models"): {"200": _json("模型列表", {"object": "list", "data": [
        {"id": "seedance-2.0-fast", "object": "model", "owned_by": "dola-pool", "created": 0},
        {"id": "doubao-seedance-2.0-fast", "object": "model", "owned_by": "dola-pool-doubao", "created": 0},
        {"id": "doubao-seedream-5.0-flash", "object": "model", "owned_by": "dola-pool-doubao", "created": 0}]})},
    ("GET", "/health"): {"200": _json("服务状态", {
        "ok": True, "version": "2.8.9", "available": True, "pending_tasks": 0, "max_pending_tasks": 100,
        "queue": {"queued": 0, "running": 0, "workers": 0, "typical_seconds": 260, "eta_text": "约 4 分钟"}})},
}


def _ref(name: str) -> dict:
    return {"$ref": "#/components/schemas/" + name}


def _add_model(schema: dict, model) -> None:
    body = model.model_json_schema(ref_template="#/components/schemas/{model}")
    defs = body.pop("$defs", {})
    components = schema.setdefault("components", {}).setdefault("schemas", {})
    components.update(defs)
    components[model.__name__] = body


def _describe_fields(schema: dict) -> None:
    components = schema.get("components", {}).get("schemas", {})
    for model_name, docs in FIELD_DOCS.items():
        props = components.get(model_name, {}).get("properties", {})
        for field, text in docs.items():
            if field in props:
                props[field]["description"] = text


def _request_bodies(path: str, method: str) -> dict | None:
    if method == "post" and path in ("/v1/videos/generations", "/v1/videos"):
        return {"required": True, "content": {
            "application/json": {"schema": _ref("VideoGenRequest"), "example": VIDEO_EXAMPLE},
            "multipart/form-data": {"schema": VIDEO_MULTIPART},
        }}
    if method == "post" and path == "/v1/images/generations":
        return {"required": True, "content": {
            "application/json": {"schema": _ref("ImageGenRequest"), "example": IMAGE_EXAMPLE}}}
    if method == "post" and path == "/v1/images/edits":
        return {"required": True, "content": {
            "application/json": {"schema": _ref("ImageGenRequest"), "example": IMAGE_EDIT_EXAMPLE},
            "multipart/form-data": {"schema": IMAGE_MULTIPART},
        }}
    if method == "post" and path == ARK_PATH:
        return {"required": True, "content": {"application/json": {"schema": ARK_REQUEST, "example": ARK_EXAMPLE}}}
    return None


def build_schema(app: FastAPI, version: str, request_models=()) -> dict:
    wanted_paths = {path for _method, path in PUBLIC_OPERATIONS}
    routes = [r for r in app.routes if isinstance(r, APIRoute) and r.path in wanted_paths]
    schema = get_openapi(title=TITLE, version=version, description=DESCRIPTION,
                         routes=routes, tags=TAGS)
    for model in request_models:
        _add_model(schema, model)
    schema.setdefault("components", {})["securitySchemes"] = {
        "bearer": {"type": "http", "scheme": "bearer",
                   "description": "管理面板「API 密钥」中创建的 Key"}}
    for path, item in list(schema.get("paths", {}).items()):
        for method in list(item):
            meta = PUBLIC_OPERATIONS.get((method.upper(), path))
            if not meta:
                del item[method]
                continue
            op = item[method]
            op["tags"], op["summary"], op["description"] = [meta[0]], meta[1], meta[2]
            params = [p for p in op.get("parameters", [])
                      if not (p.get("in") == "header" and p.get("name", "").lower() == "authorization")]
            if params:
                op["parameters"] = params
            else:
                op.pop("parameters", None)
            body = _request_bodies(path, method)
            if body:
                op["requestBody"] = body
            op["responses"] = RESPONSES[(method.upper(), path)]
            if path not in NO_AUTH_PATHS:
                op["security"] = [{"bearer": []}]
        if not item:
            del schema["paths"][path]
    for unused in ("HTTPValidationError", "ValidationError"):
        schema["components"].get("schemas", {}).pop(unused, None)
    _describe_fields(schema)
    return schema


def install(app: FastAPI, version: str, request_models=()) -> None:
    """接管 /openapi.json；/docs 由面板同风格的 web/docs.html 渲染（见 server.py）。"""
    app.title, app.description, app.openapi_tags = TITLE, DESCRIPTION, TAGS

    def openapi() -> dict:
        if app.openapi_schema is None:
            app.openapi_schema = build_schema(app, version, request_models)
        return app.openapi_schema

    app.openapi = openapi
