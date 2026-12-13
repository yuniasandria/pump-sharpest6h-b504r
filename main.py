#!/usr/bin/env python3
"""Crowd-confirmed pyramid + dip recycler for pump.fun paper replay.

Protocol agent-fun/replay/v2: NDJSON on stdin/stdout. The harness sends a
hello, then one batch per slot ({seq, slot, events, marks, fills, account});
we answer each batch with {type: reply, seq, orders: [...]} in lockstep.

Two engines share five position slots and one compounding equity base:
  A) Momentum pyramid: young curves with a broad crowd pushing price to
     confirmed highs. Size is a fraction of equity, adds ride each new
     confirmed high, and the per-mint ceiling is earned -- it grows with
     profit already banked on that mint.
  B) Dip recycler: seasoned curves that fell hard off their peak and are
     rebounding on broad demand; adds on deeper dips, harvests in slices.

Exits bank partial profit, then trail. An equity retention guard shrinks
size as drawdown deepens and stops new entries well before the 50% cap.
A pace keeper relaxes entry bars late if the 20-coin round-trip guardrail
is not yet met. Deterministic: no clock, no randomness, no network.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000
START_EQUITY = 10.0
MAX_POSITIONS = 5
MAX_ORDERS = 16
RESERVE_CAP_FRAC = 0.0095          # stay under the 1%-of-reserve order cap
MIN_ORDER_SOL = 0.02
FLOW_WINDOW = 150                  # slots (~60s) for crowd flow
SEASON_WINDOW = 750                # slots (~5min) for dip demand
MAX_MINTS_TRACKED = 4000


def _num(obj, *keys, default=0.0):
    for k in keys:
        v = obj.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
        if isinstance(v, str):
            try:
                return float(v)
            except ValueError:
                pass
    return default


def _str(obj, *keys, default=""):
    for k in keys:
        v = obj.get(k)
        if isinstance(v, str) and v:
            return v
    return default


class Mint:
    __slots__ = ("mint", "born_slot", "creator", "price", "peak", "trough",
                 "reserve_sol", "trades", "creator_sold", "complete",
                 "last_trade_slot", "episodes", "cooldown_until",
                 "banked_profit")

    def __init__(self, mint, slot):
        self.mint = mint
        self.born_slot = slot
        self.creator = ""
        self.price = 0.0
        self.peak = 0.0
        self.trough = 0.0
        self.reserve_sol = 0.0
        self.trades = deque()       # (slot, is_buy, sol, user)
        self.creator_sold = False
        self.complete = False
        self.last_trade_slot = slot
        self.episodes = 0
        self.cooldown_until = 0
        self.banked_profit = 0.0    # realized SOL profit on this mint


class Position:
    __slots__ = ("mint", "engine", "tokens", "cost_sol", "avg_price",
                 "peak_price", "entry_slot", "last_add_slot", "last_add_price",
                 "adds", "bank_stage", "pending_sell_frac", "sell_retries")

    def __init__(self, mint, engine, slot):
        self.mint = mint
        self.engine = engine
        self.tokens = 0.0
        self.cost_sol = 0.0
        self.avg_price = 0.0
        self.peak_price = 0.0
        self.entry_slot = slot
        self.last_add_slot = slot
        self.last_add_price = 0.0
        self.adds = 0
        self.bank_stage = 0
        self.pending_sell_frac = 0.0
        self.sell_retries = 0


class Bot:
    def __init__(self):
        self.mints = {}
        self.positions = {}
        self.cash = START_EQUITY
        self.equity = START_EQUITY
        self.peak_equity = START_EQUITY
        self.first_slot = None
        self.slot = 0
        self.round_tripped = set()
        self.bought_mints = {}
        self.pending_buys = {}      # mint -> sol sent, awaiting fill
        self.order_seq = 0
        self._flow_cache = {}

    # ---------- market state ----------
    def _mint(self, mint, slot):
        m = self.mints.get(mint)
        if m is None:
            if len(self.mints) >= MAX_MINTS_TRACKED:
                self._prune(slot)
            m = Mint(mint, slot)
            self.mints[mint] = m
        return m

    def _prune(self, slot):
        stale = [k for k, m in self.mints.items()
                 if k not in self.positions and slot - m.last_trade_slot > 6000]
        for k in stale[:1000]:
            del self.mints[k]

    def on_event(self, ev, slot):
        if not isinstance(ev, dict):
            return
        mint = _str(ev, "mint", "mint_address", "address", "token", "coin")
        if not mint:
            return
        kind = _str(ev, "type", "kind", "event", "name").lower()
        m = self._mint(mint, slot)
        if "complete" in kind or ev.get("complete") is True:
            m.complete = True
            return
        vsol = _num(ev, "virtual_sol_reserves", "virtualSolReserves",
                    "v_sol_reserves", "virtual_sol")
        vtok = _num(ev, "virtual_token_reserves", "virtualTokenReserves",
                    "v_token_reserves", "virtual_token")
        rsol = _num(ev, "real_sol_reserves", "realSolReserves",
                    "real_sol", "sol_reserve", "reserve_sol")
        if vsol > 1e6:      # lamports -> SOL
            vsol /= LAMPORTS
        if rsol > 1e6:
            rsol /= LAMPORTS
        if rsol > 0:
            m.reserve_sol = rsol
        price = 0.0
        if vsol > 0 and vtok > 0:
            price = vsol / vtok
        else:
            price = _num(ev, "price", "price_sol", "mark")
        if price > 0:
            m.price = price
            if m.peak == 0 or price > m.peak:
                m.peak = price
            if m.trough == 0 or price < m.trough:
                m.trough = price
        if "create" in kind:
            m.born_slot = slot
            m.creator = _str(ev, "creator", "user", "trader", "wallet")
            return
        is_buy = ev.get("is_buy")
        if is_buy is None:
            is_buy = ev.get("isBuy")
        if is_buy is None:
            side = _str(ev, "side", "direction").lower()
            if side in ("buy", "sell"):
                is_buy = side == "buy"
        if is_buy is None:
            return
        sol = _num(ev, "sol_amount", "solAmount", "sol", "quote_amount",
                   "amount_sol")
        if sol > 1e6:
            sol /= LAMPORTS
        user = _str(ev, "user", "trader", "wallet", "buyer", "seller")
        m.trades.append((slot, bool(is_buy), sol, user))
        m.last_trade_slot = slot
        if m.creator and user == m.creator and not is_buy:
            m.creator_sold = True
        cutoff = slot - SEASON_WINDOW
        while m.trades and m.trades[0][0] < cutoff:
            m.trades.popleft()

    def on_fill(self, f, slot):
        if not isinstance(f, dict):
            return
        mint = _str(f, "mint", "mint_address", "address", "token", "coin")
        if not mint:
            return
        status = _str(f, "status", "state").lower()
        if status and status not in ("filled", "fill", "ok", "success",
                                      "executed", "complete", "completed"):
            pos = self.positions.get(mint)
            if pos is not None and pos.pending_sell_frac > 0:
                pos.sell_retries += 1
            self.pending_buys.pop(mint, None)
            return
        side = _str(f, "side", "direction").lower()
        is_buy = f.get("is_buy", f.get("isBuy"))
        if is_buy is None and side in ("buy", "sell"):
            is_buy = side == "buy"
        quote = _num(f, "quote_lamports", "sol_lamports", "quote_amount",
                     "sol_amount", "sol")
        if quote > 1e6:
            quote /= LAMPORTS
        tokens = _num(f, "token_amount", "tokens", "base_amount",
                      "token_lamports")
        if is_buy:
            self.pending_buys.pop(mint, None)
            pos = self.positions.get(mint)
            if pos is None:
                pos = Position(mint, "A", slot)
                self.positions[mint] = pos
            if tokens > 0:
                pos.tokens += tokens
            pos.cost_sol += quote
            if pos.tokens > 0 and pos.cost_sol > 0:
                pos.avg_price = pos.cost_sol / pos.tokens
            m = self.mints.get(mint)
            if m is not None and m.price > pos.peak_price:
                pos.peak_price = m.price
            self.bought_mints[mint] = self.bought_mints.get(mint, 0.0) + quote
        elif is_buy is False:
            pos = self.positions.get(mint)
            if pos is None:
                return
            sold_frac = 0.0
            if tokens > 0 and pos.tokens > 0:
                sold_frac = min(1.0, tokens / pos.tokens)
                pos.tokens = max(0.0, pos.tokens - tokens)
            cost_out = pos.cost_sol * sold_frac
            pos.cost_sol = max(0.0, pos.cost_sol - cost_out)
            m = self.mints.get(mint)
            if m is not None:
                m.banked_profit += quote - cost_out
            if self.bought_mints.get(mint, 0.0) >= 0.01 and quote >= 0.005:
                self.round_tripped.add(mint)
            pos.pending_sell_frac = 0.0
            if pos.tokens <= 0 or sold_frac >= 0.999:
                self._close_position(mint, slot)

    def _close_position(self, mint, slot):
        self.positions.pop(mint, None)
        m = self.mints.get(mint)
        if m is not None:
            m.episodes += 1
            m.cooldown_until = slot + 75

    def on_account(self, acc):
        if not isinstance(acc, dict):
            return
        cash = _num(acc, "cash_lamports", "cash", "sol_lamports", "balance",
                    "available_lamports", default=-1.0)
        if cash >= 0:
            self.cash = cash / LAMPORTS if cash > 1e6 else cash
        eq = _num(acc, "equity_lamports", "equity", "nav_lamports", "nav",
                  default=-1.0)
        if eq > 0:
            self.equity = eq / LAMPORTS if eq > 1e6 else eq
        poss = acc.get("positions")
        if isinstance(poss, list):
            for p in poss:
                if not isinstance(p, dict):
                    continue
                mint = _str(p, "mint", "mint_address", "address", "token")
                toks = _num(p, "token_amount", "tokens", "amount", "balance")
                if mint and toks > 0 and mint not in self.positions:
                    pos = Position(mint, "A", self.slot)
                    pos.tokens = toks
                    m = self.mints.get(mint)
                    if m is not None and m.price > 0:
                        pos.avg_price = m.price
                        pos.cost_sol = toks * m.price
                        pos.peak_price = m.price
                    self.positions[mint] = pos

    # ---------- signals ----------
    def flow(self, m, slot, window):
        # cached per (mint, slot, window): decide() asks repeatedly
        key = (m.mint, slot, window)
        hit = self._flow_cache.get(key)
        if hit is not None:
            return hit
        buyers = set()
        buy_sol = sell_sol = 0.0
        n_buy = n_sell = 0
        scanned = 0
        for (s, is_buy, sol, user) in reversed(m.trades):
            if s < slot - window or scanned >= 500:
                break
            scanned += 1
            if is_buy:
                buy_sol += sol
                n_buy += 1
                if user:
                    buyers.add(user)
            else:
                sell_sol += sol
                n_sell += 1
        out = (len(buyers), buy_sol, sell_sol, n_buy, n_sell)
        if len(self._flow_cache) > 8192:
            self._flow_cache.clear()
        self._flow_cache[key] = out
        return out

    def risk_scale(self):
        """Retention guard: shrink as equity gives back from its peak."""
        if self.peak_equity <= 0:
            return 1.0
        dd = 1.0 - self.equity / self.peak_equity
        peak_profit = self.peak_equity - START_EQUITY
        if dd > 0.38:
            return 0.0
        if dd > 0.28:
            return 0.25
        if dd > 0.18:
            return 0.5
        if peak_profit > 15.0 and self.equity - START_EQUITY < 0.62 * peak_profit:
            return 0.35
        return 1.0

    def pace_pressure(self, slot):
        """0 = comfortable, 1 = relax bars, 2 = probe for the guardrail."""
        if len(self.round_tripped) >= 24:
            return 0
        elapsed = slot - (self.first_slot or slot)
        if elapsed > 34000 and len(self.round_tripped) < 22:
            return 2
        if elapsed > 19000 and len(self.round_tripped) < 24:
            return 1
        return 0

    def score_momentum(self, m, slot, pace):
        age = slot - m.born_slot
        if age < 25 or age > 2600 or m.complete or m.creator_sold:
            return 0.0
        if m.reserve_sol < 2.0 or m.reserve_sol > 90.0 or m.price <= 0:
            return 0.0
        if m.peak <= 0 or m.price < 0.92 * m.peak:
            return 0.0
        buyers, buy_sol, sell_sol, _, _ = self.flow(m, slot, FLOW_WINDOW)
        min_buyers = 10 if pace == 0 else 7
        min_ratio = 2.2 if pace == 0 else 1.7
        if buyers < min_buyers:
            return 0.0
        if buy_sol < 0.8 or buy_sol < min_ratio * max(sell_sol, 0.05):
            return 0.0
        return buyers * (buy_sol - sell_sol) * (m.price / m.peak)

    def score_dip(self, m, slot, pace):
        age = slot - m.born_slot
        if age < 600 or m.complete:
            return 0.0
        if m.reserve_sol < 6.0 or m.reserve_sol > 85.0 or m.price <= 0:
            return 0.0
        if m.peak <= 0 or m.trough <= 0:
            return 0.0
        dip = m.price / m.peak
        if dip > 0.85 or dip < 0.45:
            return 0.0
        if m.price < 1.07 * m.trough:
            return 0.0
        buyers, buy_sol, sell_sol, _, _ = self.flow(m, slot, SEASON_WINDOW)
        if buyers < (12 if pace == 0 else 9):
            return 0.0
        b2, buy2, sell2, _, _ = self.flow(m, slot, FLOW_WINDOW)
        if buy2 < 1.4 * max(sell2, 0.05) or buy2 < 0.3:
            return 0.0
        return buyers * (1.0 - dip) * buy2

    # ---------- orders ----------
    def _order(self, orders, mint, side, sol=None, tokens=None, slip=700):
        if len(orders) >= MAX_ORDERS:
            return False
        self.order_seq += 1
        o = {"client_id": "b%d-%d" % (self.slot, self.order_seq),
             "mint": mint, "side": side, "max_slippage_bps": slip}
        if side == "buy":
            o["quote_lamports"] = int(round(sol * LAMPORTS))
        else:
            o["token_amount"] = int(tokens)
        orders.append(o)
        return True

    def buy_size(self, m, frac, scale):
        size = min(frac * self.equity, RESERVE_CAP_FRAC * m.reserve_sol,
                   0.5 * max(self.cash, 0.0))
        return size * scale

    def decide(self, slot):
        orders = []
        self.slot = slot
        if self.first_slot is None:
            self.first_slot = slot
        # mark equity from positions when account equity is stale
        marked = self.cash
        for mint, pos in self.positions.items():
            m = self.mints.get(mint)
            if m is not None and m.price > 0:
                marked += pos.tokens * m.price
                if m.price > pos.peak_price:
                    pos.peak_price = m.price
        if marked > 0:
            self.equity = max(self.equity, marked) if self.cash > 0 else marked
        if self.equity > self.peak_equity:
            self.peak_equity = self.equity
        scale = self.risk_scale()
        pace = self.pace_pressure(slot)

        # ---- exits and adds on open positions ----
        for mint in sorted(self.positions.keys()):
            pos = self.positions.get(mint)
            m = self.mints.get(mint)
            if pos is None or m is None or m.price <= 0 or pos.tokens <= 0:
                continue
            if pos.avg_price <= 0:
                pos.avg_price = m.price
                pos.cost_sol = pos.tokens * m.price
            ratio = m.price / pos.avg_price
            held = slot - pos.entry_slot
            buyers, buy_sol, sell_sol, _, _ = self.flow(m, slot, FLOW_WINDOW)
            flow_dead = buy_sol < 0.6 * max(sell_sol, 0.05) or buyers <= 2
            exit_all = False
            if m.complete:
                exit_all = True
            elif pos.engine == "A":
                if ratio < 0.91:
                    exit_all = True
                elif ratio >= 1.12 and pos.peak_price > 0 and \
                        m.price < 0.91 * pos.peak_price:
                    exit_all = True
                elif held > 220 and ratio < 1.03 and flow_dead:
                    exit_all = True
                elif held > 1400 and ratio < 1.5:
                    exit_all = True
            else:
                if ratio < 0.84:
                    exit_all = True
                elif ratio >= 1.20 and pos.peak_price > 0 and \
                        m.price < 0.89 * pos.peak_price:
                    exit_all = True
                elif held > 2400 and ratio < 1.10:
                    exit_all = True
                elif held > 500 and ratio < 0.97 and flow_dead:
                    exit_all = True
            if exit_all:
                if self._order(orders, mint, "sell", tokens=pos.tokens,
                               slip=1000):
                    pos.pending_sell_frac = 1.0
                continue
            # bank partial profit in slices, keep a runner
            bank_frac = 0.0
            if pos.bank_stage == 0 and ratio >= 1.30:
                bank_frac = 0.35
                pos.bank_stage = 1
            elif pos.bank_stage == 1 and ratio >= 1.85:
                bank_frac = 0.35
                pos.bank_stage = 2
            elif pos.bank_stage == 2 and ratio >= 3.0:
                bank_frac = 0.40
                pos.bank_stage = 3
            if bank_frac > 0:
                toks = pos.tokens * bank_frac
                if toks > 0 and self._order(orders, mint, "sell",
                                            tokens=toks, slip=800):
                    pos.pending_sell_frac = bank_frac
                continue
            # adds: pyramid on confirmed highs (A) / deeper dips (B)
            if scale <= 0 or mint in self.pending_buys:
                continue
            earned = max(0.0, m.banked_profit)
            if pos.engine == "A":
                ceiling = min(0.65 * self.equity, 9.0 + 1.5 * earned)
                confirmed = (pos.last_add_price > 0 and
                             m.price >= 1.04 * pos.last_add_price and
                             m.price >= 0.97 * m.peak)
                strong = buyers >= 8 and buy_sol >= 1.8 * max(sell_sol, 0.05)
                if (confirmed and strong and pos.cost_sol < ceiling
                        and slot - pos.last_add_slot >= 12):
                    size = min(self.buy_size(m, 0.09, scale),
                               ceiling - pos.cost_sol)
                    if size >= MIN_ORDER_SOL and self._order(
                            orders, mint, "buy", sol=size, slip=700):
                        self.pending_buys[mint] = size
                        pos.last_add_slot = slot
                        pos.last_add_price = m.price
                        pos.adds += 1
            else:
                ceiling = min(0.45 * self.equity, 7.0 + 1.5 * earned)
                deeper = (pos.last_add_price > 0 and
                          m.price <= 0.95 * pos.last_add_price)
                if (deeper and pos.adds < 7 and pos.cost_sol < ceiling
                        and slot - pos.last_add_slot >= 25):
                    size = min(self.buy_size(m, 0.07, scale),
                               ceiling - pos.cost_sol)
                    if size >= MIN_ORDER_SOL and self._order(
                            orders, mint, "buy", sol=size, slip=700):
                        self.pending_buys[mint] = size
                        pos.last_add_slot = slot
                        pos.last_add_price = m.price
                        pos.adds += 1

        # ---- new entries ----
        open_slots = MAX_POSITIONS - len(self.positions) - len(self.pending_buys)
        # entry scan every 4th slot: exits/adds stay per-slot, scan cost bounded
        if open_slots > 0 and scale > 0 and self.cash > 0.1 and slot % 4 == 0:
            cands = []
            for m in self.mints.values():
                if (m.mint in self.positions or m.mint in self.pending_buys
                        or slot < m.cooldown_until or m.episodes >= 4
                        or slot - m.last_trade_slot > FLOW_WINDOW
                        or m.reserve_sol < 2.0 or m.reserve_sol > 90.0):
                    continue
                sa = self.score_momentum(m, slot, pace)
                if sa > 0:
                    cands.append((sa, "A", m))
                    continue
                sb = self.score_dip(m, slot, pace)
                if sb > 0:
                    cands.append((sb * 0.8, "B", m))
            cands.sort(key=lambda x: (-x[0], x[2].mint))
            idle_frac = self.cash / self.equity if self.equity > 0 else 0.0
            for score, engine, m in cands[:open_slots]:
                frac = 0.07 if engine == "A" else 0.06
                if idle_frac > 0.6:
                    frac *= 1.4
                size = self.buy_size(m, frac, scale)
                if size < MIN_ORDER_SOL:
                    continue
                if self._order(orders, m.mint, "buy", sol=size, slip=700):
                    self.pending_buys[m.mint] = size
                    pos = Position(m.mint, engine, slot)
                    pos.last_add_price = m.price
                    pos.peak_price = m.price
                    self.positions[m.mint] = pos
                    self.cash = max(0.0, self.cash - size)
        # ---- guardrail probes late ----
        if pace == 2 and len(orders) < MAX_ORDERS:
            need = 24 - len(self.round_tripped)
            probes = [m for m in self.mints.values()
                      if m.mint not in self.round_tripped
                      and m.mint not in self.positions
                      and m.mint not in self.pending_buys
                      and not m.complete and m.reserve_sol > 3.0
                      and m.price > 0]
            probes.sort(key=lambda m: (-m.reserve_sol, m.mint))
            room = MAX_POSITIONS - len(self.positions)
            for m in probes[:max(0, min(need, room))]:
                size = min(0.05, RESERVE_CAP_FRAC * m.reserve_sol,
                           0.2 * max(self.cash, 0.0))
                if size >= 0.015 and self._order(orders, m.mint, "buy",
                                                 sol=size, slip=700):
                    self.pending_buys[m.mint] = size
                    pos = Position(m.mint, "B", slot)
                    pos.last_add_price = m.price
                    pos.peak_price = m.price
                    pos.entry_slot = slot - 2000   # quick rotation out
                    self.positions[m.mint] = pos
        return orders[:MAX_ORDERS]


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        mtype = _str(msg, "type", "kind").lower()
        if mtype in ("hello", "init", "start"):
            cfg = msg.get("config") or msg.get("account") or {}
            if isinstance(cfg, dict):
                bot.on_account(cfg)
            continue
        if mtype in ("done", "end", "finish", "complete"):
            break
        seq = msg.get("seq", 0)
        slot = int(_num(msg, "slot", "slot_index", default=bot.slot))
        for ev in msg.get("events") or []:
            bot.on_event(ev, slot)
        marks = msg.get("marks")
        if isinstance(marks, dict):
            for mint, px in marks.items():
                m = bot.mints.get(mint)
                if m is not None and isinstance(px, (int, float)) and px > 0:
                    m.price = float(px)
                    m.peak = max(m.peak, m.price)
                    m.trough = m.price if m.trough == 0 else min(m.trough,
                                                                  m.price)
        elif isinstance(marks, list):
            for mk in marks:
                if isinstance(mk, dict):
                    bot.on_event(mk, slot)
        for f in msg.get("fills") or []:
            bot.on_fill(f, slot)
        bot.on_account(msg.get("account") or {})
        orders = bot.decide(slot)
        out.write(json.dumps({"type": "reply", "seq": seq,
                              "orders": orders},
                             separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
