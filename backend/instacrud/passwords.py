# passwords.py
"""Password hashing off the event loop.

One bcrypt call costs 150-300 ms of CPU. Called inline from an async handler it blocks the
whole event loop for that time, so a burst of sign-ins stalls every other request the worker
is serving. bcrypt releases the GIL, so a small thread pool gives real parallelism and keeps
the loop responsive. The pool is dedicated so hashing cannot starve the default executor.
"""

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor

from passlib.context import CryptContext

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

# Concurrent bcrypt operations per worker process; further calls queue without blocking the loop.
PASSWORD_HASH_THREADS = max(2, min(8, os.cpu_count() or 2))

_executor = ThreadPoolExecutor(max_workers=PASSWORD_HASH_THREADS, thread_name_prefix="pwhash")


async def hash_password(password: str) -> str:
    """Hash a password without blocking the event loop."""
    return await asyncio.get_running_loop().run_in_executor(_executor, pwd_context.hash, password)


async def verify_password(password: str, hashed_password: str) -> bool:
    """Verify a password against its hash without blocking the event loop."""
    return await asyncio.get_running_loop().run_in_executor(
        _executor, pwd_context.verify, password, hashed_password
    )
