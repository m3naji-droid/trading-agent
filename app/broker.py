"""
الوسطاء (Brokers):
- PaperBroker: محاكاة كاملة بأسعار Binance الحقيقية (رصيد افتراضي).
- LiveBroker : تنفيذ فعلي على Binance (testnet أو حقيقي) مع وقف خسارة على المنصة نفسها،
               حتى لو توقف السيرفر تبقى الصفقة محمية.
"""
import asyncio
import logging
import time
import uuid

from . import memory
from .config import settings
from .exchange import fut_symbol
from .config import fee_for

log = logging.getLogger("broker")
SLIPPAGE = 0.0003


class PaperBroker:
    name = "paper"

    def __init__(self, spot, fut):
        self.spot, self.fut = spot, fut
        st = memory.kv_get("paper", None)
        if st is None:
            st = {"balance": settings.paper_start_balance, "positions": {}}
        self.balance = st["balance"]
        self.positions = st["positions"]

    def _save(self):
        memory.kv_set("paper", {"balance": self.balance, "positions": self.positions})

    async def equity(self, prices: dict) -> float:
        return self.balance + sum(self.upnl(p, prices.get(p["symbol"], p["entry"])) for p in self.positions.values())

    @staticmethod
    def upnl(p, price):
        d = 1 if p["side"] == "long" else -1
        return (price - p["entry"]) * p["qty"] * d

    def used_margin(self):
        return sum(p["notional"] / p["leverage"] for p in self.positions.values())

    async def open(self, pos: dict, price: float, fill=None, fee_rate=None):
        """fill/fee_rate: عند تنفيذ أمر Limit افتراضي (Maker) يمرره الوكيل."""
        d = 1 if pos["side"] == "long" else -1
        fill = fill if fill else price * (1 + d * SLIPPAGE)
        fee_rate = fee_for(pos["market"]) if fee_rate is None else fee_rate
        notional = pos["qty"] * fill
        if self.used_margin() + notional / pos["leverage"] > self.balance:
            raise RuntimeError("هامش غير كافٍ")
        self.balance -= notional * fee_rate
        pos |= {"id": uuid.uuid4().hex[:10], "entry": fill, "notional": notional, "opened": time.time(),
                "best": fill, "fees": notional * fee_rate}
        self.positions[pos["id"]] = pos
        self._save()
        return pos

    async def update_stop(self, pos, new_stop):
        pos["stop"] = new_stop
        self._save()

    async def funding_since(self, pos):
        return 0.0  # المحاكاة لا تحسب التمويل

    async def add(self, pos, qty, price):
        """إضافة كمية لصفقة مفتوحة (دفعة ثانية / تدعيم): يحدّث متوسط الدخول. يرجع سعر التنفيذ."""
        d = 1 if pos["side"] == "long" else -1
        fill = price * (1 + d * SLIPPAGE)
        notional = qty * fill
        if self.used_margin() + notional / pos["leverage"] > self.balance:
            raise RuntimeError("هامش غير كافٍ")
        fee = notional * fee_for(pos["market"])
        self.balance -= fee
        tot = pos["qty"] + qty
        pos.update(entry=(pos["entry"] * pos["qty"] + fill * qty) / tot, qty=tot, fees=pos.get("fees", 0) + fee)
        pos["notional"] = pos["qty"] * pos["entry"]
        self._save()
        return fill

    async def close_partial(self, pos, price, frac):
        """جني ربح جزئي: يغلق نسبة frac من الكمية. يرجع (سعر التنفيذ, الربح المحقق) أو None."""
        d = 1 if pos["side"] == "long" else -1
        fill = price * (1 - d * SLIPPAGE)
        q = pos["qty"] * frac
        pnl = (fill - pos["entry"]) * q * d - q * fill * fee_for(pos["market"])
        self.balance += pnl
        pos["qty"] -= q
        pos["notional"] = pos["qty"] * pos["entry"]
        self._save()
        return fill, pnl

    async def close(self, pos, price, reason):
        d = 1 if pos["side"] == "long" else -1
        fill = price * (1 - d * SLIPPAGE)
        fee = pos["qty"] * fill * fee_for(pos["market"])
        pnl = (fill - pos["entry"]) * pos["qty"] * d - fee
        self.balance += pnl
        self.positions.pop(pos["id"], None)
        self._save()
        return fill, pnl - pos.get("fees", 0)

    async def sync(self, prices):
        return []  # لا شيء يُغلق خارج سيطرة الوكيل في المحاكاة


class LiveBroker(PaperBroker):
    """تنفيذ حقيقي. يرث حفظ المراكز من PaperBroker لكن الرصيد يُقرأ من المنصة."""
    name = "live"

    def __init__(self, spot, fut, mode):
        self.spot, self.fut, self.mode = spot, fut, mode
        st = memory.kv_get(f"live_{mode}", {"positions": {}})
        self.positions = st["positions"]
        self.balance = 0.0
        self._last_equity = 0.0

    def _save(self):
        memory.kv_set(f"live_{self.mode}", {"positions": self.positions})

    async def equity(self, prices: dict) -> float:
        try:
            sb = await self.spot.fetch_balance()
            usdt = float(sb.get("USDT", {}).get("total") or 0)
            # قيمة صفقات Spot = ما نملكه فعلاً على المنصة (وليس ما في سجل الوكيل) — يمنع العدّ المزدوج
            held = {}
            for p in self.positions.values():
                if p["market"] == "spot":
                    b = p["symbol"].split("/")[0]
                    held.setdefault(b, [0.0, prices.get(p["symbol"], p["entry"])])[0] += p["qty"]
            spot_val = sum(min(q, float((sb.get(b) or {}).get("total") or 0)) * px for b, (q, px) in held.items())
            fb = await self.fut.fetch_balance()
            fut_eq = float(fb.get("info", {}).get("totalMarginBalance") or fb.get("USDT", {}).get("total") or 0)
            self.fut_balance = fut_eq
            self.spot_usdt = usdt
            await self._wallets(sb, prices, fut_eq)
            self._last_equity = usdt + spot_val + fut_eq
            self.balance = usdt + fut_eq
        except Exception as e:
            log.warning(f"تعذر قراءة الرصيد: {e}")
        return self._last_equity

    STABLES = {"USDT", "USDC", "FDUSD", "BUSD", "TUSD", "DAI", "USDP", "USDE", "USD1", "RLUSD"}

    async def _wallets(self, sb, prices, fut_eq):
        """أين المال بالضبط؟ Spot (بأي عملة) + Funding + Futures — يُحدَّث كل 5 دقائق."""
        if time.time() - getattr(self, "_w_ts", 0) < 300:
            return
        self._w_ts = time.time()

        def val(a, q):
            return q if a in self.STABLES else q * float(prices.get(f"{a}/USDT") or 0)
        spot = []
        for a, v in (sb.get("total") or {}).items():
            q = float(v or 0)
            if q > 0:
                spot.append({"asset": a, "qty": q, "usd": val(a, q)})
        funding = []
        try:
            for r in await self.spot.sapi_post_asset_get_funding_asset({}):
                q = float(r.get("free") or 0) + float(r.get("locked") or 0) + float(r.get("freeze") or 0)
                if q > 0:
                    funding.append({"asset": r["asset"], "qty": q, "usd": val(r["asset"], q)})
        except Exception as e:
            log.debug(f"funding: {e}")
            funding = None
        key = lambda x: -x["usd"]
        self.wallets = {"spot": sorted(spot, key=key)[:8], "funding": sorted(funding, key=key)[:8] if funding is not None else None,
                        "fut": fut_eq, "ts": time.time()}

    def _ex(self, pos):
        return (self.fut, fut_symbol(pos["symbol"])) if pos["market"] == "futures" else (self.spot, pos["symbol"])

    # ------------------------------------------------------------- أوامر العقود الشرطية (Algo Service)
    # منذ 2025-12-09 يرفض Binance أوامر STOP_MARKET / TAKE_PROFIT_MARKET على المسار القديم (-4120)
    # ويجب إرسالها إلى /fapi/v1/algoOrder. نستخدم المسار الجديد، ونرجع للقديم فقط إن لم يتوفر.
    @staticmethod
    def _fapi(ex, method, path, params):
        """
        نداء مباشر لـ Binance Futures. نفضّل الدالة التي تولّدها مكتبة ccxt للمسار (fapiPrivatePostAlgoOrder…)
        لأن طريقة request العامة تختلف بين نسخ المكتبة.
        """
        cap = path[0].upper() + path[1:]
        for name in (f"fapiPrivate{method.capitalize()}{cap}", f"fapiprivate_{method.lower()}_{path.lower()}"):
            fn = getattr(ex, name, None)
            if fn:
                return fn(params)
        return ex.request(path, "fapiPrivate", method, params)

    async def cleanup_orphans(self):
        """
        🧹 يلغي أوامر الوقف/الهدف القديمة المتروكة على عملات لا توجد عليها أي صفقة مفتوحة.
        تراكمها يجعل Binance يرفض أي وقف جديد (-4045 Reach max stop order limit).
        لا يلمس أي أمر على عملة فيها صفقة مفتوحة (للوكيل أو لك)، ولا أوامر الدخول العادية.
        """
        fut = self.fut
        try:
            ps = await fut.fetch_positions()
        except Exception as e:
            log.warning(f"cleanup positions: {e}")
            return 0
        keep = {p.get("symbol") for p in ps if abs(float(p.get("contracts") or 0)) > 0}
        keep |= {fut_symbol(p["symbol"]) for p in self.positions.values() if p["market"] == "futures"}
        keep_ids = set()
        for k in keep:
            try:
                keep_ids.add(fut.market(k)["id"])
            except Exception:
                pass
        n = 0
        try:
            fut.options["warnOnFetchOpenOrdersWithoutSymbol"] = False
            for o in await fut.fetch_open_orders():
                info = o.get("info") or {}
                if o.get("symbol") in keep or info.get("symbol") in keep_ids:
                    continue
                typ = str(info.get("type") or info.get("origType") or "").upper()
                ro = bool(o.get("reduceOnly")) or str(info.get("reduceOnly")).lower() == "true" \
                    or str(info.get("closePosition")).lower() == "true"
                if ro or typ in ("STOP_MARKET", "TAKE_PROFIT_MARKET"):
                    try:
                        await fut.cancel_order(o["id"], o["symbol"])
                        n += 1
                    except Exception as e:
                        log.debug(f"cancel orphan {o.get('symbol')}: {e}")
        except Exception as e:
            log.warning(f"cleanup open orders: {e}")
        try:
            r = await self._fapi(fut, "GET", "openAlgoOrders", {})
            rows = r if isinstance(r, list) else (r.get("orders") or r.get("rows") or [])
            for a in rows:
                if a.get("symbol") in keep_ids:
                    continue
                if str(a.get("reduceOnly")).lower() == "true" or str(a.get("closePosition")).lower() == "true" \
                        or str(a.get("orderType") or a.get("type") or "").upper() in ("STOP_MARKET", "TAKE_PROFIT_MARKET"):
                    try:
                        await self._fapi(fut, "DELETE", "algoOrder", {"algoId": a["algoId"]})
                        n += 1
                    except Exception as e:
                        log.debug(f"cancel orphan algo: {e}")
        except Exception as e:
            log.debug(f"cleanup algo: {e}")
        if n:
            memory.log_event(f"🧹 أُلغيت {n} أوامر وقف/هدف قديمة متروكة على Binance (على عملات بلا صفقات) — "
                             "كانت تمنع وضع أوامر وقف جديدة", "warn")
        return n

    async def _conditional(self, pos, otype, trigger):
        """
        يجرّب عدة طرق بالترتيب حتى ينجح أحدها، ويجمع رسالة Binance الحقيقية لكل محاولة فاشلة
        (حتى تظهر في سجل الأحداث بدل أن تختفي).
        """
        ex, sym = self._ex(pos)
        side = "SELL" if pos["side"] == "long" else "BUY"
        qty = ex.amount_to_precision(sym, pos["qty"])
        trig = ex.price_to_precision(sym, trigger)
        mid = ex.market(sym)["id"]
        base = {"algoType": "CONDITIONAL", "symbol": mid, "side": side, "type": otype, "triggerPrice": trig,
                "workingType": "MARK_PRICE"}
        tries = [
            ("algo+qty", lambda: self._fapi(ex, "POST", "algoOrder",
                                            {**base, "quantity": qty, "reduceOnly": "true", "priceProtect": "true"})),
            ("algo+closePosition", lambda: self._fapi(ex, "POST", "algoOrder",
                                                      {**base, "closePosition": "true"})),
            ("ccxt-unified", lambda: ex.create_order(sym, "market", side.lower(), float(qty), None,
                                                     {("stopLossPrice" if otype == "STOP_MARKET" else "takeProfitPrice"): float(trig),
                                                      "reduceOnly": True, "workingType": "MARK_PRICE"})),
            ("legacy", lambda: ex.create_order(sym, otype, side.lower(), float(qty), None,
                                               {"stopPrice": float(trig), "reduceOnly": True, "workingType": "MARK_PRICE"})),
        ]
        errs = []
        for name, fn in tries:
            try:
                r = await fn()
                if isinstance(r, dict) and r.get("algoId"):
                    oid = f"algo:{r['algoId']}"
                else:
                    info = (r or {}).get("info") or {}
                    oid = f"algo:{info['algoId']}" if info.get("algoId") else (r or {}).get("id")
                if not oid:
                    raise RuntimeError("لم يرجع رقم أمر")
                if errs:
                    log.warning(f"{otype} {sym}: نجح بطريقة {name} بعد: {errs}")
                self.last_cond_error = None
                return oid
            except Exception as e:
                errs.append(f"{name}: {str(e)[:160]}")
        if "-4045" in " ".join(errs) and not getattr(self, "_cleaning", False):
            self._cleaning = True
            try:
                if await self.cleanup_orphans():
                    return await self._conditional(pos, otype, trigger)
            finally:
                self._cleaning = False
        self.last_cond_error = {"ts": time.time(), "symbol": sym, "type": otype, "errors": errs}
        raise RuntimeError(" | ".join(errs)[:600])

    async def _get_order(self, pos, oid):
        """حالة أمر (عادي أو شرطي): {"status": open/closed/canceled, "average": سعر التنفيذ, "filled": كمية}."""
        ex, sym = self._ex(pos)
        if str(oid).startswith("algo:"):
            r = await self._fapi(ex, "GET", "algoOrder", {"algoId": str(oid)[5:]})
            st = str(r.get("algoStatus") or "").upper()
            px = float(r.get("actualPrice") or 0) or None
            if st in ("NEW", "WORKING", "ACCEPTED"):
                return {"status": "open", "average": None, "filled": 0.0}
            if st in ("TRIGGERED", "FINISHED", "FILLED"):
                return {"status": "closed", "average": px or float(r.get("triggerPrice") or 0) or None,
                        "filled": float(r.get("actualQty") or r.get("quantity") or pos["qty"])}
            return {"status": "canceled", "average": None, "filled": 0.0}
        return await ex.fetch_order(oid, sym)

    async def _cancel_id(self, pos, oid):
        ex, sym = self._ex(pos)
        if str(oid).startswith("algo:"):
            await self._fapi(ex, "DELETE", "algoOrder", {"algoId": str(oid)[5:]})
        else:
            await ex.cancel_order(oid, sym)

    async def _cancel_everything(self, pos):
        ex, sym = self._ex(pos)
        try:
            await ex.cancel_all_orders(sym)
        except Exception as e:
            log.warning(f"cancel_all {sym}: {e}")
        if pos["market"] == "futures":
            try:
                await self._fapi(ex, "DELETE", "algoOpenOrders", {"symbol": ex.market(sym)["id"]})
            except Exception as e:
                log.debug(f"cancel algo all {sym}: {e}")

    async def _place_stop(self, pos):
        ex, sym = self._ex(pos)
        side = "sell" if pos["side"] == "long" else "buy"
        qty = float(ex.amount_to_precision(sym, pos["qty"]))
        stop = float(ex.price_to_precision(sym, pos["stop"]))
        if pos["market"] == "futures":
            pos["stop_order"] = await self._conditional(pos, "STOP_MARKET", pos["stop"])
            return
        else:
            limit = float(ex.price_to_precision(sym, stop * 0.995))
            o = await ex.create_order(sym, "STOP_LOSS_LIMIT", side, qty, limit,
                                      {"stopPrice": stop, "timeInForce": "GTC"})
        pos["stop_order"] = o.get("id")

    async def _place_tp(self, pos):
        """الهدف على المنصة نفسها (Futures). في Spot يديره الوكيل لحظياً لأن الرصيد محجوز لأمر الوقف."""
        if pos["market"] != "futures":
            return
        ex, sym = self._ex(pos)
        pos["tp_order"] = await self._conditional(pos, "TAKE_PROFIT_MARKET", pos["target"])

    async def _cancel_tp(self, pos):
        if pos.get("tp_order"):
            ex, sym = self._ex(pos)
            try:
                await self._cancel_id(pos, pos["tp_order"])
            except Exception as e:
                log.debug(f"cancel tp: {e}")
            pos["tp_order"] = None

    async def _cancel_stop(self, pos):
        if pos.get("stop_order"):
            pos["last_stop_order"] = pos["stop_order"]
            ex, sym = self._ex(pos)
            try:
                await self._cancel_id(pos, pos["stop_order"])
            except Exception as e:
                log.debug(f"cancel stop: {e}")
            pos["stop_order"] = None

    def min_cost(self, symbol, market):
        ex, sym = (self.fut, fut_symbol(symbol)) if market == "futures" else (self.spot, symbol)
        m = ex.markets.get(sym, {})
        return float(((m.get("limits") or {}).get("cost") or {}).get("min") or 5)

    async def _limit_entry(self, ex, sym, side, qty, price):
        """أمر Limit يُضاف لدفتر الأوامر فقط (Post-Only) عند أفضل سعر — رسوم Maker أقل.
        يرجع (الكمية المنفذة, متوسط السعر)."""
        ob = await ex.fetch_order_book(sym, limit=5)
        px = (ob["bids"][0][0] if side == "buy" else ob["asks"][0][0]) if ob.get("bids") and ob.get("asks") else price
        px = float(ex.price_to_precision(sym, px))
        o = await ex.create_order(sym, "limit", side, qty, px, {"timeInForce": "GTX"})
        oid = o.get("id")
        t0 = time.time()
        while time.time() - t0 < settings.limit_wait_sec:
            await asyncio.sleep(3)
            o = await ex.fetch_order(oid, sym)
            if float(o.get("filled") or 0) >= qty * 0.999 or o.get("status") in ("closed", "canceled", "expired"):
                break
        if o.get("status") not in ("closed",):
            try:
                await ex.cancel_order(oid, sym)
                o = await ex.fetch_order(oid, sym)
            except Exception:
                pass
        filled = float(o.get("filled") or 0)
        return filled, float(o.get("average") or px)

    async def open(self, pos, price):
        ex, sym = self._ex(pos)
        side = "buy" if pos["side"] == "long" else "sell"
        if pos["market"] == "futures":
            try:
                await ex.set_margin_mode("isolated", sym)
            except Exception:
                pass
            try:
                await ex.set_leverage(pos["leverage"], sym)
            except Exception as e:
                log.warning(f"set_leverage: {e}")
        qty = float(ex.amount_to_precision(sym, pos["qty"]))
        mc = self.min_cost(pos["symbol"], pos["market"])
        if qty * price < mc:
            raise RuntimeError("الحجم أقل من الحد الأدنى للمنصة")
        m_qty, m_px = 0.0, 0.0
        if pos["market"] == "futures" and settings.limit_entries:
            try:
                m_qty, m_px = await self._limit_entry(ex, sym, side, qty, price)
            except Exception as e:
                log.warning(f"limit entry {sym}: {e}")
        rest = float(ex.amount_to_precision(sym, max(0.0, qty - m_qty))) if qty - m_qty > 0 else 0.0
        t_qty, t_px = 0.0, 0.0
        if rest > 0 and rest * price >= mc:
            o = await ex.create_order(sym, "market", side, rest)
            t_px = float(o.get("average") or o.get("price") or price)
            t_qty = float(o.get("filled") or rest)
        filled = m_qty + t_qty
        if filled <= 0:
            raise RuntimeError("لم يُنفذ أي جزء من أمر الدخول")
        fill = (m_qty * m_px + t_qty * t_px) / filled
        pos["exec"] = {"maker_qty": m_qty, "taker_qty": t_qty, "expected": price}
        if pos["market"] == "spot":
            filled *= (1 - 0.001)  # عمولة spot تُخصم من العملة المشتراة
        pos |= {"id": uuid.uuid4().hex[:10], "entry": fill, "qty": filled, "notional": filled * fill,
                "opened": time.time(), "best": fill,
                "fees": pos["exec"]["maker_qty"] * fill * settings.maker_fee + pos["exec"]["taker_qty"] * fill * fee_for(pos["market"])}
        try:
            await self._place_stop(pos)
        except Exception as e:
            memory.log_event(f"⚠️ تعذر وضع وقف الخسارة على المنصة لـ {sym}: {e} — الوكيل سيديره برمجياً", "warn")
        try:
            await self._place_tp(pos)
        except Exception as e:
            memory.log_event(f"⚠️ تعذر وضع الهدف على المنصة لـ {sym}: {e} — الوكيل سيديره لحظياً", "warn")
        self.positions[pos["id"]] = pos
        self._save()
        return pos

    async def funding_since(self, pos):
        """💸 رسوم التمويل الفعلية (كل 8 ساعات) منذ فتح صفقة العقود: موجب = استلمنا، سالب = دفعنا."""
        if pos["market"] != "futures":
            return 0.0
        ex, sym = self.fut, fut_symbol(pos["symbol"])
        since = int(pos["opened"] * 1000) - 1000
        try:
            rows = await ex.fetch_funding_history(sym, since=since, limit=500)
            return float(sum(float(r.get("amount") or 0) for r in rows))
        except Exception as e1:
            try:
                rows = await self._fapi(ex, "GET", "income", {"symbol": ex.market(sym)["id"], "incomeType": "FUNDING_FEE",
                                                             "startTime": since, "limit": 1000})
                return float(sum(float(r.get("income") or 0) for r in rows))
            except Exception as e2:
                log.warning(f"funding {sym}: {e1} / {e2}")
                return 0.0

    async def add(self, pos, qty, price):
        """إضافة كمية لصفقة مفتوحة على المنصة، ثم إعادة وضع الوقف والهدف على الكمية الكاملة."""
        ex, sym = self._ex(pos)
        q = float(ex.amount_to_precision(sym, qty))
        if q * price < self.min_cost(pos["symbol"], pos["market"]):
            raise RuntimeError("الإضافة أقل من الحد الأدنى للمنصة")
        side = "buy" if pos["side"] == "long" else "sell"
        await self._cancel_stop(pos)  # في Spot الرصيد محجوز لأمر الوقف
        await self._cancel_tp(pos)
        try:
            o = await ex.create_order(sym, "market", side, q)
            fill = float(o.get("average") or o.get("price") or price)
            got = float(o.get("filled") or q)
            if pos["market"] == "spot":
                got *= (1 - 0.001)
            tot = pos["qty"] + got
            pos.update(entry=(pos["entry"] * pos["qty"] + fill * got) / tot, qty=tot,
                       fees=pos.get("fees", 0) + got * fill * fee_for(pos["market"]))
            pos["notional"] = pos["qty"] * pos["entry"]
        finally:
            try:
                await self._place_stop(pos)
                await self._place_tp(pos)
            except Exception as e:
                log.warning(f"re-place orders after add: {e}")
            self._save()
        return fill

    async def update_stop(self, pos, new_stop):
        pos["stop"] = new_stop
        await self._cancel_stop(pos)
        try:
            await self._place_stop(pos)
        except Exception as e:
            log.warning(f"تحديث الوقف: {e}")
        self._save()

    async def close_partial(self, pos, price, frac):
        ex, sym = self._ex(pos)
        q = float(ex.amount_to_precision(sym, pos["qty"] * frac))
        rest = pos["qty"] - q
        mc = self.min_cost(pos["symbol"], pos["market"])
        if q * price < mc or rest * price < mc:
            return None  # الحجم صغير جداً للتقسيم على المنصة
        await self._cancel_stop(pos)  # في Spot الرصيد محجوز لأمر الوقف — يُلغى أولاً
        await self._cancel_tp(pos)
        side = "sell" if pos["side"] == "long" else "buy"
        params = {"reduceOnly": True} if pos["market"] == "futures" else {}
        try:
            o = await ex.create_order(sym, "market", side, q, None, params)
            fill = float(o.get("average") or price)
            q = float(o.get("filled") or q)
            pos["qty"] -= q
        finally:  # مهما حدث: أعد وضع الوقف والهدف على الكمية المتبقية
            try:
                await self._place_stop(pos)
                await self._place_tp(pos)
            except Exception as e:
                log.warning(f"re-place orders after partial: {e}")
        d = 1 if pos["side"] == "long" else -1
        pnl = (fill - pos["entry"]) * q * d - q * fill * fee_for(pos["market"])
        pos["notional"] = pos["qty"] * pos["entry"]
        self._save()
        return fill, pnl

    async def _stop_fill(self, pos):
        """إن كان وقف المنصة قد نُفذ فعلاً: يرجع سعر تنفيذه، وإلا None."""
        ex, sym = self._ex(pos)
        for key in ("stop_order", "last_stop_order"):
            oid = pos.get(key)
            if not oid:
                continue
            try:
                o = await self._get_order(pos, oid)
            except Exception:
                continue
            if o.get("status") == "closed" or float(o.get("filled") or 0) >= pos["qty"] * 0.5:
                return float(o.get("average") or o.get("price") or pos["stop"])
        return None

    async def _held(self, pos):
        """الكمية الموجودة فعلاً على المنصة لهذه الصفقة (Spot: رصيد العملة، Futures: حجم المركز)."""
        ex, sym = self._ex(pos)
        if pos["market"] == "spot":
            b = (await ex.fetch_balance()).get(pos["symbol"].split("/")[0]) or {}
            return float(b.get("total") or 0), float(b.get("free") or 0)
        ps = await ex.fetch_positions([sym])
        q = sum(abs(float(p.get("contracts") or 0)) for p in ps if p.get("symbol") == sym)
        return q, q

    def _gone(self, pos, fill):
        """الصفقة لم تعد موجودة على المنصة: تُغلق في السجل بسعر الوقف المنفذ (أو الأقرب للواقع)."""
        d = 1 if pos["side"] == "long" else -1
        pnl = (fill - pos["entry"]) * pos["qty"] * d - 2 * pos.get("fees", 0)
        pos["_reconciled"] = True
        self.positions.pop(pos["id"], None)
        self._save()
        return fill, pnl

    async def close(self, pos, price, reason):
        ex, sym = self._ex(pos)
        sf = await self._stop_fill(pos)
        if sf is not None:  # وقف المنصة سبق الوكيل وأغلقها
            await self._cancel_tp(pos)
            pos["_closed_by"] = "exchange_stop"
            return self._gone(pos, sf)
        await self._cancel_stop(pos)
        await self._cancel_tp(pos)
        side = "sell" if pos["side"] == "long" else "buy"
        params = {"reduceOnly": True} if pos["market"] == "futures" else {}
        qty = float(ex.amount_to_precision(sym, pos["qty"]))
        try:
            total, free = await self._held(pos)
        except Exception:
            total = free = None
        if total is not None:
            if total * price < self.min_cost(pos["symbol"], pos["market"]) * 0.5:
                sf = await self._stop_fill(pos)
                pos["_closed_by"] = "exchange_stop"
                return self._gone(pos, sf if sf is not None else price)
            if pos["market"] == "spot" and free < qty * 0.99 and total >= qty * 0.99:
                try:  # الكمية محجوزة في أمر قديم على المنصة (مثل وقف لم يُلغَ) — نلغيه أولاً
                    await self._cancel_everything(pos)
                    total, free = await self._held(pos)
                except Exception as e:
                    log.warning(f"cancel_all {sym}: {e}")
            if pos["market"] == "spot" and free < qty:  # لا نبيع أكثر مما نملك (عمولات، تقريب)
                qty = float(ex.amount_to_precision(sym, free))
        o = await ex.create_order(sym, "market", side, qty, None, params)
        fill = float(o.get("average") or price)
        d = 1 if pos["side"] == "long" else -1
        pnl = (fill - pos["entry"]) * pos["qty"] * d - 2 * pos.get("fees", 0)
        self.positions.pop(pos["id"], None)
        self._save()
        return fill, pnl

    async def venue_price(self, pos):
        """سعر المنصة التي تُنفَّذ عليها الصفقة فعلاً (مهم في الحساب التجريبي: أسعاره قد تبتعد عن الحقيقي)."""
        ex, sym = self._ex(pos)
        t = await ex.fetch_ticker(sym)
        return float(t.get("last") or t.get("close") or 0) or None

    async def ensure_stop(self, pos):
        """يتأكد أن أمر الوقف موجود وفعّال على المنصة؛ إن لم يكن يعيد وضعه. يرجع False إن بقيت الصفقة بلا حماية."""
        ex, sym = self._ex(pos)
        oid = pos.get("stop_order")
        if oid:
            try:
                o = await self._get_order(pos, oid)
                if o.get("status") in ("open", "closed"):  # closed: نُفذ => المطابقة تتولاه
                    return True
            except Exception as e:
                # تعذّر السؤال عن الأمر ≠ الأمر غير موجود. لا نغلق الصفقة بسبب عدم اليقين:
                # المراقبة اللحظية والإغلاق الطارئ (1.5R) ما زالا يحميانها.
                log.warning(f"ensure_stop query {sym}: {e}")
                return True
        try:
            await self._place_stop(pos)
            self._save()
            memory.log_event(f"🛡️ أُعيد وضع وقف الخسارة على المنصة لـ {pos['symbol']} (كان مفقوداً)", "warn")
            return True
        except Exception as e:
            log.warning(f"ensure_stop {sym}: {e}")
            return False

    async def force_close(self, pos, price):
        """إغلاق بالقوة عند فشل الإغلاق العادي: إلغاء كل الأوامر ثم بيع/شراء الكمية الموجودة فعلاً."""
        ex, sym = self._ex(pos)
        await self._cancel_everything(pos)
        total, free = await self._held(pos)
        if total * price < self.min_cost(pos["symbol"], pos["market"]) * 0.5:
            sf = await self._stop_fill(pos)
            pos["_closed_by"] = "exchange_stop"
            return self._gone(pos, sf if sf is not None else price)
        side = "sell" if pos["side"] == "long" else "buy"
        q = float(ex.amount_to_precision(sym, free if pos["market"] == "spot" else total))
        params = {"reduceOnly": True} if pos["market"] == "futures" else {}
        o = await ex.create_order(sym, "market", side, q, None, params)
        fill = float(o.get("average") or price)
        d = 1 if pos["side"] == "long" else -1
        pnl = (fill - pos["entry"]) * pos["qty"] * d - 2 * pos.get("fees", 0)
        self.positions.pop(pos["id"], None)
        self._save()
        return fill, pnl

    async def sync(self, prices):
        """يكتشف الصفقات التي أغلقها وقف المنصة أثناء انقطاع أو بين الدورات."""
        closed = []
        for pos in list(self.positions.values()):
            ex, sym = self._ex(pos)
            for key, reason, ref in (("stop_order", "exchange_stop", "stop"), ("tp_order", "exchange_target", "target")):
                if not pos.get(key):
                    continue
                try:
                    o = await self._get_order(pos, pos[key])
                except Exception:
                    continue
                if o.get("status") == "closed":
                    fill = float(o.get("average") or pos[ref])
                    d = 1 if pos["side"] == "long" else -1
                    pnl = (fill - pos["entry"]) * pos["qty"] * d - 2 * pos.get("fees", 0)
                    if key == "stop_order":
                        await self._cancel_tp(pos)
                    else:
                        await self._cancel_stop(pos)
                    self.positions.pop(pos["id"], None)
                    closed.append((pos, fill, pnl, reason))
                    break
        # مطابقة مع المنصة كل 5 دقائق: صفقة في السجل لم تعد موجودة على Binance => تُغلق في السجل
        if time.time() - getattr(self, "_last_rec", 0) > 300:
            self._last_rec = time.time()
            for pos in list(self.positions.values()):
                if pos["id"] not in self.positions or time.time() - pos.get("opened", 0) < 120:
                    continue
                try:
                    total, _ = await self._held(pos)
                except Exception:
                    continue
                px = prices.get(pos["symbol"], pos["entry"])
                if total < pos["qty"] * 0.5 and total * px < self.min_cost(pos["symbol"], pos["market"]):
                    sf = await self._stop_fill(pos)
                    fill, pnl = self._gone(pos, sf if sf is not None else px)
                    closed.append((pos, fill, pnl, "exchange_stop"))
        if closed:
            self._save()
        return closed
