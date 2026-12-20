package com.innovations.api.dashboard;

import java.time.OffsetDateTime;
import java.time.ZoneOffset;
import java.time.format.DateTimeParseException;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Set;

/**
 * Pure helpers that derive ML input signals from Analytics rows. Kept free of
 * I/O so they can be unit-tested and stay consistent with the Python side.
 */
final class DashboardSignals {

    /** Minimum points before a traffic-stability estimate is meaningful. */
    static final int MIN_STABILITY_POINTS = 10;

    /** Request-rate jitter below this CV is normal; keep in sync with health/score.py. */
    static final double STABILITY_CV_FLOOR = 0.15;
    static final double STABILITY_CV_SPAN = 0.65;

    /** Must match PAYMENT_AUTH_KEYWORDS in ml-service/app/modules/alerts/train.py. */
    private static final Set<String> PAYMENT_AUTH_KEYWORDS = Set.of("payment", "pay", "auth", "billing");

    private DashboardSignals() {}

    /**
     * Traffic stability in [0, 1]: {@code 1 - clamp((CV - 0.15) / 0.65)} where CV is
     * the coefficient of variation of per-minute request counts (jitter below 15% is
     * normal and costs nothing). Returns
     * {@code null} when there is too little data — the ML health score then
     * excludes the signal rather than guessing.
     */
    static Double trafficStability(List<Map<String, Object>> history) {
        if (history == null) return null;
        double[] counts = history.stream()
                .map(r -> r.get("request_count"))
                .filter(Number.class::isInstance)
                .mapToDouble(v -> ((Number) v).doubleValue())
                .toArray();
        if (counts.length < MIN_STABILITY_POINTS) return null;
        double mean = 0;
        for (double c : counts) mean += c;
        mean /= counts.length;
        if (mean <= 0) return null;
        double var = 0;
        for (double c : counts) var += (c - mean) * (c - mean);
        double cv = Math.sqrt(var / counts.length) / mean;
        return 1.0 - Math.min(1.0, Math.max(0.0, cv - STABILITY_CV_FLOOR) / STABILITY_CV_SPAN);
    }

    static boolean isPaymentOrAuth(String serviceName) {
        if (serviceName == null) return false;
        String n = serviceName.toLowerCase(Locale.ROOT);
        return PAYMENT_AUTH_KEYWORDS.stream().anyMatch(n::contains);
    }

    /** UTC hour the alert opened; falls back to the current hour. */
    static int hourOf(Object openedAt) {
        if (openedAt instanceof OffsetDateTime odt) {
            return odt.withOffsetSameInstant(ZoneOffset.UTC).getHour();
        }
        if (openedAt instanceof String s) {
            try {
                return OffsetDateTime.parse(s).withOffsetSameInstant(ZoneOffset.UTC).getHour();
            } catch (DateTimeParseException ignored) {
                // fall through
            }
        }
        return OffsetDateTime.now(ZoneOffset.UTC).getHour();
    }

    static boolean isHighRisk(Map<String, Object> failurePrediction) {
        if (failurePrediction == null) return false;
        Object risk = failurePrediction.get("risk_level");
        return "high".equals(risk) || "critical".equals(risk);
    }
}
