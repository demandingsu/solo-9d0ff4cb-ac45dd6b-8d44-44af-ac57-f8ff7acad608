FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY printshop ./printshop
COPY wsgi.py .

RUN mkdir -p /data
VOLUME ["/data"]
ENV DATABASE=/data/printshop.db

EXPOSE 5000

# 建表在应用工厂启动时自动完成（printshop/db.py: init_app）
CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--workers", "2", \
     "--timeout", "60", "wsgi:app"]
