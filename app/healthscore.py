"""
healthscore.py — El motor analítico de salud del sistema.

Implementa un motor de puntuación (scoring) basado en una arquitectura funcional de 
"Pipeline". La lógica separa la recolección de datos (SystemMetrics) de la 
evaluación (Scorer) y la generación de sugerencias (RecommendationRule).

El proceso de cálculo sigue tres pasos fundamentales:
1. Normalización: Conversión de métricas crudas (ej: MB, %) a un ratio [0.0, 1.0].
2. Ponderación: Aplicación de pesos definidos en WEIGHTS al ratio normalizado.
3. Evaluación: Ejecución de reglas condicionales para emitir recomendaciones.

Seguridad: Todas las entradas son validadas contra inyecciones y términos sensibles.
Los cálculos utilizan decoradores para asegurar que solo se procesen métricas permitidas.
"""

from __future__ import annotations
from dataclasses import dataclass, field
from typing import Dict, List, Any, Final, NamedTuple, Annotated, Callable, TypeAlias, Protocol, Tuple, Union
from types import MappingProxyType
from enum import Enum
from pathlib import Path
import math
import string
import sys
import unicodedata
from functools import lru_cache, wraps

# --- Tipos y Alias de Legibilidad ---
ScoreMap: TypeAlias = Dict[str, float]
NormalizedRatio: TypeAlias = Annotated[float, "Rango [0.0 (crítico), 1.0 (óptimo)]"]
MetricKey: TypeAlias = str
ScoreContribution: TypeAlias = int
RecommendationList: TypeAlias = List[str]

# --- Protocolos de Evaluación ---

class Scorer(Protocol):
    """
    Define el contrato para las funciones de normalización.
    
    Cada implementador debe recibir un objeto SystemMetrics y retornar un valor 
    flotante entre 0.0 (estado crítico) y 1.0 (estado óptimo).
    """
    def __call__(self, metrics: SystemMetrics) -> NormalizedRatio: ...

# --- Constantes de Seguridad y Validación ---
_ALLOWED_CHARS: Final[set[str]] = set(string.ascii_letters + string.digits + " .,:()-_%")
_BLOCKED_TERMS: Final[frozenset[str]] = frozenset([
    "system32", "windows", "admin", "c:\\", "system", "kernel", "path", 
    "root", "drive", "user", "profile", "appdata", "programdata", "exe", "dll",
    "boot", "users", "admin", "secret", "private"
])
_MAX_MSG_LEN: Final[int] = 128

# Límites físicos para validar la integridad de las métricas recibidas (Inmutables)
_METRIC_LIMITS: Final[MappingProxyType[str, Tuple[float, float]]] = MappingProxyType({
    "junk_mb": (0.0, 1048576.0),
    "duplicate_mb": (0.0, 1048576.0),
    "suspicious_count": (0.0, 5000.0),
    "suspicious_warnings": (0.0, 5000.0),
    "startup_count": (0.0, 1000.0),
    "memory_available_percent": (0.0, 100.0),
    "disk_free_percent": (0.0, 100.0),
    "quarantined_count": (0.0, 10000.0)
})

_VALIDATION_KEYS: Final[Tuple[str, ...]] = (
    "junk_mb", "suspicious_count", "suspicious_warnings", 
    "memory_available_percent", "disk_free_percent", 
    "duplicate_mb", "startup_count"
)
_ALL_METRICS: Final[frozenset[str]] = frozenset(_VALIDATION_KEYS + ("quarantined_count",))

# --- Utilidades de Validación ---

def _is_finite_numeric(val: Any) -> bool:
    """Valida que un objeto sea un número real finito, excluyendo booleanos y NaN."""
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    return math.isfinite(float(val))

def _validate_numeric(value: Any, default: float, min_val: float, max_val: float) -> float:
    """Aplica límites físicos: Recorta valores fuera de rango para evitar inestabilidad."""
    try:
        val = float(value) if value is not None else default
        if not math.isfinite(val): return default
        low, high = (min_val, max_val) if min_val <= max_val else (max_val, min_val)
        return float(max(low, min(high, val)))
    except (ValueError, TypeError):
        return default

def _clamp(value: float, min_val: float = 0.0, max_val: float = 1.0) -> float:
    """Asegura matemáticamente que un resultado esté dentro del rango de normalización."""
    if not _is_finite_numeric(value): return min_val
    return float(max(min_val, min(max_val, value)))

def _is_potentially_unsafe(text: str) -> bool:
    """Detecta secuencias de escape y categorías Unicode 'Other' (C) peligrosas."""
    if any(c in text for c in ["\x1b", "\x9b", "\x07", "\x08"]): return True
    return any(unicodedata.category(c).startswith('C') for c in text)

# --- Decoradores de Seguridad ---

def _guard_calculation(func: Callable[..., float]) -> Callable[..., float]:
    """
    Interceptor para funciones de scoring: garantiza que cualquier error interno
    en la lógica matemática no propague excepciones y retorne un score neutro (0.0).
    """
    @wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> float:
        try:
            res = func(*args, **kwargs)
            return _clamp(float(res)) if _is_finite_numeric(res) else 0.0
        except (ValueError, ZeroDivisionError, TypeError):
            return 0.0
    return wrapper

def _guard_metric_access(func: Callable[[Any, str, Any], Any]) -> Callable[[Any, str, Any], Any]:
    """Interceptor de acceso a datos: valida que la clave solicitada sea parte de la lista permitida."""
    @wraps(func)
    def wrapper(instance: Any, field_name: str, default: Any = 0.0) -> Any:
        if not isinstance(field_name, str) or field_name not in _ALL_METRICS:
            return default
        return func(instance, field_name, default)
    return wrapper

def _is_sensitive_input(data: Any) -> bool:
    """Verifica si la cadena contiene términos prohibidos (prevención de fuga de información)."""
    if not isinstance(data, str): return False
    d_low = data.lower()
    return any(term in d_low for term in _BLOCKED_TERMS)

def _sanitize_msg(msg: Union[str, Any]) -> str:
    """
    Limpieza profunda de mensajes para la interfaz: normaliza caracteres, 
    filtra inyecciones y términos sensibles, y trunca para integridad UI.
    """
    if not isinstance(msg, str): return ""
    if len(msg) > (_MAX_MSG_LEN * 2) or _is_potentially_unsafe(msg): return ""
    
    normalized = unicodedata.normalize("NFKC", msg)
    if len(normalized) > _MAX_MSG_LEN: normalized = normalized[:_MAX_MSG_LEN]
    if _is_sensitive_input(normalized): return ""
    
    clean = "".join(char for char in normalized if char in _ALLOWED_CHARS)
    return clean.strip()

# --- Estructuras y Protocolos ---

class Grade(Enum):
    """Escala de calificación (A-F) basada en la puntuación porcentual final."""
    A = "A"; B = "B"; C = "C"; D = "D"; F = "F"

    @staticmethod
    def _get_letter(score: float) -> str:
        if score >= 90: return Grade.A.value
        if score >= 80: return Grade.B.value
        if score >= 65: return Grade.C.value
        if score >= 50: return Grade.D.value
        return Grade.F.value

    @classmethod
    def from_score(cls, score: Union[float, int, None]) -> str:
        if score is None or not _is_finite_numeric(score):
            return cls.F.value
        return cls._get_letter(float(score))

class RecommendationRule(NamedTuple):
    """Regla lógica: determina si emitir una recomendación según umbrales de métricas."""
    area: MetricKey
    threshold: float
    msg_factory: Callable[[SystemMetrics], str]
    is_triggered: Callable[[SystemMetrics, NormalizedRatio], bool]

class PipelineEntry(NamedTuple):
    """
    Nodo de procesamiento para el Pipeline de salud.
    
    Attributes:
        area: Identificador único de la categoría.
        weight: Peso relativo (1-100) usado para la media ponderada del score.
        scorer: Función de normalización (Raw -> [0.0, 1.0]).
        rules: Reglas asociadas para emitir alertas o consejos.
        formatted_label: Nombre para visualización en reportes.
    """
    area: MetricKey
    weight: int
    scorer: Scorer
    rules: Tuple[RecommendationRule, ...]
    formatted_label: str = ""

    def validate_integrity(self) -> bool:
        """Verifica que los componentes sean ejecutables."""
        return isinstance(self.weight, int) and callable(self.scorer)

# --- Parámetros de Configuración ---

_LIMIT_JUNK_MB: Final[float] = 5000.0        
_LIMIT_DUPLICATE_MB: Final[float] = 2000.0   
_LIMIT_STARTUP_COUNT: Final[int] = 20        
_LIMIT_RAM_PERCENT: Final[float] = 35.0      
_LIMIT_DISK_PERCENT: Final[float] = 25.0     

WARN_THRESHOLD_HIGH: Final[float] = 0.9
WARN_THRESHOLD_MED: Final[float] = 0.8
WARN_THRESHOLD_LOW: Final[float] = 0.6

WEIGHTS: Final[MappingProxyType[str, int]] = MappingProxyType({
    "seguridad": 30, "disco": 20, "memoria": 18, "basura": 14, "duplicados": 10, "arranque": 8,
})

# --- Scorers: Funciones de Normalización ---

def create_linear_scorer(limit: float, inverse: bool = True) -> Callable[[float], NormalizedRatio]:
    """
    Factory: genera funciones de normalización lineal.
    Si inverse es True, valores superiores al límite reducen el score (penalización).
    """
    safe_limit = float(limit) if limit > 1e-6 else 1.0
    
    @lru_cache(maxsize=32)
    @_guard_calculation
    def scorer(val: float) -> NormalizedRatio:
        if safe_limit <= 0: return 0.0
        ratio = val / safe_limit
        return 1.0 - ratio if inverse else ratio
    return scorer

_JUNK_SCORER: Final = create_linear_scorer(_LIMIT_JUNK_MB, inverse=True)
_DUP_SCORER: Final = create_linear_scorer(_LIMIT_DUPLICATE_MB, inverse=True)
_STARTUP_SCORER: Final = create_linear_scorer(float(_LIMIT_STARTUP_COUNT), inverse=True)

@lru_cache(maxsize=16)
def score_junk(junk_mb: Union[float, int]) -> NormalizedRatio: return _JUNK_SCORER(float(junk_mb))

@lru_cache(maxsize=16)
@_guard_calculation
def score_security(suspicious_count: Union[int, float], warnings: Union[int, float] = 0) -> NormalizedRatio: 
    """Calcula el ratio de seguridad penalizando amenazas detectadas y advertencias."""
    penalty = (float(suspicious_count) * 0.05) + (float(warnings) * 0.25)
    return 1.0 - penalty

@lru_cache(maxsize=16)
@_guard_calculation
def score_memory(available_percent: Union[float, int]) -> NormalizedRatio: 
    """Calcula ratio de salud de memoria (crítico si < _LIMIT_RAM_PERCENT)."""
    denom = float(_LIMIT_RAM_PERCENT)
    return float(available_percent) / denom if denom > 0 else 0.0

@lru_cache(maxsize=16)
@_guard_calculation
def score_disk(free_percent: Union[float, int]) -> NormalizedRatio: 
    """Calcula ratio de salud de disco (crítico si < _LIMIT_DISK_PERCENT)."""
    denom = float(_LIMIT_DISK_PERCENT)
    return float(free_percent) / denom if denom > 0 else 0.0

@lru_cache(maxsize=16)
def score_duplicates(duplicate_mb: Union[float, int]) -> NormalizedRatio: return _DUP_SCORER(float(duplicate_mb))

@lru_cache(maxsize=16)
def score_startup(startup_count: Union[int, float]) -> NormalizedRatio: return _STARTUP_SCORER(float(startup_count))

# --- Adaptadores de Pipeline ---

def _msg_security(m: SystemMetrics) -> str: return _sanitize_msg(f"Riesgos de seguridad detectados: {m.safe_get('suspicious_count', 0)}.")
def _msg_disk(m: SystemMetrics) -> str: return _sanitize_msg(f"Espacio libre en disco bajo: {m.safe_get('disk_free_percent', 0.0):.1f} porciento.")
def _msg_memory(m: SystemMetrics) -> str: return _sanitize_msg("Memoria disponible baja, optimice sus procesos.")
def _msg_junk(m: SystemMetrics) -> str: return _sanitize_msg(f"Acumulacion de archivos temporales: {m.safe_get('junk_mb', 0.0):.0f} MB.")
def _msg_duplicates(m: SystemMetrics) -> str: return _sanitize_msg(f"Recuperacion posible: {m.safe_get('duplicate_mb', 0.0):.0f} MB en duplicados.")
def _msg_startup(m: SystemMetrics) -> str: return _sanitize_msg(f"Exceso de programas en arranque: {m.safe_get('startup_count', 0)} entradas.")

_TRIGGER_MAP: Final = {
    "low": lambda m, r: r < WARN_THRESHOLD_LOW,
    "med": lambda m, r: r < WARN_THRESHOLD_MED,
    "high": lambda m, r: r < WARN_THRESHOLD_HIGH
}

def _adapt_security(m: SystemMetrics) -> NormalizedRatio: return score_security(m.safe_get('suspicious_count', 0), m.safe_get('suspicious_warnings', 0))
def _adapt_disk(m: SystemMetrics) -> NormalizedRatio: return score_disk(m.safe_get('disk_free_percent', 100.0))
def _adapt_memory(m: SystemMetrics) -> NormalizedRatio: return score_memory(m.safe_get('memory_available_percent', 100.0))
def _adapt_junk(m: SystemMetrics) -> NormalizedRatio: return score_junk(m.safe_get('junk_mb', 0.0))
def _adapt_duplicates(m: SystemMetrics) -> NormalizedRatio: return score_duplicates(m.safe_get('duplicate_mb', 0.0))
def _adapt_startup(m: SystemMetrics) -> NormalizedRatio: return score_startup(m.safe_get('startup_count', 0))

# Pipeline central para orquestar la evaluación
PIPELINE_DEFINITIONS: Final[Tuple[PipelineEntry, ...]] = (
    PipelineEntry("seguridad", 30, _adapt_security, (RecommendationRule("seguridad", WARN_THRESHOLD_HIGH, _msg_security, _TRIGGER_MAP["high"]),), "Seguridad  "),
    PipelineEntry("disco", 20, _adapt_disk, (RecommendationRule("disco", WARN_THRESHOLD_LOW, _msg_disk, _TRIGGER_MAP["low"]),), "Disco      "),
    PipelineEntry("memoria", 18, _adapt_memory, (RecommendationRule("memoria", WARN_THRESHOLD_LOW, _msg_memory, _TRIGGER_MAP["low"]),), "Memoria    "),
    PipelineEntry("basura", 14, _adapt_junk, (RecommendationRule("basura", WARN_THRESHOLD_MED, _msg_junk, _TRIGGER_MAP["med"]),), "Basura     "),
    PipelineEntry("duplicados", 10, _adapt_duplicates, (RecommendationRule("duplicados", WARN_THRESHOLD_MED, _msg_duplicates, _TRIGGER_MAP["med"]),), "Duplicados "),
    PipelineEntry("arranque", 8, _adapt_startup, (RecommendationRule("arranque", WARN_THRESHOLD_LOW, _msg_startup, _TRIGGER_MAP["low"]),), "Arranque   "),
)

_TOTAL_POSSIBLE_POINTS: Final[int] = sum(max(0, p.weight) for p in PIPELINE_DEFINITIONS)
_PIPELINE_WEIGHT_MAP: Final[MappingProxyType[str, int]] = MappingProxyType({p.area: p.weight for p in PIPELINE_DEFINITIONS})

@dataclass(slots=True)
class SystemMetrics:
    """
    Contenedor inmutable (vía __slots__ y validación estricta) para métricas de sistema.
    
    La inmutabilidad se aplica mediante el flag '_frozen' post-inicialización,
    impidiendo alteraciones accidentales durante el procesamiento del pipeline.
    Cada asignación pasa por '_set_validated_field' para asegurar límites físicos.
    """
    junk_mb: float = 0.0
    suspicious_count: int = 0
    suspicious_warnings: int = 0
    memory_available_percent: float = 100.0
    disk_free_percent: float = 100.0
    duplicate_mb: float = 0.0
    startup_count: int = 0
    quarantined_count: int = 0
    _is_valid: bool = True
    _frozen: bool = False

    def __post_init__(self) -> None: 
        # Asegura que ninguna métrica sea None antes de validar
        for f in _ALL_METRICS:
            val = getattr(self, f)
            if val is None:
                object.__setattr__(self, f, 0.0)
            self._set_validated_field(f, val if val is not None else 0.0)
        self.validate()
        object.__setattr__(self, "_frozen", True)

    def _set_validated_field(self, name: str, value: Any) -> None:
        """Aplica límites físicos al asignar un campo."""
        if getattr(self, "_frozen", False):
            return
        limits = _METRIC_LIMITS.get(name, (0.0, 1e9))
        clean_val = _validate_numeric(value, 0.0, *limits)
        object.__setattr__(self, name, clean_val)

    def __setattr__(self, name: str, value: Any) -> None:
        """Interceptor estricto: impide modificaciones post-inicialización."""
        if getattr(self, "_frozen", False):
            raise AttributeError("Instancia inmutable: no se pueden modificar métricas post-inicialización.")
        if name in _ALL_METRICS:
            self._set_validated_field(name, value)
            self.validate()
        elif name in ("_is_valid", "_frozen"):
            object.__setattr__(self, name, value)
        else:
            raise AttributeError(f"Campo protegido o inexistente: {name}")
    
    def __delattr__(self, name: str) -> None:
        """Bloqueo de eliminación para prevenir inconsistencias de estado."""
        raise AttributeError(f"La eliminación de métricas ({name}) está estrictamente prohibida.")

    @_guard_metric_access
    def safe_get(self, field_name: str, default: Any = 0.0) -> Any: 
        """Retorna el valor de una métrica si es válida, caso contrario el default."""
        return getattr(self, field_name, default)

    def get_clamped_metric(self, field_name: str) -> float:
        """Recupera la métrica garantizando que esté dentro del rango configurado."""
        limits = _METRIC_LIMITS.get(field_name, (0.0, 0.0))
        return _validate_numeric(getattr(self, field_name, 0.0), 0.0, *limits)

    def validate(self) -> None:
        """
        Verifica la integridad de las métricas.
        Confirma que todos los campos críticos sean números finitos y válidos.
        """
        valid = all(_is_finite_numeric(getattr(self, f, None)) for f in _ALL_METRICS)
        object.__setattr__(self, "_is_valid", valid)

    @property
    def is_finite(self) -> bool: 
        return self._is_valid

@dataclass
class HealthResult:
    """Resultado final del Pipeline: score (0-100), nota, desglose y recomendaciones."""
    score: int = 0
    grade: str = "F"
    breakdown: Dict[MetricKey, ScoreContribution] = field(default_factory=dict)
    recommendations: RecommendationList = field(default_factory=lambda: ["Error: Datos no inicializados."])

    @property
    def is_healthy(self) -> bool: return 80 <= self.score <= 100

def grade_for_score(score: Union[float, int]) -> str: return Grade.from_score(score)

def compute_score(metrics: Union[SystemMetrics, None]) -> HealthResult:
    """
    Coordina el Pipeline central: normaliza métricas de sistema y evalúa reglas de salud.
    Recorre las definiciones del pipeline, normaliza valores y aplica reglas de advertencia.
    """
    if not isinstance(metrics, SystemMetrics) or not metrics.is_finite:
        return HealthResult(0, "F", {}, ["Error: Datos de entrada inválidos."])
    
    metric_breakdown: Dict[str, int] = {}
    total_points = 0.0
    recommendations: List[str] = []
    
    for entry in PIPELINE_DEFINITIONS:
        if not entry.validate_integrity(): continue
        try:
            ratio = entry.scorer(metrics)
            if not _is_finite_numeric(ratio): continue
            
            contrib = float(ratio * entry.weight)
            metric_breakdown[entry.area] = int(contrib)
            total_points += contrib
            
            for rule in entry.rules:
                try:
                    if rule.is_triggered(metrics, ratio):
                        msg = _sanitize_msg(rule.msg_factory(metrics))
                        if msg: recommendations.append(msg)
                except (ValueError, TypeError, AttributeError, ZeroDivisionError):
                    continue
        except (ValueError, TypeError, AttributeError, ZeroDivisionError):
            continue
    
    if metrics.safe_get("quarantined_count", 0) > 0:
        recommendations.append("Existen elementos en cuarentena.")
    
    # Prevenir division por cero si _TOTAL_POSSIBLE_POINTS es invalidado accidentalmente
    divisor = float(_TOTAL_POSSIBLE_POINTS) if _TOTAL_POSSIBLE_POINTS > 0 else 1.0
    final_score = int(_clamp((total_points * 100.0) / divisor, 0.0, 100.0))
            
    return HealthResult(
        score=final_score, grade=grade_for_score(final_score), 
        breakdown=metric_breakdown, recommendations=recommendations or ["El sistema está en buen estado."]
    )

@lru_cache(maxsize=128)
def _render_bar(points: int, max_val: int) -> str:
    """Crea una representación visual de la puntuación (ASCII bar) para la UI."""
    if max_val <= 0 or not _is_finite_numeric(points): return ""
    progress = max(0, min(points, max_val))
    return "#" * progress + "." * (max_val - progress)

def summarize(result: Union[HealthResult, None]) -> List[str]:
    """Formatea el resultado de HealthResult como lista de strings para visualización en la UI."""
    if not isinstance(result, HealthResult):
        return ["Error: Informe no disponible."]
    
    lines = [f"Salud del sistema: {result.score}/100  (nota {result.grade})", "", "Desglose por área:"]
    for entry in PIPELINE_DEFINITIONS:
        val = result.breakdown.get(entry.area, 0)
        lines.append(f"  {entry.formatted_label} {val:>2}/{entry.weight:<2} [{_render_bar(val, entry.weight)}]")
    
    lines.extend(("", "Recomendaciones:"))
    if not result.recommendations: 
        lines.append("  - El sistema está en buen estado.")
    else: 
        lines.extend([f"  - {s}" for s in result.recommendations])
    return lines
