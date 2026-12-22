#!/usr/bin/env python3
"""Find Home Depot penny leads and clearance deals at the stores near you.

1. Pulls recent $0.01 reports from PennyCentral's public penny list, plus any
   SKUs you add by hand in skus_extra.tsv. If PennyCentral won't answer, it
   re-checks the reports on the previous board instead (--prev-board).
2. Finds the Home Depot stores around each area in config.json.
3. Downloads each store's own in-store clearance list from homedepot.com, so
   it follows items nobody has reported yet. An item that was in clearance with
   stock on the previous board and shows "unavailable" at that store now is a
   penny lead of our own: Home Depot's system zeroes an item out when it goes
   to a penny, while it's often still on the shelf. This needs --prev-board.
4. Asks homedepot.com, for every item at every store, for the store's status
   (CLEARANCE, INACTIVE, DELETED or ACTIVE), its in-store quantity and any
   store clearance price.
5. Writes a ranked CSV of leads and, with --board, the Penny Hunt Board page.

A $0.01 price never shows online, so every lead still has to be scanned in
the store. Keep runs occasional (a few times a week at most): the script makes
one request per item per store.

Usage:
    python3 penny_scan.py                      # CSV only
    python3 penny_scan.py --board board.html   # CSV + board page
    python3 penny_scan.py --board new.html --prev-board old.html   # + what went unavailable since old.html
"""
import argparse
import csv
from http.client import HTTPException
import json
import re
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/129.0 Safari/537.36")
PENNY_LIST = "https://www.pennycentral.com/api/penny-list?perPage=100&page={page}"
GRAPHQL = "https://www.homedepot.com/federation-gateway/graphql?opname=productClientOnlyProduct"
SEARCH = "https://www.homedepot.com/federation-gateway/graphql?opname=searchModel"
HD_HEADERS = {"content-type": "application/json", "x-experience-name": "general-merchandise",
              "x-hd-dc": "origin", "x-debug": "false", "Origin": "https://www.homedepot.com",
              "Referer": "https://www.homedepot.com/"}
CLEARANCE_NAV = "5yc1vZbwo6v"  # the "In-Store Clearance" filter on homedepot.com, across all departments
CLEARANCE_QUERY = """query searchModel($navParam: String, $storeId: String, $startIndex: Int, $pageSize: Int,
                                       $channel: Channel, $storefilter: StoreFilter) {
  searchModel(navParam: $navParam, storeId: $storeId, channel: $channel, storefilter: $storefilter) {
    searchReport { totalProducts }
    products(startIndex: $startIndex, pageSize: $pageSize) {
      itemId identifiers { productLabel brandName storeSkuNumber }
      pricing(storeId: $storeId) { value clearance { value } }
    }
  }
}"""
DROP_DAYS = 14  # keep showing an item that dropped off a clearance list for this long
QUERY = """query productClientOnlyProduct($itemId: String!, $storeId: String, $zipCode: String) {
  product(itemId: $itemId) {
    itemId
    identifiers { productLabel brandName storeSkuNumber canonicalUrl modelNumber upc }
    media { images { url } }
    pricing(storeId: $storeId) { value clearance { value } }
    fulfillment(storeId: $storeId, zipCode: $zipCode) {
      anchorStoreStatusType
      fulfillmentOptions { services { type locations { isAnchor inventory { quantity } } } }
    }
  }
}"""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def http(url, data=None, headers=None, follow=True):
    h = {"User-Agent": UA, "Accept": "application/json, text/html"}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h)
    opener = urllib.request.build_opener() if follow else urllib.request.build_opener(NoRedirect)
    for attempt in range(3):
        try:
            with opener.open(req, timeout=30) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308):
                return e.code, e.headers, b""
            if attempt == 2 or (400 <= e.code < 500 and e.code != 429):  # a refusal won't change on retry
                raise
        except (urllib.error.URLError, HTTPException, ConnectionError, TimeoutError):
            if attempt == 2:
                raise
        time.sleep(3 * (attempt + 1))


def fetch_penny_reports(max_age_days):
    """Recent $0.01 reports from PennyCentral, newest first."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)
    items, page = [], 1
    while True:
        _, _, body = http(PENNY_LIST.format(page=page))
        data = json.loads(body)
        for it in data["items"]:
            seen = datetime.fromisoformat(it["lastSeenAt"].replace("Z", "+00:00"))
            if seen < cutoff:
                continue
            locs = it.get("locations") or {}
            items.append(dict(
                sku=it["sku"],
                item_id=it.get("internetNumber") or None,
                name=" ".join(x for x in (it.get("brand"), it["name"]) if x),
                retail=it.get("retailPrice"),
                seen=seen.date().isoformat(),
                states=" ".join(f"{k}{v}" for k, v in sorted(locs.items(), key=lambda kv: -kv[1])),
                il_cities=", ".join(sorted((it.get("cityLocations") or {}).get("IL", {}))),
            ))
        if page >= data.get("pageCount", 1):
            return items
        page += 1


def read_board(path):
    """The data inside a board page."""
    text = Path(path).read_text(encoding="utf-8")
    m = re.search(r'<script id="hunt-data" type="application/json">(.*?)</script>', text, re.S)
    if not m:
        sys.exit(f"penny_scan: no board data found in {path}")
    return json.loads(m.group(1))


def board_item(it):
    """A board entry back in this script's item form. The item id comes from the product link."""
    iid = re.search(r"/(\d{9})$", it.get("url") or "")
    return dict(sku=it["s"], item_id=iid.group(1) if iid else None, name=it["n"], retail=it.get("p"),
                seen=it.get("seen") or None, states=it.get("st", ""), il_cities=it.get("il", ""),
                src=it.get("src"))


def board_reports(board):
    """The penny reports a previous board was built from, and the date they're as of.

    Used when PennyCentral won't answer, so the scan can keep re-checking the items it
    already knows about. Items that came only from a store clearance list aren't reports.
    """
    items = [board_item(it) for it in board["items"] if it.get("src") != "hd"]
    return items, board.get("reportsAsOf") or board["checked"]


def fetch_store_clearance(store, page_size=24):
    """Everything homedepot.com lists as in-store clearance at this store. The list shifts a little
    from one request to the next, so treat it as a way to find items, not as a stock count.
    Returns ({sku: item}, whether every page came back)."""
    found, start, total, got = {}, 0, None, 0
    while total is None or start < total:
        v = dict(navParam=CLEARANCE_NAV, storeId=store["id"], startIndex=start, pageSize=page_size,
                 channel="DESKTOP", storefilter="IN_STORE")
        _, _, raw = http(SEARCH, data=json.dumps({"operationName": "searchModel", "variables": v,
                                                  "query": CLEARANCE_QUERY}).encode(), headers=HD_HEADERS)
        m = json.loads(raw)["data"]["searchModel"] or {}
        total = (m.get("searchReport") or {}).get("totalProducts") or 0
        products = m.get("products") or []
        if not products:
            break
        got += len(products)
        for p in products:
            ids, pricing = p.get("identifiers") or {}, p.get("pricing") or {}
            if ids.get("storeSkuNumber"):
                found[ids["storeSkuNumber"]] = dict(
                    sku=ids["storeSkuNumber"], item_id=p.get("itemId"), price=pricing.get("value"),
                    clearance=(pricing.get("clearance") or {}).get("value"),
                    name=" ".join(x for x in (ids.get("brandName"), ids.get("productLabel")) if x))
        start += page_size
        time.sleep(0.5)
    # The list repeats a few items, so count what came back rather than the unique SKUs.
    return found, bool(total) and got >= total - 2


def load_extra(path):
    """Hand-added SKUs: tab-separated sku, name, date seen (YYYY-MM-DD), states."""
    rows = []
    if not path.exists():
        return rows
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        p = (line.split("\t") + ["", "", "", ""])[:4]
        rows.append(dict(sku=p[0].replace("-", "").strip(), item_id=None, name=p[1], retail=None,
                         seen=p[2] or None, states=p[3], il_cities=""))
    return rows


def resolve_item_id(sku):
    """Store SKU -> online item id, or None if the SKU has no product page."""
    status, headers, _ = http(f"https://www.homedepot.com/s/{sku}", follow=False)
    m = re.search(r"/p/[^ ]*/(\d{9})", headers.get("Location", "") if status in (301, 302) else "")
    return m.group(1) if m else None


def find_stores(area):
    url = (f"https://www.homedepot.com/StoreSearchServices/v2/storesearch"
           f"?address={area['zip']}&radius={area['radius']}&pagesize=30")
    _, _, body = http(url)
    out = []
    for s in json.loads(body)["stores"]:
        a, hours = s["address"], s.get("storeHours", {}).get("monday", {})
        out.append(dict(id=s["storeId"], name=s["name"].replace("Mccormick", "McCormick"), zip=area["zip"],
                        address=f'{a["street"]}, {a["city"]} {a["postalCode"]}', phone=s.get("phone", ""),
                        miles=round(s["distance"], 1),
                        hours=f'{hours.get("open", "")}–{hours.get("close", "")}'))
    return out


def check(item_id, store):
    body = json.dumps({"operationName": "productClientOnlyProduct",
                       "variables": {"itemId": item_id, "storeId": store["id"], "zipCode": store["zip"]},
                       "query": QUERY}).encode()
    _, _, raw = http(GRAPHQL, data=body, headers=HD_HEADERS)
    p = json.loads(raw)["data"]["product"]
    if not p:
        return None
    f = p.get("fulfillment") or {}
    qty = None
    for opt in f.get("fulfillmentOptions") or []:
        for svc in opt.get("services") or []:
            if svc["type"] == "bopis":
                for loc in svc["locations"]:
                    if loc.get("isAnchor"):
                        qty = loc["inventory"]["quantity"]
    pricing = p.get("pricing") or {}
    ids = p.get("identifiers") or {}
    images = (p.get("media") or {}).get("images") or []
    img = images[0]["url"].replace("<SIZE>", "600") if images and images[0].get("url") else None
    return dict(status=f.get("anchorStoreStatusType") or "UNKNOWN", qty=qty, price=pricing.get("value"),
                clearance=(pricing.get("clearance") or {}).get("value"), label=ids.get("productLabel"),
                product=dict(url=ids.get("canonicalUrl"), model=ids.get("modelNumber"), upc=ids.get("upc"),
                             brand=ids.get("brandName"), img=img))


def score(row, today):
    """Rough lead ranking: deep local markdown > clearance status > inactive with stock."""
    s = 0.0
    if row["clearance"] and row["price"]:
        s += 4 + 4 * (1 - row["clearance"] / row["price"])
    elif row["status"] == "CLEARANCE":
        s += 3
    elif row["status"] == "INACTIVE" and (row["qty"] or 0) > 0:
        s += 3
    if row.get("dropped"):
        s += 4  # went unavailable while in clearance: the penny pattern
    price = row["price"] or 0
    s += 3 if price >= 150 else 2 if price >= 50 else 1
    if row["il_cities"]:
        s += 2
    if row["seen"] and (today - datetime.fromisoformat(row["seen"]).date()).days <= 2:
        s += 1.5
    return round(s, 2)


def build_board(template, out, areas, stores, items, results, checked, reports_as_of=None, drops=None):
    code = {"CLEARANCE": "C", "ACTIVE": "A", "INACTIVE": "i", "DELETED": "d"}
    data = dict(
        checked=f"{checked:%b} {checked.day}, {checked.year}", checkedISO=checked.isoformat(),
        areas=[dict(zip=a["zip"], label=a["label"]) for a in areas],
        stores=[dict(id=s["id"], n=s["name"], r=s["zip"], a=s["address"], ph=s["phone"], mi=s["miles"], h=s["hours"])
                for s in stores],
        items=[])
    if reports_as_of:  # PennyCentral didn't answer: these are older reports, re-checked today
        data["reportsAsOf"] = reports_as_of
    by_sku = {}
    for (sku, sid), r in results.items():
        by_sku.setdefault(sku, []).append((sid, r))
    for it in items:
        mine = by_sku.get(it["sku"], [])
        per = {sid: [code.get(r["status"], "?"), -1 if r["qty"] is None else r["qty"], r["clearance"]] for sid, r in mine}
        price = next((r["price"] for _, r in mine if r["price"]), it["retail"])
        e = dict(s=it["sku"], n=it["name"], p=price, seen=it["seen"] or "", st=it["states"], il=it["il_cities"])
        if it.get("src"):
            e["src"] = it["src"]
        if per:
            e["per"] = per
        if (drops or {}).get(it["sku"]):
            e["drop"] = drops[it["sku"]]
        product = next((r["product"] for _, r in mine), None)
        if product:
            e.update({k: v for k, v in product.items() if v})
        data["items"].append(e)
    payload = json.dumps(data, separators=(",", ":")).replace("</", "<\\/")
    html = Path(template).read_text(encoding="utf-8").replace("__DATA__", payload)
    Path(out).write_text(html, encoding="utf-8")


def drop_candidates(prev, stores, today):
    """From the previous board: drops already found in the last DROP_DAYS days, and every item that
    was in clearance (or inactive) with stock at a store then, to see which went unavailable since.
    Each is {sku: {store id: [date, qty before, clearance price before]}}."""
    if not prev:
        return {}, {}
    carried, candidates = {}, {}
    for it in prev["items"]:
        for sid, d in (it.get("drop") or {}).items():
            if sid in stores and (today - date.fromisoformat(d[0])).days <= DROP_DAYS:
                carried.setdefault(it["s"], {})[sid] = d
        for sid, (code, qty, clearance) in (it.get("per") or {}).items():
            if sid in stores and code in ("C", "i") and qty > 0 and sid not in carried.get(it["s"], {}):
                candidates.setdefault(it["s"], {})[sid] = [today.isoformat(), qty, clearance]
    return carried, candidates


def looks_pennied(r, qty_before, clearance_before):
    """True when today's store check matches what Home Depot does when an item goes to a penny: the
    item drops out of the store's sellable stock and, if it had a clearance price, that price comes down.

    Going unavailable alone isn't enough. That also happens when stock sells out or the count is off:
    on Dec 22 the Rumson faucet (SKU 1005213037) showed unavailable at Normal but kept its $39.50
    clearance price, and the one found on the shelf didn't ring up at $0.01. At Normal that day every
    in-stock clearance item had a clearance price, and 73 of the 79 unavailable items reported at a
    penny elsewhere had none. A count of 0 usually just means sold out, unless the price came down
    too or there were plenty before."""
    if r["status"] == "DELETED":
        return True
    if r["status"] not in ("CLEARANCE", "INACTIVE"):
        return False
    if clearance_before and r["clearance"]:
        return False  # still sells at a clearance price: sold out or miscounted, not a penny
    if r["qty"] is None:
        return True
    return r["qty"] == 0 and (bool(clearance_before) or qty_before >= 3)


def confirm_drops(carried, candidates, results):
    """Today's drops: candidates that look pennied now, plus earlier drops that still do."""
    drops = {}
    for group in (carried, candidates):
        for sku, per in group.items():
            for sid, d in per.items():
                r = results.get((sku, sid))
                if (r is None and group is carried) or (r is not None and looks_pennied(r, d[1], d[2])):
                    drops.setdefault(sku, {})[sid] = d
    return drops


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(HERE / "config.json"))
    ap.add_argument("--out", default="penny_leads.csv", help="CSV of leads (default penny_leads.csv)")
    ap.add_argument("--board", help="also write the Penny Hunt Board page to this path")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--prev-board", "--fallback-board", dest="prev_board",
                    help="the previous board page: finds clearance items that went unavailable since "
                         "then, and if PennyCentral won't answer, re-checks its penny reports")
    args = ap.parse_args()

    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    areas = [a for a in cfg["areas"] if not a.get("paused")]
    today = datetime.now().date()
    prev = read_board(args.prev_board) if args.prev_board and Path(args.prev_board).exists() else None

    reports_as_of = None
    try:
        items = fetch_penny_reports(cfg.get("max_age_days", 45))
    except (urllib.error.URLError, HTTPException, ConnectionError, TimeoutError, ValueError) as e:
        if not prev:
            raise
        # No age cutoff here: with no new reports coming in, dropping old ones would empty the list.
        items, reports_as_of = board_reports(prev)
        print(f"PennyCentral didn't answer ({e}). No new penny reports today: re-checking the "
              f"{len(items)} items from the last board (reports as of {reports_as_of}).", file=sys.stderr)
    have = {it["sku"] for it in items}
    items += [x for x in load_extra(HERE / cfg.get("extra_skus", "skus_extra.tsv")) if x["sku"] not in have]
    n_reports = len(items)

    stores = {}
    for area in areas:
        for s in find_stores(area):
            stores.setdefault(s["id"], s)

    # Each store's own clearance list, so we follow items nobody has reported yet.
    have = {it["sku"] for it in items}
    for st in stores.values():
        try:
            found, whole = fetch_store_clearance(st)
        except Exception as e:
            print(f"{st['name']}: couldn't get the clearance list ({e})", file=sys.stderr)
            continue
        print(f"{st['name']}: {len(found)} items on the clearance list" + ("" if whole else " (partial)"),
              file=sys.stderr)
        for sku, x in found.items():
            if sku not in have:
                items.append(dict(sku=sku, item_id=x["item_id"], name=x["name"], retail=x["price"], seen=None,
                                  states="", il_cities="", src="hd"))
                have.add(sku)
    # Items that had stock in clearance last run get checked again even if they left the list.
    carried, candidates = drop_candidates(prev, stores, today)
    prev_items = {it["s"]: it for it in prev["items"]} if prev else {}
    for sku in list(carried) + list(candidates):
        if sku not in have and sku in prev_items:
            items.append(board_item(prev_items[sku]))
            have.add(sku)

    with ThreadPoolExecutor(args.workers) as ex:
        missing = [it for it in items if not it["item_id"]]
        for it, iid in zip(missing, ex.map(lambda it: resolve_item_id(it["sku"]), missing)):
            it["item_id"] = iid
    print(f"{n_reports} penny reports, {len(items) - n_reports} more from clearance lists, {len(stores)} stores",
          file=sys.stderr)

    jobs = [(it, st) for it in items if it["item_id"] for st in stores.values()]

    def run(job):
        it, st = job
        try:
            return (it["sku"], st["id"]), check(it["item_id"], st)
        except Exception as e:  # keep going; one bad response shouldn't sink the run
            print(f"skip {it['sku']} @ {st['name']}: {e}", file=sys.stderr)
            return (it["sku"], st["id"]), None

    with ThreadPoolExecutor(args.workers) as ex:
        results = {k: r for k, r in ex.map(run, jobs) if r}
    print(f"{len(results)} item/store checks", file=sys.stderr)
    drops = confirm_drops(carried, candidates, results)
    new_drops = sum(1 for d in drops.values() for x in d.values() if x[0] == today.isoformat())
    print(f"{new_drops} items went unavailable in clearance since the last run, {len(drops)} in the last "
          f"{DROP_DAYS} days" if candidates or carried else
          "No earlier stock counts to compare with: went-unavailable leads start with the next run", file=sys.stderr)

    by_sku = {it["sku"]: it for it in items}
    rows = []
    for (sku, sid), r in results.items():
        if r["status"] == "ACTIVE":
            continue
        it, st = by_sku[sku], stores[sid]
        row = dict(store=st["name"], store_id=sid, miles=st["miles"], sku=sku, name=it["name"],
                   seen=it["seen"], states=it["states"], il_cities=it["il_cities"], **r)
        row["pct_off"] = round(100 * (1 - r["clearance"] / r["price"])) if r["clearance"] and r["price"] else ""
        row["dropped"] = (drops.get(sku) or {}).get(sid, [""])[0]
        row["score"] = score(row, today)
        rows.append(row)
    rows.sort(key=lambda r: (r["miles"], r["store"], -r["score"]))

    fields = ["store", "store_id", "miles", "score", "sku", "name", "status", "qty", "price",
              "clearance", "pct_off", "dropped", "seen", "il_cities", "states"]
    with open(args.out, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    print(f"wrote {len(rows)} leads to {args.out}", file=sys.stderr)

    if args.board:
        build_board(HERE / "board_template.html", args.board, areas, list(stores.values()),
                    items, results, today, reports_as_of, drops)
        print(f"wrote board to {args.board}", file=sys.stderr)


if __name__ == "__main__":
    main()
