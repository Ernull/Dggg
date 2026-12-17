"""
🚀 Nexus Extractor - PRO TELEGRAM BOT & WEB GATEWAY (FAST CONCURRENT + AUTO RETRY + PROXY COOLDOWN)
"""
import base64
import hashlib
import html
import io
import json
import logging
import os
import random
import re
import secrets
import threading
import time
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
from datetime import datetime, timedelta

import redis
import requests
import telebot
import urllib3
from aiohttp import web
from bs4 import BeautifulSoup
from telebot import types

# غیرفعال کردن هشدارهای SSL
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ================= Configuration =================
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
admin_ids_env = os.environ.get("ADMIN_IDS", "123456789")
ADMIN_IDS = [int(x.strip()) for x in admin_ids_env.split(",") if x.strip().isdigit()]

WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "https://your-domain.com").rstrip("/")
PORT = int(os.environ.get("PORT", "8080"))
REDIS_URL = os.environ.get(
    "REDIS_URL",
    "redis://default:DWYgsUKwUJTjTMQpasIEHBYVPEMMhoPt@altaria.proxy.rlwy.net:22748",
)
DEFAULT_PASSWORD = os.environ.get("DEFAULT_DIGIKALA_PASSWORD", "")

# تنظیمات سرعت و پایداری لاگین دسته‌ای
BULK_CONCURRENCY = int(os.environ.get("BULK_CONCURRENCY", "5"))
MAX_LOGIN_RETRIES = int(os.environ.get("MAX_LOGIN_RETRIES", "3"))
PROXY_COOLDOWN_SEC = 600  # قرنطینه ۱۰ دقیقه‌ای پروکسی‌های 403 یا تایم‌اوت

APP_SECRET_HEADER = "JetApp-Secure-Client"
JET_API_BASE = "https://api.digikalajet.ir"
JET_APP_ID = "08f293bd-0e29-4794-897c-a111b19da003"
CLEAN_ACCOUNTS_FILE = "clean_accounts.txt"

# اتصال امن با تایم‌اوت به دیتابیس ردیس
try:
    redis_client = redis.Redis.from_url(
        REDIS_URL,
        decode_responses=True,
        socket_connect_timeout=5,
        socket_timeout=5,
    )
except Exception as e:
    logging.error(f"Redis Init Error: {e}")
    redis_client = None

bot = telebot.TeleBot(TOKEN)
logging.basicConfig(format="%(asctime)s - %(message)s", level=logging.INFO)

# حافظه موقت ربات و مدیریت سلامت پروکسی‌ها
user_data = {}
user_proxies = {}
user_passwords = {}
bulk_pw_set_sessions = {}
user_export_prefs = {}
bulk_stop_events = {}
operators_cache = {}
operator_wizard_state = {}
bad_proxy_until = {}
proxy_lock = threading.Lock()
operator_lock = threading.RLock()
file_lock = threading.Lock()

BTN_OTP_LINK = "📲 ساخت لینک با OTP"
BTN_SET_ACC_PASSWORD = "🔑 رمزدار کردن حساب‌ها (OTP)"
BTN_CLEAN = "📦 دریافت حساب‌های بدون سفارش"
BTN_STATS = "📊 آمار لینک‌های ساخته شده"
BTN_PROXY = "🌐 تنظیم پروکسی"
BTN_PASSWORD = "🔐 تنظیم رمز عبور"
BTN_BULK_PHONES = "📋 لاگین دسته‌ای لیست شماره‌ها"
BTN_LINKS_ONLY = "🔗 لینک خروجی"
BTN_ADMIN = "⚙️ پنل مدیریت"

BTN_CHANGE_TARGET_PW = "🔄 تغییر رمز هدف"
BTN_SKIP_PHONE = "⏭ رد کردن شماره فعلی"
BTN_FINISH_PW_SET = "🏁 پایان رمزدار کردن"

MENU_BUTTONS = {
    BTN_OTP_LINK,
    BTN_SET_ACC_PASSWORD,
    BTN_CLEAN,
    BTN_STATS,
    BTN_PROXY,
    BTN_PASSWORD,
    BTN_BULK_PHONES,
    BTN_LINKS_ONLY,
    BTN_ADMIN,
}


# ================= Helper Functions =================
def generate_pkce():
    verifier = secrets.token_urlsafe(64)
    hashed = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(hashed).decode("ascii").rstrip("=")
    return verifier, challenge


def normalize_digits(text):
    """تبدیل اعداد فارسی و عربی به انگلیسی"""
    p2e = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
    return text.translate(p2e).strip()


def format_proxy(p_str):
    p_str = p_str.strip()
    if not p_str or p_str.startswith("#"):
        return None
    if not re.match(r"^(http|https|socks4|socks5)://", p_str):
        p_str = f"http://{p_str}"
    return p_str


def pick_healthy_proxy(proxies, exclude=None):
    """انتخاب پروکسی سالم خارج از قرنطینه و غیرتکراری در تلاش‌های مجدد"""
    if not proxies:
        return None
    exclude = exclude or set()
    now = time.monotonic()
    with proxy_lock:
        healthy = [
            p for p in proxies
            if p not in exclude and bad_proxy_until.get(p, 0.0) <= now
        ]
        if not healthy:
            healthy = [p for p in proxies if bad_proxy_until.get(p, 0.0) <= now]
        if not healthy:
            healthy = list(proxies)
        return random.choice(healthy)


def mark_proxy_bad(proxy_url, seconds=PROXY_COOLDOWN_SEC):
    if not proxy_url:
        return
    with proxy_lock:
        bad_proxy_until[proxy_url] = time.monotonic() + seconds

# ================= Persistent Proxy Pool & Operator RBAC =================
def load_global_proxies():
    """بارگذاری لیست پروکسی‌ها از Redis (پایدار پس از ریستارت)"""
    if redis_client:
        try:
            raw = redis_client.get("jet:proxies:global")
            if raw:
                plist = json.loads(raw)
                if isinstance(plist, list):
                    return plist
        except Exception as e:
            logging.error(f"Redis Load Proxies Error: {e}")
    return []


def save_global_proxies(proxies_list, chat_id=None):
    """ذخیره دائمی لیست پروکسی‌ها در حافظه و Redis"""
    clean_list = []
    seen = set()
    for p in proxies_list or []:
        fp = format_proxy(p)
        if fp and fp not in seen:
            seen.add(fp)
            clean_list.append(fp)
    if chat_id is not None:
        user_proxies[chat_id] = list(clean_list)
    user_proxies["__global__"] = list(clean_list)
    if redis_client:
        try:
            redis_client.set("jet:proxies:global", json.dumps(clean_list, ensure_ascii=False))
        except Exception as e:
            logging.error(f"Redis Save Proxies Error: {e}")
    return clean_list


def get_proxies_for_chat(chat_id):
    """دریافت پروکسی‌های فعال (ابتدا اختصاصی چت، سپس استخر عمومی Redis)"""
    if chat_id in user_proxies and user_proxies[chat_id]:
        return user_proxies[chat_id]
    if "__global__" in user_proxies and user_proxies["__global__"]:
        return user_proxies["__global__"]
    loaded = load_global_proxies()
    if loaded:
        user_proxies["__global__"] = loaded
    return loaded


def is_admin_user(user_id):
    return int(user_id) in ADMIN_IDS


def get_all_operators():
    """دریافت دیکشنری همه اپراتورها از Redis یا کش حافظه"""
    ops = {}
    if redis_client:
        try:
            raw_map = redis_client.hgetall("jet:operators") or {}
            for uid_str, val in raw_map.items():
                try:
                    ops[int(uid_str)] = json.loads(val)
                except Exception:
                    continue
            with operator_lock:
                operators_cache.clear()
                operators_cache.update(ops)
            return ops
        except Exception as e:
            logging.error(f"Redis Get Operators Error: {e}")
    with operator_lock:
        return dict(operators_cache)


def get_operator(user_id):
    uid = int(user_id)
    if redis_client:
        try:
            val = redis_client.hget("jet:operators", str(uid))
            if val:
                op = json.loads(val)
                with operator_lock:
                    operators_cache[uid] = op
                return op
            with operator_lock:
                operators_cache.pop(uid, None)
            return None
        except Exception:
            pass
    with operator_lock:
        return operators_cache.get(uid)


def save_operator(op_data):
    uid = int(op_data["user_id"])
    op_data["user_id"] = uid
    with operator_lock:
        operators_cache[uid] = op_data
    if redis_client:
        try:
            redis_client.hset("jet:operators", str(uid), json.dumps(op_data, ensure_ascii=False))
        except Exception as e:
            logging.error(f"Redis Save Operator Error: {e}")


def delete_operator(user_id):
    uid = int(user_id)
    with operator_lock:
        operators_cache.pop(uid, None)
    if redis_client:
        try:
            redis_client.hdel("jet:operators", str(uid))
        except Exception as e:
            logging.error(f"Redis Delete Operator Error: {e}")


def is_authorized_user(user_id):
    return is_admin_user(user_id) or (get_operator(user_id) is not None)


def has_permission(user_id, perm_key):
    if is_admin_user(user_id):
        return True
    op = get_operator(user_id)
    if not op:
        return False
    return bool((op.get("perms") or {}).get(perm_key, False))


def get_owner_name(user_id):
    if not user_id:
        return "ادمین"
    if is_admin_user(user_id):
        return "ادمین"
    op = get_operator(user_id)
    if op and op.get("name"):
        return op["name"]
    return f"اپراتور {user_id}"


def check_operator_quota(user_id):
    """بررسی سهمیه ایجاد لینک اپراتور؛ خروجی: (allowed, remaining_or_None, used, quota)"""
    if is_admin_user(user_id):
        return True, None, 0, 0
    op = get_operator(user_id)
    if not op:
        return False, 0, 0, 0
    quota = int(op.get("quota", 0) or 0)
    used = int(op.get("used", 0) or 0)
    if quota <= 0:
        return True, None, used, 0
    rem = max(0, quota - used)
    return (used < quota), rem, used, quota


def increment_operator_usage(user_id):
    """افزایش شمارنده لینک‌های ساخته‌شده توسط اپراتور"""
    if not user_id or is_admin_user(user_id):
        return
    with operator_lock:
        op = get_operator(user_id)
        if not op:
            return
        op["used"] = int(op.get("used", 0) or 0) + 1
        operators_cache[int(user_id)] = op
        if redis_client:
            try:
                redis_client.hset("jet:operators", str(int(user_id)), json.dumps(op, ensure_ascii=False))
            except Exception as e:
                logging.error(f"Redis Operator Usage Error: {e}")


def build_full_backup_json():
    """تهیه بکاپ کامل از تمام رکوردها، رمزها، سشن‌ها، اپراتورها، پروکسی‌ها و آمار Redis"""
    backup = {
        "backup_version": 2,
        "exported_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "bulk_accounts": {},
        "owner_links": {},
        "account_passwords": {},
        "session_backups": {},
        "active_sessions": {},
        "operators": {},
        "proxies": get_proxies_for_chat("__global__"),
        "stats": {},
    }
    if not redis_client:
        return backup

    backup["bulk_accounts"] = redis_client.hgetall("jet:bulk_accounts") or {}
    backup["account_passwords"] = redis_client.hgetall("jet:account_passwords") or {}
    backup["session_backups"] = redis_client.hgetall("jet:session_backups") or {}
    backup["operators"] = redis_client.hgetall("jet:operators") or {}
    backup["stats"] = {
        "created_links": redis_client.get("jet:stats:created_links") or "0",
        "skipped_ordered": redis_client.get("jet:stats:skipped_ordered") or "0",
    }

    for owner_key in redis_client.scan_iter("jet:owner_links:*", count=500):
        backup["owner_links"][owner_key] = redis_client.hgetall(owner_key) or {}

    for sess_key in redis_client.scan_iter("jet_session:*", count=500):
        val = redis_client.get(sess_key)
        ttl = redis_client.ttl(sess_key)
        if val is not None:
            backup["active_sessions"][sess_key] = {
                "value": val,
                "ttl": ttl if ttl and ttl > 0 else 30 * 24 * 3600,
            }

    return backup


def restore_full_backup_json(backup_data):
    """بازیابی کامل بکاپ JSON به Redis و حافظه ربات"""
    counts = {
        "bulk_accounts": 0,
        "owner_links": 0,
        "account_passwords": 0,
        "sessions": 0,
        "operators": 0,
        "proxies": 0,
    }
    if not isinstance(backup_data, dict):
        raise ValueError("ساختار فایل بکاپ معتبر نیست.")

    proxies = backup_data.get("proxies") or []
    if isinstance(proxies, list) and proxies:
        saved_p = save_global_proxies(proxies)
        counts["proxies"] = len(saved_p)

    if not redis_client:
        raise RuntimeError("اتصال به Redis برقرار نیست.")

    pipe = redis_client.pipeline()

    bulk_acc = backup_data.get("bulk_accounts") or {}
    if isinstance(bulk_acc, dict) and bulk_acc:
        for k, v in bulk_acc.items():
            pipe.hset("jet:bulk_accounts", k, v if isinstance(v, str) else json.dumps(v, ensure_ascii=False))
        counts["bulk_accounts"] = len(bulk_acc)

    owner_links = backup_data.get("owner_links") or {}
    if isinstance(owner_links, dict):
        for okey, omap in owner_links.items():
            if isinstance(omap, dict) and omap:
                for k, v in omap.items():
                    pipe.hset(okey, k, v if isinstance(v, str) else json.dumps(v, ensure_ascii=False))
                counts["owner_links"] += len(omap)

    acc_pws = backup_data.get("account_passwords") or {}
    if isinstance(acc_pws, dict) and acc_pws:
        for k, v in acc_pws.items():
            pipe.hset("jet:account_passwords", k, str(v))
        counts["account_passwords"] = len(acc_pws)

    sess_bkp = backup_data.get("session_backups") or {}
    if isinstance(sess_bkp, dict) and sess_bkp:
        for k, v in sess_bkp.items():
            sval = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
            pipe.hset("jet:session_backups", k, sval)
            pipe.setex(f"jet_session:{k}", 30 * 24 * 3600, sval)
        counts["sessions"] = len(sess_bkp)

    active_sess = backup_data.get("active_sessions") or {}
    if isinstance(active_sess, dict) and active_sess:
        for skey, sinfo in active_sess.items():
            if isinstance(sinfo, dict) and sinfo.get("value") is not None:
                ttl = int(sinfo.get("ttl") or (30 * 24 * 3600))
                pipe.setex(skey, max(60, ttl), sinfo["value"])
        counts["sessions"] = max(counts["sessions"], len(active_sess))

    ops = backup_data.get("operators") or {}
    if isinstance(ops, dict) and ops:
        for uid_str, val in ops.items():
            pipe.hset("jet:operators", str(uid_str), val if isinstance(val, str) else json.dumps(val, ensure_ascii=False))
        counts["operators"] = len(ops)

    stats = backup_data.get("stats") or {}
    if isinstance(stats, dict):
        if stats.get("created_links") is not None:
            pipe.set("jet:stats:created_links", str(stats["created_links"]))
        if stats.get("skipped_ordered") is not None:
            pipe.set("jet:stats:skipped_ordered", str(stats["skipped_ordered"]))

    pipe.execute()
    get_all_operators()
    return counts



def get_user_password(chat_id):
    if chat_id in user_passwords and user_passwords[chat_id]:
        return user_passwords[chat_id]
    if redis_client:
        try:
            val = redis_client.get(f"jet:password:{chat_id}")
            if val:
                user_passwords[chat_id] = val
                return val
        except Exception:
            pass
    return DEFAULT_PASSWORD


def set_user_password(chat_id, password):
    user_passwords[chat_id] = password
    if redis_client:
        try:
            if password:
                redis_client.set(f"jet:password:{chat_id}", password)
            else:
                redis_client.delete(f"jet:password:{chat_id}")
        except Exception as e:
            logging.error(f"Redis Password Save Error: {e}")


def extract_phone_list(raw_text):
    """استخراج شماره‌های موبایل ۱۱ رقمی معتبر بدون تکرار"""
    phones = []
    seen = set()
    for token in re.split(r"[\s,،;|]+", raw_text or ""):
        norm = normalize_digits(token)
        if norm.startswith("09") and len(norm) == 11 and norm.isdigit():
            if norm not in seen:
                seen.add(norm)
                phones.append(norm)
    return phones


def extract_pure_links():
    """استخراج فقط لینک‌های خروجی بدون متن یا اطلاعات اضافه از Redis یا فایل"""
    links = []
    seen = set()

    if redis_client:
        try:
            records = redis_client.hgetall("jet:bulk_accounts") or {}
            for _, val in records.items():
                try:
                    data = json.loads(val)
                    tok = (data.get("token") or "").strip()
                    link = (data.get("link") or "").strip()
                    if not link and tok:
                        link = f"{WEBHOOK_URL}/auth/{tok}"
                    if link and link not in seen:
                        seen.add(link)
                        links.append(link)
                except Exception:
                    continue
        except Exception as e:
            logging.error(f"Redis Pure Links Error: {e}")

    if not links and os.path.exists(CLEAN_ACCOUNTS_FILE):
        try:
            with open(CLEAN_ACCOUNTS_FILE, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                        link = (obj.get("link") or "").strip()
                        if link and link not in seen:
                            seen.add(link)
                            links.append(link)
                    except Exception:
                        m = re.search(r"https?://\S+", line)
                        if m and m.group(0) not in seen:
                            seen.add(m.group(0))
                            links.append(m.group(0))
        except Exception:
            pass

    return links


def deliver_pure_links(chat_id, is_admin=True):
    """ارسال صرفاً آدرس لینک‌ها (بدون توضیح یا متن اضافه)"""
    links = extract_pure_links()
    if not links:
        bot.send_message(chat_id, "—", reply_markup=get_main_keyboard(is_admin, user_id=chat_id))
        return

    pure_text = "\n".join(links)
    if len(pure_text) <= 3800:
        bot.send_message(chat_id, pure_text, reply_markup=get_main_keyboard(is_admin, user_id=chat_id))
    else:
        file_bytes = io.BytesIO((pure_text + "\n").encode("utf-8"))
        file_bytes.name = f"links_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
        bot.send_document(chat_id, file_bytes)

# ================= Advanced Link Export & Filtering =================
def save_account_password(phone, password):
    """ذخیره رمز عبور اختصاص‌یافته به هر شماره در Redis و بروزرسانی رکورد لینک در صورت وجود"""
    if not phone or not password or not redis_client:
        return
    try:
        redis_client.hset("jet:account_passwords", phone, password)
        raw = redis_client.hget("jet:bulk_accounts", phone)
        if raw:
            rec = json.loads(raw)
            rec["password"] = password
            redis_client.hset("jet:bulk_accounts", phone, json.dumps(rec, ensure_ascii=False))
    except Exception as e:
        logging.error(f"Redis Save Account Password Error: {e}")


def get_default_export_prefs():
    return {
        "include_text": False,
        "include_phone": False,
        "include_password": False,
        "include_date": False,
        "custom_header": "",
        "date_filter": "all",
        "date_from": "",
        "date_to": "",
        "owner_filter": "all",
    }


def get_user_export_prefs(chat_id):
    if chat_id not in user_export_prefs:
        user_export_prefs[chat_id] = get_default_export_prefs()
    return user_export_prefs[chat_id]


def load_all_link_records(owner_id=None):
    """بارگذاری رکوردهای لینک (کل سیستم یا فقط یک اپراتور/ادمین خاص با تفکیک دیتابیس)"""
    records_list = []
    seen_links = set()
    pw_map = {}
    target_owner = str(owner_id) if owner_id is not None and str(owner_id) != "all" else None

    if redis_client:
        try:
            pw_map = redis_client.hgetall("jet:account_passwords") or {}
        except Exception:
            pw_map = {}

        def _append_from_hash(hdata, enforce_owner=None):
            for phone_key, val in (hdata or {}).items():
                try:
                    data = json.loads(val)
                    rec_owner = str(data.get("owner_id") or "")
                    if enforce_owner is not None:
                        if enforce_owner == "__admin__":
                            if rec_owner and rec_owner.isdigit() and int(rec_owner) not in ADMIN_IDS:
                                continue
                        elif rec_owner != enforce_owner:
                            continue
                    phone = (data.get("phone") or phone_key or "").strip()
                    tok = (data.get("token") or "").strip()
                    link = (data.get("link") or "").strip()
                    if not link and tok:
                        link = f"{WEBHOOK_URL}/auth/{tok}"
                    if not link or link in seen_links:
                        continue
                    seen_links.add(link)
                    password = (data.get("password") or pw_map.get(phone) or "").strip()
                    created_at = (data.get("created_at") or "").strip()
                    records_list.append({
                        "phone": phone,
                        "link": link,
                        "password": password,
                        "created_at": created_at,
                        "owner_id": rec_owner,
                        "owner_name": data.get("owner_name") or ("ادمین" if not rec_owner else get_owner_name(int(rec_owner)) if rec_owner.isdigit() else rec_owner),
                    })
                except Exception:
                    continue

        try:
            if target_owner and target_owner != "__admin__":
                owner_records = redis_client.hgetall(f"jet:owner_links:{target_owner}") or {}
                _append_from_hash(owner_records, enforce_owner=None)
                bulk_records = redis_client.hgetall("jet:bulk_accounts") or {}
                _append_from_hash(bulk_records, enforce_owner=target_owner)
            else:
                bulk_records = redis_client.hgetall("jet:bulk_accounts") or {}
                _append_from_hash(bulk_records, enforce_owner=target_owner)
                if target_owner is None:
                    for okey in redis_client.scan_iter("jet:owner_links:*", count=500):
                        _append_from_hash(redis_client.hgetall(okey) or {}, enforce_owner=None)
        except Exception as e:
            logging.error(f"Redis Load Records Error: {e}")

    if os.path.exists(CLEAN_ACCOUNTS_FILE):
        try:
            with open(CLEAN_ACCOUNTS_FILE, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                        rec_owner = str(obj.get("owner_id") or "")
                        if target_owner is not None:
                            if target_owner == "__admin__":
                                if rec_owner and rec_owner.isdigit() and int(rec_owner) not in ADMIN_IDS:
                                    continue
                            elif rec_owner != target_owner:
                                continue
                        link = (obj.get("link") or "").strip()
                        if not link or link in seen_links:
                            continue
                        seen_links.add(link)
                        phone = (obj.get("phone") or "").strip()
                        password = (obj.get("password") or pw_map.get(phone) or "").strip()
                        created_at = (obj.get("created_at") or "").strip()
                        records_list.append({
                            "phone": phone,
                            "link": link,
                            "password": password,
                            "created_at": created_at,
                            "owner_id": rec_owner,
                            "owner_name": obj.get("owner_name") or "ادمین",
                        })
                    except Exception:
                        if target_owner is not None and target_owner != "__admin__":
                            continue
                        m = re.search(r"https?://\S+", line)
                        if m and m.group(0) not in seen_links:
                            seen_links.add(m.group(0))
                            records_list.append({
                                "phone": "",
                                "link": m.group(0),
                                "password": "",
                                "created_at": "",
                                "owner_id": "",
                                "owner_name": "ادمین",
                            })
        except Exception:
            pass

    records_list.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    return records_list


def parse_record_date(created_at_str):
    if not created_at_str:
        return None
    s = created_at_str.strip()[:10]
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except Exception:
        return None


def filter_records_by_date(records, prefs):
    """فیلتر کردن رکوردها بر اساس بازه یا تاریخ انتخاب‌شده"""
    df = prefs.get("date_filter", "all")
    if df == "all":
        return list(records)

    today = datetime.now().date()
    start_d = None
    end_d = None

    if df == "today":
        start_d = end_d = today
    elif df == "yesterday":
        start_d = end_d = today - timedelta(days=1)
    elif df == "last_3d":
        start_d = today - timedelta(days=2)
        end_d = today
    elif df == "last_7d":
        start_d = today - timedelta(days=6)
        end_d = today
    elif df == "last_30d":
        start_d = today - timedelta(days=29)
        end_d = today
    elif df == "single" and prefs.get("date_from"):
        try:
            start_d = end_d = datetime.strptime(prefs["date_from"], "%Y-%m-%d").date()
        except Exception:
            return list(records)
    elif df == "custom":
        try:
            if prefs.get("date_from"):
                start_d = datetime.strptime(prefs["date_from"], "%Y-%m-%d").date()
            if prefs.get("date_to"):
                end_d = datetime.strptime(prefs["date_to"], "%Y-%m-%d").date()
        except Exception:
            return list(records)

    filtered = []
    for r in records:
        rd = parse_record_date(r.get("created_at", ""))
        if rd is None:
            continue
        if start_d and rd < start_d:
            continue
        if end_d and rd > end_d:
            continue
        filtered.append(r)
    return filtered


def describe_date_filter(prefs):
    df = prefs.get("date_filter", "all")
    labels = {
        "all": "همه تاریخ‌ها",
        "today": "امروز",
        "yesterday": "دیروز",
        "last_3d": "۳ روز اخیر",
        "last_7d": "۷ روز اخیر",
        "last_30d": "۳۰ روز اخیر",
    }
    if df in labels:
        return labels[df]
    if df == "single" and prefs.get("date_from"):
        return f"تاریخ {prefs['date_from']}"
    if df == "custom":
        d1 = prefs.get("date_from") or "..."
        d2 = prefs.get("date_to") or "..."
        return f"{d1} تا {d2}" if d1 != d2 else f"تاریخ {d1}"
    return "همه تاریخ‌ها"


def format_export_output(records, prefs):
    """ساخت متن خروجی نهایی بر اساس تنظیمات (با متن/بدون متن، شماره، رمز، تاریخ، سرصفحه)"""
    inc_text = bool(prefs.get("include_text"))
    inc_phone = bool(prefs.get("include_phone"))
    inc_pw = bool(prefs.get("include_password"))
    inc_date = bool(prefs.get("include_date"))
    custom_header = (prefs.get("custom_header") or "").strip()

    lines = []
    if custom_header:
        lines.append(custom_header)
        if inc_text:
            lines.append("")

    if inc_text:
        date_label = describe_date_filter(prefs)
        lines.append(f"🔗 خروجی لینک‌ها (تعداد: {len(records)} | بازه: {date_label})")
        lines.append("──────────────────")
        for idx, rec in enumerate(records, 1):
            block = [f"{idx})"]
            if inc_phone:
                block.append(f"📱 شماره: {rec.get('phone') or '—'}")
            if inc_pw:
                block.append(f"🔑 رمز: {rec.get('password') or '—'}")
            if inc_date:
                block.append(f"🕒 تاریخ: {rec.get('created_at') or '—'}")
            block.append(f"🔗 لینک: {rec.get('link', '')}")
            block.append("──────────────────")
            lines.append("\n".join(block))
    else:
        for rec in records:
            parts = []
            if inc_phone:
                parts.append(rec.get("phone") or "-")
            if inc_pw:
                parts.append(rec.get("password") or "-")
            parts.append(rec.get("link", ""))
            if inc_date:
                parts.append(rec.get("created_at") or "-")
            lines.append(" | ".join(parts))

    return "\n".join(lines)


def build_export_csv_bytes(records, prefs):
    """ساخت فایل CSV با پشتیبانی کامل از فارسی در Excel (UTF-8 BOM)"""
    inc_phone = bool(prefs.get("include_phone"))
    inc_pw = bool(prefs.get("include_password"))
    inc_date = bool(prefs.get("include_date"))

    headers = []
    if inc_phone:
        headers.append("phone")
    if inc_pw:
        headers.append("password")
    headers.append("link")
    if inc_date:
        headers.append("created_at")

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(headers)
    for rec in records:
        row = []
        if inc_phone:
            row.append(rec.get("phone") or "")
        if inc_pw:
            row.append(rec.get("password") or "")
        row.append(rec.get("link") or "")
        if inc_date:
            row.append(rec.get("created_at") or "")
        writer.writerow(row)

    bio = io.BytesIO(buf.getvalue().encode("utf-8-sig"))
    bio.name = f"links_export_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    return bio


def build_export_preview(prefs):
    sample = {
        "phone": "09123456789",
        "password": "Pass@1234",
        "link": f"{WEBHOOK_URL}/auth/AbC123XyZ",
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    if prefs.get("include_text"):
        parts = []
        if prefs.get("include_phone"):
            parts.append(f"📱 شماره: {sample['phone']}")
        if prefs.get("include_password"):
            parts.append(f"🔑 رمز: {sample['password']}")
        if prefs.get("include_date"):
            parts.append(f"🕒 تاریخ: {sample['created_at']}")
        parts.append(f"🔗 لینک: {sample['link']}")
        return "\n".join(parts)
    parts = []
    if prefs.get("include_phone"):
        parts.append(sample["phone"])
    if prefs.get("include_password"):
        parts.append(sample["password"])
    parts.append(sample["link"])
    if prefs.get("include_date"):
        parts.append(sample["created_at"])
    return " | ".join(parts)


def _resolve_export_owner(chat_id, user_id=None):
    uid = user_id if user_id is not None else chat_id
    if not is_admin_user(uid):
        return str(uid)
    prefs = get_user_export_prefs(chat_id)
    of = prefs.get("owner_filter", "all")
    return None if of == "all" else of


def describe_owner_filter(owner_filter):
    if not owner_filter or owner_filter == "all":
        return "همه (ادمین + اپراتورها)"
    if owner_filter == "__admin__":
        return "فقط ادمین"
    if str(owner_filter).isdigit():
        return get_owner_name(int(owner_filter))
    return str(owner_filter)


def get_export_menu_text_and_markup(chat_id, user_id=None):
    uid = user_id if user_id is not None else chat_id
    is_adm = is_admin_user(uid)
    prefs = get_user_export_prefs(chat_id)
    eff_owner = _resolve_export_owner(chat_id, uid)
    all_recs = load_all_link_records(owner_id=eff_owner)
    matched = filter_records_by_date(all_recs, prefs)
    date_desc = describe_date_filter(prefs)
    owner_desc = describe_owner_filter(prefs.get("owner_filter", "all")) if is_adm else "لینک‌های من"
    preview = build_export_preview(prefs)
    custom_hdr = (prefs.get("custom_header") or "").strip()

    def _ico(flag):
        return "✅" if flag else "❌"

    text = (
        "🔗 <b>تنظیمات خروجی لینک‌ها</b>\n\n"
        f"👤 محدوده: <b>{html.escape(owner_desc)}</b>\n"
        f"📊 تعداد مطابق فیلتر: <b>{len(matched)}</b> از {len(all_recs)}\n"
        f"📅 فیلتر تاریخ: <b>{html.escape(date_desc)}</b>\n"
        + (f"📝 متن سرصفحه: <code>{html.escape(custom_hdr[:50])}</code>\n" if custom_hdr else "")
        + f"\n👁 <b>پیش‌نمایش هر مورد:</b>\n<code>{html.escape(preview)}</code>\n\n"
        "گزینه‌های دلخواه را فعال/غیرفعال کنید و روی روش ارسال بزنید:"
    )

    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        types.InlineKeyboardButton(f"{_ico(prefs['include_text'])} با متن / برچسب", callback_data="exp_tog_text"),
        types.InlineKeyboardButton(f"{_ico(prefs['include_phone'])} با شماره", callback_data="exp_tog_phone"),
    )
    markup.add(
        types.InlineKeyboardButton(f"{_ico(prefs['include_password'])} با رمز عبور", callback_data="exp_tog_pw"),
        types.InlineKeyboardButton(f"{_ico(prefs['include_date'])} با تاریخ", callback_data="exp_tog_date"),
    )
    markup.add(
        types.InlineKeyboardButton(f"📅 تاریخ: {date_desc}", callback_data="exp_date_menu"),
        types.InlineKeyboardButton("📝 متن دلخواه سرصفحه", callback_data="exp_custom_text"),
    )
    if is_adm:
        markup.add(
            types.InlineKeyboardButton(f"👤 فیلتر سازنده: {owner_desc}", callback_data="exp_owner_menu"),
        )
    markup.add(
        types.InlineKeyboardButton("⚡ فقط لینک خالص (سریع)", callback_data="exp_send_pure"),
    )
    markup.add(
        types.InlineKeyboardButton("📤 ارسال در چت", callback_data="exp_send_chat"),
        types.InlineKeyboardButton("📄 فایل TXT", callback_data="exp_send_txt"),
        types.InlineKeyboardButton("📊 فایل CSV", callback_data="exp_send_csv"),
    )
    return text, markup


def get_export_owner_markup():
    markup = types.InlineKeyboardMarkup(row_width=1)
    markup.add(
        types.InlineKeyboardButton("🌐 همه لینک‌ها (ادمین + اپراتورها)", callback_data="exp_own_all"),
        types.InlineKeyboardButton("👑 فقط لینک‌های ادمین", callback_data="exp_own___admin__"),
    )
    ops = get_all_operators()
    for uid, op in ops.items():
        cnt = len(load_all_link_records(owner_id=uid))
        label = f"👤 {op.get('name', uid)} ({cnt} لینک)"
        markup.add(types.InlineKeyboardButton(label, callback_data=f"exp_own_{uid}"))
    markup.add(types.InlineKeyboardButton("🔙 بازگشت به تنظیمات خروجی", callback_data="exp_back"))
    return markup


def get_export_date_markup(chat_id, user_id=None):
    eff_owner = _resolve_export_owner(chat_id, user_id)
    all_recs = load_all_link_records(owner_id=eff_owner)
    date_counts = {}
    for r in all_recs:
        d = parse_record_date(r.get("created_at", ""))
        if d:
            ds = d.strftime("%Y-%m-%d")
            date_counts[ds] = date_counts.get(ds, 0) + 1

    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        types.InlineKeyboardButton("📅 همه تاریخ‌ها", callback_data="exp_df_all"),
        types.InlineKeyboardButton("📅 امروز", callback_data="exp_df_today"),
    )
    markup.add(
        types.InlineKeyboardButton("📅 دیروز", callback_data="exp_df_yesterday"),
        types.InlineKeyboardButton("📅 ۳ روز اخیر", callback_data="exp_df_last_3d"),
    )
    markup.add(
        types.InlineKeyboardButton("📅 ۷ روز اخیر", callback_data="exp_df_last_7d"),
        types.InlineKeyboardButton("📅 ۳۰ روز اخیر", callback_data="exp_df_last_30d"),
    )
    # نمایش حداکثر ۶ تاریخ اخیر موجود در دیتابیس برای انتخاب تک‌کلیکی
    recent_dates = sorted(date_counts.keys(), reverse=True)[:6]
    row = []
    for ds in recent_dates:
        row.append(types.InlineKeyboardButton(f"📌 {ds} ({date_counts[ds]})", callback_data=f"exp_day_{ds}"))
        if len(row) == 2:
            markup.add(*row)
            row = []
    if row:
        markup.add(*row)

    markup.add(types.InlineKeyboardButton("🗓 وارد کردن تاریخ یا بازه دلخواه", callback_data="exp_df_custom"))
    markup.add(types.InlineKeyboardButton("🔙 بازگشت به تنظیمات خروجی", callback_data="exp_back"))
    return markup


def open_export_menu(chat_id, message_id=None, user_id=None):
    text, markup = get_export_menu_text_and_markup(chat_id, user_id=user_id)
    if message_id:
        try:
            bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                reply_markup=markup,
                parse_mode="HTML",
            )
            return
        except Exception:
            pass
    bot.send_message(chat_id, text, reply_markup=markup, parse_mode="HTML")


def deliver_custom_export(chat_id, mode="chat", is_admin=True, user_id=None):
    """ارسال خروجی لینک‌ها طبق تنظیمات، فیلتر تاریخ و تفکیک سازنده"""
    uid = user_id if user_id is not None else chat_id
    prefs = get_user_export_prefs(chat_id)
    eff_owner = _resolve_export_owner(chat_id, uid)
    all_recs = load_all_link_records(owner_id=eff_owner)
    matched = filter_records_by_date(all_recs, prefs)

    if not matched:
        bot.send_message(
            chat_id,
            f"❌ هیچ لینکی برای بازه «{describe_date_filter(prefs)}» یافت نشد.",
            reply_markup=get_main_keyboard(is_admin, user_id=uid),
        )
        return

    if mode == "pure":
        pure_text = "\n".join(r["link"] for r in matched if r.get("link"))
        if len(pure_text) <= 3800:
            bot.send_message(chat_id, pure_text, reply_markup=get_main_keyboard(is_admin, user_id=uid))
        else:
            file_bytes = io.BytesIO((pure_text + "\n").encode("utf-8"))
            file_bytes.name = f"pure_links_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
            bot.send_document(chat_id, file_bytes)
        return

    if mode == "csv":
        csv_file = build_export_csv_bytes(matched, prefs)
        bot.send_document(
            chat_id,
            csv_file,
            caption=f"📊 خروجی CSV ({len(matched)} لینک | {describe_date_filter(prefs)})",
        )
        return

    output_text = format_export_output(matched, prefs)
    if mode == "txt" or len(output_text) > 3800:
        file_bytes = io.BytesIO((output_text + "\n").encode("utf-8"))
        file_bytes.name = f"links_export_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
        bot.send_document(
            chat_id,
            file_bytes,
            caption=f"📄 خروجی لینک‌ها ({len(matched)} مورد | {describe_date_filter(prefs)})",
        )
    else:
        bot.send_message(chat_id, output_text, reply_markup=get_main_keyboard(is_admin, user_id=chat_id))



def extract_hidden_inputs(form):
    """استخراج فیلدهای مخفی فرم برای جلوگیری از رد شدن درخواست توسط Keycloak"""
    payload = {}
    if not form:
        return payload
    for inp in form.find_all("input", {"type": "hidden"}):
        name = inp.get("name")
        if name:
            payload[name] = inp.get("value", "")
    return payload


def extract_all_form_inputs(form):
    """استخراج تمام فیلدهای یک فرم (برای auto-submit-form)"""
    payload = {}
    if not form:
        return payload
    for inp in form.find_all("input"):
        name = inp.get("name")
        if name:
            payload[name] = inp.get("value", "")
    return payload


def extract_auth_code_from_url(url_str):
    """استخراج دقیق پارامتر code از query یا fragment بدون اشتباه گرفتن با session_code"""
    if not url_str:
        return None
    parsed = urllib.parse.urlparse(url_str)
    for part in (parsed.fragment, parsed.query):
        if part:
            qs = urllib.parse.parse_qs(part)
            if "code" in qs and qs["code"]:
                return qs["code"][0]
    match = re.search(r"(?:^|[?&#])code=([^&#\"'\s<>]+)", url_str)
    return urllib.parse.unquote(match.group(1)) if match else None


def extract_html_error(html_text):
    """استخراج پیام خطای صفحه Keycloak در صورت عدم ورود موفق"""
    try:
        soup = BeautifulSoup(html_text, "html.parser")
        for selector in (
            ".kc-feedback-text",
            ".alert-error",
            '[id*="error"]',
            '[class*="error"]',
            ".input-error",
        ):
            el = soup.select_one(selector)
            if el and el.get_text(strip=True):
                return el.get_text(" ", strip=True)[:250]
        title = soup.title.get_text(strip=True) if soup.title else ""
        return title[:150] if title else ""
    except Exception:
        return ""


def follow_oidc_redirects_for_code(session, initial_res, logs):
    """دنبال کردن ریدایرکت‌های HTTP و فرم‌های خودکار JS تا دریافت auth_code"""
    auth_code = None
    curr_res = initial_res
    for hop in range(6):
        loc = curr_res.headers.get("Location")
        if loc:
            logs.append(f"↪️ Redirect #{hop + 1}: {loc[:120]}")
            auth_code = extract_auth_code_from_url(loc)
            if auth_code:
                break
            next_url = urllib.parse.urljoin(curr_res.url, loc)
            curr_res = session.get(next_url, allow_redirects=False, timeout=(10, 18))
            logs.append(f"▶️ Follow Redirect #{hop + 1} | Status: {curr_res.status_code}")
            continue

        if curr_res.status_code == 200:
            soup_step = BeautifulSoup(curr_res.text, "html.parser")
            auto_form = soup_step.find("form", {"id": "auto-submit-form"})
            if not auto_form and ".submit()" in curr_res.text:
                auto_form = soup_step.find("form")

            if auto_form and auto_form.get("action"):
                auto_action = urllib.parse.urljoin(
                    curr_res.url,
                    auto_form.get("action").replace("&amp;", "&"),
                )
                auto_method = (auto_form.get("method") or "post").lower()
                auto_payload = extract_all_form_inputs(auto_form)
                session.headers.update({"Referer": curr_res.url})
                if auto_method == "get":
                    curr_res = session.get(auto_action, params=auto_payload, allow_redirects=False, timeout=(10, 18))
                else:
                    curr_res = session.post(auto_action, data=auto_payload, allow_redirects=False, timeout=(10, 18))
                logs.append(f"↪️ Auto-Submit Form #{hop + 1} ({auto_method.upper()}) | Status: {curr_res.status_code}")
                continue

        break

    if not auth_code:
        auth_code = extract_auth_code_from_url(curr_res.url)

    if not auth_code and curr_res.status_code == 200:
        sso_match = re.search(r'(?:sso-redirect|accounts\.digikala\.com/personal)[^"\'\s<>]+', curr_res.text)
        if sso_match:
            auth_code = extract_auth_code_from_url(sso_match.group(0))

    return auth_code, curr_res


def get_main_keyboard(is_admin=False, user_id=None):
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    if is_admin or (user_id is not None and is_admin_user(user_id)):
        markup.add(types.KeyboardButton(BTN_OTP_LINK), types.KeyboardButton(BTN_SET_ACC_PASSWORD))
        markup.add(types.KeyboardButton(BTN_PASSWORD), types.KeyboardButton(BTN_BULK_PHONES))
        markup.add(types.KeyboardButton(BTN_CLEAN), types.KeyboardButton(BTN_STATS))
        markup.add(types.KeyboardButton(BTN_LINKS_ONLY), types.KeyboardButton(BTN_PROXY))
        markup.add(types.KeyboardButton(BTN_ADMIN))
        return markup

    # کیبورد اختصاصی اپراتور بر اساس دسترسی‌های مجاز
    row1 = []
    if user_id is None or has_permission(user_id, "otp_link"):
        row1.append(types.KeyboardButton(BTN_OTP_LINK))
    if user_id is None or has_permission(user_id, "set_pw"):
        row1.append(types.KeyboardButton(BTN_SET_ACC_PASSWORD))
    if row1:
        markup.add(*row1)
    if user_id is not None and has_permission(user_id, "bulk_login"):
        markup.add(types.KeyboardButton(BTN_PASSWORD), types.KeyboardButton(BTN_BULK_PHONES))
    markup.add(types.KeyboardButton(BTN_LINKS_ONLY), types.KeyboardButton(BTN_STATS))
    return markup


def get_pw_set_keyboard(include_skip=False):
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    if include_skip:
        markup.add(types.KeyboardButton(BTN_SKIP_PHONE))
    markup.add(
        types.KeyboardButton(BTN_CHANGE_TARGET_PW),
        types.KeyboardButton(BTN_FINISH_PW_SET),
    )
    return markup


def get_admin_inline_markup():
    markup = types.InlineKeyboardMarkup(row_width=1)
    markup.add(
        types.InlineKeyboardButton("📊 بروزرسانی آمار لینک‌ها", callback_data="adm_stats"),
        types.InlineKeyboardButton("👥 مدیریت اپراتورها و سهمیه", callback_data="adm_operators"),
        types.InlineKeyboardButton("🌐 مدیریت پروکسی‌ها", callback_data="adm_proxy_panel"),
        types.InlineKeyboardButton("💾 بکاپ کامل دیتابیس (JSON)", callback_data="adm_backup"),
        types.InlineKeyboardButton("📥 بازیابی بکاپ (Restore)", callback_data="adm_restore"),
        types.InlineKeyboardButton("📲 ساخت لینک با OTP", callback_data="adm_otp_link"),
        types.InlineKeyboardButton("🔑 رمزدار کردن حساب‌ها (OTP)", callback_data="adm_set_acc_password"),
        types.InlineKeyboardButton("🔐 تنظیم رمز عبور", callback_data="adm_set_password"),
        types.InlineKeyboardButton("📋 لاگین دسته‌ای لیست شماره‌ها", callback_data="adm_bulk_phones"),
        types.InlineKeyboardButton("🔗 لینک خروجی (پیشرفته)", callback_data="adm_pure_links"),
        types.InlineKeyboardButton("📦 دریافت فایل حساب‌های بدون سفارش", callback_data="adm_export_clean"),
    )
    return markup


def get_link_stats(chat_id=None):
    """محاسبه آمار دقیق لینک‌ها و اکانت‌های ذخیره‌شده"""
    now = time.monotonic()
    plist = get_proxies_for_chat(chat_id) if chat_id else get_proxies_for_chat('__global__')
    with proxy_lock:
        active_proxies = sum(1 for p in plist if bad_proxy_until.get(p, 0.0) <= now)

    stats = {
        "redis_ok": False,
        "bulk_links": 0,
        "active_sessions": 0,
        "total_created_counter": 0,
        "skipped_ordered_counter": 0,
        "clean_file_count": 0,
        "proxy_count": len(plist),
        "healthy_proxy_count": active_proxies,
        "has_password": bool(get_user_password(chat_id)) if chat_id else bool(DEFAULT_PASSWORD),
    }

    if os.path.exists(CLEAN_ACCOUNTS_FILE):
        try:
            with open(CLEAN_ACCOUNTS_FILE, "r", encoding="utf-8") as f:
                stats["clean_file_count"] = sum(1 for line in f if line.strip())
        except Exception:
            pass

    if redis_client:
        try:
            redis_client.ping()
            stats["redis_ok"] = True
            stats["bulk_links"] = redis_client.hlen("jet:bulk_accounts") or 0
            stats["active_sessions"] = sum(1 for _ in redis_client.scan_iter("jet_session:*", count=500))
            created_raw = redis_client.get("jet:stats:created_links")
            skipped_raw = redis_client.get("jet:stats:skipped_ordered")
            stats["total_created_counter"] = int(created_raw) if created_raw and str(created_raw).isdigit() else stats["bulk_links"]
            stats["skipped_ordered_counter"] = int(skipped_raw) if skipped_raw and str(skipped_raw).isdigit() else 0
        except Exception as e:
            logging.error(f"Redis Stats Error: {e}")

    return stats


def format_stats_message(chat_id=None):
    s = get_link_stats(chat_id)
    redis_status = "🟢 متصل" if s["redis_ok"] else "🔴 قطع"
    pw_status = "✅ تنظیم شده" if s["has_password"] else "❌ تنظیم نشده"
    return (
        "📊 <b>آمار لینک‌ها و وضعیت سیستم Nexus</b>\n\n"
        f"• وضعیت دیتابیس Redis: {redis_status}\n"
        f"• وضعیت رمز عبور: {pw_status}\n"
        f"• لینک‌های سالم ذخیره‌شده: <b>{s['bulk_links']}</b>\n"
        f"• سشن‌های فعال فعلی: <b>{s['active_sessions']}</b>\n"
        f"• کل لینک‌های ساخته‌شده (ثبت‌شده): <b>{s['total_created_counter']}</b>\n"
        f"• اکانت‌های خریددارِ رد شده (ذخیره‌نشده): <b>{s['skipped_ordered_counter']}</b>\n"
        f"• تعداد رکورد فایل متنی بدون سفارش: <b>{s['clean_file_count']}</b>\n"
        f"• پروکسی‌های سالم / کل: <b>{s['healthy_proxy_count']} / {s['proxy_count']}</b>\n\n"
        f"🕒 بروزرسانی: <code>{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</code>"
    )

def format_operator_stats_message(user_id):
    op = get_operator(user_id) or {}
    my_links = load_all_link_records(owner_id=user_id)
    quota = int(op.get("quota", 0) or 0)
    used = int(op.get("used", 0) or 0)
    quota_str = "نامحدود ♾" if quota <= 0 else f"{used} / {quota} (باقی‌مانده: {max(0, quota - used)})"
    perms = op.get("perms") or {}
    perm_list = []
    if perms.get("otp_link"):
        perm_list.append("📲 ساخت لینک با OTP")
    if perms.get("set_pw"):
        perm_list.append("🔑 رمزدار کردن با OTP")
    if perms.get("bulk_login"):
        perm_list.append("📋 لاگین دسته‌ای")
    return (
        f"👤 <b>وضعیت پنل اپراتور ({html.escape(op.get('name') or str(user_id))})</b>\n\n"
        f"• سهمیه ایجاد لینک: <b>{quota_str}</b>\n"
        f"• تعداد لینک‌های ذخیره‌شده شما: <b>{len(my_links)}</b>\n"
        f"• دسترسی‌ها: {', '.join(perm_list) if perm_list else 'ندارد'}\n"
        f"🕒 بروزرسانی: <code>{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</code>"
    )



def send_final_file(chat_id, status_message, logs, extracted_data=None, is_admin=False):
    try:
        bot.send_message(chat_id, status_message, reply_markup=get_main_keyboard(is_admin, user_id=chat_id))
        report_text = "\n".join(logs)
        if extracted_data:
            report_text += "\n\n====== [ اطلاعات خروجی ] ======\n"
            report_text += json.dumps(extracted_data, ensure_ascii=False, indent=4)

        file_obj = io.BytesIO(report_text.encode("utf-8"))
        file_obj.name = f"Nexus_Report_{int(time.time())}.txt"
        bot.send_document(chat_id, file_obj, caption="📄 فایل لاگ و دیتای نشست")
    except Exception as e:
        bot.send_message(chat_id, f"❌ خطا در ارسال فایل لاگ: {str(e)}")


def finalize_authenticated_session(chat_id, phone, session, verifier, redirect_uri, auth_code, logs, is_admin=True, password="", owner_id=None):
    """تبادل auth_code با توکن، استعلام سوابق خرید و ذخیره اکانت بدون سفارش"""
    token_data = {
        "code": auth_code,
        "grant_type": "authorization_code",
        "client_id": "digikala-web-public",
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
    }
    res_token = session.post(
        "https://auth.digikala.com/realms/dk-group/protocol/openid-connect/token",
        data=token_data,
        timeout=(10, 18),
    )
    logs.append(f"◀️ Token Exchange | Status: {res_token.status_code}")

    if res_token.status_code != 200:
        logs.append(f"❌ Token Error Body: {res_token.text[:400]}")
        send_final_file(chat_id, "❌ خطا در دریافت توکن نهایی از سرور دیجی‌کالا.", logs, is_admin=is_admin)
        return

    tokens = res_token.json()
    access_token = tokens.get("access_token")
    refresh_token = tokens.get("refresh_token")

    session.cookies.set("Digikala:User:Token:v2", access_token, domain=".api.digikala.com", path="/", secure=True)
    if refresh_token:
        session.cookies.set("Digikala:User:Refresh:Token:v2", refresh_token, domain=".api.digikala.com", path="/v1/user/", secure=True)

    total_orders, jet_token, jet_refresh = check_purchase_history(session, access_token, logs)

    if total_orders is None:
        logs.append("⛔ به دلیل خطا در بررسی سابقه خرید، اکانت ذخیره نشد.")
        send_final_file(
            chat_id,
            "⚠️ ورود انجام شد اما بررسی سابقه خرید با خطا مواجه شد؛ بنابراین برای اطمینان این اکانت ذخیره نشد.",
            logs,
            is_admin=is_admin,
        )
        return

    if total_orders > 0:
        logs.append(f"🚫 اکانت دارای {total_orders} سفارش است -> ذخیره نشد.")
        if redis_client:
            try:
                redis_client.incr("jet:stats:skipped_ordered")
            except Exception:
                pass
        send_final_file(
            chat_id,
            f"🚫 این اکانت دارای {total_orders} سابقه خرید است و طبق تنظیمات ذخیره نشد.",
            logs,
            is_admin=is_admin,
        )
        return

    extension_cookies = []
    for cookie in session.cookies:
        extension_cookies.append({
            "domain": cookie.domain,
            "hostOnly": not cookie.domain.startswith("."),
            "httpOnly": "HttpOnly" in cookie._rest if cookie._rest else False,
            "name": cookie.name,
            "path": cookie.path,
            "sameSite": "lax",
            "secure": cookie.secure or True,
            "session": cookie.expires is None,
            "storeId": "0",
            "value": cookie.value,
            "expirationDate": int(time.time()) + (30 * 24 * 60 * 60),
        })

    origins = []
    if jet_token:
        dknow_user = {"token": jet_token}
        if jet_refresh:
            dknow_user["refreshToken"] = jet_refresh
        origins.append({
            "origin": "https://www.digikalajet.com",
            "localStorage": [
                {
                    "name": "persist:DKNow",
                    "value": json.dumps(
                        {"user": json.dumps(dknow_user, ensure_ascii=False)},
                        ensure_ascii=False,
                    ),
                }
            ],
        })

    final_json = {"cookies": extension_cookies, "origins": origins}
    final_json_str = json.dumps(final_json, ensure_ascii=False)
    session_token = secrets.token_urlsafe(14)
    generated_link = f"{WEBHOOK_URL}/auth/{session_token}"

    if redis_client:
        try:
            pipe = redis_client.pipeline()
            pipe.setex(f"jet_session:{session_token}", 30 * 24 * 3600, final_json_str)
            pipe.hset("jet:session_backups", session_token, final_json_str)
            created_now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            saved_pw = password or ""
            if not saved_pw:
                try:
                    saved_pw = redis_client.hget("jet:account_passwords", phone) or ""
                except Exception:
                    saved_pw = ""
            eff_owner = owner_id if owner_id is not None else chat_id
            record = {
                "phone": phone,
                "token": session_token,
                "link": generated_link,
                "password": saved_pw,
                "owner_id": str(eff_owner),
                "owner_name": get_owner_name(eff_owner),
                "name": "کاربر دیجی‌کالا",
                "created_at": created_now,
                "data": final_json,
            }
            rec_json = json.dumps(record, ensure_ascii=False)
            pipe.hset("jet:bulk_accounts", phone, rec_json)
            pipe.hset(f"jet:owner_links:{eff_owner}", phone, rec_json)
            pipe.incr("jet:stats:created_links")
            pipe.execute()
            increment_operator_usage(eff_owner)
            order_status_text = f"✅ اکانت بدون سفارش (0 خرید) است و ذخیره شد.\n🔗 لینک ورود: {generated_link}"
        except Exception as e:
            logs.append(f"❌ خطای ردیس: {e}")
            order_status_text = "⚠️ اکانت بدون سفارش است اما ذخیره در ردیس با خطا مواجه شد."
    else:
        order_status_text = "⚠️ اکانت بدون سفارش است (ردیس متصل نیست)."

    with file_lock:
        try:
            with open(CLEAN_ACCOUNTS_FILE, "a", encoding="utf-8") as f:
                _eff_o = owner_id if owner_id is not None else (chat_id if 'chat_id' in locals() else (ADMIN_IDS[0] if ADMIN_IDS else 0))
                f.write(
                    f"{json.dumps({'phone': phone, 'link': generated_link, 'password': password or '', 'owner_id': str(_eff_o), 'owner_name': get_owner_name(_eff_o), 'created_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'), 'data': final_json}, ensure_ascii=False)}\n"
                )
        except Exception:
            pass

    payload = {
        "phone": phone,
        "name": "کاربر دیجی‌کالا",
        "orders_count": 0,
        "link": generated_link,
        "data": final_json,
    }
    final_message = f"✅ ورود موفقیت‌آمیز بود!\n\n🛍 {order_status_text}\n\nفایل دیتای کاربر در حال ارسال است..."
    send_final_file(chat_id, final_message, logs, payload, is_admin=is_admin)


def _attempt_single_password_check(phone, password, proxy_url, logs, owner_id=None):
    """یک تلاش منفرد روی یک پروکسی مشخص؛ خروجی: (status, info, data, retryable_proxy)"""
    session = requests.Session()
    if proxy_url:
        session.proxies = {"http": proxy_url, "https": proxy_url}
        logs.append(f"[{phone}] 🌐 Proxy: {proxy_url}")

    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "fa,en-US;q=0.7,en;q=0.3",
        "Connection": "keep-alive",
        "Referer": "https://www.digikala.com/",
    })

    verifier, challenge = generate_pkce()
    nonce = secrets.token_urlsafe(16)
    state = secrets.token_urlsafe(16)
    redirect_uri = "https://www.digikala.com/sso-redirect/?back-url=%2Fprofile%2F"

    auth_url = (
        "https://auth.digikala.com/realms/dk-group/protocol/openid-connect/auth"
        f"?client_id=digikala-web-public&redirect_uri={urllib.parse.quote(redirect_uri)}"
        f"&response_mode=fragment&response_type=code&scope=openid&nonce={nonce}&state={state}"
        f"&code_challenge={challenge}&code_challenge_method=S256"
    )

    try:
        res = session.get(auth_url, timeout=(10, 18))
    except requests.RequestException as exc:
        return "error", f"خطای شبکه در اتصال اولیه ({type(exc).__name__})", None, True

    if res.status_code in (403, 429, 502, 503, 504):
        return "error", f"بلاک یا خطای سرور احراز هویت (HTTP {res.status_code})", None, True
    if res.status_code != 200:
        return "error", f"خطای دریافت صفحه احراز هویت (HTTP {res.status_code})", None, False

    soup = BeautifulSoup(res.text, "html.parser")
    form = soup.find("form")
    if not form or not form.get("action"):
        return "error", "فرم شماره موبایل یافت نشد", None, True

    action_url = urllib.parse.urljoin(res.url, form.get("action").replace("&amp;", "&"))
    phone_payload = extract_hidden_inputs(form)
    phone_payload.update({"username": phone, "rememberMe": "on"})
    session.headers.update({"Referer": res.url})

    try:
        res = session.post(action_url, data=phone_payload, timeout=(10, 18))
    except requests.RequestException as exc:
        return "error", f"خطای شبکه هنگام ارسال شماره ({type(exc).__name__})", None, True

    if res.status_code in (403, 429, 502, 503, 504):
        return "error", f"بلاک موقت هنگام ارسال شماره (HTTP {res.status_code})", None, True

    soup = BeautifulSoup(res.text, "html.parser")
    form_pw = soup.find("form", {"id": "dk-form-login"}) or soup.find("form")
    pw_input = soup.find("input", {"name": "password"}) or soup.find("input", {"type": "password"})

    if not form_pw or not pw_input or not form_pw.get("action"):
        return "no_password_form", "فرم رمز عبور نمایش داده نشد (احتمالاً نیاز به OTP دارد)", None, False

    pw_action = urllib.parse.urljoin(res.url, form_pw.get("action").replace("&amp;", "&"))
    pw_payload = extract_all_form_inputs(form_pw)
    pw_payload[pw_input.get("name") or "password"] = password
    session.headers.update({"Referer": res.url})

    try:
        pw_res = session.post(pw_action, data=pw_payload, allow_redirects=False, timeout=(10, 18))
        auth_code, curr_res = follow_oidc_redirects_for_code(session, pw_res, logs)
    except requests.RequestException as exc:
        return "error", f"خطای شبکه هنگام تایید رمز ({type(exc).__name__})", None, True

    if not auth_code:
        if curr_res.status_code in (403, 429, 502, 503, 504):
            return "error", f"بلاک WAF در مرحله رمز (HTTP {curr_res.status_code})", None, True
        err_txt = extract_html_error(curr_res.text) if curr_res.status_code == 200 else f"HTTP {curr_res.status_code}"
        return "auth_failed", err_txt or "رمز اشتباه یا کد OIDC دریافت نشد", None, False

    token_data = {
        "code": auth_code,
        "grant_type": "authorization_code",
        "client_id": "digikala-web-public",
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
    }
    try:
        res_token = session.post(
            "https://auth.digikala.com/realms/dk-group/protocol/openid-connect/token",
            data=token_data,
            timeout=(10, 18),
        )
    except requests.RequestException as exc:
        return "error", f"خطای شبکه در دریافت توکن ({type(exc).__name__})", None, True

    if res_token.status_code in (403, 429, 502, 503, 504):
        return "error", f"بلاک در دریافت توکن (HTTP {res_token.status_code})", None, True
    if res_token.status_code != 200:
        return "error", f"خطا در دریافت توکن (HTTP {res_token.status_code})", None, False

    tokens = res_token.json()
    access_token = tokens.get("access_token")
    refresh_token = tokens.get("refresh_token")
    if not access_token:
        return "error", "access_token خالی بود", None, False

    session.cookies.set("Digikala:User:Token:v2", access_token, domain=".api.digikala.com", path="/", secure=True)
    if refresh_token:
        session.cookies.set("Digikala:User:Refresh:Token:v2", refresh_token, domain=".api.digikala.com", path="/v1/user/", secure=True)

    total_orders, jet_token, jet_refresh = check_purchase_history(session, access_token, logs)
    if total_orders is None:
        return "error", "خطا در استعلام سابقه خرید (احتمال بلاک IP پروکسی)", None, True
    if total_orders > 0:
        return "ordered", f"دارای {total_orders} سفارش", None, False

    extension_cookies = [
        {
            "domain": c.domain,
            "hostOnly": not c.domain.startswith("."),
            "httpOnly": "HttpOnly" in c._rest if c._rest else False,
            "name": c.name,
            "path": c.path,
            "sameSite": "lax",
            "secure": c.secure or True,
            "session": c.expires is None,
            "storeId": "0",
            "value": c.value,
            "expirationDate": int(time.time()) + (30 * 24 * 60 * 60),
        }
        for c in session.cookies
    ]

    origins = []
    if jet_token:
        dknow_user = {"token": jet_token}
        if jet_refresh:
            dknow_user["refreshToken"] = jet_refresh
        origins.append({
            "origin": "https://www.digikalajet.com",
            "localStorage": [
                {
                    "name": "persist:DKNow",
                    "value": json.dumps({"user": json.dumps(dknow_user, ensure_ascii=False)}, ensure_ascii=False),
                }
            ],
        })

    final_json = {"cookies": extension_cookies, "origins": origins}
    final_json_str = json.dumps(final_json, ensure_ascii=False)
    session_token = secrets.token_urlsafe(14)
    generated_link = f"{WEBHOOK_URL}/auth/{session_token}"

    if redis_client:
        pipe = redis_client.pipeline()
        pipe.setex(f"jet_session:{session_token}", 30 * 24 * 3600, final_json_str)
        pipe.hset("jet:session_backups", session_token, final_json_str)
        eff_owner = owner_id if owner_id is not None else (ADMIN_IDS[0] if ADMIN_IDS else 0)
        record = {
            "phone": phone,
            "token": session_token,
            "link": generated_link,
            "password": password or "",
            "owner_id": str(eff_owner),
            "owner_name": get_owner_name(eff_owner),
            "name": "کاربر دیجی‌کالا",
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "data": final_json,
        }
        rec_json = json.dumps(record, ensure_ascii=False)
        pipe.hset("jet:bulk_accounts", phone, rec_json)
        pipe.hset(f"jet:owner_links:{eff_owner}", phone, rec_json)
        pipe.incr("jet:stats:created_links")
        pipe.execute()
        increment_operator_usage(eff_owner)

    with file_lock:
        try:
            with open(CLEAN_ACCOUNTS_FILE, "a", encoding="utf-8") as f:
                _eff_o = owner_id if owner_id is not None else (chat_id if 'chat_id' in locals() else (ADMIN_IDS[0] if ADMIN_IDS else 0))
                f.write(
                    f"{json.dumps({'phone': phone, 'link': generated_link, 'password': password or '', 'owner_id': str(_eff_o), 'owner_name': get_owner_name(_eff_o), 'created_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'), 'data': final_json}, ensure_ascii=False)}\n"
                )
        except Exception:
            pass

    return "clean", generated_link, final_json, False


def run_single_password_check(phone, password, proxies, logs, owner_id=None):
    """اجرای لاگین با رمز عبور همراه با قرنطینه پروکسی‌های بد و تلاش مجدد خودکار"""
    tried_proxies = set()
    last_status, last_info, last_data = "error", "خطای نامشخص", None

    for attempt in range(1, MAX_LOGIN_RETRIES + 1):
        proxy_url = pick_healthy_proxy(proxies, exclude=tried_proxies)
        if proxy_url:
            tried_proxies.add(proxy_url)

        status, info, data, retryable_proxy = _attempt_single_password_check(
            phone, password, proxy_url, logs, owner_id=owner_id
        )
        last_status, last_info, last_data = status, info, data

        if not retryable_proxy:
            return status, info, data

        mark_proxy_bad(proxy_url)
        if attempt < MAX_LOGIN_RETRIES:
            logs.append(f"[{phone}] 🔁 تلاش مجدد ({attempt + 1}/{MAX_LOGIN_RETRIES}) با پروکسی سالم جدید پس از: {info}")
            time.sleep(0.35)

    return last_status, last_info, last_data


def build_jet_headers(jet_token=None):
    """ساخت هدرهای استاندارد دیجی‌کالاجت مطابق jet_cleaner.py"""
    cid = "FINGERPRINTV2-" + uuid.uuid4().hex
    hdrs = {
        "Accept": "application/json, text/plain, */*",
        "X-Request-UUID": str(uuid.uuid4()),
        "ClientId": cid,
        "clientid-v2": cid,
        "ClientOs": "Android",
        "Client": "mobile",
        "platform-sso-disable-prod": "1",
        "session": f"{uuid.uuid4()}-V3*{int(time.time())}",
        "app-id": JET_APP_ID,
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/137.0.0.0 Mobile Safari/537.36",
        "Origin": "https://www.digikalajet.com",
        "Referer": "https://www.digikalajet.com/",
    }
    if jet_token:
        hdrs["Authorization"] = jet_token
    return hdrs


def count_orders_payload(payload):
    """تعداد کل سفارش‌ها با هر وضعیتی (تحویل‌شده، در جریان یا لغوشده) مطابق jet_cleaner.py"""
    if not isinstance(payload, dict):
        return 0
    data_obj = payload.get("data") or {}
    total = (data_obj.get("pager") or {}).get("total_items", 0) or 0
    orders = data_obj.get("orders") or {}
    if isinstance(orders, dict):
        total = max(total, sum(len(b) for b in orders.values() if isinstance(b, list)))
    return total


def extract_sa_token_from_url(url_str):
    if not url_str:
        return None
    parsed = urllib.parse.urlparse(url_str)
    qs = urllib.parse.parse_qs(parsed.query)
    if "sa_token" in qs and qs["sa_token"]:
        return qs["sa_token"][0]
    match = re.search(r"(?:^|[?&#])sa_token=([^&#\"'\s<>]+)", url_str)
    return urllib.parse.unquote(match.group(1)) if match else None


def check_purchase_history(session, dk_token, logs):
    """
    استخراج تاریخچه خریدها از طریق API دیجی‌کالاجت.
    خروجی: تاپل (total_orders, jet_token, jet_refresh).
    """
    try:
        logs.append("▶️ در حال بررسی سوابق خرید (ارتباط با دیجی‌کالاجت)...")
        sa_headers = {
            "x-web-client": "desktop",
            "x-web-client-id": "web",
            "x-web-optimize-response": "1",
            "Referer": "https://www.digikala.com/",
            "Authorization": f"Bearer {dk_token}" if not dk_token.startswith("Bearer") else dk_token,
            "User-Agent": session.headers.get("User-Agent", "Mozilla/5.0"),
        }

        sa_token = None
        last_sa_code = "NoResponse"
        for attempt in range(3):
            try:
                res_sa = session.get(
                    "https://api.digikala.com/super-app/v1/sso/jet/",
                    params={"redirect_url": "/?utm_source=digikala-superweb"},
                    headers=sa_headers,
                    allow_redirects=False,
                    timeout=(10, 18),
                )
                last_sa_code = res_sa.status_code
                sa_token = extract_sa_token_from_url(res_sa.headers.get("Location"))
                if not sa_token and res_sa.status_code not in (403, 429):
                    res_sa_redirect = session.get(
                        "https://api.digikala.com/super-app/v1/sso/jet/",
                        params={"redirect_url": "/?utm_source=digikala-superweb"},
                        headers=sa_headers,
                        allow_redirects=True,
                        timeout=(10, 18),
                    )
                    last_sa_code = res_sa_redirect.status_code
                    sa_token = extract_sa_token_from_url(res_sa_redirect.url)
                if sa_token:
                    break
            except requests.RequestException:
                pass
            if attempt < 2:
                time.sleep(0.4)

        if not sa_token:
            logs.append(f"❌ خطا در دریافت SA_TOKEN | Status: {last_sa_code}")
            return None, None, None

        jet_headers = build_jet_headers()
        res_jet = None
        for attempt in range(3):
            try:
                res_jet = session.post(
                    f"{JET_API_BASE}/super-app-sso/",
                    headers=jet_headers,
                    json={"dsa_token": sa_token},
                    timeout=(10, 18),
                )
                if res_jet.status_code == 200:
                    break
            except requests.RequestException:
                if attempt == 2:
                    raise

        if not res_jet or res_jet.status_code != 200:
            code = res_jet.status_code if res_jet else "NoResponse"
            logs.append(f"❌ خطا در لاگین جت | Status: {code}")
            return None, None, None

        jet_json = res_jet.json()
        jet_data = jet_json.get("data") or {}
        jet_token = jet_data.get("token")
        jet_refresh = jet_data.get("refresh_token") or jet_data.get("refreshToken")

        if not jet_token:
            logs.append("❌ توکن نهایی جت یافت نشد.")
            return None, None, None

        def fetch_orders(tok):
            last_code, last_payload = None, {}
            for _ in range(3):
                try:
                    hdrs = build_jet_headers(tok)
                    r_ord = session.get(f"{JET_API_BASE}/order-shipments/?ch=jj", headers=hdrs, timeout=(10, 20))
                    last_code = r_ord.status_code
                    try:
                        last_payload = r_ord.json()
                    except Exception:
                        last_payload = {}
                    if last_code == 200:
                        return last_code, last_payload
                except requests.RequestException:
                    continue
            return last_code, last_payload

        code, payload = fetch_orders(jet_token)
        api_status = payload.get("status") if isinstance(payload, dict) else None

        if (code in (401, 402) or api_status in (401, 402)) and jet_refresh:
            logs.append("⚠️ توکن جت نیاز به بروزرسانی داشت، در حال refresh...")
            try:
                r_ref = session.post(
                    f"{JET_API_BASE}/user/refresh-token/?ch=jj",
                    headers={"User-Agent": "Mozilla/5.0", "Content-Type": "application/json"},
                    json={"refresh_token": jet_refresh, "token": jet_token},
                    timeout=(10, 20),
                )
                if r_ref.status_code == 200:
                    ref_json = r_ref.json()
                    pay = ref_json.get("data") if isinstance(ref_json, dict) else None
                    if not isinstance(pay, dict):
                        pay = ref_json if isinstance(ref_json, dict) else {}
                    new_tok = pay.get("token")
                    new_ref = pay.get("refresh_token") or pay.get("refreshToken") or jet_refresh
                    if new_tok:
                        jet_token = new_tok
                        jet_refresh = new_ref
                        code, payload = fetch_orders(jet_token)
                        api_status = payload.get("status") if isinstance(payload, dict) else None
            except Exception as ref_err:
                logs.append(f"⚠️ خطا در refresh توکن جت: {ref_err}")

        if code == 200 and api_status == 200:
            total_orders = count_orders_payload(payload)
            logs.append(f"✅ سوابق خرید استخراج شد: {total_orders}")
            return total_orders, jet_token, jet_refresh

        logs.append(f"❌ پاسخ نامعتبر از سرویس سفارش‌ها | HTTP: {code} | API: {api_status}")
        return None, jet_token, jet_refresh
    except Exception as e:
        logs.append(f"❌ خطای چک کردن خرید: {str(e)}")
        return None, None, None


def _attempt_initiate_otp_login(phone, proxy_url, logs, redirect_uri):
    """یک تلاش منفرد برای ارسال پیامک OTP به شماره موبایل؛ خروجی: (status, info_or_state, retryable_proxy)"""
    session = requests.Session()
    if proxy_url:
        session.proxies = {"http": proxy_url, "https": proxy_url}
        logs.append(f"🌐 Proxy in use: {proxy_url}")
    else:
        logs.append("🌐 Proxy: No Proxy (Direct Connection)")

    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "fa,en-US;q=0.7,en;q=0.3",
        "Connection": "keep-alive",
        "Referer": "https://www.digikala.com/",
    })

    verifier, challenge = generate_pkce()
    nonce = secrets.token_urlsafe(16)
    state = secrets.token_urlsafe(16)

    auth_url = (
        "https://auth.digikala.com/realms/dk-group/protocol/openid-connect/auth"
        f"?client_id=digikala-web-public&redirect_uri={urllib.parse.quote(redirect_uri)}"
        f"&response_mode=fragment&response_type=code&scope=openid&nonce={nonce}&state={state}"
        f"&code_challenge={challenge}&code_challenge_method=S256"
    )

    try:
        res = session.get(auth_url, timeout=(10, 18))
    except requests.RequestException as exc:
        return "error", f"خطای شبکه در اتصال اولیه ({type(exc).__name__})", True

    logs.append(f"▶️ GET Auth URL | Status: {res.status_code}")
    if res.status_code in (403, 429, 502, 503, 504):
        return "error", f"بلاک یا خطای سرور احراز هویت (HTTP {res.status_code})", True
    if res.status_code != 200:
        return "error", f"خطای دریافت صفحه احراز هویت (HTTP {res.status_code})", False

    soup = BeautifulSoup(res.text, "html.parser")
    form = soup.find("form")
    if not form or not form.get("action"):
        return "error", "فرم ورود شماره موبایل در سایت یافت نشد", True

    action_url = urllib.parse.urljoin(res.url, form.get("action").replace("&amp;", "&"))
    phone_payload = extract_hidden_inputs(form)
    phone_payload.update({"username": phone, "rememberMe": "on"})
    session.headers.update({"Referer": res.url})

    try:
        res = session.post(action_url, data=phone_payload, timeout=(10, 18))
    except requests.RequestException as exc:
        return "error", f"خطای شبکه هنگام ارسال شماره ({type(exc).__name__})", True

    logs.append(f"◀️ POST Phone Response | Status: {res.status_code}")
    if res.status_code in (403, 429, 502, 503, 504):
        return "error", f"بلاک موقت هنگام ارسال شماره (HTTP {res.status_code})", True

    soup = BeautifulSoup(res.text, "html.parser")

    # در حالت OTP اجباری، اگر صفحه رمز عبور نمایش داده شد به روش OTP سوییچ می‌کنیم
    if soup.find("input", {"name": "password"}) or soup.find("input", {"type": "password"}):
        logs.append("🔁 حساب رمز عبور دارد؛ در حال سوییچ به ورود با پیامک (OTP)...")
        otp_exec_input = soup.find("input", {"id": "otp-auth-execution"})
        if otp_exec_input and otp_exec_input.has_attr("value"):
            exec_val = otp_exec_input["value"]
            form_login = soup.find("form", {"id": "dk-form-login"}) or soup.find("form")
            form_action = form_login.get("action") if form_login and form_login.get("action") else action_url
            form_action = urllib.parse.urljoin(res.url, form_action.replace("&amp;", "&"))
            session.headers.update({"Referer": res.url})
            try:
                res = session.post(form_action, data={"authenticationExecution": exec_val}, timeout=(10, 18))
            except requests.RequestException as exc:
                return "error", f"خطای شبکه هنگام سوییچ به OTP ({type(exc).__name__})", True
            logs.append(f"◀️ OTP Switch Response | Status: {res.status_code}")
            if res.status_code in (403, 429, 502, 503, 504):
                return "error", f"بلاک موقت هنگام سوییچ به OTP (HTTP {res.status_code})", True
            soup = BeautifulSoup(res.text, "html.parser")
        else:
            err_txt = extract_html_error(res.text)
            return "error", err_txt or "گزینه ورود با پیامک (OTP) برای این حساب یافت نشد", False
    else:
        logs.append("⚡ هدایت مستقیم به فرم کد تایید پیامکی (OTP).")

    form_otp = soup.find("form")
    if not form_otp or not soup.find("input", {"name": "code"}) or not form_otp.get("action"):
        err_txt = extract_html_error(res.text)
        snippet = res.text[:250].replace("\n", " ")
        logs.append(f"❌ فرم دریافت پیامک یافت نشد: {snippet}")
        return "error", err_txt or "فرم دریافت کد تایید پیامکی باز نشد", True

    otp_action_url = urllib.parse.urljoin(res.url, form_otp.get("action").replace("&amp;", "&"))
    otp_hidden_fields = extract_hidden_inputs(form_otp)
    session.headers.update({"Referer": res.url})

    otp_state = {
        "phone": phone,
        "session": session,
        "otp_action_url": otp_action_url,
        "otp_hidden_fields": otp_hidden_fields,
        "verifier": verifier,
        "redirect_uri": redirect_uri,
        "logs": logs,
        "proxy_url": proxy_url,
    }
    return "otp_sent", otp_state, False


def initiate_otp_login(phone, proxies, logs, redirect_uri="https://www.digikala.com/sso-redirect/?back-url=%2Fprofile%2F"):
    """ارسال پیامک OTP با انتخاب پروکسی سالم و تلاش مجدد خودکار روی پروکسی‌های دیگر"""
    tried_proxies = set()
    last_err = "خطای نامشخص"
    max_attempts = MAX_LOGIN_RETRIES if proxies else 1

    for attempt in range(1, max_attempts + 1):
        proxy_url = pick_healthy_proxy(proxies, exclude=tried_proxies)
        if proxy_url:
            tried_proxies.add(proxy_url)

        status, result, retryable = _attempt_initiate_otp_login(phone, proxy_url, logs, redirect_uri)
        if status == "otp_sent":
            return True, result

        last_err = result
        if not retryable or not proxy_url:
            return False, last_err

        mark_proxy_bad(proxy_url)
        if attempt < max_attempts:
            logs.append(f"🔁 تلاش مجدد ارسال OTP ({attempt + 1}/{max_attempts}) با پروکسی جدید پس از: {last_err}")
            time.sleep(0.35)

    return False, last_err


def verify_otp_for_auth_code(otp_state, code):
    """ارسال کد OTP و استخراج auth_code از ریدایرکت‌های OIDC"""
    session = otp_state["session"]
    logs = otp_state["logs"]
    otp_payload = dict(otp_state.get("otp_hidden_fields") or {})
    otp_payload["code"] = code

    session.headers.update({"Referer": otp_state["otp_action_url"]})
    res = session.post(otp_state["otp_action_url"], data=otp_payload, allow_redirects=False, timeout=(10, 18))
    logs.append(f"▶️ POST OTP Code | Status: {res.status_code}")

    auth_code, curr_res = follow_oidc_redirects_for_code(session, res, logs)
    if not auth_code:
        err_source = curr_res.text if curr_res is not None else res.text
        page_err = extract_html_error(err_source)
        if page_err:
            logs.append(f"❌ پیام صفحه دیجی‌کالا: {page_err}")
        return None, page_err or f"HTTP {res.status_code}"
    return auth_code, ""


def exchange_auth_code_for_tokens(session, auth_code, verifier, redirect_uri, logs):
    """تبادل auth_code با access_token و refresh_token"""
    token_data = {
        "code": auth_code,
        "grant_type": "authorization_code",
        "client_id": "digikala-web-public",
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
    }
    res_token = session.post(
        "https://auth.digikala.com/realms/dk-group/protocol/openid-connect/token",
        data=token_data,
        timeout=(10, 18),
    )
    logs.append(f"◀️ Token Exchange | Status: {res_token.status_code}")
    if res_token.status_code != 200:
        logs.append(f"❌ Token Error Body: {res_token.text[:400]}")
        return None, f"خطا در دریافت توکن (HTTP {res_token.status_code})"

    tokens = res_token.json()
    access_token = tokens.get("access_token")
    if not access_token:
        return None, "access_token خالی بود"
    return tokens, ""


def set_digikala_account_password(session, access_token, new_password, logs):
    """تنظیم رمز عبور برای حساب دیجی‌کالا از طریق API رسمی accounts.digikala.com"""
    api_headers = {
        "Accept": "application/json, text/plain, */*",
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Origin": "https://accounts.digikala.com",
        "Referer": "https://accounts.digikala.com/",
        "User-Agent": session.headers.get(
            "User-Agent",
            "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/137.0.0.0 Mobile Safari/537.36",
        ),
    }

    had_password_before = None
    try:
        r_prof = session.get(
            "https://api.digikala.com/account/v1/user/profile/",
            headers={k: v for k, v in api_headers.items() if k != "Content-Type"},
            timeout=(10, 18),
        )
        logs.append(f"▶️ GET Account Profile | Status: {r_prof.status_code}")
        if r_prof.status_code == 200:
            prof_json = r_prof.json()
            had_password_before = prof_json.get("has_password")
            logs.append(f"ℹ️ has_password (before): {had_password_before}")
    except Exception as exc:
        logs.append(f"⚠️ خطای غیراساسی در خواندن پروفایل: {exc}")

    payload = {
        "old_password": "",
        "new_password": new_password,
        "confirm_password": new_password,
    }
    try:
        r_pw = session.post(
            "https://api.digikala.com/account/v1/user/profile/change-password/",
            headers=api_headers,
            json=payload,
            timeout=(10, 18),
        )
    except requests.RequestException as exc:
        return False, f"خطای شبکه هنگام ثبت رمز عبور ({type(exc).__name__})"

    logs.append(f"◀️ POST change-password | Status: {r_pw.status_code}")
    if 200 <= r_pw.status_code < 300:
        # تایید اختیاری وضعیت has_password پس از ثبت
        try:
            r_check = session.get(
                "https://api.digikala.com/account/v1/user/profile/",
                headers={k: v for k, v in api_headers.items() if k != "Content-Type"},
                timeout=(10, 18),
            )
            if r_check.status_code == 200:
                logs.append(f"✅ has_password (after): {r_check.json().get('has_password')}")
        except Exception:
            pass
        return True, "رمز عبور با موفقیت روی حساب تنظیم شد."

    # استخراج پیام خطای API در صورت عدم موفقیت
    err_detail = ""
    try:
        err_json = r_pw.json()
        if isinstance(err_json, dict):
            parts = []
            for k, v in err_json.items():
                if isinstance(v, list):
                    parts.append(f"{k}: {', '.join(str(x) for x in v)}")
                else:
                    parts.append(f"{k}: {v}")
            err_detail = " | ".join(parts)
        else:
            err_detail = str(err_json)
    except Exception:
        err_detail = (r_pw.text or "").strip()[:250]

    logs.append(f"❌ change-password error ({r_pw.status_code}): {err_detail}")
    if had_password_before is True and not err_detail:
        err_detail = "این حساب از قبل رمز عبور داشته است."
    return False, f"خطای سرور (HTTP {r_pw.status_code}){(': ' + err_detail) if err_detail else ''}"


# ================= Telegram Handlers =================
@bot.message_handler(commands=["start", "help", "admin"])
def send_welcome(message):
    uid = message.from_user.id
    if not is_authorized_user(uid):
        return
    chat_id = message.chat.id
    if is_admin_user(uid):
        stats_text = format_stats_message(chat_id)
        bot.send_message(
            chat_id,
            f"⚙️ <b>پنل مدیریت مرکزی Nexus</b>\n\n{stats_text}",
            reply_markup=get_admin_inline_markup(),
            parse_mode="HTML",
        )
        bot.send_message(
            chat_id,
            "📱 برای استخراج تکی شماره موبایل را بفرستید، یا از دکمه‌های زیر استفاده کنید:",
            reply_markup=get_main_keyboard(is_admin=True, user_id=uid),
        )
    else:
        bot.send_message(
            chat_id,
            format_operator_stats_message(uid),
            reply_markup=get_main_keyboard(is_admin=False, user_id=uid),
            parse_mode="HTML",
        )


@bot.message_handler(func=lambda m: m.text == BTN_ADMIN)
def open_admin_panel(message):
    if message.from_user.id not in ADMIN_IDS:
        return
    chat_id = message.chat.id
    bot.send_message(
        chat_id,
        f"⚙️ <b>پنل مدیریت مرکزی Nexus</b>\n\n{format_stats_message(chat_id)}",
        reply_markup=get_admin_inline_markup(),
        parse_mode="HTML",
    )


@bot.message_handler(func=lambda m: m.text == BTN_STATS)
def show_stats_handler(message):
    uid = message.from_user.id
    if not is_authorized_user(uid):
        return
    if is_admin_user(uid):
        bot.send_message(
            message.chat.id,
            format_stats_message(message.chat.id),
            reply_markup=get_main_keyboard(is_admin=True, user_id=uid),
            parse_mode="HTML",
        )
    else:
        bot.send_message(
            message.chat.id,
            format_operator_stats_message(uid),
            reply_markup=get_main_keyboard(is_admin=False, user_id=uid),
            parse_mode="HTML",
        )


@bot.message_handler(func=lambda m: m.text == BTN_LINKS_ONLY)
def pure_links_button_handler(message):
    uid = message.from_user.id
    if not is_authorized_user(uid):
        return
    open_export_menu(message.chat.id, user_id=uid)


@bot.message_handler(func=lambda m: m.text == BTN_PASSWORD or m.text == "/password")
def setup_password_handler(message):
    uid = message.from_user.id
    if not is_authorized_user(uid) or not has_permission(uid, "bulk_login"):
        return
    cur_pw = get_user_password(message.chat.id)
    cur_state = "✅ تنظیم شده" if cur_pw else "❌ تنظیم نشده"
    msg_text = (
        f"🔐 <b>تنظیم رمز عبور:</b>\n"
        f"وضعیت فعلی: <b>{cur_state}</b>\n\n"
        "رمز عبور موردنظر را بفرستید (برای پاک کردن رمز، <code>-</code> بفرستید؛ برای لغو <code>/cancel</code>):"
    )
    msg = bot.reply_to(message, msg_text, parse_mode="HTML")
    bot.register_next_step_handler(msg, process_password_input)


def process_password_input(message):
    chat_id = message.chat.id
    is_admin = message.from_user.id in ADMIN_IDS
    raw = (message.text or "").strip()

    if raw in ("/cancel", "/start", "/help", "/admin") or raw in MENU_BUTTONS:
        bot.send_message(chat_id, "↩️ تنظیم رمز عبور لغو شد.", reply_markup=get_main_keyboard(is_admin, user_id=chat_id))
        return

    if raw == "-":
        set_user_password(chat_id, "")
        bot.send_message(chat_id, "🗑 رمز عبور پاک شد.", reply_markup=get_main_keyboard(is_admin, user_id=chat_id))
        return

    if not raw:
        bot.send_message(chat_id, "❌ رمز عبور نمی‌تواند خالی باشد.", reply_markup=get_main_keyboard(is_admin, user_id=chat_id))
        return

    set_user_password(chat_id, raw)
    try:
        bot.delete_message(chat_id, message.message_id)
    except Exception:
        pass
    bot.send_message(
        chat_id,
        "✅ رمز عبور با موفقیت ذخیره شد (پیام شما برای امنیت حذف شد).",
        reply_markup=get_main_keyboard(is_admin, user_id=chat_id),
    )


@bot.message_handler(func=lambda m: m.text == BTN_BULK_PHONES)
def ask_bulk_phones_handler(message):
    uid = message.from_user.id
    if not is_authorized_user(uid) or not has_permission(uid, "bulk_login"):
        return
    allowed, rem, used, quota = check_operator_quota(uid)
    if not allowed:
        bot.send_message(
            message.chat.id,
            f"⛔ سهمیه ایجاد لینک شما به پایان رسیده است ({used}/{quota}).",
            reply_markup=get_main_keyboard(is_admin_user(uid), user_id=uid),
        )
        return
    pw = get_user_password(message.chat.id)
    if not pw:
        bot.send_message(
            message.chat.id,
            "⚠️ ابتدا با دکمه «🔐 تنظیم رمز عبور» رمز عبور را ثبت کنید.",
            reply_markup=get_main_keyboard(is_admin_user(uid), user_id=uid),
        )
        return
    msg = bot.send_message(
        message.chat.id,
        "📋 لیست شماره‌های موبایل را به‌صورت <b>متن</b> یا <b>فایل <code>.txt</code></b> بفرستید (برای لغو <code>/cancel</code>):",
        parse_mode="HTML",
    )
    bot.register_next_step_handler(msg, process_bulk_phones_input)


def process_bulk_phones_input(message):
    chat_id = message.chat.id
    is_admin = message.from_user.id in ADMIN_IDS
    raw_text = ""

    if message.document:
        if message.text and (message.text.startswith("/") or message.text in MENU_BUTTONS):
            bot.send_message(chat_id, "↩️ عملیات لغو شد.", reply_markup=get_main_keyboard(is_admin, user_id=chat_id))
            return
        file_info = bot.get_file(message.document.file_id)
        raw_text = bot.download_file(file_info.file_path).decode("utf-8", errors="replace")
    else:
        raw_text = (message.text or "").strip()
        if raw_text in ("/cancel", "/start", "/help", "/admin") or raw_text in MENU_BUTTONS:
            bot.send_message(chat_id, "↩️ عملیات لغو شد.", reply_markup=get_main_keyboard(is_admin, user_id=chat_id))
            return

    password = get_user_password(chat_id)
    if not password:
        bot.send_message(chat_id, "❌ رمز عبور تنظیم نشده است.", reply_markup=get_main_keyboard(is_admin, user_id=chat_id))
        return

    phones = extract_phone_list(raw_text)
    if not phones:
        bot.send_message(chat_id, "❌ هیچ شماره موبایل ۱۱ رقمی معتبری پیدا نشد.", reply_markup=get_main_keyboard(is_admin, user_id=chat_id))
        return

    uid = message.from_user.id
    proxies = get_proxies_for_chat(chat_id)
    _, rem_quota, _, _ = check_operator_quota(uid)
    if rem_quota is not None and rem_quota > 0:
        workers = min(BULK_CONCURRENCY, len(phones), rem_quota)
    else:
        workers = min(BULK_CONCURRENCY, len(phones))
    stop_event = threading.Event()
    bulk_stop_events[chat_id] = stop_event
    stop_markup = types.InlineKeyboardMarkup()
    stop_markup.add(types.InlineKeyboardButton("🛑 توقف عملیات (Stop)", callback_data=f"bulk_stop_{chat_id}"))

    progress_msg = bot.send_message(
        chat_id,
        f"⚡ در حال شروع بررسی <b>{len(phones)}</b> شماره...",
        parse_mode="HTML",
        reply_markup=stop_markup,
    )

    def _worker():
        t_start = time.monotonic()
        logs = [f"====== [ لاگین دسته‌ای {len(phones)} شماره ] ======"]
        clean_links = []
        ordered_cnt = 0
        failed_items = []
        done_cnt = 0
        last_edit_ts = 0.0
        stopped_by_user = False
        stopped_by_quota = False
        state_lock = threading.Lock()

        def _render_progress(current_phone, current_note, force=False, finished=False):
            nonlocal last_edit_ts
            now = time.monotonic()
            if not force and (now - last_edit_ts) < 1.5 and done_cnt < len(phones):
                return
            pct = int((done_cnt / len(phones)) * 100) if phones else 100
            bar_len = 10
            filled = min(bar_len, int((pct / 100) * bar_len))
            bar = "▓" * filled + "░" * (bar_len - filled)
            elapsed = time.monotonic() - t_start
            text = (
                f"⚡ <b>گزارش لحظه‌ای پیشرفت</b> ({pct}%)\n"
                f"<code>[{bar}]</code> <b>{done_cnt}/{len(phones)}</b> ({elapsed:.1f}s)\n\n"
                f"📱 آخرین شماره: <code>{current_phone}</code>\n"
                f"📌 وضعیت: {html.escape(current_note)}\n\n"
                f"✅ سالم (بدون سفارش): <b>{len(clean_links)}</b>\n"
                f"🚫 دارای سابقه خرید: <b>{ordered_cnt}</b>\n"
                f"❌ ناموفق / نیاز به OTP: <b>{len(failed_items)}</b>"
            )
            try:
                bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=progress_msg.message_id,
                    text=text,
                    parse_mode="HTML",
                    reply_markup=None if finished else stop_markup,
                )
                last_edit_ts = time.monotonic()
            except Exception:
                pass

        def _process_one(idx, ph):
            if stop_event.is_set():
                return idx, ph, "stopped", "متوقف شد", []
            allowed, _, _, _ = check_operator_quota(uid)
            if not allowed:
                stop_event.set()
                return idx, ph, "quota_exceeded", "اتمام سهمیه اپراتور", []
            local_logs = []
            try:
                status, info, _ = run_single_password_check(ph, password, proxies, local_logs, owner_id=uid)
                return idx, ph, status, info, local_logs
            except Exception as exc:
                return idx, ph, "error", f"خطای غیرمنتظره: {exc}", local_logs

        _render_progress(phones[0], "در حال ارسال درخواست‌ها...", force=True)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(_process_one, idx, ph) for idx, ph in enumerate(phones, 1)]
            for fut in as_completed(futures):
                if stop_event.is_set():
                    for f_rem in futures:
                        f_rem.cancel()
                if fut.cancelled():
                    continue
                idx, ph, status, info, local_logs = fut.result()
                if status == "stopped":
                    stopped_by_user = True
                    continue
                if status == "quota_exceeded":
                    stopped_by_quota = True
                    continue
                with state_lock:
                    done_cnt += 1
                    logs.extend(local_logs)
                    if status == "clean":
                        clean_links.append(f"{ph} | {info}")
                        note = "✅ بدون سفارش و ذخیره شد"
                        logs.append(f"[{done_cnt}/{len(phones)}] ✅ {ph}: بدون سفارش -> {info}")
                    elif status == "ordered":
                        ordered_cnt += 1
                        note = f"🚫 {info}"
                        if redis_client:
                            try:
                                redis_client.incr("jet:stats:skipped_ordered")
                            except Exception:
                                pass
                        logs.append(f"[{done_cnt}/{len(phones)}] 🚫 {ph}: {info}")
                    else:
                        failed_items.append(f"{ph}: {info}")
                        note = f"❌ {info[:60]}"
                        logs.append(f"[{done_cnt}/{len(phones)}] ❌ {ph}: {info}")

                    if stop_event.is_set():
                        stopped_by_user = True
                    _render_progress(ph, note, force=(done_cnt == len(phones)))

        bulk_stop_events.pop(chat_id, None)
        elapsed_total = time.monotonic() - t_start
        if stopped_by_quota:
            title_line = f"⛔ عملیات به دلیل اتمام سهمیه اپراتور پس از بررسی <b>{done_cnt}/{len(phones)}</b> شماره متوقف شد:"
        elif stopped_by_user or stop_event.is_set():
            title_line = f"🛑 عملیات توسط کاربر پس از بررسی <b>{done_cnt}/{len(phones)}</b> شماره متوقف شد:"
        else:
            title_line = f"✅ بررسی <b>{len(phones)}</b> شماره در <b>{elapsed_total:.1f} ثانیه</b> تمام شد:"
        _render_progress(phones[min(done_cnt, len(phones) - 1)], "پایان عملیات", force=True, finished=True)
        summary = (
            f"{title_line}\n"
            f"• سالم و بدون سفارش: <b>{len(clean_links)}</b>\n"
            f"• دارای سابقه خرید: <b>{ordered_cnt}</b>\n"
            f"• ناموفق / نیاز به OTP: <b>{len(failed_items)}</b>"
        )
        bot.send_message(chat_id, summary, parse_mode="HTML", reply_markup=get_main_keyboard(is_admin, user_id=uid))
        send_final_file(
            chat_id,
            "📄 گزارش کامل عملیات دسته‌ای آماده است:",
            logs,
            extracted_data={"clean_links": clean_links, "failed": failed_items},
            is_admin=is_admin,
        )

    threading.Thread(target=_worker, daemon=True).start()


def _parse_user_date_str(s):
    s = normalize_digits(s).strip().replace("/", "-")
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})$", s)
    if not m:
        return None
    try:
        dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).date()
        return dt.strftime("%Y-%m-%d")
    except Exception:
        return None


def process_export_custom_date_input(message):
    chat_id = message.chat.id
    is_admin = message.from_user.id in ADMIN_IDS
    raw = (message.text or "").strip()

    if raw in ("/cancel", "/start", "/help", "/admin") or raw in MENU_BUTTONS:
        bot.send_message(chat_id, "↩️ انتخاب تاریخ دلخواه لغو شد.", reply_markup=get_main_keyboard(is_admin, user_id=chat_id))
        return

    norm = normalize_digits(raw).replace("تا", " ").replace("to", " ").replace("،", " ").replace(",", " ")
    tokens = [t for t in re.split(r"\s+", norm) if t]
    prefs = get_user_export_prefs(chat_id)

    if len(tokens) == 1:
        d1 = _parse_user_date_str(tokens[0])
        if not d1:
            msg = bot.send_message(
                chat_id,
                "❌ فرمت تاریخ نامعتبر است. نمونه صحیح: <code>2026-12-15</code> یا بازه <code>2026-12-10 تا 2026-12-15</code> (یا <code>/cancel</code>):",
                parse_mode="HTML",
            )
            bot.register_next_step_handler(msg, process_export_custom_date_input)
            return
        prefs["date_filter"] = "single"
        prefs["date_from"] = d1
        prefs["date_to"] = d1
    elif len(tokens) >= 2:
        d1 = _parse_user_date_str(tokens[0])
        d2 = _parse_user_date_str(tokens[1])
        if not d1 or not d2:
            msg = bot.send_message(
                chat_id,
                "❌ فرمت بازه تاریخ نامعتبر است. نمونه صحیح: <code>2026-12-10 تا 2026-12-15</code> (یا <code>/cancel</code>):",
                parse_mode="HTML",
            )
            bot.register_next_step_handler(msg, process_export_custom_date_input)
            return
        if d1 > d2:
            d1, d2 = d2, d1
        prefs["date_filter"] = "custom"
        prefs["date_from"] = d1
        prefs["date_to"] = d2
    else:
        open_export_menu(chat_id, user_id=chat_id)
        return

    open_export_menu(chat_id, user_id=chat_id)


def process_export_custom_text_input(message):
    chat_id = message.chat.id
    is_admin = message.from_user.id in ADMIN_IDS
    raw = (message.text or "").strip()

    if raw in ("/cancel", "/start", "/help", "/admin") or raw in MENU_BUTTONS:
        bot.send_message(chat_id, "↩️ تنظیم متن سرصفحه لغو شد.", reply_markup=get_main_keyboard(is_admin, user_id=chat_id))
        return

    prefs = get_user_export_prefs(chat_id)
    if raw == "-":
        prefs["custom_header"] = ""
    else:
        prefs["custom_header"] = raw
    open_export_menu(chat_id, user_id=chat_id)


@bot.callback_query_handler(func=lambda call: call.data.startswith("bulk_stop_"))
def bulk_stop_callback(call):
    uid = call.from_user.id
    if not is_authorized_user(uid):
        return
    target_chat = call.data.replace("bulk_stop_", "")
    chat_key = int(target_chat) if target_chat.lstrip("-").isdigit() else call.message.chat.id
    ev = bulk_stop_events.get(chat_key)
    if ev:
        ev.set()
        bot.answer_callback_query(call.id, "🛑 دستور توقف ارسال شد...")
    else:
        bot.answer_callback_query(call.id, "عملیات فعالی در حال اجرا نیست.")


@bot.callback_query_handler(func=lambda call: call.data.startswith("exp_"))
def export_links_callback(call):
    uid = call.from_user.id
    if not is_authorized_user(uid):
        return
    is_adm = is_admin_user(uid)
    chat_id = call.message.chat.id
    msg_id = call.message.message_id
    data = call.data
    prefs = get_user_export_prefs(chat_id)
    bot.answer_callback_query(call.id)

    if data == "exp_tog_text":
        prefs["include_text"] = not prefs["include_text"]
        open_export_menu(chat_id, message_id=msg_id, user_id=uid)
        return
    if data == "exp_tog_phone":
        prefs["include_phone"] = not prefs["include_phone"]
        open_export_menu(chat_id, message_id=msg_id, user_id=uid)
        return
    if data == "exp_tog_pw":
        prefs["include_password"] = not prefs["include_password"]
        open_export_menu(chat_id, message_id=msg_id, user_id=uid)
        return
    if data == "exp_tog_date":
        prefs["include_date"] = not prefs["include_date"]
        open_export_menu(chat_id, message_id=msg_id, user_id=uid)
        return

    if data == "exp_owner_menu" and is_adm:
        try:
            bot.edit_message_text(
                chat_id=chat_id,
                message_id=msg_id,
                text="👤 <b>انتخاب سازنده لینک‌ها:</b>\nلینک‌های کدام بخش یا اپراتور نمایش داده شود؟",
                reply_markup=get_export_owner_markup(),
                parse_mode="HTML",
            )
        except Exception:
            bot.send_message(
                chat_id,
                "👤 <b>انتخاب سازنده لینک‌ها:</b>",
                reply_markup=get_export_owner_markup(),
                parse_mode="HTML",
            )
        return

    if data.startswith("exp_own_") and is_adm:
        prefs["owner_filter"] = data.replace("exp_own_", "")
        open_export_menu(chat_id, message_id=msg_id, user_id=uid)
        return

    if data == "exp_date_menu":
        try:
            bot.edit_message_text(
                chat_id=chat_id,
                message_id=msg_id,
                text="📅 <b>انتخاب فیلتر تاریخ برای خروجی لینک‌ها:</b>\n\nیکی از بازه‌های آماده یا تاریخ‌های موجود را انتخاب کنید:",
                reply_markup=get_export_date_markup(chat_id, user_id=uid),
                parse_mode="HTML",
            )
        except Exception:
            bot.send_message(
                chat_id,
                "📅 <b>انتخاب فیلتر تاریخ برای خروجی لینک‌ها:</b>",
                reply_markup=get_export_date_markup(chat_id, user_id=uid),
                parse_mode="HTML",
            )
        return

    if data == "exp_back":
        open_export_menu(chat_id, message_id=msg_id, user_id=uid)
        return

    if data in ("exp_df_all", "exp_df_today", "exp_df_yesterday", "exp_df_last_3d", "exp_df_last_7d", "exp_df_last_30d"):
        prefs["date_filter"] = data.replace("exp_df_", "")
        prefs["date_from"] = ""
        prefs["date_to"] = ""
        open_export_menu(chat_id, message_id=msg_id, user_id=uid)
        return

    if data.startswith("exp_day_"):
        day_str = data.replace("exp_day_", "")
        prefs["date_filter"] = "single"
        prefs["date_from"] = day_str
        prefs["date_to"] = day_str
        open_export_menu(chat_id, message_id=msg_id, user_id=uid)
        return

    if data == "exp_df_custom":
        msg = bot.send_message(
            chat_id,
            "🗓 <b>تاریخ یا بازه دلخواه را ارسال کنید:</b>\n"
            "• تک‌تاریخ: <code>2026-12-15</code>\n"
            "• بازه تاریخ: <code>2026-12-10 تا 2026-12-15</code>\n"
            "(برای لغو <code>/cancel</code> بفرستید)",
            parse_mode="HTML",
        )
        bot.register_next_step_handler(msg, process_export_custom_date_input)
        return

    if data == "exp_custom_text":
        msg = bot.send_message(
            chat_id,
            "📝 متن دلخواه سرصفحه خروجی را بفرستید\n"
            "(برای پاک کردن متن قبلی <code>-</code> و برای لغو <code>/cancel</code> بفرستید):",
            parse_mode="HTML",
        )
        bot.register_next_step_handler(msg, process_export_custom_text_input)
        return

    if data == "exp_send_pure":
        deliver_custom_export(chat_id, mode="pure", is_admin=is_adm, user_id=uid)
        return
    if data == "exp_send_chat":
        deliver_custom_export(chat_id, mode="chat", is_admin=is_adm, user_id=uid)
        return
    if data == "exp_send_txt":
        deliver_custom_export(chat_id, mode="txt", is_admin=is_adm, user_id=uid)
        return
    if data == "exp_send_csv":
        deliver_custom_export(chat_id, mode="csv", is_admin=is_adm, user_id=uid)
        return


@bot.callback_query_handler(func=lambda call: call.data.startswith("adm_"))
def admin_callback(call):
    if call.from_user.id not in ADMIN_IDS:
        return
    chat_id = call.message.chat.id
    bot.answer_callback_query(call.id)

    if call.data == "adm_stats":
        try:
            bot.edit_message_text(
                chat_id=chat_id,
                message_id=call.message.message_id,
                text=f"⚙️ <b>پنل مدیریت مرکزی Nexus</b>\n\n{format_stats_message(chat_id)}",
                reply_markup=get_admin_inline_markup(),
                parse_mode="HTML",
            )
        except Exception:
            bot.send_message(
                chat_id,
                f"⚙️ <b>پنل مدیریت مرکزی Nexus</b>\n\n{format_stats_message(chat_id)}",
                reply_markup=get_admin_inline_markup(),
                parse_mode="HTML",
            )
        return

    if call.data == "adm_pure_links":
        open_export_menu(chat_id, user_id=call.from_user.id)
        return

    if call.data == "adm_operators":
        open_operators_panel(chat_id, message_id=call.message.message_id)
        return

    if call.data == "adm_proxy_panel":
        open_proxy_panel(chat_id, message_id=call.message.message_id)
        return

    if call.data == "adm_backup":
        try:
            bkp = build_full_backup_json()
            bkp_bytes = io.BytesIO(json.dumps(bkp, ensure_ascii=False, indent=2).encode("utf-8"))
            bkp_bytes.name = f"Nexus_Full_Backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
            caption = (
                "💾 <b>بکاپ کامل دیتابیس آماده شد</b>\n"
                f"• لینک‌ها: <b>{len(bkp.get('bulk_accounts', {}))}</b>\n"
                f"• رمزهای ذخیره‌شده: <b>{len(bkp.get('account_passwords', {}))}</b>\n"
                f"• سشن‌های فعال: <b>{len(bkp.get('active_sessions', {}))}</b>\n"
                f"• اپراتورها: <b>{len(bkp.get('operators', {}))}</b>\n"
                f"• پروکسی‌ها: <b>{len(bkp.get('proxies', []))}</b>"
            )
            bot.send_document(chat_id, bkp_bytes, caption=caption, parse_mode="HTML")
        except Exception as e:
            bot.send_message(chat_id, f"❌ خطا در تهیه بکاپ: {html.escape(str(e))}", parse_mode="HTML")
        return

    if call.data == "adm_restore":
        msg = bot.send_message(
            chat_id,
            "📥 <b>بازیابی بکاپ (Restore):</b>\n\n"
            "لطفاً فایل بکاپ <code>.json</code> دریافت‌شده از ربات را ارسال کنید (برای لغو <code>/cancel</code>):",
            parse_mode="HTML",
        )
        bot.register_next_step_handler(msg, process_restore_backup_file)
        return

    if call.data == "adm_otp_link":
        start_otp_link_flow(chat_id)
        return

    if call.data == "adm_set_acc_password":
        start_bulk_pw_set_flow(chat_id)
        return

    if call.data == "adm_set_password":
        cur_pw = get_user_password(chat_id)
        cur_state = "✅ تنظیم شده" if cur_pw else "❌ تنظیم نشده"
        msg = bot.send_message(
            chat_id,
            f"🔐 <b>تنظیم رمز عبور:</b>\nوضعیت فعلی: <b>{cur_state}</b>\n\n"
            "رمز عبور جدید را ارسال کنید (یا برای پاک کردن <code>-</code> بفرستید):",
            parse_mode="HTML",
        )
        bot.register_next_step_handler(msg, process_password_input)
        return

    if call.data == "adm_bulk_phones":
        pw = get_user_password(chat_id)
        if not pw:
            bot.send_message(chat_id, "⚠️ ابتدا رمز عبور را با گزینه «تنظیم رمز عبور» ثبت کنید.")
            return
        msg = bot.send_message(
            chat_id,
            "📋 لیست شماره‌های موبایل را به‌صورت <b>متن</b> یا <b>فایل <code>.txt</code></b> بفرستید:",
            parse_mode="HTML",
        )
        bot.register_next_step_handler(msg, process_bulk_phones_input)
        return

    if call.data == "adm_export_clean":
        if os.path.exists(CLEAN_ACCOUNTS_FILE) and os.path.getsize(CLEAN_ACCOUNTS_FILE) > 0:
            with open(CLEAN_ACCOUNTS_FILE, "rb") as f:
                bot.send_document(chat_id, f, caption="📦 لیست حساب‌های بدون سفارش ثبت‌شده.")
        else:
            bot.send_message(chat_id, "❌ هنوز هیچ حساب بدون سفارشی در فایل ثبت نشده است.")
        return

    if call.data == "adm_set_proxy":
        msg = bot.send_message(chat_id, "🌐 لطفاً پروکسی‌های خود را ارسال کنید (هر خط یک پروکسی یا فایل .txt):")
        bot.register_next_step_handler(msg, process_proxy_list)
        return

    if not redis_client:
        bot.send_message(chat_id, "❌ خطا: اتصال ردیس برقرار نیست.")
        return

    if call.data == "adm_export_links":
        try:
            records = redis_client.hgetall("jet:bulk_accounts")
            if not records:
                bot.send_message(chat_id, "❌ هیچ لینکی در سیستم موجود نیست.")
                return
            lines = [f"🔗 لیست لینک‌های سالم ساخته شده (تعداد: {len(records)}):\n"]
            for phone, val in records.items():
                try:
                    data = json.loads(val)
                    link = f"{WEBHOOK_URL}/auth/{data.get('token', '')}"
                    created_at = data.get("created_at", "")
                    line = f"📱 شماره: {phone}\n🔗 لینک: {link}"
                    if created_at:
                        line += f"\n🕒 زمان: {created_at}"
                    lines.append(line + "\n──────────────────")
                except Exception:
                    continue
            text_content = "\n".join(lines)
            file_bytes = io.BytesIO(text_content.encode("utf-8"))
            file_bytes.name = f"Nexus_Clean_Links_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
            bot.send_document(chat_id, file_bytes, caption=f"✅ لیست {len(records)} لینک ورود سالم آماده شد.")
        except Exception as e:
            bot.send_message(chat_id, f"❌ خطای ردیس: {html.escape(str(e))}", parse_mode="HTML")


@bot.message_handler(func=lambda m: m.text == BTN_CLEAN)
def get_clean_accounts(message):
    if message.from_user.id not in ADMIN_IDS:
        return
    chat_id = message.chat.id
    if os.path.exists(CLEAN_ACCOUNTS_FILE) and os.path.getsize(CLEAN_ACCOUNTS_FILE) > 0:
        with open(CLEAN_ACCOUNTS_FILE, "rb") as f:
            bot.send_document(chat_id, f, caption="📦 لیست حساب‌های خامی که سفارش نداشته‌اند.")
    else:
        bot.send_message(chat_id, "❌ هنوز هیچ حساب کاربری بدون سفارشی ثبت نشده است.", reply_markup=get_main_keyboard(True))


@bot.message_handler(func=lambda m: m.text == BTN_PROXY or m.text == "/proxy")
def setup_proxy(message):
    if not is_admin_user(message.from_user.id):
        return
    open_proxy_panel(message.chat.id)


@bot.message_handler(content_types=["document"])
def handle_docs(message):
    if message.from_user.id not in ADMIN_IDS:
        return
    if message.document and message.document.file_name and message.document.file_name.endswith(".txt"):
        process_proxy_list(message)


def process_proxy_list(message):
    chat_id = message.chat.id
    is_admin = message.from_user.id in ADMIN_IDS

    if message.text and (message.text.startswith("/") or message.text in MENU_BUTTONS):
        bot.send_message(chat_id, "↩️ تنظیم پروکسی لغو شد.", reply_markup=get_main_keyboard(is_admin, user_id=chat_id))
        return

    proxies_list = []
    try:
        if message.document:
            file_info = bot.get_file(message.document.file_id)
            downloaded_file = bot.download_file(file_info.file_path)
            content = downloaded_file.decode("utf-8", errors="replace").splitlines()
            for line in content:
                p = format_proxy(line)
                if p:
                    proxies_list.append(p)
        elif message.text:
            for line in message.text.splitlines():
                p = format_proxy(line)
                if p:
                    proxies_list.append(p)

        if proxies_list:
            proxies_list = save_global_proxies(proxies_list, chat_id=chat_id)
            with proxy_lock:
                for p in proxies_list:
                    bad_proxy_until.pop(p, None)
            bot.send_message(
                chat_id,
                f"✅ تعداد {len(proxies_list)} پروکسی تنظیم شد.\n\nاکنون شماره موبایل را بفرستید.",
                reply_markup=get_main_keyboard(is_admin, user_id=chat_id),
            )
        else:
            bot.send_message(chat_id, "❌ پروکسی معتبری یافت نشد!", reply_markup=get_main_keyboard(is_admin, user_id=chat_id))
    except Exception as e:
        bot.send_message(chat_id, f"❌ خطا در پردازش پروکسی: {e}", reply_markup=get_main_keyboard(is_admin, user_id=chat_id))


# ================= Proxy Management Panel =================
def get_proxy_panel_text_and_markup(chat_id):
    plist = get_proxies_for_chat(chat_id)
    now = time.monotonic()
    with proxy_lock:
        healthy_cnt = sum(1 for p in plist if bad_proxy_until.get(p, 0.0) <= now)
        banned_cnt = len(plist) - healthy_cnt

    text = (
        "🌐 <b>پنل مدیریت پروکسی‌ها</b>\n\n"
        f"• کل پروکسی‌ها (ذخیره‌شده در Redis): <b>{len(plist)}</b>\n"
        f"• پروکسی‌های سالم و آماده: <b>{healthy_cnt}</b>\n"
        f"• پروکسی‌های در قرنطینه موقت: <b>{banned_cnt}</b>\n\n"
        "<i>پروکسی‌ها برای ادمین و همه اپراتورها به‌صورت مشترک استفاده می‌شوند.</i>"
    )
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        types.InlineKeyboardButton("➕ افزودن / جایگزینی پروکسی", callback_data="prx_add"),
        types.InlineKeyboardButton("🧪 تست و پاکسازی خراب‌ها", callback_data="prx_test"),
    )
    markup.add(
        types.InlineKeyboardButton("♻️ آزادسازی قرنطینه", callback_data="prx_unban"),
        types.InlineKeyboardButton("📄 دریافت لیست پروکسی‌ها", callback_data="prx_export"),
    )
    markup.add(
        types.InlineKeyboardButton("🗑 پاک کردن همه پروکسی‌ها", callback_data="prx_clear"),
        types.InlineKeyboardButton("🔄 بروزرسانی", callback_data="prx_refresh"),
    )
    return text, markup


def open_proxy_panel(chat_id, message_id=None):
    text, markup = get_proxy_panel_text_and_markup(chat_id)
    if message_id:
        try:
            bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text, reply_markup=markup, parse_mode="HTML")
            return
        except Exception:
            pass
    bot.send_message(chat_id, text, reply_markup=markup, parse_mode="HTML")


def _test_single_proxy_health(proxy_url):
    try:
        r = requests.get(
            "https://auth.digikala.com/realms/dk-group/.well-known/openid-configuration",
            proxies={"http": proxy_url, "https": proxy_url},
            timeout=(6, 8),
            headers={"User-Agent": "Mozilla/5.0"},
        )
        return proxy_url, (r.status_code == 200)
    except Exception:
        return proxy_url, False


@bot.callback_query_handler(func=lambda call: call.data.startswith("prx_"))
def proxy_panel_callback(call):
    if not is_admin_user(call.from_user.id):
        return
    chat_id = call.message.chat.id
    msg_id = call.message.message_id
    data = call.data
    bot.answer_callback_query(call.id)

    if data == "prx_refresh":
        open_proxy_panel(chat_id, message_id=msg_id)
        return

    if data == "prx_add":
        msg = bot.send_message(
            chat_id,
            "🌐 پروکسی‌های جدید را بفرستید (هر خط یک پروکسی یا فایل <code>.txt</code>؛ برای لغو <code>/cancel</code>):",
            parse_mode="HTML",
        )
        bot.register_next_step_handler(msg, process_proxy_list)
        return

    if data == "prx_unban":
        with proxy_lock:
            bad_proxy_until.clear()
        bot.send_message(chat_id, "♻️ قرنطینه تمام پروکسی‌ها آزاد شد.")
        open_proxy_panel(chat_id, message_id=msg_id)
        return

    if data == "prx_clear":
        save_global_proxies([], chat_id=chat_id)
        with proxy_lock:
            bad_proxy_until.clear()
        bot.send_message(chat_id, "🗑 همه پروکسی‌ها پاک شدند.")
        open_proxy_panel(chat_id, message_id=msg_id)
        return

    if data == "prx_export":
        plist = get_proxies_for_chat(chat_id)
        if not plist:
            bot.send_message(chat_id, "❌ هیچ پروکسی‌ای ثبت نشده است.")
            return
        content = "\n".join(plist)
        if len(content) <= 3800:
            bot.send_message(chat_id, f"🌐 لیست پروکسی‌ها ({len(plist)}):\n\n<code>{html.escape(content)}</code>", parse_mode="HTML")
        else:
            fobj = io.BytesIO((content + "\n").encode("utf-8"))
            fobj.name = f"proxies_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
            bot.send_document(chat_id, fobj, caption=f"🌐 لیست {len(plist)} پروکسی")
        return

    if data == "prx_test":
        plist = list(get_proxies_for_chat(chat_id))
        if not plist:
            bot.send_message(chat_id, "❌ پروکسی‌ای برای تست وجود ندارد.")
            return
        status_msg = bot.send_message(chat_id, f"🧪 در حال تست سلامت <b>{len(plist)}</b> پروکسی روی دیجی‌کالا...", parse_mode="HTML")

        def _run_test():
            alive = []
            dead = []
            with ThreadPoolExecutor(max_workers=min(15, len(plist))) as pool:
                futs = [pool.submit(_test_single_proxy_health, p) for p in plist]
                for fut in as_completed(futs):
                    p_url, is_ok = fut.result()
                    if is_ok:
                        alive.append(p_url)
                    else:
                        dead.append(p_url)
            save_global_proxies(alive, chat_id=chat_id)
            with proxy_lock:
                for p in alive:
                    bad_proxy_until.pop(p, None)
            try:
                bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=status_msg.message_id,
                    text=(
                        f"✅ <b>تست پروکسی‌ها کامل شد</b>\n\n"
                        f"• 🟢 سالم و نگه‌داری‌شده: <b>{len(alive)}</b>\n"
                        f"• 🔴 خراب/بلاک و حذف‌شده: <b>{len(dead)}</b>"
                    ),
                    parse_mode="HTML",
                )
            except Exception:
                pass
            open_proxy_panel(chat_id)

        threading.Thread(target=_run_test, daemon=True).start()
        return


# ================= Operator Management Panel & Quotas =================
def open_operators_panel(chat_id, message_id=None):
    ops = get_all_operators()
    text = (
        "👥 <b>مدیریت اپراتورها و سهمیه ایجاد لینک</b>\n\n"
        f"• تعداد اپراتورهای فعال: <b>{len(ops)}</b>\n"
        "برای مدیریت سهمیه، دسترسی‌ها یا مشاهده لینک‌های هر اپراتور روی نام او بزنید:"
    )
    markup = types.InlineKeyboardMarkup(row_width=1)
    markup.add(types.InlineKeyboardButton("➕ افزودن اپراتور جدید", callback_data="opm_add"))
    for uid, op in ops.items():
        q = int(op.get("quota", 0) or 0)
        u = int(op.get("used", 0) or 0)
        q_txt = "♾" if q <= 0 else f"{u}/{q}"
        name = op.get("name") or str(uid)
        markup.add(types.InlineKeyboardButton(f"👤 {name} | سهمیه: {q_txt} | ID: {uid}", callback_data=f"opm_view_{uid}"))
    markup.add(types.InlineKeyboardButton("🔙 بازگشت به پنل مدیریت", callback_data="adm_stats"))
    if message_id:
        try:
            bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text, reply_markup=markup, parse_mode="HTML")
            return
        except Exception:
            pass
    bot.send_message(chat_id, text, reply_markup=markup, parse_mode="HTML")


def open_operator_detail(chat_id, op_uid, message_id=None):
    op = get_operator(op_uid)
    if not op:
        open_operators_panel(chat_id, message_id=message_id)
        return
    q = int(op.get("quota", 0) or 0)
    u = int(op.get("used", 0) or 0)
    q_str = "نامحدود ♾" if q <= 0 else f"{u} از {q} (باقی‌مانده: {max(0, q - u)})"
    perms = op.get("perms") or {}
    links_cnt = len(load_all_link_records(owner_id=op_uid))

    def _ico(flag):
        return "✅" if flag else "❌"

    text = (
        f"👤 <b>پروفایل اپراتور: {html.escape(op.get('name') or str(op_uid))}</b>\n\n"
        f"• آیدی عددی: <code>{op_uid}</code>\n"
        f"• سهمیه ایجاد لینک: <b>{q_str}</b>\n"
        f"• لینک‌های موجود در دیتابیس: <b>{links_cnt}</b>\n\n"
        "دسترسی‌ها و سهمیه را از زیر مدیریت کنید:"
    )
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        types.InlineKeyboardButton(f"{_ico(perms.get('otp_link'))} ساخت لینک OTP", callback_data=f"opm_perm_{op_uid}_otp_link"),
        types.InlineKeyboardButton(f"{_ico(perms.get('set_pw'))} رمزدار کردن OTP", callback_data=f"opm_perm_{op_uid}_set_pw"),
    )
    markup.add(
        types.InlineKeyboardButton(f"{_ico(perms.get('bulk_login'))} لاگین دسته‌ای", callback_data=f"opm_perm_{op_uid}_bulk_login"),
        types.InlineKeyboardButton("🎯 تغییر سهمیه", callback_data=f"opm_quota_{op_uid}"),
    )
    markup.add(
        types.InlineKeyboardButton("🔗 مشاهده و خروجی لینک‌های این اپراتور", callback_data=f"opm_links_{op_uid}"),
    )
    markup.add(
        types.InlineKeyboardButton("🔄 ریست مصرف سهمیه", callback_data=f"opm_reset_{op_uid}"),
        types.InlineKeyboardButton("🗑 حذف اپراتور", callback_data=f"opm_del_{op_uid}"),
    )
    markup.add(types.InlineKeyboardButton("🔙 لیست اپراتورها", callback_data="adm_operators"))

    if message_id:
        try:
            bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text, reply_markup=markup, parse_mode="HTML")
            return
        except Exception:
            pass
    bot.send_message(chat_id, text, reply_markup=markup, parse_mode="HTML")


def process_add_operator_uid(message):
    chat_id = message.chat.id
    raw = normalize_digits((message.text or "").strip())
    if raw in ("/cancel", "/start", "/help", "/admin") or raw in MENU_BUTTONS:
        operator_wizard_state.pop(chat_id, None)
        bot.send_message(chat_id, "↩️ افزودن اپراتور لغو شد.", reply_markup=get_main_keyboard(True, user_id=chat_id))
        return
    if not raw.isdigit():
        msg = bot.send_message(chat_id, "❌ آیدی عددی تلگرام نامعتبر است. فقط عدد بفرستید (یا <code>/cancel</code>):", parse_mode="HTML")
        bot.register_next_step_handler(msg, process_add_operator_uid)
        return
    uid = int(raw)
    if is_admin_user(uid):
        bot.send_message(chat_id, "ℹ️ این آیدی از قبل جزو ادمین‌های اصلی است.")
        open_operators_panel(chat_id)
        return
    operator_wizard_state[chat_id] = {"user_id": uid}
    msg = bot.send_message(chat_id, "✏️ نام یا عنوان اپراتور را وارد کنید (مثلاً <code>علی</code>):", parse_mode="HTML")
    bot.register_next_step_handler(msg, process_add_operator_name)


def process_add_operator_name(message):
    chat_id = message.chat.id
    raw = (message.text or "").strip()
    if raw in ("/cancel", "/start", "/help", "/admin") or raw in MENU_BUTTONS:
        operator_wizard_state.pop(chat_id, None)
        bot.send_message(chat_id, "↩️ افزودن اپراتور لغو شد.", reply_markup=get_main_keyboard(True, user_id=chat_id))
        return
    st = operator_wizard_state.get(chat_id)
    if not st:
        open_operators_panel(chat_id)
        return
    st["name"] = raw[:40] if raw else f"اپراتور {st['user_id']}"
    msg = bot.send_message(
        chat_id,
        "🎯 <b>سهمیه ایجاد لینک</b> این اپراتور را به عدد وارد کنید:\n(برای سهمیه نامحدود عدد <code>0</code> را بفرستید):",
        parse_mode="HTML",
    )
    bot.register_next_step_handler(msg, process_add_operator_quota)


def process_add_operator_quota(message):
    chat_id = message.chat.id
    raw = normalize_digits((message.text or "").strip())
    if raw in ("/cancel", "/start", "/help", "/admin") or raw in MENU_BUTTONS:
        operator_wizard_state.pop(chat_id, None)
        bot.send_message(chat_id, "↩️ افزودن اپراتور لغو شد.", reply_markup=get_main_keyboard(True, user_id=chat_id))
        return
    if not raw.isdigit():
        msg = bot.send_message(chat_id, "❌ لطفاً فقط عدد وارد کنید (مثلاً <code>50</code> یا <code>0</code> برای نامحدود):", parse_mode="HTML")
        bot.register_next_step_handler(msg, process_add_operator_quota)
        return
    st = operator_wizard_state.pop(chat_id, None)
    if not st:
        open_operators_panel(chat_id)
        return
    op_data = {
        "user_id": st["user_id"],
        "name": st["name"],
        "quota": int(raw),
        "used": 0,
        "perms": {"otp_link": True, "set_pw": True, "bulk_login": False},
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    save_operator(op_data)
    bot.send_message(chat_id, f"✅ اپراتور <b>{html.escape(op_data['name'])}</b> با موفقیت ثبت شد!", parse_mode="HTML")
    open_operator_detail(chat_id, op_data["user_id"])


def process_edit_operator_quota(message, op_uid):
    chat_id = message.chat.id
    raw = normalize_digits((message.text or "").strip())
    if raw in ("/cancel", "/start", "/help", "/admin") or raw in MENU_BUTTONS:
        open_operator_detail(chat_id, op_uid)
        return
    if not raw.isdigit():
        msg = bot.send_message(chat_id, "❌ لطفاً فقط عدد وارد کنید (مثلاً <code>100</code> یا <code>0</code> برای نامحدود):", parse_mode="HTML")
        bot.register_next_step_handler(msg, lambda m: process_edit_operator_quota(m, op_uid))
        return
    op = get_operator(op_uid)
    if op:
        op["quota"] = int(raw)
        save_operator(op)
        bot.send_message(chat_id, "✅ سهمیه اپراتور بروزرسانی شد.")
    open_operator_detail(chat_id, op_uid)


@bot.callback_query_handler(func=lambda call: call.data.startswith("opm_"))
def operator_mgmt_callback(call):
    if not is_admin_user(call.from_user.id):
        return
    chat_id = call.message.chat.id
    msg_id = call.message.message_id
    data = call.data
    bot.answer_callback_query(call.id)

    if data == "opm_add":
        msg = bot.send_message(
            chat_id,
            "➕ <b>افزودن اپراتور جدید</b>\n\nآیدی عددی تلگرام (User ID) اپراتور را وارد کنید (یا <code>/cancel</code>):",
            parse_mode="HTML",
        )
        bot.register_next_step_handler(msg, process_add_operator_uid)
        return

    if data.startswith("opm_view_"):
        op_uid = int(data.replace("opm_view_", ""))
        open_operator_detail(chat_id, op_uid, message_id=msg_id)
        return

    if data.startswith("opm_perm_"):
        rest = data.replace("opm_perm_", "")
        uid_str, perm_key = rest.split("_", 1)
        op_uid = int(uid_str)
        op = get_operator(op_uid)
        if op:
            perms = op.setdefault("perms", {})
            perms[perm_key] = not bool(perms.get(perm_key, False))
            save_operator(op)
        open_operator_detail(chat_id, op_uid, message_id=msg_id)
        return

    if data.startswith("opm_quota_"):
        op_uid = int(data.replace("opm_quota_", ""))
        msg = bot.send_message(
            chat_id,
            "🎯 سهمیه جدید ایجاد لینک را به عدد وارد کنید (<code>0</code> = نامحدود، <code>/cancel</code> = لغو):",
            parse_mode="HTML",
        )
        bot.register_next_step_handler(msg, lambda m: process_edit_operator_quota(m, op_uid))
        return

    if data.startswith("opm_reset_"):
        op_uid = int(data.replace("opm_reset_", ""))
        op = get_operator(op_uid)
        if op:
            op["used"] = 0
            save_operator(op)
        open_operator_detail(chat_id, op_uid, message_id=msg_id)
        return

    if data.startswith("opm_links_"):
        op_uid = data.replace("opm_links_", "")
        prefs = get_user_export_prefs(chat_id)
        prefs["owner_filter"] = op_uid
        open_export_menu(chat_id, message_id=msg_id, user_id=call.from_user.id)
        return

    if data.startswith("opm_del_"):
        op_uid = int(data.replace("opm_del_", ""))
        delete_operator(op_uid)
        bot.send_message(chat_id, f"🗑 اپراتور <code>{op_uid}</code> حذف شد.", parse_mode="HTML")
        open_operators_panel(chat_id, message_id=msg_id)
        return


def process_restore_backup_file(message):
    chat_id = message.chat.id
    if not is_admin_user(message.from_user.id):
        return
    if message.text and (message.text.startswith("/") or message.text in MENU_BUTTONS):
        bot.send_message(chat_id, "↩️ عملیات بازیابی بکاپ لغو شد.", reply_markup=get_main_keyboard(True, user_id=chat_id))
        return
    if not message.document:
        msg = bot.send_message(chat_id, "❌ لطفاً فایل بکاپ <code>.json</code> را به‌صورت فایل ارسال کنید (یا <code>/cancel</code>):", parse_mode="HTML")
        bot.register_next_step_handler(msg, process_restore_backup_file)
        return
    try:
        file_info = bot.get_file(message.document.file_id)
        raw_bytes = bot.download_file(file_info.file_path)
        bkp_data = json.loads(raw_bytes.decode("utf-8"))
        counts = restore_full_backup_json(bkp_data)
        bot.send_message(
            chat_id,
            "✅ <b>بازیابی بکاپ با موفقیت انجام شد!</b>\n\n"
            f"• لینک‌های کل: <b>{counts['bulk_accounts']}</b>\n"
            f"• لینک‌های تفکیک‌شده اپراتورها: <b>{counts['owner_links']}</b>\n"
            f"• رمزهای ذخیره‌شده: <b>{counts['account_passwords']}</b>\n"
            f"• سشن‌های فعال: <b>{counts['sessions']}</b>\n"
            f"• اپراتورها: <b>{counts['operators']}</b>\n"
            f"• پروکسی‌ها: <b>{counts['proxies']}</b>",
            parse_mode="HTML",
            reply_markup=get_main_keyboard(True, user_id=chat_id),
        )
    except Exception as e:
        bot.send_message(
            chat_id,
            f"❌ خطا در بازیابی فایل بکاپ: {html.escape(str(e))}",
            parse_mode="HTML",
            reply_markup=get_main_keyboard(True, user_id=chat_id),
        )


# ================= OTP Link Creation Flow =================
def start_otp_link_flow(chat_id, user_id=None):
    uid = user_id if user_id is not None else chat_id
    bulk_pw_set_sessions.pop(chat_id, None)
    user_data.pop(chat_id, None)
    msg = bot.send_message(
        chat_id,
        "📲 <b>ساخت لینک با OTP</b>\n\n"
        "لطفاً شماره موبایل ۱۱ رقمی (مثلاً <code>09123456789</code>) را وارد کنید:\n"
        "(برای لغو <code>/cancel</code> بفرستید)",
        parse_mode="HTML",
        reply_markup=get_main_keyboard(is_admin_user(uid), user_id=uid),
    )
    bot.register_next_step_handler(msg, process_otp_link_phone_step)


@bot.message_handler(func=lambda m: m.text == BTN_OTP_LINK)
def otp_link_button_handler(message):
    uid = message.from_user.id
    if not is_authorized_user(uid) or not has_permission(uid, "otp_link"):
        return
    allowed, _, used, quota = check_operator_quota(uid)
    if not allowed:
        bot.send_message(
            message.chat.id,
            f"⛔ سهمیه ایجاد لینک شما به پایان رسیده است ({used}/{quota}).",
            reply_markup=get_main_keyboard(is_admin_user(uid), user_id=uid),
        )
        return
    start_otp_link_flow(message.chat.id, user_id=uid)


def process_otp_link_phone_step(message):
    chat_id = message.chat.id
    is_admin = message.from_user.id in ADMIN_IDS
    raw = (message.text or "").strip()

    if raw in ("/cancel", "/start", "/help", "/admin") or raw in MENU_BUTTONS:
        user_data.pop(chat_id, None)
        bot.send_message(chat_id, "↩️ عملیات ساخت لینک با OTP لغو شد.", reply_markup=get_main_keyboard(is_admin, user_id=chat_id))
        return

    phone = normalize_digits(raw)
    if not (phone.startswith("09") and len(phone) == 11 and phone.isdigit()):
        msg = bot.send_message(
            chat_id,
            "❌ شماره موبایل معتبر نیست. لطفاً یک شماره ۱۱ رقمی با شروع <code>09</code> وارد کنید (یا <code>/cancel</code>):",
            parse_mode="HTML",
        )
        bot.register_next_step_handler(msg, process_otp_link_phone_step)
        return

    logs = [f"====== [ ساخت لینک با OTP برای: {phone} ] ======"]
    bot.send_message(chat_id, f"⏳ در حال ارسال کد تایید پیامکی (OTP) برای شماره <code>{phone}</code>...", parse_mode="HTML")

    proxies = get_proxies_for_chat(chat_id)
    ok, res_or_err = initiate_otp_login(
        phone,
        proxies,
        logs,
        redirect_uri="https://www.digikala.com/sso-redirect/?back-url=%2Fprofile%2F",
    )
    if not ok:
        send_final_file(
            chat_id,
            f"❌ ارسال کد تایید برای {phone} ناموفق بود: {res_or_err}",
            logs,
            is_admin=is_admin,
        )
        return

    user_data[chat_id] = res_or_err
    msg_reply = bot.send_message(
        chat_id,
        f"✅ کد تایید برای <code>{phone}</code> ارسال شد!\n\nلطفاً کد ورود ۵ یا ۶ رقمی را بفرستید (یا <code>/cancel</code> برای لغو):",
        parse_mode="HTML",
    )
    bot.register_next_step_handler(msg_reply, process_code_step)


# ================= Bulk Set Password via OTP Flow =================
def start_bulk_pw_set_flow(chat_id, user_id=None):
    uid = user_id if user_id is not None else chat_id
    user_data.pop(chat_id, None)
    bulk_pw_set_sessions.pop(chat_id, None)
    msg = bot.send_message(
        chat_id,
        "🔑 <b>رمزدار کردن دسته‌ای حساب‌ها (با OTP)</b>\n\n"
        "ابتدا <b>رمز عبوری</b> که می‌خواهید روی همه حساب‌های این نوبت تنظیم شود را وارد کنید:\n"
        "<i>(پیشنهاد دیجی‌کالا: حداقل ۸ کاراکتر شامل حروف بزرگ و کوچک انگلیسی، عدد و علامت مثل <code>@</code> یا <code>#</code>)</i>\n\n"
        "این رمز برای تمام شماره‌هایی که در ادامه وارد می‌کنید استفاده می‌شود. برای لغو <code>/cancel</code> بفرستید:",
        parse_mode="HTML",
        reply_markup=get_main_keyboard(is_admin_user(uid), user_id=uid),
    )
    bot.register_next_step_handler(msg, process_pw_set_target_password_step)


@bot.message_handler(func=lambda m: m.text == BTN_SET_ACC_PASSWORD)
def set_acc_password_button_handler(message):
    uid = message.from_user.id
    if not is_authorized_user(uid) or not has_permission(uid, "set_pw"):
        return
    start_bulk_pw_set_flow(message.chat.id, user_id=uid)


def _finish_pw_set_session(chat_id, is_admin, intro_text="🏁 عملیات رمزدار کردن حساب‌ها به پایان رسید."):
    sess = bulk_pw_set_sessions.pop(chat_id, None)
    if not sess:
        bot.send_message(chat_id, intro_text, reply_markup=get_main_keyboard(is_admin, user_id=chat_id))
        return

    done_cnt = sess.get("done_count", 0)
    fail_cnt = sess.get("failed_count", 0)
    results = sess.get("results", [])
    summary = (
        f"{intro_text}\n\n"
        f"📊 <b>گزارش این نوبت:</b>\n"
        f"• ✅ رمزدار شده: <b>{done_cnt}</b>\n"
        f"• ❌ ناموفق: <b>{fail_cnt}</b>"
    )
    if results:
        preview = "\n".join(results[-25:])
        summary += f"\n\n📋 <b>نتایج:</b>\n{preview}"
    bot.send_message(chat_id, summary, parse_mode="HTML", reply_markup=get_main_keyboard(is_admin, user_id=chat_id))


def process_pw_set_target_password_step(message):
    chat_id = message.chat.id
    is_admin = message.from_user.id in ADMIN_IDS
    raw = (message.text or "").strip()

    if raw in ("/cancel", "/start", "/help", "/admin", BTN_FINISH_PW_SET) or raw in MENU_BUTTONS:
        _finish_pw_set_session(chat_id, is_admin, "↩️ عملیات رمزدار کردن لغو شد.")
        return

    if len(raw) < 6:
        msg = bot.send_message(
            chat_id,
            "❌ رمز عبور خیلی کوتاه است (حداقل ۶ کاراکتر و ترجیحاً ۸ کاراکتر شامل حروف بزرگ/کوچک، عدد و علامت). دوباره رمز را بفرستید یا <code>/cancel</code> بزنید:",
            parse_mode="HTML",
        )
        bot.register_next_step_handler(msg, process_pw_set_target_password_step)
        return

    try:
        bot.delete_message(chat_id, message.message_id)
    except Exception:
        pass

    existing = bulk_pw_set_sessions.get(chat_id)
    if existing:
        existing["password"] = raw
        existing.pop("pending_otp", None)
    else:
        bulk_pw_set_sessions[chat_id] = {
            "password": raw,
            "done_count": 0,
            "failed_count": 0,
            "results": [],
        }

    msg = bot.send_message(
        chat_id,
        "✅ رمز هدف با موفقیت ثبت شد (پیام رمز برای امنیت حذف شد).\n\n"
        "📱 اکنون <b>شماره موبایل</b> حساب را بفرستید تا کد OTP ارسال شود:",
        parse_mode="HTML",
        reply_markup=get_pw_set_keyboard(include_skip=False),
    )
    bot.register_next_step_handler(msg, process_pw_set_phone_step)


def process_pw_set_phone_step(message):
    chat_id = message.chat.id
    is_admin = message.from_user.id in ADMIN_IDS
    raw = (message.text or "").strip()

    if raw in ("/cancel", "/start", "/help", "/admin", BTN_FINISH_PW_SET) or raw in MENU_BUTTONS:
        _finish_pw_set_session(chat_id, is_admin)
        return

    if raw == BTN_CHANGE_TARGET_PW:
        msg = bot.send_message(
            chat_id,
            "🔄 رمز عبور هدف جدید را وارد کنید (برای پایان <code>/cancel</code>):",
            parse_mode="HTML",
            reply_markup=get_pw_set_keyboard(include_skip=False),
        )
        bot.register_next_step_handler(msg, process_pw_set_target_password_step)
        return

    sess = bulk_pw_set_sessions.get(chat_id)
    if not sess or not sess.get("password"):
        bot.send_message(chat_id, "⚠️ نشست رمزدار کردن منقضی شد. دوباره دکمه را بزنید.", reply_markup=get_main_keyboard(is_admin, user_id=chat_id))
        return

    phone = normalize_digits(raw)
    if not (phone.startswith("09") and len(phone) == 11 and phone.isdigit()):
        msg = bot.send_message(
            chat_id,
            "❌ شماره موبایل معتبر نیست. لطفاً شماره ۱۱ رقمی با شروع <code>09</code> بفرستید یا دکمه پایان را بزنید:",
            parse_mode="HTML",
            reply_markup=get_pw_set_keyboard(include_skip=False),
        )
        bot.register_next_step_handler(msg, process_pw_set_phone_step)
        return

    logs = [f"====== [ رمزدار کردن حساب با OTP برای: {phone} ] ======"]
    bot.send_message(chat_id, f"⏳ در حال ارسال کد تایید (OTP) برای <code>{phone}</code>...", parse_mode="HTML")

    proxies = get_proxies_for_chat(chat_id)
    ok, res_or_err = initiate_otp_login(
        phone,
        proxies,
        logs,
        redirect_uri="https://accounts.digikala.com/personal",
    )
    if not ok:
        sess["failed_count"] += 1
        sess["results"].append(f"❌ <code>{phone}</code> — {html.escape(str(res_or_err)[:80])}")
        msg = bot.send_message(
            chat_id,
            f"❌ ارسال کد تایید برای <code>{phone}</code> ناموفق بود:\n{html.escape(str(res_or_err))}\n\n"
            f"📊 موفق: <b>{sess['done_count']}</b> | ناموفق: <b>{sess['failed_count']}</b>\n"
            "📱 شماره موبایل بعدی (یا همین شماره برای تلاش مجدد) را بفرستید:",
            parse_mode="HTML",
            reply_markup=get_pw_set_keyboard(include_skip=False),
        )
        bot.register_next_step_handler(msg, process_pw_set_phone_step)
        return

    sess["pending_otp"] = res_or_err
    msg_code = bot.send_message(
        chat_id,
        f"✅ کد تایید برای <code>{phone}</code> ارسال شد!\n\n"
        "💬 کد ۵ یا ۶ رقمی پیامک‌شده را بفرستید:",
        parse_mode="HTML",
        reply_markup=get_pw_set_keyboard(include_skip=True),
    )
    bot.register_next_step_handler(msg_code, process_pw_set_code_step)


def process_pw_set_code_step(message):
    chat_id = message.chat.id
    is_admin = message.from_user.id in ADMIN_IDS
    raw = (message.text or "").strip()

    if raw in ("/cancel", "/start", "/help", "/admin", BTN_FINISH_PW_SET) or raw in MENU_BUTTONS:
        _finish_pw_set_session(chat_id, is_admin)
        return

    sess = bulk_pw_set_sessions.get(chat_id)
    if not sess or not sess.get("password"):
        bot.send_message(chat_id, "⚠️ نشست رمزدار کردن منقضی شد. دوباره دکمه را بزنید.", reply_markup=get_main_keyboard(is_admin, user_id=chat_id))
        return

    if raw == BTN_CHANGE_TARGET_PW:
        sess.pop("pending_otp", None)
        msg = bot.send_message(
            chat_id,
            "🔄 رمز عبور هدف جدید را وارد کنید:",
            reply_markup=get_pw_set_keyboard(include_skip=False),
        )
        bot.register_next_step_handler(msg, process_pw_set_target_password_step)
        return

    if raw == BTN_SKIP_PHONE:
        sess.pop("pending_otp", None)
        msg = bot.send_message(
            chat_id,
            "⏭ شماره فعلی رد شد.\n\n📱 شماره موبایل بعدی را بفرستید:",
            reply_markup=get_pw_set_keyboard(include_skip=False),
        )
        bot.register_next_step_handler(msg, process_pw_set_phone_step)
        return

    otp_state = sess.pop("pending_otp", None)
    if not otp_state:
        msg = bot.send_message(
            chat_id,
            "⚠️ نشست OTP این شماره منقضی شده است. لطفاً شماره موبایل را دوباره بفرستید:",
            reply_markup=get_pw_set_keyboard(include_skip=False),
        )
        bot.register_next_step_handler(msg, process_pw_set_phone_step)
        return

    code = normalize_digits(raw)
    phone = otp_state["phone"]
    logs = otp_state["logs"]
    target_pw = sess["password"]

    bot.send_message(chat_id, f"⏳ در حال ورود با OTP و تنظیم رمز عبور برای <code>{phone}</code>...", parse_mode="HTML")
    logs.append(f"💬 کد وارد شده: {code}")

    try:
        auth_code, err_otp = verify_otp_for_auth_code(otp_state, code)
        if not auth_code:
            sess["failed_count"] += 1
            sess["results"].append(f"❌ <code>{phone}</code> — کد تایید نامعتبر ({html.escape(str(err_otp)[:60])})")
            msg = bot.send_message(
                chat_id,
                f"❌ کد تایید برای <code>{phone}</code> پذیرفته نشد ({html.escape(str(err_otp))}).\n\n"
                f"📊 موفق: <b>{sess['done_count']}</b> | ناموفق: <b>{sess['failed_count']}</b>\n"
                "📱 شماره موبایل بعدی را بفرستید:",
                parse_mode="HTML",
                reply_markup=get_pw_set_keyboard(include_skip=False),
            )
            bot.register_next_step_handler(msg, process_pw_set_phone_step)
            return

        tokens, err_tok = exchange_auth_code_for_tokens(
            otp_state["session"],
            auth_code,
            otp_state["verifier"],
            otp_state["redirect_uri"],
            logs,
        )
        if not tokens:
            sess["failed_count"] += 1
            sess["results"].append(f"❌ <code>{phone}</code> — {html.escape(str(err_tok)[:60])}")
            msg = bot.send_message(
                chat_id,
                f"❌ خطا در دریافت توکن برای <code>{phone}</code>: {html.escape(str(err_tok))}\n\n"
                f"📊 موفق: <b>{sess['done_count']}</b> | ناموفق: <b>{sess['failed_count']}</b>\n"
                "📱 شماره موبایل بعدی را بفرستید:",
                parse_mode="HTML",
                reply_markup=get_pw_set_keyboard(include_skip=False),
            )
            bot.register_next_step_handler(msg, process_pw_set_phone_step)
            return

        pw_ok, pw_msg = set_digikala_account_password(
            otp_state["session"],
            tokens["access_token"],
            target_pw,
            logs,
        )
        if pw_ok:
            save_account_password(phone, target_pw)
            sess["done_count"] += 1
            sess["results"].append(f"✅ <code>{phone}</code>")
            msg = bot.send_message(
                chat_id,
                f"✅ رمز عبور برای شماره <code>{phone}</code> با موفقیت تنظیم شد!\n\n"
                f"📊 موفق: <b>{sess['done_count']}</b> | ناموفق: <b>{sess['failed_count']}</b>\n"
                "📱 شماره موبایل بعدی را بفرستید (با همان رمز هدف):",
                parse_mode="HTML",
                reply_markup=get_pw_set_keyboard(include_skip=False),
            )
        else:
            sess["failed_count"] += 1
            sess["results"].append(f"❌ <code>{phone}</code> — {html.escape(str(pw_msg)[:80])}")
            msg = bot.send_message(
                chat_id,
                f"❌ ورود انجام شد اما ثبت رمز برای <code>{phone}</code> ناموفق بود:\n{html.escape(str(pw_msg))}\n\n"
                f"📊 موفق: <b>{sess['done_count']}</b> | ناموفق: <b>{sess['failed_count']}</b>\n"
                "📱 شماره موبایل بعدی را بفرستید:",
                parse_mode="HTML",
                reply_markup=get_pw_set_keyboard(include_skip=False),
            )
        bot.register_next_step_handler(msg, process_pw_set_phone_step)

    except Exception as e:
        sess["failed_count"] += 1
        sess["results"].append(f"❌ <code>{phone}</code> — {html.escape(str(e)[:60])}")
        msg = bot.send_message(
            chat_id,
            f"❌ خطا در پردازش کد برای <code>{phone}</code>: {html.escape(str(e))}\n\n"
            f"📊 موفق: <b>{sess['done_count']}</b> | ناموفق: <b>{sess['failed_count']}</b>\n"
            "📱 شماره موبایل بعدی را بفرستید:",
            parse_mode="HTML",
            reply_markup=get_pw_set_keyboard(include_skip=False),
        )
        bot.register_next_step_handler(msg, process_pw_set_phone_step)


# ================= Phone & OTP Handlers =================
@bot.message_handler(func=lambda m: m.text and normalize_digits(m.text).startswith("09") and len(normalize_digits(m.text)) == 11)
def process_phone_step(message):
    uid = message.from_user.id
    if not is_authorized_user(uid) or not has_permission(uid, "otp_link"):
        return
    chat_id = message.chat.id
    is_admin = is_admin_user(uid)
    allowed, _, used, quota = check_operator_quota(uid)
    if not allowed:
        bot.send_message(
            chat_id,
            f"⛔ سهمیه ایجاد لینک شما به پایان رسیده است ({used}/{quota}).",
            reply_markup=get_main_keyboard(is_admin, user_id=uid),
        )
        return
    phone = normalize_digits(message.text)
    logs = [f"====== [ شروع عملیات برای: {phone} ] ======"]

    try:
        bot.send_message(chat_id, f"⏳ در حال برقراری ارتباط برای شماره {phone}...")
        session = requests.Session()

        proxies = get_proxies_for_chat(chat_id)
        proxy_url = pick_healthy_proxy(proxies)
        if proxy_url:
            session.proxies = {"http": proxy_url, "https": proxy_url}
            logs.append(f"🌐 Proxy in use: {proxy_url}")
        else:
            logs.append("🌐 Proxy: No Proxy (Direct Connection)")
            logs.append("⚠️ توجه: اتصال مستقیم از سرور خارج ممکن است توسط دیجی‌کالا مسدود شود.")

        session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "fa,en-US;q=0.7,en;q=0.3",
        })

        verifier, challenge = generate_pkce()
        nonce = secrets.token_urlsafe(16)
        state = secrets.token_urlsafe(16)
        redirect_uri = "https://www.digikala.com/sso-redirect/?back-url=%2Fprofile%2F"

        auth_url = (
            "https://auth.digikala.com/realms/dk-group/protocol/openid-connect/auth"
            f"?client_id=digikala-web-public&redirect_uri={urllib.parse.quote(redirect_uri)}"
            f"&response_mode=fragment&response_type=code&scope=openid&nonce={nonce}&state={state}"
            f"&code_challenge={challenge}&code_challenge_method=S256"
        )

        session.headers.update({"Referer": "https://www.digikala.com/"})
        res = session.get(auth_url, timeout=(10, 18))
        logs.append(f"▶️ GET Auth URL | Status: {res.status_code}")

        if res.status_code == 403:
            mark_proxy_bad(proxy_url)
            send_final_file(chat_id, "❌ آی‌پی پروکسی فعلی مسدود بود (403) و موقتاً کنار گذاشته شد. دوباره تلاش کنید.", logs, is_admin=is_admin)
            return

        soup = BeautifulSoup(res.text, "html.parser")
        form = soup.find("form")

        if not form:
            send_final_file(chat_id, "❌ خطا: فرم ورود در سایت یافت نشد.", logs, is_admin=is_admin)
            return

        action_url = form.get("action").replace("&amp;", "&")
        phone_payload = extract_hidden_inputs(form)
        phone_payload.update({"username": phone, "rememberMe": "on"})
        session.headers.update({"Referer": res.url})
        res = session.post(action_url, data=phone_payload, timeout=(10, 18))
        logs.append(f"◀️ POST Phone Response | Status: {res.status_code}")

        soup = BeautifulSoup(res.text, "html.parser")
        saved_password = get_user_password(chat_id)

        if soup.find("input", {"name": "password"}) or soup.find("input", {"type": "password"}):
            logs.append("⚠️ درخواست رمز عبور مشاهده شد.")
            if saved_password:
                form_pw = soup.find("form", {"id": "dk-form-login"}) or soup.find("form")
                pw_input = soup.find("input", {"name": "password"}) or soup.find("input", {"type": "password"})
                if form_pw and pw_input and form_pw.get("action"):
                    pw_action = urllib.parse.urljoin(res.url, form_pw.get("action").replace("&amp;", "&"))
                    pw_payload = extract_all_form_inputs(form_pw)
                    pw_payload[pw_input.get("name") or "password"] = saved_password
                    session.headers.update({"Referer": res.url})
                    pw_res = session.post(pw_action, data=pw_payload, allow_redirects=False, timeout=(10, 18))
                    logs.append(f"▶️ POST Password | Status: {pw_res.status_code}")
                    auth_code, curr_res = follow_oidc_redirects_for_code(session, pw_res, logs)
                    if auth_code:
                        logs.append("✅ ورود با رمز عبور موفقیت‌آمیز بود.")
                        finalize_authenticated_session(
                            chat_id, phone, session, verifier, redirect_uri, auth_code, logs, is_admin=is_admin, password=saved_password, owner_id=uid
                        )
                        return

                    if curr_res.status_code == 200:
                        soup_after_pw = BeautifulSoup(curr_res.text, "html.parser")
                        if soup_after_pw.find("input", {"name": "password"}) or soup_after_pw.find("input", {"type": "password"}):
                            err_txt = extract_html_error(curr_res.text)
                            logs.append(f"❌ ورود با رمز عبور ناموفق بود: {err_txt or 'رمز اشتباه'}")
                            send_final_file(
                                chat_id,
                                f"❌ ورود با رمز عبور ناموفق بود ({err_txt or 'رمز اشتباه'}). با دکمه «🔐 تنظیم رمز عبور» رمز را اصلاح کنید.",
                                logs,
                                is_admin=is_admin,
                            )
                            return
                        soup = soup_after_pw
                        res = curr_res

            otp_exec_input = soup.find("input", {"id": "otp-auth-execution"})
            if otp_exec_input and otp_exec_input.has_attr("value"):
                exec_val = otp_exec_input["value"]
                form_login = soup.find("form", {"id": "dk-form-login"})
                form_action = form_login.get("action") if form_login else action_url
                if form_action:
                    form_action = form_action.replace("&amp;", "&")
                    session.headers.update({"Referer": res.url})
                    payload = {"authenticationExecution": exec_val}
                    res = session.post(form_action, data=payload, timeout=(10, 18))
                    logs.append(f"◀️ OTP Switch Response | Status: {res.status_code}")
                    soup = BeautifulSoup(res.text, "html.parser")
            else:
                logs.append("❌ خطا: رمز عبور تنظیم نشده یا فیلد otp-auth-execution پیدا نشد.")
                send_final_file(
                    chat_id,
                    "❌ اکانت رمز عبور دارد اما رمزی تنظیم نکرده‌اید (با دکمه «🔐 تنظیم رمز عبور» رمز را ثبت کنید).",
                    logs,
                    is_admin=is_admin,
                )
                return
        else:
            logs.append("⚡ اکانت بدون رمز عبور است. هدایت مستقیم به پیامک.")

        form_otp = soup.find("form")
        if not form_otp or not soup.find("input", {"name": "code"}):
            snippet = res.text[:250].replace("\n", " ")
            logs.append(f"❌ فرم دریافت پیامک یافت نشد:\n{snippet}")
            send_final_file(chat_id, "❌ فرم پیامک باز نشد. پروکسی خود را تغییر دهید.", logs, is_admin=is_admin)
            return

        otp_action_url = form_otp.get("action").replace("&amp;", "&")
        otp_hidden_fields = extract_hidden_inputs(form_otp)
        session.headers.update({"Referer": res.url})

        user_data[chat_id] = {
            "phone": phone,
            "session": session,
            "otp_action_url": otp_action_url,
            "otp_hidden_fields": otp_hidden_fields,
            "verifier": verifier,
            "redirect_uri": redirect_uri,
            "logs": logs,
        }

        msg_reply = bot.send_message(chat_id, "✅ پیامک ارسال شد!\n\nلطفاً کد تایید ۵ یا ۶ رقمی را بفرستید (یا /cancel برای لغو):")
        bot.register_next_step_handler(msg_reply, process_code_step)

    except requests.exceptions.ProxyError:
        mark_proxy_bad(proxy_url)
        send_final_file(chat_id, "❌ پروکسی شما کار نمی‌کند و موقتاً کنار گذاشته شد، دوباره امتحان کنید.", logs, is_admin=is_admin)
    except requests.exceptions.Timeout:
        mark_proxy_bad(proxy_url)
        send_final_file(chat_id, "❌ زمان اتصال به سرور دیجی‌کالا به پایان رسید (Timeout).", logs, is_admin=is_admin)
    except Exception as e:
        bot.send_message(chat_id, f"❌ خطای پیش‌بینی نشده در شروع عملیات: {str(e)}", reply_markup=get_main_keyboard(is_admin, user_id=chat_id))


def process_code_step(message):
    chat_id = message.chat.id
    is_admin = message.from_user.id in ADMIN_IDS

    if message.text and (message.text.startswith("/") or message.text in MENU_BUTTONS):
        user_data.pop(chat_id, None)
        bot.send_message(chat_id, "↩️ عملیات ورود لغو شد.", reply_markup=get_main_keyboard(is_admin, user_id=chat_id))
        return

    code = normalize_digits((message.text or "").strip())

    if chat_id not in user_data:
        bot.send_message(chat_id, "⚠️ نشست شما منقضی شد. لطفاً مجدداً شماره را بفرستید.", reply_markup=get_main_keyboard(is_admin, user_id=chat_id))
        return

    udata = user_data[chat_id]
    session = udata["session"]
    logs = udata["logs"]
    phone = udata["phone"]

    bot.send_message(chat_id, "⏳ در حال بررسی کد و استعلام سابقه خرید...")
    logs.append(f"💬 کد وارد شده: {code}")

    try:
        otp_payload = dict(udata.get("otp_hidden_fields") or {})
        otp_payload["code"] = code

        session.headers.update({"Referer": udata["otp_action_url"]})
        res = session.post(udata["otp_action_url"], data=otp_payload, allow_redirects=False, timeout=(10, 18))
        logs.append(f"▶️ POST OTP Code | Status: {res.status_code}")

        auth_code, _ = follow_oidc_redirects_for_code(session, res, logs)

        if not auth_code:
            page_err = extract_html_error(res.text)
            if page_err:
                logs.append(f"❌ پیام صفحه دیجی‌کالا: {page_err}")
            snippet = res.text[:350].replace("\n", " ")
            logs.append(f"🔎 HTML Snippet: {snippet}")
            err_notice = f" ({page_err})" if page_err else ""
            send_final_file(
                chat_id,
                f"❌ کد تایید پذیرفته نشد یا منقضی شده است{err_notice}.",
                logs,
                is_admin=is_admin,
            )
            return

        finalize_authenticated_session(
            chat_id, phone, session, udata["verifier"], udata["redirect_uri"], auth_code, logs, is_admin=is_admin, owner_id=message.from_user.id
        )

    except Exception as e:
        bot.send_message(chat_id, f"❌ خطا در پردازش کد تایید: {str(e)}", reply_markup=get_main_keyboard(is_admin, user_id=chat_id))
    finally:
        user_data.pop(chat_id, None)


# ================= Secure Gateway Web Route =================
async def web_secure_gateway(request: web.Request):
    token_key = request.match_info.get("token")
    if not redis_client:
        return web.Response(text="خطای سرویس دیتابیس", status=500)

    try:
        session_data_str = redis_client.get(f"jet_session:{token_key}")
    except Exception:
        session_data_str = None

    if not session_data_str:
        return web.Response(text="پیوند منقضی یا نامعتبر است.", status=404, content_type="text/plain;charset=utf-8")

    user_agent = request.headers.get("User-Agent", "")
    app_header = request.headers.get("X-Client-App", "")

    if app_header == APP_SECRET_HEADER or "JetAppClient" in user_agent:
        return web.json_response({"status": "success", "session": json.loads(session_data_str)})

    html_blocked = (
        '<html dir="rtl" lang="fa"><meta charset="UTF-8">'
        '<body style="font-family:Tahoma;text-align:center;margin-top:50px;">'
        "<h3>دسترسی مسدود است</h3><p>لینک فقط در اپلیکیشن باز می‌شود.</p>"
        "</body></html>"
    )
    return web.Response(text=html_blocked, content_type="text/html")


def run_bot():
    logging.info("🤖 ربات تلگرام روشن شد...")
    while True:
        try:
            bot.infinity_polling(skip_pending=True, timeout=20, long_polling_timeout=20)
        except Exception as e:
            logging.error(f"Polling Crash Restarting... {e}")
            time.sleep(3)


if __name__ == "__main__":
    t = threading.Thread(target=run_bot, daemon=True)
    t.start()

    app = web.Application()
    app.router.add_get("/auth/{token}", web_secure_gateway)
    logging.info(f"🌐 وب‌سرور روی پورت {PORT} روشن شد...")
    web.run_app(app, host="0.0.0.0", port=PORT)
