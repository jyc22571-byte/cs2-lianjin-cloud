"""SteamDT 只读报价。区分在售和求购，禁止把错误响应写成有效空报价。"""
import json
import math
import os
from pathlib import Path
import tempfile
import threading
import time
import urllib.parse
import urllib.request

ENDPOINT = "https://open.steamdt.com/open/cs2/v1/price/"
DEFAULTS = dict(fee_buy=0.0, fee_sell=0.015, platform_order=["BUFF"],
                sell_mode="sell", float_premium=True, include_souvenir=True)


def finite(v):
    return type(v) in (int, float) and math.isfinite(v)


def positive(v):
    return finite(v) and v > 0


def pricing(settings):
    rules = {k: settings.get(k, v) for k, v in DEFAULTS.items()}
    for key in ("fee_buy", "fee_sell"):
        if not finite(rules[key]) or not 0 <= rules[key] < 1:
            raise ValueError("买卖费率必须在 0% 至 100% 之间，不含 100%")
    order = rules["platform_order"]
    if not isinstance(order, list) or not order or any(not isinstance(p, str) or not p for p in order):
        raise ValueError("请选择有效的计价平台")
    if rules["sell_mode"] not in ("sell", "bid"):
        raise ValueError("卖出估值仅支持在售或求购")
    return rules


def atomic_save(path, obj, pretty=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(obj, out, ensure_ascii=False, allow_nan=False, indent=1 if pretty else None,
                      separators=None if pretty else (",", ":"))
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def quote(data, order, mode="sell", reference=None):
    """返回 (人民币单价, 挂单总数量, 平台, 行情时间)。挂单数不是同价可购买量。"""
    bid = mode == "bid"
    for p in order:
        record = data.get(p) or {}
        if not isinstance(record, dict):
            continue
        value = record.get("biddingPrice" if bid else "sellPrice")
        depth = record.get("biddingCount" if bid else "sellCount")
        updated = record.get("updateTime")
        if positive(updated) and updated > 1e11:
            updated /= 1000
        if reference is not None and (not positive(depth) or not positive(updated)
                                      or not -600 <= reference - updated <= 86400):
            continue
        if not positive(value) or ((bid or depth is not None) and not positive(depth)):
            continue
        return value, depth, p, updated
    return None, None, None, None


def request_prices(names, key, single=False):
    if not isinstance(key, str) or not key.strip() or key.strip().startswith("请"):
        raise ValueError("请先在设置中填写 SteamDT API Key")
    if not 1 <= len(names) <= (1 if single else 100):
        raise ValueError("取价请求数量异常")
    if single:
        path = "single?" + urllib.parse.urlencode({"marketHashName": names[0]})
        body = None
    else:
        path = "batch"
        body = json.dumps({"marketHashNames": names}).encode()
    req = urllib.request.Request(ENDPOINT + path, data=body, headers={
        "Authorization": "Bearer " + key.strip(), "Content-Type": "application/json",
        "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20 if single else 60) as response:
        reply = json.load(response)
        json.dumps(reply, allow_nan=False)
    if not isinstance(reply, dict) or reply.get("success") is False or not isinstance(reply.get("data"), list):
        code = reply.get("errorCode") if isinstance(reply, dict) else None
        raise ValueError("SteamDT 请求未成功，错误码 " + (str(code) if finite(code) else "未知"))
    rows = [{"marketHashName": names[0], "dataList": reply["data"]}] if single else reply["data"]
    result = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("marketHashName"), str):
            raise ValueError("SteamDT 饰品条目异常")
        name = row["marketHashName"]
        entries = row.get("dataList")
        if not isinstance(entries, list) or any(not isinstance(v, dict) or
                not isinstance(v.get("platform"), str) or not v["platform"] for v in entries):
            raise ValueError("SteamDT 平台报价结构异常")
        if name in names:
            result[name] = {v["platform"]: v for v in entries}
    if not single and not result:
        raise ValueError("SteamDT 未返回本批任何饰品，保留原报价")
    return result


class Feed:
    """同一进程内扫描和交互共享频率限制。100 个/批，每分钟一批；单查每分钟 60 次。"""
    def __init__(self, cache, path=None):
        self.cache, self.path = cache, path
        self.lock = threading.RLock()
        self.batch_lock = threading.Lock()
        self.single_lock = threading.Lock()
        self.next_batch = self.next_single = 0

    def fresh(self, name, ttl):
        e = self.cache.get(name) or {}
        if not isinstance(e, dict) or not positive(e.get("t")) or not isinstance(e.get("data"), dict):
            return False
        limit = ttl if e.get("data") else min(ttl, 90)
        return 0 <= time.time() - e.get("t", 0) < limit

    def update(self, names, key, ttl, progress=None, stop=None, retries=0, interactive=False):
        names = list(dict.fromkeys(n for n in names if n and not self.fresh(n, ttl)))
        if not names:
            return
        stop = stop or threading.Event()
        single = interactive and (time.monotonic() < self.next_batch or self.batch_lock.locked())
        step = 1 if single else 100
        lock = self.single_lock if single else self.batch_lock
        for i in range(0, len(names), step):
            with lock:
                chunk = [n for n in names[i:i+step] if not self.fresh(n, ttl)]
                if not chunk:
                    continue
                for attempt in range(retries+1):
                    due = self.next_single if single else self.next_batch
                    delay = max(0, due - time.monotonic())
                    if progress:
                        progress(i, len(names), math.ceil(delay), attempt)
                    if stop.wait(delay):
                        raise InterruptedError("扫描已取消")
                    if single:
                        self.next_single = time.monotonic() + 1.05
                    else:
                        self.next_batch = time.monotonic() + 61
                    try:
                        got = request_prices(chunk, key, single)
                        break
                    except (OSError, ValueError):
                        if attempt == retries:
                            raise
                with self.lock:
                    now = time.time()
                    for n in chunk:
                        # 无此商品时仅记录短负缓存，不抹去仍可供历史回放的旧报价。
                        if not got.get(n) and isinstance(self.cache.get(n), dict) and self.cache[n].get("data"):
                            continue
                        self.cache[n] = {"t": now, "data": got.get(n, {})}
                    if self.path:
                        atomic_save(self.path, self.cache)
            if progress:
                progress(min(i+step, len(names)), len(names), 0, 0)

    def snapshot(self, names=None, ttl=21600, offline=False):
        with self.lock:
            chosen = {n: self.cache[n] for n in (names if names is not None else self.cache)
                      if isinstance(self.cache.get(n), dict) and isinstance(self.cache[n].get("data"), dict)
                      and self.cache[n]["data"] and positive(self.cache[n].get("t"))}
        now = time.time()
        reference = max((e["t"] for e in chosen.values() if e["t"] <= now+60), default=now) if offline else now
        return {n: e for n, e in chosen.items() if -60 <= reference - e["t"] <= ttl}
