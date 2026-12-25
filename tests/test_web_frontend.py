from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

JS_DIR = Path(__file__).resolve().parents[1] / "src/pmbot/web/static/js"

PAGE_THAT_HOLDS_FRAMES_LIKE_A_HIDDEN_TAB = """
const frames = new Map();
let asked = 0;
global.requestAnimationFrame = (fn) => (frames.set(++asked, fn), asked);
global.cancelAnimationFrame = (id) => frames.delete(id);
const runFrames = () => {
  const due = [...frames.values()];
  frames.clear();
  due.forEach((fn) => fn());
};
global.window = global;
global.matchMedia = () => ({ matches: false, addEventListener() {} });
global.getComputedStyle = () => ({ getPropertyValue: () => "" });
global.document = {
  createElement: () => ({ setAttribute() {}, classList: { remove() {} } }),
  addEventListener() {},
  querySelector: () => null,
  querySelectorAll: () => [],
};
"""

SCENARIO = """
const drawn = [];
for (const name of ["command", "orders"]) {
  PM.registerView(name, { render: () => drawn.push([name, PM.state.snapshot]) });
}
const snapshot = (n) => {
  PM.state.snapshot = n;
  PM.renderActiveTab();
};
const out = {};

for (let n = 1; n <= 500; n++) snapshot(n);
out.held = frames.size;
runFrames();
out.afterHiddenSpell = drawn.splice(0);

snapshot(501);
PM.switchTab("orders");
snapshot(502);
runFrames();
out.afterTabSwitch = drawn.splice(0);

snapshot(503);
runFrames();
snapshot(504);
runFrames();
out.whileVisible = drawn.splice(0);

snapshot(505);
frames.clear();
snapshot(506);
runFrames();
out.afterLostFrame = drawn.splice(0);

console.log(JSON.stringify(out));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_snapshots_missed_by_a_hidden_tab_are_drawn_once_with_the_newest_data():
    sources = [(JS_DIR / name).read_text(encoding="utf-8") for name in ("core.js", "main.js")]
    run = subprocess.run(["node", "-"], input="\n".join([PAGE_THAT_HOLDS_FRAMES_LIKE_A_HIDDEN_TAB, *sources, SCENARIO]), capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == {
        "held": 1,
        "afterHiddenSpell": [["command", 500]],
        "afterTabSwitch": [["orders", 502]],
        "whileVisible": [["orders", 503], ["orders", 504]],
        "afterLostFrame": [["orders", 506]],
    }
