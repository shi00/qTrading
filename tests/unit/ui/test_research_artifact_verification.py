"""C-1 成果卡核验条：状态文案与颜色（不把未知标成成功）。"""

from __future__ import annotations

from ui.theme import AppColors
from ui.viewmodels.research_observer_view_model import SessionArtifactView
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
