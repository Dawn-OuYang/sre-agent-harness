import hashlib
import json
import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import httpx

from .config import Settings
from .schemas import RunbookHit, RunbookSearchResult

_ASCII_RE = re.compile(r"[a-z0-9_.\-]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")


class RunbookBackendError(Exception):
    def __init__(self, code: str, retryable: bool, hint: str) -> None:
        super().__init__(hint)
        self.code = code
        self.retryable = retryable
        self.hint = hint


class RunbookBackend(Protocol):
    def search(
        self,
        query: str,
        *,
        top_k: int = 5,
        strategy: str = "hybrid_rerank",
    ) -> RunbookSearchResult: ...


def _tokenize_weighted(text: str) -> tuple[list[str], list[str]]:
    lowered = text.lower()
    strong = _ASCII_RE.findall(lowered)
    weak: list[str] = []
    for seg in _CJK_RE.findall(lowered):
        chars = list(seg)
        if len(chars) == 1:
            strong.append(chars[0])
        else:
            weak.extend(chars)
            for i in range(len(chars) - 1):
                strong.append(chars[i] + chars[i + 1])
    return strong, weak


def _tokenize(text: str) -> list[str]:
    strong, weak = _tokenize_weighted(text)
    return strong + weak


def _is_finite_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


@dataclass(frozen=True)
class _Chunk:
    doc_id: str
    chunk_id: str
    doc_title: str
    heading_path: str
    text: str
    tokens: list[str]
    tf: Counter[str]


class InlineRunbookBackend:
    def __init__(self, runbooks_dir: Path, *, min_score: float = 0.15) -> None:
        self.runbooks_dir = runbooks_dir
        self.min_score = min_score
        self._chunks: list[_Chunk] = []
        self._df: Counter[str] = Counter()
        self._avg_len: float = 1.0
        self._load()

    def _load(self) -> None:
        files = sorted(self.runbooks_dir.glob("*.md"))
        chunks: list[_Chunk] = []
        df: Counter[str] = Counter()
        for f in files:
            raw = f.read_text(encoding="utf-8")
            rel = f.name
            doc_id = hashlib.sha256(rel.encode("utf-8")).hexdigest()[:16]
            title_match = re.search(r"^#\s+(.+)$", raw, re.MULTILINE)
            doc_title = title_match.group(1).strip() if title_match else f.stem

            sections = re.split(r"(?m)^##\s+", raw)
            body_sections: list[tuple[str, str]] = []
            for sec in sections[1:]:
                lines = sec.splitlines()
                heading = lines[0].strip() if lines else doc_title
                content = "\n".join(lines[1:]).strip()
                if content:
                    body_sections.append((f"{doc_title} > {heading}", content))
            if not body_sections and raw.strip():
                body_sections.append((doc_title, raw.strip()))

            for idx, (heading_path, text) in enumerate(body_sections):
                chunk_id = hashlib.sha256(f"{doc_id}:{idx}".encode()).hexdigest()[:16]
                toks = _tokenize(f"{heading_path}\n{text}")
                tf = Counter(toks)
                for term in tf:
                    df[term] += 1
                chunks.append(
                    _Chunk(
                        doc_id=doc_id,
                        chunk_id=chunk_id,
                        doc_title=doc_title,
                        heading_path=heading_path,
                        text=text,
                        tokens=toks,
                        tf=tf,
                    )
                )

        self._chunks = chunks
        self._df = df
        self._avg_len = (
            sum(len(c.tokens) for c in chunks) / max(1, len(chunks)) if chunks else 1.0
        )

    def search(
        self,
        query: str,
        *,
        top_k: int = 5,
        strategy: str = "hybrid_rerank",
    ) -> RunbookSearchResult:
        del strategy
        q_strong, q_weak = _tokenize_weighted(query.strip())
        if (not q_strong and not q_weak) or not self._chunks:
            return RunbookSearchResult(hits=[], refused=True, refusal_signal=0.0, backend="inline")

        n_docs = len(self._chunks)
        k1 = 1.5
        b = 0.75
        strong_set = list(dict.fromkeys(q_strong))
        weak_set = list(dict.fromkeys(t for t in q_weak if t not in strong_set))

        idf_map: dict[str, float] = {}
        max_possible = 0.0
        for t in strong_set:
            df_t = self._df.get(t, 0)
            idf = math.log(1.0 + (n_docs - df_t + 0.5) / (df_t + 0.5))
            idf_map[t] = idf
            max_possible += idf * (k1 + 1.0)
        for t in weak_set:
            df_t = self._df.get(t, 0)
            idf = math.log(1.0 + (n_docs - df_t + 0.5) / (df_t + 0.5))
            idf_map[t] = idf
            max_possible += 0.1 * idf * (k1 + 1.0)

        scored: list[tuple[float, _Chunk]] = []
        for chunk in self._chunks:
            dl = max(1, len(chunk.tokens))
            strong_hits = 0
            raw_score = 0.0
            for t in strong_set:
                tf = chunk.tf.get(t, 0)
                if tf <= 0:
                    continue
                strong_hits += 1
                denom = tf + k1 * (1.0 - b + b * (dl / self._avg_len))
                raw_score += idf_map[t] * (tf * (k1 + 1.0)) / denom

            if strong_set and strong_hits == 0:
                continue

            for t in weak_set:
                tf = chunk.tf.get(t, 0)
                if tf <= 0:
                    continue
                denom = tf + k1 * (1.0 - b + b * (dl / self._avg_len))
                raw_score += 0.1 * idf_map[t] * (tf * (k1 + 1.0)) / denom

            if raw_score > 0:
                norm_score = raw_score / max(max_possible, 1e-9)
                scored.append((round(min(1.0, norm_score), 4), chunk))

        scored.sort(key=lambda item: (-item[0], item[1].chunk_id))
        top_scored = scored[:top_k]
        top_signal = top_scored[0][0] if top_scored else 0.0
        refused = len(top_scored) == 0 or top_signal < self.min_score

        hits = [
            RunbookHit(
                doc_id=chunk.doc_id,
                chunk_id=chunk.chunk_id,
                doc_title=chunk.doc_title,
                heading_path=chunk.heading_path,
                snippet=chunk.text[:240],
                score=score,
            )
            for score, chunk in top_scored
        ]
        return RunbookSearchResult(
            hits=hits,
            refused=refused,
            refusal_signal=float(top_signal),
            backend="inline",
        )


class RagGateRunbookBackend:
    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 10.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.transport = transport

    def search(
        self,
        query: str,
        *,
        top_k: int = 5,
        strategy: str = "hybrid_rerank",
    ) -> RunbookSearchResult:
        try:
            with httpx.Client(
                base_url=self.base_url,
                timeout=self.timeout,
                transport=self.transport,
            ) as client:
                resp = client.post(
                    "/api/v1/search",
                    json={"query": query, "strategy": strategy, "top_k": top_k},
                )
        except httpx.TimeoutException as exc:
            raise RunbookBackendError(
                "RAG_GATE_TIMEOUT", True, f"rag-gate search timed out: {exc}"
            ) from exc
        except httpx.RequestError as exc:
            raise RunbookBackendError(
                "RAG_GATE_UNREACHABLE", True, f"rag-gate connection failed: {exc}"
            ) from exc

        if resp.status_code >= 500:
            raise RunbookBackendError(
                "RAG_GATE_5XX",
                True,
                f"rag-gate returned HTTP {resp.status_code}",
            )
        if resp.status_code >= 400:
            raise RunbookBackendError(
                "RAG_GATE_BAD_REQUEST",
                False,
                f"rag-gate rejected search request ({resp.status_code}): {resp.text[:200]}",
            )

        try:
            data = resp.json()
        except json.JSONDecodeError as exc:
            raise RunbookBackendError(
                "RAG_GATE_INVALID_PAYLOAD",
                False,
                f"Malformed rag-gate JSON response: {exc}",
            ) from exc

        if not isinstance(data, dict):
            raise RunbookBackendError(
                "RAG_GATE_INVALID_PAYLOAD",
                False,
                f"Expected JSON object from rag-gate, got {type(data).__name__}",
            )
        refused_val = data.get("refused")
        if not isinstance(refused_val, bool):
            raise RunbookBackendError(
                "RAG_GATE_INVALID_PAYLOAD",
                False,
                f"Expected boolean 'refused', got {refused_val!r}",
            )
        raw_hits = data.get("hits")
        if not isinstance(raw_hits, list):
            raise RunbookBackendError(
                "RAG_GATE_INVALID_PAYLOAD",
                False,
                f"Expected list 'hits', got {type(raw_hits).__name__}",
            )
        refusal_sig = data.get("refusal_signal", 0.0)
        if not _is_finite_number(refusal_sig):
            raise RunbookBackendError(
                "RAG_GATE_INVALID_PAYLOAD",
                False,
                f"Invalid finite number for 'refusal_signal': {refusal_sig!r}",
            )

        hits: list[RunbookHit] = []
        for h in raw_hits:
            if not isinstance(h, dict):
                raise RunbookBackendError(
                    "RAG_GATE_INVALID_PAYLOAD",
                    False,
                    f"Expected hit object dict, got {type(h).__name__}",
                )
            doc_id = h.get("doc_id")
            chunk_id = h.get("chunk_id")
            score = h.get("score")
            if (
                not isinstance(doc_id, str)
                or not doc_id
                or not isinstance(chunk_id, str)
                or not chunk_id
                or not _is_finite_number(score)
            ):
                raise RunbookBackendError(
                    "RAG_GATE_INVALID_PAYLOAD",
                    False,
                    f"Malformed hit fields in rag-gate payload: {h!r}",
                )
            doc_title = h.get("doc_title", "")
            heading_path = h.get("heading_path", "")
            snippet = h.get("snippet", "")
            if (
                not isinstance(doc_title, str)
                or not isinstance(heading_path, str)
                or not isinstance(snippet, str)
            ):
                raise RunbookBackendError(
                    "RAG_GATE_INVALID_PAYLOAD",
                    False,
                    f"Malformed hit string fields in rag-gate payload: {h!r}",
                )
            hits.append(
                RunbookHit(
                    doc_id=doc_id,
                    chunk_id=chunk_id,
                    doc_title=doc_title,
                    heading_path=heading_path,
                    snippet=snippet[:240],
                    score=float(score),
                )
            )

        return RunbookSearchResult(
            hits=hits,
            refused=refused_val,
            refusal_signal=float(refusal_sig),
            backend="rag_gate",
        )


def build_runbook_backend(settings: Settings) -> RunbookBackend:
    if settings.policy_backend == "rag_gate":
        return RagGateRunbookBackend(settings.rag_gate_url, timeout=settings.tool_timeout_seconds)
    return InlineRunbookBackend(settings.runbooks_dir)