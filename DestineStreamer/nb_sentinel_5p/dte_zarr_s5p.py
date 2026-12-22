"""
Helpers for accessing the Sentinel-5P Zarr cubes through the streamer's Zarr proxy API,
the same way nb_climate/dte_zarr.py does for the climate streams:
stream overview -> launch code -> Zarr token -> Zarr HTTP store -> dask/xarray.
"""

import os
from urllib.parse import urlparse

import dask.array as da
import pandas as pd
import requests
import rioxarray  # noqa: F401  adds .rio to xarray
import xarray as xr
import zarr
import zarrav1  # noqa: F401  registers the DTE zarr codec on import
from obstore.store import HTTPStore
from zarr.storage import ObjectStore

# Override with e.g. DTE_API_BASE_URL="http://127.0.0.1:8081" to hit a locally
# running dte_api_v2 instead of the prod server.
API_BASE_URL = os.environ.get("DTE_API_BASE_URL", "https://streamer.destine.eu/api")

ENDPOINT_S5P_OVERVIEW = f"{API_BASE_URL}/streaming/5p/data/overview"
ENDPOINT_LAUNCHCODE = f"{API_BASE_URL}/statonedge/zarr/launch/prefix"
ENDPOINT_ZARR_TOKEN = f"{API_BASE_URL}/statonedge/zarr/auth/launch"
API_ZARR_BASE_URL = f"{API_BASE_URL}/statonedge/zarr"


def _auth_headers(token: str) -> dict:
    return {"Accept": "application/json", "Authorization": f"Bearer {token}"}


def _raise_for_status(response: requests.Response, step: str) -> None:
    try:
        response.raise_for_status()
    except requests.exceptions.HTTPError as exc:
        raise requests.exceptions.HTTPError(
            f"{step} failed ({response.status_code}): {response.text}",
            response=response,
        ) from exc


def get_s5p_overview(token: str) -> dict:
    """Fetches the published Sentinel-5P streams, keyed by short_name (e.g. "ch4", "no2")."""
    response = requests.get(ENDPOINT_S5P_OVERVIEW, headers=_auth_headers(token))
    _raise_for_status(response, "fetching Sentinel-5P overview")
    return response.json()


def s5p_overview_table(overview: dict) -> pd.DataFrame:
    """The overview as a display-friendly table, one row per variable."""
    return pd.DataFrame.from_dict(overview, orient="index")


def _get_zarr_token(prefix: str, token: str) -> tuple[str, str]:
    response = requests.post(
        ENDPOINT_LAUNCHCODE,
        headers=_auth_headers(token),
        json={"allowed_prefix": prefix, "dataset_id": prefix},
    )
    _raise_for_status(response, "requesting launch code")
    body = response.json()

    response = requests.post(
        ENDPOINT_ZARR_TOKEN,
        headers=_auth_headers(token),
        json={"launch_code": body["launch_code"]},
    )
    _raise_for_status(response, "requesting zarr token")
    return response.json()["access_token"], body["allowed_prefix"]


def open_s5p(token: str, variable: str) -> xr.DataArray:
    """
    Opens the whole archive of one Sentinel-5P variable as a lazily-loaded,
    geo-referenced xarray.DataArray with time, latitude and longitude coordinates,
    backed by dask and the streamer's Zarr proxy.

    The variable's stream_file is an S3 URI of its Zarr store,
    e.g. s3://dte-streams-bucket/sentinel-5p/no2_rav1e.zarr.
    """
    overview = get_s5p_overview(token)
    if variable not in overview:
        raise KeyError(f"{variable!r} not in the Sentinel-5P overview: {list(overview)}")

    stream_file = urlparse(overview[variable]["stream_file"])
    bucket, prefix = stream_file.netloc, stream_file.path.strip("/")
    zarr_token, allowed_prefix = _get_zarr_token(prefix, token)

    store_url = f"{API_ZARR_BASE_URL}/{bucket}/{allowed_prefix}"
    obs_store = HTTPStore.from_url(
        store_url,
        client_options={
            "default_headers": {"Authorization": f"Bearer {zarr_token}"},
            # obstore is https-only by default; only relaxed for a local http DTE_API_BASE_URL
            "allow_http": store_url.startswith("http://"),
        },
    )
    zarr_store = ObjectStore(obs_store, read_only=True)

    def open_var(name):
        return zarr.open_array(zarr_store, path=name, mode="r")

    arr = open_var(variable)
    zarrav1.configure_zarr_array(arr)  # needed for the chunks at the grid edges

    days = open_var("time")[:]  # days since 1970-01-01
    lat = open_var("lat")[:]
    lon = open_var("lon")[:]

    data = xr.DataArray(
        da.from_zarr(arr),
        dims=("time", "latitude", "longitude"),
        coords={"time": pd.to_datetime(days, unit="D"), "latitude": lat, "longitude": lon},
        name=variable,
        attrs={"long_name": arr.attrs["long_name"], "units": arr.attrs["units"]},
    )
    return data.rio.write_crs("EPSG:4326")
