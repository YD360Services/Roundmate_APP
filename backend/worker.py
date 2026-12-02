"""
Standalone background worker entrypoint for Render (`roundmate-worker`).
Connects to Valkey/Redis and Database, then runs JobQueueManager workers until shutdown.
"""
import asyncio
import logging
import signal

from app.core.config import settings
from app.core.logging import setup_logging
from app.cache.redis import redis_cache
from app.core.job_queue import job_queue
from app.db.database import verify_and_initialize_db, close_database_pool

logger = logging.getLogger("roundmate.worker")


async def main() -> None:
    setup_logging()
    settings.validate_critical_config(fail_fast=(settings.ENVIRONMENT in ("production", "staging")))
    await redis_cache.connect()
    await verify_and_initialize_db()
    await job_queue.start_workers()

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    logger.info("RoundMate background worker started.")
    try:
        await stop_event.wait()
    finally:
        logger.info("Shutting down background worker...")
        await job_queue.stop_workers()
        await redis_cache.disconnect()
        await close_database_pool()


if __name__ == "__main__":
    asyncio.run(main())
