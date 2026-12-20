package com.innovations.api.analytics;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.context.event.ApplicationReadyEvent;
import org.springframework.context.event.EventListener;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;

/**
 * Daily storage maintenance:
 * <ul>
 *   <li>keeps monthly {@code metrics} partitions ahead of the clock via
 *       {@code ensure_metrics_partitions} (migration V8) — without it every
 *       row after the initial partitions lands in {@code metrics_default};</li>
 *   <li>prunes {@code predictions} older than the retention window via
 *       {@code prune_predictions} (migration V10);</li>
 *   <li>prunes raw {@code api_logs} (already aggregated into {@code metrics})
 *       via {@code prune_api_logs} (migration V11) — hourly, because raw logs
 *       grow by millions of rows a day.</li>
 * </ul>
 * Runs at startup and on schedule. Failures are logged, never fatal.
 */
@Component
public class PartitionMaintenanceJob {

    private static final Logger log = LoggerFactory.getLogger(PartitionMaintenanceJob.class);

    private final JdbcTemplate jdbc;
    private final int monthsAhead;
    private final int predictionRetentionDays;
    private final int apiLogRetentionHours;

    public PartitionMaintenanceJob(JdbcTemplate jdbc,
                                   @Value("${analytics.partitions.months-ahead:3}") int monthsAhead,
                                   @Value("${analytics.retention.predictions-days:30}") int predictionRetentionDays,
                                   @Value("${analytics.retention.api-logs-hours:72}") int apiLogRetentionHours) {
        this.jdbc = jdbc;
        this.monthsAhead = monthsAhead;
        this.predictionRetentionDays = predictionRetentionDays;
        this.apiLogRetentionHours = apiLogRetentionHours;
    }

    @EventListener(ApplicationReadyEvent.class)
    public void onStartup() {
        ensurePartitions();
        prunePredictions();
        pruneApiLogs();
    }

    @Scheduled(cron = "${analytics.retention.api-logs-cron:0 40 * * * *}", zone = "UTC")
    public void pruneApiLogs() {
        try {
            Long deleted = jdbc.queryForObject(
                    "SELECT prune_api_logs(?)", Long.class, apiLogRetentionHours);
            if (deleted != null && deleted > 0) {
                log.info("Pruned {} api_logs row(s) older than {} hours", deleted, apiLogRetentionHours);
            }
        } catch (Exception e) {
            log.warn("api_logs retention failed (is migration V11 applied?): {}", e.getMessage());
        }
    }

    @Scheduled(cron = "${analytics.retention.cron:0 20 0 * * *}", zone = "UTC")
    public void prunePredictions() {
        try {
            Long deleted = jdbc.queryForObject(
                    "SELECT prune_predictions(?)", Long.class, predictionRetentionDays);
            if (deleted != null && deleted > 0) {
                log.info("Pruned {} prediction(s) older than {} days", deleted, predictionRetentionDays);
            }
        } catch (Exception e) {
            log.warn("predictions retention failed (is migration V10 applied?): {}", e.getMessage());
        }
    }

    @Scheduled(cron = "${analytics.partitions.cron:0 10 0 * * *}", zone = "UTC")
    public void ensurePartitions() {
        try {
            Integer created = jdbc.queryForObject(
                    "SELECT ensure_metrics_partitions(?)", Integer.class, monthsAhead);
            if (created != null && created > 0) {
                log.info("Created {} metrics partition(s)", created);
            }
        } catch (Exception e) {
            log.warn("metrics partition maintenance failed (is migration V8 applied?): {}",
                    e.getMessage());
        }
    }
}
