"""pairwise-saveas-dialog 六修复的行为测试。

除仓库自带的 15 个契约用例（``tests/test_saveas.py``）外，这里直接驱动
``desktop.saveas`` 的纯函数与 ``SaveAsController``，在 ``tmp_path`` 里做真实
文件系统核验：覆盖二次确认、非法字符过滤、只读目录前置校验、重名自动编号、
扩展名格式校验与产物可解析、失败保留输入与恢复；并核验 9 个生命周期报告、
确定性与事件回放、CLI。

纯标准库，``python -m pytest -q`` 即可运行。
"""

from __future__ import annotations

import csv
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import desktop.saveas as mod

REPO_ROOT = Path(__file__).resolve().parents[1]
ENTRIES = mod.ENTRY_NAMES
SIX = mod.SIX_ENTRY_NAMES

GARBAGE = [None, 0, -1, 3.14, True, "garbage", "", object(),
           [1, 2, 3], ("a", "b"), {"x": object()}, {"filename": 123}]


# ---------------------------------------------------------------------------
# 0. 入口契约与脏输入韧性
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", ENTRIES)
def test_entry_1_returns_green_dict(name):
    result = getattr(mod, name)(1)
    assert isinstance(result, dict)
    assert result.get("ok") is True, result.get("error")


@pytest.mark.parametrize("name", ENTRIES)
@pytest.mark.parametrize("junk", GARBAGE)
def test_entries_tolerate_garbage_and_serialize(name, junk):
    result = getattr(mod, name)(junk)
    assert isinstance(result, dict)  # safe_entry 保证永不抛出
    json.dumps(mod._jsonable(result), ensure_ascii=False, default=str)


def test_run_all_scenarios_all_53_checks_met():
    report = mod.run_all_scenarios(1)
    assert report["scenario_count"] == 6
    assert report["check_count"] == 53
    assert report["passed_count"] == 53
    assert report["all_checks_met"] is True
    assert report["failed_checks"] == []


# ---------------------------------------------------------------------------
# 1. 覆盖按二次确认
# ---------------------------------------------------------------------------

def test_overwrite_requires_second_confirmation(tmp_path):
    target = tmp_path / mod.CANONICAL_DEFAULT_NAME
    target.write_bytes(mod.OLD_REPORT_BYTES)

    controller = mod.SaveAsController(tmp_path, document=mod.CANONICAL_DOCUMENT)
    controller.open_dialog(mod.CANONICAL_DEFAULT_NAME, "txt",
                           directory=tmp_path, prefill_unique=False)

    gate = controller.submit()
    assert gate["status"] == "confirm_overwrite"
    assert gate["confirm_required"] is True
    # 确认前旧文件一字节不动
    assert target.read_bytes() == mod.OLD_REPORT_BYTES

    cancelled = controller.confirm_overwrite(False)
    assert cancelled["status"] == "cancelled"
    assert target.read_bytes() == mod.OLD_REPORT_BYTES

    assert controller.submit()["status"] == "confirm_overwrite"
    done = controller.confirm_overwrite(True)
    expected = mod.encode_document("txt", mod.CANONICAL_DOCUMENT)["data"]
    assert done["status"] == "saved"
    assert done["overwritten"] is True
    assert done["confirmation_used"] is True
    assert target.read_bytes() == expected

    # 对照：旧实现零确认静默覆盖
    naive_dir = tmp_path / "legacy"
    naive_dir.mkdir()
    naive_target = naive_dir / mod.CANONICAL_DEFAULT_NAME
    naive_target.write_bytes(mod.OLD_REPORT_BYTES)
    legacy = mod.LegacySaveAsDialog(naive_dir,
                                    {"filename": mod.CANONICAL_DEFAULT_NAME,
                                     "format_id": "txt"})
    legacy.open()
    legacy.save_export(mod.CANONICAL_DOCUMENT)
    assert naive_target.read_bytes() == expected
    assert naive_target.read_bytes() != mod.OLD_REPORT_BYTES


# ---------------------------------------------------------------------------
# 2. 字符按非法过滤
# ---------------------------------------------------------------------------

def test_illegal_filename_filter_cases():
    for case in mod.CANONICAL_ILLEGAL_CASES:
        result = mod.sanitize_filename(case["raw"])
        assert result["name"] == case["expected"], (case["raw"], result["name"])
        assert not any(mod._is_illegal_char(ch) for ch in result["name"])


def test_illegal_filter_writes_safe_file_inside_directory(tmp_path):
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    controller = mod.SaveAsController(out_dir)
    controller.open_dialog(mod.CANONICAL_ILLEGAL_RAW, "txt", directory=out_dir)
    result = controller.submit()
    assert result["status"] == "saved"
    assert result["name"] == mod.CANONICAL_ILLEGAL_EXPECTED
    path = Path(result["path"])
    assert path.exists()
    assert path.resolve().is_relative_to(out_dir.resolve())
    # 没有被斜杠造出多余子目录
    assert all(p.is_file() for p in out_dir.iterdir())

    # 对照：旧实现直接拼原始斜杠名 -> FileNotFoundError（路径错误）
    naive_dir = tmp_path / "naive"
    naive_dir.mkdir()
    legacy = mod.LegacySaveAsDialog(naive_dir,
                                    {"filename": mod.CANONICAL_ILLEGAL_RAW,
                                     "format_id": "txt"})
    legacy.open()
    with pytest.raises(FileNotFoundError):
        legacy.save_export(mod.CANONICAL_DOCUMENT)


# ---------------------------------------------------------------------------
# 3. 权限按前置校验
# ---------------------------------------------------------------------------

@pytest.mark.skipif(os.geteuid() == 0, reason="root 绕过目录权限位")
def test_precheck_permission_blocks_readonly_before_close(tmp_path):
    ro_dir = tmp_path / "readonly"
    ro_dir.mkdir()
    os.chmod(ro_dir, 0o555)
    ok_dir = tmp_path / "writable"
    ok_dir.mkdir()
    try:
        info = mod.check_directory(ro_dir)
        assert info["writable"] is False
        assert info["reason"] == "permission_denied"
        assert mod.check_directory(tmp_path / "missing")["reason"] == "not_found"

        controller = mod.SaveAsController(tmp_path, document=mod.CANONICAL_DOCUMENT)
        state = controller.open_dialog("权限测试.txt", "txt", directory=ro_dir)
        assert state["can_submit"] is False
        assert any(e["code"] == "DIR_NOT_WRITABLE" for e in state["errors"])

        blocked = controller.submit()
        assert blocked["status"] == "error"
        assert blocked["code"] == "DIR_NOT_WRITABLE"
        assert blocked["error"]["recoverable"] is True
        # 对话框未关闭、输入保留、只读目录无文件
        assert controller.dialog_open is True
        assert controller.draft["filename"] == "权限测试.txt"
        assert controller.render_state()["filename_value"] == "权限测试.txt"
        assert not list(ro_dir.iterdir())

        controller.change_directory(ok_dir)
        recovered = controller.submit()
        assert recovered["status"] == "saved"
        saved = ok_dir / "权限测试.txt"
        assert saved.exists()
        assert saved.read_bytes() == mod.encode_document(
            "txt", mod.CANONICAL_DOCUMENT)["data"]
    finally:
        os.chmod(ro_dir, 0o755)


# ---------------------------------------------------------------------------
# 4. 重名按自动编号
# ---------------------------------------------------------------------------

def test_auto_numbering_rules_and_prefill(tmp_path):
    d = tmp_path / "numbering"
    d.mkdir()
    (d / "报告.txt").write_bytes(b"default\n")
    (d / "报告 (1).txt").write_bytes(b"one\n")

    assert mod.next_available_name("报告.txt", []) == ("报告.txt", 0)
    assert mod.next_available_name("报告.txt", ["报告.txt"]) == ("报告 (1).txt", 1)
    assert mod.next_available_name("报告.txt",
                                   ["报告.txt", "报告 (1).txt"]) == ("报告 (2).txt", 2)
    assert mod.next_available_name("README", ["README"]) == ("README (1)", 1)
    assert mod.next_available_path(d, "报告.txt").name == "报告 (2).txt"

    controller = mod.SaveAsController(d, document=mod.CANONICAL_DOCUMENT)
    state = controller.open_dialog("报告.txt", "txt", directory=d,
                                   prefill_unique=True)
    assert state["filename_value"] == "报告 (2).txt"
    assert state["auto_number"]["applied"] is True
    assert state["auto_number"]["index"] == 2

    saved = controller.submit()
    assert saved["status"] == "saved"
    assert saved["name"] == "报告 (2).txt"
    assert saved["auto_number_applied"] is True
    assert (d / "报告 (2).txt").read_bytes() == mod.encode_document(
        "txt", mod.CANONICAL_DOCUMENT)["data"]
    # 既有文件不被改动
    assert (d / "报告.txt").read_bytes() == b"default\n"
    assert (d / "报告 (1).txt").read_bytes() == b"one\n"


# ---------------------------------------------------------------------------
# 5. 扩展名按格式校验
# ---------------------------------------------------------------------------

def test_extension_validation_rules():
    assert mod.validate_extension("报告.txt", "txt")["code"] == "EXT_MATCH"
    mismatch = mod.validate_extension("数据.json", "txt")
    assert mismatch["code"] == "EXT_FORMAT_MISMATCH"
    assert mismatch["suggested_format"] == "json"
    assert mod.validate_extension("方案.xyz", "txt")["code"] == "UNSUPPORTED_EXTENSION"
    assert mod.resolve_target("数据.json", "txt", "strict")["action"] == "rejected"
    assert mod.resolve_target("方案.xyz", "txt", "normalize")["final_name"] == "方案.txt"
    aligned = mod.resolve_target("数据.json", "txt", "align")
    assert aligned["action"] == "extension_aligned"
    assert aligned["effective_format"] == "json"


def test_extension_align_writes_openable_artifacts(tmp_path):
    d = tmp_path / "ext"
    d.mkdir()
    controller = mod.SaveAsController(d, document=mod.CANONICAL_DOCUMENT,
                                      ext_policy="align")
    controller.open_dialog("数据.json", "txt", directory=d)
    out_json = controller.submit()
    assert out_json["status"] == "saved"
    assert out_json["format_id"] == "json"
    assert json.loads((d / "数据.json").read_text(encoding="utf-8")) == mod.CANONICAL_DOCUMENT

    controller.set_filename("表格.csv")
    out_csv = controller.submit()
    assert out_csv["format_id"] == "csv"
    rows = list(csv.reader(io.StringIO((d / "表格.csv").read_text(encoding="utf-8"))))
    assert rows == mod.CANONICAL_DOCUMENT["rows"]

    # strict：不一致拒绝、不写文件、保留输入
    strict_dir = tmp_path / "strict"
    strict_dir.mkdir()
    strict = mod.SaveAsController(strict_dir, ext_policy="strict")
    strict.open_dialog("数据.json", "txt", directory=strict_dir)
    blocked = strict.submit()
    assert blocked["code"] == "EXT_FORMAT_MISMATCH"
    assert strict.dialog_open is True
    assert strict.draft["filename"] == "数据.json"
    assert not list(strict_dir.iterdir())

    # 对照：txt 字节配 .json 扩展名 -> JSON 解析失败（文件打不开）
    naive_dir = tmp_path / "naive"
    naive_dir.mkdir()
    legacy = mod.LegacySaveAsDialog(naive_dir,
                                    {"filename": "旧方案.json", "format_id": "txt"})
    legacy.open()
    legacy.save_export(mod.CANONICAL_DOCUMENT)
    with pytest.raises(json.JSONDecodeError):
        json.loads((naive_dir / "旧方案.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 6. 失败按保留输入
# ---------------------------------------------------------------------------

@pytest.mark.skipif(os.geteuid() == 0, reason="root 绕过目录权限位")
def test_failure_keeps_input_and_recovers(tmp_path):
    ro_dir = tmp_path / "ro"
    ro_dir.mkdir()
    os.chmod(ro_dir, 0o555)
    ok_dir = tmp_path / "ok"
    ok_dir.mkdir()
    name = "重要报告（终稿）.txt"
    try:
        controller = mod.SaveAsController(tmp_path, document=mod.CANONICAL_DOCUMENT)
        controller.open_dialog(name, "txt", directory=ro_dir)
        failed = controller.submit()
        assert failed["code"] == "DIR_NOT_WRITABLE"
        assert controller.dialog_open is True
        assert controller.draft["filename"] == name

        controller.change_directory(ok_dir)
        recovered = controller.submit()
        assert recovered["status"] == "saved"
        assert (ok_dir / name).read_bytes() == mod.encode_document(
            "txt", mod.CANONICAL_DOCUMENT)["data"]

        # 写盘瞬时失败（磁盘满）：保留草稿，重试成功
        calls = {"n": 0}

        def flaky_writer(path: Path, data: bytes) -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("[Errno 28] No space left on device")
            mod._atomic_write(path, data)

        controller2 = mod.SaveAsController(tmp_path, writer=flaky_writer)
        controller2.open_dialog("磁盘失败草稿.txt", "txt", directory=tmp_path)
        write_failed = controller2.submit()
        assert write_failed["code"] == "WRITE_FAILED"
        assert write_failed["retained_input"] is True
        assert controller2.draft["filename"] == "磁盘失败草稿.txt"
        retried = controller2.submit()
        assert retried["status"] == "saved"
        assert (tmp_path / "磁盘失败草稿.txt").exists()

        # 对照：旧流程对话框关闭后才失败，草稿已清空
        legacy = mod.LegacySaveAsDialog(ro_dir,
                                        {"filename": "丢失的输入.txt", "format_id": "txt"})
        legacy.open()
        legacy.close()
        with pytest.raises(PermissionError):
            legacy.save_export(mod.CANONICAL_DOCUMENT)
        assert legacy.draft is None
    finally:
        os.chmod(ro_dir, 0o755)


# ---------------------------------------------------------------------------
# 7. 生命周期报告
# ---------------------------------------------------------------------------

def test_render_has_eight_frames_with_all_key_flags():
    report = mod.render_saveas(1)
    assert report["frame_count"] == 8
    assert all(report["flags"].values()), report["flags"]
    assert report["flags"]["auto_number_frame_prefills_next"] is True
    assert report["flags"]["illegal_frame_filters_colon_slash"] is True
    assert report["flags"]["perm_frame_blocks_readonly_before_close"] is True
    assert report["flags"]["ext_frame_flags_mismatch"] is True
    assert report["flags"]["overwrite_frame_requires_second_confirm"] is True
    assert report["flags"]["failure_frame_retains_input"] is True


def test_build_pipeline_timeline_and_components():
    report = mod.build_saveas(1)
    assert report["timeline_length"] == 8
    assert all(step["status"] == "ok" for step in report["timeline"])
    assert report["component_count"] == 8
    assert report["all_requirements_met"] is True
    assert len(report["artifact"]["sha256"]) == 64


def test_validate_config_suite():
    report = mod.validate_saveas(1)
    assert report["valid_config"] is True
    assert report["bad_config_case_count"] == 8
    assert report["bad_config_rejected"] is True
    assert report["runtime_fallback_all_ok"] is True
    assert all(row["error_codes"] for row in report["bad_config_cases"])


def test_metrics_zero_fixed_and_one_naive_per_defect():
    report = mod.metrics_saveas(1)
    assert report["all_requirements_met"] is True
    assert report["metrics"]["defect_counters_fixed"] == {
        key: 0 for key in mod.DEFECT_KEYS}
    assert report["naive"]["metrics"]["defect_counters"] == {
        key: 1 for key in mod.DEFECT_KEYS}


def test_audit_six_rows_double_evidence_and_hash():
    report = mod.audit_saveas(1)
    assert report["row_count"] == 6
    assert report["all_fixes_verified"] is True
    assert report["all_stages_ran"] is True
    assert report["missing_event_types"] == []
    assert len(report["audit_hash"]) == 64
    assert all(row["checks_passed"] == row["checks_total"]
               and row["has_fixed"] and row["has_naive"]
               for row in report["rows"])


def test_fallback_battery_all_safe_and_structured():
    report = mod.fallback_saveas(1)
    assert report["case_count"] == 4
    assert report["all_safe"] is True
    assert report["all_errors_structured"] is True


def test_determinism_stable_across_calls():
    first = mod.determinism_saveas(1)
    second = mod.determinism_saveas(1)
    assert first["deterministic"] is True
    assert len(set(first["hashes"])) == 1
    assert first["hashes"][0] == second["hashes"][0]


def test_replay_canonical_script_and_custom_script():
    report = mod.replay_saveas(1)
    assert report["event_count"] == len(mod.CANONICAL_EVENTS) == 32
    assert report["all_invariants_met"] is True
    assert all(report["summary"].values())
    assert len(report["fix_groups"]) == 6
    assert all(group["status"] == "pass" for group in report["fix_groups"])

    custom = mod.replay_event_script([
        {"type": "make_dir", "name": "d"},
        {"type": "open", "directory": "d", "filename": "自定义:名?.txt", "format": "txt"},
        {"type": "submit"},
    ], 1)
    assert custom["ok"] is True
    assert custom["event_count"] == 3
    last = custom["records"][-1]
    assert last["status"] == "saved"
    assert last["name"] == "自定义_名_.txt"
    assert not any(mod._is_illegal_char(ch) for ch in last["name"])


def test_cli_check_subprocess():
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "desktop" / "saveas.py"), "check"],
        cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr[-500:]
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["all_entries_ok"] is True
    assert payload["all_checks_met"] is True
