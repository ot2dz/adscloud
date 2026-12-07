FROM python:3.12-slim
WORKDIR /app
COPY gateway.py .
ENV PYTHONUNBUFFERED=1
EXPOSE 8000 8888
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/health',timeout=4)"
CMD ["python", "gateway.py"]
