"""Exercise the built Meridian parent's private listeners without any model or web access."""

import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import uvicorn
from fastapi import FastAPI

from app import general_access
from app.config import settings


def probe(policy: str, directory: Path) -> None:
    os.environ.update(GENERAL_CHAT_EMBEDDED="1", GENERAL_CHAT_GRANTS=str(directory))
    settings.users_enabled = settings.general_chat_enabled = True
    general_access.DONSETCH_SOCKET = directory / "config.sock"
    sockets = [directory / name for name in ("grants.sock", "inference.sock", "config.sock")]
    completed = False

    @asynccontextmanager
    async def lifespan(_app):
        nonlocal completed
        loop = asyncio.get_running_loop()
        runtime = type(loop).__module__
        expected = "uvloop" if policy == "auto" else "asyncio"
        if not runtime.startswith(expected):
            raise RuntimeError(f"Unexpected {policy} runtime: {runtime}")
        async with general_access.serve_grants():
            if not all(path.is_socket() for path in sockets):
                raise RuntimeError("Missing embedded listener")
            loop.call_later(0.25, setattr, server, "should_exit", True)
            yield
        completed = True

    server = uvicorn.Server(uvicorn.Config(
        FastAPI(lifespan=lifespan), loop=policy, lifespan="on", host="127.0.0.1", port=0,
    ))
    server.run()
    if not completed or any(path.exists() for path in sockets):
        raise RuntimeError(f"Incomplete broker lifecycle under {policy}")
    print(f"BROKER_LIFECYCLE_OK loop={policy}")


if __name__ == "__main__":
    for policy in ("auto", "asyncio"):
        with TemporaryDirectory() as scratch:
            probe(policy, Path(scratch))
