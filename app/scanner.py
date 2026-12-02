"""
scanner.py
Detector HEURÍSTICO de archivos sospechosos. Este módulo realiza un análisis 
estático mediante heurísticas de nombre, extensión y metadatos de archivo, 
complementando la protección de Windows Defender.

El módulo utiliza un recorrido iterativo seguro para navegar el sistema de archivos, 
aplicando validaciones estrictas antes de cada acceso para evitar la resolución de 
puntos de reanálisis (Junction/Symlink) y rutas protegidas.
"""

from __future__ import annotations
import subprocess
import re
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from datetime import datetime
from functools import lru_cache
from typing import List, Optional, Union, Final, Protocol, Sequence, Tuple, TYPE_CHECKING, TypeAlias, TypeGuard

# Importación local según reglas de proyecto (imports planos)
from safety import is_protected_path

if TYPE_CHECKING:
    from typing import Type

# Configuración de logger para el seguimiento de excepciones en el escaneo
logger: Final = logging.getLogger(__name__)

# Constantes de Win32 API para la identificación precisa de estructuras de archivos
FILE_ATTRIBUTE_REPARSE_POINT: Final = 0x400  # Indica que es un punto de reanálisis (Junction/Symlink)
FILE_ATTRIBUTE_DIRECTORY: Final = 0x10       # Indica que es una entrada de directorio
ERROR_SHARING_VIOLATION: Final = 32          # Acceso denegado: archivo abierto por otro proceso
ERROR_ACCESS_DENIED: Final = 5               # Acceso denegado: permisos insuficientes
ERROR_FILE_NOT_FOUND: Final = 2              # Archivo eliminado durante el recorrido
ERROR_NOT_READY: Final = 21                  # Unidad no lista (ej. unidad extraíble)

# Tags específicos utilizados por el sistema de archivos NTFS
IO_REPARSE_TAG_MOUNT_POINT: Final = 0xA0000003
IO_REPARSE_TAG_SYMLINK: Final = 0xA000000C

# Alias de tipos para mejorar la legibilidad y el análisis estático
ScanResult: TypeAlias = List["Suspicion"]
TraversalStack: TypeAlias = List[Tuple[str, int]]
VisitedNodes: TypeAlias = set[Tuple[int, int]]

@dataclass(frozen=True)
class ScannerLimits:
    """Configuración inmutable de los límites operativos del motor de escaneo."""
    path_length_limit: int = 260
    recent_file_window_hours: int = 24
    reparse_point_mask: int = FILE_ATTRIBUTE_REPARSE_POINT
    max_recursion_depth: int = 50
    cache_max_size: int = 1024

SCAN_LIMITS: Final = ScannerLimits()

@dataclass(frozen=True)
class Suspicion:
    """Representa una anomalía encontrada durante el análisis estático."""
    path: Path
    reason: str
    severity: str

class SuspicionCheck(Protocol):
    """
    Protocolo de interfaz funcional para heurísticas de seguridad.
    
    Cada función que implemente este protocolo debe retornar una instancia de 
    Suspicion si se detecta una amenaza, o None si el archivo es considerado seguro.
    """
    def __call__(
        self, 
        path: Path, 
        entry: Optional[os.DirEntry] = None, 
        now_ts: float = 0.0, 
        stats: Optional[os.stat_result] = None
    ) -> Optional[Suspicion]: ...

# Expresiones regulares para detección de patrones de ofuscación
DOUBLE_EXTENSION_RE: Final[re.Pattern] = re.compile(r"\.(pdf|jpg|png|docx|xlsx|txt)\.(exe|scr|bat|cmd|js|vbs)$", re.IGNORECASE)
RTL_CHAR_RE: Final[re.Pattern] = re.compile(r"[\u200f\u202e\u202d\u202b\u200b\u00a0\ufeff]")
RESERVED_NAMES: Final[frozenset[str]] = frozenset({"CON", "PRN", "AUX", "NUL", "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9", "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9"})
INVALID_CHARS: Final[str] = "<>:\"|?*"
UNC_PATH_RE: Final[re.Pattern] = re.compile(r"^\\\\[^\\\\]+\\")

# Conjuntos inmutables para filtrado rápido de heurísticas
SUSPICIOUS_ALL_EXTS: Final[frozenset[str]] = frozenset((".exe", ".scr", ".bat", ".cmd", ".js", ".vbs", ".ps1", ".pdf"))
SYSTEM_LOOKALIKES: Final[frozenset[str]] = frozenset({"svchost.exe", "explorer.exe", "csrss.exe", "winlogon.exe", "lsass.exe"})
TARGETED_DOWNLOAD_FOLDERS: Final[frozenset[str]] = frozenset({"downloads", "temp", "desktop"})
SYSTEM32_LOWER: Final[str] = "system32"

def _is_valid_stat(stats: Optional[os.stat_result]) -> TypeGuard[os.stat_result]:
    """Valida la integridad del objeto stat. Es crítico para evitar falsos positivos por errores de lectura en disco."""
    if stats is None: return False
    return isinstance(getattr(stats, 'st_size', None), (int, float)) and isinstance(getattr(stats, 'st_mtime', None), (int, float))

def _is_reserved_name(name: str) -> bool:
    """Valida si un nombre de archivo coincide con dispositivos reservados por el sistema (ej. CON, NUL)."""
    return name.split('.')[0].upper() in RESERVED_NAMES

def _has_suspicious_chars(name: str) -> bool:
    """Detecta caracteres inválidos o secuencias de ofuscación RTL en nombres de archivo."""
    return any(c in name for c in INVALID_CHARS) or bool(RTL_CHAR_RE.search(name))

@lru_cache(maxsize=4096)
def _cached_is_protected(path_str: str) -> bool:
    """Valida contra lista negra global mediante caché LRU para reducir llamadas a I/O."""
    try:
        if not path_str or "\0" in path_str: return True
        return is_protected_path(Path(path_str))
    except (ValueError, TypeError, OSError):
        return True

def _get_canonical_path(path_str: str) -> str:
    """
    Normaliza rutas para comparaciones seguras.
    Bloquea rutas UNC, caracteres nulos y valida límites de MAX_PATH.
    """
    if not isinstance(path_str, str) or not path_str or "\0" in path_str:
        return ""
    try:
        if UNC_PATH_RE.match(path_str):
            return ""
        norm = os.path.abspath(path_str)
        if len(norm) > SCAN_LIMITS.path_length_limit: 
            return ""
        return norm
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError):
        return ""

def _is_safe_by_attributes(path: Path) -> bool:
    """
    Detecta puntos de reanálisis (Junction/Symlink). 
    Previene el escape del árbol de directorios que se está analizando.
    """
    try:
        attrs = path.stat().st_file_attributes
        return not (attrs & SCAN_LIMITS.reparse_point_mask)
    except (OSError, AttributeError, ValueError, TypeError):
        return True

def _is_valid_file_path(path: Union[Path, str, None]) -> bool:
    """Verifica si el objeto es un archivo ejecutable legítimo para ser procesado por heurísticas."""
    if path is None: return False
    abs_path = _get_canonical_path(str(path))
    if not abs_path or _cached_is_protected(abs_path): return False
    
    ext = os.path.splitext(abs_path)[1].lower()
    if ext not in SUSPICIOUS_ALL_EXTS: return False
    
    try:
        target_path = Path(abs_path)
        if not target_path.name or _is_reserved_name(target_path.name): return False
        return target_path.exists() and target_path.is_file() and _is_safe_by_attributes(target_path)
    except (OSError, PermissionError, ValueError, TypeError, FileNotFoundError):
        return False

def _is_readable(path: Union[Path, str, None]) -> bool:
    """Comprueba permisos de lectura antes de intentar acceder, evitando excepciones bloqueantes."""
    if path is None: return False
    abs_path = _get_canonical_path(str(path))
    if not abs_path or _cached_is_protected(abs_path):
        return False
    try:
        return os.access(abs_path, os.R_OK)
    except (OSError, PermissionError, ValueError, TypeError):
        return False

def _get_file_attributes(entry: os.DirEntry) -> int:
    """Obtiene atributos de Win32 sin seguir enlaces, para identificar tipos de archivos de forma eficiente."""
    try:
        stat_res = entry.stat(follow_symlinks=False)
        return int(getattr(stat_res, "st_file_attributes", 0))
    except (AttributeError, OSError, PermissionError, FileNotFoundError, TypeError, ValueError):
        return 0

def _safe_stat(entry: os.DirEntry) -> Optional[os.stat_result]:
    """Wraps os.stat para filtrar de forma silenciosa errores de sistema y puntos de reanálisis."""
    if entry is None: return None
    try:
        if _get_file_attributes(entry) & SCAN_LIMITS.reparse_point_mask:
            return None
        return entry.stat(follow_symlinks=False)
    except OSError as e:
        win_err = getattr(e, 'winerror', 0)
        if win_err not in (ERROR_SHARING_VIOLATION, ERROR_ACCESS_DENIED, ERROR_FILE_NOT_FOUND, ERROR_NOT_READY):
            logger.debug(f"Error accediendo a metadatos en {entry.path}: {e}")
        return None
    except (PermissionError, ValueError, TypeError, AttributeError):
        return None

def _is_valid_path_structure(path_str: Optional[str]) -> bool:
    """Valida la sanitización de nombres de archivo contra caracteres prohibidos o caracteres invisibles (RTL)."""
    if path_str is None or "\0" in path_str: return False
    abs_path_str = _get_canonical_path(path_str)
    if not abs_path_str or not os.path.exists(abs_path_str) or _cached_is_protected(abs_path_str):
        return False
    try:
        name = os.path.basename(abs_path_str)
        if not name or _is_reserved_name(name) or _has_suspicious_chars(name) or UNC_PATH_RE.match(abs_path_str):
            return False
        return True
    except (OSError, ValueError, TypeError, AttributeError):
        return False

# --- Suite de Heurísticas ---

def check_empty_file(path: Path, entry: Optional[os.DirEntry] = None, now_ts: float = 0.0, stats: Optional[os.stat_result] = None) -> Optional[Suspicion]:
    """
    Heurística: Detecta archivos con tamaño 0 bytes, a menudo asociados con 
    actividad maliciosa de persistencia o archivos dañados durante la creación.
    """
    if stats is not None and _is_valid_stat(stats) and stats.st_size == 0:
        return Suspicion(path, "Archivo vacío detectado", "warning")
    return None

def check_double_extension(path: Path, entry: Optional[os.DirEntry] = None, now_ts: float = 0.0, stats: Optional[os.stat_result] = None) -> Optional[Suspicion]:
    """
    Heurística: Detecta archivos que utilizan doble extensión (ej: archivo.pdf.exe) 
    para engañar al usuario final sobre el tipo de archivo real.
    """
    if path.name and DOUBLE_EXTENSION_RE.search(path.name):
        return Suspicion(path, "Doble extensión detectada", "warning")
    return None

def check_system_lookalike(path: Path, entry: Optional[os.DirEntry] = None, now_ts: float = 0.0, stats: Optional[os.stat_result] = None) -> Optional[Suspicion]:
    """
    Heurística: Identifica archivos que imitan nombres de procesos críticos 
    (ej: svchost.exe) fuera de las rutas protegidas del sistema (System32).
    """
    if path.name and path.name.lower() in SYSTEM_LOOKALIKES:
        if SYSTEM32_LOWER not in str(path).lower():
            return Suspicion(path, "Nombre de proceso del sistema fuera de ubicación legítima", "warning")
    return None

def check_recent_executable_in_downloads(path: Path, entry: Optional[os.DirEntry] = None, now_ts: float = 0.0, stats: Optional[os.stat_result] = None) -> Optional[Suspicion]:
    """
    Heurística: Evalúa si un ejecutable ha sido creado recientemente (según ventana de tiempo) 
    en carpetas volátiles frecuentemente utilizadas para descargas.
    """
    if stats is not None and _is_valid_stat(stats):
        try:
            parent = path.parent
            if parent and hasattr(parent, 'name') and parent.name.lower() in TARGETED_DOWNLOAD_FOLDERS:
                age_seconds = now_ts - float(stats.st_mtime)
                if age_seconds < (SCAN_LIMITS.recent_file_window_hours * 3600):
                    return Suspicion(path, "Ejecutable reciente en carpeta volátil", "info")
        except (AttributeError, TypeError, ValueError):
            pass
    return None

ALL_CHECKS: Final[Sequence[SuspicionCheck]] = (
    check_empty_file,
    check_double_extension,
    check_system_lookalike,
    check_recent_executable_in_downloads
)

class Scanner:
    """
    Motor coordinador encargado de recorrer el árbol de directorios y aplicar heurísticas de seguridad.
    
    Coordina la navegación recursiva mediante un stack, manteniendo un registro de nodos visitados
    para evitar ciclos y aplicando filtros de seguridad (`_is_safe_entry`) en cada paso.
    """
    def __init__(self, base_root: Path) -> None:
        self.results: ScanResult = []
        self.visited_paths: VisitedNodes = set()
        self.attr_cache: dict[str, os.stat_result] = {}
        self.root_canonical: str = _get_canonical_path(str(base_root))
        self.now_ts: float = datetime.now().timestamp()
        self._relevant_exts: Final[frozenset[str]] = SUSPICIOUS_ALL_EXTS

    def _is_inside_base_root(self, entry_path: str) -> bool:
        """Verifica que el elemento escaneado permanezca bajo la jerarquía raíz definida, evitando escapes fuera del scope."""
        norm_entry = _get_canonical_path(entry_path)
        return bool(norm_entry and norm_entry.startswith(self.root_canonical))

    def _has_invalid_name(self, name: str) -> bool:
        """Valida que el nombre del archivo no contenga caracteres reservados o secuencias de ofuscación (RTL)."""
        return _is_reserved_name(name) or _has_suspicious_chars(name)

    def _is_reparse_point(self, entry: os.DirEntry) -> bool:
        """Determina si una entrada es un punto de reanálisis (Junction o Symlink) utilizando atributos de sistema."""
        return bool(_get_file_attributes(entry) & SCAN_LIMITS.reparse_point_mask)

    def _is_safe_entry(self, entry: os.DirEntry, norm_path: str) -> bool:
        """
        Valida que una entrada sea segura para ser procesada.
        
        Verifica: Longitud de ruta, protección del sistema, jerarquía del root y puntos de reanálisis.
        """
        if not norm_path or len(norm_path) > SCAN_LIMITS.path_length_limit: return False
        if _cached_is_protected(norm_path) or not self._is_inside_base_root(norm_path): return False
        if self._is_reparse_point(entry): return False
        return True

    def _should_process_file(self, entry: os.DirEntry, norm_path: str) -> bool:
        """Filtro de seguridad para determinar si un archivo es candidato válido para análisis heurístico."""
        return entry.is_file(follow_symlinks=False) and self._is_relevant_extension(entry.name) and self._is_safe_entry(entry, norm_path)

    def _handle_directory(self, entry: os.DirEntry, stack: TraversalStack, depth: int, visited: VisitedNodes, norm_path: str) -> None:
        """Gestiona el descenso en la estructura de directorios, aplicando límites de profundidad y detección de ciclos."""
        try:
            if not self._is_safe_entry(entry, norm_path) or is_protected_path(Path(norm_path)):
                return None
            st = entry.stat(follow_symlinks=False)
            node_id = (st.st_dev, st.st_ino)
            if depth >= SCAN_LIMITS.max_recursion_depth or node_id in visited:
                return None
            visited.add(node_id)
            stack.append((entry.path, depth + 1))
        except (OSError, PermissionError):
            return None
        return None

    def _is_relevant_extension(self, name: str) -> bool:
        """Filtra nombres de archivo según la extensión para optimizar el rendimiento hacia archivos de interés."""
        _, ext = os.path.splitext(name)
        return ext.lower() in self._relevant_exts

    def process_entry(self, entry: os.DirEntry, stack: TraversalStack, depth: int, visited: VisitedNodes) -> None:
        """
        Procesa una entrada del sistema de archivos, delegando el manejo a directorios o ejecutando 
        las heurísticas de seguridad registradas para archivos.
        """
        if not entry or not hasattr(entry, 'path'): return
        try:
            if self._has_invalid_name(entry.name): return
            norm_path = _get_canonical_path(entry.path)
            if not norm_path or not self._is_safe_entry(entry, norm_path): return
            
            if entry.is_dir(follow_symlinks=False):
                self._handle_directory(entry, stack, depth, visited, norm_path)
            elif self._is_relevant_extension(entry.name):
                self._run_file_heuristics(Path(entry.path), entry)
        except (PermissionError, OSError, ValueError, TypeError):
            return

    def _run_file_heuristics(self, path: Path, entry: os.DirEntry) -> None:
        """Ejecuta en cadena todas las heurísticas registradas sobre un archivo candidato y registra las sospechas halladas."""
        try:
            stats = _safe_stat(entry)
            if not _is_valid_stat(stats): 
                return
                
            for check in ALL_CHECKS:
                try:
                    finding = check(path, entry, self.now_ts, stats)
                    if isinstance(finding, Suspicion):
                        self.results.append(finding)
                except (OSError, ValueError, TypeError, AttributeError, KeyError):
                    continue
        except (OSError, PermissionError, ValueError, TypeError):
            # Silenciar fallos inesperados de acceso durante la ejecución de heurísticas
            return

def scan_file(path: Path, now_ts: float, entry: Optional[os.DirEntry] = None) -> ScanResult:
    """
    Escanea un archivo individual y retorna una lista de objetos 'Suspicion'.
    
    Filtra errores silenciosamente para mantener la estabilidad si el archivo está bloqueado o desaparece.
    """
    path_str = str(path)
    if not _get_canonical_path(path_str) or not _is_readable(path_str): return []
    if not _is_safe_by_attributes(path): return []
    
    try:
        if not path.exists() or not path.is_file(): return []
        stats = entry.stat(follow_symlinks=False) if entry else path.stat()
    except (OSError, PermissionError, FileNotFoundError, TypeError, ValueError): 
        return []
    
    if not _is_valid_stat(stats): return []
    
    results: ScanResult = []
    for check in ALL_CHECKS:
        try:
            res = check(path, entry, now_ts, stats)
            if isinstance(res, Suspicion): results.append(res)
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return results

def scan_directory(directory: Union[str, Path, None]) -> ScanResult:
    """
    Realiza un recorrido recursivo controlado del sistema de archivos desde un directorio base.
    
    Utiliza una pila para evitar recursión y nodos visitados para prevenir bucles infinitos, retornando
    los resultados de todas las heurísticas aplicadas.
    """
    if directory is None: return []
    abs_path_str = _get_canonical_path(str(directory))
    if not abs_path_str or _cached_is_protected(abs_path_str): return []
    try:
        if not os.path.isdir(abs_path_str): return []
        st = os.stat(abs_path_str)
        scanner: Scanner = Scanner(base_root=Path(abs_path_str))
        stack: TraversalStack = [(abs_path_str, 0)]
        visited: VisitedNodes = {(st.st_dev, st.st_ino)}
        while stack:
            current_dir, depth = stack.pop()
            try:
                with os.scandir(current_dir) as it:
                    for entry in it:
                        scanner.process_entry(entry, stack, depth, visited)
            except (PermissionError, OSError, ValueError, TypeError, FileNotFoundError):
                continue
        return scanner.results
    except (OSError, RuntimeError, ValueError, TypeError): return []

def run_windows_defender_quick_scan() -> str:
    """Interactúa con PowerShell para verificar el estado de la seguridad de Windows."""
    try:
        status = subprocess.run(
            ["powershell", "-Command", "Get-MpComputerStatus | Select-Object -ExpandProperty RealTimeProtectionEnabled"],
            capture_output=True, text=True, timeout=10
        )
        if status.returncode != 0 or not status.stdout or status.stdout.strip() != "True":
            return "Protección en tiempo real desactivada o estado desconocido. Escaneo omitido."
            
        result = subprocess.run(
            ["powershell", "-Command", "Start-MpScan -ScanType QuickScan"],
            capture_output=True, text=True, timeout=1800
        )
        if result.returncode != 0:
            return f"Error ejecutando escaneo: {result.stderr.strip() if result.stderr else 'Código de error desconocido'}"
        return str(result.stdout).strip() if result.stdout else "Escaneo finalizado."
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError, ValueError, TypeError) as e:
        return f"Error de sistema al ejecutar Defender: {str(e)}"
