Share one pooled httpx.AsyncClient for Prometheus (core.prom_client, closed on lifespan shutdown) instead of opening a connection pool per query in MetricsService and the admin metrics router.
