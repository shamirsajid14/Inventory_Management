FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY admin_app.py main.py staff.py demo_data.py ./
COPY inventory_app/ inventory_app/
COPY static/ static/
COPY templates/ templates/

USER 65534:65534
EXPOSE 8000
CMD ["uvicorn", "admin_app:app", "--host", "0.0.0.0", "--port", "8000"]
