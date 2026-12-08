"""Tracing to Langfuse over OpenTelemetry, when LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY are set.

LiteLLM's 'langfuse_otel' callback sends every model call (prompt, completion, tokens, cost,
latency) as an OpenTelemetry span. Without the keys this is a no-op, so local runs need no account.
"""

import os
from contextlib import contextmanager

import litellm

ENABLED = False


def setup() -> bool:
    global ENABLED
    if os.environ.get("LANGFUSE_PUBLIC_KEY") and os.environ.get("LANGFUSE_SECRET_KEY"):
        os.environ.setdefault("LANGFUSE_HOST", "https://us.cloud.langfuse.com")
        litellm.callbacks = ["langfuse_otel"]
        ENABLED = True
    return ENABLED


@contextmanager
def span(name: str, **attributes):
    """Group one Analyst turn's model calls under a session id in Langfuse."""
    if not ENABLED:
        yield
        return
    try:
        from opentelemetry import trace

        with trace.get_tracer("paper-trail-ledger").start_as_current_span(name) as s:
            for k, v in attributes.items():
                s.set_attribute(f"langfuse.{'session.id' if k == 'session_id' else k}", str(v)[:500])
            yield
    except ImportError:
        yield
