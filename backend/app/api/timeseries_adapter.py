"""
History of a parcel's index, from the scene rows of telemetry_events (read only).

The telemetry worker keeps every EOSatelliteImagery notification whole: a row per write, dated by its
arrival. Two routes serve the same series (backend/CONTRACT.md, section 3):
- GET /api/vegetation/bff/history: JSON points.
- GET /api/timeseries/entities/{entity_id}/data: Arrow IPC stream, columns timestamp (float64, epoch
  seconds) and value (float64); 204 without data.
"""

import asyncio
import io
import logging
import os
from datetime import date, datetime, time, timezone

import pyarrow as pa
import pyarrow.ipc
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import Response
from nkz_platform_sdk.eo import EOObservation, parse_eo_entities

from app.middleware.auth import require_auth
from app.services.eo_satellite_imagery import ENTITY_TYPE, INDEX_NAMES, Family, target_id

logger = logging.getLogger(__name__)

router = APIRouter(tags=["timeseries-adapter"])

ARROW_MIME = "application/vnd.apache.arrow.stream"

# The worker keeps the type as notified: the short name, or the IRI without the platform context.
_SCENE_TYPES = [ENTITY_TYPE, f"https://smartdatamodels.org/dataModel.SatelliteImagery/{ENTITY_TYPE}"]

# The last row of a scene is its state: every write leaves one, and a withdrawn scene ends in a
# tombstone, which has no sensing date. So the row is chosen first, and only then looked at.
_SCENES_SQL = """
    SELECT raw FROM (
        SELECT DISTINCT ON (entity_id) payload->'raw' AS raw, payload->'tombstone' AS tombstone
        FROM telemetry_events
        WHERE tenant_id = %s
          AND device_id = %s
          AND entity_type = ANY(%s)
          AND starts_with(entity_id, %s)
          AND observed_at >= %s
        ORDER BY entity_id, id DESC
    ) latest
    WHERE tombstone IS DISTINCT FROM 'true'::jsonb
"""


def _telemetry_events_url() -> str:
    url = (os.getenv("TELEMETRY_EVENTS_DATABASE_URL") or os.getenv("TIMESERIES_DATABASE_URL")
           or os.getenv("DATABASE_URL"))
    if not url:
        raise ValueError("TELEMETRY_EVENTS_DATABASE_URL, TIMESERIES_DATABASE_URL or DATABASE_URL must be set")
    return url


def _fetch_scenes(tenant_id: str, target: str, since: date) -> list:
    """Blocking read of the parcel's single optical scenes; run it in a worker thread."""
    import psycopg2

    conn = psycopg2.connect(_telemetry_events_url())
    try:
        cur = conn.cursor()
        cur.execute(_SCENES_SQL, (
            tenant_id,
            f"parcel:{target}",
            _SCENE_TYPES,
            f"urn:ngsi-ld:{ENTITY_TYPE}:{tenant_id}:parcel:{target}:{Family.S2_INDICES.value}:",
            datetime.combine(since, time.min, tzinfo=timezone.utc),  # a scene never arrives before its day
        ))
        return [row[0] for row in cur.fetchall()]
    finally:
        conn.close()


def _day(value: str, name: str) -> date:
    """The UTC day of an ISO 8601 date or instant."""
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"Invalid {name}: {e}")
    return (moment if moment.tzinfo is None else moment.astimezone(timezone.utc)).date()


async def _index_history(tenant_id: str, parcel_urn: str, index: str, since: date, until: date) -> list[EOObservation]:
    """The parcel's scenes holding the index, sensed between the two days (both included), oldest first."""
    try:
        target = target_id(parcel_urn)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"Invalid entity_id: {e}")
    if index not in INDEX_NAMES:
        return []
    try:
        scenes = await asyncio.to_thread(_fetch_scenes, tenant_id, target, since)
    except Exception as e:
        logger.exception("Scene history query failed tenant=%s parcel=%s: %s", tenant_id, parcel_urn, e)
        raise HTTPException(status_code=500, detail="Error querying historical data")
    found = parse_eo_entities(scenes, names={index}, require={index})
    return [o for o in found if since <= o.sensing_day <= until]


@router.get("/api/vegetation/bff/history")
async def get_vegetation_history(
    entity_id: str = Query(..., description="AgriParcel entity URN"),
    index_type: str = Query("NDVI", description="Index type: NDVI, EVI, SAVI, GNDVI, NDRE"),
    start: str = Query(..., description="First sensing day, ISO 8601"),
    end: str = Query(..., description="Last sensing day (included), ISO 8601"),
    current_user: dict = Depends(require_auth),
):
    """Points of the parcel's index history for the chart, one per scene, dated by its sensing day."""
    index = index_type.lower()
    history = await _index_history(
        current_user["tenant_id"], entity_id, index, _day(start, "start"), _day(end, "end"))
    return {"points": [
        {
            "date": o.sensing_day.isoformat(),
            "mean": o.values[index],
            "min": o.values.get(f"{index}.min"),
            "max": o.values.get(f"{index}.max"),
            "std": o.values.get(f"{index}.std"),
        }
        for o in history
    ]}


@router.get("/api/timeseries/entities/{entity_id}/data")
async def get_timeseries_data(
    entity_id: str,
    attribute: str = Query(..., description="Attribute name (e.g. ndvi, MSAVI)"),
    start_time: str = Query(..., description="First sensing day, ISO 8601"),
    end_time: str = Query(..., description="Last sensing day (included), ISO 8601"),
    resolution: int = Query(None, description="Target number of points (optional downsampling)"),
    format: str = Query("arrow", description="arrow (required) or json"),
    current_user: dict = Depends(require_auth),
):
    """The same series as the JSON route, as an Arrow IPC stream. ``entity_id`` is the parcel URN."""
    if format != "arrow":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only format=arrow is supported",
        )
    since, until = _day(start_time, "start_time"), _day(end_time, "end_time")
    if since > until:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="start_time must not be after end_time",
        )

    index = attribute.lower()
    history = await _index_history(current_user["tenant_id"], entity_id, index, since, until)
    if not history:
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    timestamps_sec = [datetime.combine(o.sensing_day, time.min, tzinfo=timezone.utc).timestamp() for o in history]
    values = [float(o.values[index]) for o in history]

    if resolution and resolution > 0 and len(timestamps_sec) > resolution:
        step = max(1, len(timestamps_sec) // resolution)
        timestamps_sec = timestamps_sec[::step]
        values = values[::step]

    table = pa.table(
        {
            "timestamp": pa.array(timestamps_sec, type=pa.float64()),
            "value": pa.array(values, type=pa.float64()),
        }
    )
    sink = io.BytesIO()
    with pa.ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table)
    sink.seek(0)
    return Response(
        content=sink.read(),
        media_type=ARROW_MIME,
    )
