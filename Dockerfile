FROM python:3.12-slim
WORKDIR /srv
ENV PYTHONUNBUFFERED=1 HF_HOME=/opt/hf

# CPU-only PyTorch first, so sentence-transformers doesn't pull the huge CUDA build
RUN pip install --no-cache-dir torch --index-url https://download.pytorch.org/whl/cpu

COPY requirements.txt requirements-cache.txt ./
RUN pip install --no-cache-dir -r requirements.txt -r requirements-cache.txt

# Bake the embedding model into the image, then forbid runtime downloads
RUN python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('sentence-transformers/all-MiniLM-L6-v2')"
ENV HF_HUB_OFFLINE=1

COPY app ./app
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]