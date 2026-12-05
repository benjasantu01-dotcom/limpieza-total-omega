"""
diskreport.py — análisis de uso de disco.

SOLO LECTURA: mide y reporta, nunca borra ni mueve. Sirve para responder
"¿en qué se me fue el espacio?" antes de decidir qué limpiar.

Incluye:
  - Espacio libre/usado por unidad.
  - Los archivos más grandes.
  - Uso agrupado por extensión (qué tipo de archivo ocupa más).
  - Las subcarpetas más pesadas.

Todas las funciones que recorren disco saltean carpetas de sistema usando
`safety.is_protected_path`, así un análisis de "tecla unidad C:" no se
mete en Windows ni en Program Files.
"""

from __future__ import annotations
import os
import shutil
import heapq
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Generator, Iterable, Dict, List, Tuple, Optional, Union, NamedTuple, TypeAlias, Any, Final

from safety import is_protected_path, is_safe_to_modify

__all__ = [
    "FileEntry",
    "ExtensionUsage",
    "FolderUsage",
    "DriveUsage",
    "format_size",
    "drive_usage",
    "all_drives_usage",
    "walk_files",
    "largest_files",
    "usage_by_extension",
    "largest_folders",
    "total_size",
    "summarize",
]

MB_SIZE: Final[int] = 1024 * 1024
REPARSE_POINT_ATTRIBUTE: Final[int] = 0x400
SUSPICIOUS_CHARS: Final[tuple[str, ...]] = ('\u202E', '\u202D', '\u200E', '\u200F', '\0')
RESERVED_NAMES: Final[tuple[str, ...]] = (
    'CON', 'PRN', 'AUX', 'NUL', 'COM1', 'COM2', 'COM3', 'COM4', 'COM5', 
    'COM6', 'COM7', 'COM8', 'COM9', 'LPT1', 'LPT2', 'LPT3', 'LPT4', 'LPT5', 
    'LPT6', 'LPT7', 'LPT8', 'LPT9'
)

# Identificador único de archivo/directorio: (dispositivo, número de inodo)
Inode: TypeAlias = tuple[int, int]
# Tupla para el heap de archivos: (tamaño en bytes, ruta absoluta)
FileRecord: TypeAlias = tuple[int, Path]

_EXT_CACHE: Dict[str, str] = {}

def _bytes_to_mb(size_bytes: int | float | None) -> float:
    """Convierte bytes a Megabytes con redondeo de 2 decimales para reportes de UI."""
    if not isinstance(size_bytes, (int, float)) or size_bytes < 0:
        return 0.0
    try:
        return round(float(size_bytes) / MB_SIZE, 2)
    except (ValueError, TypeError, ZeroDivisionError):
        return 0.0


def _safe_stat(path: Union[str, Path]) -> Optional[os.stat_result]:
    """Obtiene metadatos (lstat) validando seguridad de acceso."""
    if path is None:
        return None
    p = Path(path)
    if not is_safe_to_modify(p) or is_protected_path(p):
        return None
    try:
        return p.lstat()
    except (OSError, PermissionError, FileNotFoundError, TypeError):
        return None


def _is_reparse_point(entry: os.DirEntry) -> bool:
    """
    Identifica puntos de unión (junctions) o puntos de reanálisis en Windows.
    Retorna True para evitar el seguimiento de recursión en directorios que
    apuntan a otras ubicaciones, previniendo bucles infinitos y escaneos duplicados.
    """
    if os.name != 'nt':
        return False
    try:
        return bool(entry.stat(follow_symlinks=False).st_file_attributes & REPARSE_POINT_ATTRIBUTE)
    except (OSError, PermissionError, AttributeError):
        return False


def _get_extension(name: str) -> str:
    """Obtiene y normaliza la extensión de un archivo utilizando caché interna."""
    if name in _EXT_CACHE:
        return _EXT_CACHE[name]
    
    if not name or name.startswith('.'):
        res = "(sin extensión)"
    else:
        idx = name.rfind('.')
        res = name[idx:].lower() if idx > 0 else "(sin extensión)"
    
    _EXT_CACHE[name] = res
    return res


class ExtStats:
    """Acumulador de métricas: peso total en bytes y cantidad total de archivos por extensión."""
    __slots__ = ('total_bytes', 'count')
    
    def __init__(self) -> None:
        self.total_bytes: int = 0
        self.count: int = 0

    def add(self, size: int) -> None:
        """Suma el tamaño del archivo y actualiza el contador de ocurrencias."""
        if isinstance(size, int) and size >= 0:
            self.total_bytes += size
            self.count += 1


class GlobalStats:
    """Orquestador central que mantiene el estado global durante el recorrido del sistema de archivos."""
    def __init__(self) -> None:
        self.total_bytes: int = 0
        self.total_files: int = 0
        self.ext_stats: Dict[str, ExtStats] = defaultdict(ExtStats)

    def register_file(self, size: int, ext: str) -> None:
        """Registra el peso y tipo de un archivo en las métricas consolidadas."""
        if isinstance(size, int) and size >= 0:
            self.total_bytes += size
            self.total_files += 1
            self.ext_stats[ext].add(size)


class FolderMetrics:
    """Métricas acumuladas para el cálculo de peso total en directorios específicos."""
    __slots__ = ('size', 'file_count')
    
    def __init__(self) -> None:
        self.size: int = 0
        self.file_count: int = 0

    def add(self, size: int) -> None:
        """Acumula peso en bytes y contador de archivos de un directorio."""
        if isinstance(size, int) and size >= 0:
            self.size += size
            self.file_count += 1

    @property
    def size_mb(self) -> float:
        return _bytes_to_mb(self.size)


class SummaryData(NamedTuple):
    """Contenedor inmutable que agrupa resultados completos del escaneo."""
    total_bytes: int
    total_files: int
    ext_stats: Dict[str, ExtStats]
    top_files: List[FileRecord]


def _validate_limit(limit: Any) -> int:
    """Asegura que el límite de resultados sea un entero positivo."""
    try:
        if limit is None: return 0
        return max(0, int(limit))
    except (ValueError, TypeError):
        return 0


def _is_unc_path(p: Path) -> bool:
    """Valida si la ruta corresponde a un recurso de red (UNC)."""
    return str(p).startswith(os.sep * 2)


def _validate_root(directory: Union[str, os.PathLike, None]) -> Optional[Path]:
    """Valida la viabilidad y seguridad de una ruta raíz de escaneo."""
    if not directory:
        return None
    try:
        target = Path(directory).resolve()
        if not target.exists() or not target.is_dir():
            return None
        if _is_unc_path(target):
            return None
        if not is_safe_to_modify(target) or is_protected_path(target):
            return None
        return target
    except (OSError, RuntimeError, PermissionError, TypeError, ValueError):
        return None


def _is_invalid_path_name(name: str | None) -> bool:
    """Verifica si un nombre de archivo es inválido, reservado o contiene caracteres peligrosos."""
    if not isinstance(name, str) or not name or len(name) > 255:
        return True
    base_name = name.split('.')[0].upper()
    if base_name in RESERVED_NAMES:
        return True
    if any(ord(c) < 32 or c in '<>:"|?*' for c in name):
        return True
    return any(c in name for c in SUSPICIOUS_CHARS)
            
def _get_local_windows_drives() -> List[str]:
    """Retorna una lista de unidades físicas activas (solo Windows)."""
    import string
    drives: List[str] = []
    for letter in string.ascii_uppercase:
        drive: str = f"{letter}:\\"
        if os.path.exists(drive):
            drives.append(drive)
    return drives


@dataclass(frozen=True)
class FileEntry:
    """Representación inmutable de un archivo escaneado."""
    path: Path
    size_bytes: int

    @property
    def size_mb(self) -> float:
        return _bytes_to_mb(self.size_bytes)


@dataclass(frozen=True)
class ExtensionUsage:
    """Datos de uso de disco agregados por extensión de archivo."""
    extension: str
    size_bytes: int
    count: int

    @property
    def size_mb(self) -> float:
        return _bytes_to_mb(self.size_bytes)


@dataclass(frozen=True)
class FolderUsage:
    """Datos de uso de disco agregados por subcarpeta raíz."""
    path: Path
    size_bytes: int
    file_count: int

    @property
    def size_mb(self) -> float:
        return _bytes_to_mb(self.size_bytes)


@dataclass(frozen=True)
class DriveUsage:
    """Métricas de estado de una unidad de almacenamiento."""
    mount: str
    total: int
    used: int
    free: int

    @property
    def used_percent(self) -> float:
        return round(self.used / self.total * 100, 1) if self.total > 0 else 0.0

    @property
    def is_almost_full(self) -> bool:
        return self.total > 0 and (self.free / self.total) < 0.10


def format_size(num: Union[int, float, None]) -> str:
    """Transforma bytes en una cadena legible para el usuario (KB, MB, GB, TB)."""
    if not isinstance(num, (int, float)) or num < 0:
        return "0 B"
    try:
        value = float(num)
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if value < 1024 or unit == "TB":
                decimals = 0 if unit == "B" else 1
                return f"{value:.{decimals}f} {unit}"
            value /= 1024
        return f"{value:.1f} TB"
    except (ValueError, TypeError, OverflowError):
        return "0 B"


def drive_usage(mount: Union[str, os.PathLike, None]) -> Optional[DriveUsage]:
    """Obtiene las estadísticas de uso para una unidad específica."""
    try:
        if not mount: return None
        p = Path(mount).resolve(strict=True)
        if _is_unc_path(p) or not is_safe_to_modify(p) or is_protected_path(p):
            return None
        usage = shutil.disk_usage(p)
        return DriveUsage(str(p), usage.total, usage.used, usage.free)
    except (OSError, ValueError, TypeError, PermissionError, RuntimeError):
        return None


def all_drives_usage(mounts: Optional[Iterable[str]] = None) -> List[DriveUsage]:
    """Retorna una lista consolidada de DriveUsage para todas las unidades detectadas."""
    targets = mounts if mounts is not None else (_get_local_windows_drives() if os.name == "nt" else ["/"])
    return [d for m in targets if (d := drive_usage(m)) is not None]


def walk_files(directory: Union[str, os.PathLike, None], skip_protected: bool = True) -> Generator[Tuple[Path, int], None, None]:
    """
    Recorre jerárquicamente el sistema de archivos de forma segura.
    Utiliza una pila explícita para evitar límites de recursión y un set de inodos
    visitados para detectar ciclos en sistemas de archivos (hard links o junctions).
    """
    root_path = _validate_root(directory)
    if root_path is None: return
    
    visited_inodes: set[Inode] = set()
    stack: List[str] = [str(root_path)]
    
    try:
        st = root_path.lstat()
        visited_inodes.add((st.st_dev, st.st_ino))
    except (OSError, PermissionError): return
    
    while stack:
        current_dir = stack.pop()
        try:
            with os.scandir(current_dir) as iterator:
                for entry in iterator:
                    if _is_invalid_path_name(entry.name):
                        continue
                    try:
                        p_entry = Path(entry.path)
                        # Verificación de seguridad proactiva ante el acceso al disco
                        if skip_protected and (not is_safe_to_modify(p_entry) or is_protected_path(p_entry)):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if not _is_reparse_point(entry):
                                st = entry.stat(follow_symlinks=False)
                                inode: Inode = (st.st_dev, st.st_ino)
                                if inode not in visited_inodes:
                                    visited_inodes.add(inode)
                                    stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            st = entry.stat(follow_symlinks=False)
                            if st.st_size >= 0:
                                yield p_entry, st.st_size
                    except (OSError, PermissionError, FileNotFoundError):
                        continue
        except (PermissionError, OSError, FileNotFoundError):
            continue


def _to_file_entry_list(records: Iterable[FileRecord]) -> List[FileEntry]:
    """Convierte registros internos a FileEntry ordenados descendentemente por tamaño."""
    return [FileEntry(p, s) for s, p in sorted(records, key=lambda x: x[0], reverse=True)]


def largest_files(directory: Union[str, os.PathLike, None], limit: int = 20, skip_protected: bool = True) -> List[FileEntry]:
    """Obtiene los archivos más grandes dentro de una ruta especificada."""
    root = _validate_root(directory)
    if root is None: return []
    data = _collect_summary_data(root, skip_protected, limit=_validate_limit(limit))
    return _to_file_entry_list(data.top_files)


def usage_by_extension(directory: Union[str, os.PathLike, None], limit: int = 15, skip_protected: bool = True) -> List[ExtensionUsage]:
    """Agrupa el uso de espacio por la extensión de los archivos."""
    root = _validate_root(directory)
    if root is None: return []
    data = _collect_summary_data(root, skip_protected, limit=0)
    usage_list = [ExtensionUsage(ext, s.total_bytes, s.count) for ext, s in data.ext_stats.items()]
    return heapq.nlargest(_validate_limit(limit), usage_list, key=lambda u: u.size_bytes)


def largest_folders(directory: Union[str, os.PathLike, None], limit: int = 10, skip_protected: bool = True) -> List[FolderUsage]:
    """Identifica las subcarpetas de primer nivel que consumen más espacio."""
    root = _validate_root(directory)
    if root is None: return []
    root_str = str(root)
    root_len = len(root_str) + len(os.sep)
    
    stats: Dict[str, FolderMetrics] = defaultdict(FolderMetrics)
    
    for path, size in walk_files(root, skip_protected):
        p_str = str(path)
        if len(p_str) > root_len:
            parts = p_str[root_len:].split(os.sep)
            if parts:
                first_level = os.path.join(root_str, parts[0])
                stats[first_level].add(size)
            
    results = [FolderUsage(Path(p), m.size, m.file_count) for p, m in stats.items() if m.size > 0]
    return heapq.nlargest(_validate_limit(limit), results, key=lambda f: f.size_bytes)


def total_size(directory: Union[str, os.PathLike, None], skip_protected: bool = True) -> Tuple[int, int]:
    """Calcula el tamaño total en bytes y el número total de archivos."""
    root = _validate_root(directory)
    if root is None: return (0, 0)
    data = _collect_summary_data(root, skip_protected, limit=0)
    return (data.total_bytes, data.total_files)


def _collect_summary_data(directory: Path, skip_protected: bool, limit: int = 0) -> SummaryData:
    """
    Escanea recursivamente el directorio y consolida métricas globales y top de archivos.
    Utiliza un heap de tamaño fijo (limit) para mantener de forma eficiente los archivos 
    más grandes encontrados durante la traversal, optimizando el uso de memoria.
    """
    stats = GlobalStats()
    top_heap: List[FileRecord] = []
    
    for path, size in walk_files(directory, skip_protected):
        # El nombre y la extensión se obtienen una sola vez
        name = path.name
        stats.register_file(size, _get_extension(name))
        
        # Filtrado de archivos más pesados mediante Heap centralizado
        if limit > 0:
            if len(top_heap) < limit:
                heapq.heappush(top_heap, (size, path))
            elif size > top_heap[0][0]:
                heapq.heapreplace(top_heap, (size, path))
                
    return SummaryData(stats.total_bytes, stats.total_files, stats.ext_stats, top_heap)


def summarize(directory: Union[str, os.PathLike, None], skip_protected: bool = True) -> List[str]:
    """Genera una representación textual de las estadísticas de disco."""
    root = _validate_root(directory)
    if root is None: return ["Error: Ruta raíz inaccesible o no válida."]
    
    data = _collect_summary_data(root, skip_protected, limit=20)
        
    if data.total_files == 0: return ["Aviso: No se encontraron archivos procesables."]
    
    lines = [f"Carpeta: {root}", f"Total: {format_size(data.total_bytes)} ({data.total_files} archivos)", "", "Por tipo:"]
    for ext, stats in heapq.nlargest(8, data.ext_stats.items(), key=lambda x: x[1].total_bytes):
        lines.append(f"  {ext:<18} {format_size(stats.total_bytes):>10}  ({stats.count} archivos)")
    
    if data.top_files:
        lines.extend(["", "Mayores archivos:"])
        for entry in _to_file_entry_list(data.top_files):
            lines.append(f"  {format_size(entry.size_bytes):>10}  {str(entry.path)}")
    return lines
