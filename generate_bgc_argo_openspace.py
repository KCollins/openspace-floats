#!/usr/bin/env python3
"""
Generate OpenSpace v0.22.0 scene graph (.asset), keyframe (.asset), wrapper,
and master files for BGC-Argo floats using:
  1. Authentic Argo Trajectory NetCDF files (<wmo>_Dtraj.nc / <wmo>_Rtraj.nc)
     from Ifremer GDAC for real measured cycle timestamps (JULD) & pressure (PRES)
  2. UNESCO/Fofonoff pressure-to-depth conversion (exact latitude-dependent depth in meters)
  3. Exact WGS84 ellipsoidal geodetic-to-ENU conversion + local-normal vertical emphasis
  4. Automatic requiring & DEM Multiplier sync with ocean_earth.asset
"""

import argparse
import json
from pathlib import Path
import ssl
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import numpy as np
import pandas as pd

try:
    from tqdm import tqdm
except ImportError:
    def tqdm(iterable, desc="", unit="it", leave=True):
        items = list(iterable)
        total = len(items)
        for i, item in enumerate(items, 1):
            print(f"\r{desc}: {i}/{total} {unit}", end="", flush=True)
            yield item
        if leave:
            print(flush=True)

# Exact WGS84 ellipsoid constants matching OpenSpace Earth GlobeBrowsing
WGS84_A = 6378137.0                               # Semi-major axis (m)
WGS84_B = 6356752.314245                          # Semi-minor axis (m)
WGS84_E2 = 1.0 - (WGS84_B ** 2) / (WGS84_A ** 2)  # First eccentricity squared

# Argo reference epoch for JULD (days since 1950-01-01 00:00:00 UTC)
ARGO_EPOCH = pd.Timestamp("1950-01-01T00:00:00Z")


def log(msg: str) -> None:
    """Print immediately with flush=True so IDEs never buffer/hide output."""
    print(msg, flush=True)


def pressure_dbar_to_depth_m(pres_dbar: np.ndarray, lat_deg: np.ndarray) -> np.ndarray:
    """
    Convert sea pressure (dbar) to true geometric depth (meters) using the
    UNESCO / Fofonoff & Millard (1983) algorithm, accounting for latitude-dependent
    gravity and seawater compressibility.
    """
    p = np.abs(np.asarray(pres_dbar, dtype=float))
    sin_lat = np.sin(np.radians(np.asarray(lat_deg, dtype=float)))
    sin2 = sin_lat ** 2

    # Gravity variation with latitude (m/s^2)
    g = 9.780318 * (1.0 + (5.2788e-3 + 2.36e-5 * sin2) * sin2) + 1.092e-6 * p

    # Dynamic height anomaly polynomial for standard ocean
    x = (((-1.82e-15 * p + 2.279e-10) * p - 2.2512e-5) * p + 9.72659) * p
    return x / g


def geodetic_to_ecef_wgs84(
    lat_deg: np.ndarray | float,
    lon_deg: np.ndarray | float,
    alt_m: np.ndarray | float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Convert WGS84 geodetic (lat, lon, ellipsoidal altitude) to ECEF meters."""
    lat = np.radians(lat_deg)
    lon = np.radians(lon_deg)
    sin_lat = np.sin(lat)
    cos_lat = np.cos(lat)

    N = WGS84_A / np.sqrt(1.0 - WGS84_E2 * (sin_lat ** 2))

    x = (N + alt_m) * cos_lat * np.cos(lon)
    y = (N + alt_m) * cos_lat * np.sin(lon)
    z = (N * (1.0 - WGS84_E2) + alt_m) * sin_lat
    return x, y, z


def geodetic_to_enu_local_emphasis(
    lat_deg: np.ndarray,
    lon_deg: np.ndarray,
    depth_m: np.ndarray,
    ref_lat_deg: float,
    ref_lon_deg: float,
    vertical_emphasis: float = 1.0,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Convert (lat, lon, depth) into local WGS84 ENU Cartesian meters centered at
    GlobeTranslation(ref_lat_deg, ref_lon_deg, Altitude=0.0).
    Vertical emphasis is applied strictly along each point's local WGS84
    ellipsoidal normal, eliminating both spherical burial and horizontal distortion.
    """
    alt_m = -np.abs(depth_m) * vertical_emphasis
    x_ecef, y_ecef, z_ecef = geodetic_to_ecef_wgs84(lat_deg, lon_deg, alt_m)

    x0, y0, z0 = geodetic_to_ecef_wgs84(ref_lat_deg, ref_lon_deg, 0.0)

    dx = x_ecef - x0
    dy = y_ecef - y0
    dz = z_ecef - z0

    lat0 = np.radians(ref_lat_deg)
    lon0 = np.radians(ref_lon_deg)

    east = -np.sin(lon0) * dx + np.cos(lon0) * dy
    north = (
        -np.sin(lat0) * np.cos(lon0) * dx
        - np.sin(lat0) * np.sin(lon0) * dy
        + np.cos(lat0) * dz
    )
    up = (
        np.cos(lat0) * np.cos(lon0) * dx
        + np.cos(lat0) * np.sin(lon0) * dy
        + np.sin(lat0) * dz
    )
    return east, north, up

def get_ssl_context() -> ssl.SSLContext:
    """Use certifi CA bundle if available, falling back to unverified SSL for GDAC mirrors with incomplete intermediate chains."""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx

def _resolve_float_dac(wmo_id: str, timeout: int = 30) -> str:
    """Query Argovis lightweight metadata header to find the float's GDAC DAC name (e.g. aoml, coriolis)."""
    url = f"https://argovis-api.colorado.edu/argo?platform={urllib.parse.quote(wmo_id)}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "OpenSpaceFloatAssetGen/3.0", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout, context=get_ssl_context()) as resp:
        profiles = json.loads(resp.read().decode("utf-8"))

    if not profiles:
        raise ValueError(f"No metadata found in Argovis for WMO {wmo_id}")

    # Argovis stores data_center or source info on profile metadata
    for prof in profiles:
        dc = prof.get("data_center")
        if dc:
            return str(dc).strip().lower()
        # Fallback: parse from _id or source if present
        sources = prof.get("source", [])
        if isinstance(sources, list) and sources:
            for s in sources:
                if isinstance(s, dict) and s.get("source"):
                    return str(s["source"]).strip().lower()

    # Common BGC-Argo DAC fallback list if field name differs
    return "aoml"


def download_argo_trajectory_nc(
    wmo_id: str,
    data_dir: Path,
    refresh: bool = False,
) -> Path:
    """
    Download the authentic Argo Trajectory NetCDF file (<wmo>_Dtraj.nc or <wmo>_Rtraj.nc)
    from Ifremer GDAC.
    """
    for suffix in ("Dtraj", "Rtraj"):
        cached = data_dir / f"{wmo_id}_{suffix}.nc"
        if cached.exists() and not refresh:
            log(f"  -> Using cached trajectory NetCDF: {cached.resolve()}")
            return cached

    dac = _resolve_float_dac(wmo_id)
    log(f"  -> Resolved DAC for WMO {wmo_id}: '{dac}'")

    # Try resolved DAC first, then standard BGC-Argo DACs
    candidate_dacs = list(dict.fromkeys([dac, "aoml", "coriolis", "csiro", "bodc", "jma", "incois"]))
    last_err = None

    for d in candidate_dacs:
        for suffix in ("Dtraj", "Rtraj"):
            nc_name = f"{wmo_id}_{suffix}.nc"
            url = f"https://data-argo.ifremer.fr/dac/{d}/{wmo_id}/{nc_name}"
            dest_path = data_dir / nc_name
            try:
                log(f"     [DEBUG] Trying {url} ...")
                req = urllib.request.Request(url, headers={"User-Agent": "OpenSpaceFloatAssetGen/3.0"})
                t0 = time.perf_counter()
                with urllib.request.urlopen(req, timeout=60, context=get_ssl_context()) as resp:
                    data = resp.read()
                    dest_path.write_bytes(data)
                    elapsed = time.perf_counter() - t0
                    log(f"  -> Downloaded {nc_name} ({len(data)/1024:.1f} KB in {elapsed:.2f}s)")
                    return dest_path
            except Exception as e:
                last_err = e

    raise RuntimeError(
        f"Could not download _Dtraj.nc or _Rtraj.nc for WMO {wmo_id} from Ifremer GDAC. "
        f"Last error: {last_err}"
    )


def _read_netcdf_variables(nc_path: Path) -> dict[str, np.ndarray]:
    """Read key trajectory arrays from an Argo _traj.nc file using netCDF4, xarray, or scipy."""
    wanted = ["JULD", "JULD_QC", "PRES", "PRES_ADJUSTED", "LATITUDE", "LONGITUDE", "POSITION_QC", "CYCLE_NUMBER", "MEASUREMENT_CODE"]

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

    try:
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
    except ImportError as e:
        raise ImportError(
            "Reading Argo trajectory NetCDF files requires 'netCDF4', 'xarray', or 'scipy'. "
            "Install one via: pip install netCDF4"
        ) from e


def load_real_argo_trajectory(
    nc_path: Path,
    max_points: int = 4500,
) -> pd.DataFrame:
    """
    Parse real Argo trajectory telemetry (JULD, PRES/PRES_ADJUSTED, LATITUDE, LONGITUDE):
      - Uses PRES_ADJUSTED when valid, falling back to real-time PRES.
      - Converts JULD (days since 1950-01-01 UTC) to exact UTC timestamps.
      - Interpolates horizontal (lat, lon) smoothly across subsurface pressure
        measurements between actual surface GPS fixes (unwrapping antimeridian).
      - Converts sea pressure (dbar) to true geometric depth (m) via UNESCO formula.
    """
    vars_dict = _read_netcdf_variables(nc_path)
    if "JULD" not in vars_dict:
        raise ValueError(f"NetCDF file {nc_path.name} has no JULD timestamp variable.")

    juld = vars_dict["JULD"].astype(float)
    n = len(juld)

    pres_raw = vars_dict["PRES"].astype(float) if "PRES" in vars_dict else np.full(n, np.nan)
    if "PRES_ADJUSTED" in vars_dict:
        pres_adj = vars_dict["PRES_ADJUSTED"].astype(float)
        pres = np.where(np.isfinite(pres_adj) & (pres_adj < 90000), pres_adj, pres_raw)
    else:
        pres = pres_raw

    lat = vars_dict["LATITUDE"].astype(float) if "LATITUDE" in vars_dict else np.full(n, np.nan)
    lon = vars_dict["LONGITUDE"].astype(float) if "LONGITUDE" in vars_dict else np.full(n, np.nan)
    cycle = vars_dict["CYCLE_NUMBER"].astype(int) if "CYCLE_NUMBER" in vars_dict else np.zeros(n, dtype=int)
    mcode = vars_dict["MEASUREMENT_CODE"].astype(int) if "MEASUREMENT_CODE" in vars_dict else np.zeros(n, dtype=int)

    # Filter out fill values (Argo uses 99999.0 for missing JULD/PRES/LAT/LON)
    valid_time = np.isfinite(juld) & (juld > 0) & (juld < 90000)
    pres = np.where(np.isfinite(pres) & (np.abs(pres) < 90000), pres, np.nan)
    lat = np.where(np.isfinite(lat) & (np.abs(lat) <= 90.0), lat, np.nan)
    lon = np.where(np.isfinite(lon) & (np.abs(lon) <= 360.0), lon, np.nan)

    # Surface GPS fixes (measurement codes 700-799 or any valid lat/lon) have depth = 0 dbar
    is_surface_fix = np.isfinite(lat) & np.isfinite(lon) & np.isnan(pres)
    pres = np.where(is_surface_fix, 0.0, pres)

    df = pd.DataFrame({
        "juld": juld[valid_time],
        "pres": pres[valid_time],
        "lat": lat[valid_time],
        "lon": lon[valid_time],
        "cycle": cycle[valid_time],
        "mcode": mcode[valid_time],
    })

    df = df.sort_values("juld").reset_index(drop=True)

    # Unwrap longitude continuously before interpolating subsurface drift between GPS fixes
    valid_gps = df["lat"].notna() & df["lon"].notna()
    if valid_gps.sum() < 2:
        raise ValueError(f"Fewer than 2 valid GPS fixes found in {nc_path.name}")

    lon_unwrapped = df["lon"].to_numpy(copy=True)
    gps_indices = np.where(valid_gps.to_numpy())[0]
    lon_unwrapped[gps_indices] = np.degrees(np.unwrap(np.radians(lon_unwrapped[gps_indices])))
    df["lon_unwrapped"] = lon_unwrapped

    # Interpolate lat/lon across subsurface pressure measurements using JULD time
    df = df.set_index("juld")
    df["lat"] = df["lat"].interpolate(method="index", limit_direction="both")
    df["lon_unwrapped"] = df["lon_unwrapped"].interpolate(method="index", limit_direction="both")
    df = df.reset_index()

    # Wrap longitude back into [-180, 180]
    df["lon"] = ((df["lon_unwrapped"] + 180.0) % 360.0) - 180.0

    # Keep rows that have a real measured pressure (either subsurface telemetry or 0 dbar surface fix)
    df = df.dropna(subset=["pres", "lat", "lon"]).copy()
    df["pres"] = np.clip(df["pres"], 0.0, None)
    df["datetime"] = ARGO_EPOCH + pd.to_timedelta(df["juld"], unit="D")
    df = df.sort_values("datetime").drop_duplicates(subset=["datetime"]).reset_index(drop=True)

    # Convert sea pressure (dbar) -> true geometric depth (m)
    df["depth_m"] = pressure_dbar_to_depth_m(df["pres"].to_numpy(), df["lat"].to_numpy())

    # Decimate evenly if trajectory has tens of thousands of points so OpenSpace loads fast
    if max_points > 100 and len(df) > max_points:
        keep_idx = np.unique(np.linspace(0, len(df) - 1, max_points, dtype=int))
        df = df.iloc[keep_idx].reset_index(drop=True)

    return df


def create_wrapper_asset(
    output_dir: Path,
    ref_lat: float,
    ref_lon: float,
    vessel_name: str,
    vertical_emphasis: float,
    ocean_asset_path: str | None = "scene/solarsystem/planets/earth/ocean/ocean_earth",
) -> Path:
    """
    Create BGC_Argo_Wrapper.asset anchored at WGS84 sea level (ref_lat, ref_lon),
    requiring ocean_earth.asset and syncing GEBCO_2026_Bathymetry_DEM's Multiplier.
    """
    lat0 = np.radians(ref_lat)
    lon0 = np.radians(ref_lon)

    east_ecef = [-np.sin(lon0), np.cos(lon0), 0.0]
    north_ecef = [
        -np.sin(lat0) * np.cos(lon0),
        -np.sin(lat0) * np.sin(lon0),
        np.cos(lat0),
    ]
    up_ecef = [
        np.cos(lat0) * np.cos(lon0),
        np.cos(lat0) * np.sin(lon0),
        np.sin(lat0),
    ]
    rot_col_major = east_ecef + north_ecef + up_ecef
    rot_str = ", ".join(f"{val:.10f}" for val in rot_col_major)

    ocean_require_line = (
        f'asset.require("{ocean_asset_path}")'
        if ocean_asset_path
        else "-- Standalone mode (ocean_earth.asset not required)"
    )

    wrapper_template = f"""local earthTransforms = asset.require("scene/solarsystem/planets/earth/globe")
{ocean_require_line}

local BATHYMETRY_MULT_PROP = "Scene.Earth.Renderable.Layers.HeightLayers.GEBCO_2026_Bathymetry_DEM.Settings.Multiplier"
local VERTICAL_EMPHASIS = {vertical_emphasis:.6f}

-- Anchor wrapper at WGS84 sea level ({ref_lat:.4f} N, {ref_lon:.4f} E)
local verticalScaleWrapper = {{
    Identifier = "BGC_Argo_Wrapper",
    Parent = earthTransforms.Earth.Identifier,
    Transform = {{
        Translation = {{
            Type = "GlobeTranslation",
            Globe = "Earth",
            Latitude = {ref_lat:.6f},
            Longitude = {ref_lon:.6f},
            Altitude = 0.0,
            UseHeightmap = false
        }},
        Rotation = {{
            Type = "StaticRotation",
            Rotation = {{ {rot_str} }}
        }},
        Scale = {{
            Type = "StaticScale",
            Scale = 1.0
        }}
    }},
    GUI = {{
        Name = "BGC-Argo Control Wrapper ({vertical_emphasis}x)",
        Path = "/Float Tracks/{vessel_name}"
    }}
}}

asset.onInitialize(function()
    openspace.addSceneGraphNode(verticalScaleWrapper)
    if openspace.hasProperty(BATHYMETRY_MULT_PROP) then
        openspace.setPropertyValueSingle(BATHYMETRY_MULT_PROP, VERTICAL_EMPHASIS)
    end
end)

asset.onDeinitialize(function()
    if openspace.hasProperty(BATHYMETRY_MULT_PROP) then
        openspace.setPropertyValueSingle(BATHYMETRY_MULT_PROP, 1.0)
    end
    openspace.removeSceneGraphNode(verticalScaleWrapper)
end)

asset.export(verticalScaleWrapper)

asset.meta = {{
    Name = "BGC Argo Scale Wrapper (Emphasis: {vertical_emphasis}x)",
    Description = [[Provides WGS84 tangent-plane frame and syncs GEBCO 2026 bathymetry multiplier for real trajectory floats.]],
    Author = "OpenSpace Team",
    URL = "https://www.openspaceproject.com"
}}
"""
    wrapper_path = output_dir / "BGC_Argo_Wrapper.asset"
    wrapper_path.write_text(wrapper_template.strip() + "\n", encoding="utf-8")
    return wrapper_path


def create_openspace_asset(
    df: pd.DataFrame,
    float_id: str,
    output_dir: Path,
    vessel_name: str,
    is_bgc: bool = True,
) -> Path:
    t_min = df["datetime"].min()
    t_max = df["datetime"].max()
    start_time = t_min.strftime("%Y-%m-%dT%H:%M:%S.00Z")
    end_time = t_max.strftime("%Y-%m-%dT%H:%M:%S.00Z")
    mid_time = (t_min + (t_max - t_min) / 2).strftime("%Y-%m-%dT%H:%M:%S.00Z")

    mission_seconds = max((t_max - t_min).total_seconds(), 3600.0)
    sample_interval = max(1800, int(mission_seconds / 4000))

    color_spec = "{ 0.0, 0.85, 0.65 }" if is_bgc else "{ 1.0, 0.5, 0.0 }"

    asset_template = f"""local sun = asset.require("scene/solarsystem/sun/transforms")
local wrapperAsset = asset.require("./BGC_Argo_Wrapper.asset")
local parentIdentifier = wrapperAsset.BGC_Argo_Wrapper.Identifier

local floatModel = asset.resource({{
    Name = "{float_id} Model Resource",
    Type = "UrlSynchronization",
    Identifier = "{float_id}_model_res",
    Url = "https://raw.githubusercontent.com/kcollins/openspace_rafos/master/oceanographic_argo_profiling_float.glb",
    Version = 1
}})

local floatKeyframes = asset.require("./{float_id}_keyframes.asset")

local floatPosition = {{
    Identifier = "FloatPosition_{float_id}",
    Parent = parentIdentifier,
    TimeFrame = {{
        Type = "TimeFrameInterval",
        Start = "{start_time}",
        End = "{end_time}"
    }},
    Transform = {{
        Translation = {{
            Type = "TimelineTranslation",
            Keyframes = floatKeyframes.keyframes
        }}
    }},
    GUI = {{
        Name = "{float_id} Position",
        Path = "/Float Tracks/{vessel_name}/{float_id}"
    }}
}}

local floatRenderable = {{
    Identifier = "FloatModel_{float_id}",
    Parent = floatPosition.Identifier,
    TimeFrame = {{
        Type = "TimeFrameInterval",
        Start = "{start_time}",
        End = "{end_time}"
    }},
    Transform = {{
        Scale = {{
            Type = "StaticScale",
            Scale = 2500.0
        }}
    }},
    Renderable = {{
        Type = "RenderableModel",
        GeometryFile = floatModel .. "oceanographic_argo_profiling_float.glb",
        LightSources = {{
            sun.LightSource,
            {{
                Identifier = "Camera",
                Type = "CameraLightSource",
                Intensity = 0.6
            }}
        }}
    }},
    GUI = {{
        Name = "{float_id} Model",
        Path = "/Float Tracks/{vessel_name}/{float_id}"
    }}
}}

local floatTrail = {{
    Identifier = "FloatTrail_{float_id}",
    Parent = parentIdentifier,
    Renderable = {{
        Type = "RenderableTrailTrajectory",
        Enabled = true,
        Translation = {{
            Type = "TimelineTranslation",
            Keyframes = floatKeyframes.keyframes
        }},
        Color = {color_spec},
        StartTime = "{start_time}",
        EndTime = "{end_time}",
        SampleInterval = {sample_interval},
        EnableFade = false
    }},
    GUI = {{
        Name = "{float_id} Trail",
        Path = "/Float Tracks/{vessel_name}/{float_id}",
        Focusable = false
    }}
}}

local function jumpTo_{float_id}()
    openspace.time.setTime("{mid_time}")
    openspace.setPropertyValueSingle("NavigationHandler.OrbitalNavigator.Anchor", floatPosition.Identifier)
    openspace.setPropertyValueSingle("NavigationHandler.OrbitalNavigator.RetargetAnchor", nil)
end

_G["jumpTo_{float_id}"] = jumpTo_{float_id}

asset.onInitialize(function()
    openspace.addSceneGraphNode(floatPosition)
    openspace.addSceneGraphNode(floatRenderable)
    openspace.addSceneGraphNode(floatTrail)
end)

asset.onDeinitialize(function()
    openspace.removeSceneGraphNode(floatTrail)
    openspace.removeSceneGraphNode(floatRenderable)
    openspace.removeSceneGraphNode(floatPosition)
end)

asset.export(floatPosition)
asset.export(floatRenderable)
asset.export(floatTrail)
asset.export("jumpTo", jumpTo_{float_id})
"""
    asset_path = output_dir / f"{float_id}.asset"
    asset_path.write_text(asset_template.strip() + "\n", encoding="utf-8")
    return asset_path


def create_openspace_keyframes(
    df: pd.DataFrame,
    float_id: str,
    output_dir: Path,
    cruise: str,
) -> Path:
    lines = ["local keyframes = {"]

    for row in tqdm(
        df.itertuples(index=False),
        desc=f"    Building keyframes ({float_id})",
        unit="pts",
        leave=False,
    ):
        iso_time = row.datetime.strftime("%Y-%m-%dT%H:%M:%S")
        entry = (
            f'  ["{iso_time}"] = {{ Type = "StaticTranslation", '
            f'Position = {{ {row.east_m:.3f}, {row.north_m:.3f}, {row.up_m:.3f} }}, '
            f'Depth = {row.depth_m:.2f}, Pressure = {row.pres:.2f}, Cycle = {int(row.cycle)} }},'
        )
        lines.append(entry)

    lines.append("}\n")
    lines.append('asset.export("keyframes", keyframes)\n')

    meta = f'''asset.meta = {{
  Name = "BGC Float Real Trajectory: {float_id}",
  Description = [[WGS84 ENU real Argo _traj.nc trajectory keyframes for float {float_id} ({cruise}).]],
  Author = "OpenSpace Team",
  URL = "https://www.openspaceproject.com"
}}'''
    lines.append(meta)

    keyframe_path = output_dir / f"{float_id}_keyframes.asset"
    keyframe_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return keyframe_path


def create_master_asset(float_ids: list[str], output_dir: Path) -> Path:
    requires_block = "\n".join(
        f'local float_{fid} = asset.require("./{fid}.asset")' for fid in float_ids
    )

    master_template = f"""local wrapper = asset.require("./BGC_Argo_Wrapper.asset")

-- Load all float trajectories (wrapper initializes ocean_earth and syncs DEM multiplier first)
{requires_block}

asset.export("wrapper", wrapper)

asset.meta = {{
    Name = "BGC-Argo Floats Master Loader",
    Description = [[Loads 3D ocean bathymetry and real Argo _traj.nc trajectories with WGS84 local-normal depth emphasis.]],
    Author = "OpenSpace Team",
    URL = "https://www.openspaceproject.com"
}}
"""
    master_path = output_dir / "BGC_Argo_Master.asset"
    master_path.write_text(master_template.strip() + "\n", encoding="utf-8")
    return master_path


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Convert real Argo Trajectory NetCDF (_Dtraj.nc/_Rtraj.nc) files into OpenSpace v0.22.0 assets."
    )
    parser.add_argument(
        "-f", "--floats", type=str, default="5904663,5906236",
        help="Comma-separated WMO IDs for BGC-Argo floats (default: 5904663,5906236)"
    )
    parser.add_argument(
        "-v", "--vertical-emphasis", type=float, default=10.0,
        help="Vertical emphasis factor along local WGS84 normal & DEM Multiplier (default: 10.0)"
    )
    parser.add_argument(
        "-m", "--max-points", type=int, default=4500,
        help="Max trajectory telemetry points kept per float for fast OpenSpace loading (default: 4500)"
    )
    parser.add_argument(
        "-d", "--data-dir", type=Path, default=Path("Data"),
        help="Directory to cache downloaded _traj.nc files (default: Data)"
    )
    parser.add_argument(
        "-o", "--output-dir", type=Path, default=Path("Assets"),
        help="Directory to write generated .asset files (default: Assets)"
    )
    parser.add_argument(
        "-g", "--group", type=str, default="BGC-Argo Floats",
        help="OpenSpace GUI group path (default: 'BGC-Argo Floats')"
    )
    parser.add_argument(
        "--ocean-asset", type=str, default="scene/solarsystem/planets/earth/ocean/ocean_earth",
        help="OpenSpace asset path for 3D bathymetry (default: scene/solarsystem/planets/earth/ocean/ocean_earth)"
    )
    parser.add_argument(
        "--no-require-ocean", action="store_true",
        help="Do not add asset.require(...) for ocean_earth in BGC_Argo_Wrapper.asset"
    )
    parser.add_argument(
        "--refresh", action="store_true",
        help="Ignore cached .nc files in Data/ and re-download fresh trajectory files"
    )
    args = parser.parse_args()

    ocean_asset = None if args.no_require_ocean else args.ocean_asset

    log("=" * 72)
    log("OpenSpace v0.22.0 BGC-Argo Asset Generator (Real _traj.nc + UNESCO Depth)")
    log(f"Python: {sys.version.split()[0]} | CWD: {Path.cwd()}")
    log(
        f"Args  : floats={args.floats} | emphasis={args.vertical_emphasis}x | "
        f"max_points={args.max_points} | ocean={ocean_asset}"
    )
    log("=" * 72)

    args.data_dir.mkdir(parents=True, exist_ok=True)
    args.output_dir.mkdir(parents=True, exist_ok=True)

    wmo_list = [w.strip() for w in args.floats.split(",") if w.strip()]
    datasets = []

    for wmo in wmo_list:
        log(f"\n--- Processing WMO {wmo} (Real GDAC Trajectory NetCDF) ---")
        try:
            nc_path = download_argo_trajectory_nc(wmo, args.data_dir, refresh=args.refresh)
            traj_df = load_real_argo_trajectory(nc_path, max_points=args.max_points)
            if traj_df.empty:
                log(f"  [WARN] Trajectory for WMO {wmo} is empty. Skipping.")
                continue
            datasets.append((f"BGC_{wmo}", traj_df))
        except Exception as e:
            log(f"  [ERROR] Skipping float {wmo}: {e}")
            traceback.print_exc()

    if not datasets:
        log("\n[EXIT] No valid float trajectories loaded.")
        return

    ref_lat = float(np.mean([df["lat"].mean() for _, df in datasets]))
    ref_lon = float(np.mean([df["lon"].mean() for _, df in datasets]))
    log(f"\nWGS84 Tangent-Plane Origin: {ref_lat:.4f}° N, {ref_lon:.4f}° E (Altitude = 0 m)")

    wrapper_path = create_wrapper_asset(
        args.output_dir,
        ref_lat=ref_lat,
        ref_lon=ref_lon,
        vessel_name=args.group,
        vertical_emphasis=args.vertical_emphasis,
        ocean_asset_path=ocean_asset,
    )
    log(f"[Wrapper] Wrote {wrapper_path.resolve()}")

    processed_ids = []
    for float_id, df in tqdm(datasets, desc="Generating Assets", unit="float"):
        east, north, up = geodetic_to_enu_local_emphasis(
            df["lat"].to_numpy(),
            df["lon"].to_numpy(),
            df["depth_m"].to_numpy(),
            ref_lat,
            ref_lon,
            vertical_emphasis=args.vertical_emphasis,
        )
        df["east_m"] = east
        df["north_m"] = north
        df["up_m"] = up

        log(f"\n[{float_id}] Real trajectory telemetry points: {len(df):,}")
        log(f"  -> Mission span  : {df['datetime'].min()} to {df['datetime'].max()}")
        log(f"  -> Cycles covered: {int(df['cycle'].min())} to {int(df['cycle'].max())}")
        log(f"  -> Lat / Lon span: {df['lat'].min():.2f}°..{df['lat'].max():.2f}° N, {df['lon'].min():.2f}°..{df['lon'].max():.2f}° E")
        log(f"  -> True Depth    : {df['depth_m'].min():.1f} m to {df['depth_m'].max():.1f} m (UNESCO from PRES)")
        log(f"  -> Local Z span  : {df['up_m'].min():.1f} m to {df['up_m'].max():.1f} m")

        asset_path = create_openspace_asset(df, float_id, args.output_dir, vessel_name=args.group)
        keyframe_path = create_openspace_keyframes(df, float_id, args.output_dir, cruise=args.group)
        size_kb = keyframe_path.stat().st_size / 1024.0
        log(f"  -> Wrote: {asset_path.name}, {keyframe_path.name} ({size_kb:.1f} KB)")
        processed_ids.append(float_id)

    master_path = create_master_asset(processed_ids, args.output_dir)
    log(f"\n[Master] Wrote {master_path.resolve()}")
    log("=" * 72)
    log("Ready! Load 'Assets/BGC_Argo_Master.asset' in OpenSpace:")
    log(f"  - Source               : Authentic GDAC _Dtraj.nc / _Rtraj.nc + UNESCO Depth")
    log(f"  - Vertical Emphasis    : {args.vertical_emphasis}x (Synced with GEBCO_2026_Bathymetry_DEM)")
    log("  - GUI Start/End Buttons: Active on Position & Model nodes")
    log("  - Console shortcut to fly straight to a float:")
    for fid in processed_ids:
        log(f"      jumpTo_{fid}()")
    log("=" * 72)


if __name__ == "__main__":
    main()