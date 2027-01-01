FROM debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e
RUN apt-get -o Acquire::Retries=3 update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    ca-certificates python3 python3-venv python3-pip python3-lxml python3-defusedxml python3-openpyxl python3-pandas \
    python3-reportlab python3-pil python3-matplotlib nodejs npm libreoffice-writer libreoffice-calc \
    pandoc poppler-utils qpdf tesseract-ocr tesseract-ocr-chi-sim fonts-noto-cjk fonts-liberation2 zip unzip \
    && rm -rf /var/lib/apt/lists/*
RUN python3 -m venv --system-site-packages /opt/venv && /opt/venv/bin/pip install --no-cache-dir \
    pypdf==5.9.0 pdfplumber==0.11.7 pdf2image==1.17.0 pytesseract==0.3.13 \
    && npm install --prefix /opt/office --ignore-scripts --no-audit --no-fund docx@9.5.1
ENV PATH="/opt/venv/bin:${PATH}" NODE_PATH=/opt/office/node_modules HOME=/tmp LANG=C.UTF-8 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
RUN python -c 'import openpyxl,pandas,reportlab,pypdf,pdfplumber,pytesseract,pdf2image,lxml' && node -e "require('docx')" && soffice --version
RUN pip install --no-cache-dir python-docx==1.2.0 && python -c 'import docx' \
    && apt-get update && apt-get install -y --no-install-recommends fonts-wqy-zenhei \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir python-pptx==1.0.2 \
    && python -c 'from pptx import Presentation; from io import BytesIO; p=Presentation(); p.slides.add_slide(p.slide_layouts[0]); b=BytesIO(); p.save(b); assert len(Presentation(b).slides)==1'
RUN apt-get -o Acquire::Retries=2 update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends libreoffice-impress \
    && rm -rf /var/lib/apt/lists/* \
    && python -c 'from pptx import Presentation; p=Presentation(); p.slides.add_slide(p.slide_layouts[0]); p.save("/tmp/check.pptx")' \
    && soffice -env:UserInstallation=file:///tmp/check-profile --headless --convert-to pdf --outdir /tmp /tmp/check.pptx \
    && test -s /tmp/check.pdf && rm -rf /tmp/check-profile /tmp/check.pptx /tmp/check.pdf
