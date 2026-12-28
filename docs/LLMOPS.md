# LLMOps plan

| Technique | What it is | Where it lives | Version |
|---|---|---|---|
| Prompt versioning | Prompts are files, versioned in Git (`explain_v1.txt`), never inline strings | `prompts/` | v1 |
| Eval gate in CI | Retrieval recall@k must not drop below a threshold | `evals/run_eval.py`, CI | v1 |
| Latency logging | Every request logs path, status, ms | `main.py` middleware | v1 |
| Cost tracking | Tokens x per-million price per call, logged per request | `metrics.py` | v2 |
| Tracing | Each Claude request, tool call, job and service call as a span; one trace across all three services (OpenTelemetry, Jaeger) | all services | done |
| LLM-as-judge evals | Judge scores answer faithfulness to retrieved books | `evals/` | v2 |
| Prompt A/B via evals | New prompt version must beat old on the gold set before merge | CI | v2 |
| Caching | Redis cache for repeated queries and embeddings | API | v2 |
| Guardrails | Input length limits, output must cite retrieved books only, refuse off-topic | agent | v2 |
| Retries and fallbacks | Backoff on provider errors, fallback to search-only answer | agent | v2 |
| Model routing | Small model for simple steps, larger one only where needed | agent | v2 |
| Feedback loop | Thumbs up/down stored, bad queries added to the gold set | API + evals | v3 |
| Monitoring | Dashboard: p50/p95 latency, cost per query, eval score over time | AWS CloudWatch or Grafana | v3 |

Rule: every change reports numbers (recall, latency, cost) before and after.
