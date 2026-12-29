"""关键页面视觉回归基线（报告模式）。

基线于 flet 1.1.0 下生成，1.1.4 下比对差异 0.000000%；后续升级 Flet 时须在
目标版本下重跑本组用例确认差异，确需更新基线时先备份旧图再以
UPDATE_VISUAL_BASELINE=1 重新生成。
默认报告模式（超阈值只打印并输出 diff），设置 VISUAL_STRICT=1 才失败。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from PIL import Image, ImageChops

from tests.e2e.helpers.anchor_page import AnchorPage
from tests.e2e.pages import App
from ui.testing.e2e_ids import EIDS

pytestmark = [pytest.mark.e2e, pytest.mark.visual, pytest.mark.timeout_e2e_standard]

BASELINE_DIR = Path(__file__).parent / "baseline"
ARTIFACT_DIR = Path(os.environ.get("E2E_ARTIFACT_DIR", "e2e-artifacts")) / "visual"
MAX_DIFF_RATIO = 0.005


def _diff_ratio(baseline: Path, shot: Path) -> float:
    with Image.open(baseline) as ib, Image.open(shot) as ishot:
        a = ib.convert("RGB")
        b = ishot.convert("RGB")
        if a.size != b.size:
            return 1.0
        diff = ImageChops.difference(a, b).convert("L")
        total = a.size[0] * a.size[1]
        return sum(diff.histogram()[1:]) / total


async def _capture_or_compare(fp, name: str) -> None:
    BASELINE_DIR.mkdir(parents=True, exist_ok=True)
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    shot = ARTIFACT_DIR / f"{name}.png"
    await fp.page.screenshot(path=str(shot))

    baseline = BASELINE_DIR / f"{name}.png"
    if os.environ.get("UPDATE_VISUAL_BASELINE") == "1":
        baseline.write_bytes(shot.read_bytes())
        return
    if not baseline.exists():
        pytest.fail(f"缺少视觉基线 {baseline}；先在目标版本下以 UPDATE_VISUAL_BASELINE=1 生成")

    ratio = _diff_ratio(baseline, shot)
    if ratio <= MAX_DIFF_RATIO:
        return
    diff_path = ARTIFACT_DIR / f"{name}.diff.png"
    size_note = ""
    with Image.open(baseline) as ib, Image.open(shot) as ishot:
        a = ib.convert("RGB")
        b = ishot.convert("RGB")
        if a.size == b.size:
            ImageChops.difference(a, b).save(diff_path)
        else:
            size_note = "（尺寸不一致，未生成 diff 图）"
    message = f"[visual] {name} 差异 {ratio:.4%} > {MAX_DIFF_RATIO:.2%}{size_note}，diff={diff_path}"
    if os.environ.get("VISUAL_STRICT") == "1":
        pytest.fail(message)
    print(message)


async def _goto(fp, nav_key: str, eid) -> None:
    await App(fp).goto(nav_key)
    await AnchorPage(fp.page, fp).expect_visible(eid)
    await fp.page.wait_for_timeout(800)


async def test_visual_screener(e2e_page) -> None:
    await _goto(e2e_page, "nav_screener", EIDS.NAV.SCREENER)
    await _capture_or_compare(e2e_page, "screener")


async def test_visual_backtest(e2e_page) -> None:
    await _goto(e2e_page, "nav_backtest", EIDS.NAV.BACKTEST)
    await _capture_or_compare(e2e_page, "backtest")


async def test_visual_settings(e2e_page) -> None:
    await _goto(e2e_page, "nav_settings", EIDS.NAV.SETTINGS)
    await _capture_or_compare(e2e_page, "settings")
