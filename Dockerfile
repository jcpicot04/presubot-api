FROM python:3.11-slim

WORKDIR /code

COPY requirements-cloud.txt .
RUN pip install --no-cache-dir -r requirements-cloud.txt

COPY app ./app
COPY assets ./assets
COPY datos ./datos
COPY design ./design
COPY idiomas ./idiomas
COPY sectores ./sectores
COPY static ./static

RUN mkdir -p /code/data/files

ENV PYTHONIOENCODING=utf-8
ENV LLM_ENABLED=off
ENV LLM_MODE=off
ENV STT_BACKEND=cloudflare
ENV CALLEJERO=on

EXPOSE 7860

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "7860"]
