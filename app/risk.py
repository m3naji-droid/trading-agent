"""
إدارة المخاطر الديناميكية + مفتاح الطوارئ.
"""
import math
import time
from datetime import datetime, timedelta, timezone

LOCAL_TZ = timezone(timedelta(hours=3))  # توقيت البحرين: كل حدود "اليوم" تبدأ منتصف ليلك

from .config import settings
from . import memory


# 🧱 جدار المخاطرة: سقوف ثابتة في الكود (لا يتجاوزها أي إعداد قديم في .env)
WALL_DAILY = 0.03          # خسارة يومية 3% => لا صفقات جديدة لبقية اليوم (والصفقات المفتوحة تبقى محمية)
WALL_STREAK = 3            # 3 خسائر متتالية => توقف لبقية اليوم
WALL_DD_MULT = 1.5         # تراجع أكبر من 1.5× أسوأ تراجع متوقع => توقف حتى تأذن أنت
settings.max_open_positions = min(settings.max_open_positions, 3)
settings.risk_max = min(settings.risk_max, 0.01)
settings.risk_min = min(settings.risk_min, 0.0075)
settings.risk_reduced = min(settings.risk_reduced, 0.005)


class RiskManager:
    def __init__(self):
        st = memory.kv_get("risk", {})
        self.loss_streak = st.get("loss_streak", 0)
        self.day = st.get("day", "")
        self.day_start_equity = st.get("day_start_equity", 0.0)
        self.day_base = st.get("day_base", self.day_start_equity)  # مقام نسبة الخسارة: لا يصغر بسبب سحب أو تداول يدوي
        self.frozen = st.get("frozen", False)
        self.frozen_reason = st.get("frozen_reason", "")
        self.manual_freeze = st.get("manual_freeze", False)
        self.peak_equity = st.get("peak_equity", 0.0)
        self.daily_dd_now = 0.0
        self.last_equity = st.get("last_equity", 0.0)

    def save(self):
        memory.kv_set("risk", self.__dict__)

    # --------------------------------------------------------------- حجم الصفقة
    def risk_pct(self, confidence: float) -> float:
        if self.loss_streak >= settings.loss_streak_trigger:
            return settings.risk_reduced
        lo, hi = settings.min_confidence, 0.85
        x = max(0.0, min(1.0, (confidence - lo) / (hi - lo)))
        return settings.risk_min + x * (settings.risk_max - settings.risk_min)

    def size(self, equity, entry, stop, confidence, atr_pct, open_notional, slots_left, meme=False, mult=1.0):
        """mult: مضاعف الحجم من الأدلة (أداء الاستراتيجية) والارتباط مع الصفقات المفتوحة."""
        """
        يحدد الكمية والرافعة والسوق (spot/futures).
        الرافعة يقررها الوكيل حسب الثقة والتذبذب، بسقف صارم MAX_LEVERAGE.
        """
        meme_k = settings.meme_risk_mult if meme else 1.0
        base = self.risk_pct(confidence)
        if self.loss_streak >= settings.loss_streak_trigger:
            mult = min(mult, 1.0)  # بعد سلسلة خسائر: لا تكبير مهما كانت الأدلة
        rp = min(base * mult, settings.risk_max) * meme_k
        risk_usd = equity * rp
        dist = abs(entry - stop)
        if dist <= 0 or equity <= 0:
            return None
        qty = risk_usd / dist
        notional = qty * entry

        # سقف الرافعة حسب الثقة والتذبذب: تذبذب أعلى => رافعة أقل
        conf_cap = 1 + (settings.max_leverage - 1) * max(0, (confidence - settings.min_confidence) / 0.3)
        vol_cap = max(1.0, 0.02 / max(atr_pct, 1e-4) * 2)
        lev_cap = int(max(1, min(settings.max_leverage, conf_cap, vol_cap)))
        if meme:
            lev_cap = min(lev_cap, settings.meme_max_leverage)

        margin_budget = equity / max(1, slots_left + 0) * 0.95
        lev = max(1, math.ceil(notional / max(margin_budget, 1e-9)))
        if lev > lev_cap:  # لا نتجاوز السقف: نصغّر الكمية
            lev = lev_cap
            notional = margin_budget * lev
            qty = notional / entry

        # سقف التعرض الكلي
        room = settings.max_total_exposure * equity - open_notional
        if room <= 0:
            return None
        if notional > room:
            notional = room
            qty = notional / entry
        return {"qty": qty, "notional": notional, "leverage": int(lev), "risk_pct": rp,
                "risk_usd": qty * dist, "margin": notional / lev}

    # --------------------------------------------------------------- الطوارئ
    def on_equity(self, equity) -> str | None:
        """يُستدعى كل دورة. يرجع سبب التجميد إذا لزم."""
        today = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d")
        if today != self.day:
            self.day, self.day_start_equity, self.day_base = today, equity, equity
            if self.frozen and not self.manual_freeze:  # يوم جديد => استئناف تلقائي
                self.frozen, self.frozen_reason = False, ""
                memory.log_event("☀️ يوم جديد: رفع التجميد التلقائي واستئناف التداول")
        self.peak_equity = max(self.peak_equity, equity)
        self.last_equity = equity
        dd = self.daily_dd(equity)
        self.daily_dd_now = dd
        self.save()
        if dd >= settings.max_daily_drawdown:
            if not self.frozen or not self.frozen_reason.startswith("التراجع اليومي"):
                return f"التراجع اليومي {dd:.1%} تجاوز الحد {settings.max_daily_drawdown:.0%}"
        elif not self.frozen and dd >= WALL_DAILY and memory.kv_get("wall_override") != today:
            self.freeze(f"🧱 خسارة اليوم {dd:.1%} بلغت حد الجدار {WALL_DAILY:.0%} — لا صفقات جديدة حتى الغد", manual=False)
            return "WALL"
        return None

    def total_dd(self, equity):
        return 1 - equity / self.peak_equity if self.peak_equity else 0.0

    def daily_dd(self, equity):
        base = max(self.day_base or 0.0, self.day_start_equity or 0.0)
        return (self.day_start_equity - equity) / base if base else 0.0

    def add_flow(self, flow):
        """إيداع/سحب/تداول يدوي: يُزاح خط البداية بنفس المبلغ، ولا يصغر المقام => لا خسارة وهمية."""
        self.day_start_equity += flow
        self.peak_equity += flow
        self.day_base = max(self.day_base or 0.0, self.day_start_equity)
        self.save()

    def freeze(self, reason, manual=False):
        self.frozen, self.frozen_reason, self.manual_freeze = True, reason, manual
        self.save()

    def unfreeze(self, user=False):
        if user:  # قرارك أنت: جدار الـ3% لا يعيد التجميد لبقية اليوم
            memory.kv_set("wall_override", datetime.now(LOCAL_TZ).strftime("%Y-%m-%d"))
        if self.frozen_reason.startswith("🧱 التراجع الكلي") and self.last_equity:
            self.peak_equity = self.last_equity  # أذنت بالاستئناف: نقطة القمة تبدأ من الآن
        self.frozen, self.frozen_reason, self.manual_freeze = False, "", False
        self.save()

    def on_close(self, r_mult):
        self.loss_streak = self.loss_streak + 1 if r_mult <= 0 else 0
        self.save()
        if self.loss_streak >= WALL_STREAK and self.loss_streak % WALL_STREAK == 0 and not self.frozen:
            self.freeze(f"🧱 {self.loss_streak} خسائر متتالية — استراحة لبقية اليوم (يستأنف تلقائياً غداً)", manual=False)
            return "WALL"
        return None
