# DEBIAN: base image tag, e.g. trixie-slim to fix the Debian release
ARG DEBIAN=stable-slim

FROM debian:${DEBIAN} AS build

RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc libc6-dev make \
    && rm -rf /var/lib/apt/lists/*

# gencat needs a UTF-8 locale for the translated catalogues
ENV LANG=C.UTF-8
WORKDIR /src
COPY . .

# LANGS: message catalogues to include, e.g. "fr de" or "all"
ARG LANGS=
# VERSION: version string; defaults to the contents of base_version
ARG VERSION=
ARG CFLAGS="-O2 -Wall"
RUN make CFLAGS="$CFLAGS" LANGS="$LANGS" VERSION="$VERSION" \
    && make install LANGS="$LANGS" DESTDIR=/staging PREFIX=/usr \
    && rm -rf /staging/usr/share/man

FROM debian:${DEBIAN}

ARG UID=1000
ARG GID=1000
RUN groupadd --gid "$GID" kplex \
    && useradd --uid "$UID" --gid kplex --groups dialout \
        --home-dir /nonexistent --no-create-home --shell /usr/sbin/nologin kplex

COPY --from=build /staging/ /

USER kplex
EXPOSE 10110/tcp 10110/udp
ENTRYPOINT ["kplex"]
