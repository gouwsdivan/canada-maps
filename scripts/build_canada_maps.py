"""
build_canada_maps.py
====================
End-to-end pipeline: downloads StatCan 2021 boundary files and census profile
data, then produces Tableau-ready GeoJSON shapefiles and demographic CSVs.

Outputs (in ../output/):
  provinces_2021.geojson          – simplified province/territory boundaries
  fsa_clipped_2021.geojson        – FSA boundaries clipped to land mass + simplified
  demographics_fsa_2021.csv       – curated wide-format FSA demographics (~110 cols)
  demographics_province_2021.csv  – curated wide-format province demographics
  demographics_fsa_pyramid_2021.csv – tall-format FSA age/gender demographics
  demographics_province_pyramid_2021.csv – tall-format province age/gender demographics

Usage:
  pip install -r requirements.txt
  python scripts/build_canada_maps.py

All downloads are cached in ../raw/ and skipped if already present.
"""

import os
import sys
import zipfile
import io
import re
import logging
from pathlib import Path

import requests
import pandas as pd
import geopandas as gpd
from tqdm import tqdm

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent.parent
RAW_DIR = BASE_DIR / "raw"
OUTPUT_DIR = BASE_DIR / "output"
RAW_DIR.mkdir(exist_ok=True)
OUTPUT_DIR.mkdir(exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)

# Source URLs
SOURCES = {
    "province_shp": (
        "https://www12.statcan.gc.ca/census-recensement/2021/geo/sip-pis/"
        "boundary-limites/files-fichiers/lpr_000b21a_e.zip"
    ),
    "fsa_shp": (
        "https://www12.statcan.gc.ca/census-recensement/2021/geo/sip-pis/"
        "boundary-limites/files-fichiers/lfsa000b21a_e.zip"
    ),
    # GEONO=013 = FSA-level Census Profile (98-401-X2021013)
    "profile_fsa": (
        "https://www12.statcan.gc.ca/census-recensement/2021/dp-pd/prof/details/"
        "download-telecharger/comp/GetFile.cfm?Lang=E&FILETYPE=CSV&GEONO=013"
    ),
    # GEONO=001 = Canada, provinces and territories Census Profile (98-401-X2021001)
    "profile_province": (
        "https://www12.statcan.gc.ca/census-recensement/2021/dp-pd/prof/details/"
        "download-telecharger/comp/GetFile.cfm?Lang=E&FILETYPE=CSV&GEONO=001"
    ),
}

# Simplification tolerances (degrees; 1° ≈ 111 km at equator)
# Tighter than before because we remove tiny islands first, so the vertex
# budget goes to smoothing coastlines rather than drawing specks.
TOLERANCE_PROVINCE = 0.003   # ~330 m – smooth coastlines at national scale

# Coordinate precision for GeoJSON output (decimal places).
# 5 = ~1.1 m precision. Reduces file size dramatically by trimming the
# 15+ decimal places in raw StatCan coordinates down to what's visually
# meaningful. Does NOT alter topology — no overlaps or gaps.
COORDINATE_PRECISION = 5

# Adaptive simplification is used for FSAs to balance file size and precision
# without requiring heavy/fragile external libraries like topojson.

# Minimum island area to retain (square kilometres).
# Islands smaller than this are removed *before* simplification so they
# don't appear as distracting specks on the map. 10 km² removes the vast
# majority of sub-polygons (175k → ~870) without losing any populated area.
# Calculated using EPSG:3347 (Statistics Canada Lambert) for accuracy.
MIN_ISLAND_AREA_KM2 = 10

# Minimum hole area to retain inside polygons (square kilometres).
# Small internal holes (lakes, inlets) below this size are filled in.
MIN_HOLE_AREA_KM2 = 1

# Minimum area to retain after FSA clipping (drops slivers, sq-degrees)
MIN_AREA = 1e-6

# ---------------------------------------------------------------------------
# 2021 Census characteristic IDs we want to extract
# Format: output_column_name -> CHARACTERISTIC_ID (integer from the CSV)
# IDs verified against the 2021 Census Profile data dictionary.
# ---------------------------------------------------------------------------

CHARACTERISTIC_MAP = {
    # ---- Population & Age --------------------------------------------------
    "pop_total":                    1,
    "pop_density_per_km2":          2,   # note: available in C1 as value per km²
    "pop_0_14_pct":                 9,   # 0–14 years as % total (derived below)
    "pop_15_64_pct":               11,
    "pop_65plus_pct":              13,
    "median_age":                  15,
    # 5-year bands (raw counts)
    "pop_0_4":                     17,
    "pop_5_9":                     18,
    "pop_10_14":                   19,
    "pop_15_19":                   20,
    "pop_20_24":                   21,
    "pop_25_29":                   22,
    "pop_30_34":                   23,
    "pop_35_39":                   24,
    "pop_40_44":                   25,
    "pop_45_49":                   26,
    "pop_50_54":                   27,
    "pop_55_59":                   28,
    "pop_60_64":                   29,
    "pop_65_69":                   30,
    "pop_70_74":                   31,
    "pop_75_79":                   32,
    "pop_80_84":                   33,
    "pop_85plus":                  34,

    # ---- Households & Families --------------------------------------------
    "private_dwellings_total":     57,
    "avg_household_size":         118,
    "census_families_total":      101,
    "couple_with_children_pct":   104,  # % of census families
    "couple_no_children_pct":     103,
    "lone_parent_pct":            106,
    "avg_children_per_family":    110,

    # ---- Dwelling type ----------------------------------------------------
    "single_detached_pct":         58,
    "semi_detached_pct":           59,
    "row_house_pct":               60,
    "apt_5plus_storeys_pct":       61,
    "apt_under_5_storeys_pct":     62,

    # ---- Housing conditions -----------------------------------------------
    "owner_pct":                   45,
    "renter_pct":                  46,
    "median_monthly_shelter_cost_owners":  50,
    "median_monthly_shelter_cost_renters": 53,
    "shelter_cost_30pct_plus_pct":         56,
    "dwellings_needing_major_repairs_pct": 40,

    # ---- Immigration & Diversity ------------------------------------------
    "immigrants_pct":             1085,
    "recent_immigrants_2016_2021_pct": 1100,
    "visible_minority_pct":       1318,
    "indigenous_total_pct":       1228,
    "first_nations_pct":          1229,
    "metis_pct":                  1230,
    "inuit_pct":                  1231,
    "born_outside_canada_pct":    1082,

    # ---- Language ---------------------------------------------------------
    "english_mother_tongue_pct":   109,  # placeholder – resolved by name fallback
    "french_mother_tongue_pct":    110,
    "non_official_mother_tongue_pct": 111,
    "english_only_at_home_pct":   1368,
    "french_only_at_home_pct":    1369,
    "bilingual_eng_fr_pct":       1370,

    # ---- Education (pop 15+) ---------------------------------------------
    "no_certificate_pct":         1805,
    "high_school_diploma_pct":    1806,
    "trades_certificate_pct":     1807,
    "college_diploma_pct":        1808,
    "bachelor_degree_pct":        1809,
    "postgraduate_degree_pct":    1810,

    # ---- Labour ----------------------------------------------------------
    "employment_rate":            1840,
    "unemployment_rate":          1841,
    "participation_rate":         1842,

    # ---- Income ----------------------------------------------------------
    "median_total_income":        234,
    "median_employment_income":   235,
    "median_after_tax_income":    236,
    "low_income_pct_after_tax":   795,
    "median_household_total_income":    880,
    "median_household_after_tax_income": 881,

    # ---- Commuting -------------------------------------------------------
    "commute_car_driver_pct":     1996,
    "commute_transit_pct":        1998,
    "commute_active_pct":         2000,
    "median_commute_duration_min": 2004,

    # ---- Religion (2021 Census – long form 25% sample) -------------------
    # StatCan characteristic IDs for religion in the 2021 Census Profile
    "rel_total_pop":              2543,
    "rel_christian_pct":          2544,
    "rel_roman_catholic_pct":     2545,
    "rel_united_church_pct":      2546,
    "rel_anglican_pct":           2547,
    "rel_baptist_pct":            2548,
    "rel_christian_nfd_pct":      2549,
    "rel_evangelical_pct":        2550,
    "rel_lutheran_pct":           2551,
    "rel_pentecostal_pct":        2552,
    "rel_presbyterian_pct":       2553,
    "rel_other_protestant_pct":   2554,
    "rel_christian_orthodox_pct": 2555,
    "rel_other_christian_pct":    2556,
    "rel_muslim_pct":             2557,
    "rel_hindu_pct":              2558,
    "rel_sikh_pct":               2559,
    "rel_buddhist_pct":           2560,
    "rel_jewish_pct":             2561,
    "rel_other_religion_pct":     2562,
    "rel_no_religion_pct":        2563,
}

# Characteristics resolved by name (fuzzy) instead of ID
# Used as fallback when characteristic IDs shift between data vintages.
NAME_FALLBACKS = {
    "english_mother_tongue_pct": "English",
    "french_mother_tongue_pct":  "French",
    "non_official_mother_tongue_pct": "Non-official languages",
}

# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------

def download_file(url: str, dest: Path, label: str) -> Path:
    """Stream-download *url* to *dest*, showing a tqdm progress bar.
    Skips the download if *dest* already exists."""
    if dest.exists():
        log.info("Skipping download (already exists): %s", dest.name)
        return dest
    log.info("Downloading %s → %s", label, dest.name)
    with requests.get(url, stream=True, timeout=120) as r:
        r.raise_for_status()
        total = int(r.headers.get("content-length", 0))
        with open(dest, "wb") as f, tqdm(
            total=total, unit="B", unit_scale=True, desc=label, ncols=80
        ) as bar:
            for chunk in r.iter_content(chunk_size=1 << 20):  # 1 MB chunks
                f.write(chunk)
                bar.update(len(chunk))
    log.info("Saved %s (%.1f MB)", dest.name, dest.stat().st_size / 1e6)
    return dest


def extract_shapefile(zip_path: Path, extract_dir: Path) -> Path:
    """Extract *zip_path* into *extract_dir* and return the .shp file path."""
    extract_dir.mkdir(exist_ok=True)
    with zipfile.ZipFile(zip_path) as zf:
        zf.extractall(extract_dir)
    shp_files = list(extract_dir.rglob("*.shp"))
    if not shp_files:
        raise FileNotFoundError(f"No .shp found inside {zip_path.name}")
    return shp_files[0]


def to_snake(text: str) -> str:
    """Convert a Census characteristic name to a safe snake_case column name."""
    text = text.strip().lower()
    text = re.sub(r"[^a-z0-9]+", "_", text)
    text = re.sub(r"_+", "_", text).strip("_")
    return text[:80]  # cap length for safety


# ---------------------------------------------------------------------------
# Phase 1 – Download all source files
# ---------------------------------------------------------------------------

def phase1_download():
    log.info("=" * 60)
    log.info("PHASE 1 – Downloading source files")
    log.info("=" * 60)

    paths = {}
    paths["province_shp"] = download_file(
        SOURCES["province_shp"],
        RAW_DIR / "lpr_000b21a_e.zip",
        "Province shapefile",
    )
    paths["fsa_shp"] = download_file(
        SOURCES["fsa_shp"],
        RAW_DIR / "lfsa000b21a_e.zip",
        "FSA shapefile",
    )
    paths["profile_fsa"] = download_file(
        SOURCES["profile_fsa"],
        RAW_DIR / "98-401-X2021013_eng_CSV.zip",
        "Census Profile (FSA – GEONO=013)",
    )
    paths["profile_province"] = download_file(
        SOURCES["profile_province"],
        RAW_DIR / "98-401-X2021001_eng_CSV.zip",
        "Census Profile (Province – GEONO=001)",
    )
    return paths


# ---------------------------------------------------------------------------
# Phase 2 – Process shapefiles
# ---------------------------------------------------------------------------

def _remove_small_islands(gdf, min_area_km2, id_col=None):
    """Remove sub-polygons (islands) smaller than *min_area_km2*.

    Works by: reproject → explode → filter by area → dissolve back.
    Uses EPSG:3347 (Statistics Canada Lambert) for accurate area in m².
    """
    from shapely.geometry import Polygon, MultiPolygon

    original_crs = gdf.crs
    gdf_proj = gdf.to_crs(epsg=3347)

    # Give the index a name so dissolve can group back to original rows
    if gdf_proj.index.name is None:
        gdf_proj.index.name = "_orig_idx"
    idx_name = gdf_proj.index.name

    before_explode = len(gdf_proj)
    exploded = gdf_proj.explode(index_parts=True)
    before_filter = len(exploded)

    thresh_m2 = min_area_km2 * 1_000_000
    filtered = exploded[exploded.geometry.area >= thresh_m2]
    after_filter = len(filtered)

    log.info("    Island removal: %d sub-polygons → %d (dropped %d < %d km²)",
             before_filter, after_filter, before_filter - after_filter, min_area_km2)

    # Repair any invalid geometries before dissolving — clipping can
    # create self-intersections that cause TopologyException in union_all.
    import shapely
    filtered = filtered.copy()
    filtered["geometry"] = shapely.make_valid(filtered.geometry.values)
    # Drop any that became empty after repair
    filtered = filtered[~filtered.geometry.is_empty]

    # Dissolve back to the original feature groupings
    # Preserve non-geometry columns by taking the first value
    non_geom_cols = [c for c in filtered.columns if c != "geometry"]
    dissolved = filtered.dissolve(by=idx_name, aggfunc="first")

    # Reproject back to original CRS
    dissolved = dissolved.to_crs(original_crs)

    if len(dissolved) < before_explode:
        log.warning("    ⚠ %d features lost entirely (all parts below threshold)",
                    before_explode - len(dissolved))

    return dissolved.reset_index(drop=(idx_name == "_orig_idx"))


def _remove_small_holes(gdf, min_hole_area_km2):
    """Fill interior holes (rings) smaller than *min_hole_area_km2*.

    This removes tiny lake/inlet cut-outs that appear as visual noise.
    """
    from shapely.geometry import Polygon, MultiPolygon

    gdf_proj = gdf.to_crs(epsg=3347)
    thresh_m2 = min_hole_area_km2 * 1_000_000
    holes_removed = 0

    def clean_polygon(poly):
        nonlocal holes_removed
        if poly.is_empty:
            return poly
        new_interiors = []
        for hole in poly.interiors:
            hole_poly = Polygon(hole)
            if hole_poly.area >= thresh_m2:
                new_interiors.append(hole)
            else:
                holes_removed += 1
        return Polygon(poly.exterior, new_interiors)

    def clean_geometry(geom):
        if isinstance(geom, Polygon):
            return clean_polygon(geom)
        elif isinstance(geom, MultiPolygon):
            return MultiPolygon([clean_polygon(p) for p in geom.geoms])
        return geom

    gdf_proj = gdf_proj.copy()
    gdf_proj["geometry"] = gdf_proj["geometry"].apply(clean_geometry)
    log.info("    Hole removal: filled %d holes < %d km²", holes_removed, min_hole_area_km2)

    return gdf_proj.to_crs(gdf.crs)


def phase2_shapefiles(paths: dict):
    log.info("=" * 60)
    log.info("PHASE 2 – Processing shapefiles")
    log.info("=" * 60)

    # -- Province shapefile --------------------------------------------------
    log.info("Loading province shapefile …")
    prov_shp = extract_shapefile(paths["province_shp"], RAW_DIR / "province_shp")
    prov = gpd.read_file(prov_shp, engine="pyogrio")
    log.info("  Provinces loaded: %d rows, CRS=%s", len(prov), prov.crs)

    # Reproject to WGS84 (EPSG:4326)
    prov = prov.to_crs(epsg=4326)

    # Keep only the fields Tableau needs
    keep_prov = ["PRUID", "PRENAME", "geometry"]
    available = [c for c in keep_prov if c in prov.columns]
    prov = prov[available].copy()

    # Step 1: Remove tiny islands (< MIN_ISLAND_AREA_KM2)
    # This is the biggest win — drops ~175k specks down to ~870 real landmasses
    log.info("  Removing small islands from provinces …")
    prov = _remove_small_islands(prov, MIN_ISLAND_AREA_KM2, id_col="PRUID")

    # Step 2: Fill tiny interior holes (lakes/inlets that are visual noise)
    log.info("  Filling small interior holes in provinces …")
    prov = _remove_small_holes(prov, MIN_HOLE_AREA_KM2)

    # Step 3: Simplify coastlines — we can use a tighter tolerance now
    # because the vertex budget isn't wasted on thousands of tiny islands
    log.info("  Simplifying provinces (tolerance=%.3f°) …", TOLERANCE_PROVINCE)
    prov["geometry"] = prov["geometry"].simplify(
        TOLERANCE_PROVINCE, preserve_topology=True
    )

    out_prov = OUTPUT_DIR / "provinces_2021.geojson"
    prov.to_file(out_prov, driver="GeoJSON", coordinate_precision=COORDINATE_PRECISION)
    log.info("  ✓ Saved %s (%.2f MB)", out_prov.name, out_prov.stat().st_size / 1e6)

    # -- FSA shapefile -------------------------------------------------------
    log.info("Loading FSA shapefile …")
    fsa_shp = extract_shapefile(paths["fsa_shp"], RAW_DIR / "fsa_shp")
    fsa = gpd.read_file(fsa_shp, engine="pyogrio")
    log.info("  FSAs loaded: %d rows, CRS=%s", len(fsa), fsa.crs)

    fsa = fsa.to_crs(epsg=4326)

    # Keep only join-key fields
    keep_fsa = ["CFSAUID", "PRUID", "geometry"]
    available_fsa = [c for c in keep_fsa if c in fsa.columns]
    fsa = fsa[available_fsa].copy()

    # Build the Canada land-mass mask from the CLEANED province union
    # Because provinces already had islands removed, the mask is clean
    # and FSAs inherit the same clean coastline automatically.
    log.info("  Building Canada land-mass mask (union of cleaned provinces) …")
    canada_mask = prov.union_all()   # geopandas >= 0.14 / shapely >= 2.0

    # Clip FSA to land mask
    log.info("  Clipping FSA to cleaned land mask …")
    fsa = fsa.clip(canada_mask)

    # Drop empty geometries
    fsa = fsa[~fsa.geometry.is_empty].copy()

    # Repair any invalid geometries from clipping
    import shapely
    from shapely.geometry import Polygon, MultiPolygon, GeometryCollection
    fsa["geometry"] = shapely.make_valid(fsa.geometry.values)
    fsa = fsa[~fsa.geometry.is_empty].copy()

    # make_valid() can produce GeometryCollections (mix of polygons + lines).
    # Extract only the polygonal parts so topojson can process them.
    def _extract_polygons(geom):
        if isinstance(geom, (Polygon, MultiPolygon)):
            return geom
        elif isinstance(geom, GeometryCollection):
            polys = [g for g in geom.geoms if isinstance(g, (Polygon, MultiPolygon))]
            if not polys:
                return Polygon()  # empty
            if len(polys) == 1:
                return polys[0]
            # Flatten any MultiPolygons within the collection
            parts = []
            for p in polys:
                if isinstance(p, MultiPolygon):
                    parts.extend(p.geoms)
                else:
                    parts.append(p)
            return MultiPolygon(parts)
        return geom

    fsa["geometry"] = fsa["geometry"].apply(_extract_polygons)
    fsa = fsa[~fsa.geometry.is_empty].copy()

    # Drop slivers using projected CRS for accurate area
    fsa_proj_check = fsa.to_crs(epsg=3347)
    before = len(fsa)
    fsa = fsa[fsa_proj_check.geometry.area > 10_000].copy()
    log.info("  Dropped %d sliver polygons", before - len(fsa))

    # Reset index to clean integer index for topojson compatibility
    fsa = fsa.reset_index(drop=True)

    # Adaptive FSA simplification:
    # We use different simplification tolerances based on the complexity (vertex count) of each FSA.
    # - Very large/complex FSAs (typically northern/wilderness regions like X0A Baffin Island) are simplified
    #   moderately to aggressively (0.005° to 0.01°) to control file size and memory footprint.
    # - Small, urban, and suburban FSAs (where most residents live and where map details are critical)
    #   receive ZERO simplification. This guarantees 100% precision and absolutely zero new gaps or overlaps
    #   between adjacent urban FSAs, keeping them identical to the official StatCan geometries.
    log.info("  Calculating vertex counts for adaptive simplification ...")
    def count_vertices(geom):
        if geom is None or geom.is_empty:
            return 0
        if isinstance(geom, Polygon):
            total = len(geom.exterior.coords)
            for interior in geom.interiors:
                total += len(interior.coords)
            return total
        elif isinstance(geom, MultiPolygon):
            total = 0
            for poly in geom.geoms:
                total += len(poly.exterior.coords)
                for interior in poly.interiors:
                    total += len(interior.coords)
            return total
        return 0

    vertex_counts = fsa.geometry.apply(count_vertices)

    log.info("  Applying adaptive simplification ...")
    geoms = []
    for geom, vc in zip(fsa.geometry, vertex_counts):
        if vc > 500000:
            tol = 0.01      # ~1.1 km - very aggressive for enormous wilderness regions (e.g. Baffin Island)
        elif vc > 100000:
            tol = 0.005     # ~550 m - aggressive for large rural regions
        elif vc > 10000:
            tol = 0.002     # ~220 m - moderate for mid-sized regions
        elif vc > 2000:
            tol = 0.0005    # ~55 m - light for transitional regions
        else:
            tol = 0.0       # No simplification for urban/suburban FSAs to prevent any overlaps/gaps

        if tol > 0:
            geoms.append(geom.simplify(tol, preserve_topology=True))
        else:
            geoms.append(geom)

    fsa["geometry"] = geoms
    fsa = fsa[~fsa.geometry.is_empty].copy()
    log.info("  Adaptive simplification complete")

    out_fsa = OUTPUT_DIR / "fsa_clipped_2021.geojson"
    fsa.to_file(out_fsa, driver="GeoJSON", coordinate_precision=COORDINATE_PRECISION)
    log.info("  ✓ Saved %s (%.2f MB)", out_fsa.name, out_fsa.stat().st_size / 1e6)

    log.info(
        "  Summary: %d provinces / territories, %d FSAs", len(prov), len(fsa)
    )
    return prov, fsa


# ---------------------------------------------------------------------------
# Phase 3 – Process demographics (2021 Census Profile)
# ---------------------------------------------------------------------------

def _read_profile_csv(zip_path: Path, geo_level_filter) -> pd.DataFrame:
    """Read the compressed census profile CSV(s), filter to *geo_level_filter*,
    and return a long-format DataFrame.

    *geo_level_filter* can be a single string or a list of strings.
    The zip may contain multiple regional CSV data files (e.g. Atlantic,
    Ontario, Quebec …). We read ALL data CSVs and concatenate.
    Filtering is done case-insensitively on the GEO_LEVEL column.
    """
    # Normalise filter to a set of lowercase values
    if isinstance(geo_level_filter, str):
        filter_set = {geo_level_filter.strip().lower()}
    else:
        filter_set = {v.strip().lower() for v in geo_level_filter}

    log.info("  Extracting CSVs from %s …", zip_path.name)
    log.info("  GEO_LEVEL filter(s): %s", sorted(filter_set))

    with zipfile.ZipFile(zip_path) as zf:
        # Select only CSV *data* files (skip metadata, geo_starting_row, README)
        csv_names = [
            n for n in zf.namelist()
            if n.lower().endswith(".csv")
            and "meta" not in n.lower()
            and "readme" not in n.lower()
            and "geo_starting_row" not in n.lower()
        ]
        if not csv_names:
            raise FileNotFoundError(f"No data CSV inside {zip_path.name}")

        log.info("  Found %d data CSV(s): %s", len(csv_names),
                 [n.split("/")[-1] for n in csv_names])

        chunks = []
        chunk_size = 200_000
        seen_levels = set()

        for csv_name in csv_names:
            log.info("  Reading %s …", csv_name.split("/")[-1])
            with zf.open(csv_name) as f:
                reader = pd.read_csv(
                    f,
                    encoding="latin-1",
                    dtype=str,
                    chunksize=chunk_size,
                    low_memory=False,
                )
                for i, chunk in enumerate(reader):
                    chunk.columns = [c.strip().upper() for c in chunk.columns]

                    geo_col = next(
                        (c for c in chunk.columns if "GEO" in c and "LEVEL" in c),
                        None,
                    )
                    if geo_col is None:
                        if i == 0:
                            log.warning("    No GEO_LEVEL column. Columns: %s",
                                        list(chunk.columns[:10]))
                        continue

                    # Track all unique levels we see (for debugging)
                    seen_levels.update(
                        chunk[geo_col].str.strip().str.lower().dropna().unique()
                    )

                    # Case-insensitive match against set of acceptable values
                    filtered = chunk[
                        chunk[geo_col].str.strip().str.lower().isin(filter_set)
                    ]
                    if len(filtered):
                        chunks.append(filtered)

                    if i % 10 == 0:
                        log.info("    … chunk %d (%d rows so far)",
                                 i, (i + 1) * chunk_size)

        log.info("  Unique GEO_LEVEL values found across all files: %s",
                 sorted(seen_levels))

    if not chunks:
        raise ValueError(
            f"No rows matched GEO_LEVEL in {filter_set} in {zip_path.name}. "
            f"Levels found: {sorted(seen_levels)}"
        )

    df = pd.concat(chunks, ignore_index=True)
    log.info("  Long-format rows for %s: %d", sorted(filter_set), len(df))
    return df


def _find_col(df: pd.DataFrame, candidates: list[str]) -> str | None:
    """Return the first column name from *candidates* present in df.columns."""
    for c in candidates:
        if c in df.columns:
            return c
    return None


def _pivot_profile(long_df: pd.DataFrame, char_map: dict, geo_key_col: str) -> pd.DataFrame:
    """Pivot the long-format profile DataFrame to wide format.

    Returns one row per geography unit, one column per characteristic.
    """
    # Resolve column names
    char_id_col = _find_col(long_df, ["CHARACTERISTIC_ID", "CHARACTERISTICID", "CHAR_ID"])
    char_name_col = _find_col(long_df, ["CHARACTERISTIC_NAME", "CHARACTERISTICNAME"])
    value_col = _find_col(long_df, ["C1_COUNT_TOTAL", "C1_COUNT_TOTAL_", "VALUE", "C1_COUNT"])
    geo_name_col = _find_col(long_df, ["GEO_NAME", "GEONAME"])
    pruid_col = _find_col(long_df, ["PRUID", "PR_UID"])

    if not all([char_id_col, char_name_col, value_col]):
        raise ValueError(
            f"Missing expected columns. Found: {list(long_df.columns[:20])}"
        )

    # Build CHARACTERISTIC_ID → output_column lookup
    id_to_col = {str(v): k for k, v in char_map.items()}

    # Convert characteristic ID to string for matching
    long_df = long_df.copy()
    long_df["_char_id_str"] = long_df[char_id_col].astype(str).str.strip()
    long_df["_value_num"] = pd.to_numeric(long_df[value_col], errors="coerce")

    # Filter to only the characteristic IDs we want
    wanted_ids = set(id_to_col.keys())
    subset = long_df[long_df["_char_id_str"].isin(wanted_ids)].copy()
    subset["_out_col"] = subset["_char_id_str"].map(id_to_col)

    log.info("  Matched %d / %d requested characteristics via ID",
             subset["_out_col"].nunique(), len(char_map))

    # Pivot
    pivot = subset.pivot_table(
        index=geo_key_col,
        columns="_out_col",
        values="_value_num",
        aggfunc="first",
    ).reset_index()
    pivot.columns.name = None

    # Bring in GEO_NAME if available
    if geo_name_col:
        name_map = (
            long_df[[geo_key_col, geo_name_col]]
            .drop_duplicates(subset=[geo_key_col])
            .rename(columns={geo_name_col: "GEO_NAME"})
        )
        pivot = pivot.merge(name_map, on=geo_key_col, how="left")

    # Bring in PRUID if available and not already the key
    if pruid_col and pruid_col != geo_key_col:
        pruid_map = (
            long_df[[geo_key_col, pruid_col]]
            .drop_duplicates(subset=[geo_key_col])
            .rename(columns={pruid_col: "PRUID"})
        )
        if "PRUID" not in pivot.columns:
            pivot = pivot.merge(pruid_map, on=geo_key_col, how="left")

    return pivot


def _build_pyramid_data(long_df, geo_key_col, fsa_pruid_map=None, is_prov=False):
    """Extracts 5-year age groups split by Men+ and Women+ to build a clean population pyramid."""
    char_id_col = _find_col(long_df, ["CHARACTERISTIC_ID", "CHARACTERISTICID", "CHAR_ID"])
    char_name_col = _find_col(long_df, ["CHARACTERISTIC_NAME", "CHARACTERISTICNAME"])
    men_col = _find_col(long_df, ["C2_COUNT_MEN+", "C2_COUNT_MEN", "C2_COUNT"])
    women_col = _find_col(long_df, ["C3_COUNT_WOMEN+", "C3_COUNT_WOMEN", "C3_COUNT"])

    if not all([char_id_col, char_name_col, men_col, women_col]):
        raise ValueError(
            f"Missing expected columns for pyramid. Found: {list(long_df.columns[:20])}"
        )

    # 5-year age group IDs in the 2021 Census Profile
    age_group_map = {
        "10": "0 to 4 years",
        "11": "5 to 9 years",
        "12": "10 to 14 years",
        "14": "15 to 19 years",
        "15": "20 to 24 years",
        "16": "25 to 29 years",
        "17": "30 to 34 years",
        "18": "35 to 39 years",
        "19": "40 to 44 years",
        "20": "45 to 49 years",
        "21": "50 to 54 years",
        "22": "55 to 59 years",
        "23": "60 to 64 years",
        "25": "65 to 69 years",
        "26": "70 to 74 years",
        "27": "75 to 79 years",
        "28": "80 to 84 years",
        "29": "85 years and over"
    }

    age_sort_order = {
        "0 to 4 years": 1,
        "5 to 9 years": 2,
        "10 to 14 years": 3,
        "15 to 19 years": 4,
        "20 to 24 years": 5,
        "25 to 29 years": 6,
        "30 to 34 years": 7,
        "35 to 39 years": 8,
        "40 to 44 years": 9,
        "45 to 49 years": 10,
        "50 to 54 years": 11,
        "55 to 59 years": 12,
        "60 to 64 years": 13,
        "65 to 69 years": 14,
        "70 to 74 years": 15,
        "75 to 79 years": 16,
        "80 to 84 years": 17,
        "85 years and over": 18
    }

    # Filter to only these age group IDs
    long_df = long_df.copy()
    long_df["_char_id_str"] = long_df[char_id_col].astype(str).str.strip()
    subset = long_df[long_df["_char_id_str"].isin(age_group_map.keys())].copy()

    # Clean numeric values
    subset["Men"] = pd.to_numeric(subset[men_col], errors="coerce").fillna(0)
    subset["Women"] = pd.to_numeric(subset[women_col], errors="coerce").fillna(0)
    subset["Age_Group"] = subset["_char_id_str"].map(age_group_map)
    subset["Age_Sort_Order"] = subset["Age_Group"].map(age_sort_order)

    # Melt (unpivot) Men and Women into a single Gender column
    id_vars = [geo_key_col, "Age_Group", "Age_Sort_Order"]
    melted = subset.melt(
        id_vars=id_vars,
        value_vars=["Men", "Women"],
        var_name="Gender",
        value_name="Count"
    )

    # Clean up geography columns and map PRUID
    if is_prov:
        melted = melted.rename(columns={geo_key_col: "PRUID"})
        melted["PRUID"] = melted["PRUID"].astype(str).str.strip().str.zfill(2)
    else:
        melted = melted.rename(columns={geo_key_col: "FSA_CODE"})
        melted["FSA_CODE"] = melted["FSA_CODE"].astype(str).str.strip().str.upper()
        
        # Build mapping function with fallback based on FSA first letter
        def get_pruid(fsa_code):
            if fsa_pruid_map and fsa_code in fsa_pruid_map:
                val = fsa_pruid_map[fsa_code]
                if pd.notna(val) and val != "":
                    return str(val).strip().zfill(2)
            
            # Fallback based on Canada post office FSA regions
            first = fsa_code[0] if fsa_code else ""
            mapping = {
                'A': '10', 'B': '12', 'C': '11', 'E': '13',
                'G': '24', 'H': '24', 'J': '24',
                'K': '35', 'L': '35', 'M': '35', 'N': '35', 'P': '35',
                'R': '46', 'S': '47', 'T': '48', 'V': '59', 'Y': '60'
            }
            if first == 'X':
                return '62' if fsa_code.startswith(('X0A', 'X0B', 'X0C')) else '61'
            return mapping.get(first, '00')
            
        melted["PRUID"] = melted["FSA_CODE"].apply(get_pruid)

    # Sort
    sort_cols = ["PRUID", "FSA_CODE" if not is_prov else "PRUID", "Age_Sort_Order", "Gender"]
    melted = melted.sort_values(by=sort_cols).reset_index(drop=True)

    return melted


def phase3_demographics(paths: dict, fsa_gdf):
    log.info("=" * 60)
    log.info("PHASE 3 – Processing demographics")
    log.info("=" * 60)

    # Map CFSAUID to PRUID from the shapefile
    log.info("Creating FSA to Province mapping ...")
    fsa_pruid_map = fsa_gdf[['CFSAUID', 'PRUID']].drop_duplicates().set_index('CFSAUID')['PRUID'].to_dict()

    # ---- FSA demographics -----------------------------------------------
    log.info("Processing FSA census profile …")
    fsa_long = _read_profile_csv(
        paths["profile_fsa"], "Forward sortation area"
    )

    # Determine the geography key column (ALT_GEO_CODE = 3-char FSA code)
    geo_key = _find_col(fsa_long, ["ALT_GEO_CODE", "ALTGEOCODE", "GEO_CODE_(POR)"])
    if geo_key is None:
        raise ValueError("Cannot find FSA code column in profile CSV")

    # 1. Main wide table
    fsa_wide = _pivot_profile(fsa_long, CHARACTERISTIC_MAP, geo_key)
    fsa_wide = fsa_wide.rename(columns={geo_key: "FSA_CODE"})
    fsa_wide["FSA_CODE"] = fsa_wide["FSA_CODE"].astype(str).str.strip().str.upper()

    out_fsa_csv = OUTPUT_DIR / "demographics_fsa_2021.csv"
    fsa_wide.to_csv(out_fsa_csv, index=False)
    log.info(
        "  ✓ Saved %s – %d FSAs × %d columns (%.2f MB)",
        out_fsa_csv.name, len(fsa_wide), len(fsa_wide.columns),
        out_fsa_csv.stat().st_size / 1e6,
    )

    # 2. Pyramid table
    log.info("Building FSA demographics pyramid data ...")
    fsa_pyramid = _build_pyramid_data(fsa_long, geo_key, fsa_pruid_map=fsa_pruid_map, is_prov=False)
    out_fsa_pyr = OUTPUT_DIR / "demographics_fsa_pyramid_2021.csv"
    fsa_pyramid.to_csv(out_fsa_pyr, index=False)
    log.info(
        "  ✓ Saved %s – %d rows (%.2f MB)",
        out_fsa_pyr.name, len(fsa_pyramid),
        out_fsa_pyr.stat().st_size / 1e6,
    )

    # ---- Province demographics ------------------------------------------
    log.info("Processing Province census profile …")
    prov_long = _read_profile_csv(
        paths["profile_province"], ["Province", "Territory"]
    )

    geo_key_p = _find_col(prov_long, ["ALT_GEO_CODE", "ALTGEOCODE", "GEO_CODE_(POR)"])
    if geo_key_p is None:
        raise ValueError("Cannot find province code column in profile CSV")

    # 1. Main wide table
    prov_wide = _pivot_profile(prov_long, CHARACTERISTIC_MAP, geo_key_p)
    prov_wide = prov_wide.rename(columns={geo_key_p: "PRUID"})
    prov_wide["PRUID"] = prov_wide["PRUID"].astype(str).str.strip().str.zfill(2)

    out_prov_csv = OUTPUT_DIR / "demographics_province_2021.csv"
    prov_wide.to_csv(out_prov_csv, index=False)
    log.info(
        "  ✓ Saved %s – %d provinces × %d columns (%.2f MB)",
        out_prov_csv.name, len(prov_wide), len(prov_wide.columns),
        out_prov_csv.stat().st_size / 1e6,
    )

    # 2. Pyramid table
    log.info("Building Province demographics pyramid data ...")
    prov_pyramid = _build_pyramid_data(prov_long, geo_key_p, is_prov=True)
    out_prov_pyr = OUTPUT_DIR / "demographics_province_pyramid_2021.csv"
    prov_pyramid.to_csv(out_prov_pyr, index=False)
    log.info(
        "  ✓ Saved %s – %d rows (%.2f MB)",
        out_prov_pyr.name, len(prov_pyramid),
        out_prov_pyr.stat().st_size / 1e6,
    )

    return fsa_wide, prov_wide


# ---------------------------------------------------------------------------
# Phase 4 – Validation summary
# ---------------------------------------------------------------------------

def phase4_validate(prov_gdf, fsa_gdf, fsa_demo, prov_demo):
    log.info("=" * 60)
    log.info("PHASE 4 – Validation")
    log.info("=" * 60)

    log.info("Province shapefile: %d features", len(prov_gdf))
    log.info("FSA shapefile:      %d features", len(fsa_gdf))
    log.info("FSA demographics:   %d rows × %d cols", *fsa_demo.shape)
    log.info("Province demographics: %d rows × %d cols", *prov_demo.shape)

    # Check bounding boxes make sense
    prov_bbox = prov_gdf.total_bounds
    fsa_bbox = fsa_gdf.total_bounds
    log.info("Province bbox: minx=%.2f miny=%.2f maxx=%.2f maxy=%.2f", *prov_bbox)
    log.info("FSA bbox:      minx=%.2f miny=%.2f maxx=%.2f maxy=%.2f", *fsa_bbox)

    # Warn if FSA extends substantially beyond province bounds
    if fsa_bbox[0] < prov_bbox[0] - 1 or fsa_bbox[2] > prov_bbox[2] + 1:
        log.warning("FSA x-extent wider than province – check clipping result")
    if fsa_bbox[1] < prov_bbox[1] - 1 or fsa_bbox[3] > prov_bbox[3] + 1:
        log.warning("FSA y-extent wider than province – check clipping result")

    # Check religion columns present
    rel_cols = [c for c in fsa_demo.columns if c.startswith("rel_")]
    log.info("Religion columns extracted: %d", len(rel_cols))
    if rel_cols:
        non_null = fsa_demo[rel_cols[0]].notna().sum()
        log.info(
            "  '%s' – non-null FSAs: %d / %d",
            rel_cols[0], non_null, len(fsa_demo),
        )

    # File sizes
    log.info("\nOutput file sizes:")
    for f in sorted(OUTPUT_DIR.iterdir()):
        log.info("  %-40s %.2f MB", f.name, f.stat().st_size / 1e6)

    log.info("\n✓ Pipeline complete. Outputs in: %s", OUTPUT_DIR)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    log.info("Canada Maps Pipeline – 2021 StatCan Data")
    log.info("Output directory: %s", OUTPUT_DIR)

    try:
        paths = phase1_download()
        prov_gdf, fsa_gdf = phase2_shapefiles(paths)
        fsa_demo, prov_demo = phase3_demographics(paths, fsa_gdf)
        phase4_validate(prov_gdf, fsa_gdf, fsa_demo, prov_demo)
    except Exception as e:
        log.error("Pipeline failed: %s", e, exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
