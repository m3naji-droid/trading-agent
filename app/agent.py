"""
الوكيل الذكي: الحلقة الرئيسية التي تعمل 24/7.
المسح → التحليل → التعلم → القرار → التنفيذ → الإدارة → التعلم من النتيجة.
"""
import asyncio
import collections
import gc
import json
import os
import logging
import time
from types import SimpleNamespace

from .config import settings
from . import memory
from .exchange import make_clients, build_universe, ohlcv_df, check_key_permissions, fut_symbol, build_memes, has_futures
from . import notify, performance
import pandas as pd
from .indicators import enrich
from .regime import detect_regime, HIGH_RISK, TREND_UP, TREND_DOWN, LABELS_AR
from . import smc as smc_mod
from .risk import WALL_DAILY
from .strategies import run_all, apply_orderflow, features, metrics, STRATEGY_AR, STRATEGIES, ORIGINAL, Signal, LAB, LAB_MIN_N, LAB_MIN_T
from .cross import add_btc_link, add_rs, add_funding, rs_panel
from .darwin import accepts
from . import study, execution
from .mood import Mood
from .council import deliberate
from .darwin import Darwin, GENE_AR
from .ghosts import Ghosts
from .radar import WhaleRadar
from .explorer import Explorer
from .onchain import OnChain
from . import exits
from .evidence import SmartMoney
from .precision import Precision, session_of
from .autopsy import Autopsy, CATS as AUTOPSY_CATS, FIXES as AUTOPSY_FIXES
from .positioning import Positioning
from .exitaudit import ExitAudit, RULES as EXIT_RULES
from .telegram import TelegramSignals
from . import tgparse, tgtrack, tgbot, entrylab, revguard
from .darwin import DEFAULT as GENOME_DEFAULT
from .config import fee_for
from .macro import Rotation
from .orderflow import LiquidationTracker, snapshot
from .learner import Learner, simulate_trade
from .risk import RiskManager
from .broker import PaperBroker, LiveBroker
from datetime import datetime, timezone

REPORT_HOUR_UTC = 5  # 8 صباحاً بتوقيت البحرين

log = logging.getLogger("agent")
CANDLE = {"15m": 900, "1h": 3600}.get(settings.entry_tf, 3600)  # إطار شموع الدخول (نفس إطار الاختبار التاريخي)
FRESH_WINDOW = 150    # يُسمح بالدخول فقط خلال أول دقيقتين ونصف بعد إغلاق الشمعة
EXIT_AR = {"guard": "حارس الأرباح", "giveback": "قاعدة إرجاع الربح", "breakeven": "وقف التعادل بعد ربح جزئي",
           "exchange_target": "هدف المنصة", "stop": "وقف الخسارة", "trailing": "الوقف المتحرك", "target": "الهدف", "timeout": "انتهاء المدة",
           "kill": "مفتاح الطوارئ", "regime": "تغيّر حالة السوق", "exchange_stop": "وقف المنصة",
           "emergency": "إغلاق طارئ (الخسارة تجاوزت الحد)", "protect": "إغلاق احترازي (لا وقف على المنصة)",
           "signal": "أمر من قناة التوصيات", "manual": "إغلاق يدوي (من البوت)", "signal_stop": "وقف القناة (إغلاق شمعة)"}
# عملات ميمية: سيولة ضعيفة وقفزات عنيفة => Spot فقط، لا عقود ولا بيع على المكشوف
MEME_BASES = {"TRUMP", "MELANIA", "WLFI", "PEPE", "SHIB", "BONK", "WIF", "FLOKI", "PENGU", "FARTCOIN", "MEME", "TURBO",
              "POPCAT", "NEIRO", "BOME", "PNUT", "MOODENG", "SPX", "GOAT", "ACT", "BRETT", "MEW", "DOGS", "NOT", "BABYDOGE",
              "1000PEPE", "1000SHIB", "1000BONK", "1000FLOKI", "CHEEMS", "BROCCOLI", "MUBARAK", "TST", "PUMP"}


def mtf_dir(h4):
    """اتجاه إطار 4 ساعات: +1 صاعد، -1 هابط، 0 غير واضح."""
    try:
        l = h4.iloc[-1]
        if l["close"] > l["ema50"] and l["ema20"] > l["ema50"]:
            return 1
        if l["close"] < l["ema50"] and l["ema20"] < l["ema50"]:
            return -1
    except Exception:
        pass
    return 0


def memory_usage():
    """استهلاك الذاكرة: الوكيل نفسه + السيرفر كاملاً (بالميغابايت)."""
    out = {"agent_mb": 0, "total_mb": 0, "available_mb": 0}
    try:
        for line in open("/proc/self/status"):
            if line.startswith("VmRSS:"):
                out["agent_mb"] = int(line.split()[1]) // 1024
        info = {l.split(":")[0]: int(l.split()[1]) for l in open("/proc/meminfo")}
        out["total_mb"] = info.get("MemTotal", 0) // 1024
        out["available_mb"] = info.get("MemAvailable", 0) // 1024
        out["swap_mb"] = info.get("SwapTotal", 0) // 1024
    except Exception:
        pass
    return out


class Agent:
    def __init__(self):
        memory.init()
        self.mode = memory.kv_get("mode") or settings.mode
        self.running = memory.kv_get("running", True)
        self.risk = RiskManager()
        self.learner = Learner()
        self.liq = LiquidationTracker()
        self.mood = Mood()
        self.onchain = OnChain()
        self.smart = SmartMoney()
        self.precision = Precision()
        self.autopsy = Autopsy()
        self.exit_audit = ExitAudit()
        self.apply_limits()
        self.tg = TelegramSignals()
        self.tg.on_message = self.on_tg_message
        self._btc_mtf = 0
        self._closed_ids = set()
        self._closed_pnl = 0.0      # ربح/خسارة صفقات الوكيل المغلقة منذ التشغيل
        self._eq_prev = None        # لكشف الإيداع/السحب/التداول اليدوي
        self._agent_prev = None
        self._flows = 0.0
        self._last_protect = 0
        self.positioning = Positioning()
        self.rotation = Rotation(memory)
        self.mood.onchain = self.onchain
        self.darwin = Darwin(list(STRATEGIES))
        self.ghosts = Ghosts()
        self.explorer = Explorer(on_close=self._explorer_closed)
        self.radar = WhaleRadar()
        self.liq.on_event = self.radar.add_liquidation
        self.radar.on_tick = self.on_tick
        self._busy = set()
        self._lastbars = {}  # sym -> آخر شمعتين مغلقتين (لحارس الأرباح)
        self.blocks = collections.deque(maxlen=3000)  # (وقت, سبب) لكل فرصة لم تُنفذ — لبطاقة "لماذا لا يتداول؟"
        self.last_scan = {"ts": 0, "signals": 0, "coins": 0}
        self.ticks = {"n": 0, "actions": 0, "last": 0.0}
        self._blackout_key = None
        self._btc15 = None
        self._h4 = {}            # sym -> (وقت الجلب, شموع 4 ساعات)
        self._closes1h = {}      # base -> سلسلة الإغلاق (للقوة النسبية)
        self.rs_rank = {}
        self.funding, self._fund_t = {}, 0
        self.oi, self._oi_t = {}, {}
        self.gate = memory.kv_get("gate", {}) or {}
        self.gate_meme = memory.kv_get("gate_meme", {}) or {}
        self.memes = set()
        self.study = memory.kv_get("study", {}) or {}
        self.study_progress = {"phase": "", "done": len(self.study.get("done", [])), "total": 0, "pct": 0.0}
        self._last_gate_check = 0
        self._studying = False
        self.universe, self.analysis, self.prices = [], {}, {}
        self.rank_info = {}
        self.restart_requested = False
        self._skip_log = {}
        self.shadow = memory.kv_get("shadow", {})
        self.pretrained = set(memory.kv_get("pretrained", []))
        self.pretrain_status = "pending"
        self.equity = 0.0
        self.heartbeat = time.time()
        self.status = "بدء التشغيل"
        self.market_risk_off = False
        self.key_check = None
        self._last_universe = 0
        self._last_equity_rec = 0
        self.spot = self.fut = self.broker = None

    # ================================================================ التشغيل
    async def start(self):
        from . import keys
        if self.mode in ("testnet", "live") and not keys.has(self.mode):
            memory.log_event("⚠️ لا توجد مفاتيح Binance لهذا الوضع — التحويل لوضع المحاكاة paper", "warn")
            self.mode = "paper"
        if self.mode == "testnet":
            # بيانات السوق من Binance الحقيقي (أسعار وأحجام حقيقية لكل العملات)،
            # والحساب التجريبي للأوامر والرصيد فقط — بيانات الحساب التجريبي ناقصة (عملات وأحجام أقل).
            self.spot, self.fut = make_clients("paper")
            bspot, bfut = make_clients("testnet")
            for ex in (bspot, bfut):  # قوائم العملات ودقة الكميات من الحساب التجريبي نفسه (لتقريب الأوامر)
                try:
                    await ex.load_markets()
                except Exception as e:
                    memory.log_event(f"⚠️ تعذر تحميل أسواق الحساب التجريبي: {str(e)[:120]}", "warn")
            self.broker = LiveBroker(bspot, bfut, self.mode)
            self.key_check = {"ok": True, "msg": "الحساب التجريبي: أموال وهمية"}
        else:
            self.spot, self.fut = make_clients(self.mode)
        if self.mode == "paper":
            self.broker = PaperBroker(self.spot, self.fut)
        elif self.mode == "live":
            self.key_check = await check_key_permissions(self.spot)
            memory.log_event(f"🔐 {self.key_check['msg']}", "info" if self.key_check["ok"] else "error")
            if not self.key_check["ok"]:
                self.risk.freeze("مفتاح API يملك صلاحية السحب", manual=True)
            self.broker = LiveBroker(self.spot, self.fut, self.mode)
        if self.mode != "paper" and hasattr(self.broker, "cleanup_orphans"):
            try:
                await self.broker.cleanup_orphans()
            except Exception as e:
                log.warning(f"cleanup_orphans: {e}")
        memory.log_event(f"🚀 بدأ الوكيل في وضع {self.mode.upper()}")
        if self.mode == "testnet":
            execution.mark_testnet_start()
        asyncio.create_task(self.liq.run())
        asyncio.create_task(self.radar.run())
        asyncio.create_task(self.mood_loop())
        asyncio.create_task(self.smart_loop())
        asyncio.create_task(self.precision_loop())
        asyncio.create_task(self.tg_loop())
        asyncio.create_task(self.tg_pending_loop())
        tgbot.BOT.handler = self.bot_command
        asyncio.create_task(tgbot.BOT.loop())
        asyncio.create_task(self.bot_sched_loop())
        asyncio.create_task(self.ops_loop())
        asyncio.create_task(self.loop())

    async def loop(self):
        backoff = 5
        while True:
            t0 = time.time()
            try:
                await self.cycle()
                backoff = 5
                self.status = "يعمل"
            except Exception as e:  # تعافٍ ذاتي: أي خطأ لا يوقف الوكيل
                log.exception("cycle error")
                self.status = f"خطأ مؤقت: {str(e)[:80]}"
                memory.log_event(f"⚠️ خطأ في الدورة: {str(e)[:150]} — إعادة المحاولة بعد {backoff}ث", "warn")
                if backoff >= 80:  # أخطاء متكررة لعدة دقائق
                    notify.send("⚠️ الوكيل يواجه مشكلة", f"أخطاء متكررة منذ دقائق: {str(e)[:120]}\nالوكيل يعيد المحاولة تلقائياً.",
                                priority=4, tags=["warning"], throttle_key="cycle_error", throttle_sec=3 * 3600)
                await asyncio.sleep(backoff)
                backoff = min(300, backoff * 2)
            self.heartbeat = time.time()
            gc.collect()  # تحرير الذاكرة بعد كل دورة
            if self.restart_requested:  # تحديث: إعادة تشغيل بين الدورات (الصفقات محفوظة)
                import os
                await asyncio.sleep(1)
                os._exit(0)
            now = time.time()
            next_close = (now // CANDLE + 1) * CANDLE + 3  # 3 ثوانٍ بعد إغلاق شمعة 15 دقيقة
            await asyncio.sleep(max(1, min(settings.scan_interval_sec - (now - t0), next_close - now)))

    # ================================================================ الدورة
    async def cycle(self):
        if time.time() - self._last_universe > 6 * 3600 or not self.universe:
            uni, self.rank_info, source = await build_universe(
                self.spot, self.fut, settings.universe_size, settings.min_quote_volume)
            if "BTC/USDT" not in uni:
                uni.insert(0, "BTC/USDT")
            try:
                memes = await build_memes(self.spot, self.fut, settings.meme_slots, settings.meme_min_volume)
            except Exception as e:
                memes = []
                log.warning(f"memes: {e}")
            if memes and set(memes) != self.memes:
                memory.log_event(f"🐸 خانة العملات الميمية ({len(memes)}): {'، '.join(m.split('/')[0] for m in memes)} — "
                                 f"مخاطرة {settings.meme_risk_mult:.0%} من المعتاد، رافعة حتى x{settings.meme_max_leverage}، "
                                 f"صفقة ميمية واحدة كحد أقصى")
            self.memes = set(memes)
            uni = uni + [m for m in memes if m not in uni]
            added = [s for s in uni if s not in self.universe]
            self.universe = uni
            self._last_universe = time.time()
            names = "، ".join(s.split("/")[0] for s in uni)
            memory.log_event(f"🔭 أفضل {len(uni)} عملة حسب {source}: {names}")
            if added and len(added) < len(uni):
                memory.log_event(f"➕ عملات جديدة دخلت القائمة: {'، '.join(s.split('/')[0] for s in added)}")
            self.radar.set_symbols(uni)
            if not self._studying:
                asyncio.create_task(self.study_all())

        watch_all = set(self.universe) | {p["symbol"] for p in self.broker.positions.values()}
        watch = sorted(x for x in watch_all if self._spot_has(x))
        tick = await self.spot.fetch_tickers(watch)
        self.prices = {s: float(t["last"]) for s, t in tick.items() if t.get("last")}
        for x in watch_all - set(watch):  # عملات العقود فقط (لا توجد في Spot): سعرها من العقود
            try:
                self.prices[x] = float((await self.fut.fetch_ticker(fut_symbol(x)))["last"])
            except Exception as e:
                log.warning(f"futures-only price {x}: {e}")
        newest = max([float(t.get("timestamp") or 0) for t in tick.values()] or [0]) / 1000
        self._data_ts = newest if newest > 0 else time.time()

        rec = []
        for pos, fill, pnl, *why in await self.broker.sync(self.prices):
            self._on_closed(pos, fill, pnl, why[0] if why else "exchange_stop")
            if pos.get("_reconciled"):
                rec.append(pos)
        if rec:
            await self._rebase_equity(rec)
        if self.mode != "paper" and time.time() - self._last_protect > 50:
            self._last_protect = time.time()
            await self.protect()

        self.equity = await self.broker.equity(self.prices)
        self.detect_flows()
        if time.time() - self._last_equity_rec > 300:
            memory.record_equity(self.equity - self._flows, self.prices.get("BTC/USDT"), self.mode, bal=self.equity)
            self._last_equity_rec = time.time()
        self.maybe_daily_report()
        self.maybe_dream()
        if self.equity and memory.kv_get("risk_mode") != self.mode:
            # تغيّر الحساب (محاكاة/تجريبي/حقيقي): قيمة بداية اليوم والقمة من الحساب السابق لا معنى لها هنا
            r_ = self.risk
            r_.day_start_equity = r_.peak_equity = r_.day_base = self.equity
            r_.loss_streak = 0
            if r_.frozen and not r_.manual_freeze:
                r_.unfreeze()
            r_.save()
            memory.kv_set("risk_mode", self.mode)
            self._eq_prev = None
            self._flows = 0.0
            memory.kv_set(f"flows_{self.mode}", 0.0)
            if self._pend_entries():
                memory.log_event(f"📉 أُلغيت {len(self._pe)} أوامر دخول أذكى منتظرة بسبب تبديل الحساب")
            self._pe = {}
            memory.kv_set("entry_pending", {})
            memory.log_event(f"🔁 بداية جديدة لحساب «{self.mode}»: نقطة البداية ${self.equity:,.2f} "
                             "(لا مقارنة مع قيمة الحساب السابق)")
        reason = self.risk.on_equity(self.equity)
        if reason == "WALL":
            self._wall_alert()
        elif reason:
            await self.kill(reason, manual=False)
        self._wall_dd_check()

        await self.refresh_derivatives()
        sem = asyncio.Semaphore(3)  # تحليل 3 عملات بالتوازي فقط لتوفير الذاكرة

        async def run(sym):
            async with sem:
                try:
                    return await self.analyze_symbol(sym)
                except Exception as e:
                    log.debug(f"{sym}: {e}")
                    return []

        first = await run("BTC/USDT") if "BTC/USDT" in self.universe else []  # البيتكوين أولاً (ظل البيتكوين)
        results = [first] + await asyncio.gather(*[run(s) for s in self.universe if s != "BTC/USDT"])
        self.update_rs()
        btc = self.analysis.get("BTC/USDT", {})
        risk_off = btc.get("regime") == HIGH_RISK
        if risk_off != self.market_risk_off:
            self.market_risk_off = risk_off
            memory.log_event("🛑 BTC في حالة خطورة عالية — إيقاف الدخول وحماية المحفظة" if risk_off
                             else "✅ زال خطر السوق العام — استئناف التحليل", "warn" if risk_off else "info")
            if risk_off:
                notify.send("🛑 السوق في حالة خطر", "البيتكوين في تذبذب شديد. الوكيل أوقف الدخول في صفقات جديدة لحماية المحفظة.",
                            priority=4, tags=["rotating_light"], throttle_key="risk_off", throttle_sec=6 * 3600)

        bo = self.mood.blackout()
        bkey = f"{bo['title']}|{bo['ts']}" if bo else None
        if bkey != self._blackout_key:
            self._blackout_key = bkey
            if bo:
                when = datetime.fromtimestamp(bo["ts"], timezone.utc).strftime("%H:%M UTC")
                memory.log_event(f"📅 حدث اقتصادي مهم ({bo['title']} — {when}): إيقاف الدخول مؤقتاً حتى ساعة بعده", "warn")
                notify.send("📅 إيقاف مؤقت قبل حدث اقتصادي", f"{bo['title']} الساعة {when}\nلا صفقات جديدة من نصف ساعة قبله حتى ساعة بعده.",
                            tags=["calendar"])
            else:
                memory.log_event("📅 انتهت فترة الحدث الاقتصادي — استئناف الدخول")

        await self.manage_positions()
        await self.decide([c for r in results for c in r])
        self.ghosts.tick(self.prices, self.prices.get("BTC/USDT"))
        self.explorer.tick_all(self.prices, self._lastbars)
        for ev in self.darwin.pop_events():
            ch = "، ".join(f"{GENE_AR[k]} {ev['old'][k]}→{ev['new'][k]}" for k in ev["new"] if ev["new"][k] != ev["old"][k])
            memory.log_event(f"🧬 داروين: ترقية جيل {ev['generation']} لـ«{STRATEGY_AR[ev['strategy']]}» "
                             f"({ev['old_r']:+.2f}R → {ev['new_r']:+.2f}R): {ch}", "learn")
            notify.send(f"🧬 تطوّر استراتيجية: {STRATEGY_AR[ev['strategy']]}",
                        f"الجيل {ev['generation']}: متوسط {ev['old_r']:+.2f}R ← {ev['new_r']:+.2f}R\n{ch}", tags=["dna"])
        self.darwin.save()
        memory.kv_set("shadow", self.shadow)

    # ================================================================ التحليل
    async def analyze_symbol(self, sym):
        df15 = await ohlcv_df(self.spot, sym, settings.entry_tf, 300)
        h1 = await ohlcv_df(self.spot, sym, settings.trend_tf, 300)
        if len(df15) < 260 or len(h1) < 220:
            return []
        df15, h1 = df15.iloc[:-1], h1.iloc[:-1]  # الشموع المغلقة فقط

        base = sym.split("/")[0]
        hourly = settings.entry_tf == "1h"
        h4 = await self.get_tf(sym, "1d", 3 * 3600, 200) if hourly else await self.get_h4(sym)
        btc15 = self._btc15
        liq = self.liq.recent(sym)

        def compute():
            e15 = enrich(df15).dropna().reset_index(drop=True)
            e1 = enrich(h1).dropna().reset_index(drop=True)
            if base == "BTC":
                self._btc15 = e15
            elif btc15 is not None:
                e15 = add_btc_link(e15, btc15)
            e15 = add_rs(e15, self.rs_rank.get(base))
            e15 = add_funding(e15, self.funding.get(sym), self.oi.get(sym)).reset_index(drop=True)
            self._closes1h[base] = (e15 if hourly else e1).set_index("ts")["close"].iloc[-200:]
            reg = detect_regime(e15 if hourly else e1)  # كما في دراسة السنتين: حالة السوق من إطار الدخول
            trend_df = e1 if hourly else h4  # اتجاه 4 ساعات لفلتر الاتجاه
            ctx = {"df": e15, "htf": e1, "ttf": h4, "regime": reg, "smc": smc_mod.analyze(e15), "flow": None,
                   "base": base, "liq": liq, "mtf": mtf_dir(trend_df) if trend_df is not None else 0}
            self._lastbars[sym] = e15.iloc[-2:].copy()
            strict = run_all(ctx)
            got = {x.strategy for x in strict}
            near = [x for x in run_all({**ctx, "relax": True}) if x.strategy not in got]
            ctx["near_sides"] = [x.side for x in near]
            if sym == "BTC/USDT":
                self._btc_mtf = ctx.get("mtf", 0)
            return ctx, strict, near

        ctx, sigs, near = await asyncio.to_thread(compute)
        for sg in near:  # فرص قريبة: للتعلم فقط
            fe = features(ctx, sg)
            self._open_shadow(sym, ctx, sg, fe, None, near=True)
            if self.fresh_candle() and sym in self.prices:
                self.explorer.consider(sym, sg, ctx, self.prices[sym], self.darwin.champion(sg.strategy), True,
                                       {"features": fe, "regime": ctx["regime"]["regime"], "reasons": sg.reasons})
        self._resolve_shadows(sym, ctx["df"])
        s = ctx["smc"]
        self.analysis[sym] = {
            "symbol": sym, "price": self.prices.get(sym, float(ctx["df"]["close"].iloc[-1])),
            "regime": ctx["regime"]["regime"], "label": ctx["regime"]["label"],
            "adx": round(ctx["regime"]["adx"], 1), "phase": s["phase"], "bos": s["bos"],
            "fvg": len(s["fvgs"]), "ob": len(s["order_blocks"]),
            "rsi": round(float(ctx["df"]["rsi"].iloc[-1]), 1),
            "signals": [x.strategy for x in sigs], "learned": sym in self.pretrained,
            "rank": (self.rank_info.get(sym) or {}).get("rank"),
            "rs": self.rs_rank.get(base), "near": [x.strategy for x in near], "meme": self.is_meme(sym),
            "mtf": ctx.get("mtf", 0), "pos": self.positioning.summary(sym),
        }
        return [(sym, ctx, sg) for sg in sigs]

    # ================================================================ القرار
    async def decide(self, cands):
        sm_m, _ = self.smart.market_score()
        macro = (self.smart.sig.get("macro") or {})
        self.mood.macro = macro.get("data") or {}
        self.last_scan = {"ts": time.time(), "signals": len(cands), "coins": len(self.universe)}
        sides = collections.defaultdict(list)
        for sym, ctx, sig in cands:
            sides[sym].append(sig.side)
        open_syms = {p["symbol"] for p in self.broker.positions.values()}
        scored = []
        for sym, ctx, sig in cands:
            price = self.prices.get(sym, sig.entry)
            ctx["flow"] = await snapshot(self.spot, self.fut, sym, price, self.liq)
            apply_orderflow(sig, ctx["flow"])
            reg = ctx["regime"]["regime"]
            conf = self.learner.blended_confidence(sig, reg)
            # 🕵️ المال الكبير: يؤثر فقط بأوزان أثبتتها محكمة الأدلة
            d_ = 1 if sig.side == "long" else -1
            veto, cadj = self.smart.coin_view(sym.split("/")[0], sig.side)
            sm_adj = 0.08 * sm_m * d_ + 0.06 * cadj
            if abs(sm_adj) >= 0.01:
                conf = max(0.0, min(1.0, conf + sm_adj))
                sig.reasons.append(f"🕵️ المال الكبير {'يدعم' if sm_adj > 0 else 'يعاكس'} الصفقة")
            self.mood.smart_m = sm_m
            feats = features(ctx, sig)
            base = sym.split("/")[0]
            # 🎯 أدوات الدقة: بصمة السياق الكامل + تصحيح الثقة + الحَكَم الذكي
            same = sides[sym].count(sig.side) + 0.5 * (ctx.get("near_sides") or []).count(sig.side)
            pv = self.positioning.view(sym)
            fng = (self.mood.fng or {}).get("value")
            meta = {"conf": round(conf, 4), "cons": same, "conflict": sum(1 for x in sides[sym] if x != sig.side),
                    "mtf": (ctx.get("mtf") or 0) * d_, "top": pv.get("top", 0.0) * d_, "crowd": pv.get("crowd", 0.0) * d_,
                    "top_chg": pv.get("top_chg", 0.0) * d_, "magnet": pv.get("magnet", 0.0) * d_,
                    "macro": (macro.get("s") or 0.0) * d_,
                    "rot": (self.rotation.state.get("alt_vs_btc") or 0.0) * d_ * (0 if base == "BTC" else 1),
                    "smart": sm_m * d_, "fng": ((fng - 50) / 50 * d_) if fng is not None else 0.0,
                    "sess": session_of(time.time()), "hour": datetime.now(timezone.utc).hour}
            conf, cnote_ = self.precision.calibrate(conf)
            if cnote_:
                sig.reasons.append(cnote_)
            s_mult, s_adj, s_note = self.precision.session_adj()
            r_adj, r_note = self.rotation.adjust(base, sig.side)
            conf = max(0.0, min(1.0, conf + s_adj + r_adj))
            for n_ in (s_note, r_note):
                if n_:
                    sig.reasons.append(n_)
            ml_p, ml_adj, ml_note = self.precision.predict(feats, meta, sig.strategy, sig.side, sig.rr, time.time())
            if ml_note:
                conf = max(0.0, min(1.0, conf + ml_adj))
                sig.reasons.append(ml_note)
            meta["ml"] = ml_p
            ctx["meta"], ctx["pos"] = meta, pv
            allowed, why, pstats = memory.check_pattern(sig.strategy, sig.side, feats)
            meta["mem"] = 1 if allowed else 0
            if not allowed and not self.precision.memory_veto_on():
                allowed, why = True, why + " — لكن فلتر الذاكرة لم يثبت فائدته فتم تجاوزه"
            cn = deliberate(sig, ctx, conf, self.risk, pstats, self.mood, sym.split("/")[0])
            # 🔬 لكل فرصة: أي القواعد كانت ستمنعها؟ (الصفقة الظلية تكشف لاحقاً هل المنع كان صحيحاً)
            trend_blk = (sig.side == "long" and (self._btc_mtf == -1 or ctx.get("mtf") == -1)) or \
                        (sig.side == "short" and self._btc_mtf == 1 and ctx.get("mtf") == 1)
            g_ = self.darwin.champion(sig.strategy)
            dist_ = abs(sig.entry - sig.stop) * g_["stop"]
            cost_ = 2 * (settings.fee_rate + settings.slippage) * sig.entry / dist_ if dist_ else 1.0
            meta["blk"] = [k for k, v in {"conf": conf < settings.min_confidence, "mem": meta["mem"] == 0,
                                          "council": not cn["approved"], "trend": trend_blk,
                                          "cost": cost_ > settings.max_cost_r,
                                          "gate": self.gate_status(sig.strategy, self.is_meme(sym)) != "approved",
                                          "darwin": not accepts(g_, metrics(ctx, sig))}.items() if v]
            self._open_shadow(sym, ctx, sig, feats, cn, meta=meta)
            self.analysis[sym]["last_decision"] = {"strategy": STRATEGY_AR[sig.strategy], "side": sig.side,
                                                   "conf": round(conf, 2), "memory": why, "allowed": allowed,
                                                   "council": cn["yes"], "votes": [v["icon"] + ("✓" if v["vote"] else "✗") for v in cn["votes"]],
                                                   "ml": round(ml_p, 2) if ml_p is not None else None}
            if sym in self.pretrained and allowed and self.fresh_candle() and accepts(self.darwin.champion(sig.strategy), metrics(ctx, sig)):
                self.ghosts.consider(sym, sig, conf, cn["yes"], price, float(ctx["df"]["atr"].iloc[-1]),
                                     self.darwin.champion(sig.strategy), self.market_risk_off,
                                     self.mood.blackout(), self.prices, meme=self.is_meme(sym),
                                     spot_only=not has_futures(self.fut, sym))
            if self.fresh_candle():  # المستكشف يدخل حتى ما رفضه المجلس أو الذاكرة — ليتعلم منه
                self.explorer.consider(sym, sig, ctx, price, self.darwin.champion(sig.strategy), False,
                                       {"features": feats, "regime": ctx["regime"]["regime"], "council": cn,
                                        "reasons": sig.reasons + [why], "meta": meta})
            if not allowed:
                self._throttled(f"mem_{sym}_{sig.strategy}", 3600, f"🧠 رفض {sym} {STRATEGY_AR[sig.strategy]}: {why}")
                self._block("memory")
                continue
            meme = self.is_meme(sym)
            if veto and conf >= settings.min_confidence:
                self._block("unlock")
                self._throttled(f"unlock_{sym}", 6 * 3600, f"🔓 تجاوز شراء {sym}: {veto} — حماية من ضغط البيع")
                continue
            if conf >= settings.min_confidence and sym not in open_syms:
                fx = None
                if trend_blk and self.precision.filter_on("trend"):
                    fx = ("trend", f"🧭 تجاوز {'شراء' if sig.side == 'long' else 'بيع'} {sym}: عكس اتجاه 4 ساعات "
                                   f"{'للبيتكوين' if self._btc_mtf == (-1 if sig.side == 'long' else 1) else 'للعملة'}")
                elif self.precision.drift_blocked(sig.strategy):
                    fx = ("drift", f"🚨 {STRATEGY_AR[sig.strategy]} تحت الإنذار المبكر (أداء متدهور) — لا مال حقيقي 48 ساعة")
                elif self.autopsy.has_fix(sig.strategy, "against_trend") and meta["mtf"] == -1:
                    fx = ("mtf", f"🧭 تجاوز {sym}: {STRATEGY_AR[sig.strategy]} تعاكس اتجاه 4 ساعات (علاج تلقائي من تشريح الخسائر)")
                elif self.autopsy.has_fix(sig.strategy, "fake_breakout") and float(ctx["df"]["vol_z"].iloc[-1] or 0) < 0.5:
                    fx = ("volconfirm", f"💥 تجاوز {sym}: اختراق بلا حجم كافٍ (علاج تلقائي من تشريح الخسائر)")
                if fx:
                    self._block(fx[0])
                    self._throttled(f"fx_{fx[0]}_{sym}_{sig.strategy}", 3600, fx[1])
                    continue
            gst = self.gate_status(sig.strategy, meme)
            champ = self.darwin.champion(sig.strategy)
            if conf < settings.min_confidence:
                self._block("confidence")
            if conf >= settings.min_confidence and sym not in open_syms and gst != "approved":
                self._block("gate")
                g_ = (self.gate_meme if meme else self.gate).get(sig.strategy, {})
                self._throttled(f"gate_{sig.strategy}_{meme}", 6 * 3600,
                                f"🛡️ {STRATEGY_AR[sig.strategy]}: فرصة في {sym} لكن الاستراتيجية لم تُعتمد بعد"
                                f"{' للعملات الميمية' if meme else ''} ({g_.get('reason', 'تحت الاختبار')}) — تُسجَّل للتعلم فقط")
                continue
            if conf >= settings.min_confidence and sym not in open_syms and not accepts(champ, metrics(ctx, sig)):
                self._block("darwin")
                self._throttled(f"dw_{sym}_{sig.strategy}", 3600,
                                f"🧬 فلتر داروين تجاوز {sym} ({STRATEGY_AR[sig.strategy]}): الإشارة لا تحقق شروط الدخول المتطورة")
                continue
            if conf >= settings.min_confidence and sym not in open_syms:
                if not cn["approved"] and self.precision.filter_on("council"):
                    self._block("council")
                    no = [v for v in cn["votes"] if not v["vote"]]
                    key = f"council_{sym}_{sig.strategy}"
                    if time.time() - self._skip_log.get(key, 0) > 3600:
                        self._skip_log[key] = time.time()
                        memory.log_event(f"🏛️ المجلس رفض {sym} ({STRATEGY_AR[sig.strategy]}) {cn['yes']}/3 — "
                                         + " | ".join(f"{v['icon']} {v['name']}: {v['reason']}" for v in no))
                    continue
                scored.append((conf * min(sig.rr, 3), conf, sym, ctx, sig, feats, why, cn, meta, s_mult))

        if time.time() - self._last_gate_check > 3600:
            self._last_gate_check = time.time()
            for st_, what in study.live_redemption(self.gate, self.mode):
                g_ = self.gate[st_]
                memory.log_event(f"🛡️ «{STRATEGY_AR[st_]}»: {g_['reason']}", "learn")
                if what == "approved":
                    notify.send("🛡️ استراتيجية جديدة معتمدة", f"«{STRATEGY_AR[st_]}» أثبتت نفسها حياً بدليل قوي.", tags=["shield"])
            memory.kv_set("gate", self.gate)
        if (not self.running or self.risk.frozen or self.market_risk_off or self.pretrain_status == "pending"
                or self.mood.blackout() or self.data_stale()):
            return
        if not self.fresh_candle():
            return  # الدخول فقط فور إغلاق الشمعة — كما في الاختبار التاريخي
        scored.sort(key=lambda x: -x[0])
        for _, conf, sym, ctx, sig, feats, why, cn, meta, s_mult in scored:
            slots = settings.max_open_positions - len(self.broker.positions)
            if slots <= 0:
                self._block("slots")
                break
            if sym in {p["symbol"] for p in self.broker.positions.values()}:
                continue
            if sym not in self.pretrained:
                continue  # لا يتداول عملة قبل دراسة تاريخها
            if self.is_meme(sym):
                n_meme = sum(1 for p in self.broker.positions.values() if self.is_meme(p["symbol"]))
                if n_meme >= settings.meme_max_positions:
                    self._block("meme")
                    continue  # صفقة ميمية واحدة كحد أقصى
            if sig.side == "short" and not has_futures(self.fut, sym):
                continue  # لا يوجد عقد Futures مطابق => شراء فقط
            ok, cmult, cnote = self.correlation_check(sym, sig.side)
            if not ok:
                self._block("corr")
                self._throttled(f"corr_{sym}", 3600, f"🔗 تجاوز {sym}: {cnote}")
                continue
            k_mult, k_note = self.precision.consensus_mult(meta["cons"], meta["conflict"])
            notes = [x for x in (cnote, k_note, self.precision.session_adj()[2] if s_mult != 1 else "") if x]
            await self.open_position(sym, ctx, sig, conf, feats, why, slots, cn, cmult * k_mult * s_mult, " · ".join(notes), meta)

    def correlation_check(self, sym, side):
        """
        سقف الارتباط: صفقتان في نفس الاتجاه على عملات تتحرك معاً = مخاطرة واحدة مضاعفة.
        ارتباط > 0.7 مع صفقتين مفتوحتين بنفس الاتجاه => رفض. مع صفقة واحدة => حجم ×0.6.
        """
        base = sym.split("/")[0]
        a = self._closes1h.get(base)
        if a is None or len(a) < 60:
            return True, 1.0, ""
        ra = a.pct_change()
        hits = []
        for p in self.broker.positions.values():
            if p["side"] != side or p["symbol"] == sym:
                continue
            b = self._closes1h.get(p["symbol"].split("/")[0])
            if b is None:
                continue
            rb = b.pct_change()
            j = ra.to_frame("a").join(rb.to_frame("b"), how="inner").dropna().iloc[-168:]
            if len(j) < 48:
                continue
            c = float(j["a"].corr(j["b"]))
            if c > 0.7:
                hits.append((p["symbol"].split("/")[0], c))
        if len(hits) >= 2:
            return False, 0.0, "مرتبطة بقوة مع " + "، ".join(f"{h} ({c:.2f})" for h, c in hits) + " بنفس الاتجاه"
        if len(hits) == 1:
            return True, 0.6, f"🔗 حجم ×0.6: مرتبطة مع {hits[0][0]} ({hits[0][1]:.2f}) المفتوحة بنفس الاتجاه"
        return True, 1.0, ""

    def edge_multiplier(self, strategy, regime):
        """التحجيم بالأدلة: الاستراتيجية ذات الأداء المثبت تأخذ حجماً أكبر (0.6–1.4) ضمن سقف المخاطرة."""
        with self.learner.lock:
            arm = dict(self.learner.arms.get(f"{strategy}|{regime}", {}))
        if arm.get("n", 0) < 20:
            return 1.0, ""
        score = self.learner.score(strategy, regime, sample=False)
        m = max(0.6, min(1.4, 0.5 + score))
        if abs(m - 1) < 0.05:
            return 1.0, ""
        return m, f"📏 حجم ×{m:.2f} بناءً على أداء {'مثبت' if m > 1 else 'ضعيف'} للاستراتيجية في هذه الحالة"

    async def open_position(self, sym, ctx, sig, conf, feats, why, slots, cn=None, cmult=1.0, cnote="", meta=None):
        if not hasattr(self, "_open_lock"):
            self._open_lock = asyncio.Lock()
        async with self._open_lock:  # حماية إضافية: لا صفقتين على نفس العملة أبداً
            if any(p["symbol"] == sym for p in self.broker.positions.values()):
                return
            await self._open_position(sym, ctx, sig, conf, feats, why, slots, cn, cmult, cnote, meta)

    async def _open_position(self, sym, ctx, sig, conf, feats, why, slots, cn=None, cmult=1.0, cnote="", meta=None):
        if sym in self._pend_entries():
            return  # ينتظر دخولاً أذكى على نفس العملة
        lim = self.limits()
        if lim["agent_max_day"] and self._agent_today() >= lim["agent_max_day"]:
            self._throttled("agent_day_cap", 3600, f"🚦 بلغ الوكيل حده اليومي ({lim['agent_max_day']} صفقات جديدة اليوم) — يستأنف غداً")
            return
        if len(self.broker.positions) + len(self._pend_entries()) >= settings.max_open_positions:
            return
        price = self.prices.get(sym, sig.entry)
        # إعادة حساب الوقف والهدف على السعر الحالي بنفس المسافات، ثم تطبيق جينات داروين للبطل
        genome = self.darwin.champion(sig.strategy)
        risk0 = abs(sig.entry - sig.stop)
        rr0 = abs(sig.target - sig.entry) / risk0 if risk0 else 0
        d = 1 if sig.side == "long" else -1
        dist = risk0 * genome["stop"]
        atr = float(ctx["df"]["atr"].iloc[-1])
        wide = ""
        if self.autopsy.has_fix(sig.strategy, "tight_stop") and dist < 1.2 * atr:
            dist, wide = 1.2 * atr, "📏 وقف أوسع (علاج تلقائي من تشريح الخسائر) بنفس المخاطرة"
        sig.entry, sig.stop, sig.target = price, price - d * dist, price + d * dist * rr0 * genome["rr"]
        open_notional = sum(p["notional"] for p in self.broker.positions.values())
        meme = self.is_meme(sym)
        base_ = sym.split("/")[0]
        spot_only = not has_futures(self.fut, sym) or self.futures_empty() or meme or base_ in MEME_BASES
        if self.mode == "testnet":  # بعض العملات غير موجودة في الحساب التجريبي
            bm, fm = getattr(self.broker.spot, "markets", None) or {}, getattr(self.broker.fut, "markets", None) or {}
            if bm and sym not in bm:
                self._throttled(f"nodemo_{sym}", 6 * 3600, f"ℹ️ {sym} غير متاحة في حساب Binance التجريبي — تجاوز")
                return
            if fm and fut_symbol(sym) not in fm:
                spot_only = True
        emult, enote = self.edge_multiplier(sig.strategy, ctx["regime"]["regime"])
        if (self.gate.get(sig.strategy) or {}).get("probation"):
            emult *= 0.5
            enote = (enote + " · " if enote else "") + "🔬 استراتيجية تحت المراقبة: نصف الحجم"
        sf = self.safe_factor()
        mx = getattr(self.mood, "macro", None) or {}
        if mx.get("extreme"):
            sf *= 0.5
        sz = self.risk.size(self.equity, price, sig.stop, conf, atr / price, open_notional, slots, meme=meme,
                            mult=emult * cmult * sf)
        if not sz or sz["notional"] < 6:
            return
        if spot_only:
            if sig.side == "short":
                return
            free = self.equity - sum(p["notional"] / p["leverage"] for p in self.broker.positions.values())
            cap = min(sz["notional"], free * 0.95)  # Spot بلا رافعة
            if cap < 6:
                return
            k = cap / sz["notional"]
            sz = dict(sz, qty=sz["qty"] * k, notional=cap, leverage=1, risk_usd=sz["risk_usd"] * k, margin=cap)
            market = "spot"
        else:
            market = "futures" if (sig.side == "short" or sz["leverage"] > 1 or conf >= 0.72) else "spot"
        market, sz = self._fit_min_notional(sym, market, sig, sz, price, meme)
        if not sz:
            return
        cost_r = 2 * (fee_for(market) + settings.slippage + self.hidden_cost()) * price / dist if dist else 1.0
        if cost_r > settings.max_cost_r and self.precision.filter_on("cost"):  # 💸 الوقف قريب جداً: العمولة وحدها تأكل جزءاً كبيراً من المخاطرة
            self._block("cost")
            self._throttled(f"cost_{sym}", 3600, f"💸 تجاوز {sym}: التكاليف {cost_r:.0%} من المخاطرة ({market}) — أكثر من المسموح")
            return
        pos = {"symbol": sym, "market": market, "side": sig.side, "qty": sz["qty"], "leverage": sz["leverage"],
               "stop": sig.stop, "init_stop": sig.stop, "target": sig.target, "atr": atr,
               "strategy": sig.strategy, "regime": ctx["regime"]["regime"], "features": feats,
               "reasons": sig.reasons + [why] + [x for x in (enote, cnote, wide, "🌍 اضطراب عالمي: نصف الحجم" if mx.get("extreme") else "",
                                                           "🐢 الوضع الآمن: نصف الحجم" if self.safe_factor() < 1 else "") if x],
               "risk_usd": sz["risk_usd"], "conf": conf,
               "genome": genome, "council": cn, "meme": meme, "meta": meta or {}}
        # 📉 الدخول الأذكى: انتظار ارتداد صغير بدل مطاردة السعر (الإشارات القوية جداً تدخل فوراً)
        pref = entrylab.pref_price(price, sig.stop, atr, sig.side)
        self._entry_lab_add(sym, sig, price, pref)
        if self.smart_entry_on() and conf < 0.72 and abs(price - pref) > price * 0.0005:
            pend = self._pend_entries()
            pend[sym] = {"pos": pos, "pref": pref, "price": price, "created": time.time(), "mode": self.mode,
                         "exp": time.time() + entrylab.WAIT_BARS * 3600,
                         "run": price + d * entrylab.RUNAWAY * dist, "side": sig.side}
            memory.kv_set("entry_pending", pend)
            memory.log_event(f"📉 دخول أذكى {sym} ({STRATEGY_AR[sig.strategy]}): بدل الشراء الآن عند {price:.6g} "
                             f"ينتظر {pref:.6g} حتى {entrylab.WAIT_BARS} ساعات — يُلغى إن هرب السعر أو لمس الوقف", "trade")
            return
        try:
            if self.mode == "paper":
                fill, fee_rate = None, None
                if market == "futures" and settings.limit_entries:
                    fill, fee_rate = await self._paper_limit(sym, sig.side, price)
                pos = await self.broker.open(pos, price, fill=fill, fee_rate=fee_rate)
                execution.record_fill(self.mode, "maker" if fill else "taker", price, pos["entry"], sig.side, pos["notional"])
            else:
                pos = await self.broker.open(pos, price)
                ex_ = pos.get("exec") or {}
                execution.record_fill(self.mode, "maker" if ex_.get("maker_qty", 0) > ex_.get("taker_qty", 0) else "taker",
                                      price, pos["entry"], sig.side, pos["notional"])
        except Exception as e:
            memory.log_event(f"❌ فشل فتح {sym}: {e}", "warn")
            return
        side_ar = "شراء" if sig.side == "long" else "بيع"
        self._agent_count()
        memory.log_event(
            f"📈 فتح {side_ar} {sym} ({market} x{pos['leverage']}) | {STRATEGY_AR[sig.strategy]} | "
            f"ثقة {conf:.0%} | مخاطرة {sz['risk_pct']:.1%} | الأسباب: {'، '.join(sig.reasons[:4])}", "trade")
        notify.send(f"📈 {side_ar} {sym.split('/')[0]} ({market} x{pos['leverage']})",
                    f"{STRATEGY_AR[sig.strategy]} · ثقة {conf:.0%}\nدخول {pos['entry']:.6g} · وقف {pos['stop']:.6g} · هدف {pos['target']:.6g}\n"
                    f"المخاطرة: {pos['risk_usd']:.2f}$\n" + "، ".join(sig.reasons[:3]), tags=["chart_with_upwards_trend"])

    async def _paper_limit(self, sym, side, price):
        """محاكاة واقعية لأمر Limit: يُنفذ فقط إذا لمس السعر الحي مستوى الأمر خلال مهلة الانتظار."""
        d = 1 if side == "long" else -1
        limit = price * (1 - d * 0.0002)  # داخل أفضل عرض/طلب تقريباً
        t0 = time.time()
        while time.time() - t0 < settings.limit_wait_sec:
            await asyncio.sleep(1)
            p = self.prices.get(sym)
            if p and ((d == 1 and p <= limit) or (d == -1 and p >= limit)):
                return limit, settings.maker_fee
        return None, None

    # ================================================================ الحد الأدنى للصفقة في Binance
    def _min_cost(self, sym, market):
        ex, s = (self.fut, fut_symbol(sym)) if market == "futures" else (self.spot, sym)
        m = (getattr(ex, "markets", None) or {}).get(s) or {}
        lim = ((m.get("limits") or {}).get("cost") or {}).get("min")
        if not lim:
            for f in (m.get("info") or {}).get("filters", []) or []:
                if f.get("filterType") in ("MIN_NOTIONAL", "NOTIONAL"):
                    lim = float(f.get("notional") or f.get("minNotional") or 0)
        return float(lim or 5) * 1.05  # هامش أمان 5%

    def _fit_min_notional(self, sym, market, sig, sz, price, meme=False):
        """
        رأس المال الصغير: بعض العقود تشترط قيمة دنيا كبيرة للصفقة.
        1) يجرب السوق الآخر (Spot) إن كان ممكناً. 2) يرفع الحجم للحد الأدنى فقط إذا بقيت المخاطرة ضمن الحد الأقصى.
        3) وإلا يتجاوز الفرصة ويسجّل السبب.
        """
        need = self._min_cost(sym, market)
        if sz["notional"] >= need:
            return market, sz
        if market == "futures" and sig.side == "long" and sz["leverage"] == 1 and self._spot_has(sym):
            need_spot = self._min_cost(sym, "spot")
            if sz["notional"] >= need_spot:
                return "spot", sz
        scale = need / sz["notional"]
        new_risk = sz["risk_usd"] * scale
        free = self.equity - sum(p["notional"] / p["leverage"] for p in self.broker.positions.values())
        cap = settings.risk_max * (settings.meme_risk_mult if meme else 1.0)
        if new_risk <= self.equity * cap and need / sz["leverage"] <= free * 0.95:
            sz = dict(sz, qty=sz["qty"] * scale, notional=need, risk_usd=new_risk, margin=need / sz["leverage"],
                      risk_pct=new_risk / self.equity)
            return market, sz
        self.blocks.append((time.time(), "min_notional"))
        key = f"minskip_{sym}_{market}"
        if time.time() - self._skip_log.get(key, 0) > 6 * 3600:
            self._skip_log[key] = time.time()
            memory.log_event(f"💡 تجاوز {sym} ({market}): الحد الأدنى للصفقة في Binance {need:.0f}$ "
                             f"يتطلب مخاطرة {new_risk / max(self.equity, 1e-9):.1%} — أعلى من الحد المسموح {cap:.0%}")
        return market, None

    # ================================================================ إدارة الصفقات
    # ================================================================ الوضع الآمن
    def safe_mode(self):
        sm = memory.kv_get("safe_mode") or {}
        if sm.get("until", 0) > time.time():
            return sm
        return None

    def safe_factor(self):
        sm = self.safe_mode()
        return sm.get("factor", 0.5) if sm else 1.0

    # ================================================================ لماذا لا يتداول؟
    BLOCK_AR = {"gate": "🛡️ فرص من استراتيجيات لم تجتز الاختبار المخفي بعد", "council": "🏛️ المجلس رفضها",
                "darwin": "🧬 لا تحقق شروط الدخول المتطورة (داروين)", "memory": "🧠 تشبه أنماطاً خسرت سابقاً",
                "corr": "🔗 مرتبطة بقوة بصفقات مفتوحة", "meme": "🐸 الحد الأقصى للعملات الميمية",
                "slots": "📦 كل خانات الصفقات ممتلئة", "min_notional": "💡 الحد الأدنى لـ Binance يتطلب مخاطرة أكبر",
                "confidence": "📉 ثقة أقل من المطلوب", "unlock": "🔓 فتح عملات قريب (حماية)",
                "drift": "🚨 استراتيجية تحت الإنذار المبكر", "mtf": "🧭 عكس اتجاه 4 ساعات (علاج تلقائي)",
                "volconfirm": "💥 اختراق بلا حجم كافٍ (علاج تلقائي)",
                "trend": "🧭 عكس اتجاه السوق (4 ساعات)", "cost": "💸 التكاليف تأكل الربح (وقف قريب جداً)"}

    # ================================================================ 🧱 جدار المخاطرة
    STALE_SEC = 300

    def data_stale(self):
        """بيانات الأسعار متأخرة/معطلة => لا صفقات جديدة."""
        ts = getattr(self, "_data_ts", None)
        return ts is not None and time.time() - ts > self.STALE_SEC

    def _wall_alert(self):
        memory.log_event(f"🧱 جدار المخاطرة: {self.risk.frozen_reason}", "warn")
        notify.send("🧱 جدار المخاطرة", self.risk.frozen_reason + "\nالصفقات المفتوحة تبقى محمية بوقفها.",
                    priority=4, tags=["bricks"])

    def _wall_dd_limit(self):
        """حد التراجع الكلي = 1.5× أسوأ تراجع متوقع (مونت كارلو 95%) — بين 10% و35%."""
        if time.time() - getattr(self, "_mc_t", 0) > 3600:
            self._mc_t = time.time()
            try:
                mc = performance.monte_carlo(self.mode, n_paths=500)
                self._mc_ref = mc.get("dd_p95") if mc.get("ready") else None
            except Exception:
                self._mc_ref = None
        ref = getattr(self, "_mc_ref", None) or 0.15
        from .risk import WALL_DD_MULT
        return min(0.35, max(0.10, WALL_DD_MULT * ref)), ref

    def _wall_dd_check(self):
        if self.risk.frozen or self.equity <= 0:
            return
        lim, ref = self._wall_dd_limit()
        dd = self.risk.total_dd(self.equity)
        if dd >= lim:
            self.risk.freeze(f"🧱 التراجع الكلي {dd:.1%} من القمة تجاوز {lim:.0%} (1.5× أسوأ تراجع متوقع {ref:.0%}) — "
                             "متوقف حتى تأذن (زر رفع التجميد أو أمر «تشغيل» في البوت)", manual=True)
            memory.log_event(self.risk.frozen_reason, "error")
            notify.send("🧱 توقف الوكيل: تراجع كبير", self.risk.frozen_reason, priority=5, tags=["rotating_light"])

    def why_not(self):
        items = []
        add = lambda icon, text, level="info": items.append({"icon": icon, "text": text, "level": level})
        if self.data_stale():
            add("📡", f"بيانات الأسعار متأخرة منذ {int(time.time() - self._data_ts)} ثانية — لا صفقات جديدة حتى تعود", "stop")
        if not self.running:
            add("⏸️", "الدخول في صفقات جديدة متوقف يدوياً (زر التشغيل في الإعدادات)", "stop")
        if self.risk.frozen:
            add("🚨", f"التداول مجمّد: {self.risk.frozen_reason}", "stop")
        if self.pretrain_status != "done" and not self.pretrained:
            add("📚", "يدرس تاريخ العملات قبل أول صفقة", "wait")
        if self.market_risk_off:
            add("🛑", "البيتكوين في حالة خطورة عالية — حماية المحفظة", "stop")
        bo = self.mood.blackout()
        if bo:
            add("📅", f"حدث اقتصادي مهم ({bo['title']}) — لا دخول حتى ساعة بعده", "wait")
        sm = self.safe_mode()
        if sm:
            add("🐢", f"الوضع الآمن مفعّل (نصف الحجم) حتى {datetime.fromtimestamp(sm['until'], timezone.utc).strftime('%d/%m %H:%M')} UTC", "info")
        if self.broker and len(self.broker.positions) >= settings.max_open_positions:
            add("📦", f"كل الخانات ممتلئة ({settings.max_open_positions} صفقات) — ينتظر إغلاق إحداها", "wait")
        if not self.fresh_candle():
            nx = int(CANDLE - time.time() % CANDLE)
            add("🕯️", f"يدخل فقط فور إغلاق الشمعة — التحليل التالي بعد {nx // 60}:{nx % 60:02d}", "info")
        ce = getattr(self.broker, "last_cond_error", None)
        if ce and time.time() - ce["ts"] < 86400:
            add("⛔", "Binance يرفض أوامر وقف الخسارة على العقود، فيغلق الوكيل الصفقة فوراً للحماية. رد Binance: "
                      + " | ".join(ce["errors"])[:400], "warn")
        if self.futures_empty():
            add("📭", "محفظة العقود (Futures) على Binance فارغة — الوكيل يدخل صفقات شراء Spot فقط ولا يستطيع البيع على المكشوف. "
                      "لتفعيل العقود: حوّل جزءاً من رصيد USDT إلى محفظة Futures في Binance", "info")
        ls = self.last_scan
        if ls["ts"]:
            add("🔎", f"آخر تحليل: {ls['signals']} فرصة من {ls['coins']} عملة", "info")
        cut = time.time() - 3600
        cnt = collections.Counter(k for t, k in self.blocks if t >= cut)
        for k, n in cnt.most_common(5):
            add("•", f"{self.BLOCK_AR.get(k, k)}: {n} مرة خلال الساعة", "filter")
        blocking = [i for i in items if i["level"] in ("stop", "wait")]
        if not blocking and not cnt and ls["signals"] == 0:
            add("😌", "لا توجد فرصة تستوفي الشروط الآن — الانتظار جزء من الانضباط", "ok")
        last = memory.recent_trades(1)
        opened = max([p["opened"] for p in (self.broker.positions.values() if self.broker else [])] or [0])
        last_ts = max(opened, last[0]["closed"] if last else 0) or None
        return {"blocked": bool(blocking), "items": items, "last_trade": last_ts,
                "open": len(self.broker.positions) if self.broker else 0}

    # ================================================================ مؤشر الصحة
    def health(self):
        parts = []
        def part(name, ok, w, note=""):
            parts.append({"name": name, "ok": bool(ok), "w": w, "note": note})
        part("حلقة الوكيل تعمل", time.time() - self.heartbeat < 300, 25)
        mem = memory_usage()
        part("ذاكرة السيرفر", mem.get("available_mb", 999) > 150, 15, f"{mem.get('available_mb', '—')} MB متاحة")
        part("البث المباشر", self.radar.connected and time.time() - self.radar.last_msg < 60, 15)
        errs = sum(1 for e in memory.events(200) if e["level"] in ("warn", "error") and e["ts"] > time.time() - 3600
                   and "خطأ في الدورة" in e["msg"])
        part("الاتصال بـ Binance", errs < 3, 15, f"{errs} أخطاء خلال الساعة" if errs else "")
        part("مصادر الأخبار والمزاج", self.mood.fng is not None and len(self.mood.news) > 0, 10)
        part("بيانات الخيارات", bool(self.onchain.options), 5)
        last_bk = memory.kv_get("backup_day")
        part("نسخة احتياطية حديثة", bool(last_bk), 5, last_bk or "لا توجد بعد")
        part("المراقب الخارجي مربوط", bool(memory.kv_get("hc_url")), 5)
        part("دراسة التاريخ مكتملة", bool(self.study.get("finished")), 5)
        score = sum(p["w"] for p in parts if p["ok"])
        return {"score": score, "parts": parts}

    def futures_empty(self):
        """محفظة العقود على Binance فارغة => صفقات شراء Spot فقط (لا بيع على المكشوف ولا رافعة)."""
        fb = getattr(self.broker, "fut_balance", None)
        if time.time() < getattr(self, "_fut_block_until", 0):  # أوامر الوقف على العقود تفشل => Spot فقط مؤقتاً
            return True
        return self.mode != "paper" and fb is not None and fb < 10

    def _block(self, k):
        """يُحسب الرفض فقط عند لحظة الدخول الفعلية (بعد إغلاق الشمعة) — لا تكرار كل دقيقة."""
        if self.fresh_candle():
            self.blocks.append((time.time(), k))

    def fresh_candle(self):
        return (time.time() % CANDLE) <= FRESH_WINDOW

    async def manage_positions(self):
        for pos in list(self.broker.positions.values()):
            p = self.prices.get(pos["symbol"])
            if not p or pos["id"] in self._busy:
                continue
            self._busy.add(pos["id"])
            try:
                await self.manage_one(pos, p, full=True)
            finally:
                self._busy.discard(pos["id"])

    # ================================================================ متابعة لحظية
    def on_tick(self, base, price):
        """كل صفقة تُنفَّذ على Binance تصل هنا (بث مباشر). يُفحص فقط ما فيه صفقة مفتوحة."""
        sym = f"{base}/USDT"
        self.prices[sym] = price
        self.ticks["n"] += 1
        self.ticks["last"] = time.time()
        self.ghosts.on_tick(sym, price)
        self.explorer.on_tick(sym, price)
        if not self.broker:
            return
        for pos in list(self.broker.positions.values()):
            if pos["symbol"] != sym or pos["id"] in self._busy:
                continue
            long = pos["side"] == "long"
            hit = (price <= pos["stop"] or price >= pos["target"]) if long else (price >= pos["stop"] or price <= pos["target"])
            new_best = price > pos["best"] if long else price < pos["best"]
            if hit or new_best:
                self._busy.add(pos["id"])
                asyncio.get_running_loop().create_task(self._tick_manage(pos, price))

    async def _tick_manage(self, pos, price):
        try:
            if pos["id"] in self.broker.positions:
                self.ticks["actions"] += 1
                await self.manage_one(pos, price, full=False)
        finally:
            self._busy.discard(pos["id"])

    async def manage_one(self, pos, p, full=True):
        """full=False: فحص لحظي (الوقف، الهدف، الوقف المتحرك). full=True: أيضاً الخروج الزمني وتغيّر حالة السوق."""
        long = pos["side"] == "long"
        hit_stop = p <= pos["stop"] if long else p >= pos["stop"]
        hit_tgt = p >= pos["target"] if long else p <= pos["target"]
        paper = self.mode == "paper"  # في المحاكاة: التنفيذ عند مستوى الأمر كما يحدث على المنصة
        if hit_stop:
            moved = abs(pos["stop"] - pos["init_stop"]) > 1e-12
            why = "breakeven" if pos.get("partial") and abs(pos["stop"] - pos["entry"]) < 1e-12 else "trailing" if moved else "stop"
            await self._close(pos, pos["stop"] if paper else p, why)
            return
        if hit_tgt:
            await self._close(pos, pos["target"] if paper else p, "target")
            return
        risk = abs(pos["entry"] - pos["init_stop"])
        atr = pos["atr"]
        pos["best"] = max(pos["best"], p) if long else min(pos["best"], p)
        gain = (pos["best"] - pos["entry"]) if long else (pos["entry"] - pos["best"])
        g = {**{"trail": 1.5, "be": 1.0, "pg": 2.0, "pg_sig": 2.0, "tp1": 2.0, "gb": 1.0}, **(pos.get("genome") or {})}
        if pos.get("strategy") == "telegram" and ((pos.get("meta") or {}).get("tg_ladder") or (pos.get("meta") or {}).get("tg_rule") == 2):
            await self._tg_ladder(pos, p)  # 🎯 جزء عند كل هدف من أهداف القناة + نقل الوقف بذكاء
        # 💰 جني ربح جزئي (لحظي)
        if exits.tp1_on(g) and not pos.get("partial") and risk and ((p - pos["entry"]) if long else (pos["entry"] - p)) >= g["tp1"] * risk:
            if await self._partial(pos, p, g["tp1"]):
                return
        if gain >= g["be"] * risk and (self.exit_audit.on("trailing") or pos.get("partial")):  # وقف متحرك وفق جينات داروين
            trail = g["trail"] * atr * (0.67 if gain >= 2 * risk else 1.0)
            ns = max(pos["entry"], pos["best"] - trail) if long else min(pos["entry"], pos["best"] + trail)
            step = 0.1 * atr if paper else 0.25 * atr  # على المنصة: تحديث أقل تكراراً لتجنب إغراق Binance بالأوامر
            better = ns > pos["stop"] + step if long else ns < pos["stop"] - step
            if better and (paper or time.time() - pos.get("_stop_t", 0) > 10):
                pos["_stop_t"] = time.time()
                await self.broker.update_stop(pos, ns)
        if not full:
            return
        # 🛡️ حارس الأرباح + 📉 قاعدة إرجاع الربح: تُفحص مرة لكل شمعة 15د مغلقة
        bars = self._lastbars.get(pos["symbol"])
        if bars is not None and len(bars) >= 2 and risk and bars["ts"].iloc[-1] != pos.get("_bar_ts"):
            pos["_bar_ts"] = int(bars["ts"].iloc[-1])
            bar, prev = bars.iloc[-1], bars.iloc[-2]
            d = 1 if long else -1
            r_close = (bar["close"] - pos["entry"]) * d / risk
            peak = gain / risk
            if exits.gb_on(g) and self.exit_audit.on("giveback") and peak >= exits.GB_ARM_R and r_close < peak * (1 - g["gb"]):
                memory.log_event(f"📉 {pos['symbol']}: أعادت الصفقة أكثر من {g['gb']:.0%} من أعلى ربح "
                                 f"(+{peak:.2f}R ← {r_close:+.2f}R) — إغلاق لحماية الباقي", "trade")
                await self._close(pos, p, "giveback")
                return
            if exits.pg_on(g) and self.exit_audit.on("guard") and peak >= g["pg"] and r_close > exits.PG_FLOOR:
                try:
                    flow = await snapshot(self.spot, self.fut, pos["symbol"], p, self.liq)
                except Exception:
                    flow = None
                n, why = exits.warnings(bar, prev, pos["side"], flow)
                if n >= int(round(g["pg_sig"])):
                    memory.log_event(f"🛡️ حارس الأرباح أغلق {pos['symbol']} بعد بلوغ +{peak:.2f}R: "
                                     f"{'، '.join(why)}", "trade")
                    await self._close(pos, p, "guard")
                    return
        # خروج زمني ذكي: 3 أيام بدون تقدم
        r_now = ((p - pos["entry"]) if long else (pos["entry"] - p)) / risk if risk else 0
        tg_ = pos.get("strategy") == "telegram"  # توصيات القناة: وقفها وهدفها فقط، بلا خروج من اجتهاد الوكيل
        if time.time() - pos["opened"] > 72 * 3600 and r_now < 0.5 and self.exit_audit.on("timeout") and not tg_:
            await self._close(pos, p, "timeout")
            return
        reg = self.analysis.get(pos["symbol"], {}).get("regime")
        if (long and reg == TREND_DOWN or not long and reg == TREND_UP or reg == HIGH_RISK) and r_now > 0.3 \
                and self.exit_audit.on("regime") and not tg_:
            await self._close(pos, p, "regime")

    async def _partial(self, pos, price, tp1):
        """يغلق نصف الصفقة عند +tp1 R، وينقل وقف الباقي لسعر الدخول."""
        try:
            res = await self.broker.close_partial(pos, price, exits.PARTIAL)
        except Exception as e:
            memory.log_event(f"⚠️ تعذر جني الربح الجزئي في {pos['symbol']}: {e}", "warn")
            pos["partial"] = True  # لا تكرار
            return False
        pos["partial"] = True
        if not res:
            return False
        fill, pnl = res
        pos["realized"] = pos.get("realized", 0.0) + pnl
        be = max(pos["stop"], pos["entry"]) if pos["side"] == "long" else min(pos["stop"], pos["entry"])
        await self.broker.update_stop(pos, be)
        memory.log_event(f"💰 جني ربح جزئي: أُغلق نصف {pos['symbol']} عند +{tp1:.2f}R ({pnl:+.2f}$) — "
                         f"الباقي يجري نحو الهدف بوقف عند سعر الدخول", "trade")
        notify.send(f"💰 ربح جزئي {pos['symbol'].split('/')[0]}: {pnl:+.2f}$",
                    "أُغلق نصف الصفقة، والنصف الآخر مستمر بلا خسارة نحو الهدف.", tags=["moneybag"])
        return False  # تستمر إدارة الباقي

    async def _close(self, pos, price, reason):
        if pos["id"] not in self.broker.positions:
            return  # أُغلقت للتو من مسار آخر
        if time.time() - pos.get("_close_fail", 0) < 60:
            return  # فشل قبل قليل: لا نكرر كل ثانية
        try:
            fill, pnl = await self.broker.close(pos, price, reason)
        except Exception as e:
            pos["_close_fail"] = time.time()
            pos["_fails"] = pos.get("_fails", 0) + 1
            self._throttled(f"closefail_{pos['id']}", 600, f"❌ فشل إغلاق {pos['symbol']}: {e}", "error")
            if pos["_fails"] >= 2 and hasattr(self.broker, "force_close"):
                try:
                    fill, pnl = await self.broker.force_close(pos, price)
                    memory.log_event(f"🛡️ أُغلقت {pos['symbol']} بالإغلاق القسري بعد فشل الإغلاق العادي", "warn")
                    pnl += await self._funding(pos)
                    self._on_closed(pos, fill, pnl, pos.pop("_closed_by", None) or reason)
                    return
                except Exception as e2:
                    if time.time() - pos.get("_alert", 0) > 1800:
                        pos["_alert"] = time.time()
                        notify.send("⚠️ تعذّر إغلاق صفقة", f"{pos['symbol']}: الوكيل يحاول ولم ينجح ({str(e2)[:80]}). "
                                    "إن استمر، أغلقها يدوياً من Binance.", tags=["warning"], priority=5)
            return
        pnl += await self._funding(pos)
        self._on_closed(pos, fill, pnl, pos.pop("_closed_by", None) or reason)
        if pos.get("_reconciled"):
            await self._rebase_equity([pos])

    async def _funding(self, pos):
        """💸 رسوم التمويل تدخل في نتيجة الصفقة => كل التعلّم (الدراسة الحية، الحكم الذكي، التشريح، تقرير القناة) يرى التكلفة الحقيقية."""
        if pos.get("market") != "futures" or not hasattr(self.broker, "funding_since"):
            return 0.0
        try:
            f = await self.broker.funding_since(pos)
        except Exception:
            f = 0.0
        pos["funding"] = f
        if abs(f) >= 0.01:
            memory.log_event(f"💸 {pos['symbol']}: رسوم التمويل خلال الصفقة {f:+.2f}$ — أُضيفت لنتيجتها")
        return f

    async def protect(self):
        """
        🛡️ حماية من الكارثة (كل دقيقة، على المنصة الفعلية):
          1) سعر المنصة نفسها: إن تجاوز الوقف => إغلاق؛ إن تجاوزت الخسارة 1.5R لأي سبب => إغلاق طارئ.
          2) أمر الوقف يجب أن يكون موجوداً على Binance؛ إن فُقد ولم يمكن إعادته => إغلاق احترازي.
        """
        if time.time() - getattr(self, "_last_cleanup", 0) > 3600 and hasattr(self.broker, "cleanup_orphans"):
            self._last_cleanup = time.time()
            try:
                await self.broker.cleanup_orphans()
            except Exception as e:
                log.warning(f"cleanup_orphans: {e}")
        for pos in list(self.broker.positions.values()):
            if pos["id"] in self._busy or pos["id"] not in self.broker.positions:
                continue
            try:
                px = await self.broker.venue_price(pos)
            except Exception:
                px = None
            px = px or self.prices.get(pos["symbol"])
            if not px:
                continue
            long = pos["side"] == "long"
            risk = abs(pos["entry"] - pos["init_stop"]) or 1e-12
            r_now = ((px - pos["entry"]) if long else (pos["entry"] - px)) / risk
            beyond = px <= pos["stop"] if long else px >= pos["stop"]
            if r_now <= -1.5 or beyond:
                why = "emergency" if r_now <= -1.5 else ("trailing" if abs(pos["stop"] - pos["init_stop"]) > 1e-12 else "stop")
                if why == "emergency":
                    memory.log_event(f"🚨 إغلاق طارئ {pos['symbol']}: الخسارة {r_now:+.2f}R تجاوزت الحد (سعر المنصة {px:g})", "error")
                    notify.send("🚨 إغلاق طارئ", f"{pos['symbol']}: الخسارة تجاوزت الحد المسموح ({r_now:+.1f}R) — يُغلقها الوكيل الآن.",
                                tags=["rotating_light"], priority=5)
                await self._close(pos, px, why)
                continue
            if not await self.broker.ensure_stop(pos):
                ce = getattr(self.broker, "last_cond_error", None) or {}
                memory.log_event(f"🛡️ {pos['symbol']}: تعذّر وضع وقف الخسارة على المنصة — إغلاق احترازي. "
                                 f"رد Binance: {' | '.join(ce.get('errors') or ['غير معروف'])[:500]}", "warn")
                await self._close(pos, px, "protect")
                if pos["market"] == "futures":
                    fails = [t for t in getattr(self, "_protect_fails", []) if t > time.time() - 7200] + [time.time()]
                    self._protect_fails = fails
                    if len(fails) >= 3:
                        self._fut_block_until = time.time() + 6 * 3600
                        self._protect_fails = []
                        memory.log_event("⛔ أوامر وقف الخسارة على العقود تُرفض من Binance بشكل متكرر — "
                                         "الوكيل يتوقف عن العقود 6 ساعات ويتداول Spot فقط", "error")
                        notify.send("⛔ مشكلة في أوامر وقف العقود", "Binance يرفض أوامر وقف الخسارة على العقود. "
                                    "أوقف الوكيل العقود 6 ساعات (Spot فقط) حتى لا يفتح ويغلق صفقات بلا فائدة.",
                                    tags=["warning"], priority=4)

    def detect_flows(self):
        """
        💵 يفصل ربح/خسارة الوكيل عن أي تغيير آخر في الرصيد:
        التغيّر في الرصيد − ما تفسّره صفقات الوكيل (المغلقة + المفتوحة) = إيداع، سحب، أو تداول يدوي منك.
        هذا الفرق لا يُحسب ربحاً أو خسارة للوكيل، ولا يُطلق مفتاح الطوارئ، ولا يدخل في منحنى الأداء.
        """
        if self.mode == "paper" or not self.equity:
            return
        if self._eq_prev is None and not getattr(self, "_flows_loaded", False):
            self._flows = float(memory.kv_get(f"flows_{self.mode}", 0.0) or 0.0)
            self._flows_loaded = True
        agent = self._closed_pnl
        for p in self.broker.positions.values():
            px = self.prices.get(p["symbol"], p["entry"])
            agent += (px - p["entry"]) * p["qty"] * (1 if p["side"] == "long" else -1) + p.get("realized", 0.0)
        if self._eq_prev is None and self.risk.day_start_equity:
            # بعد كل تشغيل/تحديث: مطابقة يوم كامل — ما الذي تفسّره صفقات الوكيل منذ بداية اليوم؟ والباقي ليس منه.
            # (يعالج السحب أو الإيداع الذي حدث أثناء إعادة التشغيل أو قبل هذا الإصدار)
            day_ts = datetime.strptime(self.risk.day, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() if self.risk.day else time.time()
            with memory._conn() as c:
                done = c.execute("SELECT COALESCE(SUM(pnl),0) FROM trades WHERE mode=? AND shadow=0 AND closed>=?",
                                 (self.mode, day_ts)).fetchone()[0] or 0.0
            open_ = agent - self._closed_pnl
            flow = (self.equity - self.risk.day_start_equity) - (done + open_)
            if abs(flow) >= max(2.0, 0.005 * self.equity):
                self._flows += flow
                self.risk.add_flow(flow)
                memory.kv_set(f"flows_{self.mode}", self._flows)
                memory.log_event(f"💵 مطابقة اليوم مع Binance: تغيّر في الرصيد ليس من صفقات الوكيل ({flow:+,.2f}$) — "
                                 "إيداع أو سحب أو تداول يدوي، لا يُحسب على الوكيل")
            r = self.risk
            if r.frozen and not r.manual_freeze and r.frozen_reason.startswith("التراجع اليومي") \
                    and r.daily_dd(self.equity) < settings.max_daily_drawdown:
                r.unfreeze()
                memory.log_event("✅ رُفع التجميد: التراجع كان بسبب سحب أو تداول يدوي، وليس خسارة من الوكيل", "info")
        if self._eq_prev is not None:
            flow = (self.equity - self._eq_prev) - (agent - self._agent_prev)
            if abs(flow) >= 0.01:
                self._flows += flow
                self.risk.add_flow(flow)
                memory.kv_set(f"flows_{self.mode}", self._flows)
                if abs(flow) >= max(2.0, 0.005 * max(self._eq_prev, 1.0)):
                    memory.log_event(f"💵 تغيّر في رصيد Binance ليس من صفقات الوكيل ({flow:+,.2f}$): إيداع أو سحب أو تداول يدوي — "
                                     "لا يُحسب ربحاً أو خسارة للوكيل")
        self._eq_prev, self._agent_prev = self.equity, agent







    # ================================================================ عملات العقود فقط (غير موجودة في Spot)
    def _spot_has(self, sym):
        mk = getattr(self.spot, "markets", None)
        return True if not mk else sym in mk

    async def _ticker_px(self, sym):
        """السعر من Spot إن وُجدت العملة فيه، وإلا من العقود (مثل SAFE)."""
        t = await (self.spot.fetch_ticker(sym) if self._spot_has(sym) else self.fut.fetch_ticker(fut_symbol(sym)))
        return float(t["last"])

    async def _ohlcv(self, sym, tf, since=None, limit=100):
        if self._spot_has(sym):
            return await self.spot.fetch_ohlcv(sym, tf, since=since, limit=limit)
        return await self.fut.fetch_ohlcv(fut_symbol(sym), tf, since=since, limit=limit)

    def _tg_bases(self):
        b = {s_.split("/")[0] for s_ in (getattr(self.spot, "markets", None) or {}) if s_.endswith("/USDT")}
        b |= {s_.split("/")[0] for s_ in (getattr(self.fut, "markets", None) or {}) if s_.endswith("/USDT:USDT")}
        return b or {s_.split("/")[0] for s_ in self.universe}

    # ================================================================ 🔮 حارس الانعكاس (على الورق)
    async def revguard_step(self):
        if not self.broker:
            return
        evs = memory.kv_get("revguard", []) or []
        changed = False
        # الفكرة 3: هل رجع السعر للدخول بعد الإشارة؟ (لو بعنا النصف، الباقي كان سيخرج على الدخول)
        for e in evs:
            if e["idea"] == "half" and e.get("in_profit") and e.get("benefit") is None and not e.get("crossed_entry"):
                px = self.prices.get(e["sym"])
                if px and (px - e["entry"]) * (1 if e["side"] == "long" else -1) <= 0:
                    e["crossed_entry"] = True
                    changed = True
        hour = int(time.time() // 3600)
        for pos in list(self.broker.positions.values()):
            if not isinstance(pos.get("meta"), dict):
                pos["meta"] = {}
            m = pos["meta"]
            if m.get("rg_h") == hour or time.time() - pos["opened"] < 3600:
                continue
            m["rg_h"] = hour
            done = set(m.get("rg_done") or [])
            if len(done) >= 3:
                continue
            sym, side = pos["symbol"], pos["side"]
            try:
                rows = await self._ohlcv(sym, "1h", limit=80)
                df = pd.DataFrame(rows[:-1], columns=["ts", "open", "high", "low", "close", "volume"])
                df = enrich(df)
            except Exception as e:
                log.warning(f"revguard {sym}: {e}")
                continue
            a = self.analysis.get(sym) or {}
            sigs = revguard.signals(df, side, pos["entry"], a.get("mtf"), getattr(self, "_btc_mtf", 0), sym == "BTC/USDT")
            op, why = self._tg_opinion(sym, side)
            if "rg_op0" not in m:
                m["rg_op0"] = op
            px = float(df["close"].iloc[-1]) if len(df) else self.prices.get(sym, pos["entry"])
            fire = []
            if revguard.strong(sigs):
                fire += [k for k in ("full", "half") if k not in done]
            if op == "against" and m.get("rg_op0") != "against" and "flip" not in done:
                fire.append("flip")
            for k in fire:
                reasons = [t for _, t in sigs] if k != "flip" else (why or ["رأي الوكيل انقلب إلى يخالف"])
                evs.append({"pos_id": pos["id"], "sym": sym, "side": side, "idea": k, "ts": time.time(), "price": px,
                            "entry": pos["entry"], "qty": pos["qty"], "realized": pos.get("realized", 0.0),
                            "risk_usd": pos.get("risk_usd"), "reasons": reasons[:4], "benefit": None,
                            "in_profit": (px - pos["entry"]) * (1 if side == "long" else -1) > 0,
                            "src": "telegram" if pos.get("strategy") == "telegram" else "agent"})
                done.add(k)
                changed = True
                r_now = (px - pos["entry"]) * (1 if side == "long" else -1) * pos["qty"] / (pos.get("risk_usd") or 1e-9)
                memory.log_event(f"🔮 على الورق — {pos['symbol']}: {revguard.IDEA_AR[k]} كان سيتدخل الآن ({r_now:+.2f}R): "
                                 f"{'، '.join(reasons[:3])} (لا تغيير حقيقي)")
            m["rg_done"] = list(done)
        if changed:
            memory.kv_set("revguard", evs[-400:])

    def _revguard_close(self, pos, fill, pnl_total):
        evs = memory.kv_get("revguard", []) or []
        hit = False
        for e in evs:
            if e["pos_id"] == pos["id"] and e.get("benefit") is None:
                e["benefit"] = revguard.evaluate(e, pos, fill, pnl_total)
                e["actual_r"] = pnl_total / (pos.get("risk_usd") or 1e-9)
                hit = True
        if not hit:
            return
        memory.kv_set("revguard", evs)
        sm = revguard.summary(evs)
        told = set(memory.kv_get("revguard_told", []) or [])
        for k, v in sm.items():
            if v["proven"] and k not in told:
                told.add(k)
                memory.kv_set("revguard_told", list(told))
                msg = (f"{revguard.IDEA_AR[k]} نجحت على الورق: على {v['n']} صفقة كان التدخل أفضل بمتوسط {v['avg']:+.2f}R "
                       f"(وفّر في {v['saved']} وكلّف في {v['cost']}). أرسل لي إن أردت تفعيلها حقيقياً.")
                memory.log_event("🔮 " + msg, "learn")
                notify.send("🔮 حارس الانعكاس: فكرة نجحت", msg, priority=4, tags=["crystal_ball"])

    # ================================================================ 🔒 إغلاق يدوي مع حسبة واضحة
    async def close_preview(self, pid, frac=1.0):
        """ماذا ستحصل لو أغلقت الآن (كلها أو جزءاً)؟ الربح/الخسارة بعد العمولات والتمويل والانزلاق المتوقع."""
        pos = self.broker.positions.get(pid) if self.broker else None
        if not pos:
            return None
        sym, d = pos["symbol"], (1 if pos["side"] == "long" else -1)
        try:
            price = await self._ticker_px(sym)
        except Exception:
            price = self.prices.get(sym, pos["entry"])
        move = (price - pos["entry"]) * pos["qty"] * d
        exit_fee = pos["qty"] * price * fee_for(pos["market"])
        entry_fee = float(pos.get("fees", pos["qty"] * pos["entry"] * fee_for(pos["market"])))
        slip = pos["qty"] * price * settings.slippage
        realized = float(pos.get("realized", 0.0))
        funding = 0.0
        if pos["market"] == "futures" and hasattr(self.broker, "funding_since"):
            try:
                funding = await self.broker.funding_since(pos)
            except Exception:
                funding = 0.0
        if frac < 1.0:  # جزء فقط: حصته من الحركة والعمولات (أرباح الأجزاء السابقة والتمويل تبقى للباقي)
            move, exit_fee, entry_fee, slip, realized, funding = move * frac, exit_fee * frac, entry_fee * frac, slip * frac, 0.0, 0.0
        net = move - exit_fee - entry_fee - slip + realized + funding
        margin = pos["qty"] * pos["entry"] / max(1, pos["leverage"]) * frac
        return {"id": pid, "symbol": sym, "side": pos["side"], "market": pos["market"], "leverage": pos["leverage"],
                "entry": pos["entry"], "price": price, "qty": pos["qty"], "move": move, "exit_fee": exit_fee,
                "entry_fee": entry_fee, "slip": slip, "realized": realized, "funding": funding, "net": net,
                "pct_margin": net / margin if margin else 0.0, "pct_equity": net / self.equity if self.equity else 0.0,
                "r": net / pos["risk_usd"] if pos.get("risk_usd") else 0.0, "telegram": pos.get("strategy") == "telegram",
                "strategy_ar": STRATEGY_AR.get(pos["strategy"], pos["strategy"]), "frac": frac,
                "can_be": (price - pos["entry"]) * d > 0 and (pos["stop"] - pos["entry"]) * d < 0}

    @staticmethod
    def preview_text(v):
        sg = lambda x: f"{x:+.2f}$"
        L = [f"{'🟢 شراء' if v['side'] == 'long' else '🔴 بيع'} {v['symbol'].split('/')[0]} · {v['strategy_ar']}"
             + (f" · ✂️ إغلاق {v['frac']:.0%} فقط" if v.get("frac", 1) < 1 else ""),
             f"الدخول {v['entry']:.6g} ← الآن {v['price']:.6g}", "",
             f"حركة السعر: {sg(v['move'])}"]
        if abs(v["realized"]) >= 0.005:
            L.append(f"أرباح أجزاء بيعت سابقاً: {sg(v['realized'])}")
        L.append(f"عمولة الدخول: {-v['entry_fee']:+.2f}$")
        L.append(f"عمولة الخروج: {-v['exit_fee']:+.2f}$")
        L.append(f"انزلاق سعري متوقع: {-v['slip']:+.2f}$")
        if v["market"] == "futures" and v.get("frac", 1) >= 1:
            L.append(f"رسوم التمويل حتى الآن: {sg(v['funding'])}")
        L += ["──────────", f"{'✅ الصافي' if v['net'] >= 0 else '🔻 الصافي'}: {sg(v['net'])} "
              f"({v['r']:+.2f}R · {v['pct_equity'] * 100:+.2f}% من المحفظة)"]
        return "\n".join(L)

    async def manual_partial(self, pid, frac=0.5):
        """✂️ إغلاق جزء من الصفقة والباقي يكمل بنفس الوقف والهدف."""
        pos = self.broker.positions.get(pid) if self.broker else None
        if not pos:
            return None, "الصفقة لم تعد مفتوحة"
        v = await self.close_preview(pid, frac)
        try:
            res = await self.broker.close_partial(pos, v["price"], frac)
        except Exception as e:
            return None, f"تعذّر الإغلاق الجزئي: {str(e)[:120]}"
        if not res:
            return None, "الكمية صغيرة: نصفها أقل من الحد الأدنى لأوامر Binance (~5$) — استخدم الإغلاق الكامل"
        pos["realized"] = pos.get("realized", 0.0) + res[1]
        pos["partial"] = True
        self.broker._save()
        memory.log_event(f"✂️ إغلاق يدوي لـ {frac:.0%} من {pos['symbol']}: {res[1]:+.2f}$ — الباقي يكمل بنفس الوقف والهدف", "trade")
        return {**v, "net": res[1]}, None

    async def manual_breakeven(self, pid):
        """🛡️ نقل الوقف لسعر الدخول يدوياً (فقط إذا كان السعر فوق الدخول)."""
        pos = self.broker.positions.get(pid) if self.broker else None
        if not pos:
            return "الصفقة لم تعد مفتوحة"
        d = 1 if pos["side"] == "long" else -1
        price = self.prices.get(pos["symbol"], pos["entry"])
        try:
            price = await self._ticker_px(pos["symbol"])
        except Exception:
            pass
        if (pos["stop"] - pos["entry"]) * d >= 0:
            return "الصفقة بلا خسارة أصلاً (الوقف على الدخول أو أفضل)"
        if (price - pos["entry"]) * d <= price * 0.001:
            return f"السعر الآن ({price:.6g}) {'تحت' if d == 1 else 'فوق'} سعر الدخول أو قريب جداً منه — نقل الوقف الآن يُغلقها فوراً"
        await self.broker.update_stop(pos, pos["entry"])
        (pos.get("meta") or {})["tg_be"] = True
        self.broker._save()
        memory.log_event(f"🛡️ يدوياً: وقف {pos['symbol']} نُقل لسعر الدخول {pos['entry']:.6g} — صارت بلا خسارة", "trade")
        return None

    async def manual_close(self, pid):
        pos = self.broker.positions.get(pid) if self.broker else None
        if not pos:
            return None
        v = await self.close_preview(pid)
        await self._close(pos, v["price"], "manual")
        memory.log_event(f"🔒 إغلاق يدوي: {pos['symbol']} (الصافي المتوقع {v['net']:+.2f}$)", "warn")
        return v

    # ================================================================ 🚦 حدود الصفقات (قابلة للتغيير من اللوحة والبوت)
    MAX_POS_CHOICES = (2, 3, 4, 5, 6, 8)

    def limits(self):
        return {"max_positions": int(memory.kv_get("max_positions", 3) or 3),
                "agent_max_day": int(memory.kv_get("agent_max_day", 0) or 0)}  # 0 = بلا حد يومي

    def apply_limits(self):
        settings.max_open_positions = self.limits()["max_positions"]

    def set_limits(self, max_positions=None, agent_max_day=None):
        msg = []
        if max_positions is not None:
            v = int(max_positions)
            if v not in self.MAX_POS_CHOICES:
                raise ValueError("القيم المسموحة: " + "، ".join(map(str, self.MAX_POS_CHOICES)))
            memory.kv_set("max_positions", v)
            msg.append(f"أقصى صفقات مفتوحة معاً = {v}")
        if agent_max_day is not None:
            v = max(0, min(50, int(agent_max_day)))
            memory.kv_set("agent_max_day", v)
            msg.append(f"صفقات الوكيل اليومية = {v if v else 'بلا حد'}")
        self.apply_limits()
        if msg:
            memory.log_event("🚦 حدود الصفقات: " + " · ".join(msg))
        return self.limits()

    def _agent_today(self):
        day = datetime.now(performance.LOCAL_TZ).strftime("%Y-%m-%d")
        st = memory.kv_get("agent_day", {}) or {}
        return st.get("n", 0) if st.get("d") == day else 0

    def _agent_count(self):
        day = datetime.now(performance.LOCAL_TZ).strftime("%Y-%m-%d")
        memory.kv_set("agent_day", {"d": day, "n": self._agent_today() + 1})

    # ================================================================ 💾 النسخة الاحتياطية + 🧾 التدقيق
    def hidden_cost(self):
        """تكلفة خفية تعلّمها الوكيل من التدقيق (نسبة من قيمة الصفقة لكل اتجاه): تجعل فلتر التكاليف أشد."""
        return float(memory.kv_get(f"hidden_cost_{self.mode}", 0.0) or 0.0)

    async def ops_loop(self):
        """كل ساعة: نسخة احتياطية ليلية (3:00) + لقطة تدقيق يومية + تقرير التدقيق كل جمعة."""
        await asyncio.sleep(90)
        while True:
            try:
                loc = datetime.now(performance.LOCAL_TZ)
                day = loc.strftime("%Y-%m-%d")
                if loc.hour >= 3 and memory.kv_get("tg_backup_day") != day and tgbot.BOT.bound:
                    memory.kv_set("tg_backup_day", day)
                    await self.send_backup()
                await self.entry_lab_step()
                if self.mode != "paper" and memory.kv_get(f"audit_day_{self.mode}") != day:
                    memory.kv_set(f"audit_day_{self.mode}", day)
                    self.audit_snapshot()
                wk = loc.strftime("%G-W%V")
                if loc.weekday() == 4 and loc.hour >= 9 and memory.kv_get(f"audit_week_{self.mode}") != wk and self.mode != "paper":
                    memory.kv_set(f"audit_week_{self.mode}", wk)
                    a = self.run_audit(7)
                    if a and tgbot.BOT.bound:
                        await tgbot.BOT.send(self.audit_text(a))
            except Exception as e:
                log.warning(f"ops loop: {e}")
            await asyncio.sleep(3600)

    async def send_backup(self):
        """💾 نسخة من ذاكرة الوكيل كلها تُرسل لمحادثتك في البوت. بلا أي مفاتيح أو كلمات مرور."""
        import gzip
        import sqlite3
        tmp = os.path.join(settings.data_dir, "backup_tmp.db")
        gz = os.path.join(settings.data_dir, f"agent-backup-{datetime.now(performance.LOCAL_TZ):%Y-%m-%d}.db.gz")
        try:
            for f in (tmp, gz):
                if os.path.exists(f):
                    os.remove(f)

            def build():
                src = sqlite3.connect(memory.DB)
                src.execute(f"VACUUM INTO '{tmp}'")
                src.close()
                c = sqlite3.connect(tmp)
                c.execute("DELETE FROM kv WHERE k LIKE '%key%' OR k LIKE '%token%' OR k LIKE '%secret%' "
                          "OR k LIKE '%session%' OR k LIKE '%pass%'")
                c.commit()
                c.execute("VACUUM")
                c.close()
                with open(tmp, "rb") as fi, gzip.open(gz, "wb", compresslevel=6) as fo:
                    while True:
                        b = fi.read(1 << 20)
                        if not b:
                            break
                        fo.write(b)
                return os.path.getsize(gz)

            size = await asyncio.to_thread(build)
            if size > 45 * 1024 * 1024:
                raise RuntimeError(f"الملف كبير جداً لتيليجرام ({size / 1e6:.0f}MB)")
            n_tr = len(memory.recent_trades(100000))
            cap = (f"💾 نسخة احتياطية — {datetime.now(performance.LOCAL_TZ):%Y-%m-%d}\n"
                   f"فيها كل ما تعلّمه الوكيل: الدراسة، الإعدادات، سجل الصفقات ({n_tr})، نتائج القناة.\n"
                   "🔒 لا تحتوي أي مفاتيح أو كلمات مرور. احتفظ بها هنا فقط.")
            await tgbot.BOT.send_file(gz, cap)
            memory.kv_set("backup_last", {"ts": time.time(), "size": size, "ok": True})
            memory.log_event(f"💾 أُرسلت النسخة الاحتياطية إلى البوت ({size / 1e6:.1f}MB)")
        except Exception as e:
            memory.kv_set("backup_last", {"ts": time.time(), "ok": False, "error": str(e)[:150]})
            memory.log_event(f"⚠️ فشلت النسخة الاحتياطية: {e}", "warn")
        finally:
            for f in (tmp, gz):
                try:
                    os.remove(f)
                except Exception:
                    pass

    def _open_upnl(self):
        tot = 0.0
        for p in self.broker.positions.values():
            px = self.prices.get(p["symbol"], p["entry"])
            tot += (px - p["entry"]) * p["qty"] * (1 if p["side"] == "long" else -1) + p.get("realized", 0.0)
        return tot

    def audit_snapshot(self):
        """لقطة يومية: الرصيد الحقيقي في Binance + ربح الصفقات المفتوحة + مجموع الإيداعات/السحوبات حتى الآن."""
        snaps = memory.kv_get(f"audit_snaps_{self.mode}", []) or []
        snaps.append({"ts": time.time(), "bal": self.equity, "upnl": self._open_upnl(),
                      "flows": float(memory.kv_get(f"flows_{self.mode}", 0.0) or 0.0)})
        memory.kv_set(f"audit_snaps_{self.mode}", snaps[-60:])

    def run_audit(self, days=7):
        """🧾 هل أرقام الوكيل = أرقام Binance؟ يقارن ربح الوكيل المسجّل بالتغير الحقيقي في الرصيد (بعد طرح الإيداع والسحب)."""
        snaps = memory.kv_get(f"audit_snaps_{self.mode}", []) or []
        now = time.time()
        old = [x for x in snaps if x["ts"] <= now - (days - 0.5) * 86400]
        s0 = old[-1] if old else (snaps[0] if snaps and now - snaps[0]["ts"] > 2 * 86400 else None)
        if not s0:
            return None
        c = memory._conn()
        try:
            row = c.execute("SELECT COUNT(*), COALESCE(SUM(pnl),0), COALESCE(SUM(qty*entry),0) FROM trades "
                            "WHERE mode=? AND shadow=0 AND closed>=?", (self.mode, s0["ts"])).fetchone()
        finally:
            c.close()
        n, closed, vol = int(row[0]), float(row[1]), float(row[2])
        flows_now = float(memory.kv_get(f"flows_{self.mode}", 0.0) or 0.0)
        flows = flows_now - s0["flows"]
        real = (self.equity - s0["bal"]) - flows
        agent = closed + (self._open_upnl() - s0["upnl"])
        gap = real - agent
        tol = max(1.0, 0.1 * abs(agent))
        ok = abs(gap) <= tol
        a = {"ts": now, "days": round((now - s0["ts"]) / 86400, 1), "n": n, "agent": agent, "real": real, "gap": gap,
             "flows": flows, "ok": ok, "hidden": self.hidden_cost()}
        # 🧠 الوكيل يتعلم: إن كانت النتيجة الحقيقية أسوأ من المسجّلة => تكلفة خفية => فلتر التكاليف يشتد
        if n >= 10 and vol > 0:
            extra = max(0.0, -gap) / (2 * vol)          # نسبة لكل اتجاه (دخول/خروج)
            new = min(0.003, 0.5 * self.hidden_cost() + 0.5 * extra)  # تحديث تدريجي، وسقف 0.3%
            if abs(new - self.hidden_cost()) > 0.00005:
                memory.kv_set(f"hidden_cost_{self.mode}", new)
                a["hidden"] = new
                memory.log_event(f"🧾 التدقيق: تكلفة خفية {new:.3%} لكل اتجاه — فلتر التكاليف صار "
                                 f"{'أشد: يتجنب الصفقات الصغيرة الربح التي تأكلها التكاليف' if new > 0.0001 else 'عادياً'}", "learn")
        memory.kv_set(f"audit_last_{self.mode}", a)
        return a

    def audit_text(self, a):
        L = [f"🧾 تدقيق الحسابات — آخر {a['days']:g} يوم", "",
             f"الوكيل سجّل: {a['agent']:+.2f}$ ({a['n']} صفقة مغلقة + المفتوحة)",
             f"رصيدك في Binance تغيّر فعلياً: {a['real']:+.2f}$",
             f"   (بعد طرح الإيداع والسحب: {a['flows']:+.2f}$)", ""]
        if a["ok"]:
            L.append(f"✅ متطابق (الفرق {a['gap']:+.2f}$ فقط) — أرقام الوكيل صادقة.")
        elif a["gap"] < 0:
            L.append(f"⚠️ الحقيقة أسوأ بـ {-a['gap']:.2f}$ من المسجّل. الأسباب المحتملة: انزلاق سعري، رسوم أعلى من المتوقع، أو صفقات صغيرة.")
            L.append("🧠 الوكيل رفع تقديره للتكاليف، فصار يتجنب الصفقات التي ربحها المتوقع صغير.")
        else:
            L.append(f"ℹ️ الحقيقة أفضل بـ {a['gap']:.2f}$ من المسجّل (غالباً رسوم أقل بفضل BNB أو تمويل مستلم).")
        return "\n".join(L)

    # ================================================================ 🤖 بوت تيليجرام
    HELP = ("🤖 أوامر الوكيل:\n\n"
            "الحالة — الرصيد وربح اليوم وهل يعمل\n"
            "الصفقات — الصفقات المفتوحة الآن\n"
            "إيقاف — إيقاف كل الصفقات الجديدة (المفتوحة تبقى محمية)\n"
            "تشغيل — استئناف التداول\n"
            "إيقاف القناة / تشغيل القناة — توصيات تيليجرام فقط\n"
            "أغلق BTC — إغلاق صفقة (يطلب تأكيداً)\n"
            "أغلق الكل — إغلاق كل الصفقات (يطلب تأكيداً)\n"
            "المخاطرة 1 — مخاطرة التوصيات: 0.5 أو 1 أو 2\n"
            "التقرير — هل القناة نافعة؟\n"
            "الملخص — ملخص الصباح الآن\n"
            "التدقيق — هل أرقام الوكيل = أرقام Binance؟\n"
            "نسخة احتياطية — يرسل لك نسخة الآن")

    @staticmethod
    def _norm(t):
        import re as _re
        t = _re.sub(r"[^\w\s.%٫]", " ", t)  # الأزرار فيها رموز تعبيرية: نحذفها
        t = t.strip().lstrip("/").lower()
        for a, b in (("أ", "ا"), ("إ", "ا"), ("آ", "ا"), ("ة", "ه"), ("ى", "ي"), ("ـ", "")):
            t = t.replace(a, b)
        return " ".join(t.split())

    async def bot_command(self, text):
        t = self._norm(text)
        cf = getattr(self, "_bot_confirm", None)
        if t in ("تاكيد", "نعم", "confirm", "yes"):
            if not cf or time.time() > cf["exp"]:
                return "لا يوجد أمر ينتظر التأكيد (أو انتهت الدقيقة)."
            self._bot_confirm = None
            return await self._bot_exec(cf)
        self._bot_confirm = None
        if t in ("الغاء", "رجوع", "القائمه", "cancel", "back", "menu"):
            return "🎛 الأزرار 👇"
        if t in ("مساعده", "help", "start", "الاوامر", "اوامر"):
            return self.HELP + "\n\n👇 أو اضغط الأزرار بالأسفل"
        if t in ("الحاله", "حاله", "status", "الرصيد", "رصيد"):
            return self.bot_status()
        if t in ("الصفقات", "صفقات", "positions"):
            txt = self.bot_positions()
            bases = [x["symbol"].split("/")[0] for x in self.broker.positions.values()]
            if not bases:
                return txt
            rows = [[f"🔒 أغلق {b}", f"✂️ نصف {b}", f"🛡️ دخول {b}"] for b in bases]
            return txt + "\n\n👇 لإغلاق صفقة اضغط زرها", tgbot.kb(rows + [["🔙 القائمة"]])
        if t in ("ايقاف", "stop", "توقف", "اوقف"):
            self.risk.freeze("⏸️ إيقاف من بوت تيليجرام", manual=True)
            memory.log_event("⏸️ إيقاف كل الصفقات الجديدة من بوت تيليجرام", "warn")
            return "⏸️ تم الإيقاف: لا صفقات جديدة (من الوكيل أو القناة).\nالصفقات المفتوحة تبقى محمية بوقفها.\nللاستئناف اكتب: تشغيل"
        if t in ("تشغيل", "start trading", "استئناف", "resume"):
            was = self.risk.frozen_reason if self.risk.frozen else ""
            self.risk.unfreeze(user=True)
            self.running = True
            memory.kv_set("running", True)
            memory.log_event("▶️ استئناف التداول من بوت تيليجرام" + (f" (كان: {was})" if was else ""), "warn")
            return ("▶️ تم التشغيل." + (f"\nكان متوقفاً بسبب: {was}" if was else "") +
                    ("\n(قرارك يُحترم لبقية اليوم: حد خسارة 3% لن يوقفه مجدداً اليوم — أما 6% فيغلق كل الصفقات دائماً)" if was.startswith("🧱 خسارة اليوم") else ""))
        if t in ("ايقاف القناه", "اوقف القناه"):
            self.tg.set(enabled=False)
            memory.log_event("📨 تنفيذ توصيات القناة: متوقف (من البوت)")
            return "📨 أُوقف تنفيذ توصيات القناة. (التتبع الافتراضي مستمر)"
        if t in ("تشغيل القناه",):
            if not self.tg.cfg.get("channel"):
                return "لم تُختر قناة بعد — من لوحة التحكم: الإعدادات ← توصيات تيليجرام."
            self.tg.set(enabled=True, paused=None, since=time.time())
            memory.log_event("📨 تنفيذ توصيات القناة: مُفعّل (من البوت)")
            return "📨 تم تشغيل تنفيذ توصيات القناة من الآن."
        if t in ("المخاطره", "مخاطره"):
            cur = float(self.tg.cfg.get("risk") or 0.01) * 100
            return (f"🎯 مخاطرة كل توصية الآن {cur:g}% — اختر:",
                    tgbot.kb([["🎯 المخاطرة 0.5", "🎯 المخاطرة 1", "🎯 المخاطرة 2"], ["🔙 القائمة"]]))
        if t.startswith("المخاطره") or t.startswith("مخاطره"):
            try:
                v = float(t.split()[-1].replace("%", "").replace("٫", "."))
            except Exception:
                return "اكتب مثلاً: المخاطرة 1"
            if v not in (0.5, 1.0, 2.0):
                return "القيم المسموحة: 0.5 أو 1 أو 2"
            self.tg.set(risk=v / 100)
            return f"🎯 مخاطرة كل توصية الآن {v:g}% (~{self.equity * v / 100:.2f}$ لو ضُرب الوقف)"
        if t in ("الحدود", "حدود", "limits"):
            lm = self.limits()
            return (f"🚦 الحدود الآن:\n• أقصى صفقات مفتوحة معاً: {lm['max_positions']}\n"
                    f"• صفقات الوكيل الجديدة يومياً: {lm['agent_max_day'] or 'بلا حد'} (اليوم {self._agent_today()})\n"
                    f"• توصيات القناة يومياً: {int(self.tg.cfg.get('max_day') or 5)} (اليوم {self._tg_today()[1]})\n\nاختر أقصى صفقات مفتوحة معاً:",
                    tgbot.kb([[f"🚦 مفتوحة {v}" for v in self.MAX_POS_CHOICES[:3]],
                              [f"🚦 مفتوحة {v}" for v in self.MAX_POS_CHOICES[3:]], ["🔙 القائمة"]]))
        if t.startswith("مفتوحه "):
            try:
                self.set_limits(max_positions=int(t.split()[-1]))
            except Exception as e:
                return f"⚠️ {e}"
            return f"🚦 أقصى صفقات مفتوحة معاً الآن: {settings.max_open_positions}"
        if t in ("التقرير", "تقرير", "report"):
            return self.bot_channel_report()
        if t in ("الملخص", "ملخص", "brief"):
            return self.bot_brief()
        if t in ("التدقيق", "تدقيق", "audit"):
            if self.mode == "paper":
                return "التدقيق للحساب الحقيقي أو التجريبي فقط."
            a = self.run_audit(7)
            return self.audit_text(a) if a else "🧾 التدقيق يحتاج يومين على الأقل من اللقطات اليومية — جرّب لاحقاً."
        if t in ("نسخه احتياطيه", "نسخه", "backup"):
            await self.send_backup()
            b = memory.kv_get("backup_last") or {}
            return "💾 أُرسلت النسخة ☝️" if b.get("ok") else f"⚠️ فشلت النسخة: {b.get('error')}"
        if t in ("اغلق الكل", "اقفل الكل", "close all"):
            n = len(self.broker.positions)
            if not n:
                return "لا توجد صفقات مفتوحة."
            self._bot_confirm = {"act": "close_all", "exp": time.time() + 60}
            return (f"⚠️ سيُغلق {n} صفقات بسعر السوق الآن.\nاضغط «تأكيد» خلال دقيقة.", self.CONFIRM_KB)
        if t.startswith("نصف "):
            base = t.split()[-1].upper()
            pos = next((x for x in self.broker.positions.values() if x["symbol"].split("/")[0] == base), None)
            if not pos:
                return f"لا توجد صفقة مفتوحة على {base}."
            v = await self.close_preview(pos["id"], 0.5)
            self._bot_confirm = {"act": "half", "id": pos["id"], "exp": time.time() + 60}
            return ("✂️ لو أغلقت النصف الآن:\n\n" + self.preview_text(v) + "\n\nالنصف الباقي يكمل بنفس الوقف والهدف.\nاضغط «تأكيد» خلال دقيقة.",
                    self.CONFIRM_KB)
        if t.startswith("دخول "):
            base = t.split()[-1].upper()
            pos = next((x for x in self.broker.positions.values() if x["symbol"].split("/")[0] == base), None)
            if not pos:
                return f"لا توجد صفقة مفتوحة على {base}."
            err = await self.manual_breakeven(pos["id"])
            return f"⚠️ {err}" if err else f"🛡️ وقف {base} الآن على سعر الدخول {pos['entry']:.6g} — صارت بلا خسارة."
        if t.startswith("اغلق ") or t.startswith("اقفل ") or t.startswith("close "):
            base = t.split()[-1].upper().replace("/USDT", "").replace("USDT", "")
            pos = next((x for x in self.broker.positions.values() if x["symbol"].split("/")[0] == base), None)
            if not pos:
                return f"لا توجد صفقة مفتوحة على {base}."
            v = await self.close_preview(pos["id"])
            self._bot_confirm = {"act": "close", "id": pos["id"], "exp": time.time() + 60}
            return ("🔒 لو أغلقت الآن:\n\n" + self.preview_text(v) + "\n\nاضغط «تأكيد» خلال دقيقة.", self.CONFIRM_KB)
        return "لم أفهم 🤔 — اكتب «مساعدة» لقائمة الأوامر."

    CONFIRM_KB = {"keyboard": [[{"text": "✅ تأكيد"}, {"text": "❌ إلغاء"}]], "resize_keyboard": True, "is_persistent": True}

    async def _bot_exec(self, cf):
        if cf["act"] == "close_all":
            n = 0
            for pos in list(self.broker.positions.values()):
                await self._close(pos, self.prices.get(pos["symbol"], pos["entry"]), "manual")
                n += 1
            memory.log_event(f"🤖 أُغلقت {n} صفقات بأمر من بوت تيليجرام", "warn")
            return f"✅ أُغلقت {n} صفقات.\n(التداول الجديد مستمر — لإيقافه اكتب: إيقاف)"
        if cf["act"] == "half":
            v, err = await self.manual_partial(cf["id"], 0.5)
            return f"⚠️ {err}" if err else f"✂️ أُغلق النصف: {v['net']:+.2f}$ — الباقي يكمل."
        if cf["act"] == "close":
            pos = self.broker.positions.get(cf["id"])
            if not pos:
                return "الصفقة أُغلقت بالفعل."
            await self._close(pos, self.prices.get(pos["symbol"], pos["entry"]), "manual")
            memory.log_event(f"🤖 أُغلقت {pos['symbol']} بأمر من بوت تيليجرام", "warn")
            return f"✅ أُغلقت {pos['symbol']}."
        return "أمر غير معروف."

    def _upnl(self, pos):
        px = self.prices.get(pos["symbol"], pos["entry"])
        d = 1 if pos["side"] == "long" else -1
        return (px - pos["entry"]) * pos["qty"] * d + pos.get("realized", 0.0), px

    def _day_closed(self, since):
        c = memory._conn()
        try:
            rows = c.execute("SELECT strategy, pnl FROM trades WHERE mode=? AND shadow=0 AND closed>=?",
                             (self.mode, since)).fetchall()
        finally:
            c.close()
        return [(r[0], r[1] or 0.0) for r in rows]

    def _state_line(self):
        if self.risk.frozen:
            return f"🔴 متوقف: {self.risk.frozen_reason}"
        if self.data_stale():
            return "🟠 بيانات الأسعار متأخرة — لا صفقات جديدة"
        if not self.running:
            return "🟡 صفقات الوكيل الجديدة متوقفة (من لوحة التحكم)"
        return "🟢 يعمل"

    def bot_status(self):
        day0 = datetime.now(performance.LOCAL_TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        cl = self._day_closed(day0)
        up = sum(self._upnl(p)[0] for p in self.broker.positions.values())
        mode = {"live": "💰 حقيقي", "testnet": "🎓 تجريبي", "paper": "🧪 محاكاة"}.get(self.mode, self.mode)
        tgc = self.tg.cfg
        lm = self.limits()
        lim_txt = (f"\n🚦 الحدود: مفتوحة {len(self.broker.positions)}/{lm['max_positions']} · "
                   f"الوكيل اليوم {self._agent_today()}/{lm['agent_max_day'] or '∞'} · "
                   f"القناة اليوم {self._tg_today()[1]}/{int(self.tg.cfg.get('max_day') or 5)}")
        return (f"{self._state_line()}\n{mode} · الرصيد {self.equity:,.2f}$\n"
                f"اليوم: صفقات مغلقة {len(cl)} · صافي {sum(p for _, p in cl):+.2f}$\n"
                f"مفتوحة: {len(self.broker.positions)} · ربح/خسارة الآن {up:+.2f}$\n"
                f"📨 القناة: {'🟢 تنفيذ' if tgc.get('enabled') and not tgc.get('paused') else '⚪ تتبع فقط'}"
                f"{' — ' + tgc['paused'] if tgc.get('paused') else ''}" + lim_txt)

    def bot_positions(self):
        pend = self._pend_entries()
        ptxt = ("\n\n⏳ تنتظر دخولاً أذكى:\n" + "\n".join(
            f"   {k.split('/')[0]} {'شراء' if w['side'] == 'long' else 'بيع'} عند {w['pref']:.6g} (الآن ~{self.prices.get(k, w['price']):.6g})"
            for k, w in pend.items())) if pend else ""
        if not self.broker.positions:
            return "لا توجد صفقات مفتوحة." + ptxt
        out = []
        for pos in self.broker.positions.values():
            up, px = self._upnl(pos)
            src = "📨" if pos.get("strategy") == "telegram" else "🤖"
            r = up / pos["risk_usd"] if pos.get("risk_usd") else 0
            out.append(f"{src} {'🟢' if pos['side'] == 'long' else '🔴'} {pos['symbol'].split('/')[0]} "
                       f"{'عقود x' + str(pos['leverage']) if pos['market'] == 'futures' else 'سبوت'}\n"
                       f"   {up:+.2f}$ ({r:+.2f}R) · دخول {pos['entry']:.6g} · الآن {px:.6g}\n"
                       f"   وقف {pos['stop']:.6g} · هدف {pos['target']:.6g}" + self._tg_targets_line(pos))
        return "\n\n".join(out) + ptxt

    @staticmethod
    def _tg_targets_line(pos):
        m = pos.get("meta") or {}
        tg = m.get("tg_targets") or []
        if pos.get("strategy") != "telegram" or not tg:
            return ""
        long = pos["side"] == "long"
        best = pos.get("best", pos["entry"])
        marks = "".join("✅" if ((best >= t) if long else (best <= t)) else "⬜" for t in tg)
        return f"\n   🎯 الأهداف: {marks} ({sum(1 for c in marks if c == '✅')}/{len(tg)})"

    def bot_channel_report(self):
        r = self.tg_report()
        st, P = r["stats"], r["paper"]
        ch = r.get("channel") or "القناة"
        lines = [f"📨 تقرير «{ch}»", "", st["verdict_text"], ""]
        if st["n"]:
            lines += [f"صفقات منفّذة: {st['n']} (رابحة {st['wins']} / خاسرة {st['losses']})",
                      f"صافي الربح: {st['pnl']:+.2f}$ · متوسط الصفقة {st['avg_pnl']:+.2f}$ ({st['avg_r']:+.2f}R)"]
            if st["sub_cost"]:
                lines.append(f"بعد خصم الاشتراك: {st['net_after_sub']:+.2f}$")
        if P["total"]:
            lines += ["", f"🧪 التتبع الافتراضي: {P['total']} توصية · منتهية {P['closed']} · مجموع {P['sum_r']:+.2f}R",
                      f"   (لو خاطرت 1% لكل توصية: {P['sum_r']:+.1f}% على المحفظة)"]
            if P["reach"]:
                lines.append("   وصلت للهدف 1: " + f"{P['reach'][0]}/{P['entered']}" +
                             (f" · الهدف 2: {P['reach'][1]}/{P['entered']}" if len(P["reach"]) > 1 else ""))
            RU = P.get("rules") or {}
            if RU.get("n"):
                lines.append(f"🆕 القاعدة الجديدة للوقف {RU['new_sum']:+.2f}R مقابل القديمة {RU['old_sum']:+.2f}R (على {RU['n']} توصية)")
            W = P.get("their") or {}
            if W.get("both_n"):
                lines.append(f"⚖️ بالوقف {W['ours_sum']:+.2f}R مقابل طريقتهم {W['theirs_sum']:+.2f}R (أعمق تراجع لهم {W['worst_mae']:.2f}R)")
            if P["claims"]:
                lines.append(f"🕵️ ادعاءات: صادقة {P['claims_true']} · مبالغ فيها {P['claims_false']} · خسائر لم تُعلن {P['silent_losses']}")
            op = P.get("op") or {}
            if op and any(op[k]["n"] for k in ("agree", "neutral", "against")):
                lines.append("🤖 رأي الوكيل: " + " · ".join(
                    f"{tgtrack.OP_AR[k]} {op[k]['n']} ({op[k]['avg']:+.2f}R)" for k in ("agree", "neutral", "against") if op[k]["n"]))
                lines.append("   الفلتر: " + op["filter"]["text"])
        return "\n".join(lines)

    def bot_brief(self):
        now = time.time()
        cl = self._day_closed(now - 86400)
        ag = [p for s_, p in cl if s_ != "telegram"]
        tgp = [p for s_, p in cl if s_ == "telegram"]
        rows = memory.equity_rows(self.mode, 26 * 3600)
        old = next((r["value"] for r in rows if r["ts"] >= now - 86400), None)
        ch = f" ({(self.equity / old - 1) * 100:+.2f}%)" if old else ""
        L = [f"☀️ صباح الخير — ملخص آخر 24 ساعة", "", self._state_line(),
             f"💼 الرصيد {self.equity:,.2f}$" + ch,
             f"🤖 صفقات الوكيل المغلقة: {len(ag)} · {sum(ag):+.2f}$",
             f"📨 صفقات القناة المغلقة: {len(tgp)} · {sum(tgp):+.2f}$"]
        if self.broker.positions:
            L += ["", "📂 المفتوحة الآن:"]
            for pos in self.broker.positions.values():
                up, _ = self._upnl(pos)
                L.append(f"   {pos['symbol'].split('/')[0]} {'شراء' if pos['side'] == 'long' else 'بيع'} {up:+.2f}$")
        btc = self.analysis.get("BTC/USDT") or {}
        if btc:
            L += ["", f"🌍 السوق: البيتكوين {btc.get('price', 0):,.0f}$ · {btc.get('label', '')}"]
        lg = [x for x in (memory.kv_get("tg_log", []) or []) if x.get("ts", 0) >= now - 86400]
        if lg:
            L.append(f"📥 توصيات القناة: {len(lg)} · نُفّذت {sum(1 for x in lg if x.get('status') == 'done')}")
        ch_ev = [e for e in memory.events(400) if e["ts"] >= now - 86400 and e["level"] == "learn"]
        if ch_ev:
            L += ["", f"🧠 ما غيّره الوكيل في نفسه ({len(ch_ev)}):"] + [f"   • {e['msg'][:110]}" for e in ch_ev[:3]]
        warn = [e for e in memory.events(400) if e["ts"] >= now - 86400 and e["level"] in ("error",)]
        if warn:
            L += ["", f"⚠️ تنبيهات ({len(warn)}):"] + [f"   • {e['msg'][:110]}" for e in warn[:3]]
        if getattr(self, "_studying", False):
            L.append(f"\n📚 الدراسة: {len(self.study.get('done', []))} عملة منتهية")
        return "\n".join(L)

    async def bot_sched_loop(self):
        """ملخص الصباح 8:00 يومياً، وتقرير القناة كل جمعة 9:00 (بتوقيتك)."""
        await asyncio.sleep(40)
        while True:
            try:
                if tgbot.BOT.bound:
                    loc = datetime.now(performance.LOCAL_TZ)
                    day = loc.strftime("%Y-%m-%d")
                    if loc.hour >= 8 and memory.kv_get("brief_day") != day and tgbot.BOT.cfg.get("brief", True):
                        memory.kv_set("brief_day", day)
                        await tgbot.BOT.send(self.bot_brief())
                    wk = loc.strftime("%G-W%V")
                    if loc.weekday() == 4 and loc.hour >= 9 and memory.kv_get("tg_week") != wk and \
                            (self.tg.cfg.get("channel") or memory.kv_get("tg_tracks")):
                        memory.kv_set("tg_week", wk)
                        await tgbot.BOT.send("📅 تقرير الجمعة\n\n" + self.bot_channel_report())
            except Exception as e:
                log.warning(f"bot sched: {e}")
            await asyncio.sleep(60)

    # ================================================================ 📨 توصيات تيليجرام
    TG_MAX_AGE = 180        # لا تُنفّذ توصية عمرها أكثر من 3 دقائق
    TG_RETURN_H = 48        # انتظار عودة السعر لمنطقة الدخول إذا كان قد ارتفع لحظة النشر
    TG_CATCHUP_AGE = 300    # رسائل فاتت أثناء إعادة التشغيل: حتى 5 دقائق (ومنطقة الدخول تحمي من السعر الذي ابتعد)
    TG_ZONE_TOL = 0.015     # ابتعاد مسموح عن منطقة الدخول

    def tg_trades(self):
        c = memory._conn()
        try:
            rows = c.execute("SELECT r_mult, pnl FROM trades WHERE strategy='telegram' AND mode=? AND shadow=0 "
                             "AND closed IS NOT NULL ORDER BY closed", (self.mode,)).fetchall()
        finally:
            c.close()
        return [(r[0] or 0.0, r[1] or 0.0) for r in rows]

    def tg_report(self):
        """تبويب «صفقات تلقرام»: هل القناة تستحق الاشتراك؟"""
        c = memory._conn()
        try:
            rows = [dict(r) for r in c.execute(
                "SELECT id, symbol, market, side, entry, stop, target, qty, leverage, exit, pnl, r_mult, exit_reason, "
                "opened, closed, meta FROM trades WHERE strategy='telegram' AND mode=? AND shadow=0 AND closed IS NOT NULL "
                "ORDER BY closed DESC", (self.mode,)).fetchall()]
        finally:
            c.close()
        for r in rows:
            try:
                m = json.loads(r.pop("meta") or "{}")
            except Exception:
                m = {}
            r["parsed"], r["text"] = m.get("tg_parsed"), m.get("tg_text")
            r["exit_ar"] = EXIT_AR.get(r["exit_reason"], r["exit_reason"])
        n = len(rows)
        pn = [r["pnl"] or 0.0 for r in rows]
        rs = [r["r_mult"] or 0.0 for r in rows]
        gw, gl = sum(x for x in pn if x > 0), -sum(x for x in pn if x < 0)
        avg_r = sum(rs) / n if n else 0.0
        sd = (sum((x - avg_r) ** 2 for x in rs) / (n - 1)) ** 0.5 if n > 1 else 0.0
        first = min((r["opened"] for r in rows), default=None)
        since = float(self.tg.cfg.get("since") or first or time.time())
        months = max(1 / 30, (time.time() - since) / (30 * 86400))
        sub = float(self.tg.cfg.get("sub_cost") or 0)
        lg = memory.kv_get("tg_log", []) or []
        reasons = collections.Counter((x.get("note") or "").split(" (")[0].split("(")[0][:60] for x in lg if x.get("status") == "skip")
        st = {"n": n, "wins": sum(1 for x in pn if x > 0), "losses": sum(1 for x in pn if x <= 0), "pnl": sum(pn),
              "gross_win": gw, "gross_loss": gl, "pf": (gw / gl) if gl else None, "avg_pnl": sum(pn) / n if n else 0.0,
              "avg_r": avg_r, "t": (avg_r / (sd / n ** 0.5)) if n > 1 and sd > 0 else 0.0,
              "avg_win": gw / max(1, sum(1 for x in pn if x > 0)), "avg_loss": gl / max(1, sum(1 for x in pn if x <= 0)),
              "best": max(pn, default=0.0), "worst": min(pn, default=0.0), "since": since, "months": months,
              "sub_cost": sub, "sub_total": sub * months, "net_after_sub": sum(pn) - sub * months,
              "signals": len(lg), "executed": sum(1 for x in lg if x.get("status") == "done"),
              "skipped": sum(1 for x in lg if x.get("status") == "skip"), "skip_reasons": reasons.most_common(6)}
        # الحكم
        if n < 10:
            v = ("wait", f"مبكر للحكم — {n} صفقة فقط. الحكم الموثوق يحتاج 20–30 صفقة على الأقل.")
        elif st["net_after_sub"] < 0 and avg_r <= 0:
            v = ("bad", "القناة خاسرة: متوسط الصفقة سالب والنتيجة لا تغطي الاشتراك — الأفضل إلغاؤه.")
        elif st["net_after_sub"] < 0:
            v = ("meh", "الصفقات رابحة قليلاً لكن الربح لا يغطي سعر الاشتراك بعد.")
        elif avg_r > 0 and st["t"] >= 2 and n >= 30:
            v = ("good", "القناة رابحة بدليل إحصائي قوي — تستحق الاستمرار.")
        else:
            v = ("ok", "القناة رابحة حتى الآن، لكن الدليل لم يصبح قوياً بعد — استمر وراقب.")
        st["verdict"], st["verdict_text"] = v
        open_ = []
        for pz in (self.broker.positions.values() if self.broker else []):
            if pz.get("strategy") != "telegram":
                continue
            px = self.prices.get(pz["symbol"], pz["entry"])
            d = 1 if pz["side"] == "long" else -1
            up = (px - pz["entry"]) * pz["qty"] * d + pz.get("realized", 0.0)
            m = pz.get("meta") or {}
            open_.append({"symbol": pz["symbol"], "side": pz["side"], "market": pz["market"], "leverage": pz["leverage"],
                          "entry": pz["entry"], "price": px, "stop": pz["stop"], "target": pz["target"], "upnl": up,
                          "r": up / pz["risk_usd"] if pz.get("risk_usd") else 0, "opened": pz["opened"],
                          "partial": bool(pz.get("partial")), "soft": m.get("tg_soft"), "tf": m.get("tg_tf"),
                          "parsed": m.get("tg_parsed"), "text": m.get("tg_text"), "hits": m.get("tg_hits", 0),
                          "ladder_n": m.get("tg_ladder_n", 1) if m.get("tg_ladder") else 0,
                          "ladder": (m.get("tg_ladder") or []) + [pz["target"]],
                          "add_px": (m.get("tg_add") or {}).get("px"), "budget": m.get("tg_budget"),
                          "targets": m.get("tg_targets") or [], "best": pz.get("best", pz["entry"]),
                          "sold": (m.get("tg_ladder") or [])[:m.get("tg_ladder_i", 0)], "be": bool(m.get("tg_be")), "id": pz["id"]})
        tracks = memory.kv_get("tg_tracks", []) or []
        paper = tgtrack.summary(tracks)
        tl = []
        for t in tracks[:60]:
            px = self.prices.get(f"{t['sym']}/USDT")
            tl.append({k_: t.get(k_) for k_ in ("id", "ts", "sym", "side", "state", "result", "hits", "touched", "claim", "parsed", "entry")}
                      | {"op": t.get("op"), "op_why": t.get("op_why"), "n_t": len(t.get("targets") or []), "r": tgtrack.live_r(t, px) if px and t.get("entry") else t.get("r"),
                         "w_r": tgtrack.w_live_r(t, px) if px and t.get("entry") else t.get("w_r"), "w_state": t.get("w_state"),
                         "n_r": tgtrack.n_live_r(t, px) if px and t.get("entry") and t.get("n_state") else t.get("n_r"),
                         "n_state": t.get("n_state"),
                         "w_res_ar": tgtrack.W_RES_AR.get(t.get("w_result"), ""), "w_mae": t.get("w_mae"),
                         "res_ar": tgtrack.RES_AR.get(t.get("result"), "")})
        pend = [{k_: w[k_] for k_ in ("sym", "side", "pref", "t1", "stop", "created", "exp")} | {"price": self.prices.get(w["sym"]), "runaway": bool(w.get("runaway"))}
                for w in memory.kv_get("tg_pending", []) or []]
        _, n_today = self._tg_today()
        cfg = self.tg.cfg
        limits = {"max_day": int(cfg.get("max_day") or 5), "max_open": int(cfg.get("max_open") or 3),
                  "max_share": float(cfg.get("max_share") or 0.6), "today": n_today, "limit_entry": bool(cfg.get("limit_entry", True))}
        return {"stats": st, "trades": rows[:200], "open": open_, "log": lg[:60], "paper": paper, "tracks": tl,
                "pending": pend, "limits": limits,
                "channel": (self.tg.cfg.get("channel") or {}).get("title")}

    def tg_summary(self):
        s = self.tg.summary()
        tr = self.tg_trades()
        n = len(tr)
        s["stats"] = {"n": n, "wins": sum(1 for r, _ in tr if r > 0), "avg_r": sum(r for r, _ in tr) / n if n else 0.0,
                      "pnl": sum(p for _, p in tr)}
        s["open"] = sum(1 for p in self.broker.positions.values() if p.get("strategy") == "telegram") if self.broker else 0
        return s

    async def tg_requeue_missed(self):
        """مرة واحدة: توصيات اعتُبرت «فاتت» خلال آخر 48 ساعة (قبل الإصدار 43) => تُعاد كانتظار لعودة السعر."""
        if memory.kv_get("tg_requeue_v43") or not self.tg.cfg.get("enabled") or not self.broker:
            return
        memory.kv_set("tg_requeue_v43", True)
        bases = self._tg_bases()
        lg = memory.kv_get("tg_log", []) or []
        n = 0
        for x in lg:
            if x.get("status") != "skip" or "فاتت" not in (x.get("note") or "") or time.time() - (x.get("ts") or 0) > 48 * 3600:
                continue
            p = tgparse.parse(x.get("text") or "", bases)
            if not tgparse.is_signal(p) or not p["stop"]:
                continue
            msg = {"id": x["id"], "ts": x["ts"], "text": x.get("text") or "", "reply_to": None, "status": "new", "note": ""}
            if not hasattr(self, "_open_lock"):
                self._open_lock = asyncio.Lock()
            async with self._open_lock:
                note = await self._tg_open(p, msg, allow_wait=bool(self.tg.cfg.get("limit_entry", True)))
            if note:
                continue
            self._tg_mark(x["id"], msg["status"], msg["note"] + " (أُعيدت بعد التحديث)")
            n += 1
        if n:
            memory.log_event(f"⏳ أُعيد فحص {n} توصية كانت «فاتت» — صارت تنتظر عودة السعر أو دخلت", "trade")

    async def tg_retry(self, mid):
        """🔁 زر «حاول الدخول»: إعادة محاولة توصية لم يدخلها الوكيل (بنفس الحماية: الوقف، المنطقة، الحدود).
        إن كان السعر فوق منطقة الدخول ينتظر عودته حتى 48 ساعة."""
        m = next((x for x in self.tg.msgs if x["id"] == mid), None)
        if not m:
            lg = memory.kv_get("tg_log", []) or []
            m = next((x for x in lg if x.get("id") == mid), None)
        if not m:
            return "skip", "الرسالة لم تعد موجودة في القائمة"
        if any((p.get("meta") or {}).get("tg_msg") == mid for p in self.broker.positions.values()):
            return "done", "هذه التوصية مفتوحة بالفعل"
        if any(w.get("id") == mid for w in memory.kv_get("tg_pending", []) or []):
            return "wait", "هذه التوصية تنتظر بالفعل"
        p = tgparse.parse(m.get("text") or "", self._tg_bases())
        if not tgparse.is_signal(p):
            return "skip", "لم أفهمها كتوصية (عملة/اتجاه/أرقام ناقصة)"
        if not p["stop"]:
            return "skip", "🛡️ توصية بلا وقف خسارة — لا تُنفّذ (حماية ثابتة)"
        if self.tg.cfg.get("paused"):
            return "skip", f"التنفيذ موقوف تلقائياً: {self.tg.cfg['paused']}"
        msg = {"id": mid, "ts": m.get("ts") or time.time(), "text": m.get("text") or "", "reply_to": m.get("reply_to"),
               "status": "new", "note": "", "parsed": tgparse.describe(p)}
        if not hasattr(self, "_open_lock"):
            self._open_lock = asyncio.Lock()
        async with self._open_lock:
            note = await self._tg_open(p, msg, allow_wait=bool(self.tg.cfg.get("limit_entry", True)))
        st, nt = (("skip", note) if note else (msg["status"], msg["note"]))
        self._tg_mark(mid, st, nt + " (🔁 محاولة يدوية)")
        for x in self.tg.msgs:
            if x["id"] == mid and not x.get("parsed"):
                x["parsed"] = msg["parsed"]
        lg = memory.kv_get("tg_log", []) or []
        if not any(x.get("id") == mid for x in lg):
            lg.insert(0, {"id": mid, "ts": msg["ts"], "parsed": msg["parsed"], "status": st, "note": nt + " (🔁 محاولة يدوية)", "text": msg["text"]})
            memory.kv_set("tg_log", lg[:300])
        memory.log_event(f"🔁 محاولة دخول يدوية لتوصية {msg['parsed']}: {nt}")
        return st, nt

    async def tg_recheck_unparsed(self):
        """مرة واحدة (v45): رسائل اعتُبرت «ليست توصية» خلال آخر 6 ساعات لأن عملتها على العقود فقط => تُعاد معالجتها."""
        if memory.kv_get("tg_recheck_v45"):
            return
        memory.kv_set("tg_recheck_v45", True)
        bases = self._tg_bases()
        for m in list(self.tg.msgs):
            if m.get("status") != "info" or m.get("note") != "ليست توصية" or time.time() - (m.get("ts") or 0) > 6 * 3600:
                continue
            p = tgparse.parse(m.get("text") or "", bases)
            if not tgparse.is_signal(p):
                continue
            msg = dict(m, status="new", note="", catchup=True)
            msg["parsed"] = tgparse.describe(p)
            try:
                await self._tg_track_add(msg, p)
            except Exception:
                pass
            if not self.tg.cfg.get("enabled") or not p["stop"]:
                continue
            if not hasattr(self, "_open_lock"):
                self._open_lock = asyncio.Lock()
            async with self._open_lock:
                note = await self._tg_open(p, msg, allow_wait=bool(self.tg.cfg.get("limit_entry", True)))
            m.update(parsed=msg["parsed"], status=msg["status"] if not note else "skip", note=(note or msg["note"]) + " (أُعيدت بعد التحديث)")
            memory.log_event(f"📨 أُعيدت معالجة توصية {msg['parsed']}: {m['note']}")
        self.tg.persist()

    async def tg_loop(self):
        await asyncio.sleep(20)
        try:
            await asyncio.sleep(40)  # بعد اتصال تيليجرام وتحميل الأسعار
            await self.tg_requeue_missed()
            await self.tg_recheck_unparsed()
        except Exception as e:
            log.warning(f"tg requeue: {e}")
        while True:
            try:
                await self.tg.keepalive()
                await self.tg_close_stops()
                try:
                    await self.revguard_step()
                except Exception as e:
                    log.warning(f"revguard: {e}")
                await self.tg_track_step()
                tr = self.tg_trades()
                if len(tr) >= 10 and not self.tg.cfg.get("paused"):
                    avg = sum(r for r, _ in tr[-20:]) / len(tr[-20:])
                    if avg <= -0.3:
                        why = f"القناة تخسر بوضوح: متوسط {avg:+.2f}R في آخر {len(tr[-20:])} توصية"
                        self.tg.set(paused=why)
                        memory.log_event(f"⛔ أُوقف تنفيذ توصيات تيليجرام تلقائياً — {why}", "error")
                        notify.send("⛔ أُوقفت توصيات القناة", why + ". لإعادة التشغيل: الإعدادات ← توصيات تيليجرام.",
                                    tags=["warning"], priority=4)
            except Exception as e:
                log.warning(f"tg_loop: {e}")
            await asyncio.sleep(60)

    TF_SEC = {"1h": 3600, "4h": 14400, "12h": 43200, "1d": 86400, "1w": 604800}

    async def tg_close_stops(self):
        """وقف القناة المشروط: يُغلق فقط إذا أغلقت شمعة الإطار المحدد خلف المستوى."""
        for pos in list(self.broker.positions.values()) if self.broker else []:
            m = pos.get("meta") or {}
            soft, tf = m.get("tg_soft"), m.get("tg_tf")
            d_ = 1 if pos.get("side") == "long" else -1
            if pos.get("strategy") != "telegram" or not soft or not tf or (pos["stop"] - soft) * d_ >= 0:
                continue  # الوقف على المنصة صار أعلى من وقف القناة: لا حاجة لمراقبة الإغلاق
            sec = self.TF_SEC.get(tf, 14400)
            last_close = int(time.time() // sec) * sec  # آخر حدّ شمعة (توقيت UTC كما في Binance)
            if m.get("tg_chk", 0) >= last_close or time.time() - last_close < 20 or last_close <= pos["opened"] - sec:
                continue
            try:
                rows = await self._ohlcv(pos["symbol"], tf, limit=3)
            except Exception as e:
                log.warning(f"tg close-stop ohlcv {pos['symbol']}: {e}")
                continue
            done = [r for r in rows if r[0] + sec * 1000 <= time.time() * 1000]
            if not done:
                continue
            m["tg_chk"] = last_close
            o_ts, close = done[-1][0] / 1000, float(done[-1][4])
            if o_ts + sec <= pos["opened"]:
                continue  # الشمعة أغلقت قبل فتح الصفقة
            long = pos["side"] == "long"
            if (close < soft) if long else (close > soft):
                memory.log_event(f"📨 {pos['symbol']}: أغلقت شمعة {tgparse.TF_AR.get(tf, tf)} عند {close:g} "
                                 f"{'تحت' if long else 'فوق'} وقف القناة {soft:g} — إغلاق حسب التوصية", "trade")
                await self._close(pos, self.prices.get(pos["symbol"]) or close, "signal_stop")

    def _tg_find(self, msg, p):
        tg_pos = [x for x in self.broker.positions.values() if x.get("strategy") == "telegram"]
        if msg.get("reply_to"):
            for x in tg_pos:
                if (x.get("meta") or {}).get("tg_msg") == msg["reply_to"]:
                    return x
        if p.get("symbol"):
            for x in tg_pos:
                if x["symbol"].split("/")[0] == p["symbol"]:
                    return x
        return tg_pos[0] if len(tg_pos) == 1 else None

    async def on_tg_message(self, msg):
        try:
            await self._tg_handle(msg)
        finally:
            if msg.get("parsed") and msg.get("status") in ("done", "skip", "error", "wait"):  # سجل دائم لكل توصية وماذا حدث لها
                lg = memory.kv_get("tg_log", []) or []
                lg = [x for x in lg if x.get("id") != msg["id"]]
                lg.insert(0, {k: msg.get(k) for k in ("id", "ts", "parsed", "status", "note", "text")})
                memory.kv_set("tg_log", lg[:300])
            self.tg.persist()

    # ---------------------------------------------------------------- أدوات مساعدة
    async def _tg_price(self, sym):
        price = self.prices.get(sym)
        if price:
            return price
        try:
            return await self._ticker_px(sym)
        except Exception:
            return None

    @staticmethod
    def _tg_scale(p, price):
        """مقياس السعر: بعض القنوات تكتب سعر عقد 1000PEPE وBinance Spot يعرض PEPE (فرق ×1000). يرجع (k, خطأ)."""
        import math
        ref = (sum(p["entries"][:2]) / len(p["entries"][:2])) if p["entries"] else float(p["stop"] or p["targets"][0])
        k = min((1.0, 1e3, 1e-3, 1e6, 1e-6), key=lambda k: abs(math.log(ref / (price * k))))
        if abs(math.log(ref / (price * k))) > math.log(1.35):
            return None, f"سعر التوصية ({ref:g}) لا يطابق سعر السوق ({price:g})"
        return k, None

    def _tg_mark(self, mid, status, note):
        """يحدّث حالة رسالة (بعد تنفيذ أمر انتظار مثلاً) في قائمة الرسائل والسجل الدائم."""
        for m in self.tg.msgs:
            if m["id"] == mid:
                m.update(status=status, note=note)
        lg = memory.kv_get("tg_log", []) or []
        for x in lg:
            if x.get("id") == mid:
                x.update(status=status, note=note)
        memory.kv_set("tg_log", lg)
        self.tg.persist()

    def _tg_today(self):
        day = datetime.now(performance.LOCAL_TZ).strftime("%Y-%m-%d")
        st = memory.kv_get("tg_day", {}) or {}
        return day, (st.get("n", 0) if st.get("d") == day else 0)

    def _tg_count_exec(self):
        day, n = self._tg_today()
        memory.kv_set("tg_day", {"d": day, "n": n + 1})

    # ---------------------------------------------------------------- 🧪 التتبع الافتراضي + 🕵️ الادعاءات
    def _tg_opinion(self, sym, side):
        """🤖 رأي الوكيل بأدواته: اتجاه العملة (عدة أطر)، اتجاه البيتكوين، حالة السوق، التشبع."""
        a = self.analysis.get(sym)
        if not a:
            return None, ["العملة خارج قائمة تحليل الوكيل"]
        d = 1 if side == "long" else -1
        score, why = 0.0, []
        mtf = a.get("mtf") or 0
        if mtf:
            score += 1 if mtf == d else -1
            why.append(f"اتجاه العملة {'مع' if mtf == d else 'ضد'} التوصية")
        btc = getattr(self, "_btc_mtf", 0) or 0
        if btc and sym != "BTC/USDT":
            score += 0.5 if btc == d else -0.5
            why.append(f"البيتكوين {'يدعم' if btc == d else 'يعاكس'}")
        reg = a.get("regime")
        if reg == HIGH_RISK:
            score -= 1
            why.append("السوق في حالة خطر عالٍ")
        elif reg in (TREND_UP, TREND_DOWN):
            ok = (reg == TREND_UP) == (d == 1)
            score += 0.5 if ok else -0.5
            why.append(f"الحالة: {a.get('label', reg)}")
        rsi = a.get("rsi") or 50
        if (d == 1 and rsi >= 75) or (d == -1 and rsi <= 25):
            score -= 0.5
            why.append(f"RSI {rsi:.0f} متشبع")
        op = "agree" if score >= 1 else "against" if score <= -1 else "neutral"
        return op, why

    async def _tg_track_add(self, msg, p):
        tracks = memory.kv_get("tg_tracks", []) or []
        old = next((t for t in tracks if t["id"] == msg["id"]), None)
        if old and old.get("entry") is not None:
            return  # بدأ تتبعها: التعديل لا يغيّرها
        sym = f"{p['symbol']}/USDT"
        price = await self._tg_price(sym)
        k, err = self._tg_scale(p, price) if price else (None, "غير متاحة")
        if k is None:
            tr = {"id": msg["id"], "ts": msg["ts"], "sym": p["symbol"], "side": p["side"], "entries": p["entries"],
                  "targets": p["targets"], "stop": p["stop"], "tf": p.get("stop_tf"), "state": "done",
                  "result": "unmatched", "entry": None, "hits": 0, "touched": 0, "r": None, "claim": None, "last": 0}
        else:
            tr = tgtrack.new_track(msg["id"], msg["ts"], p, price, k)
        tr["parsed"] = tgparse.describe(p)
        tr["op"], tr["op_why"] = self._tg_opinion(f"{p['symbol']}/USDT", p["side"])
        msg["op"] = tr["op"]
        tracks = [t for t in tracks if t["id"] != msg["id"]]
        tracks.insert(0, tr)
        memory.kv_set("tg_tracks", tracks[:300])

    async def tg_track_step(self):
        tracks = memory.kv_get("tg_tracks", []) or []
        now_ms, n, changed = time.time() * 1000, 0, False
        for tr in tracks:
            if not tgtrack.active(tr) or now_ms - tr["last"] < (tgtrack.BAR + 20) * 1000 or n >= 20:
                continue
            n += 1
            try:
                rows = await self._ohlcv(f"{tr['sym']}/USDT", "5m", since=int(tr["last"]), limit=500)
            except Exception as e:
                log.warning(f"tg track {tr['sym']}: {e}")
                continue
            rows = [r for r in rows if r[0] + tgtrack.BAR * 1000 <= now_ms]
            if rows:
                before = tr["state"], tr.get("result")
                tgtrack.step(tr, rows)
                changed = True
                if tr["state"] == "done" and before[0] != "done" and tr.get("r") is not None:
                    memory.log_event(f"🧪 التتبع الافتراضي: توصية {tr['sym']} انتهت — {tgtrack.RES_AR.get(tr['result'], tr['result'])} "
                                     f"({tr['hits']}/{len(tr['targets'])} أهداف، {tr['r']:+.2f}R)")
        if changed:
            memory.kv_set("tg_tracks", tracks)

    def _tg_track_event(self, msg, p, kind):
        tracks = memory.kv_get("tg_tracks", []) or []
        tr = next((t for t in tracks if msg.get("reply_to") and t["id"] == msg["reply_to"]), None) or \
            next((t for t in tracks if p.get("symbol") and t["sym"] == p["symbol"]), None)
        if not tr or not tr.get("entry"):
            return
        px = self.prices.get(f"{tr['sym']}/USDT")
        if px:
            tgtrack.channel_event(tr, kind, px, msg["ts"])
            memory.kv_set("tg_tracks", tracks)

    def _tg_claim(self, msg, p, claim):
        tracks = memory.kv_get("tg_tracks", []) or []
        tr = None
        if msg.get("reply_to"):
            tr = next((t for t in tracks if t["id"] == msg["reply_to"]), None)
        if not tr and p.get("symbol"):
            tr = next((t for t in tracks if t["sym"] == p["symbol"]), None)
        if not tr:
            return "ادعاء من القناة لكن لم أجد توصيتها"
        if claim == -1:
            tr["claim"] = tr["claim"] if tr.get("claim") not in (None, -1) else -1
            note = f"القناة أعلنت ضرب الوقف في {tr['sym']}"
        else:
            tr["claim"] = max(claim, tr["claim"] if tr.get("claim") not in (None, -1) else 0)
            note = f"🕵️ القناة تقول: {tr['sym']} {'حققت كل الأهداف' if claim == 99 else f'حققت الهدف {claim}'} — سأقارنه بالسوق"
        tr["claim_ts"] = msg["ts"]
        memory.kv_set("tg_tracks", tracks)
        return note

    # ---------------------------------------------------------------- ⏳ أوامر الانتظار (الشراء من أسفل المنطقة)
    TG_WAIT_H = 12

    async def tg_pending_loop(self):
        await asyncio.sleep(30)
        while True:
            try:
                await self.tg_pending_step()
            except Exception as e:
                log.warning(f"tg pending: {e}")
            await asyncio.sleep(15)

    async def tg_tranche_step(self):
        """💵 الدفعة الثانية: تُنفّذ إذا نزل السعر لسعر الدخول الثاني، وتُلغى بعد الهدف الأول أو بعد 72 ساعة."""
        for pos in list(self.broker.positions.values()) if self.broker else []:
            m = pos.get("meta") or {}
            ad = m.get("tg_add")
            if pos.get("strategy") != "telegram" or not ad:
                continue
            d = 1 if pos["side"] == "long" else -1
            if pos.get("partial") or m.get("tg_hits") or time.time() > ad["exp"]:
                m["tg_add"] = None
                memory.log_event(f"💵 {pos['symbol']}: أُلغيت الدفعة الثانية ({'تحقق الهدف الأول' if pos.get('partial') or m.get('tg_hits') else 'انتهت 72 ساعة'}) — نكمل بالدفعة الأولى")
                self.broker._save()
                continue
            try:
                price = await self._ticker_px(pos["symbol"])
            except Exception:
                price = self.prices.get(pos["symbol"])
            if not price or (price - ad["px"]) * d > 0:
                continue
            m["tg_add"] = None
            await self._tg_add_qty(pos, ad["usd"] / price, price, "💵 الدفعة الثانية")

    async def _tg_add_qty(self, pos, qty, price, label):
        """يضيف كمية بشرط ألا تتجاوز الخسارة الكلية عند الوقف ميزانية المخاطرة. يرجع ملاحظة."""
        m = pos.get("meta") or {}
        d = 1 if pos["side"] == "long" else -1
        per = (price - pos["stop"]) * d
        if per <= 0:
            return f"{label}: السعر عند الوقف أو تحته — لا إضافة"
        budget = float(m.get("tg_budget") or pos["risk_usd"])
        cur = max(0.0, pos["qty"] * (pos["entry"] - pos["stop"]) * d)
        allowed = max(0.0, budget * 1.02 - cur) / per
        q = min(qty, allowed)
        if q * price < self._min_cost(pos["symbol"], pos["market"]):
            note = f"{label}: ميزانية المخاطرة ({budget:.2f}$) مستهلكة — لا إضافة"
            memory.log_event(f"{pos['symbol']}: {note}")
            return note
        try:
            fill = await self.broker.add(pos, q, price)
        except Exception as e:
            note = f"{label}: فشلت الإضافة على Binance ({str(e)[:120]})"
            memory.log_event(f"⚠️ {pos['symbol']}: {note}", "warn")
            return note
        pos["risk_usd"] = max(pos["risk_usd"], pos["qty"] * (pos["entry"] - pos["init_stop"]) * d)
        note = f"{label}: أُضيف {q * fill:.2f}$ عند {fill:.6g} · متوسط الدخول الآن {pos['entry']:.6g} · أقصى خسارة عند الوقف {pos['risk_usd']:.2f}$"
        memory.log_event(f"{pos['symbol']}: {note}", "trade")
        notify.send(f"{label} {pos['symbol'].split('/')[0]}", note, tags=["heavy_plus_sign"])
        return note

    # ================================================================ 📉 الدخول الأذكى
    def _pend_entries(self):
        if not hasattr(self, "_pe"):
            self._pe = memory.kv_get("entry_pending", {}) or {}
        return self._pe

    def smart_entry_on(self):
        return bool(memory.kv_get(f"smart_entry_{self.mode}", True))

    def _entry_lab_add(self, sym, sig, price, pref):
        recs = memory.kv_get(f"entry_lab_{self.mode}", []) or []
        recs.append({"sym": sym, "side": sig.side, "ts": time.time(), "price": price, "pref": pref,
                     "stop": sig.stop, "target": sig.target, "r_m": None})
        memory.kv_set(f"entry_lab_{self.mode}", recs[-300:])

    async def entry_step(self):
        pend = self._pend_entries()
        if not pend:
            return
        for sym, w in list(pend.items()):
            pos, d = w["pos"], (1 if w["side"] == "long" else -1)
            try:
                price = await self._ticker_px(sym)
            except Exception:
                price = self.prices.get(sym)
            if not price:
                continue
            why = None
            if w.get("mode", self.mode) != self.mode:
                why = "تبدّل الحساب (حقيقي/تجريبي) أثناء الانتظار"
            elif time.time() > w["exp"]:
                why = f"انتهت {entrylab.WAIT_BARS} ساعات دون ارتداد — فاتت"
            elif (price - w["run"]) * d >= 0:
                why = "السعر هرب نحو الهدف دون ارتداد — فاتت"
            elif (price - pos["stop"]) * d <= 0:
                why = "السعر نزل للوقف قبل الدخول — وفّرنا خسارة ✅"
            elif (price - w["pref"]) * d <= 0:
                if self.risk.frozen or self.data_stale() or not self.running:
                    why = "التداول متوقف لحظة الوصول للسعر"
                elif len(self.broker.positions) >= settings.max_open_positions or \
                        any(x["symbol"] == sym for x in self.broker.positions.values()):
                    why = "لا مكان لصفقة جديدة"
                else:
                    pend.pop(sym, None)
                    memory.kv_set("entry_pending", pend)
                    try:
                        pos = await self.broker.open(pos, price)
                    except Exception as e:
                        memory.log_event(f"❌ فشل فتح {sym} (دخول أذكى): {e}", "warn")
                        continue
                    pos["risk_usd"] = pos["qty"] * abs(pos["entry"] - pos["stop"])
                    self._agent_count()
                    save = abs(w["price"] - pos["entry"]) / w["price"]
                    side_ar = "شراء" if w["side"] == "long" else "بيع"
                    memory.log_event(f"📈 فتح {side_ar} {sym} ({pos['market']} x{pos['leverage']}) | {STRATEGY_AR[pos['strategy']]} | "
                                     f"📉 دخول أذكى بسعر أفضل بـ {save:.2%} ({pos['entry']:.6g} بدل {w['price']:.6g}) — "
                                     f"مخاطرة أقل {pos['risk_usd']:.2f}$ بنفس الهدف", "trade")
                    notify.send(f"📈 {side_ar} {sym.split('/')[0]} (دخول أذكى)",
                                f"{STRATEGY_AR[pos['strategy']]}\nدخول {pos['entry']:.6g} بدل {w['price']:.6g} (أفضل بـ {save:.2%})\n"
                                f"وقف {pos['stop']:.6g} · هدف {pos['target']:.6g}", tags=["chart_with_upwards_trend"])
                    continue
            if why:
                pend.pop(sym, None)
                memory.kv_set("entry_pending", pend)
                memory.log_event(f"📉 دخول أذكى {sym}: أُلغي — {why}")

    async def entry_lab_step(self):
        """يقيّم الإشارات القديمة (72 ساعة) بالسياستين، ويقرر: هل الانتظار أفضل من الشراء الفوري؟"""
        key = f"entry_lab_{self.mode}"
        recs = memory.kv_get(key, []) or []
        n = 0
        for r in recs:
            if r.get("r_m") is not None or time.time() - r["ts"] < entrylab.LIFE_BARS * 3600 + 600 or n >= 10:
                continue
            n += 1
            try:
                bars = await self._ohlcv(r["sym"], "1h", since=int(r["ts"] * 1000), limit=entrylab.LIFE_BARS + 2)
            except Exception:
                continue
            bars = [b for b in bars if b[0] / 1000 >= r["ts"] - 60]
            if bars:
                r["r_m"], r["r_s"], r["wait"] = entrylab.evaluate(r, bars)
        if n:
            memory.kv_set(key, recs)
        sm = entrylab.summary(recs)
        on = self.smart_entry_on()
        if sm["n"] >= entrylab.MIN_N:
            if on and sm["diff"] < -0.05:
                memory.kv_set(f"smart_entry_{self.mode}", False)
                memory.log_event(f"📉 الدخول الأذكى أُوقف تلقائياً: على {sm['n']} إشارة كان الانتظار أسوأ "
                                 f"({sm['avg_s']:+.2f}R مقابل {sm['avg_m']:+.2f}R للشراء الفوري) — عودة للشراء الفوري", "learn")
            elif not on and sm["diff"] > 0.05:
                memory.kv_set(f"smart_entry_{self.mode}", True)
                memory.log_event(f"📉 الدخول الأذكى أُعيد تلقائياً: الانتظار أفضل ({sm['avg_s']:+.2f}R مقابل {sm['avg_m']:+.2f}R)", "learn")
        return sm

    async def tg_pending_step(self):
        await self.entry_step()
        await self.tg_tranche_step()
        pend = memory.kv_get("tg_pending", []) or []
        if not pend:
            return
        keep = []
        for w in pend:
            sym, d = w["sym"], (1 if w["side"] == "long" else -1)
            try:
                price = await self._ticker_px(sym)  # سعر لحظي
            except Exception:
                price = self.prices.get(sym)
            if not price:
                keep.append(w)
                continue
            why = None
            if time.time() > w["exp"]:
                why = f"انتهت مدة الانتظار ({self.TG_RETURN_H if w.get('runaway') else self.TG_WAIT_H} ساعة) دون عودة السعر إلى {w['pref']:.6g}"
            elif (price - w["t1"]) * d >= 0:
                why = "وصل السعر لآخر هدف — انتهت التوصية قبل الدخول" if w.get("runaway") else "وصل السعر للهدف الأول قبل الدخول — فاتت"
            elif (price - w["stop"]) * d <= 0:
                why = "وصل السعر للوقف قبل الدخول — أُلغيت (وفّرنا خسارة)"
            elif (price - w["pref"]) * d <= 0:
                if not self.tg.cfg.get("enabled") or self.tg.cfg.get("paused"):
                    why = "التنفيذ أُوقف أثناء الانتظار"
                else:
                    if not hasattr(self, "_open_lock"):
                        self._open_lock = asyncio.Lock()
                    msg = dict(w["msg"], status="new", note="")
                    async with self._open_lock:
                        note = await self._tg_open(w["p"], msg, allow_wait=False, from_pending=True)
                    if note:
                        why = note
                    else:
                        self._tg_mark(w["id"], "done", msg.get("note", "نُفّذت") + " (من أمر الانتظار ✅ بسعر أفضل)")
                        continue
            if why:
                self._tg_mark(w["id"], "skip", why)
                memory.log_event(f"⏳ أمر انتظار {sym}: {why}")
                continue
            keep.append(w)
        memory.kv_set("tg_pending", keep)

    # ---------------------------------------------------------------- 🎯 جني الأرباح المتدرج
    async def _tg_raise(self, pos, new_stop):
        long = pos["side"] == "long"
        if (new_stop > pos["stop"]) if long else (new_stop < pos["stop"]):
            await self.broker.update_stop(pos, new_stop)
            return True
        return False

    async def _tg_ladder(self, pos, p):
        """v2 (القاعدة الجديدة): لا يُنقل الوقف للدخول بعد الهدف الأول. ينتقل للدخول فقط عندما يبتعد السعر
        نصف مسافة الوقف، وبعد الهدف الثاني يُخفّض الخسارة الممكنة للنصف. الصفقات القديمة تبقى على قاعدتها."""
        m = pos.get("meta") or {}
        if m.get("tg_rule") != 2:
            return await self._tg_ladder_v1(pos, p)
        long = pos["side"] == "long"
        d = 1 if long else -1
        ref = m.get("tg_soft") or pos["init_stop"]
        R0 = abs(pos["entry"] - ref) or 1e-12
        sym = pos["symbol"].split("/")[0]
        if not m.get("tg_be") and (p - pos["entry"]) * d >= 0.5 * R0:
            m["tg_be"] = True
            if await self._tg_raise(pos, pos["entry"]):
                memory.log_event(f"🛡️ {pos['symbol']}: صعدت الصفقة نصف مسافة الوقف — الوقف الآن على سعر الدخول (لا خسارة بعد الآن)", "trade")
                notify.send(f"🛡️ {sym}: الصفقة صارت بلا خسارة", f"الوقف نُقل لسعر الدخول {pos['entry']:.6g}.", tags=["shield"])
        levels, i = m.get("tg_ladder") or [], m.get("tg_ladder_i", 0)
        if i >= len(levels):
            return
        lvl = levels[i]
        if not ((p >= lvl) if long else (p <= lvl)):
            return
        m["tg_ladder_i"] = i + 1
        left = m.get("tg_ladder_n", len(levels) + 1) - i
        try:
            res = await self.broker.close_partial(pos, p, 1.0 / left)
        except Exception as e:
            res = None
            memory.log_event(f"⚠️ تعذّر جني الربح عند الهدف {i + 1} في {pos['symbol']}: {e}", "warn")
        if res:
            pos["realized"] = pos.get("realized", 0.0) + res[1]
        else:
            m["tg_ladder_i"] = len(levels)
        pos["partial"] = True
        m["tg_hits"] = i + 1
        if m.get("tg_be"):
            ns = pos["entry"] if i == 0 else (max(pos["entry"], levels[i - 1]) if long else min(pos["entry"], levels[i - 1]))
            how = "يتبع الأهداف"
        elif i >= 1:
            ns = pos["entry"] - d * 0.5 * R0
            how = "الخسارة الممكنة خُفّضت للنصف"
        else:
            ns, how = None, "الوقف باقٍ مكانه (يُعطى للصفقة مساحة)"
        if ns is not None:
            await self._tg_raise(pos, ns)
        memory.log_event(f"🎯 {pos['symbol']}: تحقق الهدف {i + 1}" + (f" — أُغلق جزء ({res[1]:+.2f}$)" if res else "") +
                         f" · {how} · الوقف {pos['stop']:.6g}", "trade")
        if res:
            notify.send(f"🎯 {sym}: الهدف {i + 1} ✅ {res[1]:+.2f}$", f"أُغلق جزء من الصفقة · {how}.", tags=["dart"])

    async def _tg_ladder_v1(self, pos, p):
        m = pos.get("meta") or {}
        levels, i = m.get("tg_ladder") or [], m.get("tg_ladder_i", 0)
        if i >= len(levels):
            return
        long = pos["side"] == "long"
        lvl = levels[i]
        if not ((p >= lvl) if long else (p <= lvl)):
            return
        m["tg_ladder_i"] = i + 1
        left = m.get("tg_ladder_n", len(levels) + 1) - i
        try:
            res = await self.broker.close_partial(pos, p, 1.0 / left)
        except Exception as e:
            res = None
            memory.log_event(f"⚠️ تعذّر جني الربح عند الهدف {i + 1} في {pos['symbol']}: {e}", "warn")
        if res:
            fill, pnl = res
            pos["realized"] = pos.get("realized", 0.0) + pnl
        else:
            m["tg_ladder_i"] = len(levels)  # الكمية صغيرة جداً للتقسيم: الباقي يجري للهدف الأخير
        pos["partial"] = True
        new_stop = pos["entry"] if i == 0 else levels[i - 1]
        if (new_stop > pos["stop"]) if long else (new_stop < pos["stop"]):
            await self.broker.update_stop(pos, new_stop)
        m["tg_hits"] = i + 1
        sym = pos["symbol"].split("/")[0]
        memory.log_event(f"🎯 {pos['symbol']}: تحقق الهدف {i + 1}" + (f" — أُغلق جزء ({res[1]:+.2f}$)" if res else "") +
                         f" · الوقف الآن {pos['stop']:.6g}", "trade")
        if res:
            notify.send(f"🎯 {sym}: الهدف {i + 1} ✅ {res[1]:+.2f}$", f"أُغلق جزء من الصفقة، والوقف رُفع إلى {pos['stop']:.6g}.",
                        tags=["dart"])

    # ---------------------------------------------------------------- استقبال الرسائل
    async def _tg_handle(self, msg):
        """رسالة جديدة من القناة: توصية => تتبع افتراضي + تنفيذ بحماية ثابتة. متابعة => على صفقتها. ادعاء => يُقارن بالسوق."""
        bases = self._tg_bases()
        p = tgparse.parse(msg["text"], bases)
        msg["parsed"] = tgparse.describe(p) if (p["symbol"] or p["side"]) else None

        def skip(note, status="skip"):
            msg.update(status=status, note=note)
            memory.log_event(f"📨 توصية {msg['parsed'] or ''}: {note}")

        if time.time() - msg["ts"] > (self.TG_CATCHUP_AGE if msg.get("catchup") else self.TG_MAX_AGE):
            return skip("رسالة قديمة — لا تُنفّذ", "skip_old")
        sig_like = tgparse.is_signal(p) and bool(p["stop"] or p["entries"])
        claim = None if sig_like else tgtrack.parse_claim(msg["text"])
        claim_note = self._tg_claim(msg, p, claim) if claim is not None else None
        if (p["close"] or p["breakeven"]) and not sig_like:
            self._tg_track_event(msg, p, "close" if p["close"] else "be")
        if p.get("dca") and not sig_like and not p["close"]:
            pos = self._tg_find(msg, p)
            if not pos:
                return msg.update(status="info", note="أمر تدعيم لكن لا توجد صفقة مفتوحة من القناة تخصه")
            if not self.tg.cfg.get("enabled"):
                return msg.update(status="info", note="أمر تدعيم — التنفيذ متوقف")
            m = pos.get("meta") or {}
            m["tg_add"] = None  # التدعيم يستخدم نفس ميزانية الدفعة الثانية
            price = await self._tg_price(pos["symbol"]) or pos["entry"]
            note = await self._tg_add_qty(pos, 0.5 * float(m.get("tg_init_usd") or pos["notional"]) / price, price, "➕ تدعيم")
            return msg.update(status="done" if "أُضيف" in note else "skip", note=note)
        if (p["close"] or p["breakeven"]) and not sig_like:
            pos = self._tg_find(msg, p)
            if not pos:
                return msg.update(status="info", note=claim_note or "أمر متابعة لكن لا توجد صفقة مفتوحة من القناة تخصه")
            price = self.prices.get(pos["symbol"]) or pos["entry"]
            if p["close"]:
                await self._close(pos, price, "signal")
                return msg.update(status="done", note=f"أُغلقت صفقة {pos['symbol']} حسب القناة")
            d = 1 if pos["side"] == "long" else -1
            if (pos["entry"] - pos["stop"]) * d > 0 and (price - pos["entry"]) * d > 0:
                await self.broker.update_stop(pos, pos["entry"])
                return msg.update(status="done", note=f"نُقل وقف {pos['symbol']} إلى سعر الدخول")
            return msg.update(status="info", note="طلب نقل الوقف للدخول — السعر لم يتجاوز الدخول بعد، أُبقي الوقف كما هو")
        if claim_note:
            return msg.update(status="info", note=claim_note)
        if not tgparse.is_signal(p):
            return msg.update(status="info", note="ليست توصية")
        try:
            await self._tg_track_add(msg, p)  # 🧪 كل توصية تُتابع على الورق، نُفّذت أم لا
        except Exception as e:
            log.warning(f"tg track add: {e}")
        cfg = self.tg.cfg
        if msg["ts"] < float(cfg.get("since") or 0):
            return skip("قبل بدء المتابعة — تُتابع على الورق فقط", "skip_old")
        if not cfg.get("enabled"):
            return skip("التنفيذ متوقف (فعّله من الإعدادات) — تُتابع على الورق فقط")
        if cfg.get("paused"):
            return skip(f"التنفيذ موقوف تلقائياً: {cfg['paused']}")
        if not p["stop"]:
            return skip("🛡️ توصية بلا وقف خسارة — لا تُنفّذ (حماية ثابتة)")
        if msg.get("op") == "against" and cfg.get("agent_filter", True):
            ev = tgtrack.filter_evidence(memory.kv_get("tg_tracks", []) or [])
            if ev["active"]:
                return skip("🤖 الوكيل يخالف هذه التوصية، والأرقام أثبتت أن التوصيات التي يخالفها تخسر — تُتابع على الورق فقط")
        if not hasattr(self, "_open_lock"):
            self._open_lock = asyncio.Lock()
        async with self._open_lock:
            note = await self._tg_open(p, msg, allow_wait=bool(cfg.get("limit_entry", True)))
        if note:
            skip(note)

    def _tg_limits(self, from_pending):
        """🚦 حدود القناة: عدد يومي، صفقات مفتوحة معاً. يرجع سبب الرفض أو None."""
        cfg = self.tg.cfg
        _, n_today = self._tg_today()
        if n_today >= int(cfg.get("max_day") or 5):
            return f"🚦 بلغ الحد اليومي لتوصيات القناة ({int(cfg.get('max_day') or 5)} صفقات اليوم)"
        n_open = sum(1 for x in self.broker.positions.values() if x.get("strategy") == "telegram")
        n_pend = 0 if from_pending else sum(1 for w in memory.kv_get("tg_pending", []) or [] if not w.get("runaway"))
        if n_open + n_pend >= int(cfg.get("max_open") or 3):
            return f"🚦 بلغ الحد الأقصى لصفقات القناة المفتوحة معاً ({int(cfg.get('max_open') or 3)})"
        return None

    async def _tg_open(self, p, msg, allow_wait=True, from_pending=False):
        """يرجع سبب التجاوز (نص) أو None عند التنفيذ أو إنشاء أمر انتظار."""
        if self.risk.frozen:
            return f"التداول مجمّد: {self.risk.frozen_reason}"
        if self.data_stale():
            return "📡 بيانات الأسعار متأخرة — لا صفقات جديدة"
        if len(self.broker.positions) >= settings.max_open_positions:
            return f"🚦 الحد العام للصفقات المفتوحة ممتلئ ({settings.max_open_positions}) — يمكنك رفعه من الإعدادات ← حدود الصفقات"
        lim = self._tg_limits(from_pending)
        if lim:
            return lim
        sym = f"{p['symbol']}/USDT"
        if any(x["symbol"] == sym for x in self.broker.positions.values()):
            return f"توجد صفقة مفتوحة على {sym}"
        if not from_pending and any(w["sym"] == sym for w in memory.kv_get("tg_pending", []) or []):
            return f"يوجد أمر انتظار على {sym}"
        price = await self._tg_price(sym)
        if not price:
            return f"{sym} غير متاحة على Binance"
        k, err = self._tg_scale(p, price)
        if err:
            return err
        if k != 1.0:
            p = dict(p, entries=[x / k for x in p["entries"]], targets=[x / k for x in p["targets"]], stop=p["stop"] / k)
        side, stop = p["side"], float(p["stop"])
        d = 1 if side == "long" else -1
        soft = None
        if p.get("stop_tf"):  # وقف بإغلاق شمعة: نراقب الإغلاق، ووقف صلب أبعد قليلاً على المنصة ضد الانهيار المفاجئ
            soft = stop
            if (price - soft) * d <= price * 0.002:
                return f"السعر الحالي ({price:g}) عند مستوى الوقف أو تحته"
            stop = soft - d * max(0.35 * (price - soft) * d, price * 0.01)
        dist = (price - stop) * d
        # ⏳ السعر ارتفع قليلاً عن منطقة الدخول (أو تجاوز الهدف الأول) لحظة النشر: لا نعتبرها فائتة —
        #    ننتظر عودته إلى أعلى منطقة الدخول (حتى 48 ساعة) ثم ندخل بنفس شروط التوصية
        if p["entries"] and not from_pending:
            lo_, hi_ = min(p["entries"]), max(p["entries"])
            edge = hi_ * (1 + self.TG_ZONE_TOL) if d == 1 else lo_ * (1 - self.TG_ZONE_TOL)
            past_t1 = bool(p["targets"]) and (price - p["targets"][0]) * d > -price * 0.002
            if (price - edge) * d > 0 or past_t1:
                last_t = p["targets"][-1] if p["targets"] else None
                if last_t is not None and (price - last_t) * d >= 0:
                    return "السعر وصل لآخر هدف — انتهت التوصية قبل الدخول"
                pend = memory.kv_get("tg_pending", []) or []
                pend.append({"id": msg["id"], "msg": {k_: msg.get(k_) for k_ in ("id", "ts", "text", "reply_to")},
                             "p": dict(p, entries=[x * k for x in p["entries"]], targets=[x * k for x in p["targets"]],
                                       stop=(soft if soft else stop) * k),
                             "sym": sym, "side": side, "pref": edge, "t1": last_t if last_t is not None else price + d * 10 * dist,
                             "stop": soft if soft else stop, "created": time.time(), "exp": time.time() + self.TG_RETURN_H * 3600,
                             "runaway": True})
                memory.kv_set("tg_pending", pend)
                msg.update(status="wait", note=f"⏳ السعر ({price:.6g}) {'فوق' if d == 1 else 'تحت'} منطقة الدخول الآن — ينتظر عودته إلى "
                                               f"{edge:.6g} ويدخل تلقائياً (حتى {self.TG_RETURN_H} ساعة)")
                memory.log_event(f"⏳ {sym}: {msg['note']}")
                return None
        if dist <= price * 0.002:
            return f"السعر الحالي ({price:g}) تجاوز الوقف أو قريب جداً منه"
        if dist > price * 0.25:
            return "الوقف بعيد جداً (أكثر من 25%) — مخاطرة غير منطقية"
        tgts = [t for t in p["targets"] if (t - price) * d > price * 0.002]
        if p["targets"] and len(tgts) < len(p["targets"]):
            return "السعر وصل للهدف الأول أو تجاوزه — فاتت الفرصة"
        base = p["symbol"]
        meme = self.is_meme(sym) or base in MEME_BASES
        spot_only = (not has_futures(self.fut, sym)) or self.futures_empty() or meme or p.get("market") == "spot"
        if spot_only and side == "short":
            return "البيع على المكشوف يحتاج عقود (غير متاحة لهذه العملة/الحساب)"
        if spot_only and not self._spot_has(sym):
            return ("العملة متاحة على العقود فقط في Binance" + (" ورصيد العقود فارغ" if self.futures_empty() else
                    " لكنها عملة ميم (الميم على سبوت فقط للحماية)" if meme else ""))
        if p["entries"]:
            lo, hi = min(p["entries"]), max(p["entries"])
            if (d == 1 and price > hi * (1 + self.TG_ZONE_TOL)) or (d == -1 and price < lo * (1 - self.TG_ZONE_TOL)):
                return f"السعر ({price:g}) ابتعد عن منطقة الدخول ({lo:g}–{hi:g}) — فاتت الفرصة"
        target = tgts[-1] if tgts else price + d * 2 * dist
        market = "spot" if spot_only else "futures"
        lev = 1 if market == "spot" else max(1, min(int(p.get("leverage") or 3), int(self.tg.cfg.get("max_lev") or 5), 5))
        lev_note = ""
        if market == "futures":  # 🛡️ سعر التصفية (Isolated) يجب أن يبقى أبعد بكثير من الوقف
            safe = max(1, int(1 / (1.5 * dist / price + 0.01)))
            if safe < lev:
                lev_note = f" · الرافعة خُفّضت من {lev}x إلى {safe}x حتى لا تأتي التصفية قبل الوقف"
                lev = safe
        risk_pct = min(0.02, max(0.002, float(self.tg.cfg.get("risk") or 0.01)))
        risk_usd = self.equity * risk_pct
        budget = risk_usd
        # 💵 الدخول على دفعتين: نصف المبلغ الآن، والنصف الثاني عند سعر الدخول الثاني (إن نزل إليه)
        e2 = None
        if self.tg.cfg.get("limit_entry", True) and len(p["entries"]) >= 2:
            cand = min(p["entries"]) if d == 1 else max(p["entries"])
            if (price - cand) * d > price * 0.003 and (cand - stop) * d > cand * 0.002:
                e2 = cand
        if e2:
            unit = dist / price + (e2 - stop) * d / e2  # خسارة كل دولار من الدفعتين معاً عند الوقف
            n_usd = risk_usd / unit
            if n_usd < self._min_cost(sym, market):
                e2 = None  # المبلغ صغير على التقسيم: دفعة واحدة
            else:
                qty = n_usd / price
                risk_usd = qty * dist
        if not e2:
            qty = risk_usd / dist
        notional = qty * price
        free = self.equity - sum(x["notional"] / x["leverage"] for x in self.broker.positions.values())
        cap = free * (0.95 if market == "spot" else 0.9 * lev)
        # 🚦 حصة القناة من الرصيد: لا تحجز توصيات القناة أكثر من هذه النسبة
        share = float(self.tg.cfg.get("max_share") or 0.6)
        tg_used = sum(x["notional"] / x["leverage"] for x in self.broker.positions.values() if x.get("strategy") == "telegram")
        cap = min(cap, max(0.0, self.equity * share - tg_used) * lev)
        if e2:
            cap /= 2  # نحجز مكان الدفعة الثانية
        if notional > cap:
            f_ = cap / notional
            qty, notional, risk_usd, budget = qty * f_, cap, risk_usd * f_, budget * f_
        if notional < 6:
            return f"🚦 حصة القناة من الرصيد ({share:.0%}) أو الرصيد المتاح لا يكفي لصفقة جديدة"
        sz = {"qty": qty, "notional": notional, "leverage": lev, "risk_usd": risk_usd, "margin": notional / lev,
              "risk_pct": risk_usd / self.equity}
        sig = Signal("telegram", side, price, stop, target, 0.6, [])
        market, sz = self._fit_min_notional(sym, market, sig, sz, price, meme)
        if not sz:
            return "حد Binance الأدنى للصفقة يتطلب مخاطرة أعلى من المسموح"
        # 🎯 توزيع جني الأرباح على الأهداف (بقدر ما يسمح الحد الأدنى لـ Binance لكل جزء)
        ladder = []
        if len(tgts) >= 2:
            mc = self._min_cost(sym, market)
            parts = max(1, min(len(tgts), 6, int(sz["notional"] / (mc * 1.1))))
            if parts >= 2:
                idx = sorted({round(i * (len(tgts) - 1) / (parts - 1)) for i in range(parts)})
                levels = [tgts[i] for i in idx]
                ladder, target = levels[:-1], levels[-1]
            else:
                target = tgts[1]
        ch = (self.tg.cfg.get("channel") or {}).get("title", "القناة")
        tp1_r = (tgts[0] - price) * d / dist if len(tgts) >= 2 and not ladder else 9.9
        genome = dict(GENOME_DEFAULT, be=99.0, gb=1.0, pg=2.0, tp1=9.9)  # جني الأرباح ونقل الوقف: قاعدة القناة v2
        pos = {"symbol": sym, "market": market, "side": side, "qty": sz["qty"], "leverage": sz["leverage"],
               "stop": stop, "init_stop": stop, "target": target, "atr": dist, "strategy": "telegram", "regime": "TG",
               "features": [], "reasons": [f"📨 {ch}", tgparse.describe(p)], "risk_usd": sz["risk_usd"], "conf": 0.6,
               "genome": genome, "council": None, "meme": meme,
               "meta": {"tg_msg": msg["id"], "tg_targets": tgts, "tg_soft": soft, "tg_tf": p.get("stop_tf"),
                        "tg_ladder": ladder, "tg_ladder_n": len(ladder) + 1, "tg_ladder_i": 0, "tg_hits": 0, "tg_rule": 2,
                        "tg_budget": budget, "tg_init_usd": sz["notional"],
                        "tg_add": {"px": e2, "usd": sz["notional"], "exp": time.time() + 72 * 3600} if e2 else None,
                        "tg_text": (msg.get("text") or "")[:600], "tg_parsed": tgparse.describe(p), "tg_ch": ch}}
        try:
            pos = await self.broker.open(pos, price)
        except Exception as e:
            return f"فشل الفتح على Binance: {str(e)[:150]}"
        self._tg_count_exec()
        side_ar = "شراء" if side == "long" else "بيع"
        lad = (f" · جني متدرج على {len(ladder) + 1} أهداف" if ladder else "") + \
              (f" · الدفعة الثانية عند {e2:.6g}" if e2 else "") + lev_note
        msg.update(status="done", note=f"نُفّذت: {side_ar} {sym} ({market} x{pos['leverage']}) · مخاطرة {pos['risk_usd']:.2f}${lad}")
        sl_txt = f"وقف بإغلاق شمعة {tgparse.TF_AR.get(p['stop_tf'])} {soft:.6g} (وقف طوارئ على المنصة {stop:.6g})" if soft else f"وقف {stop:.6g}"
        memory.log_event(f"📨 فتح {side_ar} {sym} ({market} x{pos['leverage']}) من توصية «{ch}» | دخول {pos['entry']:.6g} "
                         f"· {sl_txt} · هدف أخير {target:.6g}{lad} | مخاطرة {pos['risk_usd']:.2f}$", "trade")
        notify.send(f"📨 {side_ar} {p['symbol']} من القناة", f"دخول {pos['entry']:.6g} · وقف {stop:.6g} · هدف {target:.6g}{lad}\n"
                    f"المخاطرة: {pos['risk_usd']:.2f}$", tags=["incoming_envelope"])
        return None

    async def _rebase_equity(self, gone):
        """
        صفقة أغلقها Binance بينما ظن الوكيل أنها ما زالت مفتوحة => كانت قيمة المحفظة تُحسب مرتين.
        نصحح: نحذف نقاط منحنى المحفظة المتضخمة، ونعيد ضبط بداية اليوم حتى لا يُطلق مفتاح الطوارئ خطأً.
        """
        self.equity = await self.broker.equity(self.prices)
        since = min(p.get("opened", time.time()) for p in gone)
        n = memory.delete_equity_since(self.mode, since)
        memory.record_equity(self.equity - self._flows, self.prices.get("BTC/USDT"), self.mode, bal=self.equity)
        self.risk.day_start_equity = self.risk.day_base = self.equity
        self.risk.peak_equity = self.equity
        self.risk.save()
        self._eq_prev = None
        memory.log_event(f"🧾 مطابقة مع Binance: {len(gone)} صفقة أغلقها وقف المنصة بينما كان الوكيل يعدّها مفتوحة — "
                         f"صُححت قيمة المحفظة إلى ${self.equity:,.2f} وحُذفت {n} نقطة متضخمة من المنحنى", "warn")

    def _mfe(self, p):
        risk = abs(p["entry"] - p.get("init_stop", p.get("stop")))
        if not risk or "best" not in p:
            return 0.0
        return ((p["best"] - p["entry"]) if p["side"] == "long" else (p["entry"] - p["best"])) / risk

    def _post_close(self, p, r, reason, src):
        """بعد كل إغلاق: الإنذار المبكر + طابور تشريح الخسائر."""
        meta = dict(p.get("meta") or {})
        meta["mfe"] = round(self._mfe(p), 3)
        p["meta"] = meta
        self.exit_audit.add(p, r, reason, src)
        ev = self.precision.on_result(p["strategy"], r)
        if ev:
            memory.log_event(f"🚨 إنذار مبكر: «{STRATEGY_AR[p['strategy']]}» تتدهور بشكل غير طبيعي — "
                             f"إيقافها عن المال الحقيقي 48 ساعة (المستكشف يواصل اختبارها)", "warn")
            notify.send("🚨 إنذار مبكر", f"«{STRATEGY_AR[p['strategy']]}» تتدهور — أوقفها الوكيل 48 ساعة عن المال الحقيقي.",
                        tags=["warning"])
        if r <= 0:
            self.autopsy.add({**p, "stop": p.get("init_stop", p.get("stop")), "r": r, "exit_reason": reason,
                              "closed": time.time()}, src)

    def _explorer_closed(self, p, fill, net, r, reason):
        """كل صفقة يغلقها المستكشف تعلّم الوكيل الرئيسي."""
        if not p["near"]:
            self._post_close(p, r, reason, "explore")
        self.learner.update(p["strategy"], p.get("regime", "RANGE"), r, weight=0.15 if p["near"] else 0.3)
        memory.save_trade({"symbol": p["symbol"], "market": "explore_near" if p["near"] else "explore",
                           "strategy": p["strategy"], "side": p["side"], "regime": p.get("regime"),
                           "features": p.get("features"), "reasons": p.get("reasons"), "council": p.get("council"),
                           "entry": p["entry"], "stop": p["init_stop"], "target": p["target"], "qty": p["qty"],
                           "leverage": 1, "exit": fill, "pnl": net, "r_mult": r, "exit_reason": reason,
                           "opened": p["opened"], "closed": time.time(), "mode": self.mode, "shadow": 1,
                           "meta": p.get("meta")})

    def _on_closed(self, pos, fill, pnl, reason):
        if pos["id"] in self._closed_ids:  # لا تُسجَّل نفس الصفقة مرتين (إغلاق ومطابقة في نفس اللحظة)
            return
        self._closed_ids.add(pos["id"])
        pnl += pos.get("realized", 0.0)  # + الربح الجزئي المحقق سابقاً
        self._closed_pnl += pnl
        try:
            self._revguard_close(pos, fill, pnl)
        except Exception as e:
            log.warning(f"revguard close: {e}")
        r = pnl / pos["risk_usd"] if pos.get("risk_usd") else 0
        tg_ = pos.get("strategy") == "telegram"  # توصيات القناة لا تدخل في تعلّم الوكيل (لها إحصاؤها الخاص)
        if not tg_:
            self._post_close(pos, r, reason, "real")
        memory.save_trade(pos | {"stop": pos.get("init_stop", pos["stop"]), "exit": fill, "pnl": pnl, "r_mult": r, "exit_reason": reason,
                                 "closed": time.time(), "mode": self.mode, "shadow": 0})
        if not tg_:
            self.learner.update(pos["strategy"], pos["regime"], r, weight=1.0)
        if self.risk.on_close(r) == "WALL":
            self._wall_alert()
        icon = "✅" if pnl > 0 else "🔻"
        memory.log_event(f"{icon} إغلاق {pos['symbol']} عبر {EXIT_AR.get(reason, reason)}: "
                         f"{pnl:+.2f}$ ({r:+.2f}R)", "trade")
        notify.send(f"{icon} إغلاق {pos['symbol'].split('/')[0]}: {pnl:+.2f}$ ({r:+.2f}R)",
                    f"{STRATEGY_AR[pos['strategy']]} · عبر {EXIT_AR.get(reason, reason)}\nالمحفظة: ${self.equity:,.2f}",
                    tags=["white_check_mark" if pnl > 0 else "small_red_triangle_down"])
        if r <= 0 and not tg_:
            memory.log_event(f"🧠 درس محفوظ: {STRATEGY_AR[pos['strategy']]} في {LABELS_AR.get(pos['regime'])} "
                             f"خسرت — سيُرفض النمط المشابه إذا تكرر", "learn")

    async def kill(self, reason, manual=True):
        for pos in list(self.broker.positions.values()):
            await self._close(pos, self.prices.get(pos["symbol"], pos["entry"]), "kill")
        self.risk.freeze(reason, manual=manual)
        memory.log_event(f"🚨 مفتاح الطوارئ: {reason} — أُغلقت كل الصفقات وجُمِّد التداول", "error")
        notify.send("🚨 مفتاح الطوارئ", f"{reason}\nأُغلقت كل الصفقات وجُمِّد التداول.", priority=5, tags=["rotating_light"])

    # ================================================================ التقرير اليومي
    def maybe_weekly_report(self):
        local = datetime.now(performance.LOCAL_TZ)
        wk = local.strftime("%G-W%V")
        if local.weekday() != 4 or local.hour < 9 or memory.kv_get("last_weekly") == wk:  # الجمعة 9 صباحاً
            return
        memory.kv_set("last_weekly", wk)
        try:
            title, text = performance.weekly_report(self.mode, self.equity, self.darwin.history, self.gate,
                                                   self.explorer.summary(self.prices))
        except Exception as e:
            log.warning(f"weekly: {e}")
            return
        au = self.autopsy.summary()
        if au["top"]:
            text += f"\n🔬 أكثر خطأ تكرر هذا الأسبوع: {au['top']}"
        mi = self.precision.model_info
        if mi.get("auc"):
            text += f"\n🧠 الحَكَم الذكي: {'يشارك في القرار' if mi['status'] == 'approved' else 'ما زال يتعلم'} (دقة {mi['auc']:.2f})"
        reps = memory.kv_get("reports", [])
        reps.insert(0, {"ts": time.time(), "title": title, "text": text, "weekly": True})
        memory.kv_set("reports", reps[:20])
        memory.log_event(f"📬 {title}")
        notify.send(f"📬 {title}", text, tags=["mailbox"])

    def maybe_daily_report(self):
        self.maybe_weekly_report()
        now = datetime.now(timezone.utc)
        today = now.strftime("%Y-%m-%d")
        if now.hour < REPORT_HOUR_UTC or memory.kv_get("last_report") == today:
            return
        memory.kv_set("last_report", today)
        try:
            extra = f"🌍 حالة BTC: {self.analysis.get('BTC/USDT', {}).get('label', '—')}"
            title, text = performance.daily_report(self.mode, self.equity, extra)
        except Exception as e:
            log.warning(f"daily report: {e}")
            return
        reps = memory.kv_get("reports", [])
        reps.insert(0, {"ts": time.time(), "title": title, "text": text})
        memory.kv_set("reports", reps[:14])
        memory.log_event(f"📰 {title}")
        notify.send(f"📰 {title}", text, tags=["newspaper"])

    # ================================================================ التجريب الموازي (ظل)
    def _open_shadow(self, sym, ctx, sig, feats, council=None, near=False, meta=None):
        key = f"{sym}|{sig.strategy}"
        if any(v["key"] == key for v in self.shadow.values()):
            return
        sid = f"{key}|{int(time.time())}"
        self.shadow[sid] = {"key": key, "symbol": sym, "strategy": sig.strategy, "side": sig.side,
                            "entry": sig.entry, "stop": sig.stop, "target": sig.target,
                            "atr": float(ctx["df"]["atr"].iloc[-1]), "ts": int(ctx["df"]["ts"].iloc[-1]),
                            "regime": ctx["regime"]["regime"], "features": feats, "reasons": sig.reasons,
                            "council": council, "m": metrics(ctx, sig), "near": near, "meta": meta}

    def _resolve_shadows(self, sym, df):
        for sid, s in list(self.shadow.items()):
            if s["symbol"] != sym:
                continue
            fut = df[df["ts"] > s["ts"]]
            if fut.empty:
                continue
            sg = SimpleNamespace(**s)
            champ = self.darwin.champion(s["strategy"])
            r, why, px, bars = simulate_trade(sg, fut, s["atr"], genome=champ)
            if why == "timeout" and bars < 48:
                continue
            w = 0.3 if s.get("near") else 1.0
            self.darwin.record(s["strategy"], self.darwin.evaluate(s["strategy"], sg, s.get("m"), fut, s["atr"],
                                                                   simulate_trade), weight=w)
            self.learner.update(s["strategy"], s["regime"], r, weight=0.3 if s.get("near") else 0.7)
            memory.save_trade({**s, "market": "near" if s.get("near") else "shadow", "qty": 0, "leverage": 1, "exit": px, "pnl": 0,
                               "r_mult": r, "exit_reason": why, "opened": s["ts"] / 1000,
                               "closed": time.time(), "mode": self.mode, "shadow": 1})
            self.shadow.pop(sid, None)

    # ================================================================ دراسة التاريخ
    # ================================================================ دراسة سنتين + الاختبار المخفي
    async def study_all(self):
        self._studying = True
        try:
            await self._study_all()
        except Exception as e:
            log.exception("study_all")
            memory.log_event(f"⚠️ توقفت الدراسة مؤقتاً: {str(e)[:120]} — ستُستأنف لاحقاً", "warn")
            if self.pretrained:
                self.pretrain_status = "done"
        finally:
            self._studying = False

    async def _study_all(self):
        """
        يدرس سنتين من تاريخ كل عملة في الخلفية (يُستأنف تلقائياً بعد أي إعادة تشغيل).
        المرحلة 1: تحميل/تحديث الشموع على القرص. المرحلة 2: المحاكاة + بوابة الاعتماد.
        """
        self.pretrain_status = "running" if not self.pretrained else "done"
        st = self.study
        if st.get("version") != 3:
            # v3: داروين لا يرى الامتحان المخفي (كان يتعلم منه = تسرّب) + بوابة بقوة دليل إحصائي => إعادة الدراسة مرة واحدة
            with memory._lock, memory._conn() as c:
                c.execute("DELETE FROM trades WHERE mode='pretrain'")
            self.learner.reset()
            memory.kv_set("darwin", {})
            memory.kv_set("darwin_history", [])
            self.darwin = Darwin(list(STRATEGIES))
            st = self.study = {"version": 3, "done": [], "agg": {}, "started": time.time(), "plan": list(STRATEGIES)}
            memory.kv_set("study", st)
            memory.log_event("📚 إعادة الدراسة بقواعد أنظف: داروين يتعلم من 70% فقط والامتحان المخفي يبقى مخفياً فعلاً، "
                             "والاعتماد يحتاج 50 صفقة وقوة دليل t≥2.5 (تعمل في الخلفية، والاعتمادات الحالية تبقى حتى تنتهي)", "learn")
        st.setdefault("meme_done", [])
        st.setdefault("agg_meme", {})
        todo = [s_ for s_ in self.universe
                if s_.split("/")[0] not in (st["meme_done"] if self.is_meme(s_) else st["done"])]
        if st.get("finished") and "strategies" not in st:
            st["strategies"] = list(STRATEGIES)[:12]  # ما درسته نسخة v6
        if not todo:
            self.pretrain_status = "done"
            missing = [k for k in STRATEGIES if k not in st.get("strategies", [])]
            if missing and st.get("finished"):
                await self._study_extra(missing)
            return
        bars = settings.pretrain_bars
        raw1, raw4, fund = {}, {}, {}
        self.study_progress.update(phase="تحميل التاريخ", total=len(self.universe))
        for i, sym in enumerate(self.universe):
            base = sym.split("/")[0]
            self.study_progress.update(pct=i / len(self.universe), current=base)
            try:
                raw1[base] = await study.update_history(self.spot, sym, "1h", bars)
                if sym in todo:
                    raw4[base] = await study.update_history(self.spot, sym, "4h", bars // 4)
                    fund[base] = await study.update_funding(self.fut, sym, bars // 24 + 2)
            except Exception as e:
                memory.log_event(f"⚠️ تعذر تحميل تاريخ {sym}: {e}", "warn")
            await asyncio.sleep(0.5)
        panel = await asyncio.to_thread(rs_panel, {b: d.set_index("ts")["close"] for b, d in raw1.items() if len(d)})
        btc_e = enrich(raw1["BTC"]).dropna().reset_index(drop=True) if "BTC" in raw1 and len(raw1["BTC"]) else None
        self.study_progress.update(phase="المحاكاة والاختبار المخفي")
        for i, sym in enumerate(todo):
            base = sym.split("/")[0]
            if base not in raw1 or base not in raw4 or len(raw1[base]) < 400:
                continue
            self.status = f"يدرس سنتين من تاريخ {base} ({i + 1}/{len(todo)})"
            ts = raw1[base]["ts"].values
            split = ts[int(len(ts) * (1 - study.TEST_SHARE))]
            prog = lambda p, i=i: self.study_progress.update(pct=(i + p) / len(todo), current=base)
            try:
                stats, n = await asyncio.to_thread(
                    study.simulate_symbol, base, raw1[base], raw4[base], btc_e,
                    panel[base] if base in panel else None, fund.get(base), split, self.darwin, self.learner,
                    step=2, recent_from=time.time() * 1000 - 30 * 86_400_000, progress=prog)
            except Exception as e:
                log.exception("study")
                memory.log_event(f"⚠️ تعذرت دراسة {base}: {e}", "warn")
                continue
            if self.is_meme(sym):
                study.merge_stats(st["agg_meme"], stats)
                st["meme_done"].append(base)
            else:
                study.merge_stats(st["agg"], stats)
            if base not in st["done"]:
                st["done"].append(base)
            memory.kv_set("study", st)
            self.pretrained.add(sym)
            memory.kv_set("pretrained", sorted(self.pretrained))
            raw4.pop(base, None)
            memory.log_event(f"📚 درس سنتين من {base}: {n} إشارة تاريخية", "learn")
            gc.collect()
        if len(st["done"]) < max(1, min(3, len(self.universe) // 3)):
            memory.log_event("⚠️ لم يكتمل تحميل التاريخ لعدد كافٍ من العملات — ستُعاد المحاولة لاحقاً", "warn")
            self.pretrain_status = "done" if self.pretrained else "running"
            return
        self.gate = study.compute_gate(st["agg"], self.gate)
        study.apply_recent(self.gate, st["agg"])
        memory.kv_set("gate", self.gate)
        if st["agg_meme"]:
            self.gate_meme = study.compute_gate(st["agg_meme"], self.gate_meme)
            study.apply_recent(self.gate_meme, st["agg_meme"])
            memory.kv_set("gate_meme", self.gate_meme)
            okm = [STRATEGY_AR[k] for k, g in self.gate_meme.items() if g["status"] == "approved"]
            memory.log_event(f"🐸 الاختبار المخفي للعملات الميمية: {'، '.join(okm) or 'لم تنجح أي استراتيجية بعد'}", "learn")
        st["finished"] = time.time()
        # ما دُرس على كل العملات من البداية فقط؛ الأحدث (أُضيفت أثناء الدراسة) تُدرس دراسة تكميلية كاملة
        st["strategies"] = st.get("plan") or [k for k in STRATEGIES if k not in ("sweep_reclaim", "capitulation", "divergence_level")]
        memory.kv_set("study", st)
        memory.kv_set("darwin_seeded", True)
        self.pretrain_status = "done"
        self.study_progress.update(phase="مكتملة", pct=1.0, current="")
        ok = [STRATEGY_AR[k] for k, g in self.gate.items() if g["status"] == "approved"]
        memory.log_event(f"🎓 انتهت دراسة السنتين. معتمدة للتداول: {'، '.join(ok) or 'لا شيء بعد'}", "learn")
        notify.send("🎓 انتهت دراسة السنتين", f"اجتازت الاختبار المخفي: {'، '.join(ok) or 'لا شيء بعد'}\nالبقية تُختبر حياً.",
                    tags=["mortar_board"])

    def is_meme(self, sym):
        return sym in self.memes or sym.split("/")[0] in settings.memes

    async def _study_extra(self, only):
        """دراسة تكميلية: استراتيجيات جديدة فقط، على التاريخ المحفوظ في السيرفر (لا تُعاد الدراسة كاملة)."""
        st = self.study
        names = "، ".join(STRATEGY_AR[k] for k in only)
        memory.log_event(f"📚 دراسة تكميلية لـ {len(only)} استراتيجيات جديدة على سنتين من التاريخ: {names}", "learn")
        for k in only:  # بداية نظيفة: لا تُجمع مع نتائج جزئية من دراسة سابقة
            self.study.get("agg", {}).pop(k, None)
            self.study.get("agg_meme", {}).pop(k, None)
        self.study_progress.update(phase=f"دراسة تكميلية ({len(only)} استراتيجيات)", pct=0.0)
        bars = settings.pretrain_bars
        raw1 = {}
        for sym in self.universe:
            try:
                raw1[sym.split("/")[0]] = await study.update_history(self.spot, sym, "1h", bars)
            except Exception as e:
                log.warning(f"extra {sym}: {e}")
        panel = await asyncio.to_thread(rs_panel, {b: d.set_index("ts")["close"] for b, d in raw1.items() if len(d)})
        btc_e = enrich(raw1["BTC"]).dropna().reset_index(drop=True) if "BTC" in raw1 and len(raw1["BTC"]) else None
        done = 0
        for i, sym in enumerate(self.universe):
            base = sym.split("/")[0]
            if base not in raw1 or len(raw1[base]) < 400:
                continue
            self.status = f"دراسة تكميلية: {base} ({i + 1}/{len(self.universe)})"
            try:
                r4 = await study.update_history(self.spot, sym, "4h", bars // 4)
                f = await study.update_funding(self.fut, sym, bars // 24 + 2)
                ts = raw1[base]["ts"].values
                split = ts[int(len(ts) * (1 - study.TEST_SHARE))]
                prog = lambda p, i=i: self.study_progress.update(pct=(i + p) / len(self.universe), current=base)
                stats, n = await asyncio.to_thread(
                    study.simulate_symbol, base, raw1[base], r4, btc_e, panel[base] if base in panel else None, f,
                    split, self.darwin, self.learner, step=2, recent_from=time.time() * 1000 - 30 * 86_400_000,
                    progress=prog, only=set(only))
            except Exception as e:
                log.exception("extra study")
                continue
            study.merge_stats(st["agg_meme"] if self.is_meme(sym) else st["agg"], stats)
            done += 1
            gc.collect()
        if done < max(1, min(3, len(self.universe) // 3)):
            memory.log_event("⚠️ الدراسة التكميلية لم تكتمل — ستُعاد المحاولة لاحقاً", "warn")
            return
        self.gate = study.compute_gate(st["agg"], self.gate)
        memory.kv_set("gate", self.gate)
        if st.get("agg_meme"):
            self.gate_meme = study.compute_gate(st["agg_meme"], self.gate_meme)
            memory.kv_set("gate_meme", self.gate_meme)
        st["strategies"] = list(STRATEGIES)
        memory.kv_set("study", st)
        self.study_progress.update(phase="مكتملة", pct=1.0, current="")
        ok = [STRATEGY_AR[k] for k in only if self.gate.get(k, {}).get("status") == "approved"]
        msg = f"اجتازت الاختبار المخفي: {'، '.join(ok) or 'لا شيء'} — الباقي يُختبر حياً"
        memory.log_event(f"🎓 انتهت الدراسة التكميلية. {msg}", "learn")
        notify.send("🎓 استراتيجيات جديدة دُرست", msg, tags=["mortar_board"])

    def gate_status(self, strategy, meme=False):
        if meme:  # العملات الميمية: اختبار مخفي خاص بها، ولا تُتداول قبل اجتيازه
            g = self.gate_meme.get(strategy)
            return g["status"] if g else "testing"
        g = self.gate.get(strategy)
        st_ = g["status"] if g else ("approved" if strategy in ORIGINAL else "testing")  # قبل انتهاء الدراسة: القديمة فقط
        if st_ == "approved" and strategy in LAB and not self.lab_proven(strategy)[0]:
            return "testing"  # 🧪 المختبر: نجحت في الدراسة لكنها لم تثبت نفسها حياً بعد
        return st_

    def lab_proven(self, strategy):
        """🧪 استراتيجيات المختبر تحتاج دليلاً حياً على الورق: 30 صفقة ظلية على الأقل، متوسط موجب، وقوة دليل t≥1.5."""
        if time.time() - getattr(self, "_lab_t", 0) > 3600:
            self._lab_t = time.time()
            try:
                self._lab_ev = study._live_evidence(self.mode)
            except Exception:
                self._lab_ev = {}
        ev = (getattr(self, "_lab_ev", None) or {}).get(strategy) or {"n": 0, "avg": 0.0, "t": 0.0}
        ok = ev["n"] >= LAB_MIN_N and ev["avg"] > 0 and ev["t"] >= LAB_MIN_T
        return ok, (f"🧪 مختبر: دليل حي {ev['n']}/{LAB_MIN_N} صفقة على الورق، متوسط {ev['avg']:+.2f}R، t={ev['t']:.1f}"
                    + (" ✅" if ok else f" (المطلوب t≥{LAB_MIN_T} ومتوسط موجب)"))

    async def dream(self):
        """🌙 حلم الوكيل: إعادة محاكاة آخر 30 يوماً بكل الاستراتيجيات والجينات."""
        memory.log_event("🌙 الوكيل يحلم: إعادة محاكاة آخر 30 يوماً…", "learn")
        agg, agg_m, total = {}, {}, 0
        raw1 = {}
        for sym in self.universe:
            try:
                raw1[sym.split("/")[0]] = await study.update_history(self.spot, sym, "1h", settings.pretrain_bars)
            except Exception:
                pass
        panel = await asyncio.to_thread(rs_panel, {b: d.set_index("ts")["close"] for b, d in raw1.items() if len(d)})
        btc_e = enrich(raw1["BTC"].iloc[-1500:]).dropna().reset_index(drop=True) if "BTC" in raw1 else None
        since = time.time() * 1000 - 30 * 86_400_000
        for sym in self.universe:
            base = sym.split("/")[0]
            if base not in raw1 or len(raw1[base]) < 600:
                continue
            try:
                r4 = await study.update_history(self.spot, sym, "4h", settings.pretrain_bars // 4)
                f = await study.update_funding(self.fut, sym, settings.pretrain_bars // 24 + 2)
                r1 = raw1[base].iloc[-1500:]  # سياق كافٍ قبل آخر 30 يوماً
                stats, n = await asyncio.to_thread(
                    study.simulate_symbol, base, r1, r4.iloc[-600:], btc_e,
                    panel[base] if base in panel else None, f, float("inf"), self.darwin, self.learner,
                    start_ts=since, save=False, lw=0.1, dw=0.3, recent_from=since)
                study.merge_stats(agg_m if self.is_meme(sym) else agg, stats, keys=("recent",))
                total += n
            except Exception as e:
                log.warning(f"dream {sym}: {e}")
            await asyncio.sleep(1)
        changes = study.apply_recent(self.gate, agg)
        memory.kv_set("gate", self.gate)
        if self.gate_meme:
            study.apply_recent(self.gate_meme, agg_m)
            memory.kv_set("gate_meme", self.gate_meme)
        memory.kv_set("last_dream", {"ts": time.time(), "signals": total})
        for s_, stt in changes:
            msg = (f"⛔ تعليق مؤقت لـ«{STRATEGY_AR[s_]}»: تخسر في السوق الحالي" if stt == "suspended"
                   else f"✅ عودة «{STRATEGY_AR[s_]}»: تعافت في آخر 30 يوماً")
            memory.log_event(msg, "learn")
            notify.send("🌙 نتيجة حلم الوكيل", msg, tags=["crescent_moon"])
        memory.log_event(f"🌙 انتهى الحلم: {total} فرصة أُعيدت محاكاتها", "learn")

    def maybe_dream(self):
        now = datetime.now(timezone.utc)
        today = now.strftime("%Y-%m-%d")
        if now.hour == 1 and self.pretrain_status == "done" and self.study.get("finished") \
                and memory.kv_get("dream_day") != today:
            memory.kv_set("dream_day", today)
            asyncio.create_task(self.dream())

    # ================================================================ رادار الأموال الكبرى
    async def smart_loop(self):
        await asyncio.sleep(20)
        while True:
            try:
                names = {}
                for sym, info in (self.rank_info or {}).items():
                    b = sym.split("/")[0]
                    names[(info.get("name") or "").lower()] = b
                for sym in self.universe:
                    b = sym.split("/")[0]
                    names[b.lower()] = b
                tradable = {m["base"] for m in (getattr(self.spot, "markets", None) or {}).values()
                            if m.get("quote") == "USDT" and m.get("active") and m.get("spot")}
                ctx = {"btc": self.prices.get("BTC/USDT"), "radar_flow": self.radar.snapshot(3600)["flow"],
                       "names": names, "tradable": tradable, "prices": dict(self.prices),
                       "top_btc": self.positioning.data.get("BTC/USDT")}
                await asyncio.to_thread(self.smart.refresh, ctx)
                if self.study.get("finished") and not memory.kv_get("sm_backfilled"):
                    await asyncio.to_thread(self.smart.backfill)
            except Exception as e:
                log.warning(f"smart: {e}")
            await asyncio.sleep(60)

    # ================================================================ أدوات الدقة
    async def precision_loop(self):
        import pandas as pd
        await asyncio.sleep(30)
        last_review = 0
        while True:
            try:
                due = self.positioning.due(self.universe)
                if due:
                    await asyncio.to_thread(self.positioning.refresh, due, dict(self._closes1h))
                alts = [s.split("/")[0] for s in self.universe if not self.is_meme(s) and s != "BTC/USDT"]
                await asyncio.to_thread(self.rotation.update, dict(self._closes1h), alts)
                if time.time() - self.precision.last_train > 6 * 3600:
                    await asyncio.to_thread(self.precision.retrain)
                    mi = self.precision.model_info
                    if mi.get("status") == "approved":
                        memory.log_event(f"🧠 الحَكَم الذكي تدرّب على {mi['n']} صفقة ونجح في الاختبار المخفي "
                                         f"(دقة الترتيب {mi['auc']:.2f}) — يشارك في القرار", "learn")
                    elif mi.get("status") == "rejected":
                        memory.log_event(f"🧠 الحَكَم الذكي تدرّب على {mi['n']} صفقة لكنه لم يتفوق في الاختبار المخفي "
                                         f"({mi['auc']:.2f}) — لن يؤثر على القرار حتى يتحسن", "learn")
                for q in self.autopsy.due(3):
                    try:
                        raw = await self._ohlcv(q["symbol"], "15m", since=int(q["closed"] * 1000), limit=40)
                        bars = pd.DataFrame(raw, columns=["ts", "open", "high", "low", "close", "volume"])
                    except Exception:
                        bars = None
                    cat = self.autopsy.resolve(q, bars)
                    if q["src"] == "real":
                        memory.log_event(f"🔬 تشريح خسارة {q['symbol']} ({STRATEGY_AR.get(q['strategy'], q['strategy'])}): "
                                         f"{AUTOPSY_CATS[cat]}", "learn")
                for q in self.exit_audit.due(4):
                    try:
                        raw = await self._ohlcv(q["symbol"], "15m", since=int(q["closed"] * 1000), limit=48)
                        bars = pd.DataFrame(raw, columns=["ts", "open", "high", "low", "close", "volume"])
                    except Exception:
                        bars = None
                    self.exit_audit.resolve(q, bars)
                if time.time() - last_review > 6 * 3600:
                    for rule, on, m, n in self.exit_audit.review():
                        memory.log_event(
                            f"📈 تدقيق الخروج: «{EXIT_RULES[rule]}» " + (
                                f"أُوقفت للمال الحقيقي — كانت تقطع الأرباح ({m:+.2f}R لكل صفقة مقارنة بالبقاء، على {n} حالة)"
                                if not on else f"أُعيد تفعيلها — صارت مفيدة ({m:+.2f}R على {n} حالة)"), "learn")
                    self.exit_audit.save()
                    last_review = time.time()
                    for strat, kind, share, on in self.autopsy.review():
                        if on:
                            memory.log_event(f"🔬 علاج تلقائي لـ«{STRATEGY_AR[strat]}»: {AUTOPSY_FIXES[kind]} — "
                                             f"لأن {share:.0%} من خسائرها الأخيرة بسبب «{AUTOPSY_CATS[kind]}»", "learn")
                        else:
                            memory.log_event(f"🔬 انتهى العلاج «{AUTOPSY_FIXES[kind]}» لـ«{STRATEGY_AR[strat]}» — سيُعاد إن عاد السبب", "learn")
                self.autopsy.save()
                self.precision.save()
            except Exception as e:
                log.warning(f"precision: {e}")
            await asyncio.sleep(60)

    # ================================================================ بيانات مشتركة
    async def get_tf(self, sym, tf, ttl, n):
        """شموع مغلقة مُحسّنة لإطار معيّن مع تخزين مؤقت."""
        key = (sym, tf)
        t, df = self._tfc.get(key, (0, None)) if hasattr(self, "_tfc") else (0, None)
        if not hasattr(self, "_tfc"):
            self._tfc = {}
        if time.time() - t > ttl or df is None:
            try:
                raw = await ohlcv_df(self.spot, sym, tf, n)
                df = await asyncio.to_thread(lambda: enrich(raw.iloc[:-1]).dropna().reset_index(drop=True))
                self._tfc[key] = (time.time(), df)
            except Exception:
                pass
        return df

    async def get_h4(self, sym):
        t, df = self._h4.get(sym, (0, None))
        if time.time() - t > 900 or df is None:
            try:
                raw = await ohlcv_df(self.spot, sym, "4h", 260)
                df = await asyncio.to_thread(lambda: enrich(raw.iloc[:-1]).dropna().reset_index(drop=True))
                self._h4[sym] = (time.time(), df)
            except Exception:
                pass
        return df

    async def refresh_derivatives(self):
        if time.time() - self._fund_t > 300:
            try:
                rates = await self.fut.fetch_funding_rates()
                self.funding = {k.split(":")[0]: float(v.get("fundingRate") or 0) for k, v in rates.items()}
                self._fund_t = time.time()
            except Exception as e:
                log.debug(f"funding: {e}")
        # العقود المفتوحة: 5 عملات كل دورة، كل عملة كل 30 دقيقة
        due = [s_ for s_ in self.universe if time.time() - self._oi_t.get(s_, 0) > 1800][:5]
        for sym in due:
            self._oi_t[sym] = time.time()
            try:
                h = await self.fut.fetch_open_interest_history(fut_symbol(sym), "1h", limit=25)
                v = [float(x.get("openInterestValue") or x.get("openInterestAmount") or 0) for x in h]
                if len(v) >= 2 and v[0] > 0:
                    self.oi[sym] = v[-1] / v[0] - 1
            except Exception:
                pass

    def update_rs(self):
        if len(self._closes1h) < 3 or "BTC" not in self._closes1h:
            return
        try:
            p = rs_panel(dict(self._closes1h))
            last = p.iloc[-1].dropna()
            self.rs_rank = {k: float(v) for k, v in last.items()}
        except Exception as e:
            log.debug(f"rs: {e}")

    def _throttled(self, key, sec, msg, level="info"):
        if time.time() - self._skip_log.get(key, 0) > sec:
            self._skip_log[key] = time.time()
            memory.log_event(msg, level)

    # ================================================================ مزاج السوق
    async def mood_loop(self):
        while True:
            try:
                bases = [s.split("/")[0] for s in self.universe] or ["BTC", "ETH"]
                await asyncio.to_thread(self.mood.refresh, bases)
                await asyncio.to_thread(self.onchain.refresh)
            except Exception as e:
                log.warning(f"mood: {e}")
            await asyncio.sleep(120)

    # ================================================================ للواجهة
    def state(self):
        prices = self.prices
        positions = []
        for p in self.broker.positions.values() if self.broker else []:
            px = prices.get(p["symbol"], p["entry"])
            d = 1 if p["side"] == "long" else -1
            upnl = (px - p["entry"]) * p["qty"] * d
            positions.append({k: p[k] for k in ("id", "symbol", "market", "side", "qty", "entry", "stop", "target",
                                                "leverage", "strategy", "opened", "reasons", "risk_usd")}
                             | {"meme": self.is_meme(p["symbol"])}
                             | {"price": px, "upnl": upnl, "r": upnl / p["risk_usd"] if p.get("risk_usd") else 0,
                                "strategy_ar": STRATEGY_AR[p["strategy"]]})
        return {
            "mode": self.mode, "running": self.running, "status": self.status,
            "frozen": self.risk.frozen, "frozen_reason": self.risk.frozen_reason,
            "equity": self.equity, "day_start": self.risk.day_start_equity,
            "daily_dd": self.risk.daily_dd(self.equity), "max_dd": settings.max_daily_drawdown, "wall_dd": WALL_DAILY,
            "loss_streak": self.risk.loss_streak, "risk_now": self.risk.risk_pct(0.7),
            "max_leverage": settings.max_leverage, "market_risk_off": self.market_risk_off,
            "liq_stream": self.liq.connected, "pretrain": self.pretrain_status,
            "pretrained": len(self.pretrained), "universe": len(self.universe),
            "positions": positions, "heartbeat": self.heartbeat,
            "analysis": sorted([a for s, a in self.analysis.items() if s in self.universe],
                               key=lambda a: (a.get("rank") or 999, a["symbol"])),
            "leaderboard": [r | {"strategy_ar": STRATEGY_AR.get(r["strategy"], r["strategy"]),
                                 "regime_ar": LABELS_AR.get(r["regime"], r["regime"])}
                            for r in self.learner.leaderboard()],
            "stats": memory.stats(0), "shadow_stats": memory.stats(1),
            "shadow_open": len(self.shadow),
            "memory": memory_usage(),
            "mood": self.mood.summary({p["symbol"].split("/")[0] for p in self.broker.positions.values()}
                                      if self.broker else set()),
            "darwin": self.darwin.summary(),
            "ghosts": self.ghosts.summary(self.prices),
            "council_stats": memory.council_stats(self.mode),
            "radar_on": self.radar.connected,
            "explorer": self.explorer.summary(self.prices),
            "exec": execution.summary(self.mode),
            "smart": self.smart.summary(),
            "stop_error": getattr(self.broker, "last_cond_error", None),
            "bal": {"spot": getattr(self.broker, "spot_usdt", None), "fut": getattr(self.broker, "fut_balance", None),
                    "wallets": getattr(self.broker, "wallets", None)} if self.mode != "paper" else None,
            "precision": self.precision.summary(),
            "autopsy": self.autopsy.summary(),
            "tg": self.tg_summary(),
            "bot": tgbot.BOT.summary(),
            "audit": memory.kv_get(f"audit_last_{self.mode}"),
            "revguard": {"sum": revguard.summary(memory.kv_get("revguard", []) or []),
                         "recent": (memory.kv_get("revguard", []) or [])[-12:][::-1]},
            "limits": {**self.limits(), "open": len(self.broker.positions) if self.broker else 0,
                       "agent_today": self._agent_today(), "tg_today": self._tg_today()[1],
                       "tg_max_day": int(self.tg.cfg.get("max_day") or 5), "tg_max_open": int(self.tg.cfg.get("max_open") or 3)},
            "entry": {"on": self.smart_entry_on(), "pending": [{"sym": k, "pref": v["pref"], "price": v["price"], "exp": v["exp"],
                                                                "side": v["side"]} for k, v in self._pend_entries().items()],
                      "lab": entrylab.summary(memory.kv_get(f"entry_lab_{self.mode}", []) or [])},
            "backup": memory.kv_get("backup_last"),
            "exit_audit": self.exit_audit.summary(),
            "rotation": self.rotation.summary(),
            "why": self.why_not(),
            "health": self.health(),
            "safe": self.safe_mode(),
            "onchain": self.onchain.summary(),
            "testnet": execution.testnet_status(),
            "realtime": {"on": self.radar.connected and time.time() - self.radar.last_msg < 30,
                         "ticks": self.ticks["n"], "actions": self.ticks["actions"],
                         "next_close": (time.time() // CANDLE + 1) * CANDLE, "fresh": self.fresh_candle()},
            "gate": {k: {"status": self.gate_status(k), **{x: y for x, y in self.gate.get(k, {}).items() if x != "ts"},
                         **({"lab": self.lab_proven(k)[1]} if k in LAB else {})}
                     for k in STRATEGIES},
            "strategy_names": STRATEGY_AR,
            "gate_meme": {k: {"status": self.gate_status(k, True), **{x: y for x, y in self.gate_meme.get(k, {}).items() if x != "ts"}}
                          for k in STRATEGIES},
            "memes": {"coins": sorted(m.split("/")[0] for m in self.memes), "risk_mult": settings.meme_risk_mult,
                      "max_lev": settings.meme_max_leverage, "max_pos": settings.meme_max_positions,
                      "studied": len(self.study.get("meme_done", []))},
            "study": {**self.study_progress, "status": self.pretrain_status,
                      "done": len(self.study.get("done", [])), "total": len(self.universe),
                      "finished": self.study.get("finished"), "years": round(settings.pretrain_bars / 8760, 1)},
            "dream": memory.kv_get("last_dream"),
        }

    async def candles(self, sym, tf="15m"):
        df = await ohlcv_df(self.spot, sym, tf, 300)
        e = enrich(df).dropna().reset_index(drop=True)
        z = smc_mod.analyze(e)
        return {"candles": df.iloc[-200:].to_dict("records"),
                "fvgs": z["fvgs"], "order_blocks": z["order_blocks"],
                "trades": [p for p in self.state()["positions"] if p["symbol"] == sym]}
