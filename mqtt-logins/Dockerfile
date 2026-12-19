ARG BUILD_FROM=python:3.12-slim
FROM ${BUILD_FROM}

RUN pip install --no-cache-dir "cryptography==45.0.7" "paho-mqtt==2.1.0"

WORKDIR /app
COPY server.py page.html ./

CMD ["python", "-u", "server.py"]
