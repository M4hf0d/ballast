# Ballast lab node image: one image for witness (monitor), data nodes, probe and sink.
# Lab and CI only; production installs natively from PGDG via Ansible (spec section 4).
FROM ubuntu:24.04

ARG PG_MAJOR=18
ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    PG_MAJOR=${PG_MAJOR} \
    PATH=/usr/lib/postgresql/${PG_MAJOR}/bin:/opt/ballast/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates curl gnupg iproute2 iptables iputils-ping procps less \
      python3 python3-psycopg \
 && install -d /usr/share/postgresql-common/pgdg \
 && curl -fsSL -o /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc \
      https://www.postgresql.org/media/keys/ACCC4CF8.asc \
 && echo "deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc] https://apt.postgresql.org/pub/repos/apt noble-pgdg main" \
      > /etc/apt/sources.list.d/pgdg.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends postgresql-common \
 && sed -ri 's/^#?\s*create_main_cluster.*/create_main_cluster = false/' /etc/postgresql-common/createcluster.conf \
 && apt-get install -y --no-install-recommends \
      postgresql-${PG_MAJOR} postgresql-${PG_MAJOR}-auto-failover pgbackrest \
 && rm -rf /var/lib/apt/lists/*

# Directories owned by postgres so empty named volumes inherit the ownership.
RUN install -d -o postgres -g postgres -m 0750 /var/lib/ballast /var/lib/pgbackrest \
      /var/spool/pgbackrest /var/log/pgbackrest /etc/pgbackrest /etc/ballast /var/lib/ballast-probe \
 && install -d -o postgres -g postgres -m 2775 /var/run/postgresql

COPY bin/ /opt/ballast/bin/
COPY conf/ /opt/ballast/conf/
# Tolerate CRLF checkouts on Windows hosts.
RUN sed -i 's/\r$//' /opt/ballast/bin/* /opt/ballast/conf/* && chmod 0755 /opt/ballast/bin/*

ENV HOME=/var/lib/postgresql \
    PGDATA=/var/lib/ballast/pgdata \
    XDG_CONFIG_HOME=/var/lib/ballast/xdg/config \
    XDG_DATA_HOME=/var/lib/ballast/xdg/share
USER postgres
WORKDIR /var/lib/postgresql
ENTRYPOINT ["/opt/ballast/bin/ballast-node"]
