"""Smiles worker (Camoufox) como consumidor da ponte, igual a uma extensão.

    set BRIDGE_URL=http://192.168.1.40:8765
    set BRIDGE_TOKEN=<o mesmo token da ponte>
    python run_bridge_client.py

O que ele não conseguir buscar volta para a ponte, e uma extensão tenta. Variáveis
(todas opcionais, menos as duas acima):

    WORKER_NAME             nome na lista de consumidores ("Smiles worker (Camoufox)")
    WORKER_ID               identificador fixo (padrão: smiles-worker-<hostname>)
    WORKER_DELAY_MIN_S / WORKER_DELAY_MAX_S     intervalo entre buscas (8 / 20)
    WORKER_MAX_PER_HOUR     teto de buscas por hora (60)
    WORKER_ERROR_COOLDOWN_S pausa depois de uma falha (120)
    WORKER_FAILURES_TO_PAUSE / WORKER_PAUSE_S   falhas seguidas até a pausa longa (3 / 900)
    WORKER_BLOCK_PAUSE_S    pausa depois de uma verificação anti-bot (1800)
"""

import asyncio
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "src"))

from worker.bridge_client import BridgeClient, Settings  # noqa: E402


def settings_from_env() -> Settings:
    url, token = os.getenv("BRIDGE_URL", ""), os.getenv("BRIDGE_TOKEN", "")
    if not url or not token:
        sys.exit("Defina BRIDGE_URL e BRIDGE_TOKEN.")
    s = Settings(bridge_url=url, token=token)
    s.consumer_name = os.getenv("WORKER_NAME") or s.consumer_name
    s.consumer_id = os.getenv("WORKER_ID") or s.consumer_id
    for env, attr in (
        ("WORKER_DELAY_MIN_S", "delay_min_s"),
        ("WORKER_DELAY_MAX_S", "delay_max_s"),
        ("WORKER_MAX_PER_HOUR", "max_per_hour"),
        ("WORKER_ERROR_COOLDOWN_S", "error_cooldown_s"),
        ("WORKER_FAILURES_TO_PAUSE", "failures_to_pause"),
        ("WORKER_PAUSE_S", "pause_s"),
        ("WORKER_BLOCK_PAUSE_S", "block_pause_s"),
    ):
        if os.getenv(env):
            setattr(s, attr, type(getattr(s, attr))(float(os.environ[env])))
    return s


if __name__ == "__main__":
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        asyncio.run(BridgeClient(settings_from_env()).run())
    except KeyboardInterrupt:
        pass
