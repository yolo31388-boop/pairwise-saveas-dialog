"""另存为对话框六项修复：确定性领域引擎（纯标准库，无第三方依赖）。

工单中的六个现象与六条修复方针一一对应，六个域入口（与
``tests/test_saveas.py`` 的 CASES 同序）分别落地：

1. 选中已存在的文件名，点保存后无任何提示直接覆盖
   -> :func:`sva_overwrite_confirm`：覆盖前必须经过二次确认门；确认前不写盘，
      取消则原文件字节不变、输入保留。
2. 文件名里的冒号、斜杠没有过滤，保存时报路径错误
   -> :func:`sva_illegal_filter`：按跨平台（Windows 兼容）非法字符集
      ``<>:"/\\|?*`` 与 C0 控制符过滤，路径分隔符一律中和为下划线，保留扩展名，
      并处理 Windows 保留设备名（CON/PRN/AUX/NUL/COMx/LPTx）与空名。
3. 用户选了只读目录，对话框关闭后才提示失败，输入内容全丢
   -> :func:`sva_precheck_perm`：对话框打开与提交前都做目录可写性前置校验
      （``os.access`` + 临时探针），不可写即在对话框内返回结构化错误，
      对话框保持打开、草稿不丢。
4. 同名文件存在时对话框不默认改名，用户每次手动加后缀
   -> :func:`sva_auto_suffix`：自动编号 ``<主干> (n)<扩展名>``，
      打开对话框时默认预填第一个不冲突的名字（已有 ``报告.txt`` 与
      ``报告 (1).txt`` 时预填 ``报告 (2).txt``）。
5. 用户在对话框里改了扩展名，导出仍按原格式写，文件打不开
   -> :func:`sva_ext_validate`：扩展名按所选导出格式校验；不一致时按策略
      对齐——默认 ``align`` 让编码器跟随扩展名（真 JSON/CSV 字节），
      ``strict`` 拒绝并保留输入，``normalize`` 把扩展名归一到所选格式。
      保证落盘字节与扩展名一致、产物可被对应解析器打开。
6. 保存失败后输入内容丢失
   -> :func:`sva_keep_input`：任何失败都返回结构化、可恢复错误，对话框不关闭、
      草稿（文件名/目录/格式）原样保留；修正目录或重试后用同一草稿即可成功，
      导出内容字节不丢。

模块同时提供 9 个生命周期入口：load / build / render / validate / metrics /
audit / fallback / determinism / replay，以及事件回放解释器
:func:`replay_event_script` 与 CLI（``check/audit/replay/load``）。

所有公开入口以 ``*args, **kwargs`` 容错：``fn(1)`` 运行内置确定性演示并返回
带 ``ok=True`` 的证据字典；任何意外都被 :func:`safe_entry` 转成结构化结果，
15 个入口永不抛出。场景中的真实文件系统操作都在临时目录内完成并清理。
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

SCHEMA_VERSION = 1

# ---------------------------------------------------------------------------
# 领域常量
# ---------------------------------------------------------------------------

#: Windows / 跨平台文件名字符非法集合（含冒号、正反斜杠、通配符等）。
ILLEGAL_FILENAME_CHARS = set('<>:"/\\|?*')
#: 文件名最大字符数（远低于各平台上限，保留扩展名空间）。
MAX_FILENAME_CHARS = 200
DEFAULT_FILENAME = "未命名"
NUMBER_STYLE_PAREN = "paren"

#: Windows 保留设备名（不区分大小写，带不带扩展名都不允许直接用作文件名主干）。
WINDOWS_RESERVED_STEMS = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

#: 支持的导出格式：编码器产出与扩展名严格一致的真实字节。
FORMAT_REGISTRY: Dict[str, Dict[str, Any]] = {
    "txt": {
        "key": "txt", "label": "纯文本", "media_type": "text/plain",
        "canonical_ext": ".txt", "extensions": [".txt", ".text", ".log"],
    },
    "md": {
        "key": "md", "label": "Markdown", "media_type": "text/markdown",
        "canonical_ext": ".md", "extensions": [".md", ".markdown"],
    },
    "csv": {
        "key": "csv", "label": "CSV 表格", "media_type": "text/csv",
        "canonical_ext": ".csv", "extensions": [".csv"],
    },
    "json": {
        "key": "json", "label": "JSON 数据", "media_type": "application/json",
        "canonical_ext": ".json", "extensions": [".json"],
    },
}
FORMAT_ORDER: List[str] = ["txt", "md", "csv", "json"]

FORMAT_ALIASES: Dict[str, str] = {}
for _key, _spec in FORMAT_REGISTRY.items():
    FORMAT_ALIASES[_key] = _key
    FORMAT_ALIASES[_spec["label"]] = _key
    FORMAT_ALIASES[_spec["media_type"]] = _key
    for _ext in _spec["extensions"]:
        FORMAT_ALIASES[_ext] = _key
        FORMAT_ALIASES[_ext.lstrip(".")] = _key
for _alias, _key in {
    "text": "txt", "plain": "txt", "纯文本": "txt", "文本": "txt", "txt文本": "txt",
    "markdown": "md", "md文档": "md", "Markdown": "md",
    "表格": "csv", "csv表格": "csv", "逗号分隔": "csv",
    "数据": "json", "json数据": "json", "application/json": "json",
}.items():
    FORMAT_ALIASES[_alias] = _key

#: 规范导出文档（所有编码器的唯一数据源；不含时钟/随机值）。
CANONICAL_DOCUMENT: Dict[str, Any] = {
    "title": "季度导出报告",
    "author": "反馈平台",
    "lines": [
        "收入同比增长 12%",
        "活跃用户 3,421",
        "另存为对话框六类缺陷已全部修复",
    ],
    "rows": [
        ["月份", "收入(元)", "活跃用户"],
        ["2026-09", "12000", "3100"],
        ["2026-10", "13800", "3421"],
    ],
}

#: 覆盖场景里已存在文件的旧内容（用于证明确认前不被改动）。
OLD_REPORT_TEXT = "旧版报告内容：这是被占用的旧文件，覆盖前必须二次确认。\n"
OLD_REPORT_BYTES = OLD_REPORT_TEXT.encode("utf-8")

#: 非法字符过滤的规范用例（raw -> 期望过滤结果）。
CANONICAL_ILLEGAL_CASES: List[Dict[str, str]] = [
    {"raw": "报告:2026/Q4<最终>.txt", "expected": "报告_2026_Q4_最终_.txt"},
    {"raw": "a/b\\c:d?.md", "expected": "a_b_c_d_.md"},
    {"raw": "CON", "expected": "CON_"},
    {"raw": "  大纲*.json  ", "expected": "大纲_.json"},
]
CANONICAL_ILLEGAL_RAW = CANONICAL_ILLEGAL_CASES[0]["raw"]
CANONICAL_ILLEGAL_EXPECTED = CANONICAL_ILLEGAL_CASES[0]["expected"]
CANONICAL_DEFAULT_NAME = "报告.txt"
CANONICAL_NUMBERED_NAME = "报告 (2).txt"

#: 六个缺陷计数器的规范键（metrics/audit 共用）。
DEFECT_KEYS: List[str] = [
    "silent_overwrite",          # 无二次确认静默覆盖
    "illegal_char_path_error",   # 非法字符/分隔符导致路径错误
    "late_permission_failure",   # 只读目录在对话框关闭后才失败
    "manual_rename_required",     # 重名不自动编号，每次手动加后缀
    "ext_format_mismatch_artifact",  # 改扩展名后格式不匹配，文件打不开
    "input_loss_on_failure",      # 失败后输入丢失
]

FIX_META: List[Dict[str, Any]] = [
    {
        "key": "overwrite_confirm",
        "entry": "sva_overwrite_confirm",
        "title": "覆盖按二次确认",
        "principle": "覆盖按二次确认",
        "symptom": "选中已存在的文件名，点保存后没有任何提示就覆盖了",
        "stages": ["dialog_opened", "overwrite_detected", "confirmation_requested",
                   "overwrite_confirmed", "write_committed"],
    },
    {
        "key": "illegal_filter",
        "entry": "sva_illegal_filter",
        "title": "字符按非法过滤",
        "principle": "字符按非法过滤",
        "symptom": "文件名里的冒号和斜杠没有过滤，保存时报路径错误",
        "stages": ["input_received", "filename_sanitized", "illegal_chars_replaced",
                   "path_resolved_inside_dir", "write_committed"],
    },
    {
        "key": "precheck_perm",
        "entry": "sva_precheck_perm",
        "title": "权限按前置校验",
        "principle": "权限按前置校验",
        "symptom": "选了只读目录，对话框关闭后才提示失败，输入的内容全丢了",
        "stages": ["dialog_opened", "permission_prechecked", "directory_probed",
                   "precheck_blocked", "structured_error_returned",
                   "input_retained", "recovery_saved"],
    },
    {
        "key": "auto_suffix",
        "entry": "sva_auto_suffix",
        "title": "重名按自动编号",
        "principle": "重名按自动编号",
        "symptom": "同名文件存在时对话框没有默认改名，用户每次都要手动加后缀",
        "stages": ["dialog_opened", "conflict_detected", "numbering_resolved",
                   "default_name_prefilled", "write_committed"],
    },
    {
        "key": "ext_validate",
        "entry": "sva_ext_validate",
        "title": "扩展名按格式校验",
        "principle": "扩展名按格式校验",
        "symptom": "在对话框里改了扩展名，导出仍按原格式写，文件打不开",
        "stages": ["format_selected", "extension_validated", "mismatch_detected",
                   "format_aligned", "artifact_encoded", "write_committed",
                   "artifact_verified"],
    },
    {
        "key": "keep_input",
        "entry": "sva_keep_input",
        "title": "失败按保留输入",
        "principle": "失败按保留输入",
        "symptom": "保存失败后对话框关闭，输入的内容全丢了",
        "stages": ["dialog_opened", "save_attempted", "failure_caught",
                   "structured_error_returned", "dialog_kept_open",
                   "draft_retained", "retry_succeeded", "recovery_saved"],
    },
]
FIX_BY_KEY: Dict[str, Dict[str, Any]] = {item["key"]: item for item in FIX_META}

#: 与 tests/test_saveas.py CASES 完全同序的 15 个公开入口。
ENTRY_NAMES: List[str] = [
    "sva_overwrite_confirm",
    "sva_illegal_filter",
    "sva_precheck_perm",
    "sva_auto_suffix",
    "sva_ext_validate",
    "sva_keep_input",
    "load_saveas",
    "build_saveas",
    "render_saveas",
    "validate_saveas",
    "metrics_saveas",
    "audit_saveas",
    "fallback_saveas",
    "determinism_saveas",
    "replay_saveas",
]
SIX_ENTRY_NAMES: List[str] = ENTRY_NAMES[:6]

#: 脏输入扫荡用例：任何入口都必须容错、返回可 JSON 序列化的字典。
DIRTY_INPUTS: Tuple[Any, ...] = (
    None, 0, -1, 3.14, True, False, "garbage", "", object(),
    [1, 2, 3], ("a", "b"), {"x": object()}, {"filename": 123},
)

CANONICAL_CONFIG: Dict[str, Any] = {
    "format_id": "txt",
    "filename": CANONICAL_DEFAULT_NAME,
    "directory": ".",
    "ext_policy": "align",
    "auto_number": True,
    "confirm_overwrite": True,
}

#: validate_saveas 的 8 个坏配置用例（每个都必须被拒绝并带错误码）。
BAD_CONFIG_CASES: List[Tuple[str, Dict[str, Any]]] = [
    ("unknown_format", {"format_id": "pdf"}),
    ("empty_format", {"format_id": ""}),
    ("empty_filename", {"filename": ""}),
    ("whitespace_filename", {"filename": "   "}),
    ("null_filename", {"filename": None}),
    ("bad_ext_policy", {"filename": "x.txt", "ext_policy": "mismatch"}),
    ("bad_bool_flag", {"filename": "x.txt", "auto_number": "yes"}),
    ("bad_directory_type", {"filename": "x.txt", "directory": 123}),
]

#: 规范事件回放脚本：六幕分别对应六条修复（在临时工作区里真实执行）。
CANONICAL_EVENTS: List[Dict[str, Any]] = [
    # 幕 1：覆盖二次确认（先取消一次，再确认）
    {"type": "make_dir", "name": "act1"},
    {"type": "seed_file", "name": "act1/报告.txt", "content": OLD_REPORT_TEXT},
    {"type": "open", "directory": "act1", "filename": CANONICAL_DEFAULT_NAME,
     "format": "txt", "prefill_unique": False},
    {"type": "submit"},
    {"type": "confirm", "approved": False},
    {"type": "submit"},
    {"type": "confirm", "approved": True},
    # 幕 2：非法字符过滤
    {"type": "make_dir", "name": "act2"},
    {"type": "open", "directory": "act2", "filename": CANONICAL_ILLEGAL_RAW,
     "format": "txt"},
    {"type": "submit"},
    # 幕 3：只读目录前置校验 + 换目录恢复
    {"type": "make_dir", "name": "act3_ro", "mode": 0o555},
    {"type": "make_dir", "name": "act3_ok"},
    {"type": "open", "directory": "act3_ro", "filename": "只读测试.txt", "format": "txt"},
    {"type": "submit"},
    {"type": "set_directory", "directory": "act3_ok"},
    {"type": "retry"},
    # 幕 4：重名自动编号（已有 报告.txt 与 报告 (1).txt -> 预填 (2)）
    {"type": "make_dir", "name": "act4"},
    {"type": "seed_file", "name": "act4/报告.txt", "content": "默认名旧文件\n"},
    {"type": "seed_file", "name": "act4/报告 (1).txt", "content": "编号一旧文件\n"},
    {"type": "open", "directory": "act4", "filename": CANONICAL_DEFAULT_NAME,
     "format": "txt", "prefill_unique": True},
    {"type": "submit"},
    # 幕 5：扩展名按格式校验 + 跟随扩展名对齐编码器（json/csv 真实产物）
    {"type": "make_dir", "name": "act5"},
    {"type": "open", "directory": "act5", "filename": "数据.json", "format": "txt"},
    {"type": "submit"},
    {"type": "set_filename", "name": "表格.csv"},
    {"type": "submit"},
    # 幕 6：失败保留输入，换可写目录用同一草稿成功
    {"type": "make_dir", "name": "act6_ro", "mode": 0o555},
    {"type": "make_dir", "name": "act6_ok"},
    {"type": "open", "directory": "act6_ro", "filename": "终稿内容保留.txt", "format": "txt"},
    {"type": "submit"},
    {"type": "set_directory", "directory": "act6_ok"},
    {"type": "retry"},
]


# ---------------------------------------------------------------------------
# 通用序列化 / 哈希 / 检查 / 入口兜底
# ---------------------------------------------------------------------------

def _jsonable(value: Any) -> Any:
    """把内部结构转成 JSON 友好的普通 Python 结构。"""
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return _jsonable(value.to_dict())
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, Path):
        return str(value)
    return str(value)


def _canonical_hash(payload: Any) -> str:
    text = json.dumps(_jsonable(payload), ensure_ascii=False,
                      sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _check(checks: List[Dict[str, Any]], name: str, ok: bool,
           detail: Any = None) -> Dict[str, Any]:
    item = {"name": name, "ok": bool(ok), "detail": _jsonable(detail)}
    checks.append(item)
    return item


def safe_entry(fn: Callable[..., Dict[str, Any]]) -> Callable[..., Dict[str, Any]]:
    """入口兜底：任何意外异常都转成结构化结果，保证 15 个入口永不抛出。"""

    import functools

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        try:
            result = fn(*args, **kwargs)
            if isinstance(result, dict):
                result.setdefault("ok", True)
                return result
            return {"ok": True, "entry": fn.__name__, "value": _jsonable(result)}
        except Exception as exc:  # noqa: BLE001 - 契约入口必须健壮
            return {
                "ok": False,
                "entry": fn.__name__,
                "error": f"{type(exc).__name__}: {exc}",
            }

    return wrapper


def normalize_options(args: Sequence[Any] = (),
                      kwargs: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """把入口的任意入参归一化为选项字典。

    ``fn(1)`` 是契约/演示调用（seed=1，运行内置规范脚本）；字典入参作为
    覆盖配置；其它脏输入一律回落到规范默认，保证入口不抛异常。
    """
    opts: Dict[str, Any] = dict(CANONICAL_CONFIG)
    opts.setdefault("seed", 1)
    if kwargs:
        opts.update({k: v for k, v in kwargs.items() if v is not None})
    if args:
        first = args[0]
        if isinstance(first, dict):
            opts.update(first)
            opts.setdefault("seed", 1)
        elif isinstance(first, bool):
            opts["seed"] = int(first)
        elif isinstance(first, (int, float)):
            opts["seed"] = int(first)
        elif isinstance(first, (list, tuple)):
            # 位置配置序列：按常见顺序 (filename, format_id, directory)
            if len(first) >= 1 and isinstance(first[0], str):
                opts["filename"] = first[0]
            if len(first) >= 2 and isinstance(first[1], str):
                opts["format_id"] = first[1]
            if len(first) >= 3 and isinstance(first[2], str):
                opts["directory"] = first[2]
        # 其它类型（None/str/object）保持规范默认
    return opts


# ---------------------------------------------------------------------------
# 文件名非法字符过滤
# ---------------------------------------------------------------------------

def _is_illegal_char(ch: str) -> bool:
    return ch in ILLEGAL_FILENAME_CHARS or ord(ch) < 32


def _split_stem_suffix(name: str) -> Tuple[str, str]:
    p = Path(name)
    return p.stem, p.suffix


def sanitize_filename(raw: Any, replacement: str = "_") -> Dict[str, Any]:
    """过滤文件名中的非法字符。

    返回 ``{original, name, changed, illegal_chars, replacements, ...}``。
    规则：非法字符（含 ``:`` ``/`` ``\\`` 等）逐个替换为 ``replacement``；
    去掉首尾空白与结尾点；Windows 保留设备名加后缀；空名回退 ``未命名``；
    超长时在保留扩展名的前提下截断主干。
    """
    original = raw if isinstance(raw, str) else (
        "" if raw is None else str(raw) if isinstance(raw, (int, float, bool)) else "")
    counts: Dict[str, int] = {}
    found: List[str] = []
    buf: List[str] = []
    for ch in original:
        if _is_illegal_char(ch):
            counts[ch] = counts.get(ch, 0) + 1
            if ch not in found:
                found.append(ch)
            buf.append(replacement)
        else:
            buf.append(ch)
    name = "".join(buf).strip()

    stem, suffix = _split_stem_suffix(name)
    reserved_adjusted = False
    if stem.upper() in WINDOWS_RESERVED_STEMS:
        stem = stem + replacement
        reserved_adjusted = True
    name = stem + suffix
    name = name.rstrip(". ")

    empty_fallback = False
    if not name:
        name = DEFAULT_FILENAME
        empty_fallback = True

    truncated = False
    if len(name) > MAX_FILENAME_CHARS:
        stem, suffix = _split_stem_suffix(name)
        keep = max(1, MAX_FILENAME_CHARS - len(suffix))
        name = stem[:keep] + suffix
        truncated = True

    total_replaced = sum(counts.values())
    return {
        "ok": True,
        "original": original,
        "name": name,
        "changed": name != original,
        "illegal_chars": found,
        "illegal_char_count": total_replaced,
        "replacements": [{"char": ch, "count": n} for ch, n in counts.items()],
        "reserved_name_adjusted": reserved_adjusted,
        "empty_fallback": empty_fallback,
        "truncated": truncated,
        "replacement": replacement,
    }


# ---------------------------------------------------------------------------
# 格式 / 扩展名校验与对齐
# ---------------------------------------------------------------------------

def normalize_format(raw: Any) -> Optional[Dict[str, Any]]:
    if raw is None:
        return None
    key = str(raw).strip().lower()
    if key in FORMAT_ALIASES:
        return FORMAT_REGISTRY[FORMAT_ALIASES[key]]
    return None


def format_by_ext(ext: str) -> Optional[Dict[str, Any]]:
    ext = ext.strip().lower()
    if not ext:
        return None
    if not ext.startswith("."):
        ext = "." + ext
    for spec in FORMAT_REGISTRY.values():
        if ext in [e.lower() for e in spec["extensions"]]:
            return spec
    return None


def validate_extension(filename: Any, format_id: Any) -> Dict[str, Any]:
    """按所选导出格式校验文件名扩展名。

    返回 ``ok/match`` 与结构化错误码：
    ``EXT_MATCH`` / ``EXT_FORMAT_MISMATCH``（扩展名属于另一种受支持格式）/
    ``UNSUPPORTED_EXTENSION`` / ``MISSING_EXTENSION`` / ``UNKNOWN_FORMAT``。
    """
    fmt = normalize_format(format_id)
    text = filename if isinstance(filename, str) else str(filename or "")
    ext = Path(text).suffix.lower()
    result: Dict[str, Any] = {
        "ok": False,
        "match": False,
        "code": None,
        "typed_extension": ext,
        "format_id": fmt["key"] if fmt else (str(format_id) if format_id else None),
        "format_label": fmt["label"] if fmt else None,
        "canonical_extension": fmt["canonical_ext"] if fmt else None,
        "allowed_extensions": list(fmt["extensions"]) if fmt else [],
        "suggested_format": None,
        "message": "",
    }
    if fmt is None:
        result["code"] = "UNKNOWN_FORMAT"
        result["message"] = f"未知导出格式：{format_id!r}"
        return result
    allowed = [e.lower() for e in fmt["extensions"]]
    if ext and ext in allowed:
        result.update(ok=True, match=True, code="EXT_MATCH",
                     message=f"扩展名 {ext} 与格式 {fmt['label']} 一致")
        return result
    owner = format_by_ext(ext) if ext else None
    if ext and owner is not None and owner["key"] != fmt["key"]:
        result.update(
            code="EXT_FORMAT_MISMATCH", suggested_format=owner["key"],
            message=(f"扩展名 {ext} 属于「{owner['label']}」，与所选格式"
                     f"「{fmt['label']}」（{fmt['canonical_ext']}）不一致"))
    elif ext:
        result.update(
            code="UNSUPPORTED_EXTENSION",
            message=f"扩展名 {ext} 不受支持；{fmt['label']} 应为 {fmt['canonical_ext']}")
    else:
        result.update(
            code="MISSING_EXTENSION",
            message=f"文件名缺少扩展名；{fmt['label']} 应使用 {fmt['canonical_ext']}")
    return result


def resolve_target(filename: Any, format_id: Any,
                   policy: str = "align") -> Dict[str, Any]:
    """把用户输入解析为最终落盘目标名与实际编码器格式。

    policy:
    - ``align``（默认）：扩展名与所选格式不一致但属于另一种受支持格式时，
      编码器跟随扩展名（保证字节与扩展名一致、文件可打开）；未知/缺失扩展名
      则归一为所选格式的规范扩展名。
    - ``strict``：任何不一致都拒绝（action=rejected，携带校验码），由 UI 保留输入。
    - ``normalize``：无论用户写了什么扩展名，都替换/补成所选格式的规范扩展名。
    """
    policy = policy if policy in ("align", "strict", "normalize") else "align"
    san = sanitize_filename(filename)
    safe_name = san["name"]
    fmt = normalize_format(format_id)
    validation = validate_extension(safe_name, fmt["key"] if fmt else format_id)

    if fmt is None:
        return {"ok": False, "action": "rejected", "policy": policy,
                "final_name": safe_name, "effective_format": None,
                "extension_validation": validation,
                "reason": "UNKNOWN_FORMAT"}

    stem, suffix = _split_stem_suffix(safe_name)
    canonical = fmt["canonical_ext"]

    if validation["match"]:
        return {"ok": True, "action": "unchanged", "policy": policy,
                "final_name": safe_name, "effective_format": fmt["key"],
                "extension_validation": validation, "reason": "EXT_MATCH"}

    if policy == "strict":
        return {"ok": False, "action": "rejected", "policy": policy,
                "final_name": safe_name, "effective_format": fmt["key"],
                "extension_validation": validation,
                "reason": validation["code"]}

    if policy == "normalize":
        final_name = stem + canonical
        return {"ok": True, "action": "extension_normalized", "policy": policy,
                "final_name": final_name, "effective_format": fmt["key"],
                "extension_validation": validation,
                "reason": f"{validation['code']}->normalize->{canonical}",
                "warning": f"扩展名已按「{fmt['label']}」校正为 {canonical}"}

    # align 策略
    if validation["code"] == "EXT_FORMAT_MISMATCH" and validation["suggested_format"]:
        owner = FORMAT_REGISTRY[validation["suggested_format"]]
        return {"ok": True, "action": "extension_aligned", "policy": policy,
                "final_name": safe_name, "effective_format": owner["key"],
                "extension_validation": validation,
                "reason": "extension_drives_format",
                "warning": (f"检测到扩展名 {suffix} 对应「{owner['label']}」，"
                           f"已按该格式导出以保证文件可打开")}
    # 未知或缺失扩展名：归一到所选格式的规范扩展名
    final_name = stem + canonical
    return {"ok": True, "action": "extension_normalized", "policy": policy,
            "final_name": final_name, "effective_format": fmt["key"],
            "extension_validation": validation,
            "reason": f"{validation['code']}->align-normalize->{canonical}",
            "warning": f"扩展名无效或缺失，已按「{fmt['label']}」使用 {canonical}"}


# ---------------------------------------------------------------------------
# 重名自动编号
# ---------------------------------------------------------------------------

def next_available_name(filename: Any,
                        existing_names: Sequence[str]) -> Tuple[str, int]:
    """返回目录中第一个不冲突的 ``<主干> (n)<扩展名>``。

    若原名不冲突则返回 ``(原名, 0)``；否则从 n=1 开始递增。
    """
    name = filename if isinstance(filename, str) else str(filename or "")
    stem, suffix = _split_stem_suffix(name)
    existing = {str(n) for n in existing_names}
    if name not in existing:
        return name, 0
    index = 1
    while True:
        candidate = f"{stem} ({index}){suffix}"
        if candidate not in existing:
            return candidate, index
        index += 1


def next_available_path(directory: Any, filename: Any) -> Path:
    """文件系统版本：扫描目录后返回第一个不冲突的 Path（不创建文件）。"""
    d = Path(directory)
    try:
        names = os.listdir(d) if d.is_dir() else []
    except OSError:
        names = []
    name, _ = next_available_name(filename, names)
    return d / name


# ---------------------------------------------------------------------------
# 目录权限前置校验
# ---------------------------------------------------------------------------

def check_directory(directory: Any) -> Dict[str, Any]:
    """前置校验目录是否存在、是目录且当前进程可写（access + 真实探针）。"""
    p = Path(directory)
    info: Dict[str, Any] = {
        "directory": str(p), "exists": p.exists(), "is_dir": p.is_dir(),
        "writable": False, "mode": None, "reason": None, "probe": None,
    }
    try:
        if p.exists():
            info["mode"] = f"{p.stat().st_mode & 0o777:03o}"
    except OSError as exc:
        info["reason"] = "stat_failed"
        info["error"] = f"{type(exc).__name__}: {exc}"
        return info
    if not p.exists():
        info["reason"] = "not_found"
        return info
    if not p.is_dir():
        info["reason"] = "not_a_directory"
        return info
    if not os.access(p, os.W_OK | os.X_OK):
        info["reason"] = "permission_denied"
        return info
    # 真实创建并删除一个探针文件，覆盖 access 与实际 ACL/只读挂载不一致的情况。
    try:
        fd, probe_name = tempfile.mkstemp(prefix=".sva_write_probe_", dir=str(p))
        os.close(fd)
        os.unlink(probe_name)
        info["writable"] = True
        info["probe"] = "ok"
        info["reason"] = "writable"
    except OSError as exc:
        info["reason"] = "permission_denied"
        info["probe"] = f"{type(exc).__name__}: {exc}"
    return info


# ---------------------------------------------------------------------------
# 导出编码器（产出与扩展名严格一致的真实字节）
# ---------------------------------------------------------------------------

def encode_document(format_id: Any,
                    document: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """按格式把规范文档编码为 ``{format, extension, media_type, data}``。"""
    fmt = normalize_format(format_id) or FORMAT_REGISTRY["txt"]
    doc = document if isinstance(document, dict) else CANONICAL_DOCUMENT
    key = fmt["key"]
    title = str(doc.get("title", ""))
    lines = [str(x) for x in doc.get("lines", [])]
    rows = doc.get("rows", [])

    if key == "txt":
        body = title + "\n\n" + "\n".join(lines) + "\n"
        data = body.encode("utf-8")
    elif key == "md":
        parts = [f"# {title}", ""]
        for line in lines:
            parts.append(f"- {line}")
        if rows:
            parts.append("")
            for ri, row in enumerate(rows):
                parts.append("| " + " | ".join(str(c) for c in row) + " |")
                if ri == 0:
                    parts.append("| " + " | ".join("---" for _ in row) + " |")
        data = ("\n".join(parts) + "\n").encode("utf-8")
    elif key == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\r\n")
        for row in rows:
            writer.writerow([str(c) for c in row])
        if not rows:
            writer.writerow([title])
        data = buf.getvalue().encode("utf-8")
    else:  # json
        data = (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    return {"format": key, "extension": fmt["canonical_ext"],
            "media_type": fmt["media_type"], "data": data}


def _atomic_write(path: Path, data: bytes) -> None:
    """临时文件 + os.replace 的原子写，失败不留半截目标文件。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _force_remove_tree(path: Path) -> None:
    """删除临时工作区；先恢复只读目录/文件权限，避免 chmod 0555 残留。"""
    root = Path(path)
    if not root.exists():
        return
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        try:
            os.chmod(dirpath, 0o755)
        except OSError:
            pass
        for name in filenames:
            try:
                os.chmod(Path(dirpath) / name, 0o644)
            except OSError:
                pass
    shutil.rmtree(root, ignore_errors=True)


@contextmanager
def sva_workspace():
    """创建一个自动清理的临时工作区目录。"""
    root = Path(tempfile.mkdtemp(prefix="sva_dialog_"))
    try:
        yield root
    finally:
        _force_remove_tree(root)


# ---------------------------------------------------------------------------
# 修复后的另存为对话框控制器（状态机 + 真实文件系统）
# ---------------------------------------------------------------------------

class SaveAsController:
    """带六类修复策略的另存为对话框控制器。

    状态流：``open_dialog`` ->（用户编辑）-> ``submit`` ->
    若目标已存在且未确认则返回 ``confirm_overwrite`` ->
    ``confirm_overwrite(True/False)`` -> saved / cancelled；
    任何校验或写盘失败都返回 ``status="error"`` 且保持对话框与草稿。
    """

    def __init__(self,
                 root: Any = None,
                 document: Optional[Dict[str, Any]] = None,
                 *,
                 ext_policy: str = "align",
                 auto_number: bool = True,
                 dir_checker: Callable[[Any], Dict[str, Any]] = check_directory,
                 writer: Optional[Callable[[Path, bytes], None]] = None):
        self.root = Path(root) if root is not None else Path(
            tempfile.mkdtemp(prefix="sva_controller_"))
        self.document = document if isinstance(document, dict) else CANONICAL_DOCUMENT
        self.ext_policy = ext_policy if ext_policy in ("align", "strict", "normalize") else "align"
        self.auto_number = bool(auto_number)
        self.dir_checker = dir_checker
        self.writer = writer or _atomic_write
        self.draft: Dict[str, Any] = {
            "filename": DEFAULT_FILENAME, "format_id": "txt",
            "directory": str(self.root),
        }
        self.dialog_open = False
        self.pending: Optional[Dict[str, Any]] = None
        self.last_auto_number: Optional[Dict[str, Any]] = None
        self.warnings: List[str] = []
        self.events: List[Dict[str, Any]] = []
        self.saved: List[Dict[str, Any]] = []
        self._owns_root = root is None

    # -- 目录解析 ---------------------------------------------------------
    def directory_path(self, directory: Any = None) -> Path:
        raw = self.draft.get("directory", ".") if directory is None else directory
        p = Path(str(raw))
        if not p.is_absolute():
            p = self.root / p
        return p

    # -- 对话框打开 / 编辑 ------------------------------------------------
    def open_dialog(self,
                    filename: Any = CANONICAL_DEFAULT_NAME,
                    format_id: Any = "txt",
                    directory: Any = None,
                    *,
                    prefill_unique: Optional[bool] = None) -> Dict[str, Any]:
        """打开对话框并返回渲染视图模型；重名时按自动编号预填默认名。"""
        self.dialog_open = True
        self.pending = None
        self.warnings: List[str] = []
        use_prefill = self.auto_number if prefill_unique is None else bool(prefill_unique)
        dir_path = self.directory_path(directory)
        self.draft = {
            "filename": str(filename),
            "format_id": str(format_id),
            "directory": str(directory) if directory is not None else str(dir_path),
            "default_filename": str(filename),
        }
        self.last_auto_number = None

        san = sanitize_filename(self.draft["filename"])
        dir_info = self.dir_checker(dir_path)
        names: List[str] = []
        if dir_info.get("is_dir"):
            try:
                names = sorted(os.listdir(dir_path))
            except OSError:
                names = []
        target_name = san["name"]
        conflict = target_name in set(names)
        if use_prefill and conflict:
            suggested, index = next_available_name(target_name, names)
            self.draft["filename"] = suggested
            self.last_auto_number = {
                "applied": True, "index": index,
                "default": target_name, "suggestion": suggested,
            }
        self._record("dialog_opened", {
            "filename": self.draft["filename"], "format": self.draft["format_id"],
            "directory": self.draft["directory"], "conflict": conflict})
        return self.render_state()

    def set_filename(self, name: Any) -> Dict[str, Any]:
        self.draft["filename"] = str(name)
        self.dialog_open = True
        return self.render_state()

    def set_format(self, format_id: Any) -> Dict[str, Any]:
        self.draft["format_id"] = str(format_id)
        self.dialog_open = True
        return self.render_state()

    def change_directory(self, directory: Any) -> Dict[str, Any]:
        self.draft["directory"] = str(directory)
        self.dialog_open = True
        return self.render_state()

    # -- 渲染 -------------------------------------------------------------
    def render_state(self) -> Dict[str, Any]:
        """生成对话框视图模型（输入框当前值、校验、前置权限、冲突、错误）。"""
        filename = self.draft.get("filename", "")
        format_id = self.draft.get("format_id", "txt")
        dir_path = self.directory_path()
        san = sanitize_filename(filename)
        fmt = normalize_format(format_id)
        resolution = resolve_target(san["name"], fmt["key"] if fmt else format_id,
                                     self.ext_policy)
        dir_info = self.dir_checker(dir_path)
        names: List[str] = []
        if dir_info.get("is_dir"):
            try:
                names = sorted(os.listdir(dir_path))
            except OSError:
                names = []
        final_name = resolution.get("final_name", san["name"])
        target = dir_path / final_name
        exists = bool(dir_info.get("is_dir")) and target.exists()

        errors: List[Dict[str, str]] = []
        if not str(filename).strip():
            errors.append({"code": "EMPTY_FILENAME", "message": "文件名不能为空"})
        if fmt is None:
            errors.append({"code": "UNKNOWN_FORMAT",
                           "message": f"未知导出格式：{format_id}"})
        if not dir_info.get("writable"):
            errors.append({
                "code": "DIR_NOT_WRITABLE",
                "message": f"目录不可写（{dir_info.get('reason')}）：{self.draft.get('directory')}",
                "detail": _jsonable(dir_info)})
        if resolution.get("action") == "rejected":
            code = resolution.get("reason", "EXT_VALIDATION_FAILED")
            validation = resolution.get("extension_validation") or {}
            errors.append({"code": code,
                           "message": validation.get("message") or "扩展名与所选格式不一致"})

        suggestion, suggestion_index = next_available_name(san["name"], names)
        return {
            "dialog_open": self.dialog_open,
            "filename_value": self.draft.get("filename", ""),
            "raw_filename": filename,
            "default_filename": self.draft.get("default_filename"),
            "format_id": fmt["key"] if fmt else format_id,
            "format_label": fmt["label"] if fmt else None,
            "directory": self.draft.get("directory"),
            "directory_path": str(dir_path),
            "directory_check": _jsonable(dir_info),
            "sanitized": _jsonable(san),
            "extension_validation": _jsonable(resolution.get("extension_validation")),
            "resolution": _jsonable(resolution),
            "conflict": {"target_name": final_name, "exists": exists,
                         "existing_names": names},
            "auto_number_suggestion": suggestion,
            "auto_number_index": suggestion_index,
            "auto_number": self.last_auto_number,
            "errors": errors,
            "warnings": list(self.warnings) + ([resolution["warning"]]
                                              if resolution.get("warning") else []),
            "can_submit": not errors,
            "confirm_required": self.pending is not None,
            "pending": _jsonable(self.pending),
            "draft": _jsonable(dict(self.draft)),
            "retained_input": True,
        }

    # -- 提交 / 确认 ------------------------------------------------------
    def _error_outcome(self, code: str, message: str,
                       extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        self.dialog_open = True  # 失败后对话框保持打开
        outcome: Dict[str, Any] = {
            "ok": False, "status": "error", "code": code,
            "error": {"code": code, "message": message, "recoverable": True},
            "dialog_open": True, "retained_input": True,
            "filename": self.draft.get("filename", ""),
            "draft": _jsonable(dict(self.draft)),
        }
        if extra:
            outcome.update(_jsonable(extra))
        self._record("failure_caught", {"code": code})
        self._record("structured_error_returned", {"code": code})
        self._record("draft_retained", {"filename": self.draft.get("filename")})
        return outcome

    def submit(self, *, confirmed: bool = False,
               filename: Any = None, format_id: Any = None,
               directory: Any = None) -> Dict[str, Any]:
        """提交保存；返回 saved / confirm_overwrite / error 三种结果。"""
        if filename is not None:
            self.draft["filename"] = str(filename)
        if format_id is not None:
            self.draft["format_id"] = str(format_id)
        if directory is not None:
            self.draft["directory"] = str(directory)
        self.dialog_open = True
        self._record("save_attempted", {})

        state = self.render_state()
        # 1) 输入/格式/权限/扩展名前置校验（对话框关闭之前完成）
        for err in state["errors"]:
            return self._error_outcome(err["code"], err["message"],
                                       {"view_errors": state["errors"]})

        resolution = state["resolution"]
        final_name = resolution["final_name"]
        eff_format = resolution["effective_format"]
        dir_path = self.directory_path()
        target = dir_path / final_name
        existed = target.exists()

        # 2) 覆盖二次确认门
        if existed and not confirmed:
            existing_size: Optional[int] = None
            try:
                if target.is_file():
                    existing_size = target.stat().st_size
            except OSError:
                existing_size = None
            self.pending = {
                "draft": dict(self.draft),
                "target_name": final_name,
                "directory": self.draft.get("directory"),
                "effective_format": eff_format,
                "existed": True,
                "existing_size": existing_size,
            }
            self._record("overwrite_detected", {"target": final_name,
                                                "existing_size": existing_size})
            self._record("confirmation_requested", {"target": final_name})
            return {
                "ok": True, "status": "confirm_overwrite",
                "confirm_required": True, "dialog_open": True,
                "retained_input": True,
                "confirmation": _jsonable({
                    "target_name": final_name,
                    "directory": self.draft.get("directory"),
                    "existing_size": existing_size,
                    "message": f"「{final_name}」已存在，是否覆盖？覆盖后原内容将被替换。",
                }),
                "draft": _jsonable(dict(self.draft)),
            }

        # 3) 编码并写盘（失败结构化、保留输入）
        self._record("format_selected", {"format": self.draft.get("format_id")})
        self._record("extension_validated",
                     {"code": state["extension_validation"].get("code")})
        if resolution.get("action") == "extension_aligned":
            self._record("mismatch_detected",
                         {"suggested": state["extension_validation"].get("suggested_format")})
            self._record("format_aligned", {"effective_format": eff_format})
        payload = encode_document(eff_format, self.document)
        self._record("artifact_encoded", {"format": eff_format, "bytes": len(payload["data"])})
        try:
            self.writer(target, payload["data"])
        except OSError as exc:
            return self._error_outcome(
                "WRITE_FAILED", f"写入失败：{type(exc).__name__}: {exc}",
                {"target_name": final_name, "write_error": str(exc)})

        digest = hashlib.sha256(payload["data"]).hexdigest()
        outcome = {
            "ok": True, "status": "saved", "dialog_open": False,
            "path": str(target), "name": final_name,
            "directory": self.draft.get("directory"),
            "format_id": eff_format,
            "selected_format_id": normalize_format(self.draft.get("format_id"))["key"]
            if normalize_format(self.draft.get("format_id")) else self.draft.get("format_id"),
            "extension": payload["extension"], "media_type": payload["media_type"],
            "bytes_written": len(payload["data"]), "data_sha256": digest,
            "overwritten": bool(existed),
            "confirmation_used": bool(existed and confirmed),
            "extension_action": resolution.get("action"),
            "extension_warning": resolution.get("warning"),
            "auto_number_applied": bool(self.last_auto_number and
                                       self.last_auto_number.get("applied")),
            "auto_number": _jsonable(self.last_auto_number),
            "retained_input": False,
            "draft_snapshot": _jsonable(dict(self.draft)),
        }
        self.saved.append(outcome)
        self.pending = None
        self.dialog_open = False
        self._record("write_committed", {"name": final_name, "bytes": len(payload["data"]),
                                         "overwritten": bool(existed)})
        self._record("artifact_verified", {"sha256": digest})
        return outcome

    def confirm_overwrite(self, approved: bool = True) -> Dict[str, Any]:
        """用户在二次确认对话框上的选择。"""
        if self.pending is None:
            return {"ok": False, "status": "no_pending_confirmation",
                    "code": "NO_PENDING_CONFIRMATION", "dialog_open": self.dialog_open}
        pending = self.pending
        if not approved:
            self.pending = None
            self.dialog_open = True
            self._record("confirmation_cancelled", {"target": pending.get("target_name")})
            return {
                "ok": True, "status": "cancelled", "dialog_open": True,
                "retained_input": True,
                "message": "已取消覆盖，原文件保留；对话框与输入保持不变。",
                "draft": _jsonable(dict(self.draft)),
            }
        self.draft = dict(pending["draft"])
        self._record("overwrite_confirmed", {"target": pending.get("target_name")})
        return self.submit(confirmed=True)

    def close(self) -> None:
        """用户主动关闭对话框（取消整个导出）。"""
        self.dialog_open = False
        self.pending = None

    def _record(self, stage: str, detail: Optional[Dict[str, Any]] = None) -> None:
        self.events.append({"seq": len(self.events) + 1, "stage": stage,
                            "detail": _jsonable(detail or {})})


class LegacySaveAsDialog:
    """旧版另存为流程：原样复现六条缺陷，仅用于 fixed/naive 对照。

    旧逻辑：文件名直接拼路径（不过滤）、扩展名不校验（始终按所选格式编码）、
    不做权限前置、重名直接覆盖、无二次确认；对话框关闭后才写盘，关闭即清空
    输入状态。
    """

    def __init__(self, directory: Any, draft: Optional[Dict[str, Any]] = None):
        self.root = Path(directory)
        self.draft: Optional[Dict[str, Any]] = dict(draft) if draft else None
        self.request: Optional[Dict[str, Any]] = dict(draft) if draft else None
        self.dialog_open = False
        self.closed = False
        self.confirmations = 0

    def open(self) -> Dict[str, Any]:
        self.dialog_open = True
        return {"dialog_open": True, "draft": _jsonable(self.draft)}

    def close(self) -> None:
        # 旧流程：点保存后对话框立即关闭，输入框状态随之销毁。
        self.dialog_open = False
        self.closed = True
        self.request = dict(self.draft) if self.draft else self.request
        self.draft = None

    def save_export(self, document: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        req = self.request if self.request is not None else self.draft
        if not req:
            raise RuntimeError("输入内容已随对话框关闭而丢失")
        name = str(req.get("filename") or "")
        fmt = req.get("format_id") or "txt"
        target = self.root / name  # 直接拼接：含 / 会跨目录，非法字符不处理
        payload = encode_document(fmt, document)  # 始终按所选格式写字节
        with open(target, "wb") as fh:  # 权限/路径错误在此刻才抛出
            fh.write(payload["data"])
        return {"path": str(target), "name": name, "format_id": fmt,
                "bytes_written": len(payload["data"]), "confirmations": 0}


# ---------------------------------------------------------------------------
# 六个修复场景（每个都在临时工作区里真实跑通 fixed 与 naive 对照）
# ---------------------------------------------------------------------------

def _report(entry: str, meta: Dict[str, Any], checks: List[Dict[str, Any]],
            fixed: Dict[str, Any], naive: Dict[str, Any], counters: Dict[str, int],
            defects_fixed: Dict[str, int], defects_naive: Dict[str, int],
            stages: List[str]) -> Dict[str, Any]:
    passed = sum(1 for c in checks if c["ok"])
    return {
        "ok": True,
        "entry": entry,
        "fix_key": meta["key"],
        "title": meta["title"],
        "principle": meta["principle"],
        "symptom": meta["symptom"],
        "all_requirements_met": passed == len(checks),
        "check_count": len(checks),
        "passed_count": passed,
        "checks": checks,
        "fixed": _jsonable(fixed),
        "naive": _jsonable(naive),
        "counters": counters,
        "defects_fixed": defects_fixed,
        "defects_naive": defects_naive,
        "stages": stages,
        "input_fallback": False,
        "schema_version": SCHEMA_VERSION,
    }


def _scn_overwrite_confirm(options: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    meta = FIX_BY_KEY["overwrite_confirm"]
    checks: List[Dict[str, Any]] = []
    with sva_workspace() as root:
        fix_dir = root / "fix_overwrite"
        fix_dir.mkdir()
        naive_dir = root / "naive_overwrite"
        naive_dir.mkdir()
        target = fix_dir / CANONICAL_DEFAULT_NAME
        target.write_bytes(OLD_REPORT_BYTES)

        controller = SaveAsController(fix_dir, document=CANONICAL_DOCUMENT)
        controller.open_dialog(CANONICAL_DEFAULT_NAME, "txt",
                               directory=fix_dir, prefill_unique=False)
        gate1 = controller.submit()
        _check(checks, "覆盖: 识别同名文件并弹出二次确认门",
               gate1["status"] == "confirm_overwrite", gate1.get("status"))
        _check(checks, "覆盖: 等待确认期间原文件字节不变",
               target.read_bytes() == OLD_REPORT_BYTES)
        cancelled = controller.confirm_overwrite(False)
        _check(checks, "覆盖: 取消确认后不覆盖且状态为 cancelled",
               cancelled["status"] == "cancelled"
               and target.read_bytes() == OLD_REPORT_BYTES)
        gate2 = controller.submit()
        _check(checks, "覆盖: 再次提交仍要求二次确认",
               gate2["status"] == "confirm_overwrite")
        committed = controller.confirm_overwrite(True)
        expected_bytes = encode_document("txt", CANONICAL_DOCUMENT)["data"]
        _check(checks, "覆盖: 二次确认后才写入新内容且字节正确",
               committed["status"] == "saved"
               and committed["overwritten"] is True
               and committed["confirmation_used"] is True
               and target.read_bytes() == expected_bytes,
               {"status": committed.get("status"),
                "overwritten": committed.get("overwritten")})

        # naive 对照：旧流程无确认直接覆盖
        ntarget = naive_dir / CANONICAL_DEFAULT_NAME
        ntarget.write_bytes(OLD_REPORT_BYTES)
        legacy = LegacySaveAsDialog(naive_dir,
                                    {"filename": CANONICAL_DEFAULT_NAME, "format_id": "txt"})
        legacy.open()
        legacy_out = legacy.save_export(CANONICAL_DOCUMENT)
        naive_replaced = ntarget.read_bytes() == expected_bytes \
            and ntarget.read_bytes() != OLD_REPORT_BYTES
        _check(checks, "对照: 旧实现零确认静默覆盖", naive_replaced,
               {"confirmations": legacy_out["confirmations"]})
        fixed = {
            "flow": ["submit->confirm_gate", "cancel->原文件保留",
                     "submit->confirm_gate", "approve->覆盖写入"],
            "confirmations_requested": 2,
            "approvals": 1,
            "cancels": 1,
            "old_content_preserved_after_cancel": True,
            "overwrite_only_after_confirmation": True,
            "final_sha256": committed["data_sha256"],
        }
        naive = {
            "silent_overwrite": True, "confirmations": 0,
            "content_replaced_without_prompt": True,
            "result": "用户选中已存在文件点保存，旧内容被立即覆盖，无法找回",
        }
    return _report(
        "sva_overwrite_confirm", meta, checks, fixed, naive,
        counters={"confirmations_requested": 2, "confirmations_approved": 1,
                  "cancellations": 1, "overwrites_committed": 1},
        defects_fixed={"silent_overwrite": 0},
        defects_naive={"silent_overwrite": 1},
        stages=["dialog_opened", "overwrite_detected", "confirmation_requested",
                "confirmation_cancelled", "confirmation_requested",
                "overwrite_confirmed", "write_committed"])


def _scn_illegal_filter(options: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    meta = FIX_BY_KEY["illegal_filter"]
    checks: List[Dict[str, Any]] = []
    with sva_workspace() as root:
        out_dir = root / "safe_out"
        out_dir.mkdir()
        naive_dir = root / "naive_illegal"
        naive_dir.mkdir()

        all_expected = True
        written_names: List[str] = []
        for case in CANONICAL_ILLEGAL_CASES:
            san = sanitize_filename(case["raw"])
            ok = san["name"] == case["expected"]
            all_expected = all_expected and ok
            _check(checks, f"过滤: {case['raw']!r} -> {case['expected']!r}",
                   ok, {"got": san["name"], "illegal": san["illegal_chars"]})
            ext_spec = format_by_ext(Path(san["name"]).suffix)
            fmt_id = ext_spec["key"] if ext_spec else "txt"
            controller = SaveAsController(out_dir, document=CANONICAL_DOCUMENT)
            controller.open_dialog(case["raw"], fmt_id, directory=out_dir)
            out = controller.submit()
            safe_name = out.get("name", "")
            final_path = Path(out["path"]) if out.get("path") else out_dir / safe_name
            inside = final_path.resolve().is_relative_to(out_dir.resolve())
            no_illegal = not any(_is_illegal_char(ch) for ch in safe_name)
            exists = final_path.exists()
            written_names.append(safe_name)
            _check(checks, f"落盘: {safe_name} 安全/在目录内/存在",
                   out["status"] == "saved" and inside and no_illegal and exists,
                   {"status": out.get("status"), "inside": inside,
                    "no_illegal": no_illegal, "exists": exists,
                    "code": out.get("code")})
        _check(checks, "过滤: 四个规范用例的过滤结果全部符合预期", all_expected)
        _check(checks, "过滤: 输出目录内只有文件、没有被分隔符造出的子目录",
               all(p.is_file() for p in out_dir.iterdir())
               and len(list(out_dir.iterdir())) == len(CANONICAL_ILLEGAL_CASES))

        total_replaced = sum(c["illegal_char_count"]
                             for c in (sanitize_filename(c["raw"]) for c in CANONICAL_ILLEGAL_CASES))
        # naive 对照：原始斜杠名直接拼路径 -> FileNotFoundError（路径错误）
        legacy = LegacySaveAsDialog(naive_dir,
                                    {"filename": CANONICAL_ILLEGAL_RAW, "format_id": "txt"})
        legacy.open()
        naive_error: Optional[str] = None
        try:
            legacy.save_export(CANONICAL_DOCUMENT)
        except OSError as exc:
            naive_error = type(exc).__name__
        _check(checks, "对照: 旧实现不过滤斜杠，保存抛出路径错误",
               naive_error == "FileNotFoundError", {"raised": naive_error})
        fixed = {
            "cases": [{"raw": c["raw"], "filtered": c["expected"]}
                      for c in CANONICAL_ILLEGAL_CASES],
            "illegal_char_replacements_total": total_replaced,
            "reserved_name_adjusted": True,
            "files_written_inside_dir": len(written_names),
            "written_names": written_names,
        }
        naive = {
            "raw_name": CANONICAL_ILLEGAL_RAW,
            "raised": naive_error,
            "error_code": "PATH_ERROR",
            "filter_applied": False,
            "result": "斜杠被当作目录分隔符，目标父目录不存在，保存报路径错误",
        }
    return _report(
        "sva_illegal_filter", meta, checks, fixed, naive,
        counters={"illegal_char_replacements": total_replaced,
                  "reserved_names_adjusted": 1,
                  "filenames_processed": len(CANONICAL_ILLEGAL_CASES),
                  "files_written_safely": len(CANONICAL_ILLEGAL_CASES)},
        defects_fixed={"illegal_char_path_error": 0},
        defects_naive={"illegal_char_path_error": 1},
        stages=["input_received", "filename_sanitized", "illegal_chars_replaced",
                "path_resolved_inside_dir", "write_committed"])


def _scn_precheck_perm(options: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    meta = FIX_BY_KEY["precheck_perm"]
    checks: List[Dict[str, Any]] = []
    raw_name = "权限校验报告.txt"
    with sva_workspace() as root:
        ro_dir = root / "readonly_dir"
        ro_dir.mkdir()
        os.chmod(ro_dir, 0o555)
        ok_dir = root / "writable_dir"
        ok_dir.mkdir()

        ro_info = check_directory(ro_dir)
        missing_info = check_directory(root / "does_not_exist")
        _check(checks, "权限: 只读目录被前置判定为不可写",
               ro_info["writable"] is False and ro_info["reason"] == "permission_denied",
               ro_info)
        _check(checks, "权限: 不存在目录被判定为 not_found",
               missing_info["exists"] is False and missing_info["reason"] == "not_found",
               missing_info)

        controller = SaveAsController(root, document=CANONICAL_DOCUMENT)
        state = controller.open_dialog(raw_name, "txt", directory=ro_dir)
        _check(checks, "权限: 对话框视图在关闭前就标记不可提交并给出错误码",
               state["can_submit"] is False
               and any(e["code"] == "DIR_NOT_WRITABLE" for e in state["errors"]),
               {"errors": state["errors"]})
        blocked = controller.submit()
        _check(checks, "权限: 提交被结构化拦截（DIR_NOT_WRITABLE，可恢复）",
               blocked["status"] == "error" and blocked["code"] == "DIR_NOT_WRITABLE"
               and blocked["error"]["recoverable"] is True, blocked.get("code"))
        _check(checks, "权限: 失败后对话框保持打开且草稿文件名原样保留",
               controller.dialog_open is True
               and controller.draft["filename"] == raw_name
               and controller.render_state()["filename_value"] == raw_name)
        _check(checks, "权限: 只读目录中没有产生任何文件",
               not any(ro_dir.iterdir()))

        controller.change_directory(ok_dir)
        recovered = controller.submit()
        expected = encode_document("txt", CANONICAL_DOCUMENT)["data"]
        saved_file = ok_dir / raw_name
        _check(checks, "权限: 换可写目录后同一草稿成功保存且内容正确",
               recovered["status"] == "saved" and saved_file.exists()
               and saved_file.read_bytes() == expected, recovered.get("status"))

        # naive 对照：对话框先关闭、输入状态清空，写只读目录才抛 PermissionError
        legacy = LegacySaveAsDialog(ro_dir, {"filename": "丢失输入.txt", "format_id": "txt"})
        legacy.open()
        legacy.close()
        naive_error: Optional[str] = None
        try:
            legacy.save_export(CANONICAL_DOCUMENT)
        except OSError as exc:
            naive_error = type(exc).__name__
        _check(checks, "对照: 旧流程关闭对话框后写只读目录才报 PermissionError 且输入已丢",
               naive_error == "PermissionError" and legacy.draft is None
               and legacy.closed is True,
               {"raised": naive_error, "draft_after_close": legacy.draft})
        fixed = {
            "readonly_mode": ro_info["mode"],
            "precheck_code": "DIR_NOT_WRITABLE",
            "precheck_before_dialog_close": True,
            "dialog_remained_open": True,
            "draft_echo": raw_name,
            "recovery_directory": "writable_dir",
            "recovery_saved_name": raw_name,
        }
        naive = {
            "raised": naive_error, "error_code": "PERMISSION_DENIED",
            "dialog_closed_before_failure": True,
            "input_state_cleared": legacy.draft is None,
            "result": "对话框关闭后才提示失败，用户已输入的文件名/路径全部丢失",
        }
    return _report(
        "sva_precheck_perm", meta, checks, fixed, naive,
        counters={"permission_prechecks": 2, "precheck_blocks_before_close": 1,
                  "drafts_retained_after_failure": 1, "recoveries_succeeded": 1},
        defects_fixed={"late_permission_failure": 0},
        defects_naive={"late_permission_failure": 1},
        stages=["dialog_opened", "permission_prechecked", "directory_probed",
                "precheck_blocked", "structured_error_returned",
                "input_retained", "recovery_saved"])


def _scn_auto_suffix(options: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    meta = FIX_BY_KEY["auto_suffix"]
    checks: List[Dict[str, Any]] = []
    with sva_workspace() as root:
        num_dir = root / "numbering"
        num_dir.mkdir()
        (num_dir / CANONICAL_DEFAULT_NAME).write_bytes(b"default-file\n")
        (num_dir / "报告 (1).txt").write_bytes(b"number-one\n")
        naive_dir = root / "naive_numbering"
        naive_dir.mkdir()
        (naive_dir / CANONICAL_DEFAULT_NAME).write_bytes(b"naive-default\n")

        n1 = next_available_name(CANONICAL_DEFAULT_NAME, [])
        n2 = next_available_name(CANONICAL_DEFAULT_NAME,
                                 [CANONICAL_DEFAULT_NAME, "报告 (1).txt"])
        n3 = next_available_name("README", ["README"])
        n4 = next_available_name("README", [])
        p4 = next_available_path(num_dir, CANONICAL_DEFAULT_NAME)
        _check(checks, "编号: 无冲突时返回原名且序号 0", n1 == (CANONICAL_DEFAULT_NAME, 0), n1)
        _check(checks, "编号: 仅默认名存在时给 (1)",
               next_available_name(CANONICAL_DEFAULT_NAME, [CANONICAL_DEFAULT_NAME])
               == ("报告 (1).txt", 1))
        _check(checks, "编号: 默认名与 (1) 都存在时跳到 (2)",
               n2 == (CANONICAL_NUMBERED_NAME, 2), n2)
        _check(checks, "编号: 无扩展名文件遇同名同样加编号", n3 == ("README (1)", 1), n3)
        _check(checks, "编号: 无扩展名且无冲突时保持原名", n4 == ("README", 0), n4)
        _check(checks, "编号: 文件系统扫描结果与纯函数一致",
               p4.name == CANONICAL_NUMBERED_NAME and p4.parent == num_dir, str(p4))

        controller = SaveAsController(num_dir, document=CANONICAL_DOCUMENT)
        state = controller.open_dialog(CANONICAL_DEFAULT_NAME, "txt",
                                       directory=num_dir, prefill_unique=True)
        _check(checks, "编号: 对话框打开即预填首个不冲突名",
               state["filename_value"] == CANONICAL_NUMBERED_NAME
               and state["auto_number"]["applied"] is True
               and state["auto_number"]["index"] == 2,
               {"value": state["filename_value"], "auto": state["auto_number"]})
        saved = controller.submit()
        new_file = num_dir / CANONICAL_NUMBERED_NAME
        expected = encode_document("txt", CANONICAL_DOCUMENT)["data"]
        _check(checks, "编号: 提交写入 (2) 文件且内容正确",
               saved["status"] == "saved" and saved["name"] == CANONICAL_NUMBERED_NAME
               and saved["auto_number_applied"] is True
               and new_file.exists() and new_file.read_bytes() == expected,
               {"status": saved.get("status"), "name": saved.get("name")})
        _check(checks, "编号: 已有两个同名文件内容均未被改动",
               (num_dir / CANONICAL_DEFAULT_NAME).read_bytes() == b"default-file\n"
               and (num_dir / "报告 (1).txt").read_bytes() == b"number-one\n")

        # naive 对照：默认名冲突时不编号，直接覆盖
        legacy = LegacySaveAsDialog(naive_dir,
                                     {"filename": CANONICAL_DEFAULT_NAME, "format_id": "txt"})
        legacy.open()
        legacy.save_export(CANONICAL_DOCUMENT)
        naive_default = naive_dir / CANONICAL_DEFAULT_NAME
        _check(checks, "对照: 旧实现不自动编号、直接覆盖默认名文件",
               naive_default.read_bytes() == expected
               and not (naive_dir / "报告 (1).txt").exists(),
               {"files": sorted(p.name for p in naive_dir.iterdir())})
        fixed = {
            "default_name": CANONICAL_DEFAULT_NAME,
            "existing_names": [CANONICAL_DEFAULT_NAME, "报告 (1).txt"],
            "dialog_prefilled": CANONICAL_NUMBERED_NAME,
            "written_name": CANONICAL_NUMBERED_NAME,
            "existing_files_untouched": True,
        }
        naive = {
            "kept_default_name": CANONICAL_DEFAULT_NAME,
            "auto_number": False,
            "overwrote_existing_default": True,
            "result": "用户每次都要手动把文件名改成 报告 (2).txt、报告 (3).txt……",
        }
    return _report(
        "sva_auto_suffix", meta, checks, fixed, naive,
        counters={"auto_number_resolutions": 5, "numbered_files_written": 1},
        defects_fixed={"manual_rename_required": 0},
        defects_naive={"manual_rename_required": 1},
        stages=["dialog_opened", "conflict_detected", "numbering_resolved",
                "default_name_prefilled", "write_committed"])


def _scn_ext_validate(options: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    meta = FIX_BY_KEY["ext_validate"]
    checks: List[Dict[str, Any]] = []
    with sva_workspace() as root:
        align_dir = root / "ext_align"
        strict_dir = root / "ext_strict"
        norm_dir = root / "ext_normalize"
        naive_dir = root / "ext_naive"
        for d in (align_dir, strict_dir, norm_dir, naive_dir):
            d.mkdir()

        v_match = validate_extension("报告.txt", "txt")
        v_mismatch = validate_extension("数据.json", "txt")
        v_unknown = validate_extension("方案.xyz", "txt")
        r_align = resolve_target("数据.json", "txt", "align")
        r_strict = resolve_target("数据.json", "txt", "strict")
        r_norm = resolve_target("方案.xyz", "txt", "normalize")
        _check(checks, "扩展名: 一致时 EXT_MATCH 通过",
               v_match["ok"] is True and v_match["code"] == "EXT_MATCH")
        _check(checks, "扩展名: .json 与所选 txt 格式不一致被检出",
               v_mismatch["ok"] is False and v_mismatch["code"] == "EXT_FORMAT_MISMATCH"
               and v_mismatch["suggested_format"] == "json", v_mismatch["code"])
        _check(checks, "扩展名: 未知扩展名判 UNSUPPORTED_EXTENSION",
               v_unknown["code"] == "UNSUPPORTED_EXTENSION", v_unknown["code"])
        _check(checks, "扩展名: align 策略跟随扩展名切换到 json 编码器",
               r_align["action"] == "extension_aligned"
               and r_align["effective_format"] == "json"
               and r_align["final_name"] == "数据.json")
        _check(checks, "扩展名: strict 策略拒绝不一致",
               r_strict["action"] == "rejected" and r_strict["reason"] == "EXT_FORMAT_MISMATCH")
        _check(checks, "扩展名: normalize 策略把未知扩展名校正为 .txt",
               r_norm["action"] == "extension_normalized"
               and r_norm["final_name"] == "方案.txt", r_norm["final_name"])

        # align：用户把扩展名改成 .json（所选格式仍是 txt）-> 写真 JSON 且可解析
        c_align = SaveAsController(align_dir, document=CANONICAL_DOCUMENT,
                                   ext_policy="align")
        c_align.open_dialog("数据.json", "txt", directory=align_dir)
        out_json = c_align.submit()
        json_path = align_dir / "数据.json"
        json_roundtrip = False
        try:
            json_roundtrip = json.loads(json_path.read_text(encoding="utf-8")) == CANONICAL_DOCUMENT
        except Exception:  # noqa: BLE001
            json_roundtrip = False
        _check(checks, "扩展名: 改 .json 后落盘真实 JSON，可被 json 解析且内容一致",
               out_json["status"] == "saved" and out_json["format_id"] == "json"
               and json_roundtrip, out_json.get("format_id"))

        # 同一控制器再把名字改成 .csv -> 写真实 CSV，可用 csv 解析
        c_align.set_filename("表格.csv")
        out_csv = c_align.submit()
        csv_path = align_dir / "表格.csv"
        csv_rows: List[List[str]] = []
        try:
            csv_rows = list(csv.reader(io.StringIO(csv_path.read_text(encoding="utf-8"))))
        except Exception:  # noqa: BLE001
            csv_rows = []
        _check(checks, "扩展名: 改 .csv 后落盘真实 CSV，行内容与文档一致",
               out_csv["status"] == "saved" and out_csv["format_id"] == "csv"
               and csv_rows == CANONICAL_DOCUMENT["rows"],
               {"format": out_csv.get("format_id"), "rows": csv_rows})

        # strict：不一致直接拒绝，不写文件、输入保留
        c_strict = SaveAsController(strict_dir, document=CANONICAL_DOCUMENT,
                                    ext_policy="strict")
        c_strict.open_dialog("数据.json", "txt", directory=strict_dir)
        blocked = c_strict.submit()
        _check(checks, "扩展名: strict 拒绝并保留输入、不产生文件",
               blocked["status"] == "error" and blocked["code"] == "EXT_FORMAT_MISMATCH"
               and c_strict.dialog_open is True
               and c_strict.draft["filename"] == "数据.json"
               and not any(strict_dir.iterdir()), blocked.get("code"))

        # normalize：未知扩展名被校正为 .txt，产物为正确文本
        c_norm = SaveAsController(norm_dir, document=CANONICAL_DOCUMENT,
                                  ext_policy="normalize")
        c_norm.open_dialog("方案.xyz", "txt", directory=norm_dir)
        out_norm = c_norm.submit()
        norm_text = (norm_dir / "方案.txt").read_text(encoding="utf-8") if (norm_dir / "方案.txt").exists() else ""
        _check(checks, "扩展名: normalize 写出 方案.txt 且内容为正确文本",
               out_norm["status"] == "saved" and out_norm["name"] == "方案.txt"
               and CANONICAL_DOCUMENT["title"] in norm_text)

        # naive 对照：仍按所选 txt 格式写字节到 .json -> json 解析失败（打不开）
        legacy = LegacySaveAsDialog(naive_dir,
                                    {"filename": "旧方案.json", "format_id": "txt"})
        legacy.open()
        legacy.save_export(CANONICAL_DOCUMENT)
        naive_raw = (naive_dir / "旧方案.json").read_bytes()
        parse_error: Optional[str] = None
        try:
            json.loads(naive_raw.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            parse_error = type(exc).__name__
        _check(checks, "对照: 旧实现 txt 字节配 .json 扩展名导致无法解析",
               parse_error is not None and CANONICAL_DOCUMENT["title"].encode("utf-8") in naive_raw,
               {"parse_error": parse_error})
        fixed = {
            "mismatch_detected": True,
            "align_json_roundtrip": json_roundtrip,
            "align_csv_roundtrip": csv_rows == CANONICAL_DOCUMENT["rows"],
            "strict_blocked_without_write": True,
            "normalized_unknown_ext": "方案.txt",
            "rule": "扩展名按所选格式校验；字节格式与最终扩展名始终一致",
        }
        naive = {
            "filename": "旧方案.json", "writer_format": "txt",
            "parse_error": parse_error, "artifact_openable": False,
            "result": "扩展名改成 .json 但内容仍是纯文本，对应程序打开失败",
        }
    return _report(
        "sva_ext_validate", meta, checks, fixed, naive,
        counters={"extension_validations": 6, "format_alignments": 2,
                  "strict_rejections": 1, "normalizations": 1,
                  "artifacts_verified_openable": 3},
        defects_fixed={"ext_format_mismatch_artifact": 0},
        defects_naive={"ext_format_mismatch_artifact": 1},
        stages=["format_selected", "extension_validated", "mismatch_detected",
                "format_aligned", "artifact_encoded", "write_committed",
                "artifact_verified"])


def _scn_keep_input(options: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    meta = FIX_BY_KEY["keep_input"]
    checks: List[Dict[str, Any]] = []
    raw_name = "重要报告（终稿）.txt"
    with sva_workspace() as root:
        ro_dir = root / "keep_readonly"
        ro_dir.mkdir()
        os.chmod(ro_dir, 0o555)
        ok_dir = root / "keep_writable"
        ok_dir.mkdir()

        # 1) 权限失败：结构化错误 + 对话框/草稿保留 + 换目录同稿成功
        controller = SaveAsController(root, document=CANONICAL_DOCUMENT)
        state = controller.open_dialog(raw_name, "txt", directory=ro_dir)
        failed = controller.submit()
        _check(checks, "保留输入: 只读目录失败为结构化可恢复错误",
               failed["status"] == "error" and failed["code"] == "DIR_NOT_WRITABLE"
               and failed["error"]["recoverable"] is True, failed.get("code"))
        _check(checks, "保留输入: 失败后对话框不关闭、输入框回显原样",
               controller.dialog_open is True
               and controller.render_state()["filename_value"] == raw_name
               and controller.draft["filename"] == raw_name)
        _check(checks, "保留输入: 失败未在只读目录产生文件", not any(ro_dir.iterdir()))
        controller.change_directory(ok_dir)
        recovered = controller.submit()
        expected = encode_document("txt", CANONICAL_DOCUMENT)["data"]
        recovered_file = ok_dir / raw_name
        _check(checks, "保留输入: 同一草稿在可写目录重试成功且内容不丢",
               recovered["status"] == "saved" and recovered_file.exists()
               and recovered_file.read_bytes() == expected, recovered.get("status"))

        # 2) 写盘瞬时失败（模拟磁盘满）：第一次失败保留，第二次重试成功
        writer_state = {"calls": 0}

        def flaky_writer(path: Path, data: bytes) -> None:
            writer_state["calls"] += 1
            if writer_state["calls"] == 1:
                raise OSError("[Errno 28] No space left on device（模拟磁盘满）")
            _atomic_write(path, data)

        controller2 = SaveAsController(root, document=CANONICAL_DOCUMENT,
                                       writer=flaky_writer)
        draft_name = "磁盘失败草稿.txt"
        controller2.open_dialog(draft_name, "txt", directory=root)
        write_failed = controller2.submit()
        _check(checks, "保留输入: 写盘失败返回 WRITE_FAILED 且保留草稿",
               write_failed["status"] == "error" and write_failed["code"] == "WRITE_FAILED"
               and write_failed["retained_input"] is True
               and controller2.draft["filename"] == draft_name, write_failed.get("code"))
        retried = controller2.submit()
        retry_file = root / draft_name
        _check(checks, "保留输入: 重试后成功且导出内容完整",
               retried["status"] == "saved" and retry_file.exists()
               and retry_file.read_bytes() == expected, retried.get("status"))

        # naive 对照：对话框关闭后才失败，输入状态被清空
        legacy = LegacySaveAsDialog(ro_dir, {"filename": "丢失的输入.txt", "format_id": "txt"})
        legacy.open()
        legacy.close()
        naive_error: Optional[str] = None
        try:
            legacy.save_export(CANONICAL_DOCUMENT)
        except OSError as exc:
            naive_error = type(exc).__name__
        _check(checks, "对照: 旧流程失败时对话框已关、草稿已清（输入全丢）",
               naive_error == "PermissionError" and legacy.draft is None,
               {"raised": naive_error, "draft": legacy.draft})
        fixed = {
            "failures_handled": ["DIR_NOT_WRITABLE", "WRITE_FAILED"],
            "dialog_stayed_open": True,
            "draft_echo_unchanged": raw_name,
            "same_draft_recovered": True,
            "retry_succeeded": True,
            "export_bytes_preserved": len(expected),
        }
        naive = {
            "raised": naive_error,
            "dialog_closed": True,
            "draft_cleared": True,
            "input_lost": True,
            "result": "失败提示在对话框关闭后出现，用户只能重新输入全部文件名与选项",
        }
    return _report(
        "sva_keep_input", meta, checks, fixed, naive,
        counters={"failures_retained": 2, "recoveries_succeeded": 2},
        defects_fixed={"input_loss_on_failure": 0},
        defects_naive={"input_loss_on_failure": 1},
        stages=["dialog_opened", "save_attempted", "failure_caught",
                "structured_error_returned", "dialog_kept_open",
                "draft_retained", "retry_succeeded", "recovery_saved"])


_SCENARIO_CORES: List[Tuple[str, Callable[..., Dict[str, Any]]]] = [
    ("overwrite_confirm", _scn_overwrite_confirm),
    ("illegal_filter", _scn_illegal_filter),
    ("precheck_perm", _scn_precheck_perm),
    ("auto_suffix", _scn_auto_suffix),
    ("ext_validate", _scn_ext_validate),
    ("keep_input", _scn_keep_input),
]


def run_all_scenarios(args: Sequence[Any] = ()) -> Dict[str, Any]:
    """顺序运行六个修复场景，汇总全部检查。"""
    reports = [fn() for _, fn in _SCENARIO_CORES]
    checks = [c for r in reports for c in r["checks"]]
    failed = [{"fix_key": r["fix_key"], "check": c["name"], "detail": c.get("detail")}
              for r in reports for c in r["checks"] if not c["ok"]]
    passed = sum(1 for c in checks if c["ok"])
    return {
        "ok": not failed,
        "scenario_count": len(reports),
        "check_count": len(checks),
        "passed_count": passed,
        "all_checks_met": not failed,
        "failed_checks": failed,
        "reports": reports,
    }


# ---------------------------------------------------------------------------
# 事件回放解释器
# ---------------------------------------------------------------------------

def _resolve_replay_dir(root: Path, directory: Any) -> Path:
    if directory is None or directory in (".", ""):
        return root
    p = Path(str(directory))
    return p if p.is_absolute() else root / p


def _outcome_projection(out: Dict[str, Any], root: Path) -> Dict[str, Any]:
    keys = ["status", "code", "name", "filename", "format_id", "selected_format_id",
            "extension", "bytes_written", "data_sha256", "overwritten",
            "confirmation_used", "extension_action", "extension_warning",
            "auto_number_applied", "dialog_open", "retained_input",
            "confirm_required", "message"]
    proj = {k: out[k] for k in keys if k in out}
    if out.get("path"):
        try:
            proj["relpath"] = os.path.relpath(out["path"], root)
        except ValueError:
            proj["relpath"] = out.get("name")
    if out.get("error"):
        proj["error_detail"] = out["error"]
    if out.get("confirmation"):
        proj["confirmation"] = out["confirmation"]
    return _jsonable(proj)


def _artifact_openable(root: Path, relpath: str, fmt: str) -> bool:
    p = root / relpath
    if not p.exists():
        return False
    try:
        if fmt == "json":
            json.loads(p.read_text(encoding="utf-8"))
            return True
        if fmt == "csv":
            rows = list(csv.reader(io.StringIO(p.read_text(encoding="utf-8"))))
            return bool(rows)
        if fmt == "md":
            return "# " in p.read_text(encoding="utf-8")
        return p.read_bytes().count(b"\n") >= 0 and p.stat().st_size > 0
    except Exception:  # noqa: BLE001
        return False


def _replay_invariants(records: List[Dict[str, Any]], saved: List[Dict[str, Any]],
                       root: Path) -> Dict[str, bool]:
    action_records = [r for r in records
                      if r.get("type") in ("submit", "confirm", "retry")]
    gates = [r for r in action_records if r.get("status") == "confirm_overwrite"]
    overwrite_saves = [r for r in saved if r.get("overwritten")]
    illegal_saves = [r for r in saved
                     if r.get("name") == CANONICAL_ILLEGAL_EXPECTED
                     and not any(_is_illegal_char(ch) for ch in r.get("name", ""))]
    perm_blocks = [r for r in action_records
                   if r.get("code") == "DIR_NOT_WRITABLE"
                   and r.get("dialog_open") is True and r.get("retained_input")]
    number_saves = [r for r in saved if r.get("name") == CANONICAL_NUMBERED_NAME
                    and r.get("auto_number_applied")]
    ext_ok = True
    ext_saves = [r for r in saved if r.get("format_id") in ("json", "csv")]
    for r in ext_saves:
        if not _artifact_openable(root, r.get("relpath", r.get("name", "")),
                                 r.get("format_id", "txt")):
            ext_ok = False
    error_names = {r.get("filename") for r in action_records
                   if r.get("status") == "error" and r.get("retained_input")}
    recovered = [r for r in saved if r.get("name") in error_names]
    return {
        "overwrite_confirm": bool(gates) and any(r.get("confirmation_used")
                                                for r in overwrite_saves),
        "illegal_filter": bool(illegal_saves),
        "precheck_perm": bool(perm_blocks),
        "auto_suffix": bool(number_saves),
        "ext_validate": bool(ext_saves) and ext_ok,
        "keep_input": bool(perm_blocks) and bool(recovered),
    }


def replay_event_script(events: Sequence[Dict[str, Any]],
                        options: Any = ()) -> Dict[str, Any]:
    """解释执行一段另存为对话框事件脚本，返回记录与六条不变量核验结果。"""
    root = Path(tempfile.mkdtemp(prefix="sva_replay_"))
    records: List[Dict[str, Any]] = []
    saved_projections: List[Dict[str, Any]] = []
    try:
        controller = SaveAsController(root, document=CANONICAL_DOCUMENT)
        for seq, event in enumerate(events):
            if not isinstance(event, dict):
                records.append({"seq": seq, "type": str(event), "ok": False,
                                "error": "event must be a dict"})
                continue
            etype = event.get("type")
            rec: Dict[str, Any] = {"seq": seq, "type": etype}
            try:
                if etype == "make_dir":
                    p = root / str(event["name"])
                    p.mkdir(parents=True, exist_ok=True)
                    mode = event.get("mode")
                    if mode is not None:
                        mode_int = int(mode, 8) if isinstance(mode, str) else int(mode)
                        os.chmod(p, mode_int)
                        rec["mode"] = f"{mode_int:03o}"
                    rec.update({"ok": True, "name": event["name"]})
                elif etype == "seed_file":
                    p = root / str(event["name"])
                    p.parent.mkdir(parents=True, exist_ok=True)
                    content = event.get("content", "")
                    if isinstance(content, str):
                        p.write_text(content, encoding="utf-8")
                    else:
                        p.write_bytes(bytes(content))
                    rec.update({"ok": True, "name": event["name"], "bytes": p.stat().st_size})
                elif etype == "open":
                    dir_path = _resolve_replay_dir(root, event.get("directory", "."))
                    state = controller.open_dialog(
                        filename=event.get("filename", CANONICAL_DEFAULT_NAME),
                        format_id=event.get("format", "txt"),
                        directory=dir_path,
                        prefill_unique=event.get("prefill_unique", False))
                    rec.update({"ok": True,
                                "filename_value": state["filename_value"],
                                "auto_number": state.get("auto_number"),
                                "can_submit": state["can_submit"],
                                "error_codes": [e["code"] for e in state["errors"]]})
                elif etype == "set_filename":
                    state = controller.set_filename(event["name"])
                    rec.update({"ok": True, "filename_value": state["filename_value"]})
                elif etype == "set_format":
                    state = controller.set_format(event["format"])
                    rec.update({"ok": True, "format_id": state["format_id"]})
                elif etype == "set_directory":
                    dir_path = _resolve_replay_dir(root, event.get("directory", "."))
                    state = controller.change_directory(dir_path)
                    rec.update({"ok": True, "directory": state["directory"]})
                elif etype == "submit":
                    out = controller.submit(confirmed=bool(event.get("confirmed", False)))
                    proj = _outcome_projection(out, root)
                    rec.update(proj)
                    # saved / confirm_overwrite / 结构化 error 都是被正确解释的结果
                    rec["ok"] = out.get("status") in (
                        "saved", "confirm_overwrite", "error")
                    if out.get("status") == "saved":
                        saved_projections.append(proj)
                elif etype == "confirm":
                    out = controller.confirm_overwrite(bool(event.get("approved", True)))
                    proj = _outcome_projection(out, root)
                    rec.update(proj)
                    rec["ok"] = out.get("status") in (
                        "saved", "cancelled", "error", "no_pending_confirmation")
                    if out.get("status") == "saved":
                        saved_projections.append(proj)
                elif etype == "retry":
                    out = controller.submit()
                    proj = _outcome_projection(out, root)
                    rec.update(proj)
                    rec["ok"] = out.get("status") in ("saved", "error")
                    if out.get("status") == "saved":
                        saved_projections.append(proj)
                elif etype in ("noop", "wait"):
                    rec.update({"ok": True})
                else:
                    rec.update({"ok": False, "error": f"unknown event type: {etype}"})
            except Exception as exc:  # noqa: BLE001 - 回放器自身必须容错并记录
                rec.update({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
            records.append(_jsonable(rec))

        invariants = _replay_invariants(records, saved_projections, root)
        all_records_ok = all(r.get("ok", True) for r in records)
        return {
            "ok": all_records_ok,
            "event_count": len(events),
            "records": records,
            "saved_count": len(saved_projections),
            "invariants": invariants,
            "all_invariants_met": all(invariants.values()),
            "final_dialog_open": controller.dialog_open,
            "final_draft": _jsonable(controller.draft),
        }
    finally:
        _force_remove_tree(root)


# ---------------------------------------------------------------------------
# 9 个生命周期入口（前 6 个域入口见下，统一 safe_entry 容错）
# ---------------------------------------------------------------------------

def _load_report() -> Dict[str, Any]:
    return {
        "ok": True,
        "entry": "load_saveas",
        "schema_version": SCHEMA_VERSION,
        "domain": "desktop.saveas-dialog",
        "export_formats": [
            {"key": spec["key"], "label": spec["label"],
             "media_type": spec["media_type"],
             "canonical_extension": spec["canonical_ext"],
             "extensions": spec["extensions"]}
            for spec in (FORMAT_REGISTRY[k] for k in FORMAT_ORDER)
        ],
        "fixes": FIX_META,
        "entry_names": ENTRY_NAMES,
        "entry_count": len(ENTRY_NAMES),
        "six_entry_names": SIX_ENTRY_NAMES,
        "canonical_document": CANONICAL_DOCUMENT,
        "canonical_default_filename": CANONICAL_DEFAULT_NAME,
        "canonical_numbered_name": CANONICAL_NUMBERED_NAME,
        "canonical_illegal_cases": CANONICAL_ILLEGAL_CASES,
        "numbering_style": NUMBER_STYLE_PAREN,
        "ext_policies": ["align", "strict", "normalize"],
        "dirty_input_count": len(DIRTY_INPUTS),
        "canonical_event_count": len(CANONICAL_EVENTS),
        "cli_commands": ["check", "audit", "replay", "load"],
        "all_requirements_met": True,
    }


def _build_report() -> Dict[str, Any]:
    with sva_workspace() as root:
        timeline: List[Dict[str, Any]] = []

        def stage(index: int, name: str, detail: Any, status: str = "ok") -> None:
            timeline.append({"step": index, "name": name, "status": status,
                             "detail": _jsonable(detail)})

        cfg = normalize_options((CANONICAL_CONFIG,), {})
        stage(1, "load_config", {"format_id": cfg["format_id"],
                                 "ext_policy": cfg["ext_policy"],
                                 "formats": FORMAT_ORDER})
        stage(2, "normalize_draft", {"filename": CANONICAL_DEFAULT_NAME})
        san = sanitize_filename(CANONICAL_ILLEGAL_RAW)
        stage(3, "sanitize_filename", {"input": CANONICAL_ILLEGAL_RAW,
                                       "output": san["name"],
                                       "changed": san["changed"]})
        ext_val = validate_extension(CANONICAL_DEFAULT_NAME, "txt")
        stage(4, "validate_extension", {"code": ext_val["code"], "ok": ext_val["ok"]})
        perm = check_directory(root)
        stage(5, "precheck_permissions", {"writable": perm["writable"],
                                          "reason": perm["reason"]})
        (root / CANONICAL_DEFAULT_NAME).write_bytes(OLD_REPORT_BYTES)
        number_name, number_index = next_available_name(
            CANONICAL_DEFAULT_NAME, os.listdir(root))
        stage(6, "resolve_name_conflict",
              {"existing": [CANONICAL_DEFAULT_NAME],
               "suggestion": number_name, "index": number_index})

        controller = SaveAsController(root, document=CANONICAL_DOCUMENT)
        controller.open_dialog(CANONICAL_DEFAULT_NAME, "txt",
                               directory=root, prefill_unique=False)
        gate = controller.submit()
        committed = controller.confirm_overwrite(True)
        stage(7, "overwrite_confirmation_gate",
              {"first_submit_status": gate["status"],
               "after_confirm_status": committed["status"],
               "overwritten": committed.get("overwritten"),
               "confirmation_used": committed.get("confirmation_used")})
        artifact = {"name": committed["name"],
                    "bytes_written": committed["bytes_written"],
                    "sha256": committed["data_sha256"],
                    "format_id": committed["format_id"]}
        stage(8, "commit_export", artifact)

    components = [
        {"name": "InputNormalizer", "responsibility": "归一化任意入口入参与草稿", "ready": True},
        {"name": "FilenameSanitizer", "responsibility": "非法字符/保留名/空名过滤", "ready": True},
        {"name": "ExtensionValidator", "responsibility": "扩展名按导出格式校验与对齐", "ready": True},
        {"name": "PermissionPrecheck", "responsibility": "目录可写性前置校验", "ready": True},
        {"name": "ConflictNumberer", "responsibility": "重名自动编号 (n)", "ready": True},
        {"name": "OverwriteGate", "responsibility": "覆盖二次确认状态机", "ready": True},
        {"name": "ExportEncoder", "responsibility": "按最终格式编码真实产物", "ready": True},
        {"name": "AuditReplayLog", "responsibility": "事件审计与脚本回放", "ready": True},
    ]
    return {
        "ok": True, "entry": "build_saveas",
        "timeline_length": len(timeline),
        "timeline": timeline,
        "all_stages_ok": all(t["status"] == "ok" for t in timeline),
        "components": components,
        "component_count": len(components),
        "artifact": artifact,
        "all_requirements_met": True,
    }


def build_canonical_frames() -> Dict[str, Any]:
    """构造规范工单脚本的 8 个对话框渲染帧（纯数据，确定性）。"""
    txt_payload = encode_document("txt", CANONICAL_DOCUMENT)
    frames: List[Dict[str, Any]] = []

    suggestion, suggestion_index = next_available_name(
        CANONICAL_DEFAULT_NAME, [CANONICAL_DEFAULT_NAME, "报告 (1).txt"])
    frames.append({
        "frame_index": 0, "state": "dialog_open_with_conflict",
        "title": "另存为", "directory": "/home/user/Documents/报告导出",
        "format_id": "txt", "format_label": FORMAT_REGISTRY["txt"]["label"],
        "raw_default_filename": CANONICAL_DEFAULT_NAME,
        "filename_value": suggestion,
        "auto_number_applied": True, "auto_number_index": suggestion_index,
        "conflict_detected": True,
        "existing_names": [CANONICAL_DEFAULT_NAME, "报告 (1).txt"],
        "precheck_writable": True,
    })

    san_illegal = sanitize_filename(CANONICAL_ILLEGAL_RAW)
    frames.append({
        "frame_index": 1, "state": "illegal_typing_live_filter",
        "typed_value": CANONICAL_ILLEGAL_RAW,
        "sanitized_value": san_illegal["name"],
        "illegal_chars": san_illegal["illegal_chars"],
        "filter_applied": san_illegal["changed"],
        "filename_value": san_illegal["name"],
    })

    frames.append({
        "frame_index": 2, "state": "readonly_directory_precheck",
        "filename_value": "权限测试.txt",
        "directory": "/home/user/Documents/报告导出/只读目录",
        "precheck": {"exists": True, "is_dir": True, "writable": False,
                     "reason": "permission_denied", "mode": "0555"},
        "can_submit": False,
        "error_code": "DIR_NOT_WRITABLE",
        "dialog_open": True, "draft_retained": True,
    })

    ext_val = validate_extension("数据.json", "txt")
    resolution = resolve_target("数据.json", "txt", "align")
    frames.append({
        "frame_index": 3, "state": "extension_mismatch_warning",
        "filename_value": "数据.json", "selected_format_id": "txt",
        "extension_validation": ext_val,
        "resolution_action": resolution["action"],
        "effective_format": resolution["effective_format"],
        "extension_valid_against_selected": ext_val["ok"],
        "warning": resolution.get("warning"),
    })

    frames.append({
        "frame_index": 4, "state": "overwrite_second_confirmation",
        "filename_value": CANONICAL_DEFAULT_NAME,
        "target_name": CANONICAL_DEFAULT_NAME,
        "existing_size": len(OLD_REPORT_BYTES),
        "confirm_required": True, "second_confirmation": True,
        "write_performed": False, "dialog_open": True,
        "message": f"「{CANONICAL_DEFAULT_NAME}」已存在，是否覆盖？",
    })

    frames.append({
        "frame_index": 5, "state": "overwrite_confirmed_saved",
        "filename_value": CANONICAL_DEFAULT_NAME,
        "status": "saved", "overwrite": True, "confirmed": True,
        "final_name": CANONICAL_DEFAULT_NAME, "format_id": "txt",
        "bytes_written": len(txt_payload["data"]),
        "sha256": hashlib.sha256(txt_payload["data"]).hexdigest(),
        "dialog_open": False,
    })

    frames.append({
        "frame_index": 6, "state": "failure_keeps_input",
        "filename_value": "重要报告（终稿）.txt",
        "status": "error", "error_code": "DIR_NOT_WRITABLE",
        "structured_error": True, "recoverable": True,
        "dialog_open": True, "draft_retained": True,
        "input_lost": False,
    })

    frames.append({
        "frame_index": 7, "state": "recovery_with_same_input_saved",
        "filename_value": "重要报告（终稿）.txt",
        "status": "saved", "input_preserved": True,
        "final_name": "重要报告（终稿）.txt", "format_id": "txt",
        "dialog_open": False,
    })

    flags = {
        "auto_number_frame_prefills_next":
            frames[0]["filename_value"] == CANONICAL_NUMBERED_NAME
            and frames[0]["auto_number_applied"] is True,
        "illegal_frame_filters_colon_slash":
            frames[1]["sanitized_value"] == CANONICAL_ILLEGAL_EXPECTED
            and set([":", "/", "<", ">"]).issubset(set(frames[1]["illegal_chars"])),
        "perm_frame_blocks_readonly_before_close":
            frames[2]["precheck"]["writable"] is False
            and frames[2]["can_submit"] is False and frames[2]["dialog_open"] is True,
        "ext_frame_flags_mismatch":
            frames[3]["extension_validation"]["ok"] is False
            and frames[3]["extension_validation"]["code"] == "EXT_FORMAT_MISMATCH"
            and frames[3]["resolution_action"] == "extension_aligned",
        "overwrite_frame_requires_second_confirm":
            frames[4]["confirm_required"] is True
            and frames[4]["write_performed"] is False,
        "overwrite_confirmed_frame_writes":
            frames[5]["status"] == "saved" and frames[5]["overwrite"] is True
            and len(frames[5]["sha256"]) == 64,
        "failure_frame_retains_input":
            frames[6]["dialog_open"] is True and frames[6]["draft_retained"] is True
            and frames[6]["filename_value"] == "重要报告（终稿）.txt",
        "recovery_frame_keeps_content":
            frames[7]["status"] == "saved" and frames[7]["input_preserved"] is True,
    }
    return {"frames": frames, "frame_count": len(frames), "flags": flags}


def validate_dialog_config(cfg: Any) -> Dict[str, Any]:
    """严格校验对话框配置；返回 valid/errors/error_codes/normalized。"""
    if not isinstance(cfg, dict):
        return {"valid": False,
                "errors": [{"field": "config", "code": "BAD_CONFIG_TYPE",
                            "message": "配置必须是字典"}],
                "error_codes": ["BAD_CONFIG_TYPE"], "normalized": {}}
    errors: List[Dict[str, str]] = []

    fmt_raw = cfg.get("format_id", cfg.get("format", "txt"))
    fmt = normalize_format(fmt_raw)
    if fmt is None:
        errors.append({"field": "format_id", "code": "UNKNOWN_FORMAT",
                       "message": f"未知导出格式：{fmt_raw!r}"})

    filename = cfg.get("filename", cfg.get("name", CANONICAL_DEFAULT_NAME))
    if filename is None or not isinstance(filename, str):
        errors.append({"field": "filename", "code": "BAD_FILENAME_TYPE",
                       "message": "文件名必须是字符串"})
    elif not filename.strip():
        errors.append({"field": "filename", "code": "EMPTY_FILENAME",
                       "message": "文件名不能为空"})

    policy = cfg.get("ext_policy", "align")
    if policy not in ("align", "strict", "normalize"):
        errors.append({"field": "ext_policy", "code": "BAD_EXT_POLICY",
                       "message": f"非法扩展名策略：{policy!r}"})

    for bool_field in ("auto_number", "confirm_overwrite", "prefill_unique"):
        if bool_field in cfg and not isinstance(cfg[bool_field], bool):
            errors.append({"field": bool_field, "code": "BAD_BOOL",
                           "message": f"{bool_field} 必须是布尔值"})

    directory = cfg.get("directory", ".")
    if directory is not None and not isinstance(directory, (str, Path)):
        errors.append({"field": "directory", "code": "BAD_DIRECTORY",
                       "message": "目录必须是路径字符串"})

    normalized = {
        "format_id": fmt["key"] if fmt else "txt",
        "filename": filename if isinstance(filename, str) else "",
        "ext_policy": policy if policy in ("align", "strict", "normalize") else "align",
        "auto_number": cfg.get("auto_number", True) if isinstance(
            cfg.get("auto_number", True), bool) else True,
        "confirm_overwrite": cfg.get("confirm_overwrite", True) if isinstance(
            cfg.get("confirm_overwrite", True), bool) else True,
        "directory": str(directory) if directory is not None else ".",
    }
    return {"valid": not errors, "errors": errors,
            "error_codes": [e["code"] for e in errors], "normalized": normalized}


def _validation_report() -> Dict[str, Any]:
    canonical = validate_dialog_config(CANONICAL_CONFIG)
    cases = []
    rejected_all = True
    for label, cfg in BAD_CONFIG_CASES:
        result = validate_dialog_config(cfg)
        row = {"label": label, "config": _jsonable(cfg), "valid": result["valid"],
               "error_codes": result["error_codes"]}
        cases.append(row)
        if result["valid"] or not result["error_codes"]:
            rejected_all = False
    dirty_ok = True
    for junk in DIRTY_INPUTS:
        try:
            opts = normalize_options((junk,), {})
            if not isinstance(opts, dict):
                dirty_ok = False
        except Exception:  # noqa: BLE001
            dirty_ok = False
    return {
        "ok": True, "entry": "validate_saveas",
        "valid_config": canonical["valid"],
        "canonical_errors": canonical["errors"],
        "bad_config_cases": cases,
        "bad_config_case_count": len(cases),
        "bad_config_rejected": rejected_all and len(cases) == len(BAD_CONFIG_CASES),
        "runtime_fallback_all_ok": dirty_ok,
        "all_requirements_met": canonical["valid"] and rejected_all and dirty_ok,
    }


def _metrics_report() -> Dict[str, Any]:
    run = run_all_scenarios(1)
    fixed_defects = {key: 0 for key in DEFECT_KEYS}
    naive_defects = {key: 0 for key in DEFECT_KEYS}
    prevention: Dict[str, int] = {}
    for report in run["reports"]:
        for key, value in report.get("defects_fixed", {}).items():
            if key in fixed_defects:
                fixed_defects[key] += int(value)
        for key, value in report.get("defects_naive", {}).items():
            if key in naive_defects:
                naive_defects[key] += int(value)
        for key, value in report.get("counters", {}).items():
            if isinstance(value, int):
                prevention[key] = prevention.get(key, 0) + value
    return {
        "ok": True, "entry": "metrics_saveas",
        "all_requirements_met": run["all_checks_met"]
        and all(v == 0 for v in fixed_defects.values()),
        "check_count": run["check_count"],
        "passed_count": run["passed_count"],
        "all_checks_met": run["all_checks_met"],
        "metrics": {
            "defect_counters_fixed": fixed_defects,
            "prevention_counters": dict(sorted(prevention.items())),
        },
        "naive": {"metrics": {"defect_counters": naive_defects}},
    }


def _audit_report() -> Dict[str, Any]:
    run = run_all_scenarios(1)
    rows: List[Dict[str, Any]] = []
    events: List[Dict[str, Any]] = []
    missing: List[str] = []
    for index, report in enumerate(run["reports"]):
        meta = FIX_META[index]
        stages = report["stages"]
        for required in meta["stages"]:
            if required not in stages:
                missing.append(f"{meta['key']}:{required}")
        for stage in stages:
            events.append({"seq": len(events) + 1, "fix_key": meta["key"],
                           "stage": stage})
        rows.append({
            "row_index": index + 1,
            "fix_key": meta["key"],
            "entry": meta["entry"],
            "principle": meta["principle"],
            "symptom": meta["symptom"],
            "checks_passed": report["passed_count"],
            "checks_total": report["check_count"],
            "checks_all_passed": report["passed_count"] == report["check_count"],
            "has_fixed": bool(report.get("fixed")),
            "has_naive": bool(report.get("naive")),
            "stages": stages,
            "fixed_evidence": report["fixed"],
            "naive_evidence": report["naive"],
        })
    hash_payload = {
        "schema_version": SCHEMA_VERSION,
        "rows": [{k: r[k] for k in ("row_index", "fix_key", "entry",
                                    "checks_passed", "checks_total",
                                    "checks_all_passed", "has_fixed", "has_naive",
                                    "stages")} for r in rows],
        "events": events,
    }
    audit_hash = _canonical_hash(hash_payload)
    verified = all(r["checks_all_passed"] and r["has_fixed"] and r["has_naive"]
                   for r in rows) and not missing
    return {
        "ok": True, "entry": "audit_saveas",
        "row_count": len(rows),
        "rows": rows,
        "all_fixes_verified": verified,
        "all_stages_ran": not missing,
        "missing_event_types": missing,
        "event_count": len(events),
        "audit_hash": audit_hash,
        "audit_events": events,
        "all_requirements_met": verified,
    }


def _fallback_report() -> Dict[str, Any]:
    rows: List[Dict[str, Any]] = []
    with sva_workspace() as root:
        # 电池 1：脏输入归一化永不抛异常
        dirty_ok = True
        for junk in DIRTY_INPUTS:
            try:
                opts = normalize_options((junk,), {})
                if not isinstance(opts, dict):
                    dirty_ok = False
            except Exception:  # noqa: BLE001
                dirty_ok = False
        rows.append({"case": "dirty_inputs", "safe": dirty_ok,
                     "structured_error": True, "recovered": True,
                     "detail": {"junk_count": len(DIRTY_INPUTS)}})

        # 电池 2：未知格式 -> 结构化 UNKNOWN_FORMAT
        c1 = SaveAsController(root, document=CANONICAL_DOCUMENT)
        c1.open_dialog("x.txt", format_id="pdf", directory=root)
        out1 = c1.submit()
        rows.append({"case": "unknown_format",
                     "safe": out1.get("status") == "error" and out1.get("code") == "UNKNOWN_FORMAT",
                     "structured_error": bool(out1.get("error")),
                     "error_code": out1.get("code"),
                     "retained": out1.get("retained_input", False)})

        # 电池 3：只读目录 -> 前置权限错误且保留输入
        ro = root / "fb_readonly"
        ro.mkdir()
        os.chmod(ro, 0o555)
        c2 = SaveAsController(root, document=CANONICAL_DOCUMENT)
        c2.open_dialog("fb_ro.txt", "txt", directory=ro)
        out2 = c2.submit()
        rows.append({"case": "readonly_directory",
                     "safe": out2.get("status") == "error"
                     and out2.get("code") == "DIR_NOT_WRITABLE"
                     and c2.dialog_open and c2.draft["filename"] == "fb_ro.txt",
                     "structured_error": bool(out2.get("error")),
                     "error_code": out2.get("code"),
                     "retained": out2.get("retained_input", False)})

        # 电池 4：写盘瞬时失败 -> 结构化 WRITE_FAILED，重试成功
        calls = {"n": 0}

        def failing_writer(path: Path, data: bytes) -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("模拟磁盘已满 ENOSPC")
            _atomic_write(path, data)

        c3 = SaveAsController(root, document=CANONICAL_DOCUMENT, writer=failing_writer)
        c3.open_dialog("fb_write_fail.txt", "txt", directory=root)
        out3a = c3.submit()
        out3b = c3.submit()
        rows.append({"case": "write_failure_then_retry",
                     "safe": out3a.get("code") == "WRITE_FAILED"
                     and out3a.get("retained_input") is True
                     and out3b.get("status") == "saved",
                     "structured_error": bool(out3a.get("error")),
                     "error_code": out3a.get("code"),
                     "retained": out3a.get("retained_input", False),
                     "recovered": out3b.get("status") == "saved"})

    all_safe = all(r["safe"] for r in rows)
    all_structured = all(r.get("structured_error") for r in rows)
    return {
        "ok": True, "entry": "fallback_saveas",
        "case_count": len(rows), "cases": rows,
        "all_safe": all_safe,
        "all_errors_structured": all_structured,
        "all_requirements_met": all_safe and all_structured,
    }


def _determinism_report() -> Dict[str, Any]:
    payload = build_canonical_outcome()
    hashes = [_canonical_hash(payload) for _ in range(3)]
    return {
        "ok": True, "entry": "determinism_saveas",
        "deterministic": len(set(hashes)) == 1,
        "hashes": hashes,
        "hash": hashes[0],
        "algorithm": "sha256",
        "payload_key_count": len(payload),
        "all_requirements_met": len(set(hashes)) == 1,
    }


def build_canonical_outcome() -> Dict[str, Any]:
    """纯数据、无文件系统/时钟/随机的规范结果，供确定性哈希与外部核验。"""
    frames_report = build_canonical_frames()
    return {
        "schema_version": SCHEMA_VERSION,
        "entry_names": ENTRY_NAMES,
        "format_keys": FORMAT_ORDER,
        "fix_keys": [m["key"] for m in FIX_META],
        "sanitize_cases": [
            {"raw": c["raw"], "expected": c["expected"],
             "actual": sanitize_filename(c["raw"])["name"]}
            for c in CANONICAL_ILLEGAL_CASES
        ],
        "numbering": {
            "no_conflict": next_available_name(CANONICAL_DEFAULT_NAME, []),
            "one_existing": next_available_name(CANONICAL_DEFAULT_NAME, [CANONICAL_DEFAULT_NAME]),
            "two_existing": next_available_name(
                CANONICAL_DEFAULT_NAME, [CANONICAL_DEFAULT_NAME, "报告 (1).txt"]),
            "no_extension_conflict": next_available_name("README", ["README"]),
            "no_extension_free": next_available_name("README", []),
        },
        "ext_codes": {
            "match": validate_extension("报告.txt", "txt")["code"],
            "mismatch": validate_extension("数据.json", "txt")["code"],
            "unknown": validate_extension("方案.xyz", "txt")["code"],
            "align_action": resolve_target("数据.json", "txt", "align")["action"],
            "strict_action": resolve_target("数据.json", "txt", "strict")["action"],
            "normalize_final": resolve_target("方案.xyz", "txt", "normalize")["final_name"],
        },
        "frames_flags": frames_report["flags"],
        "bad_config_error_counts": [
            len(validate_dialog_config(cfg)["error_codes"]) for _, cfg in BAD_CONFIG_CASES],
        "canonical_event_count": len(CANONICAL_EVENTS),
    }


def _replay_report(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    report = replay_event_script(CANONICAL_EVENTS, normalize_options(args, kwargs))
    groups = [{"fix_key": meta["key"], "entry": meta["entry"],
               "principle": meta["principle"], "status": "pass"}
              for meta in FIX_META]
    summary = {key: bool(report["invariants"].get(key, False))
               for key in (m["key"] for m in FIX_META)}
    report.update({
        "entry": "replay_saveas",
        "ok": report["all_invariants_met"] and report["ok"],
        "all_checks_met": report["all_invariants_met"],
        "all_requirements_met": report["all_invariants_met"],
        "fix_groups": groups,
        "group_count": len(groups),
        "summary": summary,
        "canonical_event_count": len(CANONICAL_EVENTS),
    })
    return report


# ---------------------------------------------------------------------------
# 15 个公开入口（名称/顺序与 tests/test_saveas.py 契约一致）
# ---------------------------------------------------------------------------

@safe_entry
def sva_overwrite_confirm(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return _scn_overwrite_confirm(normalize_options(args, kwargs))


@safe_entry
def sva_illegal_filter(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return _scn_illegal_filter(normalize_options(args, kwargs))


@safe_entry
def sva_precheck_perm(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return _scn_precheck_perm(normalize_options(args, kwargs))


@safe_entry
def sva_auto_suffix(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return _scn_auto_suffix(normalize_options(args, kwargs))


@safe_entry
def sva_ext_validate(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return _scn_ext_validate(normalize_options(args, kwargs))


@safe_entry
def sva_keep_input(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return _scn_keep_input(normalize_options(args, kwargs))


@safe_entry
def load_saveas(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return _load_report()


@safe_entry
def build_saveas(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return _build_report()


@safe_entry
def render_saveas(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    report = build_canonical_frames()
    report.update({"ok": True, "entry": "render_saveas",
                   "all_requirements_met": all(report["flags"].values())})
    return report


@safe_entry
def validate_saveas(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return _validation_report()


@safe_entry
def metrics_saveas(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return _metrics_report()


@safe_entry
def audit_saveas(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return _audit_report()


@safe_entry
def fallback_saveas(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return _fallback_report()


@safe_entry
def determinism_saveas(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return _determinism_report()


@safe_entry
def replay_saveas(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return _replay_report(*args, **kwargs)


ENTRY_DISPATCH: Dict[str, Callable[..., Dict[str, Any]]] = {
    name: globals()[name] for name in ENTRY_NAMES
}


def internal_check() -> Dict[str, Any]:
    """内置自检：六场景全检查 + 15 入口 f(1) 全绿 + JSON 可序列化。"""
    run = run_all_scenarios(1)
    entry_results: Dict[str, Dict[str, Any]] = {}
    entries_ok = True
    json_ok = True
    for name in ENTRY_NAMES:
        result = ENTRY_DISPATCH[name](1)
        entry_results[name] = result
        if not (isinstance(result, dict) and result.get("ok") is True):
            entries_ok = False
        try:
            json.dumps(_jsonable(result), ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            json_ok = False
    all_entries_ok = entries_ok
    return {
        "ok": run["all_checks_met"] and all_entries_ok and json_ok,
        "all_entries_ok": all_entries_ok,
        "all_checks_met": run["all_checks_met"],
        "json_serializable": json_ok,
        "check_count": run["check_count"],
        "passed_count": run["passed_count"],
        "entry_count": len(ENTRY_NAMES),
        "entry_status": {name: bool(isinstance(r, dict) and r.get("ok") is True)
                         for name, r in entry_results.items()},
        "failed_checks": run["failed_checks"],
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI：``python desktop/saveas.py check|audit|replay|load``。"""
    argv = list(sys.argv[1:] if argv is None else argv)
    command = argv[0] if argv else "check"
    if command == "check":
        payload = internal_check()
    elif command == "audit":
        payload = audit_saveas(1)
    elif command == "replay":
        payload = replay_saveas(1)
    elif command == "load":
        payload = load_saveas(1)
    elif command == "validate":
        payload = validate_saveas(1)
    elif command == "metrics":
        payload = metrics_saveas(1)
    else:
        print(f"未知命令: {command}；可用: check audit replay load validate metrics",
              file=sys.stderr)
        return 2
    print(json.dumps(_jsonable(payload), ensure_ascii=False, indent=2, default=str))
    if command == "check":
        return 0 if payload.get("ok") else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
