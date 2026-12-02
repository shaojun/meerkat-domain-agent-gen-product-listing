FROM python:3.12-slim-bookworm
RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources \
    && apt-get -o Acquire::Retries=3 update \
    && apt-get -o Acquire::Retries=3 install -y --no-install-recommends \
    bash coreutils fonts-noto-cjk libgl1 libglib2.0-0 libreoffice-writer libreoffice-calc \
    pandoc tesseract-ocr tesseract-ocr-chi-sim tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*
RUN apt-get -o Acquire::Retries=3 update \
    && apt-get -o Acquire::Retries=3 install -y --no-install-recommends poppler-utils \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir 'openpyxl>=3.1,<4' 'pillow>=11,<14' \
    && useradd --create-home --uid 1000 agent
ENV PYTHONUNBUFFERED=1 OMP_THREAD_LIMIT=2 HOME=/home/agent
COPY parse_document.py /opt/product-agent/parse_document.py
WORKDIR /workspace
