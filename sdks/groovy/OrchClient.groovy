package baton_orch

import com.kms.katalon.core.annotation.Keyword
import groovy.json.JsonOutput
import groovy.json.JsonSlurper

import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder
import java.nio.charset.StandardCharsets

/**
 * BatonOrch — Zero-dependency Groovy Custom Keyword SDK for Katalon Studio.
 *
 * Installation in a Katalon Studio project:
 *   Copy this file to: Keywords/baton_orch/OrchClient.groovy
 *
 * NOTE: Designed as a contract-first template pending live verification against
 * Katalon Runtime Engine (`katalonc` KRE) once a Katalon automation project is created.
 */
class OrchClient {

    @Keyword
    static boolean isOrchestrated() {
        String hubUrl = System.getenv('ORCH_HUB_URL')
        String runId = System.getenv('ORCH_RUN_ID')
        return hubUrl != null && !hubUrl.trim().isEmpty() && runId != null && !runId.trim().isEmpty()
    }

    /**
     * Resolve configuration with BatonOrch strict-env governance:
     *   1. Process environment variable (`System.getenv(key)`)
     *   2. If `ORCH_STRICT_ENV=1`, throws immediately instead of falling back to local Profiles.
     *   3. Otherwise falls back to caller-supplied `fallbackGlobal` (e.g. GlobalVariable.BASE_URL).
     */
    @Keyword
    static String getConfig(String key, Object fallbackGlobal = null) {
        String fromEnv = System.getenv(key)
        if (fromEnv != null && !fromEnv.isEmpty()) {
            return fromEnv
        }
        if ('1'.equals(System.getenv('ORCH_STRICT_ENV'))) {
            throw new IllegalStateException(
                "BatonOrch strict env violation: missing projected env key '${key}' while ORCH_STRICT_ENV=1"
            )
        }
        return fallbackGlobal != null ? String.valueOf(fallbackGlobal) : ''
    }

    @Keyword
    static boolean shouldDeferCleanup() {
        return '1'.equals(System.getenv('ORCH_DEFER_CLEANUP'))
    }

    @Keyword
    static Map emit(String event, Map payload, String stepId = null, String schemaVersion = '1.0', boolean allowOverwrite = false) {
        Map body = [
            event          : event,
            payload        : payload ?: [:],
            producer       : getParticipant(),
            stage_id       : getStageId(),
            schema_version : schemaVersion,
            allow_overwrite: allowOverwrite
        ]
        if (stepId != null && !stepId.isEmpty()) {
            body.step_id = stepId
        }
        Map resp = request('POST', '/events', body, 30000)
        return (Map) resp.envelope
    }

    @Keyword
    static Map waitForEvent(String event, int timeoutMs = 60000) {
        String encEvent = URLEncoder.encode(event, StandardCharsets.UTF_8.name())
        String encConsumer = URLEncoder.encode(getParticipant(), StandardCharsets.UTF_8.name())
        String path = "/events/${encEvent}/wait?timeout_ms=${timeoutMs}&consumer=${encConsumer}"
        Map resp = request('GET', path, null, timeoutMs + 10000)
        Map envelope = (Map) resp.envelope
        return (Map) envelope.payload
    }

    @Keyword
    static Map getEvent(String event) {
        String encEvent = URLEncoder.encode(event, StandardCharsets.UTF_8.name())
        Map resp = request('GET', "/events/${encEvent}", null, 30000)
        Map envelope = (Map) resp.envelope
        return (Map) envelope.payload
    }

    @Keyword
    static Map reportBeginningCondition(
        String sourceEvent,
        boolean passed,
        List<Map> checks,
        String mode = null,
        Integer durationMs = 0,
        String error = null
    ) {
        Map body = [
            stage_id    : getStageId(),
            participant : getParticipant(),
            source_event: sourceEvent,
            mode        : mode ?: (System.getenv('ORCH_BEGINNING_CONDITION_MODE') ?: 'in_session'),
            passed      : passed,
            checks      : checks ?: [],
            duration_ms : durationMs ?: 0
        ]
        if (error) {
            body.error = error
        }
        Map resp = request('POST', '/beginning-conditions', body, 30000)
        return (Map) resp.beginning_condition
    }

    @Keyword
    static Map attach(String filePath, String kind = 'file', String label = null, String stepId = null) {
        String hubUrl = System.getenv('ORCH_HUB_URL') ?: ''
        String host = ''
        try {
            host = new URL(hubUrl).host?.toLowerCase() ?: ''
        } catch (Exception ignored) {}
        boolean isRemote = '1'.equals(System.getenv('ORCH_REMOTE_MODE')) || !(host in ['127.0.0.1', 'localhost', '::1', ''])
        if (isRemote) {
            File f = new File(filePath)
            byte[] data = f.bytes
            URL url = new URL("${getBaseUrl()}/artifacts/upload")
            HttpURLConnection conn = (HttpURLConnection) url.openConnection()
            conn.requestMethod = 'POST'
            conn.connectTimeout = 15000
            conn.readTimeout = 120000
            conn.doOutput = true
            conn.setRequestProperty('Content-Type', 'application/octet-stream')
            conn.setRequestProperty('Content-Length', String.valueOf(data.length))
            conn.setRequestProperty('X-Orch-Filename', URLEncoder.encode(f.name, 'UTF-8'))
            conn.setRequestProperty('X-Orch-Kind', URLEncoder.encode(kind ?: 'file', 'UTF-8'))
            conn.setRequestProperty('X-Orch-Label', URLEncoder.encode(label ?: f.name, 'UTF-8'))
            conn.setRequestProperty('X-Orch-Participant', URLEncoder.encode(getParticipant(), 'UTF-8'))
            conn.setRequestProperty('X-Orch-Stage-Id', URLEncoder.encode(getStageId(), 'UTF-8'))
            if (stepId != null && !stepId.isEmpty()) {
                conn.setRequestProperty('X-Orch-Step-Id', URLEncoder.encode(stepId, 'UTF-8'))
            }
            String token = System.getenv('ORCH_HUB_TOKEN')
            if (token != null && !token.trim().isEmpty()) {
                conn.setRequestProperty('Authorization', "Bearer ${token.trim()}")
            }
            conn.outputStream.withCloseable { it.write(data) }
            int code = conn.responseCode
            InputStream stream = (code >= 200 && code < 300) ? conn.inputStream : conn.errorStream
            String text = stream ? stream.getText('UTF-8') : '{}'
            if (code >= 400) {
                throw new RuntimeException("BatonOrch artifact upload failed (HTTP ${code}): ${text}")
            }
            Map parsed = (Map) new JsonSlurper().parseText(text)
            return (Map) parsed.artifact
        }
        Map body = [
            file_path  : filePath,
            kind       : kind,
            participant: getParticipant(),
            stage_id   : getStageId()
        ]
        if (label != null && !label.isEmpty()) {
            body.label = label
        }
        if (stepId != null && !stepId.isEmpty()) {
            body.step_id = stepId
        }
        Map resp = request('POST', '/artifacts', body, 30000)
        return (Map) resp.artifact
    }

    @Keyword
    static String registerCompensation(
        String resourceType,
        String resourceRef,
        List<String> command,
        String cwd = null,
        Map<String, String> env = null
    ) {
        Map body = [
            stage_id     : getStageId(),
            participant  : getParticipant(),
            resource_type: resourceType,
            resource_ref : resourceRef,
            command      : command,
            cwd          : cwd ?: System.getProperty('user.dir')
        ]
        String adapter = System.getenv('ORCH_ADAPTER')
        if (adapter != null && !adapter.trim().isEmpty()) {
            body.adapter = adapter
        }
        if (env != null && !env.isEmpty()) {
            body.env = env
        }
        Map resp = request('POST', '/compensations', body, 30000)
        return String.valueOf(resp.compensation_id)
    }

    @Keyword
    static Map trace(
        String label,
        String kind = 'http',
        String method = null,
        String url = null,
        Integer statusCode = null,
        Integer durationMs = null,
        Object reqPayload = null,
        Object resPayload = null,
        String dbName = null,
        String dbTable = null,
        String dbOperation = null,
        String sql = null,
        Integer rowCount = null,
        Integer affectedRows = null
    ) {
        Map body = [
            stage_id   : getStageId(),
            participant: getParticipant(),
            kind       : kind,
            label      : label
        ]
        if (method) body.method = method
        if (url) body.url = url
        if (statusCode != null) body.status_code = statusCode
        if (durationMs != null) body.duration_ms = durationMs
        if (reqPayload != null) body.request = reqPayload
        if (resPayload != null) body.response = resPayload
        if (dbName) body.db_name = dbName
        if (dbTable) body.db_table = dbTable
        if (dbOperation) body.db_operation = dbOperation
        if (sql) body.sql = sql
        if (rowCount != null) body.row_count = rowCount
        if (affectedRows != null) body.affected_rows = affectedRows
        Map resp = request('POST', '/traces', body, 30000)
        return (Map) resp.trace
    }

    @Keyword
    static Map bddStep(
        String keyword,
        String text,
        String status = 'passed',
        String stepId = null,
        String featureName = '',
        String scenarioName = '',
        String startedAt = null,
        String endedAt = null,
        Integer durationMs = null,
        String error = null
    ) {
        Map body = [
            stage_id     : getStageId(),
            participant  : getParticipant(),
            feature_name : featureName ?: '',
            scenario_name: scenarioName ?: '',
            keyword      : keyword ?: 'STEP',
            text         : text,
            status       : status ?: 'passed'
        ]
        if (stepId) body.id = stepId
        if (startedAt) body.started_at = startedAt
        if (endedAt) body.ended_at = endedAt
        if (durationMs != null) body.duration_ms = durationMs
        if (error) body.error = error
        Map resp = request('POST', '/bdd-steps', body, 30000)
        return (Map) resp.step
    }

    @Keyword
    static void heartbeat() {
        request('POST', '/heartbeat', [participant: getParticipant()], 10000)
    }

    private static String getBaseUrl() {
        String hubUrl = System.getenv('ORCH_HUB_URL')
        String runId = System.getenv('ORCH_RUN_ID')
        if (hubUrl == null || runId == null || hubUrl.trim().isEmpty() || runId.trim().isEmpty()) {
            throw new IllegalStateException('OrchClient requires ORCH_HUB_URL and ORCH_RUN_ID in environment')
        }
        return "${hubUrl.replaceAll('/+$', '')}/runs/${runId}"
    }

    private static String getStageId() {
        return System.getenv('ORCH_STAGE_ID') ?: 'katalon'
    }

    private static String getParticipant() {
        return System.getenv('ORCH_PARTICIPANT') ?: 'katalon'
    }

    private static Map request(String method, String subPath, Map body, int timeoutMs) {
        URL url = new URL("${getBaseUrl()}${subPath}")
        HttpURLConnection conn = (HttpURLConnection) url.openConnection()
        conn.setRequestMethod(method)
        conn.setConnectTimeout(10000)
        conn.setReadTimeout(timeoutMs)
        conn.setRequestProperty('Content-Type', 'application/json')
        String hubToken = System.getenv('ORCH_HUB_TOKEN')
        if (hubToken != null && !hubToken.trim().isEmpty()) {
            conn.setRequestProperty('Authorization', "Bearer ${hubToken.trim()}")
        }

        if (body != null) {
            conn.setDoOutput(true)
            byte[] payloadBytes = JsonOutput.toJson(body).getBytes(StandardCharsets.UTF_8)
            conn.getOutputStream().withCloseable { it.write(payloadBytes) }
        }

        int status = conn.getResponseCode()
        InputStream stream = (status >= 200 && status < 300) ? conn.getInputStream() : conn.getErrorStream()
        String raw = stream != null ? stream.getText(StandardCharsets.UTF_8.name()) : '{}'
        Map parsed = (Map) new JsonSlurper().parseText(raw ?: '{}')

        if (status < 200 || status >= 300) {
            String faultClass = parsed.fault_class ? "[${parsed.fault_class}] " : ''
            throw new RuntimeException("${faultClass}${parsed.error ?: ('HTTP ' + status)}")
        }
        return parsed
    }
}
