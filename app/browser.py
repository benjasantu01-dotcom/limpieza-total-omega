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
    Contenedor de estado compartido durante el escaneo recursivo.

    Attributes:
        sandbox_base_norm: Ruta absoluta normalizada para restringir el alcance.
        kernel32: Handle a kernel32.dll para consultas de atributos de bajo nivel.
        is_junction: Callback para detectar puntos de reparse sin seguir enlaces.
        visited_files: Conjunto de (dev, ino) para evitar conteo doble de archivos.
        visited_dirs: Conjunto de (dev, ino) para prevenir ciclos en el FS.
        never_touch_lower: Lista de nombres de archivos/carpetas sensibles bloqueados.
        max_depth: Límite de seguridad para evitar desbordamiento de recursión.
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
    Motor recursivo diseñado para calcular el uso de disco de cachés.
    
    Utiliza `os.scandir` para obtener metadatos (tipo de archivo, atributos) 
    durante la iteración inicial sin llamadas adicionales al SO, lo cual es
    más seguro y eficiente para evitar condiciones de carrera en el FS.
    """
    def __init__(self, context: ScanContext) -> None:
        self.ctx = context

    def _is_restricted_name(self, name: str) -> bool:
        """
        Verifica si el nombre de archivo es ilegal o está en la lista de exclusión.
        Evita procesar archivos con caracteres de control o nombres prohibidos.
        """
        if not name: return True
        return any(ord(c) < 32 for c in name) or name.lower() in self.ctx.never_touch_lower

    def _is_entry_valid(self, entry: os.DirEntry) -> bool:
        """
        Valida que una entrada del sistema de archivos sea apta para el escaneo.
        Descartamos enlaces simbólicos, puntos de unión y archivos con flags de sistema
        para asegurar que solo leemos caché de navegador auténtica y no enlaces 
        a otros directorios del sistema o unidades montadas.
        """
        if self._is_restricted_name(entry.name):
            return False
        if entry.is_symlink() or self.ctx.is_junction(entry.path):
            return False
        if _is_system_hidden(entry.path, self.ctx.kernel32):
            return False
        
        # Validación extra: impedir que el resolved path escape del sandbox
        try:
            if not str(Path(entry.path).resolve()).startswith(self.ctx.sandbox_base_norm):
                return False
        except (OSError, RuntimeError):
            return False
            
        return True

    def _should_stop_traversal(self, entry: os.DirEntry, depth: int) -> bool:
        """
        Determina si se debe abandonar el procesamiento de un nodo o rama, 
        evaluando restricciones de seguridad y profundidad máxima de recursión.
        """
        if not self._is_entry_valid(entry):
            return True
        if depth > self.ctx.max_depth:
            return True
        return False

    def _is_path_allowed(self, path_str: str) -> bool:
        """
        Valida que una ruta resida dentro del sandbox de ejecución permitido 
        y cumpla con las normas de integridad definidas en safety.py.
        """
        if not isinstance(path_str, str) or not path_str or _is_unc_path(path_str): 
            return False
        
        try:
            p = Path(path_str)
            if not p.exists() or is_protected_path(p) or not is_safe_to_modify(p):
                return False
            return str(p.resolve()).startswith(self.ctx.sandbox_base_norm)
        except (OSError, RuntimeError, ValueError):
            return False

    def _handle_directory(self, entry: os.DirEntry, depth: int) -> int:
        """
        Recorre subdirectorios asegurando permisos de lectura y evitando el 
        seguimiento de enlaces que escapen del control parental.
        """
        try:
            if not os.access(entry.path, os.R_OK):
                return 0
            if not entry.is_dir(follow_symlinks=False):
                return 0
            if not self.ctx.is_junction(entry.path):
                if not is_safe_to_modify(Path(entry.path)):
                    return 0
                return self.get_size(entry.path, depth + 1).bytes_found
        except (OSError, PermissionError):
            return 0
        return 0

    def _handle_file(self, entry: os.DirEntry) -> int:
        """
        Obtiene el tamaño de archivo deduplicando inodos. Esto previene 
        sobredimensionar el reporte cuando existen múltiples enlaces duros.
        """
        try:
            # Si el archivo está en uso exclusivo, os.access fallará o no será posible leerlo
            if not os.access(entry.path, os.R_OK):
                return 0
            st_file = entry.stat(follow_symlinks=False)
            file_id = (st_file.st_dev, st_file.st_ino)
            if file_id not in self.ctx.visited_files:
                self.ctx.visited_files.add(file_id)
                return st_file.st_size
        except (OSError, PermissionError):
            return 0
        return 0

    def _process_entry(self, entry: os.DirEntry, depth: int, total_bytes: int) -> int:
        """
        Nodo central de filtrado para `os.scandir`. Coordina la validación de 
        seguridad, detección de tipos y la suma acumulada de bytes encontrada.
        """
        try:
            if not self._is_entry_valid(entry):
                return total_bytes

            if self._should_stop_traversal(entry, depth):
                return total_bytes
                
            if entry.is_dir(follow_symlinks=False):
                return total_bytes + self._handle_directory(entry, depth)
            elif entry.is_file(follow_symlinks=False):
                return total_bytes + self._handle_file(entry)
        except (OSError, PermissionError, ValueError):
            pass
        return total_bytes

    def get_size(self, root_path: str, depth: int = 0) -> ScanResult:
        """
        Inicia el escaneo recursivo de una ruta específica, validando inodos 
        raíz para evitar ciclos recursivos infinitos en el FS.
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
    """Valida que una ruta relativa sea segura contra path traversal y chars prohibidos."""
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
    """Identifica los directorios raíz donde reside la caché del usuario."""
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
    """Encapsula `DirectoryScanner` para calcular el tamaño en bytes de un directorio dado."""
    if not isinstance(path, (str, Path)): return 0
    path_str = str(path)
    if not path_str or _is_unc_path(path_str): return 0
    
    try:
        abs_path = os.path.abspath(path_str)
        if not os.path.isabs(abs_path) or not os.path.exists(abs_path) or not os.path.isdir(abs_path) or not os.access(abs_path, os.R_OK): 
            return 0
        
        ctx = ScanContext(abs_path, _get_kernel32(), _IS_JUNCTION_FN, set(), set(), NEVER_TOUCH, MAX_SCAN_DEPTH)
        return DirectoryScanner(ctx).get_size(abs_path).bytes_found
    except (OSError, ValueError, TypeError):
        return 0

def _is_target_valid(target: Path, sandbox_root: str, kernel: Optional[ctypes.WinDLL]) -> bool:
    """
    Realiza una validación exhaustiva de la integridad de la ruta destino antes de iniciar el escaneo.
    
    Verifica los siguientes vectores:
    1. Escape de Sandbox: Asegura que la ruta resuelta pertenezca al directorio de perfil.
    2. Puntos de Reparse/Enlaces: Bloquea el seguimiento de enlaces externos al FS actual.
    3. Integridad de Componentes: Valida contra nombres protegidos, caracteres inválidos y atributos de sistema.
    4. Seguridad de Capas: Verifica recursivamente que cada nivel de la ruta sea seguro para procesar.
    """
    if not isinstance(target, Path): return False
    try:
        if not target.exists(): return False
        st = os.lstat(target)
        if (getattr(st, 'st_file_attributes', 0) & FileAttributes.REPARSE_POINT) or os.path.islink(target):
            return False

        resolved_target = target.resolve()
        target_abs = str(resolved_target)
        
        if not is_safe_to_modify(resolved_target) or is_protected_path(resolved_target): 
            return False
        
        if not target_abs.startswith(sandbox_root): 
            return False
            
        for part in resolved_target.parts:
            if not part or any(ord(c) < 32 for c in part) or any(c in part for c in PATH_FORBIDDEN_CHARS): 
                return False
        
        curr = Path(resolved_target.anchor)
        for part in resolved_target.parts[1:]:
            curr = curr / part
            if is_protected_path(curr) or part.lower() in NEVER_TOUCH: return False
            if _IS_JUNCTION_FN(str(curr)) or curr.is_symlink(): return False
        
        if _is_system_hidden(target_abs, kernel): return False
            
        return True
    except (OSError, PermissionError, RuntimeError, ValueError):
        return False

def detect_profiles(bases: Optional[Sequence[Path]] = None, cache_paths: Optional[BrowserMap] = None) -> List[BrowserCache]:
    """Realiza un escaneo sistemático de los directorios de caché de navegadores configurados."""
    if bases is not None and not isinstance(bases, (list, tuple)): return []
    raw_bases = list(bases) if isinstance(bases, (list, tuple)) else base_directories()
    
    browser_map = cache_paths if isinstance(cache_paths, dict) else BROWSER_CACHE_PATHS
    if not raw_bases or not isinstance(browser_map, dict): return []
        
    found: List[BrowserCache] = []
    kernel = _get_kernel32()
    
    for base in raw_bases:
        if not isinstance(base, Path) or not base.exists(): continue
        try:
            base_norm = str(base.resolve())
        except (OSError, RuntimeError):
            continue
            
        # Reutilizamos el contexto y el escáner para reducir allocs en el loop
        ctx = ScanContext(base_norm, kernel, _IS_JUNCTION_FN, set(), set(), NEVER_TOUCH, MAX_SCAN_DEPTH)
        scanner = DirectoryScanner(ctx)
        
        for browser_key, relative_path in browser_map.items():
            if not isinstance(browser_key, str) or not _is_valid_rel_path(relative_path): continue
            
            try:
                target = base.joinpath(*relative_path.split("\\"))
                if not _is_target_valid(target, base_norm, kernel): continue
                
                ctx.visited_files.clear()
                ctx.visited_dirs.clear()
                
                scan_res = scanner.get_size(str(target))
                if scan_res.success and scan_res.bytes_found > 0:
                    found.append(BrowserCache(browser_key, target, scan_res.bytes_found))
            except (OSError, TypeError, ValueError, PermissionError):
                continue
    
    found.sort(key=lambda c: c.size_bytes, reverse=True)
    return found

def total_cache_bytes(caches: Optional[Iterable[BrowserCache]] = None) -> int:
    """Suma total de bytes de una lista de hallazgos de caché."""
    if not isinstance(caches, (list, tuple, set)): return 0
    return sum(c.size_bytes for c in caches if isinstance(c, BrowserCache) and c.size_bytes > 0)

def summarize(caches: Optional[List[BrowserCache]] = None) -> List[str]:
    """Genera resumen formateado para interfaz de usuario."""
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
