import os

RABBIT_URL = os.getenv("RABBIT_URL", "amqp://admin:12345678a@192.168.1.40")
QUEUE_NAME = os.getenv("QUEUE_NAME", "crawl.smiles")
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://postgres:12345678@192.168.1.40:5432/milesdb")
PREFETCH_COUNT = int(os.getenv("PREFETCH_COUNT", "1"))


def prefetch_for(queue_name: str) -> int:
    """Prefetch de uma fila: PREFETCH_<PROGRAMA> (crawl.smiles -> PREFETCH_SMILES) ou PREFETCH_COUNT."""
    key = "PREFETCH_" + queue_name.rsplit(".", 1)[-1].upper()
    return int(os.getenv(key) or PREFETCH_COUNT)
