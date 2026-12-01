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


def _bytes_to_mb(size_bytes: int | float | None) -> float:
    """Convierte bytes a Megabytes con redondeo de 2 decimales, manejando errores de tipo."""
    if not isinstance(size_bytes, (int, float)) or size_bytes < 0:
        return 0.0
    try:
        return round(float(size_bytes) / MB_SIZE, 2)
    except (ValueError, TypeError, ZeroDivisionError):
        return 0.0


def _safe_stat(path: Union[str, Path]) -> Optional[os.stat_result]:
    """
    Obtiene metadatos de archivo (lstat).
    Valida previamente que la ruta sea segura para lectura y no esté protegida.
    Retorna None si la ruta es inaccesible o restringida por seguridad.
    """
    if path is None:
        return None
    try:
        p = Path(path)
        if not is_safe_to_modify(p) or is_protected_path(p) or not p.exists():
            return None
        return p.lstat()
    except (OSError, PermissionError, FileNotFoundError, TypeError, RuntimeError):
        return None


def _is_reparse_point(entry: os.DirEntry) -> bool:
    """
    Detecta puntos de reparse (junctions, mount points) en sistemas Windows NT.
    Usa el atributo de archivo `REPARSE_POINT` para identificar directorios
    que actúan como accesos directos de bajo nivel.
    """
    if os.name != 'nt':
        return False
    try:
        return bool(entry.stat(follow_symlinks=False).st_file_attributes & REPARSE_POINT_ATTRIBUTE)
    except (OSError, PermissionError, AttributeError):
        return False


def _get_extension(path: Path) -> str:
    """Retorna la extensión del archivo en minúsculas, normalizando casos sin extensión."""
    return path.suffix.lower() or "(sin extensión)"


class ExtStats:
    """
    Acumulador estadístico para un tipo de archivo (extensión).
    Mantiene el peso total en bytes y el conteo de ocurrencias para el reporte.
    """
    __slots__ = ('total_bytes', 'count')
    
    def __init__(self) -> None:
        self.total_bytes: int = 0
        self.count: int = 0

    def add(self, size: int) -> None:
        """Suma el tamaño de un nuevo archivo al acumulado si el tamaño es válido."""
        if isinstance(size, int) and size >= 0:
            self.total_bytes += size
            self.count += 1


class GlobalStats:
    """
    Estado global durante el escaneo recursivo. 
    Centraliza las métricas de volumen, cantidad de archivos y desglose por extensión.
    """
    def __init__(self) -> None:
        self.total_bytes: int = 0
        self.total_files: int = 0
        self.ext_stats: Dict[str, ExtStats] = defaultdict(ExtStats)

    def register_file(self, size: int, ext: str) -> None:
        """Registra un archivo procesado actualizando contadores globales y locales."""
        if isinstance(size, int) and size >= 0:
            self.total_bytes += size
            self.total_files += 1
            self.ext_stats[ext].add(size)


class FolderMetrics:
    """
    Métricas de capacidad acumulada para un directorio específico.
    Utilizado por `largest_folders` para agrupar peso por subdirectorios raíz.
    """
    __slots__ = ('size', 'file_count')
    
    def __init__(self) -> None:
        self.size: int = 0
        self.file_count: int = 0

    def add(self, size: int) -> None:
        """Incrementa el contador de tamaño y archivos de la carpeta."""
        if isinstance(size, int) and size >= 0:
            self.size += size
            self.file_count += 1

    @property
    def size_mb(self) -> float:
        """Retorna el tamaño acumulado convertido a Megabytes."""
        return _bytes_to_mb(self.size)


class SummaryData(NamedTuple):
    """Contenedor inmutable que agrupa los resultados finales de un escaneo."""
    total_bytes: int
    total_files: int
    ext_stats: Dict[str, ExtStats]
    top_files: List[FileRecord]


def _validate_limit(limit: Any) -> int:
    """Filtra y normaliza el límite de resultados para asegurar un entero no negativo."""
    try:
        if limit is None: return 0
        return max(0, int(limit))
    except (ValueError, TypeError):
        return 0


def _is_unc_path(p: Path) -> bool:
    """Verifica si la ruta corresponde a un recurso de red (Universal Naming Convention)."""
    return str(p).startswith(os.sep * 2)


def _validate_root(directory: Union[str, os.PathLike, None]) -> Optional[Path]:
    """
    Normaliza y valida la ruta raíz del análisis antes de proceder.
    Rechaza rutas UNC, inexistentes o protegidas por políticas de seguridad.
    """
    if not directory:
        return None
    try:
        target = Path(directory).expanduser()
        if not target.exists() or not target.is_dir():
            return None
        if _is_unc_path(target):
            return None
        if not is_safe_to_modify(target) or is_protected_path(target):
            return None
        return target
    except (OSError, RuntimeError, PermissionError, TypeError, ValueError):
        return None


def _is_excluded_path(name: str | None) -> bool:
    """
    Filtro de seguridad: excluye nombres de archivos/carpetas reservados
    o que contienen caracteres potencialmente maliciosos o no válidos.
    """
    if not name or len(name) > 255:
        return True
    base_name = name.split('.')[0].upper()
    if base_name in RESERVED_NAMES:
        return True
    if any(ord(c) < 32 or c in '<>:"|?*' for c in name):
        return True
    return any(c in name for c in SUSPICIOUS_CHARS)
            
def _get_local_windows_drives() -> List[str]:
    """Obtiene lista de letras de unidad disponibles en Windows."""
    import string
    drives: List[str] = []
    for letter in string.ascii_uppercase:
        drive: str = f"{letter}:\\"
        if os.path.exists(drive):
            drives.append(drive)
    return drives


@dataclass(frozen=True)
class FileEntry:
    """Representación inmutable de un archivo individual con su ruta y tamaño."""
    path: Path
    size_bytes: int

    @property
    def size_mb(self) -> float:
        """Conversión auxiliar a MB para reportes visuales."""
        return _bytes_to_mb(self.size_bytes)


@dataclass(frozen=True)
class ExtensionUsage:
    """Reporte de uso total de espacio para una extensión específica."""
    extension: str
    size_bytes: int
    count: int

    @property
    def size_mb(self) -> float:
        """Conversión auxiliar a MB para reportes visuales."""
        return _bytes_to_mb(self.size_bytes)


@dataclass(frozen=True)
class FolderUsage:
    """Reporte de uso total de espacio para una subcarpeta específica."""
    path: Path
    size_bytes: int
    file_count: int

    @property
    def size_mb(self) -> float:
        """Conversión auxiliar a MB para reportes visuales."""
        return _bytes_to_mb(self.size_bytes)


@dataclass(frozen=True)
class DriveUsage:
    """Métricas de capacidad de almacenamiento en una unidad de disco."""
    mount: str
    total: int
    used: int
    free: int

    @property
    def used_percent(self) -> float:
        """Calcula el porcentaje de uso para visualización rápida."""
        return round(self.used / self.total * 100, 1) if self.total > 0 else 0.0

    @property
    def is_almost_full(self) -> bool:
        """Determina si la unidad tiene menos del 10% de espacio disponible."""
        return self.total > 0 and (self.free / self.total) < 0.10


def format_size(num: Union[int, float, None]) -> str:
    """
    Convierte bytes a una cadena legible usando prefijos binarios (KB, MB, GB, TB).
    Base 1024.
    """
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
    """
    Obtiene el uso de espacio en una unidad.
    Retorna None si la ruta es inaccesible o insegura según las reglas del proyecto.
    """
    try:
        if not mount: return None
        p = Path(mount)
        if not p.is_dir() or _is_unc_path(p) or not is_safe_to_modify(p) or is_protected_path(p):
            return None
        usage = shutil.disk_usage(p)
        return DriveUsage(str(p), usage.total, usage.used, usage.free)
    except (OSError, ValueError, TypeError):
        return None


def all_drives_usage(mounts: Optional[Iterable[str]] = None) -> List[DriveUsage]:
    """Lista el uso de todas las unidades detectadas o especificadas manualmente."""
    targets = mounts if mounts is not None else (_get_local_windows_drives() if os.name == "nt" else ["/"])
    return [d for m in targets if (d := drive_usage(m)) is not None]


def walk_files(directory: Union[str, os.PathLike, None], skip_protected: bool = True) -> Generator[Tuple[Path, int], None, None]:
    """
    Recorre el sistema de archivos (DFS) de forma segura.
    
    Usa el par (dispositivo, inodo) para prevenir ciclos infinitos y omite 
    puntos de reparse para evitar cruzar límites de volúmenes o junctions.
    """
    root_path = _validate_root(directory)
    if not root_path: return
    
    visited_inodes: set[Inode] = set()
    stack: List[str] = [str(root_path)]
    
    try:
        st = root_path.stat()
        visited_inodes.add((st.st_dev, st.st_ino))
    except (OSError, PermissionError): return
    
    while stack:
        current_dir = stack.pop()
        
        try:
            with os.scandir(current_dir) as iterator:
                for entry in iterator:
                    if _is_excluded_path(entry.name):
                        continue
                    
                    try:
                        if entry.is_symlink():
                            continue

                        if entry.is_dir(follow_symlinks=False):
                            if not _is_reparse_point(entry):
                                st = entry.stat(follow_symlinks=False)
                                inode: Inode = (st.st_dev, st.st_ino)
                                if inode not in visited_inodes:
                                    # Evitamos crear Path(entry.path) hasta que sea estrictamente necesario
                                    if skip_protected:
                                        p_obj = Path(entry.path)
                                        if not is_safe_to_modify(p_obj) or is_protected_path(p_obj):
                                            continue
                                    visited_inodes.add(inode)
                                    stack.append(entry.path)
                        
                        elif entry.is_file(follow_symlinks=False):
                            st = entry.stat(follow_symlinks=False)
                            if st.st_size >= 0:
                                yield Path(entry.path), st.st_size
                    except (OSError, PermissionError):
                        continue
        except (PermissionError, OSError):
            continue


def largest_files(directory: Union[str, os.PathLike, None], limit: int = 20, skip_protected: bool = True) -> List[FileEntry]:
    """Retorna una lista ordenada de los archivos más pesados en el directorio."""
    root = _validate_root(directory)
    if not root: return []
    data = _collect_summary_data(root, skip_protected, limit=_validate_limit(limit))
    return [FileEntry(p, s) for s, p in sorted(data.top_files, key=lambda x: x[0], reverse=True)]


def usage_by_extension(directory: Union[str, os.PathLike, None], limit: int = 15, skip_protected: bool = True) -> List[ExtensionUsage]:
    """Retorna el uso acumulado segmentado por extensión de archivo."""
    root = _validate_root(directory)
    if not root: return []
    data = _collect_summary_data(root, skip_protected, limit=0)
    usage_list = [ExtensionUsage(ext, s.total_bytes, s.count) for ext, s in data.ext_stats.items()]
    return heapq.nlargest(_validate_limit(limit), usage_list, key=lambda u: u.size_bytes)


def largest_folders(directory: Union[str, os.PathLike, None], limit: int = 10, skip_protected: bool = True) -> List[FolderUsage]:
    """Identifica las subcarpetas de primer nivel que ocupan más espacio total."""
    root = _validate_root(directory)
    if not root: return []
    
    stats: Dict[Path, FolderMetrics] = defaultdict(FolderMetrics)
    
    for path, size in walk_files(root, skip_protected):
        try:
            rel = path.relative_to(root)
            if rel.parts:
                target = root / rel.parts[0]
                stats[target].add(size)
        except (ValueError, TypeError, IndexError):
            continue
            
    results = [FolderUsage(p, m.size, m.file_count) for p, m in stats.items() if m.size > 0]
    return heapq.nlargest(_validate_limit(limit), results, key=lambda f: f.size_bytes)


def total_size(directory: Union[str, os.PathLike, None], skip_protected: bool = True) -> Tuple[int, int]:
    """Calcula bytes totales y cantidad de archivos escaneados."""
    root = _validate_root(directory)
    if not root: return (0, 0)
    data = _collect_summary_data(root, skip_protected, limit=0)
    return (data.total_bytes, data.total_files)


def _collect_summary_data(directory: Path, skip_protected: bool, limit: int = 0) -> SummaryData:
    """
    Función interna privada: recorre el sistema de archivos una sola vez para
    poblar un `SummaryData` eficiente, usando un heap para el tracking de archivos grandes.
    """
    stats = GlobalStats()
    top_heap: List[FileRecord] = []
    
    if directory is None:
        return SummaryData(0, 0, defaultdict(ExtStats), [])
        
    try:
        for path, size in walk_files(directory, skip_protected):
            if not isinstance(size, int) or size < 0:
                continue
            stats.register_file(size, _get_extension(path))
            if limit > 0:
                if len(top_heap) < limit:
                    heapq.heappush(top_heap, (size, path))
                elif top_heap and size > top_heap[0][0]:
                    heapq.heapreplace(top_heap, (size, path))
    except Exception:
        # La integridad del sistema es prioritaria; capturamos errores de iteración silenciosamente.
        pass
                
    return SummaryData(stats.total_bytes, stats.total_files, stats.ext_stats, top_heap)


def summarize(directory: Union[str, os.PathLike, None], skip_protected: bool = True) -> List[str]:
    """Genera un reporte de texto con métricas detalladas de uso de disco."""
    root = _validate_root(directory)
    if root is None: return ["Error: Ruta raíz inaccesible o no válida."]
    
    try:
        data = _collect_summary_data(root, skip_protected, limit=20)
    except (OSError, PermissionError) as e:
        return [f"Error: Fallo durante el escaneo: {str(e)}"]
        
    if data.total_files == 0: return ["Aviso: No se encontraron archivos procesables."]
    
    lines = [f"Carpeta: {root}", f"Total: {format_size(data.total_bytes)} ({data.total_files} archivos)", "", "Por tipo:"]
    for ext, stats in heapq.nlargest(8, data.ext_stats.items(), key=lambda x: x[1].total_bytes):
        lines.append(f"  {ext:<18} {format_size(stats.total_bytes):>10}  ({stats.count} archivos)")
    
    if data.top_files:
        lines.extend(["", "Mayores archivos:"])
        for s, p in sorted(data.top_files, key=lambda x: x[0], reverse=True):
            lines.append(f"  {format_size(s):>10}  {str(p)}")
    return lines
