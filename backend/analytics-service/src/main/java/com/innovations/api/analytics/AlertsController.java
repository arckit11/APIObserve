package com.innovations.api.analytics;

import com.fasterxml.jackson.annotation.JsonProperty;
import com.innovations.api.exceptions.BadRequestException;
import com.innovations.api.exceptions.NotFoundException;
import java.util.Map;
import java.util.Set;
import java.util.UUID;
import org.springframework.http.HttpStatus;
import org.springframework.web.bind.annotation.PatchMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestHeader;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.ResponseStatus;
import org.springframework.web.bind.annotation.RestController;

/**
 * Write side for alerts:
 * <ul>
 *   <li>{@code POST /analytics/alerts} — open a manual alert (e.g. a
 *       user-reported incident or a demo).</li>
 *   <li>{@code PATCH /analytics/alerts/{id}} — operator triage: set the
 *       priority the alert actually deserved and/or close it. Operator
 *       priorities are tagged {@code metadata.priority_source = operator}
 *       and become training labels for the ML alert prioritizer.</li>
 * </ul>
 * Authorisation is enforced at the gateway (ADMIN, or DEVELOPER for
 * {@code /analytics/alerts}); {@code X-User-Id} identifies the operator.
 */
@RestController
@RequestMapping("/analytics/alerts")
public class AlertsController {

    static final Set<String> TRIGGERS = Set.of("latency", "error_rate", "availability");
    static final Set<String> LEVELS = Set.of("low", "medium", "high", "critical");

    private final MetricsRepository repo;

    public AlertsController(MetricsRepository repo) {
        this.repo = repo;
    }

    public record CreateAlert(
            @JsonProperty("service_id") UUID serviceId,
            @JsonProperty("triggering_metric") String triggeringMetric,
            String severity,
            String message) {}

    public record UpdateAlert(String priority, Boolean closed) {}

    @PostMapping
    @ResponseStatus(HttpStatus.CREATED)
    public Map<String, Object> create(@RequestBody CreateAlert req,
                                      @RequestHeader(value = "X-User-Id", required = false) String userId) {
        if (req.serviceId() == null) throw new BadRequestException("service_id is required");
        requireOneOf("triggering_metric", req.triggeringMetric(), TRIGGERS);
        requireOneOf("severity", req.severity(), LEVELS);
        if (req.message() == null || req.message().isBlank()) {
            throw new BadRequestException("message is required");
        }
        if (!repo.serviceExists(req.serviceId())) {
            throw new NotFoundException("Service " + req.serviceId());
        }
        UUID id = repo.createManualAlert(req.serviceId(), req.triggeringMetric(),
                req.severity(), req.message().trim(), parseUser(userId));
        return Map.of("id", id);
    }

    @PatchMapping("/{id}")
    public Map<String, Object> update(@PathVariable UUID id, @RequestBody UpdateAlert req,
                                      @RequestHeader(value = "X-User-Id", required = false) String userId) {
        if (req.priority() == null && !Boolean.TRUE.equals(req.closed())) {
            throw new BadRequestException("provide priority and/or closed=true");
        }
        if (req.priority() != null) requireOneOf("priority", req.priority(), LEVELS);
        if (!repo.updateAlert(id, req.priority(), Boolean.TRUE.equals(req.closed()), parseUser(userId))) {
            throw new NotFoundException("Alert " + id);
        }
        return Map.of("id", id, "updated", true);
    }

    private static void requireOneOf(String field, String value, Set<String> allowed) {
        if (value == null || !allowed.contains(value)) {
            throw new BadRequestException(field + " must be one of " + allowed);
        }
    }

    private static UUID parseUser(String header) {
        try {
            return header == null ? null : UUID.fromString(header);
        } catch (IllegalArgumentException e) {
            return null;
        }
    }
}
