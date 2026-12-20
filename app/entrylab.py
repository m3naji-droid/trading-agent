"""
📉 الدخول الأذكى: بدل الشراء بسعر السوق لحظة الإشارة، ننتظر ارتداداً صغيراً (0.3×ATR) لبضع ساعات.

يقيس الوكيل بنفسه هل يستحق: لكل إشارة يحاكي بشموع ساعة حقيقية سياستين على نفس الكمية:
  - السوق: دخول فوري بسعر الإشارة.
  - الانتظار: دخول عند السعر الأفضل إن وصله خلال 3 ساعات قبل أن يهرب السعر، وإلا 0 (فاتت).
النتيجة بوحدة R (مخاطرة الإشارة الأصلية). بعد 20 إشارة: إن كان الانتظار أسوأ => يعود للشراء الفوري تلقائياً.
"""
WAIT_BARS = 3          # ساعات الانتظار
LIFE_BARS = 72         # أقصى عمر للمحاكاة
RUNAWAY = 0.8          # هروب السعر 0.8R نحو الهدف = فاتت
MIN_N = 20


def pref_price(price, stop, atr, side):
    d = 1 if side == "long" else -1
    dist = abs(price - stop)
    k = min(0.3 * atr, 0.35 * dist)
    return price - d * k


def _run(entry, stop, target, side, bars):
    d = 1 if side == "long" else -1
    for b in bars:
        h, l = float(b[2]), float(b[3])
        if (l <= stop) if d == 1 else (h >= stop):
            return stop
        if (h >= target) if d == 1 else (l <= target):
            return target
    return float(bars[-1][4]) if bars else entry


def evaluate(rec, bars):
    """bars: شموع ساعة بعد الإشارة (مغلقة). يرجع (R_السوق، R_الانتظار، حالة الانتظار)."""
    d = 1 if rec["side"] == "long" else -1
    price, stop, target, pref = rec["price"], rec["stop"], rec["target"], rec["pref"]
    dist = abs(price - stop)
    bars = bars[:LIFE_BARS]
    r_m = (_run(price, stop, target, rec["side"], bars) - price) * d / dist
    run_lvl = price + d * RUNAWAY * dist
    for i, b in enumerate(bars[:WAIT_BARS]):
        h, l = float(b[2]), float(b[3])
        touched = (l <= pref) if d == 1 else (h >= pref)
        ran = (h >= run_lvl) if d == 1 else (l <= run_lvl)
        stopped = (l <= stop) if d == 1 else (h >= stop)
        if touched and not ran:
            if stopped:
                return r_m, (stop - pref) * d / dist, "filled"
            r_s = (_run(pref, stop, target, rec["side"], bars[i + 1:]) - pref) * d / dist
            return r_m, r_s, "filled"
        if ran or stopped:
            return r_m, 0.0, "missed"
    return r_m, 0.0, "missed"


def summary(recs):
    done = [r for r in recs if r.get("r_m") is not None]
    n = len(done)
    if not n:
        return {"n": 0, "filled": 0, "avg_m": 0.0, "avg_s": 0.0, "diff": 0.0}
    rm = sum(r["r_m"] for r in done) / n
    rs = sum(r["r_s"] for r in done) / n
    filled = sum(1 for r in done if r.get("wait") == "filled")
    saved = sum(1 for r in done if r.get("wait") == "missed" and r["r_m"] < 0)
    lost = sum(1 for r in done if r.get("wait") == "missed" and r["r_m"] > 0)
    return {"n": n, "filled": filled, "avg_m": rm, "avg_s": rs, "diff": rs - rm,
            "missed_saved": saved, "missed_lost": lost}
