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
from typing import Dict, List, Any, Final, NamedTuple, Annotated, Callable, TypeAlias, Protocol, Tuple, Iterator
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
# Se definen rangos aceptables para evitar que datos corruptos degraden el cálculo del score.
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
    """
    Aplica límites físicos: Recorta valores fuera de rango.
    Esta función previene que valores extremos causen comportamientos inesperados 
    en las funciones de normalización.
    """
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
    Interceptor para funciones de scoring. Garantiza que errores matemáticos 
    (división por cero, NaN) resulten en un score neutro (0.0) en lugar de fallar.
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
    """
    Interceptor de acceso a datos. Limita el acceso a los atributos 
    definidos en _ALL_METRICS para evitar consultas a atributos internos.
    """
    @wraps(func)
    def wrapper(instance: Any, field_name: str, default: Any = 0.0) -> Any:
        if not isinstance(field_name, str) or field_name not in _ALL_METRICS:
            return default
        return func(instance, field_name, default)
    return wrapper

def _is_sensitive_input(data: Any) -> bool:
    """Verifica si la cadena contiene términos prohibidos (prevención de fuga)."""
    if not isinstance(data, str): return False
    d_low = data.lower()
    return any(term in d_low for term in _BLOCKED_TERMS)

def _sanitize_msg(msg: str | Any) -> str:
    """
    Limpieza profunda de mensajes para la interfaz:
    1. Normaliza caracteres (NFKC).
    2. Aplica filtro de inyección (caracteres de control).
    3. Trunca y filtra términos sensibles para evitar fugas de datos.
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
    def from_score(cls, score: float | int | None) -> str:
        if score is None or not _is_finite_numeric(score):
            return cls.F.value
        return cls._get_letter(float(score))

class RecommendationRule(NamedTuple):
    """Regla lógica: decide si emitir una recomendación según el umbral de una métrica."""
    area: MetricKey
    threshold: float
    msg_factory: Callable[[SystemMetrics], str]
    is_triggered: Callable[[SystemMetrics, NormalizedRatio], bool]

class PipelineEntry(NamedTuple):
    """
    Nodo de procesamiento para el Pipeline de salud.
    
    Attributes:
        area: Identificador único de la categoría.
        weight: Peso relativo (1-100) para el cálculo de la media ponderada.
        scorer: Función que normaliza los datos brutos a un ratio [0, 1].
        rules: Conjunto de reglas de recomendación asociadas a este nodo.
        formatted_label: Etiqueta textual para reportes.
    """
    area: MetricKey
    weight: int
    scorer: Scorer
    rules: Tuple[RecommendationRule, ...]
    formatted_label: str = ""

# --- Parámetros de Configuración de Umbrales ---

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

# --- Scorers: Normalización de métricas ---

def create_linear_scorer(limit: float, inverse: bool = True) -> Callable[[float], NormalizedRatio]:
    """Factory: genera un scorer lineal que convierte magnitudes en un ratio [0, 1]."""
    safe_limit = float(limit) if limit > 1e-6 else 1.0
    
    @lru_cache(maxsize=32)
    @_guard_calculation
    def scorer(val: float) -> NormalizedRatio:
        ratio = val / safe_limit
        return 1.0 - ratio if inverse else ratio
    return scorer

_JUNK_SCORER: Final = create_linear_scorer(_LIMIT_JUNK_MB, inverse=True)
_DUP_SCORER: Final = create_linear_scorer(_LIMIT_DUPLICATE_MB, inverse=True)
_STARTUP_SCORER: Final = create_linear_scorer(float(_LIMIT_STARTUP_COUNT), inverse=True)

@lru_cache(maxsize=16)
def score_junk(junk_mb: float | int) -> NormalizedRatio: return _JUNK_SCORER(float(junk_mb))

@lru_cache(maxsize=16)
@_guard_calculation
def score_security(suspicious_count: int | float, warnings: int | float = 0) -> NormalizedRatio: 
    """Normaliza riesgos mediante penalización aditiva basada en amenazas detectadas."""
    penalty = (float(suspicious_count) * 0.05) + (float(warnings) * 0.25)
    return 1.0 - penalty

@lru_cache(maxsize=16)
@_guard_calculation
def score_memory(available_percent: float | int) -> NormalizedRatio: 
    """Calcula salud de memoria relativo al límite de presión de RAM definido."""
    return float(available_percent) / _LIMIT_RAM_PERCENT

@lru_cache(maxsize=16)
@_guard_calculation
def score_disk(free_percent: float | int) -> NormalizedRatio: 
    """Calcula salud de disco relativo al umbral crítico de espacio libre."""
    return float(free_percent) / _LIMIT_DISK_PERCENT

@lru_cache(maxsize=16)
def score_duplicates(duplicate_mb: float | int) -> NormalizedRatio: return _DUP_SCORER(float(duplicate_mb))

@lru_cache(maxsize=16)
def score_startup(startup_count: int | float) -> NormalizedRatio: return _STARTUP_SCORER(float(startup_count))

# --- Adaptadores de Pipeline ---

def _msg_security(m: SystemMetrics) -> str: return _sanitize_msg(f"Riesgos de seguridad detectados: {m.suspicious_count}.")
def _msg_disk(m: SystemMetrics) -> str: return _sanitize_msg(f"Espacio libre en disco bajo: {m.disk_free_percent:.1f} porciento.")
def _msg_memory(m: SystemMetrics) -> str: return _sanitize_msg("Memoria disponible baja, optimice sus procesos.")
def _msg_junk(m: SystemMetrics) -> str: return _sanitize_msg(f"Acumulacion de archivos temporales: {m.junk_mb:.0f} MB.")
def _msg_duplicates(m: SystemMetrics) -> str: return _sanitize_msg(f"Recuperacion posible: {m.duplicate_mb:.0f} MB en duplicados.")
def _msg_startup(m: SystemMetrics) -> str: return _sanitize_msg(f"Exceso de programas en arranque: {m.startup_count} entradas.")

def _check_low(m: SystemMetrics, r: NormalizedRatio) -> bool: return r < WARN_THRESHOLD_LOW
def _check_med(m: SystemMetrics, r: NormalizedRatio) -> bool: return r < WARN_THRESHOLD_MED
def _check_high(m: SystemMetrics, r: NormalizedRatio) -> bool: return r < WARN_THRESHOLD_HIGH

def _adapt_security(m: SystemMetrics) -> NormalizedRatio: return score_security(m.suspicious_count, m.suspicious_warnings)
def _adapt_disk(m: SystemMetrics) -> NormalizedRatio: return score_disk(m.disk_free_percent)
def _adapt_memory(m: SystemMetrics) -> NormalizedRatio: return score_memory(m.memory_available_percent)
def _adapt_junk(m: SystemMetrics) -> NormalizedRatio: return score_junk(m.junk_mb)
def _adapt_duplicates(m: SystemMetrics) -> NormalizedRatio: return score_duplicates(m.duplicate_mb)
def _adapt_startup(m: SystemMetrics) -> NormalizedRatio: return score_startup(m.startup_count)

PIPELINE_DEFINITIONS: Final[Tuple[PipelineEntry, ...]] = (
    PipelineEntry("seguridad", 30, _adapt_security, (RecommendationRule("seguridad", WARN_THRESHOLD_HIGH, _msg_security, _check_high),), "Seguridad  "),
    PipelineEntry("disco", 20, _adapt_disk, (RecommendationRule("disco", WARN_THRESHOLD_LOW, _msg_disk, _check_low),), "Disco      "),
    PipelineEntry("memoria", 18, _adapt_memory, (RecommendationRule("memoria", WARN_THRESHOLD_LOW, _msg_memory, _check_low),), "Memoria    "),
    PipelineEntry("basura", 14, _adapt_junk, (RecommendationRule("basura", WARN_THRESHOLD_MED, _msg_junk, _check_med),), "Basura     "),
    PipelineEntry("duplicados", 10, _adapt_duplicates, (RecommendationRule("duplicados", WARN_THRESHOLD_MED, _msg_duplicates, _check_med),), "Duplicados "),
    PipelineEntry("arranque", 8, _adapt_startup, (RecommendationRule("arranque", WARN_THRESHOLD_LOW, _msg_startup, _check_low),), "Arranque   "),
)

_NORMALIZATION_BASE: Final[int] = sum(p.weight for p in PIPELINE_DEFINITIONS if p.weight > 0) or 1

@dataclass(slots=True)
class SystemMetrics:
    """
    Contenedor inmutable (estructuralmente) de telemetría del sistema.
    Uso de __slots__ para evitar inserciones dinámicas de atributos inseguros.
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

    def __post_init__(self) -> None: 
        # Asegurar que incluso con valores erróneos de tipo, el objeto sea estable
        for f in _ALL_METRICS:
            val = getattr(self, f, 0.0)
            self._set_validated_field(f, val)
        self.validate()

    def _set_validated_field(self, name: str, value: Any) -> None:
        """Aplica límites físicos al asignar un campo."""
        limits = _METRIC_LIMITS.get(name, (0.0, 1e9))
        clean_val = _validate_numeric(value, 0.0, *limits)
        object.__setattr__(self, name, clean_val)

    def __setattr__(self, name: str, value: Any) -> None:
        """Interceptor estricto para proteger la integridad de las métricas."""
        if name in _ALL_METRICS:
            self._set_validated_field(name, value)
            self.validate()
        elif name == "_is_valid":
            object.__setattr__(self, name, value)
        else:
            raise AttributeError(f"Campo protegido o inexistente: {name}")

    @_guard_metric_access
    def safe_get(self, field_name: str, default: Any = 0.0) -> Any: 
        """Retorna el valor de una métrica si es válida, caso contrario el default."""
        return getattr(self, field_name, default)

    def get_clamped_metric(self, field_name: str) -> float:
        """Recupera la métrica garantizando que esté dentro del rango físico configurado."""
        limits = _METRIC_LIMITS.get(field_name, (0.0, 0.0))
        return _validate_numeric(getattr(self, field_name, 0.0), 0.0, *limits)

    def validate(self) -> None:
        """Valida que todos los campos críticos sean números finitos."""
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

def grade_for_score(score: float | int) -> str: return Grade.from_score(score)

def _generate_pipeline_data(metrics: SystemMetrics) -> Iterator[Tuple[PipelineEntry, ScoreContribution, RecommendationList]]:
    """Generador secuencial que ejecuta cada nodo del pipeline y calcula contribuciones."""
    for entry in PIPELINE_DEFINITIONS:
        try:
            ratio = entry.scorer(metrics)
            contribution: ScoreContribution = int(ratio * entry.weight)
            
            recs: RecommendationList = []
            if _is_finite_numeric(ratio):
                for rule in entry.rules:
                    try:
                        if rule.is_triggered(metrics, ratio):
                            if (msg := rule.msg_factory(metrics)): 
                                recs.append(msg)
                    except (AttributeError, ValueError, TypeError):
                        continue
            
            yield entry, contribution, recs
        except (AttributeError, TypeError):
            # Fallo específico en el acceso a la métrica: omitir este nodo
            yield entry, 0, []
        except Exception:
            # Fallo genérico: omitir este nodo para mantener la estabilidad
            yield entry, 0, []

def compute_score(metrics: SystemMetrics | None) -> HealthResult:
    """
    Coordina la ejecución completa del Pipeline.
    Calcula el puntaje final basado en la suma ponderada de cada área evaluada.
    """
    if not isinstance(metrics, SystemMetrics) or not metrics.is_finite:
        return HealthResult(0, "F", {}, ["Error: Datos de entrada inválidos."])
    
    metric_breakdown: Dict[str, int] = {}
    total_points = 0
    total_possible_points = 0
    recommendations: List[str] = []
    
    # Procesamiento del Pipeline: Normalización y Evaluación de reglas
    for entry, contrib, recs in _generate_pipeline_data(metrics):
        metric_breakdown[entry.area] = contrib
        total_points += contrib
        total_possible_points += entry.weight
        recommendations.extend(recs)
    
    if metrics.quarantined_count > 0:
        if (msg := _sanitize_msg("Existen elementos en cuarentena.")): 
            recommendations.append(msg)
    
    # Cálculo del Score normalizado a base 100
    divisor = total_possible_points if total_possible_points > 0 else 1
    final_score = int(_clamp((total_points * 100.0) / divisor, 0.0, 100.0))
            
    return HealthResult(
        score=final_score, grade=grade_for_score(final_score), 
        breakdown=metric_breakdown, recommendations=recommendations or ["El sistema está en buen estado."]
    )

@lru_cache(maxsize=128)
def _render_bar(points: int, max_val: int) -> str:
    """Crea una representación visual (barra de caracteres) de la puntuación."""
    if max_val <= 0: return ""
    progress = max(0, min(points, max_val))
    return "#" * progress + "." * (max_val - progress)

def summarize(result: HealthResult | None) -> List[str]:
    """Formatea el resultado de HealthResult para visualización en la UI."""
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
