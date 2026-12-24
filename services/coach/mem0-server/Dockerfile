FROM python:3.12-slim

WORKDIR /app

# Generated from requirements.in, transitive packages included; never edit it by hand.
COPY requirements.txt .
RUN pip install --no-cache-dir --no-deps -r requirements.txt \
    && pip check

COPY app.py .

EXPOSE 8000
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
