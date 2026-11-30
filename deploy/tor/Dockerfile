# syntax=docker/dockerfile:1
#
# The Tor service for the dark web Shuttle (Compose profile `darkweb`): the
# Tor client from Alpine's package, with the torrc next to this file.
#
# It is a client only (no relay, no onion service of its own) and its SOCKS
# port accepts connections to .onion addresses only. Compose puts it on a
# network shared with the worker alone and publishes no port.

ARG ALPINE_IMAGE=alpine:3.22
FROM ${ALPINE_IMAGE}

RUN apk add --no-cache tor \
    && mkdir -p /var/lib/tor \
    && chown tor /var/lib/tor \
    && chmod 700 /var/lib/tor

COPY torrc /etc/tor/torrc

USER tor
EXPOSE 9050

# Healthy once the SOCKS port accepts connections (Tor may still be building
# its first circuits: the Shuttle waits for those per request).
HEALTHCHECK --interval=10s --timeout=5s --start-period=20s --retries=6 \
    CMD ["nc", "-z", "127.0.0.1", "9050"]

CMD ["tor", "-f", "/etc/tor/torrc"]
