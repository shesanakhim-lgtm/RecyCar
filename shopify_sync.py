# Shopify -> parts database: full, changed-only (--changed) and sample runs

import argparse
import csv
import http.client
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
API_VERSION = os.environ.get("SHOPIFY_API_VERSION", "2025-10")

LINK_PREFIX = "https://carsandpartshub.com/products/"

QUERY = """
query Products($cursor: String, $count: Int!, $filter: String) {
  products(first: $count, after: $cursor, query: $filter) {
    pageInfo { hasNextPage endCursor }
    nodes {
      id
      handle
      title
      status
      vendor
      productType
      tags
      createdAt
      totalInventory
      variants(first: 3) { nodes { sku price } }
      category:    metafield(namespace: "recycar", key: "category")    { value }
      subcategory: metafield(namespace: "recycar", key: "subcategory") { value }
      part:        metafield(namespace: "recycar", key: "part")        { value }
      part_code:   metafield(namespace: "recycar", key: "part_code")   { value }
      chassis:     metafield(namespace: "recycar", key: "chassis")     { value }
      r_make:      metafield(namespace: "recycar", key: "make")        { value }
      r_model:     metafield(namespace: "recycar", key: "model")       { value }
      year_from:   metafield(namespace: "recycar", key: "year_from")   { value }
      year_to:     metafield(namespace: "recycar", key: "year_to")     { value }
      donors:      metafield(namespace: "recycar", key: "fits_donors") { value }
      specs:       metafield(namespace: "ymm", key: "specs")           { value }
      fitment:     metafield(namespace: "ymm", key: "fitment")         { value }
    }
  }
}
"""

HANDLES_QUERY = """
query Handles($cursor: String, $filter: String) {
  products(first: 250, after: $cursor, query: $filter) {
    pageInfo { hasNextPage endCursor }
    nodes { handle }
  }
}
"""

PARTS_FILTER = "-tag:type_VEHICLE"
PAGE_SIZE = 50
SOURCE_EBAY = "eBay compatibility list"
SOURCE_TITLE = "Dismantly data + part title"
PART_FIELDS = ["Part", "SKU", "Make", "Where the fitment comes from", "Status", "Price", "Link",
               "Category", "Subcategory", "Part name", "Part code", "Chassis",
               "Donor stock ids", "Shopify id", "Listed at", "Part numbers", "Stock"]
SALE_FIELDS = ["line_item_id", "order_id", "order_name", "sold_at", "updated_at", "cancelled_at",
               "financial_status", "fulfillment_status", "handle", "shopify_product_id", "title",
               "sku", "quantity", "returned_quantity", "unit_price", "currency"]

ORDERS_QUERY = """
query Orders($cursor: String, $filter: String) {
  orders(first: 10, after: $cursor, query: $filter, sortKey: UPDATED_AT) {
    pageInfo { hasNextPage endCursor }
    nodes {
      id
      name
      createdAt
      updatedAt
      cancelledAt
      displayFinancialStatus
      displayFulfillmentStatus
      lineItems(first: 20) {
        nodes {
          id
          title
          sku
          quantity
          currentQuantity
          discountedUnitPriceSet { shopMoney { amount currencyCode } }
          product { id handle }
        }
      }
    }
  }
}
"""
FIT_FIELDS = ["Make", "Model", "Year from", "Year to", "Link"]


SAMPLE_QUERY = """
query Sample($count: Int!, $filter: String) {
  products(first: $count, query: $filter) {
    nodes {
      id
      handle
      title
      status
      vendor
      productType
      tags
      createdAt
      updatedAt
      onlineStoreUrl
      totalInventory
      descriptionHtml
      options { name values }
      metafields(first: 30) { nodes { namespace key type value } }
      variants(first: 10) {
        nodes {
          sku
          price
          compareAtPrice
          barcode
          inventoryQuantity
          selectedOptions { name value }
        }
      }
    }
  }
}
"""


COUNT_QUERY = """
query Counts {
  everything: productsCount(limit: null) { count }
  vehicles: productsCount(query: "tag:type_VEHICLE", limit: null) { count }
}
"""

VEHICLE_TAG = "type_VEHICLE"


def is_vehicle(product):
    return VEHICLE_TAG in (product.get("tags") or [])


def load_env(path=HERE / ".env"):
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            name, value = line.split("=", 1)
            os.environ.setdefault(name.strip(), value.strip().strip('"').strip("'"))


# Error shown to the user in plain words
class SyncError(Exception):
    pass


# Dropped or slow connection; worth trying again
class NetworkHiccup(Exception):
    pass


def shop_host():
    shop = os.environ.get("SHOPIFY_STORE", "").strip()
    shop = shop.replace("https://", "").replace("http://", "").strip("/")
    if not shop:
        raise SyncError("SHOPIFY_STORE is missing in .env (example: my-store.myshopify.com)")
    if "." not in shop:
        shop += ".myshopify.com"
    return shop


# POST (or GET) and return (status, parsed JSON or text)
def http_json(url, data=None, headers=None, timeout=60):
    request = urllib.request.Request(url, data=data, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body, status = response.read().decode("utf-8"), response.status
    except urllib.error.HTTPError as err:
        body, status = err.read().decode("utf-8", "replace"), err.code
    except (urllib.error.URLError, http.client.HTTPException, OSError) as err:
        raise NetworkHiccup(str(getattr(err, "reason", None) or err)) from None
    try:
        return status, json.loads(body)
    except ValueError:
        return status, body


def get_token(host):
    token = os.environ.get("SHOPIFY_ACCESS_TOKEN", "").strip()
    if token:
        return token
    client_id = os.environ.get("SHOPIFY_CLIENT_ID", "").strip()
    client_secret = os.environ.get("SHOPIFY_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        raise SyncError("Put SHOPIFY_CLIENT_ID and SHOPIFY_CLIENT_SECRET in .env "
                        "(from Dev Dashboard -> your app -> Settings).")
    form = urllib.parse.urlencode({
        "grant_type": "client_credentials",
        "client_id": client_id,
        "client_secret": client_secret,
    }).encode()
    for attempt in range(4):
        try:
            status, body = http_json(
                f"https://{host}/admin/oauth/access_token", data=form,
                headers={"Content-Type": "application/x-www-form-urlencoded"})
            break
        except NetworkHiccup as err:
            if attempt == 3:
                raise SyncError(f"Could not reach Shopify ({err}). Check your internet connection "
                                f"and SHOPIFY_STORE.") from None
            time.sleep(3 + attempt * 3)
    if status == 200 and isinstance(body, dict) and body.get("access_token"):
        scopes = body.get("scope", "")
        if "read_products" not in scopes:
            raise SyncError(f"The app has no read_products scope (Shopify says: '{scopes}'). In the Dev "
                            f"Dashboard add read_products to the app version, release it, and reinstall "
                            f"the app on the store.")
        return body["access_token"]
    text = json.dumps(body) if isinstance(body, dict) else str(body)[:300]
    if "shop_not_permitted" in text:
        raise SyncError("Shopify refused the token request (shop_not_permitted). The app and the store must "
                        "be in the SAME organization in the Dev Dashboard (dev.shopify.com/dashboard).")
    if status in (400, 401, 403):
        raise SyncError(f"Shopify rejected the Client ID / Secret or the app is not installed on the "
                        f"store (HTTP {status}): {text[:200]}")
    if status == 404:
        raise SyncError(f"Store '{host}' was not found. Check SHOPIFY_STORE (use the .myshopify.com address).")
    raise SyncError(f"Unexpected answer from Shopify (HTTP {status}): {text[:200]}")


def graphql(host, token, cursor, query=QUERY, variables=None, whole=False):
    variables = variables if variables is not None else {"cursor": cursor}
    payload = json.dumps({"query": query, "variables": variables}).encode()
    headers = {"Content-Type": "application/json", "X-Shopify-Access-Token": token}
    url = f"https://{host}/admin/api/{API_VERSION}/graphql.json"
    hiccup = None
    for attempt in range(8):
        try:
            status, body = http_json(url, data=payload, headers=headers)
        except NetworkHiccup as err:
            hiccup = err
            time.sleep(3 + attempt * 4)
            continue
        if status == 401 or status == 403:
            raise SyncError("Shopify denied access to products. Check that the app is installed and has "
                            "the read_products scope.")
        if status == 429 or (isinstance(body, dict) and any(
                (e.get("extensions") or {}).get("code") == "THROTTLED" for e in body.get("errors") or [])):
            time.sleep(2 + attempt * 2)
            continue
        if status >= 500:
            time.sleep(2 + attempt * 2)
            continue
        if not isinstance(body, dict) or body.get("errors") or "data" not in body:
            raise SyncError(f"Shopify returned an error: {json.dumps(body)[:300]}")
        return body["data"] if whole else body["data"]["products"]
    if hiccup:
        raise SyncError(f"The connection to Shopify kept dropping ({hiccup}). Nothing was changed - "
                        f"run again.")
    raise SyncError("Shopify kept refusing (too many requests). Wait a minute and run again.")


# A few products with every field we might want, exactly as Shopify sends them
def sample_products(host, token, count=25, vehicles=False, active=False):
    flt = f"tag:{VEHICLE_TAG}" if vehicles else f"-tag:{VEHICLE_TAG}"
    if active:
        flt += " status:active"
    data = graphql(host, token, None, query=SAMPLE_QUERY, variables={"count": count, "filter": flt})
    return [p for p in data["nodes"] if is_vehicle(p) == vehicles]


def print_counts(host, token):
    try:
        data = graphql(host, token, None, query=COUNT_QUERY, variables={}, whole=True)
        total, veh = data["everything"]["count"], data["vehicles"]["count"]
        print(f"\nIn the store: {total:,} products = {veh:,} donor vehicles + {total - veh:,} parts")
    except (SyncError, KeyError, TypeError):
        pass


# Plain-words summary of what the sample contains
def describe_sample(products):
    tags, meta_keys, vendors, types, options = {}, {}, {}, {}, {}
    no_sku = multi_variant = no_tags = 0
    for p in products:
        for t in p.get("tags") or []:
            tags[t] = tags.get(t, 0) + 1
        if not p.get("tags"):
            no_tags += 1
        for m in (p.get("metafields") or {}).get("nodes") or []:
            key = f"{m['namespace']}.{m['key']} ({m['type']})"
            meta_keys[key] = meta_keys.get(key, 0) + 1
        vendors[p.get("vendor") or "-"] = vendors.get(p.get("vendor") or "-", 0) + 1
        types[p.get("productType") or "-"] = types.get(p.get("productType") or "-", 0) + 1
        variants = (p.get("variants") or {}).get("nodes") or []
        if len(variants) > 1:
            multi_variant += 1
        if not any(v.get("sku") for v in variants):
            no_sku += 1
        for o in p.get("options") or []:
            options[o["name"]] = options.get(o["name"], 0) + 1

    def top(d, n=12):
        return ", ".join(f"{k} x{v}" for k, v in sorted(d.items(), key=lambda kv: -kv[1])[:n]) or "(none)"

    print(f"\nProducts in sample: {len(products)}")
    print(f"  without any SKU:          {no_sku}")
    print(f"  with more than 1 variant: {multi_variant}")
    print(f"  without tags:             {no_tags}")
    print(f"  tags seen:        {top(tags)}")
    print(f"  metafields seen:  {top(meta_keys)}")
    print(f"  vendors:          {top(vendors)}")
    print(f"  product types:    {top(types)}")
    print(f"  option names:     {top(options)}")
    ymm = sum(1 for p in products if any(t.startswith("YMM:") for t in p.get("tags") or []))
    print(f"  with YMM fitment tags:    {ymm} of {len(products)}")
    print("\nFirst 5 titles:")
    for p in products[:5]:
        print(f"  - {p['title']}   [{p.get('status')}]  tags: {', '.join(p.get('tags') or []) or '-'}")


# All parts, or only the ones changed since the given time (ISO text)
def fetch_products(host, token, since=None):
    products, cursor, page, size = [], None, 0, PAGE_SIZE
    flt = PARTS_FILTER + (f" updated_at:>'{since}'" if since else "")
    while True:
        try:
            data = graphql(host, token, cursor,
                           variables={"cursor": cursor, "count": size, "filter": flt})
        except SyncError as err:
            if "MAX_COST_EXCEEDED" in str(err) and size > 5:
                size //= 2
                continue
            raise
        page += 1
        products.extend(data["nodes"])
        if page % 10 == 0 or not data["pageInfo"]["hasNextPage"]:
            print(f"  {len(products):,} products downloaded", flush=True)
        if not data["pageInfo"]["hasNextPage"]:
            return products
        cursor = data["pageInfo"]["endCursor"]
        time.sleep(0.3)


# Value of one metafield from QUERY, or None
# Handles of every part now in the shop (quick list, to spot sold / deleted parts)
def fetch_live_handles(host, token):
    handles, cursor = [], None
    while True:
        data = graphql(host, token, cursor, query=HANDLES_QUERY,
                       variables={"cursor": cursor, "filter": PARTS_FILTER})
        handles.extend(p["handle"] for p in data["nodes"] if p.get("handle"))
        if not data["pageInfo"]["hasNextPage"]:
            return handles
        cursor = data["pageInfo"]["endCursor"]
        time.sleep(0.2)


def meta(product, name):
    field = product.get(name)
    value = (field or {}).get("value") if isinstance(field, dict) else None
    return value.strip() if isinstance(value, str) and value.strip() else None


# '2014, 2017-2018' -> {2014, 2017, 2018}
def years_in(text):
    years = set()
    for piece in re.split(r"[,;]", str(text or "")):
        found = [int(y) for y in re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", piece)]
        if len(found) == 1:
            years.add(found[0])
        elif len(found) >= 2 and found[0] <= found[1] <= found[0] + 60:
            years.update(range(found[0], found[1] + 1))
    return years


# {2014, 2015, 2017} -> [(2014, 2015), (2017, 2017)]
def year_ranges(years):
    ranges = []
    for year in sorted(years):
        if ranges and year == ranges[-1][1] + 1:
            ranges[-1][1] = year
        else:
            ranges.append([year, year])
    return [tuple(r) for r in ranges]


# Fitment per part: eBay list, then YMM tags, then title fields
def product_fitment(product):
    cars = {}
    raw = meta(product, "fitment")
    if raw:
        try:
            for row in json.loads(raw).get("rows") or []:
                make, model = str(row[1]).strip(), str(row[2]).strip()
                if make and model:
                    cars.setdefault((make, model), set()).update(years_in(row[0]))
        except (ValueError, TypeError, IndexError, AttributeError):
            cars = {}
        cars = {car: years for car, years in cars.items() if years}
        if cars:
            return cars, SOURCE_EBAY

    tags = product.get("tags") or []
    for tag in tags:
        if tag.startswith("YMM:"):
            bits = tag.split(":", 3)
            if len(bits) == 4 and bits[1].isdigit() and bits[2].strip() and bits[3].strip():
                cars.setdefault((bits[2].strip(), bits[3].strip()), set()).add(int(bits[1]))
    if cars:
        return cars, (SOURCE_TITLE if "ymm_from_dismantly" in tags else SOURCE_EBAY)

    make = meta(product, "r_make") or (product.get("vendor") or "").strip()
    model = meta(product, "r_model")
    years = years_in(f"{meta(product, 'year_from') or ''}-{meta(product, 'year_to') or ''}")
    if make and model and years and len(model.split()) <= 3:
        return {(make, model): years}, SOURCE_TITLE
    return {}, "-"


# Manufacturer part numbers from the eBay item specifics (ymm.specs metafield)
def spec_part_numbers(product):
    raw = meta(product, "specs")
    if not raw:
        return []
    try:
        specs = [(str(r[0]).strip().lower(), str(r[1])) for r in json.loads(raw).get("rows") or []]
    except (ValueError, TypeError, IndexError, AttributeError):
        return []
    found = []
    for name, value in specs:
        if name not in ("manufacturer part number", "mpn"):
            continue
        for token in re.split(r"[\s,;/|]+", value):
            pieces = token.strip(".").split(".")
            if not (len(pieces) > 1 and all(len(re.sub(r"[^A-Za-z0-9]", "", x)) >= 8 for x in pieces)):
                pieces = [token]
            for piece in pieces:
                compact = re.sub(r"[^A-Za-z0-9]", "", piece).upper()
                if 5 <= len(compact) <= 20 and sum(c.isdigit() for c in compact) >= 4 \
                        and compact not in found:
                    found.append(compact)
    return [n for n in found if not any(o != n and o.startswith(n) for o in found)]


# Shopify products -> (part rows, fitment rows, numbers for the summary)
def to_rows(products):
    part_rows, fit_rows = [], []
    stats = {"no_price": 0, "no_sku": 0, "no_fitment": 0, "ebay": 0, "title": 0, "no_category": 0}
    for p in products:
        variants = (p.get("variants") or {}).get("nodes") or []
        prices = []
        for v in variants:
            try:
                prices.append(float(v["price"]))
            except (TypeError, ValueError, KeyError):
                pass
        sku = next((v.get("sku") for v in variants if v.get("sku")), "") or ""
        link = LINK_PREFIX + p["handle"]
        cars, source = product_fitment(p)

        category, subcategory = meta(p, "category"), meta(p, "subcategory")
        if not category and " > " in (p.get("productType") or ""):
            category, subcategory = [x.strip() for x in p["productType"].split(" > ", 1)]

        stats["no_price"] += not prices or min(prices) <= 0
        stats["no_sku"] += not sku
        stats["no_category"] += not category
        stats["no_fitment" if not cars else "ebay" if source == SOURCE_EBAY else "title"] += 1

        part_rows.append({
            "Part": p["title"],
            "SKU": sku,
            "Make": (p.get("vendor") or "").strip(),
            "Where the fitment comes from": source,
            "Status": (p.get("status") or "DRAFT").capitalize(),
            "Price": f"{min(prices):.2f}" if prices else "",
            "Link": link,
            "Category": category or "",
            "Subcategory": subcategory or "",
            "Part name": meta(p, "part") or "",
            "Part code": meta(p, "part_code") or "",
            "Chassis": meta(p, "chassis") or "",
            "Donor stock ids": meta(p, "donors") or "",
            "Shopify id": str(p.get("id") or "").rsplit("/", 1)[-1],
            "Listed at": p.get("createdAt") or "",
            "Part numbers": " ".join(spec_part_numbers(p)),
            "Stock": "" if p.get("totalInventory") is None else int(p["totalInventory"]),
        })
        for (make, model), years in sorted(cars.items()):
            for first, last in year_ranges(years):
                fit_rows.append({"Make": make, "Model": model, "Year from": first,
                                 "Year to": last, "Link": link})
    return part_rows, fit_rows, stats


# 'gid://shopify/LineItem/123?x=1' -> '123'
def gid_number(gid):
    tail = str(gid or "").rsplit("/", 1)[-1].split("?", 1)[0]
    return tail if tail.isdigit() else ""


# Sold order lines; None when the app has no read_orders scope
def fetch_sales(host, token, since=None):
    rows, cursor = [], None
    flt = f"updated_at:>'{since}'" if since else None
    try:
        while True:
            data = graphql(host, token, cursor, query=ORDERS_QUERY,
                           variables={"cursor": cursor, "filter": flt}, whole=True)["orders"]
            for order in data["nodes"]:
                for item in (order.get("lineItems") or {}).get("nodes") or []:
                    money = ((item.get("discountedUnitPriceSet") or {}).get("shopMoney") or {})
                    product = item.get("product") or {}
                    quantity = int(item.get("quantity") or 0)
                    current = item.get("currentQuantity")
                    rows.append({
                        "line_item_id": gid_number(item.get("id")),
                        "order_id": gid_number(order.get("id")),
                        "order_name": order.get("name") or "",
                        "sold_at": order.get("createdAt") or "",
                        "updated_at": order.get("updatedAt") or "",
                        "cancelled_at": order.get("cancelledAt") or "",
                        "financial_status": order.get("displayFinancialStatus") or "",
                        "fulfillment_status": order.get("displayFulfillmentStatus") or "",
                        "handle": product.get("handle") or "",
                        "shopify_product_id": gid_number(product.get("id")),
                        "title": " ".join(str(item.get("title") or "").split()),
                        "sku": item.get("sku") or "",
                        "quantity": quantity,
                        "returned_quantity": max(quantity - int(current), 0) if current is not None else 0,
                        "unit_price": money.get("amount") or "",
                        "currency": money.get("currencyCode") or "",
                    })
            if not data["pageInfo"]["hasNextPage"]:
                return [r for r in rows if r["line_item_id"] and r["order_id"] and r["sold_at"]]
            cursor = data["pageInfo"]["endCursor"]
            time.sleep(0.3)
    except (SyncError, KeyError, TypeError) as err:
        text = str(err)
        if "ACCESS_DENIED" in text or "denied access" in text or "read_orders" in text:
            print("  ! orders were not read: the app has no read_orders permission yet "
                  "(add it in the Dev Dashboard, release the version, approve it on the store)")
        else:
            print(f"  ! orders were not read: {text[:200]}")
        return None


# Database connection (for --changed and the sync log)
def database():
    try:
        import psycopg2
    except ImportError:
        raise SyncError("psycopg2 is not installed. Run:  python -m pip install psycopg2-binary") from None
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise SyncError("DATABASE_URL is missing in .env")
    return psycopg2.connect(url, sslmode="require", connect_timeout=20)


# Last sync start minus 15 min overlap, or None
def last_sync_time():
    conn = database()
    try:
        with conn.cursor() as cur:
            cur.execute("select to_regclass('public.sync_log')")
            if cur.fetchone()[0] is None:
                return None
            cur.execute("select to_char((max(started_at) - interval '15 minutes') at time zone 'UTC', "
                        "'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"') from sync_log where source = 'shopify'")
            return cur.fetchone()[0]
    finally:
        conn.close()


def log_sync(mode, started, parts_seen, sales_seen, note=""):
    conn = database()
    try:
        with conn, conn.cursor() as cur:
            cur.execute("insert into sync_log (source, mode, started_at, parts_seen, sales_seen, note) "
                        "values ('shopify', %s, %s, %s, %s, %s)",
                        (mode, started, parts_seen, sales_seen, note or None))
    finally:
        conn.close()


def write_csv(rows, path, fields):
    with open(path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def run_script(name, *args):
    print(f"\n>>> python {name} {' '.join(args)}", flush=True)
    result = subprocess.run([sys.executable, str(HERE / name), *args], cwd=HERE)
    if result.returncode != 0:
        raise SyncError(f"{name} stopped with an error (see above). The database was not changed by this step.")


def main():
    parser = argparse.ArgumentParser(description="Sync Shopify products into the parts database.")
    parser.add_argument("--dry-run", action="store_true",
                        help="download and clean only; do not touch the database")
    parser.add_argument("--full", action="store_true",
                        help="archive parts that are no longer in Shopify (only with a complete download)")
    parser.add_argument("--changed", action="store_true",
                        help="only parts and orders changed since the last sync (for the hourly run)")
    parser.add_argument("--out", default="shopify_parts.csv", help="CSV file to write")
    parser.add_argument("--active", action="store_true",
                        help="with --sample: only parts that are live (status Active)")
    parser.add_argument("--vehicles", action="store_true",
                        help="with --sample: show donor vehicles instead of parts")
    parser.add_argument("--sample", nargs="?", const=25, type=int, metavar="N",
                        help="save N products (default 25) as shopify_sample.json and describe them; "
                             "changes nothing else")
    args = parser.parse_args()

    load_env()
    try:
        host = shop_host()
        print(f"Connecting to {host} ...")
        token = get_token(host)
        if args.sample:
            print_counts(host, token)
            sample = sample_products(host, token, min(max(args.sample, 1), 50), args.vehicles,
                                     args.active)
            if not sample:
                raise SyncError("No products of that kind came back. Run with --vehicles to see the "
                                "donor vehicles, and tell me what you get.")
            path = HERE / "shopify_sample.json"
            path.write_text(json.dumps(sample, indent=2, ensure_ascii=False), encoding="utf-8")
            describe_sample(sample)
            print(f"\nSaved the raw data to {path.name}. Send me that file (it has product data only, "
                  f"no passwords) and I will check whether the cleaning needs changes.")
            return
        started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        since = None
        if args.changed:
            since = last_sync_time()
            if since is None:
                raise SyncError("There is no finished sync yet. Run once without --changed "
                                "(a complete download) and then use --changed.")
            print(f"Only what changed since {since}")

        print("Downloading products ...")
        products = fetch_products(host, token, since)
        vehicles = [p for p in products if is_vehicle(p)]
        products = [p for p in products if not is_vehicle(p)]
        if vehicles:
            print(f"  {len(vehicles):,} donor vehicles (tag {VEHICLE_TAG}) left out - they are not parts")
        if not products and not args.changed:
            raise SyncError("Shopify returned no parts, so nothing was changed.")
        if args.changed:
            print(f"  {len(products):,} parts changed")

        print("Downloading orders ...")
        sales = fetch_sales(host, token, since)
        clean_dir = HERE / "clean_output"
        clean_dir.mkdir(exist_ok=True)
        sales_file = clean_dir / "sales.csv"
        if sales_file.exists():
            sales_file.unlink()
        if sales:
            write_csv(sales, sales_file, SALE_FIELDS)
            returned = sum(1 for r in sales if r["returned_quantity"] or r["cancelled_at"])
            print(f"  {len(sales):,} sold order lines ({returned:,} returned or cancelled)")
        elif sales is not None:
            print("  no new or changed orders")

        live_file = clean_dir / "live_handles.csv"
        if live_file.exists():
            live_file.unlink()
        if args.changed:
            print("Checking which parts are still in the shop ...")
            handles = fetch_live_handles(host, token)
            write_csv([{"handle": h} for h in handles], live_file, ["handle"])
            print(f"  {len(handles):,} parts in the shop now")

        if products:
            rows, fit_rows, stats = to_rows(products)
            out = HERE / args.out
            fit_out = out.with_name(out.stem.replace("parts", "fitment") + out.suffix)
            if fit_out == out:
                fit_out = out.with_name(out.stem + "_fitment" + out.suffix)
            write_csv(rows, out, PART_FIELDS)
            write_csv(fit_rows, fit_out, FIT_FIELDS)
            by_status = {}
            for r in rows:
                by_status[r["Status"]] = by_status.get(r["Status"], 0) + 1
            live = [r for r in rows if r["Status"] == "Active"]
            in_stock = sum(1 for r in live if r["Stock"] != "" and r["Stock"] > 0)
            print(f"\nSaved {len(rows):,} parts to {out.name}  {by_status}")
            print(f"Saved {len(fit_rows):,} fitment rows to {fit_out.name}")
            print(f"  Active and in stock          {in_stock:>7,} parts")
            print(f"  Active but stock 0           {len(live) - in_stock:>7,} parts")
            print(f"  fitment from the eBay list   {stats['ebay']:>7,} parts")
            print(f"  fitment from the title       {stats['title']:>7,} parts")
            print(f"  no fitment at all            {stats['no_fitment']:>7,} parts")
            print(f"  no price (or price 0)        {stats['no_price']:>7,} parts")
            print(f"  no SKU                       {stats['no_sku']:>7,} parts")
            print(f"  no category                  {stats['no_category']:>7,} parts")
            run_script("clean_parts.py", "--parts", str(out), "--fitment", str(fit_out),
                       "--out", "clean_output")

        if args.dry_run:
            print("\nDry run: database not changed. Look at clean_output\\parts.csv, then run again "
                  "without --dry-run.")
            return
        if products:
            run_script("update_database.py", *(["--full"] if args.full and not args.changed else []))
        elif sales or args.changed:
            run_script("update_database.py", "--sales-only")
        else:
            print("\nNothing changed in Shopify since the last sync.")
        log_sync("changed" if args.changed else "full", started, len(products), len(sales or []))
        print("\nShopify sync finished.")
    except SyncError as err:
        sys.exit(f"\nSTOPPED: {err}")


if __name__ == "__main__":
    main()
