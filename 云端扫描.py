"""每日 SteamDT 取价 → 统一十件合同引擎 → 同批双榜。仅依赖标准库。"""
import json
import os
from pathlib import Path
import sys
import time

BASE = Path(__file__).resolve().parent
APP = BASE.parent / "捡钱v2.0"
if not (BASE / "tradeup.py").is_file() and APP.is_dir():
    sys.path.insert(0, str(APP))
DATA = (BASE if (BASE / "数据").is_dir() else APP) / "数据"

import market
import rankings
from tradeup import Catalog, build_pools


def catalog():
    def load(name):
        return json.loads((DATA / name).read_text(encoding="utf-8-sig"))
    return Catalog(load("skins_collections_containers.json")["collections"],
                   load("规则库_v03.json")["skins"])


def compute_boards(cat, snapshot, settings):
    return rankings.scan(cat, snapshot, settings, "all")


def publish(cat, snapshot, settings, dest, requested):
    # 不让限流、无授权、空取价误报为成功，更不能污染上一批完整榜单。
    usable = sum(market.quote(e["data"], settings["platform_order"], reference=e["t"])[0] is not None
                 for n, e in snapshot.items() if not n.startswith("Souvenir "))
    if not requested or usable < .65 * requested:
        raise ValueError(f"普通在售报价覆盖不足 65% ({usable}/{requested})，保留上一批双榜")
    board, mains = compute_boards(cat, snapshot, settings)
    for obj in (board, mains):
        obj["stats"].update(regular_requested=requested, regular_usable=usable)
        print(obj["kind"], {k: len(v) for k, v in obj["modes"].items()}, flush=True)
        if not any(obj["modes"].values()):
            raise ValueError("未得到有效双榜，保留上一批")
    # Actions 只在程序成功退出后将两文件作为一次 git 提交发布。
    market.atomic_save(dest / "净EV榜.json", board)
    market.atomic_save(dest / "主料榜.json", mains)
    print(board["algorithm_version"], board["date"], board["batch_id"], board["stats"], flush=True)


def main():
    key = os.environ.get("STEAMDT_API_KEY", "").strip()
    if not key:
        raise SystemExit("未设置 STEAMDT_API_KEY")
    cat = catalog()
    settings = market.pricing({})
    names = rankings.watchlist(cat, "all", settings)
    print(f"共 {len(names)} 个市场名，{(len(names)+99)//100} 批 · {rankings.VERSION}", flush=True)
    feed = market.Feed({})

    def progress(done, total, delay, retry):
        print(f"取价 {done}/{total} · 等待 {delay} 秒 · 重试 {retry}", flush=True)

    started = time.monotonic()
    feed.update(names, key, 6*3600, progress=progress, retries=2)
    snapshot = feed.snapshot()
    publish(cat, snapshot, settings, BASE, sum(not n.startswith("Souvenir ") for n in names))
    print(f"耗时 {int(time.monotonic()-started)} 秒", flush=True)


if __name__ == "__main__":
    main()
