# ConnectIQ 3D -> Engineering Drawing, as a web server.
#   docker build -t step2drawing .
#   docker run -p 7860:7860 -v s2d-data:/data step2drawing      -> http://localhost:7860
# For a public site with HTTPS, use deploy/docker-compose.yml (see deploy/README.md).
FROM python:3.12-slim

# OpenCascade (CadQuery) needs these GL/X libraries even without a screen
COPY packages.txt /tmp/packages.txt
RUN apt-get update \
 && tr -d "\r" < /tmp/packages.txt | xargs apt-get install -y --no-install-recommends \
 && apt-get install -y --no-install-recommends libgomp1 \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt "gradio==6.32.0"

# NX .prt reader, fetched now (checked against its SHA-256) so the first .prt upload doesn't wait for it
COPY tools/install_cadmpeg.py tools/
RUN python tools/install_cadmpeg.py tools/cadmpeg

COPY . .
RUN useradd --create-home --uid 1000 s2d && mkdir -p /data/feedback && chown -R s2d /data /app
USER s2d

# corrections people send from the site are kept in the /data volume
ENV S2D_FEEDBACK_DIR=/data/feedback \
    GRADIO_SERVER_NAME=0.0.0.0 \
    GRADIO_SERVER_PORT=7860 \
    GRADIO_ANALYTICS_ENABLED=False \
    MPLCONFIGDIR=/tmp/matplotlib \
    PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 7860
CMD ["python", "app.py"]
