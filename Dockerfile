FROM python:3.12-slim
WORKDIR /opt/doubao

# imageio-ffmpeg 带静态 ffmpeg（含 libx264），供 480p 降档转码使用；
# 约 25MB，比 apt 的 ffmpeg 依赖链省一个数量级。
RUN pip install --no-cache-dir imageio-ffmpeg

# Copy code only: account runtime and .env never enter an image layer.
COPY src/ ./src/
COPY scripts/ ./scripts/
COPY skills/ ./skills/
COPY work/doubao_bdms_primitives.py work/bdms-helper-parity-20260927.jsonl ./work/
COPY doubao_media_client.py ./
RUN chmod -R a+rX /opt/doubao && chmod +x scripts/*.sh && mkdir -p /data/runtime /data/home

ENV PYTHONDONTWRITEBYTECODE=1
ENTRYPOINT ["/opt/doubao/scripts/start.sh"]
