# Avior LLM service

One internal model gateway for Avior Mediamanagement and Avior-Dedup. The service runs on Unraid. Komodo manages the Compose project; it does not host inference. Model requests go to the configured providers. The gateway needs no media mount.

## Deployment

1. Publish this repository to a Git remote accessible to Komodo. Create a stack on the Unraid server using the root `compose.yaml`, with build enabled. The Dockerfile installs the pinned public `movie-metadata` release from GitHub.
2. Use the existing external Docker network `local`. Only trusted containers should join it. The API has no authentication and can spend provider quota. Do not publish port 8643, attach a public proxy or expose it through Komodo. Ensure `/mnt/user/appdata/llm_service` exists and is writable by the configured `PUID:PGID` (default `99:100`). Keep the SQLite ledger on local storage with working file locks.
3. Set model variables and secrets **only in this stack**. Copy values from both previous stacks, resolving different settings for the same role before removing them. The Compose file lists all supported names. Do not store keys in Git. Recreate this container after changing its environment. A healthy `/health` confirms service startup, not provider credentials.
4. Deploy the two consumers with `LLM_SERVICE_URL=http://llm-service:8643`. Their other API settings, such as TMDB, OMDb, and `AVIOR_DEDUP_URL`, stay in the respective applications. No changes to the live media YAML are needed. Do not remove the old model variables from a consumer until its service-enabled version is deployed.

## Provider settings

- Primary interactive chat: `LLM_CHAT_API=openai` or `ollama`, `LLM_CHAT_BASE_URL`, `LLM_CHAT_MODEL`, `LLM_CHAT_API_KEY`. For a second host use `LLM_CHAT_FALLBACK_*`. `MODEL=auto` on an OpenAI fallback selects free tool-capable catalog models. `LLM_CHAT_ORDER=fastest` enables readiness checks on native Ollama hosts; the default is configured order. `LLM_CHAT_ALLOW_QUERIES` and `LLM_CHAT_FALLBACK_ALLOW_QUERIES` default to true and false respectively. Applications enforce their own tool permissions. `LLM_CHAT_PAID_*` is the optional separate paid classification route, not an automatic interactive fallback.
- Decision roles: `LLM_DECISION_*` and `LLM_DECISION_FALLBACK_*`. Supply `API`, `BASE_URL`, `MODEL`, `API_KEY` for each hosted provider. Use `decisions` for Gemini Decisions and `systemone` for NVIDIA SystemOne. Only typed protocols can answer NFO recommendations. `openai` and `ollama` are also supported for chat-style decisions. Credentials are not inherited across origins. `LLM_GENRE_PROMPT` customizes Mediamanagement chat-style genre prompts, not typed questions.
- Example fallback: `LLM_DECISION_FALLBACK_API=systemone`, `LLM_DECISION_FALLBACK_BASE_URL=https://integrate.api.nvidia.com/v1/systemone`, `LLM_DECISION_FALLBACK_MODEL=nvidia/nemotron-3.5-decision-8b`. Supply `LLM_DECISION_FALLBACK_API_KEY` as a Komodo secret.
- Set `RPM`, `TPM` and `RPD` per role according to provider quotas. Typed defaults are 190 requests/minute, 48000 tokens/minute and 10000 requests/day. Fallback limits inherit primary values when omitted. `API_KEY_1` adds a second independent project to a typed endpoint. Use `LLM_DECISION_INDEPENDENT_QUOTAS` only when model quotas are independent. Shared usage and cooldowns persist in `/state/budgets.sqlite` by provider, model and key identity. The ledger does not track unrelated applications bypassing the service.
- Legacy local plot hosts: `OLLAMA_BASE_URL`, `OLLAMA_MODEL` and their `_FALLBACK` counterparts. Mediamanagement also uses those hosts for legacy regex and optional EPG classification (`LLM_ENABLED`, `LLM_API_KEY`, `LLM_MINIMUM_CONFIDENCE`). The classifier is disabled by default.

## Internal API

`GET /v1/config` supplies public route IDs, capabilities and application policy. `GET /v1/chat/order` ranks native Ollama candidates. `POST /v1/chat/completions` accepts a route ID as `model`, messages and optional tools, streaming or JSON mode. `POST /v1/decisions` accepts `id`, `input_text` and `questions`. Clients cannot specify upstream addresses or credentials. The gateway handles provider transport, retries and budgets. Consumers can request the next advertised route for missing answers and enforce per-route tool permissions.

Avior-Dedup uses `GET /v1/models`, `GET /v1/budgets`, `POST /v1/preflight`, `POST /v1/plot` and `POST /v1/classify` from the shared library. Model discovery and health checks require no paid inference.

## Local checks

Use Python 3.12. Install `requirements.txt` and `pytest`, then run `python -m pytest -q tests`. For a local process set `LLM_BUDGET_DB` to a writable SQLite file before starting `uvicorn service:app --host 127.0.0.1 --port 8643`.
