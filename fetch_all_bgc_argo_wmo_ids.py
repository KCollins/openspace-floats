#!/usr/bin/env python3
"""
Fetch the complete list of BGC-Argo WMO float IDs from the official
Ifremer GDAC Synthetic Profile index (argo_synthetic-profile_index.txt)
and write them to floats.txt for generate_argo_fleet_visualizer.py.
"""

import argparse
import gzip
from pathlib import Path
import ssl
import urllib.request
import pandas as pd


GDAC_SYNTHETIC_INDEX_URLS = [
    "https://data-argo.ifremer.fr/argo_synthetic-profile_index.txt.gz",
    "https://usgodae.org/ftp/outgoing/argo/argo_synthetic-profile_index.txt.gz",
]


def get_ssl_context() -> ssl.SSLContext:
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx


def fetch_bgc_floats(
    output_path: Path,
    active_since: str | None = None,
    require_sensors: list[str] | None = None,
    limit: int | None = None,
) -> None:
    print("Downloading official GDAC BGC-Argo Synthetic Profile Index...", flush=True)
    ctx = get_ssl_context()
    raw_bytes = None
    used_url = None

    for url in GDAC_SYNTHETIC_INDEX_URLS:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "OpenSpaceBGCList/1.0"})
            with urllib.request.urlopen(req, timeout=60, context=ctx) as resp:
                raw_bytes = resp.read()
                used_url = url
                break
        except Exception as e:
            print(f"  [WARN] Mirror failed ({url}): {e}", flush=True)

    if raw_bytes is None:
        raise RuntimeError("Could not download argo_synthetic-profile_index.txt.gz from GDAC mirrors.")

    print(f"Parsing index from {used_url}...", flush=True)
    text_data = gzip.decompress(raw_bytes).decode("utf-8", errors="replace")

    # Skip '#' comment header lines and parse CSV
    lines = [ln for ln in text_data.splitlines() if not ln.startswith("#") and ln.strip()]
    from io import StringIO
    df = pd.read_csv(StringIO("\n".join(lines)))

    # Extract WMO ID from 'file' column (e.g., "aoml/5904663/profiles/SD5904663_001.nc")
    df["wmo_id"] = df["file"].astype(str).str.split("/").str[1].str.strip()
    df["date_str"] = df["date"].astype(str).str.slice(0, 8)
    df["parameters"] = df["parameters"].fillna("").astype(str)

    if active_since:
        cutoff = active_since.replace("-", "")
        df = df[df["date_str"] >= cutoff]

    if require_sensors:
        for sensor in require_sensors:
            s_upper = sensor.strip().upper()
            df = df[df["parameters"].str.contains(rf"\b{s_upper}\b", regex=True)]

    # Aggregate per float: latest profile date and union of all BGC parameters
    grouped = (
        df.groupby("wmo_id", as_index=False)
        .agg(
            latest_date=("date_str", "max"),
            n_profiles=("file", "count"),
            sample_params=("parameters", "last"),
        )
        .sort_values("latest_date", ascending=False)
    )

    if limit and limit > 0:
        grouped = grouped.head(limit)

    header_lines = [
        "# Global BGC-Argo Float WMO IDs (sourced from Ifremer GDAC synthetic-profile index)",
        f"# Total floats: {len(grouped)}",
    ]
    if active_since:
        header_lines.append(f"# Filter: active since {active_since}")
    if require_sensors:
        header_lines.append(f"# Filter: required sensors = {', '.join(require_sensors)}")
    header_lines.append("# Format: WMO_ID  # latest_date | profiles | sensors")
    header_lines.append("")

    body_lines = [
        f"{row.wmo_id}  # {row.latest_date} | {row.n_profiles} profs | {row.sample_params}"
        for row in grouped.itertuples(index=False)
    ]

    output_path.write_text("\n".join(header_lines + body_lines) + "\n", encoding="utf-8")
    print(f"Wrote {len(grouped):,} BGC-Argo WMO IDs to {output_path.resolve()}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Generate floats.txt containing all official BGC-Argo WMO float IDs from GDAC."
    )
    parser.add_argument(
        "-o", "--output", type=Path, default=Path("floats.txt"),
        help="Output file path (default: floats.txt)"
    )
    parser.add_argument(
        "--active-since", type=str, default=None,
        help="Only include floats with profiles on or after YYYY-MM-DD (e.g. 2025-01-01)"
    )
    parser.add_argument(
        "--sensors", type=str, default=None,
        help="Comma-separated required BGC sensors (e.g. DOXY,CHLA,NITRATE,PH_IN_SITU_TOTAL)"
    )
    parser.add_argument(
        "--limit", type=int, default=None,
        help="Optional cap on number of most-recently-active floats to write"
    )
    args = parser.parse_args()

    sensors_list = [s.strip() for s in args.sensors.split(",") if s.strip()] if args.sensors else None
    fetch_bgc_floats(
        output_path=args.output,
        active_since=args.active_since,
        require_sensors=sensors_list,
        limit=args.limit,
    )


if __name__ == "__main__":
    main()