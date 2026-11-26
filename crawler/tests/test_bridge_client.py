"""Cliente Camoufox da ponte, com o navegador simulado."""

import asyncio
import sys
from pathlib import Path

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from worker.bridge_client import BridgeClient, Outcome, Pacer, Settings  # noqa: E402
from worker.extension_bridge import ExtensionBridge  # noqa: E402
from test_extension_bridge import AUTH, TOKEN, free_port  # noqa: E402

from test_smiles_parser import PAYLOAD as SMILES  # noqa: E402


async def run(scenario):
    bridge = ExtensionBridge(TOKEN, claim_timeout_s=2, job_timeout_s=10)
    port = free_port()
    runner = await bridge.start("127.0.0.1", port)
    try:
        return await scenario(bridge, f"http://127.0.0.1:{port}")
    finally:
        await runner.cleanup()


def client(url, outcome):
    s = Settings(bridge_url=url, token=TOKEN, consumer_id="worker", poll_wait_s=1)
    return BridgeClient(s, capture=lambda *_: outcome)


def test_worker_returns_result_and_shows_up_as_consumer():
    async def scenario(bridge, url):
        crawl = asyncio.create_task(bridge.crawl("smiles", "GRU", "REC", "2027-01-15"))
        c = client(url, Outcome(payload=SMILES))
        async with aiohttp.ClientSession(headers=c.headers) as http:
            assert await c.step(http) == "done"
        await crawl
        worker = bridge.consumers["worker"]
        assert worker.name == "Smiles worker (Camoufox)" and worker.jobs["done"] == 1
        assert c.pacer.failures == 0 and c.pacer.wait_s() >= 8  # intervalo antes da próxima

    asyncio.run(run(scenario))


def test_worker_releases_on_block_and_extension_finishes_the_job():
    async def scenario(bridge, url):
        crawl = asyncio.create_task(bridge.crawl("smiles", "GRU", "REC", "2027-01-15"))
        c = client(url, Outcome(release="verificação anti-bot no Camoufox", blocked=True))
        async with aiohttp.ClientSession(headers=c.headers) as http:
            assert await c.step(http) == "released"
            async with http.get(f"{url}/jobs/next?provider=smiles&wait=1",
                                headers={**AUTH, "X-Consumer-Id": "chrome"}) as r:
                job = await r.json()
            async with http.post(f"{url}/jobs/{job['id']}/result", headers={**AUTH, "X-Consumer-Id": "chrome"},
                                 json={"url": job["url"], "payload": SMILES}) as r:
                assert r.status == 200
        await crawl
        assert c.pacer.wait_s() > 25 * 60  # pausa longa depois do bloqueio

    asyncio.run(run(scenario))


def test_pacer_pauses_after_consecutive_failures_and_hourly_limit():
    now = [1000.0]
    s = Settings(bridge_url="x", token="t", max_per_hour=2)
    p = Pacer(s, clock=lambda: now[0])
    p.failed("a"); assert 100 < p.wait_s() <= 120
    p.failed("b"); p.failed("c"); assert p.wait_s() == 15 * 60
    now[0] += 3600; p.ok(); now[0] += 30
    p.started(); p.started()
    assert p.wait_s() > 3500  # teto por hora
