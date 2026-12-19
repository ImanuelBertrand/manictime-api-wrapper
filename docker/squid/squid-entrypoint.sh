#!/bin/sh
set -e

# Re-render the squid config from the template if the conf file is writable
# (it won't be in dev, where squid-dev.conf is mounted read-only).
if [ -w /etc/squid/squid.conf ]; then
    MT_HOSTNAME="${MT_HOSTNAME:-example.invalid}"
    MT_PORT="${MT_PORT:-80}"
    envsubst '${MT_HOSTNAME} ${MT_PORT}' < /etc/squid/squid.conf.template > /etc/squid/squid.conf
fi

# A restarted container keeps its filesystem, including the PID file of the
# previous run. Squid runs as PID 1 again, finds "PID 1" in that file and
# refuses to start ("Squid is already running"), so remove it first. Nothing
# else can be running in this container at this point.
rm -f /run/squid.pid /var/run/squid.pid

exec squid -NYC
