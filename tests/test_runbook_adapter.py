from pathlib import Path

import httpx
import pytest

from sre_agent_harness.config import load_settings
from sre_agent_harness.runbook_adapter import (
    InlineRunbookBackend,
    RagGateRunbookBackend,
    RunbookBackendError,
)


def _assert_valid_hit_schema(res, expected_backend: str):
    assert res.backend == expected_backend
    assert isinstance(res.refused, bool)
    assert isinstance(res.refusal_signal, float)
    for hit in res.hits:
        assert hit.doc_id
        assert hit.chunk_id
        assert isinstance(hit.doc_title, str)
        assert isinstance(hit.heading_path, str)
        assert len(hit.snippet) <= 240
        assert isinstance(hit.score, float)


@pytest.mark.parametrize("backend_kind", ["inline", "rag_gate"])
def test_shared_runbook_contract_relevant_and_refusal(backend_kind: str):
    cfg = load_settings()
    if backend_kind == "inline":
        backend = InlineRunbookBackend(Path("data/runbooks"))
    else:
        backend = RagGateRunbookBackend(cfg.rag_gate_url, timeout=30.0)

    res = backend.search("order-api 连接池打满 排查步骤", top_k=5)
    _assert_valid_hit_schema(res, backend_kind)
    assert res.refused is False
    assert len(res.hits) >= 1

    oom_res = backend.search("payment-svc OOM 内存泄漏 回滚", top_k=5)
    _assert_valid_hit_schema(oom_res, backend_kind)
    assert oom_res.refused is False
    assert len(oom_res.hits) >= 1

    off_topic = backend.search("如何用烤箱制作法式可颂羊角面包", top_k=5)
    _assert_valid_hit_schema(off_topic, backend_kind)
    assert off_topic.refused is True


def test_inline_single_cjk_char_recall():
    backend = InlineRunbookBackend(Path("data/runbooks"))
    single = backend.search("池", top_k=5)
    assert single.refused is False
    assert len(single.hits) >= 1


def test_rag_gate_error_and_strict_payload_validation():
    def handler_500(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "boom"})

    b500 = RagGateRunbookBackend("http://rag.local", transport=httpx.MockTransport(handler_500))
    with pytest.raises(RunbookBackendError) as exc500:
        b500.search("order-api 5xx")
    assert exc500.value.code == "RAG_GATE_5XX"
    assert exc500.value.retryable is True

    def handler_400(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, text="bad query")

    b400 = RagGateRunbookBackend("http://rag.local", transport=httpx.MockTransport(handler_400))
    with pytest.raises(RunbookBackendError) as exc400:
        b400.search("order-api 5xx")
    assert exc400.value.code == "RAG_GATE_BAD_REQUEST"
    assert exc400.value.retryable is False

    def handler_timeout(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    bt = RagGateRunbookBackend("http://rag.local", transport=httpx.MockTransport(handler_timeout))
    with pytest.raises(RunbookBackendError) as exct:
        bt.search("order-api 5xx")
    assert exct.value.code == "RAG_GATE_TIMEOUT"
    assert exct.value.retryable is True

    for bad_payload in (
        [],
        {"hits": [], "refused": "false"},
        {"hits": [{"doc_id": "d1", "chunk_id": "c1", "score": None}], "refused": False},
        {"hits": [{"doc_id": "d1", "chunk_id": "c1", "score": True}], "refused": False},
    ):
        def make_handler(payload):
            return lambda _req: httpx.Response(200, json=payload)

        bad_backend = RagGateRunbookBackend(
            "http://rag.local",
            transport=httpx.MockTransport(make_handler(bad_payload)),
        )
        with pytest.raises(RunbookBackendError) as exc_bad:
            bad_backend.search("order-api 5xx")
        assert exc_bad.value.code == "RAG_GATE_INVALID_PAYLOAD"
        assert exc_bad.value.retryable is False
