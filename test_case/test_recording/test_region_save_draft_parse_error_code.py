# region_save_action 草稿解析错误的稳定码契约。
#
# 真机证据（第 32 轮，两个平台）：
#   region_save_action{draft:"not-json"} →
#     {"ok": false, "code": "recording_internal_error",
#      "error": "Expecting value: line 1 column 1 (char 0)"}
# 草稿 JSON 解析失败是调用方输入错误（system boundary），应映射为稳定
# 错误码（如 region_draft_invalid），与 region_save_action 的其他输入
# 错误（region_draft_missing）一致；当前它落进 error_result 的兜底分支，
# 把 Python 异常文本原样透出（D58，D29 家族）。
#
# 本测试断言「调用方输入错误不得以 recording_internal_error 泄露实现细节」。
from __future__ import annotations

import json

import pytest

from target import server as target_server

pytestmark = pytest.mark.unit


def _call_region_save(draft: str) -> dict:
    return json.loads(target_server.region_save_action(draft=draft))


def test_malformed_draft_json_does_not_leak_internal_error():
    result = _call_region_save("not-json")
    assert result["ok"] is False
    # 调用方输入错误必须是稳定码，不能是内部错误兜底
    assert result["code"] != "recording_internal_error"
    # 原始 Python 异常文本不得出现在对外错误里
    assert "Expecting value" not in result.get("error", "")


def test_non_object_draft_does_not_leak_internal_error():
    result = _call_region_save("[1, 2, 3]")
    assert result["ok"] is False
    assert result["code"] != "recording_internal_error"


def test_empty_object_draft_keeps_stable_draft_missing_code():
    # 对照组：稳定的输入错误码保持不变（不因修复 D58 而回归）
    result = _call_region_save("{}")
    assert result["ok"] is False
    assert result["code"] == "region_draft_missing"
