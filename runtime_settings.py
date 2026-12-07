"""面板「设置」页里可以直接改的运行参数。

这些参数原来只能写在 dola.env 里、改完要重启。这里挑出运行时按 `config.X` 读取的那些：
面板保存后写进任务库的 settings 表并立即改 `config`，重启时再按保存的值覆盖环境变量。
清除（传 null）= 回到 dola.env / 内置默认值。
"""
import json

import config

STORE_KEY = "runtime_settings"

# kind：int / float / bool；scale：面板显示单位与 config 单位（秒）的换算，比如分钟 = 60
ITEMS = [
    {"key": "MAX_PENDING_TASKS", "group": "排队与重试", "label": "待处理任务上限", "kind": "int",
     "min": 0, "max": 100000, "unit": "条",
     "hint": "排队中和生成中的任务合计超过这个数时，新请求直接返回繁忙。0 = 不限制。"},
    {"key": "MAX_QUEUE_WAIT_SECONDS", "group": "排队与重试", "label": "排队最长等待", "kind": "int",
     "min": 1, "max": 1440, "unit": "分钟", "scale": 60,
     "hint": "还没提交到上游的任务排队超过这个时间就判失败，不让调用方一直等。"},
    {"key": "GENERATION_FAILURE_RETRIES", "group": "排队与重试", "label": "生成失败换号重提", "kind": "int",
     "min": 0, "max": 10, "unit": "次",
     "hint": "上游明确返回生成失败（没有视频）时，最多换号重新提交几次。内容拒绝、缺信息和结果不明的不重提。0 = 关闭。"},
    {"key": "PORTRAIT_RETRIES", "group": "排队与重试", "label": "肖像保护换号重提", "kind": "int",
     "min": 0, "max": 10, "unit": "次",
     "hint": "Dola 以肖像保护拒绝且还没开始生成时，最多换号重提几次。审核结果因号而异，拒绝不扣点。0 = 遇到就结束任务。"},
    {"key": "WORK_RETRY_SECONDS", "group": "排队与重试", "label": "工作模式换号时间窗口", "kind": "int",
     "min": 1, "max": 720, "unit": "分钟", "scale": 60,
     "hint": "工作模式（2.0 的 15 秒）发送前失败时，从第一次派号起算，在这段时间内继续换号。"},
    {"key": "RECOVER_TIMEOUT_SECONDS", "group": "排队与重试", "label": "超时后继续查看会话", "kind": "int",
     "min": 0, "max": 1440, "unit": "分钟", "scale": 60,
     "hint": "已提交、等到时限仍没出片的任务，判失败后在后台只读查看原会话，出片就自动改为完成。不重新提交、不额外扣额度。0 = 关闭。"},
    {"key": "EGRESS_PRECHECK", "group": "排队与重试", "label": "派单前检查代理出口", "kind": "bool",
     "hint": "派单前先经账号的代理连一次 Dola；连不通的动态出口自动换 IP 再测，仍不通就本轮跳过这个号（不会提交生成）。"},
    {"key": "DOUBAO_ALLOW_PAID", "group": "豆包", "label": "免费额度用完时使用付费额度", "kind": "bool",
     "hint": "豆包问「本次将消耗付费额度，是否继续？」时：开启 = 确认继续；关闭 = 不使用付费额度，当天不再派这个号。AI 代答不会替你同意付费，只按这里处理。"},
    {"key": "DOUBAO_CONFIRM_MATERIAL_AUTH", "group": "豆包", "label": "自动确认素材授权卡", "kind": "bool",
     "hint": "豆包要求确认「素材均已获充分授权」时，按网页按钮的方式确认一次后继续生成。开启即表示由号池使用方承担素材授权承诺；关闭时任务在生成前以「素材授权待确认」结束。"},
    {"key": "DOUBAO_AUTO_NO_WATERMARK", "group": "豆包", "label": "自动关闭豆包明水印", "kind": "bool",
     "hint": "探测或出片前发现账号的「AI 生成」明水印没关，就用豆包官方设置替这个号关掉。关闭后公开发布视频时需由发布方自行标注「AI 生成」。"},
    {"key": "DOUBAO_DAILY_LIMIT", "group": "豆包", "label": "每号每日最多派单", "kind": "int",
     "min": 1, "max": 999, "unit": "条",
     "hint": "本地记账的兜底上限。豆包不报剩余条数，真实额度以上游回复为准（额度用完后当天不再派）。"},
    {"key": "TASK_RETENTION_DAYS", "group": "数据", "label": "已结束任务保留天数", "kind": "float",
     "min": 0, "max": 3650, "unit": "天",
     "hint": "超过天数的已完成 / 失败任务自动删除记录和对应视频文件。0 = 不清理。"},
    {"key": "MAX_PROMPT_CHARS", "group": "数据", "label": "提示词最大字数", "kind": "int",
     "min": 100, "max": 100000, "unit": "字",
     "hint": "超过这个长度的提示词直接拒绝（HTTP 422）。"},
    {"key": "PANEL_TASK_LIMIT", "group": "面板显示", "label": "任务列表显示条数", "kind": "int",
     "min": 10, "max": 1000, "unit": "条",
     "hint": "任务列表默认显示最近多少条任务；搜索时至少查 200 条。条数越多，自动刷新越慢。"},
    {"key": "PANEL_VIDEO_LIMIT", "group": "面板显示", "label": "视频管理显示条数", "kind": "int",
     "min": 10, "max": 2000, "unit": "个",
     "hint": "视频管理默认显示最近多少个已完成的视频；搜索时至少查 500 条。只影响列表显示，不删除任何视频。"},
]
BY_KEY = {item["key"]: item for item in ITEMS}
# dola.env / 内置默认值：清除面板设置时回到这里
DEFAULTS = {item["key"]: getattr(config, item["key"]) for item in ITEMS}
_saved: dict = {}


def _coerce(item: dict, value):
    """面板单位的值 → config 里的值；不合法抛 ValueError（说明给人看）。"""
    label = item["label"]
    if item["kind"] == "bool":
        if not isinstance(value, bool):
            raise ValueError(f"「{label}」只能是开或关")
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"「{label}」要填数字")
    if item["kind"] == "int" and value != int(value):
        raise ValueError(f"「{label}」要填整数")
    if not item["min"] <= value <= item["max"]:
        raise ValueError(f"「{label}」要在 {item['min']}～{item['max']} {item['unit']}之间")
    value = value * item.get("scale", 1)
    return int(value) if item["kind"] == "int" else float(value)


def _shown(item: dict, value):
    if item["kind"] == "bool":
        return bool(value)
    shown = value / item.get("scale", 1)
    return int(shown) if item["kind"] == "int" and shown == int(shown) else shown


def apply_saved(raw: str | None) -> list[str]:
    """启动时套用保存的值。坏掉的条目跳过并返回说明，不影响服务启动。"""
    global _saved
    try:
        data = json.loads(raw or "{}")
    except ValueError:
        data = {}
    problems, _saved = [], {}
    for key, value in (data if isinstance(data, dict) else {}).items():
        item = BY_KEY.get(key)
        if not item:
            continue
        try:
            setattr(config, key, _coerce(item, value))
            _saved[key] = value
        except ValueError as exc:
            problems.append(str(exc))
    return problems


def update(values: dict) -> tuple[str, dict]:
    """按面板单位修改；值为 None 表示回到默认。先整体校验，全部合法才返回 (要保存的 JSON, 待生效的值)。"""
    unknown = [key for key in values if key not in BY_KEY]
    if unknown:
        raise ValueError("不认识的设置：" + "、".join(unknown))
    staged = {key: (None if value is None else _coerce(BY_KEY[key], value)) for key, value in values.items()}
    saved = dict(_saved)
    for key, value in values.items():
        if value is None:
            saved.pop(key, None)
        else:
            saved[key] = value
    return json.dumps(saved, ensure_ascii=False, sort_keys=True), staged


def commit(saved_json: str, staged: dict) -> None:
    """保存成功后才改运行值：写库失败时面板和实际运行不会不一致。"""
    global _saved
    _saved = json.loads(saved_json)
    for key, value in staged.items():
        setattr(config, key, DEFAULTS[key] if value is None else value)


def view() -> dict:
    return {"items": [{**{k: v for k, v in item.items() if k != "scale"},
                       "value": _shown(item, getattr(config, item["key"])),
                       "default": _shown(item, DEFAULTS[item["key"]]),
                       "customized": item["key"] in _saved} for item in ITEMS]}
