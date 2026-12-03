"""Built-in plug drivers.

Each module here is registered in ``pyproject.toml`` under the
``govee_cli.plug_drivers`` entry-point group, the same path an installed
third-party driver takes. Keeping the built-ins on that path means the extension
mechanism is exercised on every run: if entry-point loading breaks, the shipped
drivers stop working too, which is the loud failure we want.

A driver module is imported code. It may talk to a cloud or spawn a subprocess,
but it must never read a command out of configuration and execute it — see
:mod:`govee_cli.plugs.driver`.
"""
