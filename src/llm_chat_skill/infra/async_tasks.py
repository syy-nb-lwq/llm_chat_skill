"""Structured cleanup for Python 3.10 and newer."""
import asyncio
from typing import Iterable


async def cancel_and_join(tasks: Iterable[asyncio.Task]) -> None:
    children = tuple(tasks)
    for child in children:
        if not child.done():
            child.cancel()
    if children:
        await asyncio.gather(*children, return_exceptions=True)
