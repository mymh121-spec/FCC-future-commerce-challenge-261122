FROM python:3.11-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN groupadd --system fcc && useradd --system --gid fcc --create-home fcc

COPY pyproject.toml ./
COPY fcc_commerce ./fcc_commerce
COPY api_data ./api_data
COPY reference_data ./reference_data
COPY pp_data ./pp_data
COPY .streamlit ./.streamlit

RUN pip install --upgrade pip && pip install .

RUN mkdir -p /data/fcc-server && chown -R fcc:fcc /app /data/fcc-server
ENV FCC_BUYER_DB_DIR=/data/fcc-server \
    FCC_DB_URL=sqlite:////data/fcc-server/commerce_orders.sqlite3

USER fcc

EXPOSE 8000 8501

CMD ["uvicorn", "fcc_commerce.api_server:app", "--host", "0.0.0.0", "--port", "8000"]
