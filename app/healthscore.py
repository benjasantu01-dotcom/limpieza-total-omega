"""
healthscore.py — El motor analítico de salud del sistema.

Este módulo implementa un motor de puntuación basado en una arquitectura funcional de 
"Pipeline". La lógica separa la recolección de datos (SystemMetrics) de la 
evaluación (Scorer) y la generación de sugerencias (RecommendationRule).

Arquitectura:
1. Normalización: Conversión de métricas (MB, %) a un ratio [0.0, 1.0].
2. Ponderación: Aplicación de pesos definidos en WEIGHTS al ratio normalizado.
3. Evaluación: Ejecución de reglas condicionales para emitir recomendaciones.

Seguridad:
Utilizamos decoradores de "Guardia" (_guard_execution_flow, _guard_calculation) para 
aislar fallos catastróficos, asegurando que un error en una regla no detenga el 
cálculo total de salud. Los límites físicos son inmutables gracias a MappingProxyType.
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
MetricLimits: TypeAlias = MappingProxyType[str, Tuple[float, float]]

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
# Se usa MappingProxyType para prevenir modificaciones accidentales en tiempo de ejecución.
_METRIC_LIMITS: MetricLimits = MappingProxyType({
    "junk_mb": (0.0, 1000000.0),
    "duplicate_mb": (0.0, 1000000.0),
    "suspicious_count": (0.0, 1000.0),
    "suspicious_warnings": (0.0, 1000.0),
    "startup_count": (0.0, 500.0),
    "memory_available_percent": (0.0, 100.0),
    "disk_free_percent": (0.0, 100.0),
    "quarantined_count": (0.0, 5000.0)
})

_VALIDATION_KEYS: Final[Tuple[str, ...]] = (
    "junk_mb", "suspicious_count", "suspicious_warnings", 
    "memory_available_percent", "disk_free_percent", 
    "duplicate_mb", "startup_count"
)
_ALL_METRICS: Final[frozenset[str]] = frozenset(_VALIDATION_KEYS + ("quarantined_count",))

# --- Utilidades de Validación ---

def _is_safe_path(path_str: str) -> bool:
    """
    Analiza una cadena de ruta para asegurar que no contiene componentes bloqueados.
    
    Verifica contra _BLOCKED_TERMS y limita la longitud del string para mitigar 
    inyecciones de rutas o desbordamientos de buffer.
    """
    try:
        if not path_str or len(path_str) > 255: return False
        parts = Path(path_str).parts
        return not any(part.lower() in _BLOCKED_TERMS for part in parts)
    except (RuntimeError, OSError, ValueError):
        return False

def _is_finite_numeric(val: Any) -> bool:
    """
    Verifica que el valor sea numérico finito (int o float).
    
    Excluye explícitamente booleanos (que heredan de int), NaN e infinitos para 
    evitar inestabilidad en los cálculos de puntuación.
    """
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    return math.isfinite(float(val))

def _validate_numeric(value: Any, default: float, min_val: float, max_val: float) -> float:
    """
    Filtra y recorta (clamp) cualquier entrada numérica a los límites físicos definidos.
    
    Retorna el valor original si está dentro de [min, max], o el límite más cercano. 
    Retorna default en caso de error de conversión o valores no finitos.
    """
    try:
        val = float(value) if value is not None else default
        if not math.isfinite(val): return default
        low, high = (min(min_val, max_val), max(min_val, max_val))
        return float(max(low, min(high, val)))
    except (ValueError, TypeError):
        return default

def _clamp(value: float, min_val: float = 0.0, max_val: float = 1.0) -> float:
    """
    Asegura matemáticamente que un resultado esté dentro del rango de normalización [0.0, 1.0].
    
    Utiliza _is_finite_numeric como pre-validación de seguridad antes de aplicar la restricción.
    """
    if not _is_finite_numeric(value): return min_val
    return float(max(min_val, min(max_val, value)))

def _is_potentially_unsafe(text: str) -> bool:
    """
    Escaneo de seguridad para detectar caracteres de control (C0/C1) o secuencias de escape.
    
    Previene la ejecución involuntaria de códigos de control en consolas o interfaces 
    que no sanitizan adecuadamente las entradas de usuario.
    """
    if any(c in text for c in ["\x1b", "\x9b", "\x07", "\x08"]): return True
    return any(unicodedata.category(c).startswith('C') for c in text)

# --- Decoradores de Seguridad ---

def _guard_execution_flow(func: Callable[..., Any]) -> Callable[..., Any]:
    """Interceptor para capturar excepciones inesperadas durante la ejecución de reglas."""
    @wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return func(*args, **kwargs)
        except (ValueError, TypeError, AttributeError, ZeroDivisionError, RuntimeError):
            # En caso de error de ejecución, retornamos None para que el pipeline pueda continuar
            return None
    return wrapper

def _guard_calculation(func: Callable[..., float]) -> Callable[..., float]:
    """Interceptor para asegurar que los resultados matemáticos se mantengan en rangos válidos."""
    @wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> float:
        try:
            res = func(*args, **kwargs)
            return _clamp(float(res)) if _is_finite_numeric(res) else 0.0
        except (ValueError, ZeroDivisionError, TypeError):
            return 0.0
    return wrapper

def _guard_metric_access(func: Callable[[Any, str, Any], Any]) -> Callable[[Any, str, Any], Any]:
    """Interceptor para filtrar accesos a atributos no definidos en _ALL_METRICS."""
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
    Limpieza profunda de mensajes: normaliza caracteres, filtra términos prohibidos
    y trunca la longitud para prevenir ataques por desbordamiento en la interfaz.
    """
    if not isinstance(msg, str): return ""
    if len(msg) > (_MAX_MSG_LEN * 2) or _is_potentially_unsafe(msg): return ""
    
    normalized = unicodedata.normalize("NFKC", msg)
    if len(normalized) > _MAX_MSG_LEN: normalized = normalized[:_MAX_MSG_LEN]
    if _is_sensitive_input(normalized): return ""
    
    clean = "".join(char for char in normalized if char in _ALLOWED_CHARS)
    final = clean.strip()
    return final if final else ""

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
    """
    Regla lógica para emitir alertas.
    
    Attributes:
        area: Identificador del área de salud.
        threshold: Valor de corte [0.0, 1.0].
        msg_factory: Función generadora de mensajes (contextualizada).
        is_triggered: Lógica de activación (evalúa métricas y ratio).
    """
    area: MetricKey
    threshold: float
    msg_factory: Callable[[SystemMetrics], str]
    is_triggered: Callable[[SystemMetrics, NormalizedRatio], bool]

class PipelineEntry(NamedTuple):
    """Define un nodo en el proceso de evaluación de salud."""
    area: MetricKey
    weight: int
    scorer: Scorer
    rules: Tuple[RecommendationRule, ...]
    formatted_label: str = ""

    def validate_integrity(self) -> bool:
        """Verifica que los componentes de la definición sean ejecutables."""
        return isinstance(self.weight, int) and callable(self.scorer)

# --- Parámetros de Configuración ---

# Umbrales críticos para disparar alertas de usuario según el estado del sistema
_LIMIT_JUNK_MB: Final[float] = 5000.0        
_LIMIT_DUPLICATE_MB: Final[float] = 2000.0   
_LIMIT_STARTUP_COUNT: Final[int] = 20        
_LIMIT_RAM_PERCENT: Final[float] = 35.0      
_LIMIT_DISK_PERCENT: Final[float] = 25.0     

# Niveles de sensibilidad para la emisión de sugerencias en la interfaz
WARN_THRESHOLD_HIGH: Final[float] = 0.9
WARN_THRESHOLD_MED: Final[float] = 0.8
WARN_THRESHOLD_LOW: Final[float] = 0.6

WEIGHTS: Final[MappingProxyType[str, int]] = MappingProxyType({
    "seguridad": 30, "disco": 20, "memoria": 18, "basura": 14, "duplicados": 10, "arranque": 8,
})

# --- Scorers: Funciones de Normalización ---

def create_linear_scorer(limit: float, inverse: bool = True) -> Callable[[float], NormalizedRatio]:
    """Factory: genera funciones de normalización lineal con caché para optimización."""
    safe_limit = float(limit) if isinstance(limit, (int, float)) and limit > 1e-6 else 1.0
    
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
    """Calcula ratio de salud de memoria comparado contra el límite de eficiencia."""
    denom = _validate_numeric(_LIMIT_RAM_PERCENT, 1.0, 1.0, 100.0)
    if denom < 0.1: denom = 1.0
    return float(available_percent) / denom

@lru_cache(maxsize=16)
@_guard_calculation
def score_disk(free_percent: Union[float, int]) -> NormalizedRatio: 
    """Calcula ratio de salud de disco."""
    denom = _validate_numeric(_LIMIT_DISK_PERCENT, 1.0, 1.0, 100.0)
    if denom < 0.1: denom = 1.0
    return float(free_percent) / denom

@lru_cache(maxsize=16)
def score_duplicates(duplicate_mb: Union[float, int]) -> NormalizedRatio: return _DUP_SCORER(float(duplicate_mb))

@lru_cache(maxsize=16)
def score_startup(startup_count: Union[int, float]) -> NormalizedRatio: return _STARTUP_SCORER(float(startup_count))

# --- Adaptadores de Pipeline ---

def _msg_security(m: SystemMetrics) -> str: return _sanitize_msg(f"Riesgos de seguridad detectados: {m.suspicious_count}.")
def _msg_disk(m: SystemMetrics) -> str: return _sanitize_msg(f"Espacio libre en disco bajo: {m.disk_free_percent:.1f} porciento.")
def _msg_memory(m: SystemMetrics) -> str: return _sanitize_msg("Memoria disponible baja, optimice sus procesos.")
def _msg_junk(m: SystemMetrics) -> str: return _sanitize_msg(f"Acumulacion de archivos temporales: {m.junk_mb:.0f} MB.")
def _msg_duplicates(m: SystemMetrics) -> str: return _sanitize_msg(f"Recuperacion posible: {m.duplicate_mb:.0f} MB en duplicados.")
def _msg_startup(m: SystemMetrics) -> str: return _sanitize_msg(f"Exceso de programas en arranque: {m.startup_count} entradas.")

def _t_low(m: SystemMetrics, r: NormalizedRatio) -> bool: return r < WARN_THRESHOLD_LOW
def _t_med(m: SystemMetrics, r: NormalizedRatio) -> bool: return r < WARN_THRESHOLD_MED
def _t_high(m: SystemMetrics, r: NormalizedRatio) -> bool: return r < WARN_THRESHOLD_HIGH

def _adapt_security(m: SystemMetrics) -> NormalizedRatio: return score_security(m.suspicious_count, m.suspicious_warnings)
def _adapt_disk(m: SystemMetrics) -> NormalizedRatio: return score_disk(m.disk_free_percent)
def _adapt_memory(m: SystemMetrics) -> NormalizedRatio: return score_memory(m.memory_available_percent)
def _adapt_junk(m: SystemMetrics) -> NormalizedRatio: return score_junk(m.junk_mb)
def _adapt_duplicates(m: SystemMetrics) -> NormalizedRatio: return score_duplicates(m.duplicate_mb)
def _adapt_startup(m: SystemMetrics) -> NormalizedRatio: return score_startup(m.startup_count)

PIPELINE_DEFINITIONS: Final[Tuple[PipelineEntry, ...]] = (
    PipelineEntry("seguridad", 30, _adapt_security, (RecommendationRule("seguridad", WARN_THRESHOLD_HIGH, _msg_security, _t_high),), "Seguridad  "),
    PipelineEntry("disco", 20, _adapt_disk, (RecommendationRule("disco", WARN_THRESHOLD_LOW, _msg_disk, _t_low),), "Disco      "),
    PipelineEntry("memoria", 18, _adapt_memory, (RecommendationRule("memoria", WARN_THRESHOLD_LOW, _msg_memory, _t_low),), "Memoria    "),
    PipelineEntry("basura", 14, _adapt_junk, (RecommendationRule("basura", WARN_THRESHOLD_MED, _msg_junk, _t_med),), "Basura     "),
    PipelineEntry("duplicados", 10, _adapt_duplicates, (RecommendationRule("duplicados", WARN_THRESHOLD_MED, _msg_duplicates, _t_med),), "Duplicados "),
    PipelineEntry("arranque", 8, _adapt_startup, (RecommendationRule("arranque", WARN_THRESHOLD_LOW, _msg_startup, _t_low),), "Arranque   "),
)

# Pre-validación de integridad para evitar recalcularla en cada ejecución
_VALIDATED_PIPELINE: Final[Tuple[PipelineEntry, ...]] = tuple(p for p in PIPELINE_DEFINITIONS if p.validate_integrity())
_TOTAL_POSSIBLE_POINTS: Final[float] = float(sum(max(0, p.weight) for p in _VALIDATED_PIPELINE))

@dataclass(slots=True)
class SystemMetrics:
    """
    Contenedor inmutable para métricas de sistema con validación de rango estricta.
    
    Proporciona acceso a métricas clave asegurando que los valores siempre residan
    dentro de los límites físicos definidos en _METRIC_LIMITS.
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
        """
        Inicializa las métricas validándolas contra los límites físicos.
        Se bloquea la instancia tras la inicialización para garantizar inmutabilidad.
        """
        for f in _ALL_METRICS:
            try:
                val = getattr(self, f, 0.0)
                self._set_validated_field(f, val)
            except (ValueError, TypeError, AttributeError):
                self._set_validated_field(f, 0.0)
        self.validate()
        object.__setattr__(self, "_frozen", True)

    def __getattr__(self, name: str) -> Any:
        """Retorna valor por defecto para métricas si el campo no existe o no se inicializó."""
        if name in _ALL_METRICS: return 0.0
        raise AttributeError(f"Campo desconocido: {name}")

    def _set_validated_field(self, name: str, value: Any) -> None:
        """Aplica validación de límites (clamping) a un campo específico."""
        limits = _METRIC_LIMITS.get(name, (0.0, 1e9))
        clean_val = _validate_numeric(value, 0.0, *limits)
        object.__setattr__(self, name, clean_val)

    def __setattr__(self, name: str, value: Any) -> None:
        """Intercepta asignaciones para preservar la inmutabilidad de la instancia."""
        if getattr(self, "_frozen", False):
            raise AttributeError("Instancia inmutable: sin acceso post-inicialización.")
        if name in _ALL_METRICS:
            self._set_validated_field(name, value)
            self.validate()
        elif name in ("_is_valid", "_frozen"):
            object.__setattr__(self, name, value)
        else:
            raise AttributeError(f"Campo protegido o inexistente: {name}")
    
    def __delattr__(self, name: str) -> None:
        """Impide la eliminación de atributos para mantener la estructura de datos."""
        raise AttributeError(f"Acción prohibida.")

    @_guard_metric_access
    def safe_get(self, field_name: str, default: Any = 0.0) -> Any: 
        """
        Accede a una métrica de forma segura.
        Valida que el campo sea parte de _ALL_METRICS antes de extraer su valor.
        """
        return getattr(self, field_name, default)

    def get_clamped_metric(self, field_name: str) -> float:
        """
        Retorna el valor de una métrica asegurando que esté dentro de los límites físicos.
        Si la métrica no existe o es inválida, retorna 0.0.
        """
        if field_name not in _ALL_METRICS: return 0.0
        return _validate_numeric(getattr(self, field_name, 0.0), 0.0, *_METRIC_LIMITS.get(field_name, (0.0, 1e9)))

    def validate(self) -> None:
        """
        Actualiza el estado de integridad interna de la instancia.
        Marca _is_valid como False si algún valor crítico no es un número finito.
        """
        try:
            valid = all(_is_finite_numeric(getattr(self, f, None)) for f in _ALL_METRICS)
            object.__setattr__(self, "_is_valid", valid)
        except Exception:
            object.__setattr__(self, "_is_valid", False)

    @property
    def is_finite(self) -> bool: 
        """Retorna True si todas las métricas almacenadas son numéricas y finitas."""
        return getattr(self, "_is_valid", False)

@dataclass
class HealthResult:
    score: int = 0
    grade: str = "F"
    breakdown: Dict[MetricKey, ScoreContribution] = field(default_factory=dict)
    recommendations: RecommendationList = field(default_factory=lambda: ["Error: Datos no inicializados."])

    @property
    def is_healthy(self) -> bool: return 80 <= self.score <= 100

def grade_for_score(score: Union[float, int]) -> str: return Grade.from_score(score)

def _process_pipeline_entry(metrics: SystemMetrics, entry: PipelineEntry) -> Tuple[int, List[str]]:
    """Procesa una única entrada del pipeline, devolviendo contribución y mensajes."""
    recommendations = []
    ratio = entry.scorer(metrics)
    
    if not _is_finite_numeric(ratio):
        return 0, []
    
    contrib = int(ratio * entry.weight)
    for rule in entry.rules:
        if rule.is_triggered(metrics, ratio):
            msg = _sanitize_msg(rule.msg_factory(metrics))
            if msg:
                recommendations.append(msg)
    return contrib, recommendations

@_guard_execution_flow
def compute_score(metrics: Union[SystemMetrics, None]) -> HealthResult:
    """Orquesta el cálculo de salud validando los resultados de cada etapa del pipeline."""
    if not isinstance(metrics, SystemMetrics) or not metrics.is_finite:
        return HealthResult(0, "F", {}, ["Error: Métricas inválidas o corruptas."])
    
    if not _VALIDATED_PIPELINE or _TOTAL_POSSIBLE_POINTS <= 1e-6:
        return HealthResult(0, "F", {}, ["Error: Configuración de pipeline vacía."])
    
    metric_breakdown: Dict[str, int] = {}
    total_points = 0.0
    recommendations: List[str] = []
    
    for entry in _VALIDATED_PIPELINE:
        contrib, msgs = _process_pipeline_entry(metrics, entry)
        metric_breakdown[entry.area] = contrib
        total_points += contrib
        recommendations.extend(msgs)
    
    if metrics.quarantined_count > 0:
        recommendations.append("Existen elementos en cuarentena.")
    
    # Asegurar que el cálculo final de score no exceda límites por errores de punto flotante
    final_score = int(_clamp((total_points * 100.0) / _TOTAL_POSSIBLE_POINTS, 0.0, 100.0))
            
    return HealthResult(
        score=final_score, grade=grade_for_score(final_score), 
        breakdown=metric_breakdown, recommendations=recommendations or ["El sistema está en buen estado."]
    )

@lru_cache(maxsize=128)
def _render_bar(points: int, max_val: int) -> str:
    """Visualizador de barra de progreso en texto."""
    if max_val <= 0 or not _is_finite_numeric(points): return ""
    progress = max(0, min(points, max_val))
    return "#" * progress + "." * (max_val - progress)

def summarize(result: Union[HealthResult, None]) -> List[str]:
    """Genera una representación textual formateada del resultado del diagnóstico."""
    if not isinstance(result, HealthResult):
        return ["Error: Informe de salud no disponible (datos inválidos)."]
    
    lines = [f"Salud del sistema: {result.score}/100  (nota {result.grade})", "", "Desglose por área:"]
    for entry in _VALIDATED_PIPELINE:
        val = result.breakdown.get(entry.area, 0)
        lines.append(f"  {entry.formatted_label} {val:>2}/{entry.weight:<2} [{_render_bar(val, entry.weight)}]")
    
    lines.extend(("", "Recomendaciones:"))
    if not result.recommendations: 
        lines.append("  - El sistema está en buen estado.")
    else: 
        valid_recs = [s for s in result.recommendations if isinstance(s, str) and s.strip()]
        lines.extend([f"  - {s}" for s in valid_recs])
    return lines
