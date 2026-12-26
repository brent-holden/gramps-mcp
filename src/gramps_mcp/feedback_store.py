"""Tenant/user-scoped feedback and bounded local learning.

Explicit reviewer decisions (accepted/rejected duplicate merges and other
review outcomes) are stored in ``<tenant>/<user>/feedback.sqlite3``.  Learning
is private to that scope: nothing is shared unless the caller runs an explicit
export/aggregation command with ``consent=True``.

Learning is deliberately small and bounded.  Per-feature weights start from
the deterministic production weights, move only in the direction supported by
explicit decisions, are clipped to ``[MIN_WEIGHT, MAX_WEIGHT]``, renormalized,
and constrained by a minimum decision count.  No raw record content is needed
for learning; only the feature vectors captured at decision time are used.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence, cast

from .ai_provider import learning_enabled

FEEDBACK_SCHEMA_VERSION = 1
MODEL_SCHEMA_VERSION = 1
DEFAULT_MIN_DECISIONS = 10
MIN_WEIGHT = 0.01
MAX_WEIGHT = 0.60
MIN_THRESHOLD = 0.50
MAX_THRESHOLD = 0.98
DEFAULT_MATCH_THRESHOLD = 0.82
DEFAULT_DUPLICATE_THRESHOLD = 0.82

FEATURE_NAMES = (
    "surname",
    "given",
    "birth",
    "death",
    "birth_place",
    "gender",
    "family_context",
)
DUPLICATE_FEATURE_NAMES = (
    "surname",
    "given",
    "birth",
    "death",
    "birth_place",
)

DECISIONS = frozenset({"accept", "reject"})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def dataset_hash(payload: Any) -> str:
    return "sha256:" + hashlib.sha256(
        _canonical_json(payload).encode("utf-8")
    ).hexdigest()


def _clip(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _normalize_weights(
    weights: Mapping[str, float], names: Sequence[str]
) -> dict[str, float]:
    cleaned = {
        name: _clip(float(weights.get(name, 0.0)), MIN_WEIGHT, MAX_WEIGHT)
        for name in names
    }
    total = sum(cleaned.values())
    if total <= 0:
        uniform = 1.0 / len(names)
        return {name: uniform for name in names}
    return {name: value / total for name, value in cleaned.items()}


def canonical_features(raw: Mapping[str, Any] | None) -> dict[str, float]:
    """Map stored/raw feature names onto the canonical feature vocabulary."""

    source = dict(raw or {})
    aliases = {
        "given": ("given", "given_name"),
        "birth": ("birth", "birth_year_match"),
        "death": ("death", "death_year_match"),
        "birth_place": ("birth_place", "place"),
        "family_context": ("family_context", "context"),
    }
    result: dict[str, float] = {}
    for name in FEATURE_NAMES:
        keys = aliases.get(name, (name,))
        value: Any = 0.0
        for key in keys:
            if key in source:
                value = source[key]
                break
        if isinstance(value, bool):
            value = 1.0 if value else 0.0
        try:
            number = float(value)
        except (TypeError, ValueError):
            number = 0.0
        result[name] = _clip(number, 0.0, 1.0)
    return result


def _feature_vector(
    features: Mapping[str, float], names: Sequence[str]
) -> list[float]:
    return [float(features.get(name, 0.0)) for name in names]


def _score_vector(
    weights: Mapping[str, float],
    features: Mapping[str, float],
    names: Sequence[str],
) -> float:
    total = sum(weights.get(name, 0.0) for name in names)
    if total <= 0:
        return 0.0
    weighted = sum(
        weights.get(name, 0.0) * float(features.get(name, 0.0)) for name in names
    )
    return weighted / total


def _learn_weights(
    rows: Sequence[tuple[str, Mapping[str, float], int]],
    base: Mapping[str, float],
    names: Sequence[str],
    *,
    learning_rate: float,
    epochs: int,
    margin: float,
) -> dict[str, float]:
    """Bounded pairwise/centroid learning over explicit decisions only."""

    weights = _normalize_weights(base, names)
    if not rows:
        return weights
    grouped: dict[str, list[tuple[Mapping[str, float], int]]] = {}
    for query_id, features, label in rows:
        grouped.setdefault(query_id or "", []).append((features, label))
    pairwise = any(
        any(label for _features, label in items)
        and any(not label for _features, label in items)
        for items in grouped.values()
    )
    rate = _clip(learning_rate, 0.01, 1.0)
    if pairwise:
        for _epoch in range(max(1, epochs)):
            updates = 0
            for items in grouped.values():
                positives = [f for f, label in items if label]
                negatives = [f for f, label in items if not label]
                if not positives or not negatives:
                    continue
                # Bound the pair count per query for predictable cost.
                for pos in positives[:50]:
                    pos_score = _score_vector(weights, pos, names)
                    for neg in negatives[:50]:
                        neg_score = _score_vector(weights, neg, names)
                        if pos_score <= neg_score + margin:
                            for name in names:
                                delta = rate * (
                                    float(pos.get(name, 0.0))
                                    - float(neg.get(name, 0.0))
                                )
                                weights[name] = _clip(
                                    weights[name] + delta,
                                    MIN_WEIGHT,
                                    MAX_WEIGHT,
                                )
                            updates += 1
            weights = _normalize_weights(weights, names)
            if updates == 0:
                break
    else:
        positives = [features for _q, features, label in rows if label]
        negatives = [features for _q, features, label in rows if not label]
        if positives and negatives:
            for name in names:
                pos_mean = sum(float(item.get(name, 0.0)) for item in positives) / len(
                    positives
                )
                neg_mean = sum(float(item.get(name, 0.0)) for item in negatives) / len(
                    negatives
                )
                weights[name] = _clip(
                    weights[name] + rate * (pos_mean - neg_mean),
                    MIN_WEIGHT,
                    MAX_WEIGHT,
                )
            weights = _normalize_weights(weights, names)
    return weights


def _choose_threshold(
    rows: Sequence[tuple[str, Mapping[str, float], int]],
    weights: Mapping[str, float],
    names: Sequence[str],
    *,
    base_threshold: float,
) -> float:
    """Pick a bounded threshold with zero training false merges if possible."""

    grouped: dict[str, list[tuple[Mapping[str, float], int]]] = {}
    for query_id, features, label in rows:
        grouped.setdefault(query_id or "", []).append((features, label))
    scored: list[tuple[str, float, int]] = []
    for query_id, items in grouped.items():
        for features, label in items:
            scored.append((query_id, _score_vector(weights, features, names), label))
    candidates = sorted(
        {round(score, 4) for _q, score, _label in scored}
        | {round(base_threshold, 4), 0.5, 0.95}
    )
    best: tuple[int, int, int, int, float] | None = None
    best_threshold = _clip(base_threshold, MIN_THRESHOLD, MAX_THRESHOLD)
    for threshold in candidates:
        if threshold < MIN_THRESHOLD or threshold > MAX_THRESHOLD:
            continue
        correct = 0
        false_merges = 0
        covered = 0
        for query_id, items in grouped.items():
            ranked = sorted(
                (
                    (_score_vector(weights, features, names), label)
                    for features, label in items
                ),
                key=lambda pair: pair[0],
                reverse=True,
            )
            if not ranked:
                continue
            top_score, top_label = ranked[0]
            if top_score < threshold:
                continue
            covered += 1
            if top_label:
                correct += 1
            else:
                false_merges += 1
        # Prefer zero false merges, then precision, then coverage, then the
        # more conservative (higher) threshold.
        key = (
            1 if false_merges == 0 else 0,
            correct,
            -false_merges,
            covered,
            threshold,
        )
        if best is None or key > best:
            best = key
            best_threshold = threshold
    return _clip(best_threshold, MIN_THRESHOLD, MAX_THRESHOLD)


@dataclass(slots=True)
class LearnedModel:
    """Bounded per-feature weights and thresholds for one user/tree."""

    person_weights: dict[str, float]
    duplicate_weights: dict[str, float]
    match_threshold: float = DEFAULT_MATCH_THRESHOLD
    duplicate_threshold: float = DEFAULT_DUPLICATE_THRESHOLD
    training_count: int = 0
    positives: int = 0
    negatives: int = 0
    dataset_hash: str = ""
    created_at: str = field(default_factory=_now)
    version: int = MODEL_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.version,
            "person_weights": dict(self.person_weights),
            "duplicate_weights": dict(self.duplicate_weights),
            "match_threshold": self.match_threshold,
            "duplicate_threshold": self.duplicate_threshold,
            "training_count": self.training_count,
            "positives": self.positives,
            "negatives": self.negatives,
            "dataset_hash": self.dataset_hash,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "LearnedModel":
        if not isinstance(payload, Mapping):
            raise ValueError("model payload must be an object")
        person = payload.get("person_weights")
        duplicate = payload.get("duplicate_weights")
        if not isinstance(person, Mapping) or not isinstance(duplicate, Mapping):
            raise ValueError("model is missing weight maps")
        return cls(
            person_weights=_normalize_weights(person, FEATURE_NAMES),
            duplicate_weights=_normalize_weights(
                duplicate, DUPLICATE_FEATURE_NAMES
            ),
            match_threshold=_clip(
                float(payload.get("match_threshold", DEFAULT_MATCH_THRESHOLD)),
                MIN_THRESHOLD,
                MAX_THRESHOLD,
            ),
            duplicate_threshold=_clip(
                float(
                    payload.get(
                        "duplicate_threshold", DEFAULT_DUPLICATE_THRESHOLD
                    )
                ),
                MIN_THRESHOLD,
                MAX_THRESHOLD,
            ),
            training_count=int(payload.get("training_count") or 0),
            positives=int(payload.get("positives") or 0),
            negatives=int(payload.get("negatives") or 0),
            dataset_hash=str(payload.get("dataset_hash") or ""),
            created_at=str(payload.get("created_at") or _now()),
            version=int(payload.get("schema_version") or MODEL_SCHEMA_VERSION),
        )


class FeedbackStore:
    """SQLite store for one ``(tenant, user)`` feedback scope."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        self._init_schema()
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10.0)
        connection.row_factory = sqlite3.Row
        return connection

    def _init_schema(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS feedback (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    object_type TEXT NOT NULL,
                    left_handle TEXT NOT NULL,
                    right_handle TEXT NOT NULL,
                    query_id TEXT,
                    decision TEXT NOT NULL,
                    features_json TEXT NOT NULL,
                    score REAL,
                    source TEXT,
                    actor TEXT,
                    note TEXT,
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_feedback_kind
                    ON feedback(kind, object_type);
                CREATE TABLE IF NOT EXISTS reviewer_decisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    subject_handle TEXT,
                    decision TEXT NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    actor TEXT,
                    note TEXT
                );
                CREATE TABLE IF NOT EXISTS models (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    dataset_hash TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1
                );
                """
            )
            connection.execute(
                "INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)",
                ("schema_version", str(FEEDBACK_SCHEMA_VERSION)),
            )
            connection.commit()

    def record_match_decision(
        self,
        *,
        object_type: str,
        left_handle: str,
        right_handle: str,
        decision: str,
        features: Mapping[str, Any] | None = None,
        score: float | None = None,
        query_id: str | None = None,
        source: str = "duplicate_review",
        actor: str | None = None,
        note: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> int:
        if decision not in DECISIONS:
            raise ValueError(f"decision must be one of {sorted(DECISIONS)}")
        if not left_handle or not right_handle:
            raise ValueError("both handles are required")
        if left_handle == right_handle:
            raise ValueError("a match decision needs two distinct handles")
        canonical = canonical_features(features)
        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO feedback(
                    created_at, kind, object_type, left_handle, right_handle,
                    query_id, decision, features_json, score, source, actor,
                    note, metadata_json
                ) VALUES (?, 'match', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _now(),
                    object_type,
                    left_handle,
                    right_handle,
                    query_id,
                    decision,
                    _canonical_json(canonical),
                    None if score is None else float(score),
                    source,
                    actor,
                    note,
                    _canonical_json(dict(metadata or {})),
                ),
            )
            connection.commit()
            # sqlite3 types lastrowid as Optional; a successful INSERT always sets it.
            return int(cast(int, cursor.lastrowid))

    def record_reviewer_decision(
        self,
        *,
        kind: str,
        decision: str,
        subject_handle: str | None = None,
        payload: Mapping[str, Any] | None = None,
        actor: str | None = None,
        note: str | None = None,
    ) -> int:
        if not kind:
            raise ValueError("kind is required")
        if not decision:
            raise ValueError("decision is required")
        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO reviewer_decisions(
                    created_at, kind, subject_handle, decision,
                    payload_json, actor, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _now(),
                    kind,
                    subject_handle,
                    decision,
                    _canonical_json(dict(payload or {})),
                    actor,
                    note,
                ),
            )
            connection.commit()
            # sqlite3 types lastrowid as Optional; a successful INSERT always sets it.
            return int(cast(int, cursor.lastrowid))

    def list_feedback(
        self, *, kind: str = "match", limit: int = 1000
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 10_000))
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM feedback WHERE kind = ?
                ORDER BY id ASC LIMIT ?
                """,
                (kind, limit),
            ).fetchall()
        return [self._row_to_feedback(row) for row in rows]

    def list_reviewer_decisions(
        self, *, limit: int = 1000
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 10_000))
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM reviewer_decisions ORDER BY id ASC LIMIT ?",
                (limit,),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item.pop("payload_json") or "{}")
            result.append(item)
        return result

    @staticmethod
    def _row_to_feedback(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["features"] = json.loads(item.pop("features_json") or "{}")
        item["metadata"] = json.loads(item.pop("metadata_json") or "{}")
        return item

    def counts(self) -> dict[str, int]:
        with self._connect() as connection:
            feedback = connection.execute(
                "SELECT decision, COUNT(*) AS n FROM feedback GROUP BY decision"
            ).fetchall()
            reviewers = connection.execute(
                "SELECT COUNT(*) AS n FROM reviewer_decisions"
            ).fetchone()
        counts = {"accept": 0, "reject": 0, "reviewer_decisions": 0}
        for row in feedback:
            counts[str(row["decision"])] = int(row["n"])
        counts["reviewer_decisions"] = int(reviewers["n"] if reviewers else 0)
        return counts

    def learn_model(
        self,
        *,
        min_decisions: int = DEFAULT_MIN_DECISIONS,
        learning_rate: float = 0.15,
        epochs: int = 40,
        margin: float = 0.02,
    ) -> LearnedModel | None:
        rows = self.list_feedback(kind="match", limit=10_000)
        if len(rows) < max(1, min_decisions):
            return None
        positives = sum(1 for row in rows if row["decision"] == "accept")
        negatives = sum(1 for row in rows if row["decision"] == "reject")
        if positives == 0 or negatives == 0:
            return None
        from .matching import PERSON_WEIGHTS
        from .quality import DUPLICATE_PERSON_WEIGHTS

        learning_rows: list[tuple[str, Mapping[str, float], int]] = []
        for row in rows:
            features = canonical_features(row.get("features"))
            learning_rows.append(
                (
                    str(row.get("query_id") or row.get("left_handle") or ""),
                    features,
                    1 if row["decision"] == "accept" else 0,
                )
            )
        person_weights = _learn_weights(
            learning_rows,
            PERSON_WEIGHTS,
            FEATURE_NAMES,
            learning_rate=learning_rate,
            epochs=epochs,
            margin=margin,
        )
        duplicate_weights = _learn_weights(
            learning_rows,
            DUPLICATE_PERSON_WEIGHTS,
            DUPLICATE_FEATURE_NAMES,
            learning_rate=learning_rate,
            epochs=epochs,
            margin=margin,
        )
        match_threshold = _choose_threshold(
            learning_rows,
            person_weights,
            FEATURE_NAMES,
            base_threshold=DEFAULT_MATCH_THRESHOLD,
        )
        duplicate_threshold = _choose_threshold(
            learning_rows,
            duplicate_weights,
            DUPLICATE_FEATURE_NAMES,
            base_threshold=DEFAULT_DUPLICATE_THRESHOLD,
        )
        return LearnedModel(
            person_weights=person_weights,
            duplicate_weights=duplicate_weights,
            match_threshold=match_threshold,
            duplicate_threshold=duplicate_threshold,
            training_count=len(rows),
            positives=positives,
            negatives=negatives,
            dataset_hash=dataset_hash(
                [
                    {
                        "query_id": row.get("query_id"),
                        "left": row.get("left_handle"),
                        "right": row.get("right_handle"),
                        "decision": row.get("decision"),
                        "features": row.get("features"),
                    }
                    for row in rows
                ]
            ),
        )

    def save_model(self, model: LearnedModel) -> int:
        with self._connect() as connection:
            connection.execute("UPDATE models SET active = 0 WHERE active = 1")
            cursor = connection.execute(
                """
                INSERT INTO models(created_at, dataset_hash, payload_json, active)
                VALUES (?, ?, ?, 1)
                """,
                (
                    model.created_at,
                    model.dataset_hash,
                    _canonical_json(model.to_dict()),
                ),
            )
            connection.commit()
            # sqlite3 types lastrowid as Optional; a successful INSERT always sets it.
            return int(cast(int, cursor.lastrowid))

    def load_active_model(self) -> LearnedModel | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT payload_json FROM models
                WHERE active = 1 ORDER BY id DESC LIMIT 1
                """
            ).fetchone()
        if row is None:
            return None
        try:
            return LearnedModel.from_dict(json.loads(row["payload_json"]))
        except (TypeError, ValueError, json.JSONDecodeError):
            return None

    def export_feedback(
        self, destination: str | Path, *, consent: bool = False
    ) -> Path:
        if not consent:
            raise PermissionError(
                "sharing feedback requires explicit consent (consent=True)"
            )
        payload = {
            "schema_version": FEEDBACK_SCHEMA_VERSION,
            "exported_at": _now(),
            "counts": self.counts(),
            "feedback": self.list_feedback(limit=10_000),
            "reviewer_decisions": self.list_reviewer_decisions(limit=10_000),
        }
        return _write_json(destination, payload)

    def export_model(
        self, destination: str | Path, *, consent: bool = False
    ) -> Path:
        if not consent:
            raise PermissionError(
                "sharing learned weights requires explicit consent"
            )
        model = self.load_active_model()
        if model is None:
            raise ValueError("no learned model is available to export")
        return _write_json(destination, model.to_dict())


def _write_json(destination: str | Path, payload: Any) -> Path:
    path = Path(destination).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    try:
        os.chmod(temporary, 0o600)
    except OSError:
        pass
    temporary.replace(path)
    return path


def feedback_db_path(ctx: Any = None) -> Path:
    """Resolve ``<tenant>/<user>/feedback.sqlite3`` via the WS2 paths.

    Multi-user identity modes fail closed: an unresolved tenant context never
    falls back to a process-wide database.  The explicit path override is
    restricted to local mode so it cannot collapse tenant isolation.
    """

    from .shared import identity_mode

    mode = identity_mode(ctx)
    override = os.environ.get("GRAMPS_MCP_FEEDBACK_DB")
    if override:
        if mode != "local":
            raise PermissionError(
                "GRAMPS_MCP_FEEDBACK_DB is only allowed in local mode"
            )
        return Path(override).expanduser()
    try:
        from .tenancy import tenant_stores

        paths = tenant_stores(ctx).paths
        return paths.path("feedback.sqlite3")
    except Exception:
        if mode != "local":
            raise
    try:
        from .config import load_settings

        return Path(load_settings().data_dir).expanduser() / "feedback.sqlite3"
    except Exception:
        if mode != "local":
            raise
        return Path.home() / ".local" / "share" / "gramps-mcp" / "feedback.sqlite3"


def feedback_store(ctx: Any = None) -> FeedbackStore:
    return FeedbackStore(feedback_db_path(ctx))


def load_active_model(
    ctx: Any = None, *, require_enabled: bool = True
) -> LearnedModel | None:
    """Load the scope's learned model, honoring ``GRAMPS_MCP_LEARNING``.

    ``require_enabled=False`` is for explicit offline evals that pass a model
    directly; production matching/quality paths keep the default.
    """

    if require_enabled and not learning_enabled():
        return None
    try:
        return feedback_store(ctx).load_active_model()
    except Exception:
        return None


def learn_and_store(
    ctx: Any = None, *, min_decisions: int = DEFAULT_MIN_DECISIONS
) -> LearnedModel | None:
    store = feedback_store(ctx)
    model = store.learn_model(min_decisions=min_decisions)
    if model is not None:
        store.save_model(model)
    return model


def aggregate_models(
    sources: Sequence[str | Path],
    destination: str | Path,
    *,
    consent: bool = False,
) -> Path:
    """Average explicitly exported models after consent.

    This is the only sharing path.  It never reads another user's database;
    callers must supply model files that were exported with consent.
    """

    if not consent:
        raise PermissionError(
            "aggregating learned weights requires explicit consent"
        )
    if not sources:
        raise ValueError("at least one exported model is required")
    models = []
    for source in sources:
        payload = json.loads(Path(source).read_text(encoding="utf-8"))
        models.append(LearnedModel.from_dict(payload))
    person = {
        name: sum(model.person_weights.get(name, 0.0) for model in models)
        / len(models)
        for name in FEATURE_NAMES
    }
    duplicate = {
        name: sum(model.duplicate_weights.get(name, 0.0) for model in models)
        / len(models)
        for name in DUPLICATE_FEATURE_NAMES
    }
    aggregate = LearnedModel(
        person_weights=_normalize_weights(person, FEATURE_NAMES),
        duplicate_weights=_normalize_weights(
            duplicate, DUPLICATE_FEATURE_NAMES
        ),
        match_threshold=max(model.match_threshold for model in models),
        duplicate_threshold=max(model.duplicate_threshold for model in models),
        training_count=sum(model.training_count for model in models),
        positives=sum(model.positives for model in models),
        negatives=sum(model.negatives for model in models),
        dataset_hash=dataset_hash(
            sorted(model.dataset_hash for model in models)
        ),
    )
    return _write_json(destination, aggregate.to_dict())


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Inspect/export private research feedback and learned weights."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    status = sub.add_parser("status", help="Show private feedback counts")
    status.add_argument("--db", default=None)

    learn = sub.add_parser("learn", help="Learn and store private weights")
    learn.add_argument("--db", default=None)
    learn.add_argument("--min-decisions", type=int, default=DEFAULT_MIN_DECISIONS)

    export = sub.add_parser("export", help="Export feedback or a learned model")
    export.add_argument("--db", default=None)
    export.add_argument("--out", required=True)
    export.add_argument("--model", action="store_true")
    export.add_argument(
        "--consent",
        action="store_true",
        help="Required: confirm this user consents to sharing the export.",
    )

    aggregate = sub.add_parser(
        "aggregate", help="Aggregate explicitly exported model files"
    )
    aggregate.add_argument("sources", nargs="+")
    aggregate.add_argument("--out", required=True)
    aggregate.add_argument(
        "--consent",
        action="store_true",
        help="Required: confirm consent to share/aggregate these models.",
    )

    args = parser.parse_args(argv)
    store = FeedbackStore(args.db) if getattr(args, "db", None) else feedback_store()
    if args.command == "status":
        print(json.dumps(store.counts(), sort_keys=True))
        return 0
    if args.command == "learn":
        model = store.learn_model(min_decisions=args.min_decisions)
        if model is None:
            print("insufficient explicit decisions; no model learned")
            return 1
        store.save_model(model)
        print(json.dumps(model.to_dict(), sort_keys=True))
        return 0
    if args.command == "export":
        if not args.consent:
            print("--consent is required to export private feedback/weights")
            return 2
        path = (
            store.export_model(args.out, consent=True)
            if args.model
            else store.export_feedback(args.out, consent=True)
        )
        print(path)
        return 0
    if args.command == "aggregate":
        if not args.consent:
            print("--consent is required to aggregate learned weights")
            return 2
        print(aggregate_models(args.sources, args.out, consent=True))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "DECISIONS",
    "DEFAULT_DUPLICATE_THRESHOLD",
    "DEFAULT_MATCH_THRESHOLD",
    "DUPLICATE_FEATURE_NAMES",
    "FEATURE_NAMES",
    "FEEDBACK_SCHEMA_VERSION",
    "FeedbackStore",
    "LearnedModel",
    "MAX_THRESHOLD",
    "MAX_WEIGHT",
    "MIN_THRESHOLD",
    "MIN_WEIGHT",
    "aggregate_models",
    "canonical_features",
    "dataset_hash",
    "feedback_db_path",
    "feedback_store",
    "learn_and_store",
    "learning_enabled",
    "load_active_model",
    "main",
]