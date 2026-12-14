#!/usr/bin/env python3
"""舊振南後端：訂單、物流、網站點擊、QR 掃描、回禮統計。
只用 Python 標準函式庫，不需安裝任何套件。  執行：python3 server.py --seed
"""
import os, sys, re, json, html, hmac, random, sqlite3, secrets, time, smtplib
import urllib.request, urllib.error
from email.message import EmailMessage
from email.utils import formataddr
from datetime import datetime, timedelta
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.environ.get("DB_PATH", os.path.join(BASE, "bakery.db"))
def _arg(name):
    a = sys.argv
    return a[a.index(name) + 1] if name in a and a.index(name) + 1 < len(a) else None
# 管理密碼優先順序：命令列 --token > 環境變數 ADMIN_TOKEN > 預設 change-me
TOKEN = (_arg("--token") or os.environ.get("ADMIN_TOKEN") or "change-me").strip()
TOKEN_SRC = "命令列 --token" if _arg("--token") else ("環境變數 ADMIN_TOKEN" if os.environ.get("ADMIN_TOKEN") else "預設值")
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8000"))
PRICES = {"綠豆椪": 45, "鳳梨酥": 40, "蛋黃酥": 50, "抹茶咖啡": 55, "養生龍眼": 55}  # 與前端一致，價格以後端為準
ORDER_ST = ["待付款", "已付款", "製作中", "已出貨", "已完成", "已取消"]
SHIP_ST = ["待出貨", "已取貨", "運送中", "配送中", "已送達", "異常"]
# 寄信設定（都用環境變數；沒設定時只會記錄信件內容，不會真的寄出）
SHOP = os.environ.get("SHOP_NAME", "舊振南餅舖")
MAIL_FROM = os.environ.get("MAIL_FROM", "")            # 寄件人 Email（Brevo 需先在後台驗證過）
BREVO_KEY = os.environ.get("BREVO_API_KEY", "")        # 方法一：Brevo（走 HTTPS，Render 免費方案也能用）
SMTP_HOST = os.environ.get("SMTP_HOST", "")            # 方法二：一般 SMTP（Render 免費方案會被擋）
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASS = os.environ.get("SMTP_PASS", "")
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")  # 網站網址，用在信裡的追蹤連結；不填會自動判斷
EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY, order_no TEXT UNIQUE, customer_name TEXT, phone TEXT, email TEXT,
 recipient_name TEXT, recipient_phone TEXT, address TEXT, box_size INTEGER, items TEXT, total INTEGER, status TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS shipments(id INTEGER PRIMARY KEY, order_id INTEGER UNIQUE REFERENCES orders(id), carrier TEXT DEFAULT '',
 tracking_no TEXT DEFAULT '', status TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS shipment_events(id INTEGER PRIMARY KEY, shipment_id INTEGER REFERENCES shipments(id), status TEXT, note TEXT, ts TEXT);
CREATE TABLE IF NOT EXISTS gifts(id INTEGER PRIMARY KEY, code TEXT UNIQUE, order_id INTEGER REFERENCES orders(id), sender_name TEXT,
 message TEXT, glyph TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, type TEXT, path TEXT, target TEXT, gift_code TEXT, session TEXT, ts TEXT);
CREATE TABLE IF NOT EXISTS replies(id INTEGER PRIMARY KEY, gift_code TEXT, name TEXT, message TEXT, return_gift INTEGER, ts TEXT);
CREATE TABLE IF NOT EXISTS mail_log(id INTEGER PRIMARY KEY, order_id INTEGER, to_email TEXT, subject TEXT, body TEXT, ok INTEGER, error TEXT, ts TEXT);
CREATE TABLE IF NOT EXISTS requests(id INTEGER PRIMARY KEY, type TEXT, data TEXT, public INTEGER DEFAULT 0, done INTEGER DEFAULT 0, ts TEXT);
CREATE TABLE IF NOT EXISTS wish_votes(wish_id INTEGER, session TEXT, UNIQUE(wish_id, session));
CREATE INDEX IF NOT EXISTS ix_ev ON events(type, ts);
CREATE INDEX IF NOT EXISTS ix_ev_gift ON events(gift_code);
"""

def now(): return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
def db():
    c = sqlite3.connect(DB); c.row_factory = sqlite3.Row; c.execute("PRAGMA foreign_keys=ON"); return c
def rows(c, sql, a=()): return [dict(r) for r in c.execute(sql, a).fetchall()]
def one(c, sql, a=()):
    r = c.execute(sql, a).fetchone(); return dict(r) if r else None
def init():
    c = db(); c.execute("PRAGMA journal_mode=WAL"); c.executescript(SCHEMA)
    if "confirmed_at" not in [r[1] for r in c.execute("PRAGMA table_info(orders)")]:  # 舊資料庫自動補欄位
        c.execute("ALTER TABLE orders ADD COLUMN confirmed_at TEXT")
    c.commit(); c.close()

# ---------- 業務邏輯 ----------
def clean(v, n): return str(v or "").strip()[:n]

def create_order(c, d, ts=None):
    ts = ts or now()
    items = d.get("items")
    if not isinstance(items, list) or len(items) not in (4, 6, 9): raise ValueError("禮盒必須是 4、6 或 9 格")
    if any(i not in PRICES for i in items): raise ValueError("含有未知的餅品")
    name, phone = clean(d.get("customer_name"), 30), clean(d.get("phone"), 20)
    if not name or not re.fullmatch(r"[0-9+\-\s]{8,20}", phone): raise ValueError("請填寫訂購人姓名與正確電話")
    total = sum(PRICES[i] for i in items)  # 金額一律由後端計算，不信任前端
    no = "HY" + ts[:10].replace("-", "") + "%04d" % random.randint(0, 9999)
    cur = c.execute("INSERT INTO orders(order_no,customer_name,phone,email,recipient_name,recipient_phone,address,box_size,items,total,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (no, name, phone, clean(d.get("email"), 80), clean(d.get("recipient_name"), 30) or name, clean(d.get("recipient_phone"), 20) or phone,
         clean(d.get("address"), 120), len(items), json.dumps(items, ensure_ascii=False), total, "待付款", ts))
    oid = cur.lastrowid
    c.execute("INSERT INTO shipments(order_id,status,updated_at) VALUES(?,?,?)", (oid, "待出貨", ts))
    code = None
    if clean(d.get("message"), 80) or clean(d.get("glyph"), 2):
        code = secrets.token_urlsafe(6).replace("-", "a").replace("_", "b")[:8]  # 隨機、不可猜測
        c.execute("INSERT INTO gifts(code,order_id,sender_name,message,glyph,created_at) VALUES(?,?,?,?,?,?)",
            (code, oid, clean(d.get("sender_name"), 12) or name, clean(d.get("message"), 80), clean(d.get("glyph"), 2) or "囍", ts))
    return no, code, total

def summary(c):
    s = {}
    o = one(c, "SELECT COUNT(*) n, COALESCE(SUM(CASE WHEN status!='已取消' THEN total END),0) r FROM orders")
    s["orders"], s["revenue"] = o["n"], o["r"]
    s["order_status"] = {r["status"]: r["n"] for r in rows(c, "SELECT status,COUNT(*) n FROM orders GROUP BY status")}
    s["ship_status"] = {r["status"]: r["n"] for r in rows(c, "SELECT status,COUNT(*) n FROM shipments GROUP BY status")}
    p = one(c, "SELECT COUNT(*) n, COUNT(DISTINCT session) u FROM events WHERE type='pageview'")
    s["pageviews"], s["visitors"] = p["n"], p["u"]
    s["clicks"] = one(c, "SELECT COUNT(*) n FROM events WHERE type='click'")["n"]
    s["top_clicks"] = rows(c, "SELECT target, COUNT(*) n FROM events WHERE type='click' AND target!='' GROUP BY target ORDER BY n DESC LIMIT 8")
    s["gifts"] = one(c, "SELECT COUNT(*) n FROM gifts")["n"]
    q = one(c, "SELECT COUNT(*) n, COUNT(DISTINCT gift_code) g FROM events WHERE type='qr_scan'")
    s["scans"], s["gifts_scanned"] = q["n"], q["g"]
    r = one(c, "SELECT COUNT(*) n, COALESCE(SUM(return_gift),0) rg FROM replies")
    s["replies"], s["return_gifts"] = r["n"], r["rg"]
    days = [(datetime.now() - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(13, -1, -1)]
    def per(sql): return {r["d"]: r["n"] for r in rows(c, sql)}
    pv = per("SELECT substr(ts,1,10) d,COUNT(*) n FROM events WHERE type='pageview' GROUP BY d")
    sc = per("SELECT substr(ts,1,10) d,COUNT(*) n FROM events WHERE type='qr_scan' GROUP BY d")
    od = per("SELECT substr(created_at,1,10) d,COUNT(*) n FROM orders GROUP BY d")
    rp = per("SELECT substr(ts,1,10) d,COUNT(*) n FROM replies GROUP BY d")
    s["daily"] = [{"d": d, "pageviews": pv.get(d, 0), "scans": sc.get(d, 0), "orders": od.get(d, 0), "replies": rp.get(d, 0)} for d in days]
    return s

GIFT_PAGE = """<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>一份來自 {{FROM}} 的祝福</title><style>
body{margin:0;background:#efe7d8;color:#2a1f17;font-family:"Noto Sans TC","PingFang TC","Microsoft JhengHei",sans-serif;line-height:1.8;display:grid;place-items:center;min-height:100vh;padding:20px}
main{max-width:420px;width:100%;background:#f8f2e6;border:1px solid #d8cbb5;padding:28px 22px;text-align:center}
.g{width:96px;height:96px;margin:0 auto 12px;border-radius:50%;background:radial-gradient(circle at 35% 30%,#f2dfb8,#cfa86f);display:grid;place-items:center;font:700 2.4rem serif;color:#c23a32}
h1{font:700 1.3rem serif;letter-spacing:.1em;margin:0 0 6px}p.m{white-space:pre-wrap;word-break:break-word}
label{display:block;text-align:left;margin-top:10px;font-weight:500}input[type=text],textarea{width:100%;font:inherit;padding:8px;border:1.5px solid #d8cbb5;background:#fff;color:#2a1f17;box-sizing:border-box}
button{margin-top:14px;font:inherit;font-weight:700;background:#2a1d14;color:#e9cf8a;border:0;padding:10px 24px;cursor:pointer}
.ck{display:flex;gap:8px;align-items:center;text-align:left;margin-top:10px}#ok{color:#1f5a45;font-weight:700}
</style></head><body><main><div class="g">{{GLYPH}}</div><h1>來自 {{FROM}} 的祝福</h1><p class="m">{{MSG}}</p>
<form id="f"><label for="n">您的大名</label><input type="text" id="n" maxlength="20" required>
<label for="t">想回覆的話</label><textarea id="t" rows="3" maxlength="100"></textarea>
<label class="ck"><input type="checkbox" id="r"> 我也想回送禮物給對方</label><button>送出回覆</button><p id="ok" role="status"></p></form></main>
<script>document.getElementById("f").onsubmit=function(e){e.preventDefault();fetch("/api/gifts/{{CODE}}/reply",{method:"POST",body:JSON.stringify({name:n.value,message:t.value,return_gift:r.checked})})
.then(function(x){document.getElementById("ok").textContent=x.ok?"已送出，謝謝您！":"送出失敗，請稍後再試"})}</script></body></html>"""

# ---------- 寄信 / 訂單查詢 ----------
_hits = {}
def rate_ok(ip, limit=20, window=600):
    t = time.time()
    if len(_hits) > 5000: _hits.clear()
    lst = [x for x in _hits.get(ip, []) if t - x < window]
    if len(lst) >= limit: _hits[ip] = lst; return False
    lst.append(t); _hits[ip] = lst; return True

def mail_configured(): return bool(MAIL_FROM and (BREVO_KEY or SMTP_HOST))

def send_mail(to, subject, body):
    if not mail_configured(): return False, "尚未設定寄信服務，信件內容已存到「信件紀錄」，但沒有真的寄出（設定方式請看 README）"
    try:
        if BREVO_KEY:
            payload = {"sender": {"name": SHOP, "email": MAIL_FROM}, "to": [{"email": to}], "subject": subject, "textContent": body}
            req = urllib.request.Request("https://api.brevo.com/v3/smtp/email", data=json.dumps(payload).encode("utf-8"),
                headers={"api-key": BREVO_KEY, "Content-Type": "application/json", "accept": "application/json"})
            urllib.request.urlopen(req, timeout=15).read(); return True, "ok"
        msg = EmailMessage(); msg["Subject"] = subject; msg["From"] = formataddr((SHOP, MAIL_FROM), charset="utf-8"); msg["To"] = to
        msg.set_content(body)
        s = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=15) if SMTP_PORT == 465 else smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15)
        with s:
            if SMTP_PORT != 465: s.starttls()
            if SMTP_USER: s.login(SMTP_USER, SMTP_PASS)
            s.send_message(msg)
        return True, "ok"
    except urllib.error.HTTPError as e: return False, "寄信失敗（HTTP %d）：%s" % (e.code, e.read().decode("utf-8", "ignore")[:150])
    except Exception as e: return False, "寄信失敗：%s" % (str(e)[:150] or type(e).__name__)

def confirm_mail(o, base):
    items = json.loads(o["items"])
    lines = "\n".join("  第 %d 格：%s" % (i + 1, n) for i, n in enumerate(items))
    text = ("%s 您好，\n\n感謝您的訂購！我們已確認收到您的訂單，並為您訂好了。\n\n訂單編號：%s\n禮盒規格：%d 入\n排列內容：\n%s\n合計：NT$ %d\n收件人：%s\n\n"
            "您可以隨時用訂單編號與訂購時留的電話，查詢出貨進度：\n%s/track?no=%s\n\n%s 敬上\n") % (
            o["customer_name"], o["order_no"], o["box_size"], lines, o["total"], o["recipient_name"], base, o["order_no"], SHOP)
    return "【%s】訂單 %s 已確認" % (SHOP, o["order_no"]), text

def order_status(c, no, phone):
    digits = re.sub(r"\D", "", phone)
    o = one(c, "SELECT * FROM orders WHERE order_no=?", (no.strip().upper(),))
    if not o or len(digits) < 8 or digits not in (re.sub(r"\D", "", o["phone"] or ""), re.sub(r"\D", "", o["recipient_phone"] or "")): return None
    sh = one(c, "SELECT * FROM shipments WHERE order_id=?", (o["id"],))
    ev = rows(c, "SELECT status,note,ts FROM shipment_events WHERE shipment_id=? ORDER BY id", (sh["id"],)) if sh else []
    tl = [{"ts": o["created_at"], "text": "訂單成立"}]
    if o.get("confirmed_at"): tl.append({"ts": o["confirmed_at"], "text": "訂單已確認，確認信已寄出"})
    tl += [{"ts": e["ts"], "text": e["status"] + ("：" + e["note"] if e["note"] else "")} for e in ev]
    tl.sort(key=lambda x: x["ts"])
    rn = o["recipient_name"] or ""
    return {"order_no": o["order_no"], "status": o["status"], "total": o["total"], "items": json.loads(o["items"]),
            "recipient": rn[:1] + "○" * (len(rn) - 1), "created_at": o["created_at"], "timeline": tl, "ship_steps": SHIP_ST[:5],
            "shipment": {"status": sh["status"], "carrier": sh["carrier"], "tracking_no": sh["tracking_no"], "updated_at": sh["updated_at"]} if sh else None}

TRACK_PAGE = """<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>訂單查詢</title><style>
body{margin:0;background:#efe7d8;color:#2a1f17;font-family:"Noto Sans TC","PingFang TC","Microsoft JhengHei",sans-serif;line-height:1.8;padding:20px}
main{max-width:560px;margin:0 auto;background:#f8f2e6;border:1px solid #d8cbb5;padding:24px 20px}
h1{font:700 1.4rem serif;letter-spacing:.1em;margin:0 0 10px}h2{font-size:1.15rem;margin:18px 0 4px}h3{font-size:1rem;margin:16px 0 4px}
label{display:block;margin-top:10px;font-weight:500}input{width:100%;font:inherit;padding:8px;border:1.5px solid #d8cbb5;background:#fff;color:#2a1f17;box-sizing:border-box}
button{margin-top:14px;font:inherit;font-weight:700;background:#2a1d14;color:#e9cf8a;border:0;padding:10px 24px;cursor:pointer}
button:focus-visible,input:focus-visible{outline:3px solid #c9a24f;outline-offset:2px}
.steps{list-style:none;display:flex;padding:0;margin:10px 0;gap:4px}.steps li{flex:1;text-align:center;font-size:.8rem;padding:6px 2px;background:#e4d8c2;color:#6b5a4a}.steps li.on{background:#1f5a45;color:#fff;font-weight:700}
.bx{display:grid;gap:4px}.bc{background:#fff;border:1px solid #d8cbb5;padding:3px 8px;font-size:.9rem}
.tl{padding-left:1.2em}.warn{color:#a82f28;font-weight:700}#res{margin-top:6px}
</style></head><body><main><h1>訂單查詢</h1><p>請輸入訂單編號與訂購（或收件）時留的電話。</p>
<form id="f"><label for="no">訂單編號</label><input id="no" maxlength="30" required autocomplete="off"><label for="ph">電話</label><input id="ph" maxlength="20" inputmode="tel" required><button>查詢</button></form>
<div id="res" role="status" aria-live="polite"></div></main>
<script>
var $=function(i){return document.getElementById(i)},COL={"綠豆椪":"#a4bf78","鳳梨酥":"#e0a93a","蛋黃酥":"#c9822e","抹茶咖啡":"#4f7f58","養生龍眼":"#8a5a35"};
function el(t,c,x){var e=document.createElement(t);if(c)e.className=c;if(x!=null)e.textContent=x;return e}
var q=new URLSearchParams(location.search);if(q.get("no"))$("no").value=q.get("no");
$("f").onsubmit=function(e){e.preventDefault();$("res").textContent="查詢中…";
fetch("/api/order-status",{method:"POST",body:JSON.stringify({order_no:$("no").value,phone:$("ph").value})})
.then(function(r){return r.json().then(function(j){return {ok:r.ok,j:j}})})
.then(function(x){if(!x.ok){$("res").textContent=x.j.error||"查詢失敗";return}show(x.j)})
.catch(function(){$("res").textContent="目前無法連線，請稍後再試"})};
function show(d){var r=$("res");r.textContent="";r.appendChild(el("h2","","訂單 "+d.order_no));
r.appendChild(el("p","","訂單狀態：「"+d.status+"」　金額 NT$ "+d.total+"　收件人 "+d.recipient));
var sh=d.shipment;if(sh){var idx=d.ship_steps.indexOf(sh.status),ol=el("ol","steps");
d.ship_steps.forEach(function(s,i){ol.appendChild(el("li",i<=idx?"on":"",s))});r.appendChild(ol);
if(sh.status==="異常")r.appendChild(el("p","warn","物流狀態異常，請與我們聯絡。"));
if(sh.carrier||sh.tracking_no)r.appendChild(el("p","","物流商："+(sh.carrier||"—")+"　單號："+(sh.tracking_no||"—")))}
r.appendChild(el("h3","","禮盒排列"));var g=el("div","bx");g.style.gridTemplateColumns="repeat("+(d.items.length===4?2:3)+",1fr)";
d.items.forEach(function(n,i){var c=el("div","bc",(i+1)+". "+n);c.style.borderLeft="6px solid "+(COL[n]||"#999");g.appendChild(c)});r.appendChild(g);
r.appendChild(el("h3","","處理紀錄"));var ul=el("ul","tl");d.timeline.forEach(function(t){ul.appendChild(el("li","",t.ts.slice(0,16)+"　"+t.text))});r.appendChild(ul)}
</script></body></html>"""

# ---------- 心願工坊 ----------
FIELDS = {"wish": ("name", "base", "flavor", "diet"), "event": ("occasion", "text", "item", "cell", "date", "name", "phone", "note", "secret")}
def create_request(c, d):
    t = d.get("type")
    if t not in FIELDS: raise ValueError("type 不正確")
    x = {k: clean(d.get(k), 200 if k == "note" else 30) for k in FIELDS[t]}
    if not x["name"]: raise ValueError("請填寫名稱")
    if t == "wish" and not x["flavor"]: raise ValueError("請填寫口味")
    if t == "event":
        if not re.fullmatch(r"[0-9+\-\s]{8,20}", x["phone"]): raise ValueError("請填寫正確電話")
        if x["date"] < (datetime.now() + timedelta(days=13)).strftime("%Y-%m-%d"): raise ValueError("日期需至少 14 天後")
    c.execute("INSERT INTO requests(type,data,ts) VALUES(?,?,?)", (t, json.dumps(x, ensure_ascii=False), now()))

def public_wishes(c):
    out = []
    for r in rows(c, "SELECT r.id,r.data,(SELECT COUNT(*) FROM wish_votes v WHERE v.wish_id=r.id) votes FROM requests r WHERE type='wish' AND public=1 ORDER BY votes DESC, id DESC LIMIT 20"):
        d = json.loads(r["data"]); out.append({"id": r["id"], "votes": r["votes"], "name": d["name"], "base": d["base"], "flavor": d["flavor"]})
    return out

# ---------- HTTP ----------
class H(BaseHTTPRequestHandler):
    server_version = "Heyue/1.0"
    def log_message(self, *a): pass
    def out(self, code, data, ctype="application/json; charset=utf-8", cors=False):
        if code == 204: data = b""
        elif isinstance(data, (dict, list)): data = json.dumps(data, ensure_ascii=False).encode()
        elif isinstance(data, str): data = data.encode()
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff"); self.send_header("Cache-Control", "no-store")
        if cors:
            self.send_header("Access-Control-Allow-Origin", "*"); self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.end_headers(); self.wfile.write(data)
    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 65536: raise ValueError("內容過大")
        d = json.loads(self.rfile.read(n).decode("utf-8") or "{}") if n else {}
        if not isinstance(d, dict): raise ValueError("格式錯誤")
        return d
    def base_url(self):
        return PUBLIC_URL or ("%s://%s" % (self.headers.get("X-Forwarded-Proto", "http").split(",")[0].strip(), self.headers.get("Host", "localhost")))
    def is_admin(self):
        return hmac.compare_digest(self.headers.get("X-Admin-Token", "").strip().encode("utf-8"), TOKEN.encode("utf-8"))
    def file(self, name, ctype, cors=False):
        p = os.path.join(BASE, name)
        if not os.path.exists(p): return self.out(404, {"error": "not found"})
        self.out(200, open(p, "rb").read(), ctype, cors)

    def route(self, m):
        p, q = urlparse(self.path).path, parse_qs(urlparse(self.path).query)
        try:
            if m == "OPTIONS": return self.out(204, b"", cors=True)
            if m == "GET":
                if p in ("/", "/index.html"): return self.file("index.html", "text/html; charset=utf-8")
                if p == "/admin": return self.file("admin.html", "text/html; charset=utf-8")
                if p == "/track": return self.out(200, TRACK_PAGE, "text/html; charset=utf-8")
                if p == "/tracker.js": return self.file("tracker.js", "application/javascript; charset=utf-8", True)
                g = re.fullmatch(r"/g/([A-Za-z0-9]{6,16})", p)
                if g: return self.gift_page(g.group(1))
            if m == "GET" and p == "/api/wishes":
                c = db()
                try: return self.out(200, public_wishes(c), cors=True)
                finally: c.close()
            v = re.fullmatch(r"/api/wishes/(\d+)/vote", p)
            if m == "POST" and (v or p == "/api/requests"):
                ip = self.headers.get("X-Forwarded-For", "").split(",")[-1].strip() or self.client_address[0]
                if not rate_ok("wish:" + ip, 30 if v else 8): return self.out(429, {"error": "送出次數過多，請稍後再試"}, cors=True)
                d = self.body(); c = db()
                try:
                    with c:
                        if not v: create_request(c, d)
                        elif one(c, "SELECT 1 x FROM requests WHERE id=? AND public=1", (v.group(1),)):
                            c.execute("INSERT OR IGNORE INTO wish_votes VALUES(?,?)", (v.group(1), clean(d.get("session"), 40)))
                finally: c.close()
                return self.out(201, {"ok": True}, cors=True)
            if p.startswith("/api/admin/"):
                if not self.is_admin(): return self.out(401, {"error": "unauthorized"})
                return self.admin(m, p, q)
            if m == "POST":
                if p == "/api/track":
                    d = self.body(); t = d.get("type")
                    if t not in ("pageview", "click"): raise ValueError("type 不正確")
                    c = db()
                    with c: c.execute("INSERT INTO events(type,path,target,session,ts) VALUES(?,?,?,?,?)", (t, clean(d.get("path"), 120), clean(d.get("target"), 40), clean(d.get("session"), 40), now()))
                    c.close(); return self.out(204, b"", cors=True)
                if p == "/api/order-status":
                    ip = self.headers.get("X-Forwarded-For", "").split(",")[-1].strip() or self.client_address[0]
                    if not rate_ok(ip): return self.out(429, {"error": "查詢次數過多，請 10 分鐘後再試"}, cors=True)
                    d = self.body(); c = db()
                    try: r = order_status(c, clean(d.get("order_no"), 30), clean(d.get("phone"), 20))
                    finally: c.close()
                    if not r: return self.out(404, {"error": "查無此訂單，請確認訂單編號與電話是否正確"}, cors=True)
                    return self.out(200, r, cors=True)
                if p == "/api/orders":
                    c = db()
                    with c: no, code, total = create_order(c, self.body())
                    c.close()
                    return self.out(201, {"order_no": no, "total": total, "gift_url": ("/g/" + code) if code else None}, cors=True)
                r = re.fullmatch(r"/api/gifts/([A-Za-z0-9]{6,16})/reply", p)
                if r:
                    d = self.body(); c = db()
                    if not one(c, "SELECT 1 x FROM gifts WHERE code=?", (r.group(1),)): c.close(); return self.out(404, {"error": "not found"})
                    if not clean(d.get("name"), 20): c.close(); raise ValueError("請填寫姓名")
                    with c: c.execute("INSERT INTO replies(gift_code,name,message,return_gift,ts) VALUES(?,?,?,?,?)", (r.group(1), clean(d.get("name"), 20), clean(d.get("message"), 100), 1 if d.get("return_gift") else 0, now()))
                    c.close(); return self.out(201, {"ok": True}, cors=True)
            self.out(404, {"error": "not found"})
        except (ValueError, json.JSONDecodeError) as e: self.out(400, {"error": str(e)}, cors=True)
        except Exception as e:
            print("ERROR", repr(e)); self.out(500, {"error": "server error"})

    def gift_page(self, code):
        c = db(); g = one(c, "SELECT * FROM gifts WHERE code=?", (code,))
        if not g: c.close(); return self.out(404, "<p>找不到這份祝福</p>", "text/html; charset=utf-8")
        with c: c.execute("INSERT INTO events(type,path,gift_code,session,ts) VALUES('qr_scan',?,?,?,?)", ("/g/" + code, code, "", now()))
        c.close()
        page = GIFT_PAGE
        for k, v in (("FROM", g["sender_name"]), ("MSG", g["message"]), ("GLYPH", g["glyph"]), ("CODE", code)): page = page.replace("{{%s}}" % k, html.escape(v or ""))
        self.out(200, page, "text/html; charset=utf-8")

    def admin(self, m, p, q):
        c = db()
        try:
            rq = re.fullmatch(r"/api/admin/requests/(\d+)", p)
            if m == "PATCH" and rq:
                d = self.body()
                with c: c.execute("UPDATE requests SET public=CASE WHEN type='wish' THEN ? ELSE 0 END, done=? WHERE id=?", (int(bool(d.get("public"))), int(bool(d.get("done"))), rq.group(1)))
                return self.out(200, {"ok": True})
            if m == "GET":
                if p == "/api/admin/requests": return self.out(200, rows(c, "SELECT * FROM requests ORDER BY id DESC LIMIT 200"))
                if p == "/api/admin/summary": return self.out(200, summary(c))
                if p == "/api/admin/orders":
                    st = q.get("status", [""])[0]
                    r = rows(c, "SELECT o.*, s.id ship_id, s.status ship_status FROM orders o LEFT JOIN shipments s ON s.order_id=o.id" + (" WHERE o.status=?" if st else "") + " ORDER BY o.id DESC LIMIT 200", (st,) if st else ())
                    for x in r: x["items"] = json.loads(x["items"])
                    return self.out(200, {"rows": r, "statuses": ORDER_ST})
                if p == "/api/admin/shipments":
                    return self.out(200, {"rows": rows(c, "SELECT s.*, o.order_no, o.recipient_name, o.recipient_phone, o.address FROM shipments s JOIN orders o ON o.id=s.order_id ORDER BY s.updated_at DESC LIMIT 200"), "statuses": SHIP_ST})
                if p == "/api/admin/gifts":
                    return self.out(200, rows(c, "SELECT g.code,g.sender_name,g.message,g.created_at,o.order_no,(SELECT COUNT(*) FROM events e WHERE e.type='qr_scan' AND e.gift_code=g.code) scans,(SELECT COUNT(*) FROM replies r WHERE r.gift_code=g.code) replies FROM gifts g JOIN orders o ON o.id=g.order_id ORDER BY g.id DESC LIMIT 200"))
                if p == "/api/admin/mails":
                    return self.out(200, rows(c, "SELECT * FROM mail_log ORDER BY id DESC LIMIT 100"))
                if p == "/api/admin/replies":
                    return self.out(200, rows(c, "SELECT * FROM replies ORDER BY id DESC LIMIT 200"))
            if m == "PATCH":
                d = self.body(); mo = re.fullmatch(r"/api/admin/orders/(\d+)", p); ms = re.fullmatch(r"/api/admin/shipments/(\d+)", p)
                if mo:
                    if d.get("status") not in ORDER_ST: raise ValueError("狀態不正確")
                    with c: c.execute("UPDATE orders SET status=? WHERE id=?", (d["status"], mo.group(1)))
                    return self.out(200, {"ok": True})
                if ms:
                    s = one(c, "SELECT * FROM shipments WHERE id=?", (ms.group(1),))
                    if not s: return self.out(404, {"error": "not found"})
                    st = d.get("status", s["status"])
                    if st not in SHIP_ST: raise ValueError("狀態不正確")
                    with c:
                        c.execute("UPDATE shipments SET status=?,carrier=?,tracking_no=?,updated_at=? WHERE id=?", (st, clean(d.get("carrier", s["carrier"]), 30), clean(d.get("tracking_no", s["tracking_no"]), 40), now(), s["id"]))
                        if st != s["status"]:
                            c.execute("INSERT INTO shipment_events(shipment_id,status,note,ts) VALUES(?,?,?,?)", (s["id"], st, clean(d.get("note"), 80), now()))
                            nxt = {"已取貨": "已出貨", "運送中": "已出貨", "已送達": "已完成"}.get(st)  # 物流進度同步到訂單狀態
                            if nxt: c.execute("UPDATE orders SET status=? WHERE id=? AND status!='已取消'", (nxt, s["order_id"]))
                    return self.out(200, {"ok": True})
            if m == "POST":
                mc = re.fullmatch(r"/api/admin/orders/(\d+)/confirm", p)
                if mc:
                    d = self.body(); o = one(c, "SELECT * FROM orders WHERE id=?", (mc.group(1),))
                    if not o: return self.out(404, {"error": "not found"})
                    em = clean(d.get("email"), 80) or (o["email"] or "")
                    if not EMAIL_RE.fullmatch(em): raise ValueError("Email 格式不正確")
                    if em != o["email"]:
                        with c: c.execute("UPDATE orders SET email=? WHERE id=?", (em, o["id"]))
                    subject, text = confirm_mail(o, self.base_url())
                    ok, msg = send_mail(em, subject, text)
                    with c:
                        c.execute("INSERT INTO mail_log(order_id,to_email,subject,body,ok,error,ts) VALUES(?,?,?,?,?,?,?)", (o["id"], em, subject, text, 1 if ok else 0, "" if ok else msg, now()))
                        if ok: c.execute("UPDATE orders SET confirmed_at=? WHERE id=?", (now(), o["id"]))
                    return self.out(200, {"ok": True, "sent": ok, "message": ("確認信已寄給 " + em) if ok else msg})
            self.out(404, {"error": "not found"})
        finally: c.close()
    def do_GET(self): self.route("GET")
    def do_POST(self): self.route("POST")
    def do_PATCH(self): self.route("PATCH")
    def do_OPTIONS(self): self.route("OPTIONS")

# ---------- 範例資料 ----------
def seed():
    c = db()
    if one(c, "SELECT COUNT(*) n FROM orders")["n"]: print("已有資料，略過範例資料"); return
    random.seed(7); N = "王小明 陳雅婷 林志豪 黃怡君 張家豪 李佩珊 吳宗翰 劉子晴 蔡明哲 楊淑芬".split()
    A = ["台北市信義區松仁路100號", "新北市板橋區文化路一段50號", "台中市西屯區文心路三段200號", "高雄市前鎮區中山二路30號", "桃園市中壢區中正路88號"]
    MSG = ["中秋快樂，平安喜樂！", "謝謝您一直以來的照顧。", "新婚快樂，百年好合。", "祝福您闔家團圓。"]
    T = ["自選禮盒", "加入購物車", "專屬心意", "門市限定", "MENU", "隨機填滿", "線上購物"]
    t0 = datetime.now()
    for i in range(40):
        ts = t0 - timedelta(days=random.randint(0, 13), hours=random.randint(0, 20), minutes=random.randint(0, 59)); age = (t0 - ts).days
        a = random.choice(A); n = random.choice(N)
        with c:
            no, code, _ = create_order(c, {"customer_name": n, "phone": "09%08d" % random.randint(0, 99999999), "recipient_name": random.choice(N), "address": a,
                "items": [random.choice(list(PRICES)) for _ in range(random.choice([4, 6, 6, 9]))], "message": random.choice(MSG) if random.random() < .75 else "", "glyph": random.choice("囍福壽慶")}, ts.strftime("%Y-%m-%d %H:%M:%S"))
            stage = 5 if random.random() < .05 else min(4, age // 2 + random.randint(0, 2))
            os_, ss = [("待付款", "待出貨"), ("已付款", "待出貨"), ("製作中", "待出貨"), ("已出貨", random.choice(["已取貨", "運送中", "配送中"])), ("已完成", "已送達"), ("已取消", "待出貨")][stage]
            c.execute("UPDATE orders SET status=? WHERE order_no=?", (os_, no))
            c.execute("UPDATE shipments SET status=?,carrier=?,tracking_no=? WHERE order_id=(SELECT id FROM orders WHERE order_no=?)", (ss, random.choice(["黑貓宅急便", "新竹物流"]) if stage >= 3 else "", "%010d" % random.randint(0, 10**10 - 1) if stage >= 3 else "", no))
            if code and stage >= 3:
                for _ in range(random.randint(0, 4)):
                    st = (ts + timedelta(days=random.randint(1, 3), hours=random.randint(0, 23))).strftime("%Y-%m-%d %H:%M:%S")
                    if st <= now(): c.execute("INSERT INTO events(type,path,gift_code,ts) VALUES('qr_scan',?,?,?)", ("/g/" + code, code, st))
                if random.random() < .4: c.execute("INSERT INTO replies(gift_code,name,message,return_gift,ts) VALUES(?,?,?,?,?)", (code, random.choice(N), "謝謝，收到了！", 1 if random.random() < .4 else 0, now()))
    for d in range(14):
        for _ in range(random.randint(25, 70)):
            ts = (t0 - timedelta(days=d, hours=random.randint(0, 23), minutes=random.randint(0, 59))).strftime("%Y-%m-%d %H:%M:%S"); s = "s%d" % random.randint(1, 400)
            c.execute("INSERT INTO events(type,path,session,ts) VALUES('pageview','/',?,?)", (s, ts))
            if random.random() < .6: c.execute("INSERT INTO events(type,path,target,session,ts) VALUES('click','/',?,?,?)", (random.choice(T), s, ts))
    c.commit(); c.close(); print("已建立範例資料")

if __name__ == "__main__":
    init()
    if "--seed" in sys.argv: seed()
    if TOKEN == "change-me": print("注意：目前使用預設管理密碼 change-me，正式使用前請改掉（python server.py --token 您的密碼）")
    else: print("管理密碼已設定（來源：%s，共 %d 個字元）" % (TOKEN_SRC, len(TOKEN)))
    try: srv = ThreadingHTTPServer((HOST, PORT), H)
    except OSError:
        print("無法啟動：%d 號埠已被使用。請先關掉其他黑色視窗（舊的後端還在跑），再重試。" % PORT); sys.exit(1)
    print("後台：http://%s:%d/admin" % (HOST, PORT))
    srv.serve_forever()
