FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

RUN useradd --system --uid 10001 bridge
USER bridge

ENV HOST=0.0.0.0 PORT=4000
EXPOSE 4000
CMD ["python", "-m", "app.main"]
