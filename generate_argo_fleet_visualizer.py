#!/usr/bin/env python3
"""
Generate crash-free, GPU-accelerated global/multi-float OpenSpace v0.22.0
visualizations from a list of Argo / BGC-Argo WMO IDs (--input floats.txt):
  1. Downloads authentic GDAC Trajectory (_Dtraj.nc/_Rtraj.nc) and Bio-Profile
     (_Sprof.nc, when available) NetCDF files in parallel (thread-safe I/O).
  2. Parses HDF5/NetCDF files sequentially on the main thread (eliminates
     libhdf5 / netCDF4 multi-thread segfaults).
  3. Computes UNESCO geometric depth (m) and geodesic 3D speed (cm/s) at every
     telemetry step, plus merges core & BGC variables (Temperature, Salinity,
     Oxygen, Chlorophyll-a, Nitrate, pH, Optical Backscatter BBP700/532/470 +
     Unified BBP, PAR, Downwelling Irradiance 380/412/490, CDOM, and Log10
     transforms for optical/bloom dynamic range) onto active profile legs.
  4. Buckets points into chronological time slices (default: 30-day bins) and
     wraps each slice in OpenSpace's native SceneGraphNode `TimeFrameInterval`
     (`Start = slice_start`, `End = "2099-01-01T00:00:00.00Z"`), with
     `UseAdditiveBlending = false` at the Renderable root to prevent white
     bloom clipping and dim translucent gray (`alpha = 0.25`) for NoData.
  5. Creates an invisible single-point `Argo_Fleet_Controller` proxy node so
     you can adjust any RenderablePointCloud slider in OpenSpace's Scene GUI
     and click `/Argo Fleet/Sync/Sync All Slices to Controller` (or drive
     `Scene.Argo_Slice_*` directly via MIDI-mapped `openspace.setPropertyValue`).
"""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import ssl
import sys
import urllib.parse
import urllib.request
import numpy as np
import pandas as pd

try:
    from tqdm import tqdm as _tqdm
    _HAS_TQDM = True
except ImportError:
    _tqdm = None
    _HAS_TQDM = False

# Exact WGS84 ellipsoid constants matching OpenSpace Earth GlobeBrowsing
WGS84_A = 6378137.0                               # Semi-major axis (m)
WGS84_B = 6356752.314245                          # Semi-minor axis (m)
WGS84_E2 = 1.0 - (WGS84_B ** 2) / (WGS84_A ** 2)  # First eccentricity squared

ARGO_EPOCH = pd.Timestamp("1950-01-01T00:00:00Z")

# (csv_column, human_label, default_vmin, default_vmax)
# Linear ranges are tuned for upper-ocean / surface-bloom visibility;
# Log10_* variants expose full water-column dynamic range.
SCALAR_SPECS = [
    ("Velocity_cms",        "Velocity (cm/s)",                  0.0,    40.0),
    ("Depth_m",             "Depth (m)",                        0.0,  2000.0),
    ("Temperature_C",       "Temperature (C)",                 -2.0,    28.0),
    ("Salinity_PSU",        "Salinity (PSU)",                  33.0,    37.0),
    ("Oxygen_umolkg",       "Dissolved Oxygen (umol/kg)",      50.0,   350.0),
    ("Chlorophyll_mgm3",    "Chlorophyll-a (mg/m3)",            0.0,     2.5),
    ("Log10_Chlorophyll",   "Log10 Chlorophyll-a (mg/m3)",     -2.0,     0.8),
    ("Nitrate_umolkg",      "Nitrate (umol/kg)",                0.0,    35.0),
    ("pH",                  "pH (Total)",                       7.6,     8.2),
    ("BBP_Unified_m1",      "Backscatter Unified 700nm (1/m)",  0.0002,  0.0045),
    ("Log10_BBP_Unified",   "Log10 Backscatter Unified (1/m)", -3.8,    -2.0),
    ("BBP700_m1",           "Backscatter BBP700 (1/m)",         0.0002,  0.0045),
    ("Log10_BBP700",        "Log10 Backscatter BBP700 (1/m)",  -3.8,    -2.0),
    ("BBP532_m1",           "Backscatter BBP532 (1/m)",         0.0003,  0.0060),
    ("BBP470_m1",           "Backscatter BBP470 (1/m)",         0.0003,  0.0070),
    ("PAR_umolm2s",         "PAR (umol photons/m2/s)",          0.0,   400.0),
    ("Log10_PAR",           "Log10 PAR (umol photons/m2/s)",   -1.0,     3.2),
    ("Irradiance490_Wm2nm", "Downwelling Irrad 490nm (W/m2/nm)", 0.0,   0.50),
    ("Log10_Irradiance490", "Log10 Irrad 490nm (W/m2/nm)",     -3.5,     0.1),
    ("Irradiance412_Wm2nm", "Downwelling Irrad 412nm (W/m2/nm)", 0.0,   0.45),
    ("Irradiance380_Wm2nm", "Downwelling Irrad 380nm (W/m2/nm)", 0.0,   0.35),
    ("CDOM_ppb",            "CDOM Fluorescence (ppb QSE)",      0.0,     5.0),
]

SPROF_INTERP_COLS = [
    "Temperature_C",
    "Salinity_PSU",
    "Oxygen_umolkg",
    "Chlorophyll_mgm3",
    "Nitrate_umolkg",
    "pH",
    "BBP700_m1",
    "BBP532_m1",
    "BBP470_m1",
    "BBP_Unified_m1",
    "PAR_umolm2s",
    "Irradiance490_Wm2nm",
    "Irradiance412_Wm2nm",
    "Irradiance380_Wm2nm",
    "CDOM_ppb",
]


def log(msg: str) -> None:
    if _HAS_TQDM and _tqdm is not None:
        _tqdm.write(msg)
    else:
        sys.stdout.write("\r\033[K" + msg + "\n")
        sys.stdout.flush()


def progress_iter(iterable, total: int, desc: str = "", unit: str = "float"):
    """Visual console progress bar showing completed, total, and remaining counts."""
    if _HAS_TQDM and _tqdm is not None:
        yield from _tqdm(
            iterable,
            total=total,
            desc=desc,
            unit=unit,
            dynamic_ncols=True,
            bar_format="{desc}: |{bar:28}| {n_fmt}/{total_fmt} {unit}s ({percentage:3.0f}%) [{elapsed}<{remaining}]",
        )
        return

    width = 28

    def _render(done: int) -> None:
        rem = max(0, total - done)
        frac = (done / total) if total > 0 else 1.0
        filled = int(round(width * frac))
        bar = "█" * filled + "░" * (width - filled)
        pct = frac * 100.0
        sys.stdout.write(
            f"\r\033[K{desc}: |{bar}| {done}/{total} {unit}s ({pct:3.0f}%, {rem} remaining)"
        )
        sys.stdout.flush()

    _render(0)
    completed = 0
    for item in iterable:
        yield item
        completed += 1
        _render(completed)
    sys.stdout.write("\n")
    sys.stdout.flush()


def parse_wmo_inputs(floats_arg: str | None, input_file: Path | None) -> list[str]:
    """Parse WMO float IDs from --input file and/or --floats CLI flag."""
    wmos: list[str] = []
    if input_file is not None:
        if not input_file.exists():
            raise FileNotFoundError(f"Input float list not found: {input_file.resolve()}")
        for raw_line in input_file.read_text(encoding="utf-8").splitlines():
            clean = raw_line.split("#", 1)[0].strip()
            if not clean:
                continue
            for tok in clean.replace(";", ",").split(","):
                if tok.strip():
                    wmos.append(tok.strip())
    if floats_arg:
        for tok in floats_arg.split(","):
            if tok.strip():
                wmos.append(tok.strip())
    return list(dict.fromkeys(wmos))


def get_ssl_context() -> ssl.SSLContext:
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx


def pressure_dbar_to_depth_m(pres_dbar: np.ndarray, lat_deg: np.ndarray) -> np.ndarray:
    """UNESCO / Fofonoff & Millard (1983) sea pressure (dbar) -> geometric depth (m)."""
    p = np.maximum(np.asarray(pres_dbar, dtype=float), 0.0)
    sin_lat = np.sin(np.radians(np.asarray(lat_deg, dtype=float)))
    sin2 = sin_lat ** 2
    g = 9.780318 * (1.0 + (5.2788e-3 + 2.36e-5 * sin2) * sin2) + 1.092e-6 * p
    x = (((-1.82e-15 * p + 2.279e-10) * p - 2.2512e-5) * p + 9.72659) * p
    return x / g


def haversine_m(lat1: np.ndarray, lon1: np.ndarray, lat2: np.ndarray, lon2: np.ndarray) -> np.ndarray:
    """Vectorized great-circle distance in meters between consecutive (lat, lon) pairs."""
    r = 6371008.8
    phi1, phi2 = np.radians(lat1), np.radians(lat2)
    dphi = phi2 - phi1
    dlambda = np.radians(lon2 - lon1)
    a = np.sin(dphi / 2.0) ** 2 + np.cos(phi1) * np.cos(phi2) * (np.sin(dlambda / 2.0) ** 2)
    return 2.0 * r * np.arcsin(np.minimum(1.0, np.sqrt(a)))


def geodetic_to_ecef_wgs84_emphasized(
    lat_deg: np.ndarray,
    lon_deg: np.ndarray,
    depth_m: np.ndarray,
    vertical_emphasis: float = 10.0,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Convert (lat, lon, depth) directly into global WGS84 ECEF meters with radial
    vertical emphasis along each point's local ellipsoidal normal.
    """
    alt_m = -np.maximum(depth_m, 0.0) * vertical_emphasis
    lat = np.radians(lat_deg)
    lon = np.radians(lon_deg)
    sin_lat = np.sin(lat)
    cos_lat = np.cos(lat)

    N = WGS84_A / np.sqrt(1.0 - WGS84_E2 * (sin_lat ** 2))
    x = (N + alt_m) * cos_lat * np.cos(lon)
    y = (N + alt_m) * cos_lat * np.sin(lon)
    z = (N * (1.0 - WGS84_E2) + alt_m) * sin_lat
    return x, y, z


def _resolve_float_dac(wmo_id: str, timeout: int = 20) -> str:
    url = f"https://argovis-api.colorado.edu/argo?platform={urllib.parse.quote(wmo_id)}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "OpenSpaceFleetGen/2.9", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout, context=get_ssl_context()) as resp:
        profiles = json.loads(resp.read().decode("utf-8"))
    for prof in profiles or []:
        if prof.get("data_center"):
            return str(prof["data_center"]).strip().lower()
    return "aoml"


def download_gdac_files(wmo_id: str, data_dir: Path, refresh: bool = False) -> tuple[Path, Path | None]:
    """Download <wmo>_Dtraj.nc (or _Rtraj.nc) and optional <wmo>_Sprof.nc from Ifremer GDAC."""
    traj_path = None
    for suffix in ("Dtraj", "Rtraj"):
        cached = data_dir / f"{wmo_id}_{suffix}.nc"
        if cached.exists() and not refresh:
            traj_path = cached
            break

    sprof_cached = data_dir / f"{wmo_id}_Sprof.nc"
    sprof_path = sprof_cached if (sprof_cached.exists() and not refresh) else None

    if traj_path is not None and sprof_path is not None:
        return traj_path, sprof_path

    try:
        dac = _resolve_float_dac(wmo_id)
    except Exception:
        dac = "aoml"

    candidate_dacs = list(dict.fromkeys([
        dac, "aoml", "coriolis", "csiro", "bodc", "jma", "incois", "kma", "meds", "nmdis"
    ]))

    ctx = get_ssl_context()
    resolved_dac = None

    if traj_path is None:
        for d in candidate_dacs:
            for suffix in ("Dtraj", "Rtraj"):
                nc_name = f"{wmo_id}_{suffix}.nc"
                url = f"https://data-argo.ifremer.fr/dac/{d}/{wmo_id}/{nc_name}"
                dest = data_dir / nc_name
                try:
                    req = urllib.request.Request(url, headers={"User-Agent": "OpenSpaceFleetGen/2.9"})
                    with urllib.request.urlopen(req, timeout=45, context=ctx) as resp:
                        dest.write_bytes(resp.read())
                        traj_path = dest
                        resolved_dac = d
                        break
                except Exception:
                    continue
            if traj_path is not None:
                break

    if traj_path is None:
        raise RuntimeError(f"Could not find _Dtraj.nc or _Rtraj.nc on GDAC for WMO {wmo_id}")

    if sprof_path is None:
        search_dacs = [resolved_dac] if resolved_dac else candidate_dacs
        for d in search_dacs:
            url = f"https://data-argo.ifremer.fr/dac/{d}/{wmo_id}/{wmo_id}_Sprof.nc"
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "OpenSpaceFleetGen/2.9"})
                with urllib.request.urlopen(req, timeout=45, context=ctx) as resp:
                    sprof_cached.write_bytes(resp.read())
                    sprof_path = sprof_cached
                    break
            except Exception:
                continue

    return traj_path, sprof_path


def _read_nc_vars(nc_path: Path, wanted: list[str]) -> dict[str, np.ndarray]:
    """Read NetCDF variables on the main thread (avoids libhdf5 thread-safety segfaults)."""
    try:
        import netCDF4 as nc
        with nc.Dataset(nc_path, "r") as ds:
            out = {}
            for var in wanted:
                if var in ds.variables:
                    arr = ds.variables[var][:]
                    if np.ma.isMaskedArray(arr):
                        fill = np.nan if arr.dtype.kind in "fc" else -1
                        arr = arr.filled(fill)
                    out[var] = np.asarray(arr)
            return out
    except ImportError:
        pass

    try:
        import xarray as xr
        with xr.open_dataset(nc_path, decode_times=False, mask_and_scale=True) as ds:
            return {var: ds[var].to_numpy() for var in wanted if var in ds.variables}
    except ImportError:
        pass

    from scipy.io import netcdf_file
    with netcdf_file(str(nc_path), "r", mmap=False) as ds:
        out = {}
        for var in wanted:
            if var in ds.variables:
                v = ds.variables[var]
                arr = v.data.copy()
                fill = getattr(v, "_FillValue", None)
                if fill is not None and arr.dtype.kind in "fc":
                    arr = np.where(arr == fill, np.nan, arr)
                out[var] = arr
        return out


def _safe_log10(arr: np.ndarray, min_positive: float = 1e-6) -> np.ndarray:
    """Compute base-10 logarithm for strictly positive finite values; else NaN."""
    vals = np.asarray(arr, dtype=float)
    out = np.full(vals.shape, np.nan, dtype=float)
    mask = np.isfinite(vals) & (vals > min_positive)
    out[mask] = np.log10(vals[mask])
    return out


def _extract_sprof_lookup(sprof_path: Path | None) -> pd.DataFrame | None:
    """Extract core & BGC variables (including BBP wavelengths, PAR, Irradiance, CDOM) from _Sprof.nc."""
    if sprof_path is None or not sprof_path.exists():
        return None

    base_vars = [
        "PRES",
        "TEMP",
        "PSAL",
        "DOXY",
        "CHLA",
        "NITRATE",
        "PH_IN_SITU_TOTAL",
        "BBP700",
        "BBP532",
        "BBP470",
        "DOWNWELLING_PAR",
        "DOWN_IRRADIANCE490",
        "DOWN_IRRADIANCE412",
        "DOWN_IRRADIANCE380",
        "CDOM",
    ]
    wanted = ["CYCLE_NUMBER"] + [name for b in base_vars for name in (b, f"{b}_ADJUSTED")]
    v = _read_nc_vars(sprof_path, wanted)
    if "CYCLE_NUMBER" not in v or "PRES" not in v:
        return None

    cycles = v["CYCLE_NUMBER"]
    n_prof, n_levels = v["PRES"].shape

    def best_2d(base: str) -> np.ndarray:
        raw = v[base].astype(float) if base in v else np.full((n_prof, n_levels), np.nan)
        adj_name = f"{base}_ADJUSTED"
        if adj_name in v:
            adj = v[adj_name].astype(float)
            raw = np.where(np.isfinite(adj) & (np.abs(adj) < 90000), adj, raw)
        return np.where(np.isfinite(raw) & (np.abs(raw) < 90000), raw, np.nan)

    pres_2d = best_2d("PRES")
    temp_2d = best_2d("TEMP")
    psal_2d = best_2d("PSAL")
    doxy_2d = best_2d("DOXY")
    chla_2d = best_2d("CHLA")
    nitr_2d = best_2d("NITRATE")
    ph_2d = best_2d("PH_IN_SITU_TOTAL")

    bbp700_2d = best_2d("BBP700")
    bbp532_2d = best_2d("BBP532")
    bbp470_2d = best_2d("BBP470")
    # Spectral power-law normalization (slope eta = 1.0) to equivalent 700 nm BBP
    bbp_unified_2d = np.where(
        np.isfinite(bbp700_2d),
        bbp700_2d,
        np.where(
            np.isfinite(bbp532_2d),
            bbp532_2d * (532.0 / 700.0),
            np.where(np.isfinite(bbp470_2d), bbp470_2d * (470.0 / 700.0), np.nan),
        ),
    )

    par_2d = best_2d("DOWNWELLING_PAR")
    irr490_2d = best_2d("DOWN_IRRADIANCE490")
    irr412_2d = best_2d("DOWN_IRRADIANCE412")
    irr380_2d = best_2d("DOWN_IRRADIANCE380")
    cdom_2d = best_2d("CDOM")

    cyc_2d = np.repeat(cycles[:, None], n_levels, axis=1)
    valid = np.isfinite(pres_2d) & (pres_2d >= 0) & (cyc_2d >= 1)

    df = pd.DataFrame({
        "cycle": cyc_2d[valid].astype(int),
        "pres": pres_2d[valid],
        "Temperature_C": temp_2d[valid],
        "Salinity_PSU": psal_2d[valid],
        "Oxygen_umolkg": doxy_2d[valid],
        "Chlorophyll_mgm3": chla_2d[valid],
        "Nitrate_umolkg": nitr_2d[valid],
        "pH": ph_2d[valid],
        "BBP700_m1": bbp700_2d[valid],
        "BBP532_m1": bbp532_2d[valid],
        "BBP470_m1": bbp470_2d[valid],
        "BBP_Unified_m1": bbp_unified_2d[valid],
        "PAR_umolm2s": par_2d[valid],
        "Irradiance490_Wm2nm": irr490_2d[valid],
        "Irradiance412_Wm2nm": irr412_2d[valid],
        "Irradiance380_Wm2nm": irr380_2d[valid],
        "CDOM_ppb": cdom_2d[valid],
    })
    return df.sort_values(["cycle", "pres"]).reset_index(drop=True)


def _extrema_preserving_downsample(df: pd.DataFrame, max_points: int) -> pd.DataFrame:
    n = len(df)
    if max_points <= 0 or n <= max_points:
        return df

    depth = df["Depth_m"].to_numpy()
    must_keep = np.zeros(n, dtype=bool)
    must_keep[0] = True
    must_keep[-1] = True
    must_keep |= (depth <= 5.0)

    d_prev = np.diff(depth, prepend=depth[0])
    d_next = np.diff(depth, append=depth[-1])
    is_extremum = ((d_prev >= 0) & (d_next <= 0) & (np.abs(d_prev) + np.abs(d_next) > 20.0)) | (
        (d_prev <= 0) & (d_next >= 0) & (np.abs(d_prev) + np.abs(d_next) > 20.0)
    )
    must_keep |= is_extremum
    must_keep |= (np.abs(d_prev) > 25.0) | (np.abs(d_next) > 25.0)

    kept = np.where(must_keep)[0]
    budget = max_points - len(kept)
    if budget > 0:
        unselected = np.where(~must_keep)[0]
        if len(unselected) > 0:
            filler = unselected[np.linspace(0, len(unselected) - 1, min(budget, len(unselected)), dtype=int)]
            kept = np.unique(np.concatenate([kept, filler]))

    return df.iloc[kept].reset_index(drop=True)


def parse_and_project_float(
    wmo_id: str,
    traj_path: Path,
    sprof_path: Path | None,
    vertical_emphasis: float,
    max_points_per_float: int,
    surface_clearance_m: float = 1.0,
) -> pd.DataFrame:
    """Parse NetCDF telemetry on the main thread, compute velocity & BGC, and project to ECEF."""
    v = _read_nc_vars(
        traj_path,
        ["JULD", "PRES", "PRES_ADJUSTED", "LATITUDE", "LONGITUDE", "CYCLE_NUMBER", "MEASUREMENT_CODE"],
    )
    if "JULD" not in v:
        raise ValueError(f"{traj_path.name} missing JULD")

    juld = v["JULD"].astype(float)
    n = len(juld)
    pres_raw = v["PRES"].astype(float) if "PRES" in v else np.full(n, np.nan)
    if "PRES_ADJUSTED" in v:
        pres_adj = v["PRES_ADJUSTED"].astype(float)
        pres = np.where(np.isfinite(pres_adj) & (np.abs(pres_adj) < 12000), pres_adj, pres_raw)
    else:
        pres = pres_raw

    lat = v["LATITUDE"].astype(float) if "LATITUDE" in v else np.full(n, np.nan)
    lon = v["LONGITUDE"].astype(float) if "LONGITUDE" in v else np.full(n, np.nan)
    cycle = v["CYCLE_NUMBER"].astype(int) if "CYCLE_NUMBER" in v else np.ones(n, dtype=int)
    mcode = v["MEASUREMENT_CODE"].astype(int) if "MEASUREMENT_CODE" in v else np.zeros(n, dtype=int)

    valid_time = np.isfinite(juld) & (juld > 0) & (juld < 90000) & (cycle >= 1)
    pres = np.where(np.isfinite(pres) & (pres > -10.0) & (pres < 12000.0), pres, np.nan)
    lat = np.where(np.isfinite(lat) & (np.abs(lat) <= 90.0), lat, np.nan)
    lon = np.where(np.isfinite(lon) & (np.abs(lon) <= 360.0), lon, np.nan)

    is_surface_fix = np.isfinite(lat) & np.isfinite(lon) & np.isnan(pres)
    pres = np.where(is_surface_fix, 0.0, pres)

    df = pd.DataFrame({
        "juld": juld[valid_time],
        "pres": pres[valid_time],
        "lat": lat[valid_time],
        "lon": lon[valid_time],
        "cycle": cycle[valid_time],
        "mcode": mcode[valid_time],
    }).sort_values("juld").reset_index(drop=True)

    valid_gps = df["lat"].notna() & df["lon"].notna()
    if valid_gps.sum() < 2:
        raise ValueError(f"Fewer than 2 valid GPS fixes in {traj_path.name}")

    lon_unwrapped = df["lon"].to_numpy(copy=True)
    gps_idx = np.where(valid_gps.to_numpy())[0]
    lon_unwrapped[gps_idx] = np.degrees(np.unwrap(np.radians(lon_unwrapped[gps_idx])))
    df["lon_unwrapped"] = lon_unwrapped

    df = df.set_index("juld")
    df["lat"] = df["lat"].interpolate(method="index", limit_direction="both")
    df["lon_unwrapped"] = df["lon_unwrapped"].interpolate(method="index", limit_direction="both")
    df = df.reset_index()
    df["lon"] = ((df["lon_unwrapped"] + 180.0) % 360.0) - 180.0

    df = df.dropna(subset=["pres", "lat", "lon"]).copy()
    df["pres"] = np.clip(df["pres"], 0.0, None)
    df["datetime"] = ARGO_EPOCH + pd.to_timedelta(df["juld"], unit="D")
    df = df.sort_values("datetime").drop_duplicates(subset=["datetime"]).reset_index(drop=True)

    raw_depth = pressure_dbar_to_depth_m(df["pres"].to_numpy(), df["lat"].to_numpy())
    df["Depth_m"] = np.maximum(raw_depth, surface_clearance_m)
    df = _extrema_preserving_downsample(df, max_points=max_points_per_float)

    lat_arr = df["lat"].to_numpy()
    lon_arr = df["lon"].to_numpy()
    dep_arr = df["Depth_m"].to_numpy()
    t_sec = (df["datetime"] - pd.Timestamp("1970-01-01T00:00:00Z")).dt.total_seconds().to_numpy()

    if len(df) >= 2:
        dh = haversine_m(lat_arr[:-1], lon_arr[:-1], lat_arr[1:], lon_arr[1:])
        dz = np.abs(np.diff(dep_arr))
        dt = np.maximum(np.diff(t_sec), 1.0)
        seg_speed_cms = (np.sqrt(dh ** 2 + dz ** 2) / dt) * 100.0
        seg_speed_cms = np.clip(seg_speed_cms, 0.0, 250.0)
        df["Velocity_cms"] = np.concatenate([[seg_speed_cms[0]], seg_speed_cms])
    else:
        df["Velocity_cms"] = 0.0

    for col in SPROF_INTERP_COLS:
        df[col] = np.nan

    sprof_df = _extract_sprof_lookup(sprof_path)
    if sprof_df is not None and not sprof_df.empty:
        d_depth = np.diff(dep_arr, prepend=dep_arr[0])
        is_profile_leg = (d_depth < -2.0) | (dep_arr <= 15.0)

        for cyc_num, cyc_grp in df[is_profile_leg].groupby("cycle"):
            sp_cyc = sprof_df[sprof_df["cycle"] == cyc_num]
            if sp_cyc.empty:
                continue
            sp_pres = sp_cyc["pres"].to_numpy()
            traj_pres = cyc_grp["pres"].to_numpy()
            idx_hits = cyc_grp.index.to_numpy()

            for col in SPROF_INTERP_COLS:
                vals = sp_cyc[col].to_numpy()
                valid_v = np.isfinite(vals)
                if valid_v.sum() >= 2:
                    df.loc[idx_hits, col] = np.interp(
                        traj_pres, sp_pres[valid_v], vals[valid_v], left=np.nan, right=np.nan
                    )

    # Derived Log10 optical/bio channels for full-water-column dynamic range
    df["Log10_Chlorophyll"] = _safe_log10(df["Chlorophyll_mgm3"].to_numpy(), min_positive=1e-4)
    df["Log10_BBP_Unified"] = _safe_log10(df["BBP_Unified_m1"].to_numpy(), min_positive=1e-6)
    df["Log10_BBP700"] = _safe_log10(df["BBP700_m1"].to_numpy(), min_positive=1e-6)
    df["Log10_PAR"] = _safe_log10(df["PAR_umolm2s"].to_numpy(), min_positive=1e-3)
    df["Log10_Irradiance490"] = _safe_log10(df["Irradiance490_Wm2nm"].to_numpy(), min_positive=1e-6)

    x, y, z = geodetic_to_ecef_wgs84_emphasized(
        df["lat"].to_numpy(),
        df["lon"].to_numpy(),
        df["Depth_m"].to_numpy(),
        vertical_emphasis=vertical_emphasis,
    )
    df["X"] = x
    df["Y"] = y
    df["Z"] = z
    df["wmo_id"] = wmo_id
    return df


def write_colormap_file(output_dir: Path) -> Path:
    """Write a perceptually uniform oceanographic colormap in OpenSpace .cmap format."""
    stops = [
        (0.18995, 0.07176, 0.23217, 1.0),
        (0.25107, 0.25237, 0.63374, 1.0),
        (0.19659, 0.49401, 0.75657, 1.0),
        (0.11650, 0.72793, 0.63689, 1.0),
        (0.47750, 0.88914, 0.37123, 1.0),
        (0.87079, 0.87885, 0.14193, 1.0),
        (0.99324, 0.60616, 0.11404, 1.0),
        (0.89203, 0.25862, 0.04558, 1.0),
        (0.47960, 0.01583, 0.01055, 1.0),
    ]
    lines = [str(len(stops))]
    for r, g, b, a in stops:
        lines.append(f"{r:.5f} {g:.5f} {b:.5f} {a:.2f}")
    cmap_path = output_dir / "argo_ocean_colormap.cmap"
    cmap_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return cmap_path


def write_controller_proxy_csv(output_dir: Path) -> Path:
    """
    Write a tiny single-point CSV at Earth's center (0, 0, 0) for the invisible
    `Argo_Fleet_Controller` SceneGraphNode so it exposes all native
    RenderablePointCloud sliders without rendering any extra dot on screen.
    """
    export_cols = ["X", "Y", "Z", "wmo_id", "cycle"] + [spec[0] for spec in SCALAR_SPECS]
    row = {c: 0.0 for c in export_cols}
    row["wmo_id"] = "0000000"
    row["cycle"] = 1
    for col_key, _, vmin, vmax in SCALAR_SPECS:
        row[col_key] = 0.5 * (vmin + vmax)
    proxy_path = output_dir / "argo_controller_proxy.csv"
    pd.DataFrame([row])[export_cols].to_csv(proxy_path, index=False, float_format="%.6g")
    return proxy_path


def write_time_slice_csvs(
    slices_dir: Path,
    combined_df: pd.DataFrame,
    slice_days: int = 30,
) -> list[tuple[str, str, str]]:
    """
    Partition breadcrumbs into chronological bins of `slice_days` and write one
    CSV per bin. Returns list of (slice_id, rel_csv_path, iso_start_time).
    """
    slices_dir.mkdir(parents=True, exist_ok=True)
    for old in slices_dir.glob("*.csv"):
        old.unlink()

    export_cols = ["X", "Y", "Z", "wmo_id", "cycle"] + [spec[0] for spec in SCALAR_SPECS]

    df_sorted = combined_df.sort_values("datetime").reset_index(drop=True)
    freq = f"{max(1, slice_days)}D"
    df_sorted["bin_start"] = df_sorted["datetime"].dt.floor(freq)

    slice_entries: list[tuple[str, str, str]] = []
    for idx, (bin_ts, grp) in enumerate(df_sorted.groupby("bin_start", sort=True)):
        if grp.empty:
            continue
        label = bin_ts.strftime("%Y_%m_%d")
        slice_id = f"Argo_Slice_{idx:04d}_{label}"
        csv_name = f"slice_{idx:04d}_{label}.csv"
        grp[export_cols].to_csv(slices_dir / csv_name, index=False, float_format="%.6g")
        iso_start = bin_ts.strftime("%Y-%m-%dT%H:%M:%S.00Z")
        slice_entries.append((slice_id, f"./slices/{csv_name}", iso_start))

    return slice_entries


def write_fleet_master_asset(
    output_dir: Path,
    cmap_filename: str,
    proxy_filename: str,
    vertical_emphasis: float,
    end_horizon_iso: str = "2099-01-01T00:00:00.00Z",
    ocean_asset_path: str | None = "scene/solarsystem/planets/earth/ocean/ocean_earth",
) -> Path:
    """
    Create Argo_Fleet_Master.asset with:
      - `UseAdditiveBlending = false` at the Renderable root (eliminates white
        additive saturation when tracks overlap)
      - Dim translucent gray `NoDataColor` (`{0.38, 0.40, 0.44, 0.25}`) +
        one-click toggle action (`argo.nodata.toggle`) to hide/show NoData dots
      - Invisible single-point `Argo_Fleet_Controller` SceneGraphNode exposing all
        native RenderablePointCloud sliders (ValueRange, Parameter, ScaleFactor,
        ScaleExponent, Opacity) + one-click `/Argo Fleet/Sync/Sync All Slices to Controller`
      - Wildcard `Scene.Argo_Slice_*` layout compatible with direct MIDI slider
        mapping (`openspace.setPropertyValue(...)`).
    """
    ocean_req = f'local oceanBathymetry = asset.require("{ocean_asset_path}")\n' if ocean_asset_path else ""
    ocean_exp = 'asset.export("oceanBathymetry", oceanBathymetry)\n' if ocean_asset_path else ""

    param_opts_lines = []
    for col_key, _, vmin, vmax in SCALAR_SPECS:
        param_opts_lines.append(f'                        {{ Key = "{col_key}", Range = {{ {vmin}, {vmax} }} }},')
    param_opts_block = "\n".join(param_opts_lines)

    master_lua = f"""local earthTransforms = asset.require("scene/solarsystem/planets/earth/globe")
{ocean_req}
local BATHYMETRY_MULT_PROP = "Scene.Earth.Renderable.Layers.HeightLayers.GEBCO_2026_Bathymetry_DEM.Settings.Multiplier"
local BAKED_EMPHASIS = {vertical_emphasis:.6f}
local COLORMAP_FILE = asset.resource("./{cmap_filename}")
local PROXY_CSV_FILE = asset.resource("./{proxy_filename}")
local END_HORIZON = "{end_horizon_iso}"
local BASE_SLICES_DIR = asset.resource("./slices")

local SHARED_PARAM_OPTIONS = {{
{param_opts_block}
}}

-- Invisible 1-point controller node at Earth center: adjust any slider here
-- (with Property Visibility = Everything), then click "Sync All Slices to Controller".
local controllerNode = {{
    Identifier = "Argo_Fleet_Controller",
    Parent = earthTransforms.Earth.Identifier,
    Renderable = {{
        Type = "RenderablePointCloud",
        File = PROXY_CSV_FILE,
        UseCaching = false,
        UseAdditiveBlending = false,
        DataMapping = {{
            X = "X",
            Y = "Y",
            Z = "Z"
        }},
        Coloring = {{
            ColorMapping = {{
                File = COLORMAP_FILE,
                ParameterOptions = SHARED_PARAM_OPTIONS,
                NoDataColor = {{ 0.38, 0.40, 0.44, 0.25 }},
                BelowRangeColor = {{ 0.18995, 0.07176, 0.23217, 0.85 }},
                AboveRangeColor = {{ 0.47960, 0.01583, 0.01055, 0.95 }}
            }}
        }},
        SizeSettings = {{
            ScaleExponent = 3.8,
            ScaleFactor = 2.0
        }},
        Opacity = 0.0
    }},
    GUI = {{
        Name = "Argo Fleet Master Controller (Adjust & Sync)",
        Path = "/Float Tracks/Global Argo Fleet",
        Focusable = false
    }}
}}

-- Auto-discover all generated CSV slices in ./slices/
local sliceFiles = openspace.walkDirectoryFiles(BASE_SLICES_DIR, false, true) or {{}}
table.sort(sliceFiles)

local sliceNodes = {{}}
for i, filepath in ipairs(sliceFiles) do
    local filename = filepath:match("([^/\\\\]+)$")
    local y, m, d = filename:match("slice_%d+_(%d%d%d%d)_(%d%d)_(%d%d)%.csv")
    if y and m and d then
        local sliceId = string.format("Argo_Slice_%04d_%s_%s_%s", i - 1, y, m, d)
        local isoStart = string.format("%s-%s-%sT00:00:00.00Z", y, m, d)
        sliceNodes[#sliceNodes + 1] = {{
            Identifier = sliceId,
            Parent = earthTransforms.Earth.Identifier,
            TimeFrame = {{
                Type = "TimeFrameInterval",
                Start = isoStart,
                End = END_HORIZON
            }},
            Renderable = {{
                Type = "RenderablePointCloud",
                File = filepath,
                UseCaching = false,
                UseAdditiveBlending = false,
                DataMapping = {{
                    X = "X",
                    Y = "Y",
                    Z = "Z"
                }},
                Coloring = {{
                    ColorMapping = {{
                        File = COLORMAP_FILE,
                        ParameterOptions = SHARED_PARAM_OPTIONS,
                        NoDataColor = {{ 0.38, 0.40, 0.44, 0.25 }},
                        BelowRangeColor = {{ 0.18995, 0.07176, 0.23217, 0.85 }},
                        AboveRangeColor = {{ 0.47960, 0.01583, 0.01055, 0.95 }}
                    }}
                }},
                SizeSettings = {{
                    ScaleExponent = 3.8,
                    ScaleFactor = 2.0
                }},
                Opacity = 0.80
            }},
            GUI = {{
                Name = sliceId,
                Path = "/Float Tracks/Global Argo Fleet/Time Slices",
                Focusable = false
            }}
        }}
    end
end

local SYNC_FROM_CONTROLLER_CMD = [[
    local ctrl = "Scene.Argo_Fleet_Controller.Renderable"
    local target = "Scene.Argo_Slice_*.Renderable"

    local function copyProp(subpath)
        if openspace.hasProperty(ctrl .. subpath) then
            local val = openspace.propertyValue(ctrl .. subpath)
            if val ~= nil then
                openspace.setPropertyValue(target .. subpath, val)
            end
        end
    end

    -- 1. Sync Colormap Parameter first (so it doesn't overwrite ValueRange afterward)
    copyProp(".Coloring.ColorMapping.Parameter")
    copyProp(".Coloring.ColorMapping.ColorParameter")
    copyProp(".ColorMapping.Parameter")

    -- 2. Sync ValueRange (Min/Max), NoData/Out-of-Range Colors, Size, Blending, Opacity
    copyProp(".Coloring.ColorMapping.ValueRange")
    copyProp(".ColorMapping.ValueRange")
    copyProp(".Coloring.ColorMapping.NoDataColor")
    copyProp(".Coloring.ColorMapping.BelowRangeColor")
    copyProp(".Coloring.ColorMapping.AboveRangeColor")
    copyProp(".SizeSettings.ScaleFactor")
    copyProp(".SizeSettings.ScaleExponent")
    copyProp(".ScaleFactor")
    copyProp(".UseAdditiveBlending")

    -- Only push Opacity if user raised the controller above 0.0 (otherwise keep 0.80)
    if openspace.hasProperty(ctrl .. ".Opacity") then
        local op = tonumber(openspace.propertyValue(ctrl .. ".Opacity"))
        if op and op > 0.001 then
            openspace.setPropertyValue(target .. ".Opacity", op)
        end
    end
]]

local SYNC_BATHYMAP_CMD = string.format([[
    local bathyProp = %q
    if not openspace.hasProperty(bathyProp) then
        openspace.printError("Bathymetry multiplier property not found: " .. bathyProp)
        return
    end
    local targetM = tonumber(openspace.propertyValue(bathyProp))
    if not targetM then return end
    local bakedM = %.6f
    local rEarth = 6371000.0
    local dRef = 1000.0
    local s = (rEarth - targetM * dRef) / (rEarth - bakedM * dRef)
    openspace.setPropertyValue("Scene.Argo_Slice_*.Scale.Scale", s)
]], BATHYMETRY_MULT_PROP, BAKED_EMPHASIS)

local COLOR_ACTIONS = {{
    {{ id = "argo.color.velocity",       name = "Color By: Velocity (cm/s)",                param = "Velocity_cms" }},
    {{ id = "argo.color.depth",          name = "Color By: Depth (m)",                      param = "Depth_m" }},
    {{ id = "argo.color.temperature",    name = "Color By: Temperature (C)",                param = "Temperature_C" }},
    {{ id = "argo.color.salinity",       name = "Color By: Salinity (PSU)",                 param = "Salinity_PSU" }},
    {{ id = "argo.color.oxygen",         name = "Color By: Dissolved Oxygen",               param = "Oxygen_umolkg" }},
    {{ id = "argo.color.chlorophyll",    name = "Color By: Chlorophyll-a (Surface Bloom)",  param = "Chlorophyll_mgm3" }},
    {{ id = "argo.color.nitrate",        name = "Color By: Nitrate",                        param = "Nitrate_umolkg" }},
    {{ id = "argo.color.ph",             name = "Color By: pH (Total)",                     param = "pH" }},
    {{ id = "argo.color.bbp_unified",    name = "Color By: Backscatter Unified 700nm",      param = "BBP_Unified_m1" }},
    {{ id = "argo.color.bbp700",         name = "Color By: Backscatter BBP700 (700 nm)",    param = "BBP700_m1" }},
    {{ id = "argo.color.bbp532",         name = "Color By: Backscatter BBP532 (532 nm)",    param = "BBP532_m1" }},
    {{ id = "argo.color.bbp470",         name = "Color By: Backscatter BBP470 (470 nm)",    param = "BBP470_m1" }},
    {{ id = "argo.color.par",            name = "Color By: PAR (Downwelling)",              param = "PAR_umolm2s" }},
    {{ id = "argo.color.irradiance490",  name = "Color By: Irradiance 490 nm",              param = "Irradiance490_Wm2nm" }},
    {{ id = "argo.color.irradiance412",  name = "Color By: Irradiance 412 nm",              param = "Irradiance412_Wm2nm" }},
    {{ id = "argo.color.irradiance380",  name = "Color By: Irradiance 380 nm",              param = "Irradiance380_Wm2nm" }},
    {{ id = "argo.color.cdom",           name = "Color By: CDOM Fluorescence",              param = "CDOM_ppb" }},
}}

local SCALE_MODE_ACTIONS = {{
    {{ id = "argo.scale.bbp_bloom",  name = "BBP Unified: Linear (Surface Blooms)",      param = "BBP_Unified_m1" }},
    {{ id = "argo.scale.bbp_log",    name = "BBP Unified: Log10 (Full Water Column)",    param = "Log10_BBP_Unified" }},
    {{ id = "argo.scale.bbp700_lin", name = "BBP700: Linear (Surface Blooms)",           param = "BBP700_m1" }},
    {{ id = "argo.scale.bbp700_log", name = "BBP700: Log10 (Full Water Column)",         param = "Log10_BBP700" }},
    {{ id = "argo.scale.chl_bloom",  name = "Chlorophyll-a: Linear (Surface Blooms)",    param = "Chlorophyll_mgm3" }},
    {{ id = "argo.scale.chl_log",    name = "Chlorophyll-a: Log10 (Full Water Column)",  param = "Log10_Chlorophyll" }},
    {{ id = "argo.scale.par_lin",    name = "PAR: Linear (Upper Euphotic)",              param = "PAR_umolm2s" }},
    {{ id = "argo.scale.par_log",    name = "PAR: Log10 (Full Light Penetration)",       param = "Log10_PAR" }},
    {{ id = "argo.scale.irr490_lin", name = "Irradiance 490nm: Linear (Surface)",        param = "Irradiance490_Wm2nm" }},
    {{ id = "argo.scale.irr490_log", name = "Irradiance 490nm: Log10 (Attenuation)",     param = "Log10_Irradiance490" }},
}}

local STYLE_ACTIONS = {{
    {{ id = "argo.style.subtle",   name = "Dots: Subtle (High Density)", opacity = 0.45, scale = 1.4 }},
    {{ id = "argo.style.standard", name = "Dots: Standard",              opacity = 0.80, scale = 2.0 }},
    {{ id = "argo.style.bold",     name = "Dots: Bold (Overview)",       opacity = 0.95, scale = 2.8 }},
}}

asset.onInitialize(function()
    openspace.addSceneGraphNode(controllerNode)
    for _, node in ipairs(sliceNodes) do
        openspace.addSceneGraphNode(node)
    end

    local sampleId = (#sliceNodes > 0) and sliceNodes[1].Identifier or "Argo_Fleet_Controller"

    -- 0. Controller Sync Action
    openspace.action.registerAction({{
        Identifier = "argo.sync_from_controller",
        Name = "Sync All Slices to Controller Settings",
        Command = SYNC_FROM_CONTROLLER_CMD,
        Documentation = "Copies ColorMapping Parameter, ValueRange, Dot Size, Blending, and Opacity from Argo_Fleet_Controller to all Argo_Slice_* nodes.",
        GuiPath = "/Argo Fleet/Sync",
        IsLocal = true
    }})

    -- 1. Color Variable Actions (updates both Controller and all Slices)
    for _, act in ipairs(COLOR_ACTIONS) do
        local cmd = string.format([[
            local suffixes = {{
                ".Renderable.Coloring.ColorMapping.Parameter",
                ".Renderable.Coloring.ColorMapping.ColorParameter",
                ".Renderable.ColorMapping.Parameter",
                ".Renderable.ColorMapping.ColorParameter"
            }}
            for _, s in ipairs(suffixes) do
                if openspace.hasProperty("Scene.%s" .. s) then
                    openspace.setPropertyValue("Scene.Argo_Fleet_Controller" .. s, "%s")
                    openspace.setPropertyValue("Scene.Argo_Slice_*" .. s, "%s")
                    return
                end
            end
            openspace.printError("No ColorMapping parameter property found on Scene.%s")
        ]], sampleId, act.param, act.param, sampleId)

        openspace.action.registerAction({{
            Identifier = act.id,
            Name = act.name,
            Command = cmd,
            Documentation = "Switch color mapping parameter across controller and all Argo time slices.",
            GuiPath = "/Argo Fleet/Color Variable",
            IsLocal = true
        }})
    end

    -- 2. Bio-Optical Scale Mode Actions (Linear Surface Bloom vs Log10 Full Water Column)
    for _, act in ipairs(SCALE_MODE_ACTIONS) do
        local cmd = string.format([[
            local suffixes = {{
                ".Renderable.Coloring.ColorMapping.Parameter",
                ".Renderable.Coloring.ColorMapping.ColorParameter",
                ".Renderable.ColorMapping.Parameter",
                ".Renderable.ColorMapping.ColorParameter"
            }}
            for _, s in ipairs(suffixes) do
                if openspace.hasProperty("Scene.%s" .. s) then
                    openspace.setPropertyValue("Scene.Argo_Fleet_Controller" .. s, "%s")
                    openspace.setPropertyValue("Scene.Argo_Slice_*" .. s, "%s")
                    return
                end
            end
            openspace.printError("No ColorMapping parameter property found on Scene.%s")
        ]], sampleId, act.param, act.param, sampleId)

        openspace.action.registerAction({{
            Identifier = act.id,
            Name = act.name,
            Command = cmd,
            Documentation = "Toggle between linear surface-bloom scaling and Log10 full-depth scaling.",
            GuiPath = "/Argo Fleet/Color Scale Mode",
            IsLocal = true
        }})
    end

    -- 3. Dot Appearance Actions
    for _, act in ipairs(STYLE_ACTIONS) do
        local styleCmd = string.format([[
            openspace.setPropertyValue("Scene.Argo_Slice_*.Renderable.Opacity", %.2f)
            local scaleSuffixes = {{
                ".Renderable.SizeSettings.ScaleFactor",
                ".Renderable.ScaleFactor",
                ".Renderable.PointSize",
                ".Renderable.Size"
            }}
            for _, s in ipairs(scaleSuffixes) do
                if openspace.hasProperty("Scene.%s" .. s) then
                    openspace.setPropertyValue("Scene.Argo_Fleet_Controller" .. s, %.2f)
                    openspace.setPropertyValue("Scene.Argo_Slice_*" .. s, %.2f)
                    break
                end
            end
        ]], act.opacity, sampleId, act.scale, act.scale)

        openspace.action.registerAction({{
            Identifier = act.id,
            Name = act.name,
            Command = styleCmd,
            Documentation = "Adjust dot size and opacity across all Argo time slices.",
            GuiPath = "/Argo Fleet/Dot Appearance",
            IsLocal = true
        }})
    end

    -- 3b. Toggle Unmeasured (NoData) Parking-Drift Points
    openspace.action.registerAction({{
        Identifier = "argo.nodata.toggle",
        Name = "Toggle Unmeasured (NoData) Points",
        Command = [[
            local prop = "Scene.Argo_Fleet_Controller.Renderable.Coloring.ColorMapping.NoDataColor"
            local cur = openspace.propertyValue(prop)
            local nextAlpha = (cur and cur[4] and cur[4] > 0.01) and 0.0 or 0.25
            local rgba = {{ 0.38, 0.40, 0.44, nextAlpha }}
            openspace.setPropertyValue(prop, rgba)
            openspace.setPropertyValue("Scene.Argo_Slice_*.Renderable.Coloring.ColorMapping.NoDataColor", rgba)
        ]],
        Documentation = "Show or hide unmeasured parking-drift points (NoDataColor alpha 0.25 vs 0.0).",
        GuiPath = "/Argo Fleet/Dot Appearance",
        IsLocal = true
    }})

    -- 4. Sync Vertical Emphasis Action (reads GEBCO bathymap slider directly)
    openspace.action.registerAction({{
        Identifier = "argo.emphasis.sync_to_bathymap",
        Name = "Sync Argo Depth to Bathymap Multiplier Slider",
        Command = SYNC_BATHYMAP_CMD,
        Documentation = "Matches Argo float radial depth to the current value of GEBCO_2026_Bathymetry_DEM.Settings.Multiplier.",
        GuiPath = "/Argo Fleet/Vertical Emphasis",
        IsLocal = true
    }})

    if openspace.hasProperty(BATHYMETRY_MULT_PROP) then
        openspace.setPropertyValueSingle(BATHYMETRY_MULT_PROP, BAKED_EMPHASIS)
    end
end)

asset.onDeinitialize(function()
    if openspace.hasProperty(BATHYMETRY_MULT_PROP) then
        openspace.setPropertyValueSingle(BATHYMETRY_MULT_PROP, 1.0)
    end
    openspace.action.removeAction("argo.sync_from_controller")
    for _, act in ipairs(COLOR_ACTIONS) do
        openspace.action.removeAction(act.id)
    end
    for _, act in ipairs(SCALE_MODE_ACTIONS) do
        openspace.action.removeAction(act.id)
    end
    for _, act in ipairs(STYLE_ACTIONS) do
        openspace.action.removeAction(act.id)
    end
    openspace.action.removeAction("argo.nodata.toggle")
    openspace.action.removeAction("argo.emphasis.sync_to_bathymap")
    for i = #sliceNodes, 1, -1 do
        openspace.removeSceneGraphNode(sliceNodes[i])
    end
    openspace.removeSceneGraphNode(controllerNode)
end)

{ocean_exp}asset.export("controllerNode", controllerNode)
asset.export("sliceNodes", sliceNodes)

asset.meta = {{
    Name = "Global Argo Fleet Cumulative Time-Slice Visualizer",
    Description = [[Progressively fills the ocean with color-mapped Argo & BGC-Argo breadcrumbs (core, backscatter, PAR, irradiance, CDOM) with a Master Controller node, MIDI-mappable wildcard properties, and synchronized vertical emphasis.]],
    Author = "OpenSpace Team",
    URL = "https://www.openspaceproject.com"
}}
"""
    master_path = output_dir / "Argo_Fleet_Master.asset"
    master_path.write_text(master_lua.strip() + "\n", encoding="utf-8")
    return master_path


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Build cumulative time-sliced GPU global Argo / BGC-Argo fleet breadcrumbs for OpenSpace v0.22.0."
    )
    parser.add_argument(
        "-i", "--input", type=Path, default=None,
        help="Path to text file listing WMO float IDs (one per line or comma-separated)"
    )
    parser.add_argument(
        "-f", "--floats", type=str, default=None,
        help="Comma-separated WMO float IDs (used if --input is omitted)"
    )
    parser.add_argument(
        "-v", "--vertical-emphasis", type=float, default=10.0,
        help="Initial radial vertical exaggeration synced with GEBCO_2026_Bathymetry_DEM (default: 10.0)"
    )
    parser.add_argument(
        "-m", "--max-points", type=int, default=2000,
        help="Max extrema-preserving vertices per float (default: 2000)"
    )
    parser.add_argument(
        "--slice-days", type=int, default=30,
        help="Time bin size in days for cumulative ocean fill-in (default: 30)"
    )
    parser.add_argument(
        "--workers", type=int, default=6,
        help="Parallel HTTP download threads (NetCDF parsing runs safely on main thread; default: 6)"
    )
    parser.add_argument(
        "-d", "--data-dir", type=Path, default=Path("Data"),
        help="Directory to cache downloaded GDAC NetCDF files (default: Data)"
    )
    parser.add_argument(
        "-o", "--output-dir", type=Path, default=Path("FleetAssets"),
        help="Directory to write generated fleet assets (default: FleetAssets)"
    )
    parser.add_argument(
        "--ocean-asset", type=str, default="scene/solarsystem/planets/earth/ocean/ocean_earth",
        help="OpenSpace 3D bathymetry asset path (default: scene/solarsystem/planets/earth/ocean/ocean_earth)"
    )
    parser.add_argument(
        "--no-require-ocean", action="store_true",
        help="Do not require ocean_earth in Argo_Fleet_Master.asset"
    )
    parser.add_argument(
        "--refresh", action="store_true",
        help="Re-download fresh NetCDF files instead of using Data/ cache"
    )
    args = parser.parse_args()

    floats_arg = args.floats if (args.floats or args.input) else "5904663,5906236"
    wmo_list = parse_wmo_inputs(floats_arg, args.input)
    if not wmo_list:
        log("[EXIT] No WMO float IDs provided.")
        return

    requested_count = len(wmo_list)
    ocean_asset = None if args.no_require_ocean else args.ocean_asset
    args.data_dir.mkdir(parents=True, exist_ok=True)
    args.output_dir.mkdir(parents=True, exist_ok=True)

    log("=" * 72)
    log("OpenSpace v0.22.0 Global Argo Fleet Visualizer (Controller + MIDI Wildcards)")
    log(f"Floats Requested: {requested_count} | Emphasis: {args.vertical_emphasis}x | Slice Bin: {args.slice_days} days")
    log("=" * 72)

    downloaded_files: list[tuple[str, Path, Path | None]] = []
    skipped_download = 0
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {
            pool.submit(download_gdac_files, wmo, args.data_dir, args.refresh): wmo
            for wmo in wmo_list
        }
        for fut in progress_iter(as_completed(futures), total=requested_count, desc="Downloading GDAC", unit="float"):
            wmo = futures[fut]
            try:
                traj_p, sprof_p = fut.result()
                downloaded_files.append((wmo, traj_p, sprof_p))
            except Exception as e:
                skipped_download += 1
                log(f"  [WARN] Skipped download for WMO {wmo}: {e}")

    results: list[tuple[str, pd.DataFrame]] = []
    skipped_parse = 0
    for wmo, traj_p, sprof_p in progress_iter(
        downloaded_files, total=len(downloaded_files), desc="Parsing NetCDF  ", unit="float"
    ):
        try:
            df = parse_and_project_float(
                wmo,
                traj_p,
                sprof_p,
                args.vertical_emphasis,
                args.max_points,
            )
            results.append((wmo, df))
        except Exception as e:
            skipped_parse += 1
            log(f"  [WARN] Skipped parsing WMO {wmo}: {e}")

    included_count = len(results)
    skipped_total = requested_count - included_count

    if not results:
        log(f"\n[EXIT] No valid float datasets processed (Requested: {requested_count} | Included: 0 | Skipped: {skipped_total}).")
        return

    results.sort(key=lambda item: item[0])
    combined_df = pd.concat([df for _, df in results], ignore_index=True)

    # 1. Write chronological time-slice CSVs
    slice_entries = write_time_slice_csvs(
        args.output_dir / "slices",
        combined_df,
        slice_days=args.slice_days,
    )

    # 2. Write Colormap, Controller Proxy CSV & Master Asset
    cmap_path = write_colormap_file(args.output_dir)
    proxy_path = write_controller_proxy_csv(args.output_dir)
    master_path = write_fleet_master_asset(
        args.output_dir,
        cmap_filename=cmap_path.name,
        proxy_filename=proxy_path.name,
        vertical_emphasis=args.vertical_emphasis,
        ocean_asset_path=ocean_asset,
    )

    total_pts = len(combined_df)
    log("\n" + "=" * 72)
    log(
        f"Built Cumulative Fleet Bundle — Floats Requested: {requested_count} | "
        f"Incorporated: {included_count} | Skipped: {skipped_total} "
        f"(download: {skipped_download}, parse: {skipped_parse})"
    )
    log(f"  -> Total Vertices : {total_pts:,} across {len(slice_entries)} time slices")
    log(f"  -> Master Asset   : {master_path.resolve()}")
    log(f"  -> Time Span      : {slice_entries[0][2]} to {combined_df['datetime'].max().strftime('%Y-%m-%dT%H:%M:%S.00Z')}")
    log("  -> GUI Actions    : /Argo Fleet/Sync, /Argo Fleet/Color Variable, /Argo Fleet/Color Scale Mode, /Argo Fleet/Dot Appearance, /Argo Fleet/Vertical Emphasis")
    log("  -> MIDI Wildcards : Scene.Argo_Slice_*.Renderable.SizeSettings.ScaleFactor")
    log("                      Scene.Argo_Slice_*.Renderable.Opacity")
    log("                      Scene.Argo_Slice_*.Renderable.Coloring.ColorMapping.ValueRange")
    log("                      Scene.Argo_Slice_*.Renderable.Coloring.ColorMapping.NoDataColor")
    log("  -> Available Color Quantities:")
    for key, label, vmin, vmax in SCALAR_SPECS:
        valid_pct = 100.0 * combined_df[key].notna().mean()
        log(f"       * {key:<22} ({label}) [{vmin}..{vmax}] — {valid_pct:.1f}% active coverage")
    log("=" * 72)


if __name__ == "__main__":
    main()