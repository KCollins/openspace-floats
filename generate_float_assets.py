#!/usr/bin/env python3
"""
Generate OpenSpace v22.0 scene graph (.asset), keyframe (.asset), wrapper
(RAFOS_Wrapper.asset), and master (RAFOS_Master.asset) files using a local
tangent-plane transform for instant, lag-free GPU vertical scaling.
"""

import argparse
from pathlib import Path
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
            print()

# WGS84 spherical approximation radius in meters (matches OpenSpace Earth globe)
EARTH_RADIUS_M = 6371000.0


def geodetic_to_enu(
    lat_deg: np.ndarray,
    lon_deg: np.ndarray,
    alt_m: np.ndarray,
    ref_lat_deg: float,
    ref_lon_deg: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Convert (lat, lon, altitude) into local East-North-Up (ENU) Cartesian meters
    centered at (ref_lat_deg, ref_lon_deg, alt=0) on the spherical Earth.
    """
    lat = np.radians(lat_deg)
    lon = np.radians(lon_deg)
    r = EARTH_RADIUS_M + alt_m

    x_ecef = r * np.cos(lat) * np.cos(lon)
    y_ecef = r * np.cos(lat) * np.sin(lon)
    z_ecef = r * np.sin(lat)

    lat0 = np.radians(ref_lat_deg)
    lon0 = np.radians(ref_lon_deg)
    x0 = EARTH_RADIUS_M * np.cos(lat0) * np.cos(lon0)
    y0 = EARTH_RADIUS_M * np.cos(lat0) * np.sin(lon0)
    z0 = EARTH_RADIUS_M * np.sin(lat0)

    dx = x_ecef - x0
    dy = y_ecef - y0
    dz = z_ecef - z0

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


def create_wrapper_asset(
    output_dir: Path,
    ref_lat: float,
    ref_lon: float,
    vessel_name: str = "RAFOS Floats",
) -> Path:
    """
    Create RAFOS_Wrapper.asset with column-major ENU->ECEF rotation so local +Z
    points straight up (surface normal) at (ref_lat, ref_lon).
    """
    lat0 = np.radians(ref_lat)
    lon0 = np.radians(ref_lon)

    # OpenSpace / GLM StaticRotation expects column-major basis vectors:
    # Column 0 = East in ECEF, Column 1 = North in ECEF, Column 2 = Up in ECEF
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

    wrapper_template = f"""local earthTransforms = asset.require("scene/solarsystem/planets/earth/globe")

-- Parent wrapper anchored at sea level ({ref_lat:.4f} N, {ref_lon:.4f} E)
-- Local X = East, Local Y = North, Local Z = Up (Vertical Exaggeration Axis)
local verticalScaleWrapper = {{
    Identifier = "RAFOS_VerticalScale_Wrapper",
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
            Type = "NonUniformStaticScale",
            Scale = {{ 1.0, 1.0, 1.0 }}
        }}
    }},
    GUI = {{
        Name = "Vertical Scale Controller",
        Path = "/Float Tracks/{vessel_name}"
    }}
}}

-- Instant, lag-free Lua helper for physical sliders or console commands
local function setAllFloatsVerticalScale(newScale)
    if type(newScale) ~= "number" then
        return
    end
    openspace.setPropertyValueSingle(
        "Scene.RAFOS_VerticalScale_Wrapper.Scale.Scale",
        {{ 1.0, 1.0, newScale }}
    )
end

_G["setAllFloatsVerticalScale"] = setAllFloatsVerticalScale

asset.onInitialize(function()
    openspace.addSceneGraphNode(verticalScaleWrapper)
end)

asset.onDeinitialize(function()
    openspace.removeSceneGraphNode(verticalScaleWrapper)
end)

asset.export(verticalScaleWrapper)
asset.export("setAllFloatsVerticalScale", setAllFloatsVerticalScale)

asset.meta = {{
    Name = "RAFOS Vertical Scale Wrapper",
    Description = [[Provides the local tangent-plane parent node for GPU vertical exaggeration of RAFOS floats.]],
    Author = "OpenSpace Team",
    URL = "https://www.openspaceproject.com",
    License = "MIT license"
}}
"""

    wrapper_path = output_dir / "RAFOS_Wrapper.asset"
    wrapper_path.write_text(wrapper_template.strip() + "\n", encoding="utf-8")
    return wrapper_path


def create_openspace_asset(
    df: pd.DataFrame,
    float_id: str,
    output_dir: Path,
    vessel_name: str = "RAFOS Floats",
) -> Path:
    """Create the OpenSpace scene graph .asset file parented to RAFOS_Wrapper.asset."""
    start_time = df["datetime"].min().strftime("%Y-%m-%dT%H:%M:%S.00Z")
    end_time = df["datetime"].max().strftime("%Y-%m-%dT%H:%M:%S.00Z")

    asset_template = f"""local sun = asset.require("scene/solarsystem/sun/transforms")
-- Requiring RAFOS_Wrapper guarantees RAFOS_VerticalScale_Wrapper initializes first
local wrapperAsset = asset.require("./RAFOS_Wrapper.asset")
local parentIdentifier = wrapperAsset.RAFOS_VerticalScale_Wrapper.Identifier

-- Define the float model resource
local floatModel = asset.resource({{
    Name = "{float_id} Model",
    Type = "UrlSynchronization",
    Identifier = "{float_id}_model_res",
    Url = "https://raw.githubusercontent.com/kcollins/openspace_rafos/master/oceanographic_argo_profiling_float.glb",
    Version = 1
}})

-- Load local ENU Cartesian keyframes (meters relative to RAFOS_VerticalScale_Wrapper)
local floatKeyframes = asset.require("./{float_id}_keyframes.asset")

-- Define the float's position inside the scalable tangent-plane frame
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

-- Define the float model to be rendered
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
            Scale = 1000.0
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
                Intensity = 0.5
            }}
        }}
    }},
    GUI = {{
        Name = "{float_id} Model",
        Path = "/Float Tracks/{vessel_name}/{float_id}"
    }}
}}

-- Define the trail inside the same scalable tangent-plane frame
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
        Color = {{ 1.0, 0.5, 0.0 }},
        StartTime = "{start_time}",
        EndTime = "{end_time}",
        SampleInterval = 60,
        EnableFade = true
    }},
    GUI = {{
        Name = "{float_id} Trail",
        Path = "/Float Tracks/{vessel_name}/{float_id}",
        Focusable = false
    }}
}}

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
"""

    asset_path = output_dir / f"{float_id}.asset"
    asset_path.write_text(asset_template.strip() + "\n", encoding="utf-8")
    return asset_path


def create_openspace_keyframes(
    df: pd.DataFrame,
    float_id: str,
    output_dir: Path,
    cruise: str = "RAFOS",
) -> Path:
    """Generate StaticTranslation keyframes in local ENU meters for instant GPU scaling."""
    lines = ["local keyframes = {"]

    for row in tqdm(
        df.itertuples(index=False),
        desc=f"    Building keyframes ({float_id})",
        unit="pts",
        leave=False,
    ):
        iso_time = row.datetime.strftime("%Y-%m-%dT%H:%M:%S")
        entry = f'''  ["{iso_time}"] = {{
    Type = "StaticTranslation",
    Position = {{ {row.east_m:.3f}, {row.north_m:.3f}, {row.up_m:.3f} }},
    Depth = {row.depth_neg:.2f},
    BottomDepth = {row.bottom_neg:.2f},
    Temperature = {row.temp},
    Pressure = {row.pressure}
  }},'''
        lines.append(entry)

    lines.append("}\n")
    lines.append('asset.export("keyframes", keyframes)\n')

    meta = f'''asset.meta = {{
  Name = "Float Track Position: {float_id}",
  Description = [[Local ENU 3D trajectory keyframes for float {float_id} ({cruise}).]],
  Author = "OpenSpace Team",
  URL = "https://www.openspaceproject.com",
  License = "MIT license"
}}'''
    lines.append(meta)

    keyframe_path = output_dir / f"{float_id}_keyframes.asset"
    keyframe_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return keyframe_path


def create_master_asset(
    float_ids: list[str],
    output_dir: Path,
) -> Path:
    """Create RAFOS_Master.asset that loads the wrapper and all float assets cleanly."""
    requires_block = "\n".join(
        f'local float_{fid} = asset.require("./{fid}.asset")' for fid in float_ids
    )

    master_template = f"""local wrapper = asset.require("./RAFOS_Wrapper.asset")

-- Load all float trajectories (each requires RAFOS_Wrapper.asset so parent initializes first)
{requires_block}

asset.export("wrapper", wrapper)
asset.export("setAllFloatsVerticalScale", wrapper.setAllFloatsVerticalScale)

asset.meta = {{
    Name = "RAFOS Floats Master Loader",
    Description = [[Loads the RAFOS vertical scale wrapper and all RAFOS float trajectories.]],
    Author = "OpenSpace Team",
    URL = "https://www.openspaceproject.com",
    License = "MIT license"
}}
"""

    master_path = output_dir / "RAFOS_Master.asset"
    master_path.write_text(master_template.strip() + "\n", encoding="utf-8")
    return master_path


def load_and_clean_csv(csv_path: Path) -> tuple[str, pd.DataFrame]:
    """Read a float depth CSV, validate columns, and parse timestamps."""
    float_id = csv_path.stem.replace("_depth", "")
    df = pd.read_csv(csv_path)
    raw_count = len(df)

    column_map = {
        "Date (yyyy-MMM-dd hh:mm)": "date_str",
        "Latitude (N)": "lat",
        "Longitude (W)": "lon",
        "Temperature (C)": "temp",
        "Pressure (dbar)": "pressure",
        "Bottom Depth (m)": "bottom_depth_m",
        "Depth (m)": "depth_m",
    }

    missing_cols = [col for col in column_map if col not in df.columns]
    if missing_cols:
        raise ValueError(f"Missing expected columns in {csv_path.name}: {missing_cols}")

    df = df.rename(columns=column_map).dropna(subset=list(column_map.values())).copy()
    df["dropped_count"] = raw_count - len(df)
    df["datetime"] = pd.to_datetime(df["date_str"], format="mixed", utc=True)
    df = df.sort_values("datetime").reset_index(drop=True)
    df["depth_neg"] = -abs(df["depth_m"])
    df["bottom_neg"] = -abs(df["bottom_depth_m"])
    return float_id, df


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Convert RAFOS float depth CSVs into OpenSpace v22.0 assets with instant GPU vertical scaling."
    )
    parser.add_argument(
        "-d", "--data-dir", type=Path, default=Path("Data"),
        help="Directory containing *_depth.csv files (default: Data)"
    )
    parser.add_argument(
        "-o", "--output-dir", type=Path, default=Path("Assets"),
        help="Directory to write generated .asset files (default: Assets)"
    )
    parser.add_argument(
        "-p", "--pattern", type=str, default="*_depth.csv",
        help="Glob pattern for discovering float CSVs (default: *_depth.csv)"
    )
    parser.add_argument(
        "-g", "--group", type=str, default="RAFOS Floats",
        help="GUI parent folder name in OpenSpace (default: 'RAFOS Floats')"
    )
    args = parser.parse_args()

    print("=" * 68)
    print("OpenSpace v22.0 RAFOS Float Asset Generator (Instant GPU Scale)")
    print("=" * 68)

    if not args.data_dir.exists():
        raise FileNotFoundError(f"Data directory not found: {args.data_dir}")

    args.output_dir.mkdir(parents=True, exist_ok=True)
    csv_files = sorted(args.data_dir.glob(args.pattern))

    if not csv_files:
        print(f"No files matching '{args.pattern}' found in {args.data_dir}.")
        return

    print(f"Discovered {len(csv_files)} dataset(s): {[f.name for f in csv_files]}")

    datasets: list[tuple[str, pd.DataFrame]] = []
    for csv_path in csv_files:
        datasets.append(load_and_clean_csv(csv_path))

    ref_lat = float(np.mean([df["lat"].mean() for _, df in datasets]))
    ref_lon = float(np.mean([df["lon"].mean() for _, df in datasets]))
    print(f"\nTangent-plane origin: {ref_lat:.4f}° N, {ref_lon:.4f}° E (Altitude = 0 m)")

    wrapper_path = create_wrapper_asset(
        args.output_dir,
        ref_lat=ref_lat,
        ref_lon=ref_lon,
        vessel_name=args.group,
    )
    print(f"[Wrapper] Wrote {wrapper_path}")

    processed_ids: list[str] = []
    for float_id, df in tqdm(datasets, desc="Overall Progress", unit="float"):
        east, north, up = geodetic_to_enu(
            df["lat"].to_numpy(),
            df["lon"].to_numpy(),
            df["depth_neg"].to_numpy(),
            ref_lat,
            ref_lon,
        )
        df["east_m"] = east
        df["north_m"] = north
        df["up_m"] = up

        dropped = int(df["dropped_count"].iloc[0])
        print(f"\n[{float_id}] Valid rows: {len(df):,} (dropped {dropped:,})")
        print(f"  -> Depth range : {df['depth_neg'].min():.2f} m to {df['depth_neg'].max():.2f} m")
        print(f"  -> Local Z span: {df['up_m'].min():.2f} m to {df['up_m'].max():.2f} m")

        asset_path = create_openspace_asset(df, float_id, args.output_dir, vessel_name=args.group)
        keyframe_path = create_openspace_keyframes(df, float_id, args.output_dir, cruise=args.group)
        print(f"  -> Wrote: {asset_path.name}, {keyframe_path.name}")
        processed_ids.append(float_id)

    master_path = create_master_asset(processed_ids, args.output_dir)
    print(f"\n[Master] Wrote {master_path}")
    print("\n" + "=" * 68)
    print("Ready! Load 'Assets/RAFOS_Master.asset' in OpenSpace:")
    print("  1. GUI Slider : Float Tracks -> RAFOS Floats -> Vertical Scale Controller -> Scale")
    print("  2. Lua Slider : setAllFloatsVerticalScale(scale)")
    print("=" * 68)


if __name__ == "__main__":
    main()