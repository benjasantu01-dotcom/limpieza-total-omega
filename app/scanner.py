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

# Constantes de Win32 API para la identificación de estructuras de archivos NTFS.
# Utilizadas para filtrar puntos de reanálisis y manejar errores de acceso de sistema.
FILE_ATTRIBUTE_REPARSE_POINT: Final = 0x400  # Reparse Point (Junction/Symlink)
FILE_ATTRIBUTE_DIRECTORY: Final = 0x10       # Directory entry
ERROR_SHARING_VIOLATION: Final = 32          # Error: File in use by another process
ERROR_ACCESS_DENIED: Final = 5               # Error: Insufficient permissions
ERROR_FILE_NOT_FOUND: Final = 2              # Error: File deleted during traversal
ERROR_NOT_READY: Final = 21                  # Error: Device/Drive not ready

# Tags específicos utilizados por NTFS para identificar tipos de reanálisis
IO_REPARSE_TAG_MOUNT_POINT: Final = 0xA0000003
IO_REPARSE_TAG_SYMLINK: Final = 0xA000000C

# Alias de tipos para mejorar la legibilidad y el análisis estático
ScanResult: TypeAlias = List["Suspicion"]
# Pila de trabajo: (ruta_absoluta, nivel_de_profundidad)
TraversalStack: TypeAlias = List[Tuple[str, int]]
# Historial de nodos: (device_id, inode) para detección de ciclos y bucles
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
    
    Toda heurística debe ser una función pura que reciba los metadatos necesarios
    y retorne un objeto Suspicion si se detecta una amenaza.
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

def _is_valid_entry(entry: Optional[os.DirEntry]) -> TypeGuard[os.DirEntry]:
    """Valida la integridad del objeto de entrada del sistema de archivos."""
    return entry is not None and hasattr(entry, 'path') and entry.path is not None and "\0" not in entry.path

def _is_valid_stat(stats: Optional[os.stat_result]) -> TypeGuard[os.stat_result]:
    """Verifica que el objeto stat contenga los campos requeridos para el escaneo."""
    if stats is None: return False
    return isinstance(getattr(stats, 'st_size', None), (int, float)) and isinstance(getattr(stats, 'st_mtime', None), (int, float))

def _is_reserved_name(name: str) -> bool:
    """Detecta si un nombre corresponde a dispositivos reservados por el kernel de Windows."""
    return name.split('.')[0].upper() in RESERVED_NAMES

def _has_suspicious_chars(name: str) -> bool:
    """Detecta caracteres no imprimibles (RTL) o caracteres prohibidos en nombres NTFS."""
    return any(c in name for c in INVALID_CHARS) or bool(RTL_CHAR_RE.search(name))

@lru_cache(maxsize=4096)
def _cached_is_protected(path_str: str) -> bool:
    """Caché LRU para verificar rutas protegidas sin realizar I/O redundante."""
    try:
        if not path_str or "\0" in path_str: return True
        return is_protected_path(Path(path_str))
    except (ValueError, TypeError, OSError):
        return True

def _get_canonical_path(path_str: str) -> str:
    """Normaliza y valida rutas antes de cualquier operación de análisis."""
    if not isinstance(path_str, str) or not path_str or "\0" in path_str:
        return ""
    try:
        if UNC_PATH_RE.match(path_str):
            return ""
        abs_path = os.path.abspath(path_str)
        if not abs_path or "\0" in abs_path:
            return ""
        normalized_path = os.path.normpath(abs_path)
        if len(normalized_path) > SCAN_LIMITS.path_length_limit: 
            return ""
        return normalized_path
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError):
        return ""

def _is_safe_by_attributes(path: Path) -> bool:
    """Verifica que el archivo no sea un punto de reanálisis (Junction/Symlink)."""
    try:
        attrs = path.stat().st_file_attributes
        return not (attrs & SCAN_LIMITS.reparse_point_mask)
    except (OSError, AttributeError, ValueError, TypeError):
        return True

def _is_valid_file_path(path: Union[Path, str, None]) -> bool:
    """Verifica si la ruta apunta a un ejecutable no protegido."""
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

def _is_readable(path_str: str) -> bool:
    """Verifica la existencia del archivo de forma segura ante fallos de permisos."""
    if not path_str or "\0" in path_str or _cached_is_protected(path_str): return False
    try:
        return os.path.exists(path_str)
    except (OSError, ValueError, TypeError):
        return False

def _get_file_attributes(entry: os.DirEntry) -> int:
    """Recupera atributos del sistema de archivos sin seguir enlaces simbólicos."""
    try:
        stat_res = entry.stat(follow_symlinks=False)
        return int(getattr(stat_res, "st_file_attributes", 0))
    except (AttributeError, OSError, PermissionError, FileNotFoundError, TypeError, ValueError):
        return 0

def _safe_stat(entry: os.DirEntry) -> Optional[os.stat_result]:
    """Obtiene metadatos de archivo filtrando excepciones de sistema esperadas."""
    if not _is_valid_entry(entry): return None
    try:
        if _get_file_attributes(entry) & SCAN_LIMITS.reparse_point_mask:
            return None
        return entry.stat(follow_symlinks=False)
    except OSError as e:
        if getattr(e, 'winerror', 0) not in (ERROR_SHARING_VIOLATION, ERROR_ACCESS_DENIED, ERROR_FILE_NOT_FOUND, ERROR_NOT_READY):
            logger.debug(f"Error accediendo a metadatos en {entry.path}: {e}")
        return None
    except (PermissionError, ValueError, TypeError, AttributeError):
        return None

def _is_valid_path_structure(path_str: Optional[str]) -> bool:
    """Valida la integridad de la ruta y la ausencia de ofuscación de nombres."""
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
    """Detecta archivos vacíos (0 bytes), usualmente inútiles o residuos de descargas fallidas."""
    if not _is_valid_stat(stats): return None
    if stats.st_size == 0:
        return Suspicion(path, "Archivo vacío detectado", "warning")
    return None

def check_double_extension(path: Path, entry: Optional[os.DirEntry] = None, now_ts: float = 0.0, stats: Optional[os.stat_result] = None) -> Optional[Suspicion]:
    """Detecta archivos con doble extensión, técnica usada para disfrazar ejecutables como documentos."""
    if path is None or path.name is None: return None
    if DOUBLE_EXTENSION_RE.search(path.name):
        return Suspicion(path, "Doble extensión detectada", "warning")
    return None

def check_system_lookalike(path: Path, entry: Optional[os.DirEntry] = None, now_ts: float = 0.0, stats: Optional[os.stat_result] = None) -> Optional[Suspicion]:
    """Detecta ejecutables con nombres de servicios críticos fuera de carpetas del sistema."""
    if path is None or path.name is None: return None
    if path.name.lower() in SYSTEM_LOOKALIKES:
        if SYSTEM32_LOWER not in str(path).lower():
            return Suspicion(path, "Nombre de proceso del sistema fuera de ubicación legítima", "warning")
    return None

def check_recent_executable_in_downloads(path: Path, entry: Optional[os.DirEntry] = None, now_ts: float = 0.0, stats: Optional[os.stat_result] = None) -> Optional[Suspicion]:
    """Detecta ejecutables nuevos en carpetas volátiles (Downloads/Temp), punto común de entrada de malware."""
    if not _is_valid_stat(stats) or path is None: return None
    try:
        parent = path.parent
        if parent is not None and parent.name is not None and parent.name.lower() in TARGETED_DOWNLOAD_FOLDERS:
            age_seconds = now_ts - float(stats.st_mtime)
            if age_seconds < (SCAN_LIMITS.recent_file_window_hours * 3600):
                return Suspicion(path, "Ejecutable reciente en carpeta volátil", "info")
    except (AttributeError, TypeError, ValueError):
        return None
    return None

ALL_CHECKS: Final[Sequence[SuspicionCheck]] = (
    check_empty_file,
    check_double_extension,
    check_system_lookalike,
    check_recent_executable_in_downloads
)

class Scanner:
    """Motor coordinador que recorre el árbol de directorios y aplica heurísticas."""
    def __init__(self, base_root: Path) -> None:
        self.results: ScanResult = []
        self.visited_paths: VisitedNodes = set()
        self.attr_cache: dict[str, os.stat_result] = {}
        self.root_canonical: str = _get_canonical_path(str(base_root))
        self.now_ts: float = datetime.now().timestamp()

    def _is_inside_base_root(self, norm_entry: str) -> bool:
        """Confirma que la ruta analizada se mantenga dentro del ámbito raíz."""
        return bool(norm_entry and norm_entry.startswith(self.root_canonical))

    def _has_invalid_name(self, name: str) -> bool:
        """Valida que el nombre de archivo no infrinja reglas de seguridad."""
        return not name or _is_reserved_name(name) or _has_suspicious_chars(name)

    def _is_reparse_point(self, entry: os.DirEntry) -> bool:
        """Determina si la entrada es un punto de reanálisis."""
        return bool(_get_file_attributes(entry) & SCAN_LIMITS.reparse_point_mask)

    def _is_safe_entry(self, entry: os.DirEntry, norm_path: str) -> bool:
        """Verifica restricciones de alcance y seguridad antes de procesar una entrada."""
        if not norm_path or len(norm_path) > SCAN_LIMITS.path_length_limit: return False
        if _cached_is_protected(norm_path) or not self._is_inside_base_root(norm_path): return False
        if self._is_reparse_point(entry): return False
        return True

    def _should_process_file(self, entry: os.DirEntry, norm_path: str) -> bool:
        """Evalúa si un archivo es candidato para inspección profunda."""
        try:
            return entry.is_file(follow_symlinks=False) and self._is_relevant_extension(entry.name) and self._is_safe_entry(entry, norm_path)
        except (OSError, PermissionError):
            return False

    def _handle_directory(self, entry: os.DirEntry, stack: TraversalStack, depth: int, visited: VisitedNodes, norm_path: str) -> None:
        """Gestiona el descenso en la estructura de directorios evitando ciclos."""
        if not _is_valid_entry(entry): return
        if not self._is_safe_entry(entry, norm_path):
            return
        try:
            if not entry.is_dir(follow_symlinks=False): return
            st = entry.stat(follow_symlinks=False)
            node_id: Tuple[int, int] = (st.st_dev, st.st_ino)
            if depth >= SCAN_LIMITS.max_recursion_depth or node_id in visited:
                return
            visited.add(node_id)
            stack.append((entry.path, depth + 1))
        except (OSError, PermissionError):
            return

    @lru_cache(maxsize=128)
    def _is_relevant_extension(self, name: str) -> bool:
        """Filtro de extensiones para limitar el esfuerzo de escaneo."""
        return name.lower().endswith(tuple(SUSPICIOUS_ALL_EXTS))

    def process_entry(self, entry: os.DirEntry, stack: TraversalStack, depth: int, visited: VisitedNodes) -> None:
        """Coordina la inspección de entradas y delega según el tipo de objeto."""
        if not _is_valid_entry(entry): return
        try:
            if self._has_invalid_name(entry.name): return
            normalized_entry_path = _get_canonical_path(entry.path)
            if not normalized_entry_path or not self._is_safe_entry(entry, normalized_entry_path): return
            
            if entry.is_dir(follow_symlinks=False):
                self._handle_directory(entry, stack, depth, visited, normalized_entry_path)
            elif self._is_relevant_extension(entry.name):
                self._run_file_heuristics(Path(entry.path), entry)
        except (PermissionError, OSError, ValueError, TypeError):
            return

    def _run_file_heuristics(self, path: Path, entry: os.DirEntry) -> None:
        """Ejecuta la suite completa de heurísticas sobre un archivo dado."""
        try:
            stats = _safe_stat(entry)
            if not _is_valid_stat(stats): 
                return
                
            for check_func in ALL_CHECKS:
                try:
                    finding: Optional[Suspicion] = check_func(path, entry, self.now_ts, stats)
                    if isinstance(finding, Suspicion):
                        self.results.append(finding)
                except (OSError, ValueError, TypeError, AttributeError, KeyError):
                    continue
        except (OSError, PermissionError, ValueError, TypeError):
            return

def scan_file(path: Path, now_ts: float, entry: Optional[os.DirEntry] = None) -> ScanResult:
    """Función de conveniencia para realizar un escaneo único."""
    if not isinstance(path, Path) or not path.exists(): return []
    path_str = str(path)
    if not _get_canonical_path(path_str) or not _is_readable(path_str): return []
    if not _is_safe_by_attributes(path): return []
    
    try:
        if not path.is_file(): return []
        stats = entry.stat(follow_symlinks=False) if _is_valid_entry(entry) else path.stat()
    except (OSError, PermissionError, FileNotFoundError, TypeError, ValueError): 
        return []
    
    if not _is_valid_stat(stats): return []
    
    results: ScanResult = []
    for check in ALL_CHECKS:
        try:
            res: Optional[Suspicion] = check(path, entry, now_ts, stats)
            if isinstance(res, Suspicion): results.append(res)
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return results

def scan_directory(directory: Union[str, Path, None]) -> ScanResult:
    """Realiza un recorrido profundo, iterativo y seguro sobre el árbol de directorios."""
    if directory is None: return []
    abs_path_str = _get_canonical_path(str(directory))
    if not abs_path_str or not os.path.exists(abs_path_str) or _cached_is_protected(abs_path_str): return []
    try:
        st = os.stat(abs_path_str)
        if not os.path.isdir(abs_path_str): return []
        scanner: Scanner = Scanner(base_root=Path(abs_path_str))
        stack: TraversalStack = [(abs_path_str, 0)]
        visited: VisitedNodes = {(st.st_dev, st.st_ino)}
        while stack:
            current_dir, depth = stack.pop()
            if depth >= SCAN_LIMITS.max_recursion_depth: continue
            try:
                with os.scandir(current_dir) as it:
                    for entry in it:
                        # Validación proactiva contra inyección y rutas corruptas
                        if not _is_valid_entry(entry): continue
                        if len(entry.path) > SCAN_LIMITS.path_length_limit: continue
                        if _cached_is_protected(entry.path): continue
                        
                        scanner.process_entry(entry, stack, depth, visited)
            except (PermissionError, FileNotFoundError, OSError, ValueError, TypeError):
                continue
        return scanner.results
    except (OSError, RuntimeError, ValueError, TypeError): return []

def run_windows_defender_quick_scan() -> str:
    """Invoca PowerShell para ejecutar un escaneo rápido nativo de Windows Defender."""
    try:
        check_proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "Get-MpComputerStatus -ErrorAction SilentlyContinue | Select-Object -ExpandProperty RealTimeProtectionEnabled"],
            capture_output=True, text=True, timeout=10
        )
        if check_proc.returncode != 0 or not check_proc.stdout or check_proc.stdout.strip() != "True":
            return "Protección en tiempo real desactivada o estado desconocido. Escaneo omitido."
            
        scan_proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "Start-MpScan -ScanType QuickScan"],
            capture_output=True, text=True, timeout=1800
        )
        if scan_proc.returncode != 0:
            error_msg = scan_proc.stderr.strip() if scan_proc.stderr else "Error desconocido al ejecutar scan."
            return f"Error ejecutando escaneo: {error_msg}"
        return "Escaneo de Defender iniciado correctamente."
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError, ValueError, TypeError) as e:
        return f"Error de sistema al ejecutar Defender: {str(e)}"
