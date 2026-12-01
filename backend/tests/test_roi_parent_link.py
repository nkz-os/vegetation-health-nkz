import json

import httpx
import pytest
from fastapi import HTTPException

from app.api import entities

PARENT = "urn:ngsi-ld:AgriParcel:p-1"
SQUARE = {"type": "Polygon", "coordinates": [[[0, 0], [0, 1], [1, 1], [1, 0], [0, 0]]]}


def _http_error(code):
    req = httpx.Request("POST", "http://broker/ngsi-ld/v1/entities")
    return httpx.HTTPStatusError("broker", request=req, response=httpx.Response(code, request=req))


class _Orion:
    created = []
    fail = False  # False, or an exception raised on create
    stored = {}
    read_fail = None

    def __init__(self, *a, **k):
        pass

    async def get_entity(self, entity_id):
        if _Orion.read_fail:
            raise _Orion.read_fail
        if entity_id not in _Orion.stored:
            raise _http_error(404)
        return _Orion.stored[entity_id]

    async def create_entity(self, entity):
        if _Orion.fail:
            raise _Orion.fail
        _Orion.created.append(entity)

    async def close(self):
        pass


@pytest.fixture(autouse=True)
def orion(monkeypatch):
    monkeypatch.setattr(entities, "OrionClient", _Orion)
    _Orion.created.clear()
    _Orion.fail = False
    _Orion.read_fail = None
    _Orion.stored = {PARENT: {"id": PARENT, "type": "AgriParcel"},
                     "urn:ngsi-ld:AgriParcel:z-1": {"id": "urn:ngsi-ld:AgriParcel:z-1", "type": "Device"}}


async def _create(**body):
    return await entities.create_roi(body, current_user={"tenant_id": "tenant-a"})


@pytest.mark.asyncio
async def test_a_roi_is_a_management_zone_of_its_parcel_never_a_parcel():
    out = await _create(name="z", geometry=SQUARE, parent_id=PARENT)
    entity = _Orion.created[0]
    assert entity["type"] == "AgriManagementZone"
    assert entity["id"] == out["id"]
    assert entity["id"].startswith("urn:ngsi-ld:AgriManagementZone:tenant-a:p-1:roi-")
    assert "AgriParcel:" not in entity["id"]
    assert "category" not in entity
    assert entity["hasAgriParcel"] == {"type": "Relationship", "object": PARENT}
    assert "hasParent" not in entity and "refParent" not in entity
    assert '"@id"' not in json.dumps(entity)  # a relationship never typed "@id" (Orion 400)


@pytest.mark.asyncio
async def test_a_roi_is_a_manual_zoning_so_it_never_becomes_the_default():
    from nkz_platform_sdk.gis import default_zoning, group_zonings

    await _create(name="trial", geometry=SQUARE, parent_id=PARENT)
    zonings = group_zonings(_Orion.created)
    assert [(z.method, len(z.zones), z.zones[0].label) for z in zonings] == [("manual", 1, "trial")]
    assert default_zoning(zonings) is None
    # control: the same zone without zoningMethod would be picked as the default
    legacy = {k: v for k, v in _Orion.created[0].items() if k != "zoningMethod"}
    assert default_zoning(group_zonings([legacy])) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    {"geometry": SQUARE},
    {"geometry": SQUARE, "parent_id": "urn:ngsi-ld:AgriManagementZone:x"},
    {"geometry": SQUARE, "parent_id": "urn:ngsi-ld:AgriParcel:"},
    {"geometry": SQUARE, "parent_id": "urn:ngsi-ld:AgriParcel:p 1"},
    {"geometry": SQUARE, "parent_id": "urn:ngsi-ld:AgriParcel:p/1"},
    {"geometry": SQUARE, "parent_id": "urn:ngsi-ld:AgriParcel:p?1"},
    {"geometry": SQUARE, "parent_id": "urn:ngsi-ld:AgriParcel:" + "a" * 65},
    {"geometry": SQUARE, "parent_id": "urn:ngsi-ld:AgriParcel:missing"},
    {"geometry": SQUARE, "parent_id": "urn:ngsi-ld:AgriParcel:z-1"},
    {"parent_id": PARENT},
    {"parent_id": PARENT, "geometry": {"type": "Point", "coordinates": [0, 0]}},
])
async def test_an_invalid_roi_is_rejected_and_nothing_is_written(body):
    with pytest.raises(HTTPException) as err:
        await _create(**body)
    assert err.value.status_code == 422
    assert _Orion.created == []


@pytest.mark.asyncio
async def test_the_longest_safe_parcel_segment_is_accepted():
    long_id = "urn:ngsi-ld:AgriParcel:" + "a" * 64  # control for the 65-char rejection
    _Orion.stored[long_id] = {"id": long_id, "type": "AgriParcel"}
    await _create(geometry=SQUARE, parent_id=long_id)
    assert len(_Orion.created) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("on_create, on_read, code", [
    (RuntimeError("broker down"), None, 502),
    (_http_error(500), None, 502),
    (_http_error(400), None, 422),
    (False, _http_error(503), 502),
])
async def test_broker_errors_map_without_internal_detail(on_create, on_read, code):
    _Orion.fail, _Orion.read_fail = on_create, on_read
    with pytest.raises(HTTPException) as err:
        await _create(name="z", geometry=SQUARE, parent_id=PARENT)
    assert err.value.status_code == code
    assert "broker" not in err.value.detail
    assert _Orion.created == []
