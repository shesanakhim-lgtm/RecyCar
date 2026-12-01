# Merges the clean CSV files (and sales.csv) into the database in one transaction

import argparse
import os
import sys
import time
from pathlib import Path

print("update_database.py started", flush=True)

try:
    import psycopg2
except ImportError:
    sys.exit("psycopg2 is not installed for THIS Python. Run:  python -m pip install psycopg2-binary")

HERE = Path(__file__).resolve().parent


# Read NAME=value lines from the .env file into the environment
def load_env(path=HERE / ".env"):
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            name, value = line.split("=", 1)
            os.environ.setdefault(name.strip(), value.strip().strip('"').strip("'"))


STAGING_SQL = """
create temp table stg_parts (
    part_id integer, handle text, title text, sku text, sku_raw text, make_label text,
    status text, price numeric(10,2), url text, fitment_source text,
    title_year_from smallint, title_year_to smallint,
    side text, position text, level text, needs_review boolean,
    category text, subcategory text, part_name text, part_code text, chassis text,
    donor_stock_ids text, shopify_id bigint, listed_at timestamptz, stock_qty integer
) on commit drop;
create temp table stg_vehicles (vehicle_id integer, make text, model text) on commit drop;
create temp table stg_fitment (part_id integer, vehicle_id integer, year_from smallint,
                               year_to smallint, source text) on commit drop;
create temp table stg_part_numbers (part_id integer, part_number text) on commit drop;
"""

SALES_STAGING_SQL = """
create temp table stg_sales (
    line_item_id bigint, order_id bigint, order_name text, sold_at timestamptz,
    updated_at timestamptz, cancelled_at timestamptz, financial_status text,
    fulfillment_status text, handle text, shopify_product_id bigint, title text, sku text,
    quantity integer, returned_quantity integer, unit_price numeric(10,2), currency text
) on commit drop;
"""

SALES_STEP = ("sales rows added or updated", """
        insert into sales (line_item_id, order_id, order_name, sold_at, updated_at, cancelled_at,
                           financial_status, fulfillment_status, part_id, handle,
                           shopify_product_id, title, sku, quantity, returned_quantity,
                           unit_price, currency)
        select distinct on (s.line_item_id)
               s.line_item_id, s.order_id, s.order_name, s.sold_at, s.updated_at, s.cancelled_at,
               s.financial_status, s.fulfillment_status, p.part_id, s.handle,
               s.shopify_product_id, s.title, s.sku, s.quantity, coalesce(s.returned_quantity, 0),
               s.unit_price, s.currency
        from stg_sales s
        left join parts p on p.handle = s.handle
        where s.line_item_id is not null
        order by s.line_item_id, s.updated_at desc nulls last
        on conflict (line_item_id) do update
        set updated_at = excluded.updated_at, cancelled_at = excluded.cancelled_at,
            financial_status = excluded.financial_status,
            fulfillment_status = excluded.fulfillment_status,
            part_id = coalesce(excluded.part_id, sales.part_id),
            quantity = excluded.quantity, returned_quantity = excluded.returned_quantity,
            unit_price = excluded.unit_price
        where (sales.updated_at, sales.cancelled_at, sales.financial_status,
               sales.fulfillment_status, sales.quantity, sales.returned_quantity, sales.unit_price,
               sales.part_id)
              is distinct from
              (excluded.updated_at, excluded.cancelled_at, excluded.financial_status,
               excluded.fulfillment_status, excluded.quantity, excluded.returned_quantity,
               excluded.unit_price, coalesce(excluded.part_id, sales.part_id))""")

# Parts that are no longer in the shop (sold or deleted) stop being offered
GONE_STEP = ("parts archived (no longer in Shopify)", """
        update parts set status = 'Archived', updated_at = now()
        where status <> 'Archived'
          and not exists (select 1 from stg_live l where l.handle = parts.handle)
          and not exists (select 1 from stg_parts s where s.handle = parts.handle)""")

STAGING_TABLES = [
    ("stg_parts", "parts.csv"),
    ("stg_vehicles", "vehicles.csv"),
    ("stg_fitment", "fitment.csv"),
    ("stg_part_numbers", "part_numbers.csv"),
]

MERGE_STEPS = [
    (None, "select setval('parts_part_id_seq', coalesce((select max(part_id) from parts), 0) + 1, false)"),
    (None, "select setval('vehicles_vehicle_id_seq', coalesce((select max(vehicle_id) from vehicles), 0) + 1, false)"),
    ("new vehicles", """
        insert into vehicles (make, model)
        select distinct make, model from stg_vehicles
        on conflict (make, model) do nothing"""),
    ("new parts", """
        insert into parts (handle, title, sku, sku_raw, make_label, status, price, url,
                           fitment_source, title_year_from, title_year_to, side, position,
                           level, needs_review, category, subcategory, part_name, part_code, chassis, donor_stock_ids, shopify_id, listed_at, stock_qty)
        select s.handle, s.title, s.sku, s.sku_raw, s.make_label, s.status, s.price, s.url,
               s.fitment_source, s.title_year_from, s.title_year_to, s.side, s.position,
               s.level, s.needs_review, s.category, s.subcategory, s.part_name, s.part_code, s.chassis, s.donor_stock_ids, s.shopify_id, s.listed_at, s.stock_qty
        from stg_parts s
        where not exists (select 1 from parts p where p.handle = s.handle)"""),
    ("changed parts", """
        update parts p
        set title = s.title,
            sku = coalesce(s.sku, p.sku), sku_raw = coalesce(s.sku_raw, p.sku_raw),
            make_label = coalesce(s.make_label, p.make_label),
            status = s.status, price = s.price, url = s.url,
            fitment_source = coalesce(s.fitment_source, p.fitment_source),
            title_year_from = s.title_year_from, title_year_to = s.title_year_to,
            side = s.side, position = s.position, level = s.level,
            needs_review = s.needs_review,
            category = coalesce(s.category, p.category),
            subcategory = coalesce(s.subcategory, p.subcategory),
            part_name = coalesce(s.part_name, p.part_name),
            part_code = coalesce(s.part_code, p.part_code),
            chassis = coalesce(s.chassis, p.chassis),
            donor_stock_ids = coalesce(s.donor_stock_ids, p.donor_stock_ids),
            shopify_id = coalesce(s.shopify_id, p.shopify_id),
            listed_at = coalesce(s.listed_at, p.listed_at),
            stock_qty = coalesce(s.stock_qty, p.stock_qty),
            updated_at = now()
        from stg_parts s
        where p.handle = s.handle
          and (p.title, p.sku, p.sku_raw, p.status, p.price, p.url,
               p.title_year_from, p.title_year_to, p.side, p.position, p.level, p.needs_review,
               p.make_label, p.fitment_source, p.category, p.subcategory, p.part_name, p.part_code, p.chassis, p.donor_stock_ids, p.shopify_id, p.listed_at, p.stock_qty)
              is distinct from
              (s.title, coalesce(s.sku, p.sku), coalesce(s.sku_raw, p.sku_raw), s.status, s.price, s.url,
               s.title_year_from, s.title_year_to, s.side, s.position, s.level, s.needs_review,
               coalesce(s.make_label, p.make_label), coalesce(s.fitment_source, p.fitment_source),
               coalesce(s.category, p.category), coalesce(s.subcategory, p.subcategory), coalesce(s.part_name, p.part_name), coalesce(s.part_code, p.part_code), coalesce(s.chassis, p.chassis), coalesce(s.donor_stock_ids, p.donor_stock_ids), coalesce(s.shopify_id, p.shopify_id), coalesce(s.listed_at, p.listed_at), coalesce(s.stock_qty, p.stock_qty))"""),
    (None, """
        delete from part_numbers n using parts p, stg_parts s
        where n.part_id = p.part_id and p.handle = s.handle"""),
    (None, """
        insert into part_numbers (part_id, part_number)
        select p.part_id, sn.part_number
        from stg_part_numbers sn
        join stg_parts s on s.part_id = sn.part_id
        join parts p on p.handle = s.handle
        on conflict do nothing"""),
]

FITMENT_STEPS = [
    (None, """
        delete from fitment f using parts p, stg_parts s
        where f.part_id = p.part_id and p.handle = s.handle
          and exists (select 1 from stg_fitment sf where sf.part_id = s.part_id)"""),
    ("fitment rows written", """
        insert into fitment (part_id, vehicle_id, year_from, year_to, source)
        select p.part_id, v.vehicle_id, sf.year_from, sf.year_to, sf.source
        from stg_fitment sf
        join stg_parts    s  on s.part_id = sf.part_id
        join parts        p  on p.handle = s.handle
        join stg_vehicles sv on sv.vehicle_id = sf.vehicle_id
        join vehicles     v  on v.make = sv.make and v.model = sv.model
        on conflict do nothing"""),
]

# Run last: refresh make_label and has_fitment
FINISH_STEPS = [
    (None, r"""
        update parts p
        set make_label = m.make
        from (select distinct make from vehicles) m
        where p.make_label is null
          and p.title ~* ('^\s*[0-9][0-9 –-]*\s+'
                          || regexp_replace(split_part(m.make, '-', 1), '([^A-Za-z0-9 ])', '\\\1', 'g')
                          || '\M')"""),
    (None, """
        update parts p
        set has_fitment = x.has
        from (select part_id, exists (select 1 from fitment f where f.part_id = parts.part_id) as has
              from parts) x
        where x.part_id = p.part_id and p.has_fitment is distinct from x.has"""),
]

ARCHIVE_STEP = ("parts archived (not in this export)", """
        update parts set status = 'Archived', updated_at = now()
        where status <> 'Archived'
          and not exists (select 1 from stg_parts s where s.handle = parts.handle)""")


def main():
    parser = argparse.ArgumentParser(description="Merge clean CSV files into the parts database.")
    parser.add_argument("--folder", default="clean_output", help="folder with the clean CSV files")
    parser.add_argument("--full", action="store_true",
                        help="the upload is a complete export; archive parts that are not in it")
    parser.add_argument("--force", action="store_true",
                        help="with --full: archive even when the upload looks much too small")
    parser.add_argument("--sales-only", action="store_true",
                        help="load only sales.csv (no parts in this run)")
    parser.add_argument("--db", help="connection string (default: DATABASE_URL from .env)")
    args = parser.parse_args()

    load_env()
    db_url = args.db or os.environ.get("DATABASE_URL")
    if not db_url:
        sys.exit("No database address. Put DATABASE_URL=... in the .env file (see top of this script).")

    csv_dir = Path(args.folder)
    sales_file = csv_dir / "sales.csv"
    live_file = csv_dir / "live_handles.csv"
    staging_tables = [] if args.sales_only else STAGING_TABLES
    if args.sales_only and not sales_file.exists() and not live_file.exists():
        sys.exit(f"Missing {sales_file} / {live_file}.")
    for _, filename in staging_tables:
        if not (csv_dir / filename).exists():
            sys.exit(f"Missing {csv_dir / filename} - run clean_parts.py first.")

    schema_path = HERE / "schema.sql"
    if not schema_path.exists():
        sys.exit("schema.sql is missing - it must be in the same folder as this script.")
    schema_sql = schema_path.read_text(encoding="utf-8")
    if "vehicle_overview" not in schema_sql or "find_parts" not in schema_sql:
        sys.exit("schema.sql in this folder is an OLD version (it has no fast find_parts search).\n"
                 "Replace it with the newest schema.sql and run this script again.\n"
                 "Nothing was changed in the database.")

    print("Connecting ...", flush=True)
    conn = psycopg2.connect(db_url, sslmode="require", connect_timeout=20)
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("set local statement_timeout = 0")
                print("Checking tables (schema.sql) ...", flush=True)
                cur.execute(schema_sql)
                cur.execute(STAGING_SQL)

                def upload(table, filename):
                    print(f"  uploading {filename} ...", end=" ", flush=True)
                    started = time.time()
                    with open(csv_dir / filename, encoding="utf-8", newline="") as fh:
                        columns = [c.strip() for c in fh.readline().strip().lstrip("\ufeff").split(",")]
                        if not all(c.replace("_", "").isalnum() for c in columns):
                            sys.exit(f"{filename} has an unexpected header line: {columns}")
                        fh.seek(0)
                        cur.copy_expert(
                            f"copy {table} ({', '.join(chr(34) + c + chr(34) for c in columns)}) "
                            f"from stdin with (format csv, header true)",
                            fh, size=1024 * 1024,
                        )
                    count = int(cur.rowcount)
                    print(f"{count:,} rows in {time.time() - started:.0f}s", flush=True)
                    return count

                rows = {"stg_parts": 0, "stg_fitment": 0}
                for table, filename in staging_tables:
                    rows[table] = upload(table, filename)
                sales_rows = 0
                if sales_file.exists():
                    cur.execute(SALES_STAGING_SQL)
                    sales_rows = upload("stg_sales", "sales.csv")

                live_rows = 0
                if live_file.exists():
                    cur.execute("create temp table stg_live (handle text) on commit drop")
                    live_rows = upload("stg_live", "live_handles.csv")

                if rows["stg_parts"] == 0 and sales_rows == 0 and live_rows == 0:
                    sys.exit("Nothing to load (no parts and no sales) - database not changed.")

                steps = []
                if rows["stg_parts"] > 0:
                    steps = list(MERGE_STEPS)
                    if rows["stg_fitment"] > 0:
                        steps += FITMENT_STEPS
                    else:
                        print("  (no fitment rows in this upload - existing fitment is kept)")
                    if args.full:
                        cur.execute("select count(*) from parts where status <> 'Archived'")
                        live = int(cur.fetchone()[0])
                        if rows["stg_parts"] < 0.8 * live and not args.force:
                            print(f"  ! this upload has {rows['stg_parts']:,} parts but the database has "
                                  f"{live:,} live ones - NOT archiving anything (use --force if this is right)")
                        else:
                            steps.append(ARCHIVE_STEP)
                    steps += FINISH_STEPS
                if live_rows > 0:
                    cur.execute("select count(*) from parts where status <> 'Archived'")
                    live = int(cur.fetchone()[0])
                    if live_rows < 0.8 * live and not args.force:
                        print(f"  ! Shopify lists {live_rows:,} parts but the database has {live:,} live "
                              f"ones - NOT archiving anything (use --force if this is right)")
                    else:
                        steps.append(GONE_STEP)
                if sales_rows > 0:
                    steps.append(SALES_STEP)

                print("Merging into the database ...", flush=True)
                for label, sql in steps:
                    cur.execute(sql)
                    if label:
                        print(f"  {int(cur.rowcount):>7,}  {label}", flush=True)
                cur.execute("analyze parts; analyze vehicles; analyze fitment; analyze part_numbers;")

        with conn.cursor() as cur:
            cur.execute("select status, count(*) from parts group by status order by status")
            summary = ", ".join(f"{int(n):,} {status}" for status, n in cur.fetchall())
        print(f"Done - the database now holds: {summary}.")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
