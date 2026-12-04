"""Ponte entre a fila crawl.<provider> e a extensão Chrome "Milheirinho Coletor".

O consumer continua igual: para os providers da ponte, a função de crawl em vez de
abrir um navegador headless entrega o job à extensão e espera o JSON cru que a
página da companhia recebeu. O parse e as gravações no Postgres seguem no Python.

HTTP (Bearer token em tudo, menos /health):
    GET  /health                       estado da ponte e da extensão (sem dados de quem conecta)
    GET  /consumers                    extensões que falaram com a ponte nas últimas 24 h
    GET  /jobs/next?provider=azul|latam|smiles&wait=20   long-poll: 200 com o job ou 204
    POST /jobs/{id}/result   {"url", "payload"}   JSON da API de disponibilidade
    POST /jobs/{id}/failed   {"error"}
    POST /jobs/{id}/blocked  {"url"}               verificação anti-bot na aba
    POST /jobs/{id}/release  {"reason", "blocked", "pause_s"}
                                                   devolve o job: outro consumidor pega
                                                   (quem devolveu não recebe o mesmo de novo);
                                                   blocked: foi verificação anti-bot; pause_s:
                                                   quanto tempo o consumidor vai ficar parado
    POST /heartbeat          {"pause_s", "reason"}  consumidor pausado avisando que está vivo

Cada extensão se identifica nos cabeçalhos X-Consumer-Id (gerado na instalação),
X-Consumer-Name (nome dado nas opções, codificado como URL) e X-Extension-Version.
O IP é o de quem abriu a conexão.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import secrets
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Optional
from urllib.parse import unquote

from aiohttp import web

from worker.errors import RequeueJob

from worker.tudoazul_parser import AVAILABILITY_URL_FRAGMENT, build_url as azul_build_url
from worker.tudoazul_parser import parse_tudoazul_flights
from worker.latam_parser import REDEMPTION_URL_FRAGMENT, build_url as latam_build_url
from worker.latam_parser import parse_latam_flights
from worker.smiles_parser import AVAILABILITY_URL_FRAGMENT as SMILES_URL_FRAGMENT
from worker.smiles_parser import build_url as smiles_build_url, parse_smiles_flights

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 20 * 1024 * 1024
MAX_RELEASES = 3  # devolvido mais vezes que isso: o job falha
CONSUMER_ONLINE_S = 120     # sem falar com a ponte há mais que isso: desconectada
CONSUMER_FORGET_S = 86_400  # some da lista depois de 24 h sem aparecer
_SAFE_ID = re.compile(r"[^A-Za-z0-9._-]")


@dataclass(frozen=True)
class ProviderSpec:
    build_url: Callable[..., str]
    capture: str  # trecho da URL da resposta que a extensão deve capturar
    parse: Callable[[dict], list]


PROVIDERS: dict[str, ProviderSpec] = {
    "azul": ProviderSpec(azul_build_url, AVAILABILITY_URL_FRAGMENT, parse_tudoazul_flights),
    "latam": ProviderSpec(latam_build_url, REDEMPTION_URL_FRAGMENT, parse_latam_flights),
    "smiles": ProviderSpec(smiles_build_url, SMILES_URL_FRAGMENT, parse_smiles_flights),
}


class BridgeError(RuntimeError):
    """O job não voltou da extensão com uma resposta utilizável."""


class JobNotClaimed(BridgeError, RequeueJob):
    """Nenhuma extensão pegou o job a tempo: ele volta para a fila do RabbitMQ."""


@dataclass
class BridgeJob:
    id: str
    provider: str
    url: str
    capture: str
    created_at: float
    future: asyncio.Future
    claimed_at: Optional[float] = None
    claimed_by: Optional[str] = None
    # Desde quando o job espera alguém pegar (muda quando um consumidor o devolve).
    waiting_since: float = 0.0
    released_by: set[str] = field(default_factory=set)
    release_reasons: list[str] = field(default_factory=list)


@dataclass
class Consumer:
    """Uma extensão (um Chrome) que fala com a ponte."""
    id: str
    name: str
    version: str
    ip: str
    first_seen: float
    last_seen: float
    last_poll_at: dict[str, float] = field(default_factory=dict)  # provider → hora
    jobs: dict[str, int] = field(default_factory=lambda: {
        "claimed": 0, "done": 0, "failed": 0, "blocked": 0, "released": 0})
    current_job: Optional[str] = None
    last_job_at: Optional[float] = None
    last_claim_at: float = 0.0  # rodízio: o job vai para quem pegou um há mais tempo
    # Pausa que o próprio consumidor avisou (bloqueio, falhas seguidas, teto por hora).
    paused_until: Optional[float] = None
    pause_reason: str = ""
    # Última falha, bloqueio ou devolução: {"reason", "at", "blocked"}.
    last_problem: Optional[dict] = None

    def problem(self, reason: str, blocked: bool = False) -> None:
        self.last_problem = {"reason": reason, "at": time.time(), "blocked": blocked}

    def pause(self, seconds: float, reason: str) -> None:
        if seconds > 0:
            self.paused_until = time.time() + min(seconds, 24 * 3600)
            self.pause_reason = reason
        else:
            self.paused_until, self.pause_reason = None, ""

    def as_dict(self, now: float) -> dict:
        paused = self.paused_until is not None and self.paused_until > now
        return {
            "paused_until": self.paused_until if paused else None,
            "pause_reason": self.pause_reason if paused else "",
            "last_problem": self.last_problem,
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "ip": self.ip,
            "online": now - self.last_seen <= CONSUMER_ONLINE_S,
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
            "last_poll_at": self.last_poll_at,
            "jobs": self.jobs,
            "current_job": self.current_job,
            "last_job_at": self.last_job_at,
        }


class ExtensionBridge:
    def __init__(
        self,
        token: str,
        claim_timeout_s: float = 60,
        job_timeout_s: float = 90,
        poll_wait_s: float = 20,
        requeue_unclaimed: bool = True,
    ):
        if not token:
            raise ValueError("BRIDGE_TOKEN é obrigatório")
        self.token = token
        self.claim_timeout_s = claim_timeout_s
        self.job_timeout_s = job_timeout_s
        self.poll_wait_s = poll_wait_s
        self.requeue_unclaimed = requeue_unclaimed
        # Jobs à espera de consumidor e consumidores à espera de job, por programa.
        self._pending: dict[str, deque[BridgeJob]] = {}
        self._waiters: dict[str, list[tuple[Consumer, asyncio.Future]]] = {}
        self._jobs: dict[str, BridgeJob] = {}
        self._seq = itertools.count(1)
        self.last_poll_at: dict[str, float] = {}
        self.last_result_at: dict[str, float] = {}
        self.consumers: dict[str, Consumer] = {}

    # ── lado do worker ────────────────────────────────────────────────────
    def _enqueue(self, job: BridgeJob) -> None:
        """Entrega a quem está esperando e pegou um job há mais tempo; sem ninguém, guarda.

        Não é por ordem de chegada da consulta: com consultas longas do mesmo tamanho,
        quem está um pouco adiantado no ciclo ganharia quase todos os jobs.
        """
        waiters = [(c, f) for c, f in self._waiters.get(job.provider, [])
                   if not f.done() and c.id not in job.released_by]
        if waiters:
            consumer, future = min(waiters, key=lambda w: w[0].last_claim_at)
            future.set_result(job)
        else:
            self._pending.setdefault(job.provider, deque()).append(job)

    def _take_pending(self, provider: str, consumer: Consumer) -> Optional[BridgeJob]:
        pending = self._pending.get(provider)
        if not pending:
            return None
        for job in list(pending):
            if job.future.done():  # expirou antes de alguém pegar
                pending.remove(job)
            elif consumer.id not in job.released_by:
                pending.remove(job)
                return job
        return None

    def crawler_for(self, provider: str):
        async def crawl(origem: str, destino: str, data: str, adultos: int = 1):
            return await self.crawl(provider, origem, destino, data, adultos)
        return crawl

    async def crawl(self, provider: str, origem: str, destino: str, data: str, adultos: int = 1):
        spec = PROVIDERS[provider]
        url = spec.build_url(origem, destino, data, adultos)
        job = BridgeJob(
            id=f"{provider}-{next(self._seq)}-{secrets.token_hex(3)}",
            provider=provider,
            url=url,
            capture=spec.capture,
            created_at=time.time(),
            future=asyncio.get_running_loop().create_future(),
        )
        job.waiting_since = job.created_at
        self._jobs[job.id] = job
        self._enqueue(job)
        logger.info("Ponte: job %s aguardando a extensão %s", job.id, url)
        try:
            payload = await self._wait(job)
        finally:
            self._jobs.pop(job.id, None)
            if not job.future.done():
                job.future.cancel()

        flights = spec.parse(payload)
        for flight in flights:
            flight["crawler_url"] = url
        logger.info("Ponte: job %s voltou com %d tarifas", job.id, len(flights))
        return payload, flights

    async def _wait(self, job: BridgeJob) -> dict:
        # O prazo depende do estado, que muda enquanto espera: sem dono, conta desde que
        # entrou (ou foi devolvido) na fila; com dono, desde que ele pegou.
        while True:
            if job.claimed_at is None:
                remaining = job.waiting_since + self.claim_timeout_s - time.time()
                if remaining <= 0:
                    message = (f"nenhuma extensão pegou o job em {self.claim_timeout_s:.0f} s "
                               "(o Chrome com a extensão está aberto?)")
                    if job.release_reasons:
                        message += f"; devolvido antes: {'; '.join(job.release_reasons)}"
                    raise (JobNotClaimed if self.requeue_unclaimed else BridgeError)(message)
            else:
                remaining = job.claimed_at + self.job_timeout_s - time.time()
                if remaining <= 0:
                    raise BridgeError(f"a extensão não devolveu o job em {self.job_timeout_s:.0f} s")
            try:
                return await asyncio.wait_for(asyncio.shield(job.future), min(remaining, 1.0))
            except asyncio.TimeoutError:
                continue

    # ── lado HTTP (extensão) ──────────────────────────────────────────────
    def app(self) -> web.Application:
        app = web.Application(middlewares=[self._auth], client_max_size=MAX_BODY_BYTES)
        app.router.add_get("/health", self._health)
        app.router.add_get("/consumers", self._consumers)
        app.router.add_get("/jobs/next", self._next)
        app.router.add_post("/jobs/{job_id}/result", self._result)
        app.router.add_post("/jobs/{job_id}/failed", self._failed)
        app.router.add_post("/jobs/{job_id}/blocked", self._blocked)
        app.router.add_post("/jobs/{job_id}/release", self._release)
        app.router.add_post("/heartbeat", self._heartbeat)
        return app

    async def start(self, host: str, port: int) -> web.AppRunner:
        runner = web.AppRunner(self.app())
        await runner.setup()
        await web.TCPSite(runner, host, port).start()
        logger.info("Ponte da extensão ouvindo em http://%s:%s", host, port)
        return runner

    @web.middleware
    async def _auth(self, request: web.Request, handler):
        if request.path != "/health":
            expected = f"Bearer {self.token}"
            if not secrets.compare_digest(request.headers.get("Authorization", ""), expected):
                return web.json_response({"error": "token inválido"}, status=401)
        return await handler(request)

    def _consumer(self, request: web.Request) -> Consumer:
        """Registra (ou atualiza) quem fez a chamada; extensão antiga sem id vira 'ip:<ip>'."""
        now = time.time()
        ip = request.remote or "?"
        raw_id = _SAFE_ID.sub("", request.headers.get("X-Consumer-Id", ""))[:64]
        consumer_id = raw_id or f"ip:{ip}"
        name = unquote(request.headers.get("X-Consumer-Name", "")).strip()[:60]
        version = _SAFE_ID.sub("", request.headers.get("X-Extension-Version", ""))[:20]
        consumer = self.consumers.get(consumer_id)
        if consumer is None:
            consumer = self.consumers[consumer_id] = Consumer(consumer_id, name, version, ip, now, now)
            logger.info("Ponte: extensão nova %s (%s, %s, v%s)", consumer_id, name or "sem nome", ip, version or "?")
        consumer.name, consumer.version, consumer.ip, consumer.last_seen = name, version, ip, now
        for key in [k for k, c in self.consumers.items() if now - c.last_seen > CONSUMER_FORGET_S]:
            del self.consumers[key]
        return consumer

    def _finish(self, request: web.Request, job: BridgeJob, outcome: str) -> None:
        consumer = self._consumer(request)
        consumer.jobs[outcome] += 1
        consumer.last_job_at = time.time()
        if consumer.current_job == job.id:
            consumer.current_job = None

    async def _consumers(self, _request: web.Request):
        now = time.time()
        items = sorted(self.consumers.values(), key=lambda c: c.last_seen, reverse=True)
        return web.json_response({"now": now, "consumers": [c.as_dict(now) for c in items]})

    async def _health(self, _request: web.Request):
        now = time.time()
        return web.json_response({
            "ok": True,
            "providers": sorted(PROVIDERS),
            "waiting": {p: sum(1 for j in q if not j.future.done()) for p, q in self._pending.items()},
            "in_flight": sum(1 for j in self._jobs.values() if j.claimed_at is not None),
            "last_poll_at": self.last_poll_at,
            "last_result_at": self.last_result_at,
            "consumers_online": sum(1 for c in self.consumers.values() if now - c.last_seen <= CONSUMER_ONLINE_S),
        })

    async def _next(self, request: web.Request):
        provider = request.query.get("provider", "azul")
        if provider not in PROVIDERS:
            return web.json_response({"error": f"provider desconhecido: {provider}"}, status=400)
        self.last_poll_at[provider] = time.time()
        consumer = self._consumer(request)
        consumer.last_poll_at[provider] = consumer.last_seen
        consumer.pause(0, "")  # voltou a pedir jobs: não está mais pausado
        try:
            wait = min(max(float(request.query.get("wait", self.poll_wait_s)), 0), 25)
        except ValueError:
            wait = self.poll_wait_s
        job = self._take_pending(provider, consumer)
        if job is not None:
            return self._hand_out(job, consumer)
        if wait <= 0:
            return web.Response(status=204)
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        entry = (consumer, future)
        self._waiters.setdefault(provider, []).append(entry)
        try:
            job = await asyncio.wait_for(asyncio.shield(future), wait)
        except asyncio.TimeoutError:
            return web.Response(status=204)
        finally:
            self._waiters[provider].remove(entry)
            # Consulta encerrada (timeout ou conexão caiu) logo depois de receber um job:
            # o job volta para a fila em vez de se perder.
            if future.done() and not future.cancelled() and (job is None or job is not future.result()):
                self._enqueue(future.result())
        return self._hand_out(job, consumer)

    def _hand_out(self, job: BridgeJob, consumer: Consumer) -> web.Response:
        job.claimed_at = time.time()
        job.claimed_by = consumer.id
        consumer.last_claim_at = job.claimed_at
        consumer.current_job = job.id
        consumer.jobs["claimed"] += 1
        logger.info("Ponte: job %s entregue à extensão %s (%s)", job.id, consumer.name or consumer.id, consumer.ip)
        return web.json_response({
            "id": job.id,
            "provider": job.provider,
            "url": job.url,
            "capture": job.capture,
            "timeout_s": self.job_timeout_s,
        })

    def _open_job(self, request: web.Request) -> Optional[BridgeJob]:
        job = self._jobs.get(request.match_info["job_id"])
        return job if job is not None and not job.future.done() else None

    async def _body(self, request: web.Request) -> dict:
        try:
            body = await request.json()
        except Exception:
            raise web.HTTPBadRequest(text="corpo não é JSON") from None
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(text="corpo deve ser um objeto")
        return body

    async def _result(self, request: web.Request):
        body = await self._body(request)
        job = self._open_job(request)
        if job is None:
            return web.json_response({"error": "job inexistente ou expirado"}, status=410)
        payload = body.get("payload")
        if not isinstance(payload, dict):
            return web.json_response({"error": "payload deve ser o JSON da API"}, status=400)
        self.last_result_at[job.provider] = time.time()
        self._finish(request, job, "done")
        job.future.set_result(payload)
        return web.json_response({"ok": True})

    async def _failed(self, request: web.Request):
        body = await self._body(request)
        job = self._open_job(request)
        if job is None:
            return web.json_response({"error": "job inexistente ou expirado"}, status=410)
        error = str(body.get("error") or "erro sem detalhe")[:500]
        logger.warning("Ponte: extensão falhou o job %s: %s", job.id, error)
        self._finish(request, job, "failed")
        self._consumer(request).problem(error)
        job.future.set_exception(BridgeError(f"extensão: {error}"))
        return web.json_response({"ok": True})

    async def _blocked(self, request: web.Request):
        body = await self._body(request)
        job = self._open_job(request)
        if job is None:
            return web.json_response({"error": "job inexistente ou expirado"}, status=410)
        url = str(body.get("url") or job.url)[:500]
        logger.warning("Ponte: verificação anti-bot no job %s (%s); extensão pausou %s", job.id, url, job.provider)
        self._finish(request, job, "blocked")
        self._consumer(request).problem("verificação anti-bot", blocked=True)
        job.future.set_exception(BridgeError(f"bloqueio anti-bot em {url}"))
        return web.json_response({"ok": True})

    async def _release(self, request: web.Request):
        """O consumidor não conseguiu (sem resposta, erro do site, pausado): outro tenta.

        Quem devolveu não recebe o mesmo job de novo. Depois de MAX_RELEASES devoluções,
        ou quando todos os prazos acabam, o job falha como antes.
        """
        body = await self._body(request)
        job = self._open_job(request)
        if job is None:
            return web.json_response({"error": "job inexistente ou expirado"}, status=410)
        consumer = self._consumer(request)
        if job.claimed_by != consumer.id:
            return web.json_response({"error": "job não está com este consumidor"}, status=409)
        reason = str(body.get("reason") or "sem detalhe")[:300]
        blocked = body.get("blocked") is True
        who = consumer.name or consumer.id
        self._finish(request, job, "released")
        # Bloqueio devolvido também conta como bloqueio, para aparecer no painel.
        if blocked:
            consumer.jobs["blocked"] += 1
        consumer.problem(reason, blocked)
        consumer.pause(_seconds(body.get("pause_s")), reason)
        job.released_by.add(consumer.id)
        job.release_reasons.append(f"{who}: {reason}")
        if len(job.release_reasons) > MAX_RELEASES:
            logger.warning("Ponte: job %s devolvido %d vezes; falhou", job.id, len(job.release_reasons))
            job.future.set_exception(BridgeError("devolvido por todos: " + "; ".join(job.release_reasons)))
            return web.json_response({"ok": True, "requeued": False})
        logger.info("Ponte: job %s devolvido por %s (%s); volta para a fila", job.id, who, reason)
        job.claimed_at = None
        job.claimed_by = None
        job.waiting_since = time.time()
        self._enqueue(job)
        return web.json_response({"ok": True, "requeued": True})

    async def _heartbeat(self, request: web.Request):
        """Consumidor pausado avisando que está vivo (e até quando fica parado)."""
        body = await self._body(request)
        consumer = self._consumer(request)
        consumer.pause(_seconds(body.get("pause_s")), str(body.get("reason") or "pausado")[:300])
        return web.json_response({"ok": True})


def _seconds(value) -> float:
    """Segundos de pausa vindos do consumidor; qualquer coisa inválida vira 0."""
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return 0.0
    return seconds if seconds > 0 and seconds == seconds else 0.0
