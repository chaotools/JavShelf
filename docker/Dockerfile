FROM python:3.14.11-slim AS builder

WORKDIR /app

ENV PATH=/root/.local/bin:$PATH \
    PIP_NO_CACHE_DIR=1 \
    POETRY_CACHE_DIR=/tmp/poetry-cache

RUN python -c "import sys, sysconfig; assert sys.version_info[:3] == (3, 14, 11) and not sysconfig.get_config_var('Py_GIL_DISABLED'), sys.version" && \
    apt-get update && \
    apt-get install -y --no-install-recommends git && \
    rm -rf /var/lib/apt/lists/* && \
    pip install pipx && \
    pipx ensurepath && \
    pipx install poetry==2.5.3

COPY . .

# 保留 .git 供 poetry-dynamic-versioning 计算版本，安装完成后删除；仅安装 main 运行集
RUN poetry self add poetry-dynamic-versioning==1.10.2 && \
    poetry config virtualenvs.in-project true && \
    poetry install --only main && \
    poetry run python -c "import sys, sysconfig, sqlite3, importlib.util as u; assert sys.version_info[:3] == (3, 14, 11) and not sysconfig.get_config_var('Py_GIL_DISABLED'); assert not any(u.find_spec(m) for m in ('PySide6', 'pytest', 'slimeface', 'cx_Freeze')); import javsp.config, javsp.cropper, javsp.library.naming; print('runtime ok', sys.executable, sqlite3.sqlite_version)" && \
    poetry run python -m javsp -h > /dev/null && \
    rm -rf /app/.git /tmp/poetry-cache


FROM python:3.14.11-slim AS runner

WORKDIR /app

COPY --from=builder /app/ /app/

ENTRYPOINT ["/app/.venv/bin/javshelf"]
CMD ["-i", "/video"]
