"""Consumidor da ponte com Camoufox: pega jobs da Smiles na ponte como uma extensão faria.

A ponte (run_bridge.py) continua sendo a única dona da fila crawl.smiles. Este cliente
aparece na lista de consumidores (GET /consumers) ao lado das extensões e segue as mesmas
regras delas: intervalo entre buscas, teto por hora e pausa quando começa a falhar.

O que ele não consegue (nenhuma resposta, erro do site, verificação anti-bot) volta para
a ponte com POST /jobs/{id}/release, e uma extensão pega o mesmo job. Assim o Camoufox
nunca derruba uma busca que o Chrome conseguiria fazer. A devolução diz se foi bloqueio e
quanto tempo ele fica parado; durante a pausa, POST /heartbeat mantém o painel mostrando
"pausado" em vez de "desconectado".
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
import socket
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Optional
from urllib.parse import quote, urlparse

import aiohttp

logger = logging.getLogger(__name__)

VERSION = "worker-1"
SMILES_HOST = "www.smiles.com.br"

# Os mesmos textos que a extensão procura (extension/relay.js).
BLOCK_PATTERNS = [re.compile(p, re.I) for p in (
    r"valida[çc][ãa]o de seguran[çc]a",
    r"eu sou humano",
)]
SITE_ERROR_PATTERNS = [re.compile(p, re.I) for p in (
    r"tivemos um problema",
    r"n[ãa]o foi poss[íi]vel concluir sua solicita[çc][ãa]o",
)]


@dataclass
class Settings:
    bridge_url: str
    token: str
    consumer_id: str = field(default_factory=lambda: f"smiles-worker-{socket.gethostname()}")
    consumer_name: str = "Smiles worker (Camoufox)"
    provider: str = "smiles"
    poll_wait_s: int = 20
    delay_min_s: float = 8
    delay_max_s: float = 20
    max_per_hour: int = 60
    error_cooldown_s: float = 120          # depois de qualquer falha
    failures_to_pause: int = 3             # falhas seguidas até a pausa longa
    pause_s: float = 15 * 60
    block_pause_s: float = 30 * 60         # verificação anti-bot
    margin_s: float = 15                   # folga para devolver antes do prazo da ponte
    # Parado por mais que isso, avisa a ponte que está vivo (e até quando fica parado) a
    # cada heartbeat_s: sem isso, a ponte o mostra como desconectado depois de 2 min.
    heartbeat_after_s: float = 30
    heartbeat_s: float = 60


class Pacer:
    """Ritmo e pausas, como a extensão: intervalo, teto por hora, pausa por falhas."""

    def __init__(self, settings: Settings, clock: Callable[[], float] = time.time):
        self.s = settings
        self.clock = clock
        self.times: deque[float] = deque()
        self.failures = 0
        self.paused_until = 0.0
        self.reason = ""

    def wait_s(self) -> float:
        """Quanto esperar antes de pedir o próximo job (0: pode pedir já)."""
        now = self.clock()
        while self.times and now - self.times[0] >= 3600:
            self.times.popleft()
        waits = [self.paused_until - now]
        if len(self.times) >= self.s.max_per_hour:
            waits.append(self.times[0] + 3600 - now)
        return max(0.0, *waits)

    def why_waiting(self) -> str:
        """Motivo da espera atual, para a ponte mostrar no painel."""
        if self.paused_until > self.clock() and self.reason:
            return self.reason
        return "teto de buscas por hora"

    def started(self) -> None:
        self.times.append(self.clock())

    def ok(self) -> None:
        self.failures = 0
        self.reason = ""
        self.paused_until = self.clock() + random.uniform(self.s.delay_min_s, self.s.delay_max_s)

    def failed(self, reason: str, blocked: bool = False) -> None:
        self.failures += 1
        self.reason = reason
        pause = self.s.error_cooldown_s
        if blocked:
            pause = self.s.block_pause_s
        elif self.failures >= self.s.failures_to_pause:
            pause = self.s.pause_s
        self.paused_until = self.clock() + pause
        logger.warning("Smiles worker: %s; %d falha(s) seguida(s); pausa de %.0f s",
                       reason, self.failures, pause)


@dataclass
class Outcome:
    payload: Optional[dict] = None   # resposta da API para devolver à ponte
    release: Optional[str] = None    # motivo para devolver o job
    blocked: bool = False


def capture_smiles(url: str, capture: str, deadline: float) -> Outcome:
    """Abre o Camoufox e decide o que fazer com o job (roda numa thread)."""
    from worker.smiles_crawler import _capture_once, _flight_count, _summary

    captured, responses, _urls, title, text = _capture_once(url, deadline=deadline)
    captured = [p for p in captured if isinstance(p, dict)]
    if captured:
        best = max(captured, key=_flight_count)
        if not _flight_count(best):
            logger.info("Smiles worker: resposta sem voos: %s", _summary(best))
        return Outcome(payload=best)
    page = f"{title}\n{text}"
    if any(p.search(page) for p in BLOCK_PATTERNS):
        return Outcome(release="verificação anti-bot no Camoufox", blocked=True)
    if any(p.search(page) for p in SITE_ERROR_PATTERNS):
        return Outcome(release="a Smiles mostrou erro na página")
    return Outcome(release=f"nenhuma resposta de disponibilidade ({responses} respostas na página)")


class BridgeClient:
    def __init__(self, settings: Settings, capture=capture_smiles, pacer: Optional[Pacer] = None):
        self.s = settings
        self.capture = capture
        self.pacer = pacer or Pacer(settings)
        self.base = settings.bridge_url.rstrip("/")
        self.headers = {
            "Authorization": f"Bearer {settings.token}",
            "X-Consumer-Id": settings.consumer_id,
            "X-Consumer-Name": quote(settings.consumer_name),
            "X-Extension-Version": VERSION,
        }

    async def run(self) -> None:
        logger.info("Smiles worker: consumindo %s em %s como %s",
                    self.s.provider, self.base, self.s.consumer_name)
        async with aiohttp.ClientSession(headers=self.headers) as http:
            while True:
                wait = self.pacer.wait_s()
                if wait > 0:
                    if wait >= self.s.heartbeat_after_s:
                        await self.heartbeat(http, wait)
                    await asyncio.sleep(min(wait, self.s.heartbeat_s))
                    continue
                try:
                    await self.step(http)
                except aiohttp.ClientError as error:
                    logger.warning("Smiles worker: ponte inacessível: %s", error)
                    await asyncio.sleep(15)

    async def step(self, http: aiohttp.ClientSession) -> Optional[str]:
        """Pede um job e trata. Devolve 'done', 'released', 'rejected' ou None (fila vazia)."""
        timeout = aiohttp.ClientTimeout(total=self.s.poll_wait_s + 15)
        async with http.get(f"{self.base}/jobs/next",
                            params={"provider": self.s.provider, "wait": str(self.s.poll_wait_s)},
                            timeout=timeout) as resp:
            if resp.status == 204:
                return None
            if resp.status == 401:
                raise SystemExit("BRIDGE_TOKEN recusado pela ponte")
            resp.raise_for_status()
            job = await resp.json()

        if job.get("provider") != self.s.provider or urlparse(job.get("url", "")).hostname != SMILES_HOST:
            await self._post(http, job, "release", {"reason": "job fora do que este worker atende"})
            self.pacer.failed("job inesperado da ponte")
            return "rejected"

        self.pacer.started()
        budget = float(job.get("timeout_s") or 90) - self.s.margin_s
        deadline = time.monotonic() + max(budget, 20)
        logger.info("Smiles worker: job %s %s", job["id"], job["url"])
        loop = asyncio.get_running_loop()
        try:
            outcome = await loop.run_in_executor(None, self.capture, job["url"], job.get("capture", ""), deadline)
        except Exception as error:
            logger.exception("Smiles worker: o Camoufox falhou no job %s", job["id"])
            outcome = Outcome(release=f"Camoufox: {str(error)[:200]}")

        if outcome.payload is not None:
            if await self._post(http, job, "result", {"url": job["url"], "payload": outcome.payload}):
                self.pacer.ok()
                return "done"
            self.pacer.failed("a ponte não aceitou o resultado (prazo do job?)")
            return "released"
        # Pausa decidida antes de devolver: a ponte mostra o motivo e até quando fica parado.
        reason = outcome.release or "falha"
        self.pacer.failed(reason, blocked=outcome.blocked)
        await self._post(http, job, "release",
                         {"reason": reason, "blocked": outcome.blocked, "pause_s": round(self.pacer.wait_s())})
        return "released"

    async def heartbeat(self, http: aiohttp.ClientSession, wait: float) -> None:
        """Avisa a ponte que está vivo, mas parado por `wait` segundos."""
        try:
            async with http.post(f"{self.base}/heartbeat",
                                 json={"pause_s": round(wait), "reason": self.pacer.why_waiting()},
                                 timeout=aiohttp.ClientTimeout(total=15)) as resp:
                if resp.status >= 400:
                    logger.warning("Smiles worker: /heartbeat: HTTP %s", resp.status)
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            logger.warning("Smiles worker: ponte inacessível no heartbeat: %s", error)

    async def _post(self, http: aiohttp.ClientSession, job: dict, action: str, body: dict) -> bool:
        async with http.post(f"{self.base}/jobs/{job['id']}/{action}", json=body,
                             timeout=aiohttp.ClientTimeout(total=30)) as resp:
            if resp.status >= 400:
                logger.warning("Smiles worker: /%s do job %s: HTTP %s %s",
                               action, job["id"], resp.status, (await resp.text())[:200])
                return False
            return True
