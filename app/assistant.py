"""
assistant.py — asistente que explica el estado del sistema y qué conviene hacer.

Tiene DOS motores, y el orden importa:

1. **Motor local (siempre disponible, sin conexión).** Reglas sobre las
   métricas ya calculadas. Responde qué está mal, por qué, y qué botón de la
   app resuelve cada cosa. No manda nada a ninguna parte.

2. **Motor Gemini (opcional, apagado por defecto).** Agrega la parte
   conversacional: preguntas escritas con palabras propias. Requiere que el
   usuario lo active y que haya una clave.

QUÉ SE ENVÍA Y QUÉ NO
---------------------
Esto es lo más importante del módulo. Cuando el motor remoto está activo se
manda **solo un puñado de números agregados**: MB de basura, cantidad de
sospechosos, porcentaje de RAM y disco libres, cantidad de programas de
inicio, puntaje de salud.

Nunca se envían:
  - rutas de archivos ni de carpetas
  - nombres de archivos
  - contenido de archivos
  - nombres de procesos
  - nombre de usuario, de la máquina ni números de serie

`build_context()` es la única función que arma lo que sale del equipo, y
`SENSITIVE_KEYS_NEVER_SENT` documenta lo que queda afuera. Un test verifica
 que el texto enviado no contenga separadores de ruta, así el día que alguien
agregue una métrica con una ruta adentro, el test falla antes de que se filtre.

EL ASISTENTE NO EJecuta NADA
----------------------------
Solo devuelve texto. No borra, no mueve, no aísla. Si sugiere una acción, la
describe para que el usuario la haga desde su pestaña. Un asistente que puede
apretar botones es un asistente que puede equivocarse sobre archivos reales.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
import urllib.parse
import re
import math
import logging
import operator
import os
from functools import lru_cache, wraps, cached_property
from dataclasses import dataclass, field
from pathlib import Path
from typing import (
    Any, Final, TypeAlias, Callable, Optional, Union, NamedTuple, 
    Dict, List, Set, Tuple, Mapping, Iterable
)

import settings
from safety import is_protected_path

# Type definitions for structural clarity
MetricsDict: TypeAlias = Dict[str, float]
ValidationSpec: TypeAlias = Dict[str, "MetricSpec"]
ProblemList: TypeAlias = Tuple[str, ...]

__all__ = [
    "SystemContext",
    "Answer",
    "SENSITIVE_KEYS_NEVER_SENT",
    "SUGGESTED_QUESTIONS",
    "PRIVACY_NOTICE",
    "OFFLINE_NOTICE",
    "SYSTEM_PROMPT",
    "build_context",
    "context_as_text",
    "local_answer",
    "ask",
    "explain_area",
]

# Configuración de límites predeterminados
DEFAULT_METRIC_VAL: Final[float] = -1.0
DEFAULT_RAM_PCT: Final[float] = 50.0

# Límites de seguridad y tamaño para evitar inyecciones o ataques de denegación de servicio (DoS)
_MAX_TEXT_LENGTH: Final[int] = 1000
_MAX_RESPONSE_BYTES: Final[int] = 32768
_MAX_MSG_CHUNK: Final[int] = 200
_MAX_PROMPT_LIMIT: Final[int] = 4000
_MAX_NESTING_DEPTH: Final[int] = 2
_MAX_COLLECTION_SIZE: Final[int] = 20
_MAX_GRADE_LEN: Final[int] = 10

class ContextMetric(NamedTuple):
    """
    Representa una métrica del sistema definida para exportación externa.
    
    Attributes:
        key: ID interno que debe coincidir con un atributo de SystemContext.
        suffix: Sufijo de unidad (ej: ' MB', '%') para visualización amigable.
        precision: Cantidad de decimales deseados al serializar la métrica.
    """
    key: str
    suffix: str
    precision: int

# Definición del esquema de exportación de datos anonimizados.
_CONTEXT_SCHEMA: Final[Tuple[ContextMetric, ...]] = (
    ContextMetric("score", "", 0),
    ContextMetric("junk_mb", " MB", 0),
    ContextMetric("suspicious_count", "", 0), 
    ContextMetric("memory_available_percent", "%", 0),
    ContextMetric("disk_free_percent", "%", 0),
    ContextMetric("duplicate_mb", " MB", 0),
    ContextMetric("startup_count", "", 0)
)

# Conjunto optimizado para validación rápida de caracteres prohibidos
_FORBIDDEN_CHARS: Final[Set[str]] = set("<>|&^$():;\n\r\t\"'\\`")

def _is_nan_or_inf(val: Any) -> bool:
    """Verifica si el valor es un flotante no válido (NaN o Infinito)."""
    if not isinstance(val, (int, float)) or isinstance(val, bool): return True
    return math.isnan(val) or math.isinf(val)

def _is_safe_key(key: str) -> bool:
    """Valida que la clave de métrica no contenga caracteres de inyección y sea permitida."""
    if not isinstance(key, str) or any(c in _FORBIDDEN_CHARS for c in key): return False
    # Evitar acceso a claves de sistema mediante reflexión y asegurar pertenencia al dominio
    if is_protected_path(key): return False
    return key in _VALIDATORS or key in ("grade", "analyzed")

def _check_metric_integrity(val: Any) -> bool:
    """Verifica si el valor es un número real, finito y no un booleano."""
    return isinstance(val, (int, float)) and not isinstance(val, bool) and not _is_nan_or_inf(val)

def _sanitize_config_value(val: Any, min_val: float = 0.0) -> float:
    """Asegura que un valor sea numérico, finito y al menos igual al mínimo."""
    if not _check_metric_integrity(val): return min_val
    try:
        fval = float(val)
        return max(min_val, fval)
    except (ValueError, TypeError):
        return min_val

def _is_safe_numeric_context(val: Any) -> bool:
    """
    Valida rango de seguridad para prevenir desbordamientos numéricos en métricas.
    Garantiza que el valor sea un número finito dentro de un rango operativo lógico.
    """
    if not _check_metric_integrity(val): return False
    if isinstance(val, (Path, type, Callable)): return False
    try:
        fval = float(val)
        return -1e12 < fval < 1e12
    except (ValueError, TypeError):
        return False

def _is_valid_numeric_update(val: Any, spec: MetricSpec) -> Optional[float]:
    """
    Intenta validar un valor crudo contra la especificación de tipo y rango.
    """
    if val is None or isinstance(val, (bool, Path, Callable, list, dict)):
        return None
    try:
        val_f = float(val)
        if not _is_safe_numeric_context(val_f):
            return None
            
        if spec.type_hint is int and not val_f.is_integer():
            return None
            
        if _is_metric_within_bounds(val_f, spec):
            return val_f
    except (ValueError, TypeError, OverflowError):
        pass
    return None

def _get_safe_field(obj: Any, name: str) -> Any:
    """
    Extrae un campo de un objeto/mapping de forma segura.
    Verifica seguridad de la clave, existencia y que no sea una ruta disfrazada.
    """
    if not _is_safe_key(name):
        return None
        
    val = None
    try:
        if isinstance(obj, Mapping):
            val = obj.get(name)
        elif hasattr(obj, name):
            val = getattr(obj, name)
            
        if val is not None and isinstance(val, (int, float, str)):
            if isinstance(val, str) and is_protected_path(val):
                return None
            return val
    except Exception:
        pass
    return None

def _guard_safe_query(func: Callable[[SystemContext, str], Answer]) -> Callable[[SystemContext, str], Answer]:
    """
    Decorador: bloquea consultas si contienen inyecciones de texto antes de procesarlas.
    """
    @wraps(func)
    def wrapper(ctx: SystemContext, q: str) -> Answer:
        if not _ensure_safe_text(q) or is_protected_path(q):
            return Answer("Consulta bloqueada por motivos de seguridad.")
        return func(ctx, q)
    return wrapper

def _guard_valid_context(func: Callable[[SystemContext, str], Answer]) -> Callable[[SystemContext, str], Answer]:
    """
    Decorador: asegura que el handler reciba un contexto inicializado y maneje errores de ejecución.
    """
    @wraps(func)
    def wrapper(ctx: SystemContext, q: str) -> Answer:
        if not isinstance(ctx, SystemContext): 
            return Answer("Error de contexto.")
        try:
            if ctx.is_empty:
                return Answer("Primero analizá el sistema.")
            result: Answer = func(ctx, q)
            if isinstance(result, Answer) and result.text and len(result.text) > 0:
                return result
            logging.error(f"Handler {func.__name__} devolvió respuesta vacía")
        except (AttributeError, TypeError, Exception) as e:
            logging.error(f"Falla inesperada en handler {func.__name__}: {e}")
        return Answer("Error al procesar la respuesta.")
    return wrapper

@dataclass(frozen=True)
class AssistantConfig:
    """Configuración inmutable para la conexión con el motor de IA."""
    api_key: str
    model: str
    allow_metrics: bool

@dataclass(frozen=True)
class MetricSpec:
    """
    Define los límites, tipo esperado y validez para una métrica del sistema.
    """
    type_hint: type
    min_val: float
    max_val: float

    def is_valid_type(self, val: Any) -> bool:
        """Verifica que el valor sea numérico, no booleano y finito."""
        return _check_metric_integrity(val)

class ProblemCriterion(NamedTuple):
    """
    Regla de negocio para evaluar la salud de una métrica específica según umbrales.
    """
    metric_key: str
    threshold: float
    op_type: str 
    message_format: str

    @property
    def _op_func(self) -> Callable[[float, float], bool]:
        """Selecciona el operador lógico de comparación basado en el tipo definido."""
        return operator.lt if self.op_type == "<" else operator.gt

    def _evaluate_metric(self, val: float) -> bool:
        """Compara la métrica contra el umbral mediante la función operativa."""
        return _check_metric_integrity(val) and self._op_func(val, self.threshold)

    def is_triggered_by(self, val: float) -> bool:
        """Determina si el valor actual viola el umbral de seguridad definido."""
        return val >= 0 and self._evaluate_metric(val)

    def format_if_triggered(self, val: float) -> Optional[str]:
        """Retorna el mensaje de error formateado si la condición se cumple."""
        if not self.is_triggered_by(val):
            return None
        try:
            raw_msg: str = self.message_format.format(val)
            msg: str = raw_msg[:_MAX_MSG_CHUNK]
            return msg if _ensure_safe_text(msg) else None
        except (ValueError, TypeError, KeyError):
            return None

# Definición centralizada de criterios de salud
_CRITERIOS_SALUD: Final[Tuple[ProblemCriterion, ...]] = (
    ProblemCriterion("disk_free_percent", 10.0, "<", "{:.0f}% de disco libre"),
    ProblemCriterion("suspicious_warnings", 0, ">", "{:d} archivo(s) sospechosos"),
    ProblemCriterion("memory_available_percent", 15.0, "<", "{:.0f}% de RAM"),
    ProblemCriterion("junk_mb", 1000.0, ">", "{:.0f} MB de basura"),
    ProblemCriterion("duplicate_mb", 500.0, ">", "{:d} MB en duplicados"),
    ProblemCriterion("startup_count", 15, ">", "{:d} programas de inicio")
)

# Mapa para acceso O(1) a criterios agrupados por métrica
_CRITERIOS_MAP_IMMUTABLE: Final[Dict[str, Tuple[ProblemCriterion, ...]]] = {
    k: tuple(c for c in _CRITERIOS_SALUD if c.metric_key == k)
    for k in {c.metric_key for c in _CRITERIOS_SALUD}
}

_KEYS_WITH_CRITERIA: Final[frozenset[str]] = frozenset(_CRITERIOS_MAP_IMMUTABLE.keys())

class AreaExplanation(NamedTuple):
    """Mapeo de áreas funcionales a explicaciones amigables para el usuario final."""
    key: str
    description: str

SENSITIVE_KEYS_NEVER_SENT: Final[tuple[str, ...]] = (
    "rutas de archivos", "nombres de archivos", "contenido de archivos",
    "nombres de procesos", "nombre de usuario", "nombre del equipo", "números de serie",
)

PRIVACY_NOTICE: Final[str] = (
    "El asistente en línea envía a Google solo números agregados. "
    "Nunca envía rutas, nombres ni contenido de archivos."
)

OFFLINE_NOTICE: Final[str] = (
    "Respondido por el motor local, sin conexión ni envío de datos."
)

SUGGESTED_QUESTIONS: Final[tuple[str, ...]] = (
    "¿Qué es lo más urgente que debería arreglar?",
    "¿Por qué mi PC está lenta?",
    "¿Es seguro borrar lo que encontró la limpieza?",
    "¿Cuánto espacio puedo recuperar?",
    "¿Qué significa mi puntaje de salud?",
    "¿Conviene desactivar programas de inicio?",
)

SUGGESTED_QUESTIONS_SHORT: Final[list[str]] = list(SUGGESTED_QUESTIONS[:3])

SYSTEM_PROMPT: Final[str] = (
    "Sos el asistente de Limpieza Total Omega, una app de mantenimiento para "
    "Windows 11. Respondés en castellano rioplatense, de forma breve y "
    "concreta, sin tecnicismos innecesarios.\n\n"
    "Reglas:\n"
    "- Basate solo en las métricas que te paso. No inventes datos que no están.\n"
    "- No prometas resultados mágicos.\n"
    "- Los 'limpiadores de RAM' empeoran el rendimiento: explicalo si preguntan.\n"
    "- Nunca digas que borraste o cambiaste algo: vos solo aconsejás.\n"
    "- Si te preguntan algo que no se puede saber con estas métricas, decí "
    "que hace falta correr el análisis correspondiente.\n"
    "- Máximo 6 líneas."
)

_TIMEOUT_SECONDS: Final[int] = 30
_API_HOST_ROOT: Final[str] = "generativelanguage.googleapis.com"

# Patrones de seguridad para sanitización de texto
_REGEX_STRUCTURE_INJECTION: Final[re.Pattern] = re.compile(r"([a-zA-Z]:[\\/]|/|\\|\.\.|\0|[\u202e\u202d\u200e\u200f])")
_REGEX_CONTROL_CHARS: Final[re.Pattern] = re.compile(r"[\x00-\x1f\x7f\u0080-\u009f\u202b-\u202f\u200b-\u200d\uFEFF]")
_REGEX_PATH_TRAVERSAL: Final[re.Pattern] = re.compile(r"(\.\.[\\/])|([\\/]\.\.)", re.IGNORECASE)
_REGEX_ANSI_ESCAPE: Final[re.Pattern] = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
_REGEX_POWERSHELL_CMDS: Final[re.Pattern] = re.compile(r"(Get-|Remove-|Set-|Stop-|Start-)[a-zA-Z]+", re.IGNORECASE)
_REGEX_EXEC_FUNCTIONS: Final[re.Pattern] = re.compile(r"(exec|eval|subprocess|system\s*\(|rm\s+|del\s+|cmd\.exe|powershell|reg\.exe)", re.IGNORECASE)
_REGEX_SYSTEM_PATHS: Final[re.Pattern] = re.compile(r"(\\\\|[a-z]:\\|/etc/|\\\\UNC|C:\\Windows|System32|/proc/|/dev/)", re.IGNORECASE)
_REGEX_SHELL_INJECTION: Final[re.Pattern] = re.compile(r"([&|<>!])")
_REGEX_UNICODE_FORMAT: Final[re.Pattern] = re.compile(r"[\u2000-\u200f\u202a-\u202e\u2060-\u206f]")

SECURITY_PATTERNS: Final[list[re.Pattern]] = [
    _REGEX_STRUCTURE_INJECTION, _REGEX_CONTROL_CHARS, _REGEX_PATH_TRAVERSAL,
    _REGEX_ANSI_ESCAPE, _REGEX_POWERSHELL_CMDS, _REGEX_EXEC_FUNCTIONS,
    _REGEX_SYSTEM_PATHS, _REGEX_SHELL_INJECTION, _REGEX_UNICODE_FORMAT
]

_TOKEN_REGEX: Final[re.Pattern] = re.compile(r"\w+")
_MODEL_NAME_REGEX: Final[re.Pattern] = re.compile(r"^[a-zA-Z0-9\.\-_]{1,64}$")
_API_KEY_REGEX: Final[re.Pattern] = re.compile(r"^[a-zA-Z0-9_\-\.]{1,128}$")

_EXPLANATION_MAP: Final[Dict[str, str]] = {
    "basura": "Archivos temporales y restos de instaladores: ocupan espacio innecesario sin aportar valor operativo.",
    "seguridad": "Archivos con señales de riesgo: extensiones inusuales o ejecutables sin firma, requieren revisión manual.",
    "memoria": "Recursos de acceso rápido: si la memoria disponible es baja, Windows utiliza el disco duro, ralentizando todo.",
    "disco": "Almacenamiento disponible: niveles inferiores al 10% afectan la estabilidad y velocidad de escritura de Windows.",
    "duplicados": "Copias idénticas del mismo archivo: se pueden eliminar de forma segura ya que el archivo original permanece.",
    "inicio": "Programas que arrancan con Windows: cada entrada incrementa el tiempo de inicio y el consumo base de memoria.",
}

_VALIDATORS: Final[ValidationSpec] = {
    "junk_mb": MetricSpec(float, 0.0, 1e9),
    "suspicious_count": MetricSpec(int, 0, 10000),
    "suspicious_warnings": MetricSpec(int, 0, 10000),
    "memory_available_percent": MetricSpec(float, 0.0, 100.0),
    "memory_total_gb": MetricSpec(float, 0.0, 2048.0),
    "disk_free_percent": MetricSpec(float, 0.0, 100.0),
    "duplicate_mb": MetricSpec(float, 0.0, 1e9),
    "startup_count": MetricSpec(int, 0, 1000),
    "quarantined_count": MetricSpec(int, 0, 10000),
    "browser_cache_mb": MetricSpec(float, 0.0, 1e6),
    "score": MetricSpec(int, 0, 100),
}

_VALID_METRIC_KEYS: Final[set[str]] = set(_VALIDATORS.keys())

def _safe_float(val: Any, default: float = 0.0) -> float:
    """Convierte a float asegurando que el resultado sea finito, real y no negativo."""
    try:
        if not _is_safe_numeric_context(val):
            return default
        metric_val: float = float(val)
        return metric_val if metric_val >= 0.0 else default
    except (TypeError, ValueError):
        return default

def _validate_response_length(text: Any) -> str:
    """Verifica la longitud del texto de respuesta y lo trunca si es necesario."""
    if not isinstance(text, str) or not text: return "Respuesta no disponible."
    return text[:_MAX_TEXT_LENGTH]

def _is_safe_payload_structure(val: Any, depth: int = 0, memo: Optional[Set[int]] = None) -> bool:
    """Valida recursivamente una estructura de datos para evitar ataques DoS y ciclos."""
    if depth > _MAX_NESTING_DEPTH: return False
    if memo is None: memo = set()
    
    # Solo permitir tipos primitivos y estructuras seguras
    if val is None or isinstance(val, (int, float, bool)): return True
    if isinstance(val, str): return _ensure_safe_text(val)
    
    try:
        val_id = id(val)
        if val_id in memo: return False
        memo.add(val_id)

        if isinstance(val, (list, tuple)):
            if len(val) > _MAX_COLLECTION_SIZE: return False
            return all(isinstance(i, (int, float, str, bool, dict, list, tuple)) and _is_safe_payload_structure(i, depth + 1, memo) for i in val)
        if isinstance(val, dict):
            if len(val) > _MAX_COLLECTION_SIZE: return False
            return all(isinstance(k, str) and _ensure_safe_text(k) and _is_safe_payload_structure(v, depth + 1, memo) for k, v in val.items())
    except (TypeError, AttributeError):
        return False
    return False

def _is_input_too_deep_or_complex(val: Any, depth: int = 0, memo: Optional[Set[int]] = None) -> bool:
    """Determina si una estructura de datos excede los límites de complejidad permitidos."""
    if depth > _MAX_NESTING_DEPTH: return True
    if memo is None: memo = set()
    
    try:
        val_id = id(val)
        if val_id in memo: return True
        memo.add(val_id)
        
        if val is None or isinstance(val, (int, float, bool, str)): return False
        
        if isinstance(val, (list, tuple, dict)):
            if len(val) > _MAX_COLLECTION_SIZE: return True
            container = val.values() if isinstance(val, dict) else val
            return any(_is_input_too_deep_or_complex(item, depth + 1, memo) for item in container)
    except (TypeError, AttributeError):
        return True
    return True

def _is_metric_within_bounds(val: float, spec: MetricSpec) -> bool:
    """Valida si un valor numérico está dentro de los límites definidos."""
    return spec.min_val <= val <= spec.max_val

@lru_cache(maxsize=128)
def _evaluate_active_problems(metrics_items: Tuple[Tuple[str, float], ...]) -> ProblemList:
    """
    Evalúa el estado de salud basado en métricas utilizando el mapa de criterios precomputado.
    """
    results = []
    for key, val in metrics_items:
        for criterion in _CRITERIOS_MAP_IMMUTABLE.get(key, ()):
            if (msg := criterion.format_if_triggered(val)) is not None:
                results.append(msg)
    return tuple(results)

@dataclass
class SystemContext:
    """
    Representa el estado consolidado de salud del sistema, gestionando la 
    ingestión de métricas, su validación y la detección de problemas.
    """
    score: Optional[int] = None
    grade: str = ""
    junk_mb: float = 0.0
    suspicious_count: int = 0
    suspicious_warnings: int = 0
    memory_available_percent: float = 0.0
    memory_total_gb: float = 0.0
    disk_free_percent: float = 0.0
    duplicate_mb: float = 0.0
    startup_count: int = 0
    quarantined_count: int = 0
    browser_cache_mb: float = 0.0
    analyzed: bool = False

    @cached_property
    def _get_valid_metrics(self) -> Dict[str, float]:
        """Extrae y valida métricas existentes con valores válidos una sola vez."""
        return {k: float(v) for k in _VALID_METRIC_KEYS if _check_metric_integrity(v := getattr(self, k, -1.0)) and v >= 0.0}

    @property
    def metrics_snapshot(self) -> MetricsDict:
        """Genera un diccionario inmutable con las métricas actuales válidas."""
        return self._get_valid_metrics

    @cached_property
    def _cached_active_problems(self) -> ProblemList:
        """Calcula una vez los problemas activos basados en el estado actual."""
        if not self.analyzed: return ()
        return self._compute_active_problems()

    def _compute_active_problems(self) -> ProblemList:
        """
        Calcula qué criterios de salud están activados basándose en el estado actual.
        """
        snap = self._get_valid_metrics
        # Filtrado previo para asegurar que solo iteramos sobre métricas que tienen criterios
        items = tuple((k, snap[k]) for k in snap if k in _KEYS_WITH_CRITERIA)
        return _evaluate_active_problems(items)

    @property
    def active_problems(self) -> ProblemList:
        """Interfaz pública para obtener alertas de salud."""
        return self._cached_active_problems

    @cached_property
    def _hash_tuple(self) -> tuple:
        """Tupla de estado para operaciones de hashing inmutables."""
        return tuple(getattr(self, k) for k in sorted(_VALID_METRIC_KEYS)) + (self.grade, self.analyzed)

    def get_metric(self, key: str, default: float) -> float:
        """Recupera una métrica individual con valor por defecto."""
        if not isinstance(key, str) or key not in _VALIDATORS: return default
        return self._get_valid_metrics.get(key, default)

    @property
    def is_empty(self) -> bool:
        """Determina si el contexto carece de análisis válido."""
        return not self.analyzed or not isinstance(self.score, int) or self.score < 0

    def __hash__(self) -> int:
        return hash(self._hash_tuple)

    @property
    def is_valid_structure(self) -> bool:
        """Valida la integridad de la estructura de datos."""
        return _ensure_safe_text(self.grade) if (self.grade and len(self.grade) > 0) else True

    def _is_valid_metric_key(self, key: str) -> bool:
        """Verifica si la clave es una métrica permitida."""
        return key in _VALID_METRIC_KEYS

    def _has_circular_refs(self, source: Any, memo: Optional[Set[int]] = None) -> bool:
        """Detecta ciclos en estructuras para proteger la recursión."""
        if memo is None: memo = set()
        if id(source) in memo: return True
        if isinstance(source, (dict, list, tuple)):
            memo.add(id(source))
            container = source.values() if isinstance(source, dict) else source
            return any(self._has_circular_refs(item, memo) for item in container)
        return False

    def _apply_field(self, source: Any, key: str, spec: MetricSpec) -> Optional[Union[int, float]]:
        """Extrae y normaliza un campo específico usando la especificación definida."""
        try:
            val = _get_safe_field(source, key)
            # Validación base de tipo antes de forzar conversión a float
            if val is None or isinstance(val, (bool, Path, Callable, list, dict)): return None
            if not _check_metric_integrity(val): return None
            
            # Conversión controlada
            try:
                f_val = float(val)
            except (ValueError, TypeError):
                return None
            
            # Validación estricta contra spec y seguridad
            if not _is_safe_numeric_context(f_val): return None
            if not spec.is_valid_type(f_val): return None
            
            validated = _is_valid_numeric_update(f_val, spec)
            if validated is None or validated < 0.0: return None
            
            return int(validated) if spec.type_hint is int else validated
        except (AttributeError, TypeError):
            return None

    def _clean_grade(self, val: Any) -> str:
        """Sanitiza el formato de la nota (grade) del sistema."""
        if val is None or not isinstance(val, (str, int, float)) or isinstance(val, bool): return ""
        try:
            clean: str = str(val).strip()
            if is_protected_path(clean): return ""
            clean = _REGEX_CONTROL_CHARS.sub(" ", clean)[:_MAX_GRADE_LEN]
            return clean if _ensure_safe_text(clean) else ""
        except Exception:
            return ""

    def _validate_collection_item(self, item: Any, depth: int) -> bool:
        """Valida recursivamente elementos individuales dentro de una colección."""
        if item is None: return False
        # Bloquear tipos complejos inyectados
        if not isinstance(item, (str, int, float, bool, Mapping)): return False
        if isinstance(item, Mapping):
            return self._validate_keys_safe(item, depth + 1)
        if isinstance(item, str) and is_protected_path(item):
            return False
        return True

    def _check_mapping_safe(self, mapping: Mapping[str, Any], depth: int) -> bool:
        """Verificador recursivo de diccionarios contra riesgos de seguridad."""
        for k, v in mapping.items():
            if v is None: continue
            if not isinstance(v, (str, int, float, bool, Mapping, list, tuple)): return False
            if isinstance(v, str) and is_protected_path(v): return False
            if isinstance(v, Mapping):
                if not self._validate_keys_safe(v, depth + 1): return False
            elif isinstance(v, (list, tuple)):
                if len(v) > _MAX_COLLECTION_SIZE: return False
                if not all(self._validate_collection_item(x, depth) for x in v): return False
        return True

    def _validate_keys_safe(self, source: Mapping[str, Any], depth: int = 0) -> bool:
        """Verifica que las llaves y valores no sean rutas restringidas ni estructuras profundas."""
        if depth > _MAX_NESTING_DEPTH: return False
        try:
            return self._check_mapping_safe(source, depth)
        except Exception:
            return False

    def _extract_grade(self, source: Any) -> str:
        """Extrae la nota del sistema de forma segura desde la fuente de datos."""
        val = _get_safe_field(source, "grade")
        if isinstance(val, bool): return ""
        return self._clean_grade(val)

    def _validate_and_sanitize_data(self, source: Any) -> Dict[str, Any]:
        """Normaliza y valida datos de entrada hacia un diccionario de métricas."""
        if not isinstance(source, (Mapping, object)): return {}
        if isinstance(source, SystemContext): return {} # Prohibido ingerirse a sí mismo
        
        # Validación de estructura de mapping antes de iterar
        if isinstance(source, Mapping):
            if not self._validate_keys_safe(source): return {}
        
        updates = {}
        for key in _VALID_METRIC_KEYS:
            val = self._apply_field(source, key, _VALIDATORS[key])
            if val is not None and _check_metric_integrity(val):
                updates[key] = val
        
        if grade := self._extract_grade(source):
            updates["grade"] = grade
        return updates

    def _validate_ingestion_source(self, source: Any) -> bool:
        """
        Valida si el origen de la ingesta es seguro.
        Verifica tipos permitidos, profundidad máxima y ausencia de ciclos o rutas.
        """
        if source is None or not isinstance(source, (Mapping, dict, object)): return False
        if isinstance(source, (set, bytearray, bytes, type, Callable, Path, SystemContext)): return False
        try:
            if self._has_circular_refs(source): return False
            if isinstance(source, Mapping):
                return self._validate_keys_safe(source) and not _is_input_too_deep_or_complex(source)
            if isinstance(source, (list, tuple)):
                return not _is_input_too_deep_or_complex(source)
            return True
        except (AttributeError, TypeError):
            return False

    def _apply_updates(self, updates: Mapping[str, Any]) -> None:
        """Actualiza el estado interno con un lote de métricas validadas, con rollback."""
        if not updates:
            raise ValueError("Contexto: actualización vacía.")
        
        # Copia completa de respaldo antes de aplicar
        old_state = {k: getattr(self, k) for k in _VALID_METRIC_KEYS}
        old_grade = self.grade
        old_analyzed = self.analyzed
        
        try:
            for k, v in updates.items():
                if not _is_safe_key(k): continue
                setattr(self, k, v)
            self.analyzed = True
            # Limpieza de caché forzada
            self.__dict__.pop("_get_valid_metrics", None)
            self.__dict__.pop("_cached_active_problems", None)
            self.__dict__.pop("_hash_tuple", None)
        except Exception as e:
            # Rollback restaurando estado original
            for k, v in old_state.items():
                setattr(self, k, v)
            self.grade = old_grade
            self.analyzed = old_analyzed
            logging.error(f"Falla crítica en _apply_updates, estado revertido: {e}")
            raise

    def ingest(self, source_data: Any) -> bool:
        """Ingesta pública: orquesta validación, sanitización y actualización de estado."""
        if not self._validate_ingestion_source(source_data): 
            return False
        try:
            updates = self._validate_and_sanitize_data(source_data)
            if updates:
                self._apply_updates(updates)
                return True
        except (ValueError, AttributeError, TypeError, Exception) as e: 
            logging.error(f"Falla durante la ingesta: {e}")
        return False

@dataclass
class Answer:
    text: str
    source: str = "local"
    notice: str = ""
    suggestions: List[str] = field(default_factory=list)

    @property
    def is_online(self) -> bool:
        return self.source == "gemini"

def _is_safe_path_input(text: str) -> bool:
    """Valida que un texto no represente un intento de acceso a rutas prohibidas."""
    if not isinstance(text, str): return False
    # Evitar inyección de rutas absolutas o relativas explícitas
    if _REGEX_STRUCTURE_INJECTION.search(text) or _REGEX_PATH_TRAVERSAL.search(text) or _REGEX_SYSTEM_PATHS.search(text):
        return False
    # Filtro final contra el módulo de seguridad centralizado
    return not is_protected_path(text)

def _contains_forbidden_patterns(text: str) -> bool:
    """Verifica si el texto contiene patrones de comandos shell, inyecciones o caracteres de control."""
    return any(pattern.search(text) for pattern in SECURITY_PATTERNS)

def _has_invalid_meta_characters(text: str) -> bool:
    """Verifica presencia de caracteres Unicode, ANSI o caracteres peligrosos de shell."""
    return bool(_REGEX_ANSI_ESCAPE.search(text) or _REGEX_UNICODE_FORMAT.search(text) or any(c in _FORBIDDEN_CHARS for c in text))

def _is_safe_text_length(text: Any) -> bool:
    """Verifica longitud y tipo base del texto antes de procesarlo."""
    if isinstance(text, (Path, bool, int, float, list, dict)): return False
    return isinstance(text, str) and 0 < len(text) <= _MAX_TEXT_LENGTH

def _ensure_safe_text(text: Any) -> bool:
    """
    Pipeline principal de validación de seguridad.
    Verifica longitud, caracteres de control, patrones de inyección y rutas restringidas.
    """
    if not _is_safe_text_length(text): return False
    if _has_invalid_meta_characters(text) or _contains_forbidden_patterns(text): return False
    if not _is_safe_path_input(text): return False
    # Evitar caracteres de control de bajo nivel (ASCII < 32) excepto retornos de línea
    for char in text:
        if ord(char) < 32 and char not in ('\n', '\r', '\t'):
            return False
    return True

def build_context(metrics: Any = None, health: Any = None, **extra: Any) -> SystemContext:
    """Constructor del contexto de sistema. Valida e ingesta fuentes de datos heterogéneas."""
    ctx: SystemContext = SystemContext()
    for source in (metrics, health, extra):
        if source is not None: 
            ctx.ingest(source)
    return ctx

@lru_cache(maxsize=1)
def context_as_text(context: SystemContext) -> str:
    """Serializa el estado del sistema en un formato de texto seguro para el motor remoto."""
    if context.is_empty: return ""
    snap = context._get_valid_metrics
    lines = []
    for m in _CONTEXT_SCHEMA:
        val = snap.get(m.key, -1.0)
        if val >= 0.0:
            line = f"{m.key}: {val:.{m.precision}f}{m.suffix}"
            if _ensure_safe_text(line):
                lines.append(line)
    return "\n".join(lines)

def explain_area(area: Any) -> str:
    """Devuelve una explicación amigable para el usuario sobre una categoría de análisis."""
    if not isinstance(area, str): return "No tengo una explicación para esa área."
    return _validate_response_length(_EXPLANATION_MAP.get(area.strip().lower(), "No tengo una explicación para esa área."))

@lru_cache(maxsize=128)
def _format_problem_message(problems: ProblemList, score: Any) -> str:
    """Formatea la lista de problemas detectados en un resumen legible."""
    clean_score: str = str(score) if (isinstance(score, (int, float)) and not isinstance(score, bool)) else "N/A"
    
    # Filtrar problemas que hayan fallado la validación de seguridad
    safe_problems = [p for p in problems if _ensure_safe_text(p)]
    
    if not safe_problems:
        return f"Tu sistema está en buen estado ({clean_score}/100). No hay nada urgente."
    return f"Con un puntaje de {clean_score}/100, por orden de prioridad: {', '.join(safe_problems)}."

@_guard_safe_query
@_guard_valid_context
def handle_ram(ctx: SystemContext, user_query: str) -> Answer:
    snap = ctx._get_valid_metrics
    mem_pct = snap.get("memory_available_percent", DEFAULT_RAM_PCT)
    total_gb = snap.get("memory_total_gb", 0.0)
    
    msg_parts = [f"Tenés {mem_pct:.0f}% de RAM disponible{f' de {total_gb:.0f} GB' if total_gb > 0.0 else ''}."]
    
    if mem_pct < 15.0:
        msg_parts.append("Eso es poco: Windows está usando el disco como memoria y ahí se siente la lentitud. Cerrá lo que no uses.")
    else:
        msg_parts.append("Eso está bien. Si la PC va lenta, el problema seguramente no es la RAM.")
    
    msg_parts.append("No busques un 'liberador de RAM': la PC queda más lenta.")
    
    if (startup_count := int(snap.get("startup_count", 0))) > 12:
        msg_parts.append(f"Sí te conviene mirar los {startup_count} programas de inicio.")
        
    return Answer(" ".join(msg_parts), notice=OFFLINE_NOTICE, suggestions=["¿Conviene desactivar programas de inicio?"])

@_guard_safe_query
@_guard_valid_context
def handle_disk(ctx: SystemContext, user_query: str) -> Answer:
    snap = ctx._get_valid_metrics
    junk = snap.get("junk_mb", 0.0)
    dup = snap.get("duplicate_mb", 0.0)
    cache = snap.get("browser_cache_mb", 0.0)
    free = snap.get("disk_free_percent", 100.0)
    recuperable = junk + dup + cache
    msg = f"Tenés {free:.0f}% libre en disco. Podés recuperar cerca de {recuperable:.0f} MB."
    msg += f" (incluye {junk:.0f} MB de basura, {dup:.0f} MB de duplicados{f', {cache:.0f} MB caché' if cache > 0.0 else ''})."
    if free < 10.0:
        msg += " ¡Alerta! Estás por debajo del 10%, afecta la estabilidad."
    msg += " Empezá por Limpieza: mueve los candidatos a revisión."
    return Answer(msg, notice=OFFLINE_NOTICE)

@_guard_safe_query
@_guard_valid_context
def handle_security(ctx: SystemContext, user_query: str) -> Answer:
    snap = ctx._get_valid_metrics
    count = int(snap.get("suspicious_count", 0.0))
    warn = int(snap.get("suspicious_warnings", 0.0))
    if count == 0:
        texto = "No hay archivos sospechosos. La app nunca borra sola, todo va a revisión."
    else:
        texto = f"Hay {count} archivo(s) marcados, {warn} con advertencia. Son señales, no una condena: si no reconocés alguno, usá 'Aislar hallazgos'."
    return Answer(texto, notice=OFFLINE_NOTICE)

@_guard_safe_query
@_guard_valid_context
def handle_score(ctx: SystemContext, user_query: str) -> Answer:
    score = ctx.score if ctx.score is not None else "N/A"
    resumen = _format_problem_message(ctx.active_problems, score)
    grade_str = f" (nota {ctx.grade})" if (isinstance(ctx.grade, str) and len(ctx.grade) > 0) else ""
    explicacion = " El puntaje combina basura, seguridad, memoria, disco, duplicados y programas de inicio."
    return Answer(f"{resumen}{grade_str}{explicacion}", notice=OFFLINE_NOTICE)

@_guard_safe_query
@_guard_valid_context
def handle_startup(ctx: SystemContext, user_query: str) -> Answer:
    count = int(ctx._get_valid_metrics.get("startup_count", 0.0))
    estado = f"Tenés {count} programas que arrancan con Windows."
    valoracion = "Son bastantes, y cada uno suma tiempo de encendido." if count > 15 else ("Es normal." if count > 8 else "Está bien.")
    cierre = " La app los lista, pero desactivalos desde el Administrador de tareas de Windows."
    return Answer(f"{estado} {valoracion}{cierre}", notice=OFFLINE_NOTICE)

_TOKENS_MAP: Final[Dict[str, Callable[[SystemContext, str], Answer]]] = {
    "ram": handle_ram, "memoria": handle_ram, "lenta": handle_ram, "lento": handle_ram, "acelerar": handle_ram,
    "espacio": handle_disk, "disco": handle_disk, "lleno": handle_disk, "recuperar": handle_disk, "liberar": handle_disk,
    "seguro": handle_security, "virus": handle_security, "sospechos": handle_security, "borrar": handle_security, "peligro": handle_security,
    "puntaje": handle_score, "salud": handle_score, "nota": handle_score, "score": handle_score,
    "inicio": handle_startup, "arranque": handle_startup, "arranca": handle_startup, "encender": handle_startup
}

def _sanitize_query(question: str) -> str:
    """Limpia la entrada del usuario eliminando caracteres de control y validando la longitud."""
    if not isinstance(question, str): return ""
    clean: str = " ".join(_REGEX_CONTROL_CHARS.sub(' ', question).split())[:100]
    if not _ensure_safe_text(clean): return ""
    return clean

def local_answer(question: str, context: SystemContext) -> Answer:
    """Motor principal: intenta resolver consultas mediante lógica heurística local."""
    if not isinstance(context, SystemContext):
        return Answer("Error: Contexto inválido.")
    if context.is_empty:
        return Answer("Todavía no corriste ningún análisis. Andá a la pestaña Salud y apretá 'Analizar el sistema': es de solo lectura.", notice=OFFLINE_NOTICE, suggestions=SUGGESTED_QUESTIONS_SHORT)
    q_sanitized: str = _sanitize_query(question)
    if not q_sanitized: return Answer("Entrada no válida.")
    
    for token in _TOKEN_REGEX.findall(q_sanitized.lower()):
        if (handler := _TOKENS_MAP.get(token)): return handler(context, question)
    
    return Answer(_format_problem_message(context.active_problems, context.score if context.score is not None else "N/A"), notice=OFFLINE_NOTICE, suggestions=SUGGESTED_QUESTIONS_SHORT)

def available(base: Optional[Union[str, Path]] = None) -> bool:
    """Verifica si el motor en línea está habilitado en la configuración."""
    if base and (not isinstance(base, (str, Path)) or is_protected_path(base)): return False
    try: return bool(settings.assistant_enabled(base))
    except Exception: return False

def _parse_config(raw_cfg: Any) -> AssistantConfig:
    """Parsea la configuración externa y aplica validaciones estrictas sobre los campos."""
    default = AssistantConfig(api_key="", model="gemini-3.1-flash-lite", allow_metrics=True)
    if not isinstance(raw_cfg, Mapping): return default
    try:
        api_key = os.environ.get("LTO_API_KEY", raw_cfg.get("asistente_api_key", ""))
        model_raw = raw_cfg.get("asistente_modelo", "gemini-3.1-flash-lite")
        allow_raw = raw_cfg.get("asistente_enviar_metricas", True)
        # Validación estricta: si los valores son sospechosos (rutas o caracteres prohibidos), revertir al default
        if not isinstance(api_key, str) or is_protected_path(api_key) or not _API_KEY_REGEX.match(str(api_key)):
            api_key = ""
        if not isinstance(model_raw, str) or is_protected_path(model_raw) or not _MODEL_NAME_REGEX.match(str(model_raw)):
            model_raw = "gemini-3.1-flash-lite"
        if not isinstance(allow_raw, bool):
            allow_raw = True
        return AssistantConfig(
            api_key=str(api_key),
            model=str(model_raw),
            allow_metrics=bool(allow_raw)
        )
    except (TypeError, ValueError, AttributeError):
        return default

def _construct_payload_dict(question: str, context_text: str) -> dict[str, Any]:
    """Genera el diccionario del payload para ser serializado."""
    return {
        "contents": [{"parts": [{"text": f"{SYSTEM_PROMPT}\n\nMétricas:\n{context_text}\n\nPregunta: {question}"}]}]
    }

def _build_payload(question: str, context_text: str) -> Optional[bytes]:
    """Construye el cuerpo JSON del request para el motor remoto validando su integridad."""
    if not context_text or not _ensure_safe_text(context_text): return None
    q = _sanitize_query(question)
    if not q or not _ensure_safe_text(q): return None
    content_payload = _construct_payload_dict(q, context_text)
    if not _is_safe_payload_structure(content_payload): 
        logging.error("Estructura de payload de asistencia insegura.")
        return None
    try:
        encoded = json.dumps(content_payload).encode("utf-8")
        return encoded if len(encoded) <= _MAX_RESPONSE_BYTES else None
    except (TypeError, ValueError) as e:
        logging.error(f"Error serializando payload: {e}")
        return None

def _extract_text_from_gemini_json(data: Any) -> Optional[str]:
    """Valida la estructura del JSON de respuesta de Gemini evitando inyecciones o errores."""
    if not isinstance(data, dict): return None
    try:
        if "candidates" not in data or not isinstance(data["candidates"], list) or not data["candidates"]:
            return None
        first = data["candidates"][0]
        if not isinstance(first, dict) or "content" not in first:
            return None
        content = first["content"]
        if not isinstance(content, dict) or "parts" not in content or not isinstance(content["parts"], list):
            return None
        parts = content["parts"]
        if not parts or not isinstance(parts[0], dict) or "text" not in parts[0]:
            return None
        text = parts[0]["text"]
        if not isinstance(text, str) or len(text) > _MAX_TEXT_LENGTH:
            return None
        
        # Sanitización y verificación post-recepción para tratar la respuesta como origen no confiable
        clean_text = _REGEX_CONTROL_CHARS.sub(" ", text).strip()
        
        # Validación estricta: verifica que el resultado limpiado no contenga patrones prohibidos o caracteres maliciosos
        if not _ensure_safe_text(clean_text) or _contains_forbidden_patterns(clean_text) or _has_invalid_meta_characters(clean_text):
            return None
        
        # Verificar que tras limpieza no queden caracteres prohibidos o inyecciones ocultas
        if any(c in _FORBIDDEN_CHARS for c in clean_text):
            return None
            
        return clean_text
    except (TypeError, KeyError, IndexError):
        return None

def _call_gemini(question: str, context_text: str, api_key: str, model: str) -> Optional[str]:
    """Realiza la solicitud HTTP POST al endpoint de Gemini con las métricas sanitizadas."""
    if not api_key or not (_API_KEY_REGEX.match(api_key) and _MODEL_NAME_REGEX.match(model) and context_text and _ensure_safe_text(context_text)):
        return None
    payload = _build_payload(question, context_text)
    if not payload: return None
    url = f"https://{_API_HOST_ROOT}/v1beta/models/{model}:generateContent?key={urllib.parse.quote(api_key)}"
    if not url.startswith("https://"):
        return None
    req = urllib.request.Request(
        url, 
        data=payload, 
        headers={"Content-Type": "application/json", "Accept": "application/json"}, 
        method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT_SECONDS) as res:
            if res.status != 200: return None
            return _extract_text_from_gemini_json(json.load(res))
    except Exception as e:
        logging.error(f"Error durante llamada a Gemini: {e}")
        return None

def ask(question: str, context: Optional[SystemContext] = None, base: Optional[Union[str, Path]] = None) -> Answer:
    """Punto de entrada único para las consultas del asistente: orquestador de motores."""
    q_sanitized: str = _sanitize_query(question)
    if not q_sanitized: return Answer("Entrada no válida.")
    if base and (not isinstance(base, (str, Path)) or is_protected_path(base)): 
        return Answer("Ruta de configuración insegura.")
    ctx: SystemContext = context if isinstance(context, SystemContext) else SystemContext()
    respaldo: Answer = local_answer(q_sanitized, ctx)
    if not available(base): return respaldo
    try:
        raw_settings = settings.load(base)
        cfg: AssistantConfig = _parse_config(raw_settings)
        if (ctx.is_empty and cfg.allow_metrics) or not ctx.is_valid_structure: return respaldo
        texto_contexto: str = context_as_text(ctx) if cfg.allow_metrics else "El usuario no autorizó enviar métricas."
        remoto: Optional[str] = _call_gemini(q_sanitized, texto_contexto, cfg.api_key, cfg.model)
        if remoto is None:
            respaldo.notice = "No se pudo consultar al asistente en línea, respondí con el motor local."
            return respaldo
        return Answer(remoto, source="gemini", notice=PRIVACY_NOTICE)
    except Exception as e: 
        logging.error(f"Error en orquestador de asistente: {e}")
        return respaldo
