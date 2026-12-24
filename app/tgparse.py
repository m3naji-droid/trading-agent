"""
📨 فهم رسائل التوصيات (عربي/إنجليزي) وتحويلها إلى صفقة: العملة، الاتجاه، الدخول، الأهداف، الوقف، الرافعة.

أمثلة يفهمها:
  #BTC/USDT LONG  Entry: 50000 - 50500  Targets: 51000 / 52000 / 53000  SL: 49000  Leverage: 10x
  🟢 شراء AVAX  الدخول ٢٢٫٥   الأهداف ٢٣ - ٢٤ - ٢٥   وقف الخسارة ٢١٫٨   رافعة ٥
وأوامر المتابعة: إغلاق الصفقة / إلغاء / نقل الوقف للدخول.
"""
import re

_DIG = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹٫", "01234567890123456789.")
NUM = r"(\d+(?:\.\d+)?)"

LONG_W = r"\b(long|buy|bullish)\b|لونج|لونق|شراء|صعود|اشتري|إشتري"
SHORT_W = r"\b(short|sell|bearish)\b|شورت|بيع|هبوط"
ENTRY_W = (r"entry\s*zone|buy\s*zone|entries|entry|enter|\bopen\b|منطقة\s*الدخول|سعر\s*الدخول|نقطة\s*الدخول|الدخول|دخول|ادخل|"
           r"\b(?:buy|sell|long|short)\s*(?:@|at)?\s*(?=\d)|(?:شراء|بيع|لونج|شورت)\s*(?:من|عند|@)?\s*(?=\d)")
TARGET_W = r"\btp\s*\d*|targets?|take\s*profit|هدف|الهدف|اهداف|أهداف|الاهداف|الأهداف|تارقت|تارجت"
STOP_W = r"\bsl\b|stop\s*loss|stoploss|\bstop\b|وقف\s*الخسار[ةه]|الوقف|وقف|ستوب|استوب"
LEV_W = r"leverage|lev\b|رافع[ةه]|الرافع[ةه]|cross|isolated"
CLOSE_W = r"\b(close|closed|exit|cancel+ed|cancel)\b|اغلاق|إغلاق|أغلق|اغلق|سكر|الغاء|إلغاء|الغ[ىي]|اقفل"
DCA_W = r"تدعيم|التدعيم|ندعم|دعّم|ادعم|نعزز|عزز|تعزيز|\bdca\b|add\s*more|re-?buy|average\s*(down|in)"
BE_W = r"break\s*even|breakeven|sl\s*(to|at)\s*entry|stop\s*(to|at)\s*entry|move\s*sl|الوقف\s*(على|عند|الى|إلى)\s*(الدخول|سعر\s*الدخول)|ستوب\s*(على|عند)\s*الدخول|حرك\s*(الوقف|الستوب)|تأمين\s*الصفق[ةه]"


def normalize(t):
    t = (t or "").translate(_DIG)
    t = re.sub(r"(?<=\d),(?=\d{3}\b)", "", t)  # 50,000 => 50000
    t = re.sub(r"(?<=\d),(?=\d)", ".", t)        # 0,52 => 0.52
    return t.replace("\u200f", " ").replace("\u200e", " ")


def _nums(s):
    out = []
    for x in re.findall(NUM, s):
        try:
            v = float(x)
        except ValueError:
            continue
        out.append(v)
    return out


def find_symbol(t, bases):
    up = t.upper()
    for m in re.finditer(r"[#$]?\b([A-Z0-9]{2,15})\s*[/\-_]?\s*(USDT|USDC|USD|PERP)?\b", up):
        b = m.group(1)
        if b.endswith("USDT") and b[:-4] in bases:
            return b[:-4]
        if b in bases:
            return b
    m = re.search(r"[#$]?\b([A-Z][A-Z0-9]{1,14})\s*/\s*USDT\b", up)  # صيغة صريحة «XXX/USDT»
    if m and m.group(1) not in ("USDT", "USD", "USDC"):
        return m.group(1)
    return None


def parse(text, bases):
    """يرجع dict أو None. bases: مجموعة العملات المتاحة للتداول (BTC, ETH...)."""
    t = normalize(text)
    low = t.lower()
    sym = find_symbol(t, bases)
    out = {"symbol": sym, "side": None, "entries": [], "targets": [], "stop": None, "leverage": None,
           "market": None, "close": False, "breakeven": bool(re.search(BE_W, low)), "stop_tf": None,
           "dca": bool(re.search(DCA_W, low))}
    # «ستوب/ اغلاق اربع ساعات اسفل X» = وقف بإغلاق شمعة، وليس أمر إغلاق صفقة
    no_stop_lines = "\n".join(x for x in low.splitlines() if not re.search(STOP_W, x))
    out["close"] = bool(re.search(CLOSE_W, no_stop_lines))
    # الاتجاه: الكلمات الصريحة (لونج/شورت) أولاً، ثم شراء/بيع — وأول ما يظهر في الرسالة يحسم
    strong = [(m.start(), "long") for m in re.finditer(r"\blong\b|لونج|لونق", low)] + \
             [(m.start(), "short") for m in re.finditer(r"\bshort\b|شورت", low)]
    weak = [(m.start(), "long") for m in re.finditer(r"\b(buy|bullish)\b|شراء|صعود|اشتري|إشتري", low)] + \
           [(m.start(), "short") for m in re.finditer(r"\b(sell|bearish)\b|(?<!جزئي )بيع(?! جزئي)|هبوط", low)]
    for cand in (strong, weak):
        if cand:
            out["side"] = min(cand)[1]
            break
    fut_w, spot_w = re.search(r"futures|فيوتشر|فيوتشرز|عقود", low), re.search(r"\bspot\b|سبوت|فوري", low)
    if fut_w and spot_w:
        out["market"] = None  # الاثنين: الوكيل يختار
    elif fut_w:
        out["market"] = "futures"
    elif re.search(r"\bspot\b|سبوت|فوري", low):
        out["market"] = "spot"

    # كل تسمية تبدأ سطراً جديداً (حتى لو كتبت القناة التوصية كلها في سطر واحد)
    t = re.sub(f"(?i)({STOP_W}|{TARGET_W}|{ENTRY_W}|{LEV_W})", lambda m: "\n" + m.group(1), t)
    section = None
    for raw in t.splitlines():
        line = raw.strip()
        if not line:
            continue
        l = line.lower()
        lab = None
        for name, w in (("stop", STOP_W), ("target", TARGET_W), ("entry", ENTRY_W), ("lev", LEV_W)):
            if re.search(w, l):
                lab = name
                break
        # أرقام السطر بعد إزالة رقم التسمية (TP1، هدف 2) ورقم العملة
        clean = re.sub(r"\btp\s*\d{1,2}(?=\s*[:：=\-–)]|\s+\d)", " ", l)  # TP1: / TP2 140 (وليس tp 0.85)
        clean = re.sub(r"(هدف|target)\s*\d+\s*[:：\-–]", r"\1 :", clean)
        if sym:
            clean = re.sub(rf"\b{sym.lower()}\b", " ", clean)
        clean = re.sub(r"\b1000(?=[a-z])", " ", clean)
        ns = _nums(clean)
        if lab == "lev":
            m = re.search(r"(\d+)\s*x|x\s*(\d+)", clean) or re.search(NUM, clean)
            if m:
                out["leverage"] = int(float(next(g for g in m.groups() if g)))
            section = None
            continue
        if lab:
            section = lab
        elif not ns or not re.fullmatch(r"[\s\d.\-–—/،,|:)(➖•*✅🎯🔹🔸💰⚡️\u2022a-z]*", l.replace("usdt", "")):
            section = None if not ns else section
        if not section or not ns:
            continue
        if section == "entry":
            out["entries"] += ns
        elif section == "target":
            out["targets"] += ns
        elif section == "stop" and out["stop"] is None:
            tf = _close_tf(l)
            if tf:
                out["stop_tf"] = tf
                ns = _nums(re.sub(r"\d+\s*(?:ساع|h\b)|\bh\d+|\b[14]d\b", " ", clean)) or ns
            out["stop"] = ns[-1] if tf else ns[0]
    m = re.search(r"(\d+)\s*x\b", low)
    if out["leverage"] is None and m and 1 <= int(m.group(1)) <= 125:
        out["leverage"] = int(m.group(1))
    out["entries"] = [x for x in out["entries"] if x > 0][:4]
    out["targets"] = [x for x in out["targets"] if x > 0][:8]
    ref = out["entries"][0] if out["entries"] else None
    if ref:  # أرقام بعيدة جداً عن سعر الدخول = خطأ قراءة
        out["targets"] = [x for x in out["targets"] if 0.5 * ref <= x <= 2 * ref]
        if out["stop"] and not (0.5 * ref <= out["stop"] <= 2 * ref):
            out["stop"] = None
    # استنتاج الاتجاه من الوقف إن لم يُذكر
    if out["side"] is None and out["stop"] and (out["entries"] or out["targets"]):
        ref = out["entries"][0] if out["entries"] else out["targets"][0]
        out["side"] = "long" if out["stop"] < ref else "short"
    # ترتيب الأهداف حسب الاتجاه وإزالة الشاذ
    if out["side"] and out["targets"]:
        out["targets"] = sorted(set(out["targets"]), reverse=out["side"] == "short")
    return out


def _close_tf(l):
    """وقف بإغلاق شمعة؟ يرجع الإطار (1h/4h/12h/1d/1w) أو None."""
    if not re.search(r"اغلاق|إغلاق|اقفال|إقفال|إغلاق|\bclos(e|ing)\b|\bcandle\b|شمع", l):
        return None
    if re.search(r"(4|اربع|أربع|اربعة|أربعة)\s*ساع|\b4\s*h|\bh4\b|4\s*hours?|فريم\s*4", l):
        return "4h"
    if re.search(r"12\s*ساع|\b12\s*h", l):
        return "12h"
    if re.search(r"يومي|اليوم|\bdaily\b|\b1\s*d\b|\bd1?\b", l):
        return "1d"
    if re.search(r"اسبوع|أسبوع|\bweekly\b|\b1\s*w\b", l):
        return "1w"
    if re.search(r"ساع[ةه]|\b1\s*h\b|\bh1\b|hour", l):
        return "1h"
    return "4h"


TF_AR = {"1h": "ساعة", "4h": "4 ساعات", "12h": "12 ساعة", "1d": "يومي", "1w": "أسبوعي"}


def is_signal(p):
    return bool(p and p["symbol"] and p["side"] and (p["stop"] or p["targets"] or p["entries"]))


def describe(p):
    if not p:
        return "—"
    s = f"{'🟢 شراء' if p['side'] == 'long' else '🔴 بيع' if p['side'] == 'short' else '❔'} {p['symbol'] or '؟'}"
    if p["entries"]:
        s += f" · دخول {'–'.join(f'{x:g}' for x in p['entries'][:2])}"
    if p["targets"]:
        s += f" · أهداف {' / '.join(f'{x:g}' for x in p['targets'][:4])}" + (f" (+{len(p['targets']) - 4})" if len(p["targets"]) > 4 else "")
    s += f" · وقف {p['stop']:g}" if p["stop"] else " · بلا وقف"
    if p.get("stop_tf"):
        s += f" (بإغلاق شمعة {TF_AR.get(p['stop_tf'], p['stop_tf'])})"
    if p["leverage"]:
        s += f" · {p['leverage']}x"
    return s
