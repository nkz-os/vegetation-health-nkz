"""History of a parcel's index, read from the scene rows the telemetry worker stores (telemetry_events).

The reader runs on a real Postgres (ZONING_PG_URL, set in CI): which row of a scene counts, and what a
withdrawn scene leaves behind, are decided in SQL. Entities are synthetic, made by the module's builder.
"""
import asyncio
import io
import json
import os
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pyarrow.ipc
import pytest
from fastapi import HTTPException

from app.api import timeseries_adapter as ts
from app.services.eo_satellite_imagery import Family, Sensing, Target, build_entity

TENANT = "tenant-a"
USER = {"tenant_id": TENANT}
PARCEL = "urn:ngsi-ld:AgriParcel:p1"
ZONE = "urn:ngsi-ld:AgriManagementZone:p1:abcdef12:L1"
IRI = "https://smartdatamodels.org/dataModel.SatelliteImagery/EOSatelliteImagery"
ARRIVAL = datetime(2026, 12, 5, 2, 9, tzinfo=timezone.utc)


def _scene(day, *, parcel=PARCEL, tenant=TENANT, zone=None, family=Family.S2_INDICES, **analytics):
    """A scene as the broker notifies it: the parcel relation comes back as refAgriParcel (same IRI)."""
    if family in (Family.S2_INDICES, Family.S2_COMPOSITE):
        analytics = analytics or {"ndvi": 0.5, "ndvi.min": 0.1, "ndvi.max": 0.9, "ndvi.std": 0.05}
    target = Target(kind="zone" if zone else "parcel", parcel_urn=parcel, zone_urn=zone,
                    zone_relation="hasAgriManagementZone" if zone else None, geometry=None)
    entity = build_entity(tenant=tenant, target=target, family=family, sensing=Sensing(day=date.fromisoformat(day)),
                          analytics=analytics, scene=None, raster=None, result_description="synthetic")
    assert entity is not None
    entity["refAgriParcel"] = entity.pop("hasAgriParcel")
    return entity


@pytest.fixture
def store(monkeypatch):
    """Adds rows as telemetry-worker does: device_id is the target of the scene, observed_at its arrival."""
    url = os.getenv("ZONING_PG_URL")
    if not url:
        pytest.skip("ZONING_PG_URL not set")
    import psycopg2

    conn = psycopg2.connect(url)
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute("DROP TABLE IF EXISTS telemetry_events")
    cur.execute("""CREATE TABLE telemetry_events (id bigserial, tenant_id text NOT NULL, observed_at timestamptz NOT NULL,
                   device_id text NOT NULL, entity_id text, entity_type text, payload jsonb NOT NULL)""")
    cur.execute("CREATE INDEX ix_tenant_device_time ON telemetry_events (tenant_id, device_id, observed_at DESC)")
    monkeypatch.setenv("TELEMETRY_EVENTS_DATABASE_URL", url)
    monkeypatch.setenv("TIMESERIES_DATABASE_URL", url)

    def add(entity, *, arrival=ARRIVAL, tenant=TENANT, kind=None, tombstone=False):
        payload = {"raw": entity}
        if tombstone:
            payload = {"raw": {**entity, "retiredAt": "2026-12-06T00:00:00Z"}, "tombstone": True}
        cur.execute("INSERT INTO telemetry_events (tenant_id, observed_at, device_id, entity_id, entity_type, payload) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    (tenant, arrival, ":".join(entity["id"].split(":")[4:-2]), entity["id"], kind or entity["type"],
                     json.dumps(payload)))

    yield add
    cur.execute("DROP TABLE telemetry_events")
    conn.close()


def _history(index="NDVI", start="2026-11-01", end="2026-12-16", parcel=PARCEL):
    return asyncio.run(ts.get_vegetation_history(
        entity_id=parcel, index_type=index, start=start, end=end, current_user=USER))["points"]


def _arrow(index="ndvi", start="2026-11-01", end="2026-12-16", resolution=None, parcel=PARCEL):
    return asyncio.run(ts.get_timeseries_data(
        entity_id=parcel, attribute=index, start_time=start, end_time=end, resolution=resolution,
        format="arrow", current_user=USER))


def _days(**kw):
    return [p["date"] for p in _history(**kw)]


def test_a_point_per_scene_dated_by_its_sensing_day(store):
    store(_scene("2026-12-03", **{"ndvi": 0.7, "ndvi.min": 0.2, "ndvi.max": 0.9, "ndvi.std": 0.04}))
    store(_scene("2026-11-28", ndvi=0.6, evi=0.4))
    assert _history() == [
        {"date": "2026-11-28", "mean": 0.6, "min": None, "max": None, "std": None},
        {"date": "2026-12-03", "mean": 0.7, "min": 0.2, "max": 0.9, "std": 0.04},
    ]
    assert [(p["date"], p["mean"]) for p in _history(index="evi")] == [("2026-11-28", 0.4)]


def test_the_last_row_of_a_scene_is_the_scene(store):
    """The writer completes a scene index by index, and every write leaves a row."""
    store(_scene("2026-12-03", **{"ndvi": 0.7, "ndvi.min": 0.2}))
    store(_scene("2026-12-03", **{"ndvi": 0.71, "ndvi.min": 0.2, "evi": 0.4, "savi": 0.3}))
    assert [(p["date"], p["mean"]) for p in _history()] == [("2026-12-03", 0.71)]
    assert [p["mean"] for p in _history(index="SAVI")] == [0.3]


def test_rows_of_the_same_instant_are_told_apart_by_their_order(store):
    for mean in (0.1, 0.9, 0.4):
        store(_scene("2026-12-03", ndvi=mean, evi=0.2))
    assert [p["mean"] for p in _history()] == [0.4]


@pytest.mark.parametrize("retired", [("id", "type"), ("id", "type", "sensingDate", "analytics", "refAgriParcel")])
def test_a_withdrawn_scene_is_gone_until_it_is_written_again(store, retired):
    """The worker asks a tombstone for id, type and retiredAt; whoever withdraws may send the whole entity."""
    store(_scene("2026-11-28"))
    store(_scene("2026-12-03"))
    written = _scene("2026-12-03")
    store({k: written[k] for k in retired}, tombstone=True)
    assert _days() == ["2026-11-28"]
    store(_scene("2026-12-03"))
    assert _days() == ["2026-11-28", "2026-12-03"]


def test_only_the_single_scenes_of_the_parcel_itself(store):
    store(_scene("2026-12-01"))
    store(_scene("2026-12-02", zone=ZONE))
    store(_scene("2026-12-03", family=Family.S2_COMPOSITE))
    store(_scene("2026-12-04", family=Family.S1_BACKSCATTER, **{"backscatterVV": -9.0, "backscatterVH": -15.0}))
    store(_scene("2026-12-05", parcel="urn:ngsi-ld:AgriParcel:p10"))
    store(_scene("2026-12-06", parcel="urn:ngsi-ld:AgriParcel:other:p1"))
    store(_scene("2026-12-07", tenant="tenant-b"), tenant="tenant-b")
    store(_scene("2026-12-08"), tenant="tenant-b")                       # the row's tenant rules, not the id's
    assert _days() == ["2026-12-01"]


def test_the_rows_are_found_by_tenant_and_device(store):
    """The table holds every sensor of every tenant: without the device the read grows with all of them."""
    import psycopg2

    conn = psycopg2.connect(os.environ["ZONING_PG_URL"])
    try:
        cur = conn.cursor()
        cur.execute("SET enable_seqscan = off")
        with patch("psycopg2.connect") as connect:
            _history()
            sql, params = connect.return_value.cursor.return_value.execute.call_args.args
        cur.execute("EXPLAIN " + sql, params)
        plan = "\n".join(r[0] for r in cur.fetchall())
    finally:
        conn.close()
    assert "Index Cond: ((tenant_id = 'tenant-a'::text) AND (device_id = 'parcel:p1'::text) AND (observed_at >=" in plan


def test_a_parcel_urn_with_more_segments(store):
    parcel = f"urn:ngsi-ld:AgriParcel:{TENANT}:p_1"
    store(_scene("2026-12-01", parcel=parcel))
    store(_scene("2026-12-02", parcel=f"urn:ngsi-ld:AgriParcel:{TENANT}:pX1"))
    assert _days(parcel=parcel) == ["2026-12-01"]


def test_the_tenant_is_the_row_s(store):
    """The tenant inside the id is only part of a name: spelled otherwise, the scene still counts."""
    store(_scene("2026-12-01", tenant="tenant_a"))
    assert _days() == ["2026-12-01"]


def test_a_type_kept_as_its_iri(store):
    store(_scene("2026-12-01"), kind=IRI)
    assert _days() == ["2026-12-01"]


def test_the_window_is_of_sensing_days_with_both_ends(store):
    """Old scenes arrive late, so the arrival says nothing of the day; the caller asks up to today, included."""
    for day in ("2026-11-09", "2026-11-10", "2026-12-04", "2026-12-05"):
        store(_scene(day))
    assert _days(start="2026-11-10", end="2026-12-04") == ["2026-11-10", "2026-12-04"]
    assert _days(start="2026-11-10T10:00:00Z", end="2026-12-04T00:00:00+00:00") == ["2026-11-10", "2026-12-04"]
    assert _days(start="2026-12-05", end="2026-12-05") == ["2026-12-05"]      # sensed and arrived the same day
    table = pyarrow.ipc.open_stream(io.BytesIO(_arrow(start="2026-11-10", end="2026-12-04").body)).read_all()
    assert table.num_rows == 2


def test_arrow_gives_the_same_series_in_epoch_seconds(store):
    store(_scene("2026-12-03", ndvi=0.7, evi=0.1))
    store(_scene("2026-11-28", ndvi=0.6, evi=0.1))
    resp = _arrow(index="NDVI")
    assert resp.media_type == ts.ARROW_MIME
    table = pyarrow.ipc.open_stream(io.BytesIO(resp.body)).read_all()
    assert table.column("value").to_pylist() == [0.6, 0.7]
    assert table.column("timestamp").to_pylist() == [
        datetime(2026, 11, 28, tzinfo=timezone.utc).timestamp(), datetime(2026, 12, 3, tzinfo=timezone.utc).timestamp()]


def test_arrow_thins_a_long_series(store):
    for n in range(10):
        store(_scene((date(2026, 11, 2) + timedelta(days=n)).isoformat()))
    assert pyarrow.ipc.open_stream(io.BytesIO(_arrow(resolution=5).body)).read_all().num_rows == 5


def test_nothing_to_show(store):
    store(_scene("2026-12-01"))
    assert _history(index="ndre") == [] and _history(index="nothing") == []
    assert _history(parcel="urn:ngsi-ld:AgriParcel:p2") == []
    assert _arrow(index="nothing").status_code == 204 and _arrow(parcel="urn:ngsi-ld:AgriParcel:p2").status_code == 204


@pytest.mark.parametrize("read", [_history, _arrow])
@pytest.mark.parametrize("parcel", ["p1", "urn:ngsi-ld:AgriParcel:"])
def test_a_parcel_that_is_not_a_urn_is_refused(read, parcel):
    with pytest.raises(HTTPException) as e:
        read(parcel=parcel)
    assert e.value.status_code == 400


@pytest.mark.parametrize("read", [_history, _arrow])
def test_a_failed_read_is_an_error_not_an_empty_series(read):
    with patch("psycopg2.connect", side_effect=RuntimeError("down")), pytest.raises(HTTPException) as e:
        read()
    assert e.value.status_code == 500


@pytest.mark.parametrize("read", [_history, _arrow])
def test_the_query_runs_off_the_event_loop(read):
    real, calls = asyncio.to_thread, []

    async def spy(fn, *a, **k):
        calls.append(fn)
        return await real(fn, *a, **k)

    with patch("psycopg2.connect") as connect, patch.object(ts.asyncio, "to_thread", spy):
        connect.return_value.cursor.return_value.fetchall.return_value = []
        read()
    assert len(calls) == 1 and connect.return_value.close.call_count == 1
