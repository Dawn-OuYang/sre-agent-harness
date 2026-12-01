FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY pyproject.toml ./
COPY src/ src/
RUN python -m pip install --no-cache-dir .
COPY policies/ policies/
COPY data/runbooks/ data/runbooks/
