FROM docker.io/library/alpine:3.24.4
# upgrade: the packages' fixes since the base image was built
RUN apk upgrade --no-cache && apk add --no-cache unbound
EXPOSE 53/udp 53/tcp
CMD ["unbound", "-d", "-c", "/etc/unbound/unbound.conf"]
