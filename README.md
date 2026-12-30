# Avior LLM service

One gateway for Avior Mediamanagement and Avior-Dedup. No media mount. Only trusted containers belong on the external `local` network: the internal API has no login and can spend provider quota.

## First start on Unraid

1. Pause scheduled jobs and let active requests drain. Securely retain previous provider values and images for rollback. Upgrade the gateway and both clients together. Old domain-specific endpoints are not available. To roll back, restore all three previous images and their settings together.
2. Create `/mnt/user/appdata/llm_service` and `/mnt/user/appdata/llm_service-private` on local persistent storage with SQLite locking. Give the service user (`PUID:PGID`, default `99:100`) ownership; restrict the private directory to that user (0700). Do not expose it through a network share.
3. Build the Compose project in Komodo. Set `LLM_ADMIN_IP` to the server's LAN IPv4 address for the Docker port binding and `LLM_ADMIN_PASSWORD` to a unique secret of at least 16 characters. No provider settings or API keys belong in Compose.
4. Open `http://<LAN-IP>:10012`. Use only on a trusted LAN: HTTP transmits passwords, session cookies and entered keys in clear text. No client subnet filter is applied. Never forward port 10012 to the Internet or publish port 8643. The login expires after eight hours. A healthy `/health` confirms startup, not provider availability.
5. Sign in, open **Anbieter**, add keys to the prepared endpoints, then select those keys for the models. Assign the same project to keys sharing a quota; choose separate projects only when they have independent quotas. Or choose local-only setup. Verify model names and installed Ollama models. Only installed models can be warmed, never pulled automatically.
6. In **Aufgaben** check order and parameters, then **Prüfen und übernehmen**. This activates the complete revision without testing a provider or restarting. Until then no inference is possible. In-flight requests finish with their old revision. Media caches route discovery for up to 15 seconds. If another tab saved first, reload before editing again.
7. On both clients use `LLM_SERVICE_URL=http://llm-service:8643`. Keep prompts, thresholds and other application settings on the caller. Remove old model variables. Neither client needs provider keys.

## Operation and recovery

Set **Ausgabe (Token)** and **Ausgabelimit (Token)** per task under **Aufgaben**
→ **Vorgaben der Aufgabe**. A step may override either value. Set both to 100
for a fixed 100-token output budget on **Plot lokal** only. Empty fields
inherit the model settings. There is no global plot token limit.
`/v1/tasks` reports the effective `max_tokens` and `max_output_tokens` for
each route. Typed Decisions return a probability, not generated text.

The gateway rotates eligible credentials between distinct requests. A 429 cools the whole project for that endpoint/model; authentication failures skip that key. Project usage across clients persists in `/state/budgets.sqlite`. Independent Decision stages may overlap separate batches, never race the same item. Paid standby is separate from interactive chat. Enable it only if paid classification is intended.

Settings and authenticated encrypted API keys live in `/state/routing.sqlite`. Back up that database consistently (stop the container or use SQLite backup) and separately protect `/private/master.key`. Whoever has both can decrypt the keys. A lost master key cannot be regenerated for existing data: restore the matching pair. A service restart unlocks automatically. Replace or disable credentials inside the provider editor. Changing origin requires re-entry of credentials.

## API

`GET /v1/tasks` returns ordered task steps with opaque IDs and limits. `GET /v1/config` and `/v1/chat/order` support Media discovery. `/v1/models` and `/v1/budgets` expose model and quota information. No provider credentials are returned.

Send `POST /v1/decisions` with `id`, `input_text`, `questions`, or `POST /v1/chat/completions` with `model` (route ID), `messages`, optional tools, streaming or JSON mode. Instead of the ID use `purpose` for technical failover within a compatible task. No caller-supplied upstream settings. Task and step defaults override model defaults. Clients may set `temperature` and `max_tokens` within effective limits. Policy violations return 422, not silent truncation. Semantic retries, prompt selection and interpretation belong to the caller.

## Development

Use Python 3.12 with `requirements.txt` and pytest. Run `python -m pytest -q tests`. For a disposable Docker test publish only `127.0.0.1:10012:8644` with `LLM_ADMIN_IP=127.0.0.1`, use fresh volumes for `/state` and `/private`, and never connect to production providers.
