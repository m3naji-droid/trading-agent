"""
📈 تدقيق قواعد الخروج — "هل أغلقنا الصفقة الرابحة مبكراً؟"

كل صفقة يغلقها الوكيل بقاعدة حماية (الوقف المتحرك، تغيّر حالة السوق، حارس الأرباح، إرجاع الربح، الخروج الزمني)
ينتظر 12 ساعة ثم يرى ماذا كان سيحدث لو تركها على الوقف والهدف الأصليين.

لكل قاعدة: متوسط (النتيجة الفعلية − نتيجة لو بقيت).
  - سالب بوضوح إحصائي (30 حالة على الأقل) => القاعدة تقطع الأرباح => تُعطَّل للمال الحقيقي.
  - المستكشف يواصل استخدام كل القواعد => الأدلة تستمر، والقاعدة تعود إن تحسنت نتائجها.
"""
import math
import time

from . import memory

RULES = {"trailing": "الوقف المتحرك", "regime": "الخروج عند تغيّر حالة السوق", "guard": "حارس الأرباح",
         "giveback": "قاعدة إرجاع الربح", "timeout": "الخروج الزمني"}
WAIT = 12 * 3600
MIN_N = 30


def hold_outcome(t, bars):
    """R لو بقيت الصفقة على الوقف والهدف الأصليين بعد لحظة الإغلاق."""
    d = 1 if t["side"] == "long" else -1
    risk = abs(t["entry"] - t["init_stop"]) or 1e-12
    rr = abs(t["target"] - t["entry"]) / risk
    for _, b in bars.iterrows():
        hit_stop = (b["low"] <= t["init_stop"]) if d == 1 else (b["high"] >= t["init_stop"])
        hit_tgt = (b["high"] >= t["target"]) if d == 1 else (b["low"] <= t["target"])
        if hit_stop:  # افتراض متحفظ: إن حدثا في نفس الشمعة نحسب الوقف
            return -1.0
        if hit_tgt:
            return rr
    last = float(bars["close"].iloc[-1])
    return (last - t["entry"]) * d / risk


class ExitAudit:
    def __init__(self):
        st = memory.kv_get("exit_audit", {}) or {}
        self.queue = st.get("queue", [])
        self.diffs = st.get("diffs", {})   # rule -> [[ts, actual-hold], ...]
        self.off = st.get("off", {})       # rule -> {ts, mean, n}

    def save(self):
        memory.kv_set("exit_audit", {"queue": self.queue[-400:], "diffs": {k: v[-400:] for k, v in self.diffs.items()},
                                     "off": self.off})

    def add(self, p, r, reason, src):
        if reason not in RULES or not p.get("init_stop") or not p.get("target"):
            return
        self.queue.append({"symbol": p["symbol"], "side": p["side"], "entry": p["entry"], "init_stop": p["init_stop"],
                           "target": p["target"], "r": r, "reason": reason, "closed": time.time(), "src": src})
        self.queue = self.queue[-400:]

    def due(self, n=4):
        now = time.time()
        return [q for q in self.queue if now - q["closed"] >= WAIT][:n]

    def resolve(self, q, bars):
        self.queue.remove(q)
        if bars is None or len(bars) < 8:
            return None
        h = hold_outcome(q, bars)
        diff = max(-4.0, min(4.0, q["r"] - h))
        self.diffs.setdefault(q["reason"], []).append([q["closed"], diff])
        return diff

    def review(self):
        """يرجع تغييرات: [(rule, on/off, mean, n)]."""
        out = []
        cut = time.time() - 60 * 86400
        for rule in RULES:
            xs = [d for ts, d in self.diffs.get(rule, []) if ts >= cut]
            n = len(xs)
            if n < MIN_N:
                continue
            m = sum(xs) / n
            sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1)) or 1.0
            t = m / (sd / math.sqrt(n))
            if rule not in self.off and m < -0.05 and t < -2:
                self.off[rule] = {"ts": time.time(), "mean": m, "n": n}
                out.append((rule, False, m, n))
            elif rule in self.off and m > 0:
                self.off.pop(rule)
                out.append((rule, True, m, n))
        return out

    def on(self, rule):
        return rule not in self.off

    def summary(self):
        cut = time.time() - 60 * 86400
        rows = []
        for rule, name in RULES.items():
            xs = [d for ts, d in self.diffs.get(rule, []) if ts >= cut]
            rows.append({"rule": rule, "name": name, "n": len(xs), "need": MIN_N,
                         "mean": sum(xs) / len(xs) if xs else None, "on": self.on(rule)})
        return {"rules": rows, "pending": len(self.queue)}
