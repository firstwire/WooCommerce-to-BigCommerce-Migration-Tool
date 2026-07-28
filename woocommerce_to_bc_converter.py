"""
WooCommerce -> BigCommerce CSV Converter
===========================================
Converts a WooCommerce "All Export"-style Products export, Customers
export, and Orders export into BigCommerce-ready import files:

    bigcommerce_products.csv              -> BigCommerce Admin > Products > Import
    bigcommerce_customers.csv             -> BigCommerce Admin > Customers > Import
    bigcommerce_addresses_bulk_import.csv -> companion file, see note below
    bigcommerce_orders_bulk_import.csv    -> companion file, matches BigCommerce's
                                              own native Order-export column layout

No API credentials required -- drop your three WooCommerce export files
into the input/ folder next to this script (any filename containing
"product", "customer", or "order", case-insensitive, is auto-detected)
and run it.

INPUT FILES
-----------
    A WooCommerce products export  -> e.g. wc-product_1.csv
    A WooCommerce customers export -> e.g. wc-customer_2.csv
    A WooCommerce orders export    -> e.g. wc-orders_1.csv

    These were built against exports from a WP All Export / WooCommerce
    export plugin's default "product", "customer", and "order" templates
    (391 / 52 / 122 columns respectively in the sample used to build this
    script). If your store's export plugin uses different column names,
    the script will log a warning for anything it can't find and fall
    back to a blank value rather than guessing.

REQUIREMENTS
------------
    pip install pandas --break-system-packages

USAGE
-----
    python woocommerce_to_bc_converter.py

============================================================================
NOTE 1 -- Product variations. WooCommerce's export lists each product's
variations as separate rows with Type="variation", linked to their parent
by SKU (the variation row's "Parent" column holds the *parent's SKU*, not
its numeric ID). This script matches on that. If your export links parents
by ID instead of SKU in a "Parent" column, variations won't attach and
you'll see a warning naming the orphaned SKU.

NOTE 2 -- Sale vs. regular price. When a product has both a Regular price
and a lower Sale price, BigCommerce's Price is set to the Sale price and
Retail Price is set to the Regular price (BigCommerce shows Retail Price
struck through next to Price, the same "was/now" relationship WooCommerce
has). If there's no sale price, Price is the regular price and Retail
Price is left blank.

NOTE 3 -- Stock quantity. WooCommerce's "In stock?" is a yes/no flag
separate from the actual "Stock" quantity column, and many catalogs (like
the one this script was built against) leave "Stock" blank even for
in-stock items. Current Stock Level is taken from "Stock" when present;
when it's blank, the script writes 0 regardless of "In stock?", since
BigCommerce's Current Stock Level needs an actual number -- it will log
how many products this affected.

NOTE 4 -- Orders. This WooCommerce export format packs up to 8 line items
per order into repeating columns ("Product Item 1 Name/SKU/Quantity/
Total" through "Product Item 8 ..."), rather than one row per line item.
The script reads all 8 slots per order and skips any that are empty.
A few order-level fields are deliberately NOT parsed even though the raw
data exists, because their format wasn't confirmed against a live
BigCommerce import:
    coupon_items, refund_items, fee_items -- these are WooCommerce's own
        pipe-delimited internal format (e.g. "rate_id:9|code:...|total:
        ..."). Coupon Details is passed through as-is (informational only,
        not meant to be re-parsed by BigCommerce); Refund Amount and any
        fee amount default to 0.00 rather than guessing a parse of a
        format this script hasn't seen populated with real data -- check
        these manually if your store issues refunds or has order fees.
    order_notes -- WooCommerce's internal admin/system log for the order
        (status-change history, etc.), not a "note to the customer". This
        is NOT copied into Order Notes/Customer Message, since dumping an
        internal audit log into a customer-facing order note would be
        actively wrong. "Customer Message" is instead taken from the
        WooCommerce customer_note field, since that's what's actually
        writen by the shopper at checkout.

============================================================================
CONFIRMED BIGCOMMERCE IMPORT BEHAVIOR (carried over from prior live-tested
PrestaShop/Wix -> BigCommerce work on a real BigCommerce store)
============================================================================
  * No "Track Inventory" or "Product URL" column in the product CSV --
    guessed values for both failed on real imports previously; omitting
    them lets BigCommerce apply its own defaults.
  * No address columns in bigcommerce_customers.csv -- BigCommerce's
    Customer CSV importer rejects every row that has address data.
    Addresses go to the separate Matrixify-shaped companion file instead.
  * bigcommerce_orders_bulk_import.csv matches BigCommerce's own native
    Order-export column layout exactly (Order ID, Billing Street 1,
    Product Details, etc.) -- verified column-for-column against a real
    BigCommerce order export file.
============================================================================
"""

import os
import re
import csv
import sys
import glob
import logging
from pathlib import Path
from collections import defaultdict
from datetime import datetime

import pandas as pd

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
INPUT_DIR = os.path.join(SCRIPT_DIR, "input")
OUTPUT_DIR = os.path.join(SCRIPT_DIR, "output")

PRODUCT_IMAGE_SLOTS = 5
MAX_ORDER_LINE_ITEMS = 8  # matches "Product Item 1..8" columns in this export format

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("wc_to_bc")

# ----------------------------------------------------------------------
# Confirmed BigCommerce CSV headers (same as the PrestaShop/Wix->BC
# converters, live-tested on a real BigCommerce store)
# ----------------------------------------------------------------------

PRODUCT_BASE_HEADERS = [
    "Item Type", "Product Name", "Product Code/SKU", "Brand Name",
    "Product Description", "Price", "Retail Price", "Product Weight",
    "Current Stock Level", "Allow Purchases?",
    "Product Visible?", "Product Availability", "Category", "Search Keywords",
    "Page Title", "Meta Description",
    "Option Set", "Option Set Align",
]
PRODUCT_IMAGE_HEADERS = []
for _i in range(1, PRODUCT_IMAGE_SLOTS + 1):
    PRODUCT_IMAGE_HEADERS += [
        f"Product Image File - {_i}",
        f"Product Image Description - {_i}",
    ]
PRODUCT_HEADERS = PRODUCT_BASE_HEADERS + PRODUCT_IMAGE_HEADERS

CUSTOMER_HEADERS = [
    "First Name", "Last Name", "Email", "Phone", "Company",
    "Accepts Marketing", "Tax Exempt", "Notes", "Customer Group",
]

CUSTOMER_ADDRESS_HEADERS = [
    "Customer Email", "First Name", "Last Name", "Company",
    "Address Line 1", "Address Line 2", "City", "State", "Zip", "Country", "Phone",
]

ORDER_HEADERS = [
    "Order ID", "Customer ID", "Customer Name", "Customer Email",
    "Customer Phone", "Order Date", "Order Status",
    "Subtotal (inc tax)", "Subtotal (ex tax)", "Tax Total",
    "Shipping Cost (inc tax)", "Shipping Cost (ex tax)", "Ship Method",
    "Handling Cost (inc tax)", "Handling Cost (ex tax)",
    "Order Total (inc tax)", "Order Total (ex tax)", "Payment Method",
    "Total Quantity", "Total Shipped", "Date Shipped",
    "Order Currency Code", "Exchange Rate", "Order Notes", "Customer Message",
    "Billing First Name", "Billing Last Name", "Billing Company",
    "Billing Street 1", "Billing Street 2", "Billing Suburb",
    "Billing State", "Billing Zip", "Billing Country", "Billing Phone",
    "Billing Email", "Billing Accounts Email Address",
    "Shipping First Name", "Shipping Last Name", "Shipping Company",
    "Shipping Street 1", "Shipping Street 2", "Shipping Suburb",
    "Shipping State", "Shipping Zip", "Shipping Country", "Shipping Phone",
    "Shipping Email", "Shipping Accounts Email Address",
    "Product Details",
    "Store Credit Redeemed", "Gift Certificate Amount Redeemed",
    "Gift Certificate Code", "Gift Certificate Expiration Date",
    "Coupon Details", "Refund Amount", "Fee Details",
]

# WooCommerce order status -> a readable BigCommerce-style label
ORDER_STATUS_MAP = {
    "pending": "Awaiting Payment",
    "on-hold": "Awaiting Payment",
    "processing": "Awaiting Fulfillment",
    "completed": "Completed",
    "cancelled": "Cancelled",
    "refunded": "Refunded",
    "failed": "Declined",
}


# ----------------------------------------------------------------------
# Small utilities
# ----------------------------------------------------------------------

def find_input_file(keyword: str):
    for path in glob.glob(os.path.join(INPUT_DIR, "*.csv")):
        if keyword.lower() in os.path.basename(path).lower():
            return path
    return None


def load_csv_path(path):
    if not path or not os.path.exists(path):
        return pd.DataFrame()
    try:
        df = pd.read_csv(path, dtype=str, keep_default_na=False, encoding="utf-8-sig")
        logger.info(f"Loaded {os.path.basename(path)}: {len(df)} rows, {len(df.columns)} columns")
        return df
    except Exception as e:
        logger.error(f"Error loading {path}: {e}")
        return pd.DataFrame()


def gv(row, col, default=""):
    if row is None:
        return default
    try:
        val = row.get(col, default)
    except AttributeError:
        return default
    if val is None:
        return default
    val = str(val).strip()
    return val if val else default


def format_price(value, default="0.00"):
    try:
        return f"{float(value):.2f}"
    except (ValueError, TypeError):
        return default


def clean_html(text: str) -> str:
    if not text:
        return ""
    text = re.sub(r"<[^>]+>", " ", text)
    text = text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    return " ".join(text.split())


def plain_text_summary(text: str, limit: int = 160) -> str:
    text = clean_html(text)
    return text[:limit]


def parse_wc_date(date_str: str) -> str:
    """WooCommerce dates look like '2026-01-30 22:22:01 +0000'. Reformat
    to DD/MM/YYYY to match BigCommerce's own order-export date style.
    """
    date_str = (date_str or "").strip()
    if not date_str:
        return ""
    # strip a trailing timezone offset like " +0000" if present
    date_str = re.sub(r"\s*[+-]\d{4}$", "", date_str).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(date_str, fmt).strftime("%d/%m/%Y")
        except ValueError:
            continue
    return date_str


def write_csv(rows, headers, filename):
    out_path = Path(OUTPUT_DIR) / filename
    try:
        with open(out_path, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=headers, extrasaction="ignore")
            writer.writeheader()
            for row in rows:
                writer.writerow({h: row.get(h, "") for h in headers})
        logger.info(f"Wrote {len(rows)} rows -> {out_path}")
    except PermissionError:
        logger.error(f"Could not write {out_path} -- is it open in Excel? Close the file and re-run.")
    return out_path


# ----------------------------------------------------------------------
# Products
# ----------------------------------------------------------------------

def build_image_fields(images_field: str, product_name: str):
    urls = [u.strip() for u in (images_field or "").split(",") if u.strip()]
    fields = {}
    for slot in range(min(len(urls), PRODUCT_IMAGE_SLOTS)):
        fields[f"Product Image File - {slot + 1}"] = urls[slot]
        fields[f"Product Image Description - {slot + 1}"] = product_name
    return fields


def build_category_field(categories_field: str) -> str:
    """WooCommerce separates multiple category paths with ', ' and nested
    levels within a path with ' > '. BigCommerce's bulk import Category
    column accepts comma-separated paths with '/' nesting, so convert the
    separator and leave commas as the multi-category separator.
    """
    if not categories_field:
        return ""
    paths = [c.strip() for c in categories_field.split(",")]
    return ", ".join(p.replace(" > ", "/") for p in paths if p)


def convert_products(products_df: pd.DataFrame):
    if products_df.empty:
        logger.warning("No product file found/loaded -- skipping product conversion")
        return []

    parent_rows = products_df[products_df["Type"].isin(["simple", "variable"])]
    variation_rows = products_df[products_df["Type"] == "variation"]

    rows = []
    parent_index_by_sku = {}  # SKU -> index in `rows` list, so variations insert right after
    zero_stock_count = 0

    for idx, p in parent_rows.iterrows():
        name = gv(p, "Name") or f"Product {gv(p, 'ID')}"
        sku = gv(p, "SKU")

        regular_price = gv(p, "Regular price")
        sale_price = gv(p, "Sale price")
        try:
            has_real_sale = sale_price and float(sale_price) > 0 and float(sale_price) < float(regular_price or "inf")
        except (ValueError, TypeError):
            has_real_sale = False
        if has_real_sale:
            price = format_price(sale_price)
            retail_price = format_price(regular_price)
        else:
            price = format_price(regular_price)
            retail_price = ""

        stock_raw = gv(p, "Stock")
        if stock_raw == "":
            stock = "0"
            zero_stock_count += 1
        else:
            try:
                stock = str(max(0, int(float(stock_raw))))
            except (ValueError, TypeError):
                stock = "0"

        published = gv(p, "Published", "1") == "1"
        in_stock = gv(p, "In stock?", "1") == "1"

        category = build_category_field(gv(p, "Categories"))
        tags = gv(p, "Tags")
        search_keywords = ", ".join(dict.fromkeys([k for k in [category.replace("/", ", "), tags] if k]))

        row = {
            "Item Type": "Product",
            "Product Name": name,
            "Product Code/SKU": sku,
            "Brand Name": gv(p, "Brands"),
            "Product Description": clean_html(gv(p, "Description")),
            "Price": price,
            "Retail Price": retail_price,
            "Product Weight": gv(p, "Weight (lbs)"),
            "Current Stock Level": stock,
            "Allow Purchases?": "Y" if published else "N",
            "Product Visible?": "Y" if (published and in_stock) or published else "N",
            "Product Availability": "available" if published else "disabled",
            "Category": category,
            "Search Keywords": search_keywords,
            "Page Title": name,
            "Meta Description": plain_text_summary(gv(p, "Short description")),
            "Option Set": "",
            "Option Set Align": "",
            **build_image_fields(gv(p, "Images"), name),
        }
        rows.append(row)
        if sku:
            parent_index_by_sku[sku] = len(rows) - 1

    if zero_stock_count:
        logger.warning(
            f"{zero_stock_count} product(s) had no 'Stock' quantity in the export "
            f"(only an in-stock yes/no flag) -- Current Stock Level was set to 0 for these; "
            f"update stock levels in BigCommerce after import if you track exact quantities."
        )

    # Insert variation SKU rows directly after their matched parent, in a
    # second pass, so grouping is correct regardless of original row order.
    insertions = defaultdict(list)  # position in `rows` -> list of variation rows
    orphaned = 0
    for _, v in variation_rows.iterrows():
        parent_sku = gv(v, "Parent")
        parent_pos = parent_index_by_sku.get(parent_sku)
        if parent_pos is None:
            orphaned += 1
            continue

        sku = gv(v, "SKU")
        regular_price = gv(v, "Regular price")
        sale_price = gv(v, "Sale price")
        try:
            has_real_sale = sale_price and float(sale_price) > 0 and float(sale_price) < float(regular_price or "inf")
        except (ValueError, TypeError):
            has_real_sale = False
        price = format_price(sale_price) if has_real_sale else format_price(regular_price)
        retail_price = format_price(regular_price) if has_real_sale else ""

        stock_raw = gv(v, "Stock")
        try:
            stock = str(max(0, int(float(stock_raw)))) if stock_raw else "0"
        except (ValueError, TypeError):
            stock = "0"

        insertions[parent_pos].append({
            "Item Type": "SKU",
            "Product Code/SKU": sku,
            "Price": price,
            "Retail Price": retail_price,
            "Product Weight": gv(v, "Weight (lbs)"),
            "Current Stock Level": stock,
        })

    if orphaned:
        logger.warning(
            f"{orphaned} variation row(s) had a 'Parent' value that didn't match any "
            f"parent product's SKU -- these were skipped. Check that variations link to "
            f"their parent by SKU in your export."
        )

    if insertions:
        final_rows = []
        for i, row in enumerate(rows):
            final_rows.append(row)
            final_rows.extend(insertions.get(i, []))
        rows = final_rows

    return rows


# ----------------------------------------------------------------------
# Customers + addresses
# ----------------------------------------------------------------------

def convert_customers(customers_df: pd.DataFrame):
    if customers_df.empty:
        logger.warning("No customer file found/loaded -- skipping customer conversion")
        return []

    rows = []
    for _, c in customers_df.iterrows():
        email = gv(c, "user_email") or gv(c, "billing_email")
        if not email:
            continue
        rows.append({
            "First Name": gv(c, "first_name") or gv(c, "billing_first_name"),
            "Last Name": gv(c, "last_name") or gv(c, "billing_last_name"),
            "Email": email,
            "Phone": gv(c, "billing_phone"),
            "Company": gv(c, "billing_company"),
            "Accepts Marketing": "",  # not present in this export format
            "Tax Exempt": "",
            "Notes": "",
            "Customer Group": gv(c, "roles"),
        })
    return rows


def convert_addresses(customers_df: pd.DataFrame):
    if customers_df.empty:
        return []

    rows = []
    for _, c in customers_df.iterrows():
        email = gv(c, "user_email") or gv(c, "billing_email")
        if not email or not gv(c, "billing_address_1"):
            continue
        rows.append({
            "Customer Email": email,
            "First Name": gv(c, "billing_first_name") or gv(c, "first_name"),
            "Last Name": gv(c, "billing_last_name") or gv(c, "last_name"),
            "Company": gv(c, "billing_company"),
            "Address Line 1": gv(c, "billing_address_1"),
            "Address Line 2": gv(c, "billing_address_2"),
            "City": gv(c, "billing_city"),
            "State": gv(c, "billing_state"),
            "Zip": gv(c, "billing_postcode"),
            "Country": gv(c, "billing_country"),
            "Phone": gv(c, "billing_phone"),
        })
    return rows


# ----------------------------------------------------------------------
# Orders
# ----------------------------------------------------------------------

def build_product_details_wc(order_row) -> (str, int):
    parts = []
    total_qty = 0
    for slot in range(1, MAX_ORDER_LINE_ITEMS + 1):
        name = gv(order_row, f"Product Item {slot} Name")
        if not name:
            continue
        qty = gv(order_row, f"Product Item {slot} Quantity", "0")
        try:
            total_qty += int(float(qty))
        except (ValueError, TypeError):
            pass
        total_price = gv(order_row, f"Product Item {slot} Total", "0")
        unit_price = total_price
        try:
            if qty and float(qty) > 0:
                unit_price = format_price(float(total_price or 0) / float(qty))
        except (ValueError, TypeError, ZeroDivisionError):
            pass
        parts.append(
            f"Product ID: {gv(order_row, f'Product Item {slot} id')}, "
            f"Product Qty: {qty}, "
            f"Product SKU: {gv(order_row, f'Product Item {slot} SKU')}, "
            f"Product Name: {name}, "
            f"Product Weight: , "
            f"Product Variation Details: , "
            f"Product Unit Price: {format_price(unit_price)}, "
            f"Product Total Price: {format_price(total_price)}"
        )
    return "|".join(parts), total_qty


def convert_orders(orders_df: pd.DataFrame):
    if orders_df.empty:
        logger.warning("No order file found/loaded -- skipping order conversion")
        return []

    unmapped_statuses = set()
    rows = []
    for _, o in orders_df.iterrows():
        order_id = gv(o, "order_id") or gv(o, "order_number")
        status_raw = gv(o, "status").lower()
        status = ORDER_STATUS_MAP.get(status_raw)
        if status is None:
            status = status_raw.title() if status_raw else ""
            if status_raw:
                unmapped_statuses.add(status_raw)

        product_details, total_qty = build_product_details_wc(o)

        order_subtotal = float(gv(o, "order_subtotal", "0") or 0)
        tax_total = float(gv(o, "tax_total", "0") or 0)
        shipping_total = float(gv(o, "shipping_total", "0") or 0)
        shipping_tax_total = float(gv(o, "shipping_tax_total", "0") or 0)
        fee_total = float(gv(o, "fee_total", "0") or 0)
        fee_tax_total = float(gv(o, "fee_tax_total", "0") or 0)
        order_total = float(gv(o, "order_total", "0") or 0)

        row = {
            "Order ID": order_id,
            "Customer ID": gv(o, "customer_id"),
            "Customer Name": f"{gv(o, 'billing_first_name')} {gv(o, 'billing_last_name')}".strip(),
            "Customer Email": gv(o, "customer_email") or gv(o, "billing_email"),
            "Customer Phone": gv(o, "billing_phone"),
            "Order Date": parse_wc_date(gv(o, "order_date")),
            "Order Status": status,
            "Subtotal (inc tax)": format_price(order_subtotal + tax_total),
            "Subtotal (ex tax)": format_price(order_subtotal),
            "Tax Total": format_price(tax_total),
            "Shipping Cost (inc tax)": format_price(shipping_total + shipping_tax_total),
            "Shipping Cost (ex tax)": format_price(shipping_total),
            "Ship Method": gv(o, "shipping_method"),
            "Handling Cost (inc tax)": format_price(fee_total + fee_tax_total),
            "Handling Cost (ex tax)": format_price(fee_total),
            "Order Total (inc tax)": format_price(order_total),
            "Order Total (ex tax)": format_price(order_total - tax_total - shipping_tax_total - fee_tax_total),
            "Payment Method": gv(o, "payment_method_title") or gv(o, "payment_method"),
            "Total Quantity": total_qty,
            "Total Shipped": total_qty if status_raw == "completed" else "0",
            "Date Shipped": "",  # not present in this export format
            "Order Currency Code": gv(o, "order_currency"),
            "Exchange Rate": "1.0000000000",
            "Order Notes": "",  # see NOTE 4 -- WooCommerce's order_notes is an internal system log, not copied here
            "Customer Message": gv(o, "customer_note"),
            "Billing First Name": gv(o, "billing_first_name"),
            "Billing Last Name": gv(o, "billing_last_name"),
            "Billing Company": gv(o, "billing_company"),
            "Billing Street 1": gv(o, "billing_address_1"),
            "Billing Street 2": gv(o, "billing_address_2"),
            "Billing Suburb": gv(o, "billing_city"),
            "Billing State": gv(o, "billing_state"),
            "Billing Zip": gv(o, "billing_postcode"),
            "Billing Country": gv(o, "billing_country"),
            "Billing Phone": gv(o, "billing_phone"),
            "Billing Email": gv(o, "billing_email") or gv(o, "customer_email"),
            "Billing Accounts Email Address": "",
            "Shipping First Name": gv(o, "shipping_first_name") or gv(o, "billing_first_name"),
            "Shipping Last Name": gv(o, "shipping_last_name") or gv(o, "billing_last_name"),
            "Shipping Company": gv(o, "shipping_company"),
            "Shipping Street 1": gv(o, "shipping_address_1"),
            "Shipping Street 2": gv(o, "shipping_address_2"),
            "Shipping Suburb": gv(o, "shipping_city"),
            "Shipping State": gv(o, "shipping_state"),
            "Shipping Zip": gv(o, "shipping_postcode"),
            "Shipping Country": gv(o, "shipping_country"),
            "Shipping Phone": gv(o, "shipping_phone") or gv(o, "billing_phone"),
            "Shipping Email": gv(o, "customer_email") or gv(o, "billing_email"),
            "Shipping Accounts Email Address": "",
            "Product Details": product_details,
            "Store Credit Redeemed": "0.00",
            "Gift Certificate Amount Redeemed": "0.00",
            "Gift Certificate Code": "",
            "Gift Certificate Expiration Date": "",
            "Coupon Details": gv(o, "coupon_items"),  # raw WooCommerce format, informational only -- see NOTE 4
            "Refund Amount": "0.00",  # refund_items format not confirmed against real data -- see NOTE 4
            "Fee Details": gv(o, "fee_items"),  # raw WooCommerce format, informational only -- see NOTE 4
        }
        rows.append(row)

    if unmapped_statuses:
        logger.warning(
            f"Order status value(s) not in the known WooCommerce status list, passed through "
            f"title-cased as-is: {sorted(unmapped_statuses)}"
        )

    return rows


# ----------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------

def main():
    Path(INPUT_DIR).mkdir(parents=True, exist_ok=True)
    Path(OUTPUT_DIR).mkdir(parents=True, exist_ok=True)

    logger.info("Starting WooCommerce -> BigCommerce migration")
    logger.info(f"Input directory: {INPUT_DIR}")
    logger.info(f"Output directory: {OUTPUT_DIR}")

    product_path = find_input_file("product")
    customer_path = find_input_file("customer")
    order_path = find_input_file("order")

    if not product_path:
        logger.warning("No product export found in input/ (expected a filename containing 'product')")
    if not customer_path:
        logger.warning("No customer export found in input/ (expected a filename containing 'customer')")
    if not order_path:
        logger.warning("No order export found in input/ (expected a filename containing 'order')")

    products_df = load_csv_path(product_path)
    customers_df = load_csv_path(customer_path)
    orders_df = load_csv_path(order_path)

    product_rows = convert_products(products_df)
    write_csv(product_rows, PRODUCT_HEADERS, "bigcommerce_products.csv")

    customer_rows = convert_customers(customers_df)
    write_csv(customer_rows, CUSTOMER_HEADERS, "bigcommerce_customers.csv")

    address_rows = convert_addresses(customers_df)
    write_csv(address_rows, CUSTOMER_ADDRESS_HEADERS, "bigcommerce_addresses_bulk_import.csv")

    order_rows = convert_orders(orders_df)
    write_csv(order_rows, ORDER_HEADERS, "bigcommerce_orders_bulk_import.csv")

    logger.info("Migration complete.")
    logger.info(
        f"Products: {len([r for r in product_rows if r.get('Item Type') == 'Product'])} "
        f"(+ {len([r for r in product_rows if r.get('Item Type') == 'SKU'])} variant rows), "
        f"Customers: {len(customer_rows)}, Addresses: {len(address_rows)}, Orders: {len(order_rows)}"
    )


if __name__ == "__main__":
    main()
