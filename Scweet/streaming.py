"""Deliver the rows of a run page by page, so a large run holds no list of its rows.

A run calls its page callback once for each page of new rows. `stream_pages` turns those calls into an async
generator, and `iterate_in_thread` turns that generator into a plain generator for synchronous code.

Both keep a bounded buffer. When the consumer is slow, the buffer fills, the page callback waits, and the workers
of the run stop between two pages. A consumer that stops early therefore spends no more requests of its accounts
than the buffer holds, and the run releases its accounts before the generator returns.
"""

from __future__ import annotations

import asyncio
import queue as thread_queue
import threading
from typing import Any, AsyncIterator, Awaitable, Callable, Iterator, Optional, TypeVar

T = TypeVar("T")

PageCallback = Callable[[list], Awaitable[None]]


class CountingSink:
    """Counts the rows of a streamed run and holds none of them, because the consumer already received each page.

    The run code reads `len()` for its limit and calls `append()` for each new row, as it does with a list.
    """

    __slots__ = ("count",)

    def __init__(self) -> None:
        self.count = 0

    def append(self, _row: Any) -> None:
        self.count += 1

    def __len__(self) -> int:
        return self.count


async def stream_pages(
    start_run: Callable[[PageCallback], Awaitable[Any]],
    convert: Callable[[Any], T],
    *,
    buffer_pages: int,
) -> AsyncIterator[T]:
    """Start the run, and yield each row of each page as the run delivers it.

    `start_run` receives the page callback and returns when the run ends. An error of the run reaches the consumer
    after the rows that arrived before it. When the consumer closes the generator, the run is cancelled, and the
    generator waits until the run released its accounts.
    """
    pages: asyncio.Queue = asyncio.Queue(maxsize=max(1, int(buffer_pages)))

    async def on_page(rows: list) -> None:
        if rows:
            await pages.put(list(rows))

    run = asyncio.ensure_future(start_run(on_page))
    try:
        while True:
            if not pages.empty():
                for row in pages.get_nowait():
                    yield convert(row)
                continue
            if run.done():
                # The rows of the last pages are out; now the result or the error of the run.
                run.result()
                return
            getter = asyncio.ensure_future(pages.get())
            try:
                await asyncio.wait({getter, run}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                if not getter.done():
                    getter.cancel()
            if getter.done() and not getter.cancelled():
                for row in getter.result():
                    yield convert(row)
    finally:
        if not run.done():
            run.cancel()
            try:
                await run
            except BaseException:
                # The consumer left. The run ended by our cancel, and its accounts are released.
                pass


def iterate_in_thread(make_stream: Callable[[], AsyncIterator[T]], *, buffer_rows: int) -> Iterator[T]:
    """Yield the rows of an async stream to synchronous code.

    The stream runs on its own event loop in a daemon thread, so it also works where an event loop already runs,
    as in Jupyter. That loop never blocks: while the consumer handles a row, the lease heartbeats and the requests
    in flight continue. When the consumer stops early, raises, or presses Ctrl+C, the stream closes, and this
    generator waits until the run released its accounts.
    """
    rows: thread_queue.Queue = thread_queue.Queue(maxsize=max(1, int(buffer_rows)))
    stop = threading.Event()
    end = object()
    outcome: dict[str, BaseException] = {}
    pump_handle: dict[str, Any] = {}

    async def pump() -> None:
        # Publish the task before the check of `stop`: the consumer sets `stop` before it reads the task, so one
        # of the two sides always sees the other, and a stream that waits for a page can still be cancelled.
        pump_handle["loop"] = asyncio.get_running_loop()
        pump_handle["task"] = asyncio.current_task()
        if stop.is_set():
            return
        stream = make_stream()
        try:
            async for row in stream:
                while True:
                    if stop.is_set():
                        return
                    try:
                        rows.put_nowait(row)
                        break
                    except thread_queue.Full:
                        await asyncio.sleep(0.05)
        finally:
            await stream.aclose()

    def run_loop() -> None:
        try:
            asyncio.run(pump())
        except BaseException as exc:  # noqa: BLE001 - the consumer thread raises it again
            outcome["error"] = exc
        finally:
            while not stop.is_set():
                try:
                    rows.put(end, timeout=0.1)
                    break
                except thread_queue.Full:
                    continue

    worker = threading.Thread(target=run_loop, name="scweet-stream", daemon=True)
    worker.start()
    try:
        while True:
            try:
                # A timeout keeps Ctrl+C responsive on every platform.
                row = rows.get(timeout=0.2)
            except thread_queue.Empty:
                if not worker.is_alive() and rows.empty():
                    break
                continue
            if row is end:
                break
            yield row
        error: Optional[BaseException] = outcome.get("error")
        if error is not None:
            raise error
    finally:
        stop.set()
        loop, task = pump_handle.get("loop"), pump_handle.get("task")
        if loop is not None and task is not None and worker.is_alive():
            try:
                loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:
                # The loop already closed, so the run already ended.
                pass
        worker.join()
