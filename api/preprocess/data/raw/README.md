# Raw upstream downloads (local only)

These files are **not** committed. They are offline inputs for `api/preprocess/` and are not required to run the Flask API or SPA.

Place (or re-download) sources here before regenerating normalized tables or hourly profiles. The Zenodo preprocess deposit includes a copy of this `raw/` tree for offline reproduction.

## ERA5 temperature (via Open-Meteo)

`era5_open_meteo/` holds hourly 2 m temperature at REPSA country centroids for 2016–2025, downloaded with:

```bash
python api/preprocess/pipeline/download_era5_open_meteo_centroids.py
```

This uses the Open-Meteo Historical Weather API (ERA5 reanalysis backend). It is not a direct Copernicus CDS dump; no `~/.cdsapirc` is required. For national aggregates or official CDS NetCDF, configure the CDS API separately.
