# Cleans the Excel report or CSV files into parts/vehicles/fitment/part_numbers CSVs

import argparse
import re
import sys
from pathlib import Path

import pandas as pd

SHEET_PARTS = "Parts and vehicles"
SHEET_FITMENT = "Find parts by car"
LINK_PREFIX = "https://carsandpartshub.com/products/"

SOURCE_MAP = {
    "eBay compatibility list": "ebay",
    "Dismantly data + part title": "dismantly_title",
    "-": None,
}

# helpers


# Trim, and collapse line breaks / repeated spaces into one space
def clean_text(value):
    if pd.isna(value):
        return None
    text = re.sub(r"\s+", " ", str(value)).strip()
    return text or None


# Remove the junk Shopify/eBay added to the SKU
def clean_sku(value):
    text = clean_text(value)
    if text is None:
        return None
    text = text.lstrip("'").strip()
    text = re.sub(r"\s*-\s*Co(?:py?)?\b.*$", "", text, flags=re.I)
    # leftover dashes at the end
    text = re.sub(r"[\s\-]+/?$", "", text) if re.search(r"-\s*/?$", text) else text
    return text.strip() or None


YEAR_PREFIX = re.compile(r"^\s*(\d{4}|\d{2})\s*(?:(?:-|–|to)\s*(\d{4}|\d{2}))?(?!\d)")


def _full_year(two_or_four):
    year = int(two_or_four)
    if year >= 1000:
        return year
    return 1900 + year if year >= 40 else 2000 + year


# '06-11 Honda ...' -> (2006, 2011);  '1997 Jaguar ...' -> (1997, 1997)
def title_years(title):
    match = YEAR_PREFIX.match(title or "")
    if not match:
        return None, None
    start = _full_year(match.group(1))
    end = _full_year(match.group(2)) if match.group(2) else start
    if not (1940 <= start <= 2035 and 1940 <= end <= 2035) or start > end:
        return None, None
    return start, end


LEFT_WORDS = {"left", "lh", "driver", "drivers", "მარცხენა"}
RIGHT_WORDS = {"right", "rh", "passenger", "passengers", "მარჯვენა"}
FRONT_WORDS = {"front", "fr", "წინა"}
REAR_WORDS = {"rear", "back", "უკანა"}
UPPER_WORDS = {"upper", "top", "ზედა"}
LOWER_WORDS = {"lower", "bottom", "ქვედა"}


def _pick(words, a_words, b_words, a_name, b_name):
    has_a, has_b = bool(words & a_words), bool(words & b_words)
    if has_a and has_b:
        return "both"
    if has_a:
        return a_name
    if has_b:
        return b_name
    return None


# Side / position / level read from the words in the title
def title_attributes(title):
    words = set(re.findall(r"[a-z]+|[ა-ჰ]+", (title or "").lower()))
    return (
        _pick(words, LEFT_WORDS, RIGHT_WORDS, "left", "right"),
        _pick(words, FRONT_WORDS, REAR_WORDS, "front", "rear"),
        _pick(words, UPPER_WORDS, LOWER_WORDS, "upper", "lower"),
    )


# Part numbers found in the title
def title_part_numbers(title):
    found = []
    for token in (title or "").split():
        token = token.strip(".,;:()[]/\\\"'#")
        if re.fullmatch(r"\d{2,4}[-–]\d{2,4}", token):
            continue
        compact = re.sub(r"[-.]", "", token).upper()
        if not re.fullmatch(r"[A-Z0-9]{7,20}", compact):
            continue
        digits = sum(ch.isdigit() for ch in compact)
        if digits < 4:
            continue
        if re.search(r"\d(MM|CM|IN|AMP|KW|HP|CC)$", compact):
            continue
        if compact not in found:
            found.append(compact)
    return found


# Part numbers from their own column (space separated)
def listed_part_numbers(value):
    found = []
    if value is None or pd.isna(value):
        return found
    for token in str(value).split():
        compact = re.sub(r"[^A-Za-z0-9]", "", token).upper()
        if not re.fullmatch(r"[A-Z0-9]{5,20}", compact):
            continue
        if sum(ch.isdigit() for ch in compact) < 4:
            continue
        if compact not in found:
            found.append(compact)
    return found


# main


PART_COLUMNS = {
    "part": "title", "title": "title",
    "sku": "sku_raw",
    "make": "make_label",
    "where the fitment comes from": "source_text",
    "status": "status",
    "price": "price",
    "link": "url", "url": "url",
    "category": "category", "subcategory": "subcategory",
    "part name": "part_name", "part code": "part_code", "chassis": "chassis",
    "donor stock ids": "donor_stock_ids", "shopify id": "shopify_id",
    "listed at": "listed_at", "part numbers": "extra_numbers", "stock": "stock_qty",
}
EXTRA_COLUMNS = ["category", "subcategory", "part_name", "part_code", "chassis",
                 "donor_stock_ids", "shopify_id", "listed_at", "stock_qty"]
FIT_COLUMNS = {
    "make": "make", "model": "model",
    "year from": "year_from", "year to": "year_to",
    "link": "url", "url": "url",
}


# Keep the columns we know (matched by name, any letter case)
def pick_columns(frame, mapping, required, what):
    rename = {}
    for col in frame.columns:
        key = re.sub(r"\s+", " ", str(col)).strip().lower()
        if key in mapping and mapping[key] not in rename.values():
            rename[col] = mapping[key]
    frame = frame[list(rename)].rename(columns=rename)
    missing = [name for name in required if name not in frame.columns]
    if missing:
        sys.exit(f"The {what} file is missing column(s) for: {', '.join(missing)}")
    return frame


def read_csv(path):
    try:
        return pd.read_csv(path, dtype=str, encoding="utf-8-sig")
    except UnicodeDecodeError:
        return pd.read_csv(path, dtype=str, encoding="cp1252")


def main():
    parser = argparse.ArgumentParser(description="Clean parts data into CSV files for the database.")
    parser.add_argument("report", nargs="?", help="Excel fitment report (.xlsx)")
    parser.add_argument("--parts", help="CSV file with parts")
    parser.add_argument("--fitment", help="CSV file with part + vehicle rows")
    parser.add_argument("--out", default="clean_output", help="output folder")
    args = parser.parse_args()

    if args.report and args.report.lower().endswith(".csv") and not args.parts:
        args.parts, args.report = args.report, None
    if not args.report and not args.parts:
        parser.error("give the Excel report, or --parts some_file.csv")

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.report:
        print(f"Reading {Path(args.report).name} ...")
        raw_parts = pd.read_excel(args.report, sheet_name=SHEET_PARTS)
        raw_fit = pd.read_excel(args.report, sheet_name=SHEET_FITMENT)
    else:
        print(f"Reading {Path(args.parts).name} ...")
        raw_parts = read_csv(args.parts)
        if args.fitment:
            print(f"Reading {Path(args.fitment).name} ...")
            raw_fit = read_csv(args.fitment)
        else:
            raw_fit = pd.DataFrame(columns=["Make", "Model", "Year from", "Year to", "Link"])

    # parts
    parts = pick_columns(raw_parts, PART_COLUMNS, ["title", "status", "price", "url"], "parts")
    for optional in ("sku_raw", "make_label", "source_text", "extra_numbers", *EXTRA_COLUMNS):
        if optional not in parts.columns:
            parts[optional] = None
    parts["url"] = parts["url"].map(clean_text)
    bad_url = ~parts["url"].fillna("").str.startswith(LINK_PREFIX)
    if bad_url.any():
        print(f"  ! {bad_url.sum()} rows without a product link were dropped")
        parts = parts[~bad_url]

    parts["handle"] = parts["url"].str[len(LINK_PREFIX):].str.strip("/")
    dupes = parts["handle"].duplicated().sum()
    if dupes:
        print(f"  ! {dupes} duplicate product links were dropped (first one kept)")
        parts = parts.drop_duplicates("handle")

    parts["title"] = parts["title"].map(clean_text)
    no_title = parts["title"].isna()
    if no_title.any():
        print(f"  ! {no_title.sum()} rows without a title were dropped")
        parts = parts[~no_title]
    parts["sku_raw"] = parts["sku_raw"].map(clean_text)
    parts["sku"] = parts["sku_raw"].map(clean_sku)
    parts["make_label"] = parts["make_label"].map(clean_text)
    for col in EXTRA_COLUMNS:
        parts[col] = parts[col].map(clean_text)
    parts["status"] = parts["status"].map(clean_text).str.capitalize()
    bad_status = ~parts["status"].isin(["Active", "Draft", "Archived"])
    if bad_status.any():
        print(f"  ! {bad_status.sum()} rows with an unknown status were set to Draft")
        parts.loc[bad_status, "status"] = "Draft"
    parts["price"] = pd.to_numeric(
        parts["price"].astype(str).str.replace(r"[$,\s]", "", regex=True), errors="coerce"
    ).round(2)
    parts["source_text"] = parts["source_text"].map(clean_text)
    parts["fitment_source"] = parts["source_text"].map(SOURCE_MAP)
    unknown_source = set(parts["source_text"].dropna()) - set(SOURCE_MAP)
    if unknown_source:
        print(f"  ! unknown fitment source values: {unknown_source}")

    years = parts["title"].map(title_years)
    parts["title_year_from"] = [y[0] for y in years]
    parts["title_year_to"] = [y[1] for y in years]
    attrs = parts["title"].map(title_attributes)
    parts["side"] = [a[0] for a in attrs]
    parts["position"] = [a[1] for a in attrs]
    parts["level"] = [a[2] for a in attrs]
    parts["needs_review"] = parts["title_year_from"].isna()

    parts = parts.sort_values("handle").reset_index(drop=True)
    parts.insert(0, "part_id", parts.index + 1)

    # part numbers
    number_rows = []
    for pid, title, extra in zip(parts["part_id"], parts["title"], parts["extra_numbers"]):
        numbers = title_part_numbers(title)
        for number in listed_part_numbers(extra):
            if number not in numbers:
                numbers.append(number)
        number_rows += [(pid, number) for number in numbers]
    part_numbers = pd.DataFrame(number_rows, columns=["part_id", "part_number"])

    # vehicles + fitment
    fit = pick_columns(raw_fit, FIT_COLUMNS, ["make", "model", "year_from", "year_to", "url"], "fitment")
    fit["make"] = fit["make"].map(clean_text)
    fit["model"] = fit["model"].map(clean_text)
    fit["url"] = fit["url"].map(clean_text)
    fit["handle"] = fit["url"].fillna("").str[len(LINK_PREFIX):].str.strip("/")
    fit["year_from"] = pd.to_numeric(fit["year_from"], errors="coerce")
    fit["year_to"] = pd.to_numeric(fit["year_to"], errors="coerce")

    bad = (
        fit[["make", "model", "year_from", "year_to"]].isna().any(axis=1)
        | (fit["year_from"] > fit["year_to"])
    )
    if bad.any():
        print(f"  ! {bad.sum()} fitment rows with missing/invalid data were dropped")
        fit = fit[~bad]

    vehicles = (
        fit[["make", "model"]].drop_duplicates()
        .sort_values(["make", "model"]).reset_index(drop=True)
    )
    vehicles.insert(0, "vehicle_id", vehicles.index + 1)

    fit = fit.merge(vehicles, on=["make", "model"], how="left")
    fit = fit.merge(parts[["part_id", "handle", "fitment_source"]], on="handle", how="left")
    orphans = fit["part_id"].isna().sum()
    if orphans:
        print(f"  ! {orphans} fitment rows point to a part that is not in the parts sheet - dropped")
        fit = fit[fit["part_id"].notna()]

    fit["fitment_source"] = fit["fitment_source"].fillna("tag")
    fitment = (
        fit[["part_id", "vehicle_id", "year_from", "year_to", "fitment_source"]]
        .rename(columns={"fitment_source": "source"})
        .astype({"part_id": int, "vehicle_id": int, "year_from": int, "year_to": int})
        .drop_duplicates(["part_id", "vehicle_id", "year_from", "year_to"])
        .sort_values(["part_id", "vehicle_id", "year_from"])
    )

    # write
    parts_out = parts[[
        "part_id", "handle", "title", "sku", "sku_raw", "make_label", "status",
        "price", "url", "fitment_source", "title_year_from", "title_year_to",
        "side", "position", "level", "needs_review", *EXTRA_COLUMNS,
    ]].copy()
    for col in ("title_year_from", "title_year_to"):
        parts_out[col] = parts_out[col].astype("Int64")

    parts_out.to_csv(out_dir / "parts.csv", index=False, encoding="utf-8")
    vehicles.to_csv(out_dir / "vehicles.csv", index=False, encoding="utf-8")
    fitment.to_csv(out_dir / "fitment.csv", index=False, encoding="utf-8")
    part_numbers.to_csv(out_dir / "part_numbers.csv", index=False, encoding="utf-8")

    # report
    with_fit = fitment["part_id"].nunique()
    print()
    print("Done. Files written to:", out_dir.resolve())
    print(f"  parts.csv          {len(parts_out):>7,} parts")
    print(f"     with fitment    {with_fit:>7,}")
    print(f"     without fitment {len(parts_out) - with_fit:>7,}")
    print(f"     active / draft  {(parts_out.status == 'Active').sum():>7,} / "
          f"{(parts_out.status != 'Active').sum():,}")
    print(f"     SKUs cleaned    {(parts_out.sku != parts_out.sku_raw).sum():>7,}")
    print(f"     no SKU          {parts_out.sku.isna().sum():>7,}")
    print(f"     side found      {parts_out.side.notna().sum():>7,}")
    print(f"     position found  {parts_out.position.notna().sum():>7,}")
    print(f"     needs review    {parts_out.needs_review.sum():>7,}")
    print(f"  vehicles.csv       {len(vehicles):>7,} make + model pairs "
          f"({vehicles.make.nunique()} makes)")
    print(f"  fitment.csv        {len(fitment):>7,} part + vehicle rows")
    print(f"  part_numbers.csv   {len(part_numbers):>7,} numbers on "
          f"{part_numbers.part_id.nunique():,} parts")


if __name__ == "__main__":
    main()
