package com.innovations.api.dashboard;

import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.Test;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertTrue;

class DashboardSignalsTest {

    private static List<Map<String, Object>> rows(int... counts) {
        List<Map<String, Object>> out = new ArrayList<>();
        for (int c : counts) out.add(Map.of("request_count", c));
        return out;
    }

    @Test
    void constantTrafficIsFullyStable() {
        assertEquals(1.0, DashboardSignals.trafficStability(rows(100, 100, 100, 100, 100, 100, 100, 100, 100, 100)), 1e-9);
    }

    @Test
    void volatileTrafficIsLessStable() {
        Double s = DashboardSignals.trafficStability(rows(10, 200, 10, 200, 10, 200, 10, 200, 10, 200));
        assertTrue(s >= 0.0 && s < 0.2, "expected low stability, got " + s);
    }

    @Test
    void tooLittleHistoryYieldsNullNotAGuess() {
        assertNull(DashboardSignals.trafficStability(rows(100, 100, 100)));
        assertNull(DashboardSignals.trafficStability(null));
        assertNull(DashboardSignals.trafficStability(rows(0, 0, 0, 0, 0, 0, 0, 0, 0, 0)));
    }

    @Test
    void paymentAndAuthServicesAreDetectedByName() {
        assertTrue(DashboardSignals.isPaymentOrAuth("payments-api"));
        assertTrue(DashboardSignals.isPaymentOrAuth("Auth-Service"));
        assertFalse(DashboardSignals.isPaymentOrAuth("inventory-api"));
        assertFalse(DashboardSignals.isPaymentOrAuth(null));
    }

    @Test
    void hourIsTakenFromAlertOpenTimeInUtc() {
        assertEquals(13, DashboardSignals.hourOf("2026-06-01T15:30:00+02:00"));
    }

    @Test
    void onlyHighOrCriticalFailureRiskCountsAsActive() {
        assertTrue(DashboardSignals.isHighRisk(Map.of("risk_level", "critical")));
        assertTrue(DashboardSignals.isHighRisk(Map.of("risk_level", "high")));
        assertFalse(DashboardSignals.isHighRisk(Map.of("risk_level", "medium")));
        assertFalse(DashboardSignals.isHighRisk(null));
    }
}
