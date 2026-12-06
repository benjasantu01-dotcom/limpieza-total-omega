"""
quarantine.py — cuarentena reversible para archivos sospechosos.

ES LA PIEZA QUE UNE LIMPIADOR Y ANTIVIRUS
-----------------------------------------
Este módulo implementa un sandbox seguro para aislar archivos sospechosos detectados
por `scanner.py`. El flujo garantiza que ningún archivo se elimine permanentemente
sin intervención explícita. El mecanismo utiliza un manifiesto JSON protegido y
validaciones de integridad mediante hash SHA256 para prevenir manipulaciones.

Seguridad:
  - Todo movimiento es atómico (uso de archivos temporales + fsync).
  - Se detectan condiciones de carrera (TOCTOU) mediante comparación de inodos.
  - Se prohíbe el acceso a rutas del sistema mediante `safety.py`.
"""

from __future__ import annotations
import json
import os
import shutil
import uuid
import hashlib
import tempfile
import ctypes
import time
import fcntl
import unicodedata
from dataclasses import dataclass, asdict
from datetime import datetime
from pathlib import Path
from typing import List, Union, Dict, Any, TypeAlias, Set, Tuple, Optional, Callable, TypeVar, ParamSpec

from safety import (
    UnsafePathError,
    ensure_safe_to_modify,
    is_safe_to_modify,
    is_protected_path,
    is_within_directory,
)

# --- Tipos y Alias ---
PathLike: TypeAlias = Union[str, Path]
ManifestData: TypeAlias = List[Dict[str, Any]]
Inode: TypeAlias = int
DeviceId: TypeAlias = int
T = TypeVar("T")
P = ParamSpec("P")

# --- Constantes de Configuración ---
DEFAULT_QUARANTINE_DIR: str = "~/LimpiezaTotalOmega/_Cuarentena"
MANIFEST_NAME: str = "manifest.json"
CHUNK_SIZE: int = 262144        # 256 KB: Balance entre uso de memoria y rendimiento de I/O
CACHE_TTL: float = 30.0        # Segundos de validez para caché de metadatos (evita syscalls excesivas)
TEMP_FILE_TTL: float = 3600.0  # Tiempo máximo de vida para archivos temporales huérfanos

# Atributos de archivo binarios (Windows API constants)
WIN_FILE_ATTRIBUTES = {
    "READONLY": 0x01,
    "HIDDEN": 0x02,
    "SYSTEM": 0x04,
    "TEMPORARY": 0x100,
    "REPARSE_POINT": 0x400
}

WINDOWS_RESERVED_NAMES: Set[str] = {
    "CON", "PRN", "AUX", "NUL", "COM1", "COM2", "COM3", "COM4", "COM5", 
    "COM6", "COM7", "COM8", "COM9", "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", 
    "LPT6", "LPT7", "LPT8", "LPT9"
}

# --- Cachés globales de estado ---
_MANIFEST_CACHE: Dict[Path, Tuple[List[QuarantineItem], float, int]] = {}
_HASH_CACHE: Dict[Tuple[int, int, float, float], Tuple[str, float]] = {}
_WIN_ATTR_CACHE: Dict[str, Tuple[int, float]] = {}
_INODE_USE_CACHE: Dict[Tuple[int, int], Tuple[bool, float]] = {}
_EXCLUSIVITY_CACHE: Dict[Tuple[int, int], Tuple[bool, float]] = {}

# --- Decoradores de Robustez ---
def retry_io(func: Callable[P, T]) -> Callable[P, T]:
    """
    Decora funciones de I/O con una estrategia de reintento exponencial.
    
    Implementa hasta 3 intentos con backoff para mitigar errores transitorios 
    de bloqueo de archivos en sistemas operativos.
    """
    import functools
    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
        last_ex: Optional[Exception] = None
        for i in range(3):
            try:
                return func(*args, **kwargs)
            except (OSError, IOError, PermissionError) as e:
                last_ex = e
                time.sleep(0.05 * (2 ** i))
        raise last_ex if last_ex else IOError("Error de I/O persistente.")
    return wrapper

# --- Exportación ---
__all__: Tuple[str, ...] = (
    "QuarantineItem", "DEFAULT_QUARANTINE_DIR", "MANIFEST_NAME",
    "quarantine_dir", "load_manifest", "save_manifest",
    "quarantine_file", "list_items", "restore_item",
    "purge_item", "purge_all", "total_quarantined_bytes", "summarize",
)

def _get_canonical_path(path: Path) -> Path:
    """Normaliza una ruta resolviendo referencias relativas a absolutas y eliminando redundancias."""
    try:
        return Path(os.path.abspath(os.path.normpath(path)))
    except (OSError, ValueError):
        return path

def _get_cache_key(st: os.stat_result) -> Tuple[int, int, float, float]:
    """Genera una clave única de caché basada en inodo, dispositivo y tiempo de modificación."""
    return (st.st_dev, st.st_ino, st.st_mtime, float(st.st_size))

def _is_file_locked(path: Path) -> bool:
    """Verifica si el proceso actual tiene permisos de escritura en la ruta especificada."""
    try:
        return not os.access(path, os.W_OK)
    except OSError:
        return True

def _is_file_accessible_for_copy(path: Path) -> bool:
    """
    Evalúa si un archivo es apto para ser movido a cuarentena.
    Verifica que el archivo no sea un hardlink para evitar daños colaterales.
    """
    try:
        if not path.exists() or not path.is_file(): return False
        _check_path_for_junctions(path)
        st = path.lstat()
        if st.st_nlink > 1: return False
        with open(path, "rb") as f:
            if os.fstat(f.fileno()).st_ino != st.st_ino: return False
        return True
    except (OSError, PermissionError, UnsafePathError):
        return False

@retry_io
def _sync_directory(directory: Path) -> None:
    """
    Realiza un flush de los buffers del sistema de archivos al hardware.
    
    Garantiza atomicidad asegurando que los cambios en los metadatos de directorio
    sean confirmados por el controlador de disco antes de continuar.
    """
    if not isinstance(directory, Path) or not directory.is_dir() or not is_safe_to_modify(directory):
        return
    
    if os.name == 'nt':
        handle = ctypes.windll.kernel32.CreateFileW(
            str(directory), 0x0001, 0x00000003, None, 3, 0x02000000, None
        )
        if handle != -1:
            try:
                ctypes.windll.kernel32.FlushFileBuffers(handle)
            except OSError:
                pass
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
    else:
        fd = -1
        try:
            fd = os.open(str(directory), os.O_DIRECTORY if hasattr(os, 'O_DIRECTORY') else os.O_RDONLY)
            os.fsync(fd)
        except (OSError, PermissionError):
            pass
        finally:
            if fd != -1:
                os.close(fd)

def _is_path_canonical(path: Path) -> Path:
    """Resuelve enlaces simbólicos para obtener la ruta física real y normalizada."""
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return _get_canonical_path(path)

def _check_for_reparse_points(path: Path) -> None:
    """
    Audita la ruta en busca de symlinks o Windows Reparse Points.
    Lanza UnsafePathError si detecta punteros que violan el aislamiento del sandbox.
    """
    if path is None: raise UnsafePathError("Ruta nula en chequeo de reparse.")
    try:
        if os.path.islink(path):
             raise UnsafePathError("Ruta detectada como enlace simbólico.")
    except OSError:
        pass
        
    if os.name == 'nt':
        attrs = _get_win_attributes(path)
        if attrs != -1 and (attrs & WIN_FILE_ATTRIBUTES["REPARSE_POINT"]):
            raise UnsafePathError("Ruta detectada como punto de reparse.")

def _check_path_for_junctions(path: Path) -> None:
    """Verifica recursivamente que ningún ancestro sea un punto de redirección (Junction/Mountpoint)."""
    curr = path
    for _ in range(16):
        _check_for_reparse_points(curr)
        if curr.parent == curr: break
        curr = curr.parent

def _get_win_attributes(path: Path) -> int:
    """Obtiene atributos de archivo de bajo nivel en Windows usando la WinAPI."""
    if os.name != 'nt': return 0
    p_str: str = str(path)
    
    cached = _WIN_ATTR_CACHE.get(p_str)
    if cached and (time.monotonic() - cached[1] < CACHE_TTL):
        return cached[0]
            
    try:
        attrs = ctypes.windll.kernel32.GetFileAttributesW(p_str)
        _WIN_ATTR_CACHE[p_str] = (attrs, time.monotonic())
        return attrs
    except (OSError, AttributeError):
        return -1

def _win_has_system_attributes(path: Path) -> bool:
    """Identifica si un archivo posee atributos de protección críticos (sistema/oculto/temporal)."""
    attrs = _get_win_attributes(path)
    if attrs == -1: return True
    
    critical_flags = (
        WIN_FILE_ATTRIBUTES["READONLY"] | 
        WIN_FILE_ATTRIBUTES["HIDDEN"] | 
        WIN_FILE_ATTRIBUTES["SYSTEM"] | 
        WIN_FILE_ATTRIBUTES["TEMPORARY"]
    )
    return bool(attrs & critical_flags)

def _verify_source_fs_permissions(path: Path) -> None:
    """Valida que la ruta sea local y esté libre de atributos de protección restrictivos."""
    p_str: str = str(path)
    if p_str.startswith(r"\\") or p_str.startswith("//"):
        raise UnsafePathError("Operaciones en rutas UNC no permitidas.")
    _check_path_for_junctions(path)
    if _win_has_system_attributes(path):
        raise UnsafePathError("Archivo protegido por atributos de sistema o temporal.")

def _is_filesystem_read_only(path: Path) -> bool:
    """Comprueba si el sistema de archivos de la ruta admite operaciones de escritura."""
    if path is None: return True
    if not path.exists(): return False
    return not os.access(path, os.W_OK)

@retry_io
def _is_file_exclusive(path: Path) -> bool:
    """
    Confirma mediante intento de apertura exclusiva si el archivo puede ser manipulado.
    Utiliza caché temporal para evitar syscalls repetitivas costosas.
    """
    if path is None or not path.exists():
        return False
    
    try:
        st = path.stat()
        key = (st.st_dev, st.st_ino)
        now = time.monotonic()
        
        cached = _EXCLUSIVITY_CACHE.get(key)
        if cached and (now - cached[1] < 1.0):
            return cached[0]
            
        is_exclusive = False
        if st.st_nlink > 1:
            is_exclusive = False
        elif os.name == 'nt':
            # 0x40000000 = GENERIC_WRITE, 0 = FILE_SHARE_NONE (exclusivo)
            handle = ctypes.windll.kernel32.CreateFileW(str(path), 0x40000000, 0, None, 3, 0x00000080, None)
            if handle != -1 and handle != -1: # INVALID_HANDLE_VALUE
                ctypes.windll.kernel32.CloseHandle(handle)
                is_exclusive = True
        else:
            fd = os.open(path, os.O_RDWR | os.O_EXCL)
            os.close(fd)
            is_exclusive = True
            
        _EXCLUSIVITY_CACHE[key] = (is_exclusive, now)
        return is_exclusive
    except (OSError, PermissionError, Exception):
        return False

@dataclass
class QuarantineItem:
    """
    Representa un registro de archivo en el sandbox de cuarentena.
    """
    item_id: str
    original_path: str
    stored_name: str
    size_bytes: int
    reason: str
    quarantined_at: str
    sha256: str = ""
    file_inode: Inode = 0
    device_id: DeviceId = 0
    mtime_snapshot: float = 0.0

    def __post_init__(self) -> None:
        try:
            self.size_bytes = max(0, int(self.size_bytes))
        except (ValueError, TypeError):
            self.size_bytes = 0

    @property
    def size_mb(self) -> float:
        """Retorna el tamaño del archivo convertido a MB."""
        return round(self.size_bytes / (1024 * 1024), 2)

    def to_dict(self) -> Dict[str, Any]:
        """Serializa los datos del ítem a un diccionario compatible con JSON."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Any) -> Optional[QuarantineItem]:
        """
        Reconstruye la instancia desde un diccionario, aplicando validaciones de tipo
        y seguridad sobre la ruta original.
        """
        if not isinstance(data, dict): return None
        try:
            required = ("item_id", "original_path", "stored_name", "size_bytes", "reason", "quarantined_at")
            if not all(k in data for k in required): return None
            
            orig_path = Path(str(data["original_path"]))
            if not orig_path.is_absolute() or is_protected_path(orig_path): return None
            
            size = int(data["size_bytes"])
            if size < 0: return None

            return cls(
                item_id=str(data["item_id"]), 
                original_path=str(orig_path), 
                stored_name=str(data["stored_name"]),
                size_bytes=size, 
                reason=str(data["reason"]), 
                quarantined_at=str(data["quarantined_at"]),
                sha256=str(data.get("sha256", "")), 
                file_inode=int(data.get("file_inode", 0)),
                device_id=int(data.get("device_id", 0)), 
                mtime_snapshot=float(data.get("mtime_snapshot", 0.0))
            )
        except (ValueError, TypeError, KeyError): 
            return None

    def _validate_integrity(self, stored_path: Path, st_stat: os.stat_result) -> bool:
        """Verifica la consistencia interna entre los metadatos guardados y el estado actual del disco."""
        try:
            if hasattr(os, 'getuid') and st_stat.st_uid != os.getuid(): return False
            if self.file_inode != 0 and st_stat.st_ino != self.file_inode: return False
            if self.device_id != 0 and st_stat.st_dev != self.device_id: return False
            if st_stat.st_nlink > 1: return False
            if self.mtime_snapshot != 0.0 and abs(st_stat.st_mtime - self.mtime_snapshot) > 1.0: return False
            return (stored_path.is_file() and st_stat.st_size == self.size_bytes and st_stat.st_size >= 0)
        except (OSError, PermissionError): return False

    def verify_integrity(self, stored_path: Path) -> bool:
        """Verifica la integridad del archivo comparando su hash SHA256 actual con el registrado."""
        if stored_path is None or not stored_path.exists(): return False
        try:
            st = stored_path.stat()
            _check_for_reparse_points(stored_path)
            if not self._validate_integrity(stored_path, st): return False
            return bool(self.sha256 and _get_sha256(stored_path, st) == self.sha256)
        except (OSError, PermissionError): return False

def _get_sha256(path: Path, st_stat: Optional[os.stat_result] = None) -> str:
    """Calcula el hash SHA256 del archivo con soporte de caché para optimizar lecturas múltiples."""
    try:
        st = st_stat or path.lstat()
        if os.path.islink(path): return ""
        
        key = _get_cache_key(st)
        now = time.monotonic()
        if key in _HASH_CACHE:
            cached_val, cached_time = _HASH_CACHE[key]
            if now - cached_time < CACHE_TTL:
                return cached_val
        
        h = _compute_file_hash(path)
        if h:
            _HASH_CACHE[key] = (h, now)
        return h
    except (OSError, IOError, MemoryError, PermissionError): 
        return ""

def _compute_file_hash(path: Path) -> str:
    """Realiza la lectura en bloques del archivo para calcular su hash SHA256 de forma eficiente."""
    hasher = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            if hasattr(hashlib, "file_digest"):
                return hashlib.file_digest(f, "sha256").hexdigest()
            while True:
                chunk = f.read(CHUNK_SIZE)
                if not chunk: break
                hasher.update(chunk)
        return hasher.hexdigest()
    except (OSError, IOError, PermissionError):
        return ""

def _is_file_in_use_by_system(path: Path) -> bool:
    """Determina si un archivo está bloqueado o siendo utilizado por procesos externos."""
    if path is None or not path.exists(): return False
    try:
        st = path.lstat()
        if os.path.islink(path): return True
        
        key = (st.st_dev, st.st_ino)
        now = time.monotonic()
        
        cached = _INODE_USE_CACHE.get(key)
        if cached and (now - cached[1] < 5.0):
            return cached[0]
        
        in_use = (
            not os.access(path, os.W_OK) or
            st.st_nlink > 1 or 
            _win_has_system_attributes(path) or 
            not _is_file_exclusive(path)
        )
        
        _INODE_USE_CACHE[key] = (in_use, now)
        return in_use
    except (OSError, PermissionError):
        return True

def _validate_unlink_constraints(path: Path, expected_hash: Optional[str], expected_inode: Inode) -> None:
    """
    Audita restricciones estrictas de seguridad antes de permitir la eliminación física (unlink).
    
    Verifica: integridad del manifiesto (no borrarlo), que la ruta no sea protegida por política
    global, ausencia de ataques de reparse points (symlinks/junctions), consistencia de inodos
    para evitar borrar archivos que cambiaron tras el registro en el manifiesto, y estado
    de uso por otros procesos del sistema.
    """
    if path.name == MANIFEST_NAME: raise UnsafePathError("Protección: No se permite borrar el manifiesto.")
    ensure_safe_to_modify(path)
    if is_protected_path(path): raise UnsafePathError("Protección: ruta protegida bloqueada.")
    if is_protected_path(path.parent): raise UnsafePathError("Protección de jerarquía: padre no seguro.")
    _check_path_for_junctions(path)
    if len(str(path)) > 260 or ":" in path.name: 
        raise UnsafePathError("Ruta de sistema excedida o ADS prohibido.")
    
    try:
        st = path.lstat()
        if not (st.st_mode & 0o100000): raise UnsafePathError("No es archivo regular.")
        if st.st_nlink > 1 or (expected_inode != 0 and st.st_ino != expected_inode): 
            raise UnsafePathError("Inconsistencia en inodo.")
        if hasattr(os, 'getuid') and st.st_uid != os.getuid(): 
            raise UnsafePathError("Error de propiedad.")
        if expected_hash and _get_sha256(path, st) != expected_hash: 
            raise UnsafePathError("Integridad comprometida: hash mismatch.")
    except (OSError, PermissionError) as e:
        raise UnsafePathError(f"Inaccesibilidad durante validación: {e}")
        
    if _is_file_in_use_by_system(path): 
        raise UnsafePathError("Archivo en uso.")

def _validate_file_for_unlink(path: Path, expected_hash: Optional[str], expected_inode: Inode, expected_device: DeviceId = 0) -> None:
    """Wrapper de auditoría previa a la destrucción de un archivo en cuarentena."""
    if path is None or not path.exists(): raise UnsafePathError("Ruta inexistente.")
    _validate_unlink_constraints(path, expected_hash, expected_inode)
    try:
        if expected_device != 0 and path.lstat().st_dev != expected_device: raise UnsafePathError("Falla de consistencia de dispositivo.")
    except OSError: raise UnsafePathError("Falla al consultar dispositivo.")

@retry_io
def _safe_unlink(path: Path, expected_hash: Optional[str] = None, expected_inode: Inode = 0, expected_device: DeviceId = 0) -> bool:
    """Realiza el borrado físico de un archivo tras validar exhaustivamente su integridad y permisos."""
    if not path or not path.exists(): return True
    if not path.is_file(): return False
    
    _validate_file_for_unlink(path, expected_hash, expected_inode, expected_device)
    
    parent = path.parent
    try:
        path.unlink()
        _sync_directory(parent)
        return not path.exists()
    except (FileNotFoundError, OSError):
        return not path.exists()

def _check_path_syntax_integrity(path: Path) -> None:
    """
    Audita la sintaxis de una ruta para prevenir inyecciones, caracteres prohibidos 
    y desbordamientos de buffer a nivel de sistema de archivos.
    """
    if path is None: raise UnsafePathError("Ruta nula.")
    
    p = _is_path_canonical(path)
    ps = os.fspath(p)
    
    rules = [
        (len(ps) > 260, "Longitud de ruta excedida."),
        (any(ord(c) < 32 for c in ps) or "\0" in ps, "Caracteres de control prohibidos."),
        ("~" in ps[1:], "Inyección de tilde en ruta."),
        (len(p.parts) > 32, "Profundidad de directorio excesiva."),
        (":" in p.name, "ADS (Alternative Data Streams) bloqueado."),
        (p.name.upper() in WINDOWS_RESERVED_NAMES, "Nombre de archivo reservado por el sistema."),
        (p.name != unicodedata.normalize("NFC", p.name), "Normalización Unicode inválida."),
        (p.name.endswith((" ", ".")), "Extensión o terminación peligrosa.")
    ]
    
    for condition, error_msg in rules:
        if condition: raise UnsafePathError(error_msg)
        
    _check_path_for_junctions(p)

def _sanitize_filename(filename: str) -> str:
    """Limpia caracteres de nombres para asegurar compatibilidad estricta en el sandbox."""
    return "".join(c for c in filename if c.isalnum() or c in "._-").lstrip(".")

def _generate_safe_stored_name(original_path: Path, item_id: str) -> str:
    """Genera un identificador de archivo seguro para el almacenamiento en cuarentena."""
    if not item_id: raise ValueError("ID requerido.")
    sanitized: str = _sanitize_filename(original_path.name)
    if not sanitized: sanitized = "unknown_file"
    parts: List[str] = sanitized.split('.')
    name_base: str = parts[0] if parts[0] else "q_file"
    if name_base.upper() in WINDOWS_RESERVED_NAMES: name_base = f"q_{name_base}"
    extension: str = f".{parts[-1]}" if len(parts) > 1 else ""
    candidate: str = f"{item_id}__{name_base[:64]}{extension}".replace(":", "_")[:128]
    if candidate.split('.')[0].upper() in WINDOWS_RESERVED_NAMES: candidate = f"safe_{candidate}"
    
    # Validar que no quede vacío tras la sanitización
    if not candidate or candidate.startswith('.'): candidate = f"q_{uuid.uuid4().hex[:8]}"
    return candidate

def _ensure_path_ownership(path: Path) -> None:
    """Verifica la propiedad UID del archivo/directorio en sistemas POSIX."""
    if path is None or not path.exists(): raise UnsafePathError("Ruta nula.")
    if hasattr(os, 'getuid'):
        try:
            if path.lstat().st_uid != os.getuid(): raise UnsafePathError("Propiedad no coincide.")
        except OSError: raise UnsafePathError("No se pudo verificar propiedad.")

def quarantine_dir(base: PathLike = DEFAULT_QUARANTINE_DIR) -> Path:
    """Obtiene y prepara el directorio de cuarentena, validando integridad de la ruta."""
    if not isinstance(base, (str, Path)) or not str(base).strip():
        raise ValueError("Directorio base vacío o tipo inválido.")
    
    path: Path = _is_path_canonical(Path(str(base)).expanduser())
    if len(path.parts) <= 1 or path.parent == path:
        raise UnsafePathError("Sandbox en raíz no permitido.")
    if ":" in path.name or any(part.upper() in WINDOWS_RESERVED_NAMES for part in path.parts):
        raise UnsafePathError("Ruta reservada o ADS.")
    if len(str(path)) > 240: raise UnsafePathError("Longitud excesiva.")
    if len(path.parts) > 16: raise UnsafePathError("Profundidad excesiva.")
    
    _check_path_for_junctions(path)
    if is_protected_path(path): raise UnsafePathError("Reside en ruta protegida.")
    
    if path.exists():
        _check_for_reparse_points(path)
        if not path.is_dir():
            raise UnsafePathError("Bloqueado por archivo existente.")
        if not is_safe_to_modify(path): raise UnsafePathError("Inseguro.")
        if not os.access(path, os.W_OK | os.R_OK): raise PermissionError("Inaccesible.")
        if _is_filesystem_read_only(path): raise PermissionError("Read-only.")
        
        if os.name != 'nt' and path.exists():
            if path.stat().st_dev != path.parent.stat().st_dev:
                raise UnsafePathError("No se permiten directorios en diferentes volúmenes.")
    else:
        try:
            path.mkdir(parents=True, exist_ok=True)
            _check_for_reparse_points(path)
        except OSError as e:
            if not path.exists(): raise RuntimeError(f"Falla de acceso al crear sandbox: {e}")
            
    try:
        now = time.time()
        with os.scandir(path) as iterator:
            for entry in iterator:
                if entry.name.startswith(".tmp_") and (now - entry.stat().st_mtime > TEMP_FILE_TTL):
                    try: os.unlink(entry.path)
                    except OSError: pass
    except (OSError, PermissionError): 
        pass
        
    _ensure_path_ownership(path)
    return path

def _manifest_path(base_dir: Path) -> Path:
    """Retorna la ruta completa al archivo de manifiesto central."""
    return (base_dir / MANIFEST_NAME)

def _is_within_quarantine_sandbox(path: Path, root: Path) -> bool:
    """Verifica si una ruta dada está dentro de los límites del sandbox."""
    if path is None or root is None: return False
    return is_within_directory(_is_path_canonical(path), _is_path_canonical(root))

def _check_device_consistency(source: Path, target_directory: Path) -> None:
    """Valida que origen y destino compartan el volumen físico para garantizar atomicidad."""
    if _is_path_canonical(source).lstat().st_dev != _is_path_canonical(target_directory).lstat().st_dev:
        raise UnsafePathError("Operación entre volúmenes distintos no permitida.")

def _check_isolation_safety_strict(source_abs: Path, target_abs: Path) -> None:
    """Auditoria estricta previa a mover un archivo a cuarentena."""
    _check_for_reparse_points(source_abs)
    if not source_abs.is_file(): raise UnsafePathError("Solo archivos regulares.")
    if source_abs.lstat().st_size == 0: raise UnsafePathError("Archivos vacíos no permitidos.")
    if _is_filesystem_read_only(target_abs): raise PermissionError("Destino read-only.")
    if not _is_file_accessible_for_copy(source_abs) or not _is_file_exclusive(source_abs):
        raise IOError("Origen bloqueado o en uso.")
    if hasattr(os, 'getuid') and source_abs.lstat().st_uid != os.getuid(): 
        raise UnsafePathError("Propiedad incorrecta.")
    _check_device_consistency(source_abs, target_abs)

def _check_for_collision(source_path: Path, target_directory: Path) -> None:
    """Verifica colisiones de rutas entre origen y destino."""
    resolved_target = _is_path_canonical(target_directory)
    if is_within_directory(source_path, resolved_target) or source_path == resolved_target:
        raise UnsafePathError("Colisión de rutas.")

def _validate_isolation_request(source_path: Path, target_directory: Path) -> None:
    """
    Auditoria general de requisitos antes de aislar archivos.
    
    Verifica que el directorio de destino sea seguro, que no existan colisiones, 
    que el sistema de archivos tenga espacio suficiente y que el origen cumpla 
    con las políticas de aislamiento estricto (sin atributos de sistema, sin 
    reparse points, etc).
    """
    _check_path_for_junctions(target_directory)
    if not target_directory.is_dir() or not is_safe_to_modify(target_directory): 
        raise UnsafePathError("Destino debe ser directorio seguro.")
    source_path = _is_path_canonical(source_path)
    
    try:
        if not source_path.exists() or not source_path.is_file():
            raise UnsafePathError("Origen debe ser archivo existente.")
        if source_path.lstat().st_size == 0:
            raise UnsafePathError("Archivos vacíos prohibidos.")
    except OSError as e:
        raise UnsafePathError(f"Error accediendo al origen: {e}")

    if ":" in source_path.name or source_path.name.endswith(" ") or source_path.name.endswith("."):
        raise UnsafePathError("Nombre de archivo inválido.")
    _check_path_syntax_integrity(source_path)
    _verify_source_fs_permissions(source_path)
    _check_for_reparse_points(source_path)
    if _win_has_system_attributes(source_path): 
        raise UnsafePathError("Aislamiento denegado: atributos de sistema.")
    if len(str(target_directory)) > 240: 
        raise UnsafePathError("Ruta demasiado larga.")
    _check_for_collision(source_path, target_directory)
    _ensure_disk_space(target_directory, source_path.lstat().st_size)
    _check_isolation_safety_strict(source_path, _is_path_canonical(target_directory))

def load_manifest(base: PathLike = DEFAULT_QUARANTINE_DIR, force_reload: bool = False) -> List[QuarantineItem]:
    """Carga y parsea el archivo de manifiesto JSON del sandbox, utilizando caché para eficiencia."""
    try: 
        base_dir: Path = quarantine_dir(base)
    except (OSError, UnsafePathError, PermissionError): 
        return []
    m_path: Path = _manifest_path(base_dir)
    if not m_path.exists():
        _MANIFEST_CACHE[base_dir] = ([], 0.0, 0)
        return []
    
    if not m_path.is_file():
        return []

    try:
        st = m_path.lstat()
        if not force_reload and base_dir in _MANIFEST_CACHE:
            cached_items, cached_mtime, cached_size = _MANIFEST_CACHE[base_dir]
            if cached_mtime == st.st_mtime and cached_size == st.st_size:
                return cached_items
            
        with open(m_path, "r", encoding="utf-8") as f:
            if hasattr(fcntl, 'flock'):
                fcntl.flock(f.fileno(), fcntl.LOCK_SH)
            content = json.load(f)
            
        if not isinstance(content, list):
            return []
            
        valid_items: List[QuarantineItem] = []
        for entry in content:
            try:
                if isinstance(entry, dict):
                    item = QuarantineItem.from_dict(entry)
                    if item:
                        valid_items.append(item)
            except Exception:
                continue
            
        _MANIFEST_CACHE[base_dir] = (valid_items, st.st_mtime, int(st.st_size))
        return valid_items
    except (OSError, IOError, PermissionError, json.JSONDecodeError, UnicodeDecodeError):
        return []

@retry_io
def save_manifest(items: List[QuarantineItem], base: PathLike = DEFAULT_QUARANTINE_DIR) -> Path:
    """Persistencia atómica del estado del manifiesto usando un archivo temporal y os.replace."""
    base_path: Path = quarantine_dir(base)
    if not is_safe_to_modify(base_path): raise UnsafePathError("Directorio inseguro.")
    target_path: Path = _manifest_path(base_path)
    
    try:
        serializable = [item.to_dict() for item in items if isinstance(item, QuarantineItem)]
        json_data = json.dumps(serializable, indent=2, ensure_ascii=False).encode('utf-8')
        if not json_data: raise ValueError("Manifiesto vacío o inválido.")
    except (TypeError, ValueError) as e:
        raise RuntimeError(f"Fallo en serialización del manifiesto: {e}")
    
    temp_fd, temp_name = tempfile.mkstemp(dir=base_path, text=False)
    try:
        with os.fdopen(temp_fd, 'wb') as f:
            if hasattr(fcntl, 'flock'):
                fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            f.write(json_data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_name, target_path)
    except (OSError, IOError, PermissionError) as e:
        if os.path.exists(temp_name): os.remove(temp_name)
        raise RuntimeError(f"Fallo persistencia: {e}")
        
    _sync_directory(base_path)
    
    if not target_path.exists(): raise RuntimeError("Manifiesto no persistido correctamente.")
    
    st = target_path.lstat()
    _MANIFEST_CACHE[base_path] = (items, st.st_mtime, int(st.st_size))
    return target_path

def _ensure_disk_space(dest_dir: Path, required_size: int) -> None:
    """Verifica disponibilidad de espacio en disco previo a operaciones de copia."""
    if not isinstance(required_size, int) or required_size < 0: raise ValueError("Tamaño inválido.")
    dest_dir = _is_path_canonical(dest_dir)
    if not dest_dir.exists(): raise FileNotFoundError(f"Inexistente: {dest_dir}")
    
    try:
        if os.name == 'posix':
            stat = os.statvfs(dest_dir)
            free_bytes = stat.f_frsize * stat.f_bavail
        else:
            free_bytes = ctypes.c_ulonglong(0)
            ctypes.windll.kernel32.GetDiskFreeSpaceExW(str(dest_dir), None, None, ctypes.byref(free_bytes))
            free_bytes = free_bytes.value
    except (OSError, AttributeError):
        usage = shutil.disk_usage(dest_dir)
        free_bytes = usage.free

    margin: int = max(int(required_size * 0.05), 5 * 1024 * 1024)
    if free_bytes < (required_size + margin): 
        raise OSError("Espacio insuficiente.")

def _validate_file_transfer_preconditions(source: Path, destination: Path) -> None:
    """Audita condiciones de seguridad antes de transferir archivos al sandbox."""
    if is_protected_path(destination): raise UnsafePathError("Destino en ruta protegida.")
    if not is_safe_to_modify(destination.parent): raise UnsafePathError("Directorio destino inseguro.")
    _check_device_consistency(source, destination.parent)
    _verify_source_fs_permissions(destination)
    if not source.exists() or not source.is_file(): raise OSError("Origen inaccesible.")
    if os.name == 'nt' and _win_has_system_attributes(source): raise PermissionError("Archivo restringido.")
    if destination.exists():
        if os.path.samefile(source, destination): raise UnsafePathError("Circular.")
        raise FileExistsError(f"Ya existe: {destination}")

@retry_io
def _create_temp_file(source: Path, destination: Path) -> Path:
    """Crea una copia temporal con permisos restrictivos (600) y auditoría de integridad."""
    parent = destination.parent
    ensure_safe_to_modify(parent)
    fd, temp_path_str = tempfile.mkstemp(dir=parent, prefix=".tmp_", text=False)
    temp_path = Path(temp_path_str)
    try:
        if temp_path.is_symlink():
            raise UnsafePathError("Ataque de enlace simbólico detectado.")
        if os.path.islink(temp_path) or (os.name == 'nt' and (_get_win_attributes(temp_path) & WIN_FILE_ATTRIBUTES["REPARSE_POINT"])):
             raise UnsafePathError("Creación temporal comprometida.")
        os.close(fd)
        if os.name == 'posix':
            os.chmod(temp_path, 0o600)
    except Exception:
        if os.path.exists(temp_path_str): os.remove(temp_path_str)
        raise
    return temp_path

def _verify_copied_data(source_stat: os.stat_result, dest_path: Path, source_hash: str) -> None:
    """Valida que los metadatos y el hash del destino coincidan exactamente con el origen."""
    if dest_path.lstat().st_size != source_stat.st_size: raise OSError("Tamaño mismatch.")
    final_hash: str = _get_sha256(dest_path)
    if not final_hash or final_hash != source_hash: raise OSError("Falla integridad: hash.")

@retry_io
def _perform_secure_copy(source: Path, temporary_isolation_path: Path, source_hash: str) -> None:
    """Copia bloque a bloque hacia una ubicación temporal garantizando consistencia I/O."""
    if not source.exists(): raise OSError("Origen inexistente durante copia.")
    st = source.lstat()
    if not (st.st_mode & 0o100000): raise OSError("No es archivo regular.")
    _check_for_reparse_points(source)
    if st.st_nlink > 1: raise UnsafePathError("Enlaces múltiples prohibidos.")
    _ensure_disk_space(temporary_isolation_path.parent, st.st_size)
    ensure_safe_to_modify(temporary_isolation_path.parent)
    
    if temporary_isolation_path.is_symlink() or (_get_win_attributes(temporary_isolation_path) & WIN_FILE_ATTRIBUTES["REPARSE_POINT"]):
        raise UnsafePathError("Inyección de enlace durante creación temporal.")
        
    with open(source, "rb") as f_src:
        with open(temporary_isolation_path, "wb") as f_dst:
            if os.name == 'posix':
                os.chmod(temporary_isolation_path, 0o600)
            while True:
                chunk = f_src.read(CHUNK_SIZE)
                if not chunk: break
                f_dst.write(chunk)
                # Verifica integridad del descriptor tras cada escritura en entornos de alta carga
                if f_dst.fileno() == -1: raise IOError("Handle de destino cerrado inesperadamente.")
            f_dst.flush()
            os.fsync(f_dst.fileno()) 
    post_st = temporary_isolation_path.lstat()
    if post_st.st_nlink != 1: raise UnsafePathError("Integridad temporal comprometida.")
    _verify_copied_data(st, temporary_isolation_path, source_hash)

def _handle_write_failure(e: Exception, temp_path: Path, dest_path: Path, source_path: Path) -> None:
    """Limpia archivos temporales ante fallos para prevenir desperdicio de espacio y corrupción."""
    if temp_path.exists():
        try: os.remove(temp_path)
        except OSError: pass
    if dest_path.exists() and not os.path.samefile(source_path, dest_path): _safe_unlink(dest_path)
    raise RuntimeError(f"Transferencia fallida: {e}")

def _write_temp_to_final(source_path: Path, dest_path: Path) -> Tuple[str, Inode, DeviceId, float]:
    """Transfiere archivo del staging al destino final atómicamente."""
    _check_path_syntax_integrity(dest_path)
    _validate_file_transfer_preconditions(source_path, dest_path)
    if not source_path.is_file(): raise UnsafePathError("Origen ya no es archivo.")
    
    source_hash: str = _get_sha256(source_path)
    temp_path: Path = _create_temp_file(source_path, dest_path)
    
    try:
        _perform_secure_copy(source_path, temp_path, source_hash)
        if not temp_path.is_file() or temp_path.stat().st_nlink != 1:
            raise UnsafePathError("Integridad del archivo de staging comprometida.")
            
        if dest_path.exists(): raise FileExistsError("Colisión destino detectada durante el commit.")
        if not is_safe_to_modify(dest_path.parent): raise UnsafePathError("Destino inseguro.")
        
        os.replace(temp_path, dest_path)
        _sync_directory(dest_path.parent)
        
        dest_stat = dest_path.lstat()
        if dest_stat.st_nlink > 1: raise UnsafePathError("Enlaces físicos inesperados.")
        return source_hash, dest_stat.st_ino, dest_stat.st_dev, dest_stat.st_mtime
    except (OSError, IOError, UnsafePathError, FileExistsError) as e:
        _handle_write_failure(e, temp_path, dest_path, source_path)
        raise

class IsolationManager:
    """Gestor estático de validaciones para el aislamiento de archivos."""
    @staticmethod
    def validate_atomicity(source: Path, original_stat: os.stat_result, dest: Path) -> None:
        """Verificación TOCTOU: valida metadatos origen antes de la operación final."""
        if source is None or not source.exists(): 
            raise FileNotFoundError("Origen borrado.")
        current_stat = source.lstat()
        if current_stat.st_ino != original_stat.st_ino or current_stat.st_dev != original_stat.st_dev: 
            raise RuntimeError("Archivo reemplazado (TOCTOU).")
        if current_stat.st_mtime != original_stat.st_mtime:
            raise RuntimeError("Archivo modificado (TOCTOU).")
        if current_stat.st_nlink > 1: 
            raise UnsafePathError("Aislamiento denegado: enlaces.")
        dest_res: Path = _is_path_canonical(dest)
        base_res: Path = _is_path_canonical(dest.parent)
        if not is_within_directory(dest_res, base_res): 
            raise UnsafePathError("Intento de escape.")
        ensure_safe_to_modify(dest.parent)

def _verify_post_isolation_integrity(dest_path: Path, expected_hash: str, expected_inode: Inode, expected_device: DeviceId) -> None:
    """Validación post-transferencia para confirmar integridad del archivo en el sandbox."""
    dest_stat = dest_path.lstat()
    if dest_stat.st_nlink > 1:
        raise UnsafePathError("Integridad destino comprometida: enlace físico detectado.")
    if dest_stat.st_ino != expected_inode or dest_stat.st_dev != expected_device:
        raise RuntimeError("Integridad destino inconsistente.")
    if _get_sha256(dest_path) != expected_hash:
        raise RuntimeError("Integridad: hash mismatch.")
    if _win_has_system_attributes(dest_path):
        raise UnsafePathError("Integridad: atributos de sistema no permitidos.")

@retry_io
def _check_file_metadata_consistency(source: Path, original_size: int, base: Path) -> os.stat_result:
    """Pre-validación de metadatos origen antes de proceder al aislamiento."""
    try:
        stat_orig = source.lstat()
    except OSError as e:
        raise RuntimeError(f"Fallo metadatos: {e}")
    if stat_orig.st_size != original_size or stat_orig.st_nlink > 1: 
        raise RuntimeError("Integridad comprometida (TOCTOU).")
    existing_items = load_manifest(base)
    if any(i.file_inode == stat_orig.st_ino and i.device_id == stat_orig.st_dev for i in existing_items): 
        raise RuntimeError("Colisión de inodo: el archivo ya está en cuarentena.")
    return stat_orig

def _validate_isolation_inputs(source: Path, destination: Path, original_size: int) -> None:
    """Auditoria preliminar de los parámetros de aislamiento."""
    _check_path_syntax_integrity(destination)
    _check_path_syntax_integrity(source)
    if not source.exists(): raise FileNotFoundError("Origen no existe.")
    if original_size <= 0: raise UnsafePathError("Archivo vacío.")
    if source.is_symlink(): raise UnsafePathError("Symlink no permitido.")
    if _win_has_system_attributes(source) or not source.is_file(): 
        raise UnsafePathError("Atributos inválidos.")
    resolved_source = _is_path_canonical(source)
    resolved_dest = _is_path_canonical(destination)
    if is_within_directory(resolved_source, resolved_dest.parent) or is_within_directory(source, destination.parent):
        raise UnsafePathError("Colisión rutas.")

def _atomic_isolate_file(source: Path, destination: Path, original_size: int) -> Tuple[str, Inode, DeviceId, float]:
    """
    Orquestador para el aislamiento atómico de archivos.
    
    Realiza una secuencia de pasos protegidos: validación de inputs, auditoría de 
    TOCTOU mediante comparación de estados inodos, copia de datos usando un archivo 
    de staging intermedio con permisos restringidos, y confirmación final de 
    integridad mediante hash antes de moverlo al destino final en el sandbox.
    """
    if not isinstance(source, Path) or not isinstance(destination, Path):
        raise UnsafePathError("Rutas inválidas.")
    _validate_isolation_inputs(source, destination, original_size)
    _check_for_reparse_points(destination.parent)
    
    if destination.is_symlink() or (_get_win_attributes(destination) & WIN_FILE_ATTRIBUTES["REPARSE_POINT"]):
        raise UnsafePathError("Destino inseguro: enlace o reparse point detectado.")
        
    ensure_safe_to_modify(destination.parent)
    try:
        stat_orig = _check_file_metadata_consistency(source, original_size, destination.parent.parent)
        IsolationManager.validate_atomicity(source, stat_orig, destination)
        if destination.exists(): raise FileExistsError("Destino presente.")
        destination.parent.mkdir(parents=True, exist_ok=True)
        h, i, d, mtime = _write_temp_to_final(source, destination)
        ensure_safe_to_modify(destination, allow_sensitive=True)
        _verify_post_isolation_integrity(destination, h, i, d)
        _sync_directory(destination.parent)
        return h, i, d, mtime
    except (OSError, UnsafePathError, RuntimeError) as e:
        raise RuntimeError(f"Falla atómica: {e}")

def _register_quarantine_item(destination: Path, source_path: Path, file_hash: str, file_inode: Inode, device_id: DeviceId, mtime: float, reason: str, original_size: int, base: PathLike) -> QuarantineItem:
    """Registra y persiste un nuevo ítem en el manifiesto JSON."""
    if destination is None or not destination.exists(): raise RuntimeError("Archivo inexistente.")
    
    try:
        items_list: List[QuarantineItem] = load_manifest(base)
        dest_stat = destination.lstat()
        if dest_stat.st_ino != file_inode or dest_stat.st_dev != device_id or dest_stat.st_nlink > 1: 
            raise RuntimeError("Inconsistencia en metadatos durante registro.")
        quarantine_item: QuarantineItem = QuarantineItem(
            item_id=uuid.uuid4().hex[:12], original_path=str(_is_path_canonical(source_path)), stored_name=destination.name,
            size_bytes=original_size, reason=reason if reason else "Sin motivo", quarantined_at=datetime.now().isoformat(timespec="seconds"),
            sha256=file_hash, file_inode=file_inode, device_id=device_id, mtime_snapshot=mtime
        )
        items_list.append(quarantine_item)
        save_manifest(items_list, base)
        return quarantine_item
    except Exception as e:
        if destination.exists():
            try: os.remove(destination)
            except OSError: pass
        raise RuntimeError(f"Fallo al actualizar manifiesto: {e}")

def _validate_input_path(source: PathLike) -> Path:
    """Auditoria de seguridad para la entrada de archivos al sandbox."""
    if source is None: raise ValueError("Origen nulo.")
    path_val = str(source).strip()
    if not path_val: raise ValueError("Origen vacío.")
    p_source: Path = _is_path_canonical(Path(path_val))
    if is_protected_path(p_source): raise UnsafePathError("Acceso prohibido.")
    if path_val.startswith(r"\\") or path_val.startswith("//"): raise UnsafePathError("Rutas UNC prohibidas.")
    if len(path_val) > 260: raise UnsafePathError("Ruta demasiado larga.")
    if len(p_source.parts) > 32: raise UnsafePathError("Profundidad excesiva.")
    if p_source == p_source.anchor: raise UnsafePathError("Aislamiento de raíz denegado.")
    if not p_source.exists(): raise FileNotFoundError("No encontrado.")
    _check_for_reparse_points(p_source)
    if not p_source.is_file(): raise ValueError("No es archivo regular.")
    try:
        if p_source.lstat().st_size <= 0: raise ValueError("Archivo vacío.")
    except OSError: raise ValueError("Error auditoría tamaño.")
    if not os.access(p_source, os.R_OK): raise PermissionError("Sin permisos de lectura.")
    if is_protected_path(p_source): raise UnsafePathError("Ruta resuelta a zona protegida.")
    return p_source

def quarantine_file(source: PathLike, reason: str = "Marcado como sospechoso", base: PathLike = DEFAULT_QUARANTINE_DIR) -> QuarantineItem:
    """Punto de entrada: aísla un archivo de forma segura y actualiza el manifiesto."""
    if not isinstance(source, (str, Path)):
        raise TypeError(f"Fuente inválida: {type(source)}")
    
    if not isinstance(reason, str) or not reason.strip():
        reason = "Sin motivo especificado"
    
    p_source: Path = _validate_input_path(source)
    dest_dir: Path = quarantine_dir(base)
    
    if not dest_dir.exists(): 
        raise RuntimeError("Directorio de cuarentena no disponible.")
    if not os.access(dest_dir, os.W_OK): 
        raise PermissionError("Directorio sin permisos de escritura.")
    
    try:
        initial_stat = p_source.lstat()
    except OSError as e:
        raise RuntimeError(f"Falla auditoría origen: {e}")
        
    _ensure_disk_space(dest_dir, initial_stat.st_size)
    
    if _is_filesystem_read_only(p_source.parent): 
        raise OSError("Directorio origen read-only.")
    if _win_has_system_attributes(p_source): 
        raise PermissionError("Archivo con atributos restringidos.")
    
    if _is_path_canonical(p_source).lstat().st_dev != dest_dir.lstat().st_dev: 
        raise UnsafePathError("Operación entre volúmenes distintos no soportada.")
        
    _validate_isolation_request(p_source, dest_dir)
    
    destination: Path = dest_dir / _generate_safe_stored_name(p_source, uuid.uuid4().hex[:12])
    
    if destination.exists():
        raise FileExistsError(f"Colisión de nombre en destino: {destination}")
        
    try:
        file_hash, file_inode, dev_id, mtime = _atomic_isolate_file(p_source, destination, initial_stat.st_size)
        try:
            return _register_quarantine_item(destination, p_source, file_hash, file_inode, dev_id, mtime, reason, initial_stat.st_size, base)
        except Exception:
            # Reversión atómica si falla el registro: eliminamos el archivo aislado
            if destination.exists():
                try: os.remove(destination)
                except OSError: pass
            raise
        finally:
            if p_source.exists() and not os.path.samefile(p_source, destination):
                try: p_source.unlink()
                except (OSError, PermissionError) as e: 
                    raise RuntimeError(f"Falla al remover original tras registro de aislamiento: {e}")
    except (RuntimeError, PermissionError, OSError) as e:
        raise RuntimeError(f"Falla crítica durante aislamiento: {e}")

def list_items(base: PathLike = DEFAULT_QUARANTINE_DIR) -> List[QuarantineItem]:
    """Retorna una lista de ítems en cuarentena, ordenados cronológicamente."""
    items = load_manifest(base)
    base_path = quarantine_dir(base)
    existing_items = [i for i in items if (base_path / i.stored_name).is_file()]
    if len(existing_items) != len(items):
        save_manifest(existing_items, base)
    return sorted(existing_items, key=lambda x: x.quarantined_at, reverse=True)

def restore_item(item_id: str, base: PathLike = DEFAULT_QUARANTINE_DIR) -> Path:
    """Restaura un archivo aislado a su ubicación original validando integridad."""
    if not isinstance(item_id, str) or not item_id.strip():
        raise ValueError("ID de ítem inválido o vacío.")
    base_path: Path = quarantine_dir(base)
    manifest: List[QuarantineItem] = load_manifest(base)
    quarantine_item: Optional[QuarantineItem] = next((i for i in manifest if i.item_id == item_id), None)
    if not quarantine_item: 
        raise ValueError(f"Ítem no encontrado en manifiesto: {item_id}")
    stored_file: Path = base_path / quarantine_item.stored_name
    if not stored_file.exists() or not quarantine_item.verify_integrity(stored_file):
        items: List[QuarantineItem] = load_manifest(base, force_reload=True)
        save_manifest([i for i in items if i.item_id != item_id], base)
        raise RuntimeError(f"Falla de integridad durante restauración: {item_id}")
    destination: Path = _is_path_canonical(Path(quarantine_item.original_path))
    _check_path_syntax_integrity(destination)
    if destination.exists(): raise FileExistsError(f"Ya existe archivo en destino: {destination}")
    if is_protected_path(destination): raise UnsafePathError("Destino en ruta protegida.")
    parent: Path = destination.parent
    if not parent.exists():
        try: parent.mkdir(parents=True, exist_ok=True)
        except OSError as e: raise RuntimeError(f"Error al crear carpeta destino: {e}")
    elif not parent.is_dir():
        raise RuntimeError(f"Destino no es carpeta: {parent}")
    ensure_safe_to_modify(parent)
    _ensure_disk_space(parent, quarantine_item.size_bytes)
    ensure_safe_to_modify(destination)
    try:
        os.replace(str(stored_file), str(destination))
    except (OSError, PermissionError) as e:
        raise RuntimeError(f"Falla al mover archivo de restauración: {e}")
    for p in [parent, base_path]:
        if p and p.exists(): _sync_directory(p)
    items = load_manifest(base, force_reload=True)
    save_manifest([i for i in items if i.item_id != item_id], base)
    return destination

def purge_item(item_id: str, base: PathLike = DEFAULT_QUARANTINE_DIR) -> bool:
    """Elimina permanentemente un ítem específico y actualiza el manifiesto."""
    if not isinstance(item_id, str) or not item_id.strip():
        raise ValueError("ID de ítem inválido o vacío.")
    base_path: Path = quarantine_dir(base)
    items: List[QuarantineItem] = load_manifest(base)
    quarantine_item: Optional[QuarantineItem] = next((i for i in items if i.item_id == item_id), None)
    if quarantine_item is None: return False
    
    stored_file: Path = base_path / quarantine_item.stored_name
    if not stored_file.exists():
        save_manifest([i for i in items if i.item_id != item_id], base)
        return True
    if not quarantine_item.verify_integrity(stored_file):
        raise UnsafePathError(f"Falla de integridad en purga: {item_id}.")
    
    if _safe_unlink(stored_file, expected_hash=quarantine_item.sha256, expected_inode=quarantine_item.file_inode, expected_device=quarantine_item.device_id):
        save_manifest([i for i in load_manifest(base, force_reload=True) if i.item_id != item_id], base)
        return True
    return False

def _is_item_purgable(file_path: Path, item: QuarantineItem) -> bool:
    """Verifica si un ítem cumple los requisitos de integridad para ser purgado."""
    if not file_path.exists(): return True
    if not file_path.is_file(): return False
    try:
        st = file_path.lstat()
        # Verificación estricta de identidad física (inodo y dispositivo)
        if st.st_ino != item.file_inode or st.st_dev != item.device_id or st.st_nlink > 1:
            return False
        _validate_file_for_unlink(file_path, item.sha256, item.file_inode, item.device_id)
        return _safe_unlink(file_path, expected_hash=item.sha256, expected_inode=item.file_inode, expected_device=item.device_id)
    except (OSError, PermissionError, UnsafePathError): return False

def purge_all(base: PathLike = DEFAULT_QUARANTINE_DIR) -> int:
    """Limpia el sandbox eliminando archivos aislados de forma segura."""
    try:
        root_path: Path = quarantine_dir(base)
        if not is_safe_to_modify(root_path): return 0
        
        items = load_manifest(base)
        if not items: return 0
        
        # Mapeo rápido para lookup O(1)
        valid_items_map = {item.stored_name: item for item in items}
        purgado_ids: Set[str] = set()
        
        with os.scandir(root_path) as iterator:
            for entry in iterator:
                # Omitir manifiesto y entradas no presentes en el manifiesto actual
                if entry.name == MANIFEST_NAME or entry.name not in valid_items_map:
                    continue
                    
                item = valid_items_map[entry.name]
                try:
                    if _is_item_purgable(Path(entry.path), item):
                        purgado_ids.add(item.item_id)
                except Exception:
                    continue
        
        if purgado_ids:
            new_manifest = [i for i in items if i.item_id not in purgado_ids]
            save_manifest(new_manifest, base)
            _sync_directory(root_path)
        return len(purgado_ids)
    except (OSError, PermissionError, UnsafePathError, RuntimeError):
        return 0

def total_quarantined_bytes(base: PathLike = DEFAULT_QUARANTINE_DIR) -> int:
    """Retorna el peso total en bytes de los archivos contenidos en el sandbox."""
    return sum(item.size_bytes for item in load_manifest(base))

def summarize(base: PathLike = DEFAULT_QUARANTINE_DIR) -> List[str]:
    """Genera una descripción legible de los contenidos del sandbox."""
    items: List[QuarantineItem] = load_manifest(base)
    if not items: return ["La cuarentena está vacía."]
    total_mb: float = sum(i.size_mb for i in items)
    lines: List[str] = [f"{len(items)} archivo(s) en cuarentena — {total_mb:.2f} MB", ""]
    for item in items:
        lines.append(f"  [{item.item_id}] {Path(item.original_path).name} — {item.size_mb} MB")
        lines.append(f"      Motivo: {item.reason}")
        lines.append(f"      Origen: {item.original_path}")
        lines.append(f"      Aislado: {item.quarantined_at}")
    lines.extend(["", "Los archivos se pueden restaurar a su ubicación original."])
    return lines
