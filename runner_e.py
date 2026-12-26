"""
Task runner (Telethon) - standalone, file E.
Fully separate from the repo's other scripts: its own file, secret and
workflow, so it cannot affect their automation. All private values come
from environment variables / GitHub Secrets.

Automates: Join Chats, Message Bots, View Posts.
(Surf Sites, Watch Videos, Micro Task, Faucet Task, TBM Task, Survey Task,
YouTube Earnings are left out for now.)
"""
import asyncio
import os
import random
import re
import sys
import time
from urllib.parse import parse_qs, urljoin, urlparse

import aiohttp
from telethon import TelegramClient, errors, types
from telethon.sessions import StringSession
from telethon.tl.functions.channels import GetParticipantRequest, JoinChannelRequest, LeaveChannelRequest
from telethon.tl.functions.messages import DeleteChatUserRequest, ImportChatInviteRequest
from telethon.tl.types import InputMessagesFilterPinned

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
SESSION = os.environ["SESSION_STRING"]
BOT = os.environ["BOT_E"].strip().lstrip("@")               # secret
MAX_TASKS = int(os.getenv("MAX_TASKS", "10"))
MAX_RUNTIME = int(os.getenv("MAX_RUNTIME", "900"))           # 15 min budget
VIEW_WAIT = int(os.getenv("VIEW_WAIT", "65"))                # ~1 min, per the ad's own text
LOG_KEEP = int(os.getenv("LOG_KEEP", "10"))
DEFAULT_HOLD_HOURS = float(os.getenv("DEFAULT_HOLD_HOURS", "72"))  # used if a task gives no duration
MAX_QUEUE = 80

TG_RE = re.compile(r"^(https?://(t|telegram)\.me/|tg://)", re.I)
UA = {
    "User-Agent": "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Mobile Safari/537.36"
}

client = TelegramClient(StringSession(SESSION), API_ID, API_HASH)
START = time.time()
stats = {}


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# -------------------------------------------- single Saved Messages log
LOG_MARK = "📋 Runner E log"
ENTRY_SEP = "\n───\n"


async def find_marked(mark, search):
    for kwargs in ({"filter": InputMessagesFilterPinned}, {"search": search}, {}):
        try:
            async for m in client.iter_messages("me", limit=100 if not kwargs else 10, **kwargs):
                if m and (m.raw_text or "").startswith(mark):
                    return m
        except Exception:
            pass
    return None


async def push_log(text):
    stamp = time.strftime("%d %b %H:%M")
    entry = f"[{stamp}] {text}"
    existing = await find_marked(LOG_MARK, "Runner E log")
    entries = []
    if existing:
        body = (existing.raw_text or "")[len(LOG_MARK):].strip()
        if body:
            entries = body.split(ENTRY_SEP)
    entries.append(entry)
    entries = entries[-LOG_KEEP:]
    full = f"{LOG_MARK}\n\n" + ENTRY_SEP.join(entries)
    try:
        if existing:
            await client.edit_message("me", existing, full)
        else:
            msg = await client.send_message("me", full)
            try:
                await client.pin_message("me", msg, notify=False)
            except Exception:
                pass
    except errors.MessageNotModifiedError:
        pass
    except Exception as e:
        log("could not update the log message:", type(e).__name__)


async def report(text):
    log("problem recorded in the Saved Messages log")
    await push_log(f"⚠️ {text}")        # bugs/errors go in the same 10-entry log


# ---------------------------------------------------------------- helpers
def buttons(m):
    if not m or not m.buttons:
        return []
    return [b for row in m.buttons for b in row]


def has_inline(m):
    return bool(m) and isinstance(m.reply_markup, types.ReplyInlineMarkup)


def find_btn(m, words, reply_kb=None):
    for b in buttons(m):
        if reply_kb is not None and isinstance(b.button, types.KeyboardButton) != reply_kb:
            continue
        if any(w in b.text.lower() for w in words):
            return b
    return None


async def find_task_btn(m, words):
    """Look for a button on the task message itself (fresh copy) first,
    since it may update in place rather than send a new message."""
    try:
        cur = await client.get_messages(BOT, ids=m.id)
    except Exception:
        cur = None
    for x in (cur, m):
        b = find_btn(x, words) if x else None
        if b:
            return b
    return await find_recent_btn(words)


async def find_recent_btn(words, limit=8):
    for m in await client.get_messages(BOT, limit=limit):
        if m.out:
            continue
        b = find_btn(m, words)
        if b:
            return b
    return None


def pick_link_button(m):
    """The task's URL button (Join Chat / Message Bot), never Report/Skip/Joined/Started."""
    urls = [b for b in buttons(m) if b.url]
    if not urls:
        return None
    pref = [b for b in urls if any(
        w in b.text.lower() for w in ("join", "message", "go to", "open", "visit", "link", "bot", "chat"))]
    return (pref or urls)[0]


def sig(m):
    return (m.id, m.edit_date, m.raw_text) if m else None


def describe(m):
    if not m:
        return "(no message)"
    bs = " | ".join(f"{b.text}{' -> url' if b.url else ''}" for b in buttons(m))
    return f"TEXT: {(m.raw_text or '')[:300]}\nBUTTONS: {bs or '-'}"


async def last_incoming(peer=BOT):
    for m in await client.get_messages(peer, limit=8):
        if not m.out:
            return m
    return None


async def wait_change(prev, timeout=25):
    end = time.time() + timeout
    while time.time() < end:
        await asyncio.sleep(1.5)
        m = await last_incoming()
        if sig(m) != prev:
            return m
    return None


async def safe_click(b):
    try:
        await b.click()
    except (errors.BotResponseTimeoutError, asyncio.TimeoutError):
        pass


def no_task(m):
    if not has_inline(m):
        return True
    t = (m.raw_text or "").lower()
    return any(w in t for w in ("no more", "no ads", "no new ads", "no tasks", "not available", "no new"))


async def wait_reward(base_id, timeout=30):
    end = time.time() + timeout
    while True:
        for x in await client.get_messages(BOT, limit=8):
            if x.out or x.id <= base_id:
                continue
            t = x.raw_text or ""
            if re.search(r"earned|congrat|reward|\+\s*[0-9]|received", t, re.I):
                mm = re.search(r"\$?\s*([0-9]*\.[0-9]+|[0-9]+)\s*([A-Za-z]{2,6})?", t)
                if mm:
                    return float(mm.group(1)), (mm.group(2) or "$").upper()
                return 0.0, ""
        if time.time() > end:
            return None
        await asyncio.sleep(2)


def parse_hold_hours(text):
    """'Stay required: 24 hours' / '... 3 days' -> hours. Falls back to DEFAULT_HOLD_HOURS."""
    mm = re.search(r"stay required.{0,10}?(\d+)\s*(hour|day)", text or "", re.I)
    if not mm:
        return DEFAULT_HOLD_HOURS
    n = int(mm.group(1))
    return n * 24 if mm.group(2).lower().startswith("day") else n


# ------------------------------------------- auto-leave (joined channels)
# Chats joined by this script are remembered in ONE Saved Messages message
# and left again once their own "Stay required" time has passed. Chats you
# were already in are never touched.
QUEUE_MARK = "🗂 Runner E holds"
leave_queue = []      # [kind, chat id, access hash, joined unix time, hold hours]
queue_msg = None


async def load_queue():
    global queue_msg
    queue_msg = await find_marked(QUEUE_MARK, "Runner E holds")
    leave_queue.clear()
    if queue_msg:
        for line in (queue_msg.raw_text or "").splitlines()[1:]:
            parts = line.strip().split(":")
            if len(parts) == 5:
                try:
                    leave_queue.append([parts[0], int(parts[1]), int(parts[2]),
                                         int(parts[3]), float(parts[4])])
                except ValueError:
                    pass


async def save_queue():
    global queue_msg
    text = QUEUE_MARK + " (managed by the script, do not edit)\n" + "\n".join(
        f"{k}:{i}:{h}:{t}:{hold:g}" for k, i, h, t, hold in leave_queue
    )
    try:
        if queue_msg:
            await client.edit_message("me", queue_msg, text)
        else:
            queue_msg = await client.send_message("me", text)
            try:
                await client.pin_message("me", queue_msg, notify=False)
            except Exception:
                pass
    except errors.MessageNotModifiedError:
        pass
    except Exception as e:
        log("could not save the hold list:", type(e).__name__)


async def is_member(ent):
    if not isinstance(ent, types.Channel):
        return True
    try:
        await client(GetParticipantRequest(ent, types.InputPeerSelf()))
        return True
    except errors.UserNotParticipantError:
        return False
    except Exception:
        return True


async def leave_entry(e):
    kind, cid, h, ts, hold = e
    try:
        if kind == "ch":
            await client(LeaveChannelRequest(types.InputChannel(cid, h)))
        else:
            await client(DeleteChatUserRequest(cid, types.InputUserSelf()))
        return True
    except (errors.UserNotParticipantError, errors.ChannelPrivateError,
            errors.ChannelInvalidError, errors.ChatIdInvalidError,
            errors.PeerIdInvalidError):
        return True
    except errors.FloodWaitError as ex:
        await asyncio.sleep(min(ex.seconds + 1, 60))
        return False
    except Exception as ex:
        log("leave problem:", type(ex).__name__)
        return time.time() - ts > 7 * 86400


async def remember_chat(ent, hold_hours):
    if isinstance(ent, types.Channel):
        kind, cid, h = "ch", ent.id, int(ent.access_hash or 0)
    elif isinstance(ent, types.Chat):
        kind, cid, h = "gr", ent.id, 0
    else:
        return
    if any(e[0] == kind and e[1] == cid for e in leave_queue):
        return
    leave_queue.append([kind, cid, h, int(time.time()), hold_hours])
    if len(leave_queue) > MAX_QUEUE:
        await leave_entry(leave_queue.pop(0))
    await save_queue()


async def leave_expired():
    if not leave_queue:
        return
    now = time.time()
    keep, left = [], 0
    for e in leave_queue:
        if now - e[3] < e[4] * 3600:
            keep.append(e)
            continue
        if await leave_entry(e):
            left += 1
        else:
            keep.append(e)
        await asyncio.sleep(random.randint(2, 5))
    leave_queue[:] = keep
    await save_queue()
    if left:
        log(f"left {left} chat(s) whose hold time passed")
        await push_log(f"🚪 left {left} chat(s) whose hold time passed")


# ---------------------------------------------------------------- links
def parse_tg(url):
    u = urlparse(url)
    q = parse_qs(u.query)
    if u.scheme == "tg":
        if "domain" in q:
            return "user", q["domain"][0], q.get("start", [None])[0]
        if "invite" in q:
            return "invite", q["invite"][0], None
        return None
    path = u.path.strip("/")
    if path.startswith("+"):
        return "invite", path[1:], None
    if path.startswith("joinchat/"):
        return "invite", path.split("/", 1)[1], None
    if path:
        return "user", path.split("/")[0], q.get("start", [None])[0]
    return None


async def resolve_tg(url):
    if TG_RE.match(url):
        return url
    cur = url
    async with aiohttp.ClientSession(headers=UA) as s:
        for _ in range(6):
            async with s.get(
                cur, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=20)
            ) as r:
                loc = r.headers.get("Location")
                if not loc:
                    return cur
                cur = urljoin(cur, loc)
                if TG_RE.match(cur):
                    return cur
    return cur


async def join_channel(url, hold_hours):
    p = parse_tg(await resolve_tg(url))
    if not p:
        raise RuntimeError("button link is not a Telegram link")
    kind, val, _ = p
    try:
        if kind == "invite":
            res = await client(ImportChatInviteRequest(val))
            chats = getattr(res, "chats", None) or []
            if chats:
                await remember_chat(chats[0], hold_hours)
        else:
            ent = await client.get_entity(val)
            was_member = await is_member(ent)
            await client(JoinChannelRequest(ent))
            if not was_member:
                await remember_chat(ent, hold_hours)
    except errors.UserAlreadyParticipantError:
        pass
    except errors.FloodWaitError as e:
        await asyncio.sleep(e.seconds + 2)
        raise


async def start_bot(link, timeout=25):
    """Send /start to the target bot and return (name, its reply)."""
    p = parse_tg(await resolve_tg(link))
    if not p or p[0] != "user":
        raise RuntimeError("link is not a bot link")
    _, name, start = p
    sent = await client.send_message(name, f"/start {start}" if start else "/start")
    end = time.time() + timeout
    while time.time() < end:
        await asyncio.sleep(2)
        new = [x for x in await client.get_messages(name, limit=5)
               if not x.out and x.id > sent.id]
        if new:
            await asyncio.sleep(2)
            new = [x for x in await client.get_messages(name, limit=5)
                   if not x.out and x.id > sent.id]
            return name, new[0]
    return name, None


async def start_bot_get_sent(link, settle=3):
    """Send /start to the target bot and return (name, the message WE sent),
    for tasks that want proof you messaged that bot rather than its reply."""
    p = parse_tg(await resolve_tg(link))
    if not p or p[0] != "user":
        raise RuntimeError("link is not a bot link")
    _, name, start = p
    sent = await client.send_message(name, f"/start {start}" if start else "/start")
    await asyncio.sleep(settle)   # give the bot a moment to register /start
    return name, sent


# ---------------------------------------------------------------- menu
_menu_cache = {}
_sent_start = False


async def find_menu_btn(keyword):
    for m in await client.get_messages(BOT, limit=40):
        if m.out:
            continue
        b = find_btn(m, [keyword], reply_kb=True)
        if b:
            return b
    return None


async def open_menu(keyword):
    global _sent_start
    text = _menu_cache.get(keyword)
    if not text:
        btn = await find_menu_btn(keyword)
        if not btn and not _sent_start:
            _sent_start = True
            prev = sig(await last_incoming())
            await client.send_message(BOT, "/start")
            await wait_change(prev, 20)
            btn = await find_menu_btn(keyword)
        if not btn:
            raise RuntimeError(f"menu button '{keyword}' not found")
        text = btn.text
        _menu_cache[keyword] = text
    prev = sig(await last_incoming())
    await client.send_message(BOT, text)
    return await wait_change(prev, 25)


# ---------------------------------------------------------------- handlers
async def h_channel(m):
    b = pick_link_button(m)
    if not b:
        raise RuntimeError("'Join Chat' button not found")
    hold_hours = parse_hold_hours(m.raw_text)
    await join_channel(b.url, hold_hours)
    await asyncio.sleep(random.randint(3, 6))
    joined = await find_task_btn(m, ("joined",))
    if not joined:
        raise RuntimeError("'Joined' button not found")
    await safe_click(joined)
    await asyncio.sleep(3)


async def h_message_bot(m):
    """Message Bot -> start it and capture ITS reply -> press 'Started' FIRST
    -> the task bot then shows a 'Forward proof' prompt -> forward the BOT's
    reply (confirmed by testing; forwarding the user's own outgoing message
    does not pay out) -> reward."""
    b = pick_link_button(m)
    if not b:
        raise RuntimeError("'Message Bot' button not found")
    name, reply = await start_bot(b.url)
    if not reply:
        old_msgs = [x for x in await client.get_messages(name, limit=10) if not x.out]
        reply = old_msgs[0] if old_msgs else None
    if not reply:
        raise RuntimeError(f"no message received from @{name}")

    started = await find_task_btn(m, ("started",))
    if not started:
        raise RuntimeError("'Started' button not found")
    prev = sig(await last_incoming())
    await safe_click(started)
    await wait_change(prev, 20)   # the "Forward proof" instruction message

    await client.forward_messages(BOT, reply)
    await asyncio.sleep(random.randint(3, 5))


FINISH_WORDS = ("watched", "finish", "done", "claim", "complete", "collect", "ok", "continue")


async def h_view_post(m):
    await asyncio.sleep(VIEW_WAIT)
    fresh = await last_incoming() or m
    btn = find_btn(fresh, FINISH_WORDS)
    if not btn:
        raise RuntimeError(
            "finish button not recognised (layout may differ) - "
            "send this to have it added"
        )
    await safe_click(btn)
    await asyncio.sleep(3)


SECTIONS = [
    ("Channels", "join chats", h_channel, 0),
    ("Bots", "message bots", h_message_bot, 0),
    ("Posts", "view posts", h_view_post, VIEW_WAIT + 30),
]


async def run_section(name, keyword, handler, reserve):
    done = paid = 0
    coin = ""
    earned = 0.0
    last = None
    for _ in range(MAX_TASKS):
        if time.time() - START > MAX_RUNTIME - reserve:
            log(f"[{name}] time limit reached, stopping this section")
            break
        m = await open_menu(keyword)
        if no_task(m):
            log(f"[{name}] no more tasks")
            break
        key = (m.id, m.raw_text)
        if key == last:
            await report(f"[{name}] same task again, stopping\n{describe(m)}")
            break
        last = key
        try:
            await handler(m)
            done += 1
            res = await wait_reward(m.id, 30)
            if res is None:
                await report(f"[{name}] no reward message seen after the task\n{describe(m)}")
            else:
                paid += 1
                earned += res[0]
                coin = coin or res[1]
            log(f"[{name}] task {done} done")
        except Exception as e:
            await report(f"[{name}] error: {e}\n{describe(m)}")
            break
        await asyncio.sleep(random.randint(3, 8))
    stats[name] = (done, paid, earned, coin)


def summary_text():
    parts = [f"{n} {d}/{p}" for n, (d, p, _, _) in stats.items()]
    total = sum(v[2] for v in stats.values())
    coin = next((v[3] for v in stats.values() if v[3]), "")
    return "✅ " + " · ".join(parts) + f" · +{total:.8g} {coin}".rstrip()


async def main():
    await client.connect()
    if not await client.is_user_authorized():
        print("SESSION_STRING is invalid or expired")
        sys.exit(1)
    try:
        try:
            await load_queue()
            await leave_expired()
        except Exception:
            await report("auto-leave step failed")
        for name, kw, h, reserve in SECTIONS:
            try:
                await run_section(name, kw, h, reserve)
            except Exception as e:
                await report(f"[{name}] crashed: {e}")
        if stats:
            await push_log(summary_text())
        log("summary:", {k: v[:2] for k, v in stats.items()})
    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
