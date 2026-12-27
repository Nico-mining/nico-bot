#!/usr/bin/env python3
"""Behaviour test for the TADS preload fix. Usage: python3 test_tads_preload_fix.py [index.html]"""
import pathlib
import subprocess
import sys
import tempfile

path = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "index.html")
html = path.read_text(encoding="utf-8")

for required in ("preloadTadsAd();", "placement: 14638", 'source: "tads"',
                 "+0.05 NIC", "controller.showAd()"):
    assert required in html, f"missing {required}"
for forbidden in ("gigapub", "showgiga"):
    assert forbidden not in html.lower(), f"other network present: {forbidden}"

start = html.index("  var tadsRewarded = false;")
end = html.index("\n  preloadTadsAd();\n", start) + len("\n  preloadTadsAd();\n")
handler = html[start:end]

harness = """
var state = {adsWatching:false, adsWatched:0, adsTotal:0, extraSpins:0, adsUntilNextSpin:5};
var API_BASE = "https://example.invalid";
var toasts = [], apiCalls = [], initCalls = 0, showCalls = 0, clickHandler = null;
var elements = {};
function $(id){
  if(!elements[id]) elements[id] = {disabled:false, textContent:"",
    addEventListener:function(ev, fn){ if(ev === "click") clickHandler = fn; }};
  return elements[id];
}
function toast(m){ toasts.push(m); }
function loadAdminStats(){}
function renderExtraSpins(){} function tickWheel(){} function renderAds(){}
function addBalance(){}
function apiPost(url, body, cb){ apiCalls.push([url, body]); cb({spin_awarded:false}); }
var pendingReward = null;
global.window = { tads: { ads: { init: function(opts){
  initCalls++;
  pendingReward = opts.onShowReward;
  return Promise.resolve({ showAd: function(){ showCalls++; pendingReward(); } });
}}}};
""" + handler + """
(async function(){
  const assert = require("assert");
  assert.strictEqual(initCalls, 1, "init must run on load (preload), before any click");
  assert.strictEqual(showCalls, 0, "ad must not show before click");
  await new Promise(r => setTimeout(r, 10));
  clickHandler.call(elements.btnWatchTadsAd);
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(showCalls, 1, "click shows the preloaded ad");
  assert.strictEqual(apiCalls.length, 1, "reward posted once");
  assert.strictEqual(apiCalls[0][0], "/api/ad");
  assert.strictEqual(apiCalls[0][1].source, "tads");
  assert.strictEqual(initCalls, 2, "next ad preloaded after reward");
  assert.strictEqual(elements.btnWatchTadsAd.disabled, false, "button re-enabled");
  console.log("tads preload behaviour OK");
})().catch(e => { console.error(e); process.exit(1); });
"""

with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
    f.write(harness)
    name = f.name
run = subprocess.run(["node", name], capture_output=True, text=True)
print(run.stdout, end="")
if run.returncode != 0:
    print(run.stderr, file=sys.stderr)
    raise SystemExit("FAILED: behaviour test")
print("done: test_tads_preload_fix passed")
