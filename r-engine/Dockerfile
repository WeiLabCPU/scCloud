# scCloud v2 — R 计算引擎 Dockerfile（云端可构建的增量分层版）
#
# 基于已发布且按不可变 digest 锁定的底座镜像（含 R 4.3.2、622 个预编译生信包、
# SCENIC/RcisTarget 及 /app/data/ref 单细胞注释参考库），无需宿主机 r-library/ 目录。
#
# - 修改 R 代码（plumber.R / worker.R / run_job.R / R/）或 data/：直接重建，秒级出包。
# - 新增生信 R 包：在 r-engine/extra_packages.R 中声明，CI 与本机均自动增量安装并校验。
# - 重建整个 R 底座环境（如升级 R 主版本）：使用 r-engine/Dockerfile.base。

ARG R_BASE_IMAGE=ghcr.io/weilabcpu/sccloud-r-engine@sha256:73c521aa156207acd920c7290976ed7ce5579fd78672bf66e373df5db14bcfea
FROM ${R_BASE_IMAGE}

LABEL maintainer="scCloud Team"
LABEL description="scCloud v2 R Compute Engine — Seurat + Plumber API"
LABEL org.opencontainers.image.source="https://github.com/WeiLabCPU/scCloud"
LABEL org.opencontainers.image.description="scCloud R compute engine (Seurat + Plumber + worker)"

USER root
WORKDIR /app

# ===== 系统运行库：inferCNV / rjags 依赖 JAGS =====
RUN apt-get update \
    && apt-get install -y --no-install-recommends jags libhdf5-dev patch python3-pip python3-dev \
    && rm -rf /var/lib/apt/lists/* \
    && ln -sfn /usr/lib/x86_64-linux-gnu/JAGS /usr/local/JAGS \
    && ln -sfn /usr/lib/x86_64-linux-gnu/JAGS /usr/local/lib/JAGS \
    && ldconfig

# H5AD 和 Loom 使用独立的 Python 进程，不依赖 R 进程中的 libpython。
COPY requirements-upload.txt /app/
RUN python3 -m pip install --no-cache-dir --target=/opt/upload-python -r /app/requirements-upload.txt \
    && PYTHONPATH=/opt/upload-python python3 -c "import anndata, loompy"

# ===== 增量 R 包（需要新增系统 apt 依赖时可在此层之前追加 apt-get install）=====
ARG CRAN_MIRROR=https://cloud.r-project.org
ENV LIBARROW_BINARY=true
COPY extra_packages.R /app/extra_packages.R
RUN umask 022 \
    && CRAN_MIRROR="${CRAN_MIRROR}" Rscript /app/extra_packages.R \
    && chown rengine:rengine /app/extra_packages.R

# ===== 编译子进程 reap 助手（解决 system(wait=FALSE) 留下僵尸导致任务卡死）=====
COPY reap.c /app/reap.c
RUN R CMD SHLIB -o /app/reap.so /app/reap.c \
    && chown rengine:rengine /app/reap.c /app/reap.o /app/reap.so

# ===== 数据资源（放在高频变动的 R 代码层之前，确保改 R 脚本时复用此层缓存；保留底座 /app/data/ref）=====
COPY --chown=rengine:rengine data/ /app/data/

# ===== 应用代码（清理旧 /app/R 避免删除文件残留）=====
RUN rm -rf /app/R && mkdir -p /app/R && chown rengine:rengine /app/R
COPY --chown=rengine:rengine plumber.R worker.R run_job.R /app/
COPY --chown=rengine:rengine R/ /app/R/

USER rengine

EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD curl -f http://localhost:8787/health || exit 1

CMD ["R", "-e", "plumber::plumb('plumber.R')$run(host='0.0.0.0', port=8787)"]
