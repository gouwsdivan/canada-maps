# Canada Maps — 2021 Census Demographics for Tableau

Tableau-ready GeoJSON shapefiles and demographic CSVs built from
Statistics Canada 2021 Census data.

## Output Files

All files are in `output/`:

| File | Description |
|---|---|
| `provinces_2021.geojson` | Simplified province/territory boundaries (13 features) |
| `fsa_clipped_2021.geojson` | FSA boundaries **clipped to cleaned province land mass** (1,642 features) |
| `demographics_fsa_2021.csv` | Wide-format FSA demographics (~96 columns, 1,646 FSAs) |
| `demographics_province_2021.csv` | Wide-format province demographics (~97 columns, 13 rows) |

### Geometry Cleanup

Before simplification, the raw StatCan province shapefile contains ~175,000
sub-polygons (mostly tiny uninhabited islands). The pipeline applies three
cleaning steps to the **province** layer, which then propagates to FSAs via
the clip mask:

1. **Island removal** — sub-polygons smaller than 10 km² are dropped
   (175,779 → 867). Uses EPSG:3347 (Statistics Canada Lambert) for accurate
   area calculation.
2. **Hole filling** — interior holes (tiny lakes/inlets) smaller than 1 km²
   are filled in (~71 holes removed).
3. **Simplification** — Douglas-Peucker with tighter tolerances than the
   original (see below), which is now possible because the vertex budget
   isn't wasted on thousands of specks.

The FSA shapefile is then clipped against the union of all cleaned province
boundaries. This means FSAs conform to the cleaned province outline, and
switching between Province and FSA map layers in Tableau looks seamless.

## Connecting in Tableau

### Layer 1 — Province Map

1. **Data Source → Connect → Spatial file** → select `output/provinces_2021.geojson`
2. **Add** → Text file → select `output/demographics_province_2021.csv`
3. Create a **relationship** between them on `PRUID = PRUID`
4. Create a map sheet: drag `Geometry` to the canvas, colour by any demographic column

### Layer 2 — FSA Map

1. **Data Source → Connect → Spatial file** → select `output/fsa_clipped_2021.geojson`
2. **Add** → Text file → select `output/demographics_fsa_2021.csv`
3. Create a **relationship** between them on `CFSAUID = FSA_CODE`
4. Create a map sheet: drag `Geometry` to the canvas, colour by any demographic column

### Dual-Layer Dashboard

1. Create a Dashboard
2. Add both map sheets
3. Use a parameter or filter to toggle between Province and FSA views
4. Both layers will align perfectly since FSAs are clipped to province boundaries

## Demographic Columns

### Population & Age
`pop_total`, `pop_density_per_km2`, `median_age`, `pop_0_14_pct`, `pop_15_64_pct`,
`pop_65plus_pct`, plus 5-year age bands (`pop_0_4` through `pop_85plus`)

### Households & Families
`private_dwellings_total`, `avg_household_size`, `census_families_total`,
`couple_with_children_pct`, `couple_no_children_pct`, `lone_parent_pct`,
`avg_children_per_family`

### Dwelling Type
`single_detached_pct`, `semi_detached_pct`, `row_house_pct`,
`apt_5plus_storeys_pct`, `apt_under_5_storeys_pct`

### Housing
`owner_pct`, `renter_pct`, `median_monthly_shelter_cost_owners`,
`median_monthly_shelter_cost_renters`, `shelter_cost_30pct_plus_pct`,
`dwellings_needing_major_repairs_pct`

### Immigration & Diversity
`immigrants_pct`, `recent_immigrants_2016_2021_pct`, `visible_minority_pct`,
`indigenous_total_pct`, `first_nations_pct`, `metis_pct`, `inuit_pct`,
`born_outside_canada_pct`

### Language
`english_mother_tongue_pct`, `french_mother_tongue_pct`,
`non_official_mother_tongue_pct`, `english_only_at_home_pct`,
`french_only_at_home_pct`, `bilingual_eng_fr_pct`

### Education (pop 15+)
`no_certificate_pct`, `high_school_diploma_pct`, `trades_certificate_pct`,
`college_diploma_pct`, `bachelor_degree_pct`, `postgraduate_degree_pct`

### Labour
`employment_rate`, `unemployment_rate`, `participation_rate`

### Income
`median_total_income`, `median_employment_income`, `median_after_tax_income`,
`low_income_pct_after_tax`, `median_household_total_income`,
`median_household_after_tax_income`

### Commuting
`commute_car_driver_pct`, `commute_transit_pct`, `commute_active_pct`,
`median_commute_duration_min`

### Religion (2021 Census long-form, 25% sample)
`rel_total_pop`, `rel_christian_pct`, `rel_roman_catholic_pct`,
`rel_united_church_pct`, `rel_anglican_pct`, `rel_baptist_pct`,
`rel_christian_nfd_pct`, `rel_evangelical_pct`, `rel_lutheran_pct`,
`rel_pentecostal_pct`, `rel_presbyterian_pct`, `rel_other_protestant_pct`,
`rel_christian_orthodox_pct`, `rel_other_christian_pct`, `rel_muslim_pct`,
`rel_hindu_pct`, `rel_sikh_pct`, `rel_buddhist_pct`, `rel_jewish_pct`,
`rel_other_religion_pct`, `rel_no_religion_pct`

> **Note:** Religion data comes from the 2021 Census long-form questionnaire
> (25% sample). Some small FSAs may show null values due to StatCan suppression
> for confidentiality.

## Data Sources

| Source | URL |
|---|---|
| Province boundaries | `GEONO=001` from StatCan Census Profile Downloads |
| FSA boundaries | StatCan 2021 Census FSA Boundary File (`lfsa000b21a_e.zip`) |
| FSA demographics | `GEONO=013` (98-401-X2021013) |
| Province demographics | `GEONO=001` (98-401-X2021001) |

## Rebuilding

```bash
pip install -r requirements.txt
python scripts/build_canada_maps.py
```

Downloads are cached in `raw/` and skipped if already present.
To force a full rebuild, delete the `output/` directory.

## Simplification & File Sizes

| Layer | Tolerance | Min Island | File Size |
|---|---|---|---|
| Province | 0.01° (~1.1 km) | 10 km² | ~2.9 MB |
| FSA | 0.005° (~550 m) | inherited from province clip | ~12.5 MB |

These values are tuned for national-scale Tableau dashboards.
Coastlines are smooth, tiny island specks are removed, and files are
small enough for responsive Tableau performance.
