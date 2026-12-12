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
    """Verifica si la ruta es un punto de unión de NTFS usando GetFileAttributesW."""
    if not isinstance(path, Path) or not path.exists(): return False
    with suppress(AttributeError, OSError, RuntimeError):
        attrs: int = ctypes.windll.kernel32.GetFileAttributesW(str(path))
        return bool(attrs != -1 and (attrs & Win32Attributes.REPARSE_POINT))
    return False

def is_system_or_hidden(path: Path) -> bool:
    """Verifica si el archivo tiene atributos de sistema o está oculto en Windows."""
    if not isinstance(path, Path) or not path.exists(): return False
    try:
        attrs: int = ctypes.windll.kernel32.GetFileAttributesW(str(path))
        return bool(attrs != -1 and (attrs & (Win32Attributes.HIDDEN | Win32Attributes.SYSTEM)))
    except (AttributeError, OSError, RuntimeError):
        return False

def is_file_locked(path: Path) -> bool:
    """
    Intenta abrir un archivo en modo lectura exclusiva para verificar si está bloqueado.
    """
    if not isinstance(path, Path) or not path.exists(): return True
    try:
        if path.stat().st_size == 0: return False
        with open(path, 'rb'):
            return False
    except (PermissionError, OSError, IOError):
        return True

def _get_file_inode(stat_result: os.stat_result, path: Path) -> Tuple[int, int]:
    """Genera un identificador único (dev, ino) basado en los metadatos del archivo."""
    try:
        dev: int = getattr(stat_result, 'st_dev', 0)
        ino: int = getattr(stat_result, 'st_ino', hash(str(path)))
        return (int(dev), int(ino))
    except (AttributeError, TypeError, ValueError):
        return (0, hash(str(path)))

@dataclass
class DuplicateGroup:
    """Contenedor de archivos idénticos hallados durante el escaneo."""
    digest: str
    size_bytes: int
    paths: List[Path]

    @property
    def count(self) -> int:
        return len(self.paths)

    @property
    def wasted_bytes(self) -> int:
        return (self.count - 1) * self.size_bytes if self.count > 1 else 0

def _safe_path_check(path: Path) -> bool:
    """
    Valida si una ruta es segura para lectura siguiendo las reglas de seguridad
    de la aplicación y evitando puntos de reparse o rutas protegidas.
    """
    if not isinstance(path, Path) or not path.exists(): return False
    try:
        path_str = str(path)
        if len(path_str) >= MAX_PATH_LENGTH or "\0" in path_str:
            return False
        
        if not path.is_absolute():
            return False
        
        return (
            is_safe_to_modify(path) and 
            not is_protected_path(path) and 
            not is_junction(path)
        )
    except (OSError, PermissionError, ValueError):
        return False

def _is_valid_candidate(path: Path) -> bool:
    """Verifica si el archivo es un candidato apto para ser procesado por las funciones hash."""
    if not isinstance(path, Path) or not path.exists(): return False
    try:
        if path.stat().st_size <= 0: return False
    except (OSError, PermissionError): return False
    return not is_system_or_hidden(path) and _safe_path_check(path)

def hash_file(path: Path, chunk_size: int = 1024 * 1024) -> Optional[str]:
    """Calcula el hash SHA256 completo de un archivo tras validar su integridad."""
    if not isinstance(path, Path) or not path.exists(): return None
    if path in _full_hash_cache: return _full_hash_cache.get(path)
    if not path.is_file() or not _is_valid_candidate(path) or is_file_locked(path): return None
    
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
    """Calcula un hash SHA256 sobre los primeros N bytes para filtrado rápido."""
    if not isinstance(path, Path) or not path.exists(): return None
    if path in _partial_cache: return _partial_cache.get(path)
    if not path.is_file() or not _is_valid_candidate(path) or is_file_locked(path): return None
    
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
    """Agrupa rutas por su tamaño en bytes, filtrando candidatos inválidos previamente."""
    if paths is None or not isinstance(paths, Iterable): return {}
    groups_by_size: Dict[int, List[Path]] = defaultdict(list)
    for raw_path in paths:
        if raw_path is None: continue
        try:
            path_obj = Path(raw_path).resolve(strict=True)
            if _is_valid_candidate(path_obj):
                groups_by_size[path_obj.stat().st_size].append(path_obj)
        except (OSError, PermissionError, TypeError, ValueError, RuntimeError):
            continue
    return dict(groups_by_size)

def _collect_candidates(directories: Iterable[PathLike], min_size: int) -> Dict[int, List[Path]]:
    """
    Escanea directorios recursivamente usando Inode tracking para prevenir la
    inclusión de hard links como duplicados.
    """
    if directories is None: return {}
    size_map: Dict[int, List[Path]] = defaultdict(list)
    visited_files: InodeMap = set()
    
    def _scan(current_path: Path, depth: int) -> None:
        if depth >= MAX_RECURSION_DEPTH or not _safe_path_check(current_path): return
        try:
            with os.scandir(current_path) as it:
                for entry in it:
                    try:
                        path_obj = Path(entry.path).resolve(strict=True)
                        if not _safe_path_check(path_obj): continue
                        if entry.is_dir(follow_symlinks=False):
                            _scan(path_obj, depth + 1)
                        elif entry.is_file(follow_symlinks=False):
                            stat = entry.stat()
                            if stat.st_size >= min_size and _is_valid_candidate(path_obj):
                                inode = _get_file_inode(stat, path_obj)
                                if inode not in visited_files:
                                    visited_files.add(inode)
                                    size_map[stat.st_size].append(path_obj)
                    except (OSError, PermissionError, RuntimeError): continue
        except (OSError, PermissionError, RuntimeError): return

    for d in (directories or []):
        if not d: continue
        try:
            start_path = Path(d).resolve(strict=True)
            if _safe_path_check(start_path):
                _scan(start_path, 0)
        except (OSError, RuntimeError, TypeError): continue
    return {sz: ps for sz, ps in size_map.items() if len(ps) > 1}

def _group_paths_by_hash(paths: Iterable[Path], hash_func: Callable[[Path], Optional[str]]) -> Dict[str, List[Path]]:
    """Aplica una función hash a un iterable de rutas y devuelve grupos de duplicados."""
    groups: Dict[str, List[Path]] = defaultdict(list)
    for path in paths:
        if isinstance(path, Path) and (digest := hash_func(path)): 
            groups[digest].append(path)
    return {d: p for d, p in groups.items() if len(p) > 1}

def _process_large_file_subset(paths: List[Path]) -> Dict[str, List[Path]]:
    """
    Refina grupos de archivos grandes mediante estrategia de cascada:
    1. Hash parcial (eficiente).
    2. Hash completo (confirmación definitiva) solo si persisten colisiones.
    """
    final: Dict[str, List[Path]] = {}
    partial_groups = _group_paths_by_hash(paths, partial_hash)
    for subset in partial_groups.values():
        if len(subset) > 1:
            full_groups = _group_paths_by_hash(subset, hash_file)
            final.update(full_groups)
    return final

def _decide_hash_strategy_and_process(size: int, paths: List[Path]) -> List[DuplicateGroup]:
    """Determina si aplicar hashing directo o cascada basado en la eficiencia del tamaño."""
    if size <= 0 or not paths: return []
    # Si el archivo es menor o igual al tamaño del buffer parcial, es más rápido el hash completo.
    results: Dict[str, List[Path]] = (
        _group_paths_by_hash(paths, hash_file) 
        if size <= PARTIAL_READ_BYTES 
        else _process_large_file_subset(paths)
    )
    return [DuplicateGroup(d, size, sorted(p)) for d, p in results.items()]

def find_duplicates(directories: Iterable[PathLike], min_size: int = 1024) -> List[DuplicateGroup]:
    """Orquesta la detección de duplicados en los directorios indicados."""
    if directories is None: return []
    _partial_cache.clear()
    _full_hash_cache.clear()
    size_map: Dict[int, List[Path]] = _collect_candidates(directories, min_size)
    groups: List[DuplicateGroup] = [g for sz, ps in size_map.items() for g in _decide_hash_strategy_and_process(sz, ps)]
    return sorted(groups, key=lambda g: g.wasted_bytes, reverse=True)

def reclaimable_bytes(groups: Sequence[DuplicateGroup]) -> int:
    """Calcula el total de bytes que podrían liberarse si se eliminan los duplicados."""
    if groups is None or not isinstance(groups, Sequence): return 0
    return sum(g.wasted_bytes for g in groups if isinstance(g, DuplicateGroup))

def suggest_keeper(group: DuplicateGroup) -> Optional[Path]:
    """Selecciona el archivo más antiguo del grupo para sugerir su conservación."""
    if not isinstance(group, DuplicateGroup) or not group.paths: return None
    candidates: List[Tuple[float, Path]] = []
    for p in group.paths:
        if not isinstance(p, Path) or not p.exists(): continue
        try:
            st = p.stat()
            # Validar que st_mtime sea numérico y la ruta sea segura antes de considerar
            mtime = getattr(st, 'st_mtime', None)
            if mtime is not None and _safe_path_check(p):
                candidates.append((float(mtime), p))
        except (OSError, PermissionError, ValueError, TypeError):
            continue
    return min(candidates, key=lambda x: x[0])[1] if candidates else group.paths[0]

def format_group(group: DuplicateGroup) -> List[str]:
    """Formatea la información de un grupo de duplicados para su visualización."""
    if not isinstance(group, DuplicateGroup) or not group.paths: return []
    keeper = suggest_keeper(group)
    mb: float = group.size_bytes / 1048576
    wasted: float = group.wasted_bytes / 1048576
    lines: List[str] = [f"{group.count} copias de {mb:.2f} MB (recuperable: {wasted:.2f} MB)"]
    for p in group.paths:
        lines.append(f"   {'[conservar]' if p == keeper else '[duplicado]'} {p}")
    return lines
