"""Generate real telemetry from the six signed offline scenarios. Only serve metrics."""

import asyncio
import os
import secrets
from pathlib import Path
from tempfile import TemporaryDirectory

import uvicorn
from fastapi import FastAPI

from src.dashboard import RECOVERY_RECEIPT, run_scenarios
from src.demo import configure_offline
from src.offline import OfflineOrders, offline_client


async def main() -> None:
    with TemporaryDirectory() as root:
        configure_offline(root)
        token = secrets.token_hex(32)
        os.environ.update(
            METRICS_TOKEN=token,
            OTLP_TRACES_ENDPOINT=os.environ["DEMO_COLLECTOR"],
            LOG_LEVEL="INFO",
        )
        from src.observability import NO_AUTO_TELEMETRY, metrics

        # A separate volume contains only the random scraper credential.
        Path("data/metrics-token").write_text(token, encoding="ascii")
        scrape = FastAPI(openapi_url=None, telemetry=NO_AUTO_TELEMETRY)
        scrape.get("/metrics")(metrics)
        server = uvicorn.Server(
            uvicorn.Config(scrape, host="0.0.0.0", port=8000, access_log=False, log_level="warning")
        )

        async def traffic() -> None:
            while not server.should_exit:
                # Reset orders and Audit data, retaining the process-wide Prometheus counters.
                with TemporaryDirectory(dir=root) as directory:
                    provider = OfflineOrders(lost_receipt=RECOVERY_RECEIPT)
                    async with offline_client(Path(directory) / "demo.db", provider) as client:
                        await run_scenarios(client, provider)
                await asyncio.sleep(8)

        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(server.serve())
            tasks.create_task(traffic())


if __name__ == "__main__":
    asyncio.run(main())
