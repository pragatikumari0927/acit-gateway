# Observing checkout and recovery

## Run the local demo

From the repository root, start the [isolated Compose project](../compose.observability.yml). Docker pulls the images and builds the Gateway. It does not need a Razorpay account or a local settings file.

```sh
docker compose -f compose.observability.yml up --build -d
docker compose -f compose.observability.yml logs --no-log-prefix -f gateway
```

Open [Grafana](http://127.0.0.1:3000) and [Jaeger](http://127.0.0.1:16686). Only these two interfaces bind to host loopback. They allow anonymous access for local inspection. Keep them private. The demo serves only the scraper endpoint on its internal network. The normal Gateway process and database are separate.

Every eight seconds after the previous run finishes, the [driver](../observability/demo.py) opens a fresh temporary SQLite database, generates new signing keys and runs the same [six scenarios](../src/dashboard.py) as the transaction explorer. It calls the real ASGI routes, intercepts the Razorpay SDK session in memory and verifies the Audit chain before repeating. The demo never contacts Razorpay.

| Per complete cycle | What to look for |
| --- | --- |
| Three successful order responses | The fourth simulated provider order loses its response. The checkout counter records one execution failure. |
| Three pre-dispatch refusals | A replay, an over-limit cart and a prompt injection never create another order. |
| One early payment notification | HTTP 503 asks the sender to retry while the order ID is missing. Recovery finds the order and records its ID. |
| Three applied notifications and three duplicates | Two captures and a failed payment each change state once. Duplicate deliveries leave the state unchanged. |

The top two rows show counters since process start. The lower charts show HTTP requests per second and estimated p95 latency over rolling 30-second windows. Prometheus scrapes every two seconds. Allow a couple of cycles for the rates to settle. These numbers describe local simulation, including database work. They cannot measure Razorpay network latency.

## Follow one request

1. Find a JSON log with `"operation": "checkout"` and `"outcome": "executor_failure"`. Note the `trace_id` and `request_id`.
2. Use **Explore traces** in Grafana. In Jaeger, open `http://127.0.0.1:16686/trace/<trace_id>` with the ID from that log. Inspect the `POST /v1/envelopes` server span, its `acit.request_id` and its `acit.checkout` child span.
3. Look for a later `acit.reconcile` span with outcome `reconciled`. A new HTTP request starts a separate trace unless its caller propagates `traceparent`. Use the [verified Audit export](../README.md#explore-the-audit-trail) to establish the history of a particular Mandate. Metrics and request IDs cannot prove that a payment succeeded.

The simulator retains up to 2,048 traces in memory. Prometheus is configured for two hours of local retention. Stop the project and remove its volumes, including the generated scraper token, when finished.

```sh
docker compose -f compose.observability.yml down -v
```

## Instrument the standalone Gateway

The normal [Compose service](../docker-compose.yml) and direct Uvicorn entry point use the same settings. Follow the [test-mode setup](../README.md#run-against-razorpay-test-mode) for this service. Leave both optional settings empty for local JSON logging only.

| Setting | Behavior |
| --- | --- |
| `METRICS_TOKEN` | Use a separate random secret. A disabled scrape returns 404. When enabled, `GET /metrics` requires `Authorization: Bearer <token>` and rejects other credentials with 401. Supply the token to Prometheus through a protected credentials file. |
| `OTLP_TRACES_ENDPOINT` | Set a trusted OTLP/HTTP collector URL including `/v1/traces`. Use HTTPS outside an isolated network. The Gateway batches spans off the request path and flushes on shutdown. The queue is bounded and spans can be lost when the collector is down. |
| `LOG_LEVEL` | At INFO the Gateway writes one `http.request` JSON record per completed request to stderr, except scrapes. Blocked prompt injections add a `firewall.refusal` warning. Keep Uvicorn's `--no-access-log` option to prevent a second log containing raw URLs. Configure reverse proxies separately. |

A request gets a new random request ID. The Gateway accepts one valid W3C `traceparent` and ignores caller-supplied request IDs, baggage and trace state. Headers, query strings, request bodies, exception text and resource identifiers are excluded from Gateway telemetry. The server span and the JSON record carry the route template and the same identifiers. Prometheus labels never include request or trace IDs.

| Metric family | Labels | Interpretation |
| --- | --- | --- |
| `acit_http_requests_total` | `method`, `route`, `status` | Includes validation and authentication failures. Unmatched paths share one label. |
| `acit_http_request_duration_seconds` | `route` | Histogram through response completion. The response header measures only time to headers. |
| `acit_operations_total` | `operation`, `outcome` | Completed checkout decisions, verified payment event handling and reconciliation results. A policy refusal may have HTTP status 200. |

The registry is process-local. Run one worker per scrape target. The [dashboard](../observability/panels/gateway.json) expects Prometheus data source UID `acit-prometheus` and scrape job `acit`. Change the loopback trace link if you reuse it elsewhere. The offline demo, explorer and benchmark CLIs explicitly disable remote telemetry.

## Verify the stack

The [Docker job](../.github/workflows/test.yml) runs the [browser smoke test](../tests/browser/observability.py) against the provisioned dashboard. It queries every expression through Grafana, checks that an allowed checkout log matches a stored parent and child span, opens Jaeger and saves the rendered dashboard as the `grafana-dashboard` artifact. If a panel stays empty, start with `docker compose -f compose.observability.yml ps --all` and check that the Gateway is healthy and the HTTP counters are growing.
