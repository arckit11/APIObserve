package com.innovations.api.dashboard;

import static org.assertj.core.api.Assertions.assertThat;

import java.util.HashMap;
import java.util.Map;
import java.util.UUID;
import org.junit.jupiter.api.Test;

class DashboardSnapshotTest {

    private static final UUID SID = UUID.fromString("11111111-1111-1111-1111-111111111111");

    private static Map<String, Object> row() {
        Map<String, Object> r = new HashMap<>();
        r.put("window_start", "2026-12-20T19:53:00Z");
        r.put("request_count", 201);
        r.put("response_time_mean", 57.05);
        r.put("response_time_p95", 116.0);
        r.put("response_time_p99", 150.0);
        r.put("error_rate", 0.01);
        return r;
    }

    @Test
    void passesResourceTelemetryToMl() {
        Map<String, Object> r = row();
        r.put("cpu_usage_pct", 42.5);
        r.put("memory_usage_pct", 61);
        Map<String, Object> snap = DashboardController.toSnapshot(r, SID);
        assertThat(snap).containsEntry("cpu_usage_pct", 42.5).containsEntry("memory_usage_pct", 61.0);
        assertThat(snap).containsEntry("service_id", SID.toString());
    }

    @Test
    void omitsMissingResourceTelemetry() {
        Map<String, Object> r = row();
        r.put("cpu_usage_pct", null);
        Map<String, Object> snap = DashboardController.toSnapshot(r, SID);
        assertThat(snap).doesNotContainKeys("cpu_usage_pct", "memory_usage_pct");
        assertThat(snap).containsEntry("request_count", 201);
    }
}
