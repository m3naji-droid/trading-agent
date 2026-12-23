"""
🔮 حارس الانعكاس — على الورق فقط (لا يلمس أي صفقة حقيقية).

كل ساعة يفحص كل صفقة مفتوحة (من الوكيل أو القناة) ويسجّل متى *كان* سيتدخل، بثلاث أفكار:
  1) full   — خروج كامل إذا اجتمعت إشارتان على الأقل ضد الصفقة (إحداهما كسر بنية أو زخم قوي).
  2) flip   — خروج كامل إذا انقلب «رأي الوكيل» في الصفقة إلى «يخالف».
  3) half   — مع نفس إشارات (1): بيع النصف؛ والباقي بلا خسارة إن كانت رابحة (وإلا يبقى على وقفه).
عند إغلاق الصفقة فعلياً يقارن: لو تدخّلنا، هل كانت النتيجة أفضل أم أسوأ؟ (بوحدة R)
لا يُفعَّل شيء حقيقياً: عندما تنجح فكرة بالأرقام يُرسل تنبيهاً لتقرر أنت.
"""
from .smc import swing_points

IDEAS = ("full", "flip", "half")
IDEA_AR = {"full": "1️⃣ خروج كامل عند اجتماع إشارات الانعكاس",
           "flip": "2️⃣ خروج عند انقلاب رأي الوكيل",
           "half": "3️⃣ بيع النصف + الباقي بلا خسارة"}
MIN_N, MIN_AVG = 15, 0.05


def signals(df, side, entry, mtf, btc_mtf, is_btc):
    """إشارات الانعكاس ضد الصفقة على آخر شمعة ساعة مغلقة. df بعد enrich."""
    d = 1 if side == "long" else -1
    out = []
    if df is None or len(df) < 40:
        return out
    l = df.iloc[-1]
    a = float(l["atr"]) if l["atr"] == l["atr"] else 0.0
    sub = df.iloc[-48:-1]
    highs, lows = swing_points(sub, 3)
    if d == 1 and lows:
        lv = sub["low"].values[lows[-1]]
        if l["close"] < lv:
            out.append(("struct", f"كسر آخر قاع مهم {lv:.6g}"))
    if d == -1 and highs:
        hv = sub["high"].values[highs[-1]]
        if l["close"] > hv:
            out.append(("struct", f"كسر آخر قمة مهمة {hv:.6g}"))
    if mtf and mtf == -d:
        out.append(("htf", "اتجاه الأطر الأكبر انقلب ضد الصفقة"))
    body = (l["close"] - l["open"]) * d
    vz = l.get("vol_z")
    if a > 0 and body <= -1.2 * a and vz == vz and vz is not None and vz >= 1.5:
        out.append(("mom", f"شمعة قوية ضد الصفقة ({-body / a:.1f}×ATR) بحجم مرتفع"))
    if not is_btc and btc_mtf and btc_mtf == -d:
        out.append(("btc", "البيتكوين انقلب ضد الصفقة"))
    return out


def strong(sigs):
    keys = {k for k, _ in sigs}
    return len(keys) >= 2 and bool(keys & {"struct", "mom"})


def evaluate(ev, pos, exit_price, pnl_total):
    """ماذا لو تدخّلنا؟ يرجع فائدة التدخل بوحدة R (موجب = التدخل كان أفضل)."""
    risk = ev.get("risk_usd") or pos.get("risk_usd") or 1e-9
    d = 1 if ev["side"] == "long" else -1
    q, entry, px = ev["qty"], ev["entry"], ev["price"]
    realized = ev.get("realized", 0.0)
    if ev["idea"] in ("full", "flip"):
        alt = realized + (px - entry) * q * d
    else:  # half: نصف عند الإشارة. الباقي: بلا خسارة إن كانت رابحة لحظتها (يخرج على الدخول إن رجع السعر)،
        #        وإن كانت خاسرة يبقى على وقفه الأصلي (لا يمكن وضع الوقف فوق السعر)
        crossed = ev.get("in_profit") and ev.get("crossed_entry", False)
        rest = 0.0 if crossed else (exit_price - entry) * q * 0.5 * d
        alt = realized + (px - entry) * q * 0.5 * d + rest
    return (alt - pnl_total) / risk


def summary(events):
    out = {}
    for k in IDEAS:
        done = [e for e in events if e["idea"] == k and e.get("benefit") is not None]
        n = len(done)
        avg = sum(e["benefit"] for e in done) / n if n else 0.0
        out[k] = {"n": n, "avg": avg, "sum": sum(e["benefit"] for e in done),
                  "saved": sum(1 for e in done if e["benefit"] > 0), "cost": sum(1 for e in done if e["benefit"] <= 0),
                  "open": sum(1 for e in events if e["idea"] == k and e.get("benefit") is None),
                  "proven": n >= MIN_N and avg >= MIN_AVG}
    return out
