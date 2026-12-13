FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app \
    MPLCONFIGDIR=/tmp/matplotlib

WORKDIR /app

# Install dependencies from pyproject.toml first to keep Docker layer caching intact across code edits
COPY pyproject.toml ./
RUN python -c "import tomllib, subprocess, sys; deps = tomllib.load(open('pyproject.toml', 'rb'))['project']['dependencies']; subprocess.check_call([sys.executable, '-m', 'pip', 'install', '--no-cache-dir', *deps])"

COPY main.py README.md ./
COPY iris ./iris
COPY assets ./assets
COPY config ./config

RUN groupadd --gid 1000 iris \
    && useradd --uid 1000 --gid iris --shell /bin/bash --create-home iris \
    && mkdir -p /app/logs /tmp/matplotlib \
    && chown -R iris:iris /app /tmp/matplotlib

USER iris

CMD ["python", "main.py"]

