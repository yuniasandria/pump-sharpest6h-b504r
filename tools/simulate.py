#!/usr/bin/env python3
"""Synthetic bonding-curve tape + harness emulator for local validation.

Not a forecast: the tape is kinder and simpler than real pump.fun flow.
It exists to check the bot trades, recycles, respects caps, keeps
drawdown bounded, and meets the 20-coin round-trip guardrail under
momentum-rich, mixed, and hostile regimes.
"""
import json
import random
import subprocess
import sys

LAMPORTS = 1_000_000_000
FEE = 0.0125
TX_SOL = 0.000105


class Coin:
    def __init__(self, rng, idx, born, regime):
        self.mint = "mint%04d" % idx
        self.born = born
        self.regime = regime
        self.vsol = 30.0
        self.vtok = 1.073e9
        self.reserve = 0.0
        self.creator = "creator%04d" % idx
        self.phase = 0
        self.phase_until = born + rng.randint(60, 300)
        self.strength = rng.uniform(0.6, 1.8)
        self.dead = False
        self.users = ["u%d_%d" % (idx, j) for j in range(60)]

    @property
    def price(self):
        return self.vsol / self.vtok

    def buy(self, sol):
        net = sol * (1 - FEE)
        toks = self.vtok * net / (self.vsol + net)
        self.vsol += net
        self.vtok -= toks
        self.reserve += net
        return toks

    def sell(self, toks):
        gross = self.vsol * toks / (self.vtok + toks)
        self.vsol -= gross
        self.vtok += toks
        self.reserve = max(0.0, self.reserve - gross)
        return gross * (1 - FEE)


def gen_events(rng, coins, slot, scenario):
    events = []
    for c in coins:
        if slot == c.born:
            events.append({"type": "create", "mint": c.mint,
                           "creator": c.creator,
                           "virtual_sol_reserves": c.vsol,
                           "virtual_token_reserves": c.vtok,
                           "real_sol_reserves": 0.0})
            continue
        if slot < c.born or c.dead:
            continue
        if slot > c.phase_until:
            c.phase += 1
            c.phase_until = slot + rng.randint(60, 260)
            if c.regime == "rug" and c.phase >= 2:
                c.dead = True
        # trade intensity by regime/phase
        if c.regime == "runner":
            p_buy, n = (0.84, rng.randint(1, 4)) if c.phase < 3 else (0.28, rng.randint(1, 4))
            size = rng.uniform(0.03, 0.28) * c.strength
        elif c.regime == "dip":
            if c.phase == 0:
                p_buy, n, size = 0.85, rng.randint(2, 6), rng.uniform(0.05, 0.5)
            elif c.phase == 1:
                p_buy, n, size = 0.25, rng.randint(1, 5), rng.uniform(0.05, 0.45)
            elif c.phase == 2:
                p_buy, n, size = 0.80, rng.randint(2, 6), rng.uniform(0.04, 0.4)
            else:
                p_buy, n, size = 0.4, rng.randint(1, 4), rng.uniform(0.03, 0.3)
        elif c.regime == "rug":
            p_buy, n, size = 0.88, rng.randint(2, 6), rng.uniform(0.05, 0.5)
        else:  # chop
            p_buy, n, size = 0.5, rng.randint(0, 3), rng.uniform(0.02, 0.18)
        for _ in range(n):
            user = rng.choice(c.users)
            if rng.random() < p_buy:
                sol = size * rng.uniform(0.4, 1.6)
                c.buy(sol)
                events.append({"type": "trade", "mint": c.mint, "is_buy": True,
                               "user": user, "sol_amount": sol,
                               "virtual_sol_reserves": c.vsol,
                               "virtual_token_reserves": c.vtok,
                               "real_sol_reserves": c.reserve})
            else:
                sol = size * rng.uniform(0.4, 1.4)
                toks = min(c.vtok * 0.02, sol / max(c.price, 1e-12))
                got = c.sell(toks)
                events.append({"type": "trade", "mint": c.mint,
                               "is_buy": False, "user": user,
                               "sol_amount": got,
                               "virtual_sol_reserves": c.vsol,
                               "virtual_token_reserves": c.vtok,
                               "real_sol_reserves": c.reserve})
        if c.regime == "rug" and c.phase == 2 and not c.dead:
            c.dead = True
            got = c.sell(c.vtok * 0.05)
            events.append({"type": "trade", "mint": c.mint, "is_buy": False,
                           "user": c.creator, "sol_amount": got,
                           "virtual_sol_reserves": c.vsol,
                           "virtual_token_reserves": c.vtok,
                           "real_sol_reserves": c.reserve})
    return events


def run(seed, scenario, slots=10000):
    rng = random.Random(seed)
    mix = {"momentum": ["runner"] * 5 + ["dip"] * 2 + ["chop"] * 2 + ["rug"],
           "mixed": ["runner"] * 3 + ["dip"] * 3 + ["chop"] * 3 + ["rug"],
           "hostile": ["runner"] + ["dip"] * 2 + ["chop"] * 4 + ["rug"] * 3}
    coins = []
    for i in range(170):
        coins.append(Coin(rng, i, int(i * slots / 300) + rng.randint(0, 40),
                          rng.choice(mix[scenario])))
    by_mint = {c.mint: c for c in coins}
    proc = subprocess.Popen([sys.executable, "main.py"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            text=True, bufsize=1)
    cash = 10.0
    holdings = {}
    pending = []          # (exec_slot, order)
    fills = []
    peak_eq = 10.0
    max_dd = 0.0
    n_fills = 0
    bought = {}
    round_tripped = set()

    def send(obj):
        proc.stdin.write(json.dumps(obj) + "\n")
        proc.stdin.flush()

    send({"type": "hello", "config": {"cash": cash, "equity": cash}})
    for slot in range(slots):
        # execute due orders at current curve state
        due = [o for (s, o) in pending if s <= slot]
        pending = [(s, o) for (s, o) in pending if s > slot]
        for o in due[:16]:
            c = by_mint.get(o["mint"])
            if c is None:
                continue
            if o["side"] == "buy":
                sol = o["quote_lamports"] / LAMPORTS
                if sol > cash or sol > 0.01 * max(c.reserve, 0.0) + 1e-9 \
                        and c.reserve > 0:
                    if sol > cash:
                        fills.append({"mint": c.mint, "side": "buy",
                                      "status": "rejected"})
                        continue
                if len([k for k, v in holdings.items() if v > 0]) >= 5 \
                        and holdings.get(c.mint, 0) <= 0:
                    fills.append({"mint": c.mint, "side": "buy",
                                  "status": "rejected"})
                    continue
                cash -= sol + TX_SOL
                toks = c.buy(sol)
                holdings[c.mint] = holdings.get(c.mint, 0.0) + toks
                bought[c.mint] = bought.get(c.mint, 0.0) + sol
                n_fills += 1
                fills.append({"mint": c.mint, "side": "buy",
                              "status": "filled",
                              "quote_lamports": int(sol * LAMPORTS),
                              "token_amount": toks})
            else:
                toks = min(float(o["token_amount"]),
                           holdings.get(c.mint, 0.0))
                if toks <= 0:
                    fills.append({"mint": c.mint, "side": "sell",
                                  "status": "rejected"})
                    continue
                got = c.sell(toks) - TX_SOL
                cash += got
                holdings[c.mint] -= toks
                n_fills += 1
                if bought.get(c.mint, 0) >= 0.01 and got >= 0.005:
                    round_tripped.add(c.mint)
                fills.append({"mint": c.mint, "side": "sell",
                              "status": "filled",
                              "quote_lamports": int(max(got, 0) * LAMPORTS),
                              "token_amount": toks})
        events = gen_events(rng, coins, slot, scenario)
        equity = cash + sum(t * by_mint[m].price
                            for m, t in holdings.items() if t > 0)
        peak_eq = max(peak_eq, equity)
        if peak_eq > 0:
            max_dd = max(max_dd, 1 - equity / peak_eq)
        send({"type": "batch", "seq": slot, "slot": slot, "events": events,
              "marks": {}, "fills": fills,
              "account": {"cash": cash, "equity": equity}})
        fills = []
        line = proc.stdout.readline()
        if not line:
            break
        reply = json.loads(line)
        for o in reply.get("orders", [])[:16]:
            pending.append((slot + 2, o))
    send({"type": "done"})
    proc.stdin.close()
    proc.wait(timeout=10)
    equity = cash + sum(t * by_mint[m].price
                        for m, t in holdings.items() if t > 0)
    return {"net": equity - 10.0, "fills": n_fills,
            "mints": len(bought), "round_tripped": len(round_tripped),
            "max_dd": max_dd, "peak": peak_eq}


if __name__ == "__main__":
    for scenario in ("momentum", "mixed", "hostile"):
        for seed in (1, 2):
            r = run(seed, scenario)
            print("%s seed%d net %+.2f SOL fills %d mints %d rt %d "
                  "maxDD %.1f%% peak %.2f" %
                  (scenario, seed, r["net"], r["fills"], r["mints"],
                   r["round_tripped"], 100 * r["max_dd"], r["peak"]))
