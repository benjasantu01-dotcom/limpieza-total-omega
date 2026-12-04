"""
duplicates.py — detección de archivos duplicados.

SOLO LECTURA: este módulo encuentra y agrupa duplicados, y sugiere cuál
conservar, pero **nunca borra ni mueve nada**.

Estrategia en tres pasos para detección de duplicados:
| Paso | Técnica | Propósito | Complejidad |
| :--- | :--- | :--- | :--- |
| 1 | Tamaño (stat) | Descarta archivos únicos rápidamente. | O(N) |
| 2 | Hash Parcial | Filtra falsos positivos (64KB iniciales). | O(M) |
| 3 | Hash Completo | Confirmación final mediante SHA256. | O(K) |

REGLA DE ORO: Toda operación de acceso a disco debe pasar por `is_safe_to_modify`
o `is_protected_path` para garantizar que no se interactúe con zonas críticas.
"""

from __future__ import annotations
import hashlib
import os
import ctypes
import logging
from collections import defaultdict
from collections.abc import Sequence, Iterable, Callable
from contextlib import suppress
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path
from typing import Dict, List, Optional, Union, TypeAlias, Tuple, Set

from safety import is_protected_path, is_safe_to_modify

PathLike: TypeAlias = Union[str, Path]
InodeMap: TypeAlias = Set[Tuple[int, int]]

__all__ = [
    "DuplicateGroup",
    "PARTIAL_READ_BYTES",
    "hash_file",
    "partial_hash",
    "group_by_size",
    "find_duplicates",
    "reclaimable_bytes",
    "suggest_keeper",
    "format_group",
]

PARTIAL_READ_BYTES: int = 64 * 1024
logger = logging.getLogger(__name__)

class HashStrategy(Enum):
    COMPLETE = auto()
    CASCADE = auto()

class Win32Attributes:
    REPARSE_POINT: int = 0x400  
    HIDDEN: int = 0x2          
    SYSTEM: int = 0x4          

MAX_RECURSION_DEPTH: int = 100
MAX_PATH_LENGTH: int = 260

_partial_cache: Dict[Path, str] = {}
_full_hash_cache: Dict[Path, str] = {}

def is_junction(path: Path) -> bool:
    """Verifica si la ruta es un punto de unión de NTFS (reparse point) usando la API de Windows."""
    if not isinstance(path, Path): return False
    with suppress(AttributeError, OSError, RuntimeError):
        attrs: int = ctypes.windll.kernel32.GetFileAttributesW(str(path))
        return bool(attrs != -1 and (attrs & Win32Attributes.REPARSE_POINT))
    return False

def is_system_or_hidden(path: Path) -> bool:
    """Verifica si la ruta tiene los atributos de sistema o archivo oculto configurados."""
    if not isinstance(path, Path): return False
    try:
        attrs: int = ctypes.windll.kernel32.GetFileAttributesW(str(path))
        return bool(attrs != -1 and (attrs & (Win32Attributes.HIDDEN | Win32Attributes.SYSTEM)))
    except (AttributeError, OSError, RuntimeError):
        return False

def is_file_locked(path: Path) -> bool:
    """
    Determina si un archivo está en uso exclusivo intentando abrirlo en modo lectura.
    Retorna True si el acceso es denegado o el archivo no existe.
    """
    if not isinstance(path, Path): return True
    try:
        with open(path, 'rb'):
            return False
    except (PermissionError, OSError, IOError):
        return True

def _get_file_inode(stat_result: Optional[os.stat_result], path: Path) -> Tuple[int, int]:
    """Extrae una tupla (dispositivo, inodo) única para identificar físicamente un archivo en el FS."""
    if stat_result is None or not isinstance(path, Path):
        return (0, hash(str(path)))
    try:
        dev: int = getattr(stat_result, 'st_dev', 0)
        ino: int = getattr(stat_result, 'st_ino', hash(str(path)))
        return (int(dev), int(ino))
    except (AttributeError, TypeError, ValueError):
        return (0, hash(str(path)))

@dataclass
class DuplicateGroup:
    """Representa una colección de archivos idénticos basada en su firma hash."""
    digest: str
    size_bytes: int
    paths: List[Path]

    @property
    def count(self) -> int:
        """Cantidad de archivos que comparten este mismo hash."""
        return len(self.paths)

    @property
    def wasted_bytes(self) -> int:
        """Calcula el espacio total que podría recuperarse conservando solo una instancia."""
        return (self.count - 1) * self.size_bytes if self.count > 1 else 0

def _safe_path_check(path: Path) -> bool:
    """
    Valida la integridad de la ruta aplicando restricciones de seguridad y de sistema.
    Verifica longitud, existencia, símbolos y protecciones de directorio antes de procesar.
    """
    if not isinstance(path, Path): return False
    try:
        if not path.exists(): return False
        
        is_too_long: bool = len(str(path)) >= MAX_PATH_LENGTH
        has_null: bool = "\0" in str(path)
        
        if is_too_long or has_null or not path.is_absolute() or path.is_symlink():
            return False

        parent_safe = is_safe_to_modify(path.parent) if path.parent != path else True
        return is_safe_to_modify(path) and parent_safe and not is_protected_path(path) and not is_junction(path)
    except (OSError, PermissionError):
        return False

def _is_valid_candidate(path: Path) -> bool:
    """Filtra archivos ocultos, de sistema o rutas restringidas antes de procesar."""
    return isinstance(path, Path) and not is_system_or_hidden(path) and _safe_path_check(path)

def hash_file(path: Path, chunk_size: int = 1024 * 1024) -> Optional[str]:
    """
    Calcula el hash SHA256 completo del archivo mediante streaming. 
    Usa caché para evitar re-cálculos si el archivo fue procesado en el mismo ciclo.
    
    Por qué: Se utiliza un tamaño de bloque de 1MB para balancear el uso de RAM 
    con la velocidad de lectura secuencial.
    """
    if not isinstance(path, Path) or path in _full_hash_cache: return _full_hash_cache.get(path)
    if not _is_valid_candidate(path) or not is_safe_to_modify(path) or is_file_locked(path): return None
    
    try:
        hasher = hashlib.sha256()
        with open(path, "rb") as f:
            while chunk := f.read(chunk_size):
                hasher.update(chunk)
        digest: str = hasher.hexdigest()
        _full_hash_cache[path] = digest
        return digest
    except (OSError, PermissionError, IOError, ValueError):
        return None

def partial_hash(path: Path, read_bytes: int = PARTIAL_READ_BYTES) -> Optional[str]:
    """
    Calcula un hash SHA256 de los primeros N bytes para filtrado rápido.
    
    Por qué: La mayoría de los archivos duplicados difieren en sus encabezados. 
    Hashar solo los primeros 64KB elimina la gran mayoría de falsos positivos 
    antes de acceder al resto del archivo (reduciendo E/S pesada).
    """
    if not isinstance(path, Path) or path in _partial_cache: return _partial_cache.get(path)
    if not _is_valid_candidate(path) or not is_safe_to_modify(path) or is_file_locked(path): return None
    
    try:
        with open(path, "rb") as f:
            header: bytes = f.read(read_bytes)
            if not header: return None
            digest_val: str = hashlib.sha256(header).hexdigest()
        _partial_cache[path] = digest_val
        return digest_val
    except (OSError, PermissionError, IOError, ValueError):
        return None

def group_by_size(paths: Iterable[PathLike]) -> Dict[int, List[Path]]:
    """Agrupa una lista de rutas por su tamaño en bytes (Paso 1 del algoritmo)."""
    groups_by_size: Dict[int, List[Path]] = defaultdict(list)
    if paths is None: return {}
    for raw_path in paths:
        if raw_path is None: continue
        try:
            path_obj = Path(raw_path).resolve()
            if _is_valid_candidate(path_obj) and path_obj.is_file():
                st = path_obj.stat()
                if st.st_size > 0:
                    groups_by_size[st.st_size].append(path_obj)
        except (OSError, PermissionError, TypeError, ValueError):
            continue
    return dict(groups_by_size)

def _collect_candidates(directories: Iterable[PathLike], min_size: int) -> Dict[int, List[Path]]:
    """
    Realiza un escaneo recursivo de directorios buscando archivos candidatos.
    
    Utiliza os.scandir para eficiencia en el sistema de archivos y un mapa 
    de inodos para prevenir el procesamiento redundante de enlaces físicos o 
    entradas duplicadas en el árbol.
    """
    size_map: Dict[int, List[Path]] = defaultdict(list)
    visited_files: InodeMap = set()
    
    def _scan(current_path: Path, depth: int):
        if depth >= MAX_RECURSION_DEPTH or not _safe_path_check(current_path):
            return
        
        try:
            with os.scandir(current_path) as it:
                for entry in it:
                    try:
                        if entry.is_symlink(): continue
                        if entry.is_dir():
                            _scan(Path(entry.path), depth + 1)
                        elif entry.is_file():
                            stat = entry.stat()
                            if stat.st_size >= min_size:
                                path_obj = Path(entry.path)
                                if _is_valid_candidate(path_obj):
                                    inode = _get_file_inode(stat, path_obj)
                                    if inode not in visited_files:
                                        visited_files.add(inode)
                                        size_map[stat.st_size].append(path_obj)
                    except (OSError, PermissionError):
                        continue
        except (OSError, PermissionError):
            return

    for d in directories or []:
        if d: _scan(Path(d).resolve(), 0)
    return {sz: ps for sz, ps in size_map.items() if len(ps) > 1}

def _group_paths_by_hash(paths: Iterable[Path], hash_func: Callable[[Path], Optional[str]]) -> Dict[str, List[Path]]:
    """Aplica una función de hash a las rutas y retorna solo las colisiones encontradas."""
    groups: Dict[str, List[Path]] = defaultdict(list)
    for path in paths:
        if isinstance(path, Path) and (digest := hash_func(path)): 
            groups[digest].append(path)
    return {d: p for d, p in groups.items() if len(p) > 1}

def _process_large_file_subset(paths: List[Path]) -> Dict[str, List[Path]]:
    """
    Refina grupos grandes mediante estrategia de cascada: primero un hash parcial 
    (rápido) y luego, solo en caso de colisión, se calcula el hash completo.
    """
    final: Dict[str, List[Path]] = {}
    for subset in _group_paths_by_hash(paths, partial_hash).values():
        final.update(_group_paths_by_hash(subset, hash_file))
    return final

def _decide_hash_strategy_and_process(size: int, paths: List[Path]) -> List[DuplicateGroup]:
    """
    Elige entre hashing directo o cascada basado en el tamaño del archivo.
    
    Por qué: Archivos pequeños (menores a 64KB) se hashean directamente por ser 
    más eficiente que realizar múltiples lecturas parciales/totales.
    """
    if size <= 0 or not paths: return []
    results: Dict[str, List[Path]] = (
        _group_paths_by_hash(paths, hash_file) 
        if size <= PARTIAL_READ_BYTES 
        else _process_large_file_subset(paths)
    )
    return [DuplicateGroup(d, size, sorted(p)) for d, p in results.items()]

def find_duplicates(directories: Iterable[PathLike], min_size: int = 1024) -> List[DuplicateGroup]:
    """
    Flujo principal: limpia cachés, recolecta candidatos de los directorios 
    indicados y agrupa duplicados por hash. Retorna una lista ordenada por ahorro.
    """
    if directories is None: return []
    _partial_cache.clear()
    _full_hash_cache.clear()
    size_map: Dict[int, List[Path]] = _collect_candidates(directories, min_size)
    groups: List[DuplicateGroup] = [g for sz, ps in size_map.items() for g in _decide_hash_strategy_and_process(sz, ps)]
    return sorted(groups, key=lambda g: g.wasted_bytes, reverse=True)

def reclaimable_bytes(groups: Sequence[DuplicateGroup]) -> int:
    """Calcula el total de bytes que podrían ser recuperados de una lista de grupos."""
    return sum(g.wasted_bytes for g in groups) if groups else 0

def suggest_keeper(group: DuplicateGroup) -> Optional[Path]:
    """
    Propone un archivo del grupo para conservarse, priorizando el más antiguo 
    basado en su marca de tiempo de modificación (st_mtime).
    """
    if not isinstance(group, DuplicateGroup) or not group.paths: return None
    candidates: List[Tuple[float, Path]] = []
    for p in group.paths:
        if not isinstance(p, Path): continue
        with suppress(OSError, PermissionError):
            if _safe_path_check(p):
                st = p.stat()
                if hasattr(st, 'st_mtime'):
                    candidates.append((float(st.st_mtime), p))
    return min(candidates, key=lambda x: x[0])[1] if candidates else group.paths[0]

def format_group(group: DuplicateGroup) -> List[str]:
    """Genera una representación visual amigable del grupo de archivos para reportes."""
    if not isinstance(group, DuplicateGroup) or not group.paths: return []
    keeper = suggest_keeper(group)
    mb: float = group.size_bytes / 1048576
    wasted: float = group.wasted_bytes / 1048576
    lines: List[str] = [f"{group.count} copias de {mb:.2f} MB (recuperable: {wasted:.2f} MB)"]
    for p in group.paths:
        lines.append(f"   {'[conservar]' if p == keeper else '[duplicado]'} {p}")
    return lines
