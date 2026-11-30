import hashlib
import json
import logging
import math
import os
import re
import subprocess
import threading
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, Field

from app.core.config import settings
from app.core.prompts import (
    DEPLOYMENT_RECOMMENDATION_PROMPT,
    FAILURE_ANALYSIS_PROMPT,
    RAG_QA_PROMPT,
    TEST_FAILURE_PROMPT,
)
from app.services.repository_env import is_sensitive_environment_key, repository_child_environment
from app.services.github import cleanup_repository, clone_repository
from app.services.observability import (
    measure_operation,
    measured,
    record_llm_request,
    trace_observation,
    update_observation,
)

logger = logging.getLogger("deploymind")


def _child_env() -> dict[str, str]:
    """Return a credential-free environment for repository-supplied commands.

    Repository intelligence must never pass CodeDeck credentials to a checked-out
    project if it needs to execute one of that project's tools.
    """
    return repository_child_environment()


_openai_class = None
_openai_import_checked = False
_openai_import_lock = threading.Lock()


def _get_openai_class():
    """Load the sizeable optional SDK only on the first configured LLM request."""
    global _openai_class, _openai_import_checked
    if not _openai_import_checked:
        with _openai_import_lock:
            if not _openai_import_checked:
                try:
                    from openai import OpenAI as client_class

                    _openai_class = client_class
                except ImportError:
                    _openai_class = None
                _openai_import_checked = True
    return _openai_class

INDEX_VERSION = 3
EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"
HASH_EMBEDDING_MODEL = "token-hash-v1"
HASH_EMBEDDING_DIMENSIONS = 192
MAX_FILE_SIZE = 180_000
CHUNK_SIZE = 1400
CHUNK_OVERLAP = 220
INCLUDED_FILENAMES = {
    "dockerfile",
    "docker-compose.yml",
    "docker-compose.yaml",
    "requirements.txt",
    "pyproject.toml",
    "package.json",
    "package-lock.json",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "readme.md",
    ".env.example",
}
TEXT_EXTENSIONS = {
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".java",
    ".kt",
    ".go",
    ".rb",
    ".php",
    ".rs",
    ".yml",
    ".yaml",
    ".json",
    ".toml",
    ".ini",
    ".cfg",
    ".env",
    ".txt",
    ".md",
    ".html",
    ".css",
    ".sql",
    ".sh",
    ".bash",
    ".dockerignore",
    ".gitignore",
}
SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".venv",
    "venv",
    "node_modules",
    "dist",
    "build",
    ".next",
    ".turbo",
    "coverage",
    ".idea",
    ".vscode",
}


class RepositoryChunk(BaseModel):
    chunk_id: str = ""
    path: str
    content: str
    line_start: int
    line_end: int
    embedding: list[float]


class SearchResult(BaseModel):
    path: str
    snippet: str
    score: float
    line_start: int
    line_end: int
    retrieval_method: str = "hybrid"


class RepositoryIndexMetadata(BaseModel):
    version: int = INDEX_VERSION
    project_id: int
    repository_url: str
    chunk_count: int
    file_count: int
    indexed_at: str
    files: list[str] = Field(default_factory=list)
    embedding_model: str | None = None
    embedding_backend: str = "none"
    semantic_available: bool = False
    corpus_fingerprint: str = ""


class RepositoryAnswer(BaseModel):
    question: str
    answer: str
    sources: list[SearchResult] = Field(default_factory=list)
    provider: str = "heuristic"
    retrieval_method: str = "hybrid"
    retrieval_count: int = 0
    retrieval_latency_ms: float = 0


class DeploymentRecommendation(BaseModel):
    summary: str
    detected: dict[str, str | int | bool | None] = Field(default_factory=dict)
    potential_issues: list[str] = Field(default_factory=list)
    recommendation: list[str] = Field(default_factory=list)
    evidence: list[str] = Field(default_factory=list)


class EvaluationItem(BaseModel):
    question: str
    expected: str
    answer: str
    matched_source: str | None = None
    status: str


class EvaluationReport(BaseModel):
    questions: int
    correct: int
    retrieval_accuracy: float
    results: list[EvaluationItem] = Field(default_factory=list)


def _workspace_generated_dir(project_id: int) -> Path:
    path = Path(settings.workspace_dir) / "generated" / f"project_{project_id}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _index_path(project_id: int) -> Path:
    return _workspace_generated_dir(project_id) / "repository_index.json"


def _looks_textual(path: Path) -> bool:
    if path.name.lower() in INCLUDED_FILENAMES:
        return True
    if path.suffix.lower() in TEXT_EXTENSIONS:
        return True
    return path.suffix == "" and path.name.lower() in {"dockerfile", "makefile"}


def _read_text(path: Path) -> str:
    try:
        if path.stat().st_size > MAX_FILE_SIZE:
            return ""
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def _iter_repository_files(root: Path):
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if not _looks_textual(path):
            continue
        yield path


def _tokenize(text: str) -> list[str]:
    """Tokenize source identifiers and meaningful numeric configuration values.

    Ports such as ``8000`` are repository facts too; the earlier tokenizer
    discarded them, making otherwise grounded port questions needlessly fail.
    """
    return re.findall(r"[a-zA-Z_][a-zA-Z0-9_./:-]{1,63}|(?<!\w)\d{2,5}(?!\w)", text.lower())


def _hash_embedding(text: str, dimensions: int = HASH_EMBEDDING_DIMENSIONS) -> list[float]:
    vec = [0.0] * dimensions
    for token, count in Counter(_tokenize(text)).items():
        idx = int(hashlib.sha256(token.encode("utf-8")).hexdigest(), 16) % dimensions
        vec[idx] += float(count)
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [round(v / norm, 6) for v in vec]


def _cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def _chunk_text(path: Path, text: str) -> list[RepositoryChunk]:
    lines = text.splitlines()
    if not lines:
        return []

    normalized_path = str(path).replace("\\", "/")
    chunks: list[RepositoryChunk] = []
    start = 0
    while start < len(lines):
        end = start
        size = 0
        while end < len(lines) and size < CHUNK_SIZE:
            size += len(lines[end]) + 1
            end += 1

        chunk_lines = lines[start:end]
        chunk_text = "\n".join(chunk_lines).strip()
        if chunk_text:
            chunks.append(
                RepositoryChunk(
                    chunk_id=hashlib.sha256(
                        f"{normalized_path}:{start + 1}:{end}:".encode("utf-8")
                        + chunk_text.encode("utf-8")
                    ).hexdigest(),
                    path=normalized_path,
                    content=chunk_text,
                    line_start=start + 1,
                    line_end=end,
                    embedding=[],
                )
            )

        if end >= len(lines):
            break

        overlap_lines = 0
        overlap_size = 0
        while overlap_lines < len(chunk_lines) and overlap_size < CHUNK_OVERLAP:
            overlap_size += len(chunk_lines[-(overlap_lines + 1)]) + 1
            overlap_lines += 1
        start = max(end - overlap_lines, start + 1)
    return chunks


def _trim_snippet(text: str, limit: int = 380) -> str:
    compact = " ".join(line.strip() for line in text.splitlines() if line.strip())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 3] + "..."


def _load_index_payload(project_id: int) -> dict:
    path = _index_path(project_id)
    if not path.is_file():
        raise FileNotFoundError("Repository index not found")
    return json.loads(path.read_text(encoding="utf-8"))


def _save_index_payload(project_id: int, payload: dict) -> None:
    path = _index_path(project_id)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    temporary.replace(path)


def _build_repository_index(repo_path: str | Path, project_id: int, repository_url: str) -> RepositoryIndexMetadata:
    root = Path(repo_path)
    files: list[str] = []
    chunks: list[dict] = []
    for path in _iter_repository_files(root):
        text = _read_text(path)
        if not text.strip():
            continue
        rel = path.relative_to(root).as_posix()
        file_chunks = _chunk_text(Path(rel), text)
        if not file_chunks:
            continue
        files.append(rel)
        chunks.extend(chunk.model_dump() for chunk in file_chunks)

    semantic_available = False
    embedding_backend = "none"
    try:
        if not settings.semantic_embeddings_enabled:
            raise RuntimeError("semantic embeddings disabled by configuration")
        from fastembed import TextEmbedding

        model = _get_embedding_model(TextEmbedding)
        previous_by_id: dict[str, dict] = {}
        index_file = _index_path(project_id)
        if index_file.is_file():
            try:
                previous_payload = json.loads(index_file.read_text(encoding="utf-8"))
                previous_meta = previous_payload.get("metadata", {})
                if previous_meta.get("repository_url") == repository_url and previous_meta.get("embedding_model") == EMBEDDING_MODEL:
                    previous_by_id = {
                        old.get("chunk_id", ""): old
                        for old in previous_payload.get("chunks", [])
                        if old.get("chunk_id") and old.get("embedding")
                    }
            except (OSError, ValueError):
                previous_by_id = {}
        missing = []
        for item in chunks:
            previous = previous_by_id.get(item["chunk_id"])
            if previous and previous.get("content") == item.get("content"):
                item["embedding"] = previous["embedding"]
            else:
                missing.append(item)
        vectors = list(model.embed([item["content"] for item in missing])) if missing else []
        if len(vectors) == len(missing):
            for item, vector in zip(missing, vectors):
                item["embedding"] = [float(value) for value in vector]
            semantic_available = all(bool(item.get("embedding")) for item in chunks)
            embedding_backend = "fastembed" if semantic_available else "none"
    except Exception as exc:
        # This deterministic local fallback keeps retrieval useful when the
        # worker cannot download or load the optional FastEmbed model. It is
        # not presented as a semantic model: it complements BM25 with a second
        # normalized token-vector ranking for reciprocal-rank fusion.
        for item in chunks:
            item["embedding"] = _hash_embedding(item["content"])
        semantic_available = bool(chunks)
        embedding_backend = "hash" if chunks else "none"
        logger.warning("FastEmbed unavailable; using local token-hash vectors (%s)", type(exc).__name__)

    fingerprint = hashlib.sha256(
        "\n".join(f"{item['path']}:{item['chunk_id']}" for item in chunks).encode("utf-8")
    ).hexdigest()
    metadata = RepositoryIndexMetadata(
        project_id=project_id,
        repository_url=repository_url,
        chunk_count=len(chunks),
        file_count=len(files),
        indexed_at=datetime.utcnow().isoformat() + "Z",
        files=sorted(files)[:400],
        embedding_model=(EMBEDDING_MODEL if embedding_backend == "fastembed"
                         else HASH_EMBEDDING_MODEL if embedding_backend == "hash" else None),
        embedding_backend=embedding_backend,
        semantic_available=semantic_available,
        corpus_fingerprint=fingerprint,
    )
    payload = {"metadata": metadata.model_dump(), "chunks": chunks}
    _save_index_payload(project_id, payload)
    return metadata


@measured("repository_index")
def build_repository_index(repo_path: str | Path, project_id: int, repository_url: str) -> RepositoryIndexMetadata:
    from filelock import FileLock

    with FileLock(str(_index_path(project_id)) + ".lock", timeout=600):
        return _build_repository_index(repo_path, project_id, repository_url)


def ensure_repository_index(project_id: int, repository_url: str) -> RepositoryIndexMetadata:
    from filelock import FileLock

    path = _index_path(project_id)
    with FileLock(str(path) + ".ensure.lock", timeout=600):
        if path.is_file():
            payload = _load_index_payload(project_id)
            metadata = RepositoryIndexMetadata.model_validate(payload["metadata"])
            if metadata.version == INDEX_VERSION and metadata.repository_url == repository_url:
                return metadata

        temp_dir = Path(settings.workspace_dir) / f"project_{project_id}_index"
        try:
            clone_repository(repository_url, temp_dir)
            return build_repository_index(temp_dir, project_id, repository_url)
        finally:
            cleanup_repository(temp_dir)


def _all_chunks(project_id: int) -> list[RepositoryChunk]:
    try:
        payload = _load_index_payload(project_id)
    except FileNotFoundError:
        return []
    return [RepositoryChunk.model_validate(chunk) for chunk in payload.get("chunks", [])]


_embedding_model = None
_embedding_lock = threading.Lock()


def _get_embedding_model(model_class=None):
    global _embedding_model
    if _embedding_model is None:
        with _embedding_lock:
            if _embedding_model is None:
                if model_class is None:
                    from fastembed import TextEmbedding as model_class
                _embedding_model = model_class(model_name=EMBEDDING_MODEL)
    return _embedding_model


def _bm25_rank(chunks: list[RepositoryChunk], query: str) -> list[int]:
    """Return Okapi BM25 ranks (Robertson et al.) for exact technical terms."""
    documents = [_tokenize(f"{chunk.path} {chunk.content}") for chunk in chunks]
    stop_words = {
        "what", "how", "why", "where", "which", "when", "who", "is", "are", "does", "do", "can", "could",
        "should", "would", "will", "was", "were", "be", "been", "the", "a", "an", "in", "on", "at", "of",
        "to", "for", "from", "with", "by", "this", "that", "these", "those", "project", "repository",
        "application", "app", "code", "source", "file", "find", "show", "me", "tell", "about", "use", "used",
        "using", "uses", "please",
    }
    query_terms = [term for term in _tokenize(query) if term not in stop_words]
    if not documents or not query_terms:
        return []
    lengths = [len(document) for document in documents]
    average_length = sum(lengths) / len(lengths) or 1.0
    frequencies = [Counter(document) for document in documents]
    df = Counter(term for term in set(query_terms) for counts in frequencies if counts.get(term, 0))
    k1, b = 1.5, 0.75
    scores = []
    for index, counts in enumerate(frequencies):
        score = 0.0
        for term in query_terms:
            frequency = counts.get(term, 0)
            if not frequency:
                continue
            inverse = math.log(1 + (len(documents) - df[term] + 0.5) / (df[term] + 0.5))
            denominator = frequency + k1 * (1 - b + b * lengths[index] / average_length)
            score += inverse * (frequency * (k1 + 1)) / denominator
        scores.append((score, index))
    return [index for score, index in sorted(scores, reverse=True) if score > 0]


def _semantic_rank(chunks: list[RepositoryChunk], query: str) -> list[int]:
    compatible = [i for i, chunk in enumerate(chunks) if chunk.embedding]
    if not compatible:
        return []
    try:
        # Hash vectors are deliberately local and deterministic. FastEmbed
        # vectors remain the preferred semantic route whenever they exist.
        if len(chunks[compatible[0]].embedding) == HASH_EMBEDDING_DIMENSIONS:
            qvector = _hash_embedding(query)
        else:
            vector = list(_get_embedding_model().query_embed(
                ["Represent this sentence for searching relevant passages: " + query]
            ))[0]
            qvector = [float(value) for value in vector]
        scored = sorted(
            (( _cosine(qvector, chunks[index].embedding), index) for index in compatible),
            reverse=True,
        )
        return [index for score, index in scored if score >= settings.semantic_min_similarity]
    except Exception as exc:
        logger.warning("Semantic query embedding unavailable; using BM25 only (%s)", type(exc).__name__)
        return []


def _query_symbols(query: str) -> set[str]:
    """Detect code-like identifiers and proper nouns that require exact evidence."""
    symbols = set(re.findall(r"\b[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+\b", query))
    symbols.update(re.findall(r"\b[A-Z][a-z]+[A-Z][A-Za-z0-9]*\b", query))
    symbols.update(re.findall(r"\b[A-Z]{2,}[A-Z0-9_]*\b", query))
    words = re.findall(r"\b[A-Z][a-zA-Z0-9]{2,}\b", query)
    if words:
        first_word = re.search(r"\b\w+\b", query)
        first = first_word.group(0) if first_word else ""
        symbols.update(word for word in words if word != first)
        if first and first[:1].isupper() and first.lower() not in {"what", "how", "why", "where", "which", "when", "who", "is", "does", "find", "show", "explain", "can"}:
            symbols.add(first)
    generic = {"api", "http", "https", "url", "json", "sql", "id", "cpu", "gpu"}
    return {symbol.lower() for symbol in symbols if symbol.lower() not in generic}


def _expanded_query(query: str, analysis: dict | None) -> str:
    """Add persisted analysis facts only to locate their supporting source.

    This never answers from metadata alone: the extra terms merely allow BM25
    and the local vector ranker to retrieve the file that demonstrates it.
    """
    if not analysis:
        return query
    lowered = query.lower()
    additions: list[str] = []
    if "framework" in lowered and analysis.get("framework"):
        additions.append(str(analysis["framework"]))
    if "language" in lowered and analysis.get("language"):
        additions.append(str(analysis["language"]))
    if any(word in lowered for word in ("port", "listen", "expose")) and analysis.get("port"):
        additions.extend((str(analysis["port"]), "port listen expose"))
    if any(word in lowered for word in ("package", "dependency", "dependencies")) and analysis.get("package_manager"):
        additions.append(str(analysis["package_manager"]))
    if any(word in lowered for word in ("entrypoint", "entry point", "start command", "startup")) and analysis.get("entrypoint"):
        additions.append(str(analysis["entrypoint"]))
    return " ".join([query, *additions])


def _fallback_evidence(chunks: list[RepositoryChunk], question: str, analysis: dict, limit: int) -> list[SearchResult]:
    """Return conservative configuration evidence for recognised fact questions."""
    lowered = question.lower()
    recognised = any(word in lowered for word in (
        "framework", "language", "port", "entrypoint", "entry point", "dependency", "dependencies",
        "package", "database", "docker", "kubernetes", "health", "route", "authentication", "auth",
    ))
    if not recognised:
        return []

    preference = ("requirements", "pyproject", "package.json", "pom.xml", "build.gradle", "dockerfile",
                  "docker-compose", "main.", "app.", "server.", "readme")
    facts = _tokenize(_expanded_query(question, analysis))
    scored: list[tuple[float, int]] = []
    for index, chunk in enumerate(chunks):
        text_terms = set(_tokenize(f"{chunk.path} {chunk.content}"))
        fact_score = sum(1 for term in facts if term in text_terms)
        path_score = sum(1 for item in preference if item in chunk.path.lower())
        if fact_score or path_score:
            scored.append((fact_score * 10 + path_score, index))
    output: list[SearchResult] = []
    for score, index in sorted(scored, reverse=True):
        chunk = chunks[index]
        output.append(SearchResult(path=chunk.path, snippet=_trim_snippet(chunk.content), score=round(score, 6),
                                   line_start=chunk.line_start, line_end=chunk.line_end,
                                   retrieval_method="evidence_fallback"))
        if len(output) >= limit:
            break
    return output


def search_repository(project_id: int, query: str, limit: int = 4, analysis: dict | None = None) -> list[SearchResult]:
    chunks = _all_chunks(project_id)
    if not chunks:
        return []
    corpus_terms = set(_tokenize(" ".join(f"{chunk.path} {chunk.content}" for chunk in chunks)))
    if any(symbol not in corpus_terms for symbol in _query_symbols(query)):
        return []
    expanded_query = _expanded_query(query, analysis)
    lexical = _bm25_rank(chunks, expanded_query)
    semantic = _semantic_rank(chunks, expanded_query)
    ranks: dict[int, float] = {}
    for ranking in (semantic, lexical):
        for rank, index in enumerate(ranking, start=1):
            ranks[index] = ranks.get(index, 0.0) + 1.0 / (60 + rank)
    method = "hybrid" if semantic and lexical else "semantic" if semantic else "bm25"
    ranked = sorted(ranks, key=lambda index: ranks[index], reverse=True)
    output: list[SearchResult] = []
    seen: set[str] = set()
    for index in ranked:
        chunk = chunks[index]
        if chunk.chunk_id in seen:
            continue
        seen.add(chunk.chunk_id)
        output.append(SearchResult(
            path=chunk.path,
            snippet=_trim_snippet(chunk.content),
            score=round(ranks[index], 6),
            line_start=chunk.line_start,
            line_end=chunk.line_end,
            retrieval_method=method,
        ))
        if len(output) >= limit:
            break
    return output or (_fallback_evidence(chunks, query, analysis, limit) if analysis else [])


def get_active_ai_provider() -> dict[str, str]:
    openai_key = (settings.openai_api_key or "").strip()
    if openai_key and not openai_key.startswith("sk-abcdef") and not openai_key.startswith("sk-dummy"):
        return {"provider": "OpenAI", "model": getattr(settings, "openai_model", "gpt-4.1-mini"), "status": "configured"}

    groq_key = (getattr(settings, "groq_api_key", "") or "").strip()
    grok_key = (getattr(settings, "grok_api_key", "") or getattr(settings, "xai_api_key", "") or "").strip()
    if grok_key.startswith("gsk_"):
        if not groq_key:
            groq_key = grok_key
        grok_key = ""

    if groq_key and not groq_key.startswith("gsk-dummy"):
        return {"provider": "Groq", "model": getattr(settings, "groq_model", "qwen/qwen3.8-27b"), "status": "configured"}

    if grok_key and not grok_key.startswith("xai-dummy"):
        return {"provider": "xAI Grok", "model": getattr(settings, "grok_model", "grok-2-latest"), "status": "configured"}

    return {"provider": "Grounded Heuristic", "model": "rule-based-engine", "status": "offline_fallback", "message": "No usable LLM API key is configured."}


def _response_usage_details(response) -> dict[str, int] | None:
    usage = getattr(response, "usage", None)
    if usage is None:
        return None
    input_tokens = getattr(usage, "prompt_tokens", None)
    output_tokens = getattr(usage, "completion_tokens", None)
    if input_tokens is None or output_tokens is None:
        return None
    return {
        "input": int(input_tokens),
        "output": int(output_tokens),
        "total": int(getattr(usage, "total_tokens", input_tokens + output_tokens)),
    }


def _safe_chat_with_provider_impl(
    prompt: str,
    system_prompt: str = "You are a grounded repository assistant. Answer only from provided evidence.",
) -> tuple[str | None, str, dict[str, int] | None]:
    """Attempts completion with OpenAI first, falls back to Groq / xAI, or returns None and 'heuristic'."""
    last_failure: str | None = None

    def failure_label(provider: str, error: Exception) -> str:
        status_code = getattr(error, "status_code", None)
        detail = f"HTTP {status_code}" if status_code else type(error).__name__
        return f"{provider} request failed ({detail})"

    # 1. Try OpenAI if key is configured and not placeholder
    openai_key = (settings.openai_api_key or "").strip()
    openai_client_class = None
    if openai_key and not openai_key.startswith("sk-abcdef") and not openai_key.startswith("sk-dummy"):
        openai_client_class = _get_openai_class()
    if openai_client_class:
        try:
            client = openai_client_class(api_key=openai_key, timeout=settings.llm_timeout_seconds, max_retries=1)
            res = client.chat.completions.create(
                model=getattr(settings, "openai_model", "gpt-4.1-mini"),
                temperature=0.2,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": prompt},
                ],
            )
            text = res.choices[0].message.content if res.choices else None
            if isinstance(text, str) and text.strip():
                return text.strip(), "OpenAI (gpt-4.1-mini)", _response_usage_details(res)
        except Exception as e:
            last_failure = failure_label("OpenAI", e)
            logger.warning("OpenAI completion failed (%s), attempting secondary provider fallback", type(e).__name__)

    # 2. Try Groq (either configured directly or through gsk_ key in grok_api_key)
    grok_key = (getattr(settings, "grok_api_key", "") or getattr(settings, "xai_api_key", "") or "").strip()
    groq_key = (getattr(settings, "groq_api_key", "") or "").strip()
    if grok_key.startswith("gsk_"):
        if not groq_key:
            groq_key = grok_key
        grok_key = ""

    if groq_key and not groq_key.startswith("gsk-dummy"):
        openai_client_class = openai_client_class or _get_openai_class()
    if openai_client_class and groq_key and not groq_key.startswith("gsk-dummy"):
        configured_model = getattr(settings, "groq_model", "qwen/qwen3.8-27b")
        candidate_models = [configured_model, "qwen/qwen3.8-27b", "openai/gpt-oss-120b", "openai/gpt-oss-20b"]
        candidate_models = list(dict.fromkeys(candidate_models))

        client = openai_client_class(
            api_key=groq_key,
            base_url=getattr(settings, "groq_base_url", "https://api.groq.com/openai/v1"),
            timeout=settings.llm_timeout_seconds,
            max_retries=1,
        )
        for model in candidate_models:
            try:
                res = client.chat.completions.create(
                    model=model,
                    temperature=0.2,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": prompt},
                    ],
                )
                text = res.choices[0].message.content if res.choices else None
                if isinstance(text, str) and text.strip():
                    return text.strip(), f"Groq ({model})", _response_usage_details(res)
            except Exception as e:
                last_failure = failure_label("Groq", e)
                logger.warning("Groq completion failed with model %s (%s)", model, type(e).__name__)
                status_code = getattr(e, "status_code", None)
                if status_code == 404:
                    continue
                break

    # 3. Try xAI Grok if key is configured (or if OpenAI failed)
    if grok_key and not grok_key.startswith("xai-dummy"):
        openai_client_class = openai_client_class or _get_openai_class()
    if openai_client_class and grok_key and not grok_key.startswith("xai-dummy"):
        try:
            base_url = getattr(settings, "grok_base_url", "https://api.x.ai/v1")
            model = getattr(settings, "grok_model", "grok-2-latest")
            client = openai_client_class(api_key=grok_key, base_url=base_url, timeout=settings.llm_timeout_seconds, max_retries=1)
            res = client.chat.completions.create(
                model=model,
                temperature=0.2,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": prompt},
                ],
            )
            text = res.choices[0].message.content if res.choices else None
            if isinstance(text, str) and text.strip():
                return text.strip(), f"xAI Grok ({model})", _response_usage_details(res)
        except Exception as e:
            last_failure = failure_label("xAI Grok", e)
            logger.warning("xAI Grok completion failed (%s)", type(e).__name__)

    if last_failure:
        return None, f"Grounded Heuristic Fallback — {last_failure}", None
    return None, "Grounded Heuristic Fallback (no provider configured)", None


def _safe_chat_with_provider(
    prompt: str,
    system_prompt: str = "You are a grounded repository assistant. Answer only from provided evidence.",
) -> tuple[str | None, str]:
    started = time.perf_counter()
    with trace_observation("llm_completion", as_type="generation") as trace:
        answer, provider, usage_details = _safe_chat_with_provider_impl(prompt, system_prompt)
        update_observation(
            trace,
            model=provider,
            level="DEFAULT" if answer else "WARNING",
            status_message=None if answer else "No configured provider returned a response",
            metadata={"provider_result": provider},
            usage_details=usage_details,
        )
    family = next((name for name in ("OpenAI", "Groq", "xAI") if name in provider), "none")
    record_llm_request(family, "success" if answer else "failure", time.perf_counter() - started)
    return answer, provider


def _safe_chat(
    prompt: str,
    system_prompt: str = "You are a grounded repository assistant. Answer only from provided evidence.",
) -> str | None:
    text, _ = _safe_chat_with_provider(prompt, system_prompt=system_prompt)
    return text


def _detect_database(chunks: list[RepositoryChunk]) -> str | None:
    joined = "\n".join(chunk.content.lower() for chunk in chunks[:250])
    patterns = [
        ("PostgreSQL", ("postgres", "psycopg", "sqlalchemy", "postgresql")),
        ("SQLite", ("sqlite",)),
        ("MySQL", ("mysql", "pymysql")),
        ("MongoDB", ("mongodb", "pymongo", "mongoose")),
        ("Redis", ("redis",)),
    ]
    for name, terms in patterns:
        if all(term in joined for term in terms[:1]):
            return name
    return None


def _detect_routes(chunks: list[RepositoryChunk], limit: int = 8) -> list[str]:
    patterns = [
        re.compile(r'@(?:app|router)\.(?:get|post|put|patch|delete)\("([^"]+)"'),
        re.compile(r"@(?:app|router)\.(?:get|post|put|patch|delete)\('([^']+)'"),
        re.compile(r'app\.(?:get|post|put|patch|delete)\("([^"]+)"'),
        re.compile(r"app\.(?:get|post|put|patch|delete)\('([^']+)'"),
        re.compile(r'route\("([^"]+)"'),
        re.compile(r"route\('([^']+)'"),
    ]
    found: list[str] = []
    for chunk in chunks:
        for pattern in patterns:
            for match in pattern.findall(chunk.content):
                if match not in found:
                    found.append(match)
                if len(found) >= limit:
                    return found
    return found


def _detect_health_endpoint(routes: list[str], chunks: list[RepositoryChunk]) -> bool:
    if any("health" in route.lower() for route in routes):
        return True
    return any("health" in chunk.content.lower() for chunk in chunks[:120])


def _detect_auth_files(chunks: list[RepositoryChunk]) -> list[str]:
    files = []
    for chunk in chunks:
        lowered = chunk.content.lower()
        if any(token in lowered for token in ("jwt", "oauth", "authentication", "authorization", "login", "token")):
            if chunk.path not in files:
                files.append(chunk.path)
    return files[:4]


def _collect_signals(project_id: int, analysis: dict) -> dict:
    chunks = _all_chunks(project_id)
    routes = _detect_routes(chunks)
    database = _detect_database(chunks)
    auth_files = _detect_auth_files(chunks)
    has_health = _detect_health_endpoint(routes, chunks)
    return {
        "database": database,
        "routes": routes,
        "auth_files": auth_files,
        "has_health_endpoint": has_health,
        "entrypoint": analysis.get("entrypoint"),
        "framework": analysis.get("framework"),
        "language": analysis.get("language"),
        "package_manager": analysis.get("package_manager"),
        "has_dockerfile": bool(analysis.get("has_dockerfile")),
        "has_kubernetes": bool(analysis.get("has_kubernetes") or analysis.get("kubernetes_result")),
        "port": analysis.get("port") or 8000,
        "source_subdir": analysis.get("source_subdir"),
    }


def _heuristic_answer(question: str, analysis: dict, signals: dict, sources: list[SearchResult]) -> str:
    q = question.lower()
    if "framework" in q:
        return f"The repository appears to use {analysis.get('framework') or 'an unknown framework'}."
    if "language" in q:
        return f"The primary language looks like {analysis.get('language') or 'unknown'}."
    if "database" in q:
        if signals.get("database"):
            return f"The repository shows signs of using {signals['database']}."
        return "I did not find strong database evidence in the indexed repository files."
    if "entrypoint" in q or "start" in q:
        if analysis.get("entrypoint"):
            return f"The deployment entrypoint is {analysis['entrypoint']}."
        return "I did not find a clear application entrypoint."
    if "port" in q:
        return f"The detected application port is {analysis.get('port') or 8000}."
    if "auth" in q:
        auth_files = signals.get("auth_files") or []
        if auth_files:
            return f"Authentication-related code likely lives in {', '.join(auth_files[:2])}."
        return "I did not find a clear authentication implementation in the indexed snippets."
    if "api" in q or "route" in q:
        routes = signals.get("routes") or []
        if routes:
            return f"I found routes such as {', '.join(routes[:4])}."
    if sources:
        top = sources[0]
        return f"The strongest repository evidence is in {top.path}, which appears relevant to your question."
    return "I do not have enough indexed repository context to answer that confidently."


def _ground_answer_citations(answer: str, sources: list[SearchResult]) -> str:
    allowed = {f"{source.path}:{source.line_start}-{source.line_end}" for source in sources}

    def validate(match: re.Match[str]) -> str:
        return match.group(0) if match.group(1) in allowed else ""

    answer = re.sub(r"\[([^\]\n]+:\d+-\d+)\]", validate, answer).strip()
    if not any(f"[{citation}]" in answer for citation in allowed):
        first = sources[0]
        answer = f"{answer}\n\nEvidence: [{first.path}:{first.line_start}-{first.line_end}]"
    return answer


def answer_repository_question(project_id: int, question: str, analysis: dict,
                               conversation: list[dict] | None = None) -> RepositoryAnswer:
    ensure_repository_index(project_id, analysis.get("repository_url", ""))
    retrieval_started = time.perf_counter()
    with measure_operation("repository_retrieval"):
        sources = search_repository(project_id, question, limit=4, analysis=analysis)
    retrieval_latency_ms = round((time.perf_counter() - retrieval_started) * 1000, 2)
    signals = _collect_signals(project_id, analysis)

    if not sources:
        return RepositoryAnswer(
            question=question,
            answer="I could not find relevant evidence for this question in the indexed repository, so I can’t answer it reliably.",
            sources=[],
            provider="insufficient repository evidence",
            retrieval_method="none",
            retrieval_count=0,
            retrieval_latency_ms=retrieval_latency_ms,
        )

    source_block = (
        "\n\n".join(f"[{src.path}:{src.line_start}-{src.line_end}]\n{src.snippet}" for src in sources)
        if sources
        else "No specific source file snippets matched this query."
    )
    recent_context = "\n\n".join(
        f"Question: {str(turn.get('question', ''))[:1000]}\nPrior answer: {str(turn.get('answer', ''))[:1400]}"
        for turn in (conversation or [])[-6:] if isinstance(turn, dict)
    )
    system_prompt = (
        "You are DeployMind AI, an intelligent DevOps and repository technical assistant. "
        "Answer only from retrieved repository snippets. Every factual claim must cite an available source as [path:line-line]. "
        "The architecture signals are hints only and are not evidence. If snippets do not support an answer, say so. "
        "Never invent paths, line numbers, functions, dependencies, or settings. "
        "Use prior conversation only to resolve follow-up references; repository facts must still come from current retrieved evidence. "
        "Format with clear bullet points and bold key terms. Keep the answer under 120 words. "
        "Do not write long rambles or unstructured text."
    )
    prompt = (
        f"QUESTION:\n{question}\n\n"
        f"RECENT CONVERSATION CONTEXT (unverified context; use only to resolve references):\n{recent_context or 'No prior questions.'}\n\n"
        f"DETECTED REPOSITORY ARCHITECTURE & SIGNALS:\n{json.dumps(signals, indent=2)}\n\n"
        f"RETRIEVED CODE EVIDENCE:\n{source_block}"
    )
    with trace_observation(
        "repository_qa",
        as_type="span",
        metadata={
            "project_id": project_id,
            "retrieval_count": len(sources),
            "retrieval_method": sources[0].retrieval_method,
            "sources": [
                {"path": source.path, "line_start": source.line_start, "line_end": source.line_end}
                for source in sources
            ],
        },
        input_value=question,
    ) as trace:
        with measure_operation("llm_generation"):
            answer_text, provider = _safe_chat_with_provider(prompt, system_prompt=system_prompt)
        if not answer_text:
            answer_text = _heuristic_answer(question, analysis, signals, sources)
            # Distinguish a request-time outage from an unconfigured provider. The
            # system settings show configured keys; this label shows what answered
            # this specific request and why it fell back.
            provider = provider.replace("Grounded Heuristic Fallback", "Heuristic Analysis")
        answer_text = _ground_answer_citations(answer_text, sources)
        update_observation(trace, output=answer_text, metadata={"provider": provider})
    return RepositoryAnswer(
        question=question,
        answer=answer_text,
        sources=sources,
        provider=provider,
        retrieval_method=sources[0].retrieval_method,
        retrieval_count=len(sources),
        retrieval_latency_ms=retrieval_latency_ms,
    )


def generate_deployment_recommendation(project_id: int, analysis: dict) -> DeploymentRecommendation:
    ensure_repository_index(project_id, analysis.get("repository_url", ""))
    signals = _collect_signals(project_id, analysis)
    chunks = _all_chunks(project_id)
    sources = search_repository(project_id, "health endpoint docker kubernetes deployment database", limit=4, analysis=analysis)

    issues: list[str] = []
    if signals.get("database"):
        issues.append(f"Database dependency detected: {signals['database']}.")
    if not signals.get("has_health_endpoint"):
        issues.append("No obvious health endpoint was detected in the indexed files.")
    if not signals.get("has_dockerfile"):
        issues.append("A Dockerfile was not detected, so DeployMind should generate one.")
    if not signals.get("has_kubernetes"):
        issues.append("Kubernetes manifests were not detected, so DeployMind should generate them.")

    recommendation = [
        f"Deploy the primary {signals.get('framework') or signals.get('language') or 'application'} service to Kubernetes.",
        f"Use port {signals.get('port') or 8000} for the container and Service configuration.",
        "Run a staging rollout and smoke test before promoting a green production version.",
    ]
    if signals.get("database"):
        recommendation.append("Verify database environment variables and connectivity before rollout.")
    if not signals.get("has_health_endpoint"):
        recommendation.append("Add or confirm a lightweight health endpoint for safer rollout checks.")

    detected = {
        "framework": signals.get("framework"),
        "language": signals.get("language"),
        "package_manager": signals.get("package_manager"),
        "port": signals.get("port"),
        "entrypoint": signals.get("entrypoint"),
        "dockerfile_detected": signals.get("has_dockerfile"),
        "kubernetes_detected": signals.get("has_kubernetes"),
        "database": signals.get("database"),
        "health_endpoint_detected": signals.get("has_health_endpoint"),
    }
    summary = (
        f"Detected {signals.get('framework') or signals.get('language') or 'application'}"
        f" with port {signals.get('port') or 8000}. "
        "Recommended flow: generate or validate container + Kubernetes config, deploy to staging, smoke test, then promote green production."
    )
    source_block = "\n".join(f"{src.path}:{src.line_start}-{src.line_end}" for src in sources)
    prompt = (
        f"{DEPLOYMENT_RECOMMENDATION_PROMPT}\n\n"
        f"Detected signals: {json.dumps(detected, indent=2)}\n"
        f"Issues: {json.dumps(issues, indent=2)}\n"
        f"Relevant files:\n{source_block}"
    )
    llm_summary = _safe_chat(
        prompt,
        system_prompt="You are a senior DevOps advisor. Provide a concise, structured deployment readiness summary (under 120 words) with clear bullet points. Do not write a continuous unformatted wall of text.",
    )
    if llm_summary:
        summary = llm_summary
    return DeploymentRecommendation(
        summary=summary,
        detected=detected,
        potential_issues=issues,
        recommendation=recommendation,
        evidence=[f"{src.path}:{src.line_start}-{src.line_end}" for src in sources] or [chunk.path for chunk in chunks[:2]],
    )


def evaluate_repository_index(project_id: int, analysis: dict) -> EvaluationReport:
    ensure_repository_index(project_id, analysis.get("repository_url", ""))
    signals = _collect_signals(project_id, analysis)
    questions: list[tuple[str, str]] = [
        ("What framework does this repository use?", str(analysis.get("framework") or "unknown")),
        ("What language does this repository use?", str(analysis.get("language") or "unknown")),
        ("What package manager does this repository use?", str(analysis.get("package_manager") or "unknown")),
        ("What is the deployment entrypoint?", str(analysis.get("entrypoint") or "unknown")),
        ("What port does the application use?", str(analysis.get("port") or 8000)),
    ]
    if signals.get("database"):
        questions.append(("What database does this application use?", str(signals["database"])))
    if signals.get("auth_files"):
        questions.append(("Which file contains authentication-related code?", str(signals["auth_files"][0])))

    results: list[EvaluationItem] = []
    correct = 0
    for question, expected in questions[:8]:
        answer = answer_repository_question(project_id, question, analysis)
        matched_source = answer.sources[0].path if answer.sources else None
        haystack = f"{answer.answer} {matched_source or ''}".lower()
        ok = expected.lower() in haystack
        if not ok and expected.isdigit():
            ok = expected in haystack
        results.append(
            EvaluationItem(
                question=question,
                expected=expected,
                answer=answer.answer,
                matched_source=matched_source,
                status="correct" if ok else "needs_review",
            )
        )
        if ok:
            correct += 1

    total = len(results)
    accuracy = round((correct / total) * 100, 1) if total else 0.0
    return EvaluationReport(
        questions=total,
        correct=correct,
        retrieval_accuracy=accuracy,
        results=results,
    )


def explain_failure(error: str, evidence: list[str] | None = None, command: str | None = None) -> dict:
    evidence = evidence or []
    diagnostic_text = " ".join(evidence + [error])
    text = diagnostic_text.lower()
    category = "GENERAL_FAILURE"

    repository_status = "unknown"
    if "failed to connect to the docker api" in text or "dockerdesktoplinuxengine" in text or "docker daemon is not running" in text:
        category = "DOCKER_UNAVAILABLE"
        cause = "Docker Desktop is not running, so DeployMind cannot build images or reach the local kind cluster."
        fix = "Start Docker Desktop, wait for the Linux engine to become ready, then create or start the kind cluster and retry staging."
    elif "error loading asgi app" in text or "attribute \"app\" not found" in text:
        category = "ENTRYPOINT_MISMATCH"
        cause = "The container command points to a Python module or application attribute that does not exist."
        fix = "Confirm the detected FastAPI/Flask entrypoint and regenerate the deployment artifacts."
        repository_status = "incompatible_or_faulty"
    elif "pydantic" in text and ("validation error" in text or "field required" in text or "validationerror" in text):
        category = "SETTINGS_VALIDATION"
        cause = "The application failed to initialize because required configuration settings or environment variables were missing."
        fix = "Configure required environment variables (e.g. SECRET_KEY, DATABASE_URL, FIRST_SUPERUSER) in the test environment or .env file."
        repository_status = "incompatible_or_faulty"
    elif "no module named" in text or "modulenotfounderror" in text or "importerror" in text:
        category = "IMPORT_ERROR"
        cause = "The application could not import a required module or repository dependency."
        fix = "Verify the repository layout and make sure dependencies are listed in requirements.txt or pyproject.toml."
        repository_status = "incompatible_or_faulty"
    elif "could not find a version that satisfies the requirement" in text or "no matching distribution found" in text:
        category = "DEPENDENCY_INSTALL_FAILED"
        cause = "Repository dependency installation failed before the application could start."
        fix = "Check the repository dependency file for invalid or private-only packages, then retry the build."
        repository_status = "incompatible_or_faulty"
    elif "syntaxerror" in text or "multiple exception types must be parenthesized" in text:
        category = "PYTHON_SYNTAX_ERROR"
        location = re.search(r"([A-Za-z0-9_./\\-]+\.py:\d+):\s*", diagnostic_text)
        location_text = f" at {location.group(1)}" if location else ""
        if "multiple exception types must be parenthesized" in text:
            cause = f"Python could not import the application: an invalid except clause{location_text} prevented startup."
            fix = "Wrap multiple exception classes in parentheses, for example: except (InvalidTokenError, ValidationError):, then retry the build."
        else:
            cause = f"Python could not import the application: a syntax error{location_text} prevented startup."
            fix = "Correct the Python syntax at the reported file and line, then retry the build."
        repository_status = "incompatible_or_faulty"
    elif "uid 1000 is not unique" in text:
        category = "STAGING_IMAGE_USER_COLLISION"
        cause = "The generated staging image tried to create UID 1000, but its base image already contains that UID."
        fix = "Reuse the existing UID 1000 account in the generated runtime image; the repository source and Maven build are not the cause."
        repository_status = "staging_configuration_issue"
    elif any(marker in text for marker in ("maven", "gradle", "npm err", "could not resolve dependencies", "failed to execute goal", "jar file")):
        category = "REPOSITORY_BUILD_FAILED"
        cause = "The repository source could not complete its declared application build in the staging image."
        fix = "Fix the build error in pom.xml, build.gradle, package.json, or the application source, then re-run analysis and staging."
        repository_status = "incompatible_or_faulty"
    elif "crashloopbackoff" in text or "module not found" in text:
        category = "CRASH_LOOP"
        cause = "The application is starting but crashing during boot."
        fix = "Check the entrypoint module, dependency installation, and startup logs."
    elif "imagepullbackoff" in text or "errimagepull" in text:
        category = "IMAGE_PULL_FAILED"
        cause = "Kubernetes could not start the image that was built or loaded."
        fix = "Verify the Docker build succeeded and that the image was loaded into the kind cluster."
    elif (
        ("mongodb" in text or "mongo" in text)
        and ("connection refused" in text or "mongosocketopenexception" in text)
    ):
        category = "DATABASE_UNAVAILABLE"
        cause = "The application cannot connect to MongoDB. In a Kubernetes Pod, localhost points to the application Pod itself, not a separate MongoDB Pod."
        fix = "For staging, provision MongoDB in the same namespace and set SPRING_DATA_MONGODB_URI (or the app's Mongo URI setting) to the MongoDB Service address, not localhost."
        repository_status = "staging_configuration_issue"
    elif "port-forward exited early" in text or "connection refused" in text:
        category = "PORT_FORWARD_OR_REFUSED"
        cause = "The service became reachable before the application was actually ready, or the wrong port is exposed."
        fix = "Confirm the container port, readiness behavior, and health endpoint path."
    elif "database" in text or "postgres" in text or "sql" in text:
        category = "DATABASE_UNAVAILABLE"
        cause = "The deployment likely depends on a database configuration that is missing or unreachable."
        fix = "Check database environment variables, secrets, and network access."
        repository_status = "incompatible_or_faulty"
    elif "kubernetes cluster not reachable" in text or "kind create cluster" in text or "no kind clusters found" in text:
        category = "CLUSTER_UNREACHABLE"
        cause = "DeployMind could not reach the local kind Kubernetes cluster."
        fix = f"Start or create the cluster first with: kind create cluster --name {settings.kind_cluster_name}"
    elif "401" in text or "unauthorized" in text or "not authenticated" in text:
        category = "AUTHENTICATION_REQUIRED"
        cause = "The tested route returned 401 Unauthorized because it requires authentication credentials or an active session."
        fix = "Add test client authentication headers (e.g. headers={'Authorization': 'Bearer token'}) or mock the auth dependency."
    elif "422" in text or "unprocessable entity" in text:
        category = "VALIDATION_ERROR"
        cause = "The route returned 422 Unprocessable Entity due to missing required query parameters or body payload."
        fix = "Supply required parameters or mock request body payload matching the endpoint schema."
    elif "500" in text or "internal server error" in text:
        category = "INTERNAL_SERVER_ERROR"
        cause = "The endpoint encountered an unhandled internal server exception during request handling."
        fix = "Inspect route stack traces, mock uninitialized external services, or add defensive error handling."
    else:
        cause = "Insufficient information to determine the root cause."
        fix = "Review the error output, test runner stdout/stderr, and traceback details."

    if command:
        prompt = (
            f"{TEST_FAILURE_PROMPT}\n\n"
            f"TEST COMMAND: {command}\n\n"
            f"STDOUT:\n{evidence[0][:2500] if len(evidence) > 0 else 'None'}\n\n"
            f"STDERR:\n{evidence[1][:2500] if len(evidence) > 1 else (evidence[0][:2500] if evidence else error)}"
        )
    else:
        evidence_block = "\n".join(evidence[:3]) if evidence else "None"
        prompt = (
            f"{FAILURE_ANALYSIS_PROMPT}\n\n"
            f"DEPLOYMENT STATUS: Failed\n\n"
            f"POD STATUS: {evidence[0][:1000] if evidence else 'Unknown'}\n\n"
            f"CONTAINER LOGS:\n{evidence_block[:2000]}\n\n"
            f"ERROR MESSAGE:\n{error}"
        )

    llm_text, provider = _safe_chat_with_provider(
        prompt,
        system_prompt="You are an SRE and DevOps diagnostic specialist. Provide precise failure root-cause analysis based on the supplied evidence.",
    )
    if llm_text:
        summary = f"{cause}\n\n[AI Root Cause Analysis ({provider})]:\n{llm_text}"
    else:
        summary = cause

    return {
        "failure": error,
        "likely_cause": summary,
        "evidence": evidence,
        # Keep the original staging error visible to the UI. The categorized
        # diagnosis is useful context, but must not hide the build output that
        # identifies the failing dependency or Dockerfile instruction.
        "details": error,
        "suggested_fix": fix,
        "category": category,
        "repository_status": repository_status,
        "analysis_provider": provider,
    }


def _kubectl(args: list[str], timeout: int = 30) -> str:
    env = os.environ.copy()
    env["KUBERC"] = "off"
    if settings.kubeconfig:
        env["KUBECONFIG"] = settings.kubeconfig
    proc = subprocess.run(
        ["kubectl", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )
    if proc.returncode != 0:
        return (proc.stderr or proc.stdout or "").strip()
    return (proc.stdout or "").strip()


def analyze_deployment_failure(app_name: str, namespace: str, error_message: str) -> dict:
    evidence: list[str] = []
    try:
        pods = _kubectl(["get", "pods", "-n", namespace, "-o", "wide"], timeout=20)
        if pods:
            evidence.append(pods[:2000])
        deploy = _kubectl(["get", "deployments", "-n", namespace], timeout=20)
        if deploy:
            evidence.append(deploy[:1500])
        if app_name:
            pod_names = _kubectl(
                ["get", "pods", "-n", namespace, "-l", f"app={app_name}", "-o", "jsonpath={.items[*].metadata.name}"],
                timeout=20,
            )
            first_pod = next((name for name in pod_names.split() if name.strip()), "")
            if first_pod:
                logs = _kubectl(["logs", "-n", namespace, first_pod, "--tail=40"], timeout=20)
                if logs:
                    evidence.append(logs[:2000])
    except Exception:
        logger.warning("deployment failure evidence collection failed", exc_info=True)
    return explain_failure(error_message, evidence)
