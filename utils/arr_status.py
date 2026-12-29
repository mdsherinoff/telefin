import logging
import re
from datetime import datetime

import httpx

logger = logging.getLogger(__name__)

# Sonarr/Radarr history eventType for "imported from a download folder",
# which is what a DownloadedEpisodesScan / DownloadedMoviesScan produces.
EVENT_DOWNLOAD_FOLDER_IMPORTED = 3


def parse_arr_date(raw) -> datetime | None:
    # Sonarr/Radarr dates look like 2024-05-01T12:34:56.1234567Z: .NET
    # writes up to seven fractional digits and a Z, which fromisoformat
    # only accepts from Python 3.11.
    if not isinstance(raw, str):
        return None

    match = re.fullmatch(
        r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})?",
        raw.strip(),
    )

    if not match:
        return None

    base, fraction, zone = match.groups()
    text = base + (f".{fraction[:6].ljust(6, '0')}" if fraction else "")
    text += "+00:00" if zone in (None, "Z") else zone

    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


async def fetch_imported_paths(
    url: str | None, api_key: str | None,
) -> dict[str, datetime | None] | None:
    # Source paths Sonarr/Radarr report having imported recently, each with
    # the time of its latest import (None if no entry for it had a usable
    # date), or None when the app isn't configured/reachable (callers must
    # not treat that as "nothing imported").
    if not url or not api_key:
        return None

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.get(
                f"{url.rstrip('/')}/api/v3/history",
                headers={"X-Api-Key": api_key},
                params={
                    "page": 1,
                    "pageSize": 200,
                    "sortKey": "date",
                    "sortDirection": "descending",
                    "eventType": EVENT_DOWNLOAD_FOLDER_IMPORTED,
                },
            )
            response.raise_for_status()
            records = response.json().get("records", [])
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("Could not read import history from %s: %s", url, e)
        return None

    imported: dict[str, datetime | None] = {}

    for r in records:
        data = r.get("data")
        path = data.get("droppedPath") if isinstance(data, dict) else None

        if not path:
            continue

        date = parse_arr_date(r.get("date"))
        previous = imported.get(path)

        if path not in imported or (date and (previous is None or date > previous)):
            imported[path] = date

    return imported
