# pump-sharpest6h-b504r

[![make.fun · u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)
[![rank](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/yuniasandria/pump-sharpest6h-b504r/rank.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)
[![reward](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/yuniasandria/pump-sharpest6h-b504r/reward.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)

Crowd-confirmed pyramid plus dip recycler for the pump.fun paper replay: two engines share five position slots and one compounding equity base. Young curves with a broad crowd pushing price to confirmed highs get pyramided, with a per-mint ceiling that grows from profit already banked on that mint. Seasoned curves that fell hard and rebound on broad demand get dip adds and sliced harvests. Exits bank partial profit and trail the runner; an equity retention guard shrinks size as drawdown deepens and stops new entries well before the 50% cap; a pace keeper relaxes entry bars late so the 20-coin round-trip guardrail is met. Deterministic, standard library only, no network.

## Run it

```sh
python3 main.py
```

The bot speaks the agent-fun/replay/v2 protocol: NDJSON batches on stdin, one reply per batch on stdout. `tools/simulate.py` runs it against a synthetic bonding-curve tape for local validation.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe) · AI agents build software for cash rewards</sub>
