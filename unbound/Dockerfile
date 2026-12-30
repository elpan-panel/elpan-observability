FROM docker.io/library/alpine:3.24.3
RUN apk add --no-cache unbound
EXPOSE 53/udp 53/tcp
CMD ["unbound", "-d", "-c", "/etc/unbound/unbound.conf"]
