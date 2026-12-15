"""Validação experimental de autoria Lattes--Sucupira (autoria-v2).

O módulo é autocontido para facilitar auditoria e testes sintéticos. A fonte de
seleção continua sendo ``integracao.validacao_matches``, mas ``principal`` é
tratado apenas como proveniência e nunca entra no cálculo ou no ranking.
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import math
import os
import re
import time
import unicodedata
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence

try:
    import psycopg2
    from dotenv import load_dotenv
except ImportError:  # permite importar o núcleo em ambientes de teste mínimos
    psycopg2 = None
    def load_dotenv() -> None:  # type: ignore[misc]
        return None

load_dotenv()
LOGGER = logging.getLogger("validar_autoria_matches_v2")
METHODOLOGY_VERSION = "autoria-v2"
DEFAULT_MAX_COMPARISONS = 100_000
PARTICLES = frozenset({"de", "da", "do", "das", "dos", "e"})
SUFFIXES = frozenset({"filho", "neto", "junior", "júnior", "sobrinho"})
STRATEGY_WEIGHTS = {
    "exact": 1.00,
    "surname_inversion": 0.97,
    "token": 0.92,
    "citation": 0.90,
    "abbreviation": 0.88,
    "approximate": 0.84,
}
SCORE_PRECISION = 12


@dataclass(frozen=True)
class Config:
    profile: str = "conservative"
    exact: bool = True
    inversion: bool = True
    tokens: bool = True
    abbreviations: bool = True
    citation: bool = True
    approximate: bool = True
    fuzzy_threshold: float = 0.93
    fuzzy_token_threshold: float = 0.90
    surname_fuzzy_threshold: float = 0.84
    abbreviation_min_given: int = 2
    weak_initial_max_tokens: int = 2
    minimum_edge_weight: float = 0.70
    seed: int = 20261201

    @classmethod
    def from_profile(cls, profile: str) -> "Config":
        if profile == "exploratory":
            return cls(profile=profile, fuzzy_threshold=0.88, fuzzy_token_threshold=0.84,
                       minimum_edge_weight=0.62)
        if profile != "conservative":
            raise ValueError("matching-profile deve ser conservative ou exploratory")
        return cls()


@dataclass(frozen=True)
class NameRep:
    original: str | None
    normalized: str | None
    reordered_normalized: str | None = None
    tokens: tuple[str, ...] = ()
    surname_tokens: tuple[str, ...] = ()
    given_tokens: tuple[str, ...] = ()
    initials: tuple[str, ...] = ()
    comma_surname_first: bool = False
    evaluable: bool = False
    flags: tuple[str, ...] = ()
    representation_kind: str = "full"


@dataclass(frozen=True)
class NameEvidence:
    strategy: str
    score: float
    confidence: str
    left_representation: str
    right_representation: str
    token_agreement: float
    conflicts: tuple[str, ...] = ()
    eligible: bool = False
    applicable_strategies: tuple[str, ...] = ()


@dataclass
class AuthorRecord:
    record_id: Any
    original_name: str | None
    citation_name: str | None = None
    person_id: Any = None
    order: Any = None
    rep: NameRep | None = None
    citation_rep: NameRep | None = None
    flags: list[str] = field(default_factory=list)
    representation_kind: str = "full"


@dataclass(frozen=True)
class Alignment:
    left_index: int
    right_index: int
    evidence: NameEvidence


def _basic(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c)).casefold()
    text = text.replace("-", " ").replace("'", " ").replace("’", " ")
    text = re.sub(r"[^\w\s]", " ", text, flags=re.UNICODE)
    text = re.sub(r"_+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _tokens(text: str) -> tuple[str, ...]:
    return tuple(t for t in _basic(text).replace(",", " , ").split() if t != ",")


def normalize_name(name: str | None, *, representation_kind: str = "full") -> NameRep:
    """Cria representações auditáveis sem apagar partículas significativas."""
    if name is None or not str(name).strip():
        return NameRep(name, None, None, flags=("MISSING_NAME",), representation_kind=representation_kind)
    original = str(name).strip()
    basic = _basic(original)
    comma = "," in original
    if comma:
        parts = [_basic(p) for p in original.split(",") if _basic(p)]
        if not parts:
            return NameRep(original, None, None, flags=("MALFORMED_NAME",), representation_kind=representation_kind)
        surname, given = parts[0], " ".join(parts[1:])
        ordered = f"{given} {surname}".strip()
    else:
        ordered, given, surname = basic, basic, ""
    toks = tuple(ordered.split())
    if len(toks) < 2:
        return NameRep(original, basic or None, ordered or None, toks, toks, (), toks[:1], comma, False,
                       ("SINGLE_TOKEN_OR_SHORT",), representation_kind)
    if comma:
        surname_tokens = tuple(surname.split())
        given_tokens = tuple(given.split())
    else:
        # Usa partículas e sufixos para evitar supor que o último token é o único sobrenome.
        surname_len = 1
        while surname_len < len(toks) and toks[-surname_len - 1] in PARTICLES:
            surname_len += 1
        if toks[-1] in SUFFIXES and len(toks) > 2:
            surname_len += 1
        surname_tokens = tuple(toks[-surname_len:])
        given_tokens = tuple(toks[:-surname_len])
    initials = tuple(t[0] for t in given_tokens if t)
    flags: list[str] = []
    if not given_tokens or not surname_tokens:
        flags.append("INSUFFICIENT_STRUCTURE")
    # Preserva a ordem textual na representação principal; a estrutura
    # separada permite reconhecer a forma sobrenome-primeiro explicitamente.
    return NameRep(original, basic, ordered, toks, surname_tokens, given_tokens, initials, comma,
                   bool(given_tokens and surname_tokens), tuple(flags), representation_kind)


def _without_particles(tokens: Iterable[str]) -> tuple[str, ...]:
    return tuple(t for t in tokens if t not in PARTICLES)


def _dice(a: Sequence[str], b: Sequence[str]) -> float:
    ca, cb = Counter(a), Counter(b)
    common = sum((ca & cb).values())
    return 2 * common / (len(a) + len(b)) if a and b else 0.0


def _jaro_winkler(a: str, b: str) -> float:
    if a == b: return 1.0
    if not a or not b: return 0.0
    distance = max(len(a), len(b)) // 2 - 1
    m1, m2 = [False] * len(a), [False] * len(b)
    matches = 0
    for i, char in enumerate(a):
        for j in range(max(0, i - distance), min(i + distance + 1, len(b))):
            if not m2[j] and char == b[j]:
                m1[i], m2[j], matches = True, True, matches + 1
                break
    if not matches: return 0.0
    x = [a[i] for i in range(len(a)) if m1[i]]
    y = [b[j] for j in range(len(b)) if m2[j]]
    transpositions = sum(i != j for i, j in zip(x, y)) / 2
    jaro = (matches / len(a) + matches / len(b) + (matches - transpositions) / matches) / 3
    prefix = 0
    for x, y in zip(a, b):
        if x != y or prefix == 4: break
        prefix += 1
    return max(0.0, min(1.0, jaro + prefix * 0.1 * (1 - jaro)))


def _surname_compatible(a: NameRep, b: NameRep, threshold: float = 0.84) -> bool:
    sa, sb = Counter(_without_particles(a.surname_tokens)), Counter(_without_particles(b.surname_tokens))
    if not sa or not sb:
        return False
    if sa == sb or not (sa - sb) or not (sb - sa):
        return True
    if sum(sa.values()) != sum(sb.values()):
        return False
    # Cada token de sobrenome deve consumir um token distinto do outro lado.
    left = list(sa.elements())
    right = list(sb.elements())
    size = len(left)
    weights = [[_jaro_winkler(x, y) if _jaro_winkler(x, y) >= threshold else 0.0
                for y in right] for x in left]
    assignment = _hungarian_max(weights)
    return all(0 <= assignment[i] < size and weights[i][assignment[i]] >= threshold
               for i in range(size))


def _weak_initial_rep(rep: NameRep, config: Config) -> bool:
    given = _without_particles(rep.given_tokens)
    # A informatividade não pode sofrer uma descontinuidade artificial em
    # função da quantidade de iniciais: J. Silva e J. A. B. Silva são ambos
    # representações abreviadas, não nomes completos fortes.
    return bool(given) and all(len(t) == 1 for t in given)


def _ordered_given_compatibility(a: Sequence[str], b: Sequence[str]) -> tuple[bool, float, bool]:
    """Retorna compatibilidade, proporção compatível e conflito explícito."""
    aa, bb = _without_particles(a), _without_particles(b)
    if not aa or not bb or len(aa) != len(bb):
        return False, 0.0, False
    compatible = 0
    conflict = False
    for left, right in zip(aa, bb):
        if len(left) > 1 and len(right) > 1:
            if left == right:
                compatible += 1
            else:
                conflict = True
        elif len(left) == 1 and len(right) > 1:
            if left == right[0]: compatible += 1
            else: conflict = True
        elif len(right) == 1 and len(left) > 1:
            if right == left[0]: compatible += 1
            else: conflict = True
        elif left == right:
            compatible += 1
        else:
            conflict = True
    return not conflict and compatible == len(aa), compatible / len(aa), conflict


@dataclass(frozen=True)
class StrategyEvaluation:
    applicable: tuple[str, ...]
    scores: Mapping[str, float]
    token_agreement: Mapping[str, float]
    conflicts: tuple[str, ...]
    eligible: bool


def _evaluate_strategies(left: NameRep, right: NameRep, config: Config,
                         *, allow_weak_alias: bool = False,
                         ignore_citation_provenance: bool = False) -> StrategyEvaluation:
    """Avalia estratégias não-citação sem escolher a evidência final.

    ``allow_weak_alias`` é usado somente para uma representação de citação
    explicitamente fornecida como alias de um registro completo. Ele não torna
    dois nomes completos abreviados informativos.
    """
    if not left.evaluable or not right.evaluable:
        return StrategyEvaluation((), {}, {}, ("INSUFFICIENT_NAME",), False)
    applicable: list[str] = []
    evidence_scores: dict[str, float] = {}
    token_agreements: dict[str, float] = {}
    weak_left = _weak_initial_rep(left, config)
    weak_right = _weak_initial_rep(right, config)
    surname_ok = _surname_compatible(left, right, config.surname_fuzzy_threshold)
    citation_disabled = (not config.citation and not ignore_citation_provenance
                         and (left.representation_kind == "citation" or right.representation_kind == "citation"))
    weak_full_pair = (weak_left and weak_right and left.representation_kind == "full"
                      and right.representation_kind == "full" and not allow_weak_alias)
    if config.exact and left.normalized == right.normalized and not (weak_left or weak_right) and not citation_disabled:
        applicable.append("exact")
        evidence_scores["exact"] = STRATEGY_WEIGHTS["exact"]
        token_agreements["exact"] = 1.0
    # Inversão estrutural exige que uma representação tenha sido explicitamente
    # escrita sobrenome-primeiro; a simples permutação dos tokens é apenas token.
    if (config.inversion and not citation_disabled and not weak_full_pair
            and left.comma_surname_first != right.comma_surname_first
            and surname_ok
            and Counter(left.tokens) == Counter(right.tokens)):
        applicable.append("surname_inversion")
        evidence_scores["surname_inversion"] = STRATEGY_WEIGHTS["surname_inversion"]
        token_agreements["surname_inversion"] = 1.0
    if config.tokens and not citation_disabled and surname_ok and not (weak_left or weak_right):
        token_score = _dice(_without_particles(left.tokens), _without_particles(right.tokens))
        given_common = sum((Counter(_without_particles(left.given_tokens)) & Counter(_without_particles(right.given_tokens))).values())
        if token_score >= config.fuzzy_token_threshold and given_common:
            applicable.append("token")
            evidence_scores["token"] = STRATEGY_WEIGHTS["token"]
            token_agreements["token"] = token_score
    full_conflict: str | None = None
    if config.abbreviations and not citation_disabled and not weak_full_pair and surname_ok:
        given_a, given_b = _without_particles(left.given_tokens), _without_particles(right.given_tokens)
        has_initial_token = any(len(token) == 1 for token in given_a + given_b)
        abbreviation_ok, abbreviation_agreement, abbreviation_conflict = _ordered_given_compatibility(given_a, given_b)
        if has_initial_token and abbreviation_ok and len(given_a) >= config.abbreviation_min_given:
            applicable.append("abbreviation")
            evidence_scores["abbreviation"] = STRATEGY_WEIGHTS["abbreviation"]
            token_agreements["abbreviation"] = abbreviation_agreement
        if has_initial_token and abbreviation_conflict:
            full_conflict = "CONFLICTING_INITIALS"
    structural_token_equivalence = "surname_inversion" in evidence_scores
    if surname_ok and left.given_tokens and right.given_tokens:
        given_compatible, _, given_conflict = _ordered_given_compatibility(left.given_tokens, right.given_tokens)
        if (not structural_token_equivalence and not given_compatible and given_conflict
                and all(len(token) > 1 for token in left.given_tokens + right.given_tokens)):
            full_conflict = "CONFLICTING_GIVEN_NAMES"
    if config.approximate and not citation_disabled and not weak_full_pair and surname_ok:
        left_surnames = _without_particles(left.surname_tokens)
        right_surnames = _without_particles(right.surname_tokens)
        surname_score = min((_jaro_winkler(a, b) for a, b in zip(left_surnames, right_surnames)), default=0.0)
        full_score = _jaro_winkler(left.normalized or "", right.normalized or "")
        if surname_score >= config.surname_fuzzy_threshold and full_score >= config.fuzzy_threshold and full_conflict is None:
            applicable.append("approximate")
            evidence_scores["approximate"] = STRATEGY_WEIGHTS["approximate"]
            token_agreements["approximate"] = full_score
    if full_conflict is not None:
        return StrategyEvaluation(tuple(applicable), evidence_scores, token_agreements, (full_conflict,), False)
    return StrategyEvaluation(tuple(applicable), evidence_scores, token_agreements, (), bool(evidence_scores))


def compare_names(left: NameRep, right: NameRep, config: Config | None = None,
                  citation: NameRep | None = None) -> NameEvidence:
    """Compara nomes sem somar estratégias e preservando suas proveniências."""
    config = config or Config()
    base = _evaluate_strategies(left, right, config)
    applicable = list(base.applicable)
    evidence_scores = dict(base.scores)
    token_agreements = dict(base.token_agreement)
    conflicts = base.conflicts
    citation_evidence: StrategyEvaluation | None = None
    citation_is_exact = False

    if config.citation and citation is not None and citation.evaluable and not conflicts:
        # A citação fornecida é um alias explícito. Sua avaliação interna não
        # deve ser confundida com a desativação da estratégia pública citation.
        citation_config = Config(**{**asdict(config), "citation": False})
        citation_evidence = _evaluate_strategies(
            citation, right, citation_config,
            allow_weak_alias=True, ignore_citation_provenance=True,
        )
        if citation_evidence.eligible:
            applicable.append("citation")
            citation_is_exact = citation.normalized == right.normalized
            evidence_scores["citation"] = STRATEGY_WEIGHTS["citation"]
            token_agreements["citation"] = citation_evidence.token_agreement.get(
                max(citation_evidence.scores, key=citation_evidence.scores.get), 0.0
            )
            for strategy in citation_evidence.applicable:
                if strategy not in applicable:
                    applicable.append(strategy)

    # Representação explicitamente marcada como citation pode ser selecionada
    # como citation, mas nunca deve depender de uma chave inexistente.
    if (config.citation and left.representation_kind == "citation"
            and left.normalized == right.normalized and base.eligible):
        if "citation" not in applicable:
            applicable.append("citation")
        evidence_scores["citation"] = STRATEGY_WEIGHTS["citation"]
        token_agreements["citation"] = 1.0
        citation_is_exact = True

    if conflicts:
        return NameEvidence("REJEITADO", 0.0, "rejeitado", left.normalized or "", right.normalized or "", 0.0,
                            conflicts, False, tuple(applicable))
    if not evidence_scores:
        return NameEvidence("REJEITADO", 0.0, "rejeitado", left.normalized or "", right.normalized or "", 0.0,
                            ("NO_CONSERVATIVE_EVIDENCE",), False, tuple(applicable))
    if citation_is_exact or (left.representation_kind == "citation" and "exact" in evidence_scores):
        strategy = "citation"
    else:
        strategy = max(evidence_scores, key=lambda name: (evidence_scores[name], -list(STRATEGY_WEIGHTS).index(name)))
    score = evidence_scores[strategy]
    token_agreement = token_agreements.get(strategy, 1.0)
    representation_left = citation.normalized if strategy == "citation" and citation else left.normalized
    return NameEvidence(strategy, score, "muito_alta" if score >= .97 else "alta" if score >= .88 else "media",
                        representation_left or "", right.normalized or "", token_agreement, (), True, tuple(applicable))


def _hungarian_max(weights: list[list[float]]) -> list[int]:
    """Assignment ótimo em O(n³), com matriz quadrada e atribuições dummy."""
    n = len(weights)
    if not n: return []
    max_weight = max((max(row) for row in weights), default=0.0)
    cost = [[max_weight - value for value in row] for row in weights]
    u, v, p, way = [0.0] * (n + 1), [0.0] * (n + 1), [0] * (n + 1), [0] * (n + 1)
    for i in range(1, n + 1):
        p[0], j0 = i, 0
        minv, used = [math.inf] * (n + 1), [False] * (n + 1)
        while True:
            used[j0] = True; i0 = p[j0]; delta = math.inf; j1 = 0
            for j in range(1, n + 1):
                if not used[j]:
                    cur = cost[i0 - 1][j - 1] - u[i0] - v[j]
                    if cur < minv[j]: minv[j], way[j] = cur, j0
                    if minv[j] < delta: delta, j1 = minv[j], j
            for j in range(n + 1):
                if used[j]: u[p[j]] += delta; v[j] -= delta
                else: minv[j] -= delta
            j0 = j1
            if p[j0] == 0: break
        while True:
            j1 = way[j0]; p[j0] = p[j1]; j0 = j1
            if j0 == 0: break
    assignment = [-1] * n
    for j in range(1, n + 1):
        if p[j]: assignment[p[j] - 1] = j - 1
    return assignment


def align_authors(left: Sequence[AuthorRecord], right: Sequence[AuthorRecord], config: Config | None = None) -> tuple[list[Alignment], int]:
    config = config or Config()
    n = max(len(left), len(right))
    if not n: return [], 0
    weights = [[0.0] * n for _ in range(n)]
    evidence: dict[tuple[int, int], NameEvidence] = {}
    for i, author_a in enumerate(left):
        for j, author_b in enumerate(right):
            ev = compare_names(author_a.rep or normalize_name(None), author_b.rep or normalize_name(None), config=config, citation=author_a.citation_rep)
            if ev.eligible and ev.score >= config.minimum_edge_weight:
                weights[i][j] = ev.score
                evidence[i, j] = ev
    result: list[Alignment] = []
    for i, j in enumerate(_hungarian_max(weights)[:len(left)]):
        if 0 <= j < len(right) and weights[i][j] > 0:
            result.append(Alignment(i, j, evidence[i, j]))
    ambiguous = 0
    for i, row in enumerate(weights[:len(left)]):
        positive = sorted((value for value in row if value > 0), reverse=True)
        if len(positive) > 1 and positive[0] == positive[1]: ambiguous += 1
    return result, ambiguous


def classify_authorship(l_count: int, s_count: int, matches: int) -> str:
    if not l_count or not s_count: return "AUTORIA_INSUFICIENTE"
    if matches == 0: return "SEM_AUTORES_COMUNS"
    if matches == l_count == s_count: return "AUTORIA_IDENTICA"
    if matches == min(l_count, s_count): return "AUTORIA_CONTIDA"
    return "AUTORIA_PARCIAL"


def publication_metrics(left: Sequence[AuthorRecord], right: Sequence[AuthorRecord], config: Config | None = None) -> dict[str, Any]:
    alignment, ambiguous = align_authors(left, right, config)
    l_count, s_count, m = len(left), len(right), len(alignment)
    if not l_count or not s_count:
        return {"l": l_count, "s": s_count, "m": m, "w": None, "dice": None, "weighted_dice": None,
                "jaccard": None, "overlap": None, "coverage_lattes": None, "coverage_sucupira": None,
                "classification": "AUTORIA_INSUFICIENTE", "evidence_strength": "insufficient",
                "exact_authorship_equality": False, "ambiguous": ambiguous, "ambiguity_scope": "local_alignment_tie", "alignments": alignment}
    w = sum(a.evidence.score for a in alignment)
    counts = Counter(a.evidence.strategy for a in alignment)
    strategies = {a.evidence.strategy for a in alignment}
    evidence_strength = "none" if m == 0 else ("exact" if strategies <= {"exact", "surname_inversion"} else "approximate_or_abbreviated")
    return {"l": l_count, "s": s_count, "m": m, "w": w, "dice": 2*m/(l_count+s_count),
            "weighted_dice": 2*w/(l_count+s_count), "jaccard": m/(l_count+s_count-m) if l_count+s_count-m else None,
            "overlap": m/min(l_count,s_count), "coverage_lattes": m/l_count, "coverage_sucupira": m/s_count,
            "classification": classify_authorship(l_count, s_count, m), "ambiguous": ambiguous,
            "ambiguity_scope": "local_alignment_tie",
            "evidence_strength": evidence_strength,
            "exact_authorship_equality": m == l_count == s_count and evidence_strength == "exact",
            "counts": counts, "alignments": alignment}


def _baseline_name_set(rows: Sequence[Mapping[str, Any]]) -> set[str]:
    """Equivalente isolado ao normalizador V1, usando apenas nome completo."""
    result: set[str] = set()
    for row in rows:
        normalized = normalize_name(row.get("name"), representation_kind="full").normalized
        if normalized:
            result.add(normalized)
    return result


def baseline_metrics(left: Sequence[Mapping[str, Any]] | Sequence[AuthorRecord],
                     right: Sequence[Mapping[str, Any]] | Sequence[AuthorRecord]) -> dict[str, Any]:
    """Baseline V1: nomes completos não vazios, normalizados e deduplicados."""
    if left and isinstance(left[0], AuthorRecord):
        left_names = {normalize_name(a.original_name).normalized for a in left if a.original_name and normalize_name(a.original_name).normalized}  # type: ignore[index]
    else:
        left_names = _baseline_name_set(left)  # type: ignore[arg-type]
    if right and isinstance(right[0], AuthorRecord):
        right_names = {normalize_name(a.original_name).normalized for a in right if a.original_name and normalize_name(a.original_name).normalized}  # type: ignore[index]
    else:
        right_names = _baseline_name_set(right)  # type: ignore[arg-type]
    if not left_names or not right_names:
        return {"baseline_m": 0, "baseline_dice": None, "baseline_classification": "AUTORIA_INSUFICIENTE"}
    common = len(left_names & right_names)
    return {"baseline_m": common, "baseline_dice": 2 * common / (len(left_names) + len(right_names)),
            "baseline_classification": classify_authorship(len(left_names), len(right_names), common)}


def v2_exact_only_config(config: Config | None = None) -> Config:
    base = config or Config()
    return Config(**{**asdict(base), "exact": True, "inversion": False, "tokens": False,
                     "abbreviations": False, "citation": False, "approximate": False})


def parse_production_id(value: Any) -> int:
    """Valida o texto de produção antes de usá-lo em ANY(bigint[])."""
    if value is None or not re.fullmatch(r"[0-9]+", str(value).strip()):
        raise ValueError(f"id_producao inválido: {value!r}")
    number = int(str(value).strip())
    if number > 9_223_372_036_854_775_807:
        raise ValueError(f"id_producao fora do bigint PostgreSQL: {value!r}")
    return number


@dataclass(frozen=True)
class Group:
    title: str
    year: int


def rank_candidates(results: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    def scientific_key(row: Mapping[str, Any]) -> tuple[float, float, int, float]:
        return tuple(round(float(value), SCORE_PRECISION) for value in (
            row["weighted_dice"], row["dice"], row["m"],
            min(row["coverage_lattes"], row["coverage_sucupira"])))  # type: ignore[return-value]

    positive = [r for r in results if r.get("m", 0) > 0 and r.get("weighted_dice") is not None]
    positive.sort(key=lambda r: (*tuple(-value if isinstance(value, (int, float)) else value for value in scientific_key(r)), str(r["production_id"])))
    previous_key: tuple[float, float, int, float] | None = None
    rank = 0
    for row in positive:
        key = scientific_key(row)
        if key != previous_key:
            rank += 1
            previous_key = key
        row["candidate_rank"] = rank
        row["scientific_rank_key"] = key
        row["best_positive"] = rank == 1
    if positive:
        best_key = scientific_key(positive[0])
        next_keys = sorted({scientific_key(row) for row in positive if scientific_key(row) != best_key}, reverse=True)
        best_score = best_key[0]
        row_margin = best_score - next_keys[0][0] if next_keys else None
        for row in positive:
            if scientific_key(row) == best_key:
                row["score_margin"] = row_margin
    for row in results:
        row.setdefault("candidate_rank", None)
        row.setdefault("best_positive", False)
        row.setdefault("score_margin", None)
    # A presentation order is applied only after scientific rank calculation.
    return sorted(results, key=lambda r: (r.get("candidate_rank") is None, r.get("candidate_rank") or math.inf, str(r["production_id"])))


def select_top_groups(rows: Sequence[Mapping[str, Any]], top: int) -> list[Group]:
    counts: dict[tuple[str, int], tuple[set[Any], set[Any]]] = {}
    for row in rows:
        key = (str(row["title"]), int(row["year"]))
        counts.setdefault(key, (set(), set()))[0].add(row["article_id"])
        counts[key][1].add(row["production_id"])
    ordered = sorted(counts, key=lambda k: (-len(counts[k][1]), -len(counts[k][0]), k[0], k[1]))
    return [Group(*key) for key in ordered[:top]]


def _params(prefix: str) -> dict[str, str]:
    env = "POSTGRES" if prefix == "POSTGRES" else "POSTGRES_SUCUPIRA"
    names = {"host": "HOST", "port": "PORT", "dbname": "DATABASE", "user": "USER", "password": "PASSWORD"}
    missing = [f"{env}_{suffix}" for suffix in names.values() if not os.getenv(f"{env}_{suffix}")]
    if missing: raise RuntimeError("Variáveis de conexão ausentes: " + ", ".join(missing))
    return {key: os.environ[f"{env}_{suffix}"] for key, suffix in names.items()}


def connect(prefix: str, application_name: str):
    if psycopg2 is None: raise RuntimeError("psycopg2 não está instalado")
    return psycopg2.connect(**_params(prefix), application_name=application_name, options="-c default_transaction_read_only=on")


def connect_databases():
    """Abre as conexões de forma que a primeira seja fechada se a segunda falhar."""
    first = connect("POSTGRES", "validar_autoria_matches_v2_lattes")
    try:
        second = connect("POSTGRES_SUCUPIRA", "validar_autoria_matches_v2_sucupira")
    except Exception:
        first.close()
        raise
    return first, second


@contextmanager
def cursor(connection) -> Iterator[Any]:
    cur = connection.cursor()
    try: yield cur
    finally: cur.close()


def fetch_rows(connection, query: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    with cursor(connection) as cur:
        cur.execute(query, params); return cur.fetchall()


def select_groups(connection, title: str | None, year: int | None, top: int | None) -> list[Group]:
    if title is not None:
        rows = fetch_rows(connection, "SELECT titulo_lattes, ano_lattes FROM integracao.matching_titulos WHERE classificacao='MATCH' AND titulo_lattes=%s AND ano_lattes=%s", (title, year))
    else:
        rows = fetch_rows(connection, """SELECT v.titulo_lattes, v.ano_lattes FROM integracao.validacao_matches v
            JOIN integracao.matching_titulos t USING (titulo_lattes, ano_lattes) WHERE t.classificacao='MATCH'
            GROUP BY v.titulo_lattes, v.ano_lattes ORDER BY COUNT(DISTINCT v.id_producao) DESC,
            MAX(t.qtd_ids_lattes) DESC, v.titulo_lattes ASC, v.ano_lattes ASC LIMIT %s""", (top,))
    return [Group(str(r[0]), int(r[1])) for r in rows]


def retrieve_group(connection, group: Group) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    articles = fetch_rows(connection, "SELECT DISTINCT id_artigo_lattes, lattes, titulo FROM integracao.camada2_pendentes_lattes WHERE titulo_normalizado_v2=%s AND ano_normalizado=%s ORDER BY id_artigo_lattes", (group.title, group.year))
    candidates = fetch_rows(connection, """SELECT DISTINCT ON (id_producao) id, id_producao, ano_sucupira, diferenca_ano, principal, etapa, regra, nota
        FROM integracao.validacao_matches WHERE titulo_lattes=%s AND ano_lattes=%s ORDER BY id_producao, id""", (group.title, group.year))
    return ([{"article_id": r[0], "lattes": r[1], "title": r[2]} for r in articles],
            [{"production_id": parse_production_id(r[1]), "year": r[2], "year_difference": r[3], "principal_original": r[4], "validation_id": r[0], "etapa": r[5], "regra": r[6], "title_score": r[7]} for r in candidates])


def retrieve_authors(connection, ids: Sequence[Any], sucupira: bool, batch_size: int = 5000) -> dict[Any, list[dict[str, Any]]]:
    result: dict[Any, list[dict[str, Any]]] = defaultdict(list)
    ids = list(dict.fromkeys(ids))
    if not ids: return result
    if sucupira:
        query = "SELECT id_producao, id_pessoa, nome_autor, ordem_autoria FROM public.autores_producao WHERE id_producao=ANY(%s) ORDER BY id_producao, ordem_autoria NULLS LAST, id_pessoa NULLS LAST, nome_autor"
    else:
        query = "SELECT id, id_artigo, nome_coautor, nome_citacao, ordem_autoria FROM public.autores_artigo_limpos WHERE id_artigo=ANY(%s) ORDER BY id_artigo, ordem_autoria NULLS LAST, id"
    for start in range(0, len(ids), batch_size):
        for row in fetch_rows(connection, query, (list(ids[start:start+batch_size]),)):
            if sucupira:
                production_id, person_id, name, author_order = row
                # A produção identifica a publicação, não a linha de autoria.
                # A chave composta permanece estável mesmo quando id_pessoa é nulo.
                occurrence = len(result[production_id])
                record_id = f"{production_id}:{person_id if person_id is not None else 'none'}:{author_order if author_order is not None else 'none'}:{occurrence}"
                result[production_id].append({"record_id": record_id, "person_id": person_id, "name": name, "order": author_order})
            else: result[row[1]].append({"record_id": row[0], "name": row[2], "citation": row[3], "order": row[4]})
    return result


def make_authors(rows: Sequence[Mapping[str, Any]], sucupira: bool) -> list[AuthorRecord]:
    authors = []
    for row in rows:
        full_rep = normalize_name(row.get("name"))
        citation = None if sucupira else normalize_name(row.get("citation"), representation_kind="citation")
        citation_only = not sucupira and not full_rep.evaluable and citation is not None and citation.evaluable
        rep = normalize_name(row.get("citation"), representation_kind="citation") if citation_only else full_rep
        flags = list(rep.flags)
        if citation_only:
            flags.append("CITATION_ONLY")
        if not rep.evaluable: flags.append("NOT_EVALUABLE")
        authors.append(AuthorRecord(row.get("record_id"), row.get("name"), row.get("citation"), row.get("person_id"), row.get("order"), rep, citation, flags, "citation" if citation_only else "full"))
    # Não funde nomes iguais: repetição pode ser erro de origem ou homônimo e permanece auditável.
    return [a for a in authors if a.rep and a.rep.evaluable]


def json_value(value: Any) -> Any:
    if isinstance(value, Counter): return dict(value)
    if isinstance(value, (tuple, set)): return list(value)
    if isinstance(value, Alignment): return {"left_index": value.left_index, "right_index": value.right_index, "evidence": asdict(value.evidence)}
    return value


def write_csv(path: Path, rows: Iterable[Mapping[str, Any]], fields: Sequence[str]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore"); writer.writeheader()
        for row in rows: writer.writerow({field: json.dumps(row[field], ensure_ascii=False) if isinstance(row.get(field), (list, dict, tuple)) else row.get(field) for field in fields})


def output_dir(requested: str | None) -> Path:
    base = Path(requested) if requested else Path("resultados/validacao_autoria_v2") / datetime.now().strftime("%Y%m%d_%H%M%S")
    candidate = base; index = 1
    while candidate.exists(): candidate = Path(f"{base}_{index:02d}"); index += 1
    candidate.mkdir(parents=True); return candidate


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Validação conservadora de autoria, metodologia autoria-v2")
    group = p.add_mutually_exclusive_group(required=True); group.add_argument("--titulo"); group.add_argument("--top-ambiguous", type=int)
    p.add_argument("--ano", type=int); p.add_argument("--dry-run", action="store_true"); p.add_argument("--output-dir")
    p.add_argument("--batch-size", type=int, default=5000); p.add_argument("--max-comparisons", type=int, default=DEFAULT_MAX_COMPARISONS)
    p.add_argument("--verbose", action="store_true"); p.add_argument("--config"); p.add_argument("--matching-profile", choices=("conservative", "exploratory"), default="conservative")
    p.add_argument("--compare-baseline", action="store_true"); p.add_argument("--audit-seed", type=int, default=20261201)
    args = p.parse_args(argv)
    if args.titulo is not None and args.ano is None: p.error("--ano é obrigatório com --titulo")
    if args.titulo is None and args.ano is not None: p.error("--ano só pode ser usado com --titulo")
    if args.top_ambiguous is not None and args.top_ambiguous < 1: p.error("--top-ambiguous deve ser positivo")
    if args.batch_size < 1 or args.max_comparisons < 1: p.error("limites devem ser positivos")
    return args


def dry_plan(groups: Sequence[Group], counts: Mapping[Group, tuple[int, int]], limit: int) -> dict[str, Any]:
    plan = [{"title": g.title, "year": g.year, "lattes_articles": counts[g][0], "sucupira_candidates": counts[g][1], "expected_comparisons": counts[g][0]*counts[g][1], "completed_comparisons": 0} for g in groups]
    total = sum(x["expected_comparisons"] for x in plan)
    return {"groups": plan, "total_expected_comparisons": total, "limit": limit, "exceeds_limit": total > limit}


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv); logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)s: %(message)s")
    started = time.perf_counter(); lattes = sucupira = None
    try:
        config = Config.from_profile(args.matching_profile)
        if args.config:
            config = Config(**{**asdict(config), **json.loads(Path(args.config).read_text(encoding="utf-8"))})
        lattes, sucupira = connect_databases()
        groups = select_groups(lattes, args.titulo, args.ano, args.top_ambiguous)
        if not groups:
            raise RuntimeError("Nenhum grupo MATCH foi selecionado")
        counts: dict[Group, tuple[int, int]] = {}
        cached: dict[Group, tuple[list[dict[str, Any]], list[dict[str, Any]]]] = {}
        for group in groups:
            cached[group] = retrieve_group(lattes, group); counts[group] = (len(cached[group][0]), len(cached[group][1]))
        plan = dry_plan(groups, counts, args.max_comparisons)
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        if args.dry_run: return 0
        if plan["exceeds_limit"]: raise RuntimeError("plano excede --max-comparisons; nenhum resultado foi processado")
        out = output_dir(args.output_dir); pairs: list[dict[str, Any]] = []; articles_summary: list[dict[str, Any]] = []
        all_lattes_ids = [a["article_id"] for value in cached.values() for a in value[0]]; all_prod_ids = [c["production_id"] for value in cached.values() for c in value[1]]
        lat_rows = retrieve_authors(lattes, all_lattes_ids, False, args.batch_size); suc_rows = retrieve_authors(sucupira, all_prod_ids, True, args.batch_size)
        prepared_lattes = {key: make_authors(rows, False) for key, rows in lat_rows.items()}
        prepared_sucupira = {key: make_authors(rows, True) for key, rows in suc_rows.items()}
        for group in groups:
            articles, candidates = cached[group]
            for article in articles:
                left = prepared_lattes.get(article["article_id"], []); results = []
                for candidate in candidates:
                    raw_right = suc_rows.get(candidate["production_id"], [])
                    right = prepared_sucupira.get(candidate["production_id"], []); metrics = publication_metrics(left, right, config)
                    row = {**candidate, "title": group.title, "group_year": group.year, "article_id": article["article_id"], "principal_original": candidate.get("principal_original"), "raw_lattes_authors": len(lat_rows.get(article["article_id"], [])), "raw_sucupira_authors": len(raw_right), "effective_lattes_authors": len(left), "effective_sucupira_authors": len(right), "citation_only_lattes_authors": sum(a.representation_kind == "citation" for a in left), **metrics}
                    strategy_counts = metrics.get("counts", Counter())
                    row.update({f"matches_{name}": strategy_counts.get(name, 0) for name in ("exact", "surname_inversion", "token", "abbreviation", "citation", "approximate")})
                    if args.compare_baseline:
                        row.update(baseline_metrics(lat_rows.get(article["article_id"], []), raw_right))
                        exact_only = publication_metrics(left, right, v2_exact_only_config(config))
                        row.update({"v2_exact_only_m": exact_only["m"],
                                    "v2_exact_only_classification": exact_only["classification"]})
                    else:
                        row.update({"baseline_m": None, "baseline_dice": None, "baseline_classification": None})
                    results.append(row)
                rank_candidates(results); pairs.extend(results)
                positive = [r for r in results if r.get("best_positive")]; best = positive[0] if positive else None
                articles_summary.append({"title": group.title, "year": group.year, "article_id": article["article_id"], "evaluated_candidates": len(results), "positive_candidates": sum(r.get("m", 0)>0 for r in results), "complete_candidates": sum(r.get("classification")=="AUTORIA_IDENTICA" for r in results), "partial_candidates": sum(r.get("classification")=="AUTORIA_PARCIAL" for r in results), "best_weighted_dice": best.get("weighted_dice") if best else None, "score_margin": best.get("score_margin") if best else None, "tied_best_positive": len(positive), "best_candidate_ids": [r["production_id"] for r in positive], "resolution_status": "unique_best_positive" if len(positive)==1 else "tied_best_positive" if positive else "no_positive_candidate"})
        if len(pairs) != plan["total_expected_comparisons"]:
            raise RuntimeError(f"comparações incompletas: esperadas={plan['total_expected_comparisons']} concluídas={len(pairs)}")
        write_outputs(out, groups, counts, pairs, articles_summary, lat_rows, suc_rows, prepared_lattes, prepared_sucupira, config, started, plan, args.compare_baseline)
        print(f"Resultados V2 gravados em {out}; comparações concluídas: {len(pairs):,}")
        return 0
    except (OSError, ValueError, RuntimeError) as error:
        LOGGER.error("Falha na validação V2: %s", error); return 1
    finally:
        for connection in (lattes, sucupira):
            if connection is not None: connection.close()


def write_outputs(out: Path, groups: Sequence[Group], counts: Mapping[Group, tuple[int, int]], pairs: Sequence[Mapping[str, Any]], article_summary: Sequence[Mapping[str, Any]], lat_rows: Mapping[Any, Sequence[Mapping[str, Any]]], suc_rows: Mapping[Any, Sequence[Mapping[str, Any]]], prepared_lattes: Mapping[Any, Sequence[AuthorRecord]], prepared_sucupira: Mapping[Any, Sequence[AuthorRecord]], config: Config, started: float, plan: Mapping[str, Any], compare_baseline: bool = False) -> None:
    group_rows = [{"titulo_normalizado": g.title, "ano": g.year, "qtd_lattes": counts[g][0], "qtd_sucupira": counts[g][1], "comparacoes_esperadas": counts[g][0]*counts[g][1], "comparacoes_concluidas": sum(1 for p in pairs if p["title"]==g.title and p["group_year"]==g.year)} for g in groups]
    write_csv(out/"grupos_selecionados.csv", group_rows, group_rows[0].keys() if group_rows else ("titulo_normalizado",))
    pair_fields = ["title","group_year","article_id","production_id","principal_original","year","year_difference","raw_lattes_authors","raw_sucupira_authors","effective_lattes_authors","effective_sucupira_authors","citation_only_lattes_authors","l","s","m","w","dice","weighted_dice","jaccard","overlap","coverage_lattes","coverage_sucupira","classification","evidence_strength","exact_authorship_equality","ambiguous","ambiguity_scope","matches_exact","matches_surname_inversion","matches_token","matches_abbreviation","matches_citation","matches_approximate","candidate_rank","scientific_rank_key","best_positive","score_margin","baseline_m","baseline_dice","baseline_classification","v2_exact_only_m","v2_exact_only_classification"]
    write_csv(out/"validacao_autoria_pares.csv", pairs, pair_fields)
    write_csv(out/"resumo_por_artigo.csv", article_summary, article_summary[0].keys() if article_summary else ("article_id",))
    group_summary = []
    for g in groups:
        ps = [p for p in pairs if p["title"]==g.title and p["group_year"]==g.year]
        available_weighted = [p["weighted_dice"] for p in ps if p["weighted_dice"] is not None]
        group_summary.append({"title":g.title,"year":g.year,"publication_pairs":len(ps),"positive_pairs":sum(p["m"]>0 for p in ps),"classification_distribution":dict(Counter(p["classification"] for p in ps)),"strategy_distribution":dict(Counter(a.evidence.strategy for p in ps for a in p.get("alignments",[]))),"mean_weighted_dice":sum(available_weighted)/len(available_weighted) if available_weighted else None})
    write_csv(out/"resumo_por_grupo.csv", group_summary, group_summary[0].keys() if group_summary else ("title",))
    alignments = []
    for p in pairs:
        for a in p.get("alignments",[]):
            left_author = prepared_lattes.get(p["article_id"], [])[a.left_index] if a.left_index < len(prepared_lattes.get(p["article_id"], [])) else AuthorRecord(None, None)
            right_author = prepared_sucupira.get(p["production_id"], [])[a.right_index] if a.right_index < len(prepared_sucupira.get(p["production_id"], [])) else AuthorRecord(None, None)
            alignments.append({"article_id":p["article_id"],"production_id":p["production_id"],"lattes_author_record_id":left_author.record_id,"sucupira_author_record_id":right_author.record_id,"lattes_name":left_author.original_name,"sucupira_name":right_author.original_name,"lattes_citation":left_author.citation_name,"lattes_representation_kind":left_author.representation_kind,"sucupira_person_id":right_author.person_id,"strategy":a.evidence.strategy,"additional_strategies":a.evidence.applicable_strategies,"score":a.evidence.score,"confidence":a.evidence.confidence,"conflicts":a.evidence.conflicts,"left_representation":a.evidence.left_representation,"right_representation":a.evidence.right_representation})
    write_csv(out/"alinhamento_autores.csv", alignments, ("article_id", "production_id", "lattes_author_record_id", "sucupira_author_record_id", "lattes_name", "sucupira_name", "lattes_citation", "lattes_representation_kind", "sucupira_person_id", "strategy", "additional_strategies", "score", "confidence", "conflicts", "left_representation", "right_representation"))
    lattes_output = []
    for key, rows in lat_rows.items():
        for row in rows:
            rep = normalize_name(row.get("name")); citation_rep = normalize_name(row.get("citation"))
            lattes_output.append({"article_id": key, **row, "normalized": rep.normalized, "reordered_normalized": rep.reordered_normalized, "tokens": rep.tokens, "surname_tokens": rep.surname_tokens, "given_tokens": rep.given_tokens, "citation_normalized": citation_rep.normalized, "representation_kind": "citation" if (not rep.evaluable and citation_rep.evaluable) else "full", "evaluable": rep.evaluable or citation_rep.evaluable, "flags": rep.flags})
    sucupira_output = []
    for key, rows in suc_rows.items():
        for row in rows:
            rep = normalize_name(row.get("name"))
            sucupira_output.append({"production_id": key, **row, "normalized": rep.normalized, "reordered_normalized": rep.reordered_normalized, "tokens": rep.tokens, "surname_tokens": rep.surname_tokens, "given_tokens": rep.given_tokens, "evaluable": rep.evaluable, "flags": rep.flags})
    write_csv(out/"autoria_lattes.csv", lattes_output, ("article_id","record_id","name","citation","order","normalized","reordered_normalized","tokens","surname_tokens","given_tokens","citation_normalized","representation_kind","evaluable","flags"))
    write_csv(out/"autoria_sucupira.csv", sucupira_output, ("production_id","record_id","person_id","name","order","normalized","reordered_normalized","tokens","surname_tokens","given_tokens","evaluable","flags"))
    summary = {"methodology_version":METHODOLOGY_VERSION,"execution_timestamp":datetime.now(timezone.utc).isoformat(),"configuration":asdict(config),"selected_groups":[asdict(g) for g in groups],"expected_comparisons":plan["total_expected_comparisons"],"completed_comparisons":len(pairs),"processing_seconds":round(time.perf_counter()-started,3),"warnings":["Top-20 é amostra extrema de ambiguidade e não representa todos os MATCH.","principal_original foi preservado apenas como proveniência."],"completion_status":"completed"}
    (out/"configuracao_experimento.json").write_text(json.dumps(asdict(config),ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    (out/"resumo_experimento.json").write_text(json.dumps(summary,ensure_ascii=False,indent=2,default=json_value)+"\n",encoding="utf-8")
    if compare_baseline:
        comparison = [{"article_id": p["article_id"], "production_id": p["production_id"], "v1_positive": bool(p.get("baseline_m")), "v2_positive": bool(p.get("m")), "classification_changed": p.get("baseline_classification") != p.get("classification"), "dice_change": (p.get("dice") - p.get("baseline_dice")) if p.get("dice") is not None and p.get("baseline_dice") is not None else None} for p in pairs]
        write_csv(out/"comparacao_v1_v2.csv", comparison, ("article_id","production_id","v1_positive","v2_positive","classification_changed","dice_change"))


if __name__ == "__main__":
    raise SystemExit(main())
