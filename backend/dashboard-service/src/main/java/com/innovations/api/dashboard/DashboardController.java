package com.innovations.api.dashboard;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

/**
 * Read-side aggregation for the dashboard UI. Every tile call fans out to
 * Analytics + ML; ML failures are caught by the circuit breaker inside
 * {@link MlClient} and cached fallbacks are returned instead of 5xxs.
 */
@RestController
@RequestMapping("/dashboard")
public class DashboardController {

    private final AnalyticsClient analytics;
    private final MlClient ml;

    public DashboardController(AnalyticsClient analytics, MlClient ml) {
        this.analytics = analytics;
        this.ml = ml;
    }

    /** Health tile — one card per service with metrics + composite health score. */
    @GetMapping("/health")
    public List<Map<String, Object>> health() {
        List<Map<String, Object>> latest = analytics.latest();
        List<Map<String, Object>> out = new ArrayList<>();
        for (Map<String, Object> m : latest) {
            UUID sid = UUID.fromString((String) m.get("service_id"));
            Map<String, Object> score = scoreHealth(sid, m);
            out.add(Map.of("service_id", sid, "metrics", m, "health", score));
        }
        return out;
    }

    /** Health score using the last hour of traffic for the stability signal. */
    private Map<String, Object> scoreHealth(UUID sid, Map<String, Object> latestRow) {
        Double stability;
        try {
            stability = DashboardSignals.trafficStability(analytics.history(sid, 1));
        } catch (Exception e) {
            stability = null; // signal unavailable — ML excludes it from the score
        }
        return ml.healthScore(sid, toSnapshot(latestRow, sid), stability);
    }

    /** Traffic tile — current vs forecast RPM at 15/60 min. */
    @GetMapping("/traffic")
    public List<Map<String, Object>> traffic(@RequestParam(defaultValue = "60") int horizonMinutes) {
        List<Map<String, Object>> latest = analytics.latest();
        List<Map<String, Object>> out = new ArrayList<>();
        for (Map<String, Object> m : latest) {
            UUID sid = UUID.fromString((String) m.get("service_id"));
            List<Map<String, Object>> hist = toSnapshotList(analytics.history(sid, 26), sid);
            Map<String, Object> forecast = hist.size() >= 24
                    ? ml.traffic(sid, horizonMinutes, hist)
                    : Map.of("stale", true, "reason", "insufficient-history");
            out.add(Map.of("service_id", sid, "latest", m, "forecast", forecast));
        }
        return out;
    }

    /** Latency tile — mean / P95 / P99 aggregate per service. */
    @GetMapping("/latency")
    public List<Map<String, Object>> latency() {
        return analytics.latest().stream()
                .map(m -> Map.<String, Object>of(
                        "service_id", m.get("service_id"),
                        "mean", m.get("response_time_mean"),
                        "p95", m.get("response_time_p95"),
                        "p99", m.get("response_time_p99")))
                .toList();
    }

    /** Predictions tile — anomaly + failure + traffic in one page. */
    @GetMapping("/predictions")
    public List<Map<String, Object>> predictions() {
        List<Map<String, Object>> latest = analytics.latest();
        List<Map<String, Object>> out = new ArrayList<>();
        for (Map<String, Object> m : latest) {
            UUID sid = UUID.fromString((String) m.get("service_id"));
            Map<String, Object> snapshot = toSnapshot(m, sid);
            Map<String, Object> anomaly = ml.anomaly(sid, snapshot);
            List<Map<String, Object>> hist = toSnapshotList(analytics.history(sid, 26), sid);
            Map<String, Object> failure = hist.size() >= 30
                    ? ml.failure(sid, hist)
                    : Map.of("stale", true, "reason", "insufficient-history");
            out.add(Map.of("service_id", sid, "anomaly", anomaly, "failure", failure));
        }
        return out;
    }

    /** Open alerts from Analytics, enriched with ML-assigned priority. */
    @GetMapping("/alerts")
    public List<Map<String, Object>> alerts() {
        List<Map<String, Object>> open = analytics.alerts();
        if (open == null || open.isEmpty()) return List.of();

        Map<UUID, Map<String, Object>> latestBySid = new java.util.HashMap<>();
        for (Map<String, Object> m : analytics.latest()) {
            latestBySid.put(UUID.fromString(String.valueOf(m.get("service_id"))), m);
        }
        Map<UUID, Double> healthBySid = new java.util.HashMap<>();

        List<Map<String, Object>> out = new ArrayList<>();
        for (Map<String, Object> a : open) {
            UUID sid = UUID.fromString(String.valueOf(a.get("service_id")));
            Map<String, Object> ctx = new java.util.LinkedHashMap<>();
            ctx.put("service_id", sid.toString());
            ctx.put("triggering_metric", String.valueOf(a.get("triggering_metric")));
            ctx.put("hour_of_day", DashboardSignals.hourOf(a.get("opened_at")));
            ctx.put("alert_frequency_24h", a.get("alert_frequency_24h") instanceof Number n ? n.intValue() : 0);
            Double health = healthBySid.computeIfAbsent(sid, id -> currentHealthScore(id, latestBySid.get(id)));
            if (health != null) ctx.put("current_health_score", health);
            ctx.put("failure_prediction_active",
                    DashboardSignals.isHighRisk(ml.lastPrediction("failure", sid)));
            ctx.put("service_is_payment_or_auth",
                    DashboardSignals.isPaymentOrAuth((String) a.get("service_name")));

            Map<String, Object> priority = ml.prioritize(String.valueOf(a.get("id")), ctx);
            java.util.LinkedHashMap<String, Object> row = new java.util.LinkedHashMap<>(a);
            row.put("ml_priority", priority);
            out.add(row);
        }
        return out;
    }

    /** Current health score, or {@code null} if unknown (no metrics / ML stale without cache). */
    private Double currentHealthScore(UUID sid, Map<String, Object> latestRow) {
        if (latestRow == null) return null;
        Object score = scoreHealth(sid, latestRow).get("score");
        return score instanceof Number n ? n.doubleValue() : null;
    }

    // ─── Adapters: metric-row → ML MetricSnapshot ──────────────────────
    static Map<String, Object> toSnapshot(Map<String, Object> row, UUID sid) {
        Map<String, Object> snap = new HashMap<>(Map.of(
                "service_id", sid.toString(),
                "timestamp", row.get("window_start"),
                "request_count", row.getOrDefault("request_count", 0),
                "response_time_mean", row.getOrDefault("response_time_mean", 0),
                "response_time_p95", row.getOrDefault("response_time_p95", 0),
                "response_time_p99", row.getOrDefault("response_time_p99", 0),
                "error_rate", row.getOrDefault("error_rate", 0.0)
        ));
        // Resource telemetry is optional: absent → ML imputes it (anomaly/failure)
        // or drops the resource component from the health score.
        for (String k : new String[] {"cpu_usage_pct", "memory_usage_pct"}) {
            if (row.get(k) instanceof Number n) {
                snap.put(k, n.doubleValue());
            }
        }
        return snap;
    }

    private static List<Map<String, Object>> toSnapshotList(List<Map<String, Object>> rows, UUID sid) {
        return rows.stream().map(r -> toSnapshot(r, sid)).toList();
    }
}
