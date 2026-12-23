"""
📨 الاتصال بحساب تيليجرام الخاص بك (Telethon) ومتابعة قناة التوصيات لحظياً.

- الجلسة تُحفظ في ملف مستقل على السيرفر (صلاحية المالك فقط)، ولا تدخل في النسخة الاحتياطية.
- يقرأ فقط القناة التي تختارها. لا يرسل رسائل ولا يغيّر شيئاً في حسابك.
- كل رسالة جديدة => تُفهم (tgparse) => تُرسل للوكيل لينفّذها بحماية ثابتة.
"""
import asyncio
import json
import logging
import os
import time

from .config import settings
from . import memory

log = logging.getLogger("telegram")
PATH = os.path.join(settings.data_dir, "telegram.json")
DEFAULTS = {"enabled": False, "risk": 0.01, "max_lev": 5, "channel": None, "paused": None,
            "max_day": 5, "max_open": 3, "max_share": 0.6, "limit_entry": True, "sub_cost": 0}


def _load():
    try:
        with open(PATH) as f:
            return {**DEFAULTS, **json.load(f)}
    except Exception:
        return dict(DEFAULTS)


def _save(d):
    os.makedirs(os.path.dirname(PATH) or ".", exist_ok=True)
    tmp = PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(d, f)
    os.replace(tmp, PATH)


class TelegramSignals:
    def __init__(self):
        self.cfg = _load()
        self.client = None
        self.login = None          # {"client", "phone", "hash"} أثناء تسجيل الدخول
        self.me = None
        self.msgs = memory.kv_get("tg_msgs", []) or []  # آخر الرسائل وكيف فُهمت
        self.error = None
        self.on_message = None     # callback(msg_dict) يضعه الوكيل
        self._handler_chat = None

    # ------------------------------------------------------------- الحالة
    def set(self, **kw):
        self.cfg.update(kw)
        _save(self.cfg)

    def persist(self):
        try:
            memory.kv_set("tg_msgs", self.msgs[:40])
        except Exception:
            pass

    @property
    def authorized(self):
        return bool(self.cfg.get("session"))

    def summary(self):
        c = self.cfg
        return {"available": _telethon_ok(), "authorized": self.authorized, "connected": bool(self.client and self.client.is_connected()),
                "me": self.me, "channel": c.get("channel"), "enabled": c.get("enabled"), "risk": c.get("risk"),
                "max_lev": c.get("max_lev"), "max_day": c.get("max_day"), "max_open": c.get("max_open"),
                "max_share": c.get("max_share"), "limit_entry": c.get("limit_entry", True), "paused": c.get("paused"), "error": self.error,
                "login_step": self.login.get("step") if self.login else None, "msgs": self.msgs[:15]}

    # ------------------------------------------------------------- تسجيل الدخول (من صفحة الإعدادات)
    async def login_start(self, api_id, api_hash, phone):
        from telethon import TelegramClient
        from telethon.sessions import StringSession
        cl = TelegramClient(StringSession(), int(api_id), api_hash)
        await cl.connect()
        sent = await cl.send_code_request(phone)
        self.login = {"client": cl, "phone": phone, "hash": sent.phone_code_hash, "step": "code",
                      "api_id": int(api_id), "api_hash": api_hash}
        return "code"

    async def login_code(self, code):
        from telethon.errors import SessionPasswordNeededError
        lg = self.login
        if not lg:
            raise RuntimeError("ابدأ تسجيل الدخول من جديد")
        try:
            await lg["client"].sign_in(phone=lg["phone"], code=str(code).strip().replace(" ", ""), phone_code_hash=lg["hash"])
        except SessionPasswordNeededError:
            lg["step"] = "password"
            return "password"
        return await self._finish()

    async def login_password(self, pw):
        lg = self.login
        if not lg:
            raise RuntimeError("ابدأ تسجيل الدخول من جديد")
        await lg["client"].sign_in(password=pw)
        return await self._finish()

    async def _finish(self):
        lg = self.login
        cl = lg["client"]
        self.set(session=cl.session.save(), api_id=lg["api_id"], api_hash=lg["api_hash"], phone=lg["phone"])
        self.login = None
        if self.client:
            await self._disconnect()
        self.client = cl
        await self._after_connect()
        return "done"

    async def logout(self):
        try:
            if self.client:
                await self.client.log_out()
        except Exception:
            pass
        await self._disconnect()
        self.cfg = dict(DEFAULTS)
        _save(self.cfg)
        self.me, self.msgs = None, []
        self.persist()

    async def _disconnect(self):
        try:
            if self.client:
                await self.client.disconnect()
        except Exception:
            pass
        self.client, self._handler_chat = None, None

    # ------------------------------------------------------------- القنوات
    async def channels(self):
        await self.ensure()
        out = []
        async for d in self.client.iter_dialogs(limit=300):
            if d.is_channel or d.is_group:
                out.append({"id": d.id, "title": d.name or str(d.id), "channel": bool(d.is_channel)})
        return out

    async def select(self, cid, title):
        self.set(channel={"id": int(cid), "title": title})
        await self._watch()
        await self.load_recent()

    # ------------------------------------------------------------- الاتصال والمتابعة
    async def ensure(self):
        if not self.authorized:
            raise RuntimeError("لم يُربط حساب تيليجرام بعد")
        if self.client and self.client.is_connected():
            return
        from telethon import TelegramClient
        from telethon.sessions import StringSession
        self.client = TelegramClient(StringSession(self.cfg["session"]), int(self.cfg["api_id"]), self.cfg["api_hash"])
        await self.client.connect()
        if not await self.client.is_user_authorized():
            self.set(session=None)
            raise RuntimeError("انتهت جلسة تيليجرام — اربط الحساب من جديد")
        await self._after_connect()

    async def _after_connect(self):
        try:
            me = await self.client.get_me()
            self.me = {"name": " ".join(x for x in (me.first_name, me.last_name) if x), "username": me.username}
        except Exception:
            pass
        self._handler_chat = None
        await self._watch()
        await self.catch_up()

    async def catch_up(self, window=300):
        """بعد كل (إعادة) اتصال: رسائل نُشرت أثناء انقطاعنا (مثل تحديث السيرفر) تُعالج بدل أن تضيع."""
        ch = self.cfg.get("channel")
        if not ch or not self.client:
            return
        known = {m["id"] for m in self.msgs}
        new = []
        try:
            async for m in self.client.iter_messages(ch["id"], limit=15):
                ts = m.date.timestamp() if m.date else time.time()
                if time.time() - ts > window:
                    break
                if m.id not in known:
                    new.append(m)
        except Exception as e:
            log.warning(f"catch up: {e}")
            return
        for m in reversed(new):
            w = self._wrap(m, live=True)
            w["catchup"] = True
            log.info(f"catch-up message {m.id}")
            await self._dispatch(w)

    async def _watch(self):
        ch = self.cfg.get("channel")
        if not ch or not self.client or self._handler_chat == ch["id"]:
            return
        from telethon import events
        try:  # الجلسة لا تحفظ بيانات القنوات: نحمّل المحادثات ليتعرف تيليجرام على القناة بعد إعادة التشغيل
            async for _ in self.client.iter_dialogs(limit=400):
                pass
        except Exception as e:
            log.warning(f"dialogs: {e}")
        self.client.remove_event_handler(self._on_new)
        self.client.remove_event_handler(self._on_edit)
        self.client.add_event_handler(self._on_new, events.NewMessage(chats=[ch["id"]]))
        self.client.add_event_handler(self._on_edit, events.MessageEdited(chats=[ch["id"]]))
        self._handler_chat = ch["id"]
        log.info(f"watching {ch['title']}")

    async def load_recent(self, n=10):
        """آخر رسائل القناة للعرض فقط — الرسائل القديمة لا تُنفَّذ أبداً."""
        ch = self.cfg.get("channel")
        if not ch:
            return
        await self.ensure()
        items = []
        async for m in self.client.iter_messages(ch["id"], limit=n):
            items.append(self._wrap(m, live=False))
        known = {x["id"] for x in self.msgs}
        self.msgs = sorted([x for x in items if x["id"] not in known] + self.msgs, key=lambda x: -x["ts"])[:40]
        self.persist()

    def _wrap(self, m, live, edited=False):
        text = m.message or ""
        return {"id": m.id, "ts": m.date.timestamp() if m.date else time.time(), "text": text[:1200],
                "reply_to": getattr(getattr(m, "reply_to", None), "reply_to_msg_id", None),
                "live": live, "edited": edited, "status": "old" if not live else "new", "note": "", "parsed": None}

    async def _on_new(self, ev):
        await self._dispatch(self._wrap(ev.message, live=True))

    async def _on_edit(self, ev):
        await self._dispatch(self._wrap(ev.message, live=True, edited=True))

    async def _dispatch(self, msg):
        old = next((x for x in self.msgs if x["id"] == msg["id"]), None)
        if old and old.get("status") in ("done", "skip_old"):
            return  # نُفّذت سابقاً: التعديل لا يُنفّذها مرة ثانية
        if old:
            self.msgs.remove(old)
        self.msgs.insert(0, msg)
        self.msgs = self.msgs[:40]
        if self.on_message:
            try:
                await self.on_message(msg)
            except Exception as e:
                msg.update(status="error", note=str(e)[:200])
                log.warning(f"tg handler: {e}")

    async def keepalive(self):
        """يُستدعى كل دقيقة من الوكيل: يعيد الاتصال إن انقطع."""
        if not self.authorized or not _telethon_ok():
            return
        try:
            await self.ensure()
            self.error = None
        except Exception as e:
            self.error = str(e)[:200]


def _telethon_ok():
    try:
        import telethon  # noqa: F401
        return True
    except Exception:
        return False
