"""Domain + Web Hosting Telegram bot (English only).
Python-telegram-bot + Upstash Redis + ZapUPI (UPI gateway) + ResellerClub API (domain & hosting automation).
RC_USERID / RC_APIKEY khali ho to DEMO (mock) mode chalta hai: koi asli domain/hosting nahi banta, bas flow test hota hai.
"""
import os
import re
import json
import time
import hashlib
import asyncio
import secrets
import logging
import threading
import html as H
import urllib.request
import urllib.error
import io
import ssl
import zipfile
import ftplib
import urllib.parse

from flask import Flask, request
from upstash_redis import Redis
from telegram import (
    Update, InlineKeyboardButton as Btn, InlineKeyboardMarkup as Markup,
    ReplyKeyboardMarkup, KeyboardButton,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, MessageHandler, ContextTypes, filters,
)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("host-bot")

# ======================= CONFIG =======================
BOT_TOKEN = os.environ["9220401456:AAEGWq58gVKcr0hJJlGHqIdUgf3EMhMJ6XA"]
ADMIN_IDS = {int(x) for x in os.environ.get("6649307216", "").replace(" ", "").split(",") if x}
STORE_NAME = os.environ.get("STORE_NAME", "My Hosting Store")
SUPPORT_USERNAME = os.environ.get("SUPPORT_USERNAME", "").lstrip("@")
CUR = os.environ.get("CURRENCY", "₹")

ZAPUPI_KEY = os.environ.get("ZAPUPI_KEY", "").strip()
ZAP_ON = bool(ZAPUPI_KEY)
ZAP_BASE = "https://pay.zapupi.com/api"
BASE_URL = os.environ.get("BASE_URL", "").rstrip("/")
ORDER_EXPIRE_SEC = int(os.environ.get("ORDER_EXPIRE_MIN", "10")) * 60

# ResellerClub
RC_USERID = os.environ.get("RC_USERID", "").strip()
RC_APIKEY = os.environ.get("RC_APIKEY", "").strip()
RC_TEST = os.environ.get("RC_TEST", "0") == "1"                      # 1 = test.httpapi.com (demo account)
RC_BASE = "https://test.httpapi.com/api" if RC_TEST else "https://httpapi.com/api"
MOCK = not (RC_USERID and RC_APIKEY)
DEFAULT_NS = [x.strip() for x in os.environ.get("DEFAULT_NS", "").split(",") if x.strip()]
# Hosting add endpoint (ResellerClub docs se apne product ke hisaab se verify karo)
HOSTING_PATH = os.environ.get("HOSTING_PATH", "singledomainhosting/linux/in/add.json")

# WHM/cPanel (auto hosting + auto website deploy). Khali = RC hosting + manual deploy
WHM_HOST = os.environ.get("WHM_HOST", "").strip()
WHM_USER = os.environ.get("WHM_USER", "root").strip()
WHM_TOKEN = os.environ.get("WHM_TOKEN", "").strip()
WHM_INSECURE = os.environ.get("WHM_INSECURE", "0") == "1"
WHM_ON = bool(WHM_HOST and WHM_TOKEN)
FTP_HOST = os.environ.get("FTP_HOST", "").strip() or WHM_HOST
# Netlify (WHM ke bina full-automatic static hosting: ZIP deploy + custom domain + DNS)
NETLIFY_TOKEN = os.environ.get("NETLIFY_TOKEN", "").strip()
NETLIFY_ON = bool(NETLIFY_TOKEN) and not WHM_ON
NETLIFY_IP = os.environ.get("NETLIFY_IP", "75.2.60.5")      # Netlify apex load balancer IP

DEFAULT_TLDS = {"com": 899, "in": 699, "site": 249, "online": 299, "shop": 399, "dev": 1199}
HOST_MONTHS = [1, 3, 12]
DAILY_BONUS = int(os.environ.get("DAILY_BONUS", "2"))      # roz ka free bonus (coins)
REF_BONUS = int(os.environ.get("REF_BONUS", "10"))         # referrer ko, jab referred user pehla payment kare
BOT_USERNAME = ""

LOOP = None
BOT = None

redis = Redis(url=os.environ["UPSTASH_REDIS_REST_URL"], token=os.environ["UPSTASH_REDIS_REST_TOKEN"])

# Redis keys: users, banned (sets) | uinfo:<id> | bal:<id> | prof:<id> (json) | rccust:<id> rcctc:<id>
# order:<id> (json) seq:order | orders (list) | user:<id>:orders (list) | zap:<zapid> | gw_pending (set) | lock:<oid>
# cfg:tlds (json {tld: price}) | cfg:plans (json {key: {...}})

# ======================= HELPERS =======================
def esc(s) -> str:
    return H.escape(str(s or ""))


def money(n) -> str:
    return f"{CUR}{int(n)}"


def is_admin(uid) -> bool:
    return uid in ADMIN_IDS


def is_banned(uid) -> bool:
    return bool(redis.sismember("banned", str(uid)))


def jget(key):
    raw = redis.get(key)
    if raw is None:
        return None
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except Exception:
        return None


def jset(key, obj):
    redis.set(key, json.dumps(obj, ensure_ascii=False))


def iget(key) -> int:
    v = redis.get(key)
    try:
        return int(float(str(v))) if v is not None else 0
    except ValueError:
        return 0


def bal(uid) -> int:
    return iget(f"bal:{uid}")


def get_tlds() -> dict:
    t = jget("cfg:tlds")
    if not t:
        t = dict(DEFAULT_TLDS)
        jset("cfg:tlds", t)
    return t


def get_plans() -> dict:
    return jget("cfg:plans") or {}


# ======================= RESELLERCLUB =======================
class RCError(Exception):
    pass


def rc_request(method: str, path: str, params: list):
    q = [("auth-userid", RC_USERID), ("api-key", RC_APIKEY)] + list(params)
    data = urllib.parse.urlencode(q)
    headers = {"User-Agent": "Mozilla/5.0"}
    if method == "GET":
        req = urllib.request.Request(f"{RC_BASE}/{path}?{data}", headers=headers)
    else:
        req = urllib.request.Request(f"{RC_BASE}/{path}", data=data.encode(), method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=45) as r:
            body = r.read().decode()
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="ignore")
    except Exception as e:
        raise RCError(f"network: {e}")
    try:
        j = json.loads(body)
    except Exception:
        raise RCError(body[:200] or "empty response")
    if isinstance(j, dict) and (str(j.get("status", "")).lower() == "error" or "error" in j and not j.get("status")):
        raise RCError(str(j.get("message") or j.get("error") or j)[:250])
    return j


def valid_label(s: str) -> bool:
    return bool(re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?", s))


def valid_domain(d: str) -> bool:
    return bool(re.fullmatch(r"([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}", d))


def rc_available(base: str, tlds: list) -> dict:
    """{'name.com': True/False}"""
    if MOCK:
        return {f"{base}.{t}": int(hashlib.md5(f"{base}.{t}".encode()).hexdigest(), 16) % 3 != 0 for t in tlds}
    j = rc_request("GET", "domains/available.json", [("domain-name", base)] + [("tlds", t) for t in tlds])
    out = {}
    for t in tlds:
        info = j.get(f"{base}.{t}") or {}
        out[f"{base}.{t}"] = str(info.get("status", "")).lower() == "available"
    return out


def ensure_customer(uid: int, prof: dict):
    cid = redis.get(f"rccust:{uid}")
    if cid:
        return str(cid)
    if MOCK:
        cid = f"MOCK{uid}"
    else:
        pw = "Aa1@" + secrets.token_hex(4)
        params = [("username", prof["email"]), ("passwd", pw), ("name", prof["name"]), ("company", prof["name"]),
                  ("address-line-1", prof["address"]), ("city", prof["city"]), ("state", prof["state"]),
                  ("country", "IN"), ("zipcode", prof["zip"]), ("phone-cc", "91"), ("phone", prof["phone"]),
                  ("lang-pref", "en")]
        try:
            j = rc_request("POST", "customers/signup.json", params)
            cid = str(j)
        except RCError as e:
            if "already" not in str(e).lower():
                raise
            j = rc_request("GET", "customers/details.json", [("username", prof["email"])])
            cid = str(j.get("customerid"))
    if not MOCK:
        redis.set(f"rccust:{uid}", cid)
    return cid


def ensure_contact(uid: int, cid: str, prof: dict):
    ctc = redis.get(f"rcctc:{uid}")
    if ctc:
        return str(ctc)
    if MOCK:
        ctc = f"MOCKC{uid}"
    else:
        params = [("name", prof["name"]), ("company", prof["name"]), ("email", prof["email"]),
                  ("address-line-1", prof["address"]), ("city", prof["city"]), ("state", prof["state"]),
                  ("country", "IN"), ("zipcode", prof["zip"]), ("phone-cc", "91"), ("phone", prof["phone"]),
                  ("customer-id", cid), ("type", "Contact")]
        ctc = str(rc_request("POST", "contacts/add.json", params))
    if not MOCK:
        redis.set(f"rcctc:{uid}", ctc)
    return ctc


def fulfil_domain(o: dict) -> dict:
    uid, d = o["uid"], o["domain"]
    prof = jget(f"prof:{uid}")
    if not prof:
        raise RCError("customer profile missing")
    base, tld = d.split(".", 1)
    if not rc_available(base, [tld]).get(d):
        raise RCError("domain is no longer available")
    cid = ensure_customer(uid, prof)
    ctc = ensure_contact(uid, cid, prof)
    if MOCK:
        return {"rc_ref": f"MOCK-D{o['id']}"}
    if not DEFAULT_NS:
        raise RCError("DEFAULT_NS is not configured")
    params = [("domain-name", d), ("years", o["years"]), ("customer-id", cid), ("reg-contact-id", ctc),
              ("admin-contact-id", ctc), ("tech-contact-id", ctc), ("billing-contact-id", ctc),
              ("invoice-option", "NoInvoice"), ("auto-renew", "false")]
    params += [("ns", n) for n in DEFAULT_NS]
    j = rc_request("POST", "domains/register.json", params)
    st = str(j.get("actionstatus") or j.get("status") or "").lower() if isinstance(j, dict) else ""
    if st not in ("success", "inprocess", ""):
        raise RCError(f"registration status: {st}")
    return {"rc_ref": str(j.get("entityid") or j.get("eaqid") or "")}


def fulfil_hosting(o: dict) -> dict:
    uid = o["uid"]
    prof = jget(f"prof:{uid}")
    plan = get_plans().get(o["plan"])
    if not prof or not plan:
        raise RCError("profile or plan missing")
    if WHM_ON:
        return whm_create(o["domain"], plan["rc_id"], prof.get("email", ""))
    if NETLIFY_ON:
        return {"host": "netlify"}
    cid = ensure_customer(uid, prof)
    if MOCK:
        return {"rc_ref": f"MOCK-H{o['id']}", **whm_create(o["domain"], "", "")}
    params = [("domain-name", o["domain"]), ("customer-id", cid), ("months", o["months"]),
              ("plan-id", plan["rc_id"]), ("invoice-option", "NoInvoice")]
    j = rc_request("POST", HOSTING_PATH, params)
    return {"rc_ref": str(j.get("entityid") or j.get("orderid") or "")}


def whm_create(domain: str, plan: str, email: str) -> dict:
    """WHM par hosting account banao. Returns cPanel username/password."""
    if MOCK or not WHM_ON:
        return {"cp_user": "mockuser", "cp_pass": "mock-pass"} if MOCK else {}
    ctx = ssl._create_unverified_context() if WHM_INSECURE else None
    last = ""
    for _ in range(3):
        user = re.sub(r"[^a-z0-9]", "", domain.split(".")[0])[:8] or "site"
        if not user[0].isalpha():
            user = "s" + user[:7]
        user += secrets.token_hex(1)
        pw = "Aa1@" + secrets.token_urlsafe(9)
        q = urllib.parse.urlencode({"api.version": "1", "username": user, "domain": domain, "plan": plan,
                                    "password": pw, "contactemail": email})
        req = urllib.request.Request(f"https://{WHM_HOST}:2087/json-api/createacct?{q}",
                                     headers={"Authorization": f"whm {WHM_USER}:{WHM_TOKEN}"})
        try:
            with urllib.request.urlopen(req, timeout=120, context=ctx) as r:
                j = json.loads(r.read().decode())
        except Exception as e:
            raise RCError(f"WHM network: {e}")
        md = j.get("metadata", {})
        if md.get("result") == 1:
            return {"cp_user": user, "cp_pass": pw}
        last = str(md.get("reason") or j)[:200]
        if "already" not in last.lower() and "exists" not in last.lower():
            break
    raise RCError("WHM: " + last)


def nl_request(method: str, path: str, body=None, ctype="application/json"):
    data = None
    if body is not None:
        data = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode()
    req = urllib.request.Request(f"https://api.netlify.com/api/v1{path}", data=data, method=method,
                                 headers={"Authorization": f"Bearer {NETLIFY_TOKEN}", "Content-Type": ctype,
                                          "User-Agent": "host-bot"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            raw = r.read().decode()
    except urllib.error.HTTPError as e:
        raise RCError(f"Netlify {e.code}: {e.read().decode(errors='ignore')[:200]}")
    except Exception as e:
        raise RCError(f"Netlify network: {e}")
    try:
        return json.loads(raw) if raw else {}
    except Exception:
        return {}


def rc_dns_setup(domain: str, order_ref: str, cname_target: str):
    """RC DNS me A (@) aur CNAME (www) records Netlify par point karo."""
    try:
        rc_request("POST", "dns/activate.json", [("order-id", order_ref)])
    except RCError as e:
        log.info("dns activate: %s", e)            # pehle se active ho sakta hai
    rc_request("POST", "dns/manage/add-ipv4-record.json",
               [("domain-name", domain), ("value", NETLIFY_IP), ("host", "@"), ("ttl", "3600")])
    try:
        rc_request("POST", "dns/manage/add-cname-record.json",
                   [("domain-name", domain), ("value", cname_target), ("host", "www"), ("ttl", "3600")])
    except RCError:
        rc_request("POST", "dns/manage/add-cname-record.json",
                   [("domain-name", domain), ("value", cname_target + "."), ("host", "www"), ("ttl", "3600")])


def netlify_deploy(o: dict, data: bytes, fname: str) -> int:
    """Site banao (pehli baar), ZIP deploy karo, domain + DNS jodo. o me nl_* fields set hote hain."""
    files = extract_site(data, fname)
    if "index.html" not in files:
        raise ValueError("No index.html found in your files")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for k, v in files.items():
            z.writestr(k, v)
    zdata = buf.getvalue()
    if MOCK:
        o.update(nl_url="https://demo-site.netlify.app")
        return len(files)
    dom = o["domain"]
    if not o.get("nl_site_id"):
        label = re.sub(r"[^a-z0-9]", "", dom.split(".")[0])[:30] or "site"
        site = None
        for _ in range(3):
            try:
                site = nl_request("POST", "/sites", {"name": f"{label}-{secrets.token_hex(3)}", "custom_domain": dom})
                break
            except RCError as e:
                if "422" not in str(e):
                    raise
        if not site:
            raise RCError("Netlify: could not create site")
        o.update(nl_site_id=site["id"], nl_name=site.get("name", ""), nl_url=site.get("ssl_url") or site.get("url", ""))
        try:
            nl_request("PATCH", f"/sites/{site['id']}", {"domain_aliases": [f"www.{dom}"]})
        except RCError as e:
            log.warning("alias failed: %s", e)
    dep = nl_request("POST", f"/sites/{o['nl_site_id']}/deploys", zdata, "application/zip")
    for _ in range(20):                                   # ready hone tak wait
        st = str(dep.get("state", "")).lower()
        if st == "ready":
            break
        if st == "error":
            raise RCError("Netlify deploy error: " + str(dep.get("error_message", ""))[:150])
        time.sleep(2)
        dep = nl_request("GET", f"/deploys/{dep['id']}")
    if not o.get("dns_done"):
        try:
            rc_dns_setup(dom, o.get("rc_ref", ""), f"{o['nl_name']}.netlify.app")
            o["dns_done"] = True
        except Exception as e:
            o["dns_note"] = str(e)[:200]
            log.error("dns setup failed order %s: %s", o["id"], e)
        try:
            nl_request("POST", f"/sites/{o['nl_site_id']}/ssl")
        except RCError as e:
            log.info("ssl provision later: %s", e)
    return len(files)


def extract_site(data: bytes, fname: str) -> dict:
    """User ki file (.html ya .zip) -> {path: bytes}. Zip-slip aur bade zip se bachav."""
    fname = fname.lower()
    if fname.endswith((".html", ".htm")):
        return {"index.html": bytes(data)}
    if not fname.endswith(".zip"):
        raise ValueError("Please send a .zip or .html file")
    zf = zipfile.ZipFile(io.BytesIO(bytes(data)))
    infos = [i for i in zf.infolist() if not i.is_dir()]
    if len(infos) > 2000 or sum(i.file_size for i in infos) > 150 * 1024 * 1024:
        raise ValueError("ZIP is too large")
    out = {}
    for i in infos:
        parts = [x for x in i.filename.replace("\\", "/").split("/") if x]
        if not parts or ".." in parts or parts[0] == "__MACOSX":
            continue
        out["/".join(parts)] = zf.read(i)
    if not out:
        raise ValueError("ZIP is empty")
    if len({k.split("/")[0] for k in out}) == 1 and all("/" in k for k in out):   # sab kuch ek folder ke andar
        out = {k.split("/", 1)[1]: v for k, v in out.items()}
    if "index.html" not in out and "index.php" not in out:
        top = [k for k in out if "/" not in k and k.endswith((".html", ".htm"))]
        if len(top) == 1:
            out["index.html"] = out.pop(top[0])
    return out


def ftp_deploy(o: dict, data: bytes, fname: str) -> int:
    files = extract_site(data, fname)
    if MOCK:
        return len(files)
    ftp = ftplib.FTP_TLS(FTP_HOST, timeout=60)
    ftp.login(o["cp_user"], o["cp_pass"])
    ftp.prot_p()
    ftp.cwd("public_html")
    made = set()
    for path, content in files.items():
        parts = path.split("/")
        d = ""
        for part in parts[:-1]:
            d = f"{d}/{part}" if d else part
            if d not in made:
                try:
                    ftp.mkd(d)
                except ftplib.error_perm:
                    pass
                made.add(d)
        ftp.storbinary("STOR " + path, io.BytesIO(content))
    ftp.quit()
    return len(files)


def fulfil_site(o: dict) -> dict:
    """Domain register + hosting account. Domain fail = poora order fail (exception). Hosting fail = host_error set."""
    res = fulfil_domain(o)
    try:
        prof = jget(f"prof:{o['uid']}") or {}
        plan = get_plans().get(o["plan"], {})
        if WHM_ON or MOCK:
            res.update(whm_create(o["domain"], plan.get("rc_id", ""), prof.get("email", "")))
        elif NETLIFY_ON:
            res["host"] = "netlify"
        else:
            res.update(fulfil_hosting(o))
    except Exception as e:
        log.error("site hosting failed order %s: %s", o["id"], e, exc_info=e)
        res["host_error"] = str(e)[:200]
    return res


def rc_set_ns(order_ref: str, ns: list):
    if MOCK:
        return
    rc_request("POST", "domains/modify-ns.json", [("order-id", order_ref)] + [("ns", n) for n in ns])


# ======================= ORDERS =======================
def new_order(uid: int, kind: str, amount: int, **data) -> dict:
    oid = int(redis.incr("seq:order"))
    o = {"id": oid, "uid": uid, "kind": kind, "amount": int(amount), "status": "new", "method": "", "ts": int(time.time())}
    o.update(data)
    save_order(o)
    redis.lpush("orders", str(oid))
    redis.lpush(f"user:{uid}:orders", str(oid))
    return o


def save_order(o):
    jset(f"order:{o['id']}", o)


def get_order(oid):
    try:
        return jget(f"order:{int(oid)}")
    except (TypeError, ValueError):
        return None


def describe(o) -> str:
    k = o["kind"]
    if k == "domain":
        return f"Domain: {o['domain']} ({o['years']} yr)"
    if k == "site":
        return f"Domain + Hosting: {o['domain']} ({o['years']} yr)"
    if k == "hosting":
        p = get_plans().get(o["plan"], {})
        return f"Hosting: {p.get('name', o['plan'])} ({o['months']} mo) for {o['domain']}"
    return f"Wallet top-up {money(o['amount'])}"


STATUS = {"new": "🆕 Not paid", "await": "⏳ Awaiting payment", "paid": "⚙️ Processing", "done": "✅ Completed",
          "failed": "❌ Failed (refunded)", "cancel": "🚫 Cancelled"}


async def notify_admins(text: str):
    for a in ADMIN_IDS:
        try:
            await BOT.send_message(a, text, parse_mode=ParseMode.HTML)
        except Exception:
            pass


async def after_paid(bot, oid: int):
    """Payment confirm hone ke baad: topup credit ya domain/hosting auto-delivery. Lock se double-run nahi hota."""
    if not redis.set(f"lock:{oid}", "1", nx=True):
        return
    o = get_order(oid)
    if not o:
        return
    redis.srem("gw_pending", str(oid))
    uid = o["uid"]
    redis.incrby("rev:total", o["amount"])
    await ref_reward(bot, uid)
    if o["kind"] == "topup":
        redis.incrby(f"bal:{uid}", o["amount"])
        o["status"] = "done"
        save_order(o)
        await bot.send_message(uid, f"✅ <b>{money(o['amount'])}</b> added to your wallet.\nBalance: <b>{money(bal(uid))}</b>",
                               parse_mode=ParseMode.HTML)
        return
    o["status"] = "paid"
    save_order(o)
    await bot.send_message(uid, f"✅ Payment received for order <b>#{oid}</b>.\n⚙️ Setting up <b>{esc(describe(o))}</b> — please wait...",
                           parse_mode=ParseMode.HTML)
    try:
        fn = {"domain": fulfil_domain, "hosting": fulfil_hosting, "site": fulfil_site}[o["kind"]]
        res = await asyncio.to_thread(fn, o)
        o.update(res)
        o["status"] = "done"
        save_order(o)
        prof = jget(f"prof:{uid}") or {}
        demo = "\n\n🧪 <i>DEMO mode: nothing real was created.</i>" if MOCK else ""
        creds = ""
        if o.get("cp_user") and not MOCK:
            creds = (f"\n\n🔐 <b>cPanel</b>: https://{esc(FTP_HOST)}:2083\nUser: <code>{esc(o['cp_user'])}</code>\n"
                     f"Password: <code>{esc(o['cp_pass'])}</code>")
        up_kb = Markup([[Btn("📤 Upload website (HTML / ZIP)", callback_data=f"up:{oid}")]])
        if o["kind"] == "domain":
            msg = (f"🎉 <b>Domain registered!</b>\n\n🌐 <b>{esc(o['domain'])}</b> for {o['years']} year(s)\n"
                   f"🆔 Order #{oid}\n\nManage nameservers from 📦 My Services.{demo}")
            kb = Markup([[Btn("🖥 Add hosting to this domain", callback_data=f"hd:{oid}")]])
        elif o["kind"] == "site" and o.get("host_error"):
            refund = int(o.get("host_amt", 0))
            if refund:
                redis.incrby(f"bal:{uid}", refund)
            msg = (f"🎉 <b>Domain registered:</b> {esc(o['domain'])}\n\n⚠️ Hosting setup failed, so <b>{money(refund)}</b> was refunded to your wallet. "
                   f"Support will contact you.{demo}")
            kb = None
            await notify_admins(f"⚠️ <b>Hosting FAILED</b> (domain OK) order #{oid} {esc(o['domain'])}\nError: <code>{esc(o['host_error'])}</code>\nHosting amount refunded to user wallet.")
        else:
            what = "Domain registered &amp; hosting activated" if o["kind"] == "site" else "Hosting activated"
            msg = (f"🎉 <b>{what}!</b>\n\n🌐 <b>{esc(o['domain'])}</b>\n🆔 Order #{oid}{creds}\n\n"
                   f"📤 <b>Last step:</b> send your website as a <b>.html</b> or <b>.zip</b> file and it goes live automatically.{demo}")
            kb = up_kb
        await bot.send_message(uid, msg, parse_mode=ParseMode.HTML, reply_markup=kb)
        await notify_admins(f"💰 <b>Sale</b> #{oid} — {esc(describe(o))}\nUser: <code>{uid}</code> • {money(o['amount'])}{' (DEMO)' if MOCK else ''}")
    except Exception as e:
        log.error("fulfil failed order %s: %s", oid, e, exc_info=e)
        redis.incrby(f"bal:{uid}", o["amount"])          # auto refund to wallet
        o["status"] = "failed"
        o["error"] = str(e)[:300]
        save_order(o)
        await bot.send_message(uid, f"⚠️ We couldn't complete order <b>#{oid}</b> ({esc(str(e)[:120])}).\n"
                                    f"💰 <b>{money(o['amount'])}</b> has been refunded to your wallet.",
                               parse_mode=ParseMode.HTML)
        await notify_admins(f"❌ <b>Fulfilment FAILED</b> order #{oid} — {esc(describe(o))}\nUser <code>{uid}</code>\nError: <code>{esc(e)}</code>\nUser auto-refunded to wallet.")


async def ref_reward(bot, uid: int):
    ref = redis.get(f"refby:{uid}")
    if ref and REF_BONUS and redis.set(f"refpaid:{uid}", "1", nx=True):
        redis.incrby(f"bal:{ref}", REF_BONUS)
        redis.incrby(f"refcnt:{ref}", 1)
        try:
            await bot.send_message(int(ref), f"🎉 Your friend made their first payment! <b>+{money(REF_BONUS)}</b> added to your wallet.",
                                   parse_mode=ParseMode.HTML)
        except Exception:
            pass


# ======================= ZAPUPI =======================
def zap_call(path: str, payload: dict) -> dict:
    payload = dict(payload, zap_key=ZAPUPI_KEY)
    req = urllib.request.Request(ZAP_BASE + path, data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


async def gw_checkout(update, o: dict):
    zap_id = f"HB{o['id']}X{secrets.token_hex(3).upper()}"
    payload = {"order_id": zap_id, "amount": f"{o['amount']:.2f}", "remark": f"{describe(o)[:40]} | {o['uid']}"}
    if BASE_URL:
        payload["webhook_url"] = f"{BASE_URL}/zapupi-webhook"
    try:
        resp = await asyncio.to_thread(zap_call, "/create-order", payload)
    except Exception as e:
        log.error("zapupi create failed: %s", e)
        resp = {}
    url = resp.get("payment_url")
    if str(resp.get("status", "")).lower() != "success" or not url:
        return await say(update, "❌ Payment gateway is unavailable right now. Please try again later.", home_kb())
    o.update(method="zap", zap_id=zap_id, status="await", ts=int(time.time()))
    save_order(o)
    redis.set(f"zap:{zap_id}", str(o["id"]))
    redis.sadd("gw_pending", str(o["id"]))
    await say(update,
              f"💳 <b>Complete your payment</b>\n\n📦 {esc(describe(o))}\n💰 Amount: <b>{money(o['amount'])}</b>\n"
              f"🆔 <code>{zap_id}</code>\n\n⏰ Link expires in <b>{ORDER_EXPIRE_SEC // 60} minutes</b>.\n"
              "Your order is delivered <b>automatically</b> after payment.",
              Markup([[Btn(f"💳 Pay {money(o['amount'])} Now", url=url)],
                      [Btn("✅ I've Paid — Check Now", callback_data=f"chk:{o['id']}")],
                      [Btn("❌ Cancel", callback_data=f"oc:{o['id']}")]]))


async def check_gw(bot, oid: int) -> str:
    o = get_order(oid)
    if not o or o.get("method") != "zap":
        return "none"
    if o["status"] != "await":
        return o["status"]
    try:
        resp = await asyncio.to_thread(zap_call, "/order-status", {"order_id": o["zap_id"]})
    except Exception as e:
        log.warning("zapupi status failed: %s", e)
        return "error"
    data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
    st = str(data.get("status", "")).lower()
    if st == "success":
        try:
            got = float(data.get("amount") or 0)
        except ValueError:
            got = 0
        if got and got + 0.01 < o["amount"]:
            log.error("amount mismatch order %s: %s < %s", oid, got, o["amount"])
            return "error"
        await after_paid(bot, oid)
        return "paid"
    if st == "failed":
        o["status"] = "cancel"
        save_order(o)
        redis.srem("gw_pending", str(oid))
        return "failed"
    return "pending"


async def gw_poller(app):
    while True:
        await asyncio.sleep(15)
        try:
            for oid in list(redis.smembers("gw_pending") or []):
                o = get_order(oid)
                if not o or o["status"] != "await":
                    redis.srem("gw_pending", str(oid))
                    continue
                r = await check_gw(app.bot, int(oid))
                if r in ("paid", "failed", "none"):
                    redis.srem("gw_pending", str(oid))
                elif time.time() - o["ts"] > ORDER_EXPIRE_SEC:
                    o["status"] = "cancel"
                    save_order(o)
                    redis.srem("gw_pending", str(oid))
                    try:
                        await app.bot.send_message(o["uid"], f"⏰ Order #{oid} expired. Please try again.")
                    except Exception:
                        pass
        except Exception as e:
            log.warning("poller error: %s", e)


# ======================= FLASK =======================
web = Flask(__name__)


@web.route("/")
def home_page():
    return f"{STORE_NAME} bot is running"


@web.route("/health")
def health():
    return "ok"


@web.route("/zapupi-webhook", methods=["POST"])
def zap_webhook():
    data = request.get_json(silent=True) or request.form.to_dict()
    oid = redis.get(f"zap:{data.get('order_id', '')}")
    if oid and LOOP and BOT:
        asyncio.run_coroutine_threadsafe(check_gw(BOT, int(oid)), LOOP)   # status API se dobara verify hota hai
    return {"status": "ok"}


def run_web():
    web.run(host="0.0.0.0", port=int(os.environ.get("PORT", "10000")), use_reloader=False)


# ======================= UI HELPERS =======================
MENU = {"search": "🌐 Get Domain & Website", "host": "🖥 Web Hosting", "my": "📦 My Services",
        "wallet": "💰 Wallet", "support": "🎫 Support", "help": "ℹ️ Help"}


def reply_menu():
    m = MENU
    return ReplyKeyboardMarkup([[KeyboardButton(m["search"]), KeyboardButton(m["host"])],
                                [KeyboardButton(m["my"]), KeyboardButton(m["wallet"])],
                                [KeyboardButton(m["support"]), KeyboardButton(m["help"])]], resize_keyboard=True)


def home_kb():
    return Markup([[Btn("🌐 Get Domain & Website", callback_data="dom"), Btn("🖥 Hosting", callback_data="hp")]])


def welcome(name) -> str:
    return (f"👋 Welcome <b>{esc(name)}</b> to <b>{esc(STORE_NAME)}</b>!\n\n"
            "🌐 Register domains: <b>.com .in .site .online .shop .dev</b>\n"
            "🖥 Hosting + your website live automatically — just send your HTML/ZIP\n"
            "⚡ Pay with UPI — your order is set up <b>automatically</b>.\n\n"
            "Use the menu below to get started 👇")


async def say(update: Update, text: str, markup=None):
    kw = dict(parse_mode=ParseMode.HTML, disable_web_page_preview=True)
    if markup is not None:
        kw["reply_markup"] = markup
    q = update.callback_query
    if q:
        try:
            return await q.edit_message_text(text, **kw)
        except Exception:
            pass
    return await update.effective_chat.send_message(text, **kw)


# ======================= GUARD / START =======================
def register_user(u):
    new = bool(redis.sadd("users", str(u.id)))
    redis.set(f"uinfo:{u.id}", f"{u.full_name}\t{u.username or ''}")
    return new


async def guard(update: Update) -> bool:
    u = update.effective_user
    if is_banned(u.id):
        await update.effective_chat.send_message("🚫 You are banned from this bot.")
        return False
    if register_user(u):
        await notify_admins(f"👤 New user: {esc(u.full_name)} (<code>{u.id}</code>)")
    return True


async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if ctx.args and ctx.args[0].startswith("ref_") and ctx.args[0][4:].isdigit() and not redis.sismember("users", str(uid)):
        if int(ctx.args[0][4:]) != uid:
            redis.set(f"refby:{uid}", ctx.args[0][4:])
    if not await guard(update):
        return
    ctx.user_data.clear()
    await update.effective_chat.send_message(welcome(update.effective_user.first_name), parse_mode=ParseMode.HTML,
                                             reply_markup=reply_menu())


# ======================= DOMAIN SEARCH =======================
async def ask_domain(update, ctx):
    """Step 1: user pehle extension chunta hai."""
    ctx.user_data.pop("tld", None)
    ctx.user_data["st"] = "dom_q"
    tlds = get_tlds()
    rows, row = [], []
    for k, v in tlds.items():
        row.append(Btn(f".{k} — {money(v)}/yr", callback_data=f"tl:{k}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    await say(update, "🌐 <b>Choose your domain extension</b>\n\nOr just type a name like <code>mybrand</code> to check all extensions.",
              Markup(rows) if rows else None)


async def pick_tld(update, ctx, tld):
    if tld not in get_tlds():
        return
    ctx.user_data.update(tld=tld, st="dom_q")
    await say(update, f"✅ <b>.{esc(tld)}</b> selected.\n\nNow send the <b>name</b> you want for your website\n(example: <code>elitex25</code>)")


async def do_search(update, ctx, text: str):
    t = re.sub(r"^(https?://)?(www\.)?", "", text.strip().lower()).split("/")[0]
    base, _, want = t.partition(".")
    if not valid_label(base):
        return await update.effective_chat.send_message("⚠️ Invalid name. Use letters, numbers and hyphens only. Try again:")
    tlds = get_tlds()
    if not tlds:
        return await update.effective_chat.send_message("No domain extensions are configured yet.")
    pick = want if want in tlds else ctx.user_data.get("tld")
    order = ([pick] if pick else []) + [x for x in tlds if x != pick]
    wait = await update.effective_chat.send_message("⏳ Checking availability...")
    try:
        res = await asyncio.to_thread(rc_available, base, order)
    except Exception as e:
        log.error("availability failed: %s", e)
        return await wait.edit_text("❌ Could not check right now. Please try again in a moment.")
    if pick and res.get(f"{base}.{pick}"):
        ctx.user_data.pop("st", None)
        await wait.delete()
        return await offer_screen(update, f"{base}.{pick}")
    lines, rows = [], []
    for x in order:
        d = f"{base}.{x}"
        if res.get(d):
            lines.append(f"✅ <b>{esc(d)}</b> — {money(tlds[x])}/yr")
            rows.append([Btn(f"🛒 {d} — {money(tlds[x])}/yr", callback_data=f"of:{d}")])
        else:
            lines.append(f"❌ {esc(d)} — taken")
    head = f"😕 <b>{esc(base)}.{esc(pick)}</b> is taken.\n\n" if pick else ""
    rows.append([Btn("🔎 Search again", callback_data="dom")])
    await wait.edit_text(head + "🔎 <b>Results</b>\n\n" + "\n".join(lines) + "\n\nPick another, or send a different name 👇",
                         parse_mode=ParseMode.HTML, reply_markup=Markup(rows))


def bundle_plan():
    pl = get_plans()
    key = cfg_get("bundle_plan")
    if key in pl:
        return key, pl[key]
    for k, v in pl.items():
        return k, v
    return None, None


def cfg_get(name):
    v = redis.get(f"cfg:{name}")
    return str(v) if v else ""


async def offer_screen(update, d: str):
    tld = d.split(".", 1)[1]
    price = get_tlds().get(tld)
    if not price:
        return await say(update, "This extension is not available.", home_kb())
    rows = []
    txt = f"✅ <b>{esc(d)}</b> is available!\n\n🌐 Domain (1 year): <b>{money(price)}</b>\n"
    key, plan = bundle_plan()
    if plan:
        total = price + plan["price"] * 12
        txt += (f"🖥 Hosting — {esc(plan['name'])} (12 months): <b>{money(plan['price'] * 12)}</b>\n\n"
                "<b>Domain + Hosting</b> includes automatic website setup: after payment just send your HTML/ZIP file.")
        rows.append([Btn(f"🚀 Domain + Hosting — {money(total)}", callback_data=f"bu:{d}")])
    rows.append([Btn(f"🌐 Domain only — {money(price)}", callback_data=f"dy:{d}:1")])
    rows.append([Btn("⬅️ Back", callback_data="dom")])
    await send_new(update, txt, Markup(rows))


async def send_new(update, text, markup=None):
    kw = dict(parse_mode=ParseMode.HTML, disable_web_page_preview=True)
    if markup is not None:
        kw["reply_markup"] = markup
    q = update.callback_query
    if q:
        try:
            return await q.edit_message_text(text, **kw)
        except Exception:
            pass
    return await update.effective_chat.send_message(text, **kw)


async def domain_years(update, d: str):
    await offer_screen(update, d)


# ======================= PROFILE (needed once for registration) =======================
PF = [("name", "Full name"), ("email", "Email address"), ("phone", "10-digit mobile number"),
      ("address", "Street address"), ("city", "City"), ("state", "State"), ("zip", "6-digit PIN code")]


def pf_check(key, v):
    v = v.strip()
    if key == "email" and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", v):
        return None
    if key == "phone":
        v = re.sub(r"^\+?91", "", re.sub(r"[\s-]", "", v))
        if not re.fullmatch(r"[6-9]\d{9}", v):
            return None
    if key == "zip" and not re.fullmatch(r"\d{6}", v):
        return None
    if len(v) < 2 or len(v) > 120:
        return None
    return v


async def need_profile_then_pay(update, ctx, o):
    if jget(f"prof:{o['uid']}"):
        return await show_pay(update, o)
    ctx.user_data.update(st="prof", pf_i=0, pf_data={}, pf_oid=o["id"])
    await say(update, "📝 <b>One-time details</b> (required by the domain registry / hosting provider).\n\n"
                      f"Please send your <b>{PF[0][1]}</b>:")


async def on_profile_text(update, ctx, text):
    i = ctx.user_data["pf_i"]
    key, label = PF[i]
    v = pf_check(key, text)
    if v is None:
        return await update.effective_chat.send_message(f"⚠️ Invalid {label}. Please send it again:")
    ctx.user_data["pf_data"][key] = v
    if i + 1 < len(PF):
        ctx.user_data["pf_i"] = i + 1
        return await update.effective_chat.send_message(f"Send your <b>{PF[i + 1][1]}</b>:", parse_mode=ParseMode.HTML)
    jset(f"prof:{update.effective_user.id}", ctx.user_data["pf_data"])
    oid = ctx.user_data.pop("pf_oid", None)
    ctx.user_data.pop("st", None)
    o = get_order(oid) if oid else None
    if o:
        await show_pay(update, o)
    else:
        await update.effective_chat.send_message("✅ Details saved.")


# ======================= PAYMENT SCREEN =======================
async def show_pay(update, o):
    b = bal(o["uid"])
    rows = []
    if b >= o["amount"]:
        rows.append([Btn(f"💰 Pay from Wallet ({money(b)})", callback_data=f"pw:{o['id']}")])
    if ZAP_ON:
        rows.append([Btn("💳 Pay via UPI", callback_data=f"pz:{o['id']}")])
    rows.append([Btn("❌ Cancel", callback_data=f"oc:{o['id']}")])
    note = "" if (ZAP_ON or b >= o["amount"]) else "\n\n⚠️ Your wallet balance is low and UPI is not enabled. Please contact support."
    await say(update, f"🧾 <b>Order #{o['id']}</b>\n\n📦 {esc(describe(o))}\n💰 Total: <b>{money(o['amount'])}</b>\n"
                      f"👛 Wallet: {money(b)}{note}", Markup(rows))


async def pay_wallet(update, ctx, o):
    uid = o["uid"]
    if o["status"] not in ("new", "await"):
        return await say(update, "This order is no longer payable.", home_kb())
    if redis.decrby(f"bal:{uid}", o["amount"]) < 0:
        redis.incrby(f"bal:{uid}", o["amount"])
        return await say(update, "❌ Not enough wallet balance.", Markup([[Btn("💰 Add funds", callback_data="wal")]]))
    o["method"] = "wallet"
    save_order(o)
    await say(update, "✅ Paid from wallet.")
    await after_paid(ctx.bot, o["id"])
    redis.decrby("rev:total", o["amount"])   # wallet funds pehle hi revenue me gine ja chuke hain


# ======================= HOSTING =======================
async def hosting_list(update):
    plans = get_plans()
    if not plans:
        return await say(update, "🖥 Hosting plans are coming soon.", home_kb())
    rows = [[Btn(f"{p['name']} — from {money(p['price'])}/mo", callback_data=f"hl:{k}")] for k, p in plans.items()]
    await say(update, "🖥 <b>Web Hosting Plans</b>\n\nChoose a plan:", Markup(rows))


async def hosting_plan(update, key):
    p = get_plans().get(key)
    if not p:
        return await say(update, "Plan not found.", home_kb())
    rows = [[Btn(f"{m} month{'s' if m > 1 else ''} — {money(p['price'] * m)}", callback_data=f"hm:{key}:{m}")] for m in HOST_MONTHS]
    rows.append([Btn("⬅️ Back", callback_data="hp")])
    desc = f"\n\n{esc(p['desc'])}" if p.get("desc") else ""
    await say(update, f"🖥 <b>{esc(p['name'])}</b>{desc}\n\n{money(p['price'])}/month\nChoose billing period:", Markup(rows))


async def hosting_ask_domain(update, ctx, key, months):
    uid = update.effective_user.id
    ctx.user_data.update(st="host_dom", h_plan=key, h_months=months)
    if ctx.user_data.get("h_pref"):                      # domain pehle se pata hai (domain kharidne ke baad)
        return await make_hosting_order(update, ctx, ctx.user_data["h_pref"])
    rows = []
    for oid in list(redis.lrange(f"user:{uid}:orders", 0, 30) or []):
        o = get_order(oid)
        if o and o["kind"] == "domain" and o["status"] == "done":
            rows.append([Btn(f"🌐 {o['domain']}", callback_data=f"hd2:{o['id']}")])
    await say(update, "🌐 Which domain is this hosting for?\n\nSend your domain (e.g. <code>mybrand.com</code>)"
                      + (" or pick one you bought here:" if rows else ""), Markup(rows) if rows else None)


async def make_hosting_order(update, ctx, domain):
    uid = update.effective_user.id
    key, months = ctx.user_data.get("h_plan"), ctx.user_data.get("h_months")
    p = get_plans().get(key)
    if not p or not months:
        return await say(update, "Session expired. Please choose a plan again.", home_kb())
    ctx.user_data.pop("st", None)
    ctx.user_data.pop("h_pref", None)
    o = new_order(uid, "hosting", p["price"] * months, plan=key, months=months, domain=domain)
    await need_profile_then_pay(update, ctx, o)


# ======================= WALLET / SERVICES =======================
async def wallet_screen(update):
    uid = update.effective_user.id
    rows = [[Btn(f"+{money(a)}", callback_data=f"wt:{a}") for a in (100, 500, 1000)],
            [Btn("✏️ Custom amount", callback_data="wtc")],
            [Btn("🎁 Daily Bonus", callback_data="daily"), Btn("🎟 Redeem Code", callback_data="redeem")],
            [Btn("👥 Refer & Earn", callback_data="refer")]]
    await say(update, f"💰 <b>Wallet (Coins)</b>\n\nBalance: <b>{money(bal(uid))}</b>\n1 coin = {money(1)}\n\n"
                      "Add funds with UPI, claim free bonuses, and pay for orders instantly.", Markup(rows))


async def daily(update):
    uid = update.effective_user.id
    today = time.strftime("%Y%m%d", time.gmtime(time.time() + 19800))
    if str(redis.get(f"daily:{uid}") or "") == today:
        return await say(update, "🎁 You already claimed today's bonus. Come back tomorrow!",
                         Markup([[Btn("⬅️ Wallet", callback_data="wal")]]))
    redis.set(f"daily:{uid}", today)
    nb = redis.incrby(f"bal:{uid}", DAILY_BONUS)
    await say(update, f"🎁 <b>+{money(DAILY_BONUS)}</b> daily bonus added!\nBalance: <b>{money(nb)}</b>",
              Markup([[Btn("⬅️ Wallet", callback_data="wal")]]))


async def do_redeem(update, code: str):
    uid = update.effective_user.id
    code = code.strip().upper()
    g = jget(f"gift:{code}")
    if not g:
        return await update.effective_chat.send_message("❌ Invalid code.")
    if int(redis.scard(f"gift:{code}:users") or 0) >= g["uses"]:
        return await update.effective_chat.send_message("❌ This code is fully used.")
    if not redis.sadd(f"gift:{code}:users", str(uid)):
        return await update.effective_chat.send_message("❌ You already used this code.")
    nb = redis.incrby(f"bal:{uid}", g["amount"])
    await update.effective_chat.send_message(f"🎟 Code applied! <b>+{money(g['amount'])}</b>\nBalance: <b>{money(nb)}</b>",
                                             parse_mode=ParseMode.HTML)


async def refer_screen(update):
    uid = update.effective_user.id
    link = f"https://t.me/{BOT_USERNAME}?start=ref_{uid}" if BOT_USERNAME else "(link unavailable)"
    await say(update, f"👥 <b>Refer &amp; Earn</b>\n\nShare your link. When a friend makes their first payment you get <b>{money(REF_BONUS)}</b>.\n\n"
                      f"🔗 <code>{link}</code>\n\nFriends referred (paid): <b>{iget(f'refcnt:{uid}')}</b>",
              Markup([[Btn("⬅️ Wallet", callback_data="wal")]]))


async def my_services(update):
    uid = update.effective_user.id
    rows, lines = [], []
    for oid in list(redis.lrange(f"user:{uid}:orders", 0, 25) or []):
        o = get_order(oid)
        if not o or o["kind"] == "topup" or o["status"] == "new":
            continue
        lines.append(f"#{o['id']} {esc(describe(o))} — {STATUS.get(o['status'], o['status'])}")
        if o["kind"] in ("domain", "site") and o["status"] == "done":
            rows.append([Btn(f"🔧 Nameservers: {o['domain']}", callback_data=f"ns:{o['id']}")])
        if o["kind"] in ("hosting", "site") and o["status"] == "done" and not o.get("host_error"):
            state = "🟢 live" if o.get("deployed") else ("📥 files received" if o.get("file_id") else "📤 upload needed")
            lines[-1] += f" — {state}"
            rows.append([Btn(f"📤 Upload files: {o['domain']}", callback_data=f"up:{o['id']}")])
    if not lines:
        return await say(update, "📦 You have no orders yet.", home_kb())
    await say(update, "📦 <b>My Services</b>\n\n" + "\n".join(lines[:15]), Markup(rows) if rows else None)


# ======================= BUTTONS =======================
async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    if is_banned(uid):
        return await q.answer("Banned", show_alert=True)
    register_user(q.from_user)
    await q.answer()
    p = q.data.split(":")
    d = p[0]
    if d == "dom":
        return await ask_domain(update, ctx)
    if d == "tl":
        return await pick_tld(update, ctx, p[1])
    if d in ("db", "of"):
        return await offer_screen(update, p[1])
    if d == "bu":
        dom = p[1]
        price = get_tlds().get(dom.split(".", 1)[1])
        key, plan = bundle_plan()
        if not price or not plan:
            return
        o = new_order(uid, "site", price + plan["price"] * 12, domain=dom, years=1, plan=key, months=12,
                      dom_amt=price, host_amt=plan["price"] * 12)
        return await need_profile_then_pay(update, ctx, o)
    if d == "dy":
        dom, years = p[1], int(p[2])
        price = get_tlds().get(dom.split(".", 1)[1])
        if not price or years not in (1, 2, 3):
            return
        o = new_order(uid, "domain", price * years, domain=dom, years=years)
        return await need_profile_then_pay(update, ctx, o)
    if d == "hp":
        return await hosting_list(update)
    if d == "hl":
        return await hosting_plan(update, p[1])
    if d == "hm":
        return await hosting_ask_domain(update, ctx, p[1], int(p[2]))
    if d in ("hd", "hd2"):               # hd = from purchase message (needs plan pick), hd2 = domain picked in hosting flow
        o = get_order(p[1])
        if not o or o["uid"] != uid:
            return
        if d == "hd":
            ctx.user_data["h_pref"] = o["domain"]
            return await hosting_list(update)
        return await make_hosting_order(update, ctx, o["domain"])
    if d == "home":
        return await say(update, "👍 Okay. You can upload files anytime from 📦 My Services.", home_kb())
    if d == "up":
        o = get_order(p[1])
        if o and o["uid"] == uid and o["kind"] in ("hosting", "site") and o["status"] == "done" and not o.get("host_error"):
            ctx.user_data.update(st="upload", up_oid=o["id"])
            await say(update, f"📤 <b>Upload your website</b> for <b>{esc(o['domain'])}</b>\n\n"
                              "Send ONE file:\n• a single <b>.html</b> file, or\n• a <b>.zip</b> with all your website files (index.html at the top).\n"
                              "ℹ️ Static sites only (HTML, CSS, JS, images)." if not WHM_ON else
                              "Send ONE file:\n• a single <b>.html</b> file, or\n• a <b>.zip</b> with all your website files (index.html at the top).")
        return
    if d == "wal":
        return await wallet_screen(update)
    if d == "daily":
        return await daily(update)
    if d == "refer":
        return await refer_screen(update)
    if d == "redeem":
        ctx.user_data["st"] = "redeem"
        return await say(update, "🎟 Send your gift code:")
    if d == "a":
        return await admin_button(update, ctx, p[1])
    if d == "wt":
        return await topup(update, int(p[1]))
    if d == "wtc":
        ctx.user_data["st"] = "topup"
        return await say(update, "✏️ Send the amount to add (min 10, max 50000):")
    if d == "ns":
        o = get_order(p[1])
        if o and o["uid"] == uid:
            ctx.user_data.update(st="ns", ns_oid=o["id"])
            await say(update, f"🔧 <b>{esc(o['domain'])}</b>\n\nSend 2 or more nameservers, separated by space or new line:\n"
                              "<code>ns1.example.com ns2.example.com</code>")
        return
    if d in ("pw", "pz", "oc", "chk"):
        o = get_order(p[1])
        if not o or o["uid"] != uid:
            return
        if d == "pw":
            return await pay_wallet(update, ctx, o)
        if d == "pz":
            if not ZAP_ON or o["status"] not in ("new", "await"):
                return
            return await gw_checkout(update, o)
        if d == "oc":
            if o["status"] in ("new", "await"):
                o["status"] = "cancel"
                save_order(o)
                redis.srem("gw_pending", str(o["id"]))
            return await say(update, "🚫 Order cancelled.", home_kb())
        if d == "chk":
            r = await check_gw(ctx.bot, o["id"])
            if r in ("pending", "error"):
                return await q.answer("Payment not received yet. Try again in a few seconds.", show_alert=True)
            if r == "failed":
                return await say(update, "❌ Payment failed. Please create the order again.", home_kb())
            return await q.answer("Payment confirmed ✅")


async def topup(update, amt: int):
    uid = update.effective_user.id
    if not ZAP_ON:
        return await say(update, "UPI top-up is not enabled. Please contact support to add funds.", home_kb())
    if not 10 <= amt <= 50000:
        return await say(update, "Amount must be between 10 and 50000.")
    o = new_order(uid, "topup", amt)
    await gw_checkout(update, o)


# ======================= TEXT =======================
async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    text = (update.message.text or "").strip()
    uid = update.effective_user.id
    # menu buttons
    for k, label in MENU.items():
        if text == label:
            ctx.user_data.pop("st", None)
            if k == "search":
                return await ask_domain(update, ctx)
            if k == "host":
                return await hosting_list(update)
            if k == "my":
                return await my_services(update)
            if k == "wallet":
                return await wallet_screen(update)
            if k == "support":
                return await support_screen(update, ctx)
            return await cmd_help(update, ctx)
    st = ctx.user_data.get("st")
    if st == "dom_q":
        return await do_search(update, ctx, text)
    if st == "prof":
        return await on_profile_text(update, ctx, text)
    if st == "host_dom":
        d = re.sub(r"^(https?://)?(www\.)?", "", text.lower()).split("/")[0]
        if not valid_domain(d):
            return await update.effective_chat.send_message("⚠️ Invalid domain. Example: mybrand.com")
        return await make_hosting_order(update, ctx, d)
    if st == "redeem":
        ctx.user_data.pop("st", None)
        return await do_redeem(update, text)
    if st == "adm_addbal" and is_admin(uid):
        ctx.user_data.pop("st", None)
        try:
            tu, amt = text.split()
            nb = redis.incrby(f"bal:{int(tu)}", int(amt))
        except Exception:
            return await update.effective_chat.send_message("Format: <code>user_id amount</code> (e.g. 123456 100)", parse_mode=ParseMode.HTML)
        try:
            await ctx.bot.send_message(int(tu), f"💰 Wallet updated: {'+' if int(amt) >= 0 else ''}{money(int(amt))}. Balance: {money(nb)}")
        except Exception:
            pass
        return await update.effective_chat.send_message(f"✅ Done. New balance of {tu}: {money(nb)}")
    if st == "topup":
        if not text.isdigit():
            return await update.effective_chat.send_message("Send a number, e.g. 250")
        ctx.user_data.pop("st", None)
        return await topup(update, int(text))
    if st == "ns":
        ns = [x.lower() for x in re.split(r"[\s,]+", text) if x]
        if len(ns) < 2 or not all(valid_domain(x) for x in ns):
            return await update.effective_chat.send_message("⚠️ Send at least 2 valid nameservers.")
        o = get_order(ctx.user_data.get("ns_oid"))
        ctx.user_data.pop("st", None)
        if not o or o["uid"] != uid:
            return
        try:
            await asyncio.to_thread(rc_set_ns, o.get("rc_ref", ""), ns)
        except Exception as e:
            await notify_admins(f"⚠️ NS change failed order #{o['id']}: <code>{esc(e)}</code>")
            return await update.effective_chat.send_message("❌ Could not update nameservers. Support has been notified.")
        return await update.effective_chat.send_message("✅ Nameservers updated (may take up to 24h to propagate).")
    if st == "support":
        ctx.user_data.pop("st", None)
        for a in ADMIN_IDS:
            try:
                await ctx.bot.send_message(a, f"🎫 <b>Support</b> from {esc(update.effective_user.full_name)} "
                                              f"(<code>{uid}</code>):\n\n{esc(text)}\n\nReply: <code>/reply {uid} your message</code>",
                                           parse_mode=ParseMode.HTML)
            except Exception:
                pass
        return await update.effective_chat.send_message("✅ Sent to support. We'll reply here soon.")
    # default: treat plain text as a domain search
    if re.fullmatch(r"[a-zA-Z0-9.-]{2,70}", text) and not text.startswith("/"):
        return await do_search(update, ctx, text)
    await update.effective_chat.send_message("Use the menu below 👇", reply_markup=reply_menu())


async def on_doc(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    uid = update.effective_user.id
    o = get_order(ctx.user_data.get("up_oid")) if ctx.user_data.get("st") == "upload" else None
    if not o or o["uid"] != uid:
        return await update.effective_chat.send_message("To upload your website, open 📦 My Services → 📤 Upload.")
    doc = update.message.document
    name = doc.file_name or "site.zip"
    if not name.lower().endswith((".zip", ".html", ".htm")):
        return await update.effective_chat.send_message("⚠️ Please send a <b>.html</b> or <b>.zip</b> file.", parse_mode=ParseMode.HTML)
    if (doc.file_size or 0) > 20 * 1024 * 1024:
        return await update.effective_chat.send_message("⚠️ File is too large for automatic upload (max 20 MB). Please send a smaller ZIP.")
    o.update(file_id=doc.file_id, file_name=name, file_size=doc.file_size or 0, deployed=False)
    save_order(o)
    ctx.user_data.pop("st", None)
    auto = bool(o.get("cp_user") or o.get("host") == "netlify")
    if auto:
        wait = await update.effective_chat.send_message("⚙️ Uploading your website...")
        try:
            tg = await ctx.bot.get_file(doc.file_id)
            data = await tg.download_as_bytearray()
            n = await asyncio.to_thread(ftp_deploy if o.get("cp_user") else netlify_deploy, o, bytes(data), name)
            o["deployed"] = True
            save_order(o)
            demo = "\n\n🧪 <i>DEMO mode: nothing real was uploaded.</i>" if MOCK else ""
            prev = f"\n👀 Live right now: {esc(o['nl_url'])}" if o.get("nl_url") else ""
            await wait.edit_text(f"🚀 <b>Your website is live!</b>\n\n🌐 http://{esc(o['domain'])}{prev}\n📁 {n} file(s) uploaded.\n\n"
                                 f"ℹ️ A new domain can take a few hours (up to 24h) to start working everywhere.{demo}",
                                 parse_mode=ParseMode.HTML)
            if o.get("dns_note"):
                await notify_admins(f"⚠️ DNS auto-setup failed order #{o['id']} {esc(o['domain'])}: <code>{esc(o['dns_note'])}</code>\n"
                                    f"Add manually: A @ → {NETLIFY_IP} • CNAME www → {esc(o.get('nl_name', ''))}.netlify.app")
            return await notify_admins(f"🚀 Auto-deployed order #{o['id']} {esc(o['domain'])} ({n} files)")
        except ValueError as e:
            ctx.user_data.update(st="upload", up_oid=o["id"])
            return await wait.edit_text(f"⚠️ {esc(e)}. Please send the file again.", parse_mode=ParseMode.HTML)
        except Exception as e:
            save_order(o)
            log.error("deploy failed order %s: %s", o["id"], e, exc_info=e)
            await wait.edit_text("⚠️ Automatic upload failed. Our team will put your site live manually and notify you.")
            await notify_admins(f"⚠️ <b>Auto-deploy FAILED</b> order #{o['id']}: <code>{esc(e)}</code>")
    for a in ADMIN_IDS:
        try:
            await ctx.bot.send_document(a, doc.file_id, parse_mode=ParseMode.HTML,
                                        caption=f"📤 <b>Website files</b> — order #{o['id']}\n🌐 {esc(o['domain'])}\nUser: <code>{uid}</code>\n"
                                                f"After deploying: <code>/deployed {o['id']}</code>")
        except Exception as e:
            log.warning("forward file failed: %s", e)
    if not auto:
        await update.effective_chat.send_message(f"✅ Files received for <b>{esc(o['domain'])}</b>. We'll upload them and notify you when your site is live.",
                                                 parse_mode=ParseMode.HTML)


async def cmd_bundleplan(update, ctx):
    if ctx.args and ctx.args[0].lower() in get_plans():
        redis.set("cfg:bundle_plan", ctx.args[0].lower())
        return await out(update, "✅ Bundle (Domain + Hosting) plan set.")
    await out(update, "Usage: /bundleplan &lt;plan_key&gt;")


async def cmd_deployed(update, ctx):
    o = get_order(ctx.args[0])
    if not o or o["kind"] != "hosting":
        return await out(update, "Hosting order not found.")
    o["deployed"] = True
    save_order(o)
    await ctx.bot.send_message(o["uid"], f"🚀 <b>Your website is live!</b>\n🌐 {esc(o['domain'])}\nOrder #{o['id']}", parse_mode=ParseMode.HTML)
    await out(update, "✅ User notified.")


async def support_screen(update, ctx):
    ctx.user_data["st"] = "support"
    extra = f"\nOr message @{SUPPORT_USERNAME}" if SUPPORT_USERNAME else ""
    await say(update, f"🎫 <b>Support</b>\n\nType your question and we'll reply here.{extra}")


async def cmd_help(update, ctx):
    await update.effective_chat.send_message(
        "ℹ️ <b>Help</b>\n\n/start — Home\n/search &lt;name&gt; — check a domain\n/myid — your Telegram ID\n\n"
        "1️⃣ Search a domain or pick a hosting plan\n2️⃣ Pay with UPI or wallet\n3️⃣ Your order is set up automatically",
        parse_mode=ParseMode.HTML)


async def cmd_search(update, ctx):
    if not await guard(update):
        return
    if ctx.args:
        return await do_search(update, ctx, ctx.args[0])
    await ask_domain(update, ctx)


async def cmd_myid(update, ctx):
    await update.effective_chat.send_message(f"Your ID: <code>{update.effective_user.id}</code>", parse_mode=ParseMode.HTML)


# ======================= ADMIN =======================
def admin_only(fn):
    async def w(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if not is_admin(update.effective_user.id):
            return
        try:
            return await fn(update, ctx)
        except Exception as e:
            log.error("admin cmd error: %s", e, exc_info=e)
            await update.effective_chat.send_message(f"⚠️ Error: {esc(e)}", parse_mode=ParseMode.HTML)
    return w


async def out(update, text):
    await update.effective_chat.send_message(text, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


def stats_text() -> str:
    mode = "🧪 DEMO (no RC keys)" if MOCK else ("🧪 RC TEST server" if RC_TEST else "🟢 LIVE")
    return (f"📊 <b>Stats</b>\nMode: {mode} • UPI gateway: {'on' if ZAP_ON else 'off'}\n"
            f"Users: {int(redis.scard('users') or 0)} • Orders: {iget('seq:order')} • Revenue: {money(iget('rev:total'))}")


def user_text(uid: int) -> str:
    info = str(redis.get(f"uinfo:{uid}") or "unknown\t").split("\t")
    n = len(redis.lrange(f"user:{uid}:orders", 0, 200) or [])
    return (f"👤 <b>{esc(info[0])}</b> @{esc(info[1])}\nID: <code>{uid}</code>\nWallet: <b>{money(bal(uid))}</b>\n"
            f"Orders: {n} • Referrals: {iget(f'refcnt:{uid}')}\nBanned: {'yes' if is_banned(uid) else 'no'}")


def admin_kb():
    return Markup([[Btn("📊 Stats", callback_data="a:stats"), Btn("🧾 Orders", callback_data="a:orders")],
                   [Btn("👥 Users", callback_data="a:users"), Btn("💰 Add / Deduct Coins", callback_data="a:addbal")],
                   [Btn("🌐 TLD prices", callback_data="a:tlds"), Btn("🖥 Plans", callback_data="a:plans")],
                   [Btn("📖 All commands", callback_data="a:help")]])


async def admin_button(update, ctx, what):
    if not is_admin(update.effective_user.id):
        return
    if what == "stats":
        return await say(update, stats_text(), admin_kb())
    if what == "orders":
        lines = []
        for oid in list(redis.lrange("orders", 0, 14) or []):
            o = get_order(oid)
            if o:
                lines.append(f"#{o['id']} {esc(describe(o))} — {money(o['amount'])} — {STATUS.get(o['status'], o['status'])} — <code>{o['uid']}</code>")
        return await say(update, "🧾 <b>Recent orders</b>\n" + ("\n".join(lines) or "None"), admin_kb())
    if what == "users":
        ids = list(redis.smembers("users") or [])[-15:]
        return await say(update, f"👥 <b>Users</b> ({int(redis.scard('users') or 0)} total)\n" + "\n".join(
            f"<code>{i}</code> {esc(str(redis.get(f'uinfo:{i}') or '').split(chr(9))[0])} — {money(bal(i))}" for i in ids)
            + "\n\nDetails: /user &lt;id&gt;", admin_kb())
    if what == "addbal":
        ctx.user_data["st"] = "adm_addbal"
        return await say(update, "💰 Send: <code>user_id amount</code>\nExample: <code>123456789 100</code> (negative amount deducts)")
    if what == "tlds":
        return await say(update, "🌐 <b>TLD prices (per year)</b>\n" + "\n".join(f".{k} — {money(v)}" for k, v in get_tlds().items())
                         + "\n\nChange: /settld com 899", admin_kb())
    if what == "plans":
        pl = get_plans()
        return await say(update, "🖥 <b>Plans</b>\n" + ("\n".join(f"<code>{k}</code> — {esc(p['name'])} • {money(p['price'])}/mo" for k, p in pl.items())
                         or "None") + "\n\nAdd: /addplan key rc_id price Name", admin_kb())
    return await say(update, ADMIN_HELP, admin_kb())


ADMIN_HELP = ("<b>Domains</b>\n/settld &lt;tld&gt; &lt;price/yr&gt; • /deltld &lt;tld&gt;\n\n"
              "<b>Hosting</b>\n/addplan &lt;key&gt; &lt;rc_plan_id&gt; &lt;price/month&gt; &lt;Name...&gt;\n/plandesc &lt;key&gt; &lt;text&gt; • /delplan &lt;key&gt; • /bundleplan &lt;key&gt; (plan used in Domain+Hosting)\n\n"
              "<b>Coins &amp; users</b>\n/addbal &lt;uid&gt; &lt;amt&gt; (negative = deduct)\n/gift &lt;CODE&gt; &lt;amount&gt; &lt;max_uses&gt; — create gift code\n"
              "/user &lt;uid&gt; • /ban &lt;uid&gt; • /unban &lt;uid&gt;\n\n"
              "<b>Orders</b>\n/orders • /order &lt;id&gt; • /refund &lt;id&gt; • /deployed &lt;id&gt; (site live, notify user)\n\n"
              "<b>Other</b>\n/reply &lt;uid&gt; &lt;text&gt; • /broadcast &lt;text&gt; • /rcbalance")


@admin_only
async def cmd_user(update, ctx):
    await out(update, user_text(int(ctx.args[0])))


@admin_only
async def cmd_gift(update, ctx):
    code, amt, uses = ctx.args[0].upper(), int(ctx.args[1]), int(ctx.args[2]) if len(ctx.args) > 2 else 1
    jset(f"gift:{code}", {"amount": amt, "uses": uses})
    await out(update, f"🎟 Code <code>{esc(code)}</code> = {money(amt)} • {uses} use(s)")


async def cmd_daily(update, ctx):
    if await guard(update):
        await daily(update)


async def cmd_redeem(update, ctx):
    if not await guard(update):
        return
    if ctx.args:
        return await do_redeem(update, ctx.args[0])
    ctx.user_data["st"] = "redeem"
    await update.effective_chat.send_message("🎟 Send your gift code:")


@admin_only
async def cmd_admin(update, ctx):
    await out(update, "🛡 <b>Admin Panel</b>\n\n" + stats_text().split("\n", 1)[1])
    await update.effective_chat.send_message("Choose an action 👇", reply_markup=admin_kb())


@admin_only
async def cmd_admin_old(update, ctx):
    users = int(redis.scard("users") or 0)
    orders = iget("seq:order")
    mode = "🧪 DEMO (no RC keys)" if MOCK else ("🧪 RC TEST server" if RC_TEST else "🟢 LIVE")
    await out(update,
              f"🛡 <b>Admin Panel</b>\nMode: {mode} • UPI gateway: {'on' if ZAP_ON else 'off'}\n"
              f"Users: {users} • Orders: {orders} • Revenue: {money(iget('rev:total'))}\n\n"
              "<b>Domains</b>\n/tlds — list prices\n/settld &lt;tld&gt; &lt;price/yr&gt; — add/update\n/deltld &lt;tld&gt;\n\n"
              "<b>Hosting</b>\n/plans — list\n/addplan &lt;key&gt; &lt;rc_plan_id&gt; &lt;price/month&gt; &lt;Name...&gt;\n"
              "/plandesc &lt;key&gt; &lt;text&gt;\n/delplan &lt;key&gt;\n\n"
              "<b>Users &amp; orders</b>\n/orders — last 15\n/order &lt;id&gt;\n/refund &lt;id&gt; — credit order amount to wallet\n"
              "/addbal &lt;uid&gt; &lt;amt&gt; (negative to deduct)\n/ban &lt;uid&gt; • /unban &lt;uid&gt;\n"
              "/reply &lt;uid&gt; &lt;text&gt;\n/broadcast &lt;text&gt;\n/rcbalance — reseller balance")


@admin_only
async def cmd_tlds(update, ctx):
    await out(update, "🌐 <b>TLD prices (per year)</b>\n" + "\n".join(f".{k} — {money(v)}" for k, v in get_tlds().items()))


@admin_only
async def cmd_settld(update, ctx):
    tld, price = ctx.args[0].lower().lstrip("."), int(ctx.args[1])
    t = get_tlds()
    t[tld] = price
    jset("cfg:tlds", t)
    await out(update, f"✅ .{tld} = {money(price)}/yr")


@admin_only
async def cmd_deltld(update, ctx):
    t = get_tlds()
    t.pop(ctx.args[0].lower().lstrip("."), None)
    jset("cfg:tlds", t)
    await out(update, "✅ Removed.")


@admin_only
async def cmd_plans(update, ctx):
    pl = get_plans()
    await out(update, "🖥 <b>Plans</b>\n" + ("\n".join(f"<code>{k}</code> — {esc(p['name'])} • RC id {esc(p['rc_id'])} • {money(p['price'])}/mo"
                                                         for k, p in pl.items()) or "None. Use /addplan"))


@admin_only
async def cmd_addplan(update, ctx):
    key, rc_id, price = ctx.args[0].lower(), ctx.args[1], int(ctx.args[2])
    name = " ".join(ctx.args[3:]) or key
    pl = get_plans()
    pl[key] = {"name": name, "rc_id": rc_id, "price": price, "desc": pl.get(key, {}).get("desc", "")}
    jset("cfg:plans", pl)
    await out(update, f"✅ Plan <code>{esc(key)}</code> saved.")


@admin_only
async def cmd_plandesc(update, ctx):
    pl = get_plans()
    pl[ctx.args[0].lower()]["desc"] = " ".join(ctx.args[1:])
    jset("cfg:plans", pl)
    await out(update, "✅ Saved.")


@admin_only
async def cmd_delplan(update, ctx):
    pl = get_plans()
    pl.pop(ctx.args[0].lower(), None)
    jset("cfg:plans", pl)
    await out(update, "✅ Removed.")


@admin_only
async def cmd_orders(update, ctx):
    lines = []
    for oid in list(redis.lrange("orders", 0, 14) or []):
        o = get_order(oid)
        if o:
            lines.append(f"#{o['id']} {esc(describe(o))} — {money(o['amount'])} — {STATUS.get(o['status'], o['status'])} — <code>{o['uid']}</code>")
    await out(update, "🧾 <b>Recent orders</b>\n" + ("\n".join(lines) or "None"))


@admin_only
async def cmd_order(update, ctx):
    o = get_order(ctx.args[0])
    await out(update, f"<pre>{esc(json.dumps(o, indent=1, ensure_ascii=False))}</pre>" if o else "Not found")


@admin_only
async def cmd_refund(update, ctx):
    o = get_order(ctx.args[0])
    if not o or o["status"] in ("failed", "cancel", "new") or o["kind"] == "topup":
        return await out(update, "Order not refundable.")
    redis.incrby(f"bal:{o['uid']}", o["amount"])
    o["status"] = "failed"
    save_order(o)
    await ctx.bot.send_message(o["uid"], f"💰 {money(o['amount'])} refunded to your wallet for order #{o['id']}.")
    await out(update, "✅ Refunded to wallet.")


@admin_only
async def cmd_addbal(update, ctx):
    uid, amt = int(ctx.args[0]), int(ctx.args[1])
    nb = redis.incrby(f"bal:{uid}", amt)
    await out(update, f"✅ New balance: {money(nb)}")
    try:
        await ctx.bot.send_message(uid, f"💰 Wallet updated: {'+' if amt >= 0 else ''}{money(amt)}. Balance: {money(nb)}")
    except Exception:
        pass


@admin_only
async def cmd_ban(update, ctx):
    redis.sadd("banned", ctx.args[0])
    await out(update, "🚫 Banned.")


@admin_only
async def cmd_unban(update, ctx):
    redis.srem("banned", ctx.args[0])
    await out(update, "✅ Unbanned.")


@admin_only
async def cmd_reply(update, ctx):
    uid = int(ctx.args[0])
    await ctx.bot.send_message(uid, "💬 <b>Support:</b>\n" + esc(" ".join(ctx.args[1:])), parse_mode=ParseMode.HTML)
    await out(update, "✅ Sent.")


@admin_only
async def cmd_broadcast(update, ctx):
    msg = " ".join(ctx.args)
    if not msg:
        return await out(update, "Usage: /broadcast your text")
    ok = bad = 0
    for u in list(redis.smembers("users") or []):
        try:
            await ctx.bot.send_message(int(u), msg)
            ok += 1
        except Exception:
            bad += 1
        await asyncio.sleep(0.05)
    await out(update, f"📢 Sent {ok}, failed {bad}")


@admin_only
async def cmd_rcbalance(update, ctx):
    if MOCK:
        return await out(update, "DEMO mode: no ResellerClub keys set.")
    j = await asyncio.to_thread(rc_request, "GET", "billing/reseller-balance.json", [])
    await out(update, f"<pre>{esc(json.dumps(j, indent=1))}</pre>")


async def on_error(update, ctx):
    log.error("handler error: %s", ctx.error, exc_info=ctx.error)
    try:
        if update and update.effective_chat:
            await update.effective_chat.send_message("⚠️ Something went wrong. Please try again. /start")
    except Exception:
        pass


# ======================= MAIN =======================
async def post_init(app):
    global LOOP, BOT
    global BOT_USERNAME
    LOOP, BOT = asyncio.get_running_loop(), app.bot
    BOT_USERNAME = (await app.bot.get_me()).username or ""
    app.bot_data["poller"] = asyncio.create_task(gw_poller(app))
    try:
        await app.bot.set_my_commands([("start", "Home"), ("search", "Search a domain"), ("daily", "Daily bonus"), ("redeem", "Redeem gift code"), ("help", "Help"), ("myid", "My Telegram ID")])
    except Exception as e:
        log.warning("set commands failed: %s", e)
    log.info("Mode: %s", "DEMO" if MOCK else ("RC TEST" if RC_TEST else "LIVE"))


def keep_alive():
    url = (os.environ.get("RENDER_EXTERNAL_URL") or BASE_URL or "").rstrip("/")
    if not url:
        return
    while True:
        time.sleep(240)
        try:
            urllib.request.urlopen(f"{url}/health", timeout=15).read()
        except Exception as e:
            log.warning("keep-alive failed: %s", e)


def run_bot():
    asyncio.set_event_loop(asyncio.new_event_loop())
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()
    cmds = {"start": start, "search": cmd_search, "help": cmd_help, "myid": cmd_myid, "admin": cmd_admin,
            "tlds": cmd_tlds, "settld": cmd_settld, "deltld": cmd_deltld, "plans": cmd_plans, "addplan": cmd_addplan,
            "plandesc": cmd_plandesc, "delplan": cmd_delplan, "orders": cmd_orders, "order": cmd_order,
            "refund": cmd_refund, "addbal": cmd_addbal, "ban": cmd_ban, "unban": cmd_unban, "reply": cmd_reply,
            "broadcast": cmd_broadcast, "rcbalance": cmd_rcbalance, "user": cmd_user, "gift": cmd_gift,
            "daily": cmd_daily, "redeem": cmd_redeem, "deployed": admin_only(cmd_deployed), "bundleplan": admin_only(cmd_bundleplan)}
    for name, fn in cmds.items():
        app.add_handler(CommandHandler(name, fn))
    app.add_error_handler(on_error)
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.Document.ALL, on_doc))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    log.info("Host bot started")
    app.run_polling(drop_pending_updates=True)


def main():
    threading.Thread(target=run_web, daemon=True).start()
    threading.Thread(target=keep_alive, daemon=True).start()
    while True:
        try:
            run_bot()
            break
        except Exception as e:
            log.error("bot crashed, restarting in 5s: %s", e, exc_info=e)
            time.sleep(5)


if __name__ == "__main__":
    main()
