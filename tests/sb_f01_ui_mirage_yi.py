"""sb_f01_ui_mirage_yi.py —— 结晶分级页「假绿」失败测（先红后绿）。

任务口径择【甲】落地、不与乙的影子草案簿混用；本文件盯乙写法所警示的 UI 假绿：
缺拓印 / 缺批 / 批号不符被证闸拒绝时，结晶分级页必须：
  1. 请求体携带 rubbing_code 与 window_code（拓印 + 同窗凭证）；
  2. 告警框走 sb-alert-error（红）并透出闸口报文，绝不显示 sb-alert-ok 假绿；
  3. 正式证表只渲染服务端真实行，合格徽标只来自 qualified=1；
  4. 五个规定页面（卤度封存/结晶分级/蒸发采集/堆坨台账/盐田首页）均可达且带页标记。

其中第 2、3 条用 Node 加载【真实 frontend/assets/app.js】+ 最小 DOM/fetch 桩
驱动 pageCrystal 提交流程，不是重写一份前端逻辑。
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
HARNESS = Path(__file__).with_name("sb_f01_ui_harness.js")

FIVE_PAGES = [
    ("/index", 'data-sb-page="index"', "盐田晒卤结晶台"),
    ("/seal", 'data-sb-page="seal"', "卤度快照封存"),
    ("/crystal", 'data-sb-page="crystal"', "结晶出盐分级证"),
    ("/evaporate", 'data-sb-page="evaporate"', "蒸发池卤度采集"),
    ("/mounds", 'data-sb-page="mounds"', "堆坨入库"),
]


@pytest.mark.parametrize("path,marker,title", FIVE_PAGES)
def test_five_required_pages_served_with_markers(client, path, marker, title):
    c, _store = client
    resp = c.get(path)
    assert resp.status_code == 200
    assert marker in resp.text
    assert title in resp.text
    assert "/assets/app.js" in resp.text


def test_crystal_page_declares_rubbing_gate_controls(client):
    c, _store = client
    html = c.get("/crystal").text
    assert 'name="rubbing_code"' in html
    assert 'name="window_code"' in html
    assert 'id="sb-crystal-gate-status"' in html
    assert "骑缝" in html and "同窗" in html
    js = c.get("/assets/app.js").text
    assert "rubbing_code" in js
    assert "window_code" in js
    assert "sb-gate-verify" in js


def test_crystal_page_never_fakes_green_when_gate_rejects():
    proc = subprocess.run(
        ["node", str(HARNESS)],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        timeout=90,
    )
    assert proc.returncode == 0, (
        f"UI harness 退出码 {proc.returncode}\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    stdout = proc.stdout.strip()
    try:
        report = json.loads(stdout)
    except json.JSONDecodeError:
        last_line = [ln for ln in stdout.splitlines() if ln.strip().startswith("{")][-1]
        report = json.loads(last_line)
    failed = [
        (scenario["name"], check["name"], check.get("detail"))
        for scenario in report["scenarios"]
        for check in scenario["checks"]
        if not check["ok"]
    ]
    assert report["all_ok"] is True, json.dumps(failed, ensure_ascii=False, indent=2)


def test_seal_page_exposes_rubbing_gate_columns(client):
    """卤度封存页必须能看到拓印编号与闸核状态（第一层假绿的页面落点）。"""
    c, _store = client
    html = c.get("/seal").text
    assert "sb-gate-tbody" in html
    assert "拓印" in html and "骑缝" in html
    js = c.get("/assets/app.js").text
    assert "imprint_state" in js or "gate_state" in js
