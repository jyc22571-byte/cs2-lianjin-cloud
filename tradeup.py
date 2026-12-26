"""十件普通/纪念品汰换。桌面、批量筛选、云端使用同一组公式。"""
from collections import Counter
from functools import lru_cache
import math
import market

WEAR_EN = {"崭新": "Factory New", "略磨": "Minimal Wear", "久经": "Field-Tested",
           "破损": "Well-Worn", "战痕": "Battle-Scarred"}
WEAR_ZH = {v: k for k, v in WEAR_EN.items()}
BRACKETS = list(zip(WEAR_ZH, (0, .07, .15, .38, .45), (.07, .15, .38, .45, 1.)))
BOUNDS = {w: (lo, hi) for w, lo, hi in BRACKETS}
PREV = dict(zip(list(WEAR_ZH)[1:], WEAR_ZH))
ORDER = ["common", "uncommon", "rare", "mythical", "legendary", "ancient"]


def bracket_of(f):
    for name, lo, hi in BRACKETS:
        if lo <= f < hi or (hi == 1 and f == 1):
            return name
    return None


def build_pools(collections):
    result = {}
    for cid, col in collections.items():
        tiers = {}
        for level, rarity in enumerate(ORDER):
            if not any(s.get("rarity") == rarity for s in col["skins"]):
                continue
            target = ORDER[level+1] if level+1 < len(ORDER) else None
            outputs = {s["item_id"]: s for s in col["skins"] if target and s.get("rarity") == target}
            tiers[rarity] = {"pool_tier": target if outputs else None,
                "pool": [{"id": iid, "name": s.get("full_zh") or s.get("full_en") or iid,
                          "rarity": target} for iid, s in outputs.items()]}
        result[cid] = {"name_en": col.get("name_en"), "name_zh": col.get("name_zh"), "tiers": tiers}
    return result


class Catalog:
    def __init__(self, collections, bridge):
        self.collections = collections
        self.pools = build_pools(collections)
        self.items, self.chains = {}, {}
        for cid, col in collections.items():
            cname = col.get("name_zh") or col.get("name_en") or cid
            for s in col["skins"]:
                iid = s["item_id"]
                b = bridge.get(iid) or {}
                r = s.get("rarity")
                it = self.items.setdefault(iid, {
                    "zh": s.get("full_zh") or b.get("zh_steamdt") or b.get("zh"),
                    "en": s.get("full_en"), "wmin": s.get("wear_min"), "wmax": s.get("wear_max"),
                    "rarity": r, "cols": [], "bridge": b})
                it["cols"].append((cid, cname))
                tier = self.pools[cid]["tiers"].get(r, {})
                if tier.get("pool") and b and not col.get("is_hidden_set") and cid != "set_xpshop_wpn_01":
                    self.chains[iid] = (cid, r, tier["pool"])

    def name(self, iid):
        it = self.items[iid]
        return it.get("zh") or it.get("en") or iid

    def mh(self, iid, wear, souvenir=False):
        bridge = self.items.get(iid, {}).get("bridge") or {}
        name = bridge.get("market_by_wear", {}).get(wear)
        if souvenir:
            if not name or wear not in bridge.get("souvenir_wears", []):
                return None
            return "Souvenir " + name
        return name

    def validate(self, slots):
        if not isinstance(slots, (list, tuple)) or len(slots) != 10:
            raise ValueError("需 10 个格子")
        tiers = set()
        for s in slots:
            if not isinstance(s, dict) or not isinstance(s.get("iid"), str) or s["iid"] not in self.chains:
                raise ValueError("材料不存在或没有符合条件的上级产物池")
            if s.get("stattrak") or s.get("statTrak"):
                raise ValueError("本模式仅支持普通与纪念品十件合同")
            it = self.items[s["iid"]]
            tiers.add(it["rarity"])
            norm(it, s.get("float"))
            if s.get("wear") not in WEAR_EN or WEAR_EN[s["wear"]] != bracket_of(s["float"]):
                raise ValueError("材料磨损档与实际浮点不一致")
            if not self.mh(s["iid"], WEAR_EN[s["wear"]]):
                raise ValueError("该物品无此磨损档，请核对磨损上限")
            if s.get("price") is not None and not market.positive(s["price"]):
                raise ValueError("费前单价需大于 0，自动价格请留空")
            if s.get("souvenir") and not self.mh(s["iid"], WEAR_EN[s["wear"]], True):
                raise ValueError(self.name(s["iid"]) + " 此档没有已核对的纪念品市场条目")
        if len(tiers) != 1:
            raise ValueError("10 件材料必须同稀有度")

    def names_for_slots(self, slots, premium):
        self.validate(slots)
        avg = average(norm(self.items[s["iid"]], s["float"]) for s in slots)
        names = set()
        for s in slots:
            iid, wear, souvenir = s["iid"], WEAR_EN[s["wear"]], s.get("souvenir", False)
            if s.get("price") is None:
                names.add(self.mh(iid, wear, souvenir))
                if premium and wear in PREV:
                    names.add(self.mh(iid, PREV[wear], souvenir))
            for p in self.chains[iid][2]:
                target = p["id"]
                names.add(self.mh(target, bracket_of(mapped(self.items[target], avg))))
        return sorted(names - {None})


def norm(it, f):
    lo, hi = it.get("wmin"), it.get("wmax")
    if not (market.finite(lo) and market.finite(hi) and market.finite(f)
            and 0 <= lo < hi <= 1 and lo <= f <= hi):
        raise ValueError("材料磨损必须是皮肤有效区间内的有限数值")
    return (f - lo) / (hi - lo)


def average(values):
    return math.fsum(values) / 10


def mapped(it, avg):
    lo, hi = it.get("wmin"), it.get("wmax")
    if not (market.finite(lo) and market.finite(hi) and 0 <= lo < hi <= 1):
        raise ValueError("产物磨损范围缺失")
    # 仅清除十进制边界上的二进制尾差，不对输入浮点先行取整。
    return min(hi, max(lo, round(lo + (hi-lo)*avg, 12)))


def net(price, fee):
    # 卖家服务费单件向上取整到分；扣费后再做概率加权。
    return round(price - math.ceil(price * fee * 100 - 1e-9) / 100, 8)


def interpolate(it, f, wear, price, prev):
    if not market.positive(prev) or prev <= price:
        return price
    lo, hi = BOUNDS[wear]
    lo, hi = max(it["wmin"], lo), min(it["wmax"], hi)
    if hi <= lo or lo > BOUNDS[wear][0]:
        return price
    return price + (prev - price) * min(1, max(0, (hi - f)/(hi - lo)))


class Contract:
    def __init__(self, catalog, snapshot, settings):
        self.cat, self.snapshot = catalog, snapshot
        self.rules = market.pricing(settings)
        self.fee_buy, self.fee_sell = self.rules["fee_buy"], self.rules["fee_sell"]
        self.mode = self.rules["sell_mode"]
        self.quote = lru_cache(None)(self._quote)
        self.out_price = lru_cache(None)(self._out_price)

    def _quote(self, name, mode):
        entry = self.snapshot.get(name) or {}
        return market.quote(entry.get("data") or {}, self.rules["platform_order"], mode, entry.get("t"))

    def ingredient(self, iid, f, souvenir=False, actual=None):
        it = self.cat.items[iid]
        z = norm(it, f)
        wear = bracket_of(f)
        name = self.cat.mh(iid, wear, souvenir)
        if actual is not None:
            price, depth, platform = actual, None, "手填"
        else:
            # 买入始终用在售，卖出选择求购时也不能假设材料能按求购价立即买到。
            price, depth, platform, _ = self.quote(name, "sell")
            if price is None:
                raise ValueError(f"{self.cat.name(iid)} 的 {WEAR_ZH[wear]} 档无价格")
            if self.rules["float_premium"] is not False and wear in PREV:
                prev_name = self.cat.mh(iid, PREV[wear], souvenir)
                prev, _, source, _ = self.quote(prev_name, "sell")
                if platform == source:
                    price = interpolate(it, f, wear, price, prev)
        return dict(iid=iid, wear=WEAR_ZH[wear], souvenir=bool(souvenir), market=name, platform=platform,
                    price=price, depth=depth, z=z, value=f, cid=self.cat.chains[iid][0])

    def _out_price(self, iid, wear):
        name = self.cat.mh(iid, wear)
        price, _, source, _ = self.quote(name, self.mode)
        if price is None:
            raise ValueError(f"估值不完整：产物 {self.cat.name(iid)} {WEAR_ZH[wear]} 缺少有效价格，无法计算净EV")
        bid = self.quote(name, "bid")[0]
        return price, net(price, self.fee_sell), net(price*.95, self.fee_sell), (
            net(bid, self.fee_sell) if bid else None), source

    def calculate(self, parts):
        # parts 是 (已校验的单件材料, 数量)，同收藏品主辅料合并为同一个概率池。
        groups, needs = {}, Counter()
        cost = math.fsum(p["price"] * n for p, n in parts) * (1 + self.fee_buy)
        avg = average(p["z"] for p, n in parts for _ in range(n))
        for p, count in parts:
            cid, _, pool = self.cat.chains[p["iid"]]
            groups[cid] = (pool, groups.get(cid, (None, 0))[1] + count)
            if p["depth"] is not None:
                needs[p["market"]] += count
        thin = any(p["depth"] is not None and needs[p["market"]] > p["depth"] for p, _ in parts)
        outs, exp, stressed, bid_exp, win = [], 0., 0., 0., 0.
        for cid, (pool, count) in groups.items():
            prob = count / (10 * len(pool))
            for item in pool:
                iid = item["id"]
                f = mapped(self.cat.items[iid], avg)
                wear = bracket_of(f)
                price, payout, stress, bid, source = self.out_price(iid, wear)
                profit = payout - cost
                exp += prob * payout
                stressed += prob * stress
                if bid is None:
                    bid_exp = None
                elif bid_exp is not None:
                    bid_exp += prob * bid
                if profit > 1e-8:
                    win += prob
                outs.append(dict(iid=iid, pool=self.cat.name(iid), cid=cid, bracket=WEAR_ZH[wear],
                                 float=f, prob=prob, price=price, net=payout, profit=profit, platform=source))
        ev = exp - cost
        return dict(avg=avg, cost=cost, expected=exp, ev=ev, roi=100*ev/cost,
                    stress_ev=stressed-cost, bid_ev=None if bid_exp is None else bid_exp-cost,
                    profit_prob=100*win, worst=min(o["profit"] for o in outs), best=max(o["profit"] for o in outs),
                    outs=outs, thin=thin, fee_sell=self.fee_sell)

    def simulate(self, slots):
        self.cat.validate(slots)
        parts = Counter((s["iid"], s["float"], bool(s.get("souvenir")), s.get("price")) for s in slots)
        return self.calculate([(self.ingredient(*key), count) for key, count in parts.items()])


def metrics(result):
    keys = ("cost", "expected", "ev", "roi", "profit_prob", "worst", "best", "stress_ev", "bid_ev")
    return {k: round(result[k], 2) if result[k] is not None else None for k in keys}
