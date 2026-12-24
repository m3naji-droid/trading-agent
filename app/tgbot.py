"""
🤖 بوت تيليجرام الخاص بك: أوامر قصيرة + إشعارات تصل كتنبيه على الجوال + ملخص الصباح وتقرير الجمعة.

- البوت يُنشأ مجاناً من @BotFather، والتوكن يُحفظ على السيرفر فقط (صلاحية المالك).
- الربط برمز من 6 أرقام يظهر في لوحة التحكم: أول محادثة ترسل الرمز تصبح محادثتك، وأي شخص آخر يُتجاهل.
- لا يستطيع البوت سحب أموال أو تغيير مفاتيح Binance.
"""
import asyncio
import json
import logging
import os
import secrets
import threading
import time
import urllib.request

from .config import settings

log = logging.getLogger("tgbot")
PATH = os.path.join(settings.data_dir, "tgbot.json")
API = "https://api.telegram.org/bot{}/{}"


def _load():
    try:
        with open(PATH) as f:
            return json.load(f)
    except Exception:
        return {}


def _save(d):
    os.makedirs(os.path.dirname(PATH) or ".", exist_ok=True)
    tmp = PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(d, f)
    os.replace(tmp, PATH)


def kb(rows):
    """قائمة أزرار مخفية افتراضياً: تظهر بالضغط على أيقونة 🎛 بجانب خانة الكتابة، وتختفي بعد الاختيار."""
    return {"keyboard": [[{"text": t} for t in r] for r in rows], "resize_keyboard": True,
            "is_persistent": False, "one_time_keyboard": True, "input_field_placeholder": "اضغط 🎛 لإظهار الأزرار"}


MAIN = kb([["📊 الحالة", "📂 الصفقات", "📨 التقرير"],
           ["⏸️ إيقاف", "▶️ تشغيل", "☀️ الملخص"],
           ["📨⏸️ إيقاف القناة", "📨▶️ تشغيل القناة", "🚦 الحدود"],
           ["🎯 المخاطرة", "🧾 التدقيق", "💾 نسخة احتياطية"],
           ["🛑 أغلق الكل", "❓ مساعدة"]])
COMMANDS = [("status", "📊 الحالة"), ("positions", "📂 الصفقات"), ("report", "📨 تقرير القناة"),
            ("brief", "☀️ الملخص"), ("limits", "🚦 الحدود"), ("menu", "🎛 إظهار كل الأزرار"), ("help", "❓ مساعدة")]


class Bot:
    def __init__(self):
        self.cfg = _load()
        self.handler = None      # async (text) -> reply   يضعه الوكيل
        self.error = None
        self.last_ok = None

    # ------------------------------------------------------------- HTTP
    def _call(self, method, params=None, timeout=20, token=None):
        tok = token or self.cfg.get("token")
        if not tok:
            raise RuntimeError("لا يوجد توكن")
        req = urllib.request.Request(API.format(tok, method), data=json.dumps(params or {}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            j = json.loads(r.read().decode())
        if not j.get("ok"):
            raise RuntimeError(j.get("description") or "خطأ من تيليجرام")
        return j["result"]

    async def call(self, method, params=None, timeout=20, token=None):
        return await asyncio.to_thread(self._call, method, params, timeout, token)

    # ------------------------------------------------------------- الإعداد
    @property
    def bound(self):
        return bool(self.cfg.get("token") and self.cfg.get("chat_id"))

    async def set_token(self, token):
        token = token.strip()
        try:
            me = await self.call("getMe", token=token)
        except Exception as e:
            raise RuntimeError(f"التوكن غير صحيح: {e}")
        self.cfg = {"token": token, "username": me.get("username"), "name": me.get("first_name"),
                    "code": f"{secrets.randbelow(900000) + 100000}", "chat_id": None, "offset": 0}
        _save(self.cfg)
        return self.cfg["username"]

    def unlink(self):
        self.cfg = {}
        _save(self.cfg)

    def summary(self):
        c = self.cfg
        return {"set": bool(c.get("token")), "bound": self.bound, "username": c.get("username"),
                "code": c.get("code") if c.get("token") and not c.get("chat_id") else None,
                "brief": c.get("brief", True), "error": self.error, "last_ok": self.last_ok}

    # ------------------------------------------------------------- الإرسال
    def push(self, text):
        """إرسال غير حاجب (للإشعارات من أي مكان)."""
        if not self.bound:
            return
        threading.Thread(target=self._send_sync, args=(text,), daemon=True).start()

    def _send_sync(self, text):
        try:
            for i in range(0, len(text), 3900):  # حد تيليجرام 4096 حرفاً
                self._call("sendMessage", {"chat_id": self.cfg["chat_id"], "text": text[i:i + 3900],
                                           "disable_web_page_preview": True})
        except Exception as e:
            log.warning(f"tg bot send: {e}")

    async def send(self, text, chat_id=None, markup=None):
        cid = chat_id or self.cfg.get("chat_id")
        if not cid:
            return
        parts = [text[i:i + 3900] for i in range(0, len(text), 3900)] or [""]
        for j, part in enumerate(parts):
            prm = {"chat_id": cid, "text": part, "disable_web_page_preview": True}
            if markup and j == len(parts) - 1:
                prm["reply_markup"] = markup
            await self.call("sendMessage", prm)

    def _send_file_sync(self, path, caption):
        import uuid
        bnd = uuid.uuid4().hex
        name = os.path.basename(path)
        with open(path, "rb") as f:
            data = f.read()
        parts = []
        for k, v in (("chat_id", str(self.cfg["chat_id"])), ("caption", caption[:1000])):
            parts.append(f"--{bnd}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
        parts.append(f"--{bnd}\r\nContent-Disposition: form-data; name=\"document\"; filename=\"{name}\"\r\n"
                     "Content-Type: application/octet-stream\r\n\r\n".encode() + data + b"\r\n")
        parts.append(f"--{bnd}--\r\n".encode())
        req = urllib.request.Request(API.format(self.cfg["token"], "sendDocument"), data=b"".join(parts),
                                     headers={"Content-Type": f"multipart/form-data; boundary={bnd}"}, method="POST")
        with urllib.request.urlopen(req, timeout=180) as r:
            j = json.loads(r.read().decode())
        if not j.get("ok"):
            raise RuntimeError(j.get("description") or "فشل رفع الملف")

    async def send_file(self, path, caption=""):
        if not self.bound:
            raise RuntimeError("البوت غير مربوط")
        await asyncio.to_thread(self._send_file_sync, path, caption)

    # ------------------------------------------------------------- الاستقبال
    async def loop(self):
        await asyncio.sleep(15)
        if self.cfg.get("token") and not self.cfg.get("cmds_v1"):  # زر ☰ Menu بجانب خانة الكتابة
            try:
                await self.call("setMyCommands", {"commands": [{"command": c, "description": d} for c, d in COMMANDS]})
                self.cfg["cmds_v1"] = True
                _save(self.cfg)
            except Exception as e:
                log.warning(f"set commands: {e}")
        if self.bound and not self.cfg.get("kb_v4"):  # مرة واحدة بعد التحديث: القائمة الجديدة المخفية
            try:
                await self.send("✨ القائمة صارت مخفية وأصغر:\n• تظهر بالضغط على أيقونة 🎛 (المربعات الأربعة) بجانب خانة الكتابة\n"
                                "• وتختفي تلقائياً بعد الضغط على أي زر (أو اضغط 🎛 مرة أخرى لإخفائها)\n"
                                "• وزر ☰ Menu يعرض الأوامر السريعة", markup=MAIN)
                self.cfg["kb_v1"] = self.cfg["kb_v2"] = self.cfg["kb_v3"] = self.cfg["kb_v4"] = True
                _save(self.cfg)
            except Exception as e:
                log.warning(f"kb announce: {e}")
        while True:
            if not self.cfg.get("token"):
                await asyncio.sleep(20)
                continue
            try:
                ups = await self.call("getUpdates", {"offset": self.cfg.get("offset", 0), "timeout": 25,
                                                     "allowed_updates": ["message"]}, timeout=40)
                self.error, self.last_ok = None, time.time()
                for u in ups:
                    self.cfg["offset"] = u["update_id"] + 1
                    _save(self.cfg)
                    m = u.get("message") or {}
                    await self._on_message(m)
            except Exception as e:
                self.error = str(e)[:150]
                log.warning(f"tg bot poll: {e}")
                await asyncio.sleep(15)

    async def _on_message(self, m):
        chat = (m.get("chat") or {})
        cid, text = chat.get("id"), (m.get("text") or "").strip()
        if not cid or not text or chat.get("type") != "private":
            return
        if not self.cfg.get("chat_id"):
            code = text.replace("/start", "").strip()
            if code == self.cfg.get("code"):
                self.cfg["chat_id"] = cid
                self.cfg["code"] = None
                _save(self.cfg)
                await self.send("✅ تم الربط! هذه المحادثة الآن خاصة بك وحدك.\n"
                                "ستصلك هنا إشعارات الوكيل وملخص الصباح وتقرير الجمعة.\n\nاستخدم الأزرار بالأسفل 👇", markup=MAIN)
            else:
                await self.send("🔒 أرسل رمز الربط المكون من 6 أرقام الظاهر في لوحة التحكم (الإعدادات ← بوت تيليجرام).", cid)
            return
        if cid != self.cfg["chat_id"]:
            return  # أي شخص آخر: تجاهل تام
        try:
            reply = await self.handler(text) if self.handler else "الوكيل يبدأ التشغيل… حاول بعد دقيقة"
        except Exception as e:
            log.exception("bot command")
            reply = f"⚠️ حدث خطأ أثناء تنفيذ الأمر: {str(e)[:150]}"
        markup = MAIN
        if isinstance(reply, tuple):
            reply, markup = reply
        if reply:
            await self.send(reply, markup=markup)


BOT = Bot()
