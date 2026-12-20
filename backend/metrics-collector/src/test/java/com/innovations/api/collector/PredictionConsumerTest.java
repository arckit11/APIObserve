package com.innovations.api.collector;

import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.fasterxml.jackson.databind.ObjectMapper;
import io.micrometer.core.instrument.MeterRegistry;
import java.nio.charset.StandardCharsets;
import java.util.UUID;
import org.apache.kafka.clients.consumer.ConsumerRecord;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.mockito.Mock;
import org.mockito.junit.jupiter.MockitoExtension;
import org.springframework.beans.factory.support.StaticListableBeanFactory;
import org.springframework.dao.DataIntegrityViolationException;
import org.springframework.dao.QueryTimeoutException;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.kafka.support.Acknowledgment;

@ExtendWith(MockitoExtension.class)
class PredictionConsumerTest {

    @Mock JdbcTemplate jdbc;
    @Mock Acknowledgment ack;
    private PredictionConsumer consumer;

    @BeforeEach
    void setUp() {
        consumer = new PredictionConsumer(jdbc, new ObjectMapper(),
                new StaticListableBeanFactory().getBeanProvider(MeterRegistry.class));
    }

    private static ConsumerRecord<String, byte[]> record(String json) {
        return new ConsumerRecord<>("predictions", 0, 0L, "k", json.getBytes(StandardCharsets.UTF_8));
    }

    private static String event(String module) {
        return """
            {"event_id":"%s","event_type":"prediction","payload":{
              "service_id":"%s","module":"%s","model_version":"v1",
              "generated_at":"2026-06-01T12:00:00+00:00",
              "value":{"horizon_minutes":30,"failure_probability":0.4},"confidence":0.9}}
            """.formatted(UUID.randomUUID(), UUID.randomUUID(), module);
    }

    @Test
    void persistsValidPredictionAndAcks() {
        when(jdbc.update(anyString(), any(Object[].class))).thenReturn(1);
        consumer.consume(record(event("failure")), ack);
        verify(jdbc).update(anyString(), any(Object[].class));
        verify(ack).acknowledge();
    }

    @Test
    void malformedOrUnknownModuleIsSkippedButAcked() {
        consumer.consume(record("{not json"), ack);
        consumer.consume(record(event("weather")), ack);
        verify(jdbc, never()).update(anyString(), any(Object[].class));
        verify(ack, org.mockito.Mockito.times(2)).acknowledge();
    }

    @Test
    void unknownServiceIsSkippedButAcked() {
        when(jdbc.update(anyString(), any(Object[].class)))
                .thenThrow(new DataIntegrityViolationException("fk"));
        consumer.consume(record(event("traffic")), ack);
        verify(ack).acknowledge();
    }

    @Test
    void transientDbErrorIsRetriedNotAcked() {
        when(jdbc.update(anyString(), any(Object[].class))).thenThrow(new QueryTimeoutException("down"));
        assertThrows(QueryTimeoutException.class, () -> consumer.consume(record(event("health")), ack));
        verify(ack, never()).acknowledge();
    }
}
