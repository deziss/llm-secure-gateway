"""Regression test for the KPI count-up animation in static/js/dash-cache.js.

Bug: the requests KPI displayed "249.081" because countTo() interpolated
fractions between integer values and handed the raw float to
``Intl.NumberFormat().format``, whose default is three fraction digits — so
every tween frame was a decimal, and the last painted frame could land on one
too. Currency/compact tweens had the same class of bug (3 decimals where the
final value shows 2 / 1). countTo() now rounds integer-to-an-integer tweens
and clamps fractional tweens to the final value's digit count.
"""
import shutil
import subprocess
from pathlib import Path

import pytest

DASH_CACHE_JS = Path(__file__).resolve().parent.parent / "src" / "llm_gateway" / "static" / "js" / "dash-cache.js"

NODE_SCRIPT = """
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8');
const start = src.indexOf('  // Count-up on first paint');
const end = src.indexOf('  // Skeletons sized');
if (start < 0 || end < 0) { console.error('markers not found'); process.exit(2); }
global.window = { matchMedia: () => ({ matches: false }) };
function reducedMotion() { return false; }
function prefs() { return { animations: true }; }
let queue = [], tNow = 0;
global.performance = { now: () => tNow };
global.requestAnimationFrame = (cb) => queue.push(cb);
eval(src.slice(start, end));

function run(from, to, format) {
  tNow = 0; queue = [];
  const el = { dataset: { v: String(from) }, textContent: '' };
  countTo(el, to, format, { animate: true });
  const frames = [];
  let guard = 0;
  while (queue.length && guard++ < 300) {
    const cbs = queue; queue = []; tNow += 25;
    cbs.forEach((cb) => cb(tNow));
    frames.push(el.textContent);
  }
  return { frames, final: el.textContent };
}

let fail = 0;
const integer = new Intl.NumberFormat();
// Integer KPIs (requests): no tween frame may contain a decimal point.
for (const [from, to] of [[1, 249081], [249081, 110], [0, 334]]) {
  const { frames, final } = run(from, to, integer.format);
  const bad = frames.filter((f) => f.includes('.'));
  if (bad.length) { console.error(`[${from}->${to}] decimals: ${bad.slice(0, 3)}`); fail = 1; }
  if (final !== integer.format(to)) { console.error(`[${from}->${to}] final=${final}`); fail = 1; }
}
// Compact KPIs ("33.4K"): at most one decimal on every frame.
{
  const { frames, final } = run(33000, 33400, (v) => (v / 1000).toFixed(1) + 'K');
  if (final !== '33.4K' || frames.some((f) => !/^\\d+(\\.\\d)?K$/.test(f))) {
    console.error(`compact: final=${final} ${frames.slice(0, 4)}`); fail = 1;
  }
}
// Money KPIs: no 3-decimal flash on the way to the 2-decimal final value.
{
  const money = (v) => new Intl.NumberFormat('en-US',
    { style: 'currency', currency: 'USD', maximumFractionDigits: 2 }).format(v);
  const { frames, final } = run(45, 103, money);
  if (frames.some((f) => /\\.\\d{3}/.test(f)) || final !== '$103.00') {
    console.error(`money: ${frames.slice(0, 4)} final=${final}`); fail = 1;
  }
}
console.log(fail ? 'FAILED' : 'ok');
process.exit(fail);
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
def test_count_to_never_shows_decimals_for_integer_kpis(tmp_path):
    script = tmp_path / "check.js"
    script.write_text(NODE_SCRIPT)
    proc = subprocess.run(
        ["node", str(script), str(DASH_CACHE_JS)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"countTo animation frames wrong: {proc.stderr}"
    assert proc.stdout.strip() == "ok"
