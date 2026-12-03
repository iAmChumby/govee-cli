"""Plug driver routes.

``GET /plugs/drivers`` is the sidecar mirror of ``govee-cli plug drivers``:
what loaded, and every source that did not. Both halves are reported because a
failure that merely disappeared would read as "no drivers", and the console's
Settings page shows the reason verbatim (Task 13).
"""

from __future__ import annotations

from fastapi import APIRouter, Request

from ..deps import get_plug_registry
from ..schemas import FailedPlugDriverOut, PlugDriverOut, PlugDriversOut

router = APIRouter()


@router.get("/plugs/drivers", response_model=PlugDriversOut)
async def list_drivers(request: Request) -> PlugDriversOut:
    registry = await get_plug_registry(request)
    return PlugDriversOut(
        loaded=[
            PlugDriverOut(
                name=driver.name,
                source=driver.source,
                api_version=driver.api_version,
            )
            for driver in registry.loaded.values()
        ],
        failed=[
            FailedPlugDriverOut(
                source=entry.source, name=entry.name, error=entry.error
            )
            for entry in registry.failed
        ],
    )
