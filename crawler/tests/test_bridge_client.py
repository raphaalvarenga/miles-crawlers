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


def test_block_release_counts_as_block_and_shows_the_pause():
    async def scenario(bridge, url):
        crawl = asyncio.create_task(bridge.crawl("smiles", "GRU", "REC", "2027-01-15"))
        c = client(url, Outcome(release="verificação anti-bot no Camoufox", blocked=True))
        async with aiohttp.ClientSession(headers=c.headers) as http:
            assert await c.step(http) == "released"
            async with http.get(f"{url}/consumers") as r:
                listed = {x["id"]: x for x in (await r.json())["consumers"]}
        crawl.cancel()
        w = listed["worker"]
        assert w["jobs"]["blocked"] == 1 and w["jobs"]["released"] == 1
        assert w["last_problem"]["blocked"] is True and "anti-bot" in w["last_problem"]["reason"]
        assert w["paused_until"] - listed["worker"]["last_seen"] > 25 * 60
        assert "anti-bot" in w["pause_reason"]

    asyncio.run(run(scenario))


def test_site_error_release_is_not_a_block():
    async def scenario(bridge, url):
        crawl = asyncio.create_task(bridge.crawl("smiles", "GRU", "REC", "2027-01-15"))
        c = client(url, Outcome(release="a Smiles mostrou erro na página"))
        async with aiohttp.ClientSession(headers=c.headers) as http:
            assert await c.step(http) == "released"
        crawl.cancel()
        w = bridge.consumers["worker"]
        assert w.jobs["blocked"] == 0 and w.jobs["released"] == 1
        assert w.last_problem["blocked"] is False
        assert 100 < w.paused_until - w.last_seen <= 125  # pausa curta depois de erro

    asyncio.run(run(scenario))


def test_heartbeat_keeps_paused_worker_listed_and_polling_clears_the_pause():
    async def scenario(bridge, url):
        c = client(url, Outcome(payload=SMILES))
        c.pacer.failed("verificação anti-bot no Camoufox", blocked=True)
        async with aiohttp.ClientSession(headers=c.headers) as http:
            await c.heartbeat(http, c.pacer.wait_s())
            w = bridge.consumers["worker"]
            assert w.as_dict(w.last_seen)["paused_until"] and "anti-bot" in w.pause_reason
            # Voltou a pedir jobs: não está mais pausado.
            assert await c.step(http) is None
            assert bridge.consumers["worker"].as_dict(bridge.consumers["worker"].last_seen)["paused_until"] is None

    asyncio.run(run(scenario))


def test_run_loop_sends_heartbeat_only_on_long_waits(monkeypatch):
    sent = []

    async def scenario(bridge, url):
        c = client(url, Outcome(payload=SMILES))
        c.s.heartbeat_s = 0.05

        async def fake_heartbeat(_http, wait):
            sent.append(round(wait))
            raise asyncio.CancelledError  # sai do laço depois do primeiro aviso

        c.heartbeat = fake_heartbeat
        c.pacer.paused_until = c.pacer.clock() + 10  # espera curta: sem aviso
        task = asyncio.create_task(c.run())
        await asyncio.sleep(0.2)
        assert sent == []
        task.cancel()
        c.pacer.failed("x", blocked=True)  # espera longa: avisa
        try:
            await c.run()
        except asyncio.CancelledError:
            pass
        assert sent and sent[0] > 25 * 60

    asyncio.run(run(scenario))
