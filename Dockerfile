FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

WORKDIR /app

COPY streaming/requirements-streaming.txt /app/streaming/requirements-streaming.txt
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r /app/streaming/requirements-streaming.txt

# Copy core pipeline (read-only seam) and streaming adapter
COPY core /app/core
COPY streaming /app/streaming
COPY tests/test_streaming_adapter.py /app/tests/test_streaming_adapter.py
COPY conftest.py pytest.ini /app/

EXPOSE 8000

CMD ["uvicorn", "streaming.api:app", "--host", "0.0.0.0", "--port", "8000"]