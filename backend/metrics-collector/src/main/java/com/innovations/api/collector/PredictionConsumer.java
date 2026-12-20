package com.innovations.api.collector;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.innovations.api.events.Topics;
import io.micrometer.core.instrument.Counter;
import io.micrometer.core.instrument.MeterRegistry;
import io.micrometer.core.instrument.simple.SimpleMeterRegistry;
import java.time.OffsetDateTime;
import java.util.Set;
import java.util.UUID;
import org.apache.kafka.clients.consumer.ConsumerRecord;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.ObjectProvider;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.dao.DataIntegrityViolationException;
import org.springframework.dao.TransientDataAccessException;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.kafka.annotation.KafkaListener;
import org.springframework.kafka.support.Acknowledgment;
import org.springframework.stereotype.Component;
import org.springframework.transaction.CannotCreateTransactionException;

/**
 * Persists ML prediction events from the {@code predictions} topic into the
 * {@code predictions} table, so predictions can later be compared with
 * what actually happened (model evaluation, drift monitoring).
 *
 * <p>Idempotent on the envelope {@code event_id}. Predictions are derived
 * data, so malformed events or events for unknown services are logged and
 * skipped rather than dead-lettered; transient DB errors are retried.
 */
@Component
public class PredictionConsumer {

    private static final Logger log = LoggerFactory.getLogger(PredictionConsumer.class);
    private static final Set<String> MODULES = Set.of("traffic", "failure", "anomaly", "health", "alerts");

    private final JdbcTemplate jdbc;
    private final ObjectMapper mapper;
    private final Counter persisted;
    private final Counter skipped;

    @Autowired
    public PredictionConsumer(JdbcTemplate jdbc, ObjectMapper mapper,
                              ObjectProvider<MeterRegistry> meterRegistryProvider) {
        this.jdbc = jdbc;
        this.mapper = mapper;
        MeterRegistry registry = meterRegistryProvider.getIfAvailable(SimpleMeterRegistry::new);
        this.persisted = registry.counter("collector.predictions.persisted");
        this.skipped = registry.counter("collector.predictions.skipped");
    }

    @KafkaListener(topics = "${kafka.topics.predictions:" + Topics.PREDICTIONS + "}",
            groupId = "${kafka.consumer.predictions-group:prediction-persister}",
            containerFactory = "kafkaListenerContainerFactory")
    public void consume(ConsumerRecord<String, byte[]> record, Acknowledgment ack) {
        try {
            JsonNode env = mapper.readTree(record.value());
            JsonNode p = env.path("payload");
            String module = p.path("module").asText(null);
            if (module == null || !MODULES.contains(module)) {
                throw new IllegalArgumentException("unknown module " + module);
            }
            UUID eventId = UUID.fromString(env.path("event_id").asText());
            UUID serviceId = UUID.fromString(p.path("service_id").asText());
            JsonNode value = p.path("value");
            OffsetDateTime generatedAt = p.hasNonNull("generated_at")
                    ? OffsetDateTime.parse(p.get("generated_at").asText())
                    : OffsetDateTime.now();
            Integer horizon = value.hasNonNull("horizon_minutes") ? value.get("horizon_minutes").asInt() : null;
            Double confidence = p.hasNonNull("confidence") ? p.get("confidence").asDouble() : null;
            if (confidence != null && (confidence < 0 || confidence > 1)) confidence = null;

            int rows = jdbc.update("""
                    INSERT INTO predictions
                        (event_id, service_id, module, model_version, generated_at,
                         horizon_minutes, value, confidence)
                    VALUES (?, ?, ?, ?, ?, ?, ?::jsonb, ?)
                    ON CONFLICT (event_id) WHERE event_id IS NOT NULL DO NOTHING
                    """,
                    eventId, serviceId, module,
                    p.path("model_version").asText("unknown"),
                    generatedAt, horizon, mapper.writeValueAsString(value), confidence);
            if (rows > 0) persisted.increment();
            ack.acknowledge();
        } catch (TransientDataAccessException | CannotCreateTransactionException e) {
            throw e; // no ack — container retries
        } catch (DataIntegrityViolationException e) {
            // Typically an unknown service_id (FK) — prediction for an unregistered service.
            skipped.increment();
            log.debug("Skipping prediction at offset {}: {}", record.offset(), e.getMessage());
            ack.acknowledge();
        } catch (Exception e) {
            skipped.increment();
            log.warn("Skipping malformed prediction event at partition={} offset={}: {}",
                    record.partition(), record.offset(), e.getMessage());
            ack.acknowledge();
        }
    }
}
