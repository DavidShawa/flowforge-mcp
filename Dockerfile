FROM ghcr.io/astral-sh/uv:0.13.0 AS uv

FROM python:3.11-slim-bookworm AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1
WORKDIR /app
# The dependencies change less often than the source, so they get a layer of their own.
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --extra postgres --no-install-project
COPY src ./src
COPY docs/bench ./docs/bench
RUN uv sync --locked --no-dev --extra postgres --no-editable

FROM python:3.11-slim-bookworm
# A new volume takes over the owner of /data, so the server can write to it.
RUN useradd --uid 10001 --no-create-home flowforge && install -d -o flowforge /data
COPY --from=build /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 FLOWFORGE_DB=/data/flowforge.db
USER flowforge
EXPOSE 8322
# --with-page shows all data to anyone who can reach the port, and --demo-passwords lets them sign in
# as any user with a public password. docker-compose.yml publishes the port on 127.0.0.1 only. With
# docker run, write -p 127.0.0.1:8322:8322 and not -p 8322:8322. --public-url is the address on the
# machine that runs the container, so another port there needs another --public-url.
CMD ["flowforge", "serve-http", "--host", "0.0.0.0", "--with-page", "--demo-passwords", "--public-url", "http://127.0.0.1:8322", "--port", "8322"]
