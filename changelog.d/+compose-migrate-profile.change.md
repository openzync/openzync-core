Added a dedicated migrate profile job to docker-compose.backend.yml so Alembic migrations run as a one-shot service instead of overloading the API startup path.
