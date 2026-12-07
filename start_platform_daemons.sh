#!/usr/bin/env bash
set -e

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

# Environment variables for host runtime
export JWT_SECRET="replace_with_a_long_random_string_at_least_32_chars"
export POSTGRES_HOST=localhost POSTGRES_PORT=5435
export REDIS_HOST=localhost REDIS_PORT=6381
export KAFKA_BOOTSTRAP_SERVERS=localhost:29093
export AUTH_HOST=localhost REGISTRY_HOST=localhost
export ANALYTICS_HOST=localhost DASHBOARD_HOST=localhost ML_HOST=localhost
export PORT_ML=8006

echo "Killing existing instances on target ports..."
fuser -k 8080/tcp 8083/tcp 8084/tcp 8085/tcp 8006/tcp 5173/tcp 2>/dev/null || true
sleep 1

JAVA="java"

echo "Starting Backend Services..."
"$JAVA" -jar backend/metrics-collector/target/metrics-collector-0.1.0-SNAPSHOT.jar > /tmp/collector.log 2>&1 &
"$JAVA" -jar backend/gateway-service/target/gateway-service-0.1.0-SNAPSHOT.jar > /tmp/gateway.log 2>&1 &
"$JAVA" -jar backend/analytics-service/target/analytics-service-0.1.0-SNAPSHOT.jar > /tmp/analytics.log 2>&1 &
"$JAVA" -jar backend/dashboard-service/target/dashboard-service-0.1.0-SNAPSHOT.jar > /tmp/dashboard.log 2>&1 &

echo "Starting ML Service on port 8006..."
export ML_MODEL_DIR="$DIR/ml-service/app/models"
"$DIR/ml-service/.venv/bin/uvicorn" app.main:app --app-dir "$DIR/ml-service" --host 0.0.0.0 --port 8006 > /tmp/ml.log 2>&1 &

echo "Starting Frontend on port 5173..."
cd "$DIR/frontend"
python3 -m http.server 5173 > /tmp/frontend.log 2>&1 &

echo "All services launched. Monitoring logs..."
wait
