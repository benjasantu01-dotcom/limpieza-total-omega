"""
browser.py — detección de cachés de navegadores.

SOLO LECTURA: detecta qué navegadores hay instalados, dónde guardan su
caché y cuánto ocupa. **No borra nada.** Limpiar caché de navegador es
seguro en general, pero borrar la carpeta equivocada del perfil puede
hacerte perder sesiones, contraseñas guardadas o marcadores, así que acá
solo se reportan las carpetas y su tamaño; la limpieza pasa por la carpeta
de revisión de `organizer.py`, con confirmación del usuario.

GARANTÍAS DE OPERACIÓN:
- El módulo nunca escala privilegios ni intenta modificar el disco.
- Las excepciones en el acceso a archivos (archivos bloqueados, permisos) 
  se capturan silenciosamente para evitar abortos en escaneos masivos.
- Solo se procesan rutas contenidas en el perfil de usuario (LOCALAPPDATA) 
  para prevenir la navegación fuera del scope permitido.
"""

from __future__ import annotations
import os
import ctypes
from dataclasses import dataclass
from pathlib import Path
from typing import (
    Iterable, Sequence, Dict, List, Optional, Callable, 
    Union, TypeAlias, NamedTuple, Set, TypeGuard, Any
)
import functools

from safety import is_protected_path, is_safe_to_modify

__all__ = [
    "BrowserCache",
    "BROWSER_CACHE_PATHS",
    "NEVER_TOUCH",
    "base_directories",
    "detect_profiles",
    "directory_size",
    "total_cache_bytes",
    "summarize",
    "SAFETY_NOTE",
]

JunctionChecker: TypeAlias = Callable[[str], bool]
BrowserMap: TypeAlias = Dict[str, str]
OSPath: TypeAlias = Union[str, Path]
VisitedDirs: TypeAlias = Set[tuple[int, int]]

PATH_FORBIDDEN_CHARS: Set[str] = {'*', '?', '<', '>', '|', '"'}

class FileAttributes:
    """Constantes de atributos de archivos Win32 para validación de seguridad."""
    READONLY: int = 0x01
    HIDDEN: int = 0x02
    SYSTEM: int = 0x04
    REPARSE_POINT: int = 0x400

SYSTEM_HIDDEN_FLAGS: int = (
    FileAttributes.HIDDEN | 
    FileAttributes.SYSTEM | 
    FileAttributes.REPARSE_POINT
)

@dataclass
class ScanContext:
    """
    Estado compartido para el escaneo recursivo.

    Attributes:
        sandbox_base_norm: Ruta base absoluta para limitar el alcance del escaneo.
        kernel32: Instancia opcional de la DLL kernel32 para consultas de atributos Win32.
        is_junction: Callback para identificar puntos de reparse (evita bucles infinitos).
        visited_files: Cache de tuplas (dev, ino) para evitar contar el mismo archivo físico.
        visited_dirs: Cache de tuplas (dev, ino) para evitar recursión circular en el FS.
        never_touch_lower: Lista de nombres de archivos/carpetas prohibidos por política de seguridad.
        max_depth: Límite máximo de recursión para prevenir desbordamiento de pila.
    """
    sandbox_base_norm: str
    kernel32: Optional[ctypes.WinDLL]
    is_junction: JunctionChecker
    visited_files: Set[tuple[int, int]]
    visited_dirs: VisitedDirs
    never_touch_lower: frozenset[str]
    max_depth: int = 20

class DirectoryScanner:
    """
    Motor recursivo de cálculo de tamaño con validación de seguridad proactiva.
    
    Implementa un escaneo controlado que verifica la integridad de cada entrada,
    evita seguimientos de enlaces simbólicos o junctions y respeta las restricciones
    de la política de seguridad definida en `safety.py`.
    """
    def __init__(self, context: ScanContext) -> None:
        self.ctx = context

    def _is_restricted_name(self, name: str) -> bool:
        """
        Verifica si el nombre de una entrada está en la lista negra (NEVER_TOUCH)
        o contiene caracteres de control prohibidos (< 32).
        """
        if not name: return True
        return any(ord(c) < 32 for c in name) or name.lower() in self.ctx.never_touch_lower

    def _is_entry_valid(self, entry: os.DirEntry) -> bool:
        """
        Valida que la entrada no sea un enlace simbólico, junction o archivo del sistema.
        Actúa como filtro de seguridad en cada iteración del escaneo.
        """
        if self._is_restricted_name(entry.name):
            return False
        if entry.is_symlink() or self.ctx.is_junction(entry.path):
            return False
        if _is_system_hidden(entry.path, self.ctx.kernel32):
            return False
        return True

    def _should_stop_traversal(self, entry: os.DirEntry, depth: int) -> bool:
        """
        Determina si el escaneo debe abortar una rama del árbol debido a restricciones
        de seguridad, profundidad o tipos de archivos prohibidos.
        """
        if not self._is_entry_valid(entry):
            return True
        if depth > self.ctx.max_depth:
            return True
        return False

    def _is_path_allowed(self, path_str: str) -> bool:
        """
        Verifica si la ruta está dentro del sandbox permitido y cumple con los
        criterios de seguridad (no UNC, no protegida, modificable).
        """
        if not isinstance(path_str, str) or not path_str or _is_unc_path(path_str): 
            return False
        
        try:
            p = Path(path_str)
            if not p.exists() or is_protected_path(p) or not is_safe_to_modify(p):
                return False
            return str(p.absolute()).startswith(self.ctx.sandbox_base_norm)
        except (OSError, RuntimeError, ValueError):
            return False

    def _handle_directory(self, entry: os.DirEntry, depth: int) -> int:
        """
        Gestiona la recursión en directorios. Realiza comprobaciones de seguridad
        antes de delegar el cálculo al nivel inferior.
        """
        try:
            if not hasattr(entry, 'path') or not os.access(entry.path, os.R_OK):
                return 0
            if not entry.is_dir(follow_symlinks=False):
                return 0
            if not self.ctx.is_junction(entry.path):
                if not is_safe_to_modify(Path(entry.path)):
                    return 0
                return self.get_size(entry.path, depth + 1).bytes_found
        except OSError:
            return 0
        return 0

    def _handle_file(self, entry: os.DirEntry) -> int:
        """
        Obtiene el tamaño de archivo. Utiliza el identificador de nodo (dev/ino)
        para asegurar que no se contabilice el mismo archivo físico múltiples veces.
        """
        try:
            if not hasattr(entry, 'path') or not os.access(entry.path, os.R_OK):
                return 0
            st_file = entry.stat(follow_symlinks=False)
            file_id = (st_file.st_dev, st_file.st_ino)
            if file_id not in self.ctx.visited_files:
                self.ctx.visited_files.add(file_id)
                return st_file.st_size
        except (OSError, AttributeError):
            return 0
        return 0

    def _process_entry(self, entry: os.DirEntry, depth: int, total_bytes: int) -> int:
        """
        Procesa una entrada individual (archivo o carpeta). Filtra elementos prohibidos
        y delega el conteo según el tipo de objeto detectado.
        """
        if entry is None or not hasattr(entry, 'path') or not entry.path: 
            return total_bytes
        
        try:
            path_obj = Path(entry.path)
            if not path_obj.exists() or not is_safe_to_modify(path_obj) or is_protected_path(path_obj):
                return total_bytes

            if self._is_restricted_name(entry.name):
                return total_bytes

            if self._should_stop_traversal(entry, depth):
                return total_bytes
                
            if entry.is_dir(follow_symlinks=False):
                return total_bytes + self._handle_directory(entry, depth)
            elif entry.is_file(follow_symlinks=False):
                return total_bytes + self._handle_file(entry)
        except (OSError, PermissionError, AttributeError, ValueError):
            pass
        return total_bytes

    def get_size(self, root_path: str, depth: int = 0) -> ScanResult:
        """
        Punto de entrada para el cálculo de tamaño recursivo. Valida el nodo raíz,
        detecta ciclos mediante IDs de directorio y orquesta la iteración del contenido.
        """
        if depth > self.ctx.max_depth or not os.access(root_path, os.R_OK) or _is_unc_path(root_path):
            return ScanResult(0, True)

        try:
            st = os.lstat(root_path)
            attrs = getattr(st, 'st_file_attributes', 0)
            if self.ctx.is_junction(root_path) or (attrs & FileAttributes.REPARSE_POINT) or os.path.islink(root_path):
                return ScanResult(0, True)
            dir_id = (st.st_dev, st.st_ino)
        except (OSError, PermissionError, FileNotFoundError):
            return ScanResult(0, False)

        if dir_id in self.ctx.visited_dirs:
            return ScanResult(0, True)

        self.ctx.visited_dirs.add(dir_id)
        total_bytes: int = 0
        
        try:
            with os.scandir(root_path) as iterator:
                for entry in iterator:
                    total_bytes = self._process_entry(entry, depth, total_bytes)
            return ScanResult(total_bytes, True)
        except (OSError, PermissionError, FileNotFoundError): 
            return ScanResult(0, False)

def safe_path_operation(default: Any) -> Callable[[Callable], Callable]:
    """Decorador para capturar errores de E/S de forma silenciosa en operaciones no críticas."""
    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                return func(*args, **kwargs)
            except (OSError, PermissionError, RuntimeError, AttributeError, ValueError, TypeError, FileNotFoundError):
                return default
        return wrapper
    return decorator

class ScanResult(NamedTuple):
    """Resultado final del cálculo de tamaño."""
    bytes_found: int
    success: bool

def _is_junction_default(path: str) -> bool:
    return False

_IS_JUNCTION_FN: JunctionChecker = getattr(os.path, 'isjunction', _is_junction_default)

BROWSER_CACHE_PATHS: BrowserMap = {
    "Google Chrome": r"Google\Chrome\User Data\Default\Cache",
    "Microsoft Edge": r"Microsoft\Edge\User Data\Default\Cache",
    "Brave": r"BraveSoftware\Brave-Browser\User Data\Default\Cache",
    "Opera": r"Opera Software\Opera Stable\Cache",
    "Vivaldi": r"Vivaldi\User Data\Default\Cache",
    "Chrome (código)": r"Google\Chrome\User Data\Default\Code Cache",
    "Edge (código)": r"Microsoft\Edge\User Data\Default\Code Cache",
    "Chrome (GPU)": r"Microsoft\Edge\User Data\Default\GPUCache",
}

def _is_valid_rel_path(path_candidate: Any) -> TypeGuard[str]:
    """
    Valida que una ruta relativa sea segura para concatenar, evitando path traversal ('..')
    y caracteres que podrían romper la ruta en Windows o Linux.
    """
    if not isinstance(path_candidate, str) or not path_candidate.strip(): return False
    if os.path.isabs(path_candidate) or path_candidate.startswith(('\\', '/')): return False
    if ".." in os.path.normpath(path_candidate): return False
    if any(c in path_candidate for c in PATH_FORBIDDEN_CHARS): return False
    if any(ord(c) < 32 for c in path_candidate): return False
    return True

for _k, _v in BROWSER_CACHE_PATHS.items():
    if not _is_valid_rel_path(_v):
        raise ValueError(f"Ruta de configuración insegura detectada: {_v}")

NEVER_TOUCH: frozenset[str] = frozenset({
    "login data", "cookies", "web data", "bookmarks", "history",
    "preferences", "local state", "extensions", "profile",
})

SAFETY_NOTE: str = (
    "Solo se listan carpetas de caché, que el navegador regenera solo. "
    "Nunca se tocan contraseñas, cookies, marcadores ni historial."
)

MAX_SCAN_DEPTH: int = 15
BYTES_TO_MB: float = 1024 * 1024

@dataclass
class BrowserCache:
    """Modelo de datos que representa una ubicación de caché de navegador detectada."""
    browser: str
    path: Path
    size_bytes: int

    @property
    def size_mb(self) -> float:
        """Representa el tamaño ocupado en MB con redondeo a dos decimales."""
        return round(self.size_bytes / BYTES_TO_MB, 2)

@safe_path_operation(None)
def _get_kernel32() -> Optional[ctypes.WinDLL]:
    """Carga la interfaz Win32 para inspección profunda de atributos."""
    if os.name != 'nt': return None
    dll = ctypes.WinDLL('kernel32.dll', use_last_error=True)
    return dll if hasattr(dll, 'GetFileAttributesW') else None

def _is_unc_path(path_str: Optional[str]) -> TypeGuard[str]:
    """Detecta si la ruta es una ruta de red UNC (fuera de alcance de la app)."""
    return isinstance(path_str, str) and (path_str.startswith(r"\\") or path_str.startswith("//"))

def base_directories() -> List[Path]:
    """
    Identifica los directorios raíz donde reside la caché del usuario.
    Retorna LOCALAPPDATA si es una ruta válida y no UNC.
    """
    local_env = os.environ.get("LOCALAPPDATA")
    if not isinstance(local_env, str) or not local_env.strip() or _is_unc_path(local_env):
        return []
    
    try:
        p = Path(local_env)
        if p.exists() and p.is_dir() and os.access(p, os.R_OK):
            if is_safe_to_modify(p) and not is_protected_path(p):
                return [p]
    except (OSError, RuntimeError, FileNotFoundError):
        return []
    return []

@safe_path_operation(False)
def _is_system_hidden(entry_path: str, kernel32: Optional[ctypes.WinDLL]) -> bool:
    """Verifica si un archivo posee atributos de sistema o está oculto mediante llamadas a Win32 API."""
    if kernel32 is None: return False
    attrs = kernel32.GetFileAttributesW(entry_path)
    return attrs != 0xFFFFFFFF and bool(attrs & SYSTEM_HIDDEN_FLAGS)

@safe_path_operation(0)
def directory_size(path: Optional[OSPath]) -> int:
    """
    Función de utilidad que encapsula `DirectoryScanner` para calcular el tamaño 
    total en bytes de un directorio dado.
    """
    if not isinstance(path, (str, Path)): return 0
    path_str = str(path)
    if not path_str or _is_unc_path(path_str): return 0
    
    try:
        abs_path = os.path.abspath(path_str)
        if not os.path.exists(abs_path) or not os.path.isdir(abs_path) or not os.access(abs_path, os.R_OK): 
            return 0
        
        ctx = ScanContext(abs_path, _get_kernel32(), _IS_JUNCTION_FN, set(), set(), NEVER_TOUCH, MAX_SCAN_DEPTH)
        return DirectoryScanner(ctx).get_size(abs_path).bytes_found
    except (OSError, ValueError, TypeError):
        return 0

def _is_canonical_path(target: Path, base_norm: str) -> bool:
    """Valida que la ruta sea canónica y resida dentro del sandbox permitido."""
    try:
        target_abs = str(target.resolve())
        return target_abs.startswith(base_norm)
    except (OSError, RuntimeError):
        return False

def _is_target_valid(target: Path, sandbox_root: str, kernel: Optional[ctypes.WinDLL]) -> bool:
    """
    Validación de ruta segura para prevenir escapes de sandbox. Verifica cada parte
    del path contra `safety.py`, `NEVER_TOUCH` y enlaces simbólicos.
    """
    if not isinstance(target, Path): return False
    try:
        # Pre-validación de seguridad antes de cualquier operación profunda
        if not is_safe_to_modify(target) or is_protected_path(target): return False
        
        if not target.exists() or len(target.parts) > 64: return False
        for part in target.parts:
            if not part or any(ord(c) < 32 for c in part) or any(c in part for c in PATH_FORBIDDEN_CHARS): 
                return False
        
        target_abs = str(target.absolute())
        if not target_abs.startswith(sandbox_root): return False
        if not _is_canonical_path(target, sandbox_root): return False
        
        curr = Path(target.anchor)
        for part in target.parts[1:]:
            curr = curr / part
            if is_protected_path(curr) or part.lower() in NEVER_TOUCH: return False
            if _IS_JUNCTION_FN(str(curr)) or curr.is_symlink(): return False
        
        if _is_system_hidden(target_abs, kernel): return False
            
        return True
    except (OSError, PermissionError, RuntimeError, ValueError):
        return False

def detect_profiles(bases: Optional[Sequence[Path]] = None, cache_paths: Optional[BrowserMap] = None) -> List[BrowserCache]:
    """
    Realiza un escaneo sistemático de los directorios de caché de navegadores.
    Filtra hallazgos inválidos y retorna una lista de objetos `BrowserCache` ordenados por tamaño.
    """
    if bases is not None and not isinstance(bases, (list, tuple)): return []
    raw_bases = list(bases) if isinstance(bases, (list, tuple)) else base_directories()
    
    browser_map = cache_paths if isinstance(cache_paths, dict) else BROWSER_CACHE_PATHS
    if not raw_bases: return []
        
    found: List[BrowserCache] = []
    kernel = _get_kernel32()
    
    for base in raw_bases:
        if not isinstance(base, Path): continue
        try:
            if not base.exists(): continue
            base_norm = str(base.absolute())
        except (OSError, RuntimeError):
            continue
            
        ctx = ScanContext(base_norm, kernel, _IS_JUNCTION_FN, set(), set(), NEVER_TOUCH, MAX_SCAN_DEPTH)
        scanner = DirectoryScanner(ctx)
        
        for browser_key, relative_path in browser_map.items():
            if not _is_valid_rel_path(relative_path): continue
            
            try:
                target = base.joinpath(*relative_path.split("\\"))
                if not _is_target_valid(target, base_norm, kernel): continue
                
                ctx.visited_files.clear()
                ctx.visited_dirs.clear()
                
                scan_res = scanner.get_size(str(target))
                if scan_res.success and scan_res.bytes_found > 0:
                    found.append(BrowserCache(str(browser_key), target, scan_res.bytes_found))
            except (OSError, TypeError, ValueError, PermissionError):
                continue
    
    found.sort(key=lambda c: c.size_bytes, reverse=True)
    return found

def total_cache_bytes(caches: Optional[Iterable[BrowserCache]] = None) -> int:
    """Suma total de bytes de una lista de hallazgos de caché."""
    if not isinstance(caches, (list, tuple, set)): return 0
    return sum(c.size_bytes for c in caches if isinstance(c, BrowserCache) and c.size_bytes > 0)

def summarize(caches: Optional[List[BrowserCache]] = None) -> List[str]:
    """Genera una representación textual formateada (UI) con los resultados del escaneo."""
    if caches is not None and not isinstance(caches, list):
        return ["Error: Formato de datos no válido para resumen."]
        
    current_caches = caches if isinstance(caches, list) else detect_profiles()
    if not current_caches: return ["No se detectaron cachés de navegador en este sistema."]
    
    validated_caches = [c for c in current_caches if isinstance(c, BrowserCache)]
    if not validated_caches: return ["No se detectaron cachés de navegador en este sistema."]
    
    total_bytes = total_cache_bytes(validated_caches)
    total_mb = round(total_bytes / BYTES_TO_MB, 2)
    lines = [f"Caché de navegadores: {total_mb} MB en {len(validated_caches)} carpeta(s)", ""]
    for cache in validated_caches:
        lines.append(f"  {cache.browser:<20} {cache.size_mb:>9} MB")
        lines.append(f"      {cache.path}")
    lines.extend(["", SAFETY_NOTE])
    return lines
