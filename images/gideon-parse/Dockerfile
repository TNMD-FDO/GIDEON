# GIDEON's parse image carries the pinned Python interpreter, service user,
# Docling's resolved package set including PyTorch's CPU wheels, and the
# OCR engine's model files, fetched and verified against model-files.txt.
# The only build is `python3 -m tools.imagebuild gideon-parse` on the box.
# The service bind-mounts the GIDEON package from the applying checkout.
ARG BASE
FROM ${BASE}
ARG DOCLING_VERSION
COPY requirements.txt requirements-torch.txt /opt/gideon-parse/requirements/
# The service user reads the kept files, whatever modes the checkout gave them.
# COPY --chmod would give the directories it creates the files' mode as well.
RUN set -eux; \
    chmod 0755 /opt/gideon-parse /opt/gideon-parse/requirements; \
    chmod 0644 /opt/gideon-parse/requirements/*.txt; \
    pip --isolated install --no-deps --no-cache-dir \
        --requirement /opt/gideon-parse/requirements/requirements.txt; \
    pip --isolated install --no-deps --no-cache-dir \
        --requirement /opt/gideon-parse/requirements/requirements-torch.txt; \
    pip check; \
    installed="$(python -c 'from importlib.metadata import version; print(version("docling"))')"; \
    if [ "$installed" != "$DOCLING_VERSION" ]; then \
        echo "installed docling $installed differs from DOCLING_VERSION $DOCLING_VERSION" >&2; \
        exit 1; \
    fi
COPY model-files.txt fetch-models.py /opt/gideon-parse/
RUN set -eu; \
    chmod 0644 /opt/gideon-parse/model-files.txt /opt/gideon-parse/fetch-models.py; \
    python /opt/gideon-parse/fetch-models.py /opt/gideon-parse/model-files.txt \
        /opt/gideon-parse/models/RapidAI--RapidOCR; \
    chmod 0755 /opt/gideon-parse/models
RUN groupadd --gid 10001 gideon && \
    useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin gideon
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
USER gideon
