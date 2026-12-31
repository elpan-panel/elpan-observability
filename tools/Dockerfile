# The stack's own tooling: the registry renderer and enrolment (obsctl's
# helper), the DNSBL exporter and satellite-api. Python, a few libraries.
FROM docker.io/library/python:3.14.11-alpine3.24
# the packages' fixes since the base image was built
RUN apk upgrade --no-cache
RUN pip install --no-cache-dir PyYAML==6.0.3 bcrypt==5.0.0 dnspython==2.9.2 maxminddb==3.2.0 segno==1.6.6 tzdata==2026.5
COPY obstools /opt/obstools/obstools
ENV PYTHONPATH=/opt/obstools PYTHONUNBUFFERED=1
RUN printf '#!/bin/sh\nexec python3 -m obstools.cli "$@"\n' > /usr/local/bin/obstool \
 && printf '#!/bin/sh\nexec python3 -m obstools.dnsbl "$@"\n' > /usr/local/bin/dnsbl-exporter \
 && printf '#!/bin/sh\nexec python3 -m obstools.satellite "$@"\n' > /usr/local/bin/satellite-api \
 && chmod 0755 /usr/local/bin/obstool /usr/local/bin/dnsbl-exporter /usr/local/bin/satellite-api
ENTRYPOINT []
CMD ["obstool", "--help"]
