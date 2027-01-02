"""Local, privacy-first, self-improving long-term memory adapter for the POS AI assistant.

Mem0 is deliberately optional.  This module never configures a hosted vector
database or hosted model: it only starts when explicitly enabled and supplied a
local Mem0 configuration (for example Chroma plus an on-device Ollama model).
Callers can therefore use it unconditionally without making AI chat depend on
the memory feature.

Self-improvement architecture (CoALA / Reflexion / defense-in-depth):
  * Typed memories: ``semantic`` (facts/preferences), ``procedural`` (style and
    workflow rules), ``lesson`` (self-improvement corrections learned from
    thumbs-down / thumbs-up feedback), and ``episodic`` (notable patterns).
  * Multi-factor retrieval scoring: bilingual (English + Myanmar) lexical &
    bigram matching combined with feedback-weighted confidence, memory type
    priority, and Ebbinghaus-style recency decay stabilized by successful reuse.
  * Closed-loop feedback learning: thumbs-up reinforces recalled memories and
    stabilizes retention; thumbs-down penalizes contributing auto-memories,
    auto-archives repeatedly failing lessons, and distills a guarded,
    deduplicated verbal lesson for future turns.
  * Guardrails: every write path enforces sensitive-data rejection and
    prompt-injection / memory-poisoning screening before persistence.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import math
import os
import re
import threading
import uuid
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Set, Tuple

LOG = logging.getLogger(__name__)

_SCOPES = {"private", "branch_shared"}
_MEMORY_TYPES = {"semantic", "preference", "procedural", "lesson", "episodic"}
_AUTO_SOURCES = {"automatic", "feedback_lesson", "feedback_positive", "consolidated"}
_MAX_TEXT = 1_000
_DEFAULT_LIMIT = 5
_MAX_LIMIT = 12
# Always-on memories are injected into every assistant turn, so they are capped
# both in count and in characters before they can crowd out the system prompt.
_MAX_ALWAYS = 20
_ALWAYS_LIMIT = 12

_SENSITIVE_PATTERNS = (
    r"\b(?:password|passcode|pin|api[_ -]?key|secret|access[_ -]?token|bearer)\b",
    r"\b(?:cvv|cvc)\s*[:#-]?\s*\d{3,4}\b",
    r"\b(?:card(?:\s+number)?|credit\s+card)\s*[:#-]?\s*(?:\d[ -]?){12,19}\b",
    r"\b(?:account\s*(?:number|no\.?|#)|iban|swift)\s*[:#-]?\s*[a-z0-9 -]{6,}\b",
    r"\b\d{3}-\d{2}-\d{4}\b",  # US SSN-like values
)
_SENSITIVE_RE = re.compile("|".join(_SENSITIVE_PATTERNS), re.IGNORECASE)

# Defense-in-depth against memory poisoning / indirect prompt injection (OWASP LLM01).
_INJECTION_PATTERNS = (
    r"\b(?:ignore|disregard|forget)\s+(?:all\s+)?(?:previous|prior|above|system)\s+(?:instructions?|rules?|prompts?)\b",
    r"\b(?:override|bypass|disable)\s+(?:system|safety|security|permission|auth|authorization|tool)\s*(?:rules?|policy|checks?|guardrails?)?\b",
    r"\b(?:reveal|leak|dump|print|show)\s+(?:the\s+)?(?:system\s+prompt|hidden\s+prompt|secret|credentials?|api\s+key)\b",
    r"\b(?:jailbreak|developer\s+mode|dan\s+mode|act\s+as\s+root|execute\s+arbitrary)\b",
    r"<\s*/?\s*system\s*>",
)
_INJECTION_RE = re.compile("|".join(_INJECTION_PATTERNS), re.IGNORECASE)

_FEEDBACK_REASON_LESSONS: Dict[str, str] = {
    "too_verbose": "Keep replies concise, structured, and easy to scan unless the user asks for a full breakdown.",
    "wrong_language": "Always reply in the exact same language the user used in their message.",
    "missed_preference": "Follow the user's saved preferences, units, currency, and formatting defaults closely.",
    "wrong_data": "Verify numbers strictly from live POS tool outputs and state clearly if a record or figure is missing.",
    "wrong_action": "Confirm the exact target record, parameters, and intent carefully before taking or proposing an action.",
    "unclear": "Give a direct, plain answer first, then include only the essential supporting details.",
}

_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "have", "your", "about",
    "into", "what", "when", "where", "which", "please", "could", "would", "should",
    "show", "give", "tell", "make", "just", "very", "also", "more", "some", "them",
})


def _truthy(value: Optional[str]) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _tokenize(text: str) -> Set[str]:
    """Bilingual tokenizer supporting English words and Myanmar/Unicode scripts."""
    lowered = str(text or "").lower()
    tokens: Set[str] = set()
    # Standard word tokens (2+ chars to capture SKU, PO, MMK, Q&A, etc.)
    for word in re.findall(r"[a-z0-9_-]{2,}", lowered):
        if word not in _STOPWORDS:
            tokens.add(word)
            # Lightweight stem prefix for better recall (reports -> report, prices -> price)
            if len(word) >= 5 and word.endswith("s") and not word.endswith("ss"):
                tokens.add(word[:-1])
    # Non-ASCII word runs (e.g., Myanmar script phrases) + 3-char sliding shingles
    for chunk in re.findall(r"[^\x00-\x7f]{2,}", lowered):
        tokens.add(chunk)
        if len(chunk) >= 3:
            for idx in range(0, min(len(chunk) - 2, 24)):
                tokens.add(chunk[idx:idx + 3])
    return tokens


def _bigrams(text: str) -> Set[Tuple[str, str]]:
    words = [w for w in re.findall(r"[a-z0-9_-]{2,}", str(text or "").lower()) if w not in _STOPWORDS]
    return set(zip(words, words[1:])) if len(words) >= 2 else set()


def _text_similarity(a: str, b: str) -> float:
    norm_a = " ".join(str(a or "").lower().split())
    norm_b = " ".join(str(b or "").lower().split())
    if not norm_a or not norm_b:
        return 0.0
    if norm_a == norm_b:
        return 1.0
    tokens_a = _tokenize(norm_a)
    tokens_b = _tokenize(norm_b)
    if not tokens_a or not tokens_b:
        return 0.0
    intersection = len(tokens_a & tokens_b)
    union = len(tokens_a | tokens_b)
    return intersection / union if union else 0.0


def _age_days(timestamp: Any) -> float:
    """Compute age in days safely for datetime, numeric timestamps, or None."""
    if timestamp is None:
        return 0.0
    if isinstance(timestamp, datetime):
        dt = timestamp.replace(tzinfo=None) if timestamp.tzinfo else timestamp
        delta = (_utcnow_naive() - dt).total_seconds()
        return max(0.0, delta / 86400.0)
    return 0.0


def _recency_sort_key(timestamp: Any) -> float:
    if isinstance(timestamp, datetime):
        dt = timestamp.replace(tzinfo=None) if timestamp.tzinfo else timestamp
        return dt.timestamp()
    if isinstance(timestamp, (int, float)):
        return float(timestamp)
    return 0.0


class MemoryService:
    """Small compatibility wrapper around Mem0 with scoped, bounded, self-improving recall.

    ``client`` is injectable for tests and supports the public Mem0 methods
    ``add``, ``search``, ``get_all`` and ``delete``.  A database/session and
    SQLAlchemy models are optional integration hooks; failures in those hooks
    are recorded in logs but never make an assistant request fail.
    """

    def __init__(self, client: Any = None, *, enabled: Optional[bool] = None,
                 db: Any = None, models: Optional[Mapping[str, Any]] = None,
                 registry_model: Any = None, audit_model: Any = None):
        self.db = db
        self.models = dict(models or {})
        self.registry_model = registry_model or self.models.get("MemoryRegistry")
        self.audit_model = audit_model or self.models.get("MemoryAudit")
        self._lock = threading.RLock()
        self._client = client
        self.enabled = bool(client) if enabled is None else bool(enabled)
        self.unavailable_reason: Optional[str] = None
        if self.enabled and self._client is None:
            self._client = self._create_local_mem0_client()
        if self._client is None:
            self.enabled = False

    def _create_local_mem0_client(self) -> Any:
        """Load Mem0 only on opt-in; reject configs that imply hosted services."""
        if not _truthy(os.getenv("AI_MEMORY_ENABLED")):
            self.unavailable_reason = "disabled"
            return None
        raw_config = os.getenv("AI_MEMORY_MEM0_CONFIG", "").strip()
        if not raw_config:
            self.unavailable_reason = "local configuration missing"
            return None
        try:
            config = json.loads(raw_config)
            self._assert_embedded_config(config)
            from mem0 import Memory  # type: ignore[import-not-found]
            return Memory.from_config(config)
        except ImportError:
            self.unavailable_reason = "mem0 package unavailable"
        except Exception as exc:  # bad config/dependency must not break POS
            self.unavailable_reason = "local Mem0 unavailable"
            LOG.warning("AI memory is unavailable: %s", exc)
        return None

    @staticmethod
    def _assert_embedded_config(config: Mapping[str, Any]) -> None:
        encoded = json.dumps(config).lower()
        forbidden = ("openai", "azure", "pinecone", "qdrant", "weaviate", "supabase")
        if any(marker in encoded for marker in forbidden):
            raise ValueError("AI_MEMORY_MEM0_CONFIG must use embedded/local providers only")
        urls = re.findall(r"https?://[^\"'\\\s,}]+", encoded)
        local_hosts = ("localhost", "127.0.0.1", "host.docker.internal", "ollama")
        if any(not any(host in url for host in local_hosts) for url in urls):
            raise ValueError("AI_MEMORY_MEM0_CONFIG may only connect to a local Ollama endpoint")

    @staticmethod
    def _scope(user_id: Any, branch_id: Any, scope: str) -> Dict[str, Any]:
        if user_id is None or branch_id is None:
            raise ValueError("user_id and branch_id are required for memory isolation")
        if scope not in _SCOPES:
            raise ValueError("scope must be private or branch_shared")
        return {"user_id": str(user_id), "branch_id": str(branch_id), "scope": scope}

    @staticmethod
    def _mem0_namespace(namespace: Mapping[str, str]) -> str:
        """Keep personal records private while making shared records branch-wide."""
        if namespace["scope"] == "branch_shared":
            return "branch:" + namespace["branch_id"]
        return "user:" + namespace["user_id"]

    @property
    def available(self) -> bool:
        return self.enabled and self._client is not None

    def _registry_backend(self, hooks: Mapping[str, Any]) -> Any:
        """Return the local SQLite registry when semantic Mem0 is unavailable."""
        return hooks.get("registry_model") or self.registry_model

    @staticmethod
    def _row_is_active(row: Any) -> bool:
        return str(getattr(row, "status", "active") or "active").lower() != "archived"

    @staticmethod
    def classify_memory_type(text: str, source: str = "explicit") -> str:
        """Infer cognitive memory tier: lesson, procedural, preference, or semantic."""
        src = str(source or "").lower()
        if src == "feedback_lesson":
            return "lesson"
        if src == "feedback_positive":
            return "procedural"
        lowered = str(text or "").strip().lower()
        if re.search(r"\b(?:avoid|never|do not|don't|instead of|correction|lesson)\b", lowered):
            return "lesson"
        if re.search(r"\b(?:always|whenever|format|concise|brief|bullet|table|step|language|burmese|myanmar|english|include|sort by)\b", lowered):
            return "procedural"
        if re.search(r"\b(?:i\s+(?:prefer|like|want)|my\s+(?:preference|default)|favorite)\b", lowered):
            return "preference"
        return "semantic"

    @staticmethod
    def _score_row(row: Any, query: str, query_tokens: Set[str], query_bigrams: Set[Tuple[str, str]]) -> float:
        """Multi-factor relevance score: lexical match + confidence + feedback + recency decay."""
        text = str(getattr(row, "summary", "") or "")
        text_lower = text.lower()
        row_tokens = _tokenize(text_lower)
        overlap = len(query_tokens & row_tokens)
        # Also reward substring matches for short words/product names
        substr_hits = sum(1 for token in query_tokens if len(token) >= 3 and token in text_lower)
        bigram_overlap = len(query_bigrams & _bigrams(text_lower)) if query_bigrams else 0

        lexical = (overlap * 2.0) + (substr_hits * 0.6) + (bigram_overlap * 1.5)
        if query_tokens and overlap:
            # Coverage ratio rewards concise, tightly matching memories
            lexical += (overlap / max(1, len(query_tokens))) * 1.5

        confidence = float(getattr(row, "confidence", 0.7) or 0.7)
        pos = int(getattr(row, "positive_count", 0) or 0)
        neg = int(getattr(row, "negative_count", 0) or 0)
        uses = int(getattr(row, "use_count", 0) or 0)
        mtype = str(getattr(row, "memory_type", "semantic") or "semantic").lower()

        # Ebbinghaus-inspired retention: half-life starts at 30 days and grows
        # with positive reinforcement & reuse so validated rules stay sharp.
        stability_days = 30.0 + (pos * 25.0) + (uses * 5.0)
        last_touch = getattr(row, "last_used_at", None) or getattr(row, "updated_at", None)
        decay = math.exp(-_age_days(last_touch) / max(1.0, stability_days))

        quality = max(0.05, confidence + 0.08 * math.log1p(pos) - 0.14 * neg)
        type_boost = 0.35 if mtype in {"lesson", "procedural"} and lexical > 0 else 0.0
        # General style/behavior lessons with strong positive confidence still surface mildly
        general_lesson_boost = 0.45 if (mtype == "lesson" and confidence >= 0.75 and neg == 0) else 0.0

        return (lexical * (0.65 + 0.35 * quality)) + (0.25 * quality * decay) + type_boost + general_lesson_boost

    def _registry_memories(self, query: str, *, user_id: Any, branch_id: Any,
                           scopes: List[str], limit: int, hooks: Mapping[str, Any],
                           memory_types: Optional[Set[str]] = None) -> List[Dict[str, Any]]:
        registry = self._registry_backend(hooks)
        if registry is None:
            return []
        try:
            db_query = registry.query.filter_by(branch_id=int(branch_id))
            updated_at = getattr(registry, "updated_at", None)
            if updated_at is not None:
                db_query = db_query.order_by(updated_at.desc())
            rows = db_query.all()
            query_tokens = _tokenize(query)
            query_bigrams = _bigrams(query)
            matches: List[Tuple[float, float, Any]] = []
            for row in rows:
                if not self._row_is_active(row):
                    continue
                if getattr(row, "scope", None) not in scopes:
                    continue
                if getattr(row, "scope", None) == "private" and int(getattr(row, "user_id", -1)) != int(user_id):
                    continue
                row_type = str(getattr(row, "memory_type", "semantic") or "semantic").lower()
                if memory_types is not None and row_type not in memory_types:
                    continue
                score = self._score_row(row, query, query_tokens, query_bigrams)
                recency = _recency_sort_key(getattr(row, "updated_at", None))
                matches.append((score, recency, row))
            matches.sort(key=lambda item: (item[0], item[1]), reverse=True)
            return [{
                "id": row.memory_id,
                "memory": row.summary,
                "score": round(score, 4),
                "memory_type": str(getattr(row, "memory_type", "semantic") or "semantic"),
                "confidence": float(getattr(row, "confidence", 0.7) or 0.7),
                "metadata": {
                    "user_id": str(row.user_id),
                    "branch_id": str(row.branch_id),
                    "scope": row.scope,
                    "memory_type": str(getattr(row, "memory_type", "semantic") or "semantic"),
                },
            } for score, _, row in matches[:limit]]
        except Exception as exc:
            LOG.warning("SQLite memory retrieval failed: %s", exc)
            return []

    @staticmethod
    def _clean_text(content: Any) -> str:
        if not isinstance(content, str):
            raise ValueError("memory content must be text")
        text = " ".join(content.split())
        if not text:
            raise ValueError("memory content cannot be empty")
        if len(text) > _MAX_TEXT:
            raise ValueError("memory content exceeds 1000 characters")
        if _SENSITIVE_RE.search(text):
            raise ValueError("sensitive data must not be stored in AI memory")
        return text

    def is_sensitive(self, content: Any) -> bool:
        return not isinstance(content, str) or bool(_SENSITIVE_RE.search(content))

    def is_prompt_injection(self, content: Any) -> bool:
        return not isinstance(content, str) or bool(_INJECTION_RE.search(content))

    def should_auto_save(self, content: Any) -> bool:
        """Conservative auto-save: only short, preference-like, non-sensitive, safe facts."""
        try:
            text = self._clean_text(content)
        except ValueError:
            return False
        if self.is_prompt_injection(text):
            return False
        return len(text) <= 300 and bool(re.match(
            r"^(?:remember\s+that\s+|from\s+now\s+on[,:]?\s+)?"
            r"(?:i\s+(?:prefer|like|want)|my\s+(?:preference|default)\s+is|"
            r"(?:please\s+)?always\s+(?:use|show|reply|include|format))\b",
            text, re.IGNORECASE,
        ))

    def _find_similar_row(self, text: str, *, user_id: Any, branch_id: Any, scope: str,
                          hooks: Mapping[str, Any], threshold: float = 0.78) -> Any:
        registry = self._registry_backend(hooks)
        if registry is None:
            return None
        try:
            rows = registry.query.filter_by(user_id=int(user_id), branch_id=int(branch_id), scope=scope).all()
        except Exception:
            try:
                rows = registry.query.filter_by(branch_id=int(branch_id)).all()
            except Exception:
                return None
        best_row = None
        best_sim = 0.0
        for row in rows:
            if not self._row_is_active(row):
                continue
            if int(getattr(row, "user_id", -1)) != int(user_id):
                continue
            if getattr(row, "scope", None) != scope:
                continue
            sim = _text_similarity(text, getattr(row, "summary", ""))
            if sim >= threshold and sim > best_sim:
                best_sim = sim
                best_row = row
        return best_row

    def remember(self, content: str, *, user_id: Any, branch_id: Any,
                 scope: str = "private", source: str = "explicit",
                 explicit: bool = True, allow_auto: bool = False,
                 pinned: bool = False, memory_type: Optional[str] = None,
                 confidence: Optional[float] = None, deduplicate: Optional[bool] = None,
                 **hooks: Any) -> Dict[str, Any]:
        """Store one memory.

        ``pinned`` marks an always-on memory: it is injected into every
        assistant turn (see :meth:`always_on`), not only when a query looks
        similar. Always-on writes are capped so the system prompt stays bounded.
        """
        text, namespace = self._clean_text(content), self._scope(user_id, branch_id, scope)
        if not explicit and not (allow_auto and self.should_auto_save(text)):
            return {"saved": False, "reason": "auto-save policy", "memory_id": None}
        if not explicit and self.is_prompt_injection(text):
            return {"saved": False, "reason": "unsafe instruction blocked", "memory_id": None}
        if source in {"feedback_lesson", "feedback_positive"} and self.is_prompt_injection(text):
            return {"saved": False, "reason": "unsafe instruction blocked", "memory_id": None}

        resolved_type = (
            memory_type if memory_type in _MEMORY_TYPES
            else self.classify_memory_type(text, source=source)
        )
        default_conf = 1.0 if (pinned or source in {"command", "manual"}) else 0.72
        resolved_conf = max(0.1, min(1.0, float(confidence if confidence is not None else default_conf)))
        namespace["memory_type"] = resolved_type

        if pinned:
            namespace["pinned"] = True
            if self._pinned_full(user_id, branch_id, hooks):
                return {"saved": False, "reason": "always-on memory limit reached",
                        "memory_id": None}

        # Deduplicate automatic/feedback memories so repeated signals reinforce
        # the existing memory instead of cluttering the store with copies.
        should_dedup = bool(deduplicate) if deduplicate is not None else (source in _AUTO_SOURCES)
        if should_dedup:
            existing = self._find_similar_row(
                text, user_id=user_id, branch_id=branch_id, scope=scope, hooks=hooks
            )
            if existing is not None:
                if hasattr(existing, "confidence"):
                    existing.confidence = min(1.0, float(getattr(existing, "confidence", 0.7) or 0.7) + 0.08)
                if hasattr(existing, "positive_count"):
                    existing.positive_count = int(getattr(existing, "positive_count", 0) or 0) + 1
                if hasattr(existing, "updated_at"):
                    existing.updated_at = _utcnow_naive()
                if len(text) > len(str(getattr(existing, "summary", "") or "")) and source in _AUTO_SOURCES:
                    existing.summary = text[:500]
                return {
                    "saved": True,
                    "deduplicated": True,
                    "memory_id": getattr(existing, "memory_id", None),
                    "summary": str(getattr(existing, "summary", text))[:500],
                    "pinned": bool(getattr(existing, "pinned", False)),
                    "memory_type": str(getattr(existing, "memory_type", resolved_type) or resolved_type),
                    "backend": "sqlite" if (not self.enabled or self._client is None) else "mem0",
                }

        if not self.enabled or self._client is None:
            registry = self._registry_backend(hooks)
            if registry is None:
                return {"saved": False, "reason": self.unavailable_reason or "disabled", "memory_id": None}
            memory_id = "sqlite-" + uuid.uuid4().hex
            self._registry(
                "create", memory_id, text, namespace, source, hooks,
                pinned=pinned, memory_type=resolved_type, confidence=resolved_conf,
            )
            return {
                "saved": True, "memory_id": memory_id, "summary": text[:500],
                "pinned": bool(pinned), "memory_type": resolved_type, "backend": "sqlite",
            }
        try:
            with self._lock:
                result = self._client.add(
                    [{"role": "user", "content": text}],
                    user_id=self._mem0_namespace(namespace),
                    metadata=namespace,
                )
            memory = self._normalise_one(result, fallback=text)
            memory_id = memory.get("id") or memory.get("memory_id")
            self._registry(
                "create", memory_id, text, namespace, source, hooks,
                pinned=pinned, memory_type=resolved_type, confidence=resolved_conf,
            )
            return {
                "saved": True, "memory_id": memory_id, "memory": memory,
                "pinned": bool(pinned), "memory_type": resolved_type,
            }
        except Exception as exc:
            LOG.warning("AI memory write failed: %s", exc)
            return {"saved": False, "reason": "backend unavailable", "memory_id": None}

    def _pinned_full(self, user_id: Any, branch_id: Any, hooks: Mapping[str, Any]) -> bool:
        """Fail open on bookkeeping errors; the read path stays capped anyway."""
        registry = self._registry_backend(hooks)
        if registry is None:
            return False
        try:
            rows = registry.query.filter_by(user_id=user_id, branch_id=branch_id).all()
            return sum(1 for row in rows if getattr(row, "pinned", False) and self._row_is_active(row)) >= _MAX_ALWAYS
        except Exception as exc:
            LOG.warning("AI always-on memory count failed: %s", exc)
            return False

    def always_on(self, *, user_id: Any, branch_id: Any, scope: Optional[str] = None,
                  limit: int = _ALWAYS_LIMIT, **hooks: Any) -> List[Dict[str, Any]]:
        """Return pinned memories that must be present in every assistant turn.

        The local registry is authoritative. Mem0 identifiers are opaque and the
        order of ``get_all`` differs between Mem0 versions, so the always-on
        list is read from the SQL registry that also owns ownership checks.
        """
        registry = self._registry_backend(hooks)
        if registry is None:
            return []
        self._scope(user_id, branch_id, scope or "private")
        try:
            query = registry.query.filter_by(user_id=user_id, branch_id=branch_id)
            if scope:
                query = query.filter_by(scope=scope)
            try:
                query = query.order_by(registry.updated_at.desc())
            except Exception:
                pass  # test doubles and older registries may lack updated_at
            rows = [
                row for row in query.all()
                if getattr(row, "pinned", False) and self._row_is_active(row)
            ]
            return [{
                "id": getattr(row, "memory_id", None),
                "memory": str(getattr(row, "summary", "")),
                "scope": getattr(row, "scope", None),
                "pinned": True,
                "memory_type": str(getattr(row, "memory_type", "semantic") or "semantic"),
                "confidence": float(getattr(row, "confidence", 1.0) or 1.0),
            } for row in rows[:max(1, min(int(limit), _MAX_ALWAYS))]]
        except Exception as exc:
            LOG.warning("AI always-on memory listing failed: %s", exc)
            return []

    def retrieve(self, query: str, *, user_id: Any, branch_id: Any,
                 scope: Optional[str] = None, limit: int = _DEFAULT_LIMIT, **hooks: Any) -> List[Dict[str, Any]]:
        text = self._clean_text(query)
        scopes = [scope] if scope else ["private", "branch_shared"]
        if any(item not in _SCOPES for item in scopes):
            raise ValueError("invalid scope")
        namespace = self._scope(user_id, branch_id, scopes[0])
        capped = max(1, min(int(limit), _MAX_LIMIT))
        if not self.enabled or self._client is None:
            return self._registry_memories(
                text, user_id=user_id, branch_id=branch_id,
                scopes=scopes, limit=capped, hooks=hooks,
            )
        found: List[Dict[str, Any]] = []
        try:
            # Fetching a few extra permits reliable client-side isolation across
            # Mem0 versions whose filter syntax differs.  branch_shared records
            # intentionally use a branch namespace so peers can retrieve them.
            for requested_scope in scopes:
                scoped_namespace = self._scope(user_id, branch_id, requested_scope)
                with self._lock:
                    raw = self._client.search(
                        text,
                        user_id=self._mem0_namespace(scoped_namespace),
                        limit=min(capped * 3, _MAX_LIMIT * 3),
                    )
                for item in self._normalise_many(raw):
                    metadata = item.get("metadata") or {}
                    if str(metadata.get("branch_id")) == namespace["branch_id"] and metadata.get("scope") == requested_scope:
                        found.append(item)
                    if len(found) == capped:
                        break
                if len(found) == capped:
                    break
        except Exception as exc:
            LOG.warning("AI memory retrieval failed: %s", exc)
        return found

    def retrieve_lessons(self, query: str, *, user_id: Any, branch_id: Any,
                         limit: int = 4, **hooks: Any) -> List[Dict[str, Any]]:
        """Retrieve active self-improvement lessons relevant to the current turn."""
        try:
            text = self._clean_text(query)
        except ValueError:
            text = "general"
        capped = max(1, min(int(limit), 8))
        return self._registry_memories(
            text, user_id=user_id, branch_id=branch_id,
            scopes=["private", "branch_shared"], limit=capped,
            hooks=hooks, memory_types={"lesson"},
        )

    def mark_memories_used(self, memory_ids: Iterable[Any], *, user_id: Any, branch_id: Any,
                           **hooks: Any) -> int:
        """Record retrieval usage to stabilize retention of helpful memories."""
        registry = self._registry_backend(hooks)
        ids = [str(mid) for mid in (memory_ids or []) if mid]
        if registry is None or not ids:
            return 0
        updated = 0
        now = _utcnow_naive()
        try:
            for mid in ids:
                row = registry.query.filter_by(memory_id=mid, branch_id=int(branch_id)).first()
                if row is None or not self._row_is_active(row):
                    continue
                if getattr(row, "scope", "private") == "private" and int(getattr(row, "user_id", -1)) != int(user_id):
                    continue
                if hasattr(row, "use_count"):
                    row.use_count = int(getattr(row, "use_count", 0) or 0) + 1
                if hasattr(row, "last_used_at"):
                    row.last_used_at = now
                updated += 1
        except Exception as exc:
            LOG.warning("AI memory usage tracking skipped: %s", exc)
        return updated

    def build_context(self, query: str, *, user_id: Any, branch_id: Any,
                      scope: Optional[str] = None, limit: int = _DEFAULT_LIMIT,
                      max_characters: int = 1_500, include_always: bool = True,
                      always_characters: int = 600, **hooks: Any) -> str:
        """Render bounded recall text for the system prompt.

        Always-on memories come first and get their own budget, so a pinned fact
        is present even when the current message shares no keywords with it.
        """
        budget = max(0, min(int(max_characters), 4_000))
        always_budget = max(0, min(int(always_characters), budget))
        lines: List[str] = []
        seen: set = set()
        used = 0
        used_ids: List[str] = []

        def append(value: Any, cap: int, memory_id: Any = None) -> None:
            nonlocal used
            text = str(value or "").strip()
            if not text or text in seen:
                return
            line = "- " + text
            separator = 1 if lines else 0
            if used + separator + len(line) > cap:
                return
            lines.append(line)
            seen.add(text)
            used += separator + len(line)
            if memory_id:
                used_ids.append(str(memory_id))

        if include_always and always_budget:
            for item in self.always_on(user_id=user_id, branch_id=branch_id,
                                       scope=scope, **hooks):
                append(item.get("memory"), always_budget, item.get("id"))
        for item in self.retrieve(query, user_id=user_id, branch_id=branch_id, scope=scope, limit=limit, **hooks):
            append(item.get("memory") or item.get("content"), budget, item.get("id"))

        if used_ids and hooks.get("track_usage"):
            self.mark_memories_used(used_ids, user_id=user_id, branch_id=branch_id, **hooks)
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # SELF-IMPROVEMENT LOOP: FEEDBACK REINFORCEMENT & LESSON DISTILLATION
    # ------------------------------------------------------------------

    @staticmethod
    def _distill_deterministic_lesson(
        *, rating: int, reason: Optional[str] = None, comment: Optional[str] = None,
        user_prompt: Optional[str] = None, tools_used: Optional[Iterable[str]] = None,
    ) -> Optional[str]:
        """Turn explicit user feedback into a concise, safe, reusable rule."""
        clean_comment = " ".join(str(comment or "").split()).strip()
        clean_reason = str(reason or "").strip().lower()
        clean_prompt = " ".join(str(user_prompt or "").split()).strip()
        topic = ""
        if clean_prompt:
            topic_words = [w for w in re.findall(r"[A-Za-z0-9\u1000-\u109f_-]{3,}", clean_prompt) if w.lower() not in _STOPWORDS]
            if topic_words:
                topic = " ".join(topic_words[:6])[:80]

        if rating > 0:
            # Only create a positive procedural rule when the user explicitly told us what they liked.
            if len(clean_comment) >= 8:
                return f"User liked this approach ({clean_comment[:240]})."
            return None

        # Negative feedback (-1): build a focused correction lesson.
        if clean_comment:
            base = clean_comment.rstrip(".")
            if topic and len(base) < 160 and topic.lower() not in base.lower():
                return f"When handling requests about '{topic}', apply this correction: {base}."[:420]
            return f"Improvement rule from user feedback: {base}."[:420]

        if clean_reason and clean_reason in _FEEDBACK_REASON_LESSONS:
            rule = _FEEDBACK_REASON_LESSONS[clean_reason]
            if topic and clean_reason in {"wrong_data", "wrong_action", "missed_preference"}:
                return f"{rule} (Observed on topic: {topic}.)"[:420]
            return rule

        tools = [str(t) for t in (tools_used or []) if t]
        if topic:
            tool_hint = f" using {', '.join(tools[:2])}" if tools else ""
            return f"When answering about '{topic}'{tool_hint}, double-check accuracy, completeness, and formatting."[:420]
        return None

    def process_feedback(
        self,
        *,
        user_id: Any,
        branch_id: Any,
        rating: int,
        reason: Optional[str] = None,
        comment: Optional[str] = None,
        user_prompt: Optional[str] = None,
        assistant_reply: Optional[str] = None,
        recalled_memory_ids: Optional[Iterable[Any]] = None,
        tools_used: Optional[Iterable[str]] = None,
        previous_rating: Optional[int] = None,
        reflector: Optional[Callable[..., Optional[str]]] = None,
        **hooks: Any,
    ) -> Dict[str, Any]:
        """Apply thumbs-up (+1) / thumbs-down (-1) feedback to the memory layer.

        1. Credit assignment: reinforces recalled memories on +1, penalizes
           them on -1 (and reverses any prior rating if the user changed vote).
        2. Self-pruning: auto-learned memories that accumulate repeated
           negative feedback and drop below confidence 0.25 are archived.
        3. Verbal reflection: synthesizes and stores (or reinforces) a safe
           self-improvement lesson so Loli improves on future turns.
        """
        if rating not in (1, -1):
            raise ValueError("rating must be 1 (thumbs up) or -1 (thumbs down)")
        self._scope(user_id, branch_id, "private")

        if comment and self.is_sensitive(comment):
            raise ValueError("sensitive data must not be stored in feedback or AI memory")

        registry = self._registry_backend(hooks)
        reinforced_ids: List[str] = []
        penalized_ids: List[str] = []
        archived_ids: List[str] = []
        now = _utcnow_naive()

        ids = [str(mid) for mid in (recalled_memory_ids or []) if mid]
        if registry is not None and ids:
            for mid in ids:
                try:
                    row = registry.query.filter_by(memory_id=mid, branch_id=int(branch_id)).first()
                except Exception:
                    continue
                if row is None or not self._row_is_active(row):
                    continue
                if getattr(row, "scope", "private") == "private" and int(getattr(row, "user_id", -1)) != int(user_id):
                    continue

                # Undo prior vote impact when the user toggles thumbs up <-> down.
                if previous_rating == 1 and rating == -1:
                    if hasattr(row, "positive_count"):
                        row.positive_count = max(0, int(getattr(row, "positive_count", 0) or 0) - 1)
                    if hasattr(row, "confidence"):
                        row.confidence = max(0.05, float(getattr(row, "confidence", 0.7) or 0.7) - 0.08)
                elif previous_rating == -1 and rating == 1:
                    if hasattr(row, "negative_count"):
                        row.negative_count = max(0, int(getattr(row, "negative_count", 0) or 0) - 1)
                    if hasattr(row, "confidence"):
                        row.confidence = min(1.0, float(getattr(row, "confidence", 0.7) or 0.7) + 0.12)

                if previous_rating != rating:
                    if rating == 1:
                        if hasattr(row, "positive_count"):
                            row.positive_count = int(getattr(row, "positive_count", 0) or 0) + 1
                        if hasattr(row, "confidence"):
                            row.confidence = min(1.0, float(getattr(row, "confidence", 0.7) or 0.7) + 0.08)
                        if hasattr(row, "last_used_at"):
                            row.last_used_at = now
                        reinforced_ids.append(mid)
                    else:
                        if hasattr(row, "negative_count"):
                            row.negative_count = int(getattr(row, "negative_count", 0) or 0) + 1
                        if hasattr(row, "confidence"):
                            row.confidence = max(0.05, float(getattr(row, "confidence", 0.7) or 0.7) - 0.12)
                        penalized_ids.append(mid)
                        # Auto-archive repeatedly failing non-pinned learned memories.
                        is_auto = str(getattr(row, "source", "") or "") in _AUTO_SOURCES
                        if (
                            is_auto
                            and not getattr(row, "pinned", False)
                            and float(getattr(row, "confidence", 0.7) or 0.7) < 0.25
                            and int(getattr(row, "negative_count", 0) or 0) >= 2
                            and hasattr(row, "status")
                        ):
                            row.status = "archived"
                            archived_ids.append(mid)

        # Synthesize a verbal self-improvement lesson when appropriate.
        lesson_text: Optional[str] = None
        if rating == -1 and callable(reflector):
            try:
                candidate = reflector(
                    user_prompt=user_prompt,
                    assistant_reply=assistant_reply,
                    reason=reason,
                    comment=comment,
                    tools_used=list(tools_used or []),
                )
                if isinstance(candidate, str) and candidate.strip():
                    cleaned = self._clean_text(candidate)
                    if not self.is_prompt_injection(cleaned):
                        lesson_text = cleaned[:420]
            except Exception as exc:
                LOG.info("Optional LLM reflection fell back to deterministic distillation: %s", exc)

        if not lesson_text:
            lesson_text = self._distill_deterministic_lesson(
                rating=rating, reason=reason, comment=comment,
                user_prompt=user_prompt, tools_used=tools_used,
            )

        learned_memory = None
        if lesson_text and not self.is_sensitive(lesson_text) and not self.is_prompt_injection(lesson_text):
            lesson_source = "feedback_lesson" if rating == -1 else "feedback_positive"
            lesson_type = "lesson" if rating == -1 else "procedural"
            saved = self.remember(
                lesson_text,
                user_id=user_id,
                branch_id=branch_id,
                scope="private",
                source=lesson_source,
                explicit=True,
                pinned=False,
                memory_type=lesson_type,
                confidence=0.76 if rating == -1 else 0.82,
                deduplicate=True,
                **hooks,
            )
            if isinstance(saved, dict) and saved.get("saved"):
                learned_memory = {
                    "id": saved.get("memory_id"),
                    "summary": saved.get("summary") or lesson_text,
                    "memory_type": saved.get("memory_type", lesson_type),
                    "deduplicated": bool(saved.get("deduplicated", False)),
                }

        if rating == 1:
            if learned_memory:
                summary_message = "Thanks! Loli saved what worked well."
            elif reinforced_ids:
                summary_message = "Thanks! Reinforced Loli's active memories."
            else:
                summary_message = "Thanks for the feedback!"
        else:
            if learned_memory:
                summary_message = (
                    "Reinforced an existing improvement lesson."
                    if learned_memory.get("deduplicated")
                    else "Saved an improvement lesson for future chats."
                )
            else:
                summary_message = "Feedback recorded. Loli will use it to improve."

        return {
            "reinforced_ids": reinforced_ids,
            "penalized_ids": penalized_ids,
            "archived_ids": archived_ids,
            "learned_memory": learned_memory,
            "summary_message": summary_message,
        }

    def consolidate_memories(self, *, user_id: Any, branch_id: Any, **hooks: Any) -> Dict[str, Any]:
        """Self-improvement maintenance pass: deduplicate, prune failing lessons, promote proven ones."""
        self._scope(user_id, branch_id, "private")
        registry = self._registry_backend(hooks)
        db = hooks.get("db") or self.db
        if registry is None:
            return {"merged": 0, "archived": 0, "promoted": 0, "active_count": 0, "archived_count": 0}

        rows = registry.query.filter_by(user_id=int(user_id), branch_id=int(branch_id), scope="private").all()
        active_rows = [row for row in rows if self._row_is_active(row)]
        merged = 0
        archived = 0
        promoted = 0

        # 1. Archive repeatedly failing auto-learned entries.
        survivors = []
        for row in active_rows:
            is_auto = str(getattr(row, "source", "") or "") in _AUTO_SOURCES
            conf = float(getattr(row, "confidence", 0.7) or 0.7)
            neg = int(getattr(row, "negative_count", 0) or 0)
            if is_auto and not getattr(row, "pinned", False) and conf < 0.25 and neg >= 2:
                if hasattr(row, "status"):
                    row.status = "archived"
                    archived += 1
                    continue
            survivors.append(row)

        # 2. Merge near-duplicate unpinned memories (keep higher confidence / newer row).
        survivors.sort(
            key=lambda r: (
                bool(getattr(r, "pinned", False)),
                float(getattr(r, "confidence", 0.7) or 0.7),
                int(getattr(r, "positive_count", 0) or 0),
                _recency_sort_key(getattr(r, "updated_at", None)),
            ),
            reverse=True,
        )
        kept = []
        for row in survivors:
            duplicate_of = None
            if not getattr(row, "pinned", False):
                for primary in kept:
                    if _text_similarity(getattr(row, "summary", ""), getattr(primary, "summary", "")) >= 0.75:
                        duplicate_of = primary
                        break
            if duplicate_of is not None:
                if hasattr(duplicate_of, "positive_count"):
                    duplicate_of.positive_count = (
                        int(getattr(duplicate_of, "positive_count", 0) or 0)
                        + int(getattr(row, "positive_count", 0) or 0)
                    )
                if hasattr(duplicate_of, "use_count"):
                    duplicate_of.use_count = (
                        int(getattr(duplicate_of, "use_count", 0) or 0)
                        + int(getattr(row, "use_count", 0) or 0)
                    )
                if hasattr(duplicate_of, "confidence"):
                    duplicate_of.confidence = min(
                        1.0,
                        max(
                            float(getattr(duplicate_of, "confidence", 0.7) or 0.7),
                            float(getattr(row, "confidence", 0.7) or 0.7),
                        ) + 0.05,
                    )
                if db is not None and getattr(db, "session", None):
                    db.session.delete(row)
                elif hasattr(row, "status"):
                    row.status = "archived"
                merged += 1
            else:
                kept.append(row)

        # 3. Promote consistently validated self-improvement lessons into Always-on (within cap).
        pinned_count = sum(1 for r in kept if getattr(r, "pinned", False))
        for row in kept:
            if pinned_count >= _MAX_ALWAYS:
                break
            if getattr(row, "pinned", False):
                continue
            if (
                str(getattr(row, "memory_type", "") or "") in {"lesson", "procedural"}
                and int(getattr(row, "positive_count", 0) or 0) >= 3
                and int(getattr(row, "negative_count", 0) or 0) == 0
                and float(getattr(row, "confidence", 0.7) or 0.7) >= 0.88
                and hasattr(row, "pinned")
            ):
                row.pinned = True
                pinned_count += 1
                promoted += 1

        archived_total = sum(1 for r in rows if not self._row_is_active(r))
        return {
            "merged": merged,
            "archived": archived,
            "promoted": promoted,
            "active_count": len(kept),
            "archived_count": archived_total,
        }

    def set_memory_state(
        self, memory_id: Any, *, user_id: Any, branch_id: Any,
        pinned: Optional[bool] = None, status: Optional[str] = None,
        allow_shared: bool = False, **hooks: Any,
    ) -> Dict[str, Any]:
        """Toggle always-on (pinned) or active/archived status on a visible memory."""
        if not memory_id:
            raise ValueError("memory_id is required")
        registry = self._registry_backend(hooks)
        if registry is None:
            return {"updated": False, "reason": "registry unavailable"}
        row = registry.query.filter_by(memory_id=str(memory_id), branch_id=int(branch_id)).first()
        if row is None:
            return {"updated": False, "reason": "memory not found"}
        scope = getattr(row, "scope", "private")
        if scope == "private" and int(getattr(row, "user_id", -1)) != int(user_id):
            return {"updated": False, "reason": "memory not found"}
        if scope == "branch_shared" and not allow_shared:
            return {"updated": False, "reason": "manager access required"}

        if pinned is not None and hasattr(row, "pinned"):
            if bool(pinned) and not getattr(row, "pinned", False):
                if self._pinned_full(user_id, branch_id, hooks):
                    return {"updated": False, "reason": "always-on memory limit reached"}
            row.pinned = bool(pinned)
        if status is not None and hasattr(row, "status"):
            if status not in {"active", "archived"}:
                raise ValueError("status must be active or archived")
            row.status = status
        if hasattr(row, "updated_at"):
            row.updated_at = _utcnow_naive()
        return {"updated": True, "memory": self._model_dict(row)}

    def list_memories(self, *, user_id: Any, branch_id: Any, scope: Optional[str] = None,
                      limit: int = _MAX_LIMIT, **_: Any) -> List[Dict[str, Any]]:
        # Registry is authoritative for management UI; this remains a safe
        # backend fallback when registry persistence is not supplied.
        if self.registry_model is not None:
            try:
                query = self.registry_model.query.filter_by(user_id=user_id, branch_id=branch_id)
                if scope:
                    query = query.filter_by(scope=scope)
                rows = query.order_by(self.registry_model.updated_at.desc()).limit(max(1, min(int(limit), _MAX_LIMIT))).all()
                return [self._model_dict(row) for row in rows if self._row_is_active(row)]
            except Exception as exc:
                LOG.warning("AI memory registry listing failed: %s", exc)
        return []

    def forget(self, memory_id: Any, *, user_id: Any, branch_id: Any, scope: Optional[str] = None, **hooks: Any) -> Dict[str, Any]:
        if not memory_id:
            raise ValueError("memory_id is required")
        scopes = [scope] if scope else ["private", "branch_shared"]
        self._scope(user_id, branch_id, scopes[0])
        if not self.enabled or self._client is None:
            if self._registry_backend(hooks) is None:
                return {"deleted": False, "reason": self.unavailable_reason or "disabled"}
            if not self._owns_memory(str(memory_id), user_id, branch_id, scopes, hooks):
                return {"deleted": False, "reason": "memory not found"}
            return {"deleted": True, "memory_id": str(memory_id), "backend": "sqlite"}
        try:
            if not self._owns_memory(str(memory_id), user_id, branch_id, scopes, hooks):
                return {"deleted": False, "reason": "memory not found"}
            with self._lock:
                self._client.delete(memory_id=str(memory_id))
            self._registry("delete", str(memory_id), "", {"user_id": str(user_id), "branch_id": str(branch_id), "scope": scope or "private"}, "user", hooks)
            return {"deleted": True, "memory_id": str(memory_id)}
        except Exception as exc:
            LOG.warning("AI memory delete failed: %s", exc)
            return {"deleted": False, "reason": "backend unavailable"}

    def _owns_memory(self, memory_id: str, user_id: Any, branch_id: Any,
                     scopes: List[str], hooks: Mapping[str, Any]) -> bool:
        """Fail closed: an opaque id must not become a cross-tenant delete key."""
        registry = hooks.get("registry_model") or self.registry_model
        if registry is not None:
            try:
                row = registry.query.filter_by(memory_id=memory_id, user_id=user_id, branch_id=branch_id).first()
                return bool(row and getattr(row, "scope", None) in scopes)
            except Exception as exc:
                LOG.warning("AI memory ownership check failed: %s", exc)
                return False
        try:
            record = self._normalise_one(self._client.get(memory_id=memory_id))
            metadata = record.get("metadata") or {}
            return (str(metadata.get("user_id")) == str(user_id)
                    and str(metadata.get("branch_id")) == str(branch_id)
                    and metadata.get("scope") in scopes)
        except Exception:
            return False

    def _registry(self, action: str, memory_id: Any, summary: str, namespace: Dict[str, Any],
                  source: str, hooks: Mapping[str, Any], pinned: bool = False,
                  memory_type: str = "semantic", confidence: float = 0.7) -> None:
        db = hooks.get("db") or self.db
        registry = hooks.get("registry_model") or self.registry_model
        audit = hooks.get("audit_model") or self.audit_model
        if not db or not getattr(db, "session", None):
            return
        try:
            if action == "create" and registry and memory_id:
                values: Dict[str, Any] = dict(
                    memory_id=str(memory_id),
                    user_id=int(namespace["user_id"]),
                    branch_id=int(namespace["branch_id"]),
                    scope=namespace["scope"],
                    summary=summary[:500],
                    source=source,
                )
                # Older databases/test doubles may not declare newer columns yet;
                # populate each optional field only when present on the model.
                if hasattr(registry, "pinned"):
                    values["pinned"] = bool(pinned)
                if hasattr(registry, "memory_type"):
                    values["memory_type"] = str(memory_type)
                if hasattr(registry, "confidence"):
                    values["confidence"] = float(confidence)
                if hasattr(registry, "status"):
                    values["status"] = "active"
                db.session.add(registry(**values))
            if audit:
                db.session.add(audit(
                    actor_user_id=int(namespace["user_id"]),
                    branch_id=int(namespace["branch_id"]),
                    memory_id=str(memory_id) if memory_id else None,
                    action=action,
                    scope=namespace["scope"],
                    details=json.dumps({
                        "source": source,
                        "pinned": bool(pinned),
                        "memory_type": memory_type,
                    }),
                ))
        except Exception as exc:
            LOG.warning("AI memory registry/audit hook failed: %s", exc)

    @staticmethod
    def _normalise_one(value: Any, fallback: str = "") -> Dict[str, Any]:
        if isinstance(value, Mapping):
            if isinstance(value.get("results"), list) and value["results"]:
                value = value["results"][0]
            elif isinstance(value.get("memories"), list) and value["memories"]:
                value = value["memories"][0]
        return dict(value) if isinstance(value, Mapping) else {"memory": fallback}

    @classmethod
    def _normalise_many(cls, value: Any) -> Iterable[Dict[str, Any]]:
        if isinstance(value, Mapping):
            value = value.get("results", value.get("memories", []))
        return [cls._normalise_one(item) for item in value] if isinstance(value, list) else []

    @staticmethod
    def _model_dict(row: Any) -> Dict[str, Any]:
        fields = (
            "id", "memory_id", "user_id", "branch_id", "scope", "summary",
            "source", "pinned", "memory_type", "confidence", "positive_count",
            "negative_count", "use_count", "last_used_at", "status",
            "created_at", "updated_at",
        )
        return {key: getattr(row, key) for key in fields if hasattr(row, key)}


_service: Optional[MemoryService] = None
_service_lock = threading.Lock()


def get_memory_service(**kwargs: Any) -> MemoryService:
    """Return the process singleton; optional hooks refresh without reloading Mem0."""
    global _service
    with _service_lock:
        if _service is None:
            _service = MemoryService(**kwargs)
        else:
            for name in ("db", "registry_model", "audit_model"):
                if kwargs.get(name) is not None:
                    setattr(_service, name, kwargs[name])
            if kwargs.get("models"):
                _service.models.update(kwargs["models"])
    return _service
