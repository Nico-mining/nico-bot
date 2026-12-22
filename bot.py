import os, threading
from flask import Flask
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.ext import Application, CommandHandler, ContextTypes

TOKEN = os.environ.get("BOT_TOKEN")
WEBAPP_URL = os.environ.get("WEBAPP_URL", "https://samr1bot.onrender.com/app")
app_flask = Flask(__name__)

HTML = """
<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
*{box-sizing:border-box;font-family:Arial}body{margin:0;background:#050010;color:#fff;padding:10px;padding-bottom:100px}
.top{background:linear-gradient(90deg,#0a0033,#1a004d);border:1px solid #7b2fff;border-radius:20px;padding:12px;display:flex;justify-content:space-between;align-items:center}
.pill{background:#0a1a4d;border:1px solid #00d4ff;padding:8px 12px;border-radius:12px;font-weight:bold;color:#00e5ff}
.bal{background:linear-gradient(90deg,#0a0033,#2a0066);border:1px solid #7b2fff;border-radius:20px;padding:14px;display:flex;justify-content:space-between;align-items:center;margin:12px 0}
.bal b{font-size:28px;color:#fff}.bal span{color:#00e5ff}
.wd{background:#000;border:1px solid #fff;padding:8px 12px;border-radius:12px;font-weight:bold}
.gem{width:250px;height:250px;border-radius:50%;margin:10px auto;background:radial-gradient(circle,#7b2fff,#00d4ff);padding:6px;box-shadow:0 0 40px #7b2fff;position:relative}
.gemIn{width:100%;height:100%;border-radius:50%;background:#050010;display:flex;flex-direction:column;align-items:center;justify-content:center;cursor:pointer}
.gemIn b{font-size:70px;color:#c77dff}
.stats{display:flex;justify-content:space-between;font-size:13px;color:#aaa;margin:5px 0}
.prog{background:#1a1a2e;border-radius:12px;padding:12px;margin:12px 0}
.bar{height:14px;background:#222;border-radius:10px;overflow:hidden;margin:8px 0}.fill{height:100%;width:68%;background:linear-gradient(90deg,#00d4ff,#a100ff);border-radius:10px}
.tap{width:100%;padding:18px;border:none;border-radius:16px;background:linear-gradient(90deg,#00aaff,#a100ff);color:#fff;font-size:22px;font-weight:bold;box-shadow:0 0 25px #7b2fff}
.mini{display:flex;gap:8px;margin:12px 0}.mini div{flex:1;background:#0d0d2a;border:1px solid #222;border-radius:12px;padding:10px;text-align:center;font-size:12px;color:#aaa}.mini b{font-size:16px;color:#fff;display:block}
.up{background:#0d0d2a;border:1px solid #222;border-radius:15px;padding:12px;margin:8px 0;display:flex;justify-content:space-between;align-items:center}
.up button{background:#001a33;color:#00e5ff;border:1px solid #00e5ff;padding:8px 12px;border-radius:10px;font-weight:bold}
.bottom{position:fixed;bottom:10px;left:10px;right:10px;background:#0d0d2a;border:1px solid #222;border-radius:25px;display:flex;justify-content:space-around;padding:10px}
.bottom div{text-align:center;font-size:12px;color:#888;cursor:pointer}.on{color:#00e5ff!important}
.center{width:65px;height:65px;background:linear-gradient(#00aaff,#a100ff);border-radius:50%;display:flex;align-items:center;justify-content:center;font-size:28px;margin-top:-35px;border:3px solid #050010}
.page{display:none}.page.show{display:block}
.task{background:#0d0d2a;padding:13px;border-radius:12px;margin:8px 0;display:flex;justify-content:space-between}
.task button{background:#FFD700;border:none;padding:8px 14px;border-radius:10px;font-weight:bold;color:#000}
.gold{color:#FFD700!important}
</style></head><body>

<div id="home" class="page show">
<div class="top"><div><small style="color:#00e5ff">WELCOME BACK</small><br><b>Miner_<span id="uname">786</span> 👑 <span style="background:#00aaff;padding:2px 8px;border-radius:10px;font-size:12px">LVL <span id="lvl">7</span></span></b></div><div class="pill">⚡ x2 BOOST<br><small>02:14:37</small></div></div>

<div class="bal"><div>💎 <small style="color:#aaa">TOTAL BALANCE</small><br><b id="bal">12,847.62</b> <span>NEX</span><br><small>≈ $128.47 <span style="color:#00ff88">▲ +12.4%</span></small></div><div class="wd" onclick="show('wallet')">↑ Withdraw</div></div>

<div class="stats"><span>HASHRATE<br><b style="color:#fff">2.40 MH/s</b></span><span>MINED<br><b style="color:#fff">+0.00082/s ▲</b></span></div>

<div class="gem" onclick="tapMine()"><div class="gemIn"><small style="color:#aaa">TAP TO MINE</small><b>N 💎</b><small style="color:#00e5ff">+2.50 NEX</small></div></div>

<div class="stats"><span>GPU RIG<br><b style="color:#fff">#07 ONLINE</b></span><span>TEMP<br><b style="color:#fff">67°C</b></span></div>

<div class="prog"><div style="display:flex;justify-content:space-between"><span>NEXT REWARD</span><b style="color:#00e5ff">68%</b></div><div class="bar"><div class="fill" id="fill"></div></div><div style="display:flex;justify-content:space-between;color:#aaa"><span id="next">0.75 / 1.00 NEX</span><span>Ends in 04:12</span></div></div>

<button class="tap" onclick="tapMine()">⛏️ TAP TO MINE<br><small style="font-size:13px">Earn +0.00082 NEX per tap</small></button>

<div class="mini"><div><b>0.82</b>PER TAP</div><div><b>24h</b>SESSION</div><div><b id="refs">12</b>REFERRALS</div><div><b>#1,284</b>RANK</div></div>

<div style="display:flex;justify-content:space-between"><b>UPGRADES</b><span style="color:#00e5ff">See All ></span></div>
<div class="up"><span>⛏️ <b>Mining Speed</b><br><small style="color:#aaa">Level 7</small></span><b style="color:#00e5ff">2.40 MH/s</b><button onclick="buy(500)">+ UPGRADE</button></div>
<div class="up"><span>🔋 <b>Storage</b><br><small style="color:#aaa">Level 4</small></span><b style="color:#00e5ff">1.00 NEX</b><button onclick="buy(300)">+ UPGRADE</button></div>
<div class="up"><span>🚀 <b>Auto Miner</b><br><small style="color:#aaa">Level 3</small></span><b style="color:#00e5ff">0.15 MH/s</b><button style="color:#00ff88;border-color:#00ff88">ACTIVE ●</button></div>
</div>

<div id="tasks" class="page"><h2>🎁 Tasks</h2>
<div class="task"><span>⛏️ Tap 10 times - 100 NEX</span><button onclick="claim(100,this)">Claim</button></div>
<div class="task"><span>👥 Invite 3 friends - 500 NEX</span><button onclick="claim(500,this)">Claim</button></div>
<div class="task"><span>🎡 Spin - 50 NEX</span><button onclick="spin()">Spin</button></div>
</div>
<div id="wallet" class="page"><h2>👛 Wallet</h2><p>Balance: <b id="bal2">12,847.62</b> NEX</p><p>≈ $ <span id="usd">128.47</span></p><button class="tap" onclick="alert('Min withdraw 1000 NEX - Send wallet to bot')">💸 Withdraw</button></div>
<div id="friends" class="page"><h2>👥 Friends</h2><p>Each friend = 200 NEX</p><button class="tap" onclick="copyLink()">📋 Copy Invite Link</button><p id="link"></p></div>

<div class="bottom">
<div class="on" onclick="show('home')">🏠<br>Home</div>
<div onclick="show('tasks')">📋<br>Tasks</div>
<div class="center" onclick="tapMine()">⛏️</div>
<div onclick="show('wallet')">👛<br>Wallet</div>
<div onclick="show('friends')">👥<br>Friends</div>
</div>

<script>
let bal=12847.62; let next=0.75; let taps=0;
function upd(){document.getElementById('bal').innerText=bal.toLocaleString('en-US',{minimumFractionDigits:2});document.getElementById('bal2').innerText=bal.toLocaleString('en-US',{minimumFractionDigits:2});document.getElementById('usd').innerText=(bal*0.01).toFixed(2);document.getElementById('next').innerText=next.toFixed(2)+' / 1.00 NEX';document.getElementById('fill').style.width=Math.min(next*100,100)+'%';}
function tapMine(){bal+=0.82; next+=0.01; taps++; if(next>=1){next=0;bal+=10;alert('🎉 Reward Collected +10 NEX!');} upd();}
function claim(a,btn){bal+=a;upd();btn.innerText='Done ✅';btn.disabled=true;}
function spin(){
