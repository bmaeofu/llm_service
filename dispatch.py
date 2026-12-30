"""Per-revision transport bindings. Discovery exposes only public descriptors."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from threading import Lock
from typing import TYPE_CHECKING

from movie_metadata.llm_chat import Settings
from movie_metadata.llm_provider import ConfiguredEndpoint, DECISION_PROTOCOLS
from movie_metadata.ollama_profiles import Target
import zen_models

if TYPE_CHECKING:
    from routing import Binding, Routes


@dataclass(frozen=True)
class Route:
    id: str
    binding: Binding
    client: Settings | ConfiguredEndpoint
    target: Target | None
    fallback: bool

    @property
    def typed(self):
        return self.client.api in DECISION_PROTOCOLS

    def descriptor(self):
        params = self.binding.params
        timeout = self.client.timeout
        if self.target:
            timeout += self.target.load_timeout + 2 * self.target.ready_timeout + self.target.queue_timeout
        if not self.typed:
            timeout += self.client.slow_timeout
        return dict(
            id=self.id,
            model=self.client.model,
            api=self.client.api,
            typed=self.typed,
            timeout_seconds=timeout * len(self.binding.credentials) + 30,
            parallelism=len(set(self.binding.projects)),
            max_tokens=params.max_tokens,
            max_output_tokens=params.max_output_tokens or params.num_ctx,
            allow_queries=self.binding.allow_queries,
            fallback=self.fallback,
            num_ctx=params.num_ctx,
        )


class Runtime:
    def __init__(self, routes: Routes):
        self.options = routes.options
        self.catalog = routes.catalog
        self.by_id = {}
        self.pools = {}
        self.order_lock = asyncio.Lock()
        self.next_probe = 0.0
        self.fastest = None
        self.catalog_lock = Lock()
        self.automatic = []
        self.tasks = {}
        for task, steps in routes.tasks.items():
            bound = []
            for i, binding in enumerate(steps):
                if binding.model.model == "auto":
                    self.automatic.append((len(bound), binding))
                else:
                    bound.append(self._bind(task, binding, i > 0, binding.model.model))
            self.tasks[task] = tuple(bound)
        self.paid = self._bind("paid", routes.paid, False, routes.paid.model.model) if routes.paid else None

    def _bind(self, task, binding, fallback, model):
        config, ep, p = binding.model, binding.endpoint, binding.params
        identity = f"{task}:{config.id}:{ep.api}:{ep.base_url}:{model}"
        key = "route-" + hashlib.sha256(identity.encode()).hexdigest()[:24]
        if key in self.by_id:
            return self.by_id[key]
        options = self.options
        common = dict(
            api=ep.api,
            base_url=ep.base_url,
            model=model,
            api_key=binding.credentials[0],
            credentials=binding.credentials,
            projects=binding.projects,
            timeout=p.timeout,
            tpm=config.tpm,
            rpd=config.rpd,
        )
        target = None
        if ep.api in DECISION_PROTOCOLS:
            client = ConfiguredEndpoint(**common, rpm=config.rpm, auth=ep.auth)
        else:
            client = Settings(
                **common,
                rpm=config.rpm or 0,
                num_ctx=p.num_ctx,
                reasoning=p.reasoning or "",
                result_chars=options.result_chars,
                slow_timeout=config.slow_timeout or (60 if ep.api == "ollama" else 90),
            )
            if ep.api == "ollama":
                target = Target(
                    purpose=task,
                    server=ep.id,
                    fallback=fallback,
                    base_url=ep.base_url,
                    api_key="",
                    model=model,
                    num_ctx=p.num_ctx,
                    reasoning=p.reasoning or "",
                    keep_alive=p.keep_alive,
                    timeout=p.timeout,
                    max_parallel=ep.max_parallel,
                    queue_timeout=options.queue_timeout_seconds,
                    ready_timeout=options.ready_timeout_seconds,
                    load_timeout=options.load_timeout_seconds,
                )
        client.budget = self.pools.setdefault((config.id, model), client.budget)
        route = Route(key, binding, client, target, fallback)
        self.by_id[key] = route
        return route

    def interactive(self):
        steps = list(self.tasks.get("chat", ()))
        for pos, binding in reversed(self.automatic):
            base = binding.endpoint.base_url
            free = zen_models.fetch_free_models(base, binding.credentials[0], timeout=1)
            with self.catalog_lock:
                steps[pos:pos] = [
                    self._bind("chat", binding, True, name)
                    for name in zen_models.fallback_candidates(base, "auto", free)
                ]
        return steps

    def config(self):
        regex = [r.descriptor() for r in self.tasks.get("regex", ())]
        if regex:
            regex = [dict(regex[0], id="regex", timeout_seconds=sum(r["timeout_seconds"] for r in regex))]
        return dict(
            chat=[r.descriptor() for r in self.interactive()],
            decision=[r.descriptor() for r in self.tasks.get("decision", ())],
            decision_configured="decision" in self.tasks,
            regex=regex,
            enabled="epg" in self.tasks,
            chat_options=self.options.model_dump(
                exclude={"queue_timeout_seconds", "paid_model_id", "independent_quotas"}
            ),
        )

    def discovery(self, revision):
        return dict(
            revision=revision,
            independent_quotas=self.options.independent_quotas,
            tasks=[
                dict(
                    id=name,
                    name=self.catalog[name].name,
                    kind=self.catalog[name].kind,
                    steps=[r.descriptor() for r in steps],
                )
                for name, steps in self.tasks.items()
            ],
            paid=self.paid.descriptor() if self.paid else None,
        )

    def budgets(self, path):
        seen = set()
        rows = []
        for name in ("decision", "plot_local", "chat", *self.tasks, "paid"):
            steps = (self.paid,) if name == "paid" and self.paid else self.tasks.get(name, ())
            for route in steps:
                client = route.client
                if client.budget in seen:
                    continue
                seen.add(client.budget)
                if name == "decision" or route.typed:
                    role = "fallback" if route.fallback else "primary"
                elif name == "plot_local":
                    role = "ollama_fallback" if route.fallback else "ollama"
                else:
                    role = "paid" if name == "paid" else "chat"
                rows.extend(
                    dict(role=role, api=client.api, model=client.model, **row)
                    for row in client.budget.snapshot(path=path)
                )
        return dict(budgets=rows, errors=[])
