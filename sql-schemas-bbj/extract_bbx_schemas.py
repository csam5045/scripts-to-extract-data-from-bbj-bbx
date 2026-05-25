#!/usr/bin/env python3
"""
extract_bbx_schemas.py
======================
Scans all .bbj source files in this workspace, extracts BBx/BBj record-layout
("dim template") strings, correlates them to their data-file names via the
open() calls in the same files, then writes:

  script/schemas.json  – machine-readable schema catalogue
  script/schemas.sql   – SQL CREATE TABLE statements
  script/entities/     – one Java entity class per table

Usage:
    python script/extract_bbx_schemas.py <path>  [--out <output_dir>]

BBx field notation reference
-----------------------------
  C(n*=m)  Character field, n chars wide.  → SQL VARCHAR(n) / Java String
  N(n*=m)  Numeric field,  n bytes of BCD.  m is the scale multiplier:
             *=1   → 0 decimal places (integer)
             *=10  → 1 decimal place
             *=100 → 2 decimal places  etc.
           Approximate SQL precision ≈ n*2 digits.  → SQL DECIMAL(p,s) / Java BigDecimal or Long
"""

import re
import os
import json
import math
import argparse
from pathlib import Path
from collections import defaultdict

# ---------------------------------------------------------------------------
# Regex patterns
# ---------------------------------------------------------------------------

# Matches schema string assignments in any of these forms:
#   icmst$ = "FIELD:C(6*=10),..."
#   icmstTemp$ = "FIELD:C(6*=10),..."
#   field private BBjString icmstTemp$ = "FIELD:C(6*=10),..."
#   field public  BBjString icmstTemp$ = "FIELD:C(6*=10),..."
SCHEMA_ASSIGN_RE = re.compile(
    r'(?:field\s+(?:private|public)\s+BBjString\s+)?'   # optional class field prefix
    r'(\w+)\$\s*=\s*"'                                  # varname$ = "
    r'([A-Z_][A-Z0-9_]*:[CN]\([^"]+)',                  # schema string body (at least one field)
    re.IGNORECASE,
)

# Individual field inside a schema string: FIELD_NAME:C(6*=10) or FIELD_NAME:N(8*=10)
FIELD_RE = re.compile(
    r'([A-Z_][A-Z0-9_]*):([CN])\((\d+)(?:\*=(\d+))?\)',
    re.IGNORECASE,
)

# Matches:  open (channel [, opts]) <expr> + "TABLENAME"
# Also:     open (channel [, opts]) <expr>+"TABLENAME"
OPEN_RE = re.compile(
    r'\bopen\s*\(\s*(\w+)\b[^)]*\)[^"]*"([A-Z][A-Z0-9_]{1,})"',
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Field parsing helpers
# ---------------------------------------------------------------------------

def _bbx_n_precision(byte_size: int) -> int:
    """Approximate number of significant digits for a BBx N(byte_size) field."""
    return byte_size * 2  # each BCD byte holds ~2 decimal digits


def parse_field(raw: str) -> dict | None:
    """Parse 'FIELD_NAME:C(6*=10)' into a schema dict, or None on failure."""
    m = FIELD_RE.match(raw.strip())
    if not m:
        return None

    name, typ, size_str, scale_str = m.groups()
    size = int(size_str)
    scale_factor = int(scale_str) if scale_str else 1

    if typ.upper() == "C":
        sql_type  = f"VARCHAR({size})"
        java_type = "String"
        decimals  = None
    else:  # N
        decimals  = round(math.log10(scale_factor)) if scale_factor > 1 else 0
        precision = _bbx_n_precision(size)
        sql_type  = f"DECIMAL({precision}, {decimals})"
        java_type = "BigDecimal" if decimals > 0 else "Long"

    return {
        "name":       name,
        "bbx_type":   f"{typ.upper()}({size}*={scale_factor})",
        "sql_type":   sql_type,
        "java_type":  java_type,
    }


def parse_schema_string(schema_str: str) -> list[dict]:
    """Split a BBx dim template string on commas and return parsed field list."""
    fields = []
    for token in schema_str.split(","):
        token = token.strip()
        if ":" in token:
            f = parse_field(token)
            if f:
                fields.append(f)
    return fields


def normalize_prefix(varname: str) -> str:
    """
    Derive the channel variable name from a schema variable name.
    e.g. icmstTemp$ -> icmst,  armst$ -> armst,  roomTemp$ -> room
    """
    name = re.sub(r"(?i)temp$", "", varname)
    return name.lower()

# ---------------------------------------------------------------------------
# File-level extraction
# ---------------------------------------------------------------------------

def extract_from_file(filepath: Path) -> tuple[list, dict]:
    """
    Returns:
      schemas      – list of (prefix, original_varname, [fields])
      open_map     – dict of {channel_lower: TABLE_UPPER} from open() calls
    """
    try:
        content = filepath.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return [], {}

    schemas: list[tuple[str, str, list]] = []
    for m in SCHEMA_ASSIGN_RE.finditer(content):
        varname    = m.group(1)
        schema_str = m.group(2)
        prefix     = normalize_prefix(varname)
        fields     = parse_schema_string(schema_str)
        if fields:
            schemas.append((prefix, varname, fields))

    open_map: dict[str, str] = {}
    for m in OPEN_RE.finditer(content):
        channel = m.group(1).lower()
        table   = m.group(2).upper()
        open_map[channel] = table

    return schemas, open_map

# ---------------------------------------------------------------------------
# Code generation
# ---------------------------------------------------------------------------

def to_camel_case(snake: str) -> str:
    parts = snake.lower().split("_")
    return parts[0] + "".join(p.title() for p in parts[1:])


def table_to_class(table: str) -> str:
    """ICMST -> Icmst, ARPRO -> Arpro, etc."""
    return table.replace("_", "").title()


def generate_sql(table: str, fields: list[dict]) -> str:
    lines = [f"-- -------------------------", f"-- Table: {table}", f"-- -------------------------",
             f"CREATE TABLE {table} ("]
    defs = []
    for i, f in enumerate(fields):
        pk = " PRIMARY KEY" if i == 0 else ""
        defs.append(f"    {f['name']:<40} {f['sql_type']}{pk}")
    lines.append(",\n".join(defs))
    lines.append(");\n")
    return "\n".join(lines)


def generate_java(table: str, fields: list[dict]) -> str:
    class_name = table_to_class(table)
    imports = set()
    field_lines = []
    for f in fields:
        if f["java_type"] == "BigDecimal":
            imports.add("import java.math.BigDecimal;")
        field_lines.append(f"    private {f['java_type']} {to_camel_case(f['name'])};")

    lines = []
    if imports:
        lines.extend(sorted(imports))
        lines.append("")
    lines.append(f"/** BBx table: {table} */")
    lines.append(f"public class {class_name} {{")
    lines.extend(field_lines)
    lines.append("}")
    return "\n".join(lines)

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Extract BBx schemas from .bbj source files.")
    parser.add_argument("path",
                        help="Root directory to scan for .bbj source files")
    parser.add_argument("--out", default=None,
                        help="Output directory for generated files (defaults to the script's directory)")
    args = parser.parse_args()

    script_dir = Path(__file__).parent
    root = Path(args.path)

    print(f"Scanning .bbj files under: {root}")
    bbj_files = list(root.rglob("*.bbj"))
    print(f"Found {len(bbj_files)} .bbj files\n")

    # ---- Pass 1: collect everything ----------------------------------------
    # global_open_map: channel prefix -> table name (aggregated across all files)
    global_open_map: dict[str, str] = {}
    all_file_data = []

    for f in bbj_files:
        schemas, open_map = extract_from_file(f)
        global_open_map.update(open_map)
        if schemas:
            all_file_data.append((f, schemas, open_map))

    # ---- Pass 2: correlate schema strings to table names --------------------
    # table -> list of field lists
    table_field_lists: dict[str, list[list[dict]]] = defaultdict(list)

    for filepath, schemas, file_open_map in all_file_data:
        # File-local open() mappings override the global ones
        effective_open_map = {**global_open_map, **file_open_map}

        for prefix, varname, fields in schemas:
            table = effective_open_map.get(prefix)
            if not table:
                # Fallback: derive table name from variable prefix (uppercased)
                table = prefix.upper()
            table_field_lists[table].append(fields)

    # ---- Pick the most complete schema per table ----------------------------
    final_schemas: dict[str, list[dict]] = {}
    for table, field_lists in table_field_lists.items():
        best = max(field_lists, key=len)
        final_schemas[table] = best

    # ---- Outputs ------------------------------------------------------------
    output_dir = Path(args.out) if args.out else script_dir / "output"
    output_dir.mkdir(parents=True, exist_ok=True)

    # JSON
    json_out = {
        table: {"table": table, "field_count": len(fields), "fields": fields}
        for table, fields in sorted(final_schemas.items())
    }
    json_path = output_dir / "schemas.json"
    json_path.write_text(json.dumps(json_out, indent=2), encoding="utf-8")
    print(f"Written: {json_path}")

    # SQL DDL
    sql_blocks = [
        "-- Auto-generated from BBx source files by extract_bbx_schemas.py\n"
    ]
    for table in sorted(final_schemas):
        sql_blocks.append(generate_sql(table, final_schemas[table]))
    sql_path = output_dir / "schemas.sql"
    sql_path.write_text("\n".join(sql_blocks), encoding="utf-8")
    print(f"Written: {sql_path}")

    # Java entities
    entities_dir = output_dir / "entities"
    entities_dir.mkdir(exist_ok=True)
    for table in sorted(final_schemas):
        java_src  = generate_java(table, final_schemas[table])
        class_name = table_to_class(table)
        entity_path = entities_dir / f"{class_name}.java"
        entity_path.write_text(java_src, encoding="utf-8")
    print(f"Written {len(final_schemas)} Java entity stubs to: {entities_dir}")

    # Summary
    print(f"\n{'='*55}")
    print(f"{'TABLE':<20} {'FIELDS':>6}  SOURCE")
    print(f"{'='*55}")
    for table in sorted(final_schemas):
        fields = final_schemas[table]
        print(f"{table:<20} {len(fields):>6}  {table_to_class(table)}.java")
    print(f"{'='*55}")
    print(f"Total: {len(final_schemas)} tables\n")


if __name__ == "__main__":
    main()
