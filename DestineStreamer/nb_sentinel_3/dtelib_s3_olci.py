import gc
import os
import subprocess
from datetime import datetime
from typing import List, Optional

import notebook_stream_decoder.notebook_stream_decoder as ns
import numpy as np
import requests

# Override with e.g. DTE_API_BASE_URL="http://127.0.0.1:8000" to hit a locally
# running dte_api_v2 (no "/api" prefix locally).
API_BASE_URL = os.environ.get("DTE_API_BASE_URL", "https://streamer.destine.eu/api")

API_OLCI_SCENES = f"{API_BASE_URL}/s3_streaming/streaming/s3/olci/scenes/{{}}"

FPS = 25


def get_scenes(token: str, date: datetime, bbox: List[float]) -> List[dict]:
    """
    Returns all OLCI scenes starting or ending on the given day whose data
    intersects the bounding box.

    :param token: DESP access token
    :param date: the day of the scenes
    :param bbox: [west, south, east, north] in EPSG:4326
    :return: - scenes (list)
    """
    response = requests.post(
        url=API_OLCI_SCENES.format(date.strftime("%Y%m%d")),
        headers={"Accept": "application/json", "Authorization": f"Bearer {token}"},
        json=list(bbox),
    )
    if response.status_code != 200:
        print(f"API error {response.status_code}: {response.content.decode('utf-8')}")
        raise SystemExit

    scenes = response.json()["scenes"]
    if not scenes:
        print("No data found")
        raise SystemExit

    return scenes


class DTEStreamer_S3_OLCI:
    """
    Decodes one Sentinel-3 OLCI scene: one data stream (one frame per band) and
    one mask stream (one frame per band, 0 = no data, 255 = data).

    :param scene: one entry of the scenes endpoint response, with unique_id, bbox,
                  nx, ny, stream_url, mask_url and bands
                  (image_number, band, minimum_value, maximum_value)
    """

    def __init__(self, scene: dict):
        self.scene: dict = scene
        self.unique_id: str = scene["unique_id"]
        self.__bands: list = sorted(scene["bands"], key=lambda b: b["image_number"])
        self.__stream_iter = None
        self.__mask_process: Optional[subprocess.Popen] = None

    def __open_streams(self):
        self.__close_streams()

        first = self.__bands[0]
        self.__stream_iter = ns.StreamIter(
            nx=self.nx(),
            ny=self.ny(),
            stream_file=self.scene["stream_url"],
            min_val=first["minimum_value"],
            max_val=first["maximum_value"],
            ss_time="0.00",
            t_time=f"{len(self.__bands) / FPS:.2f}",
        )

        # the mask is 8 bit gray, which the 12 bit StreamIter can't read
        self.__mask_process = subprocess.Popen(
            [
                "ffmpeg",
                "-loglevel",
                "error",
                "-hide_banner",
                "-nostats",
                "-i",
                self.scene["mask_url"],
                "-f",
                "rawvideo",
                "-pix_fmt",
                "gray",
                "pipe:1",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )

    def __close_streams(self):
        if self.__stream_iter is not None:
            self.__stream_iter.cleanup()
            self.__stream_iter = None
        if self.__mask_process is not None:
            self.__mask_process.kill()
            self.__mask_process.wait()
            self.__mask_process = None

    def __next_mask(self) -> np.ndarray:
        frame_size = self.nx() * self.ny()
        buf = self.__mask_process.stdout.read(frame_size)
        if len(buf) != frame_size:
            raise RuntimeError(
                f"mask stream of {self.unique_id} ended early ({len(buf)} of {frame_size} bytes)"
            )
        return np.frombuffer(buf, dtype=np.uint8).reshape(self.ny(), self.nx())

    def load_next_image(self):
        """
        Yields one image per band as a float32 numpy array, with masked pixels set to NaN,
        together with the band's metadata.
        """
        self.__open_streams()
        try:
            for band in self.__bands:
                self.__stream_iter.set_scaling(
                    band["minimum_value"], band["maximum_value"]
                )
                image = next(self.__stream_iter, None)
                if image is None:
                    raise RuntimeError(
                        f"data stream of {self.unique_id} ended before image {band['image_number']}"
                    )

                mask = self.__next_mask()
                image[mask == 0] = np.nan

                yield (
                    image,
                    {"band": band["band"], "image_number": band["image_number"]},
                )
                gc.collect()
        finally:
            self.__close_streams()

    def nx(self) -> int:
        """
        Returns the pixel width of the scene's stream.

        :return: - nx (int)
        """
        return self.scene["nx"]

    def ny(self) -> int:
        """
        Returns the pixel height of the scene's stream.

        :return: - ny (int)
        """
        return self.scene["ny"]

    def bbox(self) -> List[float]:
        """
        Returns the bounding box of the stream frame as [min_lon, min_lat, max_lon, max_lat].
        This is the full reprojected frame including its no data border, not the data geometry.

        :return: - bbox (list)
        """
        return list(self.scene["bbox"])
