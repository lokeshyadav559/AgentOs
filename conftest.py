"""
Ensure the project's venv site-packages take priority over any user/system
site-packages. This is needed when the system has an older SQLAlchemy
installed in ~/.local that lacks aiosqlite support.
"""
import sys
from pathlib import Path

# Insert venv site-packages at the front so they win over ~/.local
_venv = Path(__file__).parent / ".venv" / "lib"
for _sp in sorted(_venv.glob("python*/site-packages")):
    if str(_sp) not in sys.path:
        sys.path.insert(0, str(_sp))

import asyncio

import pytest


@pytest.fixture(autouse=True)
async def _drain_background_tasks():
    """Sessions/dispatches a test starts in the background (ensure_future) must
    not outlive it: cancel them and close the DB engine before the per-test
    event loop closes, or they race the next test's freshly initialised DB."""
    yield
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    for t in pending:
        t.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    from agentos.db import client as db_mod
    if db_mod._engine is not None:
        await db_mod._engine.dispose()
