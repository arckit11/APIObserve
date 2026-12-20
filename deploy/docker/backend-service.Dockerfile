# syntax=docker/dockerfile:1
# Generic Spring Boot service image. Build args:
#   SERVICE_MODULE  Maven module directory under backend/ (e.g. gateway-service)
#   JAR_NAME        Final jar name (defaults to $SERVICE_MODULE-*.jar)
#
# Build from repo root:
#   docker build -f deploy/docker/backend-service.Dockerfile \
#                --build-arg SERVICE_MODULE=gateway-service \
#                -t iapi/gateway-service:dev .

# ─── Build stage ─────────────────────────────────────────────
FROM maven:3.9-eclipse-temurin-21 AS builder
ARG SERVICE_MODULE
WORKDIR /workspace
COPY backend backend
# Shared BuildKit cache for ~/.m2: dependencies download once across all
# seven service images instead of once per image.
RUN --mount=type=cache,target=/root/.m2 \
    mvn -B -q -f backend/pom.xml -pl ${SERVICE_MODULE} -am package -DskipTests

# ─── Runtime stage ───────────────────────────────────────────
FROM eclipse-temurin:21-jre-alpine
ARG SERVICE_MODULE
WORKDIR /app
RUN apk add --no-cache curl
COPY --from=builder /workspace/backend/${SERVICE_MODULE}/target/*.jar app.jar
EXPOSE 8080
# Container-aware heap: cap at 50% of the container memory limit.
ENTRYPOINT ["java", "-XX:MaxRAMPercentage=50", "-jar", "/app/app.jar"]
