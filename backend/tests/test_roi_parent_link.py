import json

import pytest
from fastapi import HTTPException

from app.api import entities

PARENT = "urn:ngsi-ld:AgriParcel:p-1"
SQUARE = {"type": "Polygon", "coordinates": [[[0, 0], [0, 1], [1, 1], [1, 0], [0, 0]]]}


class _Orion:
    created = []
    fail = False

    def __init__(self, *a, **k):
        pass

    async def create_entity(self, entity):
        if _Orion.fail:
            raise RuntimeError("broker down")
        _Orion.created.append(entity)

    async def close(self):
        pass


@pytest.fixture(autouse=True)
def orion(monkeypatch):
    monkeypatch.setattr(entities, "OrionClient", _Orion)
    _Orion.created.clear()
    _Orion.fail = False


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
    {"parent_id": PARENT},
    {"parent_id": PARENT, "geometry": {"type": "Point", "coordinates": [0, 0]}},
])
async def test_an_invalid_roi_is_rejected_and_nothing_is_written(body):
    with pytest.raises(HTTPException) as err:
        await _create(**body)
    assert err.value.status_code == 422
    assert _Orion.created == []


@pytest.mark.asyncio
async def test_a_broker_failure_is_a_502_without_internal_detail():
    _Orion.fail = True
    with pytest.raises(HTTPException) as err:
        await _create(name="z", geometry=SQUARE, parent_id=PARENT)
    assert err.value.status_code == 502
    assert "broker down" not in err.value.detail
