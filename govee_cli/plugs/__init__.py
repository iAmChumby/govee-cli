"""Plugs: power control for Govee and third-party smart switches.

A plug is reached through a **driver**, never through the light path. The
module boundary matters: ``driver`` holds the interface every driver implements,
``secrets`` holds the per-driver credential store, and neither imports the
light transport, transport routing or BLE code. A plug id must never be able to
fall through ``resolve_ref``'s ad-hoc BLE branch.
"""

from __future__ import annotations
