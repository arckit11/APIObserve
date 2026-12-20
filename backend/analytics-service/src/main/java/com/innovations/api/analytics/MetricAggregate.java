package com.innovations.api.analytics;

import com.fasterxml.jackson.annotation.JsonProperty;
import java.math.BigDecimal;
import java.time.OffsetDateTime;
import java.util.UUID;

/** Wire shape for /analytics/metrics/* responses. Matches OpenAPI. */
public record MetricAggregate(
        @JsonProperty("service_id") UUID serviceId,
        @JsonProperty("window_start") OffsetDateTime windowStart,
        @JsonProperty("window_end") OffsetDateTime windowEnd,
        @JsonProperty("window_size") String windowSize,
        @JsonProperty("request_count") int requestCount,
        BigDecimal rpm,
        @JsonProperty("response_time_mean") BigDecimal responseTimeMean,
        @JsonProperty("response_time_p95") BigDecimal responseTimeP95,
        @JsonProperty("response_time_p99") BigDecimal responseTimeP99,
        @JsonProperty("error_rate") BigDecimal errorRate,
        @JsonProperty("success_rate") BigDecimal successRate,
        // Host resource telemetry; null when no agent reports for the service.
        @JsonProperty("cpu_usage_pct") BigDecimal cpuUsagePct,
        @JsonProperty("memory_usage_pct") BigDecimal memoryUsagePct
) {
    /** Request metrics only (aggregated from api_logs; no resource telemetry). */
    public MetricAggregate(UUID serviceId, OffsetDateTime windowStart, OffsetDateTime windowEnd,
                           String windowSize, int requestCount, BigDecimal rpm,
                           BigDecimal responseTimeMean, BigDecimal responseTimeP95,
                           BigDecimal responseTimeP99, BigDecimal errorRate, BigDecimal successRate) {
        this(serviceId, windowStart, windowEnd, windowSize, requestCount, rpm, responseTimeMean,
                responseTimeP95, responseTimeP99, errorRate, successRate, null, null);
    }
}
