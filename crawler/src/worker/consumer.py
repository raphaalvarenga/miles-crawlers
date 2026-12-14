import asyncio
import json
import logging
import os
from datetime import date
import aio_pika
from aio_pika import IncomingMessage, ExchangeType
from worker.config import RABBIT_URL, QUEUE_NAME, prefetch_for
from worker.db import (
    init_db,
    close_db,
    mark_job_done,
    mark_job_failed,
    get_job_search_id,
    mark_search_request_provider_done,
    mark_job_running,
    mark_job_queued,
    mark_search_request_provider_failed,
    insert_fare_snapshot,
    db_now,
    delete_stale_fare_snapshots,
    insert_fare_price_history,
)
from worker.errors import RequeueJob
from worker.utils import cheapest_snapshots, flight_to_snapshot, summarize_price_history

logger = logging.getLogger(__name__)


# Imports tardios: a ponte da extensão roda sem Camoufox instalado.
async def _crawl_smiles(*args):
    from worker.smiles_crawler import crawl_smiles
    return await crawl_smiles(*args)


async def _crawl_tudoazul(*args):
    from worker.tudoazul_crawler import crawl_tudoazul
    return await crawl_tudoazul(*args)


# provider -> async (origem, destino, data, adultos) -> (api_data, flights).
# run_bridge.py troca a entrada da Azul pela ponte com a extensão Chrome.
CRAWLERS = {
    "smiles": _crawl_smiles,
    "azul": _crawl_tudoazul,
}


async def _mark_provider_done(search_id, provider):
    result = await mark_search_request_provider_done(search_id, provider)
    if result == "UPDATE 0":
        logger.warning(
            "Nenhum search_request_provider encontrado para search_id=%s provider=%s",
            search_id,
            provider,
        )
    else:
        logger.info(
            "search_request_provider atualizado para Done: search_id=%s provider=%s",
            search_id,
            provider,
        )


async def handle_message(message: IncomingMessage):
    job_id = None
    search_id = None
    provider = "smiles"
    # ignore_processed: quando o job volta para a fila, o nack é feito aqui dentro.
    async with message.process(requeue=False, ignore_processed=True):
        try:
            payload = json.loads(message.body)
            job_id = payload.get("job_id")
            search_id = (
                payload.get("search_id")
                or payload.get("searchId")
                or payload.get("SearchId")
            )
            origin = payload.get("origin")
            destination = payload.get("destination")
            travel_date = payload.get("travel_date")
            adultos = payload.get("adults", 1)
            provider = payload.get("provider", "smiles").lower()
            logger.info("Job recebido: id=%s provider=%s search_id=%s", job_id, provider, search_id)

            await mark_job_running(job_id)
            if search_id is None and job_id is not None:
                search_id = await get_job_search_id(job_id)
                logger.info("SearchId recuperado do crawl job: id=%s search_id=%s", job_id, search_id)

            crawler = CRAWLERS.get(provider)
            if crawler is None:
                raise ValueError(f"Provider não suportado: {provider}")

            logger.info("Iniciando crawler: id=%s provider=%s rota=%s-%s data=%s", job_id, provider, origin, destination, travel_date)
            api_data, flights = await crawler(origin, destination, travel_date, adultos)
            logger.info("Crawler concluído: id=%s provider=%s voos=%d", job_id, provider, len(flights))
            if not flights:
                if search_id is not None:
                    await _mark_provider_done(search_id, provider)
                else:
                    logger.warning("Job %s concluído sem SearchId; provider permanecerá sem atualização", job_id)
                await mark_job_done(job_id, provider)
                return

            crawled_since = await db_now()
            snapshots = cheapest_snapshots(
                [flight_to_snapshot(flight, travel_date, provider) for flight in flights])
            for snapshot in snapshots:
                await insert_fare_snapshot(snapshot)

            # Histórico de preços: uma linha por cabine a cada coleta. Uma falha aqui
            # (ex.: tabela ainda não criada pela migração da API) não derruba o job.
            try:
                await insert_fare_price_history(summarize_price_history(snapshots), crawled_since)
            except Exception:
                logger.exception("Job %s: não foi possível gravar o histórico de preços", job_id)

            # Só limpa quando o crawl trouxe voos: lista vazia pode ser falha da página.
            removed = await delete_stale_fare_snapshots(
                str(origin).upper(),
                str(destination).upper(),
                date.fromisoformat(str(travel_date)[:10]),
                provider,
                crawled_since,
            )
            if removed:
                logger.info("Job %s: %d voos que saíram de venda removidos", job_id, removed)

            if search_id is not None:
                await _mark_provider_done(search_id, provider)
            else:
                logger.warning("Job %s concluído sem SearchId; provider permanecerá sem atualização", job_id)
            await mark_job_done(job_id, provider)
        except RequeueJob as error:
            logger.warning("Job %s volta para a fila: %s", job_id, error)
            if job_id is not None:
                try:
                    await mark_job_queued(job_id)
                except Exception:
                    logger.exception("Não foi possível marcar o crawl job %s como queued", job_id)
            await message.nack(requeue=True)
        except Exception as error:
            logger.exception("Erro ao processar job %s", job_id)

            if job_id is not None:
                try:
                    await mark_job_failed(job_id, str(error))
                except Exception:
                    logger.exception("Não foi possível marcar o crawl job %s como failed", job_id)

            if search_id is not None:
                try:
                    await mark_search_request_provider_failed(search_id, provider)
                except Exception:
                    logger.exception(
                        "Não foi possível marcar o search request provider %s como Failed",
                        search_id,
                    )

async def main(queue_names=None):
    """Consome QUEUE_NAME, ou várias filas, cada uma no seu canal com o seu prefetch."""
    queue_names = list(queue_names or [QUEUE_NAME])
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    await init_db()
    connection = await aio_pika.connect_robust(RABBIT_URL)
    for name in queue_names:
        channel = await connection.channel()
        prefetch = prefetch_for(name)
        await channel.set_qos(prefetch_count=prefetch)
        queue = await channel.declare_queue(name, passive=True)
        await queue.consume(handle_message)
        logger.info("Fila %s: prefetch %d", name, prefetch)

    print(f"Listening on {', '.join(queue_names)}...")
    try:
        await asyncio.Future()
    finally:
        await connection.close()
        await close_db()

if __name__ == "__main__":
    asyncio.run(main())
