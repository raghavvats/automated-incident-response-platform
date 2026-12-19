FROM python:3.12-slim
RUN pip install --no-cache-dir httpx==0.28.1
COPY generator.py /app/generator.py
ENV PYTHONUNBUFFERED=1
CMD ["python", "/app/generator.py"]
