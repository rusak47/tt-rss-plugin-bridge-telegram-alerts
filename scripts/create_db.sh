
#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
umask 077

DB_PASS="$(openssl rand -hex 32)"
EVENT_TOKEN="$(openssl rand -hex 32)"

# Create the application role if it doesn't exist, then set its password.
docker exec -i ttrss-db psql -U ttrss -d ttrss -v ON_ERROR_STOP=1 \
  -c "DO \$\$ BEGIN
        IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'telegram_alerts') THEN
          CREATE ROLE telegram_alerts LOGIN;
        END IF;
      END \$\$;
      ALTER ROLE telegram_alerts WITH LOGIN PASSWORD '${DB_PASS}';"

# Create the separate database if it doesn't exist.
DB_EXISTS="$(docker exec -i ttrss-db psql -U ttrss -d ttrss -tAc \
  "SELECT 1 FROM pg_database WHERE datname = 'telegram_alerts_plugin'")"

if [[ "$DB_EXISTS" != "1" ]]; then
    docker exec -i ttrss-db createdb \
      -U ttrss -O telegram_alerts telegram_alerts_plugin
else
    docker exec -i ttrss-db psql -U ttrss -d ttrss -v ON_ERROR_STOP=1 \
      -c "ALTER DATABASE telegram_alerts_plugin OWNER TO telegram_alerts;"
fi

# Write application credentials.
cat > .env <<EOF
DATABASE_URL=postgresql://telegram_alerts:${DB_PASS}@ttrss-db:5432/telegram_alerts_plugin
EVENT_TOKEN=${EVENT_TOKEN}
EOF

chmod 600 .env

echo "Database and application credentials configured."
