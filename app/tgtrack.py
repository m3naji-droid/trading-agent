"""
🧪 التتبع الافتراضي لكل توصية + 🕵️ كشف مبالغة القناة.

كل توصية تصل (حتى التي لم تُنفّذ) تُتابع على الورق بشموع 5 دقائق حقيقية:
  - الدخول: بالسعر وقت النشر إن كان داخل منطقة الدخول، وإلا عند أول لمس للمنطقة خلال 48 ساعة.
  - الخروج المتدرج: جزء متساوٍ عند كل هدف، والوقف ينتقل للدخول بعد الهدف الأول ثم للهدف السابق بعد كل هدف.
  - الوقف: لحظي، أو بإغلاق شمعة الإطار المحدد (مع وقف طوارئ كما في التنفيذ الحقيقي).
  - النتيجة بوحدة R (1R = المسافة من الدخول إلى وقف القناة).
ثم تُقارن ادعاءات القناة («تحقق الهدف الثالث ✅») بما حدث فعلاً في السوق.
"""
import re
import time

from .tgparse import normalize

TF_SEC = {"1h": 3600, "4h": 14400, "12h": 43200, "1d": 86400, "1w": 604800}
BAR = 300                 # شموع 5 دقائق
WAIT_MAX = 48 * 3600      # أقصى انتظار للدخول
LIFE_MAX = 14 * 86400     # أقصى عمر للتوصية قبل اعتبارها منتهية

ORD = {"الاول": 1, "الأول": 1, "اول": 1, "أول": 1, "الثاني": 2, "ثاني": 2, "الثالث": 3, "ثالث": 3, "الرابع": 4, "رابع": 4,
       "الخامس": 5, "خامس": 5, "السادس": 6, "سادس": 6, "السابع": 7, "سابع": 7, "الثامن": 8, "ثامن": 8,
       "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6}
HIT_W = r"تحقق|تحققت|تم\s*تحقيق|حقق|حققت|ضرب|وصل|وصلت|hit|done|reached|achieved|smashed|✅|🎯|💰|🔥"
TGT_W = r"الهدف|هدف|الأهداف|الاهداف|اهداف|أهداف|target|tp"
STOP_HIT = r"ضرب\s*(ال)?(ستوب|وقف)|(ستوب|الوقف|وقف)\s*(ضرب|تفعل|تفعّل)|stop\s*(loss\s*)?(hit|triggered)|\bsl\s*hit|stopped\s*out"


def parse_claim(text):
    """يرجع رقم الهدف الذي تدّعي القناة تحقيقه (99 = كل الأهداف)، أو -1 لإعلان ضرب الوقف، أو None."""
    t = normalize(text).lower()
    if re.search(STOP_HIT, t):
        return -1
    if not re.search(HIT_W, t) or not re.search(TGT_W, t):
        return None
    if re.search(r"(جميع|كل)\s*(ال)?(أهداف|اهداف)|all\s*targets|(الهدف|هدف)\s*(ال)?(اخير|أخير)|والاخير|والأخير|final\s*target|last\s*target", t):
        return 99
    best = None
    for m in re.finditer(rf"(?:{TGT_W})\s*(?:رقم\s*)?[:#\-]?\s*(\d{{1,2}})\b", t):
        best = max(best or 0, int(m.group(1)))
    for w, n in ORD.items():  # أي رقم ترتيبي في الرسالة (الثالث والرابع والخامس => 5)
        if re.search(rf"(?:^|[\s.،,و]){w}(?:$|[\s.،,!👑✅🔥🎯]|\b)", t):
            best = max(best or 0, n)
    if best is None and re.search(r"(الهدف|target|tp)\b", t):
        best = 1
    return best if best and best <= 20 else None


def new_track(msg_id, ts, p, price, k=1.0):
    """p: التوصية المفهومة (tgparse). price: سعر السوق وقت النشر. k: معامل المقياس (سعر القناة / سعر السوق)."""
    sc = lambda x: x / k
    side = p["side"]
    d = 1 if side == "long" else -1
    entries = sorted(sc(x) for x in p["entries"])
    targets = [sc(x) for x in p["targets"]]
    stop = sc(p["stop"]) if p.get("stop") else None
    tr = {"id": msg_id, "ts": ts, "sym": p["symbol"], "side": side, "entries": entries, "targets": targets[:8],
          "stop": stop, "tf": p.get("stop_tf"), "state": "wait", "result": None, "entry": None, "risk": None,
          "hits": 0, "touched": 0, "cur_stop": None, "hard": None, "realized": 0.0, "rem": 1.0, "r": None, "exit": None,
          "closed": None, "claim": None, "claim_ts": None, "last": int(ts // BAR * BAR * 1000), "opened": None,
          "best": None}
    if not targets or not stop:
        tr.update(state="done", result="incomplete")
        return tr
    lo, hi = (entries[0], entries[-1]) if entries else (price, price)
    inside = (price <= hi * 1.015 and price >= lo * 0.97) if d == 1 else (price >= lo * 0.985 and price <= hi * 1.03)
    if (price - stop) * d <= 0:
        tr.update(state="done", result="invalid")
    elif inside or not entries:
        _open(tr, price, ts)
    return tr


def _open(tr, price, ts):
    d = 1 if tr["side"] == "long" else -1
    risk = (price - tr["stop"]) * d
    if risk <= 0:
        tr.update(state="done", result="invalid")
        return
    tr.update(state="open", entry=price, risk=risk, cur_stop=tr["stop"], opened=ts, best=price)
    if tr["tf"]:  # وقف طوارئ كما في التنفيذ الحقيقي
        tr["hard"] = tr["stop"] - d * max(0.35 * risk, price * 0.01)
    # 📢 «طريقتهم»: بلا وقف، جني عند كل هدف، الخروج فقط حين تعلن القناة (أو وقف على الدخول إذا أعلنته)
    tr.update(w_state="open", w_rem=1.0, w_realized=0.0, w_hits=0, w_stop=None, w_mae=0.0, w_r=None, w_result=None)
    # 🆕 القاعدة الجديدة (v2): الوقف للدخول فقط بعد ابتعاد السعر نصف مسافة الوقف
    tr.update(n_state="open", n_rem=1.0, n_realized=0.0, n_hits=0, n_stop=tr["stop"], n_be=False, n_r=None, n_result=None)


def _finish(tr, px, ts, result):
    d = 1 if tr["side"] == "long" else -1
    tr["r"] = tr["realized"] + tr["rem"] * (px - tr["entry"]) * d / tr["risk"]
    tr.update(state="done", result=result, exit=px, closed=ts, rem=0.0)


def _w_finish(tr, px, ts, result):
    d = 1 if tr["side"] == "long" else -1
    tr["w_r"] = tr["w_realized"] + tr["w_rem"] * (px - tr["entry"]) * d / tr["risk"]
    tr.update(w_state="done", w_result=result, w_rem=0.0, w_closed=ts)


def _n_finish(tr, px, ts, result):
    d = 1 if tr["side"] == "long" else -1
    tr["n_r"] = tr["n_realized"] + tr["n_rem"] * (px - tr["entry"]) * d / tr["risk"]
    tr.update(n_state="done", n_result=result, n_rem=0.0, n_closed=ts)


def _n_step(tr, h, l, cl, t, tfs):
    d = 1 if tr["side"] == "long" else -1
    n = len(tr["targets"])
    R = tr["risk"]
    fav, adv = (h, l) if d == 1 else (l, h)
    if tfs and not tr["n_be"] and tr["n_hits"] < 2:  # وقف القناة بإغلاق الشمعة (+ وقف الطوارئ)
        if (adv - tr["hard"]) * d <= 0:
            return _n_finish(tr, tr["hard"], t, "stopped")
        if int(t + BAR) % tfs == 0 and (cl - tr["stop"]) * d < 0:
            return _n_finish(tr, cl, t, "stopped")
    elif (adv - tr["n_stop"]) * d <= 0:
        res = "stopped" if tr["n_hits"] == 0 and not tr["n_be"] else ("be" if abs(tr["n_stop"] - tr["entry"]) < 1e-12 else "trail")
        return _n_finish(tr, tr["n_stop"], t, res)
    better = lambda a, b: max(a, b) if d == 1 else min(a, b)
    while tr["n_hits"] < n and (fav - tr["targets"][tr["n_hits"]]) * d >= 0:
        tr["n_realized"] += (tr["targets"][tr["n_hits"]] - tr["entry"]) * d / R / n
        tr["n_rem"] -= 1 / n
        tr["n_hits"] += 1
        k = tr["n_hits"]
        if tr["n_be"]:
            tr["n_stop"] = better(tr["n_stop"], tr["entry"] if k == 1 else better(tr["entry"], tr["targets"][k - 2]))
        elif k >= 2:
            tr["n_stop"] = better(tr["n_stop"], tr["entry"] - d * 0.5 * R)
    if not tr["n_be"] and (fav - tr["entry"]) * d >= 0.5 * R:
        tr["n_be"] = True
        tr["n_stop"] = better(tr["n_stop"], tr["entry"])
    if tr["n_hits"] >= n:
        tr["n_rem"] = 0.0
        _n_finish(tr, tr["targets"][-1], t, "tp_all")
    elif t - (tr["opened"] or tr["ts"]) > LIFE_MAX:
        _n_finish(tr, cl, t, "expired")


def channel_event(tr, kind, price, ts):
    """رسالة متابعة من القناة: close = خروج «طريقتهم» بالسعر الحالي، be = وقفهم على الدخول."""
    if tr.get("w_state") != "open" or not tr.get("entry"):
        return
    if kind == "close":
        _w_finish(tr, price, ts, "channel_close")
    elif kind == "be":
        tr["w_stop"] = tr["entry"]


def _w_step(tr, h, l, cl, t):
    d = 1 if tr["side"] == "long" else -1
    n = len(tr["targets"])
    fav, adv = (h, l) if d == 1 else (l, h)
    tr["w_mae"] = min(tr["w_mae"], (adv - tr["entry"]) * d / tr["risk"])  # أعمق تراجع بوحدة R
    if tr["w_stop"] is not None and (adv - tr["w_stop"]) * d <= 0:
        _w_finish(tr, tr["w_stop"], t, "be")
        return
    while tr["w_hits"] < n and (fav - tr["targets"][tr["w_hits"]]) * d >= 0:
        tr["w_realized"] += (tr["targets"][tr["w_hits"]] - tr["entry"]) * d / tr["risk"] / n
        tr["w_rem"] -= 1 / n
        tr["w_hits"] += 1
    if tr["w_hits"] >= n:
        tr["w_rem"] = 0.0
        _w_finish(tr, tr["targets"][-1], t, "tp_all")
    elif t - (tr["opened"] or tr["ts"]) > LIFE_MAX:
        _w_finish(tr, cl, t, "holding")  # بعد 14 يوماً: تُقيّم بالسعر الحالي (ما زلت عالقاً فيها)


def active(tr):
    return tr["state"] != "done" or tr.get("w_state") == "open" or tr.get("n_state") == "open"


def step(tr, candles, now=None):
    """candles: [[ts_ms, o, h, l, c, v], ...] شموع 5د مغلقة بالترتيب. يحدّث التتبع (طريقتنا + طريقتهم)."""
    d = 1 if tr["side"] == "long" else -1
    n = len(tr["targets"])
    tfs = TF_SEC.get(tr["tf"]) if tr["tf"] else None
    for c in candles:
        ts_ms, o, h, l, cl = c[0], float(c[1]), float(c[2]), float(c[3]), float(c[4])
        if ts_ms <= tr["last"] - BAR * 1000 or not active(tr):
            continue
        t = ts_ms / 1000
        if t + BAR <= tr["ts"]:
            continue
        tr["last"] = ts_ms + BAR * 1000
        fav, adv = (h, l) if d == 1 else (l, h)
        while tr.get("touched", 0) < n and (fav - tr["targets"][tr.get("touched", 0)]) * d >= 0:
            tr["touched"] = tr.get("touched", 0) + 1
        if tr["state"] == "wait":
            lo, hi = tr["entries"][0], tr["entries"][-1]
            if (fav - tr["targets"][-1]) * d >= 0 and ((adv - hi) * d > 0 if d == 1 else (adv - lo) * d > 0):
                tr.update(state="done", result="missed", closed=t)  # وصل لآخر هدف دون أن يعود لمنطقة الدخول
                break
            if (l <= hi) if d == 1 else (h >= lo):
                _open(tr, min(hi, o) if d == 1 else max(lo, o), t)
                if tr["state"] != "open":
                    break
            elif t - tr["ts"] > WAIT_MAX:
                tr.update(state="done", result="no_fill", closed=t)
                break
            else:
                continue
        if tr.get("w_state") == "open":
            _w_step(tr, h, l, cl, t)
        if tr.get("n_state") == "open":
            _n_step(tr, h, l, cl, t, tfs)
        if tr["state"] != "open":
            continue
        # ---- طريقتنا (بوقف)
        tr["best"] = max(tr["best"], h) if d == 1 else min(tr["best"], l)
        if tr["hits"] == 0:
            if tfs:
                if (adv - tr["hard"]) * d <= 0:
                    _finish(tr, tr["hard"], t, "stopped")
                    continue
                if int(t + BAR) % tfs == 0 and (cl - tr["stop"]) * d < 0:
                    _finish(tr, cl, t, "stopped")
                    continue
            elif (adv - tr["cur_stop"]) * d <= 0:
                _finish(tr, tr["cur_stop"], t, "stopped")
                continue
        elif (adv - tr["cur_stop"]) * d <= 0:
            _finish(tr, tr["cur_stop"], t, "be" if tr["hits"] == 1 else "trail")
            continue
        while tr["hits"] < n and (fav - tr["targets"][tr["hits"]]) * d >= 0:
            tgt = tr["targets"][tr["hits"]]
            tr["realized"] += (tgt - tr["entry"]) * d / tr["risk"] / n
            tr["rem"] -= 1 / n
            tr["hits"] += 1
            tr["cur_stop"] = tr["entry"] if tr["hits"] == 1 else tr["targets"][tr["hits"] - 2]
        if tr["hits"] >= n:
            tr["rem"] = 0.0
            _finish(tr, tr["targets"][-1], t, "tp_all")
        elif t - (tr["opened"] or tr["ts"]) > LIFE_MAX:
            _finish(tr, cl, t, "expired")
    return tr


def n_live_r(tr, price):
    if tr.get("n_state") != "open":
        return tr.get("n_r")
    d = 1 if tr["side"] == "long" else -1
    return tr["n_realized"] + tr["n_rem"] * (price - tr["entry"]) * d / tr["risk"]


def _rules(entered):
    """مقارنة القاعدة القديمة (الوقف للدخول بعد الهدف الأول) بالجديدة على نفس التوصيات التي انتهت بالقاعدتين."""
    both = [t for t in entered if t.get("state") == "done" and t.get("r") is not None
            and t.get("n_state") == "done" and t.get("n_r") is not None]
    nn = [t for t in entered if t.get("n_state") == "done" and t.get("n_r") is not None]
    return {"n": len(both), "old_sum": sum(t["r"] for t in both), "new_sum": sum(t["n_r"] for t in both),
            "new_n": len(nn), "new_wins": sum(1 for t in nn if t["n_r"] > 0), "new_all_sum": sum(t["n_r"] for t in nn),
            "open": sum(1 for t in entered if t.get("n_state") == "open")}


def w_live_r(tr, price):
    if tr.get("w_state") != "open":
        return tr.get("w_r")
    d = 1 if tr["side"] == "long" else -1
    return tr["w_realized"] + tr["w_rem"] * (price - tr["entry"]) * d / tr["risk"]


def live_r(tr, price):
    if tr["state"] != "open":
        return tr["r"]
    d = 1 if tr["side"] == "long" else -1
    return tr["realized"] + tr["rem"] * (price - tr["entry"]) * d / tr["risk"]


W_RES_AR = {"tp_all": "كل الأهداف", "channel_close": "أغلقتها القناة", "be": "وقفهم على الدخول", "holding": "ما زالت عالقة بعد 14 يوماً"}


def _their(entered):
    w = [t for t in entered if t.get("w_state") == "done" and t.get("w_r") is not None]
    o = [t for t in entered if t.get("w_state") == "done" and t.get("w_r") is not None and t.get("state") == "done" and t.get("r") is not None]
    rs = [t["w_r"] for t in w]
    n = len(rs)
    return {"closed": n, "open": sum(1 for t in entered if t.get("w_state") == "open"),
            "wins": sum(1 for x in rs if x > 0), "avg_r": sum(rs) / n if n else 0.0, "sum_r": sum(rs),
            "worst_mae": min((t.get("w_mae", 0) for t in entered if "w_mae" in t), default=0.0),
            "holding": sum(1 for t in w if t.get("w_result") == "holding"),
            # مقارنة عادلة على نفس التوصيات التي انتهت بالطريقتين
            "both_n": len(o), "ours_sum": sum(t["r"] for t in o), "theirs_sum": sum(t["w_r"] for t in o)}


RES_AR = {"tp_all": "حقق كل الأهداف", "stopped": "ضرب الوقف", "be": "خرج على الدخول بعد الهدف الأول",
          "trail": "خرج بوقف متحرك بعد عدة أهداف", "expired": "انتهت مدته (14 يوم)", "missed": "وصل لآخر هدف دون عودة للدخول",
          "no_fill": "لم يعد لمنطقة الدخول خلال 48 ساعة", "invalid": "غير منطقية", "incomplete": "ناقصة (بلا وقف/أهداف)",
          "unmatched": "السعر لا يطابق السوق"}


def summary(tracks):
    entered = [t for t in tracks if t.get("entry") is not None]
    done = [t for t in entered if t["state"] == "done"]
    rs = [t["r"] for t in done if t["r"] is not None]
    n = len(rs)
    avg = sum(rs) / n if n else 0.0
    sd = (sum((x - avg) ** 2 for x in rs) / (n - 1)) ** 0.5 if n > 1 else 0.0
    maxn = max((len(t["targets"]) for t in entered), default=0)
    reach = [sum(1 for t in entered if t["hits"] >= i) for i in range(1, min(maxn, 8) + 1)]
    stopped_first = sum(1 for t in done if t["hits"] == 0 and t["result"] == "stopped")
    # 🕵️ صدق القناة
    claims = [t for t in tracks if t.get("claim") not in (None, -1)]
    judged = [t for t in claims if t["state"] == "done" or t["last"] / 1000 >= (t.get("claim_ts") or 0) + 600]
    true_c, false_c = [], []
    for t in judged:
        need = len(t["targets"]) if t["claim"] == 99 else t["claim"]
        got = t["hits"] if t.get("entry") is not None else t.get("touched", 0)  # لم ندخل: نقارن بما لمسه السعر
        (true_c if got >= need else false_c).append(t)
    silent = [t for t in done if t["result"] == "stopped" and t.get("claim") != -1]
    return {"total": len(tracks), "entered": len(entered), "closed": n, "open": len(entered) - len(done),
            "wins": sum(1 for x in rs if x > 0), "losses": sum(1 for x in rs if x <= 0), "avg_r": avg, "sum_r": sum(rs),
            "t": avg / (sd / n ** 0.5) if n > 1 and sd > 0 else 0.0, "reach": reach, "stopped_first": stopped_first,
            "missed": sum(1 for t in tracks if t["result"] == "missed"),
            "no_fill": sum(1 for t in tracks if t["result"] == "no_fill"),
            "bad": sum(1 for t in tracks if t["result"] in ("invalid", "incomplete", "unmatched")),
            "claims": len(claims), "claims_true": len(true_c), "claims_false": len(false_c),
            "false_list": [{"id": t["id"], "sym": t["sym"], "claim": t["claim"], "hits": t["hits"]} for t in false_c[:10]],
            "silent_losses": len(silent),
            "their": _their(entered),
            "rules": _rules(entered),
            "op": opinion_stats(tracks),
            "stop_announced": sum(1 for t in tracks if t.get("claim") == -1)}


# ---------------------------------------------------------------- 🤖 رأي الوكيل في التوصيات
OP_AR = {"agree": "🤖✅ يوافق", "neutral": "🤖➖ محايد", "against": "🤖❌ يخالف"}
FILTER_MIN_N = 15


def _grp(tracks, op):
    rs = [t["r"] for t in tracks if t.get("op") == op and t.get("state") == "done" and t.get("r") is not None]
    n = len(rs)
    avg = sum(rs) / n if n else 0.0
    var = sum((x - avg) ** 2 for x in rs) / (n - 1) if n > 1 else 0.0
    return {"n": n, "avg": avg, "sum": sum(rs), "var": var}


def opinion_stats(tracks):
    out = {k: _grp(tracks, k) for k in ("agree", "neutral", "against")}
    out["filter"] = filter_evidence(tracks, out)
    return out


def filter_evidence(tracks, st=None):
    """هل ثبت أن التوصيات التي يخالفها الوكيل أسوأ؟ يرجع {"active", "text"}."""
    st = st or {k: _grp(tracks, k) for k in ("agree", "neutral", "against")}
    a = st["against"]
    rest_rs = [t["r"] for t in tracks if t.get("op") in ("agree", "neutral") and t.get("state") == "done" and t.get("r") is not None]
    if a["n"] < FILTER_MIN_N or len(rest_rs) < FILTER_MIN_N:
        return {"active": False, "text": f"يجمع الدليل: {a['n']}/{FILTER_MIN_N} توصية خالفها الوكيل و{len(rest_rs)}/{FILTER_MIN_N} وافق عليها أو حياد انتهت"}
    rn = len(rest_rs)
    ravg = sum(rest_rs) / rn
    rvar = sum((x - ravg) ** 2 for x in rest_rs) / (rn - 1)
    se = (a["var"] / a["n"] + rvar / rn) ** 0.5
    t = (ravg - a["avg"]) / se if se > 0 else 0.0
    if a["avg"] < 0 and ravg - a["avg"] >= 0.3 and t >= 2.0:
        return {"active": True, "t": t, "text": f"مفعّل ✅ — التوصيات التي يخالفها الوكيل متوسطها {a['avg']:+.2f}R مقابل {ravg:+.2f}R للباقي (دليل t={t:.1f}) — يتجاوزها تلقائياً"}
    return {"active": False, "t": t, "text": f"غير مفعّل — لم يثبت أن مخالفة الوكيل تعني خسارة ({a['avg']:+.2f}R مقابل {ravg:+.2f}R، t={t:.1f})"}
