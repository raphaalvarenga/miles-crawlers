# Miles Crawlers — Smiles worker

Minimal Python worker that consumes crawl jobs for the `smiles` provider from RabbitMQ,
executes a headless crawl using Camoufox and persists results to Postgres.

Environment variables:

- `RABBIT_URL` (e.g. `amqp://guest:guest@localhost/`)
- `QUEUE_NAME` (default `crawl.smiles`)
- `DATABASE_URL` (Postgres DSN, e.g. `postgresql://user:pass@host:5432/db`)
- `PREFETCH_COUNT` (int; optional)

Run:

```
python run_worker.py
```

## Como consumidor da ponte (Camoufox ao lado das extensões)

```
set BRIDGE_URL=http://192.168.1.40:8765
set BRIDGE_TOKEN=<token da ponte>
python run_bridge_client.py
```

Pede jobs da Smiles à ponte (`GET /jobs/next`), como a extensão, e aparece na lista de
consumidores. O que não conseguir volta à ponte (`POST /jobs/{id}/release`) e uma extensão
pega o mesmo job. Intervalo, teto por hora e pausas: ver o topo de `run_bridge_client.py`.
Na ponte, `PREFETCH_SMILES=2` deixa um job para o worker e outro para a extensão.
