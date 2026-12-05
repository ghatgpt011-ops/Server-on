import asyncio
import json
import os
import re
from threading import Thread
from urllib.parse import urlparse

from flask import Flask, jsonify, make_response, request
from telethon import TelegramClient, functions
from telethon.errors import (
    FloodWaitError,
    InviteHashExpiredError,
    InviteHashInvalidError,
    PhoneCodeEmptyError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    SessionPasswordNeededError,
    UserAlreadyParticipantError,
)
from telethon.sessions import StringSession

API_ID = int(os.environ.get("TG_API_ID") or 28039994)
API_HASH = (os.environ.get("TG_API_HASH") or "00877cdcd706564a4de6abf7f7d64349").strip()
PORT = int(os.environ.get("PORT") or 8080)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SESSION_FILE = os.path.join(BASE_DIR, "tg_session.txt")
STATE_FILE = os.path.join(BASE_DIR, "tg_state.json")

app = Flask(__name__)

loop = None
client = None
pending_phone = ""
pending_hash = ""
need_2fa = False
connected_user = ""
auth_status = "آماده ورود شماره تلگرام"

jobs = []
job_seq = 1
server_logs = []


def add_log(msg: str) -> None:
    server_logs.append(str(msg))
    if len(server_logs) > 120:
        del server_logs[: len(server_logs) - 120]


def load_session() -> str:
    if os.path.exists(SESSION_FILE):
        try:
            with open(SESSION_FILE, "r", encoding="utf-8") as f:
                return f.read().strip()
        except OSError:
            return ""
    return ""


def save_session(s: str) -> None:
    if not s:
        return
    try:
        with open(SESSION_FILE, "w", encoding="utf-8") as f:
            f.write(s.strip())
    except OSError:
        pass


def save_jobs() -> None:
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump({"job_seq": job_seq, "jobs": jobs}, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


def load_jobs() -> None:
    global job_seq
    if not os.path.exists(STATE_FILE):
        return
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            job_seq = int(d.get("job_seq") or 1)
            for item in d.get("jobs") or []:
                if isinstance(item, dict):
                    item["running"] = False
                    item["heal_state"] = "متوقف"
                    jobs.append(item)
    except Exception:
        pass


def normalize_phone(p: str) -> str:
    s = re.sub(r"[\s\-]+", "", (p or "").strip())
    if s.startswith("00"):
        s = "+" + s[2:]
    elif s.startswith("09") and len(s) == 11:
        s = "+98" + s[1:]
    elif s and not s.startswith("+") and s.isdigit():
        s = "+" + s
    return s


def parse_target(raw: str):
    s = (raw or "").strip().replace("\u200f", "").replace("\u200e", "")
    if not s:
        return ""
    if s.lstrip("-").isdigit():
        return int(s)
    if s.startswith("@"):
        return s[1:].strip()
    if "t.me/" in s or "telegram.me/" in s or "telegram.dog/" in s:
        u = s if s.startswith("http") else "https://" + s
        parts = [p for p in urlparse(u).path.split("/") if p]
        if parts:
            if parts[0] == "s" and len(parts) >= 2:
                parts = parts[1:]
            if parts[0] == "c" and len(parts) >= 2 and parts[1].isdigit():
                return int(f"-100{parts[1]}")
            if not parts[0].startswith("+"):
                return parts[0]
    return s


def parse_msg_link(link_raw: str):
    s = (link_raw or "").strip().replace("\u200f", "").replace("\u200e", "")
    u = s if s.startswith("http") else "https://" + s
    parts = [p for p in urlparse(u).path.split("/") if p]
    if parts and parts[0] == "s":
        parts = parts[1:]
    if len(parts) >= 3 and parts[0] == "c" and parts[1].isdigit() and parts[2].isdigit():
        return int(f"-100{parts[1]}"), int(parts[2])
    if len(parts) >= 2 and parts[-1].isdigit():
        return parts[0].lstrip("@"), int(parts[-1])
    return "", 0


def parse_invite_link(link_raw: str):
    s = (link_raw or "").strip().replace("\u200f", "").replace("\u200e", "")
    if not s:
        return "", ""
    if s.startswith("@"):
        return "username", s[1:].strip()
    u = s if s.startswith("http") else "https://" + s
    parts = [p for p in urlparse(u).path.split("/") if p]
    if parts:
        if parts[0] == "s" and len(parts) >= 2:
            parts = parts[1:]
        if parts[0].startswith("+"):
            return "hash", parts[0][1:].strip()
        if parts[0] == "joinchat" and len(parts) >= 2:
            return "hash", parts[1].strip()
        if parts[0] not in ("c", "addstickers", "proxy", "socks"):
            return "username", parts[0].lstrip("@").strip()
    if re.fullmatch(r"[A-Za-z0-9_]{4,64}", s):
        return "username", s
    return "", ""


def run_coro(coro, timeout=30):
    if not loop or loop.is_closed():
        return {"ok": False, "msg": "حلقه سرور در حال راه‌اندازی است."}
    fut = asyncio.run_coroutine_threadsafe(coro, loop)
    try:
        return fut.result(timeout=timeout)
    except Exception as e:
        return {"ok": False, "msg": f"خطا: {e}"}


async def make_client(session_str: str = ""):
    global client
    if client is not None:
        try:
            await client.disconnect()
        except Exception:
            pass
    client = TelegramClient(StringSession(session_str), API_ID, API_HASH)
    await client.connect()
    return client


async def is_logged_in() -> bool:
    if client is None:
        return False
    try:
        if not client.is_connected():
            await client.connect()
        return bool(await client.is_user_authorized())
    except Exception:
        return False


async def restore_session():
    global connected_user, auth_status
    saved = load_session()
    if not saved:
        return
    try:
        c = await make_client(saved)
        if await c.is_user_authorized():
            me = await c.get_me()
            connected_user = f"{me.first_name or ''} {me.last_name or ''}".strip() or (me.phone or "متصل")
            auth_status = f"متصل به حساب: {connected_user}"
            add_log(f"Session restored for {connected_user}")
    except Exception as e:
        add_log(f"Restore error: {e}")


async def do_send_code(raw_phone: str):
    global pending_phone, pending_hash, need_2fa, auth_status
    phone = normalize_phone(raw_phone)
    if not phone:
        auth_status = "شماره تلفن معتبر نیست."
        return {"ok": False, "msg": auth_status}

    need_2fa = False
    pending_phone = phone
    auth_status = f"در حال ارسال کد به {phone}..."
    add_log(auth_status)

    try:
        c = await make_client("")
        sent = await c.send_code_request(phone)
        pending_hash = sent.phone_code_hash
        auth_status = f"کد به {phone} ارسال شد؛ کد را وارد کنید."
        add_log(auth_status)
        return {"ok": True, "msg": auth_status, "phone": phone}
    except PhoneNumberInvalidError:
        auth_status = "شماره تلفن نامعتبر است."
        add_log(auth_status)
        return {"ok": False, "msg": auth_status}
    except FloodWaitError as fw:
        auth_status = f"محدودیت زمانی تلگرام: {fw.seconds} ثانیه صبر کنید."
        add_log(auth_status)
        return {"ok": False, "msg": auth_status}
    except Exception as e:
        auth_status = f"خطا در ارسال کد: {e}"
        add_log(auth_status)
        return {"ok": False, "msg": auth_status}


async def do_verify_code(code: str, password: str = ""):
    global connected_user, need_2fa, auth_status
    code = (code or "").strip()
    password = (password or "").strip()

    if client is None:
        auth_status = "ابتدا شماره را وارد کرده و «ارسال کد» را بزنید."
        return {"ok": False, "msg": auth_status}
    if not code and not password:
        auth_status = "کد تایید یا رمز دومرحله‌ای را وارد کنید."
        return {"ok": False, "msg": auth_status}

    try:
        if not client.is_connected():
            await client.connect()
        try:
            if code:
                await client.sign_in(phone=pending_phone, code=code, phone_code_hash=pending_hash)
            elif password:
                await client.sign_in(password=password)
        except SessionPasswordNeededError:
            need_2fa = True
            if password:
                await client.sign_in(password=password)
            else:
                auth_status = "رمز دومرحله‌ای (2FA) را وارد کنید."
                return {"ok": True, "need_2fa": True, "msg": auth_status}

        need_2fa = False
        save_session(client.session.save())
        me = await client.get_me()
        connected_user = f"{me.first_name or ''} {me.last_name or ''}".strip() or pending_phone
        auth_status = f"متصل به حساب: {connected_user}"
        add_log(f"Logged in as {connected_user}")
        return {"ok": True, "msg": auth_status}
    except (PhoneCodeInvalidError, PhoneCodeExpiredError, PhoneCodeEmptyError):
        auth_status = "کد واردشده اشتباه یا منقضی شده است."
        return {"ok": False, "msg": auth_status}
    except Exception as e:
        auth_status = f"خطا در تایید کد: {e}"
        return {"ok": False, "msg": auth_status}


async def do_get_groups(kind: str):
    if not await is_logged_in():
        return []
    dialogs = await client.get_dialogs(limit=150)
    out = []
    seen = set()

    for d in dialogs:
        ent = d.entity
        if ent is None:
            continue
        cid = str(d.id)
        if cid in seen:
            continue
        title = str(d.name or d.title or cid).strip()

        if kind == "group":
            if d.is_group and not bool(getattr(ent, "broadcast", False)):
                seen.add(cid)
                out.append({"id": cid, "name": title, "kind": "group"})
        elif kind == "private":
            if d.is_user and not bool(getattr(ent, "bot", False)):
                seen.add(cid)
                out.append({"id": cid, "name": title, "kind": "private"})

    return out


async def do_remote_inspect(link_raw: str):
    kind, val = parse_invite_link(link_raw)
    if not kind or not val:
        return {"ok": False, "msg": "لینک یا یوزرنیم معتبر نیست."}
    if not await is_logged_in():
        return {"ok": False, "msg": "ابتدا به حساب تلگرام متصل شوید."}

    try:
        if kind == "hash":
            res = await client(functions.messages.CheckChatInviteRequest(hash=val))
            chat_obj = getattr(res, "chat", None)
            title = getattr(res, "title", None) or getattr(chat_obj, "title", None) or "گروه خصوصی"
            p_count = getattr(res, "participants_count", None) or getattr(chat_obj, "participants_count", 0)
            return {"ok": True, "type_label": "لینک دعوت", "title": str(title), "members_count": int(p_count or 0)}
        ent = await client.get_entity(val)
        title = getattr(ent, "title", None) or getattr(ent, "first_name", None) or val
        p_count = getattr(ent, "participants_count", 0) or 0
        return {"ok": True, "type_label": "چت عمومی", "title": str(title), "members_count": int(p_count)}
    except (InviteHashExpiredError, InviteHashInvalidError):
        return {"ok": False, "msg": "لینک دعوت نامعتبر یا منقضی است."}
    except Exception as e:
        return {"ok": False, "msg": f"خطا در بررسی لینک: {e}"}


async def do_remote_join(link_raw: str):
    kind, val = parse_invite_link(link_raw)
    if not kind or not val:
        return {"ok": False, "msg": "لینک یا یوزرنیم معتبر نیست."}
    if not await is_logged_in():
        return {"ok": False, "msg": "ابتدا به حساب تلگرام متصل شوید."}

    try:
        if kind == "hash":
            await client(functions.messages.ImportChatInviteRequest(hash=val))
            status_txt = "عضو شد ✓"
        else:
            await client(functions.channels.JoinChannelRequest(channel=val))
            status_txt = "عضو شد ✓"
        return {
            "ok": True,
            "ok_count": 1,
            "total": 1,
            "total_ms": 0,
            "results": [{"name": connected_user or pending_phone or "اکانت", "status": status_txt, "ms": 0}],
        }
    except UserAlreadyParticipantError:
        return {
            "ok": True,
            "ok_count": 1,
            "total": 1,
            "total_ms": 0,
            "results": [{"name": connected_user or pending_phone or "اکانت", "status": "قبلاً عضو بود ✓", "ms": 0}],
        }
    except FloodWaitError as fw:
        return {"ok": False, "msg": f"محدودیت زمانی تلگرام: {fw.seconds}s"}
    except Exception as e:
        return {"ok": False, "msg": f"خطا در عضویت: {e}"}


async def job_worker(job):
    while job in jobs:
        if not job.get("running"):
            await asyncio.sleep(0.25)
            continue

        max_c = int(job.get("max_count") or 0)
        if max_c > 0 and int(job.get("ok") or 0) >= max_c:
            job["running"] = False
            job["heal_state"] = "تمام شد"
            save_jobs()
            continue

        try:
            if not await is_logged_in():
                job["running"] = False
                job["heal_state"] = "اکانت متصل نیست"
                continue

            targets = job.get("targets") or []
            if not targets:
                job["running"] = False
                continue

            dst = parse_target(targets[job.get("t_idx", 0) % len(targets)])
            if dst == "":
                job["running"] = False
                job["last_error"] = "مقصد نامعتبر است"
                continue

            mode = job.get("mode") or "spam"
            if mode == "forward":
                src_chat, msg_id = parse_msg_link(job.get("link") or "")
                if not src_chat or msg_id <= 0:
                    job["running"] = False
                    job["last_error"] = "لینک پیام نامعتبر است"
                    continue
                await client.forward_messages(dst, msg_id, from_peer=parse_target(src_chat))

            elif mode == "reply":
                _, msg_id = parse_msg_link(job.get("link") or "")
                reply_id = int(job.get("reply_msg_id") or msg_id or 0)
                if reply_id <= 0:
                    job["running"] = False
                    job["last_error"] = "شناسه پیام ریپلای نامعتبر است"
                    continue
                texts = job.get("texts") or []
                txt = texts[job.get("m_idx", 0) % len(texts)]
                job["m_idx"] = job.get("m_idx", 0) + 1
                await client.send_message(dst, txt, reply_to=reply_id)

            else:
                texts = job.get("texts") or []
                txt = texts[job.get("m_idx", 0) % len(texts)]
                job["m_idx"] = job.get("m_idx", 0) + 1
                await client.send_message(dst, txt)

            job["ok"] = int(job.get("ok") or 0) + 1
            job["t_idx"] = job.get("t_idx", 0) + 1
            job["last_error"] = ""
            job["heal_state"] = "در حال اجرا"
            await asyncio.sleep(max(0.5, float(job.get("delay_sec") or 1.5)))
        except FloodWaitError as fw:
            job["fail"] = int(job.get("fail") or 0) + 1
            job["last_error"] = f"FloodWait {fw.seconds}s"
            await asyncio.sleep(min(fw.seconds, 30))
        except Exception as e:
            job["fail"] = int(job.get("fail") or 0) + 1
            job["t_idx"] = job.get("t_idx", 0) + 1
            job["last_error"] = str(e)[:80]
            await asyncio.sleep(max(1.0, float(job.get("delay_sec") or 1.5)))


def start_loop():
    global loop
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    loop.run_until_complete(restore_session())
    loop.run_forever()


@app.after_request
def add_cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/<path:subpath>", methods=["OPTIONS"])
def handle_options(subpath):
    return make_response("", 204)


@app.route("/")
@app.route("/health")
def health():
    return jsonify({"ok": True, "connected": bool(connected_user)}), 200


@app.route("/api/send_phone")
def api_send_phone():
    phone = (request.args.get("phone") or "").strip()
    if not phone:
        msg = "شماره تلفن معتبر نیست."
        return jsonify({"ok": False, "msg": msg, "auth_msg": msg})
    res = run_coro(do_send_code(phone), timeout=30)
    return jsonify({**res, "auth_msg": auth_status})


@app.route("/api/verify_code")
def api_verify_code():
    code = (request.args.get("code") or "").strip()
    pw = (request.args.get("password") or "").strip()
    res = run_coro(do_verify_code(code, pw), timeout=30)
    return jsonify({**res, "auth_msg": auth_status, "need_2fa": need_2fa})


@app.route("/api/groups")
def api_groups():
    kind = (request.args.get("kind") or "group").strip().lower()
    if kind not in ("group", "private"):
        kind = "group"
    return jsonify(run_coro(do_get_groups(kind), timeout=25))


@app.route("/api/remote_inspect")
def api_remote_inspect():
    return jsonify(run_coro(do_remote_inspect(request.args.get("link") or ""), timeout=20))


@app.route("/api/remote_join_all")
def api_remote_join_all():
    return jsonify(run_coro(do_remote_join(request.args.get("link") or ""), timeout=25))


@app.route("/api/add_job")
def api_add_job():
    global job_seq
    if not run_coro(is_logged_in(), timeout=15):
        return jsonify({"ok": False, "msg": "ابتدا به حساب تلگرام متصل شوید."})

    mode = (request.args.get("mode") or "spam").strip().lower()
    if mode not in ("spam", "forward", "reply"):
        mode = "spam"

    targets = [t.strip() for t in re.split(r"[,\n]+", request.args.get("targets") or "") if t.strip()]
    texts = [t.strip() for t in re.split(r"\n?\|\|\|\n?", request.args.get("texts") or request.args.get("payload") or "") if t.strip()]
    link = (request.args.get("link") or "").strip()
    delay = float(request.args.get("delay_sec") or 1.5)
    max_count = int(request.args.get("max_count") or 0)

    if not targets:
        return jsonify({"ok": False, "msg": "مقصد را وارد کنید."})

    _, parsed_msg_id = parse_msg_link(link)
    if mode == "forward" and parsed_msg_id <= 0:
        return jsonify({"ok": False, "msg": "لینک پیام معتبر وارد کنید."})
    if mode == "reply" and (not texts or parsed_msg_id <= 0):
        return jsonify({"ok": False, "msg": "برای ریپلای هم لینک پیام و هم متن را وارد کنید."})
    if mode == "spam" and not texts:
        return jsonify({"ok": False, "msg": "متن پیام را وارد کنید."})

    job = {
        "id": str(job_seq),
        "mode": mode,
        "targets": targets,
        "texts": texts,
        "link": link,
        "reply_msg_id": parsed_msg_id,
        "delay_sec": max(0.5, delay),
        "max_count": max(0, max_count),
        "t_idx": 0,
        "m_idx": 0,
        "ok": 0,
        "fail": 0,
        "last_error": "",
        "running": True,
        "heal_state": "در حال اجرا",
    }
    job_seq += 1
    jobs.append(job)
    save_jobs()
    asyncio.run_coroutine_threadsafe(job_worker(job), loop)
    return jsonify({"ok": True, "msg": f"تسک #{job['id']} شروع شد."})


@app.route("/api/job_ctrl")
def api_job_ctrl():
    jid = (request.args.get("id") or "").strip()
    act = (request.args.get("act") or "").strip()
    for j in jobs:
        if j["id"] == jid:
            if act == "toggle":
                j["running"] = not j.get("running", False)
                j["heal_state"] = "در حال اجرا" if j["running"] else "متوقف"
                if j["running"]:
                    asyncio.run_coroutine_threadsafe(job_worker(j), loop)
            elif act == "delete":
                jobs.remove(j)
            break
    save_jobs()
    return jsonify({"ok": True})


@app.route("/api/clear_logs")
def api_clear_logs():
    server_logs.clear()
    return jsonify({"ok": True})


@app.route("/api/state")
def api_state():
    acc_list = []
    if connected_user or pending_phone:
        acc_list.append({
            "key": pending_phone or "main",
            "name": connected_user or pending_phone,
            "phone": pending_phone,
            "connected": bool(connected_user),
            "active": True,
        })
    return jsonify({
        "ping": "12 ms",
        "cpu": "4",
        "ram": "22",
        "tg_connected": bool(connected_user),
        "need_2fa": need_2fa,
        "auth_msg": auth_status,
        "accounts": acc_list,
        "jobs": jobs,
        "server_logs": server_logs,
    })


load_jobs()
Thread(target=lambda: (
    (lambda lp: (asyncio.set_event_loop(lp), globals().update(loop=lp), lp.run_until_complete(restore_session()), lp.run_forever()))(asyncio.new_event_loop())
), daemon=True).start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT, threaded=True)
