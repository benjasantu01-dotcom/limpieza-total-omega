"""
organizer.py

Este módulo implementa la lógica de detección, validación y gestión de archivos 
temporales (junk files) detectados en el sistema.

Responsabilidades:
1. Escaneo recursivo: Recorre directorios limitando la profundidad y detectando 
   puntos de reanálisis para evitar bucles.
2. Identificación: Clasifica archivos por extensión y antigüedad.
3. Operaciones Seguras: Mueve archivos a un entorno de revisión (`_Para_Revisar`) 
   utilizando `safety.py` para garantizar que no se manipulen rutas protegidas.
4. Integridad: Implementa validaciones tipo TOCTOU (Time-of-check to time-of-use)
   mediante comparación de inodos/dispositivos.
"""

from __future__ import annotations
import os
import string
import logging
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Final, Callable, Union, TypeAlias, NamedTuple, Dict, Sequence, Literal, Set, Iterable

from safety import is_safe_to_modify, ensure_safe_to_modify, is_protected_path

# Configuración de log para seguimiento de errores no críticos
logging.basicConfig(level=logging.INFO)
logger: logging.Logger = logging.getLogger(__name__)

# Tipos alias para claridad en firmas de funciones
SortKey: TypeAlias = Union[int, datetime]
SortField: TypeAlias = Literal["size", "date"]
PathLike: TypeAlias = Union[str, Path]

# Constantes de control de E/S
BYTES_IN_MB: Final[int] = 1024 * 1024
WIN32_READ_ONLY_FLAG: Final[int] = 0x01
WIN32_REPARSE_POINT_FLAG: Final[int] = 0x400

@dataclass(frozen=True)
class Win32Attributes:
    """Mapeo de constantes de atributos de archivo Win32 obtenidas de kernel32.h."""
    JUNCTION: Final[int] = 0x400      
    SYSTEM: Final[int] = 0x04         
    HIDDEN: Final[int] = 0x02         
    READONLY: Final[int] = 0x01       
    MASK_PROTECTED: Final[int] = 0x04 | 0x02  
    REPARSE_POINT: Final[int] = 0x400  

@dataclass(frozen=True)
class SecurityLimits:
    """Umbrales de seguridad y límites operativos para prevenir desbordamientos o accesos indebidos."""
    MAX_PATH_LENGTH: Final[int] = 260               
    MAX_FILE_SIZE_BYTES: Final[int] = 100_000_000_000 
    MIN_FREE_SPACE_BYTES: Final[int] = 52_428_800    
    MAX_SCAN_DEPTH: Final[int] = 50                  
    ATTRS: Final[Win32Attributes] = Win32Attributes()

LIMITS: Final[SecurityLimits] = SecurityLimits()

SYSTEM_CRITICAL_NAMES: Final[frozenset[str]] = frozenset({"pagefile.sys", "hiberfil.sys", "swapfile.sys"})

JUNK_EXTENSIONS: Final[frozenset[str]] = frozenset({
    ".tmp", ".temp", ".log", ".bak", ".old", ".dmp", ".chk", ".cache",
})

@dataclass(frozen=True)
class ScanSettings:
    """Configuración inmutable para el proceso de escaneo de archivos."""
    max_depth: int = LIMITS.MAX_SCAN_DEPTH
    max_size: int = LIMITS.MAX_FILE_SIZE_BYTES
    extensions: frozenset[str] = JUNK_EXTENSIONS

class SortConfig(NamedTuple):
    """Define la estrategia de ordenamiento mediante campo y función de extracción."""
    field: str
    key_func: Callable[[JunkFile], SortKey]

SORT_REGISTRY: Final[Dict[str, SortConfig]] = {
    "size": SortConfig("size", lambda f: f.size_bytes),
    "date": SortConfig("date", lambda f: f.modified)
}

DEFAULT_SCAN_DIRS: Final[List[Path]] = [
    Path(os.environ.get("TEMP", "C:\\Temp")),
    Path(os.environ.get("LOCALAPPDATA", "C:\\")) / "Temp",
    Path.home() / "Downloads",
]

SYSTEM_FOLDER_BLOCKLIST: Final[frozenset[str]] = frozenset({
    "windows", "program files", "program files (x86)", "$recycle.bin", "system volume information"
})

def list_available_drives() -> List[str]:
    """Retorna una lista de unidades montadas válidas en el sistema operativo actual."""
    if os.name != "nt":
        return []
    try:
        return [f"{letter}:\\" for letter in string.ascii_uppercase if os.path.exists(f"{letter}:\\")]
    except OSError:
        return []

@dataclass
class JunkFile:
    """Representa un candidato a limpieza. Almacena metadatos del sistema para asegurar la integridad post-escaneo."""
    path: Path
    size_bytes: int
    modified: datetime
    _inode_id: Optional[int] = None
    _device_id: Optional[int] = None

    def __post_init__(self) -> None:
        if not isinstance(self.path, Path):
            self.path = Path(self.path)

    @property
    def size_mb(self) -> float:
        """Tamaño convertido a Megabytes para visualización de usuario."""
        return round(self.size_bytes / BYTES_IN_MB, 2)

    @property
    def is_junk_extension(self) -> bool:
        """Verifica si la extensión actual coincide con la política de limpieza."""
        return self.path.suffix.lower() in JUNK_EXTENSIONS

def is_valid_junk_extension(filename: str) -> bool:
    """Valida si la extensión del nombre de archivo se encuentra en la lista de candidatos."""
    return Path(filename).suffix.lower() in JUNK_EXTENSIONS

def _get_win_attributes(entry: Union[os.DirEntry, Path]) -> int:
    """
    Obtiene atributos de archivo vía API de Windows (kernel32).
    Utilizado para detectar puntos de reanálisis y atributos de sistema sin abrir el archivo.
    """
    try:
        if isinstance(entry, os.DirEntry):
            return entry.stat(follow_symlinks=False).st_file_attributes
        return entry.lstat().st_file_attributes
    except (OSError, AttributeError, ValueError, PermissionError):
        return 0

def _is_junction(entry: Union[os.DirEntry, Path]) -> bool:
    """Verifica si la ruta es un punto de reanálisis (Junction o Symlink) para evitar recursión circular."""
    try:
        if isinstance(entry, Path) and entry.is_symlink(): return True
        return bool(_get_win_attributes(entry) & WIN32_REPARSE_POINT_FLAG)
    except (OSError, AttributeError):
        return True

def _is_unc_path(path: Path) -> bool:
    """Identifica rutas de red UNC. Estas se excluyen de la limpieza automática por riesgos de latencia e integridad."""
    return str(path).startswith(("\\\\", "//"))

def _is_same_volume(path1: Path, path2: Path) -> bool:
    """Verifica si dos rutas residen en el mismo dispositivo para asegurar que os.replace funcione."""
    try:
        return path1.stat().st_dev == path2.stat().st_dev
    except OSError:
        return False

def _generate_unique_target(target: Path) -> Path:
    """Genera una ruta única mediante un contador incremental, evitando colisiones en cuarentena."""
    base_target: Path = target
    counter: int = 1
    while target.exists() and counter <= 999:
        target = base_target.with_name(f"{base_target.stem}_{counter}{base_target.suffix}")
        counter += 1
    return target

def _is_allowed_directory(name: str) -> bool:
    """Verifica que el nombre del directorio no pertenezca a la lista de bloqueo de sistema."""
    return name.lower() not in SYSTEM_FOLDER_BLOCKLIST

def _try_open_win_file(path: Path) -> bool:
    """
    Intenta abrir un handle exclusivo (Windows) para verificar si el archivo está bloqueado.
    Utiliza GENERIC_READ (0x80000000) con modo de compartición 0 (exclusivo).
    """
    path_str: str = str(path)
    if len(path_str) >= LIMITS.MAX_PATH_LENGTH: return False
    try:
        handle = ctypes.windll.kernel32.CreateFileW(
            path_str, 0x80000000, 0, None, 3, 0x00000080, None
        )
        if handle == wintypes.HANDLE(-1).value: return False
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    except (AttributeError, TypeError, OSError, ValueError, ctypes.WinError):
        return False

def _is_file_locked(path: Path) -> bool:
    """Determina si el archivo está en uso exclusivo mediante checkeo de sistema operativo."""
    try:
        if not path.exists(): return True
        if os.name == 'nt': return not _try_open_win_file(path)
        with open(path, "rb"): return False
    except (OSError, PermissionError, FileNotFoundError):
        return True

def _is_recursive_violation(src: Path, dest: Path) -> bool:
    """Verifica si la operación de destino implica una referencia circular en el sistema de archivos."""
    try:
        src_res = src.resolve(strict=False)
        dest_res = dest.resolve(strict=False)
        return src_res == dest_res or dest_res in src_res.parents
    except (OSError, ValueError, RuntimeError):
        return True

def _has_forbidden_chars(path: Path) -> bool:
    """Detecta caracteres inválidos para el sistema de archivos."""
    path_str: str = str(path).lower()
    return any(c in path_str for c in ["<", ">", "|", "\0"])

def _is_system_hidden(entry: Union[os.DirEntry, Path]) -> bool:
    """Determina si un objeto posee atributos de sistema o está oculto."""
    return bool(_get_win_attributes(entry) & LIMITS.ATTRS.MASK_PROTECTED)

def _validate_file_identity(junk_file: JunkFile, source_path: Path) -> bool:
    """Verifica los identificadores de bajo nivel (ino, dev) para mitigar ataques TOCTOU."""
    try:
        stat = source_path.lstat()
        return (junk_file._inode_id == stat.st_ino) and (junk_file._device_id == stat.st_dev)
    except (OSError, AttributeError):
        return False

def _can_write_to_destination(dest_real: Path, size: int) -> bool:
    """Confirma disponibilidad de espacio en disco considerando una reserva de seguridad."""
    try:
        target_dir: Path = dest_real if dest_real.is_dir() else dest_real.parent
        if not target_dir.exists() or not os.access(target_dir, os.W_OK): return False
        if os.name == 'nt':
            free = ctypes.c_ulonglong(0)
            if ctypes.windll.kernel32.GetDiskFreeSpaceExW(str(target_dir), None, None, ctypes.byref(free)):
                return free.value >= (size + LIMITS.MIN_FREE_SPACE_BYTES)
            return False
        stat = os.statvfs(target_dir)
        return (stat.f_bavail * stat.f_frsize) >= (size + LIMITS.MIN_FREE_SPACE_BYTES)
    except (OSError, AttributeError, TypeError, OverflowError): return False

def _is_safe_for_disk_op(junk_file: JunkFile, dest: Path) -> bool:
    """
    Validación de seguridad integral pre-operación de movimiento.
    Verifica: integridad de inodos, estado de bloqueo, rutas protegidas y sandbox.
    """
    if not junk_file.path.exists() or junk_file.path.is_symlink(): return False
    try:
        src, dst = junk_file.path.resolve(strict=False), dest.resolve(strict=False)
        if not (src.is_file() and dst.is_dir()): return False
    except (OSError, RuntimeError): return False

    is_path_too_long = len(str(src)) >= LIMITS.MAX_PATH_LENGTH
    is_protected = is_protected_path(src) or is_protected_path(dst) or not is_safe_to_modify(src)
    is_dangerous = _is_junction(dst) or _is_recursive_violation(src, dst) or src.name.lower() in SYSTEM_CRITICAL_NAMES

    if is_path_too_long or is_protected or is_dangerous or not _is_same_volume(src, dst):
        return False

    try:
        access_ok = os.access(dst, os.W_OK) and _validate_file_identity(junk_file, src)
        space_ok = _can_write_to_destination(dst, junk_file.size_bytes)
        locked = _is_file_locked(src)
        
        return access_ok and not locked and space_ok
    except (OSError, AttributeError, ValueError, PermissionError):
        return False

def _should_scan_directory(entry: os.DirEntry) -> bool:
    """Filtra directorios optimizando el recorrido según políticas de seguridad."""
    try:
        if len(entry.path) >= LIMITS.MAX_PATH_LENGTH: return False
        return _is_allowed_directory(entry.name) and not _is_junction(entry) and not _is_system_hidden(entry)
    except (OSError, PermissionError): return False

def _should_process_entry(entry: os.DirEntry) -> bool:
    """Valida la inclusión de una entrada en el proceso de escaneo según límites de ruta."""
    try:
        if entry.is_dir(follow_symlinks=False):
            return _should_scan_directory(entry)
        return len(entry.path) < LIMITS.MAX_PATH_LENGTH
    except (OSError, PermissionError):
        return False

def _try_add_junk_file(entry: os.DirEntry, junk_candidates: List[JunkFile]) -> None:
    """Intenta validar y registrar un archivo como candidato a limpieza."""
    if Path(entry.name).suffix.lower() in JUNK_EXTENSIONS:
        try:
            stats = entry.stat(follow_symlinks=False)
            if stats.st_size < LIMITS.MAX_FILE_SIZE_BYTES:
                junk_candidates.append(JunkFile(
                    Path(entry.path), 
                    stats.st_size, 
                    datetime.fromtimestamp(stats.st_mtime), 
                    stats.st_ino, 
                    stats.st_dev
                ))
        except (PermissionError, OSError, FileNotFoundError):
            pass

def _process_directory_entry(entry: os.DirEntry, junk_candidates: List[JunkFile], depth: int, visited: Set[tuple[int, int]]) -> None:
    """Procesa una entrada individual dentro de un directorio, decidiendo si recursar o registrar."""
    if not _should_process_entry(entry):
        return
    try:
        if entry.is_dir(follow_symlinks=False):
            _process_directory(entry.path, junk_candidates, depth + 1, visited)
        else:
            _try_add_junk_file(entry, junk_candidates)
    except (PermissionError, OSError):
        pass

def _process_directory(current_path: str, junk_candidates: List[JunkFile], depth: int, visited: Set[tuple[int, int]]) -> None:
    """Escaneo recursivo con detección de ciclos basada en inodos/dispositivo."""
    if depth > LIMITS.MAX_SCAN_DEPTH: 
        return
        
    try:
        st = os.stat(current_path)
        if (st.st_ino, st.st_dev) in visited: 
            return
        visited.add((st.st_ino, st.st_dev))
    except (OSError, PermissionError): 
        return

    try:
        with os.scandir(current_path) as iterator:
            for entry in iterator:
                _process_directory_entry(entry, junk_candidates, depth, visited)
    except (PermissionError, OSError): 
        return

def scan_for_junk(directories: Optional[Iterable[PathLike]] = None) -> List[JunkFile]:
    """Inicia el proceso de escaneo sobre los directorios configurados."""
    junk_candidates: List[JunkFile] = []
    visited: Set[tuple[int, int]] = set()
    scan_list = directories if directories is not None else DEFAULT_SCAN_DIRS
    for d in scan_list:
        if not d: continue
        try:
            p = Path(d).expanduser().resolve(strict=False)
            if p.exists() and p.is_dir() and not _is_unc_path(p) and not is_protected_path(p):
                _process_directory(str(p), junk_candidates, 0, visited)
        except (OSError, RuntimeError): continue
    return junk_candidates

def sort_junk(files: Sequence[JunkFile], by: SortField = "size", ascending: bool = True) -> List[JunkFile]:
    """Ordena los archivos encontrados según la estrategia seleccionada."""
    config = SORT_REGISTRY.get(by.lower(), SORT_REGISTRY["size"])
    return sorted(files, key=config.key_func, reverse=not bool(ascending))

def stage_for_review(files: Sequence[JunkFile], review_dir: str = "~/LimpiezaTotalOmega/_Para_Revisar") -> Optional[Path]:
    """Gestiona el movimiento de archivos validados al directorio de cuarentena (sandbox)."""
    if not files: return None
    try:
        dest_base = Path(review_dir).expanduser().resolve(strict=False)
        if not dest_base.exists():
            dest_base.mkdir(parents=True, exist_ok=True)
        
        # Validaciones de seguridad de destino: evitar UNC, rutas protegidas y reparse points
        if not dest_base.is_dir() or _is_unc_path(dest_base) or not is_safe_to_modify(dest_base) or is_protected_path(dest_base) or _is_junction(dest_base):
            return None
        
        # Verificar que el sandbox esté en un disco local fijo (evita unidades de red/extraíbles)
        if os.name == 'nt' and len(str(dest_base)) > 2 and str(dest_base)[1] == ':':
            drive = str(dest_base)[:3]
            try:
                if ctypes.windll.kernel32.GetDriveTypeW(drive) != 3: return None
            except: pass
            
        for junk_file in files:
            if not isinstance(junk_file, JunkFile) or not hasattr(junk_file, 'path') or junk_file.path is None: continue
            try:
                if not junk_file.path.exists() or junk_file.path.parent.resolve(strict=False) == dest_base: continue
                if not _is_safe_for_disk_op(junk_file, dest_base): continue
                
                target = _can_move_file(junk_file, dest_base)
                # Validación estricta: asegurar que target esté bajo el sandbox tras resolución
                if target and str(target.resolve(strict=False)).startswith(str(dest_base)): 
                    ensure_safe_to_modify(junk_file.path)
                    # Doble comprobación atómica TOCTOU antes de mover
                    if _validate_file_identity(junk_file, junk_file.path) and not _is_file_locked(junk_file.path):
                        os.replace(str(junk_file.path), str(target))
            except (OSError, PermissionError, AttributeError) as e:
                logger.error(f"Error procesando {getattr(junk_file, 'path', 'desconocido')}: {e}")
                continue
        return dest_base
    except (OSError, RuntimeError, TypeError, ValueError) as e:
        logger.error(f"Error fatal en stage_for_review: {e}")
        return None

def _can_move_file(junk_file: JunkFile, dest_base: Path) -> Optional[Path]:
    """Calcula la ruta de destino validando que permanezca dentro de los límites del sandbox."""
    if not isinstance(junk_file, JunkFile) or not hasattr(junk_file, 'path') or not junk_file.path.exists() or not junk_file.path.is_file(): return None
    try:
        timestamp = int(junk_file.modified.timestamp())
        safe_name = f"{junk_file.path.stem[:128]}_{timestamp}{junk_file.path.suffix}"
        target = (dest_base / safe_name).resolve(strict=False)
        
        if not str(target).startswith(str(dest_base)) or is_protected_path(target) or not is_safe_to_modify(target):
            return None
        
        if not target.parent.exists() or len(str(target)) >= LIMITS.MAX_PATH_LENGTH or _has_forbidden_chars(target):
            return None
        return _generate_unique_target(target)
    except (OSError, AttributeError, ValueError, OverflowError): return None

def delete_reviewed(review_dir: str = "~/LimpiezaTotalOmega/_Para_Revisar") -> int:
    """Borrado definitivo de archivos confirmados tras validación de seguridad de ruta."""
    try:
        dest = Path(review_dir).expanduser().resolve(strict=False)
        if not dest.exists() or not dest.is_dir() or _is_junction(dest) or not is_safe_to_modify(dest) or is_protected_path(dest): 
            return 0
        
        count: int = 0
        for item in dest.iterdir():
            try:
                if not isinstance(item, Path) or not item.exists(): continue
                resolved_item = item.resolve(strict=False)
                # Validar que item reside estrictamente dentro de dest (path traversal guard)
                if not item.is_file() or _is_junction(item) or not str(resolved_item).startswith(str(dest)): 
                    continue
                if not is_valid_junk_extension(item.name) or is_protected_path(resolved_item) or not is_safe_to_modify(resolved_item): 
                    continue
                ensure_safe_to_modify(resolved_item)
                item.unlink()
                count += 1
            except (OSError, PermissionError, FileNotFoundError, AttributeError) as e:
                logger.warning(f"Error al eliminar {item}: {e}")
                continue
        return count
    except (OSError, RuntimeError): return 0
