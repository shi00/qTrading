"""C-1 成果卡核验条：状态文案与颜色（不把未知标成成功）。"""

from __future__ import annotations

import json

from ui.theme import AppColors
from ui.viewmodels.research_observer_view_model import SessionArtifactView, _result_verification_fields
from ui.views.research_observer_artifacts import artifact_verification_color, artifact_verification_text


def _artifact(**overrides: object) -> SessionArtifactView:
    base: dict[str, object] = {
        "artifact_id": "a-1",
        "artifact_version": 1,
        "artifact_kind": "report",
        "execution_id": "e-1",
        "round_id": "r-1",
        "summary": None,
        "body_text": None,
        "body_available": False,
        "published_at": None,
    }
    base.update(overrides)
    return SessionArtifactView(**base)  # type: ignore[arg-type]


def test_program_verified_strip_includes_warning_count() -> None:
    artifact = _artifact(verification_state="program_verified", data_warning_count=2)

    text = artifact_verification_text(artifact)

    assert text == "引用已程序核验 · 数据提醒 2 项"
    assert artifact_verification_color(artifact.verification_state) == AppColors.SUCCESS


def test_partial_verified_uses_warning_color() -> None:
    artifact = _artifact(verification_state="partial_verified")

    assert artifact_verification_text(artifact) == "引用部分核验"
    assert artifact_verification_color(artifact.verification_state) == AppColors.WARNING


def test_unverified_uses_hint_color_and_no_count_suffix() -> None:
    artifact = _artifact(verification_state="unverified", data_warning_count=0)

    text = artifact_verification_text(artifact)

    assert text == "引用未核验"
    assert artifact_verification_color(artifact.verification_state) == AppColors.TEXT_HINT


def test_missing_verification_state_renders_nothing() -> None:
    artifact = _artifact()

    assert artifact_verification_text(artifact) is None
    assert artifact_verification_color(None) == AppColors.TEXT_HINT


def test_projection_reads_nested_trust_payload() -> None:
    """权威载荷把核验元数据放在 trust 节点；读顶层会让徽章永远不显示。"""
    payload = json.dumps(
        {
            "trust": {
                "verification_state": "partial_verified",
                "data_warnings": ["citations[0]:excerpt_not_found"],
            }
        }
    )

    assert _result_verification_fields(payload) == ("partial_verified", 1)


def test_projection_ignores_unknown_or_non_object_payload() -> None:
    assert _result_verification_fields(None) == (None, 0)
    assert _result_verification_fields("not-json") == (None, 0)
    assert _result_verification_fields(json.dumps({"verification_state": "program_verified"})) == (None, 0)


def test_source_unavailable_state_is_rendered_not_hidden() -> None:
    artifact = _artifact(verification_state="source_unavailable")

    assert artifact_verification_text(artifact) == "来源不可用，未完成核验"
    assert artifact_verification_color(artifact.verification_state) == AppColors.TEXT_HINT
