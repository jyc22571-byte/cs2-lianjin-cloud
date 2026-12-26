"""用同一份报价生成两个榜，扫描只做候选筛选，真实挂单磨损和总价需在试算里核对。"""
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import time
import uuid

from tradeup import BOUNDS, WEAR_EN, WEAR_ZH, Contract, net, metrics

VERSION = "screen-v3.0"
BEIJING = timezone(timedelta(hours=8))
MODES = (("久经→略磨", "S酒精", "久经", "略磨"), ("略磨→崭新", "S略磨", "略磨", "崭新"),
         ("破损→久经", "S破损", "破损", "久经"))
QUICK = {"set_spy_tech", "set_overpass_2024", "set_arabesque", "set_train_2025",
         "set_timed_drops_achroma", "set_timed_drops_exuberant"}


def stamp(t):
    return datetime.fromtimestamp(t, BEIJING).strftime("%Y-%m-%d %H:%M")


def watchlist(cat, scope, settings):
    names = set()
    for iid, (cid, _, pool) in cat.chains.items():
        if scope == "quick" and cid not in QUICK:
            continue
        for w in list(WEAR_ZH)[:4]:
            names.add(cat.mh(iid, w))
            if settings.get("include_souvenir", True):
                names.add(cat.mh(iid, w, True))
        for p in pool:
            for w in WEAR_ZH:
                names.add(cat.mh(p["id"], w))
    # 同款普通和纪念品聚集，以便取消后仍能使用已完成的部分，避免纪念品单独成批时全缺。
    def key(n):
        return n.removeprefix("Souvenir "), n
    return sorted(names - {None}, key=key)


def pool_mean(engine, pool, wear):
    quotes = [engine.quote(engine.cat.mh(p["id"], wear), engine.mode)[0] for p in pool]
    if not quotes or None in quotes:
        return None
    return sum(net(p, engine.fee_sell) for p in quotes)/len(quotes)


def samples(engine, iid, wear, souvenir, positions):
    it = engine.cat.items[iid]
    lo, hi = BOUNDS[wear]
    lo, hi = max(lo, it["wmin"]), min(hi, it["wmax"])
    if hi <= lo:
        return
    for pos in positions:
        f = round(lo + pos*(hi-lo), 8)
        yield engine.ingredient(iid, f, souvenir)


def shortlist(options, count):
    """优先取不同饰品的最低估价，另留一个归一化磨损最小的候选。"""
    cheapest = {}
    for p in sorted(options, key=lambda p: (p["price"], p["z"], p["iid"])):
        cheapest.setdefault((p["iid"], p["souvenir"]), p)
    selected = list(cheapest.values())[:count]
    if options:
        lowest = min(options, key=lambda p: (p["z"], p["price"]))
        if lowest not in selected:
            selected.append(lowest)
    return selected


def rank_key(r):
    # 同一收藏品/等级只留一条。优先按求购或跌价压力下较低的净值比较，缺求购则单列。
    conservative = min(r["stress_ev"], r["bid_ev"]) if r["bid_ev"] is not None else r["stress_ev"]
    return (r["bid_ev"] is not None, conservative, r["profit_prob"], r["ev"], -r["cost"])


def scan(cat, snapshot, settings, scope="all", progress=None, stop=None):
    if not snapshot:
        raise ValueError("没有同一时段的可用报价，请先联网快扫")
    engine = Contract(cat, snapshot, settings)
    ev_modes = {mode: [] for mode, *_ in MODES}
    s_modes = {label: [] for _, label, *_ in MODES}
    stats = Counter(tested=0, missing=0, thin=0, off_target=0)
    chains = defaultdict(list)
    filler_groups = defaultdict(lambda: defaultdict(list))
    variants = (False, True) if engine.rules["include_souvenir"] else (False,)
    for iid, (cid, tier, _) in cat.chains.items():
        if scope == "quick" and cid not in QUICK:
            continue
        chains[cid, tier].append(iid)
        for souvenir in variants:
            wear = WEAR_EN["崭新"]
            if engine.quote(cat.mh(iid, wear, souvenir), "sell")[0]:
                # FN 挂单没有更好一档可插值。用可用区间偏高的磨损，避免把零磨当作免费。
                filler_groups[tier][cid].extend(samples(engine, iid, wear, souvenir, (.75,)))
    fillers = {}
    for tier, groups in filler_groups.items():
        for qty in range(1, 10):
            available = [[p for p in group if p["depth"] >= qty] for group in groups.values()]
            representatives = [shortlist(rows, 1)[0] for rows in available if rows]
            fillers[tier, qty] = shortlist(representatives, 5)
    for index, ((cid, tier), ids) in enumerate(chains.items(), 1):
        if stop and stop.is_set():
            raise InterruptedError("扫描已取消")
        col = cat.collections[cid]
        name = col.get("name_zh") or col.get("name_en") or cid
        if progress:
            progress(index, len(chains), name)
        tt = cat.pools[cid]["tiers"][tier]
        pool = tt["pool"]
        means = {w: pool_mean(engine, pool, w) for w in list(WEAR_ZH)[:4]}
        own_group = filler_groups[tier].get(cid, [])
        for mode, label, buy_zh, target in MODES:
            buy = WEAR_EN[buy_zh]
            same, low = means[buy], means[WEAR_EN[target]]
            mains = []
            for iid in ids:
                it = cat.items[iid]
                for souvenir in variants:
                    price, depth, _, _ = engine.quote(cat.mh(iid, buy, souvenir), "sell")
                    if not price:
                        continue
                    mains.extend(samples(engine, iid, buy, souvenir, (.5, .85)))
                    cost10 = price*10*(1+engine.fee_buy)
                    if same and low and same/cost10 >= .8:
                        s_modes[label].append(dict(iid=iid, name=cat.name(iid), col=name, rarity=tier,
                            souvenir=souvenir, span=round(it["wmax"]-it["wmin"], 6), depth=depth,
                            main_price=price, filter_v=round(same/cost10, 4), S=round(low/cost10, 4)))
            best = None
            for n in range(1, 10):
                # 先筛数量，再截断候选，防止仅 1 件的低价纪念品挤掉可买足的普通版。
                ready = [p for p in mains if p["depth"] >= n]
                stats["thin"] += len(mains) - len(ready)
                options = list(fillers.get((tier, 10-n), []))
                for own in shortlist([p for p in own_group if p["depth"] >= 10-n], 1):
                    if own not in options:
                        options.append(own)
                for main in shortlist(ready, 3):
                    for filler in options:
                        stats["tested"] += 1
                        try:
                            r = engine.calculate(((main, n), (filler, 10-n)))
                        except ValueError:
                            stats["missing"] += 1
                            continue
                        if r["thin"]:
                            stats["thin"] += 1
                            continue
                        hit = sum(o["prob"] for o in r["outs"] if o["cid"] == cid and o["bracket"] == target)
                        if not hit:
                            stats["off_target"] += 1
                            continue
                        if best and rank_key(r) <= best[0]:
                            continue
                        depths = [p["depth"] for p in (main, filler)]
                        row = dict(iid=main["iid"], main=cat.name(main["iid"]), col=name,
                            chain=f"{tier}→{tt['pool_tier']}", n=n, main_float=main["value"],
                            main_wear=main["wear"], main_souvenir=main["souvenir"],
                            main_price=round(main["price"], 4), main_platform=main["platform"],
                            fill=cat.name(filler["iid"]), filler_iid=filler["iid"], filler_float=filler["value"],
                            filler_wear=filler["wear"], filler_souvenir=filler["souvenir"],
                            filler_price=round(filler["price"], 4), filler_platform=filler["platform"],
                            avg=round(r["avg"], 9), min_depth=None if None in depths else min(depths),
                            target_prob=round(100*hit, 2), **metrics(r))
                        best = rank_key(r), row
            if best:
                ev_modes[mode].append(best[1])
    for rows in ev_modes.values():
        rows.sort(key=rank_key, reverse=True)
    for rows in s_modes.values():
        rows.sort(key=lambda r: (-r["S"], r["main_price"], r["iid"]))
    times = [e["t"] for e in snapshot.values()]
    meta = dict(date=stamp(max(times)), timezone="Asia/Shanghai", algorithm_version=VERSION,
                generated_at=stamp(time.time()), quote_from=stamp(min(times)), quote_to=stamp(max(times)),
                batch_id=uuid.uuid4().hex, pricing=engine.rules, scope=scope, stats=dict(stats, quotes=len(times)))
    return (dict(meta, kind="opportunity_only", modes=ev_modes),
            dict(meta, kind="main_screen", modes=s_modes))
