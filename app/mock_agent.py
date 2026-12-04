"""Explicit offline demonstration provider. No network, real inference or authorization."""
from contextlib import contextmanager
import json
from pathlib import Path

from app.investigator import Investigator
from app.rag import SemanticRunbooks


class DemoEmbeddings:
    """Deterministic toy vectors for offline wiring checks, not MiniLM inference."""
    def __call__(self, texts):
        return [[float("stale" in text.lower() or "workspace" in text.lower()),
                 float("input" in text.lower() or "invalid" in text.lower()),
                 float("unknown" in text.lower()), 0.001] for text in texts]


class DemoBackend:
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "embedding_tokens": 0}

    def complete(self, messages, tools, schema, *, allow_tools, require_tools=False):
        payloads = [json.loads(message["content"]) for message in messages if message["role"] == "tool"]
        if len(payloads) < 3:
            index = len(payloads)
            code = payloads[0]["result"]["failure_details"].get("error_code", "UNKNOWN_FAILURE") if payloads else ""
            name, args = [
                ("get_job_metadata", {}),
                ("search_job_logs", {"query": code, "limit": 10, "context": 1}),
                ("search_runbooks_semantic", {"query": code, "top_k": 3}),
            ][index]
            return {"role": "assistant", "tool_calls": [{"id": f"demo-{index}", "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)}}]}
        metadata = payloads[0]["result"]
        sections = payloads[2]["result"]
        first = sections[0] if sections else None
        selected = next((section for section in sections if first and section["runbook_id"] == first["runbook_id"]
                         and section["section"] == "action-0"), first)
        references = [{"kind": "metadata", "reference": "metadata:failure_details"},
                      *payloads[1]["evidence_references"]]
        if selected:
            references.append({"kind": "runbook", "reference": selected["reference"]})
        reinvestigating = any("Reinvestigate this definitively failed recovery" in (m.get("content") or "")
                             for m in messages if m["role"] == "user")
        action = ("cleanup_workspace_and_retry" if not reinvestigating and selected and
                  selected["runbook_id"] == "stale-workspace-lock" and
                  metadata["failure_details"].get("error_code") == "STALE_WORKSPACE_LOCK" else "ESCALATE")
        return {"role": "assistant", "content": json.dumps({
            "diagnosis": f"Scripted offline analysis of {metadata['failure_details'].get('error_code')}; no action executed.",
            "proposed_action": action, "runbook_id": selected["runbook_id"] if selected else None,
            "runbook_version": selected["version"] if selected else None,
            "evidence": references[:30],
            "uncertainty": "Mocked provider and toy embeddings. Backend must independently verify all preconditions and attempt counts.",
            "next_steps": ["Request separate deterministic authorization." if not reinvestigating else
                           "Escalate for manual review; automated retry budget is exhausted."],
        })}


@contextmanager
def mock_agent(cache_dir: Path = Path(".cache/mock-runbooks")):
    rag = SemanticRunbooks(DemoEmbeddings(), model="demo-toy-embeddings-v1", cache_dir=cache_dir)
    yield Investigator(DemoBackend(), rag)
