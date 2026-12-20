# GIDEON's parse image carries the pinned Python interpreter and service user.
# The only build is `python3 -m tools.imagebuild gideon-parse` on the box.
# The service bind-mounts the GIDEON package from the applying checkout.
ARG BASE
FROM ${BASE}
RUN groupadd --gid 10001 gideon && \
    useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin gideon
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
USER gideon
